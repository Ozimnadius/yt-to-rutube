"""Конфигурация путей и параметров работы yt-to-rutube."""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from yt2rutube.yandex_disk import validate_yandex_client_id


DEFAULT_ROOT_DIR = Path(__file__).resolve().parents[2]
DEFAULT_GITHUB_RELEASE_REPO = "Ozimnadius/yt-to-rutube"
VALID_UPLOAD_ENGINES = ("auto", "api", "browser")
DATA_DIR_FILES = ("history.json", "queue.json", "playlists.json")
_GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")
_CONFIG_LOCK = threading.Lock()


def validate_github_repo(repo: str) -> str:
    """Проверяет формат репозитория GitHub 'владелец/репозиторий'."""
    if not isinstance(repo, str):
        raise ValueError(
            "Некорректный формат репозитория GitHub. Ожидается «владелец/репозиторий»."
        )
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in repo):
        raise ValueError(
            "Некорректный формат репозитория GitHub: содержит управляющие символы."
        )
    cleaned = repo.strip(" ")
    if not cleaned or not _GITHUB_REPO_RE.fullmatch(cleaned):
        raise ValueError(
            "Некорректный формат репозитория GitHub. Ожидается «владелец/репозиторий»."
        )
    owner, name = cleaned.split("/", 1)
    if owner in {".", ".."} or name in {".", ".."}:
        raise ValueError(
            "Некорректный формат репозитория GitHub. Ожидается «владелец/репозиторий»."
        )
    return cleaned


def is_frozen_app() -> bool:
    """Возвращает True, если приложение запущено как собранный .exe (PyInstaller)."""
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """Возвращает каталог вшитых ресурсов программы (в dev-режиме - корень проекта)."""
    if is_frozen_app():
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            return Path(meipass).resolve()
        return Path(sys.executable).resolve().parent
    return DEFAULT_ROOT_DIR


def get_default_app_data_dir() -> Path:
    """Возвращает локальный каталог данных ПК (config.json, .profile, logs, tmp, bin)."""
    env_dir = (os.environ.get("YT2RUTUBE_APP_DIR") or "").strip()
    if env_dir:
        return Path(env_dir).expanduser().resolve()
    if is_frozen_app():
        local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
        base_local = Path(local_app) if local_app else (Path.home() / "AppData" / "Local")
        return base_local / "yt-to-rutube"
    return DEFAULT_ROOT_DIR


def get_static_dir() -> Path:
    """Возвращает каталог статических ресурсов веб-панели и иконок."""
    dev_static = Path(__file__).resolve().parent / "static"
    if not is_frozen_app():
        return dev_static
    bundle = get_bundle_dir()
    for candidate in (
        bundle / "yt2rutube" / "static",
        bundle / "static",
        dev_static,
    ):
        if candidate.is_dir():
            return candidate
    return dev_static


@dataclass
class AppConfig:
    """Настройки приложения и рабочие каталоги."""

    root_dir: Path
    profile_dir: Path
    tmp_dir: Path
    logs_dir: Path
    history_path: Path
    categories_path: Path
    queue_path: Path
    playlists_path: Path
    max_height: int = 1080
    title_max_len: int = 100
    description_max_len: int = 5000
    upload_timeout_ms: int = 1_800_000
    default_category: str = "Разное"
    cookies_from_browser: str | None = None
    proxy: str | None = None
    headless: bool = False
    web_host: str = "127.0.0.1"
    web_port: int = 8765
    schedule_enabled: bool = False
    schedule_time: str = "18:00"
    daily_limit: int = 1
    catch_up_enabled: bool = True
    browser_channel: str | None = "chrome"
    autostart_windows: bool = False
    upload_engine: str = "auto"
    auto_check_updates: bool = True
    github_release_repo: str = DEFAULT_GITHUB_RELEASE_REPO
    yandex_client_id: str | None = None
    app_data_dir: Path = field(default=None)  # type: ignore[assignment]
    data_dir: Path = field(default=None)  # type: ignore[assignment]
    bin_dir: Path = field(default=None)  # type: ignore[assignment]
    bundle_dir: Path = field(default=None)  # type: ignore[assignment]
    data_dir_override: str | None = None

    def __post_init__(self) -> None:
        if self.app_data_dir is None:
            self.app_data_dir = self.root_dir
        if self.data_dir is None:
            self.data_dir = self.app_data_dir
        if self.bin_dir is None:
            self.bin_dir = self.app_data_dir / "bin"
        if self.bundle_dir is None:
            self.bundle_dir = get_bundle_dir()


