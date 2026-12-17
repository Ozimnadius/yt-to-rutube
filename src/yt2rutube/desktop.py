"""Нативное десктопное окно Windows на базе pywebview (Edge WebView2) + системный трей."""

from __future__ import annotations

import ctypes
import logging
import sys
import threading
import time
import webbrowser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

from yt2rutube.autostart import set_windows_autostart
from yt2rutube.config import AppConfig, get_static_dir, load_config
from yt2rutube.tray import create_tray_icon, ensure_windowless_stdio, safe_tray_notify
from yt2rutube.webapp import (
    create_app,
    format_local_url,
    is_server_running,
    open_panel_in_browser,
)
from yt2rutube.worker import QueueWorker


logger = logging.getLogger(__name__)


APP_USER_MODEL_ID = "Ozimnadius.YtToRutube.Panel"
SINGLE_INSTANCE_MUTEX_NAME = "Local\\YtToRutubeAppRunning"
WINDOW_TITLE = "yt-to-rutube - Панель канала"
DEFAULT_WINDOW_WIDTH = 1260
DEFAULT_WINDOW_HEIGHT = 840
MIN_WINDOW_SIZE = (960, 640)
SERVER_BOOT_TIMEOUT_SEC = 10.0
SERVER_BOOT_POLL_SEC = 0.15
UVICORN_GRACEFUL_SHUTDOWN_SEC = 1.5
TRAY_READY_WAIT_SEC = 2.0
WINDOW_SHOWN_BRIEF_WAIT_SEC = 0.5


class DesktopInitError(RuntimeError):
    """Ошибка недоступности или инициализации pywebview / Edge WebView2 для отката на браузер."""


def set_windows_app_user_model_id(app_id: str = APP_USER_MODEL_ID) -> bool:
    """Задаёт AppUserModelID процесса на Windows для корректной иконки и группировки на панели задач."""
    if sys.platform != "win32":
        return False
    try:
        shell32 = ctypes.windll.shell32
        res = shell32.SetCurrentProcessExplicitAppUserModelID(str(app_id))
        return res == 0
    except Exception as exc:
        logger.debug("Не удалось задать AppUserModelID: %s", exc)
        return False


def acquire_single_instance_mutex(
    name: str = SINGLE_INSTANCE_MUTEX_NAME,
) -> int | None:
    """Создаёт или открывает именованный Win32 Mutex (используется Inno Setup AppMutex)."""
    if sys.platform != "win32":
        return None
    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CreateMutexW.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        handle = kernel32.CreateMutexW(None, False, str(name))
        return int(handle) if handle else None
    except Exception as exc:
        logger.debug("Не удалось создать Win32 Mutex '%s': %s", name, exc)
        return None


def release_single_instance_mutex(handle: int | None) -> None:
    """Безопасно освобождает дескриптор Win32 Mutex при выходе из приложения."""
    if sys.platform != "win32" or not handle:
        return
    try:
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.restype = wintypes.BOOL
        kernel32.CloseHandle(wintypes.HANDLE(int(handle)))
    except Exception as exc:
        logger.debug("Не удалось освободить Win32 Mutex: %s", exc)


_SYSTEM_CLOSE_REASON_NAMES = frozenset(
    {
        "WindowsShutDown",
        "ApplicationExitCall",
        "TaskManagerClosing",
        "FormOwnerClosing",
        "MdiFormClosing",
    }
)
_SYSTEM_CLOSE_REASON_CODES = frozenset({1, 2, 4, 5, 6})


def is_system_close_reason(reason: Any) -> bool:
    """Определяет, закрывается ли окно системой/установщиком, а не кликом пользователя на X."""
    if reason is None:
        return False
    reason_str = str(reason).strip()
    if reason_str in _SYSTEM_CLOSE_REASON_NAMES:
        return True
    if reason_str in {"UserClosing", "None", ""}:
        return False
    try:
        return int(reason) in _SYSTEM_CLOSE_REASON_CODES
    except (TypeError, ValueError):
        return False


def resolve_window_icon_path() -> str | None:
    """Возвращает абсолютный путь к favicon.ico для иконки окна, если файл существует."""
    icon_file = get_static_dir() / "favicon.ico"
    if icon_file.is_file():
        return str(icon_file.resolve())
    return None


