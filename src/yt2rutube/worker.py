"""Фоновый воркер конвейера загрузки и планировщик расписания yt-to-rutube."""

from __future__ import annotations

import inspect
import json
import logging
import os
import queue
import shutil
import tempfile
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from yt2rutube import __version__
from yt2rutube.categorizer import choose_category, load_categories
from yt2rutube.config import (
    AppConfig,
    is_frozen_app,
    load_config,
    migrate_data_dir,
    save_config_overrides,
)
from yt2rutube.downloader import (
    DownloadError,
    DownloadedVideo,
    VideoMetadata,
    download_video,
    fetch_metadata,
    fetch_playlist_entries,
    resolve_yt_dlp_bin,
    truncate_text,
)
from yt2rutube.git_sync import GitSyncResult, is_git_repo, pull_ff_only, sync_files
from yt2rutube.history import ACTIVE_PUBLISHED_STATUSES, HistoryEntry, HistoryStore
from yt2rutube.queue_store import PlaylistStore, QueueItem, QueueStore, QueueVideo
from yt2rutube.rutube_api import (
    HybridRutubeUploader,
    RutubeVideoStatus,
    extract_rutube_video_id,
)
from yt2rutube.updater import (
    UpdateCheckResult,
    UpdateError,
    check_app_update,
    download_and_verify_installer,
    get_yt_dlp_version,
    launch_silent_installer,
    update_yt_dlp_binary,
)
from yt2rutube.uploader import AuthRequiredError, UploadError
from yt2rutube.yandex_disk import (
    DEFAULT_YANDEX_CLIENT_ID,
    PKCE_TTL_SEC,
    PkceSession,
    TombstoneStore,
    YandexDiskSyncClient,
    YandexSyncResult,
    YandexTokenStore,
    _parse_iso_utc,
    create_pkce_session,
    exchange_code_for_token,
    get_disk_info,
)


logger = logging.getLogger(__name__)

_LIVE_CARD_STATUSES = frozenset({"processing", "moderation", "awaiting_series"})
_LIVE_VIDEO_STATUSES = frozenset({"processing", "moderation"})


class ProfileBusyError(RuntimeError):
    """Профиль браузера .profile/ сейчас занят активной загрузкой или окном входа."""


@dataclass
class WorkerSnapshot:
    """Срез текущего состояния воркера для веб-панели и системного трея."""

    state: str = "idle"  # "idle" | "running" | "paused_auth" | "git_conflict"
    current_item_id: str | None = None
    current_video_id: str | None = None
    stage: str = ""
    progress_pct: float = 0.0
    message: str = "Ожидание задач"
    authorized: bool | None = None
    last_git_status: str | None = None
    today_scheduled_count: int = 0
    daily_limit: int = 1
    schedule_enabled: bool = False
    schedule_time: str = "18:00"
    next_scheduled_at: str | None = None
    update_available: bool = False
    latest_version: str | None = None
    update_in_progress: bool = False
    update_op_kind: str | None = None
    update_op_progress_pct: float = 0.0
    update_op_message: str = ""
    cloud_sync_enabled: bool = False
    cloud_sync_status: str | None = None
    cloud_sync_login: str | None = None
    cloud_sync_last_at: str | None = None
    cloud_sync_message: str = ""


def _default_local_clock() -> datetime:
    return datetime.now().astimezone()


def _parse_hhmm(raw: str) -> tuple[int, int]:
    parts = (raw or "18:00").strip().split(":")
    if len(parts) != 2:
        return 18, 0
    try:
        hour = max(0, min(23, int(parts[0])))
        minute = max(0, min(59, int(parts[1])))
        return hour, minute
    except ValueError:
        return 18, 0


def _existing_tracked_paths(cfg: AppConfig) -> list[Path]:
    candidates = [cfg.history_path, cfg.queue_path, cfg.playlists_path]
    return [p for p in candidates if p.is_file()]


def _verify_dir_writable(target_dir: Path) -> None:
    """Проверяет права на запись в папку базы данных с помощью пробного временного файла."""
    fd: int | None = None
    probe_name: str | None = None
    try:
        fd, probe_name = tempfile.mkstemp(
            dir=str(target_dir),
            prefix=".yt2rutube_write_test.",
            suffix=".tmp",
        )
    except OSError as exc:
        raise ValueError(
            f"Нет прав на запись в папку базы данных '{target_dir}': {exc}"
        ) from exc
    finally:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if probe_name is not None:
            try:
                os.unlink(probe_name)
            except OSError:
                pass


def _validate_existing_data_files(target_dir: Path) -> None:
    """Проверяет читаемость и корректность уже существующих JSON-файлов базы в целевой папке."""
    checks: tuple[tuple[str, type | tuple[type, ...], str, Callable[[Path], Any]], ...] = (
        ("history.json", dict, "объект JSON", lambda p: HistoryStore(p).list_entries()),
        ("queue.json", (dict, list), "объект или список JSON", lambda p: QueueStore(p).list_items()),
        (
            "playlists.json",
            (dict, list),
            "объект или список JSON",
            lambda p: PlaylistStore(p).list_playlists(),
        ),
    )
    for filename, expected_types, expected_label, loader in checks:
        file_path = target_dir / filename
        if not file_path.exists():
            continue
        if not file_path.is_file():
            raise ValueError(
                f"В папке базы данных '{target_dir}' путь '{filename}' не является файлом."
            )
        try:
            raw = file_path.read_text(encoding="utf-8").strip()
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(
                f"Не удалось прочитать файл '{filename}' в папке '{target_dir}': {exc}"
            ) from exc
        if not raw:
            continue
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"Повреждённый JSON в файле '{filename}' в папке '{target_dir}': {exc}"
            ) from exc
        if not isinstance(parsed, expected_types):
            raise ValueError(
                f"Неверный формат файла '{filename}' в папке '{target_dir}': ожидается {expected_label}."
            )
        try:
            loader(file_path)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            raise ValueError(
                f"Некорректная структура данных в файле '{filename}' в папке '{target_dir}': {exc}"
            ) from exc


def _call_enable_series(uploader: Any, playlist_url: str, expected_videos: int) -> bool:
    enable_fn = getattr(uploader, "enable_series_mode", None)
    if not callable(enable_fn):
        return True
    try:
        res = enable_fn(playlist_url, expected_videos=expected_videos)
    except TypeError:
        res = enable_fn(playlist_url)
    return True if res is None else bool(res)


def _call_upload_video(uploader: Any, downloaded: DownloadedVideo, **kwargs: Any) -> Any:
    """Вызывает uploader.upload_video, фильтруя необязательные аргументы для совместимости со стабами."""
    upload_fn = uploader.upload_video
    try:
        sig = inspect.signature(upload_fn)
    except (TypeError, ValueError):
        return upload_fn(downloaded, **kwargs)

    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return upload_fn(downloaded, **kwargs)

    supported = {k: v for k, v in kwargs.items() if k in params}
    return upload_fn(downloaded, **supported)


def _close_uploader(uploader: Any) -> None:
    close_fn = getattr(uploader, "close", None)
    if callable(close_fn):
        try:
            close_fn()
        except Exception:
            pass


def _probe_uploaded_status(
    uploader: Any,
    rutube_url: str | None,
    fallback_status: str,
) -> tuple[str, float | None, str | None]:
    """Уточняет реальный статус видео сразу после upload_video (обратная совместимость со стабами)."""
    if fallback_status == "draft":
        return ("draft", None, None)

    status_fn = getattr(uploader, "get_video_status", None)
    if not callable(status_fn):
        return (fallback_status, None, None)

    rt_vid = extract_rutube_video_id(rutube_url)
    if not rt_vid:
        return (fallback_status, None, None)

    try:
        st = status_fn(rt_vid)
    except Exception as exc:
        logger.warning(
            "Не удалось сразу уточнить статус видео %s после загрузки, ставлю processing: %s",
            rt_vid,
            exc,
        )
        return ("processing", None, None)

    raw_status = str(getattr(st, "status", "") or "").strip().lower()
    if not raw_status or raw_status == "unknown":
        return (fallback_status, None, None)
    if raw_status == "processing":
        return ("processing", getattr(st, "progress_pct", None), None)
    if raw_status in {"moderation", "published", "draft"}:
        return (raw_status, None, None)
    if raw_status == "rejected":
        reason = getattr(st, "reason_text", None) or "Видео отклонено модерацией RUTUBE"
        return ("rejected", None, str(reason))
    if raw_status == "deleted":
        reason = getattr(st, "reason_text", None) or "Видео удалено на RUTUBE"
        return ("deleted", None, str(reason))
    return (fallback_status, None, None)


def _compute_series_card_status(videos: list[QueueVideo]) -> str:
    """Вычисляет агрегированный статус карточки сериала по статусам её серий."""
    statuses = [v.status for v in videos]
    if statuses and all(st == "published" for st in statuses):
        return "awaiting_series"
    if "processing" in statuses:
        return "processing"
    if "moderation" in statuses:
        return "moderation"
    if "rejected" in statuses:
        return "rejected"
    if "failed" in statuses:
        return "failed"
    if "paused_auth" in statuses:
        return "paused_auth"
    return "pending"


def _fetch_statuses_map(uploader: Any, video_ids: list[str]) -> dict[str, RutubeVideoStatus]:
    """Запрашивает статусы пачки видео через sync_videos_statuses или поштучно через get_video_status."""
    unique_ids: list[str] = []
    seen: set[str] = set()
    for vid in video_ids:
        clean = extract_rutube_video_id(vid) or (vid or "").strip().lower()
        if clean and clean not in seen:
            unique_ids.append(clean)
            seen.add(clean)

    if not unique_ids:
        return {}

    sync_fn = getattr(uploader, "sync_videos_statuses", None)
    if callable(sync_fn):
        res = sync_fn(unique_ids)
        return dict(res or {})

    get_fn = getattr(uploader, "get_video_status", None)
    if callable(get_fn):
        result: dict[str, RutubeVideoStatus] = {}
        for vid in unique_ids:
            st = get_fn(vid)
            if st is not None:
                result[vid] = st
        return result

    return {}


