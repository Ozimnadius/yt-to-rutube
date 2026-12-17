"""Тесты CLI-интерфейса и оркестрации очереди ссылок."""

import json
from pathlib import Path

import pytest

from yt2rutube import cli as cli_module
from yt2rutube.cli import main, mark_done, parse_urls_file, prepare_video, sync_urls
from yt2rutube.config import load_config
from yt2rutube.downloader import DownloadError, DownloadedVideo, VideoMetadata
from yt2rutube.git_sync import GitSyncResult
from yt2rutube.history import HistoryEntry, HistoryStore
from yt2rutube.uploader import AuthRequiredError, UploadResult


def _meta(vid: str, title: str = "Ролик") -> VideoMetadata:
    return VideoMetadata(
        youtube_id=vid,
        youtube_url=f"https://youtu.be/{vid}",
        title=title,
        description="Описание",
        youtube_categories=["Science & Technology"],
        tags=["python"],
        duration_sec=30,
    )


def _downloaded(tmp_path: Path, vid: str, title: str = "Ролик") -> DownloadedVideo:
    work_dir = tmp_path / "tmp" / vid
    work_dir.mkdir(parents=True, exist_ok=True)
    vpath = work_dir / "video.mp4"
    vpath.write_bytes(b"mp4")
    return DownloadedVideo(
        metadata=_meta(vid, title),
        video_path=vpath,
        thumbnail_path=None,
        work_dir=work_dir,
    )


def test_parse_urls_file_ignores_blank_lines_and_comments(tmp_path: Path) -> None:
    urls_file = tmp_path / "urls.txt"
    urls_file.write_text(
        "\n# комментарий\n  https://youtu.be/aaa  \n\n  # ещё комментарий\nhttps://www.youtube.com/shorts/bbb\n",
        encoding="utf-8",
    )

    assert parse_urls_file(urls_file) == [
        "https://youtu.be/aaa",
        "https://www.youtube.com/shorts/bbb",
    ]


