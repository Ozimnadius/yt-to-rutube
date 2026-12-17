"""Тесты фонового воркера очереди и планировщика расписания."""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from yt2rutube.config import load_config, save_config_overrides
from yt2rutube.downloader import DownloadedVideo, VideoMetadata
from yt2rutube.git_sync import GitSyncResult
from yt2rutube.history import HistoryEntry, HistoryStore
from yt2rutube.queue_store import PlaylistStore, QueueStore, QueueVideo
from yt2rutube.uploader import AuthRequiredError, UploadResult
from yt2rutube.worker import ProfileBusyError, QueueWorker


def _meta(vid: str, title: str = "Ролик") -> VideoMetadata:
    return VideoMetadata(
        youtube_id=vid,
        youtube_url=f"https://www.youtube.com/watch?v={vid}",
        title=title,
        description="Описание #ОригинальноеАниме",
        youtube_categories=["Film & Animation"],
        tags=["аниме"],
        duration_sec=1200,
        thumbnail_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
    )


def _queue_video(idx: int) -> QueueVideo:
    vid = f"ep_{idx}"
    return QueueVideo(
        youtube_id=vid,
        youtube_url=f"https://youtu.be/{vid}",
        title=f"Серия {idx}",
        description=f"Описание серии {idx}",
        category="Аниме",
        thumbnail_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
        duration_sec=1400,
    )


def _make_fake_downloader(tmp_path: Path):
    def fake_download(url: str, cfg, max_height=None, metadata=None, on_progress=None) -> DownloadedVideo:
        vid = metadata.youtube_id if metadata else url.rsplit("/", 1)[-1].split("=")[-1]
        meta = metadata or _meta(vid)
        work_dir = tmp_path / "tmp" / vid
        work_dir.mkdir(parents=True, exist_ok=True)
        vpath = work_dir / "video.mp4"
        vpath.write_bytes(b"mp4")
        if on_progress is not None:
            on_progress(50.0, "[download] 50.0%")
            on_progress(100.0, "[download] 100.0%")
        return DownloadedVideo(
            metadata=meta,
            video_path=vpath,
            thumbnail_path=None,
            work_dir=work_dir,
        )

    return fake_download


def _noop_git_ok(*_a, **_kw) -> GitSyncResult:
    return GitSyncResult(
        status="synced",
        committed=True,
        pushed=True,
        commit_hash="111aaaa",
        message="ОК",
    )


def _noop_pull_ok(*_a, **_kw) -> GitSyncResult:
    return GitSyncResult(
        status="up_to_date",
        committed=False,
        pushed=False,
        commit_hash="111aaaa",
        message="Актуально",
    )


def test_worker_rejects_login_when_profile_lock_is_busy(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)

    class DummyUploader:
        def login(self) -> None:
            pass

        def check_auth_status(self) -> dict[str, Any]:
            return {"authorized": True, "url": "https://studio.rutube.ru/videos", "reason": None}

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: DummyUploader(),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # Имитируем активную загрузку, удерживающую profile_lock
    acquired = worker._profile_lock.acquire(blocking=False)
    assert acquired is True
    try:
        with pytest.raises(ProfileBusyError, match="занят"):
            worker.open_rutube_login(blocking=False)
    finally:
        worker._profile_lock.release()


def test_worker_resumes_partial_series_without_recreating_playlist_or_reuploading(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    series = q_store.add_series(
        series_title="Демо-сериал",
        videos=[_queue_video(1), _queue_video(2), _queue_video(3), _queue_video(4)],
    )

    created_playlists: list[str] = []
    enabled_series_urls: list[str] = []
    uploaded_ids: list[str] = []
    fail_on_ep3_once = {"should_fail": True}

    class FlakySeriesUploader:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            created_playlists.append(title)
            return "https://rutube.ru/plst/555000"

        def enable_series_mode(self, playlist_url: str) -> None:
            enabled_series_urls.append(playlist_url)

        def upload_video(
            self,
            downloaded: DownloadedVideo,
            category: str,
            draft: bool = False,
            playlist_title: str | None = None,
            title_override: str | None = None,
            description_override: str | None = None,
        ) -> UploadResult:
            vid = downloaded.metadata.youtube_id
            if vid == "ep_3" and fail_on_ep3_once["should_fail"]:
                fail_on_ep3_once["should_fail"] = False
                raise AuthRequiredError("Обнаружена SmartCaptcha на 3 серии")
            uploaded_ids.append(vid)
            return UploadResult(
                rutube_url=f"https://rutube.ru/video/rt_{vid}/",
                status="published",
            )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: FlakySeriesUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # Первый запуск падает на ep_3 с AuthRequiredError
    first_state = worker.process_item(series.id, trigger="manual")
    assert first_state.status == "paused_auth"
    assert first_state.rutube_playlist_url == "https://rutube.ru/plst/555000"
    assert created_playlists == ["Демо-сериал"]
    assert uploaded_ids == ["ep_1", "ep_2"]
    assert worker.get_snapshot().state == "paused_auth"
    assert worker.get_snapshot().authorized is False

    # Пользователь прошёл капчу и нажал повторный запуск этого сериала
    q_store.resume_item(series.id)
    second_state = worker.process_item(series.id, trigger="manual")

    assert second_state.status == "published"
    # Плейлист НЕ создавался второй раз, а ep_1 и ep_2 НЕ перезаливались!
    assert created_playlists == ["Демо-сериал"]
    assert uploaded_ids == ["ep_1", "ep_2", "ep_3", "ep_4"]
    # После загрузки всех серий режим «Сериал» включён на наполненном плейлисте
    assert enabled_series_urls == ["https://rutube.ru/plst/555000"]

    h_store = HistoryStore(cfg.history_path)
    for idx in (1, 2, 3, 4):
        entry = h_store.get(f"ep_{idx}")
        assert entry is not None
        assert entry.status == "published"
        assert entry.playlist_url == "https://rutube.ru/plst/555000"
        assert entry.batch_id == series.id


def test_scheduler_counts_4_episode_series_as_single_daily_slot(tmp_path: Path) -> None:
    save_config_overrides(
        tmp_path,
        {
            "schedule_enabled": True,
            "schedule_time": "18:00",
            "daily_limit": 1,
            "catch_up_enabled": True,
        },
    )
    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    first_series = q_store.add_series(
        series_title="Сериал дня 1",
        videos=[_queue_video(1), _queue_video(2), _queue_video(3), _queue_video(4)],
    )
    second_item = q_store.add_single(_queue_video(5))

    now = datetime(2026, 12, 16, 18, 30, tzinfo=timezone.utc)

    class OkUploader:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            return "https://rutube.ru/plst/900"

        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            return UploadResult(
                rutube_url=f"https://rutube.ru/video/{downloaded.metadata.youtube_id}/",
                status="published",
            )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: OkUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        clock=lambda: now,
    )

    outcome1 = worker.tick_schedule()
    assert outcome1 == "published"
    assert q_store.get_item(first_series.id) is None
    assert worker.get_snapshot().today_scheduled_count == 1

    # Повторный тик в тот же день видит, что 1 слот уже закрыт, и не трогает second_item
    outcome2 = worker.tick_schedule()
    assert outcome2 == "limit_reached"
    assert q_store.get_item(second_item.id).status == "pending"  # type: ignore[union-attr]


