"""Командный интерфейс (CLI) и оркестрация очереди переноса YouTube -> Rutube."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from yt2rutube import __version__
from yt2rutube.categorizer import choose_category, load_categories
from yt2rutube.config import AppConfig, get_writable_categories_path, is_frozen_app, load_config
from yt2rutube.downloader import (
    DownloadError,
    DownloadedVideo,
    VideoMetadata,
    download_video,
    fetch_metadata,
    truncate_text,
)
from yt2rutube.git_sync import GitSyncResult, sync_files
from yt2rutube.history import HistoryEntry, HistoryStore
from yt2rutube.uploader import AuthRequiredError, RutubeUploader, UploadError


@dataclass
class SyncItemResult:
    """Итог обработки одной ссылки YouTube."""

    url: str
    youtube_id: str | None
    status: str  # "published" | "draft" | "skipped" | "failed" | "auth_required"
    category: str | None
    rutube_url: str | None
    message: str


def parse_urls_file(path: Path) -> list[str]:
    """Считывает ссылки из текстового файла, пропуская пустые строки и комментарии #."""
    urls: list[str] = []
    for raw_line in Path(path).read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        urls.append(line)
    return urls


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def prepare_video(
    url: str,
    config: AppConfig,
    history: HistoryStore,
    category_override: str | None = None,
    max_height: int | None = None,
    force: bool = False,
    fetcher: Callable[[str, AppConfig], VideoMetadata] = fetch_metadata,
    downloader: Callable[..., DownloadedVideo] = download_video,
) -> dict[str, Any]:
    """Проверяет дубль, скачивает ролик и обложку, подбирает категорию и готовит поля для Rutube."""
    meta = fetcher(url, config)
    if not force and history.is_published(meta.youtube_id):
        existing = history.get(meta.youtube_id)
        return {
            "status": "skipped",
            "youtube_id": meta.youtube_id,
            "youtube_url": url,
            "title": meta.title,
            "category": existing.category if existing else None,
            "rutube_url": existing.rutube_url if existing else None,
            "message": "Уже опубликовано ранее (используйте --force для повтора)",
        }

    available_categories = load_categories(config.categories_path)
    chosen_category = choose_category(
        meta,
        available_categories=available_categories,
        fallback=config.default_category,
        override=category_override,
    )
    downloaded = downloader(url, config, max_height=max_height, metadata=meta)

    return {
        "status": "ready",
        "youtube_id": meta.youtube_id,
        "youtube_url": url,
        "title": truncate_text(meta.title or meta.youtube_id, config.title_max_len),
        "description": truncate_text(meta.description, config.description_max_len),
        "category": chosen_category,
        "video_path": str(downloaded.video_path),
        "thumbnail_path": str(downloaded.thumbnail_path) if downloaded.thumbnail_path else None,
        "work_dir": str(downloaded.work_dir),
    }


def mark_done(
    youtube_id: str,
    youtube_url: str,
    title: str,
    category: str,
    rutube_url: str | None,
    status: str,
    config: AppConfig,
    history: HistoryStore,
    error: str | None = None,
    clean: bool = True,
) -> HistoryEntry:
    """Фиксирует итог загрузки в history.json и при clean=True очищает временную папку."""
    entry = HistoryEntry(
        youtube_id=youtube_id,
        youtube_url=youtube_url,
        title=title,
        category=category,
        status=status,
        rutube_url=rutube_url,
        uploaded_at=_utc_now_iso(),
        error=error,
    )
    history.record(entry)
    if clean:
        shutil.rmtree(config.tmp_dir / youtube_id, ignore_errors=True)
    return entry


