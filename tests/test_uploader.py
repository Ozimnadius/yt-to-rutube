"""Тесты модуля автоматизации Студии Rutube через Playwright."""

from pathlib import Path

import pytest

from yt2rutube.config import load_config
from yt2rutube.downloader import DownloadedVideo, VideoMetadata
from yt2rutube.uploader import (
    AuthRequiredError,
    RutubeUploader,
    UploadError,
    UploadResult,
)


class FakeLocator:
    """Минимальный двойник локатора Playwright для проверки действий загрузчика."""

    def __init__(self, page: "FakePage", selector: str) -> None:
        self.page = page
        self.selector = selector

    @property
    def first(self) -> "FakeLocator":
        return self

    @property
    def last(self) -> "FakeLocator":
        return self

    def nth(self, index: int) -> "FakeLocator":
        return self

    def count(self) -> int:
        return self.page.selector_counts.get(self.selector, 1)

    def is_visible(self, timeout: int | None = None) -> bool:
        return self.count() > 0 and self.selector not in self.page.hidden_selectors

    def wait_for(self, state: str = "visible", timeout: int | None = None) -> None:
        self.page.events.append(("wait_for", self.selector, state))
        if self.selector in self.page.fail_on:
            raise RuntimeError(f"Элемент не найден: {self.selector}")

    def set_input_files(self, path: str) -> None:
        self.page.events.append(("set_input_files", self.selector, path))

    def fill(self, value: str) -> None:
        self.page.events.append(("fill", self.selector, value))

    def click(self, timeout: int | None = None) -> None:
        if self.selector in self.page.fail_on:
            raise RuntimeError(f"Ошибка клика: {self.selector}")
        self.page.events.append(("click", self.selector, None))

    def inner_text(self, timeout: int | None = None) -> str:
        return self.page.texts.get(self.selector, "")

    def get_attribute(self, name: str, timeout: int | None = None) -> str | None:
        return self.page.attributes.get((self.selector, name))

    def all_inner_texts(self) -> list[str]:
        return self.page.list_texts.get(self.selector, [])

    def filter(self, has_text: str | None = None) -> "FakeLocator":
        return FakeLocator(self.page, f"{self.selector}[text={has_text}]")


class FakePage:
    """Минимальный двойник страницы Playwright для проверки сценариев загрузки."""

    def __init__(self, url: str = "https://studio.rutube.ru/uploader") -> None:
        self.url = url
        self.events: list[tuple[str, str, str | None]] = []
        self.selector_counts: dict[str, int] = {}
        self.hidden_selectors: set[str] = set()
        self.fail_on: set[str] = set()
        self.texts: dict[str, str] = {}
        self.attributes: dict[tuple[str, str], str] = {}
        self.list_texts: dict[str, list[str]] = {}
        self.body_text: str = "Студия Rutube Загрузка видео"

    def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 60_000) -> None:
        self.events.append(("goto", url, None))

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector)

    def get_by_role(self, role: str, name: str | None = None) -> FakeLocator:
        return FakeLocator(self, f"role={role}[name={name}]")

    def get_by_text(self, text: str, exact: bool = False) -> FakeLocator:
        return FakeLocator(self, f"text={text}")

    def content(self) -> str:
        return self.body_text

    def wait_for_timeout(self, ms: int) -> None:
        self.events.append(("wait_ms", str(ms), None))

    def screenshot(self, path: str, full_page: bool = True) -> None:
        Path(path).write_bytes(b"fake-png")
        self.events.append(("screenshot", path, None))


def _make_downloaded(tmp_path: Path, with_thumb: bool = True, title: str = "Тест") -> DownloadedVideo:
    work_dir = tmp_path / "tmp" / "vid1"
    work_dir.mkdir(parents=True, exist_ok=True)
    video_path = work_dir / "video.mp4"
    video_path.write_bytes(b"mp4")
    thumb_path = None
    if with_thumb:
        thumb_path = work_dir / "thumbnail.jpg"
        thumb_path.write_bytes(b"jpg")
    meta = VideoMetadata(
        youtube_id="vid1",
        youtube_url="https://youtu.be/vid1",
        title=title,
        description="Описание " * 20,
        youtube_categories=["Science & Technology"],
        tags=["python"],
        duration_sec=30,
    )
    return DownloadedVideo(
        metadata=meta,
        video_path=video_path,
        thumbnail_path=thumb_path,
        work_dir=work_dir,
    )


