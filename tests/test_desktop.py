"""Модульные и интеграционные тесты десктопного режима pywebview + системный трей."""

from __future__ import annotations

import builtins
import logging
import socket
import sys
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from yt2rutube import desktop as desktop_module
from yt2rutube import tray as tray_module
from yt2rutube.config import load_config, save_config_overrides
from yt2rutube.desktop import (
    DEFAULT_WINDOW_HEIGHT,
    DEFAULT_WINDOW_WIDTH,
    MIN_WINDOW_SIZE,
    UVICORN_GRACEFUL_SHUTDOWN_SEC,
    WINDOW_TITLE,
    DesktopApp,
    DesktopInitError,
    ExternalLinkApi,
    is_external_http_url,
    wait_for_server_ready,
)
from yt2rutube.git_sync import GitSyncResult
from yt2rutube.tray import create_tray_icon, run_tray_app
from yt2rutube.worker import QueueWorker


class _FakeEvent:
    def __init__(self) -> None:
        self.handlers: list[Any] = []
        self._ev = threading.Event()

    def __iadd__(self, fn: Any) -> "_FakeEvent":
        self.handlers.append(fn)
        return self

    def trigger(self, *args: Any) -> list[Any]:
        self._ev.set()
        return [fn(*args) for fn in list(self.handlers)]

    def is_set(self) -> bool:
        return self._ev.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        return self._ev.wait(timeout)


class _FakeEventContainer:
    def __init__(self) -> None:
        self.initialized = _FakeEvent()
        self.before_show = _FakeEvent()
        self.closing = _FakeEvent()
        self.shown = _FakeEvent()


class _FakeNetEvent:
    """Имитация .NET-события WebView2.NavigationStarting / FormClosing с поддержкой += и -=."""

    def __init__(self) -> None:
        self.handlers: list[Any] = []

    def __iadd__(self, handler: Any) -> "_FakeNetEvent":
        self.handlers.append(handler)
        return self

    def __isub__(self, handler: Any) -> "_FakeNetEvent":
        if handler in self.handlers:
            self.handlers.remove(handler)
        return self

    def fire(self, sender: Any, args: Any) -> None:
        for handler in list(self.handlers):
            handler(sender, args)


class _FakeWebView2Control:
    def __init__(self) -> None:
        self.NavigationStarting = _FakeNetEvent()


class _FakeNavigationArgs:
    def __init__(self, uri: str) -> None:
        self.Uri = uri
        self.Cancel = False


class _FakeNativeForm:
    """Имитация WinForms BrowserForm для проверки потокобезопасности Invoke и состояний окна."""

    def __init__(
        self,
        *,
        handle: int = 123456,
        window_state: str = "Normal",
        invoke_required: bool = True,
        is_disposed: bool = False,
    ) -> None:
        self.Handle = handle
        self.WindowState = window_state
        self.InvokeRequired = invoke_required
        self.IsDisposed = is_disposed
        self.Disposing = False
        self.Visible = True
        self.webview = _FakeWebView2Control()
        self.invoke_calls = 0
        self.show_calls = 0
        self.activate_calls = 0
        self.restore_calls = 0
        self.in_gui_thread = not invoke_required

    def Invoke(self, fn: Any) -> Any:
        self.invoke_calls += 1
        prev_flag = self.in_gui_thread
        prev_req = self.InvokeRequired
        self.in_gui_thread = True
        self.InvokeRequired = False
        try:
            return fn()
        finally:
            self.in_gui_thread = prev_flag
            self.InvokeRequired = prev_req

    def Show(self) -> None:
        assert self.in_gui_thread, "Show() вызван вне GUI-потока!"
        self.show_calls += 1
        self.Visible = True

    def Activate(self) -> None:
        assert self.in_gui_thread, "Activate() вызван вне GUI-потока!"
        self.activate_calls += 1

    def Restore(self) -> None:
        assert self.in_gui_thread, "Restore() вызван вне GUI-потока!"
        self.restore_calls += 1


class _FakeWindow:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.events = _FakeEventContainer()
        self.native: Any = None
        self.hidden = bool(kwargs.get("hidden", False))
        self.show_calls = 0
        self.hide_calls = 0
        self.restore_calls = 0
        self.destroy_calls = 0
        self.destroyed = False

    def show(self) -> None:
        self.show_calls += 1
        self.hidden = False

    def hide(self) -> None:
        self.hide_calls += 1
        self.hidden = True

    def restore(self) -> None:
        self.restore_calls += 1

    def destroy(self) -> None:
        self.destroy_calls += 1
        # Имитируем реальный pywebview: destroy запускает closing перед окончательным закрытием
        results = self.events.closing.trigger()
        if False not in results:
            self.destroyed = True


class _FakeWebviewModule:
    def __init__(
        self,
        *,
        on_start: Any = None,
        start_error: Exception | None = None,
        native_factory: Any = None,
    ) -> None:
        self.settings: dict[str, Any] = {}
        self.windows: list[_FakeWindow] = []
        self.created_kwargs: list[dict[str, Any]] = []
        self.start_kwargs: dict[str, Any] | None = None
        self._on_start = on_start
        self._start_error = start_error
        self._native_factory = native_factory

    def create_window(self, title: str, **kwargs: Any) -> _FakeWindow:
        payload = {"title": title, **kwargs}
        self.created_kwargs.append(payload)
        win = _FakeWindow(**payload)
        self.windows.append(win)
        return win

    def start(self, **kwargs: Any) -> None:
        self.start_kwargs = dict(kwargs)
        if self._start_error is not None:
            raise self._start_error
        win = self.windows[0]
        init_res = win.events.initialized.trigger("edgechromium")
        if False in init_res:
            return
        if self._native_factory is not None:
            win.native = self._native_factory()
        win.events.before_show.trigger()
        win.events.shown.trigger()
        if self._on_start is not None:
            self._on_start(win)


