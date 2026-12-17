"""Тесты модуля загрузки видео и метаданных с YouTube."""

import json
import subprocess
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from yt2rutube.config import load_config
from yt2rutube.downloader import (
    DownloadError,
    VideoMetadata,
    _resolve_yt_dlp_bin,
    download_video,
    fetch_metadata,
    truncate_text,
)


def test_truncate_text_short_and_empty() -> None:
    assert truncate_text("", 100) == ""
    assert truncate_text("   ", 100) == ""
    assert truncate_text("  Короткий заголовок  ", 100) == "Короткий заголовок"


def test_truncate_text_cuts_at_word_boundary() -> None:
    text = "Очень длинное название видео про автоматизацию загрузки роликов на Rutube " * 3
    result = truncate_text(text, 100)

    assert len(result) <= 100
    assert result.endswith("...")
    # Не режет посреди слова перед многоточием
    body = result[:-3]
    assert not body.endswith(" ")
    assert text.strip().startswith(body)

    # Одно длинное слово без пробелов всё равно укладывается в лимит
    single_word = "а" * 150
    cut_word = truncate_text(single_word, 100)
    assert len(cut_word) == 100


def test_fetch_metadata_parses_yt_dlp_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.cookies_from_browser = "chrome"
    cfg.proxy = "http://127.0.0.1:8080"

    payload = {
        "id": "jNQXAC9IVRw",
        "title": "Me at the zoo",
        "description": "Описание ролика",
        "categories": ["Film & Animation"],
        "tags": ["zoo", "elephants"],
        "duration": 19,
    }
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        captured_cmds.append(cmd)
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(payload, ensure_ascii=False),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    meta = fetch_metadata("https://youtu.be/jNQXAC9IVRw", cfg)

    assert meta == VideoMetadata(
        youtube_id="jNQXAC9IVRw",
        youtube_url="https://youtu.be/jNQXAC9IVRw",
        title="Me at the zoo",
        description="Описание ролика",
        youtube_categories=["Film & Animation"],
        tags=["zoo", "elephants"],
        duration_sec=19,
    )
    assert captured_cmds
    cmd = captured_cmds[0]
    assert "--dump-json" in cmd
    assert "--no-playlist" in cmd
    assert "--cookies-from-browser" in cmd and "chrome" in cmd
    assert "--proxy" in cmd and "http://127.0.0.1:8080" in cmd