def test_scheduler_catches_up_after_schedule_time_and_halts_on_git_diverged(
    tmp_path: Path,
) -> None:
    save_config_overrides(
        tmp_path,
        {
            "schedule_enabled": True,
            "schedule_time": "18:00",
            "daily_limit": 1,
            "catch_up_enabled": True,
        },
    )
    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    item = q_store.add_single(_queue_video(10))

    current_time = {"dt": datetime(2026, 12, 16, 15, 0, tzinfo=timezone.utc)}
    pull_state = {"status": "diverged"}

    def fake_pull(*_a, **_kw) -> GitSyncResult:
        return GitSyncResult(
            status=pull_state["status"],
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Тестовый статус git pull",
        )

    class OkUploader:
        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            return UploadResult(rutube_url="https://rutube.ru/video/10/", status="published")

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: OkUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta("ep_10"),
        git_puller=fake_pull,
        git_pusher=_noop_git_ok,
        clock=lambda: current_time["dt"],
    )

    # В 15:00 ещё рано (назначено на 18:00)
    assert worker.tick_schedule() == "before_schedule_time"
    assert q_store.get_item(item.id).status == "pending"  # type: ignore[union-attr]

    # ПК включили в 20:15, но ветки Git разошлись -> остановка без выкладки
    current_time["dt"] = datetime(2026, 12, 16, 20, 15, tzinfo=timezone.utc)
    assert worker.tick_schedule() == "git_conflict"
    assert worker.get_snapshot().state == "git_conflict"
    assert q_store.get_item(item.id).status == "pending"  # type: ignore[union-attr]

    # После синхронизации Git догоняющий старт выкладывает пропущенный слот и очищает его из очереди
    pull_state["status"] = "up_to_date"
    assert worker.tick_schedule() == "published"
    assert q_store.get_item(item.id) is None
    assert HistoryStore(cfg.history_path).is_published("ep_10") is True


def test_scheduler_picks_next_unpublished_video_from_youtube_playlist_when_queue_empty(
    tmp_path: Path,
) -> None:
    save_config_overrides(
        tmp_path,
        {
            "schedule_enabled": True,
            "schedule_time": "12:00",
            "daily_limit": 1,
            "catch_up_enabled": True,
        },
    )
    cfg = load_config(root_dir=tmp_path)
    p_store = PlaylistStore(cfg.playlists_path)
    p_store.add_playlist(
        playlist_url="https://www.youtube.com/playlist?list=PL_ANIME",
        title="Ежедневное аниме",
        category_override="Аниме",
    )

    # Ролик pl_v1 уже был опубликован ранее
    h_store = HistoryStore(cfg.history_path)
    h_store.record(
        HistoryEntry(
            youtube_id="pl_v1",
            youtube_url="https://www.youtube.com/watch?v=pl_v1",
            title="Старый выпуск 1",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/old1/",
            uploaded_at="2026-12-15T12:05:00Z",
            trigger="scheduled",
        )
    )

    def fake_playlist_fetcher(_url: str, _cfg):
        return (
            "Ежедневное аниме",
            [
                {"youtube_id": "pl_v1", "url": "https://www.youtube.com/watch?v=pl_v1", "title": "Выпуск 1"},
                {"youtube_id": "pl_v2", "url": "https://www.youtube.com/watch?v=pl_v2", "title": "Выпуск 2"},
                {"youtube_id": "pl_v3", "url": "https://www.youtube.com/watch?v=pl_v3", "title": "Выпуск 3"},
            ],
        )

    class OkUploader:
        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            return UploadResult(
                rutube_url=f"https://rutube.ru/video/{downloaded.metadata.youtube_id}/",
                status="published",
            )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: OkUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.split("=")[-1], title="Выпуск 2"),
        playlist_fetcher=fake_playlist_fetcher,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        clock=lambda: datetime(2026, 12, 16, 12, 10, tzinfo=timezone.utc),
    )

    outcome = worker.tick_schedule()
    assert outcome == "published"
    assert h_store.is_published("pl_v2") is True
    assert h_store.is_published("pl_v3") is False


def test_worker_auto_removes_single_and_finalizes_awaiting_series_after_moderation(
    tmp_path: Path,
) -> None:
    """Одиночный ролик удаляется из очереди сразу, а сериал ждёт модерации в awaiting_series и затем удаляется."""
    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    single = q_store.add_single(_queue_video(99))
    series = q_store.add_series(
        series_title="Демо-сериал (модерация)",
        videos=[_queue_video(1), _queue_video(2)],
    )

    moderation_done = {"ready": False}
    enable_calls: list[tuple[str, int]] = []

    class ModerationAwareUploader:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            return "https://rutube.ru/plst/1000002"

        def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
            enable_calls.append((playlist_url, expected_videos))
            return moderation_done["ready"]

        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            return UploadResult(
                rutube_url=f"https://rutube.ru/video/{downloaded.metadata.youtube_id}/",
                status="published",
            )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: ModerationAwareUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # 1. Одиночное видео сразу удаляется из очереди после публикации
    res_single = worker.process_item(single.id, trigger="manual")
    assert res_single.status == "published"
    assert q_store.get_item(single.id) is None
    assert HistoryStore(cfg.history_path).is_published("ep_99") is True

    # 2. Сериал загружает обе серии, но пока они на модерации (ready=False), остаётся в awaiting_series
    res_series = worker.process_item(series.id, trigger="manual")
    assert res_series.status == "awaiting_series"
    stored_series = q_store.get_item(series.id)
    assert stored_series is not None
    assert stored_series.status == "awaiting_series"
    assert enable_calls == [("https://rutube.ru/plst/1000002", 2)]

    # Пока модерация не завершена, фоновая проверка оставляет карточку в очереди
    assert worker.finalize_pending_series(force=True) == 0
    assert q_store.get_item(series.id) is not None

    # 3. Модерация на RUTUBE завершилась -> фоновая проверка включает Сериал и удаляет карточку из очереди
    moderation_done["ready"] = True
    assert worker.finalize_pending_series(force=True) == 1
    assert q_store.get_item(series.id) is None
    assert q_store.list_items() == []


