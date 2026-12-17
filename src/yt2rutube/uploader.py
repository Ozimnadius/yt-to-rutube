"""Автоматизация входа, загрузки видео и создания плейлистов-сериалов в Студии Rutube через Playwright."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

from yt2rutube.config import AppConfig, get_writable_categories_path
from yt2rutube.downloader import DownloadedVideo, truncate_text


logger = logging.getLogger(__name__)


class AuthRequiredError(RuntimeError):
    """Требуется ручной вход в аккаунт Rutube или прохождение капчи."""


class UploadError(RuntimeError):
    """Ошибка при загрузке, создании плейлиста или публикации видео в Студии Rutube."""


@dataclass
class UploadResult:
    """Результат загрузки одного ролика в Студию Rutube."""

    rutube_url: str
    status: str  # "published" | "draft"


@dataclass
class RutubeSelectors:
    """Проверенные по реальному DOM локаторы элементов Студии Rutube."""

    studio_url: str = "https://studio.rutube.ru/"
    videos_url: str = "https://studio.rutube.ru/videos"
    playlists_url: str = "https://studio.rutube.ru/playlists"
    upload_url: str = "https://studio.rutube.ru/uploader"
    header_add_button: str = 'button[data-testid="header-add-button"], button:has-text("Добавить")'
    menu_upload_video: str = (
        'button[data-testid="uploadVideo"], '
        '[data-floating-ui-portal] button:has-text("Загрузить видео"), '
        'button:has-text("Загрузить видео"), a:has-text("Загрузить видео")'
    )
    menu_create_playlist: str = (
        'button[data-testid="createPlaylist"], '
        '[data-floating-ui-portal] button:has-text("Создать плейлист"), '
        'button:has-text("Создать плейлист"), a:has-text("Создать плейлист")'
    )
    video_file_input: str = (
        'input[type="file"][accept*=".mp4"], '
        'input[type="file"][accept*="video"], input[type="file"]'
    )
    title_input: str = 'textarea[name="title"], input[name="title"]'
    description_input: str = 'textarea[name="description"]'
    category_dropdown: str = (
        '[data-control-name="category"] [role="combobox"], '
        'div[class*="categorySelect__"] [role="combobox"], '
        '[data-testid="category-select"], [name="category"], button:has-text("Категория")'
    )
    category_option: str = (
        '[data-floating-ui-portal] [role="listbox"] [role="option"], '
        '[role="listbox"] [role="option"], [role="option"], [data-testid="category-option"]'
    )
    playlist_dropdown: str = (
        'div[class*="playlists-selector-module"] [role="combobox"], '
        '[data-testid*="playlist"], button:has-text("Плейлист")'
    )
    playlist_option: str = (
        '[data-floating-ui-portal] [role="listbox"] [role="option"], '
        '[role="listbox"] [role="option"], [role="option"]'
    )
    thumbnail_file_input: str = (
        '[data-floating-ui-portal] [role="dialog"] input[type="file"][name="file"], '
        'input[type="file"][accept*="image"]'
    )
    thumbnail_upload_button: str = (
        '[data-floating-ui-portal] [role="dialog"] button:has-text("Загрузить свою"), '
        '[data-floating-ui-portal] [role="dialog"] button[aria-label="Редактировать обложку"]'
    )
    crop_confirm_button: str = (
        '[data-floating-ui-portal] [role="dialog"] button:has-text("Готово"), '
        '[role="dialog"] button:has-text("Готово")'
    )
    publish_button: str = 'button:has-text("Опубликовать")'
    save_draft_button: str = 'button:has-text("Сохранить")'
    video_link: str = 'a[href*="rutube.ru/video/"]'
    playlist_title_input: str = (
        '[data-floating-ui-portal] [role="dialog"] input[name="title"], '
        '[role="dialog"] input[name="title"], '
        '[role="dialog"] textarea[name="title"]'
    )
    playlist_description_input: str = (
        '[data-floating-ui-portal] [role="dialog"] textarea[name="description"], '
        '[role="dialog"] textarea[name="description"]'
    )
    playlist_create_submit: str = (
        '[data-floating-ui-portal] [role="dialog"] button:has-text("Создать"), '
        '[role="dialog"] button:has-text("Создать"), '
        '[role="dialog"] button:has-text("Сохранить")'
    )
    playlist_card_link: str = 'a[href*="/playlist/"]'
    series_toggle_checkbox: str = 'label input[type="checkbox"], input[type="checkbox"]'
    series_toggle_label: str = 'label:has(input[type="checkbox"])'
    playlist_public_link: str = 'a[href*="rutube.ru/plst/"]'
    playlist_videos_count: str = '[data-testid="playlist-videos-count"]'
    playlist_actions_button: str = 'button[aria-label="Показать действия"]'
    playlist_enable_series_item: str = (
        '[data-floating-ui-portal] button:has-text("Включить режим сериала"), '
        '[data-floating-ui-portal] [role="menuitem"]:has-text("Включить режим сериала")'
    )
    playlist_disable_series_item: str = (
        '[data-floating-ui-portal] button:has-text("Выключить режим сериала"), '
        '[data-floating-ui-portal] [role="menuitem"]:has-text("Выключить режим сериала")'
    )
    playlist_sort_dropdown: str = 'label:has-text("По дате добавления")'
    playlist_sort_oldest_option: str = (
        '[data-floating-ui-portal] [role="option"]:has-text("По дате добавления: Сначала старые")'
    )
    playlist_season_input: str = 'input[placeholder^="Сезон"]'
    playlist_episode_input: str = 'input[placeholder^="Серия"]'
    playlist_save_series_button: str = 'button:has-text("Сохранить сезоны и серии")'


_AUTH_URL_MARKERS = ("/login", "/auth", "pass.rutube", "id.rutube", "oauth")
_CAPTCHA_TEXT_MARKERS = (
    "smartcaptcha",
    "recaptcha",
    "hcaptcha",
    "я не робот",
    "проверка безопасности",
    "подтвердите, что вы не робот",
)

_SET_ELEMENT_REACT_VALUE_JS = """
(el, val) => {
  if (!el) return false;
  const proto = el.tagName === 'TEXTAREA'
    ? window.HTMLTextAreaElement.prototype
    : window.HTMLInputElement.prototype;
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && desc.set) {
    desc.set.call(el, val);
  } else {
    el.value = val;
  }
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
}
"""

_SET_REACT_VALUE_FALLBACK_JS = """
(payload) => {
  const matches = document.querySelectorAll(payload.selector);
  const el = matches.length ? matches[matches.length - 1] : null;
  if (!el) return false;
  const proto = el.tagName === 'TEXTAREA'
    ? window.HTMLTextAreaElement.prototype
    : window.HTMLInputElement.prototype;
  const desc = Object.getOwnPropertyDescriptor(proto, 'value');
  if (desc && desc.set) {
    desc.set.call(el, payload.value);
  } else {
    el.value = payload.value;
  }
  el.dispatchEvent(new Event('input', { bubbles: true }));
  el.dispatchEvent(new Event('change', { bubbles: true }));
  return true;
}
"""

_BLUR_ACTIVE_JS = """
() => {
  if (document.activeElement && typeof document.activeElement.blur === 'function') {
    document.activeElement.blur();
  }
}
"""


_UPLOAD_PCT_RE = re.compile(r"Загрузка\s+(\d+)\s*%", re.IGNORECASE)
_PLAYLIST_ID_RE = re.compile(r"/(?:plst|playlist)/(\d+)")
_PRIVATE_VIDEO_RE = re.compile(r"https?://rutube\.ru/video/private/([0-9a-fA-F]{32})/?(?:\?.*)?$")

API_COOKIES_FILENAME = "api_cookies.json"
COOKIE_EXPORT_URLS = ["https://studio.rutube.ru", "https://rutube.ru"]


def save_cookies_file(path: Path, cookies: list[dict[str, Any]]) -> None:
    """Атомарно сохраняет список кук формата Playwright в JSON-файл."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(cookies, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_name, target)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _normalize_public_video_url(url: str) -> str:
    """Превращает временную ссылку перекодирования /video/private/<32hex>/?p=... в публичную."""
    match = _PRIVATE_VIDEO_RE.match((url or "").strip())
    if match:
        return f"https://rutube.ru/video/{match.group(1)}/"
    return url