class _FakeMenuItem:
    def __init__(
        self,
        text: str,
        action: Any = None,
        checked: Any = None,
        default: bool = False,
    ) -> None:
        self.text = text
        self.action = action
        self.checked = checked
        self.default = default


class _FakeMenu:
    SEPARATOR = object()

    def __init__(self, *items: Any) -> None:
        self.items = list(items)


class _FakeIcon:
    def __init__(self, name: str, icon: Any, title: str, menu: _FakeMenu) -> None:
        self.name = name
        self.icon = icon
        self.title = title
        self.menu = menu
        self.visible = False
        self.detached_started = False
        self.setup_received = False
        self.stopped = False
        self.stop_called_after_setup = False
        self.notifications: list[tuple[str, str]] = []

    def run_detached(self, setup: Any = None) -> None:
        self.detached_started = True
        if setup is not None:
            self.setup_received = True
            setup(self)
        else:
            self.visible = True

    def stop(self) -> None:
        self.stop_called_after_setup = self.visible
        self.stopped = True

    def notify(self, text: str, title: str = "") -> None:
        self.notifications.append((text, title))

    def update_menu(self) -> None:
        pass


class _FakePystrayModule:
    Menu = _FakeMenu
    MenuItem = _FakeMenuItem
    Icon = _FakeIcon


class _FakeUvicornConfig:
    def __init__(self, app: Any, **kwargs: Any) -> None:
        self.app = app
        self.kwargs = kwargs


class _FakeUvicornServer:
    def __init__(self, config: _FakeUvicornConfig) -> None:
        self.config = config
        self.should_exit = False
        self.force_exit = False
        self.started = False

    def run(self) -> None:
        self.started = True


class _FakeUvicornModule:
    Config = _FakeUvicornConfig
    Server = _FakeUvicornServer


class _FakeWorker:
    def __init__(self, root_dir: Path) -> None:
        self.root_dir = root_dir
        self.listeners: list[Any] = []
        self.stopped = False
        self.stop_timeout: float | None = None

    def add_state_listener(self, cb: Any) -> None:
        self.listeners.append(cb)

    def start(self) -> None:
        pass

    def stop(self, timeout: float = 3.0) -> None:
        self.stopped = True
        self.stop_timeout = timeout

    def enqueue_next_slot_now(self) -> None:
        pass

    def open_rutube_login(self, blocking: bool = False) -> None:
        pass


def test_external_link_api_allows_only_strict_http_and_https() -> None:
    opened: list[str] = []
    api = ExternalLinkApi(opener=opened.append)

    assert api.open_external("https://www.youtube.com/watch?v=abc123") is True
    assert api.open_external("http://rutube.ru/video/123/") is True
    assert api.open_external("  https://studio.rutube.ru/videos  ") is True
    assert api.open_external("http://[::1]:8765/test") is True

    # Небезопасные схемы, пробелы, табуляция, управляющие символы и пустой хост отклоняются
    for bad in (
        "file:///C:/Windows/win.ini",
        "javascript:alert(1)",
        "JAVASCRIPT:void(0)",
        "data:text/html,<script>alert(1)</script>",
        "mailto:test@example.com",
        "ftp://example.com/file",
        "/relative/path",
        "",
        "   ",
        "https://example.com/a b",
        "https://example.com/\tfoo",
        "https://example.com/bad\nline",
        "https://example.com/ctrl\x07char",
        "https://example.com/del\x7fchar",
        "https://:8080/test",
        "https://",
        "https://[::1/bad-ipv6",
    ):
        assert api.open_external(bad) is False, f"Ожидался отказ для {bad!r}"

    assert opened == [
        "https://www.youtube.com/watch?v=abc123",
        "http://rutube.ru/video/123/",
        "https://studio.rutube.ru/videos",
        "http://[::1]:8765/test",
    ]


def test_is_external_http_url_distinguishes_local_ipv4_ipv6_and_external_origins() -> None:
    local = "http://127.0.0.1:8765"

    assert is_external_http_url("http://127.0.0.1:8765/", local) is False
    assert is_external_http_url("http://127.0.0.1:8765/api/state", local) is False
    assert is_external_http_url("http://localhost:8765/", local) is False
    assert is_external_http_url("http://[::1]:8765/", local) is False
    assert is_external_http_url("http://127.0.0.1:8765/", "http://[::1]:8765") is False
    assert is_external_http_url("about:blank", local) is False
    assert is_external_http_url("file:///C:/test.html", local) is False

    assert is_external_http_url("https://www.youtube.com/watch?v=test", local) is True
    assert is_external_http_url("https://rutube.ru/video/abc/", local) is True
    assert is_external_http_url("http://127.0.0.1:9999/", local) is True
    assert is_external_http_url("http://[::1]:9999/", local) is True


