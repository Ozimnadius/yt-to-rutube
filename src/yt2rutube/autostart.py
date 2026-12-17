"""Управление автозапуском приложения в системном трее при входе пользователя в Windows."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

from yt2rutube.config import is_frozen_app


RUN_REGISTRY_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTORUN_VALUE_NAME = "yt-to-rutube"


def _get_winreg() -> Any:
    import winreg

    return winreg


def build_autostart_command(
    root_dir: Path,
    python_executable: Path | None = None,
    frozen: bool | None = None,
) -> str:
    """Формирует команду тихого запуска в системном трее (для .exe или pythonw.exe)."""
    use_frozen = is_frozen_app() if frozen is None else bool(frozen)
    py_exe = Path(python_executable) if python_executable is not None else Path(sys.executable)
    if use_frozen:
        return f'"{py_exe}" tray --minimized'
    pyw_candidate = py_exe.parent / "pythonw.exe"
    chosen_exe = pyw_candidate if pyw_candidate.is_file() else py_exe
    resolved_root = Path(root_dir).resolve()
    return f'"{chosen_exe}" -m yt2rutube tray --no-open --root "{resolved_root}"'


def set_windows_autostart(
    enabled: bool,
    root_dir: Path,
    python_executable: Path | None = None,
) -> bool:
    """Включает или выключает автозапуск в реестре текущего пользователя (HKCU)."""
    try:
        winreg = _get_winreg()
    except ImportError:
        return False

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_REGISTRY_KEY,
            0,
            winreg.KEY_SET_VALUE,
        ) as key:
            if enabled:
                cmd = build_autostart_command(root_dir, python_executable=python_executable)
                winreg.SetValueEx(key, AUTORUN_VALUE_NAME, 0, winreg.REG_SZ, cmd)
                return True
            try:
                winreg.DeleteValue(key, AUTORUN_VALUE_NAME)
            except FileNotFoundError:
                pass
            return False
    except OSError:
        return False


def is_windows_autostart_enabled() -> bool:
    """Проверяет, прописан ли автозапуск yt-to-rutube в HKCU\\...\\Run."""
    try:
        winreg = _get_winreg()
    except ImportError:
        return False

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            RUN_REGISTRY_KEY,
            0,
            winreg.KEY_READ,
        ) as key:
            val, _typ = winreg.QueryValueEx(key, AUTORUN_VALUE_NAME)
            return bool(str(val or "").strip())
    except (FileNotFoundError, OSError):
        return False
