"""Тесты разделения путей (app_data_dir / data_dir), frozen-режима и совместимости с чистой Windows."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

import yt2rutube
from yt2rutube import cli as cli_module
from yt2rutube.categorizer import DEFAULT_RUTUBE_CATEGORIES
from yt2rutube.config import load_config, save_config_overrides
from yt2rutube.downloader import VideoMetadata
from yt2rutube.git_sync import GitSyncResult
from yt2rutube.history import HistoryEntry, HistoryStore
from yt2rutube.queue_store import PlaylistStore, QueueStore, QueueVideo
from yt2rutube.uploader import RutubeUploader, UploadError, UploadResult
from yt2rutube.worker import ProfileBusyError, QueueWorker


def test_pyproject_uses_dynamic_version_and_packaged_categories_match_root() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    pyproject = tomllib.loads((repo_root / "pyproject.toml").read_text(encoding="utf-8"))

    assert "version" not in pyproject["project"]
    assert "version" in pyproject["project"].get("dynamic", [])
    assert pyproject["tool"]["setuptools"]["dynamic"]["version"] == {
        "attr": "yt2rutube.__version__"
    }
    assert "static/*" in pyproject["tool"]["setuptools"]["package-data"]["yt2rutube"]

    root_categories = json.loads((repo_root / "categories.json").read_text(encoding="utf-8"))
    static_categories_file = repo_root / "src" / "yt2rutube" / "static" / "categories.json"
    assert static_categories_file.is_file()
    static_categories = json.loads(static_categories_file.read_text(encoding="utf-8"))

    assert len(root_categories) == 42
    assert static_categories == root_categories
    assert set(DEFAULT_RUTUBE_CATEGORIES) == set(root_categories)
    assert len(DEFAULT_RUTUBE_CATEGORIES) == 42


def test_load_config_frozen_uses_localappdata_and_custom_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube.config import (
        get_bundle_dir,
        get_default_app_data_dir,
        get_static_dir,
        is_frozen_app,
    )

    local_appdata = tmp_path / "LocalAppData"
    bundle_dir = tmp_path / "InstallDir"
    bundled_static = bundle_dir / "yt2rutube" / "static"
    bundled_static.mkdir(parents=True)
    (bundled_static / "categories.json").write_text(
        json.dumps(["Аниме", "Разное"], ensure_ascii=False),
        encoding="utf-8",
    )

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_dir), raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.delenv("YT2RUTUBE_APP_DIR", raising=False)

    assert is_frozen_app() is True
    assert get_bundle_dir() == bundle_dir.resolve()
    assert get_default_app_data_dir() == local_appdata / "yt-to-rutube"
    assert get_static_dir().is_dir()

    # Без data_dir_override база хранится в app_data_dir, а категории берутся из вшитой статики
    cfg_default = load_config()
    expected_app_dir = local_appdata / "yt-to-rutube"
    assert cfg_default.root_dir == expected_app_dir
    assert cfg_default.app_data_dir == expected_app_dir
    assert cfg_default.data_dir == expected_app_dir
    assert cfg_default.bin_dir == expected_app_dir / "bin"
    assert cfg_default.bundle_dir == bundle_dir.resolve()
    assert cfg_default.profile_dir == expected_app_dir / ".profile"
    assert cfg_default.tmp_dir == expected_app_dir / "tmp"
    assert cfg_default.logs_dir == expected_app_dir / "logs"
    assert cfg_default.history_path == expected_app_dir / "history.json"
    assert cfg_default.queue_path == expected_app_dir / "queue.json"
    assert cfg_default.playlists_path == expected_app_dir / "playlists.json"
    assert cfg_default.categories_path.name == "categories.json"
    assert cfg_default.categories_path.is_file()

    # С заданным data_dir_override база переезжает в внешнюю папку, а локальные каталоги остаются на ПК
    cloud_dir = tmp_path / "YandexDisk" / "yt-to-rutube"
    save_config_overrides(None, {"data_dir_override": str(cloud_dir)})
    cfg_cloud = load_config()
    assert cfg_cloud.app_data_dir == expected_app_dir
    assert cfg_cloud.data_dir == cloud_dir.resolve()
    assert cfg_cloud.data_dir_override == str(cloud_dir)
    assert cfg_cloud.profile_dir == expected_app_dir / ".profile"
    assert cfg_cloud.tmp_dir == expected_app_dir / "tmp"
    assert cfg_cloud.logs_dir == expected_app_dir / "logs"
    assert cfg_cloud.bin_dir == expected_app_dir / "bin"
    assert cfg_cloud.history_path == cloud_dir.resolve() / "history.json"
    assert cfg_cloud.queue_path == cloud_dir.resolve() / "queue.json"
    assert cfg_cloud.playlists_path == cloud_dir.resolve() / "playlists.json"

    # Если в data_dir есть свой categories.json - он имеет приоритет над вшитым
    custom_cats = cloud_dir / "categories.json"
    custom_cats.write_text('["Фильмы"]', encoding="utf-8")
    assert load_config().categories_path == custom_cats.resolve()

    # Пустая строка data_dir_override нормализуется в None
    save_config_overrides(None, {"data_dir_override": "   "})
    cfg_reset = load_config()
    assert cfg_reset.data_dir_override is None
    assert cfg_reset.data_dir == expected_app_dir

    # Переменная среды YT2RUTUBE_APP_DIR перекрывает LOCALAPPDATA
    env_override = tmp_path / "CustomAppDir"
    monkeypatch.setenv("YT2RUTUBE_APP_DIR", str(env_override))
    assert get_default_app_data_dir() == env_override.resolve()


def test_migrate_data_dir_never_overwrites_existing_files(tmp_path: Path) -> None:
    from yt2rutube.config import migrate_data_dir

    old_dir = tmp_path / "local_data"
    new_dir = tmp_path / "cloud_data"
    old_dir.mkdir()
    new_dir.mkdir()

    # В локальной папке лежат history.json и queue.json (playlists.json отсутствует)
    (old_dir / "history.json").write_text('{"local_only": {"status": "published"}}\n', encoding="utf-8")
    (old_dir / "queue.json").write_text('[{"id": "local_q"}]\n', encoding="utf-8")

    # В новой папке с другого ПК уже лежит history.json - его НЕЛЬЗЯ затирать!
    remote_history_content = '{"from_other_pc": {"status": "published"}}\n'
    (new_dir / "history.json").write_text(remote_history_content, encoding="utf-8")

    report = migrate_data_dir(old_dir, new_dir, copy_missing_only=True)

    assert report == {
        "history.json": "kept_existing",
        "queue.json": "copied",
        "playlists.json": "missing",
    }
    assert (new_dir / "history.json").read_text(encoding="utf-8") == remote_history_content
    assert (new_dir / "queue.json").read_text(encoding="utf-8") == '[{"id": "local_q"}]\n'
    assert not (new_dir / "playlists.json").exists()

    # Повторный перенос в ту же самую папку возвращает "same"
    same_report = migrate_data_dir(new_dir, new_dir, copy_missing_only=True)
    assert same_report == {
        "history.json": "same",
        "queue.json": "same",
        "playlists.json": "same",
    }


def test_resolve_binaries_prefers_user_bin_then_bundle_and_passes_ffmpeg_location(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube.downloader import (
        _base_yt_dlp_args,
        resolve_ffmpeg_location,
        resolve_yt_dlp_bin,
    )

    app_dir = tmp_path / "app"
    bundle_dir = tmp_path / "bundle"
    exe_dir = tmp_path / "exe_dir"
    (app_dir / "bin").mkdir(parents=True)
    (bundle_dir / "bin").mkdir(parents=True)
    exe_dir.mkdir(parents=True)

    fake_exe = exe_dir / "yt-to-rutube.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(sys, "executable", str(fake_exe))

    cfg = load_config(root_dir=app_dir)
    cfg.bundle_dir = bundle_dir

    # 1. Когда локальных бинарников нет - системный yt-dlp и None для ffmpeg
    assert resolve_yt_dlp_bin(cfg) == "yt-dlp"
    assert resolve_ffmpeg_location(cfg) is None
    assert "--ffmpeg-location" not in _base_yt_dlp_args(cfg)

    # 2. Есть вшитые бинарники в bundle_dir/bin - используются они и пробрасывается --ffmpeg-location
    bundle_ytdlp = bundle_dir / "bin" / "yt-dlp.exe"
    bundle_ffmpeg = bundle_dir / "bin" / "ffmpeg.exe"
    bundle_ytdlp.write_bytes(b"")
    bundle_ffmpeg.write_bytes(b"")

    assert resolve_yt_dlp_bin(cfg) == str(bundle_ytdlp)
    assert resolve_ffmpeg_location(cfg) == str(bundle_dir / "bin")
    base_args = _base_yt_dlp_args(cfg)
    assert base_args[0] == str(bundle_ytdlp)
    idx = base_args.index("--ffmpeg-location")
    assert base_args[idx + 1] == str(bundle_dir / "bin")

    # 3. Пользовательский обновлённый yt-dlp.exe и ffmpeg.exe в app_data_dir/bin имеют высший приоритет
    user_ytdlp = app_dir / "bin" / "yt-dlp.exe"
    user_ffmpeg = app_dir / "bin" / "ffmpeg.exe"
    user_ytdlp.write_bytes(b"")
    user_ffmpeg.write_bytes(b"")

    assert resolve_yt_dlp_bin(cfg) == str(user_ytdlp)
    assert resolve_ffmpeg_location(cfg) == str(app_dir / "bin")
    base_args_user = _base_yt_dlp_args(cfg)
    assert base_args_user[0] == str(user_ytdlp)
    idx_u = base_args_user.index("--ffmpeg-location")
    assert base_args_user[idx_u + 1] == str(app_dir / "bin")


def test_uploader_falls_back_from_chrome_to_msedge_before_bundled_chromium(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import playwright.sync_api as sync_api
    import yt2rutube.uploader as uploader_mod

    monkeypatch.setattr(uploader_mod.sys, "platform", "win32")
    cfg = load_config(root_dir=tmp_path)
    cfg.browser_channel = "chrome"
    uploader = RutubeUploader(cfg)

    class FakeContext:
        pages: list[Any] = []

        def close(self) -> None:
            pass

    # Сценарий 1: Chrome не установлен -> успешно открывается Microsoft Edge (без попытки Chromium)
    calls_edge: list[dict[str, Any]] = []

    class EdgeAvailableChromium:
        def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
            calls_edge.append(dict(kwargs))
            if kwargs.get("channel") == "chrome":
                raise RuntimeError("Chrome not found")
            if kwargs.get("channel") == "msedge":
                return FakeContext()
            raise AssertionError("Не должен доходить до встроенного Chromium, если Edge сработал")

    class FakePW1:
        chromium = EdgeAvailableChromium()

        def __enter__(self) -> "FakePW1":
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: FakePW1())
    with uploader._open_context(headless=True) as ctx:
        assert isinstance(ctx, FakeContext)
    assert [c.get("channel") for c in calls_edge] == ["chrome", "msedge"]

    # Сценарий 2: Нет ни Chrome, ни Edge, ни Chromium -> понятная русская ошибка UploadError
    calls_all_fail: list[dict[str, Any]] = []

    class AllBrokenChromium:
        def launch_persistent_context(self, **kwargs: Any) -> FakeContext:
            calls_all_fail.append(dict(kwargs))
            raise RuntimeError(f"failed {kwargs.get('channel') or 'chromium'}")

    class FakePW2:
        chromium = AllBrokenChromium()

        def __enter__(self) -> "FakePW2":
            return self

        def __exit__(self, *_a: Any) -> None:
            pass

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: FakePW2())
    with pytest.raises(UploadError) as exc_info:
        with uploader._open_context(headless=True):
            pass

    err_msg = str(exc_info.value)
    assert "Chrome" in err_msg
    assert "Microsoft Edge" in err_msg
    assert [c.get("channel") for c in calls_all_fail] == ["chrome", "msedge", None]


def test_autostart_frozen_writes_exe_tray_minimized_without_pythonw(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube.autostart import build_autostart_command

    exe_path = tmp_path / "Programs" / "yt-to-rutube" / "yt-to-rutube.exe"
    exe_path.parent.mkdir(parents=True)
    exe_path.write_bytes(b"")

    # Явный флаг frozen=True
    cmd_explicit = build_autostart_command(tmp_path, python_executable=exe_path, frozen=True)
    assert cmd_explicit == f'"{exe_path}" tray --minimized'
    assert "pythonw" not in cmd_explicit
    assert "-m yt2rutube" not in cmd_explicit

    # Автоматическое определение через sys.frozen=True
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe_path))
    cmd_auto = build_autostart_command(tmp_path)
    assert cmd_auto == f'"{exe_path}" tray --minimized'


def test_cli_frozen_no_args_defaults_to_tray_and_supports_version_flag(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    # 1. Флаги --version и -V печатают версию и возвращают 0
    assert cli_module.main(["--version"]) == 0
    out_long = capsys.readouterr().out.strip()
    assert yt2rutube.__version__ in out_long
    assert "yt-to-rutube" in out_long

    assert cli_module.main(["-V"]) == 0
    out_short = capsys.readouterr().out.strip()
    assert yt2rutube.__version__ in out_short

    # 2. В frozen-режиме запуск без аргументов (двойной клик по .exe) делегирует в run_tray_app
    cfg = load_config(root_dir=tmp_path)
    tray_calls: list[tuple[bool, bool]] = []
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "argv", ["yt-to-rutube.exe"])
    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr(
        "yt2rutube.tray.run_tray_app",
        lambda _cfg, open_on_start=True, app_window=False, browser_mode=False: tray_calls.append(
            (open_on_start, browser_mode)
        )
        or 0,
    )

    assert cli_module.main([]) == 0
    assert cli_module.main(None) == 0
    assert tray_calls == [(True, False), (True, False)]


def test_is_git_repo_and_worker_git_sync_strictly_uses_data_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yt2rutube.git_sync as gs

    plain_dir = tmp_path / "plain_cloud"
    plain_dir.mkdir()

    # На обычной папке без .git is_git_repo возвращает False и не запускает git.exe
    git_invocations: list[list[str]] = []
    real_run_git = gs._run_git

    def spy_run_git(repo_dir: Path, args: list[str], timeout_sec: int = 60):
        git_invocations.append([str(repo_dir), *args])
        return real_run_git(repo_dir, args, timeout_sec=timeout_sec)

    monkeypatch.setattr(gs, "_run_git", spy_run_git)
    assert gs.is_git_repo(plain_dir) is False
    assert git_invocations == []

    # На несуществующей папке -> False без исключений
    assert gs.is_git_repo(tmp_path / "does_not_exist") is False

    # На реальном git-репозитории -> True
    repo_dir = tmp_path / "data_repo"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-b", "master"], cwd=repo_dir, check=True, capture_output=True)
    assert gs.is_git_repo(repo_dir) is True

    # Если git отсутствует в системе (FileNotFoundError) -> False без падения
    monkeypatch.setattr(
        gs,
        "_run_git",
        lambda *_a, **_kw: (_ for _ in ()).throw(FileNotFoundError("git not found")),
    )
    assert gs.is_git_repo(repo_dir) is False
    monkeypatch.setattr(gs, "_run_git", real_run_git)

    # Воркер на обычной папке без Git тихо пропускает git pull/push и не переходит в git_conflict
    app_dir = tmp_path / "app_local"
    save_config_overrides(
        app_dir,
        {
            "data_dir_override": str(plain_dir),
            "schedule_enabled": True,
            "schedule_time": "10:00",
            "daily_limit": 1,
        },
    )
    cfg = load_config(root_dir=app_dir)
    q_store = QueueStore(cfg.queue_path)
    q_store.add_single(
        QueueVideo(
            youtube_id="v_plain",
            youtube_url="https://youtu.be/v_plain",
            title="Видео без Git",
            description="",
            category="Аниме",
        )
    )

    class OkUploader:
        def upload_video(self, _dl: Any, **_kw: Any) -> UploadResult:
            return UploadResult(rutube_url="https://rutube.ru/video/v_plain/", status="published")

    def fake_download(_url: str, c: Any, **_kw: Any):
        from yt2rutube.downloader import DownloadedVideo

        wd = c.tmp_dir / "v_plain"
        wd.mkdir(parents=True, exist_ok=True)
        vp = wd / "video.mp4"
        vp.write_bytes(b"mp4")
        return DownloadedVideo(
            metadata=VideoMetadata("v_plain", "https://youtu.be/v_plain", "Видео без Git", "", [], [], 10),
            video_path=vp,
            thumbnail_path=None,
            work_dir=wd,
        )

    worker = QueueWorker(
        root_dir=app_dir,
        uploader_factory=lambda _c: OkUploader(),
        downloader=fake_download,
        clock=lambda: datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc),
    )

    pull_res = worker.sync_git_now()
    assert pull_res.status == "not_a_repo"
    assert worker.get_snapshot().state == "idle"

    sched_outcome = worker.tick_schedule()
    assert sched_outcome == "published"
    assert worker.get_snapshot().state == "idle"
    assert HistoryStore(plain_dir / "history.json").is_published("v_plain") is True

    # Проверка reload_data_dir: отказ при занятом профиле, отказ для файла, успешное переключение и переподключение сторов
    target_file = tmp_path / "not_a_folder.txt"
    target_file.write_text("file", encoding="utf-8")
    with pytest.raises(ValueError, match="файл"):
        worker.reload_data_dir(str(target_file))

    assert worker._profile_lock.acquire(blocking=False) is True
    try:
        with pytest.raises(ProfileBusyError, match="Нельзя менять папку"):
            worker.reload_data_dir(str(repo_dir))
    finally:
        worker._profile_lock.release()

    # В repo_dir уже есть своя history.json - она не должна затереться
    HistoryStore(repo_dir / "history.json").record(
        HistoryEntry(
            youtube_id="repo_vid",
            youtube_url="https://youtu.be/repo_vid",
            title="Из Git-репо",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/repo_vid/",
            uploaded_at="2026-12-17T08:00:00Z",
            trigger="scheduled",
        )
    )
    reload_res = worker.reload_data_dir(str(repo_dir), copy_missing=True)
    assert Path(reload_res["data_dir"]) == repo_dir.resolve()
    assert reload_res["git_sync_available"] is True
    assert reload_res["migration"]["history.json"] == "kept_existing"
    assert worker.history.is_published("repo_vid") is True
    assert worker.history.is_published("v_plain") is False
    assert worker.get_snapshot().today_scheduled_count == 1


def test_cli_mark_done_uses_data_dir_as_git_repo_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    app_dir = tmp_path / "app"
    custom_data_dir = tmp_path / "private_data_repo"
    save_config_overrides(app_dir, {"data_dir_override": str(custom_data_dir)})
    cfg = load_config(root_dir=app_dir)

    sync_calls: list[dict[str, Any]] = []

    def fake_sync(repo_dir: Path, paths: list[Path], message: str, push: bool = True) -> GitSyncResult:
        sync_calls.append({"repo_dir": repo_dir, "paths": paths, "message": message, "push": push})
        return GitSyncResult("synced", True, True, "bbb2222", "ОК")

    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr(cli_module, "sync_files", fake_sync)

    code = cli_module.main(
        [
            "mark-done",
            "vid_ext_1",
            "--url",
            "https://youtu.be/vid_ext_1",
            "--title",
            "Ролик во внешней базе",
            "--category",
            "Аниме",
            "--rutube-url",
            "https://rutube.ru/video/vid_ext_1/",
        ]
    )
    assert code == 0
    assert len(sync_calls) == 1
    assert sync_calls[0]["repo_dir"] == cfg.data_dir
    assert sync_calls[0]["repo_dir"] != cfg.app_data_dir
    assert sync_calls[0]["paths"] == [custom_data_dir.resolve() / "history.json"]
    payload = json.loads(capsys.readouterr().out)
    assert payload["git_sync"]["status"] == "synced"


def test_inspect_categories_in_frozen_mode_writes_to_data_dir_not_static(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from contextlib import contextmanager
    from yt2rutube.config import get_writable_categories_path
    from yt2rutube.rutube_api import RutubeApiUploader

    local_appdata = tmp_path / "LocalAppData"
    bundle_dir = tmp_path / "ProgramFiles" / "yt-to-rutube"
    bundled_static = bundle_dir / "yt2rutube" / "static"
    bundled_static.mkdir(parents=True)
    bundled_cats_file = bundled_static / "categories.json"
    original_bundled_text = json.dumps(["Аниме", "Разное"], ensure_ascii=False)
    bundled_cats_file.write_text(original_bundled_text, encoding="utf-8")

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(bundle_dir), raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(local_appdata))
    monkeypatch.delenv("YT2RUTUBE_APP_DIR", raising=False)

    cfg = load_config()
    assert cfg.categories_path.resolve() == bundled_cats_file.resolve()
    writable_path = get_writable_categories_path(cfg)
    assert writable_path == cfg.data_dir / "categories.json"

    # 1. RutubeUploader.inspect_categories() пишет в data_dir/categories.json, не трогая static/categories.json
    class _FakeLoc:
        def __init__(self, items: list[str] | None = None) -> None:
            self._items = items or []

        @property
        def last(self) -> "_FakeLoc":
            return self

        def click(self, timeout: int | None = None) -> None:
            pass

        def all_inner_texts(self) -> list[str]:
            return list(self._items)

    class _FakePage:
        url = "https://studio.rutube.ru/uploader"

        def goto(self, *_a: Any, **_kw: Any) -> None:
            pass

        def content(self) -> str:
            return "Студия RUTUBE"

        def wait_for_timeout(self, _ms: int) -> None:
            pass

        def locator(self, sel: str) -> _FakeLoc:
            if "option" in sel:
                return _FakeLoc(["Аниме", "Мультфильмы", "Разное"])
            return _FakeLoc()

    class _FakeCtx:
        pages = [_FakePage()]

    @contextmanager
    def _fake_open_ctx(headless: bool = False):
        yield _FakeCtx()

    uploader = RutubeUploader(cfg)
    monkeypatch.setattr(uploader, "_open_context", _fake_open_ctx)
    cats = uploader.inspect_categories()
    assert cats == ["Аниме", "Мультфильмы", "Разное"]
    assert bundled_cats_file.read_text(encoding="utf-8") == original_bundled_text
    assert json.loads(writable_path.read_text(encoding="utf-8")) == cats

    # 2. RutubeApiUploader.inspect_categories() также пишет в data_dir/categories.json
    writable_path.unlink()
    cfg2 = load_config()
    assert cfg2.categories_path.resolve() == bundled_cats_file.resolve()
    api_uploader = RutubeApiUploader(cfg2)
    monkeypatch.setattr(
        api_uploader,
        "_load_form_options",
        lambda force=False: setattr(api_uploader, "_categories_list", ["Фильмы", "Аниме"]),
    )
    api_cats = api_uploader.inspect_categories()
    assert api_cats == ["Фильмы", "Аниме"]
    assert bundled_cats_file.read_text(encoding="utf-8") == original_bundled_text
    assert json.loads((cfg2.data_dir / "categories.json").read_text(encoding="utf-8")) == api_cats

    # 3. CLI inspect-categories печатает фактический путь сохранения в data_dir, а не static/
    writable_path.unlink()
    cfg3 = load_config()
    monkeypatch.setattr(cli_module, "load_config", lambda: cfg3)
    monkeypatch.setattr(
        cli_module,
        "RutubeUploader",
        lambda _c: type("_StubU", (), {"inspect_categories": lambda self: ["Аниме", "Разное"]})(),
    )
    assert cli_module.main(["inspect-categories"]) == 0
    cli_out = capsys.readouterr().out
    assert str(cfg3.data_dir / "categories.json") in cli_out
    assert str(bundled_cats_file) not in cli_out


def test_reload_data_dir_returns_400_on_readonly_or_corrupt_json_without_mutating_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tempfile as std_tempfile
    from fastapi.testclient import TestClient
    from yt2rutube.webapp import create_app

    app_dir = tmp_path / "app"
    initial_data = tmp_path / "initial_data"
    save_config_overrides(app_dir, {"data_dir_override": str(initial_data)})
    before_config_raw = (app_dir / "config.json").read_text(encoding="utf-8")

    worker = QueueWorker(root_dir=app_dir)
    app = create_app(root_dir=app_dir, worker=worker, start_worker_on_boot=False)
    client = TestClient(app)

    # 1. Битый JSON в целевой папке -> HTTP 400, config.json не изменился
    corrupt_dir = tmp_path / "corrupt_cloud"
    corrupt_dir.mkdir()
    (corrupt_dir / "history.json").write_text("{not valid json", encoding="utf-8")

    resp_corrupt = client.post(
        "/api/settings/data-dir",
        json={"data_dir": str(corrupt_dir), "copy_missing": True},
    )
    assert resp_corrupt.status_code == 400
    assert "history.json" in resp_corrupt.json()["detail"]
    assert (app_dir / "config.json").read_text(encoding="utf-8") == before_config_raw
    assert load_config(app_dir).data_dir == initial_data.resolve()

    # 2. Недоступная для записи папка (PermissionError при пробной записи) -> HTTP 400, config.json не изменился
    readonly_dir = tmp_path / "readonly_cloud"
    readonly_dir.mkdir()
    real_mkstemp = std_tempfile.mkstemp

    def _deny_readonly_mkstemp(*args: Any, **kwargs: Any):
        target_d = kwargs.get("dir")
        if target_d and Path(target_d).resolve() == readonly_dir.resolve():
            raise PermissionError("Access is denied")
        return real_mkstemp(*args, **kwargs)

    monkeypatch.setattr("yt2rutube.worker.tempfile.mkstemp", _deny_readonly_mkstemp)

    resp_ro = client.post(
        "/api/settings/data-dir",
        json={"data_dir": str(readonly_dir), "copy_missing": True},
    )
    assert resp_ro.status_code == 400
    assert "запись" in resp_ro.json()["detail"].lower()
    assert (app_dir / "config.json").read_text(encoding="utf-8") == before_config_raw
    assert load_config(app_dir).data_dir == initial_data.resolve()


def test_reload_data_dir_returns_409_when_data_dir_lock_is_held_by_another_thread(
    tmp_path: Path,
) -> None:
    import threading
    from fastapi.testclient import TestClient
    from yt2rutube.webapp import create_app

    app_dir = tmp_path / "app"
    new_dir = tmp_path / "target_dir"
    worker = QueueWorker(root_dir=app_dir)
    app = create_app(root_dir=app_dir, worker=worker, start_worker_on_boot=False)
    client = TestClient(app)

    lock_acquired = threading.Event()
    release_lock = threading.Event()

    def _hold_data_dir_lock() -> None:
        with worker._data_dir_lock:
            lock_acquired.set()
            release_lock.wait(timeout=5.0)

    holder = threading.Thread(target=_hold_data_dir_lock, daemon=True)
    holder.start()
    assert lock_acquired.wait(timeout=2.0)

    try:
        with pytest.raises(ProfileBusyError, match="Нельзя менять папку"):
            worker.reload_data_dir(str(new_dir))

        resp = client.post(
            "/api/settings/data-dir",
            json={"data_dir": str(new_dir), "copy_missing": True},
        )
        assert resp.status_code == 409
    finally:
        release_lock.set()
        holder.join(timeout=2.0)