def test_desktop_app_closing_hides_window_instead_of_quitting_and_notifies_once(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    app = DesktopApp(cfg)
    fake_win = _FakeWindow(title=WINDOW_TITLE, hidden=False)
    fake_icon = _FakeIcon("yt-to-rutube", None, "title", _FakeMenu())
    app.window = fake_win
    app.tray_icon = fake_icon

    assert app.handle_closing() is False
    assert fake_win.hide_calls == 1
    assert fake_win.hidden is True
    assert len(fake_icon.notifications) == 1
    assert "свёрнуто в трей" in fake_icon.notifications[0][0].lower()

    fake_win.show()
    assert app.handle_closing() is False
    assert fake_win.hide_calls == 2
    assert len(fake_icon.notifications) == 1


def test_desktop_app_quit_sets_allow_close_destroys_window_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    created_workers: list[_FakeWorker] = []

    def _make_worker(root: Path) -> _FakeWorker:
        w = _FakeWorker(root)
        created_workers.append(w)
        return w

    app_holder: dict[str, DesktopApp] = {}

    def _on_webview_start(win: _FakeWindow) -> None:
        desktop = app_holder["app"]
        assert win.events.closing.trigger() == [False]
        assert win.hide_calls == 1
        assert win.destroyed is False

        menu_items = [it for it in desktop.tray_icon.menu.items if isinstance(it, _FakeMenuItem)]
        assert menu_items[0].text == "Открыть окно приложения"
        assert menu_items[0].default is True
        assert menu_items[1].text == "Открыть в браузере"
        menu_items[0].action(desktop.tray_icon, menu_items[0])
        assert win.show_calls == 1
        assert win.restore_calls == 1

        quit_item = [it for it in menu_items if it.text == "Выход"][0]
        quit_item.action(desktop.tray_icon, quit_item)

    fake_wv = _FakeWebviewModule(on_start=_on_webview_start)
    monkeypatch.setattr(desktop_module, "set_windows_app_user_model_id", lambda *_a: True)

    desktop = DesktopApp(
        cfg,
        open_on_start=True,
        webview_module=fake_wv,
        pystray_module=_FakePystrayModule,
        uvicorn_module=_FakeUvicornModule,
        worker_factory=_make_worker,
        server_checker=lambda *_a, **_kw: True,
    )
    app_holder["app"] = desktop

    code = desktop.run()
    assert code == 0

    assert len(fake_wv.created_kwargs) == 1
    win_kw = fake_wv.created_kwargs[0]
    assert win_kw["title"] == WINDOW_TITLE
    assert "\u2014" not in win_kw["title"]
    assert "\u2013" not in win_kw["title"]
    assert win_kw["width"] == DEFAULT_WINDOW_WIDTH
    assert win_kw["height"] == DEFAULT_WINDOW_HEIGHT
    assert win_kw["min_size"] == MIN_WINDOW_SIZE
    assert win_kw["resizable"] is True
    assert win_kw["hidden"] is False
    assert isinstance(win_kw["js_api"], ExternalLinkApi)
    assert fake_wv.settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] is True

    assert fake_wv.start_kwargs is not None
    assert fake_wv.start_kwargs["private_mode"] is False
    assert Path(fake_wv.start_kwargs["storage_path"]) == (cfg.profile_dir / "webview2").resolve()
    assert Path(fake_wv.start_kwargs["storage_path"]).is_dir()
    if sys.platform == "win32":
        assert fake_wv.start_kwargs["gui"] == "edgechromium"
    assert str(fake_wv.start_kwargs.get("icon", "")).endswith("favicon.ico")

    assert desktop.uv_server.config.kwargs["timeout_graceful_shutdown"] == UVICORN_GRACEFUL_SHUTDOWN_SEC
    assert desktop.allow_close is True
    assert desktop.window.destroy_calls == 1
    assert desktop.window.destroyed is True
    assert desktop.uv_server.should_exit is True
    assert created_workers[0].stopped is True
    assert desktop.tray_icon.detached_started is True
    assert desktop.tray_icon.setup_received is True
    assert desktop.tray_icon.stop_called_after_setup is True
    assert desktop.tray_icon.stopped is True


def test_desktop_app_native_show_uses_invoke_preserves_maximized_and_restores_minimized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    app = DesktopApp(cfg)
    win = _FakeWindow(title=WINDOW_TITLE, hidden=True)
    win.events.shown.trigger()
    app.window = win
    app._window_started = True

    restored_hwnds: list[int] = []
    brought_hwnds: list[int] = []
    monkeypatch.setattr(desktop_module, "_win32_is_iconic", lambda _h: False)
    monkeypatch.setattr(desktop_module, "_win32_restore_window", lambda h: restored_hwnds.append(h) or True)
    monkeypatch.setattr(desktop_module, "_win32_bring_to_front", lambda h: brought_hwnds.append(h) or True)

    # 1. Окно было развёрнуто (Maximized), затем скрыто по X -> Invoke вызван, SW_RESTORE НЕ вызывается
    native_max = _FakeNativeForm(handle=5001, window_state="Maximized", invoke_required=True)
    win.native = native_max
    assert app.show_window() is True
    assert native_max.invoke_calls == 1
    assert native_max.show_calls == 1
    assert native_max.activate_calls == 1
    assert restored_hwnds == []
    assert brought_hwnds == [5001]
    assert win.restore_calls == 0

    # 2. Окно свёрнуто кнопкой _ (Minimized) -> Invoke вызван, SW_RESTORE возвращает исходный Maximized
    native_min = _FakeNativeForm(handle=5002, window_state="Minimized", invoke_required=True)
    win.native = native_min
    assert app.show_window() is True
    assert native_min.invoke_calls == 1
    assert native_min.show_calls == 1
    assert native_min.activate_calls == 1
    assert restored_hwnds == [5002]
    assert brought_hwnds == [5001, 5002]
    assert win.restore_calls == 0

    # 3. Уничтожающаяся форма (IsDisposed=True) -> безопасный отказ без вызовов Show/Invoke
    native_disposed = _FakeNativeForm(handle=5003, invoke_required=True, is_disposed=True)
    win.native = native_disposed
    assert app.show_window() is False
    assert native_disposed.invoke_calls == 0
    assert native_disposed.show_calls == 0


