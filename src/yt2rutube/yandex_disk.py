"""Встроенная облачная синхронизация базы канала через Яндекс Диск (OAuth 2.0 PKCE + умное слияние)."""

from __future__ import annotations

import base64
import copy
import ctypes
import hashlib
import json
import logging
import os
import re
import secrets
import sys
import tempfile
import threading
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlencode, urljoin, urlparse

import httpx

if TYPE_CHECKING:
    from yt2rutube.config import AppConfig


logger = logging.getLogger(__name__)

# Публичный идентификатор OAuth-приложения Яндекс (PKCE без client_secret)
DEFAULT_YANDEX_CLIENT_ID = "9df7beb6c2054adca98a456c52075ad1"
YANDEX_AUTH_URL = "https://oauth.yandex.ru/authorize"
YANDEX_TOKEN_URL = "https://oauth.yandex.ru/token"
YANDEX_DISK_API_BASE = "https://cloud-api.yandex.net/v1/disk"
YANDEX_APP_PREFIX = "app:/"
SYNC_FILENAMES = ("history.json", "queue.json", "playlists.json")
TOMBSTONES_FILENAME = "sync_tombstones.json"

MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024  # 20 МБ
MAX_REDIRECTS = 5
DOWNLOAD_CHUNK_SIZE = 128 * 1024  # 128 КБ
PKCE_TTL_SEC = 900  # 15 минут
TOKEN_REFRESH_MARGIN_SEC = 300  # 5 минут
API_TIMEOUT_SEC = 15.0
TRANSFER_TIMEOUT_SEC = 60.0
DEFAULT_TOMBSTONE_MAX_AGE_DAYS = 60

_CLIENT_ID_RE = re.compile(r"^[0-9a-fA-F]{16,64}$")
_DNS_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_REDIRECT_CODES = frozenset({301, 302, 303, 307, 308})
_TRUSTED_YANDEX_DOMAINS = ("yandex.ru", "yandex.net", "yandex.com")
_DISK_API_HOST = "cloud-api.yandex.net"
_UPLOADED_VIDEO_STATUSES = frozenset({"published", "processing", "moderation"})
_HISTORY_STATUS_RANK: dict[str, int] = {
    "deleted": 6,
    "rejected": 5,
    "published": 4,
    "moderation": 3,
    "processing": 2,
    "draft": 1,
    "failed": 0,
}


class YandexDiskError(RuntimeError):
    """Ошибка взаимодействия с API или хранилищем Яндекс Диска."""


class YandexDiskAuthError(YandexDiskError):
    """Ошибка авторизации Яндекс OAuth (неверный код, истёкший или отозванный токен)."""


@dataclass
class PkceSession:
    """Временная сессия OAuth 2.0 PKCE для подключения Яндекс Диска."""

    client_id: str
    code_verifier: str
    code_challenge: str
    state: str
    auth_url: str
    created_at: str
    expires_at: str


@dataclass
class YandexAuthTokens:
    """Токены и метаданные аккаунта Яндекс Диска."""

    access_token: str
    refresh_token: str | None = None
    expires_at: str | None = None
    login: str | None = None
    display_name: str | None = None


@dataclass
class YandexSyncResult:
    """Итог одного цикла синхронизации базы с Яндекс Диском."""

    status: str  # "synced" | "noop" | "auth_required" | "error" | "disabled"
    pulled: list[str] = field(default_factory=list)
    pushed: list[str] = field(default_factory=list)
    login: str | None = None
    synced_at: str | None = None
    message: str = ""


# ---------------------------------------------------------------------------
# Вспомогательные функции времени, хеширования и атомарной записи
# ---------------------------------------------------------------------------


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now_iso() -> str:
    return _format_iso_utc(_utc_now())


def _parse_iso_utc(raw: Any) -> datetime | None:
    if not isinstance(raw, str):
        return None
    cleaned = raw.strip()
    if not cleaned:
        return None
    if cleaned.endswith(("Z", "z")):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        parsed = datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _compare_iso(ts_a: Any, ts_b: Any) -> int:
    """Сравнивает две ISO-метки времени: возвращает -1, 0 или 1."""
    str_a = ts_a.strip() if isinstance(ts_a, str) else ""
    str_b = ts_b.strip() if isinstance(ts_b, str) else ""
    if str_a == str_b:
        return 0
    if not str_a:
        return -1
    if not str_b:
        return 1
    dt_a = _parse_iso_utc(str_a)
    dt_b = _parse_iso_utc(str_b)
    if dt_a is not None and dt_b is not None:
        if dt_a < dt_b:
            return -1
        if dt_a > dt_b:
            return 1
        return 0
    return -1 if str_a < str_b else 1


def _max_iso(*values: Any) -> str:
    best = ""
    for val in values:
        if not isinstance(val, str):
            continue
        cleaned = val.strip()
        if cleaned and _compare_iso(cleaned, best) > 0:
            best = cleaned
    return best


def _md5_bytes(data: bytes) -> str:
    return hashlib.md5(data).hexdigest().lower()


def _md5_file(path: Path) -> str:
    hasher = hashlib.md5()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(DOWNLOAD_CHUNK_SIZE)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest().lower()


def _serialize_json_bytes(payload: Any) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
        raise


def _atomic_write_json(path: Path, payload: Any) -> None:
    _atomic_write_bytes(path, _serialize_json_bytes(payload))


# ---------------------------------------------------------------------------
# Валидация client_id и доверенных URL Яндекса
# ---------------------------------------------------------------------------