class ExternalLinkApi:
    """JS-мост pywebview для безопасного открытия внешних HTTP(S)-ссылок в системном браузере."""

    def __init__(self, opener: Callable[[str], Any] = webbrowser.open) -> None:
        self._opener = opener

    def open_external(self, url: str) -> bool:
        """Открывает только валидные http:// и https:// ссылки без пробелов и управляющих символов."""
        clean = str(url or "").strip()
        if not clean or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in clean):
            logger.warning("Отклонена некорректная внешняя ссылка: %r", url)
            return False

        try:
            parsed = urlparse(clean)
        except ValueError:
            logger.warning("Не удалось разобрать внешнюю ссылку: %r", clean)
            return False

        scheme = parsed.scheme.lower()
        if scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
            logger.warning("Отклонена небезопасная схема или пустой хост ссылки: %r", clean)
            return False

        try:
            self._opener(clean)
            return True
        except Exception as exc:
            logger.warning("Не удалось открыть внешнюю ссылку %s: %s", clean, exc)
            return False


class DesktopApi(ExternalLinkApi):
    """JS-мост pywebview: открытие внешних ссылок и нативный выбор папки базы данных."""

    def __init__(
        self,
        opener: Callable[[str], Any] = webbrowser.open,
        window_getter: Callable[[], Any] | None = None,
        webview_getter: Callable[[], Any] | None = None,
        initial_dir_getter: Callable[[], Path | None] | None = None,
    ) -> None:
        super().__init__(opener=opener)
        self._window_getter = window_getter
        self._webview_getter = webview_getter
        self._initial_dir_getter = initial_dir_getter

    def _resolve_folder_dialog_type(self) -> Any:
        wv = self._webview_getter() if self._webview_getter is not None else None
        if wv is not None:
            file_dialog_enum = getattr(wv, "FileDialog", None)
            folder_val = getattr(file_dialog_enum, "FOLDER", None) if file_dialog_enum is not None else None
            if folder_val is not None:
                return folder_val
            legacy = getattr(wv, "FOLDER_DIALOG", None)
            if legacy is not None:
                return legacy
        try:
            import webview as real_wv

            file_dialog_enum = getattr(real_wv, "FileDialog", None)
            folder_val = getattr(file_dialog_enum, "FOLDER", None) if file_dialog_enum is not None else None
            if folder_val is not None:
                return folder_val
            return getattr(real_wv, "FOLDER_DIALOG", 20)
        except Exception:
            return 20

    def choose_data_dir(self) -> str | None:
        """Открывает нативный диалог выбора папки Проводника Windows и возвращает путь или None."""
        window = self._window_getter() if self._window_getter is not None else None
        if window is None or not hasattr(window, "create_file_dialog"):
            return None

        dialog_type = self._resolve_folder_dialog_type()
        initial_dir = ""
        if self._initial_dir_getter is not None:
            try:
                cur_dir = self._initial_dir_getter()
                if cur_dir is not None and Path(cur_dir).is_dir():
                    initial_dir = str(Path(cur_dir))
            except Exception:
                initial_dir = ""

        try:
            try:
                selection = window.create_file_dialog(dialog_type, directory=initial_dir)
            except TypeError:
                selection = window.create_file_dialog(dialog_type)
        except Exception as exc:
            logger.warning("Не удалось открыть диалог выбора папки: %s", exc)
            return None

        if isinstance(selection, (list, tuple)):
            for item in selection:
                cleaned = str(item or "").strip()
                if cleaned:
                    return cleaned
            return None
        if isinstance(selection, str):
            return selection.strip() or None
        return None


def is_external_http_url(url: str, local_origin: str) -> bool:
    """Определяет, ведёт ли HTTP(S)-ссылка на внешний ресурс за пределами локальной панели."""
    clean = str(url or "").strip()
    if not clean:
        return False
    try:
        parsed = urlparse(clean)
        local = urlparse(local_origin)
    except ValueError:
        return False

    if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
        return False

    try:
        local_port = local.port or (443 if local.scheme.lower() == "https" else 80)
        target_port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
    except ValueError:
        return False

    local_host = (local.hostname or "").lower()
    target_host = (parsed.hostname or "").lower()
    loopback_hosts = {"127.0.0.1", "localhost", "::1"}

    same_host = target_host == local_host or (
        local_host in loopback_hosts and target_host in loopback_hosts
    )
    return not (
        same_host
        and target_port == local_port
        and parsed.scheme.lower() == local.scheme.lower()
    )