def test_download_video_converts_webp_thumbnail_to_jpg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    payload = {
        "id": "vid123",
        "title": "Тестовое видео",
        "description": "Текст",
        "categories": ["Science & Technology"],
        "tags": ["python"],
        "duration": 60,
    }
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if Path(cmd[0]).stem == "yt-dlp" and "--dump-json" in cmd:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(payload), stderr=""
            )
        if Path(cmd[0]).stem == "yt-dlp":
            work_dir = cfg.tmp_dir / "vid123"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "video.mp4").write_bytes(b"fake-mp4")
            (work_dir / "video.webp").write_bytes(b"fake-webp")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        if cmd[0] == "ffmpeg":
            out_path = Path(cmd[-1])
            out_path.write_bytes(b"fake-jpg")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        raise AssertionError(f"Неожиданная команда: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = download_video("https://www.youtube.com/watch?v=vid123", cfg, max_height=720)

    assert result.metadata.youtube_id == "vid123"
    assert result.video_path == cfg.tmp_dir / "vid123" / "video.mp4"
    assert result.thumbnail_path == cfg.tmp_dir / "vid123" / "thumbnail.jpg"
    assert result.thumbnail_path.is_file()
    assert any(c[0] == "ffmpeg" for c in calls)
    # Проверяем проброс ограничения высоты 720, приоритет https и русской дорожки
    yt_download_cmd = calls[1]
    assert any("height<=720" in arg and "protocol=https" in arg for arg in yt_download_cmd)
    assert any("language^=ru" in arg for arg in yt_download_cmd)
    assert "-S" in yt_download_cmd


def test_download_video_handles_missing_thumbnail(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    payload = {
        "id": "no_thumb",
        "title": "Без обложки",
        "description": "",
        "categories": [],
        "tags": [],
        "duration": 10,
    }

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        if "--dump-json" in cmd:
            return subprocess.CompletedProcess(
                args=cmd, returncode=0, stdout=json.dumps(payload), stderr=""
            )
        work_dir = cfg.tmp_dir / "no_thumb"
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "video.mp4").write_bytes(b"fake-mp4")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    monkeypatch.setattr(subprocess, "run", fake_run)

    result = download_video("https://youtu.be/no_thumb", cfg)

    assert result.video_path.is_file()
    assert result.thumbnail_path is None


def test_download_video_raises_on_yt_dlp_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    mock_run = MagicMock(
        return_value=subprocess.CompletedProcess(
            args=["yt-dlp"], returncode=1, stdout="", stderr="ERROR: Video unavailable"
        )
    )
    monkeypatch.setattr(subprocess, "run", mock_run)

    with pytest.raises(DownloadError, match="Video unavailable"):
        download_video("https://youtu.be/broken", cfg)


def test_resolve_yt_dlp_prefers_venv_binary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    fake_scripts = tmp_path / "Scripts"
    fake_scripts.mkdir()
    fake_python = fake_scripts / "python.exe"
    fake_yt = fake_scripts / "yt-dlp.exe"
    fake_python.write_bytes(b"")
    fake_yt.write_bytes(b"")

    monkeypatch.setattr("yt2rutube.downloader.sys.executable", str(fake_python))
    assert _resolve_yt_dlp_bin() == str(fake_yt)


def test_download_video_uses_bundled_ffmpeg_for_webp_thumbnail_conversion(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app_dir = tmp_path / "app"
    bundle_bin = tmp_path / "bundle" / "bin"
    bundle_bin.mkdir(parents=True)
    bundled_ffmpeg = bundle_bin / "ffmpeg.exe"
    bundled_ffmpeg.write_bytes(b"")

    cfg = load_config(root_dir=app_dir)
    cfg.bundle_dir = tmp_path / "bundle"
    meta = VideoMetadata("web1", "https://youtu.be/web1", "WebP обложка", "", [], [], 30)
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        calls.append(cmd)
        if Path(cmd[0]).stem == "yt-dlp":
            work_dir = cfg.tmp_dir / "web1"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "video.mp4").write_bytes(b"mp4")
            (work_dir / "video.webp").write_bytes(b"webp")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        if Path(cmd[0]) == bundled_ffmpeg:
            Path(cmd[-1]).write_bytes(b"jpg")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        raise AssertionError(f"Неожиданная команда: {cmd}")

    monkeypatch.setattr(subprocess, "run", fake_run)

    res = download_video("https://youtu.be/web1", cfg, metadata=meta)
    assert res.thumbnail_path == cfg.tmp_dir / "web1" / "thumbnail.jpg"
    assert any(Path(c[0]) == bundled_ffmpeg for c in calls)
    assert "--ffmpeg-location" in calls[0]
    assert str(bundle_bin) in calls[0]


def test_fetch_metadata_captures_thumbnail_url_and_fetch_playlist_entries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from yt2rutube.downloader import fetch_playlist_entries

    cfg = load_config(root_dir=tmp_path)
    meta_payload = {
        "id": "abc999",
        "title": "Ролик с превью",
        "description": "Текст",
        "categories": ["Film & Animation"],
        "tags": [],
        "duration": 300,
        "thumbnail": "https://i.ytimg.com/vi/abc999/hqdefault.jpg",
    }
    playlist_payload = {
        "title": "Аниме марафон",
        "entries": [
            {"id": "v1", "title": "Часть 1", "url": "https://www.youtube.com/watch?v=v1"},
            {"id": "", "title": "Deleted video"},
            None,
            {"id": "v2", "title": "Часть 2"},
        ],
    }
    captured_cmds: list[list[str]] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        captured_cmds.append(cmd)
        if "--flat-playlist" in cmd:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps(playlist_payload, ensure_ascii=False),
                stderr="",
            )
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=0,
            stdout=json.dumps(meta_payload, ensure_ascii=False),
            stderr="",
        )

    monkeypatch.setattr(subprocess, "run", fake_run)

    meta = fetch_metadata("https://youtu.be/abc999", cfg)
    assert meta.thumbnail_url == "https://i.ytimg.com/vi/abc999/hqdefault.jpg"

    pl_title, entries = fetch_playlist_entries(
        "https://www.youtube.com/playlist?list=PL123",
        cfg,
    )
    assert pl_title == "Аниме марафон"
    assert entries == [
        {"youtube_id": "v1", "url": "https://www.youtube.com/watch?v=v1", "title": "Часть 1"},
        {"youtube_id": "v2", "url": "https://www.youtube.com/watch?v=v2", "title": "Часть 2"},
    ]
    pl_cmd = captured_cmds[1]
    assert "--flat-playlist" in pl_cmd
    assert "--dump-single-json" in pl_cmd
    assert "--no-playlist" not in pl_cmd