def test_worker_defaults_to_hybrid_uploader_and_streams_upload_progress_and_playlist_url(
    tmp_path: Path,
) -> None:
    from yt2rutube.rutube_api import HybridRutubeUploader

    cfg = load_config(root_dir=tmp_path)
    default_worker = QueueWorker(root_dir=cfg.root_dir)
    assert default_worker._uploader_factory is HybridRutubeUploader

    q_store = QueueStore(cfg.queue_path)
    series = q_store.add_series(
        series_title="Тест прогресса",
        videos=[_queue_video(1)],
    )

    received_playlist_urls: list[str | None] = []
    uploading_snapshots: list[tuple[float, str]] = []

    class ProgressUploader:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            return "https://rutube.ru/plst/333444"

        def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
            return True

        def upload_video(
            self,
            downloaded: DownloadedVideo,
            category: str,
            draft: bool = False,
            playlist_title: str | None = None,
            playlist_url: str | None = None,
            title_override: str | None = None,
            description_override: str | None = None,
            on_progress=None,
        ) -> UploadResult:
            received_playlist_urls.append(playlist_url)
            if on_progress is not None:
                on_progress(47.0, "Отправка файла в RUTUBE (47%)")
                on_progress(100.0, "Отправка файла в RUTUBE (100%)")
            return UploadResult(rutube_url="https://rutube.ru/video/prog1/", status="published")

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: ProgressUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )
    worker.add_state_listener(
        lambda snap: uploading_snapshots.append((snap.progress_pct, snap.message))
        if snap.stage == "uploading"
        else None
    )

    done = worker.process_item(series.id, trigger="manual")
    assert done.status == "published"
    assert received_playlist_urls == ["https://rutube.ru/plst/333444"]
    assert any(pct == 47.0 and "Публикация в RUTUBE (47%)" in msg for pct, msg in uploading_snapshots)
    assert any(pct == 100.0 and "Публикация в RUTUBE (100%)" in msg for pct, msg in uploading_snapshots)


def test_worker_finalize_pending_series_tolerates_transient_errors_and_handles_fallback_progress(
    tmp_path: Path,
) -> None:
    from yt2rutube.rutube_api import RutubeApiError

    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    series = q_store.add_series(
        series_title="Сериал с временным сбоем",
        videos=[_queue_video(1)],
    )
    q_store.set_item_playlist_url(series.id, "https://rutube.ru/plst/777888")
    q_store.set_item_status(series.id, "awaiting_series")

    state = {"fail_enable": True}
    uploading_events: list[tuple[float, str]] = []

    class FlakyFinalizer:
        def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
            if state["fail_enable"]:
                raise RutubeApiError("Временная ошибка 502 при чтении плейлиста")
            return True

        def upload_video(self, downloaded: DownloadedVideo, on_progress=None, **_kw) -> UploadResult:
            if on_progress is not None:
                on_progress(47.0, "Отправка файла в RUTUBE (47%)")
                on_progress(0.0, "Переключение на браузер Chrome (откат)...")
            return UploadResult(rutube_url="https://rutube.ru/video/fb_ok/", status="published")

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: FlakyFinalizer(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )
    worker.add_state_listener(
        lambda snap: uploading_events.append((snap.progress_pct, snap.message))
        if snap.stage == "uploading"
        else None
    )

    # При временном сбое API карточка остаётся awaiting_series и воркер не падает
    assert worker.finalize_pending_series(force=True) == 0
    stored = q_store.get_item(series.id)
    assert stored is not None and stored.status == "awaiting_series"

    # На следующем тике успешно доводится и удаляется из очереди
    state["fail_enable"] = False
    assert worker.finalize_pending_series(force=True) == 1
    assert q_store.get_item(series.id) is None

    # При откате прогресс сбрасывается на 0% с понятным сообщением
    single = q_store.add_single(_queue_video(2))
    assert worker.process_item(single.id).status == "published"
    assert any(pct == 0.0 and "откат" in msg.lower() for pct, msg in uploading_events)


def test_worker_single_video_live_lifecycle_processing_moderation_published_and_rejected(
    tmp_path: Path,
) -> None:
    """Одиночное видео остаётся в очереди в processing -> moderation и удаляется только при published (при rejected остаётся)."""
    from yt2rutube.rutube_api import RutubeVideoStatus

    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    h_store = HistoryStore(cfg.history_path)
    single_ok = q_store.add_single(_queue_video(1))
    single_rej = q_store.add_single(_queue_video(2))

    vid1_rt = "11111111111111111111111111111111"
    vid2_rt = "22222222222222222222222222222222"
    live_statuses: dict[str, RutubeVideoStatus] = {
        vid1_rt: RutubeVideoStatus(vid1_rt, "processing", progress_pct=35.0, rutube_url=f"https://rutube.ru/video/{vid1_rt}/"),
        vid2_rt: RutubeVideoStatus(vid2_rt, "processing", progress_pct=10.0, rutube_url=f"https://rutube.ru/video/{vid2_rt}/"),
    }
    upload_calls: list[str] = []

    class LiveStatusUploader:
        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            yt_id = downloaded.metadata.youtube_id
            upload_calls.append(yt_id)
            rt_id = vid1_rt if yt_id == "ep_1" else vid2_rt
            return UploadResult(rutube_url=f"https://rutube.ru/video/{rt_id}/", status="published")

        def get_video_status(self, video_id: str) -> RutubeVideoStatus:
            return live_statuses[video_id]

        def sync_videos_statuses(self, video_ids: list[str]) -> dict[str, RutubeVideoStatus]:
            return {vid: live_statuses[vid] for vid in video_ids if vid in live_statuses}

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: LiveStatusUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # 1. Загружаем single_ok -> после upload_video оно в processing (35%) и ОСТАЁТСЯ в очереди
    res1 = worker.process_item(single_ok.id, trigger="manual")
    assert res1.status == "processing"
    stored1 = q_store.get_item(single_ok.id)
    assert stored1 is not None
    assert stored1.status == "processing"
    assert stored1.videos[0].status == "processing"
    assert stored1.videos[0].processing_pct == 35.0
    assert h_store.get("ep_1").status == "processing"  # type: ignore[union-attr]
    assert h_store.is_published("ep_1") is True

    # 2. Прогресс вырос до 80% -> run_manual(single_ok.id) проверяет статус, НЕ перезаливая видео!
    live_statuses[vid1_rt] = RutubeVideoStatus(vid1_rt, "processing", progress_pct=80.0)
    worker.run_manual(single_ok.id)
    assert upload_calls == ["ep_1"]
    stored1 = q_store.get_item(single_ok.id)
    assert stored1 is not None
    assert stored1.videos[0].processing_pct == 80.0

    # 3. Переход в moderation -> обновляется в queue.json и history.json, карточка остаётся в очереди
    live_statuses[vid1_rt] = RutubeVideoStatus(vid1_rt, "moderation")
    assert worker.refresh_pending_moderation(force=True) == 0
    stored1 = q_store.get_item(single_ok.id)
    assert stored1 is not None
    assert stored1.status == "moderation"
    assert stored1.videos[0].status == "moderation"
    assert stored1.videos[0].processing_pct is None
    assert h_store.get("ep_1").status == "moderation"  # type: ignore[union-attr]

    # 4. Переход в published -> history.json = published, карточка УДАЛЯЕТСЯ из очереди
    live_statuses[vid1_rt] = RutubeVideoStatus(vid1_rt, "published")
    assert worker.refresh_pending_moderation(force=True) == 1
    assert q_store.get_item(single_ok.id) is None
    assert h_store.get("ep_1").status == "published"  # type: ignore[union-attr]

    # 5. Второе видео отклонено модерацией -> остаётся в очереди в rejected с причиной, history = rejected
    res2 = worker.process_item(single_rej.id, trigger="manual")
    assert res2.status == "processing"
    live_statuses[vid2_rt] = RutubeVideoStatus(
        vid2_rt,
        "rejected",
        reason_text="Нарушение правил платформы",
    )
    assert worker.refresh_pending_moderation(force=True) == 0
    stored2 = q_store.get_item(single_rej.id)
    assert stored2 is not None
    assert stored2.status == "rejected"
    assert stored2.videos[0].status == "rejected"
    assert stored2.videos[0].error == "Нарушение правил платформы"
    h2 = h_store.get("ep_2")
    assert h2 is not None
    assert h2.status == "rejected"
    assert h2.error == "Нарушение правил платформы"
    assert h_store.is_published("ep_2") is False


