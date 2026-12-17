"""Иконка и меню системного трея Windows для фоновой работы yt-to-rutube."""

from __future__ import annotations

import logging
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from PIL import Image, ImageDraw

from yt2rutube import __version__
from yt2rutube.autostart import is_windows_autostart_enabled, set_windows_autostart
from yt2rutube.config import AppConfig, load_config, save_config_overrides
from yt2rutube.webapp import (
    create_app,
    format_local_url,
    is_server_running,
    open_panel_in_browser,
    request_window_show,
)
from yt2rutube.worker import ProfileBusyError, QueueWorker, WorkerSnapshot


logger = logging.getLogger(__name__)


_STATE_COLORS: dict[str, tuple[int, int, int, int]] = {
    "idle": (56, 98, 224, 255),         # Спокойный синий: ожидание
    "running": (22, 163, 74, 255),      # Зелёный: идёт загрузка/публикация
    "paused_auth": (217, 119, 6, 255),  # Янтарный: нужен вход или капча
    "git_conflict": (220, 38, 38, 255), # Красный: конфликт веток Git
}


_LOG_FORMAT = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"


def configure_file_logging(logs_dir: Path) -> logging.FileHandler | None:
    """Настраивает запись логов пакета yt2rutube (INFO+) в logs/tray.log без дублирования хэндлеров.

    Возвращает созданный FileHandler для последующего закрытия или None, если хэндлер уже подключён.
    """
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_path = (logs_dir / "tray.log").resolve()

    pkg_logger = logging.getLogger("yt2rutube")
    pkg_logger.setLevel(logging.INFO)

    for existing in pkg_logger.handlers:
        if isinstance(existing, logging.FileHandler):
            try:
                if Path(existing.baseFilename).resolve() == log_path:
                    return None
            except OSError:
                continue

    file_handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    file_handler.setLevel(logging.INFO)
    file_handler.setFormatter(logging.Formatter(_LOG_FORMAT))
    pkg_logger.addHandler(file_handler)
    return file_handler


def ensure_windowless_stdio(logs_dir: Path) -> logging.FileHandler | None:
    """Настраивает логи yt2rutube в logs/tray.log и перенаправляет None-потоки pythonw в logs/tray_stdio.log."""
    file_handler = configure_file_logging(logs_dir)
    if sys.stdout is not None and sys.stderr is not None:
        return file_handler
    stdio_log_path = (logs_dir / "tray_stdio.log").resolve()
    stdio_handle = open(stdio_log_path, "a", encoding="utf-8", buffering=1)  # noqa: SIM115
    if sys.stdout is None:
        sys.stdout = stdio_handle
    if sys.stderr is None:
        sys.stderr = stdio_handle
    return file_handler


