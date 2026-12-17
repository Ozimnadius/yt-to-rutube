"""Прямой HTTP API загрузчик Студии RUTUBE (httpx + TUS 1.0.0) и гибридный фасад."""

from __future__ import annotations

import base64
import hashlib
import inspect
import json
import logging
import mimetypes
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator
from urllib.parse import urljoin

import httpx

from yt2rutube.config import AppConfig, get_writable_categories_path
from yt2rutube.downloader import DownloadedVideo, truncate_text
from yt2rutube.uploader import (
    API_COOKIES_FILENAME,
    AuthRequiredError,
    RutubeUploader,
    UploadError,
    UploadResult,
    save_cookies_file,
)


logger = logging.getLogger(__name__)

STUDIO_ORIGIN = "https://studio.rutube.ru"
API_BASE_URL = "https://studio.rutube.ru/api"
PANGOLIN_STUDIO_URL = "https://studio.rutube.ru/pangolin/api/studio"
TOKEN_REFRESH_URL = f"{STUDIO_ORIGIN}/multipass/api/v3/accounts/token/"
UPLOAD_BASE_URL = "https://u.rutube.ru"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_AUTH_URL_MARKERS = ("/login", "/auth", "pass.rutube", "id.rutube", "oauth")
_CAPTCHA_TEXT_MARKERS = (
    "smartcaptcha",
    "recaptcha",
    "hcaptcha",
    "я не робот",
    "проверка безопасности",
    "подтвердите, что вы не робот",
    "qrator",
)
_CAPTCHA_SCAN_CHARS = 65_536
_PLAYLIST_ID_RE = re.compile(r"/(?:plst|playlist)/(\d+)")
_VIDEO_ID_RE = re.compile(
    r"(?:/video/(?:private/)?|/play/embed/)([0-9a-fA-F]{32})(?:/|\?|#|$)"
)
_RAW_VIDEO_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_TUS_RETRYABLE_STATUSES = {408, 409, 423, 429, 500, 502, 503, 504}
_DEFAULT_CATEGORY_ID = 13  # Категория «Разное» на RUTUBE
_CHUNK_WRITE_TIMEOUT_SEC = 120.0
_DEFAULT_STREAM_BUFFER_SIZE = 512 * 1024
_DEFAULT_PROGRESS_INTERVAL_SEC = 1.5
_PLAYLIST_ATTACH_RETRIES = 3

# Коды action_reason из справочника GET /api/action_reason/ и бандлов Студии (3030, 9597)
_DELETED_ACTION_REASON_IDS = frozenset({3, 10, 11, 123, 124})
_DELETED_ACTION_REASON_NAMES = frozenset(
    {
        "user_deleted_video",
        "default_deleted_video",
        "default_does_not_exists_video",
        "catch_up_deleted_video",
        "ragnarok_deleted_video",
    }
)
_DRAFT_ACTION_REASON_IDS = frozenset({12, 107})
_DRAFT_ACTION_REASON_NAMES = frozenset({"default_hidden_video", "draft_video"})
_PROCESSING_ACTION_REASON_IDS = frozenset({5, 15, 16})
_PROCESSING_ACTION_REASON_NAMES = frozenset(
    {"new_video", "converting_video", "downloading_video"}
)
_MODERATION_ACTION_REASON_IDS = frozenset({32, 33, 34, 90})
_MODERATION_ACTION_REASON_NAMES = frozenset(
    {"moderation", "checking rules", "checking_rules", "illegal_check", "ugc_rkn_waiting"}
)
_UPLOAD_ERROR_ACTION_REASON_IDS = frozenset({6, 22})
_UPLOAD_ERROR_ACTION_REASON_NAMES = frozenset(
    {"error_upload_video", "recording_video_error"}
)
_PROGRESS_ERROR_LABELS: dict[str, str] = {
    "invalid file": "Неподдерживаемый или повреждённый видеофайл",
    "file rejected": "Файл отклонён при обработке (ограничения длительности или формата)",
    "too big file": "Превышен допустимый размер файла",
    "convert error": "Ошибка конвертации видео на сервере RUTUBE",
    "session expired": "Истекла сессия загрузки видео",
    "too much requests": "Слишком много запросов к серверу обработки RUTUBE",
    "bad request": "Некорректный запрос при обработке видео",
}


@dataclass
class RutubeVideoStatus:
    """Текущее состояние видео на сервере RUTUBE."""

    video_id: str
    status: str  # "processing" | "moderation" | "published" | "rejected" | "deleted" | "draft" | "unknown"
    progress_pct: float | None = None
    reason_text: str | None = None
    rutube_url: str | None = None


class RutubeApiError(UploadError):
    """Ошибка протокола или сети HTTP API Студии RUTUBE (допускает откат на браузер в режиме auto)."""


class RutubePostPublishError(UploadError):
    """Ошибка на постпубликационном шаге (видео уже опубликовано, повторную заливку выполнять нельзя)."""


def _encode_tus_metadata(metadata: dict[str, str]) -> str:
    """Кодирует словарь метаданных в заголовок Upload-Metadata по стандарту TUS 1.0.0."""
    parts: list[str] = []
    for key, value in metadata.items():
        if value is None:
            continue
        encoded_val = base64.b64encode(str(value).encode("utf-8")).decode("ascii")
        parts.append(f"{key} {encoded_val}")
    return ",".join(parts)


