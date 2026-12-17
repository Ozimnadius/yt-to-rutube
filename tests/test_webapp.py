"""Интеграционные тесты локального веб-сервера FastAPI и CLI-команды web."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from yt2rutube import cli as cli_module
from yt2rutube.cli import main
from yt2rutube.config import load_config
from yt2rutube.downloader import VideoMetadata
from yt2rutube.git_sync import GitSyncResult
from yt2rutube.history import HistoryEntry, HistoryStore
from yt2rutube.webapp import create_app
from yt2rutube.worker import QueueWorker


def _fake_meta(vid: str) -> VideoMetadata:
    return VideoMetadata(
        youtube_id=vid,
        youtube_url=f"https://youtu.be/{vid}",
        title=f"Аниме выпуск {vid}",
        description="Описание #КитайскоеДунхуа",
        youtube_categories=["Film & Animation"],
        tags=["аниме"],
        duration_sec=1440,
        thumbnail_url=f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
    )


def _noop_git(*_a, **_kw) -> GitSyncResult:
    return GitSyncResult(
        status="synced",
        committed=True,
        pushed=True,
        commit_hash="aaa1111",
        message="Синхронизировано",
    )


def _make_client(tmp_path: Path) -> tuple[TestClient, QueueWorker]:
    cfg = load_config(root_dir=tmp_path)

    class DummyUploader:
        def login(self) -> None:
            pass

        def check_auth_status(self) -> dict[str, Any]:
            return {"authorized": True, "url": "https://studio.rutube.ru/videos", "reason": None}

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: DummyUploader(),
        fetcher=lambda url, _c: _fake_meta(url.rsplit("/", 1)[-1]),
        playlist_fetcher=lambda _url, _c: (
            "Тестовый плейлист",
            [{"youtube_id": "pv1", "url": "https://www.youtube.com/watch?v=pv1", "title": "Ролик 1"}],
        ),
        git_puller=_noop_git,
        git_pusher=_noop_git,
    )
    app = create_app(
        root_dir=cfg.root_dir,
        worker=worker,
        fetcher=lambda url, _c: _fake_meta(url.rsplit("/", 1)[-1]),
        playlist_fetcher=lambda _url, _c: (
            "Тестовый плейлист",
            [{"youtube_id": "pv1", "url": "https://www.youtube.com/watch?v=pv1", "title": "Ролик 1"}],
        ),
        git_pusher=_noop_git,
        autostart_setter=lambda enabled, _root: enabled,
        start_worker_on_boot=False,
    )
    return TestClient(app), worker


def test_webapp_health_and_root_html(tmp_path: Path) -> None:
    client, _worker = _make_client(tmp_path)

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    index = client.get("/")
    assert index.status_code == 200
    assert "yt-to-rutube" in index.text
    assert "Очередь" in index.text


def test_webapp_serves_favicon_links_and_assets(tmp_path: Path) -> None:
    client, _worker = _make_client(tmp_path)

    index = client.get("/")
    assert 'rel="icon"' in index.text
    assert "/static/favicon.svg" in index.text

    svg = client.get("/static/favicon.svg")
    assert svg.status_code == 200
    assert "<svg" in svg.text

    ico = client.get("/favicon.ico")
    assert ico.status_code == 200
    assert len(ico.content) > 100


def test_webapp_preview_queue_series_playlists_history_and_settings(tmp_path: Path) -> None:
    client, _worker = _make_client(tmp_path)
    cfg = load_config(root_dir=tmp_path)
    HistoryStore(cfg.history_path).record(
        HistoryEntry(
            youtube_id="already1",
            youtube_url="https://youtu.be/already1",
            title="Старое видео",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/already1/",
            uploaded_at="2026-12-15T10:00:00Z",
        )
    )

    # 1. Превью ссылок (определяет автокатегорию Аниме и флаг already_published)
    prev = client.post(
        "/api/preview",
        json={"urls": ["https://youtu.be/already1", "https://youtu.be/new_ep1", "https://youtu.be/new_ep2"]},
    )
    assert prev.status_code == 200
    items = prev.json()["videos"]
    assert len(items) == 3
    assert items[0]["already_published"] is True
    assert items[1]["already_published"] is False
    assert items[1]["category"] == "Аниме"

    # 2. Добавление сериала и одиночного видео в очередь
    add_series = client.post(
        "/api/queue",
        json={
            "kind": "series",
            "series_title": "Новый сериал",
            "videos": [items[1], items[2]],
        },
    )
    assert add_series.status_code == 201
    series_id = add_series.json()["item"]["id"]

    add_single = client.post(
        "/api/queue",
        json={
            "kind": "single",
            "videos": [items[1]],
        },
    )
    assert add_single.status_code == 201
    single_id = add_single.json()["item"]["id"]

    # 3. Изменение категории и порядка серий в сериале
    patched = client.patch(
        f"/api/queue/{series_id}",
        json={
            "series_title": "Новый сериал (режиссёрская версия)",
            "video_updates": [{"youtube_id": "new_ep2", "category": "Мультфильмы"}],
            "reorder_video_ids": ["new_ep2", "new_ep1"],
        },
    )
    assert patched.status_code == 200
    assert patched.json()["item"]["series_title"] == "Новый сериал (режиссёрская версия)"
    assert [v["youtube_id"] for v in patched.json()["item"]["videos"]] == ["new_ep2", "new_ep1"]
    assert patched.json()["item"]["videos"][0]["category"] == "Мультфильмы"

    # 4. Перестановка очереди и удаление
    reord = client.post("/api/queue/reorder", json={"ordered_ids": [single_id, series_id]})
    assert reord.status_code == 200
    assert [it["id"] for it in reord.json()["items"]] == [single_id, series_id]

    deleted = client.delete(f"/api/queue/{single_id}")
    assert deleted.status_code == 200
    assert len(client.get("/api/queue").json()["items"]) == 1

    # 5. Подписки на YouTube-плейлисты
    pl_resp = client.post(
        "/api/playlists",
        json={
            "playlist_url": "https://www.youtube.com/playlist?list=PL_TEST",
            "category_override": "Аниме",
        },
    )
    assert pl_resp.status_code == 201
    pl_id = pl_resp.json()["playlist"]["id"]
    assert pl_resp.json()["playlist"]["title"] == "Тестовый плейлист"

    pl_toggle = client.patch(f"/api/playlists/{pl_id}", json={"enabled": False})
    assert pl_toggle.status_code == 200
    assert pl_toggle.json()["playlist"]["enabled"] is False

    assert client.delete(f"/api/playlists/{pl_id}").status_code == 200

    # 6. История, категории и настройки расписания
    hist = client.get("/api/history")
    assert hist.status_code == 200
    assert hist.json()["entries"][0]["youtube_id"] == "already1"

    cats = client.get("/api/categories")
    assert cats.status_code == 200
    assert "Аниме" in cats.json()["categories"]

    upd_set = client.patch(
        "/api/settings",
        json={"schedule_enabled": True, "schedule_time": "20:00", "daily_limit": 2},
    )
    assert upd_set.status_code == 200
    assert upd_set.json()["settings"]["schedule_enabled"] is True
    assert upd_set.json()["settings"]["schedule_time"] == "20:00"
    assert upd_set.json()["settings"]["daily_limit"] == 2


def test_webapp_returns_409_when_profile_lock_is_busy(tmp_path: Path) -> None:
    client, worker = _make_client(tmp_path)

    assert worker._profile_lock.acquire(blocking=False) is True
    try:
        resp = client.post("/api/auth/login")
        assert resp.status_code == 409
        assert "занят" in resp.json()["detail"].lower()
    finally:
        worker._profile_lock.release()


def test_cli_web_reuses_already_running_instance_without_crashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    opened_urls: list[tuple[str, bool]] = []

    monkeypatch.setattr(cli_module, "load_config", lambda: cfg)
    monkeypatch.setattr("yt2rutube.webapp.is_server_running", lambda host, port: True)
    monkeypatch.setattr(
        "yt2rutube.webapp.open_panel_in_browser",
        lambda url, app_window=False: opened_urls.append((url, app_window)),
    )

    code = main(["web", "--port", "8765", "--app-window"])
    assert code == 0
    assert opened_urls == [("http://127.0.0.1:8765", True)]


def test_webapp_app_js_refreshes_queue_between_series_episodes_and_disables_running_card_button(
    tmp_path: Path,
) -> None:
    """Регрессия T1/T2: SSE должен обновлять очередь при смене серии и этапа, а не только при остановке воркера."""
    client, _worker = _make_client(tmp_path)

    index_resp = client.get("/")
    assert index_resp.status_code == 200
    assert "no-cache" in (index_resp.headers.get("cache-control") or "").lower()

    js_resp = client.get("/static/app.js")
    assert js_resp.status_code == 200
    js = js_resp.text
    assert "prevVideoId !== snap.current_video_id" in js
    assert "prevStage !== snap.stage" in js
    assert "Выполняется..." in js
    assert "isEditingQueue()" in js
    assert "awaiting_series" in js
    assert "Проверить статус сейчас" in js
    assert "Обработка на RUTUBE" in js
    assert "Модерация на RUTUBE" in js
    assert "Отклонено модерацией" in js
    assert "processing_pct" in js
    assert "moderation_check" in js
    assert "history_sync" in js
    assert "series_done" in js
    assert "btn-sync-rutube" in js


def test_webapp_upload_engine_setting_validation_and_ui_controls(tmp_path: Path) -> None:
    client, _worker = _make_client(tmp_path)

    # По умолчанию в состоянии и настройках отдаётся upload_engine = "auto"
    state_resp = client.get("/api/state")
    assert state_resp.status_code == 200
    assert state_resp.json()["settings"]["upload_engine"] == "auto"

    for engine in ("api", "browser", "auto"):
        upd = client.patch("/api/settings", json={"upload_engine": engine})
        assert upd.status_code == 200
        assert upd.json()["settings"]["upload_engine"] == engine
        assert client.get("/api/settings").json()["settings"]["upload_engine"] == engine

    bad = client.patch("/api/settings", json={"upload_engine": "invalid_mode"})
    assert bad.status_code == 400

    index_html = client.get("/").text
    assert 'id="set-upload-engine"' in index_html
    assert "Движок загрузки RUTUBE" in index_html
    assert "/static/styles.css?v=11" in index_html
    assert "/static/app.js?v=11" in index_html
    assert 'id="btn-sync-rutube"' in index_html
    assert 'value="processing"' in index_html
    assert 'value="moderation"' in index_html
    assert 'value="rejected"' in index_html

    app_js = client.get("/static/app.js").text
    assert "set-upload-engine" in app_js
    assert "upload_engine" in app_js
    assert "initExternalLinks" in app_js
    assert "open_external" in app_js
    assert 'window.open(parsed.href, "_blank", "noopener")' in app_js


def test_webapp_auth_check_returns_502_on_upload_error_and_clears_worker_stage(tmp_path: Path) -> None:
    from yt2rutube.rutube_api import RutubeApiError

    cfg = load_config(root_dir=tmp_path)

    class BrokenAuthUploader:
        def check_auth_status(self) -> dict[str, Any]:
            raise RutubeApiError("Сбой связи со Студией RUTUBE")

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: BrokenAuthUploader(),
        git_puller=_noop_git,
        git_pusher=_noop_git,
    )
    app = create_app(
        root_dir=cfg.root_dir,
        worker=worker,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
    )
    client = TestClient(app)

    resp = client.post("/api/auth/check")
    assert resp.status_code == 502
    assert "Сбой связи" in resp.json()["detail"]
    assert worker.get_snapshot().stage == ""


def test_webapp_history_sync_rutube_endpoint_ok_401_502_and_409(tmp_path: Path) -> None:
    from yt2rutube.queue_store import QueueStore, QueueVideo
    from yt2rutube.rutube_api import RutubeApiError, RutubeVideoStatus
    from yt2rutube.uploader import AuthRequiredError

    cfg = load_config(root_dir=tmp_path)
    rt_del = "aaaa0000000000000000000000000001"
    rt_mod = "bbbb0000000000000000000000000002"

    h_store = HistoryStore(cfg.history_path)
    h_store.record(
        HistoryEntry(
            youtube_id="yt_1",
            youtube_url="https://youtu.be/yt_1",
            title="Удалённый на канале",
            category="Аниме",
            status="published",
            rutube_url=f"https://rutube.ru/video/{rt_del}/",
            uploaded_at="2026-12-16T10:00:00Z",
        )
    )
    h_store.record(
        HistoryEntry(
            youtube_id="yt_2",
            youtube_url="https://youtu.be/yt_2",
            title="Прошёл модерацию",
            category="Аниме",
            status="moderation",
            rutube_url=f"https://rutube.ru/video/{rt_mod}/",
            uploaded_at="2026-12-17T10:00:00Z",
        )
    )
    q_store = QueueStore(cfg.queue_path)
    q_item = q_store.add_single(
        QueueVideo(
            youtube_id="yt_2",
            youtube_url="https://youtu.be/yt_2",
            title="Прошёл модерацию",
            description="",
            category="Аниме",
            status="moderation",
            rutube_url=f"https://rutube.ru/video/{rt_mod}/",
        )
    )
    q_store.set_item_status(q_item.id, "moderation")

    mode = {"behavior": "ok"}

    class ControllableUploader:
        def sync_videos_statuses(self, video_ids: list[str]) -> dict[str, RutubeVideoStatus]:
            if mode["behavior"] == "auth":
                raise AuthRequiredError("Нужен повторный вход")
            if mode["behavior"] == "api_err":
                raise RutubeApiError("Шлюз RUTUBE недоступен")
            return {
                rt_del: RutubeVideoStatus(rt_del, "deleted"),
                rt_mod: RutubeVideoStatus(rt_mod, "published"),
            }

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        uploader_factory=lambda _c: ControllableUploader(),
        git_puller=_noop_git,
        git_pusher=_noop_git,
    )
    app = create_app(
        root_dir=cfg.root_dir,
        worker=worker,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
    )
    client = TestClient(app)

    # 1. Успешная сверка обновляет history.json и очищает прошедшую модерацию карточку в queue.json
    ok_resp = client.post("/api/history/sync-rutube")
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["sync"]["checked"] == 2
    assert body["sync"]["updated"] == 2
    assert body["sync"]["deleted"] == 1
    assert body["sync"]["published"] == 1
    by_id = {e["youtube_id"]: e["status"] for e in body["entries"]}
    assert by_id == {"yt_1": "deleted", "yt_2": "published"}
    assert client.get("/api/queue").json()["items"] == []

    # 2. 401 при AuthRequiredError
    mode["behavior"] = "auth"
    h_store.update_status("yt_2", "published")
    resp_401 = client.post("/api/history/sync-rutube")
    assert resp_401.status_code == 401

    # 3. 502 при UploadError / RutubeApiError
    mode["behavior"] = "api_err"
    resp_502 = client.post("/api/history/sync-rutube")
    assert resp_502.status_code == 502

    # 4. 409 при занятом _profile_lock
    assert worker._profile_lock.acquire(blocking=False) is True
    try:
        resp_409 = client.post("/api/history/sync-rutube")
        assert resp_409.status_code == 409
    finally:
        worker._profile_lock.release()


def test_webapp_window_show_endpoint_with_and_without_callback(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = load_config(root_dir=tmp_path)

    # 1. Без callback (браузерный режим) -> shown=False, mode="browser"
    browser_app = create_app(root_dir=cfg.root_dir, git_pusher=_noop_git, start_worker_on_boot=False)
    browser_client = TestClient(browser_app)
    resp = browser_client.post("/api/window/show")
    assert resp.status_code == 200
    assert resp.json() == {"shown": False, "mode": "browser"}

    # 2. С callback (десктопный режим) -> shown=True, mode="desktop"
    called = {"n": 0}

    def _show_ok() -> bool:
        called["n"] += 1
        return True

    desktop_app = create_app(
        root_dir=cfg.root_dir,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
        window_show_callback=_show_ok,
    )
    desktop_client = TestClient(desktop_app)
    resp_ok = desktop_client.post("/api/window/show")
    assert resp_ok.status_code == 200
    assert resp_ok.json() == {"shown": True, "mode": "desktop"}
    assert called["n"] == 1

    # 3. Если callback выбросил исключение -> логируем ошибку и возвращаем shown=False без 500
    def _show_fail() -> bool:
        raise RuntimeError("Окно недоступно")

    broken_app = create_app(
        root_dir=cfg.root_dir,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
        window_show_callback=_show_fail,
    )
    with caplog.at_level("ERROR", logger="yt2rutube.webapp"):
        resp_err = TestClient(broken_app).post("/api/window/show")
    assert resp_err.status_code == 200
    assert resp_err.json() == {"shown": False, "mode": "desktop"}
    assert "window_show_callback" in caplog.text
    assert "Окно недоступно" in caplog.text


def test_request_window_show_and_format_local_url_handle_ipv4_ipv6_and_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import json
    import urllib.error
    from yt2rutube.webapp import format_local_url, is_server_running, request_window_show

    assert format_local_url("0.0.0.0", 8765, "/api/health") == "http://127.0.0.1:8765/api/health"
    assert format_local_url("::", 8765, "/api/health") == "http://127.0.0.1:8765/api/health"
    assert format_local_url("::1", 8765, "/api/window/show") == "http://[::1]:8765/api/window/show"
    assert format_local_url("[::1]", 8765, "/api/health") == "http://[::1]:8765/api/health"

    class _FakeResp(io.BytesIO):
        def __init__(self, status: int, body: dict[str, Any]) -> None:
            super().__init__(json.dumps(body).encode("utf-8"))
            self.status = status

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_a: Any) -> None:
            self.close()

    captured_requests: list[tuple[str, str]] = []

    def _urlopen_ok(req: Any, timeout: float = 1.5) -> _FakeResp:
        if isinstance(req, str):
            captured_requests.append((req, "GET"))
            return _FakeResp(200, {"status": "ok"})
        captured_requests.append((req.full_url, req.get_method()))
        return _FakeResp(200, {"shown": True, "mode": "desktop"})

    monkeypatch.setattr("urllib.request.urlopen", _urlopen_ok)
    assert request_window_show("0.0.0.0", 8765) is True
    assert request_window_show("::1", 8765) is True
    assert is_server_running("::1", 8765) is True
    assert captured_requests == [
        ("http://127.0.0.1:8765/api/window/show", "POST"),
        ("http://[::1]:8765/api/window/show", "POST"),
        ("http://[::1]:8765/api/health", "GET"),
    ]

    monkeypatch.setattr(
        "urllib.request.urlopen",
        lambda _req, timeout=1.5: _FakeResp(200, {"shown": False, "mode": "browser"}),
    )
    assert request_window_show("127.0.0.1", 8765) is False

    def _urlopen_err(_req: Any, timeout: float = 1.5) -> Any:
        raise urllib.error.URLError("connection refused")

    monkeypatch.setattr("urllib.request.urlopen", _urlopen_err)
    assert request_window_show("127.0.0.1", 8765) is False


def test_webapp_data_dir_switch_preserves_existing_and_hides_git_pill_flag(
    tmp_path: Path,
) -> None:
    import subprocess
    import yt2rutube
    from yt2rutube.queue_store import QueueStore, QueueVideo

    client, worker = _make_client(tmp_path)
    cfg = load_config(root_dir=tmp_path)

    # 1. На обычной папке (без .git) /api/state и /api/settings возвращают метаданные и git_sync_available=False
    st = client.get("/api/state")
    assert st.status_code == 200
    st_body = st.json()
    assert st_body["app_version"] == yt2rutube.__version__
    assert st_body["is_frozen"] is False
    assert Path(st_body["app_data_dir"]) == tmp_path
    assert Path(st_body["data_dir"]) == tmp_path
    assert st_body["data_dir_override"] is None
    assert st_body["git_sync_available"] is False
    assert st_body["settings"]["app_version"] == yt2rutube.__version__
    assert st_body["settings"]["git_sync_available"] is False

    # Записываем локальную очередь и локальную историю
    QueueStore(cfg.queue_path).add_single(
        QueueVideo(
            youtube_id="loc_q1",
            youtube_url="https://youtu.be/loc_q1",
            title="Локальный ролик в очереди",
            description="",
            category="Аниме",
        )
    )
    HistoryStore(cfg.history_path).record(
        HistoryEntry(
            youtube_id="loc_h1",
            youtube_url="https://youtu.be/loc_h1",
            title="Локальная история",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/loc_h1/",
            uploaded_at="2026-12-16T10:00:00Z",
        )
    )

    # 2. Подключаем облачную папку, где уже лежит history.json с другого ПК -> history.json не затирается!
    cloud_dir = tmp_path / "cloud_sync"
    cloud_dir.mkdir()
    HistoryStore(cloud_dir / "history.json").record(
        HistoryEntry(
            youtube_id="remote_h1",
            youtube_url="https://youtu.be/remote_h1",
            title="С другого ПК",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/remote_h1/",
            uploaded_at="2026-12-17T09:00:00Z",
        )
    )

    resp_cloud = client.post(
        "/api/settings/data-dir",
        json={"data_dir": str(cloud_dir), "copy_missing": True},
    )
    assert resp_cloud.status_code == 200
    cloud_body = resp_cloud.json()
    assert cloud_body["git_sync_available"] is False
    assert cloud_body["migration"]["history.json"] == "kept_existing"
    assert cloud_body["migration"]["queue.json"] == "copied"
    assert Path(cloud_body["settings"]["data_dir"]) == cloud_dir.resolve()
    assert cloud_body["settings"]["data_dir_override"] == str(cloud_dir.resolve())

    # История читается из cloud_dir (remote_h1 сохранён!), а очередь перенеслась
    hist_ids = [e["youtube_id"] for e in client.get("/api/history").json()["entries"]]
    assert hist_ids == ["remote_h1"]
    queue_ids = [it["videos"][0]["youtube_id"] for it in client.get("/api/queue").json()["items"]]
    assert queue_ids == ["loc_q1"]

    # 3. Переключение на Git-репозиторий включает git_sync_available=True
    git_dir = tmp_path / "git_data_repo"
    git_dir.mkdir()
    subprocess.run(["git", "init", "-b", "master"], cwd=git_dir, check=True, capture_output=True)

    resp_git = client.post(
        "/api/settings/data-dir",
        json={"data_dir": str(git_dir), "copy_missing": False},
    )
    assert resp_git.status_code == 200
    assert resp_git.json()["git_sync_available"] is True
    assert client.get("/api/state").json()["git_sync_available"] is True

    # 4. Ошибки валидации: файл вместо папки -> 400; занятый воркер -> 409
    bad_file = tmp_path / "file.txt"
    bad_file.write_text("x", encoding="utf-8")
    assert client.post("/api/settings/data-dir", json={"data_dir": str(bad_file)}).status_code == 400

    assert worker._profile_lock.acquire(blocking=False) is True
    try:
        busy = client.post("/api/settings/data-dir", json={"data_dir": None})
        assert busy.status_code == 409
    finally:
        worker._profile_lock.release()

    # 5. Сброс обратно на локальную папку
    resp_reset = client.post(
        "/api/settings/data-dir",
        json={"data_dir": None, "copy_missing": False},
    )
    assert resp_reset.status_code == 200
    assert resp_reset.json()["settings"]["data_dir_override"] is None
    assert Path(resp_reset.json()["settings"]["data_dir"]) == tmp_path
    assert resp_reset.json()["git_sync_available"] is False

    # 6. Проверяем элементы UI в index.html и логику в app.js
    html = client.get("/").text
    assert 'id="data-dir-card"' in html
    assert 'id="btn-choose-data-dir"' in html
    assert 'id="btn-save-data-dir"' in html
    assert 'id="btn-reset-data-dir"' in html
    assert 'id="data-dir-mode-badge"' in html
    assert 'id="app-version"' in html

    js = client.get("/static/app.js").text
    assert "choose_data_dir" in js
    assert "/api/settings/data-dir" in js
    assert "git_sync_available" in js


def test_webapp_app_shutdown_endpoint_with_and_without_callback(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)

    app_no_cb = create_app(root_dir=cfg.root_dir, git_pusher=_noop_git, start_worker_on_boot=False)
    resp_no = TestClient(app_no_cb).post("/api/app/shutdown")
    assert resp_no.status_code == 200
    assert resp_no.json() == {"stopping": False}

    called = {"count": 0}

    def _shutdown_cb() -> bool:
        called["count"] += 1
        return True

    app_with_cb = create_app(
        root_dir=cfg.root_dir,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
        app_shutdown_callback=_shutdown_cb,
    )
    resp_yes = TestClient(app_with_cb).post("/api/app/shutdown")
    assert resp_yes.status_code == 200
    assert resp_yes.json() == {"stopping": True}
    assert called["count"] == 1


def test_updates_install_and_yt_dlp_return_409_while_worker_running(
    tmp_path: Path,
) -> None:
    client, worker = _make_client(tmp_path)

    # 1. При state == "running" оба эндпоинта обязаны вернуть 409
    worker._update_snapshot(state="running")
    try:
        r_inst = client.post("/api/updates/install")
        assert r_inst.status_code == 409
        r_ytdlp = client.post("/api/updates/yt-dlp")
        assert r_ytdlp.status_code == 409
    finally:
        worker._update_snapshot(state="idle")

    # 2. При занятом _profile_lock оба эндпоинта тоже возвращают 409
    assert worker._profile_lock.acquire(blocking=False) is True
    try:
        assert client.post("/api/updates/install").status_code == 409
        assert client.post("/api/updates/yt-dlp").status_code == 409
    finally:
        worker._profile_lock.release()


def test_updates_install_in_dev_mode_returns_release_url_without_launching_exe(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube import worker as worker_module
    from yt2rutube.updater import ReleaseInfo, UpdateCheckResult

    cfg = load_config(root_dir=tmp_path)
    shutdown_calls = {"count": 0}
    launch_calls = {"count": 0}

    latest_release = ReleaseInfo(
        version="1.5.0",
        tag_name="v1.5.0",
        html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.5.0",
        notes="Список улучшений версии 1.5.0",
        installer_name="yt-to-rutube-Setup-1.5.0.exe",
        installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.5.0/yt-to-rutube-Setup-1.5.0.exe",
        checksums_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.5.0/SHA256SUMS.txt",
        published_at="2026-12-17T12:00:00Z",
    )

    state_box = {"available": True}

    def _fake_check(repo: str, current_version: str, client: Any = None) -> UpdateCheckResult:
        return UpdateCheckResult(
            current_version=current_version,
            update_available=state_box["available"],
            latest=latest_release if state_box["available"] else None,
            checked_at="2026-12-17T12:10:00Z",
            error=None,
        )

    monkeypatch.setattr(worker_module, "check_app_update", _fake_check)
    monkeypatch.setattr(worker_module, "get_yt_dlp_version", lambda _c: "2026.12.12")
    monkeypatch.setattr(worker_module, "is_frozen_app", lambda: False)
    monkeypatch.setattr(
        worker_module,
        "download_and_verify_installer",
        lambda *_a, **_kw: pytest.fail("В dev-режиме установщик не должен скачиваться"),
    )
    monkeypatch.setattr(
        worker_module,
        "launch_silent_installer",
        lambda *_a, **_kw: launch_calls.__setitem__("count", launch_calls["count"] + 1),
    )

    worker = QueueWorker(root_dir=cfg.root_dir, git_puller=_noop_git, git_pusher=_noop_git)
    app = create_app(
        root_dir=cfg.root_dir,
        worker=worker,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
        app_shutdown_callback=lambda: shutdown_calls.__setitem__("count", shutdown_calls["count"] + 1) or True,
    )
    client = TestClient(app)

    # 1. Настройки автообновления через PATCH /api/settings
    st_upd = client.patch(
        "/api/settings",
        json={"auto_check_updates": False, "github_release_repo": "Ozimnadius/yt-to-rutube"},
    )
    assert st_upd.status_code == 200
    assert st_upd.json()["settings"]["auto_check_updates"] is False
    assert client.patch("/api/settings", json={"github_release_repo": "bad repo url"}).status_code == 400

    # 2. Проверка обновлений и статус
    chk = client.post("/api/updates/check")
    assert chk.status_code == 200
    assert chk.json()["update_available"] is True
    assert chk.json()["latest"]["version"] == "1.5.0"

    status_resp = client.get("/api/updates/status")
    assert status_resp.status_code == 200
    assert status_resp.json()["yt_dlp_version"] == "2026.12.12"
    assert status_resp.json()["is_frozen"] is False

    # 3. Установка в dev-режиме -> отдаёт release_url, не качает .exe и не завершает приложение
    inst = client.post("/api/updates/install")
    assert inst.status_code == 200
    body = inst.json()
    assert body["mode"] == "dev"
    assert body["started"] is False
    assert body["release_url"] == latest_release.html_url
    assert launch_calls["count"] == 0
    assert shutdown_calls["count"] == 0

    # 4. Если обновлений нет -> HTTP 400
    state_box["available"] = False
    client.post("/api/updates/check")
    assert client.post("/api/updates/install").status_code == 400


def test_updates_install_in_frozen_mode_downloads_launches_and_calls_quit_callback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube import worker as worker_module
    from yt2rutube.updater import ReleaseInfo, UpdateCheckResult, UpdateError

    cfg = load_config(root_dir=tmp_path)
    latest_release = ReleaseInfo(
        version="1.5.0",
        tag_name="v1.5.0",
        html_url="https://github.com/Ozimnadius/yt-to-rutube/releases/tag/v1.5.0",
        notes="Критическое обновление",
        installer_name="yt-to-rutube-Setup-1.5.0.exe",
        installer_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.5.0/yt-to-rutube-Setup-1.5.0.exe",
        checksums_url="https://github.com/Ozimnadius/yt-to-rutube/releases/download/v1.5.0/SHA256SUMS.txt",
        published_at="2026-12-17T12:00:00Z",
    )

    monkeypatch.setattr(
        worker_module,
        "check_app_update",
        lambda repo, cur, client=None: UpdateCheckResult(
            current_version=cur,
            update_available=True,
            latest=latest_release,
            checked_at="2026-12-17T12:15:00Z",
            error=None,
        ),
    )
    monkeypatch.setattr(worker_module, "get_yt_dlp_version", lambda _c: "2026.12.17")
    monkeypatch.setattr(worker_module, "is_frozen_app", lambda: True)

    launched_paths: list[Path] = []
    shutdown_calls = {"count": 0}
    fail_mode = {"sha_error": False}

    def _fake_download(rel: ReleaseInfo, dest_dir: Path, on_progress: Any = None, client: Any = None) -> Path:
        if fail_mode["sha_error"]:
            raise UpdateError("Контрольная сумма SHA-256 не совпала")
        dest_dir.mkdir(parents=True, exist_ok=True)
        out = dest_dir / (rel.installer_name or "setup.exe")
        out.write_bytes(b"MZ-VERIFIED")
        if on_progress:
            on_progress(50.0)
            on_progress(100.0)
        return out

    monkeypatch.setattr(worker_module, "download_and_verify_installer", _fake_download)
    monkeypatch.setattr(worker_module, "launch_silent_installer", lambda p: launched_paths.append(Path(p)))
    monkeypatch.setattr(
        worker_module,
        "update_yt_dlp_binary",
        lambda c, on_progress=None, client=None: (
            (_ for _ in ()).throw(UpdateError("Ошибка SHA2-256SUMS"))
            if fail_mode["sha_error"]
            else {
                "updated": True,
                "version": "2026.12.17",
                "previous_version": "2026.12.12",
                "release_tag": "2026.12.17",
                "path": str(c.bin_dir / "yt-dlp.exe"),
            }
        ),
    )

    worker = QueueWorker(root_dir=cfg.root_dir, git_puller=_noop_git, git_pusher=_noop_git)
    app = create_app(
        root_dir=cfg.root_dir,
        worker=worker,
        git_pusher=_noop_git,
        start_worker_on_boot=False,
        app_shutdown_callback=lambda: shutdown_calls.__setitem__("count", shutdown_calls["count"] + 1) or True,
    )
    client = TestClient(app)

    # 1. При UpdateError (битый SHA-256) -> HTTP 502, установщик и выход НЕ вызываются
    fail_mode["sha_error"] = True
    assert client.post("/api/updates/install").status_code == 502
    assert client.post("/api/updates/yt-dlp").status_code == 502
    assert launched_paths == []
    assert shutdown_calls["count"] == 0

    # 2. Успешная установка в frozen-режиме -> 200, установщик запущен и вызван app_shutdown_callback
    fail_mode["sha_error"] = False
    ok_inst = client.post("/api/updates/install")
    assert ok_inst.status_code == 200
    body = ok_inst.json()
    assert body["mode"] == "frozen"
    assert body["started"] is True
    assert body["should_quit"] is True
    assert len(launched_paths) == 1
    assert launched_paths[0].is_file()
    assert shutdown_calls["count"] == 1

    # 3. Успешное обновление yt-dlp -> 200
    ok_ytdlp = client.post("/api/updates/yt-dlp")
    assert ok_ytdlp.status_code == 200
    assert ok_ytdlp.json()["updated"] is True
    assert ok_ytdlp.json()["version"] == "2026.12.17"

    # 4. Проверяем наличие UI-элементов обновлений в index.html и логики в app.js
    html = client.get("/").text
    assert 'id="update-pill"' in html
    assert 'id="updates-card"' in html
    assert 'id="set-auto-check-updates"' in html
    assert 'id="btn-check-updates"' in html
    assert 'id="btn-install-update"' in html
    assert 'id="btn-update-yt-dlp"' in html

    js = client.get("/static/app.js").text
    assert "/api/updates/status" in js
    assert "/api/updates/check" in js
    assert "/api/updates/install" in js
    assert "/api/updates/yt-dlp" in js
    assert "update-pill" in js


def test_worker_stop_unblocks_sse_subscribers_immediately(tmp_path: Path) -> None:
    import time

    client, worker = _make_client(tmp_path)
    sub_q = worker.subscribe()
    # Считываем начальный снимок
    initial = sub_q.get_nowait()
    assert isinstance(initial, dict)

    # Полностью забиваем очередь подписчика (maxsize=64) устаревшими снимками:
    # stop() не должен падать с queue.Full и обязан сбросить буфер, доставив None первым
    for idx in range(sub_q.maxsize):
        sub_q.put_nowait({"state": "idle", "seq": idx})
    assert sub_q.full() is True

    worker.stop()
    sentinel = sub_q.get(timeout=1.0)
    assert sentinel is None

    # И реальный HTTP SSE-поток /api/events должен завершиться быстро при worker.stop()
    t0 = time.monotonic()
    with client.stream("GET", "/api/events") as resp:
        assert resp.status_code == 200
        it = resp.iter_lines()
        first_line = next(it)
        assert first_line.startswith("data: ")
        worker.stop()
        # Поток должен закрыться сразу, не дожидаясь 15-секундного keep-alive
        for _line in it:
            pass
    elapsed = time.monotonic() - t0
    assert elapsed < 3.0, f"SSE-поток закрывался слишком долго: {elapsed:.2f} с"


def test_webapp_hidden_css_rule_and_separate_settings_tab(tmp_path: Path) -> None:
    """Регрессия: правило [hidden] не перебивается flex-классами, а Настройки вынесены в отдельную вкладку."""
    client, _worker = _make_client(tmp_path)

    css = client.get("/static/styles.css").text
    assert "[hidden]" in css
    assert "display: none !important;" in css

    html = client.get("/").text
    assert 'data-tab="history"' in html
    assert 'data-tab="settings"' in html
    assert 'id="panel-history"' in html
    assert 'id="panel-settings"' in html

    # Карточки синхронизации базы и обновлений находятся внутри отдельной вкладки Настройки,
    # а выбор папки базы идёт первой карточкой для быстрого доступа к облачным дискам.
    settings_start = html.index('id="panel-settings"')
    data_dir_pos = html.index('id="data-dir-card"')
    updates_pos = html.index('id="updates-card"')
    assert settings_start < data_dir_pos < updates_pos

    js = client.get("/static/app.js").text
    assert 'switchToTab("settings")' in js
    assert 'document.querySelectorAll(".tab-panel")' in js
    assert '["add", "queue", "playlists", "history"]' not in js

    # Проверяем, что для каждой кнопки вкладки data-tab в HTML есть свой panel-<name>
    import re
    tabs = re.findall(r'data-tab="([a-z]+)"', html)
    assert tabs == ["add", "queue", "playlists", "history", "settings"]
    for tab_name in tabs:
        assert f'class="tab-panel" id="panel-{tab_name}"' in html


def test_webapp_yandex_cloud_endpoints_and_tombstones(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube import worker as worker_module
    from yt2rutube.yandex_disk import (
        TombstoneStore,
        YandexAuthTokens,
        YandexDiskAuthError,
        YandexDiskError,
        YandexSyncResult,
        YandexTokenStore,
    )

    cfg = load_config(root_dir=tmp_path)
    sync_mode = {"status": "synced", "calls": 0}

    class FakeApiYandexClient:
        def load_sync_state(self, _profile_dir: Path) -> dict[str, Any]:
            return {"files": {}, "last_synced_at": "2026-12-17T12:00:00Z"}

        def clear_sync_state(self, _profile_dir: Path) -> None:
            pass

        def sync_all(self, active_cfg: Any, client: Any = None) -> YandexSyncResult:
            sync_mode["calls"] += 1
            tokens = YandexTokenStore(active_cfg.profile_dir).load()
            if tokens is None:
                return YandexSyncResult(status="disabled", message="Не подключён")
            st = sync_mode["status"]
            if st == "auth_required":
                return YandexSyncResult(
                    status="auth_required",
                    login=tokens.login,
                    message="Требуется повторный вход",
                )
            if st == "error":
                return YandexSyncResult(
                    status="error",
                    login=tokens.login,
                    message="Сетевая ошибка",
                )
            return YandexSyncResult(
                status="synced",
                pulled=[],
                pushed=["queue.json"],
                login=tokens.login,
                synced_at="2026-12-17T12:00:00Z",
                message="Синхронизировано",
            )

    def _fake_exchange(code: str, verifier: str, client_id: str = "", client: Any = None) -> YandexAuthTokens:
        clean = code.strip()
        if clean == "bad_code":
            raise YandexDiskAuthError("Неверный код подтверждения")
        if clean == "net_err":
            raise YandexDiskError("Сервер Яндекса недоступен")
        return YandexAuthTokens(
            access_token="tok_api_ok",
            refresh_token="ref_api_ok",
            expires_at="2027-01-01T00:00:00Z",
        )

    monkeypatch.setattr(worker_module, "exchange_code_for_token", _fake_exchange)
    monkeypatch.setattr(
        worker_module,
        "get_disk_info",
        lambda token, client=None: {"login": "demo-web", "display_name": "Веб Демо"},
    )

    worker = QueueWorker(
        root_dir=cfg.root_dir,
        git_puller=_noop_git,
        git_pusher=_noop_git,
        yandex_sync_client=FakeApiYandexClient(),
    )
    app = create_app(
        root_dir=cfg.root_dir,
        worker=worker,
        fetcher=lambda url, _c: _fake_meta(url.rsplit("/", 1)[-1]),
        playlist_fetcher=lambda _url, _c: ("Плейлист", []),
        git_pusher=_noop_git,
        start_worker_on_boot=False,
    )
    client = TestClient(app)

    # 1. Изначальный статус в /api/state и /api/cloud/yandex/status
    st_resp = client.get("/api/state")
    assert st_resp.status_code == 200
    assert st_resp.json()["cloud_sync"]["enabled"] is False
    assert st_resp.json()["worker"]["cloud_sync_enabled"] is False

    cloud_st = client.get("/api/cloud/yandex/status")
    assert cloud_st.status_code == 200
    assert cloud_st.json()["enabled"] is False

    # 2. /complete до /start или с пустым кодом -> 400
    assert client.post("/api/cloud/yandex/complete", json={"code": "1234567"}).status_code == 400
    assert client.post("/api/cloud/yandex/start").status_code == 200
    assert client.post("/api/cloud/yandex/complete", json={"code": "   "}).status_code == 400

    # 3. Ошибки Яндекса -> 401 и 502, занятый воркер -> 409
    assert client.post("/api/cloud/yandex/complete", json={"code": "bad_code"}).status_code == 401
    assert client.post("/api/cloud/yandex/complete", json={"code": "net_err"}).status_code == 502
    worker._update_snapshot(state="running")
    assert client.post("/api/cloud/yandex/complete", json={"code": "7654321"}).status_code == 409
    worker._update_snapshot(state="idle")

    # 4. Успешное подключение
    ok_comp = client.post("/api/cloud/yandex/complete", json={"code": "7654321"})
    assert ok_comp.status_code == 200
    body = ok_comp.json()
    assert body["cloud_sync"]["enabled"] is True
    assert body["cloud_sync"]["login"] == "demo-web"
    assert body["sync"]["status"] == "synced"
    assert client.get("/api/state").json()["cloud_sync"]["enabled"] is True

    # 5. /sync: 200, 409 при state=="running", 401 при auth_required, 502 при сетевой ошибке
    assert client.post("/api/cloud/yandex/sync").status_code == 200

    worker._update_snapshot(state="running")
    assert client.post("/api/cloud/yandex/sync").status_code == 409
    worker._update_snapshot(state="idle")

    sync_mode["status"] = "auth_required"
    assert client.post("/api/cloud/yandex/sync").status_code == 401

    sync_mode["status"] = "error"
    assert client.post("/api/cloud/yandex/sync").status_code == 502

    sync_mode["status"] = "synced"

    # 6. DELETE /api/queue/{id} и DELETE /api/playlists/{id} записывают tombstones и синхронизируются
    add_q = client.post(
        "/api/queue",
        json={
            "kind": "single",
            "videos": [
                {
                    "youtube_id": "yt_del_1",
                    "youtube_url": "https://youtu.be/yt_del_1",
                    "title": "Ролик",
                    "description": "",
                    "category": "Аниме",
                }
            ],
        },
    )
    assert add_q.status_code == 201
    q_id = add_q.json()["item"]["id"]

    add_pl = client.post(
        "/api/playlists",
        json={"playlist_url": "https://www.youtube.com/playlist?list=PL_TEST", "title": "Тест"},
    )
    assert add_pl.status_code == 201
    pl_id = add_pl.json()["playlist"]["id"]

    calls_before_del = sync_mode["calls"]
    assert client.delete(f"/api/queue/{q_id}").status_code == 200
    assert client.delete(f"/api/playlists/{pl_id}").status_code == 200

    ts_data = TombstoneStore(cfg.profile_dir).load()
    assert q_id in ts_data["queue_deleted"]
    assert pl_id in ts_data["playlists_deleted"]
    assert sync_mode["calls"] > calls_before_del

    # 7. Отключение -> 200, локальные JSON целы
    disc = client.post("/api/cloud/yandex/disconnect")
    assert disc.status_code == 200
    assert disc.json()["cloud_sync"]["enabled"] is False
    assert cfg.queue_path.is_file()
    assert cfg.playlists_path.is_file()


def test_webapp_yandex_cloud_ui_elements_and_static_version(tmp_path: Path) -> None:
    client, _worker = _make_client(tmp_path)

    html = client.get("/").text
    assert "/static/styles.css?v=11" in html
    assert "/static/app.js?v=11" in html

    # Плашка в шапке (скрыта по умолчанию)
    assert 'id="cloud-pill" hidden' in html
    assert 'id="cloud-dot"' in html
    assert 'id="cloud-label"' in html
    assert 'id="btn-cloud-sync"' in html

    # Карточка Яндекс Диска - первая в #panel-settings (выше #data-dir-card и #updates-card)
    settings_start = html.index('id="panel-settings"')
    yandex_card_pos = html.index('id="yandex-cloud-card"')
    data_dir_pos = html.index('id="data-dir-card"')
    updates_pos = html.index('id="updates-card"')
    assert settings_start < yandex_card_pos < data_dir_pos < updates_pos

    for elem_id in (
        "yandex-status-badge",
        "btn-yandex-connect",
        "yandex-code-box",
        "input-yandex-code",
        "btn-yandex-confirm",
        "btn-yandex-reopen",
        "btn-yandex-sync",
        "btn-yandex-disconnect",
    ):
        assert f'id="{elem_id}"' in html

    js = client.get("/static/app.js").text
    assert "/api/cloud/yandex/start" in js
    assert "/api/cloud/yandex/complete" in js
    assert "/api/cloud/yandex/sync" in js
    assert "/api/cloud/yandex/disconnect" in js
    assert "cloud-pill" in js
    assert "yandex-code-box" in js
    assert "cloud_sync_enabled" in js