_OVERRIDABLE_FIELDS = {
    "max_height",
    "title_max_len",
    "description_max_len",
    "upload_timeout_ms",
    "default_category",
    "cookies_from_browser",
    "proxy",
    "headless",
    "web_host",
    "web_port",
    "schedule_enabled",
    "schedule_time",
    "daily_limit",
    "catch_up_enabled",
    "browser_channel",
    "autostart_windows",
    "upload_engine",
    "data_dir_override",
    "auto_check_updates",
    "github_release_repo",
    "yandex_client_id",
}


def _normalize_yandex_client_id(raw: Any, *, strict: bool) -> str | None:
    if raw is None:
        return None
    if not isinstance(raw, str):
        if strict:
            raise ValueError("Некорректный идентификатор приложения Яндекс OAuth.")
        return None
    if not raw.strip():
        return None
    try:
        return validate_yandex_client_id(raw)
    except ValueError:
        if strict:
            raise
        return None


def _normalize_data_dir_override(raw: Any) -> str | None:
    if raw is None:
        return None
    cleaned = str(raw).strip()
    return cleaned if cleaned else None


def _read_raw_overrides(config_file: Path) -> dict[str, Any]:
    if not config_file.is_file():
        return {}
    raw = config_file.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        return {}
    filtered = {k: v for k, v in parsed.items() if k in _OVERRIDABLE_FIELDS}
    if "upload_engine" in filtered:
        clean_engine = str(filtered["upload_engine"] or "").strip().lower()
        filtered["upload_engine"] = clean_engine if clean_engine in VALID_UPLOAD_ENGINES else "auto"
    if "data_dir_override" in filtered:
        filtered["data_dir_override"] = _normalize_data_dir_override(filtered["data_dir_override"])
    if "auto_check_updates" in filtered:
        filtered["auto_check_updates"] = bool(filtered["auto_check_updates"])
    if "github_release_repo" in filtered:
        try:
            filtered["github_release_repo"] = validate_github_repo(filtered["github_release_repo"])
        except ValueError:
            filtered["github_release_repo"] = DEFAULT_GITHUB_RELEASE_REPO
    if "yandex_client_id" in filtered:
        filtered["yandex_client_id"] = _normalize_yandex_client_id(
            filtered["yandex_client_id"],
            strict=False,
        )
    return filtered