def test_worker_series_live_moderation_progress_and_enable_series_after_all_published(
    tmp_path: Path,
) -> None:
    """Сериал отображает прогресс по сериям (processing -> moderation -> awaiting_series -> Сериал)."""
    from yt2rutube.rutube_api import RutubeVideoStatus

    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    h_store = HistoryStore(cfg.history_path)
    series = q_store.add_series(
        series_title="Тест живого сериала",
        videos=[_queue_video(1), _queue_video(2)],
    )

    rt_ids = {
        "ep_1": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        "ep_2": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
    }
    statuses = {
        rt_ids["ep_1"]: RutubeVideoStatus(rt_ids["ep_1"], "moderation"),
        rt_ids["ep_2"]: RutubeVideoStatus(rt_ids["ep_2"], "processing", progress_pct=25.0),
    }
    enable_calls: list[tuple[str, int]] = []

    class SeriesLiveUploader:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            return "https://rutube.ru/plst/888999"

        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            rt_id = rt_ids[downloaded.metadata.youtube_id]
            return UploadResult(rutube_url=f"https://rutube.ru/video/{rt_id}/", status="published")

        def get_video_status(self, video_id: str) -> RutubeVideoStatus:
            return statuses[video_id]

        def sync_videos_statuses(self, video_ids: list[str]) -> dict[str, RutubeVideoStatus]:
            return {vid: statuses[vid] for vid in video_ids if vid in statuses}

        def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
            enable_calls.append((playlist_url, expected_videos))
            return True

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: SeriesLiveUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # 1. После выгрузки обеих серий: ep_1 в moderation, ep_2 в processing (25%) -> карточка в processing
    res = worker.process_item(series.id, trigger="manual")
    assert res.status == "processing"
    assert enable_calls == []
    stored = q_store.get_item(series.id)
    assert stored is not None
    assert [v.status for v in stored.videos] == ["moderation", "processing"]
    assert stored.videos[1].processing_pct == 25.0

    # 2. ep_1 опубликована, ep_2 перешла на moderation -> карточка в moderation, enable_series_mode ещё не зовётся
    statuses[rt_ids["ep_1"]] = RutubeVideoStatus(rt_ids["ep_1"], "published")
    statuses[rt_ids["ep_2"]] = RutubeVideoStatus(rt_ids["ep_2"], "moderation")
    assert worker.refresh_pending_moderation(force=True) == 0
    stored = q_store.get_item(series.id)
    assert stored is not None
    assert stored.status == "moderation"
    assert [v.status for v in stored.videos] == ["published", "moderation"]
    assert enable_calls == []

    # 3. Обе серии стали published -> включается режим «Сериал» и карточка удаляется из очереди
    statuses[rt_ids["ep_2"]] = RutubeVideoStatus(rt_ids["ep_2"], "published")
    assert worker.refresh_pending_moderation(force=True) == 1
    assert enable_calls == [("https://rutube.ru/plst/888999", 2)]
    assert q_store.get_item(series.id) is None
    assert h_store.get("ep_1").status == "published"  # type: ignore[union-attr]
    assert h_store.get("ep_2").status == "published"  # type: ignore[union-attr]


