"""Тесты модуля автозапуска Windows, генерации иконок и режима трея."""

from __future__ import annotations

import logging
import shutil
import sys
from pathlib import Path

import pytest

from yt2rutube import cli as cli_module
from yt2rutube.autostart import (
    AUTORUN_VALUE_NAME,
    build_autostart_command,
    is_windows_autostart_enabled,
    set_windows_autostart,
)
from yt2rutube.cli import main
from yt2rutube.config import load_config
from yt2rutube.tray import create_tray_icon_image, ensure_windowless_stdio, run_tray_app


def test_build_autostart_command_prefers_pythonw_exe(tmp_path: Path) -> None:
    scripts = tmp_path / ".venv" / "Scripts"
    scripts.mkdir(parents=True)
    py = scripts / "python.exe"
    pyw = scripts / "pythonw.exe"
    py.write_bytes(b"")
    pyw.write_bytes(b"")

    cmd = build_autostart_command(tmp_path, python_executable=py)
    assert str(pyw) in cmd
    assert "-m yt2rutube tray --no-open" in cmd


def test_build_autostart_command_in_frozen_mode_uses_exe_tray_minimized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    exe = tmp_path / "yt-to-rutube.exe"
    exe.write_bytes(b"")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(exe))

    cmd = build_autostart_command(tmp_path)
    assert cmd == f'"{exe}" tray --minimized'


def test_set_and_check_windows_autostart_with_mocked_registry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_reg: dict[str, str] = {}

    class FakeKey:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    class FakeWinreg:
        HKEY_CURRENT_USER = 1
        KEY_SET_VALUE = 2
        KEY_READ = 3
        REG_SZ = 1

        @staticmethod
        def OpenKey(_root, _subkey, _res=0, _access=0):
            return FakeKey()

        @staticmethod
        def SetValueEx(_key, name: str, _res, _typ, value: str) -> None:
            fake_reg[name] = value

        @staticmethod
        def DeleteValue(_key, name: str) -> None:
            if name not in fake_reg:
                raise FileNotFoundError(name)
            del fake_reg[name]

        @staticmethod
        def QueryValueEx(_key, name: str):
            if name not in fake_reg:
                raise FileNotFoundError(name)
            return fake_reg[name], 1

    monkeypatch.setattr("yt2rutube.autostart._get_winreg", lambda: FakeWinreg)

    assert is_windows_autostart_enabled() is False

    enabled = set_windows_autostart(True, tmp_path)
    assert enabled is True
    assert is_windows_autostart_enabled() is True
    assert AUTORUN_VALUE_NAME in fake_reg
    assert "tray --no-open" in fake_reg[AUTORUN_VALUE_NAME]

    disabled = set_windows_autostart(False, tmp_path)
    assert disabled is False
    assert is_windows_autostart_enabled() is False

    # Повторное выключение не должно падать, если ключа уже нет
    assert set_windows_autostart(False, tmp_path) is False


def test_create_tray_icon_image_returns_distinct_colors_per_state() -> None:
    idle_img = create_tray_icon_image("idle", size=64)
    run_img = create_tray_icon_image("running", size=64)
    auth_img = create_tray_icon_image("paused_auth", size=64)
    err_img = create_tray_icon_image("git_conflict", size=64)

    assert idle_img.size == (64, 64)
    # Пиксель фона у края значка отличается для всех четырёх состояний
    sample_pt = (16, 16)
    colors = {
        idle_img.getpixel(sample_pt),
        run_img.getpixel(sample_pt),
        auth_img.getpixel(sample_pt),
        err_img.getpixel(sample_pt),
    }
    assert len(colors) == 4


