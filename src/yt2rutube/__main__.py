"""Точка входа при запуске через `python -m yt2rutube`."""

import sys

from yt2rutube.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
