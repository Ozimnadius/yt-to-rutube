"""Локальный веб-сервер FastAPI для управления очередью, сериалами и расписанием yt-to-rutube."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import queue
import shutil
import subprocess
import urllib.error
import urllib.request
import webbrowser
from contextlib import asynccontextmanager
from dataclasses import asdict
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from fastapi import BackgroundTasks, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from yt2rutube import __version__
from yt2rutube.autostart import set_windows_autostart
from yt2rutube.categorizer import choose_category, load_categories
from yt2rutube.config import (
    VALID_UPLOAD_ENGINES,
    AppConfig,
    get_static_dir,
    is_frozen_app,
    load_config,
    save_config_overrides,
    validate_github_repo,
)
from yt2rutube.downloader import (
    DownloadError,
    VideoMetadata,
    fetch_metadata,
    fetch_playlist_entries,
    truncate_text,
)
from yt2rutube.git_sync import GitSyncResult, is_git_repo, sync_files
from yt2rutube.history import HistoryStore
from yt2rutube.queue_store import PlaylistStore, QueueStore, QueueVideo
from yt2rutube.updater import UpdateError
from yt2rutube.uploader import AuthRequiredError, UploadError
from yt2rutube.worker import ProfileBusyError, QueueWorker
from yt2rutube.yandex_disk import YandexDiskAuthError, YandexDiskError


STATIC_DIR = get_static_dir()
logger = logging.getLogger(__name__)


def format_local_url(host: str, port: int, path: str = "") -> str:
    """Формирует локальный HTTP URL с корректным оформлением IPv6-адресов в квадратных скобках."""
    clean_host = (host or "127.0.0.1").strip()
    if clean_host in {"0.0.0.0", "::", "[::]"}:
        connect_host = "127.0.0.1"
    elif ":" in clean_host and not (clean_host.startswith("[") and clean_host.endswith("]")):
        connect_host = f"[{clean_host}]"
    else:
        connect_host = clean_host
    return f"http://{connect_host}:{port}{path}"


class PreviewRequest(BaseModel):
    urls: list[str] = Field(default_factory=list)
    category_override: str | None = None


class QueueVideoPayload(BaseModel):
    youtube_id: str
    youtube_url: str
    title: str
    description: str = ""
    category: str
    thumbnail_url: str | None = None
    duration_sec: int | None = None


class AddQueueRequest(BaseModel):
    kind: str = "single"  # "single" | "series"
    series_title: str | None = None
    videos: list[QueueVideoPayload]
    run_immediately: bool = False


class PatchQueueRequest(BaseModel):
    series_title: str | None = None
    video_updates: list[dict[str, Any]] | None = None
    reorder_video_ids: list[str] | None = None


class ReorderQueueRequest(BaseModel):
    ordered_ids: list[str]


class RunRequest(BaseModel):
    item_id: str | None = None
    next_slot_only: bool = False


class AddPlaylistRequest(BaseModel):
    playlist_url: str
    title: str | None = None
    category_override: str | None = None


class PatchPlaylistRequest(BaseModel):
    enabled: bool | None = None
    title: str | None = None
    category_override: str | None = None
    clear_category_override: bool = False


class PatchSettingsRequest(BaseModel):
    max_height: int | None = None
    default_category: str | None = None
    headless: bool | None = None
    schedule_enabled: bool | None = None
    schedule_time: str | None = None
    daily_limit: int | None = None
    catch_up_enabled: bool | None = None
    autostart_windows: bool | None = None
    upload_engine: str | None = None
    auto_check_updates: bool | None = None
    github_release_repo: str | None = None


class DataDirRequest(BaseModel):
    data_dir: str | None = None
    copy_missing: bool = True


class YandexCompleteRequest(BaseModel):
    code: str = ""


def is_server_running(host: str, port: int, timeout: float = 1.5) -> bool:
    """Проверяет, отвечает ли уже запущенный локальный экземпляр yt-to-rutube на /api/health."""
    url = format_local_url(host, port, "/api/health")
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("status") == "ok"
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def request_window_show(host: str, port: int, timeout: float = 1.5) -> bool:
    """Просит уже запущенный десктопный экземпляр yt-to-rutube показать и активировать окно."""
    url = format_local_url(host, port, "/api/window/show")
    req = urllib.request.Request(url, data=b"", method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return isinstance(data, dict) and data.get("shown") is True
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False


def _find_chromium_app_binary() -> str | None:
    """Ищет Chrome или Edge на Windows для открытия панели в компактном режиме --app."""
    env_candidates = [
        os.environ.get("PROGRAMFILES", ""),
        os.environ.get("PROGRAMFILES(X86)", ""),
        os.environ.get("LOCALAPPDATA", ""),
    ]
    rel_paths = [
        r"Google\Chrome\Application\chrome.exe",
        r"Microsoft\Edge\Application\msedge.exe",
    ]
    for base in env_candidates:
        if not base:
            continue
        for rel in rel_paths:
            full = Path(base) / rel
            if full.is_file():
                return str(full)
    for cmd_name in ("chrome", "msedge"):
        found = shutil.which(cmd_name)
        if found:
            return found
    return None


def open_panel_in_browser(url: str, app_window: bool = False) -> None:
    """Открывает локальную веб-панель во вкладке браузера или отдельным окном приложения."""
    if app_window:
        browser_bin = _find_chromium_app_binary()
        if browser_bin:
            try:
                subprocess.Popen([browser_bin, f"--app={url}"])
                return
            except OSError:
                pass
    webbrowser.open(url)


def _settings_dict(cfg: AppConfig, git_sync_available: bool | None = None) -> dict[str, Any]:
    git_available = is_git_repo(cfg.data_dir) if git_sync_available is None else git_sync_available
    return {
        "max_height": cfg.max_height,
        "default_category": cfg.default_category,
        "headless": cfg.headless,
        "web_host": cfg.web_host,
        "web_port": cfg.web_port,
        "schedule_enabled": cfg.schedule_enabled,
        "schedule_time": cfg.schedule_time,
        "daily_limit": cfg.daily_limit,
        "catch_up_enabled": cfg.catch_up_enabled,
        "autostart_windows": cfg.autostart_windows,
        "upload_engine": cfg.upload_engine,
        "auto_check_updates": cfg.auto_check_updates,
        "github_release_repo": cfg.github_release_repo,
        "app_version": __version__,
        "is_frozen": is_frozen_app(),
        "app_data_dir": str(cfg.app_data_dir),
        "data_dir": str(cfg.data_dir),
        "data_dir_override": cfg.data_dir_override,
        "git_sync_available": git_available,
    }


def _meta_fields(cfg: AppConfig, git_sync_available: bool | None = None) -> dict[str, Any]:
    git_available = is_git_repo(cfg.data_dir) if git_sync_available is None else git_sync_available
    return {
        "app_version": __version__,
        "is_frozen": is_frozen_app(),
        "app_data_dir": str(cfg.app_data_dir),
        "data_dir": str(cfg.data_dir),
        "data_dir_override": cfg.data_dir_override,
        "git_sync_available": git_available,
    }


def create_app(
    root_dir: Path | None = None,
    worker: QueueWorker | None = None,
    fetcher: Callable[[str, AppConfig], VideoMetadata] = fetch_metadata,
    playlist_fetcher: Callable[[str, AppConfig], tuple[str, list[dict[str, str]]]] = fetch_playlist_entries,
    git_pusher: Callable[..., GitSyncResult] = sync_files,
    autostart_setter: Callable[[bool, Path], bool] | None = set_windows_autostart,
    start_worker_on_boot: bool = True,
    window_show_callback: Callable[[], bool] | None = None,
    app_shutdown_callback: Callable[[], bool] | None = None,
) -> FastAPI:
    """Создаёт и настраивает FastAPI-приложение локальной панели управления."""
    initial_cfg = load_config(root_dir=root_dir)
    base_dir = initial_cfg.root_dir
    active_worker = worker or QueueWorker(root_dir=base_dir)

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        if start_worker_on_boot:
            active_worker.start()
        try:
            yield
        finally:
            if start_worker_on_boot:
                active_worker.stop()

    app = FastAPI(
        title="yt-to-rutube",
        description="Локальная панель переноса видео и сериалов с YouTube на RUTUBE",
        lifespan=lifespan,
    )

    static_dir = get_static_dir()
    if static_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(static_dir)), name="static")

    @app.middleware("http")
    async def _no_cache_ui_assets(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers["Cache-Control"] = "no-cache"
        return response

    def _bg_git_sync(target_path: Path, message: str, repo_dir: Path | None = None) -> None:
        effective_repo_dir = repo_dir if repo_dir is not None else load_config(base_dir).data_dir
        if not (git_pusher is sync_files and not is_git_repo(effective_repo_dir)):
            if target_path.is_file():
                git_pusher(
                    repo_dir=effective_repo_dir,
                    paths=[target_path],
                    message=message,
                    push=True,
                )
        active_worker.sync_yandex_background(force=True)

    @app.get("/", response_class=HTMLResponse)
    def serve_index() -> Any:
        index_file = static_dir / "index.html"
        if index_file.is_file():
            return FileResponse(index_file)
        return HTMLResponse(
            "<!doctype html><html lang='ru'><head><meta charset='utf-8'><title>yt-to-rutube</title></head>"
            "<body><h1>yt-to-rutube</h1><p>Очередь публикаций</p></body></html>"
        )

    @app.get("/api/health")
    def get_health() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/api/window/show")
    def post_window_show() -> dict[str, Any]:
        if window_show_callback is None:
            return {"shown": False, "mode": "browser"}
        try:
            shown = bool(window_show_callback())
        except Exception:
            logger.exception("Ошибка при вызове window_show_callback")
            shown = False
        return {"shown": shown, "mode": "desktop"}

    @app.post("/api/app/shutdown")
    def post_app_shutdown(bg: BackgroundTasks) -> dict[str, Any]:
        if app_shutdown_callback is None:
            return {"stopping": False}

        def _invoke_shutdown() -> None:
            try:
                app_shutdown_callback()
            except Exception:
                logger.exception("Ошибка при вызове app_shutdown_callback")

        bg.add_task(_invoke_shutdown)
        return {"stopping": True}

    @app.get("/favicon.ico", include_in_schema=False)
    def serve_favicon() -> Any:
        ico_file = static_dir / "favicon.ico"
        if ico_file.is_file():
            return FileResponse(ico_file, media_type="image/x-icon")
        svg_file = static_dir / "favicon.svg"
        if svg_file.is_file():
            return FileResponse(svg_file, media_type="image/svg+xml")
        raise HTTPException(status_code=404, detail="Иконка не найдена")

    @app.get("/api/state")
    def get_state() -> dict[str, Any]:
        cfg = load_config(base_dir)
        git_available = is_git_repo(cfg.data_dir)
        return {
            "worker": asdict(active_worker.get_snapshot()),
            "settings": _settings_dict(cfg, git_sync_available=git_available),
            "cloud_sync": active_worker.get_yandex_disk_status(),
            **_meta_fields(cfg, git_sync_available=git_available),
        }

    @app.get("/api/events")
    async def stream_events() -> StreamingResponse:
        sub_q = active_worker.subscribe()

        async def _event_gen() -> AsyncIterator[str]:
            idle_ticks = 0
            try:
                while True:
                    try:
                        payload = await asyncio.to_thread(sub_q.get, True, 1.0)
                    except queue.Empty:
                        idle_ticks += 1
                        if idle_ticks >= 15:
                            idle_ticks = 0
                            yield ": keep-alive\n\n"
                        continue
                    if payload is None:
                        break
                    idle_ticks = 0
                    encoded = json.dumps(payload, ensure_ascii=False)
                    yield f"data: {encoded}\n\n"
            finally:
                active_worker.unsubscribe(sub_q)

        return StreamingResponse(
            _event_gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/categories")
    def get_categories() -> dict[str, list[str]]:
        cfg = load_config(base_dir)
        return {"categories": load_categories(cfg.categories_path)}

    @app.post("/api/preview")
    def preview_urls(req: PreviewRequest) -> dict[str, Any]:
        cfg = load_config(base_dir)
        categories = load_categories(cfg.categories_path)
        h_store = HistoryStore(cfg.history_path)

        clean_urls = [u.strip() for u in req.urls if u and u.strip()]
        if not clean_urls:
            raise HTTPException(status_code=400, detail="Передайте хотя бы одну ссылку YouTube.")

        previews: list[dict[str, Any]] = []
        errors: list[dict[str, str]] = []
        for url in clean_urls:
            try:
                meta = fetcher(url, cfg)
                chosen = choose_category(
                    meta,
                    available_categories=categories,
                    fallback=cfg.default_category,
                    override=req.category_override,
                )
                existing = h_store.get(meta.youtube_id)
                previews.append(
                    {
                        "youtube_id": meta.youtube_id,
                        "youtube_url": url,
                        "title": truncate_text(meta.title or meta.youtube_id, cfg.title_max_len),
                        "description": truncate_text(meta.description, cfg.description_max_len),
                        "category": chosen,
                        "thumbnail_url": meta.thumbnail_url,
                        "duration_sec": meta.duration_sec,
                        "already_published": h_store.is_published(meta.youtube_id),
                        "existing_rutube_url": existing.rutube_url if existing else None,
                    }
                )
            except (DownloadError, ValueError) as exc:
                errors.append({"url": url, "error": str(exc)})

        if not previews and errors:
            raise HTTPException(status_code=400, detail=errors[0]["error"])

        return {"videos": previews, "errors": errors}

    @app.get("/api/queue")
    def list_queue() -> dict[str, Any]:
        cfg = load_config(base_dir)
        items = QueueStore(cfg.queue_path).list_items()
        return {"items": [asdict(it) for it in items]}

    @app.post("/api/queue", status_code=201)
    def add_to_queue(req: AddQueueRequest, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        if not req.videos:
            raise HTTPException(status_code=400, detail="Список видео не может быть пустым.")

        q_store = QueueStore(cfg.queue_path)
        q_videos = [
            QueueVideo(
                youtube_id=v.youtube_id,
                youtube_url=v.youtube_url,
                title=truncate_text(v.title or v.youtube_id, cfg.title_max_len),
                description=truncate_text(v.description, cfg.description_max_len),
                category=v.category,
                thumbnail_url=v.thumbnail_url,
                duration_sec=v.duration_sec,
            )
            for v in req.videos
        ]

        if req.kind == "series":
            series_name = (req.series_title or "").strip() or q_videos[0].title
            created = q_store.add_series(series_title=series_name, videos=q_videos)
            bg.add_task(
                _bg_git_sync,
                cfg.queue_path,
                f"chore(queue): добавлен сериал {created.id}",
                cfg.data_dir,
            )
            if req.run_immediately:
                active_worker.enqueue_run_now(created.id)
            return {"item": asdict(created)}

        created_items = [q_store.add_single(v) for v in q_videos]
        bg.add_task(
            _bg_git_sync,
            cfg.queue_path,
            f"chore(queue): добавлено видео ({len(created_items)})",
            cfg.data_dir,
        )
        if req.run_immediately:
            for item in created_items:
                active_worker.enqueue_run_now(item.id)
        return {
            "item": asdict(created_items[0]),
            "items": [asdict(it) for it in created_items],
        }

    @app.patch("/api/queue/{item_id}")
    def patch_queue_item(item_id: str, req: PatchQueueRequest, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        q_store = QueueStore(cfg.queue_path)
        try:
            updated = q_store.update_item(
                item_id,
                series_title=req.series_title,
                video_updates=req.video_updates,
                reorder_video_ids=req.reorder_video_ids,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        bg.add_task(
            _bg_git_sync,
            cfg.queue_path,
            f"chore(queue): обновлена задача {item_id}",
            cfg.data_dir,
        )
        return {"item": asdict(updated)}

    @app.post("/api/queue/reorder")
    def reorder_queue(req: ReorderQueueRequest, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        reordered = QueueStore(cfg.queue_path).reorder(req.ordered_ids)
        bg.add_task(
            _bg_git_sync,
            cfg.queue_path,
            "chore(queue): изменён порядок очереди",
            cfg.data_dir,
        )
        return {"items": [asdict(it) for it in reordered]}

    @app.delete("/api/queue/{item_id}")
    def delete_queue_item(item_id: str, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        removed = QueueStore(cfg.queue_path).remove(item_id)
        if not removed:
            raise HTTPException(status_code=404, detail="Задача не найдена в очереди.")
        active_worker.record_cloud_deletion("queue", item_id)
        bg.add_task(
            _bg_git_sync,
            cfg.queue_path,
            f"chore(queue): удалена задача {item_id}",
            cfg.data_dir,
        )
        return {"deleted": True}

    @app.post("/api/run", status_code=202)
    def trigger_run(req: RunRequest) -> dict[str, Any]:
        if req.next_slot_only:
            active_worker.enqueue_next_slot_now()
            return {"queued": True, "mode": "next_slot"}
        active_worker.enqueue_run_now(req.item_id)
        return {"queued": True, "item_id": req.item_id}

    @app.get("/api/playlists")
    def list_playlists() -> dict[str, Any]:
        cfg = load_config(base_dir)
        subs = PlaylistStore(cfg.playlists_path).list_playlists()
        return {"playlists": [asdict(pl) for pl in subs]}

    @app.post("/api/playlists", status_code=201)
    def add_playlist(req: AddPlaylistRequest, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        clean_url = req.playlist_url.strip()
        if not clean_url:
            raise HTTPException(status_code=400, detail="Укажите ссылку на YouTube-плейлист.")

        resolved_title = (req.title or "").strip()
        total_count: int | None = None
        if not resolved_title:
            try:
                pl_title, entries = playlist_fetcher(clean_url, cfg)
                resolved_title = pl_title
                total_count = len(entries)
            except DownloadError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        try:
            sub = PlaylistStore(cfg.playlists_path).add_playlist(
                playlist_url=clean_url,
                title=resolved_title,
                category_override=req.category_override,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        bg.add_task(
            _bg_git_sync,
            cfg.playlists_path,
            f"chore(playlists): добавлен плейлист {sub.id}",
            cfg.data_dir,
        )
        return {"playlist": asdict(sub), "entries_count": total_count}

    @app.patch("/api/playlists/{pl_id}")
    def patch_playlist(pl_id: str, req: PatchPlaylistRequest, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        p_store = PlaylistStore(cfg.playlists_path)
        kwargs: dict[str, Any] = {"enabled": req.enabled, "title": req.title}
        if req.clear_category_override:
            kwargs["category_override"] = None
        elif req.category_override is not None:
            kwargs["category_override"] = req.category_override

        try:
            updated = p_store.update_playlist(pl_id, **kwargs)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        bg.add_task(
            _bg_git_sync,
            cfg.playlists_path,
            f"chore(playlists): обновлён плейлист {pl_id}",
            cfg.data_dir,
        )
        return {"playlist": asdict(updated)}

    @app.delete("/api/playlists/{pl_id}")
    def delete_playlist(pl_id: str, bg: BackgroundTasks) -> dict[str, Any]:
        cfg = load_config(base_dir)
        if not PlaylistStore(cfg.playlists_path).remove_playlist(pl_id):
            raise HTTPException(status_code=404, detail="Плейлист не найден.")
        active_worker.record_cloud_deletion("playlists", pl_id)
        bg.add_task(
            _bg_git_sync,
            cfg.playlists_path,
            f"chore(playlists): удалён плейлист {pl_id}",
            cfg.data_dir,
        )
        return {"deleted": True}

    @app.get("/api/history")
    def list_history() -> dict[str, Any]:
        cfg = load_config(base_dir)
        entries = HistoryStore(cfg.history_path).list_entries()
        return {"entries": [asdict(e) for e in entries]}

    @app.post("/api/history/sync-rutube")
    def post_history_sync_rutube() -> dict[str, Any]:
        try:
            summary = active_worker.sync_history_with_rutube(
                force=True,
                also_refresh_queue=True,
            )
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except AuthRequiredError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except UploadError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        cfg = load_config(base_dir)
        entries = HistoryStore(cfg.history_path).list_entries()
        return {
            "sync": summary,
            "entries": [asdict(e) for e in entries],
            "worker": asdict(active_worker.get_snapshot()),
        }

    @app.get("/api/settings")
    def get_settings() -> dict[str, Any]:
        cfg = load_config(base_dir)
        git_available = is_git_repo(cfg.data_dir)
        return {
            "settings": _settings_dict(cfg, git_sync_available=git_available),
            **_meta_fields(cfg, git_sync_available=git_available),
        }

    @app.post("/api/settings/data-dir")
    def post_settings_data_dir(req: DataDirRequest) -> dict[str, Any]:
        try:
            result = active_worker.reload_data_dir(
                req.data_dir,
                copy_missing=req.copy_missing,
            )
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

        updated_cfg = load_config(base_dir)
        git_available = bool(result["git_sync_available"])
        return {
            "settings": _settings_dict(updated_cfg, git_sync_available=git_available),
            "migration": result["migration"],
            "worker": asdict(active_worker.get_snapshot()),
            "git_sync_available": git_available,
        }

    @app.patch("/api/settings")
    def patch_settings(req: PatchSettingsRequest) -> dict[str, Any]:
        raw_updates = {k: v for k, v in req.model_dump().items() if v is not None}
        if "daily_limit" in raw_updates:
            raw_updates["daily_limit"] = max(1, int(raw_updates["daily_limit"]))
        if "upload_engine" in raw_updates:
            clean_engine = str(raw_updates["upload_engine"]).strip().lower()
            if clean_engine not in VALID_UPLOAD_ENGINES:
                raise HTTPException(
                    status_code=400,
                    detail=(
                        f"Недопустимый движок загрузки '{raw_updates['upload_engine']}'. "
                        f"Доступные варианты: {', '.join(VALID_UPLOAD_ENGINES)}."
                    ),
                )
            raw_updates["upload_engine"] = clean_engine
        if "github_release_repo" in raw_updates:
            try:
                raw_updates["github_release_repo"] = validate_github_repo(
                    raw_updates["github_release_repo"]
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        if "auto_check_updates" in raw_updates:
            raw_updates["auto_check_updates"] = bool(raw_updates["auto_check_updates"])
        if "autostart_windows" in raw_updates and autostart_setter is not None:
            autostart_setter(bool(raw_updates["autostart_windows"]), base_dir)

        updated_cfg = save_config_overrides(base_dir, raw_updates)
        return {
            "settings": _settings_dict(updated_cfg),
            "worker": asdict(active_worker.get_snapshot()),
        }

    @app.post("/api/auth/login")
    def post_auth_login() -> dict[str, Any]:
        try:
            active_worker.open_rutube_login(blocking=False)
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"opened": True}

    @app.post("/api/auth/check")
    def post_auth_check() -> dict[str, Any]:
        try:
            res = active_worker.check_auth_now()
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UploadError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc
        return res

    @app.post("/api/git/pull")
    def post_git_pull() -> dict[str, Any]:
        res = active_worker.sync_git_now()
        return {"git_sync": asdict(res), "worker": asdict(active_worker.get_snapshot())}

    @app.get("/api/cloud/yandex/status")
    def get_yandex_cloud_status() -> dict[str, Any]:
        return active_worker.get_yandex_disk_status()

    @app.post("/api/cloud/yandex/start")
    def post_yandex_cloud_start() -> dict[str, Any]:
        try:
            return active_worker.start_yandex_disk_auth()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.post("/api/cloud/yandex/complete")
    def post_yandex_cloud_complete(req: YandexCompleteRequest) -> dict[str, Any]:
        try:
            return active_worker.complete_yandex_disk_auth(req.code)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except YandexDiskAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except YandexDiskError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    @app.post("/api/cloud/yandex/sync")
    def post_yandex_cloud_sync() -> dict[str, Any]:
        try:
            res = active_worker.sync_yandex_disk_now()
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except YandexDiskAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        except YandexDiskError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        sync_info = res.get("sync") or {}
        st = sync_info.get("status")
        if st == "auth_required":
            raise HTTPException(
                status_code=401,
                detail=sync_info.get("message") or "Требуется повторный вход в Яндекс Диск.",
            )
        if st == "error":
            raise HTTPException(
                status_code=502,
                detail=sync_info.get("message") or "Ошибка синхронизации с Яндекс Диском.",
            )
        return res

    @app.post("/api/cloud/yandex/disconnect")
    def post_yandex_cloud_disconnect() -> dict[str, Any]:
        return active_worker.disconnect_yandex_disk()

    @app.get("/api/updates/status")
    def get_updates_status() -> dict[str, Any]:
        return active_worker.get_updates_status()

    @app.post("/api/updates/check")
    def post_updates_check() -> dict[str, Any]:
        return active_worker.check_updates_now()

    @app.post("/api/updates/install")
    def post_updates_install(bg: BackgroundTasks) -> dict[str, Any]:
        try:
            res = active_worker.install_app_update()
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except UpdateError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

        if res.get("should_quit") and app_shutdown_callback is not None:
            def _invoke_update_shutdown() -> None:
                try:
                    app_shutdown_callback()
                except Exception:
                    logger.exception("Ошибка при завершении приложения для установки обновления")

            bg.add_task(_invoke_update_shutdown)
        return res

    @app.post("/api/updates/yt-dlp")
    def post_updates_yt_dlp() -> dict[str, Any]:
        try:
            return active_worker.update_yt_dlp_now()
        except ProfileBusyError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except UpdateError as exc:
            raise HTTPException(status_code=502, detail=str(exc)) from exc

    return app