def test_desktop_app_navigation_starting_guard_attaches_once_via_invoke_and_blocks_external(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    opened: list[str] = []
    native = _FakeNativeForm(handle=777, invoke_required=True)

    def _on_start(_win: _FakeWindow) -> None:
        # Имитируем повторную попытку подключения после before_show и shown -> дубля не должно быть
        assert desktop._ensure_external_navigation_guard() is False

    fake_wv = _FakeWebviewModule(on_start=_on_start, native_factory=lambda: native)
    monkeypatch.setattr(desktop_module, "set_windows_app_user_model_id", lambda *_a: True)

    desktop = DesktopApp(
        cfg,
        webview_module=fake_wv,
        pystray_module=_FakePystrayModule,
        uvicorn_module=_FakeUvicornModule,
        worker_factory=_FakeWorker,
        server_checker=lambda *_a, **_kw: True,
        external_opener=opened.append,
    )

    assert desktop.run() == 0
    assert desktop.nav_guard_attached is True
    assert native.invoke_calls == 1
    assert len(native.webview.NavigationStarting.handlers) == 1

    # Внешний URL -> Cancel=True и открытие в системном браузере
    ext_args = _FakeNavigationArgs("https://rutube.ru/video/abc/")
    native.webview.NavigationStarting.fire(native.webview, ext_args)
    assert ext_args.Cancel is True
    assert opened == ["https://rutube.ru/video/abc/"]

    # Локальный URL (включая ::1 на том же порту) -> Cancel=False
    local_args_v4 = _FakeNavigationArgs(f"http://127.0.0.1:{cfg.web_port}/api/state")
    local_args_v6 = _FakeNavigationArgs(f"http://[::1]:{cfg.web_port}/")
    native.webview.NavigationStarting.fire(native.webview, local_args_v4)
    native.webview.NavigationStarting.fire(native.webview, local_args_v6)
    assert local_args_v4.Cancel is False
    assert local_args_v6.Cancel is False
    assert opened == ["https://rutube.ru/video/abc/"]


def test_desktop_app_early_quit_and_show_before_shown_do_not_block(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    app = DesktopApp(cfg)
    win = _FakeWindow(title=WINDOW_TITLE, hidden=False)
    app.window = win

    # До наступления shown show_window() не должен висеть 20 с (ждёт короткий таймаут и возвращает False)
    t0 = time.monotonic()
    assert app._wait_window_shown_briefly(timeout=0.05) is False
    assert time.monotonic() - t0 < 0.5

    # Ранний request_quit() до shown не вызывает destroy() синхронно, но отменяет старт и закрывает при shown
    app.request_quit()
    assert app.allow_close is True
    assert win.destroy_calls == 0
    assert app._on_window_initialized("edgechromium") is False

    # Если shown всё же сработал при allow_close=True, окно уничтожается немедленно
    app._on_window_shown()
    assert win.destroy_calls == 1


def test_desktop_app_shutdown_waits_for_tray_ready_and_forces_exit_on_hung_server(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    app = DesktopApp(cfg)

    events_order: list[str] = []

    class _DelayedTrayIcon:
        def __init__(self) -> None:
            self.visible = False

        def run_detached(self, setup: Any = None) -> None:
            def _bg() -> None:
                time.sleep(0.05)
                if setup is not None:
                    setup(self)
                events_order.append("setup_done")

            threading.Thread(target=_bg, daemon=True).start()

        def stop(self) -> None:
            events_order.append("stop_called")

    class _StubbornServer:
        def __init__(self) -> None:
            self.should_exit = False
            self.force_exit = False
            self._release = threading.Event()

        def run(self) -> None:
            while not self.force_exit:
                if self._release.wait(0.02):
                    break

    app.tray_icon = _DelayedTrayIcon()
    app._start_tray_detached()

    stubborn = _StubbornServer()
    app.uv_server = stubborn
    app.server_thread = threading.Thread(target=stubborn.run, daemon=True)
    app.server_thread.start()

    # Ускоряем тест: уменьшим таймаут первого join не меняя логику, проверив реальный force_exit
    app.shutdown()
    assert events_order == ["setup_done", "stop_called"]
    assert app.tray_icon.visible is True
    assert stubborn.should_exit is True
    assert stubborn.force_exit is True
    assert not app.server_thread.is_alive()


def test_desktop_app_releases_real_tcp_port_on_init_error_with_open_sse(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Реальный uvicorn + открытый SSE /api/events: при DesktopInitError порт быстро освобождается для повтора."""
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]

    save_config_overrides(tmp_path, {"web_host": "127.0.0.1", "web_port": free_port})
    cfg = load_config(root_dir=tmp_path)

    sse_connected = threading.Event()
    sse_stop = threading.Event()

    def _hold_sse() -> None:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{free_port}/api/events", timeout=10.0) as resp:
                if resp.status == 200:
                    sse_connected.set()
                while not sse_stop.is_set():
                    if not resp.read(64):
                        break
        except Exception:
            pass

    class _FailingAfterSseWebview(_FakeWebviewModule):
        def start(self, **kwargs: Any) -> None:
            self.start_kwargs = dict(kwargs)
            t = threading.Thread(target=_hold_sse, daemon=True)
            t.start()
            assert sse_connected.wait(timeout=5.0), "SSE-клиент не подключился к тестовому серверу"
            raise RuntimeError("WebView2 failed with open SSE")

    def _safe_worker(root: Path) -> QueueWorker:
        noop = lambda *_a, **_kw: GitSyncResult("up_to_date", False, False, None, "ok")
        return QueueWorker(root_dir=root, git_puller=noop, git_pusher=noop)

    monkeypatch.setattr(desktop_module, "set_windows_app_user_model_id", lambda *_a: True)

    desktop = DesktopApp(
        cfg,
        webview_module=_FailingAfterSseWebview(),
        pystray_module=_FakePystrayModule,
        worker_factory=_safe_worker,
    )

    t0 = time.monotonic()
    with pytest.raises(DesktopInitError, match="WebView2 failed with open SSE"):
        desktop.run()
    elapsed = time.monotonic() - t0
    sse_stop.set()

    # Убеждаемся, что сервер завершился быстро (не завис на 15-секундном keep-alive) и освободил порт
    assert elapsed < 6.0
    assert desktop.tray_icon.stopped is True
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as rebind_sock:
        rebind_sock.bind(("127.0.0.1", free_port))


def test_desktop_app_open_on_start_false_creates_hidden_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    fake_wv = _FakeWebviewModule()
    monkeypatch.setattr(desktop_module, "set_windows_app_user_model_id", lambda *_a: True)

    desktop = DesktopApp(
        cfg,
        open_on_start=False,
        webview_module=fake_wv,
        pystray_module=_FakePystrayModule,
        uvicorn_module=_FakeUvicornModule,
        worker_factory=_FakeWorker,
        server_checker=lambda *_a, **_kw: True,
    )

    assert desktop.run() == 0
    assert fake_wv.created_kwargs[0]["hidden"] is True


def test_desktop_app_show_window_respects_allow_close(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    app = DesktopApp(cfg)
    assert app.show_window() is False

    win = _FakeWindow(title=WINDOW_TITLE, hidden=True)
    win.events.shown.trigger()
    app.window = win
    app._window_started = True
    assert app.show_window() is True
    assert win.show_calls == 1
    assert win.restore_calls == 1

    app.request_quit()
    assert app.allow_close is True
    assert app.show_window() is False


def test_run_tray_app_reuses_existing_desktop_instance_and_respects_open_on_start_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    opened_browser: list[tuple[str, bool]] = []
    show_requests: list[tuple[str, int]] = []

    monkeypatch.setattr(tray_module, "is_server_running", lambda _h, _p, timeout=1.5: True)
    monkeypatch.setattr(
        tray_module,
        "open_panel_in_browser",
        lambda url, app_window=False: opened_browser.append((url, app_window)),
    )

    def _show_ok(host: str, port: int, timeout: float = 1.5) -> bool:
        show_requests.append((host, port))
        return True

    monkeypatch.setattr(tray_module, "request_window_show", _show_ok)

    # 1. open_on_start=False при уже запущенном сервере -> ничего не открывает и не будит окно
    assert run_tray_app(cfg, open_on_start=False, browser_mode=False) == 0
    assert show_requests == []
    assert opened_browser == []

    # 2. open_on_start=True -> вызывает request_window_show, браузер НЕ открывается
    assert run_tray_app(cfg, open_on_start=True, browser_mode=False) == 0
    assert show_requests == [(cfg.web_host, cfg.web_port)]
    assert opened_browser == []

    # 3. Работает браузерный сервер -> request_window_show вернул False, откат на браузер
    monkeypatch.setattr(tray_module, "request_window_show", lambda _h, _p, timeout=1.5: False)
    assert run_tray_app(cfg, open_on_start=True, app_window=True, browser_mode=False) == 0
    assert opened_browser == [(f"http://{cfg.web_host}:{cfg.web_port}", True)]


def test_tray_menu_open_in_browser_and_show_desktop_fallback(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    worker = _FakeWorker(tmp_path)
    opened_browser: list[tuple[str, bool]] = []
    show_result = {"ok": False}

    icon = create_tray_icon(
        config=cfg,
        worker=worker,
        panel_url="http://127.0.0.1:8765",
        on_quit=lambda *_a: None,
        pystray_module=_FakePystrayModule,
        desktop_show_callback=lambda: show_result["ok"],
        browser_opener=lambda url, app_window=False: opened_browser.append((url, app_window)),
    )
    items = [it for it in icon.menu.items if isinstance(it, _FakeMenuItem)]
    open_app_item = items[0]
    open_browser_item = items[1]
    assert open_app_item.text == "Открыть окно приложения"
    assert open_browser_item.text == "Открыть в браузере"

    # 1. Нажатие «Открыть в браузере» всегда открывает системный браузер
    open_browser_item.action(icon, open_browser_item)
    assert opened_browser == [("http://127.0.0.1:8765", False)]

    # 2. Если desktop_show_callback() вернул False -> «Открыть окно приложения» откатывается в браузер
    open_app_item.action(icon, open_app_item)
    assert opened_browser == [("http://127.0.0.1:8765", False), ("http://127.0.0.1:8765", False)]

    # 3. Если desktop_show_callback() вернул True -> браузер больше не открывается
    show_result["ok"] = True
    open_app_item.action(icon, open_app_item)
    assert len(opened_browser) == 2


def test_run_tray_app_falls_back_to_browser_mode_when_pywebview_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    browser_calls: list[tuple[bool, bool]] = []

    monkeypatch.setattr(tray_module, "is_server_running", lambda _h, _p, timeout=1.5: False)

    def _broken_desktop(_cfg: Any, open_on_start: bool = True) -> int:
        raise DesktopInitError("Движок WebView2 не установлен")

    def _fake_browser_tray(_cfg: Any, open_on_start: bool = True, app_window: bool = False) -> int:
        browser_calls.append((open_on_start, app_window))
        return 0

    monkeypatch.setattr(desktop_module, "run_desktop_app", _broken_desktop)
    monkeypatch.setattr(tray_module, "_run_browser_tray_app", _fake_browser_tray)

    pkg_logger = logging.getLogger("yt2rutube")
    before_handlers = list(pkg_logger.handlers)

    code = run_tray_app(cfg, open_on_start=True, app_window=True, browser_mode=False)
    assert code == 0
    assert browser_calls == [(True, True)]
    assert list(pkg_logger.handlers) == before_handlers

    log_content = (cfg.logs_dir / "tray.log").read_text(encoding="utf-8")
    assert "WebView2 не установлен" in log_content
    assert "браузерный режим" in log_content.lower()


def test_run_tray_app_browser_mode_skips_desktop_app(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    browser_calls: list[tuple[bool, bool]] = []

    monkeypatch.setattr(tray_module, "is_server_running", lambda _h, _p, timeout=1.5: False)
    monkeypatch.setattr(
        desktop_module,
        "run_desktop_app",
        lambda *_a, **_kw: pytest.fail("В режиме --browser не должен запускаться run_desktop_app"),
    )
    monkeypatch.setattr(
        tray_module,
        "_run_browser_tray_app",
        lambda _cfg, open_on_start=True, app_window=False: browser_calls.append((open_on_start, app_window)) or 0,
    )

    assert run_tray_app(cfg, open_on_start=False, app_window=False, browser_mode=True) == 0
    assert browser_calls == [(False, False)]


def test_desktop_app_raises_desktop_init_error_when_pywebview_not_installed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    real_import = builtins.__import__

    def _blocked_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "webview" or name.startswith("webview."):
            raise ImportError("No module named 'webview'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _blocked_import)

    app = DesktopApp(cfg)
    with pytest.raises(DesktopInitError, match="pywebview"):
        app.run()


def test_desktop_app_wraps_start_failure_before_shown_and_cleans_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    workers: list[_FakeWorker] = []

    def _make_worker(root: Path) -> _FakeWorker:
        w = _FakeWorker(root)
        workers.append(w)
        return w

    fake_wv = _FakeWebviewModule(start_error=RuntimeError("WebView2 runtime crashed"))
    monkeypatch.setattr(desktop_module, "set_windows_app_user_model_id", lambda *_a: True)

    desktop = DesktopApp(
        cfg,
        webview_module=fake_wv,
        pystray_module=_FakePystrayModule,
        uvicorn_module=_FakeUvicornModule,
        worker_factory=_make_worker,
        server_checker=lambda *_a, **_kw: True,
    )

    with pytest.raises(DesktopInitError, match="WebView2 runtime crashed"):
        desktop.run()

    assert desktop.uv_server.should_exit is True
    assert workers[0].stopped is True
    assert desktop.tray_icon.stopped is True
    assert fake_wv.windows == []


def test_wait_for_server_ready_polls_and_exits_early_if_server_thread_dies() -> None:
    attempts = {"n": 0}

    def _flaky_check(_h: str, _p: int, timeout: float = 0.4) -> bool:
        attempts["n"] += 1
        return attempts["n"] >= 3

    assert wait_for_server_ready("127.0.0.1", 18765, timeout=2.0, poll_interval=0.01, checker=_flaky_check) is True
    assert attempts["n"] == 3

    # Если поток сервера умер сразу - не ждём полный таймаут 10 с
    dead_thread = threading.Thread(target=lambda: None)
    dead_thread.start()
    dead_thread.join()

    t0 = time.monotonic()
    ok = wait_for_server_ready(
        "127.0.0.1",
        18765,
        timeout=10.0,
        poll_interval=0.1,
        checker=lambda *_a, **_kw: False,
        server_thread=dead_thread,
    )
    assert ok is False
    assert time.monotonic() - t0 < 0.5


def test_desktop_app_mutex_and_session_end_allows_close_while_x_hides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube.desktop import (
        SINGLE_INSTANCE_MUTEX_NAME,
        DesktopApi,
        acquire_single_instance_mutex,
        is_system_close_reason,
        release_single_instance_mutex,
    )

    assert SINGLE_INSTANCE_MUTEX_NAME == "Local\\YtToRutubeAppRunning"

    # 1. На Windows реальный acquire/release с уникальным тестовым именем не падает и возвращает handle
    if sys.platform == "win32":
        test_handle = acquire_single_instance_mutex("Local\\YtToRutubeTestMutexStage1")
        assert test_handle is not None and test_handle > 0
        release_single_instance_mutex(test_handle)

    # 2. Классификация CloseReason WinForms: UserClosing сворачивает, системные причины разрешают выход
    assert is_system_close_reason("UserClosing") is False
    assert is_system_close_reason("None") is False
    assert is_system_close_reason("WindowsShutDown") is True
    assert is_system_close_reason("ApplicationExitCall") is True
    assert is_system_close_reason("TaskManagerClosing") is True

    # 3. DesktopApp захватывает mutex при run(), гарантированно освобождает в shutdown(),
    # подключает FormClosing и передаёт app_shutdown_callback в FastAPI
    cfg = load_config(root_dir=tmp_path)
    mutex_events: list[tuple[str, Any]] = []

    def fake_acquire(name: str = SINGLE_INSTANCE_MUTEX_NAME) -> int:
        mutex_events.append(("acquire", name))
        return 424242

    def fake_release(handle: int | None) -> None:
        mutex_events.append(("release", handle))

    monkeypatch.setattr(desktop_module, "acquire_single_instance_mutex", fake_acquire)
    monkeypatch.setattr(desktop_module, "release_single_instance_mutex", fake_release)
    monkeypatch.setattr(desktop_module, "set_windows_app_user_model_id", lambda *_a: True)

    class _FakeFormClosingArgs:
        def __init__(self, reason: str, cancel: bool = False) -> None:
            self.CloseReason = reason
            self.Cancel = cancel

    class _NativeWithClosing(_FakeNativeForm):
        """Полная имитация BrowserForm из pywebview 6.2.1: on_closing подписан ДО before_show."""

        def __init__(self, win_getter: Any) -> None:
            super().__init__(handle=999, invoke_required=True)
            self._win_getter = win_getter
            self.FormClosing = _FakeNetEvent()
            self.FormClosing += self.on_closing

        def on_closing(self, _sender: Any, args: Any) -> None:
            win = self._win_getter()
            if win is not None:
                results = win.events.closing.trigger()
                if False in results:
                    args.Cancel = True

    win_ref: dict[str, Any] = {"win": None}
    native = _NativeWithClosing(lambda: win_ref["win"])
    captured_app_holder: dict[str, Any] = {}

    def _on_start(win: _FakeWindow) -> None:
        win_ref["win"] = win
        desktop = captured_app_holder["desktop"]
        # 1. Крестик X (UserClosing) -> срабатывает native.on_closing -> прячет окно и уведомляет трей
        user_args = _FakeFormClosingArgs("UserClosing", cancel=False)
        native.FormClosing.fire(native, user_args)
        assert user_args.Cancel is True
        assert desktop.allow_close is False
        assert win.hide_calls == 1
        assert len(desktop.tray_icon.notifications) == 1

    fake_wv = _FakeWebviewModule(on_start=_on_start, native_factory=lambda: native)
    desktop = DesktopApp(
        cfg,
        webview_module=fake_wv,
        pystray_module=_FakePystrayModule,
        uvicorn_module=_FakeUvicornModule,
        worker_factory=_FakeWorker,
        server_checker=lambda *_a, **_kw: True,
    )
    captured_app_holder["desktop"] = desktop

    assert desktop.run() == 0
    assert mutex_events == [
        ("acquire", SINGLE_INSTANCE_MUTEX_NAME),
        ("release", 424242),
    ]
    assert isinstance(fake_wv.created_kwargs[0]["js_api"], DesktopApi)

    # 3б. Полная цепочка при WindowsShutDown на свежем окне: наш обработчик стоит ПЕРЕД native.on_closing,
    # поэтому hide_window() НЕ вызывается и ложного уведомления в трей НЕТ!
    win_ref_sys: dict[str, Any] = {"win": None}
    native_sys = _NativeWithClosing(lambda: win_ref_sys["win"])
    desktop_sys_holder: dict[str, Any] = {}

    def _on_start_sys(win: _FakeWindow) -> None:
        win_ref_sys["win"] = win
        d_sys = desktop_sys_holder["desktop"]
        sys_args = _FakeFormClosingArgs("WindowsShutDown", cancel=False)
        native_sys.FormClosing.fire(native_sys, sys_args)
        assert sys_args.Cancel is False
        assert d_sys.allow_close is True
        assert win.hide_calls == 0
        assert d_sys.tray_icon.notifications == []

    fake_wv_sys = _FakeWebviewModule(on_start=_on_start_sys, native_factory=lambda: native_sys)
    desktop_sys = DesktopApp(
        cfg,
        webview_module=fake_wv_sys,
        pystray_module=_FakePystrayModule,
        uvicorn_module=_FakeUvicornModule,
        worker_factory=_FakeWorker,
        server_checker=lambda *_a, **_kw: True,
    )
    desktop_sys_holder["desktop"] = desktop_sys
    assert desktop_sys.run() == 0
    # Проверяем порядок делегатов: наш handle_native_form_closing стоит строго перед native_sys.on_closing
    assert native_sys.FormClosing.handlers[0] == desktop_sys.handle_native_form_closing
    assert native_sys.FormClosing.handlers[1] == native_sys.on_closing

    # Проверяем, что DesktopApp.run() передал app_shutdown_callback=desktop.request_quit в FastAPI
    from fastapi.testclient import TestClient

    desktop._allow_close = False
    shutdown_resp = TestClient(desktop.uv_server.config.app).post("/api/app/shutdown")
    assert shutdown_resp.status_code == 200
    assert shutdown_resp.json() == {"stopping": True}
    assert desktop.allow_close is True

    # 4. handle_session_ending() (WM_QUERYENDSESSION/SessionEnding) разрешает выход и закрывает окно
    app2 = DesktopApp(cfg)
    win2 = _FakeWindow(title=WINDOW_TITLE, hidden=False)
    win2.events.shown.trigger()
    app2.window = win2
    app2._window_started = True
    app2.handle_session_ending(None, None)
    assert app2.allow_close is True
    assert win2.destroy_calls == 1

    # 5. DesktopApi.choose_data_dir() вызывает create_file_dialog(FileDialog.FOLDER) и обрабатывает отмену/ошибки
    dialog_calls: list[tuple[Any, dict[str, Any]]] = []

    class _FakeDialogEnum:
        FOLDER = 20

    class _FakeWvWithEnum:
        FileDialog = _FakeDialogEnum

    class _DialogWindow:
        def __init__(self, result: Any) -> None:
            self.result = result

        def create_file_dialog(self, dialog_type: Any, **kwargs: Any) -> Any:
            dialog_calls.append((dialog_type, kwargs))
            if isinstance(self.result, Exception):
                raise self.result
            return self.result

    win_ok = _DialogWindow((str(tmp_path / "picked_dir"),))
    api_ok = DesktopApi(
        window_getter=lambda: win_ok,
        webview_getter=lambda: _FakeWvWithEnum,
        initial_dir_getter=lambda: tmp_path,
    )
    assert api_ok.choose_data_dir() == str(tmp_path / "picked_dir")
    assert dialog_calls[0][0] == 20
    assert dialog_calls[0][1].get("directory") == str(tmp_path)

    # Отмена выбора (None / пустой кортеж) -> None
    api_cancel = DesktopApi(window_getter=lambda: _DialogWindow(None), webview_getter=lambda: _FakeWvWithEnum)
    assert api_cancel.choose_data_dir() is None
    api_empty = DesktopApi(window_getter=lambda: _DialogWindow(()), webview_getter=lambda: _FakeWvWithEnum)
    assert api_empty.choose_data_dir() is None

    # Ошибка диалога -> безопасно None
    api_err = DesktopApi(
        window_getter=lambda: _DialogWindow(RuntimeError("dialog crashed")),
        webview_getter=lambda: _FakeWvWithEnum,
    )
    assert api_err.choose_data_dir() is None


def test_tray_menu_check_updates_runs_in_background_and_notifies(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    caller_thread_id = threading.get_ident()
    seen_thread_ids: list[int] = []
    done_ev = threading.Event()
    responses: list[dict[str, Any]] = [
        {
            "current_version": "0.1.0",
            "update_available": True,
            "latest": {"version": "1.5.0"},
            "error": None,
        },
        {
            "current_version": "0.1.0",
            "update_available": False,
            "latest": None,
            "error": None,
        },
        {
            "current_version": "0.1.0",
            "update_available": False,
            "latest": None,
            "error": "Нет подключения к GitHub",
        },
    ]

    class _UpdateWorker(_FakeWorker):
        def check_updates_now(self) -> dict[str, Any]:
            seen_thread_ids.append(threading.get_ident())
            res = responses.pop(0)
            done_ev.set()
            return res

    worker = _UpdateWorker(tmp_path)
    icon = create_tray_icon(
        config=cfg,
        worker=worker,
        panel_url="http://127.0.0.1:8765",
        on_quit=lambda *_a: None,
        pystray_module=_FakePystrayModule,
        desktop_show_callback=lambda: True,
    )
    items = [it for it in icon.menu.items if isinstance(it, _FakeMenuItem)]
    update_items = [it for it in items if it.text == "Проверить обновления"]
    assert len(update_items) == 1
    check_item = update_items[0]

    for expected_substr in (
        "Доступна новая версия 1.5.0",
        "Установлена актуальная версия 0.1.0",
        "Нет подключения к GitHub",
    ):
        done_ev.clear()
        before_count = len(icon.notifications)
        check_item.action(icon, check_item)
        assert done_ev.wait(timeout=3.0)
        # Ждём доставки уведомления из daemon-потока
        deadline = time.monotonic() + 2.0
        while len(icon.notifications) <= before_count and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(icon.notifications) == before_count + 1
        assert expected_substr in icon.notifications[-1][0]

    assert all(tid != caller_thread_id for tid in seen_thread_ids)

    # Повторный параллельный клик во время активной проверки блокируется и не запускает второй поток
    entered_ev = threading.Event()
    release_ev = threading.Event()
    parallel_calls = {"count": 0}

    class _SlowUpdateWorker(_FakeWorker):
        def check_updates_now(self) -> dict[str, Any]:
            parallel_calls["count"] += 1
            entered_ev.set()
            assert release_ev.wait(timeout=3.0)
            return {
                "current_version": "0.1.0",
                "update_available": False,
                "latest": None,
                "error": None,
            }

    slow_icon = create_tray_icon(
        config=cfg,
        worker=_SlowUpdateWorker(tmp_path),
        panel_url="http://127.0.0.1:8765",
        on_quit=lambda *_a: None,
        pystray_module=_FakePystrayModule,
        desktop_show_callback=lambda: True,
    )
    slow_items = [it for it in slow_icon.menu.items if isinstance(it, _FakeMenuItem)]
    slow_check_item = [it for it in slow_items if it.text == "Проверить обновления"][0]

    slow_check_item.action(slow_icon, slow_check_item)
    assert entered_ev.wait(timeout=3.0)

    # Второй клик, пока первый поток ещё работает -> отклонён без запуска второго check_updates_now
    slow_check_item.action(slow_icon, slow_check_item)
    assert parallel_calls["count"] == 1
    assert any("уже выполняется" in note[0].lower() for note in slow_icon.notifications)

    # После завершения первого вызова блокировка освобождается, и новый клик снова работает
    before_done = len(slow_icon.notifications)
    release_ev.set()
    deadline = time.monotonic() + 2.0
    while len(slow_icon.notifications) <= before_done and time.monotonic() < deadline:
        time.sleep(0.01)
    assert len(slow_icon.notifications) == before_done + 1

    entered_ev.clear()
    slow_check_item.action(slow_icon, slow_check_item)
    assert entered_ev.wait(timeout=3.0)
    assert parallel_calls["count"] == 2