def _compute_file_fingerprint(video_path: Path) -> str:
    """Потоково вычисляет отпечаток видеофайла аналогично SPA Студии RUTUBE."""
    stat = video_path.stat()
    size = stat.st_size
    mtime_ms = int(stat.st_mtime * 1000)
    slice_size = 1024 * 1024

    def _sha256_prefix(data: bytes) -> str:
        return hashlib.sha256(data).hexdigest()[:4]

    with video_path.open("rb") as fh:
        head_data = fh.read(slice_size)
        head_hash = _sha256_prefix(head_data)

        tail_offset = max(0, size - slice_size)
        fh.seek(tail_offset)
        tail_data = fh.read(slice_size)
        tail_hash = _sha256_prefix(tail_data)

        mid_hash = ""
        if size > 3 * slice_size:
            mid_offset = (size // 2) - (slice_size // 2)
            fh.seek(max(0, mid_offset))
            mid_data = fh.read(slice_size)
            mid_hash = _sha256_prefix(mid_data)

    raw_sig = f"{size}|{mtime_ms}|{head_hash}|{tail_hash}|{mid_hash}"
    return hashlib.sha256(raw_sig.encode("utf-8")).hexdigest()[:20]


def _extract_playlist_id(playlist_url: str | None) -> int | None:
    """Извлекает числовой ID плейлиста из URL вида /plst/<id> или /playlist/<id>."""
    if not playlist_url:
        return None
    match = _PLAYLIST_ID_RE.search(playlist_url)
    if not match:
        return None
    return int(match.group(1))


def extract_rutube_video_id(rutube_url: str | None) -> str | None:
    """Извлекает 32-символьный hex video_id из ссылки RUTUBE (/video/<id>/, /video/private/<id>/ и т. п.)."""
    cleaned = (rutube_url or "").strip()
    if not cleaned:
        return None
    if _RAW_VIDEO_ID_RE.match(cleaned):
        return cleaned.lower()
    match = _VIDEO_ID_RE.search(cleaned)
    if not match:
        return None
    return match.group(1).lower()


def _normalize_progress_pct(raw_val: Any) -> float | None:
    if raw_val is None or isinstance(raw_val, bool):
        return None
    try:
        num = float(raw_val)
    except (TypeError, ValueError):
        return None
    pct = num * 100.0 if num <= 1.0 else num
    return round(max(0.0, min(100.0, pct)), 1)


def _format_progress_error(raw_error: str, rejection_text: str | None = None) -> str:
    if rejection_text:
        return rejection_text
    cleaned = (raw_error or "").strip()
    if not cleaned:
        return "Ошибка обработки видео на сервере RUTUBE"
    mapped = _PROGRESS_ERROR_LABELS.get(cleaned.lower())
    if mapped:
        return mapped
    return f"Ошибка обработки видео на RUTUBE: {cleaned}"


def _parse_action_reason(action_reason: Any) -> tuple[int | None, str, str]:
    if not isinstance(action_reason, dict):
        return None, "", ""
    raw_id = action_reason.get("id")
    ar_id: int | None = None
    if raw_id is not None and not isinstance(raw_id, bool):
        try:
            ar_id = int(raw_id)
        except (TypeError, ValueError):
            ar_id = None
    ar_name = str(action_reason.get("name") or "").strip().lower()
    ar_displayed = str(action_reason.get("displayed_name") or "").strip()
    return ar_id, ar_name, ar_displayed


def classify_rutube_video_status(
    video_id: str,
    *,
    action_reason: Any = None,
    progress: Any = None,
    is_deleted: bool | None = None,
    is_hidden: bool | None = None,
    rejection: Any = None,
    displayed_status: Any = None,
    rutube_url: str | None = None,
) -> RutubeVideoStatus:
    """Классифицирует статус видео по правилам Студии RUTUBE (бандлы 3030/9597 и /api/action_reason/).

    Учитывает особенности бэкенда RUTUBE:
    - во время обработки (id=15 converting_video) и модерации (id=32 moderation) API отдаёт is_deleted=True;
    - при action_reason id=32 (moderation) поле rejection.rejection_reason_text содержит штатную подсказку
      о сроке проверки, а не причину отклонения;
    - реальное удаление отличается кодами user_deleted_video (3), default_deleted_video (10),
      default_does_not_exists_video (11), catch_up_deleted_video (123), ragnarok_deleted_video (124) или HTTP 404.
    """
    vid = extract_rutube_video_id(video_id) or (video_id or "").strip().lower()
    url = (rutube_url or "").strip() or (f"https://rutube.ru/video/{vid}/" if vid else None)

    ar_id, ar_name, ar_displayed = _parse_action_reason(action_reason)
    rej_text = ""
    if isinstance(rejection, dict):
        rej_text = str(rejection.get("rejection_reason_text") or "").strip()
    disp_code = ""
    if isinstance(displayed_status, dict):
        disp_code = str(displayed_status.get("code") or "").strip().lower()

    is_published_reason = ar_id == 0 or ar_name == "video_published"
    is_processing_reason = (
        ar_id in _PROCESSING_ACTION_REASON_IDS or ar_name in _PROCESSING_ACTION_REASON_NAMES
    )
    is_moderation_reason = (
        ar_id in _MODERATION_ACTION_REASON_IDS or ar_name in _MODERATION_ACTION_REASON_NAMES
    )
    is_no_reason = ar_id is None and not ar_name

    # 1. Терминальные коды удаления и черновика имеют приоритет даже над оставшимся объектом progress
    if ar_id in _DELETED_ACTION_REASON_IDS or ar_name in _DELETED_ACTION_REASON_NAMES:
        return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=url)

    if ar_id in _DRAFT_ACTION_REASON_IDS or ar_name in _DRAFT_ACTION_REASON_NAMES:
        return RutubeVideoStatus(video_id=vid, status="draft", rutube_url=url)

    # 2. Активный объект progress учитываем только пока видео в обработке/модерации или без action_reason
    # (не перебиваем им опубликованные и терминально отклонённые видео)
    if isinstance(progress, dict) and progress and (
        is_no_reason or is_processing_reason or is_moderation_reason
    ):
        p_state = str(progress.get("state") or "").strip().lower()
        if p_state == "error":
            raw_err = str(progress.get("error") or "").strip()
            return RutubeVideoStatus(
                video_id=vid,
                status="rejected",
                progress_pct=None,
                reason_text=_format_progress_error(raw_err, rej_text or None),
                rutube_url=url,
            )
        if p_state == "done" and is_moderation_reason:
            return RutubeVideoStatus(
                video_id=vid,
                status="moderation",
                progress_pct=None,
                reason_text=None,
                rutube_url=url,
            )
        if p_state == "done":
            return RutubeVideoStatus(
                video_id=vid,
                status="processing",
                progress_pct=100.0,
                reason_text=None,
                rutube_url=url,
            )
        if p_state:
            pct = _normalize_progress_pct(progress.get("progress"))
            return RutubeVideoStatus(
                video_id=vid,
                status="processing",
                progress_pct=0.0 if pct is None else pct,
                reason_text=None,
                rutube_url=url,
            )

    # 3. Классификация по action_reason: обработка -> модерация -> публикация -> ошибка/отклонение
    if is_processing_reason:
        return RutubeVideoStatus(video_id=vid, status="processing", progress_pct=None, rutube_url=url)

    if is_moderation_reason:
        return RutubeVideoStatus(video_id=vid, status="moderation", progress_pct=None, rutube_url=url)

    if is_published_reason:
        if is_hidden is True:
            return RutubeVideoStatus(video_id=vid, status="draft", rutube_url=url)
        if is_deleted is True:
            return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=url)
        return RutubeVideoStatus(video_id=vid, status="published", rutube_url=url)

    prog_err = ""
    if isinstance(progress, dict) and str(progress.get("state") or "").strip().lower() == "error":
        prog_err = str(progress.get("error") or "").strip()

    if ar_id in _UPLOAD_ERROR_ACTION_REASON_IDS or ar_name in _UPLOAD_ERROR_ACTION_REASON_NAMES:
        reason = (
            rej_text
            or (_format_progress_error(prog_err) if prog_err else "")
            or ar_displayed
            or "Ошибка загрузки или обработки видео на RUTUBE"
        )
        return RutubeVideoStatus(video_id=vid, status="rejected", reason_text=reason, rutube_url=url)

    if ar_id is not None or ar_name:
        raw_name = str(action_reason.get("name") or "").strip() if isinstance(action_reason, dict) else ""
        reason = (
            rej_text
            or (_format_progress_error(prog_err) if prog_err else "")
            or ar_displayed
            or raw_name
            or "Видео отклонено модерацией RUTUBE"
        )
        return RutubeVideoStatus(video_id=vid, status="rejected", reason_text=reason, rutube_url=url)

    # 3. Запасной разбор без action_reason (например, по displayed_status или флагам)
    if disp_code in {"loading", "processing", "converting"}:
        return RutubeVideoStatus(video_id=vid, status="processing", rutube_url=url)
    if disp_code == "moderation":
        return RutubeVideoStatus(video_id=vid, status="moderation", rutube_url=url)
    if disp_code in {"rejected", "error"} or rej_text:
        return RutubeVideoStatus(
            video_id=vid,
            status="rejected",
            reason_text=rej_text or "Видео отклонено модерацией RUTUBE",
            rutube_url=url,
        )
    if is_deleted is True:
        return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=url)
    if is_hidden is True:
        return RutubeVideoStatus(video_id=vid, status="draft", rutube_url=url)
    if is_deleted is False and is_hidden is False:
        return RutubeVideoStatus(video_id=vid, status="published", rutube_url=url)

    return RutubeVideoStatus(video_id=vid, status="unknown", rutube_url=url)


def _all_series_numbered(videos: list[dict[str, Any]]) -> bool:
    """Проверяет, что у всех видео в списке заданы положительные номера сезона и серии."""
    return bool(videos) and all(
        isinstance(v.get("season"), int)
        and v["season"] > 0
        and isinstance(v.get("episode"), int)
        and v["episode"] > 0
        for v in videos
    )


def _remove_cookie_domain_variants(
    jar: Any,
    name: str,
    domain: str,
    path: str,
) -> None:
    """Удаляет из CookieJar конфликтующие записи с ведущей точкой и без неё для (name, path)."""
    bare = domain.lstrip(".").lower()
    variants = {domain.lower(), bare, f".{bare}"}
    to_clear: list[tuple[str, str, str]] = []
    for cookie in list(jar):
        c_dom = str(getattr(cookie, "domain", "") or "").lower()
        c_path = str(getattr(cookie, "path", "/") or "/")
        if cookie.name == name and c_path == path and c_dom in variants:
            to_clear.append((cookie.domain, cookie.path, cookie.name))
    for c_dom, c_path, c_name in to_clear:
        try:
            jar.clear(c_dom, c_path, c_name)
        except KeyError:
            pass


def _is_html_response(response: httpx.Response) -> bool:
    content_type = (response.headers.get("content-type") or "").lower()
    if "html" in content_type:
        return True
    if "json" not in content_type:
        snippet = response.text[:512].lstrip().lower()
        if snippet.startswith("<!doctype html") or snippet.startswith("<html"):
            return True
    return False


