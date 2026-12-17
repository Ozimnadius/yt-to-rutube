# -*- mode: python ; coding: utf-8 -*-
"""Спецификация PyInstaller (onedir) для Windows-приложения yt-to-rutube."""

from __future__ import annotations

import importlib.util
from pathlib import Path

from PyInstaller.utils.hooks import (
    collect_data_files,
    collect_dynamic_libs,
    collect_submodules,
)


ROOT = Path(SPECPATH).resolve().parent  # noqa: F821
ENTRY_SCRIPT = ROOT / "packaging" / "entry_point.py"
STATIC_DIR = ROOT / "src" / "yt2rutube" / "static"
ICON_PATH = STATIC_DIR / "favicon.ico"
VERSION_FILE = ROOT / "build" / "version_info.txt"

datas: list[tuple[str, str]] = [
    (str(STATIC_DIR), "yt2rutube/static"),
]
binaries: list[tuple[str, str]] = []

# Собираем ресурсы, JS-скрипты и .NET/нативные DLL для pywebview, pythonnet и Playwright
for pkg_name in ("webview", "clr_loader", "pythonnet", "playwright", "certifi"):
    datas += collect_data_files(pkg_name)
    binaries += collect_dynamic_libs(pkg_name)

# Убеждаемся, что Node.js драйвер Playwright (playwright/driver/node.exe и package/) включён
# без скачанных браузеров Chromium (используются системные Chrome или Microsoft Edge).
try:
    import playwright as _pw

    _pw_driver_dir = Path(_pw.__file__).resolve().parent / "driver"
    if _pw_driver_dir.is_dir():
        _node_exe = _pw_driver_dir / "node.exe"
        if _node_exe.is_file():
            binaries.append((str(_node_exe), "playwright/driver"))
        _pw_pkg_dir = _pw_driver_dir / "package"
        if _pw_pkg_dir.is_dir():
            datas.append((str(_pw_pkg_dir), "playwright/driver/package"))
except Exception:
    pass

# Дедупликация datas и binaries с сохранением порядка
datas = list(dict.fromkeys(datas))
binaries = list(dict.fromkeys(binaries))

hiddenimports: list[str] = [
    *collect_submodules("yt2rutube"),
    "uvicorn.logging",
    "uvicorn.loops",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols",
    "uvicorn.protocols.http",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.lifespan",
    "uvicorn.lifespan.on",
    "uvicorn.lifespan.off",
    "pystray._win32",
    "PIL.Image",
    "PIL.ImageDraw",
    "PIL.PngImagePlugin",
    "PIL.IcoImagePlugin",
    "playwright.sync_api",
    "playwright._impl",
    "greenlet",
    "webview.platforms.winforms",
    "webview.platforms.edgechromium",
    "clr_loader",
    "pythonnet",
    "httpx",
    "httpcore",
    "anyio",
    "anyio._backends._asyncio",
    "h11",
    "certifi",
    "fastapi",
    "starlette",
    "pydantic",
    "pydantic_core",
    "winreg",
]
if importlib.util.find_spec("pyee") is not None:
    hiddenimports.append("pyee")
hiddenimports = list(dict.fromkeys(hiddenimports))

excludes: list[str] = [
    "pytest",
    "_pytest",
    "tkinter",
    "_tkinter",
    "matplotlib",
    "numpy",
    "scipy",
    "pandas",
    "IPython",
    "jupyter",
    "yt_dlp",
    "yt_dlp_ejs",
]

a = Analysis(  # noqa: F821
    [str(ENTRY_SCRIPT)],
    pathex=[str(ROOT / "src")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)  # noqa: F821

exe = EXE(  # noqa: F821
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="yt-to-rutube",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ICON_PATH) if ICON_PATH.is_file() else None,
    version=str(VERSION_FILE) if VERSION_FILE.is_file() else None,
)

coll = COLLECT(  # noqa: F821
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="yt-to-rutube",
)