def test_worker_sync_history_with_rutube_updates_deleted_published_rejected_and_skips_idle_queue(
    tmp_path: Path,
) -> None:
    """sync_history_with_rutube обновляет удалённые/прошедшие модерацию/отклонённые и не трогает опубликованные."""
    from yt2rutube.rutube_api import RutubeVideoStatus

    cfg = load_config(root_dir=tmp_path)
    h_store = HistoryStore(cfg.history_path)

    rt_pub = "10000000000000000000000000000001"
    rt_del = "20000000000000000000000000000002"
    rt_mod = "30000000000000000000000000000003"
    rt_rej = "40000000000000000000000000000004"

    h_store.record(
        HistoryEntry("yt_pub", "https://youtu.be/yt_pub", "Живое", "Аниме", "published", f"https://rutube.ru/video/{rt_pub}/", "2026-12-16T10:00:00Z")
    )
    h_store.record(
        HistoryEntry("yt_del", "https://youtu.be/yt_del", "Удалили на канале", "Аниме", "published", f"https://rutube.ru/video/{rt_del}/", "2026-12-16T11:00:00Z")
    )
    h_store.record(
        HistoryEntry("yt_mod", "https://youtu.be/yt_mod", "Вышло из модерации", "Аниме", "moderation", f"https://rutube.ru/video/{rt_mod}/", "2026-12-17T10:00:00Z")
    )
    h_store.record(
        HistoryEntry("yt_rej", "https://youtu.be/yt_rej", "Отклонили", "Аниме", "processing", f"https://rutube.ru/video/{rt_rej}/", "2026-12-17T10:05:00Z")
    )
    # Уже удалённое ранее не должно повторно проверяться
    h_store.record(
        HistoryEntry("yt_old_del", "https://youtu.be/yt_old_del", "Старое удалённое", "Аниме", "deleted", "https://rutube.ru/video/50000000000000000000000000000005/", "2026-12-15T10:00:00Z")
    )

    checked_batches: list[list[str]] = []
    git_pushes: list[str] = []
    uploader_created = {"count": 0}

    class SyncUploader:
        def sync_videos_statuses(self, video_ids: list[str]) -> dict[str, RutubeVideoStatus]:
            checked_batches.append(list(video_ids))
            return {
                rt_pub: RutubeVideoStatus(rt_pub, "published"),
                rt_del: RutubeVideoStatus(rt_del, "deleted"),
                rt_mod: RutubeVideoStatus(rt_mod, "published"),
                rt_rej: RutubeVideoStatus(rt_rej, "rejected", reason_text="Авторские права"),
            }

    def factory(_c):
        uploader_created["count"] += 1
        return SyncUploader()

    def spy_git_push(repo_dir, paths, message, push=True):
        git_pushes.append(message)
        return _noop_git_ok()

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=factory,
        git_puller=_noop_pull_ok,
        git_pusher=spy_git_push,
    )

    # При пустой очереди refresh_pending_moderation делает 0 обращений к uploader
    assert worker.refresh_pending_moderation(force=True) == 0
    assert uploader_created["count"] == 0

    summary = worker.sync_history_with_rutube(force=True)
    assert summary["checked"] == 4
    assert summary["updated"] == 3
    assert summary["deleted"] == 1
    assert summary["published"] == 1
    assert summary["rejected"] == 1
    assert len(summary["changes"]) == 3
    assert set(checked_batches[0]) == {rt_pub, rt_del, rt_mod, rt_rej}
    assert len(git_pushes) == 1

    assert h_store.get("yt_pub").status == "published"  # type: ignore[union-attr]
    assert h_store.get("yt_del").status == "deleted"  # type: ignore[union-attr]
    assert h_store.get("yt_mod").status == "published"  # type: ignore[union-attr]
    assert h_store.get("yt_rej").status == "rejected"  # type: ignore[union-attr]
    assert h_store.get("yt_rej").error == "Авторские права"  # type: ignore[union-attr]

    # Повторная сверка при неизменных статусах не делает лишний git push
    summary2 = worker.sync_history_with_rutube(force=True)
    assert summary2["checked"] == 2  # остались только yt_pub и yt_mod в ACTIVE_PUBLISHED_STATUSES
    assert summary2["updated"] == 0
    assert len(git_pushes) == 1


def test_worker_probe_auth_error_after_upload_still_records_history_and_avoids_duplicate(
    tmp_path: Path,
) -> None:
    """AuthRequiredError в get_video_status сразу после upload_video не теряет rutube_url и не ведёт к дублю."""
    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    h_store = HistoryStore(cfg.history_path)
    single = q_store.add_single(_queue_video(1))

    rt_vid = "cccccccccccccccccccccccccccccccc"
    upload_calls: list[str] = []

    class ProbeAuthFailUploader:
        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            upload_calls.append(downloaded.metadata.youtube_id)
            return UploadResult(rutube_url=f"https://rutube.ru/video/{rt_vid}/", status="published")

        def get_video_status(self, video_id: str):
            raise AuthRequiredError("Токен истёк сразу после публикации")

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: ProbeAuthFailUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    res = worker.process_item(single.id, trigger="manual")
    assert res.status == "processing"
    assert upload_calls == ["ep_1"]

    # История и очередь зафиксировали rutube_url и статус processing
    entry = h_store.get("ep_1")
    assert entry is not None
    assert entry.status == "processing"
    assert entry.rutube_url == f"https://rutube.ru/video/{rt_vid}/"
    assert h_store.is_published("ep_1") is True

    stored = q_store.get_item(single.id)
    assert stored is not None
    assert stored.status == "processing"
    assert stored.videos[0].rutube_url == f"https://rutube.ru/video/{rt_vid}/"

    # Даже если вызвать resume_item и process_item, видео НЕ перезаливается повторно
    q_store.resume_item(single.id)
    worker.process_item(single.id, trigger="manual")
    assert upload_calls == ["ep_1"]


def test_worker_moderation_deletion_transient_poll_error_background_sync_errors_and_missing_run(
    tmp_path: Path,
) -> None:
    """Проверяет удаление видео во время модерации, временную ошибку опроса, фоновые ошибки sync и гонку run_manual."""
    from yt2rutube.rutube_api import RutubeApiError, RutubeVideoStatus

    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    h_store = HistoryStore(cfg.history_path)

    rt_vid = "dddddddddddddddddddddddddddddddd"
    single = q_store.add_single(
        QueueVideo(
            youtube_id="ep_del",
            youtube_url="https://youtu.be/ep_del",
            title="Удаляемое видео",
            description="",
            category="Аниме",
            status="moderation",
            rutube_url=f"https://rutube.ru/video/{rt_vid}/",
        )
    )
    q_store.set_item_status(single.id, "moderation")
    h_store.record(
        HistoryEntry(
            youtube_id="ep_del",
            youtube_url="https://youtu.be/ep_del",
            title="Удаляемое видео",
            category="Аниме",
            status="moderation",
            rutube_url=f"https://rutube.ru/video/{rt_vid}/",
            uploaded_at="2026-12-17T10:00:00Z",
        )
    )

    mode = {"behavior": "transient_err"}

    class FlakyStatusUploader:
        def sync_videos_statuses(self, video_ids: list[str]) -> dict[str, RutubeVideoStatus]:
            if mode["behavior"] == "transient_err":
                raise RutubeApiError("Сетевой таймаут шлюза")
            if mode["behavior"] == "auth_err":
                raise AuthRequiredError("Сессия истекла в фоне")
            return {rt_vid: RutubeVideoStatus(rt_vid, "deleted")}

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: FlakyStatusUploader(),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # 1. Временная сетевая ошибка опроса очереди НЕ затирает статус сообщением об успехе
    assert worker.refresh_pending_moderation(force=True) == 0
    snap_err = worker.get_snapshot()
    assert "временная ошибка" in snap_err.message.lower()
    assert "выполнена" not in snap_err.message.lower()
    assert q_store.get_item(single.id).status == "moderation"  # type: ignore[union-attr]

    # 2. Фоновая sync_history_with_rutube(force=False) при временном RutubeApiError не падает
    bg_err = worker.sync_history_with_rutube(force=False)
    assert bg_err["checked"] == 0
    assert "ошибка сверки" in worker.get_snapshot().message.lower()

    # 3. Фоновая sync_history_with_rutube(force=False) при AuthRequiredError переводит в paused_auth и не падает
    mode["behavior"] = "auth_err"
    worker._last_history_sync_monotonic = 0.0
    bg_auth = worker.sync_history_with_rutube(force=False)
    assert bg_auth["checked"] == 0
    assert worker.get_snapshot().state == "paused_auth"
    assert worker.get_snapshot().authorized is False

    # 4. Удаление видео на RUTUBE во время refresh_pending_moderation -> очередь failed с причиной, история deleted
    mode["behavior"] = "deleted"
    assert worker.refresh_pending_moderation(force=True) == 0
    stored = q_store.get_item(single.id)
    assert stored is not None
    assert stored.status == "failed"
    assert stored.videos[0].status == "failed"
    assert stored.videos[0].error == "Видео удалено на RUTUBE"
    hist_entry = h_store.get("ep_del")
    assert hist_entry is not None
    assert hist_entry.status == "deleted"

    # 5. Гонка: run_manual с ignore_missing=True на уже удалённой карточке мягко возвращает []
    assert worker.run_manual("already_gone", ignore_missing=True) == []
    assert "очищена" in worker.get_snapshot().message.lower()
    with pytest.raises(KeyError):
        worker.run_manual("already_gone")


