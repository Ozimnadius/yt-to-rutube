"""Безопасный модуль проверки и установки обновлений приложения и yt-dlp.exe через GitHub Releases."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlparse

import httpx

from yt2rutube import __version__
from yt2rutube.config import DEFAULT_GITHUB_RELEASE_REPO, AppConfig, validate_github_repo
from yt2rutube.downloader import _subprocess_hidden_kwargs, resolve_yt_dlp_bin


YT_DLP_RELEASE_REPO = "yt-dlp/yt-dlp"
MAX_REDIRECTS = 5
MAX_CHECKSUMS_BYTES = 1024 * 1024  # 1 МБ
DOWNLOAD_CHUNK_SIZE = 256 * 1024   # 256 КБ
API_TIMEOUT_SEC = 10.0
DOWNLOAD_TIMEOUT_SEC = 60.0

_SEMVER_RE = re.compile(r"^[vV]?(\d+)\.(\d+)\.(\d+)$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_TRUSTED_ROOT_DOMAINS = ("github.com", "githubusercontent.com")


class UpdateError(RuntimeError):
    """Ошибка проверки, скачивания, верификации SHA-256 или запуска обновления."""


@dataclass
class ReleaseInfo:
    """Информация о релизе приложения на GitHub Releases."""

    version: str
    tag_name: str
    html_url: str
    notes: str
    installer_name: str | None
    installer_url: str | None
    checksums_url: str | None
    published_at: str | None


@dataclass
class UpdateCheckResult:
    """Результат проверки наличия обновлений приложения."""

    current_version: str
    update_available: bool
    latest: ReleaseInfo | None
    checked_at: str
    error: str | None = None


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_trusted_github_host(hostname: str) -> bool:
    host = (hostname or "").lower()
    if not host or host.endswith(".") or ".." in host:
        return False
    for domain in _TRUSTED_ROOT_DOMAINS:
        if host == domain or host.endswith(f".{domain}"):
            return True
    return False


def validate_download_url(url: str) -> str:
    """Проверяет, что ссылка использует HTTPS и указывает строго на доверенный домен GitHub."""
    if not isinstance(url, str):
        raise UpdateError("Пустой URL источника обновления.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise UpdateError("Ссылка обновления содержит недопустимые управляющие символы.")
    clean = url.strip(" ")
    if not clean:
        raise UpdateError("Пустой URL источника обновления.")
    if any(ch.isspace() for ch in clean):
        raise UpdateError("Ссылка обновления содержит недопустимые пробелы.")

    try:
        parsed = urlparse(clean)
    except ValueError as exc:
        raise UpdateError(f"Некорректная ссылка обновления: {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise UpdateError("Разрешены только защищённые HTTPS-ссылки для обновлений.")
    if not parsed.netloc or "@" in parsed.netloc or parsed.username or parsed.password:
        raise UpdateError("Некорректный адрес хоста в ссылке обновления.")

    try:
        _ = parsed.port
    except ValueError as exc:
        raise UpdateError(f"Некорректный порт в ссылке обновления: {exc}") from exc

    hostname = (parsed.hostname or "").lower()
    if not _is_trusted_github_host(hostname):
        raise UpdateError(
            f"Домен «{hostname or 'неизвестный'}» не входит в список доверенных доменов GitHub."
        )
    return clean


def parse_semver(raw: str) -> tuple[int, int, int]:
    """Разбирает строку версии формата X.Y.Z или vX.Y.Z в кортеж (major, minor, patch)."""
    cleaned = "" if raw is None else str(raw).strip()
    match = _SEMVER_RE.fullmatch(cleaned)
    if not match:
        raise ValueError(f"Некорректный формат версии: {raw!r} (ожидается X.Y.Z или vX.Y.Z).")
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_newer_version(current: str, candidate: str) -> bool:
    """Возвращает True, если версия candidate строго новее current."""
    return parse_semver(candidate) > parse_semver(current)


def _normalize_asset_basename(raw_name: str) -> str:
    return Path(raw_name.replace("\\", "/")).name


def parse_sha256sums(text: str) -> dict[str, str]:
    """Разбирает содержимое SHA256SUMS.txt / SHA2-256SUMS в словарь {basename: sha256_lower}."""
    result: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest = match.group(1).lower()
        raw_filename = match.group(2).strip()
        if not raw_filename:
            continue
        base_name = _normalize_asset_basename(raw_filename)
        if not base_name or base_name in {".", ".."}:
            continue
        result[base_name] = digest
    return result


def _lookup_sha256(checksums: dict[str, str], filename: str) -> str | None:
    """Ищет SHA-256 по точному имени файла с запасным регистронезависимым поиском."""
    if filename in checksums:
        return checksums[filename]
    target_lower = filename.lower()
    for name, digest in checksums.items():
        if name.lower() == target_lower:
            return digest
    return None


def verify_file_sha256(file_path: Path, expected_hex: str) -> bool:
    """Потоково вычисляет SHA-256 файла (чанками 256 КБ) и сверяет через hmac.compare_digest."""
    clean_expected = "" if expected_hex is None else str(expected_hex).strip().lower()
    if not _HEX64_RE.fullmatch(clean_expected):
        return False
    path = Path(file_path)
    if not path.is_file():
        return False

    hasher = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            while True:
                chunk = handle.read(DOWNLOAD_CHUNK_SIZE)
                if not chunk:
                    break
                hasher.update(chunk)
    except OSError:
        return False

    return hmac.compare_digest(hasher.hexdigest().lower(), clean_expected)


def _client_ctx(client: httpx.Client | None, *, timeout: float) -> Any:
    if client is not None:
        return nullcontext(client)
    return httpx.Client(timeout=timeout, follow_redirects=False)


def _request_with_safe_redirects(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
    max_bytes: int | None = None,
) -> tuple[int, bytes, dict[str, str]]:
    """Выполняет GET с ручной проверкой каждого редиректа (до MAX_REDIRECTS) на доверенный HTTPS GitHub."""
    current_url = validate_download_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        with client.stream(
            "GET",
            current_url,
            headers=headers,
            follow_redirects=False,
        ) as resp:
            status = resp.status_code
            resp_headers = {k.lower(): v for k, v in resp.headers.items()}
            if status in _REDIRECT_CODES:
                location = resp.headers.get("Location")
                if not location:
                    raise UpdateError("Сервер вернул перенаправление без заголовка Location.")
                next_url = urljoin(current_url, location.strip())
                current_url = validate_download_url(next_url)
                continue

            chunks: list[bytes] = []
            total = 0
            for chunk in resp.iter_bytes(chunk_size=DOWNLOAD_CHUNK_SIZE):
                if not chunk:
                    continue
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise UpdateError(
                        f"Превышен допустимый размер ответа сервера ({max_bytes} байт)."
                    )
                chunks.append(chunk)
            return status, b"".join(chunks), resp_headers

    raise UpdateError("Превышено максимальное число перенаправлений при обращении к GitHub.")


def _stream_download_to_file(
    client: httpx.Client,
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str],
    on_progress: Callable[[float], None] | None = None,
) -> None:
    """Потоково скачивает файл с проверкой доверенных доменов на каждом шаге редиректа."""
    current_url = validate_download_url(url)
    for _ in range(MAX_REDIRECTS + 1):
        with client.stream(
            "GET",
            current_url,
            headers=headers,
            follow_redirects=False,
        ) as resp:
            status = resp.status_code
            if status in _REDIRECT_CODES:
                location = resp.headers.get("Location")
                if not location:
                    raise UpdateError("Сервер вернул перенаправление без заголовка Location.")
                next_url = urljoin(current_url, location.strip())
                current_url = validate_download_url(next_url)
                continue

            if status != 200:
                raise UpdateError(f"Не удалось скачать файл обновления: сервер вернул HTTP {status}.")

            raw_len = resp.headers.get("Content-Length")
            total_size: int | None = None
            if raw_len:
                try:
                    parsed_len = int(raw_len)
                    if parsed_len > 0:
                        total_size = parsed_len
                except ValueError:
                    total_size = None

            downloaded = 0
            last_reported_pct = -1.0
            with dest_path.open("wb") as handle:
                for chunk in resp.iter_bytes(chunk_size=DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    handle.write(chunk)
                    downloaded += len(chunk)
                    if on_progress is not None and total_size:
                        pct = min(99.0, (downloaded * 100.0) / total_size)
                        if pct - last_reported_pct >= 1.0 or last_reported_pct < 0:
                            last_reported_pct = pct
                            on_progress(round(pct, 1))
            return

    raise UpdateError("Превышено максимальное число перенаправлений при скачивании файла.")


def _validate_safe_exe_name(raw_name: str | None) -> str:
    cleaned = "" if raw_name is None else str(raw_name).strip()
    if (
        not cleaned
        or "\x00" in cleaned
        or "/" in cleaned
        or "\\" in cleaned
        or ".." in cleaned
        or Path(cleaned).name != cleaned
        or not cleaned.lower().endswith(".exe")
    ):
        raise UpdateError(f"Недопустимое имя файла установщика: {raw_name!r}.")
    return cleaned


def _fetch_checksums_map(
    client: httpx.Client,
    checksums_url: str,
    *,
    headers: dict[str, str],
    label: str,
) -> dict[str, str]:
    status, body_bytes, _resp_headers = _request_with_safe_redirects(
        client,
        checksums_url,
        headers=headers,
        max_bytes=MAX_CHECKSUMS_BYTES,
    )
    if status != 200:
        raise UpdateError(f"Не удалось скачать файл контрольных сумм {label}: HTTP {status}.")
    text = body_bytes.decode("utf-8", errors="replace")
    parsed = parse_sha256sums(text)
    if not parsed:
        raise UpdateError(f"Файл контрольных сумм {label} пуст или имеет некорректный формат.")
    return parsed


def check_app_update(
    repo: str,
    current_version: str,
    client: httpx.Client | None = None,
) -> UpdateCheckResult:
    """Проверяет последний стабильный релиз приложения на GitHub Releases без выброса сетевых ошибок."""
    checked_at = _utc_now_iso()
    try:
        clean_repo = validate_github_repo(repo)
        parse_semver(current_version)
    except ValueError as exc:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=str(exc),
        )

    api_url = f"https://api.github.com/repos/{clean_repo}/releases/latest"
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"yt-to-rutube/{current_version}",
    }

    try:
        with _client_ctx(client, timeout=API_TIMEOUT_SEC) as active_client:
            status, body_bytes, resp_headers = _request_with_safe_redirects(
                active_client,
                api_url,
                headers=headers,
                max_bytes=2 * 1024 * 1024,
            )
    except UpdateError as exc:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=str(exc),
        )
    except (httpx.HTTPError, OSError) as exc:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=f"Не удалось связаться с GitHub для проверки обновлений: {exc}",
        )

    if status == 404:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=None,
        )

    if status == 403 and resp_headers.get("x-ratelimit-remaining") == "0":
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error="Превышен лимит запросов GitHub API. Попробуйте проверить обновления позже.",
        )

    if status != 200:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=f"GitHub вернул ошибку HTTP {status} при проверке обновлений.",
        )

    try:
        payload = json.loads(body_bytes.decode("utf-8", errors="replace"))
    except json.JSONDecodeError as exc:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=f"Получен некорректный JSON от GitHub API: {exc}",
        )

    if not isinstance(payload, dict):
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error="Некорректный формат ответа GitHub API при проверке обновлений.",
        )

    if payload.get("draft") or payload.get("prerelease"):
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=None,
        )

    tag_name = str(payload.get("tag_name") or "").strip()
    try:
        major, minor, patch = parse_semver(tag_name)
    except ValueError as exc:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=False,
            latest=None,
            checked_at=checked_at,
            error=f"Релиз на GitHub имеет неподдерживаемый тег версии: {exc}",
        )
    normalized_version = f"{major}.{minor}.{patch}"

    fallback_html_url = f"https://github.com/{clean_repo}/releases/tag/{tag_name}"
    raw_html_url = str(payload.get("html_url") or "").strip()
    try:
        html_url = validate_download_url(raw_html_url) if raw_html_url else fallback_html_url
    except UpdateError:
        html_url = fallback_html_url

    expected_installer_lower = f"yt-to-rutube-setup-{normalized_version}.exe".lower()
    exact_installer: tuple[str, str] | None = None
    fallback_installer: tuple[str, str] | None = None
    checksums_url: str | None = None

    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        raw_name = str(asset.get("name") or "").strip()
        dl_url = str(asset.get("browser_download_url") or "").strip()
        if not raw_name or not dl_url:
            continue
        base_name = _normalize_asset_basename(raw_name)
        base_lower = base_name.lower()
        if base_lower == expected_installer_lower:
            exact_installer = (base_name, dl_url)
        elif (
            fallback_installer is None
            and base_lower.startswith("yt-to-rutube-setup-")
            and base_lower.endswith(".exe")
        ):
            fallback_installer = (base_name, dl_url)
        elif base_lower == "sha256sums.txt":
            checksums_url = dl_url

    chosen_installer = exact_installer or fallback_installer
    installer_name = chosen_installer[0] if chosen_installer else None
    installer_url = chosen_installer[1] if chosen_installer else None

    raw_published = payload.get("published_at")
    published_at = str(raw_published).strip() if raw_published else None

    release = ReleaseInfo(
        version=normalized_version,
        tag_name=tag_name,
        html_url=html_url,
        notes=str(payload.get("body") or "").strip(),
        installer_name=installer_name,
        installer_url=installer_url,
        checksums_url=checksums_url,
        published_at=published_at,
    )

    return UpdateCheckResult(
        current_version=current_version,
        update_available=is_newer_version(current_version, normalized_version),
        latest=release,
        checked_at=checked_at,
        error=None,
    )


def download_and_verify_installer(
    release: ReleaseInfo,
    dest_dir: Path,
    on_progress: Callable[[float], None] | None = None,
    client: httpx.Client | None = None,
) -> Path:
    """Скачивает SHA256SUMS.txt и установщик с GitHub, проверяет SHA-256 и атомарно сохраняет файл."""
    if not release.checksums_url:
        raise UpdateError(
            "В релизе отсутствует файл контрольных сумм SHA256SUMS.txt. Установка отменена из соображений безопасности."
        )
    if not release.installer_url or not release.installer_name:
        raise UpdateError("В релизе не найден файл установщика Windows (.exe).")

    safe_name = _validate_safe_exe_name(release.installer_name)
    checksums_url = validate_download_url(release.checksums_url)
    installer_url = validate_download_url(release.installer_url)

    headers = {"User-Agent": f"yt-to-rutube/{__version__}"}

    try:
        with _client_ctx(client, timeout=DOWNLOAD_TIMEOUT_SEC) as active_client:
            checksums = _fetch_checksums_map(
                active_client,
                checksums_url,
                headers=headers,
                label="SHA256SUMS.txt",
            )
            expected_hex = _lookup_sha256(checksums, safe_name)
            if not expected_hex:
                raise UpdateError(
                    f"В файле SHA256SUMS.txt отсутствует контрольная сумма для «{safe_name}». "
                    "Скачивание установщика отменено."
                )

            target_dir = Path(dest_dir)
            target_dir.mkdir(parents=True, exist_ok=True)
            part_path = target_dir / f".{safe_name}.part"
            final_path = target_dir / safe_name
            part_path.unlink(missing_ok=True)

            try:
                _stream_download_to_file(
                    active_client,
                    installer_url,
                    part_path,
                    headers=headers,
                    on_progress=on_progress,
                )
                if not verify_file_sha256(part_path, expected_hex):
                    raise UpdateError(
                        f"Контрольная сумма SHA-256 установщика «{safe_name}» не совпала. "
                        "Скачанный файл удалён."
                    )
                os.replace(part_path, final_path)
            except BaseException:
                part_path.unlink(missing_ok=True)
                raise
    except UpdateError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise UpdateError(f"Ошибка при скачивании установщика обновления: {exc}") from exc

    if on_progress is not None:
        on_progress(100.0)
    return final_path


def launch_silent_installer(installer_path: Path) -> None:
    """Запускает проверенный Inno Setup установщик в тихом режиме без окна консоли."""
    path = Path(installer_path)
    if not path.is_file():
        raise UpdateError(f"Файл установщика не найден: {path}")
    if path.suffix.lower() != ".exe":
        raise UpdateError(f"Ожидался исполняемый файл .exe, получено: {path.name}")

    cmd = [
        str(path),
        "/VERYSILENT",
        "/SUPPRESSMSGBOXES",
        "/NORESTART",
        "/CLOSEAPPLICATIONS",
        "/RESTARTAPPLICATIONS",
        "/SP-",
    ]
    popen_kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
        "close_fds": True,
    }
    if sys.platform == "win32":
        popen_kwargs["creationflags"] = int(
            getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        ) | int(getattr(subprocess, "DETACHED_PROCESS", 0))

    try:
        subprocess.Popen(cmd, **popen_kwargs)
    except OSError as exc:
        raise UpdateError(f"Не удалось запустить установщик обновления: {exc}") from exc


def get_yt_dlp_version(config: AppConfig) -> str | None:
    """Возвращает текущую версию активного бинарника yt-dlp или None при ошибке."""
    yt_dlp_bin = resolve_yt_dlp_bin(config)
    try:
        proc = subprocess.run(
            [yt_dlp_bin, "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
            check=False,
            **_subprocess_hidden_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return None

    if proc.returncode != 0:
        return None
    for line in (proc.stdout or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned
    return None


def update_yt_dlp_binary(
    config: AppConfig,
    on_progress: Callable[[float], None] | None = None,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Скачивает свежий yt-dlp.exe с GitHub, проверяет SHA2-256SUMS и атомарно заменяет в bin_dir."""
    old_version = get_yt_dlp_version(config)
    api_url = f"https://api.github.com/repos/{YT_DLP_RELEASE_REPO}/releases/latest"
    api_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"yt-to-rutube/{__version__}",
    }
    dl_headers = {"User-Agent": f"yt-to-rutube/{__version__}"}

    try:
        with _client_ctx(client, timeout=DOWNLOAD_TIMEOUT_SEC) as active_client:
            status, body_bytes, _resp_headers = _request_with_safe_redirects(
                active_client,
                api_url,
                headers=api_headers,
                max_bytes=2 * 1024 * 1024,
            )
            if status != 200:
                raise UpdateError(
                    f"Не удалось получить список релизов yt-dlp на GitHub: HTTP {status}."
                )

            try:
                payload = json.loads(body_bytes.decode("utf-8", errors="replace"))
            except json.JSONDecodeError as exc:
                raise UpdateError(f"Некорректный JSON ответа GitHub для yt-dlp: {exc}") from exc

            if not isinstance(payload, dict):
                raise UpdateError("Некорректный формат ответа GitHub для релиза yt-dlp.")

            release_tag = str(payload.get("tag_name") or "").strip()
            exe_url: str | None = None
            sums_url: str | None = None
            for asset in payload.get("assets") or []:
                if not isinstance(asset, dict):
                    continue
                raw_name = str(asset.get("name") or "").strip()
                dl_url = str(asset.get("browser_download_url") or "").strip()
                if not raw_name or not dl_url:
                    continue
                base_lower = _normalize_asset_basename(raw_name).lower()
                if base_lower == "yt-dlp.exe":
                    exe_url = dl_url
                elif base_lower == "sha2-256sums":
                    sums_url = dl_url

            if not sums_url:
                raise UpdateError(
                    "В релизе yt-dlp отсутствует файл контрольных сумм SHA2-256SUMS. Обновление отменено."
                )
            if not exe_url:
                raise UpdateError("В релизе yt-dlp не найден бинарный файл yt-dlp.exe.")

            validate_download_url(sums_url)
            validate_download_url(exe_url)

            checksums = _fetch_checksums_map(
                active_client,
                sums_url,
                headers=dl_headers,
                label="SHA2-256SUMS",
            )
            expected_hex = _lookup_sha256(checksums, "yt-dlp.exe")
            if not expected_hex:
                raise UpdateError(
                    "В файле SHA2-256SUMS не найдена контрольная сумма для yt-dlp.exe."
                )

            config.bin_dir.mkdir(parents=True, exist_ok=True)
            part_path = config.bin_dir / ".yt-dlp.exe.part"
            target_path = config.bin_dir / "yt-dlp.exe"
            part_path.unlink(missing_ok=True)

            try:
                _stream_download_to_file(
                    active_client,
                    exe_url,
                    part_path,
                    headers=dl_headers,
                    on_progress=on_progress,
                )
                if not verify_file_sha256(part_path, expected_hex):
                    raise UpdateError(
                        "Контрольная сумма SHA-256 файла yt-dlp.exe не совпала. Предыдущая версия сохранена."
                    )
                os.replace(part_path, target_path)
            except BaseException:
                part_path.unlink(missing_ok=True)
                raise
    except UpdateError:
        raise
    except (httpx.HTTPError, OSError) as exc:
        raise UpdateError(f"Ошибка при обновлении yt-dlp.exe: {exc}") from exc

    if on_progress is not None:
        on_progress(100.0)

    new_version = get_yt_dlp_version(config) or release_tag
    return {
        "updated": True,
        "version": new_version,
        "previous_version": old_version,
        "release_tag": release_tag,
        "path": str(target_path),
    }


__all__ = [
    "DEFAULT_GITHUB_RELEASE_REPO",
    "YT_DLP_RELEASE_REPO",
    "ReleaseInfo",
    "UpdateCheckResult",
    "UpdateError",
    "check_app_update",
    "download_and_verify_installer",
    "get_yt_dlp_version",
    "is_newer_version",
    "launch_silent_installer",
    "parse_semver",
    "parse_sha256sums",
    "update_yt_dlp_binary",
    "validate_download_url",
    "validate_github_repo",
    "verify_file_sha256",
]
