"""Единый скрипт сборки Windows-релиза yt-to-rutube (PyInstaller + Inno Setup + SHA-256)."""

from __future__ import annotations

import argparse
import ast
import hashlib
import hmac
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from contextlib import nullcontext
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.parse import urljoin, urlparse

import httpx


PROJECT_ROOT = Path(__file__).resolve().parents[1]
YT_DLP_LATEST_API = "https://api.github.com/repos/yt-dlp/yt-dlp/releases/latest"
FFMPEG_GYAN_LATEST_API = "https://api.github.com/repos/GyanD/codexffmpeg/releases/latest"
FFMPEG_BTBN_LATEST_API = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/latest"

_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)$")
_HEX64_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_SHA256_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+?)\s*$")
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_TRUSTED_ROOT_DOMAINS = ("github.com", "githubusercontent.com")
_CHUNK_SIZE = 256 * 1024
_MAX_REDIRECTS = 5


def _subprocess_hidden_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    if sys.platform == "win32":
        flags = int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if flags:
            kwargs["creationflags"] = flags
    return kwargs


def read_package_version(root_dir: Path) -> str:
    """Читает yt2rutube.__version__ из src/yt2rutube/__init__.py без импорта пакета."""
    init_path = Path(root_dir) / "src" / "yt2rutube" / "__init__.py"
    if not init_path.is_file():
        raise FileNotFoundError(f"Не найден файл версии пакета: {init_path}")

    tree = ast.parse(init_path.read_text(encoding="utf-8"), filename=str(init_path))
    found_version: str | None = None
    for node in tree.body:
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name) and target.id == "__version__":
                    if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                        found_version = node.value.value.strip()
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.target.id == "__version__":
                if isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
                    found_version = node.value.value.strip()

    if not found_version:
        raise ValueError(f"В файле {init_path} не найдено строковое определение __version__.")
    if not _SEMVER_RE.fullmatch(found_version):
        raise ValueError(
            f"Некорректный формат __version__={found_version!r} (ожидается SemVer X.Y.Z)."
        )
    return found_version


def verify_tag_matches_version(tag: str, version: str) -> str:
    """Проверяет, что тег после снятия ведущего v/V строго совпадает с version."""
    clean_version = str(version or "").strip()
    if not _SEMVER_RE.fullmatch(clean_version):
        raise ValueError(
            f"Некорректная версия пакета: {version!r} (ожидается формат X.Y.Z)."
        )

    raw_tag = str(tag or "").strip()
    if not raw_tag:
        raise ValueError("Передан пустой тег релиза.")
    normalized_tag = raw_tag[1:] if raw_tag[0] in {"v", "V"} else raw_tag
    if normalized_tag != clean_version:
        raise ValueError(
            f"Тег релиза {tag!r} не совпадает с версией пакета {clean_version!r}."
        )
    return clean_version


def extract_changelog_section(changelog_path: Path, version: str) -> str:
    """Извлекает заметки раздела ## [version] или, если его нет, ## [Невыпущено] из CHANGELOG.md."""
    path = Path(changelog_path)
    if not path.is_file():
        raise FileNotFoundError(f"Не найден файл журнала изменений: {path}")

    lines = path.read_text(encoding="utf-8").splitlines()
    sections: list[tuple[str, list[str]]] = []
    current_key: str | None = None
    current_body: list[str] = []

    heading_re = re.compile(r"^##\s+\[([^\]]+)\]")
    for line in lines:
        match = heading_re.match(line.strip())
        if match:
            if current_key is not None:
                sections.append((current_key, current_body))
            current_key = match.group(1).strip()
            current_body = []
        elif current_key is not None:
            current_body.append(line)

    if current_key is not None:
        sections.append((current_key, current_body))

    clean_version = str(version or "").strip()
    if clean_version.startswith(("v", "V")):
        clean_version = clean_version[1:]

    def _clean_body(body_lines: list[str]) -> str:
        return "\n".join(body_lines).strip()

    for key, body in sections:
        if key == clean_version:
            text = _clean_body(body)
            if text:
                return text

    for key, body in sections:
        if key.lower() in {"невыпущено", "unreleased"}:
            text = _clean_body(body)
            if text:
                return text

    return f"Выпуск yt-to-rutube v{clean_version}."