def validate_yandex_client_id(raw: str) -> str:
    """Проверяет строгий формат идентификатора OAuth-приложения Яндекса (16-64 hex)."""
    if not isinstance(raw, str):
        raise ValueError("Некорректный идентификатор приложения Яндекс OAuth.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        raise ValueError("Идентификатор приложения Яндекс OAuth содержит управляющие символы.")
    cleaned = raw.strip()
    if not cleaned or not _CLIENT_ID_RE.fullmatch(cleaned):
        raise ValueError(
            "Некорректный идентификатор приложения Яндекс OAuth (ожидается от 16 до 64 hex-символов)."
        )
    return cleaned


def _is_trusted_yandex_host(hostname: str) -> bool:
    host = (hostname or "").lower()
    if (
        not host
        or host.startswith(".")
        or host.endswith(".")
        or ".." in host
        or "\\" in host
    ):
        return False
    labels = host.split(".")
    if not all(label and _DNS_LABEL_RE.fullmatch(label) for label in labels):
        return False
    for domain in _TRUSTED_YANDEX_DOMAINS:
        if host == domain or host.endswith(f".{domain}"):
            return True
    return False


def validate_yandex_url(url: str) -> str:
    """Проверяет, что ссылка использует HTTPS и указывает строго на доверенный домен Яндекса."""
    if not isinstance(url, str):
        raise YandexDiskError("Пустая ссылка Яндекс Диска.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise YandexDiskError("Ссылка Яндекс Диска содержит недопустимые управляющие символы.")
    clean = url.strip(" ")
    if not clean:
        raise YandexDiskError("Пустая ссылка Яндекс Диска.")
    if any(ch.isspace() for ch in clean) or "\\" in clean:
        raise YandexDiskError("Ссылка Яндекс Диска содержит недопустимые символы.")

    try:
        parsed = urlparse(clean)
    except ValueError as exc:
        raise YandexDiskError(f"Некорректная ссылка Яндекс Диска: {exc}") from exc

    if parsed.scheme.lower() != "https":
        raise YandexDiskError("Для работы с Яндекс Диском разрешены только защищённые HTTPS-ссылки.")
    if not parsed.netloc or "@" in parsed.netloc or parsed.username or parsed.password:
        raise YandexDiskError("Некорректный адрес хоста в ссылке Яндекс Диска.")

    try:
        _ = parsed.port
    except ValueError as exc:
        raise YandexDiskError(f"Некорректный порт в ссылке Яндекс Диска: {exc}") from exc

    hostname = (parsed.hostname or "").lower()
    if not _is_trusted_yandex_host(hostname):
        raise YandexDiskError(
            f"Домен «{hostname or 'неизвестный'}» не входит в список доверенных доменов Яндекса."
        )
    return clean


# ---------------------------------------------------------------------------
# OAuth 2.0 PKCE без client_secret + проверка диска
# ---------------------------------------------------------------------------


def create_pkce_session(client_id: str = DEFAULT_YANDEX_CLIENT_ID) -> PkceSession:
    """Создаёт PKCE-сессию (S256) и ссылку авторизации на oauth.yandex.ru без client_secret."""
    clean_client_id = validate_yandex_client_id(client_id)
    code_verifier = secrets.token_urlsafe(64)
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    code_challenge = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    state = secrets.token_urlsafe(24)

    query = urlencode(
        {
            "response_type": "code",
            "client_id": clean_client_id,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "state": state,
            "force_confirm": "yes",
        }
    )
    auth_url = f"{YANDEX_AUTH_URL}?{query}"
    now = _utc_now()
    return PkceSession(
        client_id=clean_client_id,
        code_verifier=code_verifier,
        code_challenge=code_challenge,
        state=state,
        auth_url=auth_url,
        created_at=_format_iso_utc(now),
        expires_at=_format_iso_utc(now + timedelta(seconds=PKCE_TTL_SEC)),
    )


def _extract_oauth_error_detail(resp: httpx.Response) -> str:
    try:
        data = resp.json()
    except ValueError:
        data = None
    if isinstance(data, dict):
        desc = str(data.get("error_description") or "").strip()
        err = str(data.get("error") or "").strip()
        if desc and err:
            return f"{err}: {desc}"
        if desc or err:
            return desc or err
    return f"HTTP {resp.status_code}"


def _parse_token_response(
    resp: httpx.Response,
    *,
    fallback_refresh_token: str | None = None,
    auth_error_prefix: str,
) -> YandexAuthTokens:
    if resp.status_code in {400, 401, 403}:
        detail = _extract_oauth_error_detail(resp)
        raise YandexDiskAuthError(f"{auth_error_prefix} ({detail}).")
    if resp.status_code != 200:
        detail = _extract_oauth_error_detail(resp)
        raise YandexDiskError(f"Ошибка сервера авторизации Яндекса ({detail}).")

    try:
        payload = resp.json()
    except ValueError as exc:
        raise YandexDiskError("Сервер Яндекса вернул некорректный ответ JSON.") from exc
    if not isinstance(payload, dict):
        raise YandexDiskError("Неожиданный формат ответа от сервера авторизации Яндекса.")

    access_token = str(payload.get("access_token") or "").strip()
    if not access_token:
        raise YandexDiskAuthError("Яндекс не вернул токен доступа (access_token).")

    raw_refresh = str(payload.get("refresh_token") or "").strip()
    refresh_token = raw_refresh if raw_refresh else fallback_refresh_token

    expires_at: str | None = None
    raw_expires = payload.get("expires_in")
    if isinstance(raw_expires, (int, float)) and raw_expires > 0:
        expires_at = _format_iso_utc(_utc_now() + timedelta(seconds=int(raw_expires)))

    return YandexAuthTokens(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_at=expires_at,
        login=None,
        display_name=None,
    )


def exchange_code_for_token(
    code: str,
    code_verifier: str,
    client_id: str = DEFAULT_YANDEX_CLIENT_ID,
    client: httpx.Client | None = None,
) -> YandexAuthTokens:
    """Обменивает одноразовый код подтверждения и PKCE code_verifier на токены без client_secret."""
    clean_code = (code or "").strip()
    if not clean_code:
        raise YandexDiskAuthError("Введите код подтверждения Яндекса.")
    clean_verifier = (code_verifier or "").strip()
    if not clean_verifier:
        raise YandexDiskAuthError("Отсутствует проверочный ключ PKCE. Начните подключение заново.")
    clean_client_id = validate_yandex_client_id(client_id)

    form_data = {
        "grant_type": "authorization_code",
        "code": clean_code,
        "client_id": clean_client_id,
        "code_verifier": clean_verifier,
    }
    ctx = (
        nullcontext(client)
        if client is not None
        else httpx.Client(timeout=API_TIMEOUT_SEC, follow_redirects=False)
    )
    with ctx as active_client:
        try:
            resp = active_client.post(
                validate_yandex_url(YANDEX_TOKEN_URL),
                data=form_data,
                headers={"Accept": "application/json"},
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(
                f"Не удалось связаться с сервером авторизации Яндекса: {exc}"
            ) from exc

    return _parse_token_response(
        resp,
        auth_error_prefix="Неверный или просроченный код подтверждения Яндекса",
    )


def refresh_access_token(
    refresh_token: str,
    client_id: str = DEFAULT_YANDEX_CLIENT_ID,
    client: httpx.Client | None = None,
) -> YandexAuthTokens:
    """Обновляет access_token по refresh_token через Яндекс OAuth без client_secret."""
    clean_refresh = (refresh_token or "").strip()
    if not clean_refresh:
        raise YandexDiskAuthError("Отсутствует refresh_token. Выполните повторный вход в Яндекс Диск.")
    clean_client_id = validate_yandex_client_id(client_id)

    form_data = {
        "grant_type": "refresh_token",
        "refresh_token": clean_refresh,
        "client_id": clean_client_id,
    }
    ctx = (
        nullcontext(client)
        if client is not None
        else httpx.Client(timeout=API_TIMEOUT_SEC, follow_redirects=False)
    )
    with ctx as active_client:
        try:
            resp = active_client.post(
                validate_yandex_url(YANDEX_TOKEN_URL),
                data=form_data,
                headers={"Accept": "application/json"},
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(
                f"Не удалось обновить токен Яндекса из-за сетевой ошибки: {exc}"
            ) from exc

    return _parse_token_response(
        resp,
        fallback_refresh_token=clean_refresh,
        auth_error_prefix="Сессия Яндекс Диска истекла, требуется повторный вход",
    )


def _disk_api_headers(url: str, access_token: str) -> dict[str, str]:
    """Возвращает заголовки с Authorization строго для хоста cloud-api.yandex.net."""
    validated = validate_yandex_url(url)
    host = (urlparse(validated).hostname or "").lower()
    if host != _DISK_API_HOST:
        raise YandexDiskError(
            f"Запрещена передача OAuth-токена на сторонний хост «{host}»."
        )
    return {
        "Authorization": f"OAuth {access_token}",
        "Accept": "application/json",
    }


def get_disk_info(
    access_token: str,
    client: httpx.Client | None = None,
) -> dict[str, Any]:
    """Возвращает сведения об аккаунте и свободном месте на Яндекс Диске."""
    clean_token = (access_token or "").strip()
    if not clean_token:
        raise YandexDiskAuthError("Отсутствует токен доступа к Яндекс Диску.")

    url = f"{YANDEX_DISK_API_BASE}/"
    ctx = (
        nullcontext(client)
        if client is not None
        else httpx.Client(timeout=API_TIMEOUT_SEC, follow_redirects=False)
    )
    with ctx as active_client:
        try:
            resp = active_client.get(
                url,
                headers=_disk_api_headers(url, clean_token),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(
                f"Не удалось получить сведения об аккаунте Яндекс Диска: {exc}"
            ) from exc

    if resp.status_code in {401, 403}:
        raise YandexDiskAuthError("Токен Яндекс Диска недействителен или отозван. Повторите вход.")
    if resp.status_code != 200:
        raise YandexDiskError(
            f"Яндекс Диск вернул ошибку HTTP {resp.status_code} при проверке аккаунта."
        )

    try:
        data = resp.json()
    except ValueError as exc:
        raise YandexDiskError("Некорректный JSON-ответ от API Яндекс Диска.") from exc
    if not isinstance(data, dict):
        raise YandexDiskError("Неожиданный формат ответа от API Яндекс Диска.")

    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    login = str(user.get("login") or "").strip() or None
    display_name = str(user.get("display_name") or "").strip() or login
    return {
        "login": login,
        "display_name": display_name,
        "total_space": data.get("total_space"),
        "used_space": data.get("used_space"),
    }


# ---------------------------------------------------------------------------
# Безопасное хранение токенов через Win32 DPAPI с аккуратным fallback
# ---------------------------------------------------------------------------


_DPAPI_UI_FORBIDDEN = 0x01


def _dpapi_protect(raw_bytes: bytes) -> bytes:
    """Шифрует байты для текущего пользователя Windows через Win32 DPAPI (CryptProtectData)."""
    if sys.platform != "win32":
        raise OSError("Win32 DPAPI доступен только на Windows.")
    if not raw_bytes:
        return b""

    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptProtectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        wintypes.LPCWSTR,
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptProtectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    in_buf = ctypes.create_string_buffer(raw_bytes, len(raw_bytes))
    in_blob = _DataBlob(len(raw_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()

    ok = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        "yt-to-rutube-yandex-disk",
        None,
        None,
        None,
        _DPAPI_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptProtectData завершился ошибкой (WinError {ctypes.GetLastError()}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _dpapi_unprotect(cipher_bytes: bytes) -> bytes:
    """Расшифровывает байты текущего пользователя Windows через Win32 DPAPI (CryptUnprotectData)."""
    if sys.platform != "win32":
        raise OSError("Win32 DPAPI доступен только на Windows.")
    if not cipher_bytes:
        return b""

    from ctypes import wintypes

    class _DataBlob(ctypes.Structure):
        _fields_ = [
            ("cbData", wintypes.DWORD),
            ("pbData", ctypes.POINTER(ctypes.c_char)),
        ]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32

    crypt32.CryptUnprotectData.argtypes = [
        ctypes.POINTER(_DataBlob),
        ctypes.POINTER(wintypes.LPWSTR),
        ctypes.POINTER(_DataBlob),
        ctypes.c_void_p,
        ctypes.c_void_p,
        wintypes.DWORD,
        ctypes.POINTER(_DataBlob),
    ]
    crypt32.CryptUnprotectData.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = [wintypes.HLOCAL]
    kernel32.LocalFree.restype = wintypes.HLOCAL

    in_buf = ctypes.create_string_buffer(cipher_bytes, len(cipher_bytes))
    in_blob = _DataBlob(len(cipher_bytes), ctypes.cast(in_buf, ctypes.POINTER(ctypes.c_char)))
    out_blob = _DataBlob()

    ok = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        _DPAPI_UI_FORBIDDEN,
        ctypes.byref(out_blob),
    )
    if not ok:
        raise OSError(f"CryptUnprotectData завершился ошибкой (WinError {ctypes.GetLastError()}).")
    try:
        return ctypes.string_at(out_blob.pbData, out_blob.cbData)
    finally:
        if out_blob.pbData:
            kernel32.LocalFree(out_blob.pbData)


def _protect_secret(secret: str) -> str:
    raw = secret.encode("utf-8")
    if sys.platform == "win32":
        try:
            encrypted = _dpapi_protect(raw)
            return "dpapi:" + base64.b64encode(encrypted).decode("ascii")
        except Exception as exc:
            logger.warning("DPAPI недоступен, сохраняю токен в резервном формате: %s", exc)
    return "plain:" + base64.b64encode(raw).decode("ascii")


def _unprotect_secret(encoded: Any) -> str | None:
    if not isinstance(encoded, str):
        return None
    clean = encoded.strip()
    if not clean:
        return None
    if clean.startswith("dpapi:"):
        cipher = base64.b64decode(clean[len("dpapi:") :].encode("ascii"))
        return _dpapi_unprotect(cipher).decode("utf-8")
    if clean.startswith("plain:"):
        raw = base64.b64decode(clean[len("plain:") :].encode("ascii"))
        return raw.decode("utf-8")
    return clean


class YandexTokenStore:
    """Локальное хранилище токенов Яндекс Диска в .profile/yandex_disk_auth.json."""

    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = Path(profile_dir)
        self.path = self.profile_dir / "yandex_disk_auth.json"

    def is_configured(self) -> bool:
        """Быстро проверяет наличие файла авторизации Яндекс Диска."""
        return self.path.is_file()

    def save(self, tokens: YandexAuthTokens) -> None:
        """Атомарно сохраняет токены с шифрованием DPAPI на Windows."""
        payload: dict[str, Any] = {
            "version": 1,
            "access_token": _protect_secret(tokens.access_token),
            "refresh_token": (
                _protect_secret(tokens.refresh_token) if tokens.refresh_token else None
            ),
            "expires_at": tokens.expires_at,
            "login": tokens.login,
            "display_name": tokens.display_name,
        }
        _atomic_write_json(self.path, payload)

    def load(self) -> YandexAuthTokens | None:
        """Читает и расшифровывает сохранённые токены. Возвращает None, если их нет или не читаются."""
        if not self.path.is_file():
            return None
        try:
            raw_text = self.path.read_text(encoding="utf-8").strip()
            if not raw_text:
                return None
            data = json.loads(raw_text)
            if not isinstance(data, dict):
                return None
            access_token = _unprotect_secret(data.get("access_token"))
            if not access_token:
                return None
            refresh_token = _unprotect_secret(data.get("refresh_token"))
        except Exception as exc:
            logger.warning("Не удалось расшифровать токены Яндекс Диска из %s: %s", self.path, exc)
            return None

        return YandexAuthTokens(
            access_token=access_token,
            refresh_token=refresh_token,
            expires_at=str(data["expires_at"]) if data.get("expires_at") else None,
            login=str(data["login"]) if data.get("login") else None,
            display_name=str(data["display_name"]) if data.get("display_name") else None,
        )

    def clear(self) -> None:
        """Удаляет локальный файл токенов Яндекс Диска."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError as exc:
            logger.warning("Не удалось удалить файл токенов %s: %s", self.path, exc)


# ---------------------------------------------------------------------------
# Tombstones и чистые функции умного двустороннего слияния базы
# ---------------------------------------------------------------------------


def _normalize_tombstone_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, str] = {}
    for k, v in raw.items():
        key = str(k or "").strip()
        val = str(v or "").strip()
        if key and val:
            result[key] = val
    return result


def _prune_tombstone_map(
    entries: dict[str, str],
    *,
    max_age_days: int,
    now: datetime,
) -> dict[str, str]:
    cutoff = now - timedelta(days=max(1, int(max_age_days)))
    kept: dict[str, str] = {}
    for obj_id, ts in entries.items():
        parsed = _parse_iso_utc(ts)
        if parsed is None:
            kept[obj_id] = ts
            continue
        if parsed >= cutoff:
            kept[obj_id] = ts
    return kept


def merge_tombstones(
    local_ts: dict[str, Any] | None,
    remote_ts: dict[str, Any] | None,
    max_age_days: int = DEFAULT_TOMBSTONE_MAX_AGE_DAYS,
    now: datetime | None = None,
) -> dict[str, dict[str, str]]:
    """Объединяет локальные и облачные маркеры удаления по поздней дате и очищает старше max_age_days."""
    ref_now = now.astimezone(timezone.utc) if now is not None else _utc_now()
    local_dict = local_ts if isinstance(local_ts, dict) else {}
    remote_dict = remote_ts if isinstance(remote_ts, dict) else {}

    merged: dict[str, dict[str, str]] = {}
    for section in ("queue_deleted", "playlists_deleted"):
        combined = _normalize_tombstone_map(local_dict.get(section))
        for obj_id, ts in _normalize_tombstone_map(remote_dict.get(section)).items():
            prev = combined.get(obj_id)
            if prev is None or _compare_iso(ts, prev) > 0:
                combined[obj_id] = ts
        pruned = _prune_tombstone_map(combined, max_age_days=max_age_days, now=ref_now)
        merged[section] = {k: pruned[k] for k in sorted(pruned.keys())}
    return merged


class TombstoneStore:
    """Локальный журнал маркеров удаления карточек очереди и плейлистов (.profile/yandex_tombstones.json)."""

    def __init__(self, profile_dir: Path) -> None:
        self.profile_dir = Path(profile_dir)
        self.path = self.profile_dir / "yandex_tombstones.json"

    def load(self) -> dict[str, dict[str, str]]:
        """Загружает маркеры удаления из локального файла."""
        empty = {"queue_deleted": {}, "playlists_deleted": {}}
        if not self.path.is_file():
            return empty
        try:
            raw = self.path.read_text(encoding="utf-8").strip()
            if not raw:
                return empty
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return empty
        if not isinstance(parsed, dict):
            return empty
        return {
            "queue_deleted": _normalize_tombstone_map(parsed.get("queue_deleted")),
            "playlists_deleted": _normalize_tombstone_map(parsed.get("playlists_deleted")),
        }

    def save(
        self,
        merged: dict[str, Any],
        max_age_days: int = DEFAULT_TOMBSTONE_MAX_AGE_DAYS,
    ) -> dict[str, dict[str, str]]:
        """Очищает устаревшие маркеры (> max_age_days) и атомарно сохраняет на диск."""
        cleaned = merge_tombstones(merged, None, max_age_days=max_age_days)
        _atomic_write_json(self.path, cleaned)
        return cleaned

    def record_deletion(
        self,
        kind: str,
        obj_id: str,
        deleted_at: str | None = None,
    ) -> dict[str, dict[str, str]]:
        """Фиксирует удаление карточки очереди ('queue') или подписки ('playlists')."""
        if kind not in {"queue", "playlists"}:
            raise ValueError(f"Неизвестный тип удаления для tombstone: {kind!r}")
        clean_id = str(obj_id or "").strip()
        if not clean_id:
            return self.load()
        section = "queue_deleted" if kind == "queue" else "playlists_deleted"
        data = self.load()
        ts = (deleted_at or "").strip() or _utc_now_iso()
        prev = data[section].get(clean_id)
        if prev is None or _compare_iso(ts, prev) >= 0:
            data[section][clean_id] = ts
        return self.save(data)


def _canonical_tie_key(obj: Any) -> tuple[str, str]:
    return (
        json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
        json.dumps(obj, ensure_ascii=False, sort_keys=False, separators=(",", ":")),
    )


def _pick_history_entry(local_entry: dict[str, Any], remote_entry: dict[str, Any]) -> dict[str, Any]:
    cmp_time = _compare_iso(local_entry.get("uploaded_at"), remote_entry.get("uploaded_at"))
    if cmp_time > 0:
        return copy.deepcopy(local_entry)
    if cmp_time < 0:
        return copy.deepcopy(remote_entry)

    local_rank = _HISTORY_STATUS_RANK.get(str(local_entry.get("status") or "").strip().lower(), -1)
    remote_rank = _HISTORY_STATUS_RANK.get(str(remote_entry.get("status") or "").strip().lower(), -1)
    if remote_rank > local_rank:
        return copy.deepcopy(remote_entry)
    if local_rank > remote_rank:
        return copy.deepcopy(local_entry)

    # При полном равенстве времени и статуса предпочитаем запись с заполненными ссылками RUTUBE
    local_score = (1 if local_entry.get("rutube_url") else 0) + (
        1 if local_entry.get("playlist_url") else 0
    )
    remote_score = (1 if remote_entry.get("rutube_url") else 0) + (
        1 if remote_entry.get("playlist_url") else 0
    )
    if remote_score > local_score:
        return copy.deepcopy(remote_entry)
    if local_score > remote_score:
        return copy.deepcopy(local_entry)
    # Детерминированный коммутативный выбор при полном равенстве
    if _canonical_tie_key(remote_entry) < _canonical_tie_key(local_entry):
        return copy.deepcopy(remote_entry)
    return copy.deepcopy(local_entry)


def _extract_history_dict(raw: Any) -> dict[str, dict[str, Any]]:
    if not isinstance(raw, dict):
        return {}
    # Поддержка основного формата history.json ({youtube_id: {...}}) и возможной обёртки {"entries": ...}
    if "entries" in raw and len(raw) == 1:
        nested = raw["entries"]
        if isinstance(nested, dict):
            return {
                str(k): v for k, v in nested.items() if str(k).strip() and isinstance(v, dict)
            }
        if isinstance(nested, list):
            out: dict[str, dict[str, Any]] = {}
            for item in nested:
                if isinstance(item, dict):
                    yid = str(item.get("youtube_id") or "").strip()
                    if yid:
                        out[yid] = item
            return out
        return {}

    return {
        str(k): v
        for k, v in raw.items()
        if str(k).strip() and isinstance(v, dict)
    }


def merge_history_payloads(
    local_data: dict[str, Any] | None,
    remote_data: dict[str, Any] | None,
) -> dict[str, dict[str, Any]]:
    """Чистое двустороннее слияние history.json по youtube_id."""
    local_map = _extract_history_dict(local_data)
    remote_map = _extract_history_dict(remote_data)

    merged: dict[str, dict[str, Any]] = {}
    for yt_id in sorted(set(local_map.keys()) | set(remote_map.keys())):
        if yt_id in local_map and yt_id in remote_map:
            merged[yt_id] = _pick_history_entry(local_map[yt_id], remote_map[yt_id])
        elif yt_id in local_map:
            merged[yt_id] = copy.deepcopy(local_map[yt_id])
        else:
            merged[yt_id] = copy.deepcopy(remote_map[yt_id])

    return merged


def _extract_items_list(raw: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [it for it in raw if isinstance(it, dict)]
    if isinstance(raw, dict):
        inner = raw.get(key)
        if isinstance(inner, list):
            return [it for it in inner if isinstance(it, dict)]
    return []


def _queue_item_progress_score(item: dict[str, Any]) -> tuple[int, int, int]:
    videos = item.get("videos")
    published_cnt = 0
    uploaded_cnt = 0
    if isinstance(videos, list):
        for vid in videos:
            if not isinstance(vid, dict):
                continue
            st = str(vid.get("status") or "").strip().lower()
            if st == "published":
                published_cnt += 1
            if st in _UPLOADED_VIDEO_STATUSES:
                uploaded_cnt += 1
    has_playlist = 1 if item.get("rutube_playlist_url") else 0
    return (uploaded_cnt, published_cnt, has_playlist)


def _pick_queue_item(local_item: dict[str, Any], remote_item: dict[str, Any]) -> dict[str, Any]:
    local_ts = local_item.get("updated_at") or local_item.get("created_at") or ""
    remote_ts = remote_item.get("updated_at") or remote_item.get("created_at") or ""
    cmp_time = _compare_iso(local_ts, remote_ts)
    if cmp_time > 0:
        return copy.deepcopy(local_item)
    if cmp_time < 0:
        return copy.deepcopy(remote_item)

    local_score = _queue_item_progress_score(local_item)
    remote_score = _queue_item_progress_score(remote_item)
    if remote_score > local_score:
        return copy.deepcopy(remote_item)
    if local_score > remote_score:
        return copy.deepcopy(local_item)
    if _canonical_tie_key(remote_item) < _canonical_tie_key(local_item):
        return copy.deepcopy(remote_item)
    return copy.deepcopy(local_item)


def _is_queue_item_deleted(item: dict[str, Any], queue_deleted: dict[str, str]) -> bool:
    item_id = str(item.get("id") or "").strip()
    if not item_id or item_id not in queue_deleted:
        return False
    del_ts = queue_deleted[item_id]
    item_ts = item.get("updated_at") or item.get("created_at") or ""
    return _compare_iso(del_ts, item_ts) >= 0


def _merge_ordered_ids(
    local_order: list[str],
    remote_order: list[str],
    *,
    local_order_ts: str = "",
    remote_order_ts: str = "",
) -> list[str]:
    """Детерминированно и коммутативно объединяет два списка ID (с приоритетом более свежего reorder)."""
    cmp_order = _compare_iso(local_order_ts, remote_order_ts)
    if cmp_order > 0:
        primary, secondary = local_order, remote_order
    elif cmp_order < 0:
        primary, secondary = remote_order, local_order
    elif not local_order:
        primary, secondary = remote_order, local_order
    elif not remote_order:
        primary, secondary = local_order, remote_order
    elif tuple(remote_order) < tuple(local_order):
        primary, secondary = remote_order, local_order
    else:
        primary, secondary = local_order, remote_order

    ordered: list[str] = []
    seen: set[str] = set()
    for obj_id in primary:
        if obj_id not in seen:
            seen.add(obj_id)
            ordered.append(obj_id)
    for obj_id in secondary:
        if obj_id not in seen:
            seen.add(obj_id)
            ordered.append(obj_id)
    return ordered


def merge_queue_payloads(
    local_data: dict[str, Any] | list[Any] | None,
    remote_data: dict[str, Any] | list[Any] | None,
    queue_deleted: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Чистое двустороннее слияние queue.json с учётом tombstones и детерминированным порядком."""
    tombstones = _normalize_tombstone_map(queue_deleted)
    local_items = _extract_items_list(local_data, "items")
    remote_items = _extract_items_list(remote_data, "items")

    local_order_ts = (
        str(local_data.get("order_updated_at") or "").strip()
        if isinstance(local_data, dict)
        else ""
    )
    remote_order_ts = (
        str(remote_data.get("order_updated_at") or "").strip()
        if isinstance(remote_data, dict)
        else ""
    )

    local_by_id: dict[str, dict[str, Any]] = {}
    local_order: list[str] = []
    for item in local_items:
        item_id = str(item.get("id") or "").strip()
        if not item_id or _is_queue_item_deleted(item, tombstones):
            continue
        if item_id not in local_by_id:
            local_order.append(item_id)
        local_by_id[item_id] = item

    remote_by_id: dict[str, dict[str, Any]] = {}
    remote_order: list[str] = []
    for item in remote_items:
        item_id = str(item.get("id") or "").strip()
        if not item_id or _is_queue_item_deleted(item, tombstones):
            continue
        if item_id not in remote_by_id:
            remote_order.append(item_id)
        remote_by_id[item_id] = item

    final_order = _merge_ordered_ids(
        local_order,
        remote_order,
        local_order_ts=local_order_ts,
        remote_order_ts=remote_order_ts,
    )

    merged: list[dict[str, Any]] = []
    for item_id in final_order:
        if item_id in local_by_id and item_id in remote_by_id:
            merged.append(_pick_queue_item(local_by_id[item_id], remote_by_id[item_id]))
        elif item_id in local_by_id:
            merged.append(copy.deepcopy(local_by_id[item_id]))
        else:
            merged.append(copy.deepcopy(remote_by_id[item_id]))

    result: dict[str, Any] = {"items": merged}
    chosen_order_ts = _max_iso(local_order_ts, remote_order_ts)
    if chosen_order_ts:
        result["order_updated_at"] = chosen_order_ts
    return result


def _playlist_freshness_ts(pl: dict[str, Any]) -> str:
    return _max_iso(
        pl.get("last_checked_at"),
        pl.get("last_published_at"),
        pl.get("updated_at"),
        pl.get("created_at"),
        pl.get("added_at"),
    )


def _is_playlist_deleted(pl: dict[str, Any], playlists_deleted: dict[str, str]) -> bool:
    pl_id = str(pl.get("id") or "").strip()
    if not pl_id or pl_id not in playlists_deleted:
        return False
    del_ts = playlists_deleted[pl_id]
    created_ts = _max_iso(pl.get("updated_at"), pl.get("created_at"), pl.get("added_at"))
    return _compare_iso(del_ts, created_ts) >= 0


def _pick_playlist_item(local_pl: dict[str, Any], remote_pl: dict[str, Any]) -> dict[str, Any]:
    local_ts = _playlist_freshness_ts(local_pl)
    remote_ts = _playlist_freshness_ts(remote_pl)
    cmp_ts = _compare_iso(remote_ts, local_ts)
    if cmp_ts > 0:
        winner, fallback = copy.deepcopy(remote_pl), local_pl
    elif cmp_ts < 0:
        winner, fallback = copy.deepcopy(local_pl), remote_pl
    elif _canonical_tie_key(remote_pl) < _canonical_tie_key(local_pl):
        winner, fallback = copy.deepcopy(remote_pl), local_pl
    else:
        winner, fallback = copy.deepcopy(local_pl), remote_pl

    # Сохраняем непустые title и category_override при слиянии
    if not str(winner.get("title") or "").strip() and str(fallback.get("title") or "").strip():
        winner["title"] = fallback["title"]
    if (
        not str(winner.get("category_override") or "").strip()
        and str(fallback.get("category_override") or "").strip()
    ):
        winner["category_override"] = fallback["category_override"]
    return winner


def merge_playlists_payloads(
    local_data: dict[str, Any] | list[Any] | None,
    remote_data: dict[str, Any] | list[Any] | None,
    playlists_deleted: dict[str, str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Чистое двустороннее слияние playlists.json с учётом tombstones."""
    tombstones = _normalize_tombstone_map(playlists_deleted)
    local_list = _extract_items_list(local_data, "playlists")
    remote_list = _extract_items_list(remote_data, "playlists")

    local_by_id: dict[str, dict[str, Any]] = {}
    local_order: list[str] = []
    for pl in local_list:
        pl_id = str(pl.get("id") or "").strip()
        if not pl_id or _is_playlist_deleted(pl, tombstones):
            continue
        if pl_id not in local_by_id:
            local_order.append(pl_id)
        local_by_id[pl_id] = pl

    remote_by_id: dict[str, dict[str, Any]] = {}
    remote_order: list[str] = []
    for pl in remote_list:
        pl_id = str(pl.get("id") or "").strip()
        if not pl_id or _is_playlist_deleted(pl, tombstones):
            continue
        if pl_id not in remote_by_id:
            remote_order.append(pl_id)
        remote_by_id[pl_id] = pl

    final_order = _merge_ordered_ids(local_order, remote_order)
    merged: list[dict[str, Any]] = []
    for pl_id in final_order:
        if pl_id in local_by_id and pl_id in remote_by_id:
            merged.append(_pick_playlist_item(local_by_id[pl_id], remote_by_id[pl_id]))
        elif pl_id in local_by_id:
            merged.append(copy.deepcopy(local_by_id[pl_id]))
        else:
            merged.append(copy.deepcopy(remote_by_id[pl_id]))

    return {"playlists": merged}


# ---------------------------------------------------------------------------
# Безопасные сетевые операции Яндекс Диска и клиент синхронизации
# ---------------------------------------------------------------------------


def _download_from_href(client: httpx.Client, href: str) -> bytes:
    """Скачивает файл по подписанной ссылке href с проверкой каждого редиректа и лимитом 20 МБ."""
    current = validate_yandex_url(href)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            with client.stream(
                "GET",
                current,
                headers={"Accept": "application/json, */*"},
                follow_redirects=False,
            ) as resp:
                if resp.status_code in _REDIRECT_CODES:
                    location = resp.headers.get("Location")
                    if not location:
                        raise YandexDiskError(
                            "Яндекс Диск вернул редирект без заголовка Location при скачивании."
                        )
                    current = validate_yandex_url(urljoin(current, location.strip()))
                    continue
                if resp.status_code != 200:
                    raise YandexDiskError(
                        f"Ошибка скачивания файла с Яндекс Диска (HTTP {resp.status_code})."
                    )

                raw_len = resp.headers.get("Content-Length")
                if raw_len:
                    try:
                        if int(raw_len) > MAX_DOWNLOAD_BYTES:
                            raise YandexDiskError(
                                "Файл на Яндекс Диске превышает допустимый лимит 20 МБ."
                            )
                    except ValueError:
                        pass

                chunks: list[bytes] = []
                total = 0
                for chunk in resp.iter_bytes(chunk_size=DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise YandexDiskError(
                            "Файл на Яндекс Диске превышает допустимый лимит 20 МБ."
                        )
                    chunks.append(chunk)
                return b"".join(chunks)
        except httpx.HTTPError as exc:
            raise YandexDiskError(f"Сетевая ошибка при скачивании с Яндекс Диска: {exc}") from exc

    raise YandexDiskError("Превышено число перенаправлений при скачивании с Яндекс Диска.")


def _upload_to_href(client: httpx.Client, href: str, payload: bytes) -> None:
    """Выгружает байты по подписанной ссылке href без передачи заголовка Authorization."""
    current = validate_yandex_url(href)
    for _ in range(MAX_REDIRECTS + 1):
        try:
            resp = client.put(
                current,
                content=payload,
                headers={"Content-Type": "application/json; charset=utf-8"},
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(f"Сетевая ошибка при выгрузке на Яндекс Диск: {exc}") from exc

        if resp.status_code in _REDIRECT_CODES:
            location = resp.headers.get("Location")
            if not location:
                raise YandexDiskError(
                    "Яндекс Диск вернул редирект без заголовка Location при выгрузке."
                )
            current = validate_yandex_url(urljoin(current, location.strip()))
            continue
        if resp.status_code in {200, 201, 202, 204}:
            return
        raise YandexDiskError(
            f"Ошибка выгрузки файла на Яндекс Диск (HTTP {resp.status_code})."
        )

    raise YandexDiskError("Превышено число перенаправлений при выгрузке на Яндекс Диск.")


def _validate_remote_json_structure(filename: str, parsed: Any) -> bool:
    if filename == "history.json":
        return isinstance(parsed, dict)
    if filename == "queue.json":
        if isinstance(parsed, list):
            return True
        return isinstance(parsed, dict) and (
            "items" not in parsed or isinstance(parsed["items"], list)
        )
    if filename == "playlists.json":
        if isinstance(parsed, list):
            return True
        return isinstance(parsed, dict) and (
            "playlists" not in parsed or isinstance(parsed["playlists"], list)
        )
    if filename == TOMBSTONES_FILENAME:
        return isinstance(parsed, dict)
    return isinstance(parsed, (dict, list))


def _read_local_json_safe(path: Path) -> Any:
    if not path.is_file():
        return None
    raw = path.read_text(encoding="utf-8").strip()
    if not raw:
        return {}
    return json.loads(raw)


class YandexDiskSyncClient:
    """Клиент двусторонней синхронизации базы канала с папкой приложения app:/ на Яндекс Диске."""

    def __init__(self) -> None:
        self._local_io_lock = threading.Lock()

    @staticmethod
    def sync_state_path(profile_dir: Path) -> Path:
        return Path(profile_dir) / "yandex_sync_state.json"

    def load_sync_state(self, profile_dir: Path) -> dict[str, Any]:
        """Загружает прошлые md5 файлов и время последней синхронизации из .profile/."""
        state_file = self.sync_state_path(profile_dir)
        empty: dict[str, Any] = {"files": {}, "last_synced_at": None}
        if not state_file.is_file():
            return empty
        try:
            raw = state_file.read_text(encoding="utf-8").strip()
            if not raw:
                return empty
            parsed = json.loads(raw)
        except (OSError, json.JSONDecodeError):
            return empty
        if not isinstance(parsed, dict):
            return empty
        files = parsed.get("files") if isinstance(parsed.get("files"), dict) else {}
        return {
            "files": files,
            "last_synced_at": parsed.get("last_synced_at"),
        }

    def save_sync_state(self, profile_dir: Path, state_data: dict[str, Any]) -> None:
        """Атомарно сохраняет состояние md5 и last_synced_at в .profile/yandex_sync_state.json."""
        _atomic_write_json(self.sync_state_path(profile_dir), state_data)

    def clear_sync_state(self, profile_dir: Path) -> None:
        """Удаляет локальный кэш md5 синхронизации."""
        try:
            self.sync_state_path(profile_dir).unlink(missing_ok=True)
        except OSError:
            pass

    def _list_app_dir(
        self,
        client: httpx.Client,
        access_token: str,
    ) -> dict[str, dict[str, Any]]:
        url = f"{YANDEX_DISK_API_BASE}/resources"
        params = {
            "path": YANDEX_APP_PREFIX,
            "limit": 100,
            "fields": (
                "_embedded.items.name,_embedded.items.md5,"
                "_embedded.items.modified,_embedded.items.size"
            ),
        }
        try:
            resp = client.get(
                url,
                params=params,
                headers=_disk_api_headers(url, access_token),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(f"Сетевая ошибка при чтении папки Яндекс Диска: {exc}") from exc

        if resp.status_code == 404:
            return {}
        if resp.status_code in {401, 403}:
            raise YandexDiskAuthError("Требуется повторный вход в Яндекс Диск.")
        if resp.status_code != 200:
            raise YandexDiskError(
                f"Ошибка получения списка файлов Яндекс Диска (HTTP {resp.status_code})."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise YandexDiskError("Некорректный JSON-ответ при листинге папки Яндекс Диска.") from exc
        if not isinstance(data, dict):
            return {}

        embedded = data.get("_embedded") if isinstance(data.get("_embedded"), dict) else {}
        raw_items = embedded.get("items") if isinstance(embedded.get("items"), list) else []
        result: dict[str, dict[str, Any]] = {}
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            raw_md5 = str(item.get("md5") or "").strip().lower() or None
            result[name] = {
                "name": name,
                "md5": raw_md5,
                "modified": item.get("modified"),
                "size": item.get("size"),
            }
        return result

    def _download_app_file(
        self,
        client: httpx.Client,
        access_token: str,
        filename: str,
    ) -> bytes:
        url = f"{YANDEX_DISK_API_BASE}/resources/download"
        try:
            resp = client.get(
                url,
                params={"path": f"{YANDEX_APP_PREFIX}{filename}"},
                headers=_disk_api_headers(url, access_token),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(
                f"Сетевая ошибка при запросе ссылки скачивания {filename}: {exc}"
            ) from exc

        if resp.status_code in {401, 403}:
            raise YandexDiskAuthError("Требуется повторный вход в Яндекс Диск.")
        if resp.status_code != 200:
            raise YandexDiskError(
                f"Не удалось получить ссылку скачивания {filename} (HTTP {resp.status_code})."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise YandexDiskError(
                f"Некорректный ответ Яндекс Диска при запросе скачивания {filename}."
            ) from exc
        href = str((data or {}).get("href") or "").strip() if isinstance(data, dict) else ""
        if not href:
            raise YandexDiskError(f"Яндекс Диск не вернул ссылку скачивания для {filename}.")
        return _download_from_href(client, href)

    def _upload_app_file(
        self,
        client: httpx.Client,
        access_token: str,
        filename: str,
        payload: bytes,
    ) -> None:
        url = f"{YANDEX_DISK_API_BASE}/resources/upload"
        try:
            resp = client.get(
                url,
                params={"path": f"{YANDEX_APP_PREFIX}{filename}", "overwrite": "true"},
                headers=_disk_api_headers(url, access_token),
                follow_redirects=False,
            )
        except httpx.HTTPError as exc:
            raise YandexDiskError(
                f"Сетевая ошибка при запросе ссылки выгрузки {filename}: {exc}"
            ) from exc

        if resp.status_code in {401, 403}:
            raise YandexDiskAuthError("Требуется повторный вход в Яндекс Диск.")
        if resp.status_code != 200:
            raise YandexDiskError(
                f"Не удалось получить ссылку выгрузки {filename} (HTTP {resp.status_code})."
            )

        try:
            data = resp.json()
        except ValueError as exc:
            raise YandexDiskError(
                f"Некорректный ответ Яндекс Диска при запросе выгрузки {filename}."
            ) from exc
        href = str((data or {}).get("href") or "").strip() if isinstance(data, dict) else ""
        if not href:
            raise YandexDiskError(f"Яндекс Диск не вернул ссылку выгрузки для {filename}.")
        _upload_to_href(client, href, payload)

    def _is_token_expiring_soon(self, tokens: YandexAuthTokens) -> bool:
        exp = _parse_iso_utc(tokens.expires_at)
        if exp is None:
            return False
        return exp <= (_utc_now() + timedelta(seconds=TOKEN_REFRESH_MARGIN_SEC))

    def _is_token_expired(self, tokens: YandexAuthTokens) -> bool:
        exp = _parse_iso_utc(tokens.expires_at)
        if exp is None:
            return False
        return exp <= _utc_now()

    def _try_refresh(
        self,
        tokens: YandexAuthTokens,
        *,
        client_id: str,
        token_store: YandexTokenStore,
        http_client: httpx.Client,
    ) -> YandexAuthTokens:
        if not tokens.refresh_token:
            raise YandexDiskAuthError("Токен Яндекс Диска истёк, выполните повторный вход.")
        refreshed = refresh_access_token(
            tokens.refresh_token,
            client_id=client_id,
            client=http_client,
        )
        refreshed.login = tokens.login
        refreshed.display_name = tokens.display_name
        token_store.save(refreshed)
        return refreshed

    def sync_all(
        self,
        config: AppConfig,
        client: httpx.Client | None = None,
    ) -> YandexSyncResult:
        """Выполняет полный цикл двусторонней синхронизации базы канала с Яндекс Диском."""
        token_store = YandexTokenStore(config.profile_dir)
        tokens = token_store.load()
        if tokens is None:
            return YandexSyncResult(
                status="disabled",
                pulled=[],
                pushed=[],
                login=None,
                synced_at=None,
                message="Яндекс Диск не подключён",
            )

        client_id = getattr(config, "yandex_client_id", None) or DEFAULT_YANDEX_CLIENT_ID
        sync_state = self.load_sync_state(config.profile_dir)
        prev_files: dict[str, dict[str, Any]] = dict(sync_state.get("files") or {})
        new_files_state: dict[str, dict[str, Any]] = copy.deepcopy(prev_files)

        ctx = (
            nullcontext(client)
            if client is not None
            else httpx.Client(timeout=TRANSFER_TIMEOUT_SEC, follow_redirects=False)
        )
        with ctx as http_client:
            refreshed_once = False
            # Шаг 2: превентивное обновление истекающего токена
            if self._is_token_expiring_soon(tokens) and tokens.refresh_token:
                try:
                    tokens = self._try_refresh(
                        tokens,
                        client_id=client_id,
                        token_store=token_store,
                        http_client=http_client,
                    )
                    refreshed_once = True
                except YandexDiskAuthError as exc:
                    if self._is_token_expired(tokens):
                        return YandexSyncResult(
                            status="auth_required",
                            pulled=[],
                            pushed=[],
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                    logger.warning("Не удалось заранее обновить токен Яндекса: %s", exc)
                except YandexDiskError as exc:
                    return YandexSyncResult(
                        status="error",
                        pulled=[],
                        pushed=[],
                        login=tokens.login,
                        synced_at=sync_state.get("last_synced_at"),
                        message=str(exc),
                    )

            # Шаг 3: листинг папки приложения app:/ (с одной повторной попыткой после refresh при 401/403)
            try:
                remote_items = self._list_app_dir(http_client, tokens.access_token)
            except YandexDiskAuthError:
                if not refreshed_once and tokens.refresh_token:
                    try:
                        tokens = self._try_refresh(
                            tokens,
                            client_id=client_id,
                            token_store=token_store,
                            http_client=http_client,
                        )
                        refreshed_once = True
                        remote_items = self._list_app_dir(http_client, tokens.access_token)
                    except YandexDiskAuthError as exc:
                        return YandexSyncResult(
                            status="auth_required",
                            pulled=[],
                            pushed=[],
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                    except YandexDiskError as exc:
                        return YandexSyncResult(
                            status="error",
                            pulled=[],
                            pushed=[],
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                else:
                    return YandexSyncResult(
                        status="auth_required",
                        pulled=[],
                        pushed=[],
                        login=tokens.login,
                        synced_at=sync_state.get("last_synced_at"),
                        message="Требуется повторный вход в Яндекс Диск",
                    )
            except YandexDiskError as exc:
                return YandexSyncResult(
                    status="error",
                    pulled=[],
                    pushed=[],
                    login=tokens.login,
                    synced_at=sync_state.get("last_synced_at"),
                    message=str(exc),
                )

            pulled: list[str] = []
            pushed: list[str] = []
            errors: list[str] = []
            tombstones_pulled = False
            tombstones_pushed = False

            # Шаг 4: синхронизация sync_tombstones.json (с канонической нормализацией байтов)
            tombstone_store = TombstoneStore(config.profile_dir)
            local_ts = tombstone_store.load()
            local_ts_exists = tombstone_store.path.is_file()
            local_ts_bytes = tombstone_store.path.read_bytes() if local_ts_exists else None
            local_ts_md5 = _md5_bytes(local_ts_bytes) if local_ts_bytes is not None else None
            remote_ts_info = remote_items.get(TOMBSTONES_FILENAME)
            remote_ts_md5 = remote_ts_info.get("md5") if remote_ts_info else None
            prev_ts_remote_md5 = (prev_files.get(TOMBSTONES_FILENAME) or {}).get("remote_md5")
            remote_ts_parsed: dict[str, Any] | None = None

            ts_error = False
            if remote_ts_info is not None and (
                not local_ts_exists
                or remote_ts_md5 is None
                or remote_ts_md5 != prev_ts_remote_md5
            ):
                if local_ts_md5 != remote_ts_md5:
                    try:
                        raw_remote_ts = self._download_app_file(
                            http_client,
                            tokens.access_token,
                            TOMBSTONES_FILENAME,
                        )
                        parsed_remote_ts = json.loads(raw_remote_ts.decode("utf-8"))
                        if not _validate_remote_json_structure(
                            TOMBSTONES_FILENAME, parsed_remote_ts
                        ):
                            raise ValueError("Неверная структура JSON в sync_tombstones.json")
                        remote_ts_parsed = parsed_remote_ts
                        with self._local_io_lock:
                            fresh_local_ts = tombstone_store.load()
                            fresh_ts_exists = tombstone_store.path.is_file()
                            fresh_ts_bytes = (
                                tombstone_store.path.read_bytes() if fresh_ts_exists else None
                            )
                            merged_ts = merge_tombstones(fresh_local_ts, parsed_remote_ts)
                            merged_ts_bytes = _serialize_json_bytes(merged_ts)
                            if (not fresh_ts_exists) or (merged_ts_bytes != fresh_ts_bytes):
                                _atomic_write_bytes(tombstone_store.path, merged_ts_bytes)
                                local_ts = merged_ts
                                local_ts_exists = True
                                local_ts_bytes = merged_ts_bytes
                                local_ts_md5 = _md5_bytes(merged_ts_bytes)
                                if (not fresh_ts_exists) or (merged_ts != fresh_local_ts):
                                    tombstones_pulled = True
                            else:
                                local_ts = merged_ts
                    except YandexDiskAuthError as exc:
                        return YandexSyncResult(
                            status="auth_required",
                            pulled=pulled,
                            pushed=pushed,
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                    except (YandexDiskError, ValueError, UnicodeDecodeError) as exc:
                        logger.warning(
                            "Ошибка обработки %s с Яндекс Диска: %s",
                            TOMBSTONES_FILENAME,
                            exc,
                        )
                        errors.append(f"{TOMBSTONES_FILENAME}: {exc}")
                        ts_error = True

            # Нормализуем локальный yandex_tombstones.json перед выгрузкой (CRLF -> LF, сортировка ключей)
            if not ts_error and local_ts_exists and local_ts_md5 != remote_ts_md5:
                with self._local_io_lock:
                    fresh_local_ts = tombstone_store.load()
                    fresh_ts_bytes = (
                        tombstone_store.path.read_bytes()
                        if tombstone_store.path.is_file()
                        else None
                    )
                    canonical_ts = merge_tombstones(fresh_local_ts, remote_ts_parsed)
                    canonical_ts_bytes = _serialize_json_bytes(canonical_ts)
                    if fresh_ts_bytes != canonical_ts_bytes:
                        _atomic_write_bytes(tombstone_store.path, canonical_ts_bytes)
                    local_ts = canonical_ts
                    local_ts_bytes = canonical_ts_bytes
                    local_ts_md5 = _md5_bytes(canonical_ts_bytes)

            has_any_tombstones = bool(
                local_ts["queue_deleted"] or local_ts["playlists_deleted"]
            )
            if not ts_error and local_ts_exists and local_ts_md5 != remote_ts_md5:
                if has_any_tombstones or remote_ts_info is not None:
                    try:
                        payload_ts = local_ts_bytes or tombstone_store.path.read_bytes()
                        self._upload_app_file(
                            http_client,
                            tokens.access_token,
                            TOMBSTONES_FILENAME,
                            payload_ts,
                        )
                        uploaded_ts_md5 = _md5_bytes(payload_ts)
                        remote_ts_md5 = uploaded_ts_md5
                        local_ts_md5 = uploaded_ts_md5
                        tombstones_pushed = True
                    except YandexDiskAuthError as exc:
                        return YandexSyncResult(
                            status="auth_required",
                            pulled=pulled,
                            pushed=pushed,
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                    except YandexDiskError as exc:
                        logger.warning("Ошибка выгрузки %s: %s", TOMBSTONES_FILENAME, exc)
                        errors.append(f"{TOMBSTONES_FILENAME}: {exc}")
                        ts_error = True

            if not ts_error:
                new_files_state[TOMBSTONES_FILENAME] = {
                    "local_md5": local_ts_md5,
                    "remote_md5": remote_ts_md5,
                }

            # Шаг 5: синхронизация history.json, queue.json, playlists.json
            for filename in SYNC_FILENAMES:
                local_path = config.data_dir / filename
                local_exists = local_path.is_file()
                local_md5 = _md5_file(local_path) if local_exists else None
                remote_info = remote_items.get(filename)
                remote_md5 = remote_info.get("md5") if remote_info else None
                prev_entry = prev_files.get(filename) or {}
                prev_remote_md5 = prev_entry.get("remote_md5")

                # При совпадении md5 и отсутствии новых tombstones делаем 0 HTTP-запросов
                need_tombstone_apply = tombstones_pulled and filename in {
                    "queue.json",
                    "playlists.json",
                }
                if local_md5 == remote_md5 and not need_tombstone_apply:
                    new_files_state[filename] = {
                        "local_md5": local_md5,
                        "remote_md5": remote_md5,
                    }
                    continue

                file_failed = False
                need_pull = remote_info is not None and (
                    not local_exists
                    or remote_md5 is None
                    or remote_md5 != prev_remote_md5
                )

                if need_pull:
                    try:
                        remote_bytes = self._download_app_file(
                            http_client,
                            tokens.access_token,
                            filename,
                        )
                        try:
                            remote_parsed = json.loads(remote_bytes.decode("utf-8"))
                        except (ValueError, UnicodeDecodeError) as exc:
                            raise ValueError(f"повреждённый JSON ({exc})") from exc
                        if not _validate_remote_json_structure(filename, remote_parsed):
                            raise ValueError("некорректная структура JSON")
                    except YandexDiskAuthError as exc:
                        return YandexSyncResult(
                            status="auth_required",
                            pulled=pulled,
                            pushed=pushed,
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                    except (YandexDiskError, ValueError) as exc:
                        logger.warning(
                            "Не удалось безопасно обработать %s с Яндекс Диска (локальный файл сохранён): %s",
                            filename,
                            exc,
                        )
                        errors.append(f"{filename}: {exc}")
                        file_failed = True

                    if not file_failed:
                        try:
                            merged_md5, sem_changed = self._merge_and_write_local(
                                local_path=local_path,
                                filename=filename,
                                remote_parsed=remote_parsed,
                                tombstone_store=tombstone_store,
                                remote_ts_parsed=remote_ts_parsed,
                            )
                            local_exists = True
                            local_md5 = merged_md5
                            if sem_changed:
                                pulled.append(filename)
                        except (OSError, ValueError) as exc:
                            logger.warning(
                                "Локальный файл %s не удалось объединить с облачной копией: %s",
                                filename,
                                exc,
                            )
                            errors.append(f"{filename}: ошибка чтения локального файла ({exc})")
                            file_failed = True
                elif local_exists:
                    # Нормализуем локальный файл (CRLF -> LF, порядок ключей, свежие tombstones) перед выгрузкой
                    try:
                        merged_md5, sem_changed = self._merge_and_write_local(
                            local_path=local_path,
                            filename=filename,
                            remote_parsed=None,
                            tombstone_store=tombstone_store,
                            remote_ts_parsed=remote_ts_parsed,
                        )
                        local_md5 = merged_md5
                        if need_tombstone_apply and sem_changed:
                            pulled.append(filename)
                    except (OSError, ValueError) as exc:
                        logger.warning(
                            "Не удалось нормализовать локальный %s перед синхронизацией: %s",
                            filename,
                            exc,
                        )
                        errors.append(f"{filename}: {exc}")
                        file_failed = True

                # Выгрузка на Диск, если локальный файл есть и его md5 отличается от облачного
                if not file_failed and local_exists and local_md5 != remote_md5:
                    try:
                        upload_bytes = local_path.read_bytes()
                        self._upload_app_file(
                            http_client,
                            tokens.access_token,
                            filename,
                            upload_bytes,
                        )
                        uploaded_md5 = _md5_bytes(upload_bytes)
                        remote_md5 = uploaded_md5
                        local_md5 = uploaded_md5
                        pushed.append(filename)
                    except YandexDiskAuthError as exc:
                        return YandexSyncResult(
                            status="auth_required",
                            pulled=pulled,
                            pushed=pushed,
                            login=tokens.login,
                            synced_at=sync_state.get("last_synced_at"),
                            message=str(exc),
                        )
                    except (YandexDiskError, OSError) as exc:
                        logger.warning("Ошибка выгрузки %s на Яндекс Диск: %s", filename, exc)
                        errors.append(f"{filename}: {exc}")
                        file_failed = True

                if not file_failed:
                    new_files_state[filename] = {
                        "local_md5": local_md5,
                        "remote_md5": remote_md5,
                    }

            now_iso = _utc_now_iso()
            synced_at = sync_state.get("last_synced_at") if errors else now_iso
            self.save_sync_state(
                config.profile_dir,
                {
                    "files": new_files_state,
                    "last_synced_at": synced_at,
                },
            )

            if errors:
                return YandexSyncResult(
                    status="error",
                    pulled=pulled,
                    pushed=pushed,
                    login=tokens.login,
                    synced_at=synced_at,
                    message=f"Ошибка синхронизации с Яндекс Диском: {'; '.join(errors)}",
                )

            if pulled or pushed or tombstones_pulled or tombstones_pushed:
                parts: list[str] = []
                if pulled:
                    parts.append(f"получено: {len(pulled)}")
                if pushed:
                    parts.append(f"отправлено: {len(pushed)}")
                suffix = f" ({', '.join(parts)})" if parts else ""
                return YandexSyncResult(
                    status="synced",
                    pulled=pulled,
                    pushed=pushed,
                    login=tokens.login,
                    synced_at=now_iso,
                    message=f"База синхронизирована с Яндекс Диском{suffix}",
                )

            return YandexSyncResult(
                status="noop",
                pulled=[],
                pushed=[],
                login=tokens.login,
                synced_at=now_iso,
                message="База уже актуальна",
            )

    def _merge_and_write_local(
        self,
        *,
        local_path: Path,
        filename: str,
        remote_parsed: Any,
        tombstone_store: TombstoneStore,
        remote_ts_parsed: dict[str, Any] | None,
    ) -> tuple[str, bool]:
        """Атомарно сливает и нормализует локальный файл с защитой от параллельных правок UI."""
        with self._local_io_lock:
            for _attempt in range(3):
                fresh_exists = local_path.is_file()
                fresh_bytes = local_path.read_bytes() if fresh_exists else None
                fresh_md5 = _md5_bytes(fresh_bytes) if fresh_bytes is not None else None
                if fresh_bytes is not None:
                    text = fresh_bytes.decode("utf-8").strip()
                    fresh_parsed = json.loads(text) if text else {}
                else:
                    fresh_parsed = None

                active_ts = merge_tombstones(tombstone_store.load(), remote_ts_parsed)
                merged = self._merge_file_payload(
                    filename,
                    fresh_parsed,
                    remote_parsed,
                    active_ts,
                )
                merged_bytes = _serialize_json_bytes(merged)
                merged_md5 = _md5_bytes(merged_bytes)
                sem_changed = (not fresh_exists) or (merged != fresh_parsed)
                bytes_changed = (not fresh_exists) or (merged_bytes != fresh_bytes)

                # Если файл изменился параллельной правкой (например, из webapp.py) во время слияния - пересливаем!
                current_md5 = _md5_file(local_path) if local_path.is_file() else None
                if current_md5 != fresh_md5 and _attempt < 2:
                    continue

                if bytes_changed:
                    _atomic_write_bytes(local_path, merged_bytes)
                return (merged_md5, sem_changed)

            # Фолбэк недостижим, но гарантирует явный возврат
            final_bytes = local_path.read_bytes()
            return (_md5_bytes(final_bytes), False)

    @staticmethod
    def _merge_file_payload(
        filename: str,
        local_parsed: Any,
        remote_parsed: Any,
        tombstones: dict[str, dict[str, str]],
    ) -> Any:
        if filename == "history.json":
            return merge_history_payloads(local_parsed, remote_parsed)
        if filename == "queue.json":
            return merge_queue_payloads(
                local_parsed,
                remote_parsed,
                tombstones.get("queue_deleted"),
            )
        if filename == "playlists.json":
            return merge_playlists_payloads(
                local_parsed,
                remote_parsed,
                tombstones.get("playlists_deleted"),
            )
        return remote_parsed if remote_parsed is not None else local_parsed