def sync_urls(
    urls: list[str],
    config: AppConfig,
    history: HistoryStore,
    uploader: Any,
    category_override: str | None = None,
    max_height: int | None = None,
    draft: bool = False,
    force: bool = False,
    fetcher: Callable[[str, AppConfig], VideoMetadata] = fetch_metadata,
    downloader: Callable[..., DownloadedVideo] = download_video,
) -> list[SyncItemResult]:
    """Последовательно переносит список ссылок YouTube на Rutube."""
    available_categories = load_categories(config.categories_path)
    results: list[SyncItemResult] = []

    for url in urls:
        downloaded: DownloadedVideo | None = None
        meta: VideoMetadata | None = None
        chosen_category: str | None = None
        try:
            meta = fetcher(url, config)

            if not force and history.is_published(meta.youtube_id):
                existing = history.get(meta.youtube_id)
                results.append(
                    SyncItemResult(
                        url=url,
                        youtube_id=meta.youtube_id,
                        status="skipped",
                        category=existing.category if existing else None,
                        rutube_url=existing.rutube_url if existing else None,
                        message="Уже опубликовано ранее (используйте --force для повтора)",
                    )
                )
                continue

            chosen_category = choose_category(
                meta,
                available_categories=available_categories,
                fallback=config.default_category,
                override=category_override,
            )

            downloaded = downloader(
                url,
                config,
                max_height=max_height,
                metadata=meta,
            )

            upload_res = uploader.upload_video(
                downloaded,
                category=chosen_category,
                draft=draft,
            )

            history.record(
                HistoryEntry(
                    youtube_id=meta.youtube_id,
                    youtube_url=url,
                    title=meta.title,
                    category=chosen_category,
                    status=upload_res.status,
                    rutube_url=upload_res.rutube_url,
                    uploaded_at=_utc_now_iso(),
                )
            )
            shutil.rmtree(downloaded.work_dir, ignore_errors=True)

            results.append(
                SyncItemResult(
                    url=url,
                    youtube_id=meta.youtube_id,
                    status=upload_res.status,
                    category=chosen_category,
                    rutube_url=upload_res.rutube_url,
                    message="Готово",
                )
            )
        except AuthRequiredError as exc:
            if downloaded is not None:
                shutil.rmtree(downloaded.work_dir, ignore_errors=True)
            if meta is not None:
                history.record(
                    HistoryEntry(
                        youtube_id=meta.youtube_id,
                        youtube_url=url,
                        title=meta.title,
                        category=chosen_category or config.default_category,
                        status="failed",
                        rutube_url=None,
                        uploaded_at=_utc_now_iso(),
                        error=str(exc),
                    )
                )
            results.append(
                SyncItemResult(
                    url=url,
                    youtube_id=meta.youtube_id if meta else None,
                    status="auth_required",
                    category=chosen_category,
                    rutube_url=None,
                    message=str(exc),
                )
            )
            break
        except (DownloadError, UploadError, ValueError) as exc:
            if downloaded is not None:
                shutil.rmtree(downloaded.work_dir, ignore_errors=True)
            if meta is not None:
                history.record(
                    HistoryEntry(
                        youtube_id=meta.youtube_id,
                        youtube_url=url,
                        title=meta.title,
                        category=chosen_category or config.default_category,
                        status="failed",
                        rutube_url=None,
                        uploaded_at=_utc_now_iso(),
                        error=str(exc),
                    )
                )
            results.append(
                SyncItemResult(
                    url=url,
                    youtube_id=meta.youtube_id if meta else None,
                    status="failed",
                    category=chosen_category,
                    rutube_url=None,
                    message=str(exc),
                )
            )

    return results


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="yt2rutube",
        description="Перенос выбранных видео с YouTube на Rutube",
    )
    parser.add_argument(
        "-V",
        "--version",
        action="store_true",
        help="Показать текущую версию приложения и выйти",
    )
    sub = parser.add_subparsers(dest="command", required=False)

    sub.add_parser(
        "login",
        help="Открыть Chromium для входа в Студию Rutube и сохранения сессии",
    )

    inspect_cmd = sub.add_parser(
        "inspect-categories",
        help="Считать список категорий из Студии Rutube в categories.json",
    )
    inspect_cmd.add_argument(
        "--headless",
        action="store_true",
        help="Запустить браузер в фоновом режиме без окна",
    )

    sync_cmd = sub.add_parser(
        "sync",
        help="Скачать видео с YouTube и загрузить на Rutube",
    )
    sync_cmd.add_argument("urls", nargs="*", help="Ссылки на видео YouTube")
    sync_cmd.add_argument("--file", type=Path, help="Текстовый файл со списком ссылок")
    sync_cmd.add_argument("--category", type=str, default=None, help="Явно задать категорию Rutube")
    sync_cmd.add_argument("--max-height", type=int, default=None, help="Макс. высота видео (по умолч. 1080)")
    sync_cmd.add_argument("--draft", action="store_true", help="Сохранить как черновик без публикации")
    sync_cmd.add_argument("--force", action="store_true", help="Загрузить повторно, даже если уже в истории")
    sync_cmd.add_argument("--headless", action="store_true", help="Запустить браузер без видимого окна")

    prep_cmd = sub.add_parser(
        "prepare",
        help="Скачать ролик и вернуть JSON с готовыми полями для загрузки в Chrome",
    )
    prep_cmd.add_argument("url", help="Ссылка на видео YouTube")
    prep_cmd.add_argument("--category", type=str, default=None, help="Явно задать категорию Rutube")
    prep_cmd.add_argument("--max-height", type=int, default=None, help="Макс. высота видео (по умолч. 1080)")
    prep_cmd.add_argument("--force", action="store_true", help="Подготовить повторно, даже если уже в истории")

    mark_cmd = sub.add_parser(
        "mark-done",
        help="Записать итог загрузки в history.json и очистить временные файлы",
    )
    mark_cmd.add_argument("youtube_id", help="Идентификатор видео YouTube")
    mark_cmd.add_argument("--url", required=True, help="Исходная ссылка YouTube")
    mark_cmd.add_argument("--title", required=True, help="Название видео")
    mark_cmd.add_argument("--category", required=True, help="Выбранная категория Rutube")
    mark_cmd.add_argument("--rutube-url", default=None, help="Ссылка на видео в Rutube")
    mark_cmd.add_argument(
        "--status",
        choices=["published", "draft", "failed"],
        default="published",
        help="Статус записи в истории",
    )
    mark_cmd.add_argument("--error", default=None, help="Текст ошибки (если status=failed)")
    mark_cmd.add_argument("--keep-tmp", action="store_true", help="Не удалять временную папку в tmp/")
    mark_cmd.add_argument(
        "--no-git-sync",
        action="store_true",
        help="Не делать автокоммит и автопуш history.json",
    )

    web_cmd = sub.add_parser(
        "web",
        help="Запустить локальный веб-сервер и открыть панель управления в браузере",
    )
    web_cmd.add_argument("--host", type=str, default=None, help="Хост сервера (по умолч. 127.0.0.1)")
    web_cmd.add_argument("--port", type=int, default=None, help="Порт сервера (по умолч. 8765)")
    web_cmd.add_argument("--no-browser", action="store_true", help="Не открывать браузер при старте")
    web_cmd.add_argument(
        "--app-window",
        action="store_true",
        help="Открыть панель компактным окном приложения (--app)",
    )

    tray_cmd = sub.add_parser(
        "tray",
        help="Запустить фоновый сервер, нативное окно и иконку в системном трее Windows",
    )
    tray_cmd.add_argument(
        "--no-open",
        "--minimized",
        dest="no_open",
        action="store_true",
        help="Запустить свёрнутым в системный трей без показа окна (для автозапуска с Windows)",
    )
    tray_cmd.add_argument(
        "--browser",
        action="store_true",
        help="Запустить в браузерном режиме без нативного окна pywebview",
    )
    tray_cmd.add_argument(
        "--app-window",
        action="store_true",
        help="Открыть веб-панель компактным окном браузера (--app, для браузерного режима)",
    )
    tray_cmd.add_argument(
        "--root",
        type=Path,
        default=None,
        help="Путь к корневой папке проекта",
    )

    return parser


