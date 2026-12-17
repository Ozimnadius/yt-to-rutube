"""Тесты модуля автообновления приложения и yt-dlp.exe."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import httpx
import pytest

from yt2rutube.config import load_config
from yt2rutube.updater import (
    DEFAULT_GITHUB_RELEASE_REPO,
    YT_DLP_RELEASE_REPO,
    ReleaseInfo,
    UpdateCheckResult,
    UpdateError,
    check_app_update,
    download_and_verify_installer,
    get_yt_dlp_version,
    is_newer_version,
    launch_silent_installer,
    parse_semver,
    parse_sha256sums,
    update_yt_dlp_binary,
    validate_download_url,
    validate_github_repo,
    verify_file_sha256,
)


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def test_validate_github_repo_and_download_url() -> None:
    assert DEFAULT_GITHUB_RELEASE_REPO == "Ozimnadius/yt-to-rutube"
    assert YT_DLP_RELEASE_REPO == "yt-dlp/yt-dlp"

    assert validate_github_repo("Ozimnadius/yt-to-rutube") == "Ozimnadius/yt-to-rutube"
    assert validate_github_repo("  yt-dlp/yt-dlp  ") == "yt-dlp/yt-dlp"
    assert validate_github_repo("user_1-a.b/repo_2-c.d") == "user_1-a.b/repo_2-c.d"

    for bad_repo in (
        "",
        "   ",
        "only-owner",
        "a/b/c",
        "../evil",
        "owner/..",
        "owner/.",
        "./repo",
        "https://github.com/Ozimnadius/yt-to-rutube",
        "owner/repo with space",
        "owner/repo\n",
    ):
        with pytest.raises(ValueError):
            validate_github_repo(bad_repo)

    for ok_url in (
        "https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.0.0/yt-to-rutube-Setup-1.0.0.exe",
        "https://api.github.com/repos/Ozimnadius/yt-to-rutube/releases/latest",
        "https://objects.githubusercontent.com/github-production-release-asset-2e65be/file.exe",
        "https://release-assets.githubusercontent.com/file.exe",
        "https://githubusercontent.com/file.exe",
    ):
        assert validate_download_url(ok_url) == ok_url

    for bad_url in (
        "",
        "http://github.com/Ozimnadius/yt-to-rutube/releases/latest",
        "http://objects.githubusercontent.com/file.exe",
        "https://evil.com/yt-to-rutube-Setup-1.0.0.exe",
        "https://github.com.evil.com/file.exe",
        "https://notgithub.com/file.exe",
        "https://evilgithubusercontent.com/file.exe",
        "https://user:pass@github.com/file.exe",
        "https://github.com/file with space.exe",
        "https://github.com/file\n.exe",
        "file:///C:/Windows/win.ini",
        "https://github.com./file.exe",
    ):
        with pytest.raises(UpdateError):
            validate_download_url(bad_url)


def test_semver_comparison_and_ignores_draft_or_prerelease() -> None:
    assert parse_semver("1.2.3") == (1, 2, 3)
    assert parse_semver("v1.2.3") == (1, 2, 3)
    assert parse_semver("V0.10.2") == (0, 10, 2)

    for bad_ver in ("", "1.2", "1.2.3.4", "1.2.3-beta.1", "v1.a.0", "latest"):
        with pytest.raises(ValueError):
            parse_semver(bad_ver)

    assert is_newer_version("0.1.0", "1.0.0") is True
    assert is_newer_version("0.1.0", "v0.1.1") is True
    assert is_newer_version("1.0.0", "1.0.0") is False
    assert is_newer_version("1.2.0", "1.1.9") is False

    # 1. HTTP 404 (релизов ещё нет) -> без ошибки и update_available=False
    client_404 = httpx.Client(
        transport=httpx.MockTransport(lambda _req: httpx.Response(404, json={"message": "Not Found"}))
    )
    res_404 = check_app_update("Ozimnadius/yt-to-rutube", "0.1.0", client=client_404)
    assert isinstance(res_404, UpdateCheckResult)
    assert res_404.update_available is False
    assert res_404.latest is None
    assert res_404.error is None

    # 2. Черновик (draft=True) игнорируется
    client_draft = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"tag_name": "v2.0.0", "draft": True, "prerelease": False})
        )
    )
    res_draft = check_app_update("Ozimnadius/yt-to-rutube", "0.1.0", client=client_draft)
    assert res_draft.update_available is False
    assert res_draft.latest is None
    assert res_draft.error is None

    # 3. Пререлиз (prerelease=True) игнорируется
    client_pre = httpx.Client(
        transport=httpx.MockTransport(
            lambda _req: httpx.Response(200, json={"tag_name": "v2.0.0", "draft": False, "prerelease": True})
        )
    )
    res_pre = check_app_update("Ozimnadius/yt-to-rutube", "0.1.0", client=client_pre)
    assert res_pre.update_available is False
    assert res_pre.latest is None
    assert res_pre.error is None


def test_check_app_update_parses_latest_release_and_assets() -> None:
    captured_headers: dict[str, str] = {}

    def _handler(req: httpx.Request) -> httpx.Response:
        captured_headers.update({k.lower(): v for k, v in req.headers.items()})
        assert str(req.url) == "https://api.github.com/repos/Ozimnadius/yt-to-rutube/releases/latest"
        return httpx.Response(
            200,
            json={
                "tag_name": "v1.2.0",
                "html_url": "https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.2.0",
                "body": "Добавлено автообновление и обновление yt-dlp.",
                "draft": False,
                "prerelease": False,
                "published_at": "2026-12-17T12:00:00Z",
                "assets": [
                    {
                        "name": "yt-to-rutube-1.2.0-win64-portable.zip",
                        "browser_download_url": "https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/yt-to-rutube-1.2.0-win64-portable.zip",
                    },
                    {
                        "name": "yt-to-rutube-Setup-1.2.0.exe",
                        "browser_download_url": "https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/yt-to-rutube-Setup-1.2.0.exe",
                    },
                    {
                        "name": "SHA256SUMS.txt",
                        "browser_download_url": "https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/SHA256SUMS.txt",
                    },
                ],
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    res = check_app_update("Ozimnadius/yt-to-rutube", "0.1.0", client=client)

    assert captured_headers["accept"] == "application/vnd.github+json"
    assert captured_headers["user-agent"] == "yt-to-rutube/0.1.0"
    assert res.error is None
    assert res.current_version == "0.1.0"
    assert res.update_available is True
    assert res.checked_at.endswith("Z")
    assert res.latest is not None
    assert res.latest.version == "1.2.0"
    assert res.latest.tag_name == "v1.2.0"
    assert res.latest.html_url == "https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.2.0"
    assert "автообновление" in res.latest.notes
    assert res.latest.installer_name == "yt-to-rutube-Setup-1.2.0.exe"
    assert res.latest.installer_url and res.latest.installer_url.endswith("yt-to-rutube-Setup-1.2.0.exe")
    assert res.latest.checksums_url and res.latest.checksums_url.endswith("SHA256SUMS.txt")
    assert res.latest.published_at == "2026-12-17T12:00:00Z"

    # Если текущая версия уже равна или выше -> update_available=False, но latest возвращается
    res_same = check_app_update("Ozimnadius/yt-to-rutube", "1.2.0", client=client)
    assert res_same.update_available is False
    assert res_same.latest is not None
    assert res_same.error is None

    # Сетевые сбои, HTTP 500 и битый JSON не роняют вызов и отдают понятную русскую ошибку
    def _net_err(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    res_net = check_app_update("Ozimnadius/yt-to-rutube", "0.1.0", client=httpx.Client(transport=httpx.MockTransport(_net_err)))
    assert res_net.update_available is False
    assert res_net.latest is None
    assert res_net.error is not None and len(res_net.error) > 5

    res_500 = check_app_update(
        "Ozimnadius/yt-to-rutube",
        "0.1.0",
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(500, text="err"))),
    )
    assert res_500.update_available is False
    assert res_500.error is not None and "500" in res_500.error

    res_bad_json = check_app_update(
        "Ozimnadius/yt-to-rutube",
        "0.1.0",
        client=httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(200, text="{broken"))),
    )
    assert res_bad_json.update_available is False
    assert res_bad_json.error is not None


def test_parse_sha256sums_and_verify_file_sha256(tmp_path: Path) -> None:
    sample = b"payload-data-for-sha256"
    digest = _sha256_hex(sample)
    digest_upper = digest.upper()
    other_digest = _sha256_hex(b"other")

    text = "\n".join(
        [
            "# Комментарий",
            "",
            f"{digest_upper}  dist/yt-to-rutube-Setup-1.0.0.exe",
            f"{other_digest} *./yt-dlp.exe",
            "short_invalid_hash  broken.exe",
            "zzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzzz  nonhex.exe",
        ]
    )
    parsed = parse_sha256sums(text)
    assert parsed["yt-to-rutube-Setup-1.0.0.exe"] == digest
    assert parsed["yt-dlp.exe"] == other_digest
    assert "broken.exe" not in parsed
    assert "nonhex.exe" not in parsed

    target = tmp_path / "sample.bin"
    target.write_bytes(sample)
    assert verify_file_sha256(target, digest) is True
    assert verify_file_sha256(target, digest_upper) is True
    assert verify_file_sha256(target, other_digest) is False
    assert verify_file_sha256(target, "not-a-valid-hex") is False
    assert verify_file_sha256(tmp_path / "missing.bin", digest) is False


def test_download_and_verify_installer_succeeds_on_matching_sha256(tmp_path: Path) -> None:
    installer_bytes = b"MZ" + (b"A" * 512)
    expected_sha = _sha256_hex(installer_bytes)
    checksums_body = f"{expected_sha}  yt-to-rutube-Setup-1.2.0.exe\n"

    release = ReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.2.0",
        notes="",
        installer_name="yt-to-rutube-Setup-1.2.0.exe",
        installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/yt-to-rutube-Setup-1.2.0.exe",
        checksums_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/SHA256SUMS.txt",
        published_at="2026-12-17T12:00:00Z",
    )

    cdn_url = "https://objects.githubusercontent.com/github-production-release-asset/Setup-1.2.0.exe"

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == release.checksums_url:
            return httpx.Response(200, text=checksums_body)
        if url == release.installer_url:
            return httpx.Response(302, headers={"Location": cdn_url})
        if url == cdn_url:
            return httpx.Response(
                200,
                content=installer_bytes,
                headers={"Content-Length": str(len(installer_bytes))},
            )
        return httpx.Response(404)

    progress_events: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(_handler))
    out_path = download_and_verify_installer(
        release,
        tmp_path / "updates",
        on_progress=progress_events.append,
        client=client,
    )

    assert out_path == tmp_path / "updates" / "yt-to-rutube-Setup-1.2.0.exe"
    assert out_path.is_file()
    assert out_path.read_bytes() == installer_bytes
    assert not (tmp_path / "updates" / ".yt-to-rutube-Setup-1.2.0.exe.part").exists()
    assert progress_events and progress_events[-1] == 100.0


def test_download_and_verify_installer_deletes_file_and_raises_on_sha256_mismatch_or_missing_checksums(
    tmp_path: Path,
) -> None:
    dest_dir = tmp_path / "updates"

    # 1. Отсутствует checksums_url -> UpdateError без скачивания установщика
    installer_requested = {"count": 0}

    def _fail_if_installer(req: httpx.Request) -> httpx.Response:
        installer_requested["count"] += 1
        return httpx.Response(200, content=b"MZ")

    rel_no_sums = ReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.2.0",
        notes="",
        installer_name="yt-to-rutube-Setup-1.2.0.exe",
        installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/yt-to-rutube-Setup-1.2.0.exe",
        checksums_url=None,
        published_at=None,
    )
    with pytest.raises(UpdateError, match="SHA256SUMS"):
        download_and_verify_installer(
            rel_no_sums,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_fail_if_installer)),
        )
    assert installer_requested["count"] == 0

    # 2. В SHA256SUMS.txt нет записи для этого установщика -> UpdateError до скачивания установщика
    rel_missing_entry = ReleaseInfo(
        version="1.2.0",
        tag_name="v1.2.0",
        html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.2.0",
        notes="",
        installer_name="yt-to-rutube-Setup-1.2.0.exe",
        installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/yt-to-rutube-Setup-1.2.0.exe",
        checksums_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/SHA256SUMS.txt",
        published_at=None,
    )

    def _handler_missing_entry(req: httpx.Request) -> httpx.Response:
        if str(req.url) == rel_missing_entry.checksums_url:
            return httpx.Response(200, text=f"{_sha256_hex(b'zip')}  other-file.zip\n")
        installer_requested["count"] += 1
        return httpx.Response(200, content=b"MZ")

    with pytest.raises(UpdateError, match="SHA256SUMS"):
        download_and_verify_installer(
            rel_missing_entry,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_handler_missing_entry)),
        )
    assert installer_requested["count"] == 0

    # 3. Несовпадение SHA-256 -> временный .part удаляется, итоговый .exe не создаётся
    expected_sha = _sha256_hex(b"good-installer-bytes")
    corrupted_bytes = b"corrupted-installer-bytes"

    def _handler_corrupt(req: httpx.Request) -> httpx.Response:
        if str(req.url) == rel_missing_entry.checksums_url:
            return httpx.Response(200, text=f"{expected_sha}  yt-to-rutube-Setup-1.2.0.exe\n")
        return httpx.Response(200, content=corrupted_bytes)

    with pytest.raises(UpdateError, match="SHA-256"):
        download_and_verify_installer(
            rel_missing_entry,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_handler_corrupt)),
        )
    assert not (dest_dir / "yt-to-rutube-Setup-1.2.0.exe").exists()
    assert not (dest_dir / ".yt-to-rutube-Setup-1.2.0.exe.part").exists()

    # 4. Редирект на недоверенный домен или HTTP блокируется до загрузки тела
    def _handler_evil_redirect(req: httpx.Request) -> httpx.Response:
        if str(req.url) == rel_missing_entry.checksums_url:
            return httpx.Response(200, text=f"{expected_sha}  yt-to-rutube-Setup-1.2.0.exe\n")
        if str(req.url) == rel_missing_entry.installer_url:
            return httpx.Response(302, headers={"Location": "https://evil.example.com/payload.exe"})
        pytest.fail("Запрос не должен уходить на недоверенный домен!")

    with pytest.raises(UpdateError):
        download_and_verify_installer(
            rel_missing_entry,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_handler_evil_redirect)),
        )
    assert not (dest_dir / ".yt-to-rutube-Setup-1.2.0.exe.part").exists()

    # 4б. Редирект с HTTPS на незащищённый HTTP блокируется
    def _handler_http_downgrade(req: httpx.Request) -> httpx.Response:
        if str(req.url) == rel_missing_entry.checksums_url:
            return httpx.Response(200, text=f"{expected_sha}  yt-to-rutube-Setup-1.2.0.exe\n")
        if str(req.url) == rel_missing_entry.installer_url:
            return httpx.Response(
                302,
                headers={"Location": "http://objects.githubusercontent.com/payload.exe"},
            )
        pytest.fail("Запрос не должен уходить по незащищённому HTTP!")

    with pytest.raises(UpdateError, match="HTTPS"):
        download_and_verify_installer(
            rel_missing_entry,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_handler_http_downgrade)),
        )

    # 4в. Бесконечная цепочка редиректов (> 5 шагов) обрывается
    def _handler_redirect_loop(req: httpx.Request) -> httpx.Response:
        if str(req.url) == rel_missing_entry.checksums_url:
            return httpx.Response(200, text=f"{expected_sha}  yt-to-rutube-Setup-1.2.0.exe\n")
        return httpx.Response(
            302,
            headers={"Location": "https://objects.githubusercontent.com/loop.exe"},
        )

    with pytest.raises(UpdateError, match="перенаправлений"):
        download_and_verify_installer(
            rel_missing_entry,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_handler_redirect_loop)),
        )

    # 4г. Слишком большой SHA256SUMS.txt (> 1 МБ) отклоняется
    def _handler_huge_checksums(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"a" * (1024 * 1024 + 16))

    with pytest.raises(UpdateError, match="размер"):
        download_and_verify_installer(
            rel_missing_entry,
            dest_dir,
            client=httpx.Client(transport=httpx.MockTransport(_handler_huge_checksums)),
        )

    # 5. Опасное имя файла (path traversal или не .exe) отклоняется
    for bad_name in ("../evil.exe", "sub/setup.exe", "setup.bat"):
        bad_rel = ReleaseInfo(
            version="1.2.0",
            tag_name="v1.2.0",
            html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.2.0",
            notes="",
            installer_name=bad_name,
            installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/setup.exe",
            checksums_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.2.0/SHA256SUMS.txt",
            published_at=None,
        )
        with pytest.raises(UpdateError):
            download_and_verify_installer(bad_rel, dest_dir)


def test_launch_silent_installer_passes_verysilent_and_restart_flags(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    installer = tmp_path / "yt-to-rutube-Setup-1.2.0.exe"
    installer.write_bytes(b"MZ")

    popen_calls: list[tuple[list[str], dict[str, Any]]] = []

    def _fake_popen(cmd: list[str], **kwargs: Any) -> Any:
        popen_calls.append((cmd, kwargs))

        class _Proc:
            pid = 4321

        return _Proc()

    monkeypatch.setattr(subprocess, "Popen", _fake_popen)
    launch_silent_installer(installer)

    assert len(popen_calls) == 1
    cmd, kwargs = popen_calls[0]
    assert cmd[0] == str(installer)
    for flag in (
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        "/RESTARTAPPLICATIONS",
        "/SP-",
    ):
        assert flag in cmd
    assert kwargs.get("shell", False) is False
    assert kwargs.get("stdin") == subprocess.DEVNULL
    assert kwargs.get("close_fds") is True
    if sys.platform == "win32":
        expected_flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS
        assert (kwargs.get("creationflags", 0) & expected_flags) == expected_flags

    # Отклоняем отсутствующий файл и не-.exe файл
    with pytest.raises(UpdateError):
        launch_silent_installer(tmp_path / "missing.exe")

    not_exe = tmp_path / "script.bat"
    not_exe.write_text("echo hi", encoding="utf-8")
    with pytest.raises(UpdateError):
        launch_silent_installer(not_exe)


def test_update_yt_dlp_binary_verifies_sha256_and_replaces_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.bin_dir.mkdir(parents=True, exist_ok=True)
    target = cfg.bin_dir / "yt-dlp.exe"
    target.write_bytes(b"OLD_YT_DLP_BINARY")

    new_bytes = b"NEW_YT_DLP_BINARY_2026_12_17"
    new_sha = _sha256_hex(new_bytes)
    cdn_url = "https://release-assets.githubusercontent.com/yt-dlp/yt-dlp.exe"

    def _handler(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest":
            return httpx.Response(
                200,
                json={
                    "tag_name": "2026.12.17",
                    "assets": [
                        {
                            "name": "yt-dlp.exe",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/yt-dlp.exe",
                        },
                        {
                            "name": "SHA2-256SUMS",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/SHA2-256SUMS",
                        },
                    ],
                },
            )
        if url.endswith("/SHA2-256SUMS"):
            return httpx.Response(200, text=f"{new_sha}  yt-dlp.exe\n")
        if url.endswith("/yt-dlp.exe") and "github.com" in url:
            return httpx.Response(302, headers={"Location": cdn_url})
        if url == cdn_url:
            return httpx.Response(200, content=new_bytes, headers={"Content-Length": str(len(new_bytes))})
        return httpx.Response(404)

    def _fake_run(cmd: list[str], **_kwargs: Any) -> Any:
        assert cmd[1] == "--version"
        ver = "2026.12.17\n" if target.read_bytes() == new_bytes else "2026.12.12\n"

        class _Completed:
            returncode = 0
            stdout = ver
            stderr = ""

        return _Completed()

    monkeypatch.setattr(subprocess, "run", _fake_run)
    assert get_yt_dlp_version(cfg) == "2026.12.12"

    progress: list[float] = []
    client = httpx.Client(transport=httpx.MockTransport(_handler))
    res = update_yt_dlp_binary(cfg, on_progress=progress.append, client=client)

    assert res["updated"] is True
    assert res["previous_version"] == "2026.12.12"
    assert res["version"] == "2026.12.17"
    assert res["release_tag"] == "2026.12.17"
    assert Path(res["path"]) == target
    assert target.read_bytes() == new_bytes
    assert not (cfg.bin_dir / ".yt-dlp.exe.part").exists()
    assert progress and progress[-1] == 100.0


def test_update_yt_dlp_binary_preserves_old_binary_on_sha256_mismatch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.bin_dir.mkdir(parents=True, exist_ok=True)
    target = cfg.bin_dir / "yt-dlp.exe"
    original_bytes = b"ORIGINAL_WORKING_YT_DLP"
    target.write_bytes(original_bytes)

    good_sha = _sha256_hex(b"expected-binary")

    def _handler_bad_hash(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest":
            return httpx.Response(
                200,
                json={
                    "tag_name": "2026.12.17",
                    "assets": [
                        {
                            "name": "yt-dlp.exe",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/yt-dlp.exe",
                        },
                        {
                            "name": "SHA2-256SUMS",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/SHA2-256SUMS",
                        },
                    ],
                },
            )
        if url.endswith("/SHA2-256SUMS"):
            return httpx.Response(200, text=f"{good_sha}  yt-dlp.exe\n")
        return httpx.Response(200, content=b"TAMPERED_BINARY")

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: type("_R", (), {"returncode": 0, "stdout": "2026.12.12\n", "stderr": ""})(),
    )

    with pytest.raises(UpdateError, match="SHA-256"):
        update_yt_dlp_binary(cfg, client=httpx.Client(transport=httpx.MockTransport(_handler_bad_hash)))

    # Старый рабочий бинарник не затронут, временный .part удалён
    assert target.read_bytes() == original_bytes
    assert not (cfg.bin_dir / ".yt-dlp.exe.part").exists()

    # Отсутствие SHA2-256SUMS тоже сохраняет старый бинарник
    def _handler_no_sums(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "tag_name": "2026.12.17",
                "assets": [
                    {
                        "name": "yt-dlp.exe",
                        "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/yt-dlp.exe",
                    }
                ],
            },
        )

    with pytest.raises(UpdateError, match="SHA2-256SUMS"):
        update_yt_dlp_binary(cfg, client=httpx.Client(transport=httpx.MockTransport(_handler_no_sums)))
    assert target.read_bytes() == original_bytes

    # Редирект yt-dlp.exe на недоверенный домен блокируется, старый бинарник не тронут
    def _handler_evil_ytdlp_redirect(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest":
            return httpx.Response(
                200,
                json={
                    "tag_name": "2026.12.17",
                    "assets": [
                        {
                            "name": "yt-dlp.exe",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/yt-dlp.exe",
                        },
                        {
                            "name": "SHA2-256SUMS",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.17/SHA2-256SUMS",
                        },
                    ],
                },
            )
        if url.endswith("/SHA2-256SUMS"):
            return httpx.Response(200, text=f"{good_sha}  yt-dlp.exe\n")
        if url.endswith("/yt-dlp.exe"):
            return httpx.Response(302, headers={"Location": "https://evil.example.org/yt-dlp.exe"})
        pytest.fail("Запрос не должен уходить на сторонний домен!")

    with pytest.raises(UpdateError):
        update_yt_dlp_binary(
            cfg,
            client=httpx.Client(transport=httpx.MockTransport(_handler_evil_ytdlp_redirect)),
        )
    assert target.read_bytes() == original_bytes
    assert not (cfg.bin_dir / ".yt-dlp.exe.part").exists()


def test_updater_redirects_relative_and_protocol_relative_and_ytdlp_permission_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    # 1. Относительный редирект Location: /assets/... на доверенном домене работает
    installer_bytes = b"MZ-RELATIVE-REDIRECT-OK"
    expected_sha = _sha256_hex(installer_bytes)
    rel = ReleaseInfo(
        version="1.3.0",
        tag_name="v1.3.0",
        html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.3.0",
        notes="",
        installer_name="yt-to-rutube-Setup-1.3.0.exe",
        installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.3.0/yt-to-rutube-Setup-1.3.0.exe",
        checksums_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.3.0/SHA256SUMS.txt",
        published_at=None,
    )

    def _handler_relative(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == rel.checksums_url:
            return httpx.Response(200, text=f"{expected_sha}  yt-to-rutube-Setup-1.3.0.exe\n")
        if url == rel.installer_url:
            return httpx.Response(302, headers={"Location": "/assets/yt-to-rutube-Setup-1.3.0.exe"})
        if url == "https://github.com/assets/yt-to-rutube-Setup-1.3.0.exe":
            return httpx.Response(200, content=installer_bytes)
        return httpx.Response(404)

    out_path = download_and_verify_installer(
        rel,
        tmp_path / "rel_ok",
        client=httpx.Client(transport=httpx.MockTransport(_handler_relative)),
    )
    assert out_path.read_bytes() == installer_bytes

    # 2. Protocol-relative редирект Location: //evil.com/... блокируется до обращения к evil.com
    def _handler_proto_relative(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == rel.checksums_url:
            return httpx.Response(200, text=f"{expected_sha}  yt-to-rutube-Setup-1.3.0.exe\n")
        if url == rel.installer_url:
            return httpx.Response(302, headers={"Location": "//evil.com/yt-to-rutube-Setup-1.3.0.exe"})
        pytest.fail(f"Не должен выполняться запрос на недоверенный адрес: {url}")

    with pytest.raises(UpdateError):
        download_and_verify_installer(
            rel,
            tmp_path / "proto_rel_blocked",
            client=httpx.Client(transport=httpx.MockTransport(_handler_proto_relative)),
        )
    assert not (tmp_path / "proto_rel_blocked" / ".yt-to-rutube-Setup-1.3.0.exe.part").exists()

    # 3. PermissionError при os.replace в update_yt_dlp_binary -> UpdateError, .part удалён, старый файл цел
    cfg = load_config(root_dir=tmp_path / "perm_case")
    cfg.bin_dir.mkdir(parents=True, exist_ok=True)
    target = cfg.bin_dir / "yt-dlp.exe"
    old_bytes = b"STILL_LOCKED_OLD_YT_DLP"
    target.write_bytes(old_bytes)

    new_bytes = b"FRESH_YT_DLP_BYTES"
    new_sha = _sha256_hex(new_bytes)

    def _handler_ytdlp(req: httpx.Request) -> httpx.Response:
        url = str(req.url)
        if url == "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest":
            return httpx.Response(
                200,
                json={
                    "tag_name": "2026.12.18",
                    "assets": [
                        {
                            "name": "yt-dlp.exe",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.18/yt-dlp.exe",
                        },
                        {
                            "name": "SHA2-256SUMS",
                            "browser_download_url": "https://github.com/yt-dlp/yt-dlp/releases/download/2026.12.18/SHA2-256SUMS",
                        },
                    ],
                },
            )
        if url.endswith("/SHA2-256SUMS"):
            return httpx.Response(200, text=f"{new_sha}  yt-dlp.exe\n")
        return httpx.Response(200, content=new_bytes)

    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *_a, **_kw: type("_R", (), {"returncode": 0, "stdout": "2026.12.12\n", "stderr": ""})(),
    )

    def _fail_replace(_src: Any, _dst: Any) -> None:
        raise PermissionError("Файл yt-dlp.exe занят другим процессом")

    monkeypatch.setattr(os, "replace", _fail_replace)

    with pytest.raises(UpdateError):
        update_yt_dlp_binary(cfg, client=httpx.Client(transport=httpx.MockTransport(_handler_ytdlp)))

    assert target.read_bytes() == old_bytes
    assert not (cfg.bin_dir / ".yt-dlp.exe.part").exists()