def wait_for_server_ready(
    host: str,
    port: int,
    *,
    timeout: float = SERVER_BOOT_TIMEOUT_SEC,
    poll_interval: float = SERVER_BOOT_POLL_SEC,
    checker: Callable[..., bool] = is_server_running,
    server_thread: threading.Thread | None = None,
) -> bool:
    """Ожидает готовности локального сервера на /api/health, немедленно выходя при падении потока сервера."""
    deadline = time.monotonic() + max(0.0, timeout)
    while True:
        if checker(host, port, timeout=0.4):
            return True
        if server_thread is not None and not server_thread.is_alive():
            return False
        if time.monotonic() >= deadline:
            return False
        time.sleep(poll_interval)


def _is_native_disposed(native: Any) -> bool:
    return bool(getattr(native, "IsDisposed", False)) or bool(getattr(native, "Disposing", False))


def _invoke_on_gui_thread(native: Any, fn: Callable[[], Any]) -> Any:
    """Безопасно выполняет операцию в GUI-потоке WinForms через native.Invoke с защитой от IsDisposed."""
    if native is None or _is_native_disposed(native):
        return None

    if not bool(getattr(native, "InvokeRequired", False)):
        return fn()

    invoke_fn = getattr(native, "Invoke", None)
    if not callable(invoke_fn):
        return fn()

    result_box: dict[str, Any] = {"value": None}

    def _guarded() -> None:
        if _is_native_disposed(native):
            return
        result_box["value"] = fn()

    delegate: Any = _guarded
    if hasattr(native, "GetType"):
        try:
            from System import Action  # type: ignore[import-not-found]

            delegate = Action(_guarded)
        except Exception:
            delegate = _guarded

    invoke_fn(delegate)
    return result_box["value"]


def _extract_native_hwnd(native: Any) -> int:
    """Извлекает дескриптор HWND нативной формы (должен вызываться только в GUI-потоке)."""
    handle = getattr(native, "Handle", None)
    if handle is None:
        return 0
    try:
        if hasattr(handle, "ToInt64"):
            return int(handle.ToInt64())
        if hasattr(handle, "ToInt32"):
            return int(handle.ToInt32())
        return int(handle)
    except Exception:
        return 0


def _win32_is_iconic(hwnd_val: int) -> bool:
    if sys.platform != "win32" or not hwnd_val:
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.IsIconic.restype = wintypes.BOOL
        return bool(user32.IsIconic(wintypes.HWND(hwnd_val)))
    except Exception:
        return False


def _win32_restore_window(hwnd_val: int) -> bool:
    """Восстанавливает свёрнутое окно через Win32 SW_RESTORE, сохраняя исходное Maximized или Normal."""
    if sys.platform != "win32" or not hwnd_val:
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.ShowWindow.restype = wintypes.BOOL
        sw_restore = 9
        user32.ShowWindow(wintypes.HWND(hwnd_val), sw_restore)
        return True
    except Exception as exc:
        logger.debug("Не удалось восстановить окно через Win32 SW_RESTORE: %s", exc)
        return False


def _win32_bring_to_front(hwnd_val: int) -> bool:
    """Выводит окно на передний план поверх других окон (вызывать из GUI-потока)."""
    if sys.platform != "win32" or not hwnd_val:
        return False
    try:
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = wintypes.HWND(hwnd_val)

        user32.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.BringWindowToTop.restype = wintypes.BOOL
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.restype = wintypes.BOOL

        swp_nomove = 0x0002
        swp_nosize = 0x0001
        swp_showwindow = 0x0040
        flags = swp_nomove | swp_nosize | swp_showwindow

        # Кратковременный вывод поверх всех окон гарантирует активацию на Windows 10/11
        user32.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, flags)
        user32.SetWindowPos(hwnd, wintypes.HWND(-2), 0, 0, 0, 0, flags)
        user32.BringWindowToTop(hwnd)
        user32.SetForegroundWindow(hwnd)
        return True
    except Exception as exc:
        logger.debug("Не удалось принудительно активировать окно через Win32: %s", exc)
        return False


def _is_native_minimized(native: Any, hwnd_val: int) -> bool:
    """Проверяет, свёрнуто ли окно на панель задач (должен вызываться только в GUI-потоке)."""
    win_state = getattr(native, "WindowState", None)
    if win_state is not None:
        try:
            if str(win_state) == "Minimized" or int(win_state) == 1:
                return True
        except Exception:
            if str(win_state) == "Minimized":
                return True
    return _win32_is_iconic(hwnd_val)