def test_ensure_windowless_stdio_redirects_none_streams_under_pythonw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    logs_dir = tmp_path / "logs"
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    pkg_logger = logging.getLogger("yt2rutube")
    before_handlers = list(pkg_logger.handlers)

    try:
        created_handler = ensure_windowless_stdio(logs_dir)
        assert isinstance(created_handler, logging.FileHandler)

        assert sys.stdout is not None
        assert sys.stderr is not None
        print("Тестовая запись из pythonw")
        sys.stdout.flush()

        # Потоки stdout/stderr пишутся в отдельный файл tray_stdio.log, а логи пакета - в tray.log
        assert (logs_dir / "tray_stdio.log").is_file()
        assert "Тестовая запись из pythonw" in (logs_dir / "tray_stdio.log").read_text(encoding="utf-8")
        assert (logs_dir / "tray.log").is_file()
        assert "Тестовая запись из pythonw" not in (logs_dir / "tray.log").read_text(encoding="utf-8")
    finally:
        if sys.stdout is not None and hasattr(sys.stdout, "close"):
            sys.stdout.close()
        for h in list(pkg_logger.handlers):
            if h not in before_handlers:
                pkg_logger.removeHandler(h)
                h.close()


def test_cli_tray_delegates_to_run_tray_app(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    called: list[tuple[bool, bool, bool]] = []

    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr(
        "yt2rutube.tray.run_tray_app",
        lambda _cfg, open_on_start=True, app_window=False, browser_mode=False: called.append(
            (open_on_start, app_window, browser_mode)
        )
        or 0,
    )

    assert main(["tray"]) == 0
    assert main(["tray", "--no-open"]) == 0
    assert main(["tray", "--minimized"]) == 0
    assert main(["tray", "--browser"]) == 0
    assert main(["tray", "--app-window", "--browser"]) == 0
    assert called == [
        (True, False, False),
        (False, False, False),
        (False, False, False),
        (True, False, True),
        (True, True, True),
    ]


def test_ensure_windowless_stdio_configures_yt2rutube_logger_without_duplicate_handlers(
    tmp_path: Path,
) -> None:
    logs_dir = tmp_path / "logs"
    log_path = (logs_dir / "tray.log").resolve()
    pkg_logger = logging.getLogger("yt2rutube")
    before_handlers = list(pkg_logger.handlers)

    try:
        # Вызываем дважды (даже когда stdout/stderr не None) - хэндлер добавляется ровно один раз
        first_handler = ensure_windowless_stdio(logs_dir)
        second_handler = ensure_windowless_stdio(logs_dir)
        assert isinstance(first_handler, logging.FileHandler)
        assert second_handler is None

        matching = [
            h
            for h in pkg_logger.handlers
            if isinstance(h, logging.FileHandler) and Path(h.baseFilename).resolve() == log_path
        ]
        assert len(matching) == 1

        logging.getLogger("yt2rutube.rutube_api").warning("Тест отката на браузер Chrome")
        for h in matching:
            h.flush()

        content = log_path.read_text(encoding="utf-8")
        assert content.count("Тест отката на браузер Chrome") == 1
        assert "[WARNING] yt2rutube.rutube_api: Тест отката на браузер Chrome" in content
    finally:
        for h in list(pkg_logger.handlers):
            if h not in before_handlers:
                pkg_logger.removeHandler(h)
                h.close()


def test_run_tray_app_closes_and_removes_file_handler_on_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    pkg_logger = logging.getLogger("yt2rutube")
    before_handlers = list(pkg_logger.handlers)

    # Имитируем уже запущенный сервер: run_tray_app сразу завершается через return 0, но обязан закрыть FileHandler
    monkeypatch.setattr("yt2rutube.tray.is_server_running", lambda _h, _p, timeout=0.5: True)

    code = run_tray_app(cfg, open_on_start=False)
    assert code == 0
    assert list(pkg_logger.handlers) == before_handlers
    assert (cfg.logs_dir / "tray.log").is_file()
    # На Windows удаление каталога без ignore_errors подтверждает, что FileHandler действительно закрыт
    shutil.rmtree(cfg.logs_dir)
    assert not cfg.logs_dir.exists()
