"""Тесты скрипта сборки релиза, манифеста Inno Setup и workflow GitHub Actions."""

from __future__ import annotations

import importlib.util
import re
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

import yt2rutube
from yt2rutube.desktop import SINGLE_INSTANCE_MUTEX_NAME
from yt2rutube.updater import parse_sha256sums, verify_file_sha256


PROJECT_ROOT = Path(__file__).resolve().parents[1]
BUILD_RELEASE_PATH = PROJECT_ROOT / "packaging" / "build_release.py"
INSTALLER_ISS_PATH = PROJECT_ROOT / "packaging" / "installer.iss"
SPEC_PATH = PROJECT_ROOT / "packaging" / "yt2rutube.spec"
ENTRY_POINT_PATH = PROJECT_ROOT / "packaging" / "entry_point.py"
CI_WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "ci.yml"
RELEASE_WORKFLOW_PATH = PROJECT_ROOT / ".github" / "workflows" / "release.yml"


def _load_build_release_module() -> Any:
    """Динамически импортирует packaging/build_release.py без модификации sys.path."""
    assert BUILD_RELEASE_PATH.is_file(), f"Не найден скрипт сборки: {BUILD_RELEASE_PATH}"
    spec = importlib.util.spec_from_file_location("yt2rutube_build_release", BUILD_RELEASE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_read_package_version_matches_yt2rutube_dunder_version(tmp_path: Path) -> None:
    mod = _load_build_release_module()
    assert mod.read_package_version(PROJECT_ROOT) == yt2rutube.__version__

    fake_init = tmp_path / "src" / "yt2rutube" / "__init__.py"
    fake_init.parent.mkdir(parents=True)
    fake_init.write_text('"""Тест."""\n\n__version__ = "2.4.7"\n', encoding="utf-8")
    assert mod.read_package_version(tmp_path) == "2.4.7"

    broken_dir = tmp_path / "broken"
    broken_init = broken_dir / "src" / "yt2rutube" / "__init__.py"
    broken_init.parent.mkdir(parents=True)
    broken_init.write_text('"""Без версии."""\n', encoding="utf-8")
    with pytest.raises(ValueError):
        mod.read_package_version(broken_dir)


def test_verify_tag_matches_version_accepts_exact_and_rejects_mismatch() -> None:
    mod = _load_build_release_module()

    assert mod.verify_tag_matches_version("v1.2.3", "1.2.3") == "1.2.3"
    assert mod.verify_tag_matches_version("V1.2.3", "1.2.3") == "1.2.3"
    assert mod.verify_tag_matches_version("1.2.3", "1.2.3") == "1.2.3"

    for bad_tag in ("v1.2.4", "v1.2.3-beta", "release-1.2.3", "", "refs/tags/v1.2.3"):
        with pytest.raises(ValueError):
            mod.verify_tag_matches_version(bad_tag, "1.2.3")


def test_extract_changelog_section_reads_version_or_unreleased_notes(tmp_path: Path) -> None:
    mod = _load_build_release_module()
    changelog = tmp_path / "CHANGELOG.md"
    changelog.write_text(
        "# Журнал изменений\n\n"
        "## [Невыпущено] - 2026-12-17\n\n"
        "### Добавлено\n"
        "- Установщик Windows и авторелиз.\n\n"
        "## [1.0.0] - 2026-12-16\n\n"
        "### Добавлено\n"
        "- Первый стабильный выпуск.\n\n"
        "## [0.1.0] - 2026-12-15\n\n"
        "- Базовая версия.\n",
        encoding="utf-8",
    )

    exact_notes = mod.extract_changelog_section(changelog, "1.0.0")
    assert "Первый стабильный выпуск." in exact_notes
    assert "Базовая версия." not in exact_notes
    assert "Установщик Windows" not in exact_notes

    fallback_notes = mod.extract_changelog_section(changelog, "1.1.0")
    assert "Установщик Windows и авторелиз." in fallback_notes
    assert "Первый стабильный выпуск." not in fallback_notes


def test_generate_sha256sums_format_compatible_with_updater_parse_sha256sums(
    tmp_path: Path,
) -> None:
    mod = _load_build_release_module()
    setup_file = tmp_path / "yt-to-rutube-Setup-1.0.0.exe"
    zip_file = tmp_path / "yt-to-rutube-1.0.0-win64-portable.zip"
    setup_file.write_bytes(b"fake-installer-binary-content")
    zip_file.write_bytes(b"fake-portable-zip-content")

    sums_path = tmp_path / "SHA256SUMS.txt"
    result_path = mod.generate_sha256sums([setup_file, zip_file], sums_path)
    assert result_path == sums_path

    raw_text = sums_path.read_text(encoding="utf-8")
    lines = [line for line in raw_text.splitlines() if line.strip()]
    assert len(lines) == 2
    for line in lines:
        assert re.fullmatch(r"[0-9a-f]{64}  [^\s/\\]+", line), f"Неверный формат строки: {line!r}"

    parsed = parse_sha256sums(raw_text)
    assert set(parsed.keys()) == {setup_file.name, zip_file.name}
    assert verify_file_sha256(setup_file, parsed[setup_file.name]) is True
    assert verify_file_sha256(zip_file, parsed[zip_file.name]) is True


def test_generate_version_info_file_contains_expected_tuple_and_product_name(
    tmp_path: Path,
) -> None:
    mod = _load_build_release_module()
    out_file = tmp_path / "build" / "version_info.txt"
    result_path = mod.generate_version_info_file("1.2.3", out_file)

    assert result_path == out_file
    assert out_file.is_file()
    content = out_file.read_text(encoding="utf-8")

    assert "VSVersionInfo(" in content
    assert "filevers=(1, 2, 3, 0)" in content
    assert "prodvers=(1, 2, 3, 0)" in content
    assert "ProductName" in content
    assert "yt-to-rutube" in content
    assert "yt-to-rutube.exe" in content
    assert "1.2.3" in content

    with pytest.raises(ValueError):
        mod.generate_version_info_file("not-a-semver", out_file)


def test_extract_ffmpeg_binaries_blocks_zip_slip(tmp_path: Path) -> None:
    mod = _load_build_release_module()
    archive_path = tmp_path / "ffmpeg.zip"
    with zipfile.ZipFile(archive_path, "w") as zf:
        zf.writestr("../../outside_ffmpeg.exe", b"malicious")
        zf.writestr("ffmpeg-9.1/bin/ffmpeg.exe", b"valid-ffmpeg-bytes")
        zf.writestr("ffmpeg-9.1/bin/ffprobe.exe", b"valid-ffprobe-bytes")

    dest_bin = tmp_path / "dist" / "bin"
    ffmpeg_path, ffprobe_path = mod.extract_ffmpeg_binaries(archive_path, dest_bin)

    assert ffmpeg_path == dest_bin / "ffmpeg.exe"
    assert ffprobe_path == dest_bin / "ffprobe.exe"
    assert ffmpeg_path.read_bytes() == b"valid-ffmpeg-bytes"
    assert ffprobe_path.read_bytes() == b"valid-ffprobe-bytes"
    assert not (tmp_path / "outside_ffmpeg.exe").exists()


def test_installer_iss_contains_required_mutex_localappdata_and_output_pattern() -> None:
    assert INSTALLER_ISS_PATH.is_file(), f"Не найден скрипт Inno Setup: {INSTALLER_ISS_PATH}"
    assert SPEC_PATH.is_file(), f"Не найдена спецификация PyInstaller: {SPEC_PATH}"
    assert ENTRY_POINT_PATH.is_file(), f"Не найдена точка входа: {ENTRY_POINT_PATH}"

    raw_iss_bytes = INSTALLER_ISS_PATH.read_bytes()
    assert raw_iss_bytes.startswith(b"\xef\xbb\xbf"), (
        "installer.iss должен быть сохранён в UTF-8 с BOM для корректных русских строк в Inno Setup 6"
    )
    iss_text = raw_iss_bytes.decode("utf-8-sig")

    assert "AppId={{8F6E2A14-4C93-4D6C-9B2B-9B7A12E9C401}" in iss_text
    assert "AppId={{8F6E2A14-4C93-4D6C-9B2B-9B7A12E9C401}}" not in iss_text
    assert "PrivilegesRequired=lowest" in iss_text
    assert r"DefaultDirName={localappdata}\Programs\yt-to-rutube" in iss_text
    assert f"AppMutex={SINGLE_INSTANCE_MUTEX_NAME}" in iss_text or (
        f'#define MyAppMutex "{SINGLE_INSTANCE_MUTEX_NAME}"' in iss_text
        and "AppMutex={#MyAppMutex}" in iss_text
    )
    assert "OutputBaseFilename=yt-to-rutube-Setup-{#MyAppVersion}" in iss_text
    assert "CloseApplications=yes" in iss_text
    assert "tray --minimized" in iss_text
    assert r"compiler:Languages\Russian.isl" in iss_text
    assert "CheckForMutexes(" in iss_text
    assert "skipifnotsilent" in iss_text
    assert "skipifsilent" in iss_text

    # Инсталлятор не должен удалять пользовательскую папку настроек и базы
    assert "[UninstallDelete]" not in iss_text
    assert r'{localappdata}\yt-to-rutube' not in iss_text

    spec_text = SPEC_PATH.read_text(encoding="utf-8")
    assert "exclude_binaries=True" in spec_text
    assert "COLLECT(" in spec_text
    assert "console=False" in spec_text
    assert "favicon.ico" in spec_text


def test_github_workflows_ci_and_release_are_valid_and_safe() -> None:
    assert CI_WORKFLOW_PATH.is_file(), f"Не найден CI workflow: {CI_WORKFLOW_PATH}"
    assert RELEASE_WORKFLOW_PATH.is_file(), f"Не найден Release workflow: {RELEASE_WORKFLOW_PATH}"

    ci_text = CI_WORKFLOW_PATH.read_text(encoding="utf-8")
    rel_text = RELEASE_WORKFLOW_PATH.read_text(encoding="utf-8")

    # Проверяем базовую структуру YAML (и через PyYAML, если пакет установлен)
    for path, content in ((CI_WORKFLOW_PATH, ci_text), (RELEASE_WORKFLOW_PATH, rel_text)):
        assert "\t" not in content, f"Символ табуляции недопустим в YAML: {path}"
        assert "windows-latest" in content
        assert "actions/checkout@" in content
        assert "actions/setup-python@" in content
        assert "node --check src/yt2rutube/static/app.js" in content
        assert "pytest" in content

    try:
        import yaml  # type: ignore[import-untyped]
    except ImportError:
        yaml = None

    if yaml is not None:
        ci_doc = yaml.safe_load(ci_text)
        rel_doc = yaml.safe_load(rel_text)
        ci_on = ci_doc.get("on", ci_doc.get(True))
        rel_on = rel_doc.get("on", rel_doc.get(True))

        assert "push" in ci_on and "pull_request" in ci_on
        assert "master" in ci_on["push"].get("branches", [])

        assert "push" in rel_on and "workflow_dispatch" in rel_on
        assert "tags" in rel_on["push"]
        assert "v*.*.*" in rel_on["push"]["tags"]
        assert "branches" not in rel_on["push"]
        assert rel_doc.get("permissions", {}).get("contents") == "write"
    else:
        assert "branches:" in ci_text
        assert "master" in ci_text
        assert "pull_request:" in ci_text

        assert "workflow_dispatch:" in rel_text
        assert "tags:" in rel_text
        assert "v*.*.*" in rel_text
        assert "contents: write" in rel_text

        # Гарантируем, что release.yml не запускается на обычный push в ветку master
        push_block_match = re.search(r"(?ms)^on:\s*\n(.*?)^[a-zA-Z_]+:", rel_text)
        assert push_block_match is not None
        on_section = push_block_match.group(1)
        assert "branches:" not in on_section

    assert "--verify-tag" in rel_text
    assert "packaging/build_release.py" in rel_text
    assert "gh release" in rel_text
    assert "SHA256SUMS.txt" in rel_text
    assert "yt-to-rutube-Setup-" in rel_text
    assert "-win64-portable.zip" in rel_text
    assert "$LASTEXITCODE" in ci_text
    assert "$PSNativeCommandUseErrorActionPreference = $false" in rel_text
    assert "--prerelease=true" in rel_text and "--prerelease=false" in rel_text
    assert '$canonicalTag = "v$version"' in rel_text


def test_run_inno_setup_raises_clear_error_when_iscc_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod = _load_build_release_module()
    monkeypatch.setattr(mod, "find_iscc_executable", lambda: None)

    with pytest.raises(RuntimeError, match="ISCC.exe"):
        mod.run_inno_setup(
            root_dir=PROJECT_ROOT,
            version="1.0.0",
            source_dir=tmp_path,
            output_dir=tmp_path / "out",
        )


def test_build_release_cli_verify_tag_and_notes_only(tmp_path: Path) -> None:
    mod = _load_build_release_module()
    assert mod.main(["--root", str(PROJECT_ROOT), "--verify-tag", f"v{yt2rutube.__version__}"]) == 0
    assert mod.main(["--root", str(PROJECT_ROOT), "--verify-tag", "v99.99.99"]) == 1

    notes_out = tmp_path / "notes.md"
    rc = mod.main(
        [
            "--root",
            str(PROJECT_ROOT),
            "--extract-notes",
            str(notes_out),
            "--notes-only",
        ]
    )
    assert rc == 0
    assert notes_out.is_file()
    assert notes_out.read_text(encoding="utf-8").strip() != ""


def test_trusted_github_url_and_token_header_security(monkeypatch: pytest.MonkeyPatch) -> None:
    mod = _load_build_release_module()
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secret_test_token")
    monkeypatch.delenv("GH_TOKEN", raising=False)

    # Токен разрешён строго для api.github.com и не утекает на github.com или CDN
    api_headers = mod._headers_for_url(
        "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest",
        {"User-Agent": "test"},
    )
    assert api_headers.get("Authorization") == "Bearer ghp_secret_test_token"

    for no_auth_url in (
        "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.12/yt-dlp.exe",
        "https://objects.githubusercontent.com/github-production-release-asset/file.bin",
        "https://release-assets.githubusercontent.com/file.bin",
    ):
        dl_headers = mod._headers_for_url(no_auth_url, {"User-Agent": "test"})
        assert "Authorization" not in dl_headers

    # Валидные HTTPS-ссылки GitHub допускаются
    assert (
        mod._is_trusted_github_url("https://api.github.com/repos/Ozimnadius/yt-to-rutube/releases/latest")
        == "https://api.github.com/repos/Ozimnadius/yt-to-rutube/releases/latest"
    )
    assert (
        mod._is_trusted_github_url("https://objects.githubusercontent.com/asset.zip")
        == "https://objects.githubusercontent.com/asset.zip"
    )

    # Небезопасные и некорректные ссылки отклоняются
    for bad_url in (
        "",
        "http://github.com/Ozimnadius/yt-to-rutube",
        "https://user@github.com/Ozimnadius/yt-to-rutube",
        "https://user:pass@api.github.com/repos/a/b",
        "https://github.com./Ozimnadius/yt-to-rutube",
        "https://a..github.com/file.exe",
        "https://github.com:99999/file.exe",
        "https://github.com/path with space",
        "https://github.com/line\nbreak",
        "https://evilgithub.com/file.exe",
    ):
        with pytest.raises(RuntimeError):
            mod._is_trusted_github_url(bad_url)


def test_lookup_sha256_case_insensitive_fallback() -> None:
    mod = _load_build_release_module()
    digest_a = "a" * 64
    digest_b = "b" * 64
    checksums = mod._parse_checksums(
        f"{digest_a}  YT-DLP.EXE\n"
        f"{digest_b}  *bin/FFmpeg-n8.1-win64-gpl.zip\n"
    )

    assert mod._lookup_sha256(checksums, "YT-DLP.EXE") == digest_a
    assert mod._lookup_sha256(checksums, "yt-dlp.exe") == digest_a
    assert mod._lookup_sha256(checksums, "ffmpeg-n8.1-win64-gpl.zip") == digest_b
    assert mod._lookup_sha256(checksums, "missing.exe") is None