def generate_version_info_file(version: str, out_path: Path) -> Path:
    """Генерирует PyInstaller VSVersionInfo файл для ресурсов Windows .exe."""
    clean_version = str(version or "").strip()
    match = _SEMVER_RE.fullmatch(clean_version)
    if not match:
        raise ValueError(
            f"Некорректный формат версии для VSVersionInfo: {version!r} (ожидается X.Y.Z)."
        )

    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    ver_tuple = f"({major}, {minor}, {patch}, 0)"
    file_ver_str = f"{major}.{minor}.{patch}.0"

    content = (
        "# UTF-8\n"
        "# Автоматически сгенерировано packaging/build_release.py для PyInstaller.\n"
        "VSVersionInfo(\n"
        "  ffi=FixedFileInfo(\n"
        f"    filevers={ver_tuple},\n"
        f"    prodvers={ver_tuple},\n"
        "    mask=0x3F,\n"
        "    flags=0x0,\n"
        "    OS=0x40004,\n"
        "    fileType=0x1,\n"
        "    subtype=0x0,\n"
        "    date=(0, 0),\n"
        "  ),\n"
        "  kids=[\n"
        "    StringFileInfo([\n"
        "      StringTable(\n"
        "        '041904B0',\n"
        "        [\n"
        "          StringStruct('CompanyName', 'yt-to-rutube'),\n"
        "          StringStruct('FileDescription', 'yt-to-rutube - перенос видео с YouTube на RUTUBE'),\n"
        f"          StringStruct('FileVersion', '{file_ver_str}'),\n"
        "          StringStruct('InternalName', 'yt-to-rutube'),\n"
        "          StringStruct('OriginalFilename', 'yt-to-rutube.exe'),\n"
        "          StringStruct('ProductName', 'yt-to-rutube'),\n"
        f"          StringStruct('ProductVersion', '{clean_version}'),\n"
        "        ],\n"
        "      )\n"
        "    ]),\n"
        "    VarFileInfo([VarStruct('Translation', [1049, 1200])]),\n"
        "  ],\n"
        ")\n"
    )

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


def compute_file_sha256(file_path: Path) -> str:
    """Потоково вычисляет SHA-256 файла в нижнем регистре."""
    path = Path(file_path)
    if not path.is_file():
        raise FileNotFoundError(f"Файл для расчёта SHA-256 не найден: {path}")
    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def verify_file_sha256(file_path: Path, expected_hex: str) -> bool:
    """Проверяет совпадение SHA-256 файла с ожидаемой 64-символьной hex-строкой."""
    clean_expected = str(expected_hex or "").strip().lower()
    if not _HEX64_RE.fullmatch(clean_expected):
        return False
    path = Path(file_path)
    if not path.is_file():
        return False
    try:
        actual = compute_file_sha256(path)
    except OSError:
        return False
    return hmac.compare_digest(actual, clean_expected)


def generate_sha256sums(artifact_paths: list[Path], out_path: Path) -> Path:
    """Создаёт файл SHA256SUMS.txt в формате '<64hex>  <filename>\\n', совместимом с updater.py."""
    if not artifact_paths:
        raise ValueError("Список артефактов для SHA256SUMS.txt не может быть пустым.")

    lines: list[str] = []
    for raw_path in artifact_paths:
        artifact = Path(raw_path)
        digest = compute_file_sha256(artifact)
        lines.append(f"{digest}  {artifact.name}")

    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return target


def find_iscc_executable() -> Path | None:
    """Ищет компилятор Inno Setup (ISCC.exe) в PATH и стандартных путях установки Windows."""
    for cmd_name in ("ISCC.exe", "ISCC"):
        found = shutil.which(cmd_name)
        if found:
            candidate = Path(found)
            if candidate.is_file():
                return candidate

    candidates: list[Path] = [
        Path(r"C:\Program Files (x86)\Inno Setup 6\ISCC.exe"),
        Path(r"C:\Program Files\Inno Setup 6\ISCC.exe"),
    ]
    local_app = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local_app:
        candidates.append(Path(local_app) / "Programs" / "Inno Setup 6" / "ISCC.exe")

    for candidate in candidates:
        if candidate.is_file():
            return candidate
    return None


