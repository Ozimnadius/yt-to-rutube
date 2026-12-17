"""Тесты конфигурации приложения."""

import json
from pathlib import Path

from yt2rutube.config import AppConfig, load_config


def test_load_config_uses_defaults_and_creates_dirs(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)

    assert isinstance(cfg, AppConfig)
    assert cfg.root_dir == tmp_path
    assert cfg.profile_dir == tmp_path / ".profile"
    assert cfg.tmp_dir == tmp_path / "tmp"
    assert cfg.logs_dir == tmp_path / "logs"
    assert cfg.history_path == tmp_path / "history.json"
    assert cfg.categories_path == tmp_path / "categories.json"
    assert cfg.max_height == 1080
    assert cfg.title_max_len == 100
    assert cfg.description_max_len == 5000
    assert cfg.upload_timeout_ms == 1_800_000
    assert cfg.default_category == "Разное"
    assert cfg.cookies_from_browser is None
    assert cfg.proxy is None
    assert cfg.headless is False

    assert cfg.profile_dir.is_dir()
    assert cfg.tmp_dir.is_dir()
    assert cfg.logs_dir.is_dir()


def test_load_config_overrides_from_json(tmp_path: Path) -> None:
    config_file = tmp_path / "config.json"
    config_file.write_text(
        json.dumps(
            {
                "max_height": 2160,
                "default_category": "Технологии",
                "cookies_from_browser": "chrome",
                "proxy": "http://127.0.0.1:8080",
                "headless": True,
                "upload_timeout_ms": 600_000,
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    cfg = load_config(root_dir=tmp_path)

    assert cfg.max_height == 2160
    assert cfg.default_category == "Технологии"
    assert cfg.cookies_from_browser == "chrome"
    assert cfg.proxy == "http://127.0.0.1:8080"
    assert cfg.headless is True
    assert cfg.upload_timeout_ms == 600_000


def test_load_config_includes_queue_and_schedule_defaults(tmp_path: Path) -> None:
    from yt2rutube.config import save_config_overrides

    cfg = load_config(root_dir=tmp_path)
    assert cfg.queue_path == tmp_path / "queue.json"
    assert cfg.playlists_path == tmp_path / "playlists.json"
    assert cfg.web_host == "127.0.0.1"
    assert cfg.web_port == 8765
    assert cfg.schedule_enabled is False
    assert cfg.schedule_time == "18:00"
    assert cfg.daily_limit == 1
    assert cfg.catch_up_enabled is True
    assert cfg.browser_channel == "chrome"
    assert cfg.autostart_windows is False

    updated = save_config_overrides(
        tmp_path,
        {
            "schedule_enabled": True,
            "schedule_time": "19:30",
            "daily_limit": 2,
            "web_port": 9000,
            "unknown_key": "ignored",
        },
    )
    assert updated.schedule_enabled is True
    assert updated.schedule_time == "19:30"
    assert updated.daily_limit == 2
    assert updated.web_port == 9000

    saved_raw = (tmp_path / "config.json").read_text(encoding="utf-8")
    assert saved_raw.endswith("\n")
    parsed = json.loads(saved_raw)
    assert "unknown_key" not in parsed
    assert parsed["schedule_time"] == "19:30"


def test_config_upload_engine_default_validation_and_persistence(tmp_path: Path) -> None:
    import pytest
    from yt2rutube.config import save_config_overrides

    cfg = load_config(root_dir=tmp_path)
    assert cfg.upload_engine == "auto"

    for engine in ("api", "browser", "auto"):
        saved = save_config_overrides(tmp_path, {"upload_engine": engine})
        assert saved.upload_engine == engine
        assert load_config(root_dir=tmp_path).upload_engine == engine

    with pytest.raises(ValueError, match="upload_engine"):
        save_config_overrides(tmp_path, {"upload_engine": "unknown_engine"})

    # Значение с пробелами и верхним регистром нормализуется при чтении
    (tmp_path / "config.json").write_text(json.dumps({"upload_engine": "  API  "}), encoding="utf-8")
    assert load_config(root_dir=tmp_path).upload_engine == "api"

    # Повреждённое значение в config.json безопасно сбрасывается в auto при чтении
    (tmp_path / "config.json").write_text(json.dumps({"upload_engine": "broken"}), encoding="utf-8")
    assert load_config(root_dir=tmp_path).upload_engine == "auto"


def test_config_update_settings_defaults_validation_and_persistence(tmp_path: Path) -> None:
    import pytest
    from yt2rutube.config import DEFAULT_GITHUB_RELEASE_REPO, save_config_overrides

    cfg = load_config(root_dir=tmp_path)
    assert cfg.auto_check_updates is True
    assert cfg.github_release_repo == DEFAULT_GITHUB_RELEASE_REPO

    saved = save_config_overrides(
        tmp_path,
        {"auto_check_updates": False, "github_release_repo": "CustomOrg/yt-to-rutube-fork"},
    )
    assert saved.auto_check_updates is False
    assert saved.github_release_repo == "CustomOrg/yt-to-rutube-fork"

    reloaded = load_config(root_dir=tmp_path)
    assert reloaded.auto_check_updates is False
    assert reloaded.github_release_repo == "CustomOrg/yt-to-rutube-fork"

    # Невалидный репозиторий в save_config_overrides -> ValueError
    with pytest.raises(ValueError):
        save_config_overrides(tmp_path, {"github_release_repo": "https://evil.com/a/b"})

    # Повреждённый github_release_repo в config.json безопасно откатывается на дефолт при чтении
    (tmp_path / "config.json").write_text(
        json.dumps({"github_release_repo": "../bad/repo", "auto_check_updates": False}),
        encoding="utf-8",
    )
    safe_cfg = load_config(root_dir=tmp_path)
    assert safe_cfg.github_release_repo == DEFAULT_GITHUB_RELEASE_REPO
    assert safe_cfg.auto_check_updates is False


def test_config_yandex_client_id_validation_and_persistence(tmp_path: Path) -> None:
    import pytest
    from yt2rutube.config import save_config_overrides

    cfg = load_config(root_dir=tmp_path)
    assert cfg.yandex_client_id is None

    custom_id = "0123456789abcdef0123456789abcdef"
    saved = save_config_overrides(tmp_path, {"yandex_client_id": f"  {custom_id}  "})
    assert saved.yandex_client_id == custom_id
    assert load_config(root_dir=tmp_path).yandex_client_id == custom_id

    # Сброс в None через пустую строку
    reset = save_config_overrides(tmp_path, {"yandex_client_id": "   "})
    assert reset.yandex_client_id is None
    assert load_config(root_dir=tmp_path).yandex_client_id is None

    # Невалидный идентификатор -> ValueError
    with pytest.raises(ValueError):
        save_config_overrides(tmp_path, {"yandex_client_id": "not-a-hex-id"})

    # Повреждённое значение в config.json безопасно откатывается в None при чтении
    (tmp_path / "config.json").write_text(
        json.dumps({"yandex_client_id": "bad!!id"}),
        encoding="utf-8",
    )
    assert load_config(root_dir=tmp_path).yandex_client_id is None


