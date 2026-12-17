# Статус проекта `yt-to-rutube`

Обновлено: 2026-12-17

## Где сейчас проект

- **Версия:** `1.0.1` (исправлен CSS-баг `[hidden]` и вынесена отдельная вкладка «Настройки»).
- **Репозиторий:** публичный GitHub `https://github.com/Ozimnadius/yt-to-rutube` (основная ветка `master`, лицензия MIT).
- **Тесты:** 193 юнит- и интеграционных теста (`.\.venv\Scripts\pytest.exe -v`) и проверка синтаксиса фронтенда (`node --check src/yt2rutube/static/app.js`) - все зелёные.
- **Хранение пользовательских данных:** `history.json`, `queue.json`, `playlists.json` и `config.json` находятся в `.gitignore` и не отслеживаются в публичном репозитории. В установленной версии Windows данные хранятся в `%LOCALAPPDATA%\yt-to-rutube\` либо в выбранной пользователем папке `data_dir` (облачный диск или отдельный приватный Git-репозиторий).
- **Сборка и авторелиз:** настроены `PyInstaller (onedir)`, `Inno Setup 6` (`packaging/installer.iss`), единый скрипт сборки `packaging/build_release.py`, CI (`.github/workflows/ci.yml`) и авторелиз по тегу `v*.*.*` (`.github/workflows/release.yml`).

## Текущий состав возможностей (`v1.0.1`)

1. **Нативное Windows-приложение и трей (`desktop.py`, `tray.py`, `autostart.py`):**
   - единый процесс с нативным окном `pywebview` (`Edge WebView2`), локальным сервером `uvicorn` и системным треем `pystray` (без Electron и Node.js);
   - защита от повторного запуска (`single-instance` через Win32 Mutex `Local\YtToRutubeAppRunning` и `POST /api/window/show`), сворачивание по крестику `X` в трей, автозапуск в `HKCU\...\Run`, открытие внешних ссылок в системном браузере и автоматический fallback в браузерный режим при отсутствии WebView2.
2. **Гибридный загрузчик RUTUBE (`rutube_api.py`, `uploader.py`):**
   - прямой HTTP API + потоковый `Tus-Resumable: 1.0.0` на `httpx` с честным прогрессом `0-100%`, докачкой через `HEAD`, ротацией кук в `.profile/api_cookies.json` и автообновлением `jwt`;
   - автоматический откат на браузерный Playwright (`Chrome -> Microsoft Edge -> Chromium` с изолированным профилем `.profile/`) и настройка `upload_engine` (`auto` / `api` / `browser`);
   - фоновая доводка многосерийных плейлистов в режиме «Сериал» после завершения модерации RUTUBE.
3. **Живые статусы и сверка с каналом (`rutube_api.py`, `history.py`, `queue_store.py`, `worker.py`):**
   - точная классификация статусов видео RUTUBE (`processing` с процентом перекодирования, `moderation`, `published`, `rejected`, `deleted`, `draft`);
   - карточки остаются в очереди до выхода в `published` (для сериалов - до включения режима «Сериал»), история сверяется с каналом в фоне и по кнопке «Сверить с RUTUBE».
4. **Автономная упаковка и обновления (`updater.py`, `packaging/`, `.github/workflows/`):**
   - разделение `app_data_dir` и `data_dir` с безопасной миграцией папки базы без перезаписи файлов;
   - проверка стабильных релизов GitHub с проверкой `SHA256SUMS.txt` и тихим обновлением Inno Setup (`/VERYSILENT`), плюс отдельное атомарное обновление `yt-dlp.exe` с проверкой `SHA2-256SUMS`;
   - автоматическая сборка `yt-to-rutube-Setup-<version>.exe`, `yt-to-rutube-<version>-win64-portable.zip` и `SHA256SUMS.txt` в GitHub Actions.

## Известные ограничения

- Поскольку Windows-установщик не подписан платным EV-сертификатом, при первом запуске Windows SmartScreen может показать стандартное предупреждение («Подробнее -> Выполнить в любом случае»); подлинность файла проверяется по `SHA256SUMS.txt` из релиза.
- Первичная авторизация в Студии RUTUBE и прохождение капчи (при её появлении) выполняются пользователем вручную в изолированном окне браузера (кнопка «Войти» в панели).
- При ручной отладке вёрстки через `chrome-devtools-mcp` для передачи больших файлов в настройках MCP требуется флаг `--workspace <путь к папке проекта>`.