def _is_trusted_github_url(url: str) -> str:
    if not isinstance(url, str):
        raise RuntimeError("Пустой URL загрузки.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise RuntimeError("Ссылка загрузки содержит недопустимые управляющие символы.")
    clean = url.strip(" ")
    if not clean:
        raise RuntimeError("Пустой URL загрузки.")
    if any(ch.isspace() for ch in clean):
        raise RuntimeError("Ссылка загрузки содержит недопустимые пробелы.")

    try:
        parsed = urlparse(clean)
    except ValueError as exc:
        raise RuntimeError(f"Некорректная ссылка загрузки: {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise RuntimeError(f"Небезопасная ссылка загрузки (требуется HTTPS GitHub): {url!r}")
    if not parsed.netloc or "@" in parsed.netloc or parsed.username or parsed.password:
        raise RuntimeError(f"Некорректный адрес хоста в ссылке загрузки: {url!r}")

    try:
        _ = parsed.port
    except ValueError as exc:
        raise RuntimeError(f"Некорректный порт в ссылке загрузки: {exc}") from exc

    host = (parsed.hostname or "").lower()
    if (
        not host
        or host.endswith(".")
        or ".." in host
        or not any(host == dom or host.endswith(f".{dom}") for dom in _TRUSTED_ROOT_DOMAINS)
    ):
        raise RuntimeError(f"Домен {host!r} не относится к доверенным доменам GitHub.")
    return clean


def _github_auth_token() -> str | None:
    for env_key in ("GITHUB_TOKEN", "GH_TOKEN"):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            return val
    return None


def _headers_for_url(url: str, base_headers: dict[str, str]) -> dict[str, str]:
    headers = dict(base_headers)
    token = _github_auth_token()
    host = (urlparse(url).hostname or "").lower()
    if token and host == "api.github.com":
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _http_get_bytes(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
) -> bytes:
    current = _is_trusted_github_url(url)
    for _ in range(_MAX_REDIRECTS + 1):
        with client.stream(
            "GET",
            current,
            headers=_headers_for_url(current, headers),
            follow_redirects=False,
        ) as resp:
            if resp.status_code in _REDIRECT_CODES:
                location = resp.headers.get("Location")
                if not location:
                    raise RuntimeError(f"Редирект без заголовка Location при запросе {current}")
                current = _is_trusted_github_url(urljoin(current, location.strip()))
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Ошибка HTTP {resp.status_code} при обращении к {current}")
            return resp.read()
    raise RuntimeError(f"Превышено число перенаправлений при обращении к {url}")


def _http_download_file(
    client: httpx.Client,
    url: str,
    dest_path: Path,
    *,
    headers: dict[str, str],
) -> None:
    current = _is_trusted_github_url(url)
    for _ in range(_MAX_REDIRECTS + 1):
        with client.stream(
            "GET",
            current,
            headers=_headers_for_url(current, headers),
            follow_redirects=False,
        ) as resp:
            if resp.status_code in _REDIRECT_CODES:
                location = resp.headers.get("Location")
                if not location:
                    raise RuntimeError(f"Редирект без заголовка Location при скачивании {current}")
                current = _is_trusted_github_url(urljoin(current, location.strip()))
                continue
            if resp.status_code != 200:
                raise RuntimeError(f"Ошибка HTTP {resp.status_code} при скачивании {current}")
            with dest_path.open("wb") as handle:
                for chunk in resp.iter_bytes(chunk_size=_CHUNK_SIZE):
                    if chunk:
                        handle.write(chunk)
            return
    raise RuntimeError(f"Превышено число перенаправлений при скачивании {url}")


def _parse_checksums(text: str) -> dict[str, str]:
    result: dict[str, str] = {}
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        match = _SHA256_LINE_RE.match(line)
        if not match:
            continue
        digest = match.group(1).lower()
        name = Path(match.group(2).strip().replace("\\", "/")).name
        if name and name not in {".", ".."}:
            result[name] = digest
    return result


def _lookup_sha256(checksums: dict[str, str], filename: str) -> str | None:
    """Ищет SHA-256 по точному имени файла с регистронезависимым fallback."""
    if filename in checksums:
        return checksums[filename]
    target_lower = filename.lower()
    for name, digest in checksums.items():
        if name.lower() == target_lower:
            return digest
    return None


def _extract_asset_digest_sha256(asset: dict[str, Any]) -> str | None:
    raw_digest = str(asset.get("digest") or "").strip()
    if raw_digest.lower().startswith("sha256:"):
        hex_part = raw_digest.split(":", 1)[1].strip().lower()
        if _HEX64_RE.fullmatch(hex_part):
            return hex_part
    return None


def _download_verified_to_cache(
    client: httpx.Client,
    url: str,
    cache_path: Path,
    expected_sha256: str,
    *,
    headers: dict[str, str],
    label: str,
) -> Path:
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    if cache_path.is_file() and verify_file_sha256(cache_path, expected_sha256):
        print(f"[кэш] {label}: контрольная сумма SHA-256 совпала ({cache_path.name})")
        return cache_path

    part_path = cache_path.parent / f".{cache_path.name}.part"
    part_path.unlink(missing_ok=True)
    print(f"[загрузка] {label}: скачивание {cache_path.name}...")
    try:
        _http_download_file(client, url, part_path, headers=headers)
        if not verify_file_sha256(part_path, expected_sha256):
            raise RuntimeError(
                f"Контрольная сумма SHA-256 файла {label} ({cache_path.name}) не совпала! "
                "Файл удалён."
            )
        os.replace(part_path, cache_path)
    except BaseException:
        part_path.unlink(missing_ok=True)
        raise

    print(f"[проверено] {label}: SHA-256 подтверждён ({expected_sha256[:12]}...)")
    return cache_path


def extract_ffmpeg_binaries(zip_path: Path, dest_bin_dir: Path) -> tuple[Path, Path]:
    """Безопасно извлекает ffmpeg.exe и ffprobe.exe из zip-архива с защитой от Zip Slip."""
    archive = Path(zip_path)
    if not archive.is_file():
        raise FileNotFoundError(f"Архив FFmpeg не найден: {archive}")

    target_dir = Path(dest_bin_dir).resolve()
    target_dir.mkdir(parents=True, exist_ok=True)
    wanted = {"ffmpeg.exe": None, "ffprobe.exe": None}
    extracted: dict[str, Path] = {}

    with zipfile.ZipFile(archive, "r") as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            # Отбрасываем символические ссылки внутри zip-архива
            unix_mode = (info.external_attr >> 16) & 0o170000
            if unix_mode == 0o120000:
                continue

            raw_name = info.filename.replace("\\", "/")
            if not raw_name or "\x00" in raw_name or raw_name.startswith("/"):
                continue
            pure = PurePosixPath(raw_name)
            if any(part in {"..", ""} or ":" in part for part in pure.parts):
                continue

            base_lower = pure.name.lower()
            if base_lower not in wanted or base_lower in extracted:
                continue

            out_file = (target_dir / base_lower).resolve()
            if out_file.parent != target_dir:
                raise RuntimeError(f"Обнаружена попытка выхода за пределы каталога (Zip Slip): {info.filename}")

            part_file = target_dir / f".{base_lower}.part"
            part_file.unlink(missing_ok=True)
            try:
                with zf.open(info, "r") as src, part_file.open("wb") as dst:
                    shutil.copyfileobj(src, dst, length=_CHUNK_SIZE)
                os.replace(part_file, out_file)
            except BaseException:
                part_file.unlink(missing_ok=True)
                raise
            extracted[base_lower] = out_file

    missing = [name for name in wanted if name not in extracted]
    if missing:
        raise RuntimeError(
            f"В архиве {archive.name} не найдены обязательные файлы FFmpeg: {', '.join(missing)}"
        )

    return extracted["ffmpeg.exe"], extracted["ffprobe.exe"]


def ensure_yt_dlp_binary(
    cache_dir: Path,
    dest_bin_dir: Path,
    version: str,
    client: httpx.Client | None = None,
) -> Path:
    """Скачивает официальный yt-dlp.exe с проверкой SHA2-256SUMS и копирует в dest_bin_dir."""
    api_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"yt-to-rutube-builder/{version}",
    }
    dl_headers = {"User-Agent": f"yt-to-rutube-builder/{version}"}

    ctx = nullcontext(client) if client is not None else httpx.Client(timeout=120.0, follow_redirects=False)
    with ctx as active_client:
        payload = json.loads(
            _http_get_bytes(active_client, YT_DLP_LATEST_API, headers=api_headers).decode("utf-8")
        )
        exe_url: str | None = None
        sums_url: str | None = None
        for asset in payload.get("assets") or []:
            if not isinstance(asset, dict):
                continue
            name = str(asset.get("name") or "").strip().lower()
            dl_url = str(asset.get("browser_download_url") or "").strip()
            if name == "yt-dlp.exe" and dl_url:
                exe_url = dl_url
            elif name == "sha2-256sums" and dl_url:
                sums_url = dl_url

        if not exe_url or not sums_url:
            raise RuntimeError("В последнем релизе yt-dlp не найдены yt-dlp.exe или SHA2-256SUMS.")

        sums_text = _http_get_bytes(active_client, sums_url, headers=dl_headers).decode(
            "utf-8", errors="replace"
        )
        checksums = _parse_checksums(sums_text)
        expected_sha = _lookup_sha256(checksums, "yt-dlp.exe")
        if not expected_sha:
            raise RuntimeError("В файле SHA2-256SUMS отсутствует контрольная сумма yt-dlp.exe.")

        cached_exe = _download_verified_to_cache(
            active_client,
            exe_url,
            Path(cache_dir) / "yt-dlp.exe",
            expected_sha,
            headers=dl_headers,
            label="yt-dlp.exe",
        )

    dest_dir = Path(dest_bin_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target = dest_dir / "yt-dlp.exe"
    shutil.copy2(cached_exe, target)
    return target


def _resolve_ffmpeg_from_gyan(
    client: httpx.Client,
    api_headers: dict[str, str],
) -> tuple[str, str, str]:
    payload = json.loads(
        _http_get_bytes(client, FFMPEG_GYAN_LATEST_API, headers=api_headers).decode("utf-8")
    )
    for asset in payload.get("assets") or []:
        if not isinstance(asset, dict):
            continue
        name = str(asset.get("name") or "").strip()
        dl_url = str(asset.get("browser_download_url") or "").strip()
        if name.lower().endswith("-essentials_build.zip") and dl_url:
            sha = _extract_asset_digest_sha256(asset)
            if sha:
                return name, dl_url, sha
    raise RuntimeError(
        "В релизе GyanD/codexffmpeg не найден архив essentials_build.zip с контрольной суммой SHA-256."
    )


def _resolve_ffmpeg_from_btbn(
    client: httpx.Client,
    api_headers: dict[str, str],
    dl_headers: dict[str, str],
) -> tuple[str, str, str]:
    payload = json.loads(
        _http_get_bytes(client, FFMPEG_BTBN_LATEST_API, headers=api_headers).decode("utf-8")
    )
    assets = [a for a in (payload.get("assets") or []) if isinstance(a, dict)]
    sums_url: str | None = None
    for asset in assets:
        if str(asset.get("name") or "").strip().lower() == "checksums.sha256":
            sums_url = str(asset.get("browser_download_url") or "").strip() or None
            break

    checksums: dict[str, str] = {}
    if sums_url:
        sums_text = _http_get_bytes(client, sums_url, headers=dl_headers).decode(
            "utf-8", errors="replace"
        )
        checksums = _parse_checksums(sums_text)

    # Предпочитаем стабильную статическую сборку win64-gpl без shared DLL
    preferred: list[tuple[int, str, str, str]] = []
    for asset in assets:
        name = str(asset.get("name") or "").strip()
        low = name.lower()
        dl_url = str(asset.get("browser_download_url") or "").strip()
        if not dl_url or not low.endswith(".zip"):
            continue
        if "win64" not in low or "gpl" not in low or "shared" in low or "lgpl" in low:
            continue
        sha = _lookup_sha256(checksums, name) or _extract_asset_digest_sha256(asset)
        if not sha:
            continue
        priority = 0 if name.startswith("ffmpeg-n") else 1
        preferred.append((priority, name, dl_url, sha))

    if not preferred:
        raise RuntimeError(
            "В релизе BtbN/FFmpeg-Builds не найден статический win64-gpl zip с SHA-256."
        )
    preferred.sort(key=lambda item: (item[0], item[1]))
    _, best_name, best_url, best_sha = preferred[0]
    return best_name, best_url, best_sha


def ensure_ffmpeg_binaries(
    cache_dir: Path,
    dest_bin_dir: Path,
    version: str,
    client: httpx.Client | None = None,
) -> tuple[Path, Path]:
    """Скачивает официальный FFmpeg с проверкой SHA-256 и извлекает ffmpeg.exe и ffprobe.exe."""
    api_headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": f"yt-to-rutube-builder/{version}",
    }
    dl_headers = {"User-Agent": f"yt-to-rutube-builder/{version}"}

    ctx = nullcontext(client) if client is not None else httpx.Client(timeout=300.0, follow_redirects=False)
    with ctx as active_client:
        try:
            zip_name, zip_url, expected_sha = _resolve_ffmpeg_from_gyan(active_client, api_headers)
            source_label = "FFmpeg (GyanD/codexffmpeg)"
        except Exception as primary_exc:
            print(f"[предупреждение] Основной источник FFmpeg недоступен ({primary_exc}), пробую резервный BtbN...")
            zip_name, zip_url, expected_sha = _resolve_ffmpeg_from_btbn(
                active_client, api_headers, dl_headers
            )
            source_label = "FFmpeg (BtbN/FFmpeg-Builds)"

        cached_zip = _download_verified_to_cache(
            active_client,
            zip_url,
            Path(cache_dir) / zip_name,
            expected_sha,
            headers=dl_headers,
            label=source_label,
        )

    return extract_ffmpeg_binaries(cached_zip, dest_bin_dir)


def run_pyinstaller_build(root_dir: Path, version: str) -> Path:
    """Генерирует version_info.txt и запускает сборку PyInstaller в режиме onedir."""
    root = Path(root_dir).resolve()
    spec_path = root / "packaging" / "yt2rutube.spec"
    if not spec_path.is_file():
        raise FileNotFoundError(f"Не найдена спецификация PyInstaller: {spec_path}")

    version_info_path = root / "build" / "version_info.txt"
    generate_version_info_file(version, version_info_path)

    dist_dir = root / "dist"
    work_dir = root / "build" / "pyinstaller"
    app_dir = dist_dir / "yt-to-rutube"
    if app_dir.exists():
        shutil.rmtree(app_dir)

    cmd = [
        sys.executable,
        "-m",
        "PyInstaller",
        "--noconfirm",
        "--clean",
        "--distpath",
        str(dist_dir),
        "--workpath",
        str(work_dir),
        str(spec_path),
    ]
    print(f"[сборка] Запуск PyInstaller: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(root), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Сборка PyInstaller завершилась с кодом {proc.returncode}.")

    exe_path = app_dir / "yt-to-rutube.exe"
    if not exe_path.is_file():
        raise RuntimeError(f"После сборки PyInstaller не найден исполняемый файл: {exe_path}")
    return app_dir


def run_exe_smoke_test(exe_dir: Path, expected_version: str | None = None) -> dict[str, str]:
    """Выполняет быструю проверку собранного yt-to-rutube.exe и вшитых bin/yt-dlp.exe, bin/ffmpeg.exe."""
    base = Path(exe_dir).resolve()
    exe_path = base / "yt-to-rutube.exe"
    yt_dlp_path = base / "bin" / "yt-dlp.exe"
    ffmpeg_path = base / "bin" / "ffmpeg.exe"
    ffprobe_path = base / "bin" / "ffprobe.exe"

    for required in (exe_path, yt_dlp_path, ffmpeg_path, ffprobe_path):
        if not required.is_file():
            raise RuntimeError(f"Отсутствует обязательный бинарный файл сборки: {required}")

    results: dict[str, str] = {}

    def _run_check(cmd: list[str], label: str) -> str:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            **_subprocess_hidden_kwargs(),
        )
        output = (proc.stdout or proc.stderr or "").strip()
        if proc.returncode != 0:
            raise RuntimeError(
                f"Smoke-тест {label} завершился с кодом {proc.returncode}: {output}"
            )
        if not output:
            raise RuntimeError(f"Smoke-тест {label} вернул пустой вывод.")
        return output.splitlines()[0].strip()

    app_ver_line = _run_check([str(exe_path), "--version"], "yt-to-rutube.exe --version")
    if expected_version and expected_version not in app_ver_line:
        raise RuntimeError(
            f"Вывод yt-to-rutube.exe --version ({app_ver_line!r}) не содержит версию {expected_version!r}."
        )
    results["app_version_output"] = app_ver_line

    results["yt_dlp_version"] = _run_check([str(yt_dlp_path), "--version"], "bin/yt-dlp.exe --version")

    ffmpeg_line = _run_check([str(ffmpeg_path), "-version"], "bin/ffmpeg.exe -version")
    if "ffmpeg version" not in ffmpeg_line.lower():
        raise RuntimeError(f"Неожиданный вывод bin/ffmpeg.exe -version: {ffmpeg_line!r}")
    results["ffmpeg_version"] = ffmpeg_line

    results["ffprobe_version"] = _run_check([str(ffprobe_path), "-version"], "bin/ffprobe.exe -version")
    return results