def create_tray_icon_image(state: str = "idle", size: int = 64) -> Image.Image:
    """Рисует контрастную иконку системного трея со скруглённым фоном и знаком Play."""
    bg_color = _STATE_COLORS.get(state, _STATE_COLORS["idle"])
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = max(2, size // 16)
    radius = max(8, size // 4)
    draw.rounded_rectangle(
        (pad, pad, size - pad - 1, size - pad - 1),
        radius=radius,
        fill=bg_color,
    )

    # Белый треугольник Play по центру
    x_left = int(size * 0.38)
    x_right = int(size * 0.68)
    y_top = int(size * 0.28)
    y_bot = int(size * 0.72)
    y_mid = size // 2
    draw.polygon(
        [(x_left, y_top), (x_left, y_bot), (x_right, y_mid)],
        fill=(250, 252, 255, 255),
    )
    return img


def safe_tray_notify(icon_obj: Any, text: str) -> None:
    """Безопасно показывает системное уведомление от иконки трея."""
    if icon_obj is None:
        return
    try:
        icon_obj.notify(text, "yt-to-rutube")
    except Exception:
        pass


def create_tray_icon(
    *,
    config: AppConfig,
    worker: QueueWorker,
    panel_url: str,
    on_quit: Callable[[Any, Any], None],
    pystray_module: Any,
    desktop_show_callback: Callable[[], bool] | None = None,
    browser_opener: Callable[..., None] = open_panel_in_browser,
) -> Any:
    """Создаёт иконку и меню системного трея для десктопного или браузерного режима."""
    prev_state = {"value": "idle"}
    update_check_lock = threading.Lock()

    def _on_open_tab(_icon_obj: Any, _item: Any = None) -> None:
        browser_opener(panel_url, app_window=False)

    def _on_open_window(_icon_obj: Any, _item: Any = None) -> None:
        browser_opener(panel_url, app_window=True)

    def _on_show_desktop(_icon_obj: Any, _item: Any = None) -> None:
        if desktop_show_callback is None:
            browser_opener(panel_url, app_window=False)
            return
        if not desktop_show_callback():
            browser_opener(panel_url, app_window=False)

    def _on_run_next(icon_obj: Any, _item: Any = None) -> None:
        worker.enqueue_next_slot_now()
        safe_tray_notify(icon_obj, "Запущена выкладка следующего слота")

    def _on_toggle_schedule(icon_obj: Any, _item: Any = None) -> None:
        cur_cfg = load_config(config.root_dir)
        next_val = not cur_cfg.schedule_enabled
        save_config_overrides(config.root_dir, {"schedule_enabled": next_val})
        icon_obj.update_menu()
        safe_tray_notify(
            icon_obj,
            "Автопостинг по расписанию включён" if next_val else "Автопостинг по расписанию выключен",
        )

    def _on_toggle_autostart(icon_obj: Any, _item: Any = None) -> None:
        next_val = not is_windows_autostart_enabled()
        actual = set_windows_autostart(next_val, config.root_dir)
        save_config_overrides(config.root_dir, {"autostart_windows": actual})
        icon_obj.update_menu()

    def _on_open_login(icon_obj: Any, _item: Any = None) -> None:
        try:
            worker.open_rutube_login(blocking=False)
        except ProfileBusyError as exc:
            safe_tray_notify(icon_obj, str(exc))

    def _on_check_updates(icon_obj: Any, _item: Any = None) -> None:
        if not update_check_lock.acquire(blocking=False):
            safe_tray_notify(icon_obj, "Проверка обновлений уже выполняется")
            return

        def _run_check() -> None:
            note_text = ""
            try:
                res = worker.check_updates_now()
            except Exception as exc:
                note_text = f"Не удалось проверить обновления: {exc}"
            else:
                if res.get("error"):
                    note_text = f"Ошибка проверки обновлений: {res['error']}"
                elif res.get("update_available") and res.get("latest"):
                    ver = res["latest"].get("version") or ""
                    note_text = f"Доступна новая версия {ver} - откройте панель для установки"
                else:
                    cur = res.get("current_version") or __version__
                    note_text = f"Установлена актуальная версия {cur}"
            finally:
                update_check_lock.release()
            if note_text:
                safe_tray_notify(icon_obj, note_text)

        try:
            threading.Thread(
                target=_run_check,
                name="yt2rutube-update-check",
                daemon=True,
            ).start()
        except Exception:
            update_check_lock.release()
            raise

    if desktop_show_callback is not None:
        primary_items = [
            pystray_module.MenuItem("Открыть окно приложения", _on_show_desktop, default=True),
            pystray_module.MenuItem("Открыть в браузере", _on_open_tab),
        ]
    else:
        primary_items = [
            pystray_module.MenuItem("Открыть панель управления", _on_open_tab, default=True),
            pystray_module.MenuItem("Открыть компактным окном", _on_open_window),
        ]

    menu = pystray_module.Menu(
        *primary_items,
        pystray_module.Menu.SEPARATOR,
        pystray_module.MenuItem("Опубликовать следующий слот сейчас", _on_run_next),
        pystray_module.MenuItem(
            "Автопостинг на этом ПК",
            _on_toggle_schedule,
            checked=lambda _item: load_config(config.root_dir).schedule_enabled,
        ),
        pystray_module.MenuItem(
            "Запускать вместе с Windows",
            _on_toggle_autostart,
            checked=lambda _item: is_windows_autostart_enabled(),
        ),
        pystray_module.MenuItem("Войти в Студию RUTUBE (браузер)", _on_open_login),
        pystray_module.MenuItem("Проверить обновления", _on_check_updates),
        pystray_module.Menu.SEPARATOR,
        pystray_module.MenuItem("Выход", on_quit),
    )

    tray_icon = pystray_module.Icon(
        "yt-to-rutube",
        create_tray_icon_image("idle"),
        "yt-to-rutube: Ожидание задач",
        menu,
    )

    def _on_worker_state(snap: WorkerSnapshot) -> None:
        try:
            tray_icon.icon = create_tray_icon_image(snap.state)
            short_msg = (snap.message or "Ожидание задач")[:90]
            tray_icon.title = f"yt-to-rutube: {short_msg}"
        except Exception:
            pass

        old = prev_state["value"]
        prev_state["value"] = snap.state
        if snap.state == "paused_auth" and old != "paused_auth":
            safe_tray_notify(tray_icon, "Требуется вход или прохождение капчи в Студии RUTUBE")
        elif old == "running" and snap.state == "idle" and snap.message.startswith("Опубликовано:"):
            safe_tray_notify(tray_icon, snap.message)

    worker.add_state_listener(_on_worker_state)
    return tray_icon


def _run_browser_tray_app(
    config: AppConfig,
    open_on_start: bool = True,
    app_window: bool = False,
) -> int:
    """Классический браузерный режим системного трея (резервный или по флагу --browser)."""
    import pystray
    import uvicorn
    from yt2rutube.desktop import acquire_single_instance_mutex, release_single_instance_mutex

    host = config.web_host
    port = config.web_port
    panel_url = format_local_url(host, port)

    mutex_handle = acquire_single_instance_mutex()
    try:
        worker = QueueWorker(root_dir=config.root_dir)
        tray_holder: dict[str, Any] = {"icon": None}
        server_holder: dict[str, Any] = {"server": None}

        def _request_browser_quit() -> bool:
            srv = server_holder["server"]
            if srv is not None:
                srv.should_exit = True
            worker.stop(timeout=3.0)
            icon_obj = tray_holder["icon"]
            if icon_obj is not None:
                icon_obj.stop()
            return True

        app = create_app(
            root_dir=config.root_dir,
            worker=worker,
            autostart_setter=set_windows_autostart,
            start_worker_on_boot=True,
            app_shutdown_callback=_request_browser_quit,
        )

        uv_config = uvicorn.Config(
            app,
            host=host,
            port=port,
            log_level="warning",
            log_config=None,
            timeout_graceful_shutdown=1.5,
        )
        uv_server = uvicorn.Server(uv_config)
        server_holder["server"] = uv_server
        server_thread = threading.Thread(
            target=uv_server.run,
            name="yt2rutube-uvicorn",
            daemon=True,
        )
        server_thread.start()

        def _on_quit(icon_obj: Any, _item: Any = None) -> None:
            uv_server.should_exit = True
            worker.stop(timeout=3.0)
            icon_obj.stop()

        tray_icon = create_tray_icon(
            config=config,
            worker=worker,
            panel_url=panel_url,
            on_quit=_on_quit,
            pystray_module=pystray,
            desktop_show_callback=None,
        )
        tray_holder["icon"] = tray_icon

        if open_on_start:
            def _open_after_boot() -> None:
                for _ in range(25):
                    if is_server_running(host, port, timeout=0.4):
                        break
                    time.sleep(0.2)
                open_panel_in_browser(panel_url, app_window=app_window)

            threading.Thread(target=_open_after_boot, daemon=True).start()

        tray_icon.run()
        uv_server.should_exit = True
        worker.stop(timeout=3.0)
        server_thread.join(timeout=2.5)
        if server_thread.is_alive():
            uv_server.force_exit = True
            server_thread.join(timeout=1.5)
        return 0
    finally:
        release_single_instance_mutex(mutex_handle)


def run_tray_app(
    config: AppConfig,
    open_on_start: bool = True,
    app_window: bool = False,
    browser_mode: bool = False,
) -> int:
    """Поднимает FastAPI + QueueWorker в фоне с нативным окном pywebview (или браузерным треем)."""
    log_handler = ensure_windowless_stdio(config.logs_dir)
    try:
        host = config.web_host
        port = config.web_port
        panel_url = format_local_url(host, port)

        if is_server_running(host, port):
            if open_on_start:
                if not browser_mode and request_window_show(host, port):
                    return 0
                open_panel_in_browser(panel_url, app_window=app_window)
            return 0

        if not browser_mode:
            try:
                from yt2rutube.desktop import DesktopInitError, run_desktop_app

                return run_desktop_app(config, open_on_start=open_on_start)
            except DesktopInitError as exc:
                logger.warning(
                    "Не удалось запустить нативное окно pywebview (%s). "
                    "Перехожу в браузерный режим трея.",
                    exc,
                )

        return _run_browser_tray_app(
            config,
            open_on_start=open_on_start,
            app_window=app_window,
        )
    finally:
        if log_handler is not None:
            pkg_logger = logging.getLogger("yt2rutube")
            pkg_logger.removeHandler(log_handler)
            log_handler.close()