def test_worker_background_update_check_and_lock_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import threading
    import time
    from yt2rutube import worker as worker_module
    from yt2rutube.updater import ReleaseInfo, UpdateCheckResult

    cfg = load_config(root_dir=tmp_path)
    check_calls: list[str] = []
    check_done = threading.Event()

    def _fake_check(repo: str, current_version: str, client: Any = None) -> UpdateCheckResult:
        check_calls.append(repo)
        check_done.set()
        return UpdateCheckResult(
            current_version=current_version,
            update_available=True,
            latest=ReleaseInfo(
                version="2.0.0",
                tag_name="v2.0.0",
                html_url=f"https://github.com/{repo}/releases/tag/v2.0.0",
                notes="Новое обновление",
                installer_name="yt-to-rutube-Setup-2.0.0.exe",
                installer_url=f"https://github.com/{repo}/releases/download/v2.0.0/yt-to-rutube-Setup-2.0.0.exe",
                checksums_url=f"https://github.com/{repo}/releases/download/v2.0.0/SHA256SUMS.txt",
                published_at="2026-12-17T12:00:00Z",
            ),
            checked_at="2026-12-17T12:05:00Z",
            error=None,
        )

    monkeypatch.setattr(worker_module, "check_app_update", _fake_check)
    monkeypatch.setattr(worker_module, "get_yt_dlp_version", lambda _cfg: "2026.12.12")

    # 1. При auto_check_updates=False фоновая проверка не запускается
    save_config_overrides(tmp_path, {"auto_check_updates": False, "upload_engine": "browser"})
    worker_off = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        poll_interval_sec=0.05,
        initial_update_check_delay_sec=0.0,
        update_check_interval_sec=60.0,
    )
    assert worker_off._maybe_run_background_update_check() is False
    assert check_calls == []

    # 2. При state == "running" фоновая проверка тоже пропускается
    save_config_overrides(tmp_path, {"auto_check_updates": True, "upload_engine": "browser"})
    worker_off._update_snapshot(state="running")
    assert worker_off._maybe_run_background_update_check() is False
    assert check_calls == []

    # 3. В работающем _run_loop() тихая фоновая проверка срабатывает сама и обновляет снапшот и статус
    worker = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        poll_interval_sec=0.03,
        initial_update_check_delay_sec=0.0,
        update_check_interval_sec=3600.0,
    )
    worker.start()
    try:
        assert check_done.wait(timeout=3.0), "Фоновая проверка обновлений не сработала в _run_loop()"
        status = worker.get_updates_status()
        assert status["update_available"] is True
        assert status["latest"]["version"] == "2.0.0"
        assert status["yt_dlp_version"] == "2026.12.12"
        snap = worker.get_snapshot()
        assert snap.update_available is True
        assert snap.latest_version == "2.0.0"
    finally:
        worker.stop()

    # 4. Во время update_yt_dlp_now захвачен _profile_lock (конкурентные операции получают ProfileBusyError)
    started_ytdlp = threading.Event()
    release_ytdlp = threading.Event()

    def _slow_ytdlp_update(c: Any, on_progress: Any = None, client: Any = None) -> dict[str, Any]:
        if on_progress:
            on_progress(50.0)
        started_ytdlp.set()
        assert release_ytdlp.wait(timeout=5.0)
        return {
            "updated": True,
            "version": "2026.12.17",
            "previous_version": "2026.12.12",
            "release_tag": "2026.12.17",
            "path": str(c.bin_dir / "yt-dlp.exe"),
        }

    monkeypatch.setattr(worker_module, "update_yt_dlp_binary", _slow_ytdlp_update)

    result_box: dict[str, Any] = {}

    def _run_ytdlp() -> None:
        result_box["res"] = worker.update_yt_dlp_now()

    t = threading.Thread(target=_run_ytdlp, daemon=True)
    t.start()
    assert started_ytdlp.wait(timeout=3.0)
    try:
        # Пока идёт замена yt-dlp.exe, повторное обновление и операции профиля блокируются,
        # а get_updates_status() читается свободно без дедлока!
        mid_status = worker.get_updates_status(include_yt_dlp_version=False)
        assert mid_status["update_in_progress"] is True
        assert mid_status["operation"]["kind"] == "yt_dlp"

        with pytest.raises(ProfileBusyError):
            worker.update_yt_dlp_now()
        with pytest.raises(ProfileBusyError):
            worker.install_app_update()
        with pytest.raises(ProfileBusyError):
            worker.open_rutube_login(blocking=False)
    finally:
        release_ytdlp.set()
        t.join(timeout=3.0)

    assert result_box["res"]["updated"] is True
    assert result_box["res"]["version"] == "2026.12.17"
    assert worker.get_updates_status(include_yt_dlp_version=False)["update_in_progress"] is False