class RutubeUploader:
    """Управляет браузером Chrome/Chromium с постоянным профилем .profile/ для studio.rutube.ru."""

    def __init__(
        self,
        config: AppConfig,
        selectors: RutubeSelectors | None = None,
    ) -> None:
        self.config = config
        self.selectors = selectors or RutubeSelectors()

    @contextmanager
    def _open_context(self, headless: bool) -> Iterator[Any]:
        from playwright.sync_api import sync_playwright

        self.config.profile_dir.mkdir(parents=True, exist_ok=True)
        base_kwargs: dict[str, Any] = {
            "user_data_dir": str(self.config.profile_dir),
            "headless": headless,
            "viewport": {"width": 1366, "height": 900},
            "locale": "ru-RU",
            "args": ["--disable-blink-features=AutomationControlled"],
        }

        channels: list[str] = []
        configured = (self.config.browser_channel or "").strip()
        if configured:
            channels.append(configured)
        if sys.platform == "win32" and "msedge" not in channels:
            channels.append("msedge")

        with sync_playwright() as pw:
            context = None
            last_error: Exception | None = None
            for ch in channels:
                try:
                    context = pw.chromium.launch_persistent_context(
                        channel=ch,
                        **base_kwargs,
                    )
                    break
                except Exception as exc:
                    last_error = exc
                    logger.debug("Не удалось запустить браузер канала '%s': %s", ch, exc)
                    context = None

            if context is None:
                try:
                    context = pw.chromium.launch_persistent_context(**base_kwargs)
                except Exception as exc:
                    details = str(exc) or (str(last_error) if last_error else "неизвестная ошибка")
                    raise UploadError(
                        "Не удалось запустить браузер для работы со Студией RUTUBE "
                        "(проверены Google Chrome, Microsoft Edge и встроенный Chromium). "
                        "Убедитесь, что в системе установлен Google Chrome или Microsoft Edge. "
                        f"Детали: {details}"
                    ) from exc
            try:
                yield context
            finally:
                context.close()

    def _save_screenshot(self, page: Any, prefix: str) -> Path | None:
        self.config.logs_dir.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        path = self.config.logs_dir / f"{prefix}_{stamp}.png"
        try:
            page.screenshot(path=str(path), full_page=True)
            return path
        except Exception:
            return None

    def _ensure_authorized(self, page: Any) -> None:
        current_url = str(getattr(page, "url", "") or "").lower()
        if any(marker in current_url for marker in _AUTH_URL_MARKERS):
            shot = self._save_screenshot(page, "auth_required")
            raise AuthRequiredError(
                f"Требуется авторизация в Студии Rutube (URL: {current_url}). "
                f"Откройте вход в Rutube. Скриншот: {shot}"
            )

        html = str(page.content() or "").lower()
        if any(marker in html for marker in _CAPTCHA_TEXT_MARKERS):
            shot = self._save_screenshot(page, "captcha_required")
            raise AuthRequiredError(
                f"Обнаружена проверка безопасности или капча на Rutube. "
                f"Пройдите её вручную в окне браузера профиля. Скриншот: {shot}"
            )

    def _set_react_input(self, page: Any, locator: Any, selector: str, value: str) -> None:
        last_exc: Exception | None = None
        active_loc = locator
        for attempt in range(3):
            try:
                if attempt > 0:
                    page.wait_for_timeout(1000)
                    self._recover_editor_dialog_if_minimized(page)
                    active_loc = page.locator(selector).last
                    active_loc.wait_for(state="visible", timeout=15_000)
                active_loc.fill(value)
                last_exc = None
                break
            except Exception as exc:
                last_exc = exc
        if last_exc is not None:
            raise last_exc

        loc_eval = getattr(active_loc, "evaluate", None)
        if callable(loc_eval):
            try:
                loc_eval(_SET_ELEMENT_REACT_VALUE_JS, value)
                return
            except Exception:
                pass
        page_eval = getattr(page, "evaluate", None)
        if callable(page_eval):
            try:
                page_eval(_SET_REACT_VALUE_FALLBACK_JS, {"selector": selector, "value": value})
            except Exception:
                pass

    def _recover_editor_dialog_if_minimized(self, page: Any) -> None:
        """Если попап выбора файла перекрыл редактор или редактор свернулся в мини-виджет, открывает его."""
        close_empty_popup = page.locator(
            '[data-floating-ui-portal] [role="dialog"]:has(button:has-text("Выбрать файлы")) '
            'button[aria-label="closeIcon"]'
        )
        if close_empty_popup.count() > 0 and close_empty_popup.last.is_visible():
            try:
                close_empty_popup.last.click(timeout=5_000)
                page.wait_for_timeout(500)
            except Exception:
                pass

        title_loc = page.locator(self.selectors.title_input)
        if title_loc.count() == 0 or not title_loc.last.is_visible():
            dots = page.locator('button[data-testid="desktop-dropdown"]').first
            if dots.count() > 0 and dots.is_visible():
                try:
                    dots.click(timeout=5_000)
                    page.wait_for_timeout(400)
                    edit_btn = page.locator('[data-floating-ui-portal] button:has-text("Редактировать")').first
                    if edit_btn.count() > 0:
                        edit_btn.click(timeout=5_000)
                        page.wait_for_timeout(1000)
                except Exception:
                    pass

    def _wait_for_file_upload_complete(self, page: Any) -> None:
        """Ждёт, пока индикатор 'Загрузка N%' дойдёт до 100% или сменится на обработку."""
        waited_ms = 0
        step_ms = 2000
        settled_checks = 0
        while waited_ms < self.config.upload_timeout_ms:
            html = str(page.content() or "")
            pcts = [int(m) for m in _UPLOAD_PCT_RE.findall(html)]
            if any(p < 100 for p in pcts):
                settled_checks = 0
                page.wait_for_timeout(step_ms)
                waited_ms += step_ms
                continue
            settled_checks += 1
            if settled_checks >= 2:
                return
            page.wait_for_timeout(1000)
            waited_ms += 1000

    def _blur_active(self, page: Any) -> None:
        evaluate_fn = getattr(page, "evaluate", None)
        if callable(evaluate_fn):
            try:
                evaluate_fn(_BLUR_ACTIVE_JS)
            except Exception:
                pass

    def _type_masked_number(self, page: Any, locator: Any, digits: str) -> None:
        """Вводит номер в маскированное поле Студии ('Сезон: 1' / 'Серия: 1') через клавиатуру."""
        locator.click(timeout=10_000)
        kb = getattr(page, "keyboard", None)
        if kb is not None and hasattr(kb, "type"):
            if hasattr(kb, "press"):
                kb.press("Control+A")
                kb.press("Backspace")
            kb.type(digits)
        else:
            locator.fill(digits)

    def _extract_video_url(self, page: Any) -> str:
        s = self.selectors
        link_locator = page.locator(s.video_link).last
        if link_locator.count() > 0:
            href = link_locator.get_attribute("href")
            if href:
                return href

        current_url = str(getattr(page, "url", "") or "")
        match = re.search(r"/video/([a-zA-Z0-9_-]+)", current_url)
        if match:
            return f"https://rutube.ru/video/{match.group(1)}/"
        return current_url or s.studio_url

    def _extract_playlist_url(self, page: Any, fallback_id: str | None = None) -> str:
        s = self.selectors
        link_locator = page.locator(s.playlist_public_link).first
        if link_locator.count() > 0:
            href = link_locator.get_attribute("href")
            if href:
                return href

        current_url = str(getattr(page, "url", "") or "")
        match = re.search(r"/playlist/(\d+)", current_url)
        if match:
            return f"https://rutube.ru/plst/{match.group(1)}"
        if fallback_id:
            return f"https://rutube.ru/plst/{fallback_id}"
        return current_url or s.playlists_url

    def _attach_thumbnail(self, page: Any, thumbnail_path: Path) -> None:
        s = self.selectors
        thumb_input = page.locator(s.thumbnail_file_input).last
        attached = False
        expect_fc = getattr(page, "expect_file_chooser", None)
        if thumb_input.count() > 0:
            thumb_input.set_input_files(str(thumbnail_path))
            attached = True
        elif callable(expect_fc):
            cover_btn = page.locator(s.thumbnail_upload_button).last
            try:
                cover_btn.wait_for(state="visible", timeout=15_000)
                with expect_fc(timeout=15_000) as fc_info:
                    cover_btn.click(timeout=15_000)
                fc_info.value.set_files(str(thumbnail_path))
                attached = True
            except Exception:
                if thumb_input.count() > 0:
                    thumb_input.set_input_files(str(thumbnail_path))
                    attached = True

        if attached:
            crop_btn = page.locator(s.crop_confirm_button).last
            try:
                crop_btn.wait_for(state="visible", timeout=12_000)
                crop_btn.click(timeout=15_000)
                page.wait_for_timeout(600)
            except Exception:
                pass

    def _upload_on_page(
        self,
        page: Any,
        downloaded: DownloadedVideo,
        category: str,
        draft: bool = False,
        playlist_title: str | None = None,
        title_override: str | None = None,
        description_override: str | None = None,
    ) -> UploadResult:
        s = self.selectors
        try:
            # Открываем /videos вместо /uploader, чтобы избежать двойного редиректа ?popup=upload_video
            page.goto(s.videos_url, wait_until="domcontentloaded", timeout=60_000)
            self._ensure_authorized(page)

            # Ждём асинхронного рендера шапки SPA перед нажатием '+ Добавить'
            add_btn = page.locator(s.header_add_button).first
            add_btn.wait_for(state="visible", timeout=30_000)
            page.wait_for_timeout(1200)
            self._ensure_authorized(page)

            up_item = page.locator(s.menu_upload_video).first
            for open_attempt in range(2):
                add_btn.click(timeout=15_000)
                try:
                    up_item.wait_for(
                        state="visible",
                        timeout=6_000 if open_attempt == 0 else 15_000,
                    )
                    break
                except Exception:
                    if open_attempt == 1:
                        raise
                    page.wait_for_timeout(800)

            up_item.click(timeout=15_000)
            page.wait_for_timeout(800)

            video_input = page.locator(s.video_file_input).last
            video_input.wait_for(state="attached", timeout=30_000)
            video_input.set_input_files(str(downloaded.video_path))
            page.wait_for_timeout(1500)
            self._recover_editor_dialog_if_minimized(page)

            title_input = page.locator(s.title_input).last
            title_input.wait_for(state="visible", timeout=60_000)
            raw_title = (
                title_override
                if title_override is not None and title_override.strip()
                else (downloaded.metadata.title or downloaded.metadata.youtube_id)
            )
            title_text = truncate_text(raw_title, self.config.title_max_len)
            self._set_react_input(page, title_input, s.title_input, title_text)

            desc_input = page.locator(s.description_input).last
            if desc_input.count() > 0:
                raw_desc = (
                    description_override
                    if description_override is not None
                    else downloaded.metadata.description
                )
                desc_text = truncate_text(raw_desc, self.config.description_max_len)
                self._set_react_input(page, desc_input, s.description_input, desc_text)

            cat_dropdown = page.locator(s.category_dropdown).last
            cat_dropdown.wait_for(state="visible", timeout=15_000)
            cat_dropdown.click(timeout=15_000)
            cat_opt = page.locator(s.category_option).filter(has_text=category).first
            cat_opt.wait_for(state="visible", timeout=15_000)
            cat_opt.click(timeout=15_000)
            self._blur_active(page)

            if playlist_title and playlist_title.strip():
                pl_dropdown = page.locator(s.playlist_dropdown).last
                pl_dropdown.wait_for(state="visible", timeout=15_000)
                pl_dropdown.click(timeout=15_000)
                pl_opt = page.locator(s.playlist_option).filter(
                    has_text=playlist_title.strip()
                ).first
                pl_opt.wait_for(state="visible", timeout=15_000)
                if pl_opt.get_attribute("aria-selected") != "true":
                    pl_opt.click(timeout=15_000)
                # Закрываем мультиселект плейлистов без Escape, чтобы не закрыть диалог видео
                page.locator(s.title_input).last.click(timeout=10_000)
                self._blur_active(page)

            if downloaded.thumbnail_path is not None and downloaded.thumbnail_path.is_file():
                self._attach_thumbnail(page, downloaded.thumbnail_path)

            # Ждём 100% отправки видеофайла на сервер до нажатия финальной кнопки и закрытия браузера
            self._wait_for_file_upload_complete(page)

            # Считываем ссылку rutube.ru/video/<id>/ пока диалог видео ещё открыт
            pre_click_url = self._extract_video_url(page)

            if draft:
                save_btn = page.locator(s.save_draft_button).last
                save_btn.wait_for(state="visible", timeout=self.config.upload_timeout_ms)
                save_btn.click(timeout=self.config.upload_timeout_ms)
                status = "draft"
            else:
                pub_btn = page.locator(s.publish_button).last
                if pub_btn.count() == 0:
                    pub_btn = page.locator(s.save_draft_button).last
                pub_btn.wait_for(state="visible", timeout=self.config.upload_timeout_ms)
                pub_btn.click(timeout=self.config.upload_timeout_ms)
                status = "published"

            page.wait_for_timeout(2500)
            if "rutube.ru/video/" in pre_click_url:
                rutube_url = pre_click_url
            else:
                rutube_url = self._extract_video_url(page)
            if not draft:
                rutube_url = _normalize_public_video_url(rutube_url)
            return UploadResult(rutube_url=rutube_url, status=status)
        except AuthRequiredError:
            raise
        except Exception as exc:
            shot = self._save_screenshot(page, "upload_error")
            raise UploadError(
                f"Ошибка при загрузке видео '{downloaded.metadata.youtube_id}' в Rutube: {exc}. "
                f"Скриншот: {shot}"
            ) from exc

    def _create_series_playlist_on_page(
        self,
        page: Any,
        title: str,
        description: str = "",
    ) -> str:
        s = self.selectors
        created_id: dict[str, str | None] = {"value": None}

        def _on_response(resp: Any) -> None:
            try:
                req = getattr(resp, "request", None)
                method = getattr(req, "method", "") if req else ""
                if method == "POST" and "playlist" in str(getattr(resp, "url", "")).lower():
                    data = resp.json()
                    if isinstance(data, dict):
                        raw_id = data.get("id") or data.get("playlist_id")
                        if raw_id:
                            created_id["value"] = str(raw_id)
            except Exception:
                pass

        on_fn = getattr(page, "on", None)
        remove_fn = getattr(page, "remove_listener", None)
        if callable(on_fn):
            try:
                on_fn("response", _on_response)
            except Exception:
                pass

        try:
            page.goto(s.playlists_url, wait_until="domcontentloaded", timeout=60_000)
            self._ensure_authorized(page)

            add_btn = page.locator(s.header_add_button).first
            add_btn.wait_for(state="visible", timeout=30_000)
            page.wait_for_timeout(1000)
            create_item = page.locator(s.menu_create_playlist).first
            for open_attempt in range(2):
                add_btn.click(timeout=15_000)
                try:
                    create_item.wait_for(
                        state="visible",
                        timeout=6_000 if open_attempt == 0 else 15_000,
                    )
                    break
                except Exception:
                    if open_attempt == 1:
                        raise
                    page.wait_for_timeout(800)
            create_item.click(timeout=15_000)

            title_loc = page.locator(s.playlist_title_input).last
            title_loc.wait_for(state="visible", timeout=20_000)
            clean_title = truncate_text(title, self.config.title_max_len)
            self._set_react_input(page, title_loc, s.playlist_title_input, clean_title)

            if description.strip():
                desc_loc = page.locator(s.playlist_description_input).last
                if desc_loc.count() > 0:
                    clean_desc = truncate_text(description, 1000)
                    self._set_react_input(page, desc_loc, s.playlist_description_input, clean_desc)

            submit_btn = page.locator(s.playlist_create_submit).last
            submit_btn.click(timeout=20_000)
            page.wait_for_timeout(2000)

            # Если Студия осталась на списке /playlists, переходим внутрь созданного плейлиста
            current_url = str(getattr(page, "url", "") or "")
            if not re.search(r"/playlist/\d+", current_url):
                if created_id["value"]:
                    page.goto(
                        f"https://studio.rutube.ru/playlist/{created_id['value']}",
                        wait_until="domcontentloaded",
                        timeout=30_000,
                    )
                    page.wait_for_timeout(1500)
                else:
                    card_link = page.locator(s.playlist_card_link).filter(
                        has_text=clean_title[:35]
                    ).first
                    if card_link.count() > 0 and card_link.is_visible():
                        href = card_link.get_attribute("href")
                        if href and "/playlist/" in href:
                            target = href if href.startswith("http") else f"https://studio.rutube.ru{href}"
                            page.goto(target, wait_until="domcontentloaded", timeout=30_000)
                            page.wait_for_timeout(1500)

            cb_loc = page.locator(s.series_toggle_checkbox).first
            already_checked = False
            is_checked_fn = getattr(cb_loc, "is_checked", None)
            if callable(is_checked_fn):
                try:
                    already_checked = bool(is_checked_fn())
                except Exception:
                    already_checked = False

            if not already_checked:
                toggle_lbl = page.locator(s.series_toggle_label).first
                if toggle_lbl.count() > 0:
                    toggle_lbl.click(timeout=15_000)
                    page.wait_for_timeout(800)

            return self._extract_playlist_url(page, fallback_id=created_id["value"])
        except AuthRequiredError:
            raise
        except Exception as exc:
            shot = self._save_screenshot(page, "create_playlist_error")
            raise UploadError(
                f"Ошибка при создании плейлиста-сериала '{title}': {exc}. Скриншот: {shot}"
            ) from exc
        finally:
            if callable(remove_fn):
                try:
                    remove_fn("response", _on_response)
                except Exception:
                    pass

    @property
    def api_cookies_path(self) -> Path:
        """Путь к локальному файлу кук для прямого HTTP API Студии RUTUBE."""
        return self.config.profile_dir / API_COOKIES_FILENAME

    def _export_context_cookies(self, context: Any) -> list[dict[str, Any]]:
        """Считывает куки доменов RUTUBE из контекста Playwright и сохраняет в api_cookies.json."""
        cookies_fn = getattr(context, "cookies", None)
        if not callable(cookies_fn):
            return []
        try:
            raw_cookies = cookies_fn(COOKIE_EXPORT_URLS)
        except TypeError:
            raw_cookies = cookies_fn()
        cookies_list = [dict(c) for c in (raw_cookies or []) if isinstance(c, dict)]
        if cookies_list:
            save_cookies_file(self.api_cookies_path, cookies_list)
        return cookies_list

    def export_cookies(self) -> list[dict[str, Any]]:
        """Открывает профиль .profile/ в headless-режиме и экспортирует куки в api_cookies.json."""
        with self._open_context(headless=True) as context:
            return self._export_context_cookies(context)

    def check_auth_status(self) -> dict[str, Any]:
        """Тихо проверяет активность сессии Студии Rutube в профиле .profile/."""
        with self._open_context(headless=True) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(self.selectors.videos_url, wait_until="domcontentloaded", timeout=60_000)
            try:
                self._ensure_authorized(page)
            except AuthRequiredError as exc:
                return {
                    "authorized": False,
                    "url": str(getattr(page, "url", "") or ""),
                    "reason": str(exc),
                }
            try:
                self._export_context_cookies(context)
            except Exception:
                pass
            return {
                "authorized": True,
                "url": str(getattr(page, "url", "") or ""),
                "reason": None,
            }

    def login(self) -> None:
        """Открывает видимый браузер профиля .profile/ для входа в Студию Rutube."""
        exported: list[dict[str, Any]] = []
        with self._open_context(headless=False) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(self.selectors.studio_url, wait_until="domcontentloaded", timeout=60_000)
            print(
                "Открыто окно браузера со Студией Rutube. "
                "Войдите в свой аккаунт, убедитесь, что открылся кабинет канала, "
                "и закройте окно браузера - сессия сохранится автоматически."
            )
            page.wait_for_event("close", timeout=0)
            try:
                exported = self._export_context_cookies(context)
            except Exception:
                exported = []
        # Если браузер закрыл контекст раньше чтения кук, дочитываем свежие куки из профиля
        if not exported:
            try:
                self.export_cookies()
            except Exception:
                pass

    def inspect_categories(self) -> list[str]:
        """Считывает актуальный список категорий из Студии Rutube и сохраняет в categories.json."""
        with self._open_context(headless=self.config.headless) as context:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(self.selectors.upload_url, wait_until="domcontentloaded", timeout=60_000)
            self._ensure_authorized(page)

            cat_dropdown = page.locator(self.selectors.category_dropdown).last
            cat_dropdown.click(timeout=20_000)
            page.wait_for_timeout(1000)

            raw_items = page.locator(self.selectors.category_option).all_inner_texts()
            categories = [item.strip() for item in raw_items if item and item.strip()]
            unique_categories = list(dict.fromkeys(categories))
            if not unique_categories:
                shot = self._save_screenshot(page, "inspect_categories_empty")
                raise UploadError(
                    f"Не удалось считать категории со страницы Студии Rutube. Скриншот: {shot}"
                )

            target_path = get_writable_categories_path(self.config)
            target_path.parent.mkdir(parents=True, exist_ok=True)
            target_path.write_text(
                json.dumps(unique_categories, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.config.categories_path = target_path
            return unique_categories

    def _enable_series_mode_on_page(
        self,
        page: Any,
        playlist_url: str,
        expected_videos: int = 1,
    ) -> bool:
        s = self.selectors
        match = _PLAYLIST_ID_RE.search(playlist_url or "")
        if not match:
            return False
        studio_pl_url = f"https://studio.rutube.ru/playlist/{match.group(1)}"
        page.goto(studio_pl_url, wait_until="domcontentloaded", timeout=60_000)
        self._ensure_authorized(page)

        actions_btn = page.locator(s.playlist_actions_button).first
        actions_btn.wait_for(state="visible", timeout=30_000)
        page.wait_for_timeout(1500)

        count_loc = page.locator(s.playlist_videos_count).first
        if count_loc.count() > 0:
            raw_count = (count_loc.inner_text() or "").strip()
            if raw_count.isdigit() and int(raw_count) < max(1, expected_videos):
                return False

        # Выстраиваем серии от первой загруженной к последней перед нумерацией сериала
        sort_loc = page.locator(s.playlist_sort_dropdown).first
        if sort_loc.count() > 0 and sort_loc.is_visible():
            try:
                sort_loc.click(timeout=10_000)
                page.wait_for_timeout(500)
                oldest_opt = page.locator(s.playlist_sort_oldest_option).first
                if oldest_opt.count() > 0:
                    oldest_opt.click(timeout=10_000)
                    page.wait_for_timeout(1000)
            except Exception:
                pass

        actions_btn.click(timeout=15_000)
        page.wait_for_timeout(600)

        disable_item = page.locator(s.playlist_disable_series_item).first
        if disable_item.count() > 0 and disable_item.is_visible():
            try:
                actions_btn.click(timeout=10_000)
            except Exception:
                pass
            return True

        enable_item = page.locator(s.playlist_enable_series_item).first
        enable_item.wait_for(state="visible", timeout=15_000)
        enable_item.click(timeout=15_000)
        page.wait_for_timeout(1200)

        season_inputs = page.locator(s.playlist_season_input)
        episode_inputs = page.locator(s.playlist_episode_input)
        try:
            season_inputs.first.wait_for(state="visible", timeout=10_000)
        except Exception:
            return False

        pair_count = min(season_inputs.count(), episode_inputs.count())
        if pair_count == 0:
            return False

        for idx in range(pair_count):
            s_el = season_inputs.nth(idx)
            e_el = episode_inputs.nth(idx)
            self._type_masked_number(page, s_el, "1")
            self._type_masked_number(page, e_el, str(idx + 1))

        self._blur_active(page)
        page.wait_for_timeout(800)

        save_btn = page.locator(s.playlist_save_series_button).first
        try:
            save_btn.wait_for(state="visible", timeout=10_000)
        except Exception:
            return False

        if save_btn.get_attribute("aria-disabled") == "true":
            return False

        save_btn.click(timeout=15_000)
        page.wait_for_timeout(2500)

        actions_btn.click(timeout=15_000)
        page.wait_for_timeout(600)
        verified = disable_item.count() > 0 and disable_item.is_visible()
        try:
            actions_btn.click(timeout=5_000)
        except Exception:
            pass
        return verified

    def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
        """Открывает страницу плейлиста в Студии и включает режим «Сериал», когда серии вышли из модерации."""
        with self._open_context(headless=self.config.headless) as context:
            page = context.pages[0] if context.pages else context.new_page()
            return self._enable_series_mode_on_page(
                page,
                playlist_url,
                expected_videos=expected_videos,
            )

    def create_series_playlist(self, title: str, description: str = "") -> str:
        """Создаёт новый плейлист в Студии Rutube, включает режим «Сериал» и возвращает его URL."""
        with self._open_context(headless=self.config.headless) as context:
            page = context.pages[0] if context.pages else context.new_page()
            return self._create_series_playlist_on_page(page, title=title, description=description)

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
        """Открывает браузер с постоянным профилем и загружает одно видео в Rutube.

        В браузерном режиме привязка к плейлисту выполняется по названию `playlist_title`
        (в QueueWorker передаются оба поля `playlist_title` и `playlist_url`).
        Аргументы `playlist_url` и `on_progress` принимаются для совместимости сигнатуры
        с RutubeApiUploader и HybridRutubeUploader.
        """
        _ = (playlist_url, on_progress)
        with self._open_context(headless=self.config.headless) as context:
            page = context.pages[0] if context.pages else context.new_page()
            return self._upload_on_page(
                page,
                downloaded,
                category=category,
                draft=draft,
                playlist_title=playlist_title,
                title_override=title_override,
                description_override=description_override,
            )