class RutubeApiUploader:
    """Прямой клиент HTTP API Студии RUTUBE с потоковой TUS-загрузкой и автообновлением кук."""

    def __init__(
        self,
        config: AppConfig,
        browser_uploader: Any | None = None,
        transport: httpx.BaseTransport | None = None,
        chunk_size: int = 8 * 1024 * 1024,
        max_chunk_retries: int = 3,
        retry_backoff_sec: float = 1.0,
        stream_buffer_size: int = _DEFAULT_STREAM_BUFFER_SIZE,
        progress_interval_sec: float = _DEFAULT_PROGRESS_INTERVAL_SEC,
    ) -> None:
        self.config = config
        self._browser_uploader = browser_uploader
        self._transport = transport
        self.chunk_size = max(1, int(chunk_size))
        self.stream_buffer_size = max(1, int(stream_buffer_size))
        self.progress_interval_sec = max(0.0, float(progress_interval_sec))
        self.max_chunk_retries = max(0, int(max_chunk_retries))
        self.retry_backoff_sec = max(0.0, float(retry_backoff_sec))

        self.cookies_path = self.config.profile_dir / API_COOKIES_FILENAME
        self._cookies_list: list[dict[str, Any]] = []
        self._csrf_token: str = ""
        self._tried_cookie_export: bool = False
        self._client: httpx.Client | None = None
        self._tus_client: httpx.Client | None = None

        self._user_id: int | None = None
        self._user_name: str | None = None
        self._category_name_to_id: dict[str, int] = {}
        self._categories_list: list[str] = []

    def close(self) -> None:
        """Закрывает внутренние HTTP-клиенты и сбрасывает кэш сессии."""
        if self._client is not None:
            self._client.close()
            self._client = None
        if self._tus_client is not None:
            self._tus_client.close()
            self._tus_client = None
        self._user_id = None
        self._user_name = None
        self._tried_cookie_export = False
        self._category_name_to_id = {}
        self._categories_list = []

    def __enter__(self) -> "RutubeApiUploader":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()

    def _has_browser_profile_data(self) -> bool:
        """Проверяет, есть ли в .profile/ реальные файлы профиля Chrome помимо api_cookies.json."""
        if not self.config.profile_dir.is_dir():
            return False
        for entry in self.config.profile_dir.iterdir():
            if entry.name != API_COOKIES_FILENAME and not entry.name.startswith(f".{API_COOKIES_FILENAME}"):
                return True
        return False

    def _read_cookies_from_disk(self) -> list[dict[str, Any]]:
        if not self.cookies_path.is_file():
            return []
        try:
            raw = self.cookies_path.read_text(encoding="utf-8").strip()
            if not raw:
                return []
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                return [dict(c) for c in parsed if isinstance(c, dict) and c.get("name")]
        except (OSError, ValueError) as exc:
            logger.warning("Не удалось прочитать файл кук %s: %s", self.cookies_path, exc)
        return []

    def _ensure_cookies_loaded(self) -> list[dict[str, Any]]:
        cookies = self._read_cookies_from_disk()
        if not cookies and not self._tried_cookie_export and self._has_browser_profile_data():
            self._tried_cookie_export = True
            browser = self._browser_uploader or RutubeUploader(self.config)
            export_fn = getattr(browser, "export_cookies", None)
            if callable(export_fn):
                try:
                    exported = export_fn()
                    if isinstance(exported, list):
                        cookies = [dict(c) for c in exported if isinstance(c, dict) and c.get("name")]
                except Exception as exc:
                    logger.warning("Автоэкспорт кук из профиля браузера не удался: %s", exc)
        self._cookies_list = cookies
        return cookies

    def _resolve_csrf_token(self, cookies: list[dict[str, Any]]) -> str:
        """Находит csrftoken с приоритетом домена studio.rutube.ru или генерирует новый."""
        preferred_domains = ("studio.rutube.ru", ".rutube.ru", "rutube.ru")
        for dom in preferred_domains:
            for item in cookies:
                if item.get("name") == "csrftoken" and str(item.get("domain") or "").lower() == dom:
                    val = str(item.get("value") or "").strip()
                    if val:
                        return val
        for item in cookies:
            if item.get("name") == "csrftoken":
                val = str(item.get("value") or "").strip()
                if val:
                    return val
        return uuid.uuid4().hex

    def _build_client(self) -> httpx.Client:
        cookies = self._ensure_cookies_loaded()
        self._csrf_token = self._resolve_csrf_token(cookies)

        jar = httpx.Cookies()
        has_studio_csrf = False
        for item in cookies:
            name = str(item.get("name") or "")
            value = str(item.get("value") or "")
            domain = str(item.get("domain") or "")
            path = str(item.get("path") or "/")
            if not name:
                continue
            if name == "csrftoken" and domain.lower() == "studio.rutube.ru":
                has_studio_csrf = True
            jar.set(name, value, domain=domain, path=path)

        if not has_studio_csrf and self._csrf_token:
            jar.set("csrftoken", self._csrf_token, domain="studio.rutube.ru", path="/")

        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Accept": "application/json, text/plain, */*",
            "Origin": STUDIO_ORIGIN,
            "Referer": f"{STUDIO_ORIGIN}/",
            "X-CSRFToken": self._csrf_token,
        }
        timeout = httpx.Timeout(connect=15.0, read=60.0, write=60.0, pool=15.0)
        client_kwargs: dict[str, Any] = {
            "cookies": jar,
            "headers": headers,
            "follow_redirects": True,
            "timeout": timeout,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        elif self.config.proxy:
            client_kwargs["proxy"] = self.config.proxy
        return httpx.Client(**client_kwargs)

    def _get_client(self) -> httpx.Client:
        if self._client is None:
            self._client = self._build_client()
        return self._client

    def _build_tus_client(self) -> httpx.Client:
        """Создаёт отдельный HTTP-клиент для u.rutube.ru без кук studio.rutube.ru и без X-CSRFToken."""
        headers = {
            "User-Agent": DEFAULT_USER_AGENT,
            "Origin": STUDIO_ORIGIN,
            "Referer": f"{STUDIO_ORIGIN}/",
        }
        read_timeout = max(300.0, self.config.upload_timeout_ms / 1000.0)
        timeout = httpx.Timeout(
            connect=20.0,
            write=_CHUNK_WRITE_TIMEOUT_SEC,
            read=read_timeout,
            pool=20.0,
        )
        client_kwargs: dict[str, Any] = {
            "headers": headers,
            "follow_redirects": False,
            "timeout": timeout,
        }
        if self._transport is not None:
            client_kwargs["transport"] = self._transport
        elif self.config.proxy:
            client_kwargs["proxy"] = self.config.proxy
        return httpx.Client(**client_kwargs)

    def _get_tus_client(self) -> httpx.Client:
        if self._tus_client is None:
            self._tus_client = self._build_tus_client()
        return self._tus_client

    def _has_refresh_token(self) -> bool:
        for item in self._cookies_list:
            if item.get("name") == "refreshToken" and str(item.get("value") or "").strip():
                return True
        if self._client is not None:
            for cookie in self._client.cookies.jar:
                if cookie.name == "refreshToken" and str(cookie.value or "").strip():
                    return True
        return False

    def _sync_response_cookies(self, response: httpx.Response) -> None:
        """Синхронизирует Set-Cookie из цепочки редиректов и ответа в CookieJar и api_cookies.json."""
        chain = [*list(getattr(response, "history", []) or []), response]
        indexed: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in self._cookies_list:
            key = (
                str(item.get("name") or ""),
                str(item.get("domain") or "").lower(),
                str(item.get("path") or "/"),
            )
            indexed[key] = dict(item)

        changed = False
        for resp in chain:
            if not (200 <= resp.status_code < 400):
                continue
            if not resp.headers.get_list("set-cookie"):
                continue

            req_host = (resp.url.host or "studio.rutube.ru").lower()
            for cookie in resp.cookies.jar:
                dom = (cookie.domain or req_host).lower()
                path = cookie.path or "/"
                bare_dom = dom.lstrip(".")
                # http.cookiejar добавляет ведущую точку к явному Domain=studio.rutube.ru;
                # нормализуем хостовый домен и удаляем конфликтующие дубли в CookieJar
                if (cookie.name, bare_dom, path) in indexed and bare_dom == req_host:
                    target_dom = bare_dom
                elif (cookie.name, dom, path) in indexed:
                    target_dom = dom
                elif (cookie.name, bare_dom, path) in indexed:
                    target_dom = bare_dom
                elif bare_dom == req_host:
                    target_dom = req_host
                else:
                    target_dom = dom

                key = (cookie.name, target_dom, path)
                existing = indexed.get(key, {})
                rest = getattr(cookie, "_rest", {}) or {}
                http_only = any(str(k).lower() == "httponly" for k in rest) or bool(existing.get("httpOnly"))
                updated_entry: dict[str, Any] = {
                    "name": cookie.name,
                    "value": cookie.value if cookie.value is not None else "",
                    "domain": target_dom,
                    "path": path,
                    "expires": float(cookie.expires) if cookie.expires is not None else existing.get("expires", -1),
                    "httpOnly": http_only,
                    "secure": bool(cookie.secure) or bool(existing.get("secure")),
                }
                if existing.get("sameSite"):
                    updated_entry["sameSite"] = existing["sameSite"]
                # Удаляем возможный дубль с другим вариантом ведущей точки в словаре
                alt_dom = f".{bare_dom}" if target_dom == bare_dom else bare_dom
                if alt_dom != target_dom:
                    indexed.pop((cookie.name, alt_dom, path), None)
                indexed[key] = updated_entry
                changed = True

                if self._client is not None and cookie.value is not None:
                    _remove_cookie_domain_variants(self._client.cookies.jar, cookie.name, target_dom, path)
                    self._client.cookies.set(cookie.name, cookie.value, domain=target_dom, path=path)

                if cookie.name == "csrftoken" and cookie.value:
                    self._csrf_token = cookie.value
                    if self._client is not None:
                        self._client.headers["X-CSRFToken"] = cookie.value

        if changed:
            self._cookies_list = list(indexed.values())
            save_cookies_file(self.cookies_path, self._cookies_list)

    def _refresh_jwt_token(self) -> bool:
        """Пытается однократно обновить JWT через POST /multipass/api/v3/accounts/token/."""
        client = self._get_client()
        if not self._has_refresh_token():
            return False

        headers = {
            "Origin": STUDIO_ORIGIN,
            "Referer": f"{STUDIO_ORIGIN}/",
        }
        if self._csrf_token:
            headers["X-CSRFToken"] = self._csrf_token

        try:
            resp = client.post(TOKEN_REFRESH_URL, headers=headers)
        except httpx.HTTPError as exc:
            logger.warning("Не удалось обновить JWT через multipass: %s", exc)
            return False

        if 200 <= resp.status_code < 300:
            self._sync_response_cookies(resp)
            return True
        return False

    def _check_auth_or_captcha(self, response: httpx.Response) -> None:
        """Определяет протухшую сессию (401/403), редирект на вход или капчу."""
        if response.status_code in (401, 403):
            snippet = response.text[:250].strip()
            logger.warning(
                "Студия RUTUBE отклонила запрос HTTP %d на %s: %s",
                response.status_code,
                response.url,
                snippet,
            )
            raise AuthRequiredError(
                f"Студия RUTUBE отклонила запрос (HTTP {response.status_code}). "
                "Требуется повторный вход в аккаунт."
            )

        final_url = str(response.url).lower()
        if any(marker in final_url for marker in _AUTH_URL_MARKERS):
            raise AuthRequiredError(
                f"Студия RUTUBE перенаправила на страницу входа ({response.url}). "
                "Откройте окно входа в RUTUBE."
            )

        content_type = (response.headers.get("content-type") or "").lower()
        if "json" not in content_type:
            body_preview = response.text[:_CAPTCHA_SCAN_CHARS].lower()
            if any(marker in body_preview for marker in _CAPTCHA_TEXT_MARKERS):
                raise AuthRequiredError(
                    "Обнаружена проверка безопасности или капча на RUTUBE. "
                    "Пройдите её вручную через кнопку «Войти»."
                )

    def _send_studio_request(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        extra_headers: dict[str, str] | None = None,
        allow_refresh: bool = True,
    ) -> httpx.Response:
        """Выполняет запрос к API Студии с однократным обновлением JWT на 401."""
        client = self._get_client()
        headers = dict(extra_headers or {})
        if self._csrf_token:
            headers.setdefault("X-CSRFToken", self._csrf_token)

        try:
            response = client.request(
                method=method,
                url=url,
                params=params,
                json=json_body,
                files=files,
                headers=headers or None,
            )
        except httpx.HTTPError as exc:
            raise RutubeApiError(f"Сетевая ошибка при обращении к API RUTUBE ({method} {url}): {exc}") from exc

        if response.status_code == 401 and allow_refresh and self._refresh_jwt_token():
            retry_headers = dict(extra_headers or {})
            if self._csrf_token:
                retry_headers["X-CSRFToken"] = self._csrf_token
            try:
                response = client.request(
                    method=method,
                    url=url,
                    params=params,
                    json=json_body,
                    files=files,
                    headers=retry_headers or None,
                )
            except httpx.HTTPError as exc:
                raise RutubeApiError(
                    f"Сетевая ошибка при повторе запроса после обновления JWT ({method} {url}): {exc}"
                ) from exc

        self._check_auth_or_captcha(response)
        self._sync_response_cookies(response)
        return response

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        files: Any = None,
        extra_headers: dict[str, str] | None = None,
        expected_statuses: tuple[int, ...] = (200, 201, 202, 204),
        allow_refresh: bool = True,
    ) -> Any:
        """Выполняет HTTP-запрос к API Студии, проверяет авторизацию и разбирает JSON."""
        response = self._send_studio_request(
            method,
            url,
            params=params,
            json_body=json_body,
            files=files,
            extra_headers=extra_headers,
            allow_refresh=allow_refresh,
        )

        if response.status_code not in expected_statuses:
            detail = response.text[:400].strip()
            raise RutubeApiError(
                f"API RUTUBE вернул HTTP {response.status_code} на {method} {url}: {detail}"
            )

        if response.status_code == 204 or not response.content:
            return {}

        try:
            return response.json()
        except ValueError as exc:
            preview = response.text[:300].strip()
            raise RutubeApiError(
                f"API RUTUBE вернул невалидный JSON на {method} {url}: {preview}"
            ) from exc

    def check_auth_status(self) -> dict[str, Any]:
        """Тихо проверяет сессию Студии RUTUBE через GET /api/v2/accounts/visitor/?client=vulp."""
        url = f"{API_BASE_URL}/v2/accounts/visitor/"
        try:
            response = self._send_studio_request("GET", url, params={"client": "vulp"})
        except AuthRequiredError as exc:
            return {
                "authorized": False,
                "url": f"{STUDIO_ORIGIN}/login",
                "reason": str(exc),
            }

        if response.status_code != 200:
            detail = response.text[:400].strip()
            raise RutubeApiError(
                f"API RUTUBE вернул HTTP {response.status_code} при проверке сессии: {detail}"
            )

        if _is_html_response(response):
            return {
                "authorized": False,
                "url": str(response.url),
                "reason": (
                    "Студия RUTUBE вернула HTML-страницу вместо JSON профиля "
                    "(вероятно, требуется повторный вход или проверка безопасности)."
                ),
            }

        try:
            data = response.json()
        except ValueError as exc:
            preview = response.text[:300].strip()
            raise RutubeApiError(
                f"API RUTUBE вернул невалидный JSON при проверке сессии: {preview}"
            ) from exc

        if not isinstance(data, dict) or not data.get("id"):
            return {
                "authorized": False,
                "url": f"{STUDIO_ORIGIN}/login",
                "reason": "Сессия Студии RUTUBE не авторизована (отсутствует ID аккаунта).",
            }

        self._user_id = int(data["id"])
        self._user_name = str(data.get("name") or "")
        return {
            "authorized": True,
            "url": f"{STUDIO_ORIGIN}/videos",
            "reason": None,
            "user_id": self._user_id,
            "name": self._user_name,
        }

    def _ensure_user_id(self) -> int:
        if self._user_id is not None:
            return self._user_id
        status = self.check_auth_status()
        if not status.get("authorized") or self._user_id is None:
            raise AuthRequiredError(
                status.get("reason") or "Требуется авторизация в Студии RUTUBE."
            )
        return self._user_id

    def _load_form_options(self, force: bool = False) -> None:
        if not force and self._category_name_to_id:
            return
        url = f"{PANGOLIN_STUDIO_URL}/form/options"
        data = self._request_json("GET", url)
        raw_categories = data.get("categories") if isinstance(data, dict) else None
        if not isinstance(raw_categories, list) or not raw_categories:
            raise RutubeApiError("Справочник категорий Студии RUTUBE вернул пустой список.")

        mapping: dict[str, int] = {}
        names: list[str] = []
        for item in raw_categories:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            cat_id = item.get("id")
            if not name or cat_id is None:
                continue
            try:
                int_id = int(cat_id)
            except (TypeError, ValueError):
                continue
            mapping[name.lower()] = int_id
            names.append(name)

        if not mapping:
            raise RutubeApiError("Не удалось разобрать список категорий из ответа Студии RUTUBE.")

        self._category_name_to_id = mapping
        self._categories_list = list(dict.fromkeys(names))

    def inspect_categories(self) -> list[str]:
        """Считывает список категорий с RUTUBE и сохраняет в categories.json."""
        self._load_form_options(force=True)
        unique_categories = list(self._categories_list)
        target_path = get_writable_categories_path(self.config)
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_text(
            json.dumps(unique_categories, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        self.config.categories_path = target_path
        return unique_categories

    def _resolve_category_id(self, category_name: str) -> int:
        self._load_form_options(force=False)
        clean = (category_name or "").strip().lower()
        if clean in self._category_name_to_id:
            return self._category_name_to_id[clean]
        fallback_clean = (self.config.default_category or "Разное").strip().lower()
        if fallback_clean in self._category_name_to_id:
            return self._category_name_to_id[fallback_clean]
        if "разное" in self._category_name_to_id:
            return self._category_name_to_id["разное"]
        return next(iter(self._category_name_to_id.values()), _DEFAULT_CATEGORY_ID)

    def create_series_playlist(self, title: str, description: str = "") -> str:
        """Создаёт новый плейлист в Студии RUTUBE и возвращает публичную ссылку /plst/<id>."""
        clean_title = truncate_text(title, self.config.title_max_len)
        clean_desc = truncate_text(description or "", 1000)
        payload = {
            "title": clean_title,
            "description": clean_desc,
            "thumbnail_type": "auto",
            "is_hidden": False,
        }
        data = self._request_json(
            "POST",
            f"{API_BASE_URL}/playlist/custom/",
            json_body=payload,
        )
        raw_id = data.get("id") if isinstance(data, dict) else None
        if raw_id is None:
            raise RutubeApiError(
                f"Студия RUTUBE не вернула идентификатор нового плейлиста '{clean_title}'."
            )
        return f"https://rutube.ru/plst/{int(raw_id)}"

    def get_playlist_title(self, playlist_url: str) -> str | None:
        """Читает название пользовательского плейлиста по его URL."""
        playlist_id = _extract_playlist_id(playlist_url)
        if playlist_id is None:
            return None
        info = self._request_json("GET", f"{API_BASE_URL}/playlist/custom/{playlist_id}/")
        if isinstance(info, dict):
            title = str(info.get("title") or "").strip()
            return title or None
        return None

    def _list_playlist_videos(self, playlist_id: int) -> list[dict[str, Any]]:
        """Считывает все страницы видео указанного пользовательского плейлиста."""
        videos: list[dict[str, Any]] = []
        page = 1
        while page <= 50:
            params: dict[str, Any] = {"exclude_already_in": 0}
            if page > 1:
                params["page"] = page
            data = self._request_json(
                "GET",
                f"{API_BASE_URL}/v2/playlist/custom/{playlist_id}/videos/",
                params=params,
            )
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list):
                break
            for item in results:
                if isinstance(item, dict) and str(item.get("id") or "").strip():
                    videos.append(item)
            has_next = bool(data.get("has_next")) if isinstance(data, dict) else False
            if not has_next or not results:
                break
            page += 1
        return videos

    def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
        """Включает режим «Сериал» и проставляет сезон 1, серии 1..N после выхода из модерации."""
        playlist_id = _extract_playlist_id(playlist_url)
        if playlist_id is None:
            return False

        pl_info = self._request_json("GET", f"{API_BASE_URL}/playlist/custom/{playlist_id}/")
        if not isinstance(pl_info, dict):
            raise RutubeApiError("Неожиданный формат ответа при чтении информации о плейлисте.")

        min_expected = max(1, int(expected_videos))
        videos_count = int(pl_info.get("videos_count") or 0)
        if videos_count < min_expected:
            return False

        videos = self._list_playlist_videos(playlist_id)
        if len(videos) < min_expected:
            return False

        already_serial = bool(pl_info.get("serial_content"))
        if already_serial and _all_series_numbered(videos):
            return True

        # Если сериал уже включён и догрузились новые серии, сохраняем существующую нумерацию
        has_existing_numbers = any(
            isinstance(v.get("season"), int)
            and v["season"] > 0
            and isinstance(v.get("episode"), int)
            and v["episode"] > 0
            for v in videos
        )
        if already_serial and has_existing_numbers:
            max_season = max(
                int(v["season"])
                for v in videos
                if isinstance(v.get("season"), int) and v["season"] > 0
            )
            max_ep_in_season = max(
                (
                    int(v["episode"])
                    for v in videos
                    if v.get("season") == max_season
                    and isinstance(v.get("episode"), int)
                    and v["episode"] > 0
                ),
                default=0,
            )
            next_episode = max_ep_in_season
            series_items: list[dict[str, Any]] = []
            for v in videos:
                s_val = v.get("season")
                e_val = v.get("episode")
                if isinstance(s_val, int) and s_val > 0 and isinstance(e_val, int) and e_val > 0:
                    series_items.append({"video_id": str(v["id"]), "season": s_val, "episode": e_val})
                else:
                    next_episode += 1
                    series_items.append(
                        {"video_id": str(v["id"]), "season": max_season, "episode": next_episode}
                    )
        else:
            # Выстраиваем серии от первой загруженной к последней перед первичной нумерацией
            if str(pl_info.get("author_sort_order") or "") != "playlist_add_asc":
                self._request_json(
                    "PATCH",
                    f"{API_BASE_URL}/playlist/custom/{playlist_id}/order/",
                    json_body={"author_sort_order": "playlist_add_asc"},
                )
                videos = self._list_playlist_videos(playlist_id)
                if len(videos) < min_expected:
                    return False

            series_items = [
                {
                    "video_id": str(v["id"]),
                    "season": 1,
                    "episode": idx,
                }
                for idx, v in enumerate(videos, start=1)
            ]

        self._request_json(
            "PATCH",
            f"{API_BASE_URL}/playlist/{playlist_id}/series/",
            json_body={"switch": True, "results": series_items},
        )

        recheck = self._request_json("GET", f"{API_BASE_URL}/playlist/custom/{playlist_id}/")
        if not (isinstance(recheck, dict) and bool(recheck.get("serial_content"))):
            return False
        recheck_videos = self._list_playlist_videos(playlist_id)
        return len(recheck_videos) >= min_expected and _all_series_numbered(recheck_videos)

    def _find_playlist_id_by_title(self, playlist_title: str) -> int | None:
        """Ищет пользовательский плейлист строго по точному названию с обходом всех страниц."""
        clean_target = playlist_title.strip()
        if not clean_target:
            return None
        target_lower = clean_target.lower()
        user_id = self._ensure_user_id()

        page = 1
        while page <= 50:
            params: dict[str, Any] = {
                "allow_owner_empty": 1,
                "limit": 50,
                "include_entity_types": "playlist",
                "query": clean_target,
            }
            if page > 1:
                params["page"] = page
            data = self._request_json(
                "GET",
                f"{API_BASE_URL}/v2/playlist/user/{user_id}/",
                params=params,
            )
            results = data.get("results") if isinstance(data, dict) else None
            if not isinstance(results, list) or not results:
                return None

            for item in results:
                if not isinstance(item, dict):
                    continue
                if str(item.get("title") or "").strip().lower() == target_lower and item.get("id") is not None:
                    return int(item["id"])

            has_next = bool(data.get("has_next")) if isinstance(data, dict) else False
            if not has_next:
                break
            page += 1

        return None

    def _add_video_to_playlist(self, playlist_id: int, video_id: str) -> None:
        """Привязывает загруженное видео к пользовательскому плейлисту."""
        self._request_json(
            "POST",
            f"{API_BASE_URL}/playlist/custom/{playlist_id}/",
            json_body={"video_ids": [video_id]},
        )

    def _attach_video_to_playlist_with_retries(
        self,
        playlist_id: int,
        video_id: str,
        rutube_url: str,
    ) -> None:
        """Привязывает уже опубликованное видео к плейлисту с повторами, без отката на дубль."""
        attempts = max(1, _PLAYLIST_ATTACH_RETRIES)
        last_exc: Exception | None = None
        for attempt in range(1, attempts + 1):
            try:
                self._add_video_to_playlist(playlist_id, video_id)
                return
            except AuthRequiredError:
                raise
            except (RutubeApiError, httpx.HTTPError) as exc:
                last_exc = exc
                if attempt < attempts:
                    logger.warning(
                        "Повтор привязки видео %s к плейлисту %s (%d/%d): %s",
                        video_id,
                        playlist_id,
                        attempt,
                        attempts,
                        exc,
                    )
                    if self.retry_backoff_sec > 0:
                        time.sleep(self.retry_backoff_sec * attempt)

        raise RutubePostPublishError(
            f"Видео уже опубликовано ({rutube_url}), но не удалось привязать его "
            f"к плейлисту {playlist_id} после {attempts} попыток: {last_exc}"
        ) from last_exc

    def _cleanup_unfinished_video(self, video_id: str) -> None:
        """Best-effort удаляет незавершённую заготовку видео до публикации через DELETE /v2/video/<id>/."""
        try:
            self._request_json(
                "DELETE",
                f"{API_BASE_URL}/v2/video/{video_id}/",
                params={"client": "vulp"},
                expected_statuses=(200, 202, 204, 404),
                allow_refresh=False,
            )
            logger.info("Удалена незавершённая заготовка видео %s в Студии RUTUBE.", video_id)
        except Exception as exc:
            logger.warning("Не удалось удалить незавершённую заготовку видео %s: %s", video_id, exc)

    def _tus_head_offset(self, tus_url: str) -> int:
        """Запрашивает текущее смещение Upload-Offset на u.rutube.ru (без кук/CSRF) с повторами."""
        tus_client = self._get_tus_client()
        max_attempts = 1 + self.max_chunk_retries
        last_reason = ""

        for attempt in range(1, max_attempts + 1):
            try:
                tus_client.cookies.clear()
                resp = tus_client.request(
                    "HEAD",
                    tus_url,
                    headers={"Tus-Resumable": "1.0.0"},
                )
            except (httpx.HTTPError, OSError) as exc:
                last_reason = f"Сетевая ошибка при TUS HEAD {tus_url}: {exc}"
            else:
                if 200 <= resp.status_code < 300:
                    raw_offset = resp.headers.get("upload-offset")
                    if raw_offset is None or not raw_offset.strip().isdigit():
                        raise RutubeApiError(
                            f"Сервер TUS не вернул корректный Upload-Offset на HEAD {tus_url}."
                        )
                    return int(raw_offset.strip())

                snippet = resp.text[:250].strip()
                if resp.status_code in _TUS_RETRYABLE_STATUSES:
                    last_reason = (
                        f"Сервер TUS вернул временный HTTP {resp.status_code} на HEAD {tus_url}: {snippet}"
                    )
                else:
                    logger.warning(
                        "Сервер TUS отклонил HEAD %s (HTTP %d): %s",
                        tus_url,
                        resp.status_code,
                        snippet,
                    )
                    raise RutubeApiError(
                        f"Сервер TUS вернул HTTP {resp.status_code} на HEAD {tus_url}: {snippet}"
                    )
            finally:
                tus_client.cookies.clear()

            if attempt < max_attempts:
                logger.warning("Повтор TUS HEAD (%d/%d): %s", attempt, max_attempts - 1, last_reason)
                if self.retry_backoff_sec > 0:
                    time.sleep(self.retry_backoff_sec * attempt)

        raise RutubeApiError(f"Не удалось получить Upload-Offset по TUS HEAD: {last_reason}")

    def _tus_create_upload(
        self,
        endpoint: str,
        *,
        file_size: int,
        upload_metadata: str,
    ) -> str:
        """Инициализирует TUS-загрузку POST-запросом на u.rutube.ru (без кук/CSRF) с повторами."""
        tus_client = self._get_tus_client()
        max_attempts = 1 + self.max_chunk_retries
        last_reason = ""

        for attempt in range(1, max_attempts + 1):
            try:
                tus_client.cookies.clear()
                create_resp = tus_client.post(
                    endpoint,
                    headers={
                        "Tus-Resumable": "1.0.0",
                        "Upload-Length": str(file_size),
                        "Upload-Metadata": upload_metadata,
                        "Content-Type": "application/offset+octet-stream",
                    },
                    content=b"",
                )
            except (httpx.HTTPError, OSError) as exc:
                last_reason = f"Сетевая ошибка при создании TUS-загрузки {endpoint}: {exc}"
            else:
                if 200 <= create_resp.status_code < 300:
                    location = create_resp.headers.get("location")
                    if not location:
                        raise RutubeApiError(
                            "Сервер TUS не вернул заголовок Location при создании загрузки."
                        )
                    return urljoin(endpoint, location)

                snippet = create_resp.text[:250].strip()
                if create_resp.status_code in _TUS_RETRYABLE_STATUSES:
                    last_reason = (
                        f"Временная ошибка TUS HTTP {create_resp.status_code} "
                        f"на POST {endpoint}: {snippet}"
                    )
                else:
                    logger.warning(
                        "Сервер TUS отклонил POST %s (HTTP %d): %s",
                        endpoint,
                        create_resp.status_code,
                        snippet,
                    )
                    raise RutubeApiError(
                        f"Сервер TUS отклонил создание загрузки (HTTP {create_resp.status_code}) "
                        f"на POST {endpoint}: {snippet}"
                    )
            finally:
                tus_client.cookies.clear()

            if attempt < max_attempts:
                logger.warning("Повтор TUS POST (%d/%d): %s", attempt, max_attempts - 1, last_reason)
                if self.retry_backoff_sec > 0:
                    time.sleep(self.retry_backoff_sec * attempt)

        raise RutubeApiError(f"Не удалось создать TUS-загрузку: {last_reason}")

    def _tus_upload_file(
        self,
        video_path: Path,
        *,
        sid: str,
        video_id: str,
        user_id: int,
        on_progress: Callable[[float, str], None] | None = None,
    ) -> None:
        """Потоково отправляет видеофайл на u.rutube.ru единым непрерывным PATCH по TUS 1.0.0."""
        file_size = video_path.stat().st_size
        remote_fp = _compute_file_fingerprint(video_path)
        now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
        current_fp = f"{remote_fp}-{user_id}-{now_iso}"

        endpoint = f"{UPLOAD_BASE_URL}/upload/{sid}"
        upload_metadata = _encode_tus_metadata(
            {
                "sessionId": sid,
                "videoId": video_id,
                "userId": str(user_id),
                "currentFingerprint": current_fp,
                "remoteFingerprint": remote_fp,
            }
        )

        tus_client = self._get_tus_client()
        tus_url = self._tus_create_upload(
            endpoint,
            file_size=file_size,
            upload_metadata=upload_metadata,
        )

        if file_size == 0:
            if on_progress is not None:
                on_progress(100.0, "Отправка файла в RUTUBE (100%)")
            return

        last_reported_pct = -1.0
        last_reported_ts = 0.0

        def _report_progress(sent_bytes: int, force: bool = False) -> None:
            nonlocal last_reported_pct, last_reported_ts
            if on_progress is None:
                return
            pct = min(100.0, (sent_bytes / file_size) * 100.0)
            now = time.monotonic()
            if (
                force
                or last_reported_pct < 0
                or (pct < 100.0 and (pct - last_reported_pct >= 1.0 or now - last_reported_ts >= self.progress_interval_sec))
            ):
                last_reported_pct = pct
                last_reported_ts = now
                on_progress(pct, f"Отправка файла в RUTUBE ({pct:.0f}%)")

        _report_progress(0, force=True)

        offset = 0
        consecutive_retries = 0
        while offset < file_size:
            remaining = file_size - offset

            def _iter_file_stream(start_offset: int = offset) -> Iterator[bytes]:
                sent = start_offset
                with video_path.open("rb") as fh:
                    fh.seek(start_offset)
                    while sent < file_size:
                        to_read = min(self.stream_buffer_size, file_size - sent)
                        buf = fh.read(to_read)
                        if not buf:
                            raise RutubeApiError(
                                f"Неожиданный конец файла при чтении со смещения {sent}/{file_size}."
                            )
                        sent += len(buf)
                        yield buf
                        if sent < file_size:
                            _report_progress(sent)

            retry_reason: str | None = None
            stream = _iter_file_stream(offset)
            try:
                tus_client.cookies.clear()
                patch_resp = tus_client.patch(
                    tus_url,
                    headers={
                        "Tus-Resumable": "1.0.0",
                        "Upload-Offset": str(offset),
                        "Content-Length": str(remaining),
                        "Content-Type": "application/offset+octet-stream",
                    },
                    content=stream,
                )
            except (httpx.HTTPError, OSError) as exc:
                retry_reason = f"Сетевая ошибка при потоковой отправке ({offset}/{file_size}): {exc}"
            else:
                if 200 <= patch_resp.status_code < 300:
                    raw_next = patch_resp.headers.get("upload-offset")
                    if raw_next is not None and raw_next.strip().isdigit():
                        next_offset = int(raw_next.strip())
                    else:
                        next_offset = file_size
                    if next_offset <= offset or next_offset > file_size:
                        raise RutubeApiError(
                            f"Сервер TUS вернул некорректное смещение Upload-Offset "
                            f"({next_offset}, допустимо {offset + 1}..{file_size})."
                        )
                    offset = next_offset
                    consecutive_retries = 0
                    if offset >= file_size:
                        _report_progress(file_size, force=True)
                    else:
                        _report_progress(offset, force=True)
                    continue

                snippet = patch_resp.text[:250].strip()
                if patch_resp.status_code in _TUS_RETRYABLE_STATUSES:
                    retry_reason = (
                        f"Временная ошибка TUS HTTP {patch_resp.status_code} "
                        f"на PATCH {tus_url} (смещение {offset}/{file_size}): {snippet}"
                    )
                else:
                    logger.warning(
                        "Сервер TUS отклонил PATCH %s (HTTP %d): %s",
                        tus_url,
                        patch_resp.status_code,
                        snippet,
                    )
                    raise RutubeApiError(
                        f"Сервер TUS вернул HTTP {patch_resp.status_code} "
                        f"на PATCH {tus_url}: {snippet}"
                    )
            finally:
                stream.close()
                tus_client.cookies.clear()

            consecutive_retries += 1
            if consecutive_retries > self.max_chunk_retries:
                raise RutubeApiError(
                    f"Превышено число повторов TUS-отправки ({self.max_chunk_retries}): {retry_reason}"
                )

            logger.warning(
                "Повтор потокового TUS PATCH (%d/%d) после сбоя: %s",
                consecutive_retries,
                self.max_chunk_retries,
                retry_reason,
            )
            if self.retry_backoff_sec > 0:
                time.sleep(self.retry_backoff_sec * consecutive_retries)

            server_offset = self._tus_head_offset(tus_url)
            if server_offset > file_size:
                raise RutubeApiError(
                    f"Сервер TUS вернул некорректное смещение {server_offset} > {file_size}."
                )
            if server_offset > offset:
                offset = server_offset
                consecutive_retries = 0
                _report_progress(offset, force=True)
            else:
                offset = server_offset

    def _upload_thumbnail(self, video_id: str, thumbnail_path: Path) -> None:
        """Загружает кастомную обложку видео через POST /api/video/<id>/thumbnail/?client=vulp."""
        mime_type, _ = mimetypes.guess_type(thumbnail_path.name)
        mime_type = mime_type or "image/jpeg"
        data = thumbnail_path.read_bytes()
        self._request_json(
            "POST",
            f"{API_BASE_URL}/video/{video_id}/thumbnail/",
            params={"client": "vulp"},
            files={"file": (thumbnail_path.name, data, mime_type)},
        )

    def _get_json_or_404(
        self,
        url: str,
        *,
        params: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        """Выполняет GET к API Студии; возвращает None при 404 или распарсенный JSON при 200."""
        response = self._send_studio_request("GET", url, params=params)
        if response.status_code == 404:
            return None
        if response.status_code != 200:
            detail = response.text[:400].strip()
            raise RutubeApiError(
                f"API RUTUBE вернул HTTP {response.status_code} на GET {url}: {detail}"
            )
        if not response.content:
            return {}
        try:
            parsed = response.json()
        except ValueError as exc:
            preview = response.text[:300].strip()
            raise RutubeApiError(
                f"API RUTUBE вернул невалидный JSON на GET {url}: {preview}"
            ) from exc
        return parsed if isinstance(parsed, dict) else {}

    def get_video_status(self, video_id: str) -> RutubeVideoStatus:
        """Точечно определяет реальный статус видео на RUTUBE минимальным числом GET-запросов."""
        vid = extract_rutube_video_id(video_id) or (video_id or "").strip().lower()
        if not vid:
            raise ValueError("Не указан video_id для проверки статуса видео на RUTUBE.")

        default_url = f"https://rutube.ru/video/{vid}/"
        prog_data = self._get_json_or_404(f"{API_BASE_URL}/uploader/{vid}/progress/")
        if prog_data is None:
            return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=default_url)

        ar = prog_data.get("action_reason")
        prog = prog_data.get("progress")
        prelim = classify_rutube_video_status(
            vid,
            action_reason=ar,
            progress=prog,
            rutube_url=default_url,
        )

        # Обработка, модерация, удаление и явный черновик определяются за 1 запрос
        if prelim.status in {"processing", "moderation", "deleted", "draft"}:
            return prelim

        # При отклонении или ошибке обработки дозапрашиваем человекочитаемую причину из action_reason
        if prelim.status == "rejected":
            ar_data = self._get_json_or_404(f"{API_BASE_URL}/video/{vid}/action_reason/")
            if ar_data is None:
                return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=default_url)
            return classify_rutube_video_status(
                vid,
                action_reason=ar_data.get("action_reason") or ar,
                progress=prog,
                rejection=ar_data.get("rejection"),
                rutube_url=default_url,
            )

        # Для action_reason.id == 0 (published) или unknown проверяем is_hidden / is_deleted в private v2
        pv_data = self._get_json_or_404(
            f"{API_BASE_URL}/v2/video/private/{vid}/",
            params={"client": "vulp"},
        )
        if pv_data is None:
            return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=default_url)

        pv_url = str(pv_data.get("video_url") or "").strip() or default_url
        pv_ar = pv_data.get("action_reason") if pv_data.get("action_reason") is not None else ar
        final = classify_rutube_video_status(
            vid,
            action_reason=pv_ar,
            progress=prog,
            is_deleted=pv_data.get("is_deleted"),
            is_hidden=pv_data.get("is_hidden"),
            displayed_status=pv_data.get("displayed_status"),
            rutube_url=pv_url,
        )
        if final.status == "rejected":
            ar_data = self._get_json_or_404(f"{API_BASE_URL}/video/{vid}/action_reason/")
            if ar_data is None:
                return RutubeVideoStatus(video_id=vid, status="deleted", rutube_url=pv_url)
            return classify_rutube_video_status(
                vid,
                action_reason=ar_data.get("action_reason") or pv_ar,
                progress=prog,
                is_deleted=pv_data.get("is_deleted"),
                is_hidden=pv_data.get("is_hidden"),
                rejection=ar_data.get("rejection"),
                displayed_status=pv_data.get("displayed_status"),
                rutube_url=pv_url,
            )
        return final

    def list_channel_videos_index(self, max_pages: int = 20) -> dict[str, dict[str, Any]]:
        """Постранично читает индекс видео канала через GET /pangolin/api/studio/video/person/."""
        index: dict[str, dict[str, Any]] = {}
        url = f"{PANGOLIN_STUDIO_URL}/video/person/"
        params: dict[str, Any] | None = {
            "limit": 30,
            "show_moderation": 1,
            "ordering": "-calculated_date",
        }
        limit_pages = max(1, int(max_pages))
        for page in range(1, limit_pages + 1):
            data = self._request_json("GET", url, params=params)
            if not isinstance(data, dict):
                break
            results = data.get("results")
            if not isinstance(results, list) or not results:
                break
            for item in results:
                if not isinstance(item, dict):
                    continue
                vid = extract_rutube_video_id(str(item.get("id") or ""))
                if not vid:
                    raw_id = str(item.get("id") or "").strip().lower()
                    vid = raw_id or None
                if vid:
                    index[vid] = item

            next_url = data.get("next")
            has_next = bool(data.get("has_next"))
            if isinstance(next_url, str) and next_url.strip():
                url = urljoin(url, next_url.strip())
                params = None
            elif has_next:
                url = f"{PANGOLIN_STUDIO_URL}/video/person/"
                params = {
                    "limit": 30,
                    "show_moderation": 1,
                    "ordering": "-calculated_date",
                    "page": page + 1,
                }
            else:
                break
        return index

    def sync_videos_statuses(
        self,
        video_ids: list[str],
        max_pages: int = 20,
    ) -> dict[str, RutubeVideoStatus]:
        """Массово сверяет статусы видео: сначала одним проходом по каналу, затем точечно по неясным/отсутствующим."""
        normalized_ids: list[str] = []
        seen: set[str] = set()
        for raw in video_ids:
            raw_str = str(raw or "").strip()
            if not raw_str:
                continue
            vid = extract_rutube_video_id(raw_str)
            if not vid:
                if "://" in raw_str:
                    continue
                vid = raw_str.lower()
            if vid and vid not in seen:
                normalized_ids.append(vid)
                seen.add(vid)

        if not normalized_ids:
            return {}

        index = self.list_channel_videos_index(max_pages=max_pages)
        statuses: dict[str, RutubeVideoStatus] = {}
        for vid in normalized_ids:
            item = index.get(vid)
            if item is not None:
                disp = item.get("displayed_status")
                disp_code = (
                    str(disp.get("code") or "").strip().lower()
                    if isinstance(disp, dict)
                    else ""
                )
                ar_id, ar_name, _ar_disp = _parse_action_reason(item.get("action_reason"))
                is_deleted = item.get("is_deleted")
                is_hidden = item.get("is_hidden")
                is_pub_reason = ar_id == 0 or ar_name == "video_published"
                if not disp_code and is_pub_reason and is_deleted is False:
                    v_url = str(item.get("video_url") or "").strip() or f"https://rutube.ru/video/{vid}/"
                    statuses[vid] = RutubeVideoStatus(
                        video_id=vid,
                        status="draft" if is_hidden is True else "published",
                        progress_pct=None,
                        reason_text=None,
                        rutube_url=v_url,
                    )
                    continue
            # Видео в обработке, на модерации, отклонено или отсутствует в индексе -> точечная проверка
            statuses[vid] = self.get_video_status(vid)
        return statuses

    def upload_video(
        self,
        downloaded: DownloadedVideo,
        category: str,
        draft: bool = False,
        playlist_title: str | None = None,
        playlist_url: str | None = None,
        title_override: str | None = None,
        description_override: str | None = None,
        on_progress: Callable[[float, str], None] | None = None,
    ) -> UploadResult:
        """Создаёт сессию, потоково выгружает видео по TUS, ставит обложку, метаданные и публикует."""
        if not downloaded.video_path.is_file():
            raise UploadError(f"Видеофайл не найден на диске: {downloaded.video_path}")

        raw_title = (
            title_override
            if title_override is not None and title_override.strip()
            else (downloaded.metadata.title or downloaded.metadata.youtube_id)
        )
        title_text = truncate_text(raw_title, self.config.title_max_len)

        raw_desc = (
            description_override
            if description_override is not None
            else downloaded.metadata.description
        )
        desc_text = truncate_text(raw_desc, self.config.description_max_len)

        user_id = self._ensure_user_id()
        category_id = self._resolve_category_id(category)

        playlist_id: int | None = None
        if playlist_url or (playlist_title and playlist_title.strip()):
            playlist_id = _extract_playlist_id(playlist_url)
            if playlist_id is None and playlist_title and playlist_title.strip():
                playlist_id = self._find_playlist_id_by_title(playlist_title)
            if playlist_id is None:
                raise RutubeApiError(
                    f"Не удалось определить ID плейлиста RUTUBE для привязки видео "
                    f"(url={playlist_url!r}, title={playlist_title!r})."
                )

        batch_id = uuid.uuid4().hex
        session_data = self._request_json(
            "POST",
            f"{API_BASE_URL}/uploader/upload_session/",
            params={"client": "vulp", "batch_id": batch_id},
            json_body={"title": title_text},
        )
        if not isinstance(session_data, dict) or not session_data.get("sid") or not session_data.get("video"):
            raise RutubeApiError(
                f"Студия RUTUBE вернула неполные данные сессии загрузки: {session_data!r}"
            )

        sid = str(session_data["sid"])
        video_id = str(session_data["video"])
        rutube_url = f"https://rutube.ru/video/{video_id}/"

        published_on_server = False
        try:
            self._tus_upload_file(
                downloaded.video_path,
                sid=sid,
                video_id=video_id,
                user_id=user_id,
                on_progress=on_progress,
            )

            if downloaded.thumbnail_path is not None and downloaded.thumbnail_path.is_file():
                self._upload_thumbnail(video_id, downloaded.thumbnail_path)

            ms = int(time.time() * 1000) % 1000
            video_payload = {
                "title": title_text,
                "description": desc_text,
                "is_hidden": bool(draft),
                "category": category_id,
                "is_adult": False,
                "properties": {"hide_comments": False},
            }
            self._request_json(
                "PATCH",
                f"{API_BASE_URL}/v2/video/{video_id}/?{ms}&client=vl",
                json_body=video_payload,
            )
            published_on_server = True
        except AuthRequiredError:
            raise
        except Exception:
            if not published_on_server:
                self._cleanup_unfinished_video(video_id)
            raise

        if playlist_id is not None:
            self._attach_video_to_playlist_with_retries(playlist_id, video_id, rutube_url)

        return UploadResult(
            rutube_url=rutube_url,
            status="draft" if draft else "published",
        )


def _call_with_supported_kwargs(func: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Вызывает функцию, передавая только поддерживаемые её сигнатурой именованные аргументы."""
    try:
        sig = inspect.signature(func)
    except (TypeError, ValueError):
        return func(*args, **kwargs)

    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return func(*args, **kwargs)

    accepted = {k: v for k, v in kwargs.items() if k in params}
    return func(*args, **accepted)


class HybridRutubeUploader:
    """Гибридный фасад загрузчика: прямой HTTP API с автоматическим откатом на Playwright Chrome."""

    def __init__(
        self,
        config: AppConfig,
        api_uploader: Any | None = None,
        browser_uploader: Any | None = None,
    ) -> None:
        self.config = config
        self._browser_uploader = browser_uploader
        self._api_uploader = api_uploader

    def _get_browser(self) -> Any:
        if self._browser_uploader is None:
            self._browser_uploader = RutubeUploader(self.config)
        return self._browser_uploader

    def _get_api(self) -> Any:
        if self._api_uploader is None:
            self._api_uploader = RutubeApiUploader(
                self.config,
                browser_uploader=self._get_browser(),
            )
        return self._api_uploader

    def close(self) -> None:
        """Освобождает ресурсы внутреннего HTTP-клиента."""
        if self._api_uploader is not None:
            close_fn = getattr(self._api_uploader, "close", None)
            if callable(close_fn):
                close_fn()

    def _effective_engine(self) -> str:
        raw = str(getattr(self.config, "upload_engine", "auto") or "auto").strip().lower()
        return raw if raw in {"auto", "api", "browser"} else "auto"

    def _prepare_fallback_kwargs(self, method_name: str, kwargs: dict[str, Any]) -> dict[str, Any]:
        """Подготавливает аргументы при откате на браузер (сброс прогресса и разрешение playlist_title)."""
        fb_kwargs = dict(kwargs)
        on_progress = fb_kwargs.get("on_progress")
        if callable(on_progress):
            try:
                on_progress(0.0, "Переключение на браузер Chrome (откат)...")
            except Exception:
                pass

        if method_name == "upload_video":
            pl_url = fb_kwargs.get("playlist_url")
            pl_title = fb_kwargs.get("playlist_title")
            if pl_url and not (pl_title and str(pl_title).strip()):
                title_fn = getattr(self._api_uploader, "get_playlist_title", None)
                if callable(title_fn):
                    try:
                        resolved_title = title_fn(str(pl_url))
                        if resolved_title:
                            fb_kwargs["playlist_title"] = resolved_title
                    except Exception as exc:
                        logger.warning(
                            "При откате на браузер не удалось получить название плейлиста %s: %s",
                            pl_url,
                            exc,
                        )
        return fb_kwargs

    def _dispatch(self, method_name: str, *args: Any, **kwargs: Any) -> Any:
        engine = self._effective_engine()
        if engine == "browser":
            return _call_with_supported_kwargs(getattr(self._get_browser(), method_name), *args, **kwargs)
        if engine == "api":
            return _call_with_supported_kwargs(getattr(self._get_api(), method_name), *args, **kwargs)

        try:
            return _call_with_supported_kwargs(getattr(self._get_api(), method_name), *args, **kwargs)
        except AuthRequiredError:
            # Протухшая сессия или капча общие для обоих движков - сразу поднимаем паузу авторизации
            raise
        except (RutubeApiError, httpx.HTTPError) as exc:
            logger.warning(
                "Откат операции %s на браузер Chrome после ошибки HTTP API: %s",
                method_name,
                exc,
            )
            fb_kwargs = self._prepare_fallback_kwargs(method_name, kwargs)
            return _call_with_supported_kwargs(getattr(self._get_browser(), method_name), *args, **fb_kwargs)

    def login(self) -> None:
        """Открывает видимый браузер профиля .profile/ для входа и сбрасывает HTTP-клиент."""
        self._get_browser().login()
        self.close()
        self._api_uploader = None

    def check_auth_status(self) -> dict[str, Any]:
        return self._dispatch("check_auth_status")

    def inspect_categories(self) -> list[str]:
        return self._dispatch("inspect_categories")

    def _has_api_cookies_on_disk(self) -> bool:
        cookies_file = self.config.profile_dir / API_COOKIES_FILENAME
        if not cookies_file.is_file():
            return False
        try:
            raw = cookies_file.read_text(encoding="utf-8").strip()
            if not raw:
                return False
            parsed = json.loads(raw)
            return isinstance(parsed, list) and any(
                isinstance(c, dict) and c.get("name") for c in parsed
            )
        except (OSError, ValueError):
            return False

    def get_video_status(self, video_id: str) -> RutubeVideoStatus:
        """Read-only запрос статуса видео по HTTP API (в режиме browser работает только при наличии кук без запуска Chrome)."""
        vid = extract_rutube_video_id(video_id) or (video_id or "").strip().lower()
        if self._effective_engine() == "browser":
            if self._api_uploader is None and not self._has_api_cookies_on_disk():
                return RutubeVideoStatus(
                    video_id=vid,
                    status="unknown",
                    rutube_url=f"https://rutube.ru/video/{vid}/" if vid else None,
                )
            return self._get_api().get_video_status(video_id)
        return self._get_api().get_video_status(video_id)

    def sync_videos_statuses(self, video_ids: list[str], max_pages: int = 20) -> dict[str, RutubeVideoStatus]:
        """Read-only массовая сверка статусов по HTTP API (в режиме browser без кук не запускает Chrome)."""
        if self._effective_engine() == "browser":
            if self._api_uploader is None and not self._has_api_cookies_on_disk():
                return {}
            return self._get_api().sync_videos_statuses(video_ids, max_pages=max_pages)
        return self._get_api().sync_videos_statuses(video_ids, max_pages=max_pages)

    def create_series_playlist(self, title: str, description: str = "") -> str:
        return self._dispatch("create_series_playlist", title, description=description)

    def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
        return self._dispatch("enable_series_mode", playlist_url, expected_videos=expected_videos)

    def upload_video(
        self,
        downloaded: DownloadedVideo,
        category: str,
        draft: bool = False,
        playlist_title: str | None = None,
        playlist_url: str | None = None,
        title_override: str | None = None,
        description_override: str | None = None,
        on_progress: Callable[[float, str], None] | None = None,
    ) -> UploadResult:
        return self._dispatch(
            "upload_video",
            downloaded,
            category=category,
            draft=draft,
            playlist_title=playlist_title,
            playlist_url=playlist_url,
            title_override=title_override,
            description_override=description_override,
            on_progress=on_progress,
        )