def _print_summary(results: list[SyncItemResult]) -> None:
    print("\n=== Итоги переноса ===")
    for item in results:
        vid = item.youtube_id or "?"
        cat = f" [{item.category}]" if item.category else ""
        link = f" -> {item.rutube_url}" if item.rutube_url else ""
        print(f"- {item.status.upper()} ({vid}){cat}{link} | {item.message}")


def main(argv: list[str] | None = None) -> int:
    """Точка входа CLI."""
    if sys.stdout is not None and hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if sys.stderr is not None and hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    raw_argv = list(sys.argv[1:]) if argv is None else list(argv)
    if not raw_argv and is_frozen_app():
        raw_argv = ["tray"]

    parser = _build_parser()
    args = parser.parse_args(raw_argv)
    if args.version:
        print(f"yt-to-rutube {__version__}")
        return 0
    if not args.command:
        parser.error("не указана команда (например: tray, web, sync, prepare, mark-done)")

    root_override = getattr(args, "root", None)
    config = load_config(root_dir=root_override) if root_override is not None else load_config()

    if args.command == "login":
        RutubeUploader(config).login()
        print("Сессия сохранена в", config.profile_dir)
        return 0

    if args.command == "inspect-categories":
        if args.headless:
            config.headless = True
        try:
            categories = RutubeUploader(config).inspect_categories()
        except AuthRequiredError as exc:
            print(f"AUTH_REQUIRED: {exc}", file=sys.stderr)
            return 2
        except UploadError as exc:
            print(f"ОШИБКА: {exc}", file=sys.stderr)
            return 1
        saved_path = get_writable_categories_path(config)
        print(f"Сохранено категорий ({len(categories)}) в {saved_path}:")
        for cat in categories:
            print(f"  - {cat}")
        return 0

    if args.command == "sync":
        if args.headless:
            config.headless = True

        all_urls: list[str] = list(args.urls or [])
        if args.file is not None:
            all_urls.extend(parse_urls_file(args.file))

        if not all_urls:
            print("Не передано ни одной ссылки YouTube (укажите URL или --file).", file=sys.stderr)
            return 1

        history = HistoryStore(config.history_path)
        uploader = RutubeUploader(config)
        results = sync_urls(
            urls=all_urls,
            config=config,
            history=history,
            uploader=uploader,
            category_override=args.category,
            max_height=args.max_height,
            draft=args.draft,
            force=args.force,
        )
        _print_summary(results)

        if any(r.status == "auth_required" for r in results):
            return 2
        if any(r.status == "failed" for r in results):
            return 1
        return 0

    if args.command == "prepare":
        history = HistoryStore(config.history_path)
        try:
            payload = prepare_video(
                url=args.url,
                config=config,
                history=history,
                category_override=args.category,
                max_height=args.max_height,
                force=args.force,
            )
        except (DownloadError, ValueError) as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
            return 1
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "mark-done":
        history = HistoryStore(config.history_path)
        entry = mark_done(
            youtube_id=args.youtube_id,
            youtube_url=args.url,
            title=args.title,
            category=args.category,
            rutube_url=args.rutube_url,
            status=args.status,
            config=config,
            history=history,
            error=args.error,
            clean=not args.keep_tmp,
        )
        if args.no_git_sync:
            sync_res = GitSyncResult(
                status="disabled",
                committed=False,
                pushed=False,
                commit_hash=None,
                message="Автосинхронизация отключена флагом --no-git-sync",
            )
        else:
            sync_res = sync_files(
                repo_dir=config.data_dir,
                paths=[config.history_path],
                message=f"chore(history): отметить {entry.status} {entry.youtube_id}",
                push=True,
            )
        payload = asdict(entry)
        payload["git_sync"] = asdict(sync_res)
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0

    if args.command == "web":
        import threading
        import time
        import uvicorn
        from yt2rutube.webapp import create_app, format_local_url, is_server_running, open_panel_in_browser

        host = args.host or config.web_host
        port = args.port or config.web_port
        panel_url = format_local_url(host, port)

        if is_server_running(host, port):
            if not args.no_browser:
                open_panel_in_browser(panel_url, app_window=args.app_window)
            print(f"Панель управления уже запущена: {panel_url}")
            return 0

        app = create_app(root_dir=config.root_dir)
        if not args.no_browser:
            def _delayed_open() -> None:
                time.sleep(0.8)
                open_panel_in_browser(panel_url, app_window=args.app_window)

            threading.Thread(target=_delayed_open, daemon=True).start()

        print(f"Запуск локальной панели управления: {panel_url}")
        uvicorn.run(app, host=host, port=port, log_level="info")
        return 0

    if args.command == "tray":
        from yt2rutube.tray import run_tray_app

        return run_tray_app(
            config,
            open_on_start=not args.no_open,
            app_window=args.app_window,
            browser_mode=args.browser,
        )

    return 1