def _attach_external_navigation_guard(
    window: Any,
    local_origin: str,
    external_api: ExternalLinkApi,
    on_form_closing: Callable[[Any, Any], None] | None = None,
) -> bool:
    """Подключает перехват NavigationStarting и FormClosing в GUI-потоке WebView2."""
    native = getattr(window, "native", None)
    if native is None or _is_native_disposed(native):
        return False

    def _on_navigation_starting(_sender: Any, args: Any) -> None:
        try:
            uri = str(getattr(args, "Uri", "") or "")
            if is_external_http_url(uri, local_origin):
                args.Cancel = True
                external_api.open_external(uri)
        except Exception:
            pass

    def _attach_on_gui() -> bool:
        webview_ctrl = getattr(native, "webview", None)
        if webview_ctrl is None:
            return False
        webview_ctrl.NavigationStarting += _on_navigation_starting
        if on_form_closing is not None and hasattr(native, "FormClosing"):
            try:
                native_on_closing = getattr(native, "on_closing", None)
                if callable(native_on_closing):
                    native.FormClosing -= native_on_closing
                    native.FormClosing += on_form_closing
                    native.FormClosing += native_on_closing
                else:
                    native.FormClosing += on_form_closing
            except Exception as exc:
                logger.debug("Не удалось подключить перехват FormClosing: %s", exc)
        return True

    try:
        return bool(_invoke_on_gui_thread(native, _attach_on_gui))
    except Exception as exc:
        logger.debug("Не удалось подключить перехват NavigationStarting: %s", exc)
        return False