def test_worker_invalidates_update_cache_when_github_release_repo_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube import worker as worker_module
    from yt2rutube.updater import ReleaseInfo, UpdateCheckResult

    cfg = load_config(root_dir=tmp_path)
    checked_repos: list[str] = []

    def _fake_check(repo: str, current_version: str, client: Any = None) -> UpdateCheckResult:
        checked_repos.append(repo)
        ver = "1.5.0" if repo == "Ozimnadius/yt-to-rutube" else "2.1.0"
        return UpdateCheckResult(
            current_version=current_version,
            update_available=True,
            latest=ReleaseInfo(
                version=ver,
                tag_name=f"v{ver}",
                html_url=f"https://github.com/{repo}/releases/tag/v{ver}",
                notes="",
                installer_name=f"yt-to-rutube-Setup-{ver}.exe",
                installer_url=f"https://github.com/{repo}/releases/download/v{ver}/yt-to-rutube-Setup-{ver}.exe",
                checksums_url=f"https://github.com/{repo}/releases/download/v{ver}/SHA256SUMS.txt",
                published_at="2026-12-17T12:00:00Z",
            ),
            checked_at="2026-12-17T12:20:00Z",
            error=None,
        )

    monkeypatch.setattr(worker_module, "check_app_update", _fake_check)
    monkeypatch.setattr(worker_module, "is_frozen_app", lambda: False)

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    first = worker.check_updates_now(include_yt_dlp_version=False)
    assert first["latest"]["version"] == "1.5.0"
    assert checked_repos == ["Ozimnadius/yt-to-rutube"]

    # Меняем github_release_repo в настройках -> старый кэш не отдаётся в get_updates_status
    save_config_overrides(tmp_path, {"github_release_repo": "OtherOrg/yt-to-rutube-fork"})
    stale_status = worker.get_updates_status(include_yt_dlp_version=False)
    assert stale_status["github_release_repo"] == "OtherOrg/yt-to-rutube-fork"
    assert stale_status["update_available"] is False
    assert stale_status["latest"] is None
    assert stale_status["checked_at"] is None

    # install_app_update обязан перепроверить новый репозиторий, а не брать устаревший кэш
    install_res = worker.install_app_update()
    assert install_res["mode"] == "dev"
    assert install_res["version"] == "2.1.0"
    assert install_res["release_url"] == "https://github.com/OtherOrg/yt-to-rutube-fork/releases/tag/v2.1.0"
    assert checked_repos == ["Ozimnadius/yt-to-rutube", "OtherOrg/yt-to-rutube-fork"]


def test_worker_yandex_disk_auth_sync_tombstones_and_disconnect(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    from yt2rutube import worker as worker_module
    from yt2rutube.yandex_disk import (
        TombstoneStore,
        YandexAuthTokens,
        YandexSyncResult,
        YandexTokenStore,
    )

    cfg = load_config(root_dir=tmp_path)
    q_store = QueueStore(cfg.queue_path)
    item = q_store.add_single(_queue_video(1))

    sync_calls: list[str] = []

    class FakeYandexClient:
        def load_sync_state(self, profile_dir: Path) -> dict[str, Any]:
            state_file = Path(profile_dir) / "yandex_sync_state.json"
            if not state_file.is_file():
                return {"files": {}, "last_synced_at": None}
            return json.loads(state_file.read_text(encoding="utf-8"))

        def clear_sync_state(self, profile_dir: Path) -> None:
            (Path(profile_dir) / "yandex_sync_state.json").unlink(missing_ok=True)

        def sync_all(self, active_cfg: AppConfig, client: Any = None) -> YandexSyncResult:
            sync_calls.append("sync")
            tokens = YandexTokenStore(active_cfg.profile_dir).load()
            if tokens is None:
                return YandexSyncResult(status="disabled", message="Не подключён")
            (active_cfg.profile_dir / "yandex_sync_state.json").write_text(
                json.dumps({"files": {}, "last_synced_at": "2026-12-17T12:30:00Z"}),
                encoding="utf-8",
            )
            return YandexSyncResult(
                status="synced",
                pulled=[],
                pushed=["queue.json"],
                login=tokens.login,
                synced_at="2026-12-17T12:30:00Z",
                message="База синхронизирована с Яндекс Диском",
            )

    monkeypatch.setattr(
        worker_module,
        "exchange_code_for_token",
        lambda code, verifier, client_id=..., client=None: YandexAuthTokens(
            access_token="tok_worker_1",
            refresh_token="ref_worker_1",
            expires_at="2027-01-01T00:00:00Z",
        ),
    )
    monkeypatch.setattr(
        worker_module,
        "get_disk_info",
        lambda token, client=None: {"login": "demo-worker", "display_name": "Демо"},
    )

    class SimpleUploader:
        def upload_video(self, downloaded: DownloadedVideo, **_kw) -> UploadResult:
            return UploadResult(rutube_url="https://rutube.ru/video/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/", status="published")

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: SimpleUploader(),
        downloader=_make_fake_downloader(tmp_path),
        fetcher=lambda url, _c: _meta(url.rsplit("/", 1)[-1]),
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        yandex_sync_client=FakeYandexClient(),
    )

    # 1. Изначально отключено
    init_st = worker.get_yandex_disk_status()
    assert init_st["enabled"] is False
    assert worker.get_snapshot().cloud_sync_enabled is False

    # 2. Старт и завершение PKCE-авторизации -> сохраняет токен и делает первую синхронизацию
    started = worker.start_yandex_disk_auth()
    assert started["auth_url"].startswith("https://oauth.yandex.ru/authorize?")
    assert started["expires_in_sec"] == 900

    completed = worker.complete_yandex_disk_auth("1234567")
    assert completed["cloud_sync"]["enabled"] is True
    assert completed["cloud_sync"]["login"] == "demo-worker"
    assert completed["sync"]["status"] == "synced"
    assert worker.get_snapshot().cloud_sync_enabled is True
    assert worker.get_snapshot().cloud_sync_login == "demo-worker"
    assert len(sync_calls) == 1

    # 3. При state == "running" ручная синхронизация возвращает ProfileBusyError
    worker._update_snapshot(state="running")
    with pytest.raises(ProfileBusyError):
        worker.sync_yandex_disk_now()
    worker._update_snapshot(state="idle")

    # 4. Публикация карточки очереди фиксирует tombstone на удалённую карточку и пушит в облако
    done_item = worker.process_item(item.id, trigger="manual")
    assert done_item.status == "published"
    ts_data = TombstoneStore(cfg.profile_dir).load()
    assert item.id in ts_data["queue_deleted"]
    assert len(sync_calls) >= 2

    # 5. Отключение удаляет токены и sync_state, НЕ трогая history.json
    assert cfg.history_path.is_file()
    history_before = cfg.history_path.read_text(encoding="utf-8")
    disc = worker.disconnect_yandex_disk()
    assert disc["disconnected"] is True
    assert disc["cloud_sync"]["enabled"] is False
    assert not (cfg.profile_dir / "yandex_disk_auth.json").exists()
    assert not (cfg.profile_dir / "yandex_sync_state.json").exists()
    assert cfg.history_path.read_text(encoding="utf-8") == history_before