def test_sync_skips_already_published_without_force_and_retries_failed(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    store = HistoryStore(cfg.history_path)
    store.record(
        HistoryEntry(
            youtube_id="done1",
            youtube_url="https://youtu.be/done1",
            title="Уже залито",
            category="Технологии и интернет",
            status="published",
            rutube_url="https://rutube.ru/video/done1/",
            uploaded_at="2026-12-16T10:00:00Z",
        )
    )
    store.record(
        HistoryEntry(
            youtube_id="fail1",
            youtube_url="https://youtu.be/fail1",
            title="Упавшее ранее",
            category="Технологии и интернет",
            status="failed",
            rutube_url=None,
            uploaded_at="2026-12-16T10:01:00Z",
            error="Сбой",
        )
    )

    downloaded_ids: list[str] = []

    def fake_fetch(url: str, _cfg) -> VideoMetadata:
        vid = url.rsplit("/", 1)[-1]
        return _meta(vid)

    def fake_download(url: str, _cfg, max_height=None, metadata=None) -> DownloadedVideo:
        vid = metadata.youtube_id
        downloaded_ids.append(vid)
        return _downloaded(tmp_path, vid)

    class FakeUploader:
        def upload_video(self, dl: DownloadedVideo, category: str, draft: bool = False) -> UploadResult:
            return UploadResult(rutube_url=f"https://rutube.ru/video/{dl.metadata.youtube_id}/", status="published")

    results = sync_urls(
        urls=["https://youtu.be/done1", "https://youtu.be/fail1"],
        config=cfg,
        history=store,
        uploader=FakeUploader(),
        fetcher=fake_fetch,
        downloader=fake_download,
    )

    assert [r.status for r in results] == ["skipped", "published"]
    assert downloaded_ids == ["fail1"]
    assert store.is_published("fail1") is True


def test_sync_downloads_uploads_records_history_and_cleans_tmp(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    store = HistoryStore(cfg.history_path)
    created_dirs: list[Path] = []

    def fake_fetch(url: str, _cfg) -> VideoMetadata:
        return _meta("vid99", title="Python урок")

    def fake_download(url: str, _cfg, max_height=None, metadata=None) -> DownloadedVideo:
        dl = _downloaded(tmp_path, "vid99", title="Python урок")
        created_dirs.append(dl.work_dir)
        return dl

    class FakeUploader:
        def upload_video(self, dl: DownloadedVideo, category: str, draft: bool = False) -> UploadResult:
            return UploadResult(rutube_url="https://rutube.ru/video/99/", status="published")

    results = sync_urls(
        urls=["https://youtu.be/vid99"],
        config=cfg,
        history=store,
        uploader=FakeUploader(),
        fetcher=fake_fetch,
        downloader=fake_download,
    )

    assert len(results) == 1
    assert results[0].status == "published"
    assert results[0].rutube_url == "https://rutube.ru/video/99/"
    assert store.is_published("vid99") is True
    assert created_dirs and not created_dirs[0].exists()


def test_sync_stops_batch_immediately_on_auth_required(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    store = HistoryStore(cfg.history_path)
    fetched: list[str] = []

    def fake_fetch(url: str, _cfg) -> VideoMetadata:
        vid = url.rsplit("/", 1)[-1]
        fetched.append(vid)
        return _meta(vid)

    def fake_download(url: str, _cfg, max_height=None, metadata=None) -> DownloadedVideo:
        return _downloaded(tmp_path, metadata.youtube_id)

    class AuthFailingUploader:
        def upload_video(self, dl: DownloadedVideo, category: str, draft: bool = False) -> UploadResult:
            raise AuthRequiredError("Нужен вход в Rutube")

    results = sync_urls(
        urls=["https://youtu.be/first", "https://youtu.be/second"],
        config=cfg,
        history=store,
        uploader=AuthFailingUploader(),
        fetcher=fake_fetch,
        downloader=fake_download,
    )

    assert fetched == ["first"]
    assert len(results) == 1
    assert results[0].status == "auth_required"
    assert store.is_published("first") is False


def test_sync_continues_batch_after_single_download_error(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    store = HistoryStore(cfg.history_path)

    def fake_fetch(url: str, _cfg) -> VideoMetadata:
        if "broken" in url:
            raise DownloadError("Видео недоступно")
        return _meta("ok2")

    def fake_download(url: str, _cfg, max_height=None, metadata=None) -> DownloadedVideo:
        return _downloaded(tmp_path, metadata.youtube_id)

    class FakeUploader:
        def upload_video(self, dl: DownloadedVideo, category: str, draft: bool = False) -> UploadResult:
            return UploadResult(rutube_url="https://rutube.ru/video/ok2/", status="published")

    results = sync_urls(
        urls=["https://youtu.be/broken", "https://youtu.be/ok2"],
        config=cfg,
        history=store,
        uploader=FakeUploader(),
        fetcher=fake_fetch,
        downloader=fake_download,
    )

    assert [r.status for r in results] == ["failed", "published"]
    assert store.is_published("ok2") is True


def test_prepare_video_returns_ready_payload_with_truncated_fields(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.title_max_len = 40
    store = HistoryStore(cfg.history_path)

    long_title = "Очень длинный заголовок ролика по программированию на Python для начинающих"

    def fake_fetch(url: str, _cfg) -> VideoMetadata:
        return _meta("prep1", title=long_title)

    def fake_download(url: str, _cfg, max_height=None, metadata=None) -> DownloadedVideo:
        return _downloaded(tmp_path, "prep1", title=long_title)

    payload = prepare_video(
        url="https://youtu.be/prep1",
        config=cfg,
        history=store,
        fetcher=fake_fetch,
        downloader=fake_download,
    )

    assert payload["status"] == "ready"
    assert payload["youtube_id"] == "prep1"
    assert len(payload["title"]) <= 40
    assert payload["category"] == "Технологии и интернет"
    assert Path(payload["video_path"]).is_file()


def test_prepare_video_skips_already_published(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    store = HistoryStore(cfg.history_path)
    store.record(
        HistoryEntry(
            youtube_id="dup1",
            youtube_url="https://youtu.be/dup1",
            title="Уже есть",
            category="Разное",
            status="published",
            rutube_url="https://rutube.ru/video/dup1/",
            uploaded_at="2026-12-16T10:00:00Z",
        )
    )

    payload = prepare_video(
        url="https://youtu.be/dup1",
        config=cfg,
        history=store,
        fetcher=lambda url, _cfg: _meta("dup1"),
        downloader=lambda *a, **kw: pytest.fail("Не должен скачивать дубль"),
    )

    assert payload["status"] == "skipped"
    assert payload["rutube_url"] == "https://rutube.ru/video/dup1/"


def test_mark_done_records_history_and_cleans_tmp_dir(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    store = HistoryStore(cfg.history_path)
    work_dir = cfg.tmp_dir / "vid77"
    work_dir.mkdir(parents=True, exist_ok=True)
    (work_dir / "video.mp4").write_bytes(b"mp4")

    entry = mark_done(
        youtube_id="vid77",
        youtube_url="https://youtu.be/vid77",
        title="Готовый ролик",
        category="Технологии и интернет",
        rutube_url="https://rutube.ru/video/77/",
        status="published",
        config=cfg,
        history=store,
        clean=True,
    )

    assert entry.status == "published"
    assert store.is_published("vid77") is True
    assert not work_dir.exists()


def test_cli_mark_done_calls_git_sync_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = load_config(root_dir=tmp_path)
    calls: list[dict] = []

    def fake_sync_files(repo_dir: Path, paths: list[Path], message: str, push: bool = True) -> GitSyncResult:
        calls.append({"repo_dir": repo_dir, "paths": paths, "message": message, "push": push})
        return GitSyncResult(
            status="synced",
            committed=True,
            pushed=True,
            commit_hash="abc1234",
            message="Отправлено",
        )

    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr(cli_module, "sync_files", fake_sync_files)

    exit_code = main(
        [
            "mark-done",
            "vid10",
            "--url",
            "https://youtu.be/vid10",
            "--title",
            "Новый ролик",
            "--category",
            "Аниме",
            "--rutube-url",
            "https://rutube.ru/video/10/",
            "--status",
            "published",
        ]
    )

    assert exit_code == 0
    assert len(calls) == 1
    assert calls[0]["repo_dir"] == cfg.root_dir
    assert calls[0]["paths"] == [cfg.history_path]
    assert calls[0]["message"] == "chore(history): отметить published vid10"
    assert calls[0]["push"] is True

    payload = json.loads(capsys.readouterr().out)
    assert payload["youtube_id"] == "vid10"
    assert payload["git_sync"]["status"] == "synced"
    assert payload["git_sync"]["commit_hash"] == "abc1234"


def test_cli_mark_done_respects_no_git_sync_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = load_config(root_dir=tmp_path)

    def fail_sync(*_a, **_kw) -> GitSyncResult:
        pytest.fail("sync_files не должен вызываться при --no-git-sync")

    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr(cli_module, "sync_files", fail_sync)

    exit_code = main(
        [
            "mark-done",
            "vid11",
            "--url",
            "https://youtu.be/vid11",
            "--title",
            "Локальный ролик",
            "--category",
            "Разное",
            "--status",
            "published",
            "--no-git-sync",
        ]
    )

    assert exit_code == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["git_sync"]["status"] == "disabled"
    assert payload["git_sync"]["committed"] is False
    assert payload["git_sync"]["pushed"] is False


def test_cli_mark_done_returns_zero_and_keeps_history_when_push_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cfg = load_config(root_dir=tmp_path)

    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr(
        cli_module,
        "sync_files",
        lambda *_a, **_kw: GitSyncResult(
            status="push_failed",
            committed=True,
            pushed=False,
            commit_hash="def5678",
            message="Нет сети",
        ),
    )

    exit_code = main(
        [
            "mark-done",
            "vid12",
            "--url",
            "https://youtu.be/vid12",
            "--title",
            "Офлайн ролик",
            "--category",
            "Аниме",
            "--rutube-url",
            "https://rutube.ru/video/12/",
            "--status",
            "published",
        ]
    )

    assert exit_code == 0
    assert HistoryStore(cfg.history_path).is_published("vid12") is True
    payload = json.loads(capsys.readouterr().out)
    assert payload["git_sync"]["status"] == "push_failed"
    assert payload["git_sync"]["committed"] is True
    assert payload["git_sync"]["pushed"] is False