class DesktopApp:
    """Единый процесс: локальный FastAPI/uvicorn + QueueWorker + системный трей + окно pywebview."""

    def __init__(
        self,
        config: AppConfig,
        *,
        open_on_start: bool = True,
        webview_module: Any | None = None,
        pystray_module: Any | None = None,
        uvicorn_module: Any | None = None,
        worker_factory: Callable[[Path], QueueWorker] = QueueWorker,
        server_checker: Callable[..., bool] = is_server_running,
        browser_opener: Callable[..., None] = open_panel_in_browser,
        external_opener: Callable[[str], Any] = webbrowser.open,
    ) -> None:
        self.config = config
        self.open_on_start = open_on_start
        self._webview_module = webview_module
        self._pystray_module = pystray_module
        self._uvicorn_module = uvicorn_module
        self._worker_factory = worker_factory
        self._server_checker = server_checker
        self._browser_opener = browser_opener

        self.host = config.web_host
        self.port = config.web_port
        self.panel_url = format_local_url(self.host, self.port)

        self._loaded_webview: Any = None
        self.desktop_api = DesktopApi(
            opener=external_opener,
            window_getter=lambda: self.window,
            webview_getter=lambda: self._loaded_webview or self._webview_module,
            initial_dir_getter=lambda: load_config(self.config.root_dir).data_dir,
        )
        self.external_api = self.desktop_api
        self._state_lock = threading.Lock()
        self._allow_close = False
        self._minimize_notified = False
        self._window_started = False
        self._nav_guard_attached = False
        self._session_ending_attached = False
        self._mutex_handle: int | None = None
        self._tray_started = False
        self._tray_ready_event = threading.Event()
        self._window_shown_event = threading.Event()
        self._cleaned_up = False

        self.window: Any = None
        self.tray_icon: Any = None
        self.worker: QueueWorker | None = None
        self.uv_server: Any = None
        self.server_thread: threading.Thread | None = None

    @property
    def allow_close(self) -> bool:
        with self._state_lock:
            return self._allow_close

    @property
    def nav_guard_attached(self) -> bool:
        with self._state_lock:
            return self._nav_guard_attached

    def _load_webview(self) -> Any:
        if self._webview_module is not None:
            return self._webview_module

        try:
            import webview
        except Exception as exc:
            raise DesktopInitError(f"Модуль pywebview недоступен: {exc}") from exc

        if sys.platform == "win32":
            try:
                from webview.guilib import initialize as initialize_webview_gui

                gui_backend = initialize_webview_gui("edgechromium")
            except Exception as exc:
                raise DesktopInitError(
                    f"Не удалось инициализировать движок Edge WebView2: {exc}"
                ) from exc

            renderer = getattr(gui_backend, "renderer", None)
            if renderer != "edgechromium":
                raise DesktopInitError(
                    f"Движок Edge WebView2 недоступен в системе (обнаружен renderer={renderer!r})."
                )

        return webview

    def _ensure_external_navigation_guard(self) -> bool:
        """Однократно подключает перехват NavigationStarting без дублирования подписки."""
        with self._state_lock:
            if self._nav_guard_attached:
                return False
        if self.window is None:
            return False

        attached = _attach_external_navigation_guard(
            self.window,
            self.panel_url,
            self.desktop_api,
            on_form_closing=self.handle_native_form_closing,
        )
        if attached:
            with self._state_lock:
                self._nav_guard_attached = True
        return attached

    def handle_native_form_closing(self, _sender: Any, args: Any) -> None:
        """Разрешает реальное закрытие окна при системном завершении сессии или обновлении."""
        try:
            reason = getattr(args, "CloseReason", None)
            if is_system_close_reason(reason):
                with self._state_lock:
                    self._allow_close = True
                if hasattr(args, "Cancel"):
                    args.Cancel = False
        except Exception as exc:
            logger.debug("Ошибка в handle_native_form_closing: %s", exc)

    def handle_session_ending(self, *_args: Any) -> None:
        """Реагирует на системное событие Windows SessionEnding (WM_QUERYENDSESSION / WM_ENDSESSION)."""
        self.request_quit()

    def _attach_session_ending_handler(self) -> None:
        if sys.platform != "win32" or self._webview_module is not None or self._session_ending_attached:
            return
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            SystemEvents.SessionEnding += self.handle_session_ending
            self._session_ending_attached = True
        except Exception as exc:
            logger.debug("Не удалось подписаться на SystemEvents.SessionEnding: %s", exc)

    def _detach_session_ending_handler(self) -> None:
        if not self._session_ending_attached:
            return
        self._session_ending_attached = False
        try:
            from Microsoft.Win32 import SystemEvents  # type: ignore[import-not-found]

            SystemEvents.SessionEnding -= self.handle_session_ending
        except Exception:
            pass

    def _is_window_shown(self) -> bool:
        if self._window_started or self._window_shown_event.is_set():
            return True
        if self.window is None:
            return False
        events = getattr(self.window, "events", None)
        shown_ev = getattr(events, "shown", None)
        is_set_fn = getattr(shown_ev, "is_set", None)
        if callable(is_set_fn):
            return bool(is_set_fn())
        # Для упрощённых тестовых моков без threading.Event считаем окно готовым
        return True

    def _wait_window_shown_briefly(self, timeout: float = WINDOW_SHOWN_BRIEF_WAIT_SEC) -> bool:
        if self._is_window_shown():
            return True
        if self.window is None:
            return False
        events = getattr(self.window, "events", None)
        shown_ev = getattr(events, "shown", None)
        wait_fn = getattr(shown_ev, "wait", None)
        if callable(wait_fn):
            return bool(wait_fn(timeout))
        return self._window_shown_event.wait(timeout)

    def _destroy_window_safe(self) -> None:
        if self.window is None:
            return
        try:
            self.window.destroy()
        except Exception as exc:
            logger.debug("Ошибка при destroy() окна pywebview: %s", exc)

    def _on_window_initialized(self, *_args: Any) -> bool:
        # Если выход запросили ещё до создания окна, сразу отменяем его показ
        return not self.allow_close

    def _on_window_before_show(self) -> None:
        # Выполняется синхронно в STA GUI-потоке WinForms до Show()
        self._ensure_external_navigation_guard()

    def _on_window_shown(self) -> None:
        self._window_started = True
        self._window_shown_event.set()
        self._ensure_external_navigation_guard()
        if self.allow_close:
            self._destroy_window_safe()

    def handle_closing(self) -> bool:
        """Перехватывает закрытие окна по крестику X: сворачивает в трей вместо выхода."""
        with self._state_lock:
            if self._allow_close:
                return True
            should_notify = not self._minimize_notified
            self._minimize_notified = True

        self.hide_window()
        if should_notify:
            safe_tray_notify(
                self.tray_icon,
                "Приложение свёрнуто в трей и продолжает работу в фоне",
            )
        return False

    def hide_window(self) -> bool:
        """Скрывает окно приложения в системный трей."""
        if self.window is None:
            return False
        try:
            self.window.hide()
            return True
        except Exception as exc:
            logger.warning("Не удалось скрыть окно pywebview: %s", exc)
            return False

    def show_window(self) -> bool:
        """Потокобезопасно показывает, восстанавливает из Minimized и активирует окно приложения."""
        if self.window is None or self.allow_close:
            return False
        if not self._wait_window_shown_briefly():
            return False
        if self.allow_close:
            return False

        native = getattr(self.window, "native", None)
        if native is not None:
            def _show_and_activate_native() -> bool:
                if _is_native_disposed(native):
                    return False

                show_fn = getattr(native, "Show", None)
                if callable(show_fn):
                    show_fn()

                hwnd_val = _extract_native_hwnd(native)
                if _is_native_minimized(native, hwnd_val):
                    restored = _win32_restore_window(hwnd_val) if hwnd_val else False
                    if not restored:
                        restore_fn = getattr(native, "Restore", None)
                        if callable(restore_fn):
                            restore_fn()

                if hwnd_val:
                    _win32_bring_to_front(hwnd_val)

                activate_fn = getattr(native, "Activate", None)
                if callable(activate_fn):
                    activate_fn()
                return True

            try:
                return bool(_invoke_on_gui_thread(native, _show_and_activate_native))
            except Exception as exc:
                logger.warning("Не удалось показать нативное окно pywebview: %s", exc)
                return False

        try:
            self.window.show()
            if hasattr(self.window, "restore"):
                self.window.restore()
            return True
        except Exception as exc:
            logger.warning("Не удалось показать окно pywebview: %s", exc)
            return False

    def request_quit(self) -> bool:
        """Инициирует полный выход из приложения (пункт трея «Выход» или апдейтер) без блокировки."""
        with self._state_lock:
            self._allow_close = True
        if self.window is None:
            return True
        if self._is_window_shown():
            self._destroy_window_safe()
        return True

    def _on_tray_quit(self, _icon_obj: Any, _item: Any = None) -> None:
        self.request_quit()

    def _start_tray_detached(self) -> None:
        """Запускает иконку трея в фоновом потоке с сигналом готовности для безопасного stop()."""
        if self.tray_icon is None:
            return
        self._tray_started = True
        self._tray_ready_event.clear()

        def _on_tray_setup(icon_obj: Any) -> None:
            try:
                icon_obj.visible = True
            finally:
                self._tray_ready_event.set()

        try:
            self.tray_icon.run_detached(setup=_on_tray_setup)
        except TypeError:
            # Совместимость со стабами run_detached() без параметра setup
            self.tray_icon.run_detached()
            self._tray_ready_event.set()

    def shutdown(self) -> None:
        """Идемпотентно останавливает сервер (включая SSE), воркер, трей и освобождает Win32 Mutex."""
        with self._state_lock:
            self._allow_close = True
            mutex_to_release = self._mutex_handle
            self._mutex_handle = None
            already_cleaned = self._cleaned_up
            self._cleaned_up = True

        self._detach_session_ending_handler()

        if already_cleaned:
            release_single_instance_mutex(mutex_to_release)
            return

        if self.uv_server is not None:
            try:
                self.uv_server.should_exit = True
            except Exception:
                pass

        if self.worker is not None:
            try:
                self.worker.stop(timeout=3.0)
            except Exception as exc:
                logger.debug("Ошибка при остановке QueueWorker: %s", exc)

        if self.tray_icon is not None:
            if self._tray_started:
                self._tray_ready_event.wait(timeout=TRAY_READY_WAIT_SEC)
            try:
                self.tray_icon.stop()
            except Exception as exc:
                logger.debug("Ошибка при остановке иконки трея: %s", exc)

        if self.server_thread is not None and self.server_thread.is_alive():
            self.server_thread.join(timeout=2.5)
            if self.server_thread.is_alive() and self.uv_server is not None:
                try:
                    self.uv_server.force_exit = True
                except Exception:
                    pass
                self.server_thread.join(timeout=1.5)

        release_single_instance_mutex(mutex_to_release)

    def run(self) -> int:
        """Запускает фоновый сервер, трей и цикл окна pywebview в главном потоке."""
        webview = self._load_webview()
        self._loaded_webview = webview
        set_windows_app_user_model_id()

        if self._pystray_module is not None:
            pystray = self._pystray_module
        else:
            import pystray

        if self._uvicorn_module is not None:
            uvicorn = self._uvicorn_module
        else:
            import uvicorn

        self._mutex_handle = acquire_single_instance_mutex()
        try:
            self._attach_session_ending_handler()
            self.worker = self._worker_factory(self.config.root_dir)
            app = create_app(
                root_dir=self.config.root_dir,
                worker=self.worker,
                autostart_setter=set_windows_autostart,
                start_worker_on_boot=True,
                window_show_callback=self.show_window,
                app_shutdown_callback=self.request_quit,
            )

            uv_config = uvicorn.Config(
                app,
                host=self.host,
                port=self.port,
                log_level="warning",
                log_config=None,
                timeout_graceful_shutdown=UVICORN_GRACEFUL_SHUTDOWN_SEC,
            )
            self.uv_server = uvicorn.Server(uv_config)
            self.server_thread = threading.Thread(
                target=self.uv_server.run,
                name="yt2rutube-uvicorn",
                daemon=True,
            )
            self.server_thread.start()

            if not wait_for_server_ready(
                self.host,
                self.port,
                timeout=SERVER_BOOT_TIMEOUT_SEC,
                poll_interval=SERVER_BOOT_POLL_SEC,
                checker=self._server_checker,
                server_thread=self.server_thread,
            ):
                raise DesktopInitError(
                    f"Локальный сервер панели {self.panel_url} не ответил на /api/health за {SERVER_BOOT_TIMEOUT_SEC:.0f} с."
                )

            wv_settings = getattr(webview, "settings", None)
            if isinstance(wv_settings, dict) or hasattr(wv_settings, "__setitem__"):
                try:
                    wv_settings["OPEN_EXTERNAL_LINKS_IN_BROWSER"] = True
                except Exception:
                    pass

            storage_dir = (self.config.profile_dir / "webview2").resolve()
            storage_dir.mkdir(parents=True, exist_ok=True)
            icon_path = resolve_window_icon_path()

            self.window = webview.create_window(
                WINDOW_TITLE,
                url=self.panel_url,
                js_api=self.desktop_api,
                width=DEFAULT_WINDOW_WIDTH,
                height=DEFAULT_WINDOW_HEIGHT,
                min_size=MIN_WINDOW_SIZE,
                resizable=True,
                hidden=not self.open_on_start,
                text_select=True,
            )

            self.window.events.closing += self.handle_closing
            if hasattr(self.window.events, "initialized"):
                self.window.events.initialized += self._on_window_initialized
            if hasattr(self.window.events, "before_show"):
                self.window.events.before_show += self._on_window_before_show
            self.window.events.shown += self._on_window_shown

            self.tray_icon = create_tray_icon(
                config=self.config,
                worker=self.worker,
                panel_url=self.panel_url,
                on_quit=self._on_tray_quit,
                pystray_module=pystray,
                desktop_show_callback=self.show_window,
                browser_opener=self._browser_opener,
            )
            self._start_tray_detached()

            start_kwargs: dict[str, Any] = {
                "private_mode": False,
                "storage_path": str(storage_dir),
            }
            if sys.platform == "win32":
                start_kwargs["gui"] = "edgechromium"
            if icon_path is not None:
                start_kwargs["icon"] = icon_path

            try:
                webview.start(**start_kwargs)
            except DesktopInitError:
                raise
            except Exception as exc:
                if not self._window_started:
                    raise DesktopInitError(f"Ошибка запуска окна pywebview: {exc}") from exc
                logger.exception("Сбой в цикле окна pywebview: %s", exc)
                return 1
            return 0
        finally:
            self.shutdown()
            # Очищаем незакрытую ссылку на окно в webview.windows при ошибке старта
            wv_windows = getattr(webview, "windows", None)
            if isinstance(wv_windows, list) and self.window in wv_windows:
                try:
                    wv_windows.remove(self.window)
                except ValueError:
                    pass


def run_desktop_app(
    config: AppConfig,
    *,
    open_on_start: bool = True,
    **kwargs: Any,
) -> int:
    """Точка входа десктопного режима с гарантированным логированием и освобождением ресурсов."""
    log_handler = ensure_windowless_stdio(config.logs_dir)
    try:
        desktop_app = DesktopApp(config, open_on_start=open_on_start, **kwargs)
        return desktop_app.run()
    finally:
        if log_handler is not None:
            pkg_logger = logging.getLogger("yt2rutube")
            pkg_logger.removeHandler(log_handler)
            log_handler.close()