class QueueWorker:
    """Управляет фоновым выполнением очереди, расписанием и доступом к .profile/."""

    def __init__(
        self,
        root_dir: Path,
        uploader_factory: Callable[[AppConfig], Any] = HybridRutubeUploader,
        downloader: Callable[..., DownloadedVideo] = download_video,
        fetcher: Callable[[str, AppConfig], VideoMetadata] = fetch_metadata,
        playlist_fetcher: Callable[[str, AppConfig], tuple[str, list[dict[str, str]]]] = fetch_playlist_entries,
        git_puller: Callable[..., GitSyncResult] = pull_ff_only,
        git_pusher: Callable[..., GitSyncResult] = sync_files,
        clock: Callable[[], datetime] = _default_local_clock,
        poll_interval_sec: float = 20.0,
        series_retry_interval_sec: float = 300.0,
        moderation_poll_interval_sec: float = 120.0,
        history_sync_interval_sec: float = 900.0,
        initial_update_check_delay_sec: float = 15.0,
        update_check_interval_sec: float = 43200.0,
        cloud_sync_interval_sec: float = 300.0,
        yandex_sync_client: Any | None = None,
    ) -> None:
        self.root_dir = Path(root_dir)
        self._uploader_factory = uploader_factory
        self._downloader = downloader
        self._fetcher = fetcher
        self._playlist_fetcher = playlist_fetcher
        self._git_puller = git_puller
        self._git_pusher = git_pusher
        self._clock = clock
        self._poll_interval_sec = poll_interval_sec
        self._series_retry_interval_sec = series_retry_interval_sec
        self._moderation_poll_interval_sec = moderation_poll_interval_sec
        self._history_sync_interval_sec = history_sync_interval_sec
        self._initial_update_check_delay_sec = float(initial_update_check_delay_sec)
        self._update_check_interval_sec = float(update_check_interval_sec)
        self._cloud_sync_interval_sec = float(cloud_sync_interval_sec)
        self._yandex_client: Any = (
            yandex_sync_client if yandex_sync_client is not None else YandexDiskSyncClient()
        )
        self._worker_started_monotonic: float = time.monotonic()
        self._last_series_check_monotonic: float = 0.0
        self._last_moderation_check_monotonic: float = 0.0
        self._last_history_sync_monotonic: float = 0.0
        self._last_update_check_monotonic: float = 0.0
        self._last_cloud_sync_monotonic: float = 0.0
        self._initial_history_sync_done: bool = False
        self._initial_cloud_sync_done: bool = False

        self._data_dir_lock = threading.RLock()
        self._profile_lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._update_lock = threading.Lock()
        self._cloud_lock = threading.Lock()
        self._cloud_auth_epoch: int = 0
        self._pkce_session: PkceSession | None = None
        self._cloud_last_result: YandexSyncResult | None = None
        self._last_update_check: UpdateCheckResult | None = None
        self._last_update_check_repo: str | None = None
        self._update_in_progress: bool = False
        self._update_op_kind: str | None = None
        self._update_op_progress_pct: float = 0.0
        self._update_op_message: str = ""
        self._subscribers: list[queue.Queue[dict[str, Any] | None]] = []
        self._listeners: list[Callable[[WorkerSnapshot], None]] = []
        self._cmd_queue: queue.Queue[tuple[str, str | None]] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()

        cfg = load_config(self.root_dir)
        self.history = HistoryStore(cfg.history_path)
        self.queue_store = QueueStore(cfg.queue_path)
        self.playlist_store = PlaylistStore(cfg.playlists_path)
        initial_cloud_tokens = YandexTokenStore(cfg.profile_dir).load()
        initial_cloud_state = self._yandex_client.load_sync_state(cfg.profile_dir)
        self._snapshot = WorkerSnapshot(
            daily_limit=cfg.daily_limit,
            schedule_enabled=cfg.schedule_enabled,
            schedule_time=cfg.schedule_time,
            cloud_sync_enabled=initial_cloud_tokens is not None,
            cloud_sync_status=None if initial_cloud_tokens is not None else "disabled",
            cloud_sync_login=initial_cloud_tokens.login if initial_cloud_tokens is not None else None,
            cloud_sync_last_at=(
                initial_cloud_state.get("last_synced_at")
                if initial_cloud_tokens is not None
                else None
            ),
        )
        self._refresh_schedule_counters(cfg)

    def _compute_next_scheduled_label(self, cfg: AppConfig, today_count: int, now: datetime) -> str | None:
        if not cfg.schedule_enabled:
            return None
        target_h, target_m = _parse_hhmm(cfg.schedule_time)
        hhmm = f"{target_h:02d}:{target_m:02d}"
        if today_count >= cfg.daily_limit:
            tomorrow = (now + timedelta(days=1)).date().isoformat()
            return f"Завтра ({tomorrow}) в {hhmm}"
        if (now.hour, now.minute) < (target_h, target_m):
            return f"Сегодня в {hhmm}"
        if cfg.catch_up_enabled:
            return f"Ожидает свободного слота (назначено на {hhmm})"
        tomorrow = (now + timedelta(days=1)).date().isoformat()
        return f"Завтра ({tomorrow}) в {hhmm}"

    def _refresh_schedule_counters(self, cfg: AppConfig | None = None) -> WorkerSnapshot:
        active_cfg = cfg or load_config(self.root_dir)
        now = self._clock()
        h_store = HistoryStore(active_cfg.history_path)
        today_count = h_store.count_scheduled_batches_on_date(
            now.date().isoformat(),
            tz_info=now.tzinfo,
        )
        next_label = self._compute_next_scheduled_label(active_cfg, today_count, now)
        return self._update_snapshot(
            today_scheduled_count=today_count,
            daily_limit=active_cfg.daily_limit,
            schedule_enabled=active_cfg.schedule_enabled,
            schedule_time=active_cfg.schedule_time,
            next_scheduled_at=next_label,
        )

    def _update_snapshot(self, **changes: Any) -> WorkerSnapshot:
        with self._state_lock:
            for key, value in changes.items():
                if hasattr(self._snapshot, key):
                    setattr(self._snapshot, key, value)
            snap_copy = WorkerSnapshot(**asdict(self._snapshot))
            subs = list(self._subscribers)
            listeners = list(self._listeners)

        payload = asdict(snap_copy)
        for sub_q in subs:
            try:
                sub_q.put_nowait(payload)
            except queue.Full:
                try:
                    sub_q.get_nowait()
                    sub_q.put_nowait(payload)
                except (queue.Empty, queue.Full):
                    pass

        for listener in listeners:
            try:
                listener(snap_copy)
            except Exception:
                pass

        return snap_copy

    def get_snapshot(self) -> WorkerSnapshot:
        """Возвращает потокобезопасную копию состояния воркера."""
        cfg = load_config(self.root_dir)
        now = self._clock()
        today_count = HistoryStore(cfg.history_path).count_scheduled_batches_on_date(
            now.date().isoformat(),
            tz_info=now.tzinfo,
        )
        next_label = self._compute_next_scheduled_label(cfg, today_count, now)
        with self._state_lock:
            self._snapshot.today_scheduled_count = today_count
            self._snapshot.daily_limit = cfg.daily_limit
            self._snapshot.schedule_enabled = cfg.schedule_enabled
            self._snapshot.schedule_time = cfg.schedule_time
            self._snapshot.next_scheduled_at = next_label
            return WorkerSnapshot(**asdict(self._snapshot))

    def subscribe(self) -> queue.Queue[dict[str, Any] | None]:
        """Создаёт очередь SSE-событий изменения состояния воркера."""
        sub_q: queue.Queue[dict[str, Any] | None] = queue.Queue(maxsize=64)
        with self._state_lock:
            self._subscribers.append(sub_q)
            initial = asdict(self._snapshot)
        sub_q.put_nowait(initial)
        return sub_q

    def unsubscribe(self, sub_q: queue.Queue[dict[str, Any] | None]) -> None:
        with self._state_lock:
            if sub_q in self._subscribers:
                self._subscribers.remove(sub_q)

    def add_state_listener(self, callback: Callable[[WorkerSnapshot], None]) -> None:
        with self._state_lock:
            self._listeners.append(callback)

    def start(self) -> None:
        """Запускает фоновый рабочий поток очереди и планировщика."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="yt2rutube-worker",
            daemon=True,
        )
        self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        """Останавливает фоновый рабочий поток и немедленно пробуждает всех SSE-подписчиков."""
        self._stop_event.set()
        self._cmd_queue.put(("stop", None))
        with self._state_lock:
            subs = list(self._subscribers)
        for sub_q in subs:
            for _ in range(3):
                while True:
                    try:
                        sub_q.get_nowait()
                    except queue.Empty:
                        break
                try:
                    sub_q.put_nowait(None)
                    break
                except (queue.Empty, queue.Full):
                    continue
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def enqueue_run_now(self, item_id: str | None = None) -> None:
        """Ставит в фоновую очередь ручной запуск конкретной карточки или всех ожидающих."""
        self._cmd_queue.put(("run_now", item_id))

    def enqueue_next_slot_now(self) -> None:
        """Запускает один следующий слот из очереди или активного YouTube-плейлиста."""
        self._cmd_queue.put(("run_next_slot", None))

    def _run_loop(self) -> None:
        self._worker_started_monotonic = time.monotonic()
        if not self._initial_cloud_sync_done and not self._stop_event.is_set():
            self._initial_cloud_sync_done = True
            try:
                self.sync_yandex_background(force=True)
            except Exception as exc:
                logger.warning("Ошибка стартовой синхронизации с Яндекс Диском: %s", exc)

        if not self._initial_history_sync_done and not self._stop_event.is_set():
            self._initial_history_sync_done = True
            try:
                boot_cfg = load_config(self.root_dir)
                if boot_cfg.upload_engine != "browser":
                    self.refresh_pending_moderation(force=True)
                    self.sync_history_with_rutube(force=False)
            except Exception as exc:
                logger.warning("Ошибка стартовой сверки статусов RUTUBE: %s", exc)

        while not self._stop_event.is_set():
            try:
                cmd, arg = self._cmd_queue.get(timeout=self._poll_interval_sec)
            except queue.Empty:
                try:
                    self.sync_yandex_background(force=False)
                except Exception as exc:
                    logger.warning("Ошибка фоновой синхронизации с Яндекс Диском: %s", exc)
                try:
                    self.refresh_pending_moderation()
                except Exception as exc:
                    self._update_snapshot(message=f"Ошибка проверки обработки и модерации: {exc}")
                try:
                    self.sync_history_with_rutube()
                except Exception as exc:
                    logger.warning("Ошибка фоновой сверки истории с RUTUBE: %s", exc)
                try:
                    self.tick_schedule()
                except Exception as exc:
                    self._update_snapshot(message=f"Ошибка планировщика: {exc}")
                try:
                    self._maybe_run_background_update_check()
                except Exception as exc:
                    logger.warning("Ошибка фоновой проверки обновлений: %s", exc)
                continue

            if cmd == "stop":
                break
            if cmd == "run_now":
                try:
                    self.run_manual(arg, ignore_missing=True)
                except Exception as exc:
                    self._update_snapshot(state="idle", stage="", message=f"Ошибка запуска: {exc}")
            elif cmd == "run_next_slot":
                try:
                    self.run_next_slot_manual()
                except Exception as exc:
                    self._update_snapshot(state="idle", stage="", message=f"Ошибка запуска слота: {exc}")

    def open_rutube_login(self, blocking: bool = False) -> None:
        """Открывает окно браузера с профилем .profile/ для входа или прохождения капчи."""
        if not self._profile_lock.acquire(blocking=False):
            raise ProfileBusyError("Профиль браузера сейчас занят активной загрузкой.")

        def _do_login() -> None:
            uploader: Any = None
            try:
                cfg = load_config(self.root_dir)
                uploader = self._uploader_factory(cfg)
                self._update_snapshot(
                    stage="login",
                    message="Открыто окно браузера для входа в Студию RUTUBE",
                )
                uploader.login()
                check_fn = getattr(uploader, "check_auth_status", None)
                if callable(check_fn):
                    res = check_fn()
                    is_auth = bool(res.get("authorized"))
                else:
                    is_auth = True
                new_state = "idle" if is_auth else "paused_auth"
                msg = (
                    "Авторизация в Студии RUTUBE подтверждена"
                    if is_auth
                    else "Авторизация в Студии RUTUBE всё ещё требуется"
                )
                self._update_snapshot(state=new_state, stage="", authorized=is_auth, message=msg)
            finally:
                _close_uploader(uploader)
                self._profile_lock.release()

        if blocking:
            _do_login()
        else:
            threading.Thread(target=_do_login, name="yt2rutube-login", daemon=True).start()

    def check_auth_now(self) -> dict[str, Any]:
        """Проверяет статус сессии Студии RUTUBE под блокировкой профиля."""
        if not self._profile_lock.acquire(blocking=False):
            raise ProfileBusyError("Профиль браузера сейчас занят активной задачей.")
        uploader: Any = None
        try:
            cfg = load_config(self.root_dir)
            uploader = self._uploader_factory(cfg)
            self._update_snapshot(stage="auth_check", message="Проверка сессии Студии RUTUBE...")
            res = uploader.check_auth_status()
            is_auth = bool(res.get("authorized"))
            current = self.get_snapshot().state
            next_state = "idle" if (is_auth and current == "paused_auth") else current
            self._update_snapshot(
                state=next_state,
                stage="",
                authorized=is_auth,
                message="Сессия RUTUBE активна" if is_auth else (res.get("reason") or "Требуется вход"),
            )
            return res
        except Exception as exc:
            self._update_snapshot(stage="", message=f"Ошибка проверки сессии RUTUBE: {exc}")
            raise
        finally:
            _close_uploader(uploader)
            self._profile_lock.release()

    def reload_data_dir(
        self,
        new_data_dir: str | None,
        copy_missing: bool = True,
    ) -> dict[str, Any]:
        """Безопасно переключает папку базы данных (data_dir) с переносом недостающих JSON-файлов."""
        busy_msg = "Нельзя менять папку базы данных во время активной загрузки или проверки."
        if self.get_snapshot().state == "running":
            raise ProfileBusyError(busy_msg)
        if not self._data_dir_lock.acquire(blocking=False):
            raise ProfileBusyError(busy_msg)

        try:
            if not self._profile_lock.acquire(blocking=False):
                raise ProfileBusyError(busy_msg)

            try:
                if self.get_snapshot().state == "running":
                    raise ProfileBusyError(busy_msg)

                old_cfg = load_config(self.root_dir)
                old_data_dir = old_cfg.data_dir

                clean_override: str | None = None
                raw_path = "" if new_data_dir is None else str(new_data_dir).strip()
                if raw_path:
                    if "\x00" in raw_path:
                        raise ValueError("Путь к папке базы данных содержит недопустимые символы.")
                    candidate = Path(raw_path).expanduser()
                    if candidate.exists() and not candidate.is_dir():
                        raise ValueError(
                            f"Указанный путь является файлом, а не папкой: {candidate}"
                        )
                    try:
                        candidate.mkdir(parents=True, exist_ok=True)
                        resolved_target = candidate.resolve()
                    except OSError as exc:
                        raise ValueError(
                            f"Не удалось открыть или создать папку базы данных '{candidate}': {exc}"
                        ) from exc

                    if resolved_target != old_cfg.app_data_dir.resolve():
                        clean_override = str(resolved_target)
                else:
                    resolved_target = old_cfg.app_data_dir.resolve()

                _verify_dir_writable(resolved_target)
                _validate_existing_data_files(resolved_target)

                migration: dict[str, str] = {}
                if copy_missing:
                    try:
                        migration = migrate_data_dir(
                            old_data_dir,
                            resolved_target,
                            copy_missing_only=True,
                        )
                    except OSError as exc:
                        raise ValueError(
                            f"Не удалось перенести файлы базы данных в '{resolved_target}': {exc}"
                        ) from exc

                new_cfg = save_config_overrides(self.root_dir, {"data_dir_override": clean_override})
                self.history = HistoryStore(new_cfg.history_path)
                self.queue_store = QueueStore(new_cfg.queue_path)
                self.playlist_store = PlaylistStore(new_cfg.playlists_path)

                self._last_moderation_check_monotonic = 0.0
                self._last_series_check_monotonic = 0.0
                self._last_history_sync_monotonic = 0.0
                if resolved_target != old_data_dir.resolve():
                    self._yandex_client.clear_sync_state(new_cfg.profile_dir)
                with self._cloud_lock:
                    self._last_cloud_sync_monotonic = 0.0

                git_available = is_git_repo(new_cfg.data_dir)
                current_state = self.get_snapshot().state
                next_state = "idle" if current_state == "git_conflict" else current_state
                self._update_snapshot(
                    state=next_state,
                    last_git_status=None,
                    message="Папка базы данных обновлена",
                )
                self._refresh_schedule_counters(new_cfg)

                return {
                    "data_dir": str(new_cfg.data_dir),
                    "data_dir_override": new_cfg.data_dir_override,
                    "git_sync_available": git_available,
                    "migration": migration,
                }
            finally:
                self._profile_lock.release()
        finally:
            self._data_dir_lock.release()

    def sync_git_now(self) -> GitSyncResult:
        """Выполняет безопасный git pull --ff-only и обновляет статус синхронизации."""
        with self._data_dir_lock:
            return self._sync_git_now_locked()

    def _sync_git_now_locked(self) -> GitSyncResult:
        cfg = load_config(self.root_dir)
        if self._git_puller is pull_ff_only and not is_git_repo(cfg.data_dir):
            res = GitSyncResult(
                status="not_a_repo",
                committed=False,
                pushed=False,
                commit_hash=None,
                message="Папка базы не подключена к Git",
            )
            current = self.get_snapshot().state
            next_state = "idle" if current == "git_conflict" else current
            self._update_snapshot(
                state=next_state,
                last_git_status=None,
            )
            return res

        tracked = _existing_tracked_paths(cfg)
        res = self._git_puller(cfg.data_dir, tracked)
        if res.status == "dirty":
            # Если остались собственные незакоммиченные данные очереди/истории, фиксируем их перед pull
            self._sync_data_to_git(cfg, "chore(queue): синхронизация локальных данных")
            res = self._git_puller(cfg.data_dir, tracked)

        if res.status in {"diverged", "dirty"}:
            self._update_snapshot(
                state="git_conflict",
                last_git_status=res.status,
                message=res.message,
            )
        else:
            current = self.get_snapshot().state
            next_state = "idle" if current == "git_conflict" else current
            self._update_snapshot(
                state=next_state,
                last_git_status=None if res.status == "not_a_repo" else res.status,
                message=res.message,
            )
            self._refresh_schedule_counters(cfg)
        return res

    def _sync_data_to_git(self, cfg: AppConfig, commit_msg: str) -> GitSyncResult:
        if self._git_pusher is sync_files and not is_git_repo(cfg.data_dir):
            return GitSyncResult(
                status="not_a_repo",
                committed=False,
                pushed=False,
                commit_hash=None,
                message="Папка базы не подключена к Git",
            )
        paths = _existing_tracked_paths(cfg)
        if not paths:
            return GitSyncResult(
                status="noop",
                committed=False,
                pushed=False,
                commit_hash=None,
                message="Нет файлов данных для синхронизации",
            )
        self._update_snapshot(stage="git_push", message="Синхронизация истории и очереди с GitHub...")
        res = self._git_pusher(
            repo_dir=cfg.data_dir,
            paths=paths,
            message=commit_msg,
            push=True,
        )
        self._update_snapshot(
            last_git_status=None if res.status == "not_a_repo" else res.status
        )
        return res

    def _sync_backends(self, cfg: AppConfig, commit_msg: str) -> GitSyncResult:
        """Синхронизирует изменения базы в Git (если подключён) и на Яндекс Диск (если подключён)."""
        git_res = self._sync_data_to_git(cfg, commit_msg)
        if YandexTokenStore(cfg.profile_dir).is_configured():
            try:
                self._sync_yandex_locked(cfg, update_stores=True)
            except Exception as exc:
                logger.warning("Ошибка синхронизации с Яндекс Диском после обновления базы: %s", exc)
        return git_res

    def record_cloud_deletion(self, kind: str, obj_id: str) -> None:
        """Фиксирует маркер удаления (tombstone), если подключена синхронизация с Яндекс Диском."""
        cfg = load_config(self.root_dir)
        if not YandexTokenStore(cfg.profile_dir).is_configured():
            return
        try:
            TombstoneStore(cfg.profile_dir).record_deletion(kind, obj_id)
        except Exception as exc:
            logger.warning("Не удалось записать маркер удаления %s/%s: %s", kind, obj_id, exc)

    def _is_pkce_active(self, session: PkceSession | None) -> bool:
        if session is None:
            return False
        exp = _parse_iso_utc(session.expires_at)
        if exp is None:
            return False
        return exp > datetime.now(timezone.utc)

    def get_yandex_disk_status(self) -> dict[str, Any]:
        """Возвращает текущее состояние облачной синхронизации через Яндекс Диск (без сетевых вызовов)."""
        cfg = load_config(self.root_dir)
        tokens = YandexTokenStore(cfg.profile_dir).load()
        sync_state = self._yandex_client.load_sync_state(cfg.profile_dir)
        with self._cloud_lock:
            last_res = self._cloud_last_result
            pkce_active = self._is_pkce_active(self._pkce_session)

        enabled = tokens is not None
        if not enabled:
            return {
                "enabled": False,
                "status": "disabled",
                "login": None,
                "display_name": None,
                "last_synced_at": None,
                "message": "",
                "pulled": [],
                "pushed": [],
                "auth_pending": pkce_active,
            }

        status_val = last_res.status if last_res is not None else None
        login_val = (last_res.login if last_res and last_res.login else tokens.login)
        last_at = (
            last_res.synced_at
            if (last_res is not None and last_res.synced_at)
            else sync_state.get("last_synced_at")
        )
        return {
            "enabled": True,
            "status": status_val,
            "login": login_val,
            "display_name": tokens.display_name or login_val,
            "last_synced_at": last_at,
            "message": last_res.message if last_res is not None else "",
            "pulled": list(last_res.pulled) if last_res is not None else [],
            "pushed": list(last_res.pushed) if last_res is not None else [],
            "auth_pending": pkce_active,
        }

    def start_yandex_disk_auth(self) -> dict[str, Any]:
        """Создаёт OAuth 2.0 PKCE-сессию (без client_secret) и возвращает ссылку авторизации."""
        cfg = load_config(self.root_dir)
        client_id = cfg.yandex_client_id or DEFAULT_YANDEX_CLIENT_ID
        session = create_pkce_session(client_id=client_id)
        with self._cloud_lock:
            self._pkce_session = session
        return {
            "auth_url": session.auth_url,
            "expires_in_sec": PKCE_TTL_SEC,
        }

    def _sync_yandex_locked(
        self,
        cfg: AppConfig,
        *,
        client: Any | None = None,
        update_stores: bool = True,
    ) -> YandexSyncResult:
        """Выполняет синхронизацию с Яндекс Диском под уже удерживаемым _data_dir_lock."""
        with self._cloud_lock:
            start_epoch = self._cloud_auth_epoch

        res: YandexSyncResult = self._yandex_client.sync_all(cfg, client=client)
        now_mono = time.monotonic()

        with self._cloud_lock:
            epoch_changed = self._cloud_auth_epoch != start_epoch
        still_configured = YandexTokenStore(cfg.profile_dir).is_configured()
        if epoch_changed or not still_configured:
            if not still_configured:
                self._yandex_client.clear_sync_state(cfg.profile_dir)
            return YandexSyncResult(
                status="disabled",
                pulled=[],
                pushed=[],
                login=None,
                synced_at=None,
                message="Яндекс Диск отключён",
            )

        with self._cloud_lock:
            if self._cloud_auth_epoch != start_epoch:
                if not YandexTokenStore(cfg.profile_dir).is_configured():
                    self._yandex_client.clear_sync_state(cfg.profile_dir)
                return YandexSyncResult(
                    status="disabled",
                    pulled=[],
                    pushed=[],
                    login=None,
                    synced_at=None,
                    message="Яндекс Диск отключён",
                )
            self._cloud_last_result = res
            self._last_cloud_sync_monotonic = now_mono

        if res.status == "disabled":
            self._update_snapshot(
                cloud_sync_enabled=False,
                cloud_sync_status="disabled",
                cloud_sync_login=None,
                cloud_sync_last_at=None,
                cloud_sync_message="",
            )
        else:
            sync_state = self._yandex_client.load_sync_state(cfg.profile_dir)
            effective_last_at = res.synced_at or sync_state.get("last_synced_at")
            self._update_snapshot(
                cloud_sync_enabled=True,
                cloud_sync_status=res.status,
                cloud_sync_login=res.login,
                cloud_sync_last_at=effective_last_at,
                cloud_sync_message=res.message,
            )
            # Повторная проверка после обновления снапшота на случай параллельного disconnect
            with self._cloud_lock:
                post_epoch_changed = self._cloud_auth_epoch != start_epoch
            if post_epoch_changed and not YandexTokenStore(cfg.profile_dir).is_configured():
                self._yandex_client.clear_sync_state(cfg.profile_dir)
                self._update_snapshot(
                    cloud_sync_enabled=False,
                    cloud_sync_status="disabled",
                    cloud_sync_login=None,
                    cloud_sync_last_at=None,
                    cloud_sync_message="",
                )
                return YandexSyncResult(
                    status="disabled",
                    pulled=[],
                    pushed=[],
                    login=None,
                    synced_at=None,
                    message="Яндекс Диск отключён",
                )

        if res.pulled and update_stores:
            self.history = HistoryStore(cfg.history_path)
            self.queue_store = QueueStore(cfg.queue_path)
            self.playlist_store = PlaylistStore(cfg.playlists_path)
            self._refresh_schedule_counters(cfg)
        return res

    def complete_yandex_disk_auth(
        self,
        code: str,
        client: Any | None = None,
    ) -> dict[str, Any]:
        """Завершает подключение Яндекс Диска: обменивает PKCE-код, сохраняет токен и делает первую синхронизацию."""
        clean_code = (code or "").strip()
        if not clean_code:
            raise ValueError("Введите код подтверждения Яндекса.")

        with self._cloud_lock:
            session = self._pkce_session
            if not self._is_pkce_active(session):
                self._pkce_session = None
                session = None

        if session is None:
            raise ValueError(
                "Сессия подключения Яндекс Диска не найдена или истекла. Нажмите «Подключить Яндекс Диск» снова."
            )

        busy_msg = "Нельзя подключать Яндекс Диск во время активной загрузки или синхронизации."
        if self.get_snapshot().state == "running":
            raise ProfileBusyError(busy_msg)
        if not self._data_dir_lock.acquire(blocking=False):
            raise ProfileBusyError(busy_msg)

        try:
            if self.get_snapshot().state == "running":
                raise ProfileBusyError(busy_msg)

            cfg = load_config(self.root_dir)
            tokens = exchange_code_for_token(
                clean_code,
                session.code_verifier,
                client_id=session.client_id,
                client=client,
            )
            info = get_disk_info(tokens.access_token, client=client)
            tokens.login = info.get("login")
            tokens.display_name = info.get("display_name")
            YandexTokenStore(cfg.profile_dir).save(tokens)

            with self._cloud_lock:
                self._cloud_auth_epoch += 1
                self._pkce_session = None

            sync_res = self._sync_yandex_locked(cfg, client=client, update_stores=True)
            return {
                "cloud_sync": self.get_yandex_disk_status(),
                "sync": asdict(sync_res),
                "worker": asdict(self.get_snapshot()),
            }
        finally:
            self._data_dir_lock.release()

    def sync_yandex_disk_now(self, client: Any | None = None) -> dict[str, Any]:
        """Выполняет немедленную ручную синхронизацию базы с Яндекс Диском."""
        busy_msg = "Нельзя запускать синхронизацию с Яндекс Диском во время активной загрузки."
        if self.get_snapshot().state == "running":
            raise ProfileBusyError(busy_msg)
        if not self._data_dir_lock.acquire(blocking=False):
            raise ProfileBusyError(busy_msg)

        try:
            if self.get_snapshot().state == "running":
                raise ProfileBusyError(busy_msg)
            cfg = load_config(self.root_dir)
            res = self._sync_yandex_locked(cfg, client=client, update_stores=True)
            return {
                "cloud_sync": self.get_yandex_disk_status(),
                "sync": asdict(res),
                "worker": asdict(self.get_snapshot()),
            }
        finally:
            self._data_dir_lock.release()

    def sync_yandex_background(
        self,
        *,
        force: bool = False,
        client: Any | None = None,
    ) -> YandexSyncResult | None:
        """Тихая фоновая синхронизация с Яндекс Диском (без исключений и без блокировки воркера)."""
        if self.get_snapshot().state == "running":
            return None

        cfg = load_config(self.root_dir)
        if not YandexTokenStore(cfg.profile_dir).is_configured():
            return None

        now_mono = time.monotonic()
        with self._cloud_lock:
            last_mono = self._last_cloud_sync_monotonic
        if not force and last_mono > 0 and (now_mono - last_mono) < self._cloud_sync_interval_sec:
            return None

        if not self._data_dir_lock.acquire(blocking=False):
            return None

        try:
            if self.get_snapshot().state == "running":
                return None
            active_cfg = load_config(self.root_dir)
            return self._sync_yandex_locked(active_cfg, client=client, update_stores=True)
        except Exception as exc:
            logger.warning("Тихая синхронизация с Яндекс Диском завершилась ошибкой: %s", exc)
            return None
        finally:
            self._data_dir_lock.release()

    def disconnect_yandex_disk(self) -> dict[str, Any]:
        """Отключает Яндекс Диск на этом ПК, удаляя локальные токены и кэш md5 (файлы базы не трогает)."""
        cfg = load_config(self.root_dir)
        with self._cloud_lock:
            self._cloud_auth_epoch += 1
            self._pkce_session = None
            self._cloud_last_result = None
            self._last_cloud_sync_monotonic = 0.0
        YandexTokenStore(cfg.profile_dir).clear()
        self._yandex_client.clear_sync_state(cfg.profile_dir)
        self._update_snapshot(
            cloud_sync_enabled=False,
            cloud_sync_status="disabled",
            cloud_sync_login=None,
            cloud_sync_last_at=None,
            cloud_sync_message="",
        )
        return {
            "disconnected": True,
            "cloud_sync": self.get_yandex_disk_status(),
            "worker": asdict(self.get_snapshot()),
        }

    def process_item(self, item_id: str, trigger: str = "manual") -> QueueItem:
        """Выполняет одну карточку очереди (одиночный ролик или весь сериал)."""
        with self._data_dir_lock:
            return self._process_item_locked(item_id, trigger=trigger)

    def _process_item_locked(self, item_id: str, trigger: str = "manual") -> QueueItem:
        if not self._profile_lock.acquire(blocking=False):
            raise ProfileBusyError("Профиль браузера сейчас занят другой задачей.")

        uploader: Any = None
        try:
            cfg = load_config(self.root_dir)
            q_store = QueueStore(cfg.queue_path)
            h_store = HistoryStore(cfg.history_path)
            uploader = self._uploader_factory(cfg)

            item = q_store.get_item(item_id)
            if item is None:
                raise KeyError(f"Задача '{item_id}' не найдена в очереди.")

            q_store.set_item_status(item.id, "running")
            self._update_snapshot(
                state="running",
                current_item_id=item.id,
                current_video_id=None,
                stage="starting",
                progress_pct=0.0,
                message=f"Старт задачи: {item.series_title or item.videos[0].title}",
            )

            playlist_url = item.rutube_playlist_url
            try:
                if item.kind == "series" and not playlist_url:
                    series_name = item.series_title or item.videos[0].title
                    self._update_snapshot(
                        stage="playlist_create",
                        message=f"Создание плейлиста-сериала «{series_name}»...",
                    )
                    playlist_url = uploader.create_series_playlist(series_name)
                    item = q_store.set_item_playlist_url(item.id, playlist_url)

                total_videos = max(1, len(item.videos))
                for idx, video in enumerate(item.videos, start=1):
                    if video.status in ACTIVE_PUBLISHED_STATUSES:
                        continue
                    if h_store.is_published(video.youtube_id):
                        existing = h_store.get(video.youtube_id)
                        q_store.mark_video_status(
                            item.id,
                            video.youtube_id,
                            status=existing.status if existing else "published",
                            rutube_url=existing.rutube_url if existing else None,
                        )
                        continue

                    q_store.mark_video_status(item.id, video.youtube_id, status="running")
                    prefix = f"[{idx}/{total_videos}] " if total_videos > 1 else ""
                    self._update_snapshot(
                        current_video_id=video.youtube_id,
                        stage="downloading",
                        progress_pct=0.0,
                        message=f"{prefix}Скачивание: {video.title}",
                    )

                    downloaded: DownloadedVideo | None = None
                    try:
                        meta_stub = VideoMetadata(
                            youtube_id=video.youtube_id,
                            youtube_url=video.youtube_url,
                            title=video.title,
                            description=video.description,
                            youtube_categories=[],
                            tags=[],
                            duration_sec=video.duration_sec,
                            thumbnail_url=video.thumbnail_url,
                        )
                        downloaded = self._downloader(
                            video.youtube_url,
                            cfg,
                            metadata=meta_stub,
                            on_progress=lambda pct, _line, p=prefix, t=video.title: self._update_snapshot(
                                stage="downloading",
                                progress_pct=pct,
                                message=f"{p}Скачивание ({pct:.0f}%): {t}",
                            ),
                        )

                        self._update_snapshot(
                            stage="uploading",
                            progress_pct=0.0,
                            message=f"{prefix}Публикация в RUTUBE: {video.title}",
                        )

                        def _on_upload_progress(
                            pct: float,
                            detail: str = "",
                            p: str = prefix,
                            t: str = video.title,
                        ) -> None:
                            clamped = max(0.0, min(100.0, float(pct)))
                            if detail and "откат" in detail.lower():
                                msg = f"{p}{detail}: {t}"
                            else:
                                msg = f"{p}Публикация в RUTUBE ({clamped:.0f}%): {t}"
                            self._update_snapshot(
                                stage="uploading",
                                progress_pct=clamped,
                                message=msg,
                            )

                        upload_res = _call_upload_video(
                            uploader,
                            downloaded,
                            category=video.category,
                            draft=False,
                            playlist_title=item.series_title if item.kind == "series" else None,
                            playlist_url=playlist_url if item.kind == "series" else None,
                            title_override=video.title,
                            description_override=video.description,
                            on_progress=_on_upload_progress,
                        )
                    finally:
                        if downloaded is not None:
                            shutil.rmtree(downloaded.work_dir, ignore_errors=True)

                    actual_status, actual_pct, actual_reason = _probe_uploaded_status(
                        uploader,
                        upload_res.rutube_url,
                        upload_res.status,
                    )
                    now_utc = self._clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                    h_error = (
                        actual_reason if actual_status in {"rejected", "deleted", "failed"} else None
                    )
                    h_store.record(
                        HistoryEntry(
                            youtube_id=video.youtube_id,
                            youtube_url=video.youtube_url,
                            title=video.title,
                            category=video.category,
                            status=actual_status,
                            rutube_url=upload_res.rutube_url,
                            uploaded_at=now_utc,
                            error=h_error,
                            playlist_url=playlist_url,
                            batch_id=item.id,
                            trigger=trigger,
                        )
                    )
                    q_video_status = "failed" if actual_status == "deleted" else actual_status
                    q_store.mark_video_status(
                        item.id,
                        video.youtube_id,
                        status=q_video_status,
                        rutube_url=upload_res.rutube_url,
                        error=h_error,
                        processing_pct=actual_pct,
                    )
                    self._update_snapshot(authorized=True)

                item = q_store.get_item(item.id) or item
                all_videos_published = bool(item.videos) and all(
                    v.status == "published" for v in item.videos
                )

                series_ready = True
                if item.kind == "series" and playlist_url and all_videos_published:
                    self._update_snapshot(
                        stage="playlist_create",
                        message="Проверка модерации и включение режима «Сериал» на RUTUBE...",
                    )
                    series_ready = _call_enable_series(
                        uploader,
                        playlist_url,
                        expected_videos=len(item.videos),
                    )

            except AuthRequiredError as exc:
                cur_vid = self.get_snapshot().current_video_id
                if cur_vid:
                    q_store.mark_video_status(
                        item.id,
                        cur_vid,
                        status="paused_auth",
                        error=str(exc),
                    )
                paused_item = q_store.set_item_status(item.id, "paused_auth")
                self._sync_backends(
                    cfg,
                    f"chore(queue): пауза авторизации на задаче {item.id}",
                )
                self._update_snapshot(
                    state="paused_auth",
                    current_item_id=item.id,
                    stage="",
                    authorized=False,
                    message=str(exc),
                )
                self._refresh_schedule_counters(cfg)
                return paused_item

            except (DownloadError, UploadError, ValueError) as exc:
                cur_vid = self.get_snapshot().current_video_id
                now_utc = self._clock().astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if cur_vid:
                    cur_video_obj = next((v for v in item.videos if v.youtube_id == cur_vid), None)
                    q_store.mark_video_status(
                        item.id,
                        cur_vid,
                        status="failed",
                        error=str(exc),
                    )
                    if cur_video_obj is not None:
                        h_store.record(
                            HistoryEntry(
                                youtube_id=cur_video_obj.youtube_id,
                                youtube_url=cur_video_obj.youtube_url,
                                title=cur_video_obj.title,
                                category=cur_video_obj.category,
                                status="failed",
                                rutube_url=None,
                                uploaded_at=now_utc,
                                error=str(exc),
                                playlist_url=playlist_url,
                                batch_id=item.id,
                                trigger=trigger,
                            )
                        )
                failed_item = q_store.set_item_status(item.id, "failed")
                self._sync_backends(
                    cfg,
                    f"chore(queue): ошибка задачи {item.id}",
                )
                self._update_snapshot(
                    state="idle",
                    current_item_id=None,
                    current_video_id=None,
                    stage="",
                    message=f"Ошибка публикации: {exc}",
                )
                self._refresh_schedule_counters(cfg)
                return failed_item

            if item.kind == "single":
                v0 = item.videos[0]
                if v0.status in _LIVE_VIDEO_STATUSES:
                    waiting_item = q_store.set_item_status(item.id, v0.status)
                    self._sync_backends(
                        cfg,
                        f"chore(queue): видео на этапе {v0.status} ({item.id})",
                    )
                    stage_ru = "обработка" if v0.status == "processing" else "модерация"
                    self._update_snapshot(
                        state="idle",
                        current_item_id=None,
                        current_video_id=None,
                        stage="",
                        progress_pct=100.0,
                        message=f"Видео загружено, идёт {stage_ru} на RUTUBE: {v0.title}",
                    )
                    self._refresh_schedule_counters(cfg)
                    return waiting_item

                if v0.status in {"rejected", "failed", "draft"}:
                    card_st = "rejected" if v0.status == "rejected" else "failed"
                    card_st_ru = "отклонено модерацией" if card_st == "rejected" else "ошибка"
                    stopped_item = q_store.set_item_status(item.id, card_st)
                    self._sync_backends(
                        cfg,
                        f"chore(queue): видео остановлено со статусом {card_st} ({item.id})",
                    )
                    self._update_snapshot(
                        state="idle",
                        current_item_id=None,
                        current_video_id=None,
                        stage="",
                        progress_pct=100.0,
                        message=v0.error or f"Видео остановлено ({card_st_ru}): {v0.title}",
                    )
                    self._refresh_schedule_counters(cfg)
                    return stopped_item

            if item.kind == "series":
                agg_status = _compute_series_card_status(item.videos)
                if agg_status in _LIVE_VIDEO_STATUSES:
                    waiting_item = q_store.set_item_status(item.id, agg_status)
                    self._sync_backends(
                        cfg,
                        f"chore(queue): серии на этапе {agg_status} ({item.id})",
                    )
                    stage_ru = "обработка" if agg_status == "processing" else "модерация"
                    self._update_snapshot(
                        state="idle",
                        current_item_id=None,
                        current_video_id=None,
                        stage="",
                        progress_pct=100.0,
                        message=(
                            f"Серии загружены, идёт {stage_ru} на RUTUBE: "
                            f"{waiting_item.series_title or waiting_item.id}"
                        ),
                    )
                    self._refresh_schedule_counters(cfg)
                    return waiting_item

                if agg_status in {"rejected", "failed"}:
                    stopped_item = q_store.set_item_status(item.id, agg_status)
                    self._sync_backends(
                        cfg,
                        f"chore(queue): сериал остановлен со статусом {agg_status} ({item.id})",
                    )
                    self._update_snapshot(
                        state="idle",
                        current_item_id=None,
                        current_video_id=None,
                        stage="",
                        progress_pct=100.0,
                        message=(
                            f"Некоторые серии отклонены или завершились ошибкой: "
                            f"{stopped_item.series_title or stopped_item.id}"
                        ),
                    )
                    self._refresh_schedule_counters(cfg)
                    return stopped_item

                if not series_ready:
                    waiting_item = q_store.set_item_status(item.id, "awaiting_series")
                    self._sync_backends(
                        cfg,
                        f"chore(queue): ожидание модерации для режима Сериал {item.id}",
                    )
                    self._update_snapshot(
                        state="idle",
                        current_item_id=None,
                        current_video_id=None,
                        stage="awaiting_series",
                        progress_pct=100.0,
                        message=(
                            f"Серии загружены, жду выхода из модерации для включения «Сериала»: "
                            f"{waiting_item.series_title or waiting_item.id}"
                        ),
                    )
                    self._refresh_schedule_counters(cfg)
                    return waiting_item

            done_item = q_store.set_item_status(item.id, "published")
            q_store.remove(item.id)
            self.record_cloud_deletion("queue", item.id)
            self._sync_backends(
                cfg,
                f"chore(queue): опубликована и очищена задача {item.id}",
            )
            self._update_snapshot(
                state="idle",
                current_item_id=None,
                current_video_id=None,
                stage="",
                progress_pct=100.0,
                message=f"Опубликовано: {done_item.series_title or done_item.videos[0].title}",
            )
            self._refresh_schedule_counters(cfg)
            return done_item
        finally:
            _close_uploader(uploader)
            self._profile_lock.release()

    def _refresh_pending_moderation_with_uploader(
        self,
        cfg: AppConfig,
        uploader: Any,
        *,
        item_id: str | None = None,
        sync_git: bool = True,
        preloaded_statuses: dict[str, RutubeVideoStatus] | None = None,
    ) -> tuple[int, bool]:
        """Обновляет статусы карточек в обработке/модерации и доводит сериалы с готовым uploader."""
        q_store = QueueStore(cfg.queue_path)
        h_store = HistoryStore(cfg.history_path)
        items = q_store.list_items()

        stale_singles: list[QueueItem] = []
        if item_id is None:
            stale_singles = [it for it in items if it.kind == "single" and it.status == "published"]
            for st_it in stale_singles:
                q_store.remove(st_it.id)
                self.record_cloud_deletion("queue", st_it.id)
            if stale_singles:
                items = q_store.list_items()

        candidates: list[QueueItem] = []
        for it in items:
            if item_id is not None and it.id != item_id:
                continue
            if it.status in _LIVE_CARD_STATUSES:
                candidates.append(it)
            elif it.kind == "series" and it.status == "published" and it.rutube_playlist_url:
                candidates.append(it)

        if not candidates:
            if stale_singles and sync_git:
                self._sync_backends(cfg, "chore(queue): очистка завершённых карточек очереди")
            return (0, bool(stale_singles))

        self._update_snapshot(
            stage="moderation_check",
            message="Проверка обработки и модерации видео на RUTUBE...",
        )

        # Собираем все video_id строк, находящихся в processing или moderation
        pending_video_ids: list[str] = []
        for it in candidates:
            for vid in it.videos:
                if vid.status in _LIVE_VIDEO_STATUSES and vid.rutube_url:
                    rt_vid = extract_rutube_video_id(vid.rutube_url)
                    if rt_vid:
                        pending_video_ids.append(rt_vid)

        statuses_map: dict[str, RutubeVideoStatus] = dict(preloaded_statuses or {})
        missing_video_ids = [v for v in pending_video_ids if v not in statuses_map]
        poll_error: str | None = None
        if missing_video_ids:
            try:
                fetched_map = _fetch_statuses_map(uploader, missing_video_ids)
                statuses_map.update(fetched_map)
            except AuthRequiredError:
                raise
            except Exception as exc:
                poll_error = str(exc)
                logger.warning("Ошибка проверки статусов видео в очереди на RUTUBE: %s", exc)

        finalized = 0
        series_finalized = 0
        series_error: str | None = None
        git_dirty = bool(stale_singles)

        for it in candidates:
            # 1. Обновляем отдельные видео-строки, если по ним пришли свежие статусы
            for vid in it.videos:
                if vid.status not in _LIVE_VIDEO_STATUSES or not vid.rutube_url:
                    continue
                rt_vid = extract_rutube_video_id(vid.rutube_url)
                if not rt_vid or rt_vid not in statuses_map:
                    continue
                st = statuses_map[rt_vid]
                if st.status == "unknown":
                    continue

                if st.status == "processing":
                    new_q_st, new_pct, new_err = "processing", st.progress_pct, None
                elif st.status == "moderation":
                    new_q_st, new_pct, new_err = "moderation", None, None
                elif st.status == "published":
                    new_q_st, new_pct, new_err = "published", None, None
                elif st.status == "rejected":
                    new_q_st = "rejected"
                    new_pct = None
                    new_err = st.reason_text or "Видео отклонено модерацией RUTUBE"
                elif st.status == "deleted":
                    new_q_st = "failed"
                    new_pct = None
                    new_err = st.reason_text or "Видео удалено на RUTUBE"
                elif st.status == "draft":
                    new_q_st = "failed"
                    new_pct = None
                    new_err = "Видео находится в черновиках RUTUBE"
                else:
                    continue

                status_changed = new_q_st != vid.status or new_err != vid.error
                pct_changed = new_pct != vid.processing_pct
                if status_changed or pct_changed:
                    q_store.mark_video_status(
                        it.id,
                        vid.youtube_id,
                        status=new_q_st,
                        error=new_err,
                        processing_pct=new_pct,
                    )
                if status_changed:
                    h_store.update_status(vid.youtube_id, st.status, error=new_err)
                    git_dirty = True

            cur = q_store.get_item(it.id)
            if cur is None:
                continue

            # 2. Пересчитываем и финализируем карточку
            if cur.kind == "single":
                v0 = cur.videos[0]
                if v0.status == "published":
                    h_store.update_status(v0.youtube_id, "published", error=None)
                    q_store.remove(cur.id)
                    self.record_cloud_deletion("queue", cur.id)
                    finalized += 1
                    git_dirty = True
                elif v0.status != cur.status:
                    q_store.set_item_status(cur.id, v0.status)
                    git_dirty = True
                continue

            # Карточка сериала
            has_live_videos = any(v.status in _LIVE_VIDEO_STATUSES for v in cur.videos)
            if not has_live_videos and cur.status in {"awaiting_series", "published"}:
                ready_for_series = True
                if cur.status == "published":
                    q_store.set_item_status(cur.id, "awaiting_series")
            else:
                agg = _compute_series_card_status(cur.videos)
                ready_for_series = agg == "awaiting_series"
                if agg != cur.status:
                    q_store.set_item_status(cur.id, agg)
                    git_dirty = True

            if ready_for_series and cur.rutube_playlist_url:
                self._update_snapshot(
                    stage="series_check",
                    message=f"Включение режима «Сериал» после модерации RUTUBE: {cur.series_title or cur.id}",
                )
                try:
                    ready = _call_enable_series(
                        uploader,
                        cur.rutube_playlist_url,
                        expected_videos=len(cur.videos),
                    )
                except AuthRequiredError:
                    raise
                except Exception as exc:
                    series_error = str(exc)
                    logger.warning(
                        "Ошибка автопроверки режима «Сериал» для %s (остаётся в awaiting_series): %s",
                        cur.id,
                        exc,
                    )
                    continue
                if ready:
                    q_store.remove(cur.id)
                    self.record_cloud_deletion("queue", cur.id)
                    finalized += 1
                    series_finalized += 1
                    git_dirty = True

        if git_dirty and sync_git:
            if series_finalized > 0:
                msg = f"chore(queue): включён режим Сериал после модерации ({series_finalized})"
            elif finalized > 0:
                msg = f"chore(queue): завершена модерация и очищена очередь ({finalized})"
            else:
                msg = "chore(queue): обновлены статусы обработки и модерации RUTUBE"
            self._sync_backends(cfg, msg)

        if series_finalized > 0:
            self._update_snapshot(
                state="idle",
                stage="series_done",
                message="Режим «Сериал» включён на RUTUBE, очередь очищена",
            )
            self._update_snapshot(state="idle", stage="")
        elif finalized > 0:
            self._update_snapshot(
                state="idle",
                stage="",
                message="Видео прошли модерацию на RUTUBE и опубликованы",
            )
        elif poll_error is not None:
            self._update_snapshot(
                state="idle",
                stage="",
                message=f"Временная ошибка проверки статусов на RUTUBE: {poll_error}",
            )
        elif series_error is not None:
            self._update_snapshot(
                state="idle",
                stage="",
                message=f"Временная ошибка проверки режима «Сериал» на RUTUBE: {series_error}",
            )
        else:
            self._update_snapshot(
                state="idle",
                stage="",
                message="Проверка обработки и модерации на RUTUBE выполнена",
            )
        if git_dirty:
            self._refresh_schedule_counters(cfg)
        return (finalized, git_dirty)

    def refresh_pending_moderation(
        self,
        force: bool = False,
        item_id: str | None = None,
    ) -> int:
        """Фоновый и ручной опрос видео в статусах processing / moderation / awaiting_series."""
        with self._data_dir_lock:
            now_mono = time.monotonic()
            if not force and self._last_moderation_check_monotonic > 0:
                if (now_mono - self._last_moderation_check_monotonic) < self._moderation_poll_interval_sec:
                    return 0

            if not self._profile_lock.acquire(blocking=False):
                return 0

            uploader: Any = None
            try:
                cfg = load_config(self.root_dir)
                q_store = QueueStore(cfg.queue_path)
                items = q_store.list_items()

                has_stale = item_id is None and any(
                    it.kind == "single" and it.status == "published" for it in items
                )
                has_candidates = any(
                    (item_id is None or it.id == item_id)
                    and (
                        it.status in _LIVE_CARD_STATUSES
                        or (it.kind == "series" and it.status == "published" and bool(it.rutube_playlist_url))
                    )
                    for it in items
                )
                if not has_candidates and not has_stale:
                    return 0

                self._last_moderation_check_monotonic = time.monotonic()
                self._last_series_check_monotonic = self._last_moderation_check_monotonic
                uploader = self._uploader_factory(cfg)
                finalized, _dirty = self._refresh_pending_moderation_with_uploader(
                    cfg,
                    uploader,
                    item_id=item_id,
                    sync_git=True,
                )
                return finalized
            except AuthRequiredError as exc:
                self._update_snapshot(
                    state="paused_auth",
                    stage="",
                    authorized=False,
                    message=str(exc),
                )
                return 0
            finally:
                _close_uploader(uploader)
                self._profile_lock.release()

    def finalize_pending_series(self, force: bool = False) -> int:
        """Совместимый фасад автодоводки сериалов: делегирует в refresh_pending_moderation."""
        return self.refresh_pending_moderation(force=force)

    def sync_history_with_rutube(
        self,
        force: bool = False,
        also_refresh_queue: bool = False,
    ) -> dict[str, Any]:
        """Сверяет записи history.json (published / processing / moderation) с каналом RUTUBE."""
        with self._data_dir_lock:
            return self._sync_history_with_rutube_locked(
                force=force,
                also_refresh_queue=also_refresh_queue,
            )

    def _sync_history_with_rutube_locked(
        self,
        force: bool = False,
        also_refresh_queue: bool = False,
    ) -> dict[str, Any]:
        empty_summary: dict[str, Any] = {
            "checked": 0,
            "updated": 0,
            "deleted": 0,
            "published": 0,
            "rejected": 0,
            "changes": [],
        }

        now_mono = time.monotonic()
        if not force and self._last_history_sync_monotonic > 0:
            if (now_mono - self._last_history_sync_monotonic) < self._history_sync_interval_sec:
                return dict(empty_summary)

        if not self._profile_lock.acquire(blocking=False):
            if force:
                raise ProfileBusyError("Профиль сейчас занят активной задачей.")
            return dict(empty_summary)

        uploader: Any = None
        try:
            cfg = load_config(self.root_dir)
            uploader = self._uploader_factory(cfg)
            self._last_history_sync_monotonic = time.monotonic()

            h_store = HistoryStore(cfg.history_path)
            entries = h_store.list_entries()
            targets: list[tuple[HistoryEntry, str]] = []
            all_video_ids: list[str] = []
            for entry in entries:
                if entry.status not in ACTIVE_PUBLISHED_STATUSES:
                    continue
                rt_vid = extract_rutube_video_id(entry.rutube_url)
                if rt_vid:
                    targets.append((entry, rt_vid))
                    all_video_ids.append(rt_vid)

            if also_refresh_queue:
                for q_it in QueueStore(cfg.queue_path).list_items():
                    if q_it.status not in _LIVE_CARD_STATUSES:
                        continue
                    for q_vid in q_it.videos:
                        if q_vid.status in _LIVE_VIDEO_STATUSES and q_vid.rutube_url:
                            rt_vid = extract_rutube_video_id(q_vid.rutube_url)
                            if rt_vid:
                                all_video_ids.append(rt_vid)

            statuses_map: dict[str, RutubeVideoStatus] = {}
            if all_video_ids:
                self._update_snapshot(
                    stage="history_sync",
                    message="Сверка истории публикаций с каналом RUTUBE...",
                )
                statuses_map = _fetch_statuses_map(uploader, all_video_ids)

            checked = 0
            updated = 0
            deleted = 0
            published = 0
            rejected = 0
            changes: list[dict[str, Any]] = []

            for entry, rt_vid in targets:
                st = statuses_map.get(rt_vid)
                if st is None or st.status == "unknown":
                    continue
                checked += 1
                if st.status == entry.status:
                    continue

                if st.status == "rejected":
                    new_err: str | None = st.reason_text or "Отклонено модерацией RUTUBE"
                elif st.status == "deleted":
                    new_err = st.reason_text or "Удалено на RUTUBE"
                else:
                    new_err = None

                h_store.update_status(entry.youtube_id, st.status, error=new_err)
                updated += 1
                if st.status == "deleted":
                    deleted += 1
                elif st.status == "published":
                    published += 1
                elif st.status == "rejected":
                    rejected += 1
                changes.append(
                    {
                        "youtube_id": entry.youtube_id,
                        "title": entry.title,
                        "old_status": entry.status,
                        "new_status": st.status,
                        "rutube_url": entry.rutube_url,
                        "reason_text": new_err,
                    }
                )

            queue_dirty = False
            if also_refresh_queue:
                _fin, queue_dirty = self._refresh_pending_moderation_with_uploader(
                    cfg,
                    uploader,
                    item_id=None,
                    sync_git=False,
                    preloaded_statuses=statuses_map,
                )

            if updated > 0 or queue_dirty:
                commit_msg = (
                    f"chore(history): сверка с RUTUBE (обновлено: {updated})"
                    if updated > 0
                    else "chore(queue): обновлены статусы очереди RUTUBE"
                )
                self._sync_backends(cfg, commit_msg)

            summary = {
                "checked": checked,
                "updated": updated,
                "deleted": deleted,
                "published": published,
                "rejected": rejected,
                "changes": changes,
            }
            snap_changes: dict[str, Any] = {"stage": ""}
            if checked > 0:
                snap_changes["authorized"] = True
            if force or updated > 0:
                snap_changes["message"] = (
                    f"Сверка с RUTUBE завершена (проверено: {checked}, обновлено: {updated})"
                )
            self._update_snapshot(**snap_changes)
            if updated > 0 or queue_dirty:
                self._refresh_schedule_counters(cfg)
            return summary
        except AuthRequiredError as exc:
            self._update_snapshot(
                state="paused_auth",
                stage="",
                authorized=False,
                message=str(exc),
            )
            if force:
                raise
            return dict(empty_summary)
        except Exception as exc:
            self._update_snapshot(stage="", message=f"Ошибка сверки истории с RUTUBE: {exc}")
            if force:
                raise
            logger.warning("Ошибка фоновой сверки истории с RUTUBE: %s", exc)
            return dict(empty_summary)
        finally:
            _close_uploader(uploader)
            self._profile_lock.release()

    def _enqueue_next_from_playlists(self, cfg: AppConfig) -> QueueItem | None:
        """Берёт первый ещё не опубликованный ролик из активных подписок playlists.json."""
        p_store = PlaylistStore(cfg.playlists_path)
        q_store = QueueStore(cfg.queue_path)
        h_store = HistoryStore(cfg.history_path)
        categories = load_categories(cfg.categories_path)

        queued_ids = {
            v.youtube_id
            for it in q_store.list_items()
            if it.status in {"pending", "running", "processing", "moderation", "awaiting_series"}
            for v in it.videos
        }

        for sub in p_store.list_enabled():
            _pl_title, entries = self._playlist_fetcher(sub.playlist_url, cfg)
            for entry in entries:
                vid = entry["youtube_id"]
                if h_store.is_published(vid) or vid in queued_ids:
                    continue
                meta = self._fetcher(entry["url"], cfg)
                chosen_cat = choose_category(
                    meta,
                    available_categories=categories,
                    fallback=cfg.default_category,
                    override=sub.category_override,
                )
                q_video = QueueVideo(
                    youtube_id=meta.youtube_id,
                    youtube_url=entry["url"],
                    title=truncate_text(meta.title or vid, cfg.title_max_len),
                    description=truncate_text(meta.description, cfg.description_max_len),
                    category=chosen_cat,
                    thumbnail_url=meta.thumbnail_url,
                    duration_sec=meta.duration_sec,
                )
                return q_store.add_single(q_video)
        return None

    def run_manual(
        self,
        item_id: str | None = None,
        *,
        ignore_missing: bool = False,
    ) -> list[QueueItem]:
        """Синхронно выполняет указанную карточку или все pending-карточки очереди."""
        with self._data_dir_lock:
            return self._run_manual_locked(item_id, ignore_missing=ignore_missing)

    def _run_manual_locked(
        self,
        item_id: str | None = None,
        *,
        ignore_missing: bool = False,
    ) -> list[QueueItem]:
        cfg = load_config(self.root_dir)
        q_store = QueueStore(cfg.queue_path)
        processed: list[QueueItem] = []

        if item_id is not None:
            existing = q_store.get_item(item_id)
            if existing is None:
                if ignore_missing:
                    self._update_snapshot(
                        state="idle",
                        stage="",
                        message="Задача уже завершена и очищена из очереди",
                    )
                    return processed
                raise KeyError(f"Задача '{item_id}' не найдена.")
            if existing.status in _LIVE_CARD_STATUSES:
                self.refresh_pending_moderation(force=True, item_id=item_id)
                refreshed = q_store.get_item(item_id)
                if refreshed is not None:
                    processed.append(refreshed)
                return processed
            if existing.status in {"failed", "paused_auth", "rejected"}:
                q_store.resume_item(item_id)
            processed.append(self.process_item(item_id, trigger="manual"))
            return processed

        while not self._stop_event.is_set():
            next_item = q_store.get_next_pending()
            if next_item is None:
                break
            res = self.process_item(next_item.id, trigger="manual")
            processed.append(res)
            if res.status == "paused_auth":
                break
        return processed

    def run_next_slot_manual(self) -> QueueItem | None:
        """Вручную запускает один следующий слот из очереди или YouTube-плейлиста."""
        with self._data_dir_lock:
            cfg = load_config(self.root_dir)
            q_store = QueueStore(cfg.queue_path)
            next_item = q_store.get_next_pending()
            if next_item is None:
                next_item = self._enqueue_next_from_playlists(cfg)
            if next_item is None:
                self._update_snapshot(message="Нет новых видео в очереди и активных плейлистах")
                return None
            return self.process_item(next_item.id, trigger="manual")

    def tick_schedule(self) -> str:
        """Проверяет наступление расписания, синхронизирует Git и публикует дневной слот."""
        with self._data_dir_lock:
            return self._tick_schedule_locked()

    def _tick_schedule_locked(self) -> str:
        cfg = load_config(self.root_dir)
        self._refresh_schedule_counters(cfg)

        if not cfg.schedule_enabled:
            return "disabled"

        snap = self.get_snapshot()
        if snap.state in {"running", "paused_auth"}:
            return "busy_or_paused"

        now = self._clock()
        target_h, target_m = _parse_hhmm(cfg.schedule_time)
        if (now.hour, now.minute) < (target_h, target_m):
            return "before_schedule_time"

        if not cfg.catch_up_enabled:
            minutes_since = (now.hour * 60 + now.minute) - (target_h * 60 + target_m)
            if minutes_since > 15:
                return "outside_window"

        today_iso = now.date().isoformat()
        h_store = HistoryStore(cfg.history_path)
        if h_store.count_scheduled_batches_on_date(today_iso, tz_info=now.tzinfo) >= cfg.daily_limit:
            return "limit_reached"

        if self._git_puller is pull_ff_only and not is_git_repo(cfg.data_dir):
            if snap.state == "git_conflict":
                self._update_snapshot(state="idle", last_git_status=None)
        else:
            self._update_snapshot(stage="git_pull", message="Проверка обновлений с другого ПК (git pull)...")
            pull_res = self._git_puller(cfg.data_dir, _existing_tracked_paths(cfg))
            if pull_res.status in {"diverged", "dirty"}:
                self._update_snapshot(
                    state="git_conflict",
                    stage="",
                    last_git_status=pull_res.status,
                    message=pull_res.message,
                )
                return "git_conflict"

            if snap.state == "git_conflict":
                self._update_snapshot(state="idle")
            self._update_snapshot(
                stage="",
                last_git_status=None if pull_res.status == "not_a_repo" else pull_res.status,
            )

        if YandexTokenStore(cfg.profile_dir).is_configured():
            try:
                self._sync_yandex_locked(cfg, update_stores=True)
            except Exception as exc:
                logger.warning("Ошибка синхронизации с Яндекс Диском перед расписанием: %s", exc)

        # Перечитываем историю после git pull и облачной синхронизации: слот мог быть закрыт вторым ПК
        h_store = HistoryStore(cfg.history_path)
        if h_store.count_scheduled_batches_on_date(today_iso, tz_info=now.tzinfo) >= cfg.daily_limit:
            self._refresh_schedule_counters(cfg)
            return "limit_reached"

        q_store = QueueStore(cfg.queue_path)
        next_item = q_store.get_next_pending()
        if next_item is None:
            next_item = self._enqueue_next_from_playlists(cfg)

        if next_item is None:
            self._update_snapshot(message="По расписанию новых задач не найдено")
            return "nothing_to_publish"

        result_item = self.process_item(next_item.id, trigger="scheduled")
        return result_item.status

    def _set_update_op_state(
        self,
        *,
        in_progress: bool,
        kind: str | None = None,
        progress_pct: float = 0.0,
        message: str = "",
    ) -> None:
        clamped = max(0.0, min(100.0, float(progress_pct)))
        with self._update_lock:
            self._update_in_progress = in_progress
            self._update_op_kind = kind
            self._update_op_progress_pct = clamped
            self._update_op_message = message
        self._update_snapshot(
            update_in_progress=in_progress,
            update_op_kind=kind,
            update_op_progress_pct=clamped,
            update_op_message=message,
        )

    def _acquire_update_operation(self, kind: str, message: str, busy_msg: str) -> None:
        if self.get_snapshot().state == "running":
            raise ProfileBusyError(busy_msg)
        if not self._profile_lock.acquire(blocking=False):
            raise ProfileBusyError(busy_msg)

        try:
            if self.get_snapshot().state == "running":
                raise ProfileBusyError(busy_msg)
            with self._update_lock:
                if self._update_in_progress:
                    raise ProfileBusyError(busy_msg)
                self._update_in_progress = True
                self._update_op_kind = kind
                self._update_op_progress_pct = 0.0
                self._update_op_message = message
        except Exception:
            self._profile_lock.release()
            raise

        self._update_snapshot(
            update_in_progress=True,
            update_op_kind=kind,
            update_op_progress_pct=0.0,
            update_op_message=message,
        )

    def _release_update_operation(self) -> None:
        try:
            self._set_update_op_state(
                in_progress=False,
                kind=None,
                progress_pct=0.0,
                message="",
            )
        finally:
            self._profile_lock.release()

    def get_updates_status(self, include_yt_dlp_version: bool = True) -> dict[str, Any]:
        """Возвращает текущее состояние обновлений программы и yt-dlp (без блокировки сети)."""
        cfg = load_config(self.root_dir)
        with self._update_lock:
            last = (
                self._last_update_check
                if self._last_update_check_repo == cfg.github_release_repo
                else None
            )
            in_progress = self._update_in_progress
            op_kind = self._update_op_kind
            op_pct = self._update_op_progress_pct
            op_msg = self._update_op_message

        yt_dlp_ver = get_yt_dlp_version(cfg) if include_yt_dlp_version else None
        return {
            "current_version": __version__,
            "is_frozen": is_frozen_app(),
            "auto_check_updates": cfg.auto_check_updates,
            "github_release_repo": cfg.github_release_repo,
            "update_available": last.update_available if last is not None else False,
            "latest": asdict(last.latest) if (last is not None and last.latest is not None) else None,
            "checked_at": last.checked_at if last is not None else None,
            "error": last.error if last is not None else None,
            "update_in_progress": in_progress,
            "operation": {
                "kind": op_kind,
                "progress_pct": op_pct,
                "message": op_msg,
            },
            "yt_dlp_version": yt_dlp_ver,
            "yt_dlp_path": resolve_yt_dlp_bin(cfg),
        }

    def check_updates_now(
        self,
        client: Any | None = None,
        *,
        include_yt_dlp_version: bool = True,
    ) -> dict[str, Any]:
        """Проверяет свежий релиз приложения на GitHub, обновляет кэш и оповещает SSE-подписчиков."""
        cfg = load_config(self.root_dir)
        result = check_app_update(cfg.github_release_repo, __version__, client=client)
        now_mono = time.monotonic()
        with self._update_lock:
            self._last_update_check = result
            self._last_update_check_repo = cfg.github_release_repo
            self._last_update_check_monotonic = now_mono

        latest_ver = (
            result.latest.version
            if (result.update_available and result.latest is not None)
            else None
        )
        self._update_snapshot(
            update_available=result.update_available,
            latest_version=latest_ver,
        )
        return self.get_updates_status(include_yt_dlp_version=include_yt_dlp_version)

    def _maybe_run_background_update_check(self) -> bool:
        """Тихая периодическая проверка обновлений в фоне (0 падений при отсутствии сети)."""
        cfg = load_config(self.root_dir)
        if not cfg.auto_check_updates:
            return False
        if self.get_snapshot().state == "running":
            return False

        now_mono = time.monotonic()
        with self._update_lock:
            if self._update_in_progress:
                return False
            last_mono = (
                self._last_update_check_monotonic
                if self._last_update_check_repo == cfg.github_release_repo
                else 0.0
            )

        if last_mono == 0.0:
            if (now_mono - self._worker_started_monotonic) < self._initial_update_check_delay_sec:
                return False
        else:
            if (now_mono - last_mono) < self._update_check_interval_sec:
                return False

        with self._update_lock:
            self._last_update_check_monotonic = now_mono

        try:
            self.check_updates_now(include_yt_dlp_version=False)
        except Exception as exc:
            logger.warning("Тихая проверка обновлений завершилась ошибкой: %s", exc)
        return True

    def install_app_update(
        self,
        quit_callback: Callable[[], bool] | None = None,
        client: Any | None = None,
    ) -> dict[str, Any]:
        """Устанавливает доступное обновление приложения (или возвращает ссылку релиза в dev-режиме)."""
        busy_msg = "Нельзя устанавливать обновление во время активной загрузки или другого обновления."
        self._acquire_update_operation("app", "Проверка доступных обновлений...", busy_msg)
        try:
            cfg = load_config(self.root_dir)
            with self._update_lock:
                last = self._last_update_check
                last_repo = self._last_update_check_repo

            if last is None or last.error is not None or last_repo != cfg.github_release_repo:
                last = check_app_update(cfg.github_release_repo, __version__, client=client)
                now_mono = time.monotonic()
                with self._update_lock:
                    self._last_update_check = last
                    self._last_update_check_repo = cfg.github_release_repo
                    self._last_update_check_monotonic = now_mono
                self._update_snapshot(
                    update_available=last.update_available,
                    latest_version=(
                        last.latest.version
                        if (last.update_available and last.latest is not None)
                        else None
                    ),
                )

            if last.error:
                raise UpdateError(last.error)
            if not last.update_available or last.latest is None:
                raise ValueError("Новых версий приложения не найдено.")

            release = last.latest
            if not is_frozen_app():
                return {
                    "mode": "dev",
                    "started": False,
                    "should_quit": False,
                    "version": release.version,
                    "release_url": release.html_url,
                    "message": (
                        "Приложение запущено из исходников. "
                        "Откройте страницу релиза на GitHub для скачивания."
                    ),
                }

            updates_dir = cfg.tmp_dir / "updates"

            def _on_dl_progress(pct: float) -> None:
                self._set_update_op_state(
                    in_progress=True,
                    kind="app",
                    progress_pct=pct,
                    message=f"Скачивание обновления {release.version} ({pct:.0f}%)...",
                )

            self._set_update_op_state(
                in_progress=True,
                kind="app",
                progress_pct=0.0,
                message=f"Скачивание и проверка контрольной суммы {release.version}...",
            )
            installer_path = download_and_verify_installer(
                release,
                updates_dir,
                on_progress=_on_dl_progress,
                client=client,
            )

            self._set_update_op_state(
                in_progress=True,
                kind="app",
                progress_pct=100.0,
                message=f"Запуск установщика версии {release.version}...",
            )
            launch_silent_installer(installer_path)
            if quit_callback is not None:
                quit_callback()

            return {
                "mode": "frozen",
                "started": True,
                "should_quit": True,
                "version": release.version,
                "release_url": release.html_url,
                "installer_path": str(installer_path),
                "message": (
                    f"Установщик версии {release.version} проверен по SHA-256 и запущен. "
                    "Приложение сейчас закроется для завершения обновления."
                ),
            }
        finally:
            self._release_update_operation()

    def update_yt_dlp_now(self, client: Any | None = None) -> dict[str, Any]:
        """Скачивает и атомарно обновляет yt-dlp.exe с проверкой SHA2-256SUMS под защитой блокировки."""
        busy_msg = "Нельзя обновлять yt-dlp во время активной загрузки или другого обновления."
        self._acquire_update_operation("yt_dlp", "Проверка свежего релиза yt-dlp...", busy_msg)
        try:
            cfg = load_config(self.root_dir)

            def _on_ytdlp_progress(pct: float) -> None:
                self._set_update_op_state(
                    in_progress=True,
                    kind="yt_dlp",
                    progress_pct=pct,
                    message=f"Скачивание yt-dlp.exe ({pct:.0f}%)...",
                )

            return update_yt_dlp_binary(cfg, on_progress=_on_ytdlp_progress, client=client)
        finally:
            self._release_update_operation()