def _is_path_inside(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def get_writable_categories_path(config: AppConfig) -> Path:
    """Возвращает записываемый путь categories.json (никогда не пишет во вшитый static/ или bundle_dir)."""
    current = Path(config.categories_path)
    static_dir = get_static_dir()
    if _is_path_inside(current, static_dir):
        return config.data_dir / "categories.json"
    bundle_resolved = config.bundle_dir.resolve()
    if (
        bundle_resolved != config.app_data_dir.resolve()
        and bundle_resolved != config.data_dir.resolve()
        and _is_path_inside(current, bundle_resolved)
    ):
        return config.data_dir / "categories.json"
    return current


def _resolve_categories_path(app_data_dir: Path, data_dir: Path) -> Path:
    data_cats = data_dir / "categories.json"
    if data_cats.is_file():
        return data_cats
    app_cats = app_data_dir / "categories.json"
    if app_cats.is_file():
        return app_cats
    if is_frozen_app():
        bundled_cats = get_static_dir() / "categories.json"
        if bundled_cats.is_file():
            return bundled_cats
    return data_cats


def load_config(root_dir: Path | None = None) -> AppConfig:
    """Загружает конфигурацию из config.json (если есть) и создаёт рабочие каталоги."""
    app_dir = Path(root_dir) if root_dir is not None else get_default_app_data_dir()
    app_dir.mkdir(parents=True, exist_ok=True)

    overrides = _read_raw_overrides(app_dir / "config.json")
    data_dir_override = _normalize_data_dir_override(overrides.get("data_dir_override"))
    if data_dir_override is not None:
        resolved_data_dir = Path(data_dir_override).expanduser().resolve()
        resolved_data_dir.mkdir(parents=True, exist_ok=True)
    else:
        resolved_data_dir = app_dir

    categories_path = _resolve_categories_path(app_dir, resolved_data_dir)
    bundle_dir = get_bundle_dir()

    cfg = AppConfig(
        root_dir=app_dir,
        app_data_dir=app_dir,
        data_dir=resolved_data_dir,
        bin_dir=app_dir / "bin",
        bundle_dir=bundle_dir,
        profile_dir=app_dir / ".profile",
        tmp_dir=app_dir / "tmp",
        logs_dir=app_dir / "logs",
        history_path=resolved_data_dir / "history.json",
        categories_path=categories_path,
        queue_path=resolved_data_dir / "queue.json",
        playlists_path=resolved_data_dir / "playlists.json",
        **overrides,
    )

    cfg.profile_dir.mkdir(parents=True, exist_ok=True)
    cfg.tmp_dir.mkdir(parents=True, exist_ok=True)
    cfg.logs_dir.mkdir(parents=True, exist_ok=True)
    return cfg


def save_config_overrides(
    root_dir: Path | None,
    updates: dict[str, Any],
) -> AppConfig:
    """Атомарно обновляет разрешённые локальные настройки в config.json и возвращает AppConfig."""
    base = Path(root_dir) if root_dir is not None else get_default_app_data_dir()
    base.mkdir(parents=True, exist_ok=True)
    config_file = base / "config.json"

    with _CONFIG_LOCK:
        merged = _read_raw_overrides(config_file)
        for key, value in updates.items():
            if key in _OVERRIDABLE_FIELDS:
                if key == "upload_engine":
                    clean_engine = str(value).strip().lower()
                    if clean_engine not in VALID_UPLOAD_ENGINES:
                        raise ValueError(
                            f"Недопустимое значение upload_engine='{value}'. "
                            f"Разрешены: {', '.join(VALID_UPLOAD_ENGINES)}."
                        )
                    merged[key] = clean_engine
                elif key == "data_dir_override":
                    merged[key] = _normalize_data_dir_override(value)
                elif key == "auto_check_updates":
                    merged[key] = bool(value)
                elif key == "github_release_repo":
                    merged[key] = validate_github_repo(value)
                elif key == "yandex_client_id":
                    merged[key] = _normalize_yandex_client_id(value, strict=True)
                else:
                    merged[key] = value

        fd, tmp_name = tempfile.mkstemp(
            dir=str(base),
            prefix=".config.json.",
            suffix=".tmp",
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(merged, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(tmp_name, config_file)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    return load_config(root_dir=base)


def migrate_data_dir(
    old_dir: Path,
    new_dir: Path,
    copy_missing_only: bool = True,
) -> dict[str, str]:
    """Безопасно переносит JSON-файлы базы в новую папку без перезаписи уже существующих файлов."""
    old_resolved = Path(old_dir).expanduser().resolve()
    new_resolved = Path(new_dir).expanduser().resolve()
    new_resolved.mkdir(parents=True, exist_ok=True)

    if old_resolved == new_resolved:
        return {name: "same" for name in DATA_DIR_FILES}

    result: dict[str, str] = {}
    for name in DATA_DIR_FILES:
        src = old_resolved / name
        dst = new_resolved / name

        if dst.is_file() and copy_missing_only:
            result[name] = "kept_existing"
            continue

        if src.is_file():
            payload = src.read_bytes()
            fd, tmp_name = tempfile.mkstemp(
                dir=str(new_resolved),
                prefix=f".{name}.",
                suffix=".tmp",
            )
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(payload)
                os.replace(tmp_name, dst)
            except Exception:
                if os.path.exists(tmp_name):
                    os.unlink(tmp_name)
                raise
            result[name] = "copied"
        elif dst.is_file():
            result[name] = "kept_existing"
        else:
            result[name] = "missing"

    return result