def test_worker_yandex_disk_background_loop_and_schedule_dedup(tmp_path: Path) -> None:
    import threading
    from yt2rutube.yandex_disk import YandexAuthTokens, YandexSyncResult, YandexTokenStore

    cfg = load_config(root_dir=tmp_path)
    save_config_overrides(
        tmp_path,
        {
            "schedule_enabled": True,
            "schedule_time": "18:00",
            "daily_limit": 1,
            "upload_engine": "browser",
            "auto_check_updates": False,
        },
    )
    YandexTokenStore(cfg.profile_dir).save(
        YandexAuthTokens(
            access_token="tok_bg",
            refresh_token="ref_bg",
            expires_at="2027-01-01T00:00:00Z",
            login="demo-bg",
        )
    )
    QueueStore(cfg.queue_path).add_single(_queue_video(1))

    bg_synced = threading.Event()
    pull_history_on_sync = {"enabled": False}

    class BgFakeClient:
        def load_sync_state(self, _profile_dir: Path) -> dict[str, Any]:
            return {"files": {}, "last_synced_at": None}

        def clear_sync_state(self, _profile_dir: Path) -> None:
            pass

        def sync_all(self, active_cfg: AppConfig, client: Any = None) -> YandexSyncResult:
            bg_synced.set()
            pulled: list[str] = []
            if pull_history_on_sync["enabled"]:
                # Симулируем, что 2-й ПК уже закрыл сегодняшнее расписание!
                HistoryStore(active_cfg.history_path).record(
                    HistoryEntry(
                        youtube_id="already_from_pc2",
                        youtube_url="https://youtu.be/already_from_pc2",
                        title="Слот со 2-го ПК",
                        category="Аниме",
                        status="published",
                        rutube_url="https://rutube.ru/video/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/",
                        uploaded_at="2026-12-17T18:01:00Z",
                        trigger="scheduled",
                    )
                )
                pulled = ["history.json"]
            return YandexSyncResult(
                status="synced" if pulled else "noop",
                pulled=pulled,
                pushed=[],
                login="demo-bg",
                synced_at="2026-12-17T18:05:00Z",
                message="Синхронизировано",
            )

    fixed_now = datetime(2026, 12, 17, 18, 10, 0, tzinfo=timezone.utc)
    worker = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        clock=lambda: fixed_now,
        poll_interval_sec=0.03,
        cloud_sync_interval_sec=0.05,
        yandex_sync_client=BgFakeClient(),
    )

    # 1. В _run_loop() фоновая синхронизация стартует сама
    worker.start()
    try:
        assert bg_synced.wait(timeout=3.0), "Фоновая синхронизация Яндекс Диска не запустилась в _run_loop()"
        assert worker.get_snapshot().cloud_sync_enabled is True
        assert worker.get_snapshot().cloud_sync_login == "demo-bg"
    finally:
        worker.stop()

    # 2. В tick_schedule() синхронизация с Яндекс Диском подтягивает закрытый 2-м ПК слот -> limit_reached
    pull_history_on_sync["enabled"] = True
    assert worker.tick_schedule() == "limit_reached"


def test_worker_reload_data_dir_clears_yandex_sync_state(tmp_path: Path) -> None:
    """Регрессия: при смене data_dir старый yandex_sync_state.json очищается."""
    import json

    cfg = load_config(root_dir=tmp_path)
    state_file = cfg.profile_dir / "yandex_sync_state.json"
    state_file.write_text(
        json.dumps({"files": {"history.json": {"remote_md5": "old"}}, "last_synced_at": "2026-12-17T10:00:00Z"}),
        encoding="utf-8",
    )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
    )

    # Повторное указание той же папки не сбрасывает кэш
    worker.reload_data_dir(str(cfg.data_dir), copy_missing=False)
    assert state_file.is_file()

    # Смена на новую папку сбрасывает yandex_sync_state.json
    new_dir = tmp_path / "external_data"
    worker.reload_data_dir(str(new_dir), copy_missing=True)
    assert not state_file.exists()


def test_worker_disconnect_race_with_active_sync_does_not_resurrect_enabled_or_state(
    tmp_path: Path,
) -> None:
    """Регрессия: disconnect_yandex_disk() во время активного sync_all() не даёт воскресить статус/кэш."""
    import json
    import threading
    from yt2rutube.yandex_disk import YandexAuthTokens, YandexSyncResult, YandexTokenStore

    cfg = load_config(root_dir=tmp_path)
    YandexTokenStore(cfg.profile_dir).save(
        YandexAuthTokens(
            access_token="tok_race",
            refresh_token="ref_race",
            expires_at="2027-01-01T00:00:00Z",
            login="demo-race",
        )
    )

    sync_started = threading.Event()
    allow_finish = threading.Event()

    class SlowRaceYandexClient:
        def load_sync_state(self, profile_dir: Path) -> dict[str, Any]:
            state_file = Path(profile_dir) / "yandex_sync_state.json"
            if not state_file.is_file():
                return {"files": {}, "last_synced_at": None}
            return json.loads(state_file.read_text(encoding="utf-8"))

        def clear_sync_state(self, profile_dir: Path) -> None:
            (Path(profile_dir) / "yandex_sync_state.json").unlink(missing_ok=True)

        def sync_all(self, active_cfg: AppConfig, client: Any = None) -> YandexSyncResult:
            sync_started.set()
            assert allow_finish.wait(timeout=5.0)
            # Симулируем, что сетевой цикл успел записать sync_state до своего завершения
            (active_cfg.profile_dir / "yandex_sync_state.json").write_text(
                json.dumps({"files": {}, "last_synced_at": "2026-12-17T12:00:00Z"}),
                encoding="utf-8",
            )
            return YandexSyncResult(
                status="synced",
                pulled=[],
                pushed=["history.json"],
                login="demo-race",
                synced_at="2026-12-17T12:00:00Z",
                message="Синхронизировано",
            )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_pull_ok,
        git_pusher=_noop_git_ok,
        yandex_sync_client=SlowRaceYandexClient(),
    )

    bg_thread = threading.Thread(target=worker.sync_yandex_disk_now, daemon=True)
    bg_thread.start()
    assert sync_started.wait(timeout=3.0)

    # Во время активного sync_all() пользователь нажимает «Отключить»
    disc = worker.disconnect_yandex_disk()
    assert disc["disconnected"] is True

    allow_finish.set()
    bg_thread.join(timeout=3.0)
    assert not bg_thread.is_alive()

    # Статус должен остаться отключённым, а yandex_sync_state.json - удалённым!
    assert worker.get_snapshot().cloud_sync_enabled is False
    assert worker.get_snapshot().cloud_sync_status == "disabled"
    assert worker.get_yandex_disk_status()["enabled"] is False
    assert not (cfg.profile_dir / "yandex_sync_state.json").exists()