def test_detects_auth_redirect_and_raises_auth_required_with_screenshot(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://rutube.ru/login/?next=https://studio.rutube.ru/")
    downloaded = _make_downloaded(tmp_path)

    with pytest.raises(AuthRequiredError):
        uploader._upload_on_page(page, downloaded, category="Технологии и интернет", draft=False)

    screenshots = list(cfg.logs_dir.glob("*.png"))
    assert len(screenshots) == 1


def test_detects_captcha_and_raises_auth_required(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/uploader")
    page.body_text = "Проверка безопасности SmartCaptcha Я не робот"
    downloaded = _make_downloaded(tmp_path)

    with pytest.raises(AuthRequiredError, match="капч|авториз"):
        uploader._upload_on_page(page, downloaded, category="Технологии и интернет", draft=False)


def test_upload_video_fills_fields_truncates_and_publishes(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.title_max_len = 50
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/video/abc123def456/edit")
    page.attributes[(uploader.selectors.video_link, "href")] = "https://rutube.ru/video/abc123def456/"
    long_title = "Очень длинный заголовок видео для проверки безопасной обрезки перед отправкой"
    downloaded = _make_downloaded(tmp_path, with_thumb=True, title=long_title)

    result = uploader._upload_on_page(page, downloaded, category="Технологии и интернет", draft=False)

    assert result == UploadResult(
        rutube_url="https://rutube.ru/video/abc123def456/",
        status="published",
    )
    fills = [(sel, val) for kind, sel, val in page.events if kind == "fill"]
    title_val = next(val for sel, val in fills if sel == uploader.selectors.title_input)
    assert title_val is not None and len(title_val) <= 50

    file_uploads = [path for kind, _sel, path in page.events if kind == "set_input_files"]
    assert str(downloaded.video_path) in file_uploads
    assert str(downloaded.thumbnail_path) in file_uploads

    clicks = [sel for kind, sel, _ in page.events if kind == "click"]
    assert uploader.selectors.publish_button in clicks


def test_upload_video_skips_thumbnail_when_none_and_supports_draft(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/video/draft777/edit")
    downloaded = _make_downloaded(tmp_path, with_thumb=False, title="Черновик")

    result = uploader._upload_on_page(page, downloaded, category="Обучение", draft=True)

    assert result.status == "draft"
    assert "draft777" in result.rutube_url
    file_uploads = [path for kind, _sel, path in page.events if kind == "set_input_files"]
    assert file_uploads == [str(downloaded.video_path)]
    clicks = [sel for kind, sel, _ in page.events if kind == "click"]
    assert uploader.selectors.save_draft_button in clicks
    assert uploader.selectors.publish_button not in clicks


def test_upload_video_saves_screenshot_on_unexpected_error(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/uploader")
    page.fail_on.add(uploader.selectors.publish_button)
    downloaded = _make_downloaded(tmp_path)

    with pytest.raises(UploadError):
        uploader._upload_on_page(page, downloaded, category="Разное", draft=False)

    screenshots = list(cfg.logs_dir.glob("*.png"))
    assert len(screenshots) == 1


def test_open_context_uses_chrome_channel_and_falls_back_to_chromium(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.browser_channel = "chrome"
    uploader = RutubeUploader(cfg)

    launch_calls: list[dict] = []

    class FakeContext:
        pages = []

        def close(self) -> None:
            pass

    class FakeChromium:
        def launch_persistent_context(self, **kwargs):
            launch_calls.append(kwargs)
            if kwargs.get("channel") in {"chrome", "msedge"}:
                raise RuntimeError(f"Channel {kwargs.get('channel')} not installed")
            return FakeContext()

    class FakePW:
        chromium = FakeChromium()

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

    import sys
    import playwright.sync_api as sync_api

    monkeypatch.setattr(sync_api, "sync_playwright", lambda: FakePW())

    with uploader._open_context(headless=True) as ctx:
        assert isinstance(ctx, FakeContext)

    expected_channels = ["chrome", "msedge", None] if sys.platform == "win32" else ["chrome", None]
    assert [c.get("channel") for c in launch_calls] == expected_channels
    assert "--disable-blink-features=AutomationControlled" in launch_calls[0].get("args", [])
    assert "channel" not in launch_calls[-1]


def test_upload_sets_react_inputs_blurs_after_category_and_confirms_crop_modal(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/video/ser001/edit")
    page.attributes[(uploader.selectors.video_link, "href")] = "https://rutube.ru/video/ser001/"
    downloaded = _make_downloaded(tmp_path, with_thumb=True, title="Серия 1")

    eval_calls: list[str] = []
    page.evaluate = lambda script, arg=None: eval_calls.append(str(script))  # type: ignore[attr-defined]

    result = uploader._upload_on_page(
        page,
        downloaded,
        category="Аниме",
        draft=False,
        playlist_title="Демо-сериал",
        title_override="Кастомное название 1",
    )

    assert result.rutube_url == "https://rutube.ru/video/ser001/"
    assert any("activeElement" in script and "blur" in script for script in eval_calls)

    clicks = [sel for kind, sel, _ in page.events if kind == "click"]
    assert uploader.selectors.crop_confirm_button in clicks
    assert any("Демо-сериал" in sel for sel in clicks)


def test_create_series_playlist_enables_series_checkbox_and_returns_plst_url(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/playlist/1000001")
    page.attributes[(uploader.selectors.playlist_public_link, "href")] = (
        "https://rutube.ru/plst/1000001"
    )

    pl_url = uploader._create_series_playlist_on_page(
        page,
        title="Тестовый сериал: все серии",
        description="Все серии подряд",
    )

    assert pl_url == "https://rutube.ru/plst/1000001"
    clicks = [sel for kind, sel, _ in page.events if kind == "click"]
    assert uploader.selectors.series_toggle_label in clicks


def test_check_auth_status_reports_authorized_and_unauthorized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from contextlib import contextmanager

    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)

    ok_page = FakePage(url="https://studio.rutube.ru/videos")
    login_page = FakePage(url="https://rutube.ru/login/")

    class DummyCtx:
        def __init__(self, p):
            self.pages = [p]

    @contextmanager
    def fake_ok_ctx(headless: bool = True):
        yield DummyCtx(ok_page)

    monkeypatch.setattr(uploader, "_open_context", fake_ok_ctx)
    status_ok = uploader.check_auth_status()
    assert status_ok["authorized"] is True
    assert status_ok["reason"] is None

    @contextmanager
    def fake_login_ctx(headless: bool = True):
        yield DummyCtx(login_page)

    monkeypatch.setattr(uploader, "_open_context", fake_login_ctx)
    status_bad = uploader.check_auth_status()
    assert status_bad["authorized"] is False
    assert status_bad["reason"] is not None


def test_create_playlist_targets_portal_dialog_instead_of_background_create_button(
    tmp_path: Path,
) -> None:
    """Регрессия: фоновая кнопка 'Создать плейлист' идёт в DOM раньше портала и перекрыта оверлеем."""
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/playlists")

    legacy_combo = (
        '[role="dialog"] button:has-text("Создать"), '
        '[role="dialog"] button:has-text("Сохранить"), button:has-text("Создать")'
    )
    page.fail_on.add(legacy_combo)
    page.fail_on.add('button:has-text("Создать")')
    page.attributes[(uploader.selectors.playlist_public_link, "href")] = (
        "https://rutube.ru/plst/2026999"
    )

    pl_url = uploader._create_series_playlist_on_page(
        page,
        title="Демо-сериал (1-4 сезон)",
    )
    assert pl_url == "https://rutube.ru/plst/2026999"


def test_upload_extracts_video_url_before_modal_closes_and_uses_full_upload_timeout(
    tmp_path: Path,
) -> None:
    """После клика 'Опубликовать' модалка закрывается и URL страницы остаётся /videos."""
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_timeout_ms = 1_800_000
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/videos")
    page.attributes[(uploader.selectors.video_link, "href")] = (
        "https://rutube.ru/video/real_video_hash_123/"
    )
    downloaded = _make_downloaded(tmp_path, with_thumb=True, title="Серия 1")

    captured_publish_timeouts: list[int | None] = []

    class PublishSpyLocator(FakeLocator):
        def click(self, timeout: int | None = None) -> None:
            if "Опубликовать" in self.selector:
                captured_publish_timeouts.append(timeout)
                self.page.attributes.pop((uploader.selectors.video_link, "href"), None)
            super().click(timeout=timeout)

    page.locator = lambda sel: PublishSpyLocator(page, sel)  # type: ignore[assignment]

    res = uploader._upload_on_page(
        page,
        downloaded,
        category="Аниме",
        draft=False,
        playlist_title="Демо-сериал",
    )

    assert res.rutube_url == "https://rutube.ru/video/real_video_hash_123/"
    assert captured_publish_timeouts == [1_800_000]


def test_upload_opens_from_videos_page_waits_for_100_percent_and_retries_detached_input(
    tmp_path: Path,
) -> None:
    """Регрессия: /uploader переоткрывал попап поверх редактора (detached DOM), а публикация должна ждать 100%."""
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/videos")
    page.attributes[(uploader.selectors.video_link, "href")] = "https://rutube.ru/video/ep1_ok/"
    downloaded = _make_downloaded(tmp_path, with_thumb=False, title="Серия 1")

    content_states = iter(
        [
            "Студия Rutube",
            "Загрузка 14%",
            "Загрузка 73%",
            "Загрузка завершена Обработка видео",
            "Загрузка завершена Обработка видео",
        ]
    )
    last_state = {"val": "Загрузка завершена"}

    def dynamic_content() -> str:
        try:
            last_state["val"] = next(content_states)
        except StopIteration:
            pass
        return last_state["val"]

    page.content = dynamic_content  # type: ignore[method-assign]

    detached_once = {"failed": False}

    class FlakyTitleLocator(FakeLocator):
        def fill(self, value: str) -> None:
            if "title" in self.selector and not detached_once["failed"]:
                detached_once["failed"] = True
                raise RuntimeError("element was detached from the DOM")
            super().fill(value)

    page.locator = lambda sel: FlakyTitleLocator(page, sel)  # type: ignore[assignment]

    res = uploader._upload_on_page(page, downloaded, category="Аниме", draft=False)

    assert res.rutube_url == "https://rutube.ru/video/ep1_ok/"
    gotos = [url for kind, url, _ in page.events if kind == "goto"]
    assert gotos[0] == uploader.selectors.videos_url
    # Должен был дождаться исчезновения 'Загрузка 14%' и 'Загрузка 73%' до клика Опубликовать
    assert last_state["val"].startswith("Загрузка завершена")


def test_enable_series_mode_fills_season_and_episode_inputs_and_verifies_server_save(
    tmp_path: Path,
) -> None:
    """Регрессия: кнопка 'Сохранить сезоны и серии' заблокирована до ввода Сезон=1, Серия=1..N."""
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/playlist/1000002")
    s = uploader.selectors
    page.texts[s.playlist_videos_count] = "4"
    page.selector_counts[s.playlist_disable_series_item] = 0
    page.selector_counts[s.playlist_season_input] = 4
    page.selector_counts[s.playlist_episode_input] = 4
    page.attributes[(s.playlist_save_series_button, "aria-disabled")] = "true"

    filled_seasons: list[str] = []
    filled_episodes: list[str] = []

    class SeriesSaveLocator(FakeLocator):
        def fill(self, value: str) -> None:
            if self.selector == s.playlist_season_input:
                filled_seasons.append(value)
            elif self.selector == s.playlist_episode_input:
                filled_episodes.append(value)
            if len(filled_seasons) >= 4 and len(filled_episodes) >= 4:
                self.page.attributes[(s.playlist_save_series_button, "aria-disabled")] = "false"
            super().fill(value)

        def click(self, timeout: int | None = None) -> None:
            if self.selector == s.playlist_save_series_button:
                if self.page.attributes.get((s.playlist_save_series_button, "aria-disabled")) == "true":
                    raise RuntimeError("Кнопка сохранения заблокирована")
                self.page.selector_counts[s.playlist_disable_series_item] = 1
            super().click(timeout=timeout)

    page.locator = lambda sel: SeriesSaveLocator(page, sel)  # type: ignore[assignment]

    ready = uploader._enable_series_mode_on_page(
        page,
        "https://rutube.ru/plst/1000002",
        expected_videos=4,
    )
    assert ready is True
    assert filled_seasons == ["1", "1", "1", "1"]
    assert filled_episodes == ["1", "2", "3", "4"]

    # А если кнопка сохранения так и осталась заблокированной - обязан вернуть False, а не True!
    broken_page = FakePage(url="https://studio.rutube.ru/playlist/1000002")
    broken_page.texts[s.playlist_videos_count] = "4"
    broken_page.selector_counts[s.playlist_disable_series_item] = 0
    broken_page.attributes[(s.playlist_save_series_button, "aria-disabled")] = "true"
    assert (
        uploader._enable_series_mode_on_page(
            broken_page,
            "https://rutube.ru/plst/1000002",
            expected_videos=4,
        )
        is False
    )


def test_enable_series_mode_returns_false_while_videos_still_on_moderation(
    tmp_path: Path,
) -> None:
    """Пока видео на модерации RUTUBE, playlist-videos-count меньше expected_videos -> ждём."""
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/playlist/1000002")
    page.texts[uploader.selectors.playlist_videos_count] = "0"

    ready = uploader._enable_series_mode_on_page(
        page,
        "https://rutube.ru/plst/1000002",
        expected_videos=4,
    )
    assert ready is False


def test_upload_waits_for_async_spa_header_and_crop_modal_instead_of_skipping_zero_count(
    tmp_path: Path,
) -> None:
    """Регрессия: на старте SPA count() == 0 до wait_for('visible'); нельзя пропускать '+ Добавить' и 'Готово'."""
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/videos")
    page.attributes[(uploader.selectors.video_link, "href")] = "https://rutube.ru/video/spa_ok/"
    downloaded = _make_downloaded(tmp_path, with_thumb=True, title="Серия SPA")

    # До явного wait_for элементы SPA ещё не смонтированы (count == 0)
    s = uploader.selectors
    page.selector_counts[s.header_add_button] = 0
    page.selector_counts[s.menu_upload_video] = 0
    page.selector_counts[s.video_file_input] = 0
    page.selector_counts[s.crop_confirm_button] = 0

    class AsyncSpaLocator(FakeLocator):
        def wait_for(self, state: str = "visible", timeout: int | None = None) -> None:
            # Элемент появляется асинхронно во время ожидания wait_for
            if self.selector == s.header_add_button:
                self.page.selector_counts[s.header_add_button] = 1
            elif self.selector == s.menu_upload_video:
                self.page.selector_counts[s.menu_upload_video] = 1
            elif self.selector == s.video_file_input:
                if (
                    self.page.selector_counts.get(s.header_add_button, 0) == 0
                    or self.page.selector_counts.get(s.menu_upload_video, 0) == 0
                ):
                    raise RuntimeError("Timeout waiting for video_file_input because +Добавить was skipped")
                self.page.selector_counts[s.video_file_input] = 1
            elif self.selector == s.crop_confirm_button:
                self.page.selector_counts[s.crop_confirm_button] = 1
            super().wait_for(state=state, timeout=timeout)

        def click(self, timeout: int | None = None) -> None:
            if self.page.selector_counts.get(self.selector, 1) == 0:
                raise RuntimeError(f"Клик без ожидания появления: {self.selector}")
            super().click(timeout=timeout)

    page.locator = lambda sel: AsyncSpaLocator(page, sel)  # type: ignore[assignment]

    res = uploader._upload_on_page(page, downloaded, category="Аниме", draft=False)

    assert res.rutube_url == "https://rutube.ru/video/spa_ok/"
    clicks = [sel for kind, sel, _ in page.events if kind == "click"]
    assert s.header_add_button in clicks
    assert s.menu_upload_video in clicks
    assert s.crop_confirm_button in clicks


def test_upload_normalizes_temporary_private_moderation_link_for_public_video(
    tmp_path: Path,
) -> None:
    """Во время перекодирования Студия отдаёт /video/private/<32hex>/?p=..., который становится /video/<32hex>/."""
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)
    page = FakePage(url="https://studio.rutube.ru/videos")
    page.attributes[(uploader.selectors.video_link, "href")] = (
        "https://rutube.ru/video/private/00112233445566778899aabbccddeeff/?p=demoPrivateToken01"
    )
    downloaded = _make_downloaded(tmp_path, with_thumb=False, title="Серия 1")

    res_pub = uploader._upload_on_page(page, downloaded, category="Аниме", draft=False)
    assert res_pub.rutube_url == "https://rutube.ru/video/00112233445566778899aabbccddeeff/"