def test_download_video_streams_progress_via_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    meta = VideoMetadata(
        youtube_id="prog1",
        youtube_url="https://youtu.be/prog1",
        title="Тест прогресса",
        description="",
        youtube_categories=[],
        tags=[],
        duration_sec=60,
    )
    progress_updates: list[float] = []
    popen_cmds: list[list[str]] = []

    class FakePopen:
        def __init__(self, cmd: list[str], **kwargs) -> None:
            popen_cmds.append(cmd)
            work_dir = cfg.tmp_dir / "prog1"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "video.mp4").write_bytes(b"fake-mp4")
            self.stdout = iter(
                [
                    "[youtube] prog1: Downloading webpage\n",
                    "[download]  15.5% of  120.00MiB at  10.00MiB/s ETA 00:10\n",
                    "[download]  75.0% of  120.00MiB at  12.00MiB/s ETA 00:02\n",
                    "[download] 100% of  120.00MiB in 00:10\n",
                ]
            )
            self.returncode = 0

        def wait(self) -> int:
            return self.returncode

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(subprocess, "Popen", FakePopen)

    res = download_video(
        "https://youtu.be/prog1",
        cfg,
        metadata=meta,
        on_progress=lambda pct, _line: progress_updates.append(pct),
    )

    assert res.video_path.is_file()
    assert progress_updates == [15.5, 75.0, 100.0]
    assert popen_cmds and "--newline" in popen_cmds[0]


def test_downloader_passes_create_no_window_and_devnull_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yt2rutube.downloader as dl

    cfg = load_config(root_dir=tmp_path)
    monkeypatch.setattr(dl.sys, "platform", "win32")
    monkeypatch.setattr(dl.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    run_kwargs_log: list[dict] = []
    popen_kwargs_log: list[dict] = []

    def fake_run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        run_kwargs_log.append(dict(kwargs))
        if "--flat-playlist" in cmd:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({"title": "ПЛ", "entries": [{"id": "a1", "title": "В1"}]}),
                stderr="",
            )
        if "--dump-json" in cmd:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=0,
                stdout=json.dumps({"id": "w1", "title": "Тест", "description": "", "duration": 10}),
                stderr="",
            )
        if cmd[0] == "ffmpeg":
            Path(cmd[-1]).write_bytes(b"jpg")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")
        work_dir = cfg.tmp_dir / "w1"
        work_dir.mkdir(parents=True, exist_ok=True)
        (work_dir / "video.mp4").write_bytes(b"mp4")
        (work_dir / "video.webp").write_bytes(b"webp")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

    class SpyPopen:
        def __init__(self, _cmd: list[str], **kwargs) -> None:
            popen_kwargs_log.append(dict(kwargs))
            work_dir = cfg.tmp_dir / "w1"
            work_dir.mkdir(parents=True, exist_ok=True)
            (work_dir / "video.mp4").write_bytes(b"mp4")
            self.stdout = iter(["[download] 100% of 1MiB\n"])
            self.returncode = 0

        def wait(self) -> int:
            return 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    monkeypatch.setattr(dl.subprocess, "run", fake_run)
    monkeypatch.setattr(dl.subprocess, "Popen", SpyPopen)

    dl.fetch_metadata("https://youtu.be/w1", cfg)
    dl.fetch_playlist_entries("https://www.youtube.com/playlist?list=PL", cfg)
    dl.download_video("https://youtu.be/w1", cfg)
    meta = VideoMetadata("w1", "https://youtu.be/w1", "Тест", "", [], [], 10)
    dl.download_video("https://youtu.be/w1", cfg, metadata=meta, on_progress=lambda _p, _l: None)

    assert len(run_kwargs_log) >= 4
    for kw in run_kwargs_log:
        assert kw.get("creationflags") == 0x08000000
        assert kw.get("stdin") == subprocess.DEVNULL
    assert len(popen_kwargs_log) == 1
    assert popen_kwargs_log[0].get("creationflags") == 0x08000000
    assert popen_kwargs_log[0].get("stdin") == subprocess.DEVNULL

    # На не-Windows платформах creationflags не передаётся
    monkeypatch.setattr(dl.sys, "platform", "linux")
    assert dl._subprocess_creationflags() == 0
    assert "creationflags" not in dl._subprocess_hidden_kwargs()