def build_portable_zip(exe_dir: Path, out_zip: Path) -> Path:
    """Упаковывает папку onedir в портативный архив yt-to-rutube-<version>-win64-portable.zip."""
    source = Path(exe_dir).resolve()
    if not source.is_dir():
        raise FileNotFoundError(f"Папка сборки для portable-архива не найдена: {source}")

    target = Path(out_zip).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    part_zip = target.parent / f".{target.name}.part"
    part_zip.unlink(missing_ok=True)

    root_folder_name = source.name
    files = sorted(p for p in source.rglob("*") if p.is_file())
    try:
        with zipfile.ZipFile(part_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            for file_path in files:
                rel = file_path.relative_to(source).as_posix()
                zf.write(file_path, arcname=f"{root_folder_name}/{rel}")
        os.replace(part_zip, target)
    except BaseException:
        part_zip.unlink(missing_ok=True)
        raise

    return target


def run_inno_setup(
    root_dir: Path,
    version: str,
    source_dir: Path,
    output_dir: Path,
) -> Path:
    """Собирает Windows-установщик через ISCC.exe (Inno Setup 6)."""
    iscc = find_iscc_executable()
    if iscc is None:
        raise RuntimeError(
            "Компилятор Inno Setup (ISCC.exe) не найден в PATH и стандартных папках установки. "
            "Для локальной сборки без установщика используйте флаг --skip-inno."
        )

    root = Path(root_dir).resolve()
    iss_path = root / "packaging" / "installer.iss"
    if not iss_path.is_file():
        raise FileNotFoundError(f"Не найден скрипт Inno Setup: {iss_path}")

    out_dir = Path(output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    cmd = [
        str(iscc),
        f"/DMyAppVersion={version}",
        f"/DSourceDir={Path(source_dir).resolve()}",
        f"/DOutputDir={out_dir}",
        str(iss_path),
    ]
    print(f"[установщик] Запуск Inno Setup: {' '.join(cmd)}")
    proc = subprocess.run(cmd, cwd=str(root), check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"Компиляция Inno Setup завершилась с кодом {proc.returncode}.")

    expected_setup = out_dir / f"yt-to-rutube-Setup-{version}.exe"
    if not expected_setup.is_file():
        raise RuntimeError(f"Ожидаемый файл установщика не создан: {expected_setup}")
    return expected_setup


def build_release(
    *,
    root_dir: Path = PROJECT_ROOT,
    output_dir: Path | None = None,
    extract_notes_path: Path | None = None,
    skip_inno: bool = False,
    skip_smoke: bool = False,
) -> dict[str, Any]:
    """Выполняет полный цикл сборки релиза и возвращает пути всех созданных артефактов."""
    root = Path(root_dir).resolve()
    version = read_package_version(root)
    release_dir = (
        Path(output_dir).resolve() if output_dir is not None else (root / "dist" / "release").resolve()
    )
    release_dir.mkdir(parents=True, exist_ok=True)

    notes_file: Path | None = None
    if extract_notes_path is not None:
        notes_text = extract_changelog_section(root / "CHANGELOG.md", version)
        notes_file = Path(extract_notes_path).resolve()
        notes_file.parent.mkdir(parents=True, exist_ok=True)
        notes_file.write_text(notes_text + "\n", encoding="utf-8")
        print(f"[заметки] Заметки релиза v{version} сохранены в {notes_file}")

    app_dir = run_pyinstaller_build(root, version)

    cache_dir = root / "build" / "vendor_cache"
    bin_dir = app_dir / "bin"
    ensure_yt_dlp_binary(cache_dir, bin_dir, version)
    ensure_ffmpeg_binaries(cache_dir, bin_dir, version)

    smoke_info: dict[str, str] = {}
    if not skip_smoke:
        smoke_info = run_exe_smoke_test(app_dir, expected_version=version)
        print(
            f"[smoke] Успешно: {smoke_info['app_version_output']} | "
            f"yt-dlp {smoke_info['yt_dlp_version']} | {smoke_info['ffmpeg_version']}"
        )

    artifacts: list[Path] = []
    setup_path: Path | None = None
    if not skip_inno:
        setup_path = run_inno_setup(root, version, app_dir, release_dir)
        artifacts.append(setup_path)

    portable_zip_path = release_dir / f"yt-to-rutube-{version}-win64-portable.zip"
    print(f"[архив] Упаковка portable-версии в {portable_zip_path.name}...")
    build_portable_zip(app_dir, portable_zip_path)
    artifacts.append(portable_zip_path)

    sha256sums_path = generate_sha256sums(artifacts, release_dir / "SHA256SUMS.txt")
    print(f"[готово] Артефакты релиза v{version} сохранены в {release_dir}")

    return {
        "version": version,
        "app_dir": app_dir,
        "release_dir": release_dir,
        "setup_exe": setup_path,
        "portable_zip": portable_zip_path,
        "sha256sums": sha256sums_path,
        "release_notes": notes_file,
        "smoke": smoke_info,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="build_release.py",
        description="Сборка Windows-релиза yt-to-rutube (PyInstaller + Inno Setup + SHA-256)",
    )
    parser.add_argument(
        "--root",
        type=Path,
        default=PROJECT_ROOT,
        help="Корневой каталог репозитория",
    )
    parser.add_argument(
        "--verify-tag",
        type=str,
        default=None,
        help="Проверить совпадение тега (например v1.0.0) с yt2rutube.__version__ и выйти",
    )
    parser.add_argument(
        "--extract-notes",
        type=Path,
        default=None,
        help="Сохранить заметки релиза из CHANGELOG.md в указанный файл",
    )
    parser.add_argument(
        "--notes-only",
        action="store_true",
        help="Только извлечь заметки релиза (--extract-notes) без запуска сборки",
    )
    parser.add_argument(
        "--skip-inno",
        action="store_true",
        help="Пропустить сборку установщика Inno Setup (только PyInstaller + portable zip)",
    )
    parser.add_argument(
        "--skip-smoke",
        action="store_true",
        help="Пропустить встроенный smoke-тест собранного .exe",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Каталог для выходных артефактов релиза (по умолч. dist/release)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    args = _build_parser().parse_args(argv)
    root = Path(args.root).resolve()

    try:
        version = read_package_version(root)
        if args.verify_tag is not None:
            matched = verify_tag_matches_version(args.verify_tag, version)
            print(f"Тег {args.verify_tag} совпадает с версией пакета {matched}.")
            return 0

        if args.notes_only:
            if args.extract_notes is None:
                raise ValueError("Флаг --notes-only требует указания --extract-notes <путь>.")
            notes_text = extract_changelog_section(root / "CHANGELOG.md", version)
            out_notes = Path(args.extract_notes).resolve()
            out_notes.parent.mkdir(parents=True, exist_ok=True)
            out_notes.write_text(notes_text + "\n", encoding="utf-8")
            print(f"Заметки релиза v{version} сохранены в {out_notes}")
            return 0

        build_release(
            root_dir=root,
            output_dir=args.output_dir,
            extract_notes_path=args.extract_notes,
            skip_inno=args.skip_inno,
            skip_smoke=args.skip_smoke,
        )
        return 0
    except Exception as exc:
        print(f"ОШИБКА сборки релиза: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
