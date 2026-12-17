"""Точка входа Windows-приложения yt-to-rutube для сборки PyInstaller."""

from __future__ import annotations

import multiprocessing


def _run() -> int:
    multiprocessing.freeze_support()
    from yt2rutube.cli import main

    return int(main())


if __name__ == "__main__":
    raise SystemExit(_run())
