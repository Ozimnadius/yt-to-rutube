"""Юнит-тесты прямого HTTP API загрузчика Студии RUTUBE (RutubeApiUploader) и экспорта кук."""

from __future__ import annotations

import base64
import json
import shutil
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from yt2rutube.config import load_config
from yt2rutube.downloader import DownloadedVideo, VideoMetadata
from yt2rutube.rutube_api import (
    API_BASE_URL,
    PANGOLIN_STUDIO_URL,
    TOKEN_REFRESH_URL,
    UPLOAD_BASE_URL,
    HybridRutubeUploader,
    RutubeApiError,
    RutubeApiUploader,
    RutubePostPublishError,
    RutubeVideoStatus,
    classify_rutube_video_status,
    extract_rutube_video_id,
)
from yt2rutube.uploader import (
    API_COOKIES_FILENAME,
    AuthRequiredError,
    RutubeUploader,
    UploadError,
    UploadResult,
    save_cookies_file,
)


def _seed_cookies(profile_dir: Path, jwt: str = "jwt_initial", csrf: str = "csrf_initial") -> Path:
    path = profile_dir / API_COOKIES_FILENAME
    save_cookies_file(
        path,
        [
            {
                "name": "jwt",
                "value": jwt,
                "domain": ".rutube.ru",
                "path": "/",
                "httpOnly": True,
                "secure": True,
            },
            {
                "name": "csrftoken",
                "value": csrf,
                "domain": "studio.rutube.ru",
                "path": "/",
                "httpOnly": False,
                "secure": True,
            },
            {
                "name": "session_id",
                "value": "sess123",
                "domain": ".rutube.ru",
                "path": "/",
                "httpOnly": False,
                "secure": False,
            },
        ],
    )
    return path


def _make_downloaded(
    tmp_path: Path,
    payload: bytes = b"0123456789" * 250,
    with_thumb: bool = True,
    title: str = "Серия 1",
    description: str = "Описание серии #дунхуа",
) -> DownloadedVideo:
    work_dir = tmp_path / "tmp" / "yt_api_1"
    work_dir.mkdir(parents=True, exist_ok=True)
    video_path = work_dir / "video.mp4"
    video_path.write_bytes(payload)
    thumb_path = None
    if with_thumb:
        thumb_path = work_dir / "thumbnail.jpg"
        thumb_path.write_bytes(b"\xff\xd8\xff\xe0fake-jpeg-bytes")
    meta = VideoMetadata(
        youtube_id="yt_api_1",
        youtube_url="https://youtu.be/yt_api_1",
        title=title,
        description=description,
        youtube_categories=["Film & Animation"],
        tags=["аниме"],
        duration_sec=120,
    )
    return DownloadedVideo(
        metadata=meta,
        video_path=video_path,
        thumbnail_path=thumb_path,
        work_dir=work_dir,
    )


def _decode_tus_metadata(raw_header: str) -> dict[str, str]:
    decoded: dict[str, str] = {}
    for pair in raw_header.split(","):
        pair = pair.strip()
        if not pair:
            continue
        key, b64_val = pair.split(" ", 1)
        decoded[key] = base64.b64decode(b64_val).decode("utf-8")
    return decoded


def test_api_check_auth_status_and_atomic_cookie_rotation(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cookies_file = _seed_cookies(cfg.profile_dir, jwt="jwt_old", csrf="csrf_old")
    seen_headers: list[dict[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        assert request.url.path == "/api/v2/accounts/visitor/"
        assert request.url.params.get("client") == "vulp"
        return httpx.Response(
            200,
            json={"id": 100001, "name": "demo_channel"},
            headers=[
                ("Set-Cookie", "jwt=jwt_rotated; Domain=.rutube.ru; Path=/; HttpOnly; Secure"),
                ("Set-Cookie", "csrftoken=csrf_rotated; Domain=studio.rutube.ru; Path=/"),
            ],
        )

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))
    res = api.check_auth_status()
    assert res["authorized"] is True
    assert res["user_id"] == 100001
    assert res["name"] == "demo_channel"
    assert seen_headers[0]["x-csrftoken"] == "csrf_old"
    assert seen_headers[0]["referer"] == "https://studio.rutube.ru/"

    saved = json.loads(cookies_file.read_text(encoding="utf-8"))
    by_name = {(c["name"], c["domain"]): c["value"] for c in saved}
    assert by_name[("jwt", ".rutube.ru")] == "jwt_rotated"
    assert by_name[("csrftoken", "studio.rutube.ru")] == "csrf_rotated"
    assert api._csrf_token == "csrf_rotated"
    api.close()


def test_api_auto_exports_cookies_once_when_profile_exists(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    # Имитируем непустой профиль Chrome без api_cookies.json
    (cfg.profile_dir / "Local State").write_text("{}", encoding="utf-8")

    export_calls = {"count": 0}

    class StubBrowser:
        def export_cookies(self) -> list[dict[str, Any]]:
            export_calls["count"] += 1
            cookies = [
                {"name": "jwt", "value": "exported_jwt", "domain": ".rutube.ru", "path": "/"},
                {"name": "csrftoken", "value": "exported_csrf", "domain": "studio.rutube.ru", "path": "/"},
            ]
            save_cookies_file(cfg.profile_dir / API_COOKIES_FILENAME, cookies)
            return cookies

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("x-csrftoken") == "exported_csrf"
        assert "jwt=exported_jwt" in (request.headers.get("cookie") or "")
        return httpx.Response(200, json={"id": 42, "name": "demo_channel"})

    api = RutubeApiUploader(
        cfg,
        browser_uploader=StubBrowser(),
        transport=httpx.MockTransport(handler),
    )
    res = api.check_auth_status()
    assert res["authorized"] is True
    assert export_calls["count"] == 1
    api.close()


def test_api_401_and_captcha_map_to_auth_required(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    def handler_401(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Unauthorized"})

    api_401 = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_401))
    status = api_401.check_auth_status()
    assert status["authorized"] is False
    assert "401" in (status["reason"] or "")

    with pytest.raises(AuthRequiredError):
        api_401.create_series_playlist("Тестовый сериал")
    api_401.close()

    def handler_captcha(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><body>SmartCaptcha Проверка безопасности</body></html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )

    api_cap = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_captcha))
    cap_status = api_cap.check_auth_status()
    assert cap_status["authorized"] is False
    assert "капч" in (cap_status["reason"] or "").lower()
    with pytest.raises(AuthRequiredError):
        api_cap.inspect_categories()
    api_cap.close()


def test_api_inspect_categories_and_create_series_playlist(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)
    captured_create: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(
                200,
                json={
                    "categories": [
                        {"id": 41, "name": "Аниме"},
                        {"id": 13, "name": "Разное"},
                        {"id": 22, "name": "Мультфильмы"},
                    ]
                },
            )
        if request.method == "POST" and request.url.path == "/api/playlist/custom/":
            captured_create.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(201, json={"id": 1000009, "title": captured_create["title"]})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))
    cats = api.inspect_categories()
    assert cats == ["Аниме", "Разное", "Мультфильмы"]
    assert json.loads(cfg.categories_path.read_text(encoding="utf-8")) == cats
    assert api._resolve_category_id("Аниме") == 41
    assert api._resolve_category_id("Неизвестная") == 13

    pl_url = api.create_series_playlist("Новый сериал про систему", "Описание сериала")
    assert pl_url == "https://rutube.ru/plst/1000009"
    assert captured_create == {
        "title": "Новый сериал про систему",
        "description": "Описание сериала",
        "thumbnail_type": "auto",
        "is_hidden": False,
    }
    api.close()


def test_api_upload_video_tus_single_stream_patch_cover_metadata_and_playlist(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    raw_video = bytes((i % 251) for i in range(2500))
    downloaded = _make_downloaded(tmp_path, payload=raw_video, with_thumb=True, title="Эпизод 1")

    tus_received = bytearray()
    tus_create_meta: dict[str, str] = {}
    patch_calls = {"count": 0}
    tus_patch_headers: dict[str, str] = {}
    thumb_received = {"bytes": b""}
    video_patch_body: dict[str, Any] = {}
    playlist_add_body: dict[str, Any] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 100001, "name": "demo_channel"})

        if request.method == "GET" and request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(
                200,
                json={"categories": [{"id": 41, "name": "Аниме"}, {"id": 13, "name": "Разное"}]},
            )

        if request.method == "POST" and request.url.path == "/api/uploader/upload_session/":
            assert request.url.params.get("client") == "vulp"
            assert request.url.params.get("batch_id")
            return httpx.Response(200, json={"sid": "sid_abc_123", "video": "vidhash000111222333"})

        if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/sid_abc_123":
            assert request.headers.get("tus-resumable") == "1.0.0"
            assert request.headers.get("content-type") == "application/offset+octet-stream"
            assert request.headers.get("upload-length") == str(len(raw_video))
            assert "cookie" not in request.headers
            assert "x-csrftoken" not in request.headers
            tus_create_meta.update(_decode_tus_metadata(request.headers["upload-metadata"]))
            return httpx.Response(
                201,
                headers={"Location": "/upload/sid_abc_123/res_999", "Tus-Resumable": "1.0.0"},
            )

        if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/sid_abc_123/res_999":
            assert request.headers.get("tus-resumable") == "1.0.0"
            assert request.headers.get("content-type") == "application/offset+octet-stream"
            assert request.headers.get("content-length") == str(len(raw_video))
            assert "transfer-encoding" not in request.headers
            assert "cookie" not in request.headers
            assert "x-csrftoken" not in request.headers
            patch_calls["count"] += 1
            tus_patch_headers.update(dict(request.headers))
            assert int(request.headers["upload-offset"]) == 0
            body_bytes = request.read()
            tus_received.extend(body_bytes)
            return httpx.Response(
                204,
                headers={"Upload-Offset": str(len(tus_received)), "Tus-Resumable": "1.0.0"},
            )

        if request.method == "POST" and request.url.path == "/api/video/vidhash000111222333/thumbnail/":
            assert request.url.params.get("client") == "vulp"
            assert "multipart/form-data" in (request.headers.get("content-type") or "")
            body_raw = request.content
            assert b'name="file"' in body_raw
            assert b"fake-jpeg-bytes" in body_raw
            thumb_received["bytes"] = body_raw
            return httpx.Response(200, json={"thumbnail_url": "https://pic.rtbcdn.ru/thumb.jpg"})

        if request.method == "PATCH" and request.url.path == "/api/v2/video/vidhash000111222333/":
            assert "client=vl" in str(request.url.query)
            video_patch_body.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "vidhash000111222333", **video_patch_body})

        if request.method == "POST" and request.url.path == "/api/playlist/custom/1000002/":
            playlist_add_body.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"status": "ok"})

        raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    progress_events: list[tuple[float, str]] = []
    api = RutubeApiUploader(
        cfg,
        transport=httpx.MockTransport(handler),
        stream_buffer_size=500,
        max_chunk_retries=3,
        retry_backoff_sec=0.0,
    )

    result = api.upload_video(
        downloaded,
        category="Аниме",
        draft=False,
        playlist_url="https://rutube.ru/plst/1000002",
        title_override="⚡ Серия 1 (финал)",
        description_override="Описание серии 1",
        on_progress=lambda pct, msg: progress_events.append((pct, msg)),
    )

    assert result == UploadResult(
        rutube_url="https://rutube.ru/video/vidhash000111222333/",
        status="published",
    )
    # Файл отправлен единым непрерывным потоковым PATCH без дробления на чанки
    assert patch_calls["count"] == 1
    assert bytes(tus_received) == raw_video
    assert tus_patch_headers["content-length"] == str(len(raw_video))
    assert tus_create_meta["sessionId"] == "sid_abc_123"
    assert tus_create_meta["videoId"] == "vidhash000111222333"
    assert tus_create_meta["userId"] == "100001"
    assert tus_create_meta["remoteFingerprint"]
    assert tus_create_meta["currentFingerprint"].startswith(tus_create_meta["remoteFingerprint"])
    assert thumb_received["bytes"]
    assert video_patch_body == {
        "title": "⚡ Серия 1 (финал)",
        "description": "Описание серии 1",
        "is_hidden": False,
        "category": 41,
        "is_adult": False,
        "properties": {"hide_comments": False},
    }
    assert playlist_add_body == {"video_ids": ["vidhash000111222333"]}
    assert progress_events[0][0] == 0.0
    assert progress_events[-1][0] == 100.0
    assert any(0 < pct < 100 for pct, _ in progress_events)
    api.close()


def test_api_upload_video_resolves_playlist_by_title_and_supports_draft(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)
    downloaded = _make_downloaded(tmp_path, payload=b"abcdef", with_thumb=False, title="Черновик")
    saved_patch: dict[str, Any] = {}
    attached_playlist_id = {"id": None}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 77, "name": "demo_channel"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
        if request.url.path == "/api/v2/playlist/user/77/":
            return httpx.Response(
                200,
                json={"results": [{"id": 888555, "title": "Мой сериал"}]},
            )
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "s1", "video": "v_draft_1"})
        if request.method == "POST" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/s1":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/s1/item"})
        if request.method == "PATCH" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/s1/item":
            return httpx.Response(204, headers={"Upload-Offset": "6"})
        if request.method == "PATCH" and request.url.path == "/api/v2/video/v_draft_1/":
            saved_patch.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"id": "v_draft_1"})
        if request.method == "POST" and request.url.path == "/api/playlist/custom/888555/":
            attached_playlist_id["id"] = 888555
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler), retry_backoff_sec=0.0)
    res = api.upload_video(downloaded, category="Разное", draft=True, playlist_title="Мой сериал")

    assert res == UploadResult(rutube_url="https://rutube.ru/video/v_draft_1/", status="draft")
    assert saved_patch["is_hidden"] is True
    assert attached_playlist_id["id"] == 888555
    api.close()


def test_api_tus_raises_after_exhausting_retries(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)
    downloaded = _make_downloaded(tmp_path, payload=b"x" * 2000, with_thumb=False)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 1, "name": "u"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "s_err", "video": "v_err"})
        if request.method == "POST" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/s_err":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/s_err/u1"})
        if request.method == "PATCH":
            return httpx.Response(503, text="Backend unavailable")
        if request.method == "HEAD":
            return httpx.Response(200, headers={"Upload-Offset": "0", "Upload-Length": "2000"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(
        cfg,
        transport=httpx.MockTransport(handler),
        chunk_size=1000,
        max_chunk_retries=2,
        retry_backoff_sec=0.0,
    )
    with pytest.raises(RutubeApiError, match="повторов"):
        api.upload_video(downloaded, category="Разное")
    api.close()


def test_api_enable_series_mode_before_and_after_moderation(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    state = {
        "videos_count": 1,
        "serial_content": False,
        "author_sort_order": "playlist_add_desc",
        "videos": [{"id": "v1", "season": None, "episode": None}],
    }
    order_calls: list[dict[str, Any]] = []
    series_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path == "/api/playlist/custom/1000002/":
            return httpx.Response(
                200,
                json={
                    "id": 1000002,
                    "videos_count": state["videos_count"],
                    "serial_content": state["serial_content"],
                    "author_sort_order": state["author_sort_order"],
                },
            )
        if request.method == "GET" and request.url.path == "/api/v2/playlist/custom/1000002/videos/":
            return httpx.Response(
                200,
                json={
                    "results": list(state["videos"]),
                    "has_next": False,
                    "author_sort_order": state["author_sort_order"],
                },
            )
        if request.method == "PATCH" and request.url.path == "/api/playlist/custom/1000002/order/":
            body = json.loads(request.content.decode("utf-8"))
            order_calls.append(body)
            state["author_sort_order"] = body["author_sort_order"]
            state["videos"] = list(reversed(state["videos"]))
            return httpx.Response(200, json={"ok": True})
        if request.method == "PATCH" and request.url.path == "/api/playlist/1000002/series/":
            body = json.loads(request.content.decode("utf-8"))
            series_calls.append(body)
            state["serial_content"] = bool(body["switch"])
            for entry in body["results"]:
                for vid in state["videos"]:
                    if vid["id"] == entry["video_id"]:
                        vid["season"] = entry["season"]
                        vid["episode"] = entry["episode"]
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))

    # 1. Пока на модерации (1 из 3) -> False, без PATCH
    assert api.enable_series_mode("https://rutube.ru/plst/1000002", expected_videos=3) is False
    assert order_calls == []
    assert series_calls == []

    # 2. Все 3 серии вышли из модерации (пока в обратном порядке playlist_add_desc)
    state["videos_count"] = 3
    state["videos"] = [
        {"id": "v3", "season": None, "episode": None},
        {"id": "v2", "season": None, "episode": None},
        {"id": "v1", "season": None, "episode": None},
    ]
    assert api.enable_series_mode("https://rutube.ru/plst/1000002", expected_videos=3) is True
    assert order_calls == [{"author_sort_order": "playlist_add_asc"}]
    assert series_calls == [
        {
            "switch": True,
            "results": [
                {"video_id": "v1", "season": 1, "episode": 1},
                {"video_id": "v2", "season": 1, "episode": 2},
                {"video_id": "v3", "season": 1, "episode": 3},
            ],
        }
    ]

    # 3. Повторный вызов на уже готовом сериале возвращает True без лишних PATCH
    assert api.enable_series_mode("https://rutube.ru/plst/1000002", expected_videos=3) is True
    assert len(order_calls) == 1
    assert len(series_calls) == 1
    api.close()


def test_browser_uploader_exports_cookies_in_check_auth_and_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = load_config(root_dir=tmp_path)
    uploader = RutubeUploader(cfg)

    fake_cookies = [
        {"name": "jwt", "value": "pw_jwt", "domain": ".rutube.ru", "path": "/", "httpOnly": True},
        {"name": "csrftoken", "value": "pw_csrf", "domain": "studio.rutube.ru", "path": "/"},
    ]

    class FakePage:
        url = "https://studio.rutube.ru/videos"

        def goto(self, *_a, **_kw) -> None:
            pass

        def content(self) -> str:
            return "Студия Rutube"

        def wait_for_event(self, _ev: str, timeout: int = 0) -> None:
            pass

    class FakeCtx:
        def __init__(self) -> None:
            self.pages = [FakePage()]

        def cookies(self, urls=None):
            return fake_cookies

    @contextmanager
    def fake_open_ctx(headless: bool = True):
        yield FakeCtx()

    monkeypatch.setattr(uploader, "_open_context", fake_open_ctx)

    exported = uploader.export_cookies()
    assert len(exported) == 2
    saved_path = cfg.profile_dir / API_COOKIES_FILENAME
    assert saved_path.is_file()
    assert json.loads(saved_path.read_text(encoding="utf-8"))[0]["value"] == "pw_jwt"

    saved_path.unlink()
    status = uploader.check_auth_status()
    assert status["authorized"] is True
    assert saved_path.is_file()

    saved_path.unlink()
    uploader.login()
    assert saved_path.is_file()


def test_hybrid_uploader_auto_mode_uses_api_and_falls_back_to_browser_on_api_error(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_engine = "auto"
    downloaded = _make_downloaded(tmp_path, payload=b"data", with_thumb=False)
    calls: list[str] = []

    class StubApi:
        def __init__(self) -> None:
            self.fail_upload = False
            self.fail_series = False
            self.closed = False

        def close(self) -> None:
            self.closed = True

        def check_auth_status(self) -> dict[str, Any]:
            calls.append("api.check_auth_status")
            return {"authorized": True, "url": "https://studio.rutube.ru/videos", "reason": None}

        def create_series_playlist(self, title: str, description: str = "") -> str:
            calls.append("api.create_series_playlist")
            return "https://rutube.ru/plst/101"

        def upload_video(self, downloaded: DownloadedVideo, **kwargs: Any) -> UploadResult:
            calls.append("api.upload_video")
            if self.fail_upload:
                raise RutubeApiError("Временный сбой TUS")
            return UploadResult(rutube_url="https://rutube.ru/video/api_ok/", status="published")

        def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
            calls.append("api.enable_series_mode")
            if self.fail_series:
                raise httpx.ConnectTimeout("Сетевой таймаут")
            return True

    class StubBrowser:
        def login(self) -> None:
            calls.append("browser.login")

        def check_auth_status(self) -> dict[str, Any]:
            calls.append("browser.check_auth_status")
            return {"authorized": True, "url": "https://studio.rutube.ru/videos", "reason": None}

        def create_series_playlist(self, title: str, description: str = "") -> str:
            calls.append("browser.create_series_playlist")
            return "https://rutube.ru/plst/202"

        def upload_video(
            self,
            downloaded: DownloadedVideo,
            category: str,
            draft: bool = False,
            playlist_title: str | None = None,
            title_override: str | None = None,
            description_override: str | None = None,
        ) -> UploadResult:
            calls.append("browser.upload_video")
            return UploadResult(rutube_url="https://rutube.ru/video/browser_fallback/", status="published")

        def enable_series_mode(self, playlist_url: str, expected_videos: int = 1) -> bool:
            calls.append("browser.enable_series_mode")
            return True

    api_stub = StubApi()
    browser_stub = StubBrowser()
    hybrid = HybridRutubeUploader(cfg, api_uploader=api_stub, browser_uploader=browser_stub)

    # Успешный путь через API не трогает браузер
    assert hybrid.check_auth_status()["authorized"] is True
    assert hybrid.create_series_playlist("Сериал") == "https://rutube.ru/plst/101"
    res_ok = hybrid.upload_video(downloaded, category="Аниме", playlist_url="https://rutube.ru/plst/101")
    assert res_ok.rutube_url == "https://rutube.ru/video/api_ok/"
    assert "browser.upload_video" not in calls

    # Ошибка API -> автоматический откат на браузер (даже если стаб без playlist_url/on_progress)
    api_stub.fail_upload = True
    api_stub.fail_series = True
    res_fb = hybrid.upload_video(
        downloaded,
        category="Аниме",
        playlist_title="Сериал",
        playlist_url="https://rutube.ru/plst/101",
        on_progress=lambda _p, _m: None,
    )
    assert res_fb.rutube_url == "https://rutube.ru/video/browser_fallback/"
    assert hybrid.enable_series_mode("https://rutube.ru/plst/101", expected_videos=2) is True
    assert "browser.upload_video" in calls
    assert "browser.enable_series_mode" in calls

    # login() всегда идёт через браузер и сбрасывает HTTP-клиент
    hybrid.login()
    assert "browser.login" in calls
    assert api_stub.closed is True


def test_hybrid_uploader_auto_does_not_fallback_on_auth_required_error(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_engine = "auto"
    downloaded = _make_downloaded(tmp_path, payload=b"data", with_thumb=False)
    browser_called = {"count": 0}

    class UnauthApi:
        def upload_video(self, *_a: Any, **_kw: Any) -> UploadResult:
            raise AuthRequiredError("HTTP 401: сессия истекла")

        def create_series_playlist(self, *_a: Any, **_kw: Any) -> str:
            raise AuthRequiredError("Обнаружена SmartCaptcha")

    class SpyBrowser:
        def upload_video(self, *_a: Any, **_kw: Any) -> UploadResult:
            browser_called["count"] += 1
            return UploadResult(rutube_url="https://rutube.ru/video/nope/", status="published")

        def create_series_playlist(self, *_a: Any, **_kw: Any) -> str:
            browser_called["count"] += 1
            return "https://rutube.ru/plst/999"

    hybrid = HybridRutubeUploader(cfg, api_uploader=UnauthApi(), browser_uploader=SpyBrowser())

    with pytest.raises(AuthRequiredError, match="401"):
        hybrid.upload_video(downloaded, category="Аниме")
    with pytest.raises(AuthRequiredError, match="SmartCaptcha"):
        hybrid.create_series_playlist("Сериал")
    assert browser_called["count"] == 0


def test_hybrid_uploader_strict_api_and_browser_modes(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    calls: list[str] = []

    class FailingApi:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            calls.append("api.create")
            raise RutubeApiError("Ошибка протокола API")

        def inspect_categories(self) -> list[str]:
            calls.append("api.cats")
            return ["Аниме"]

    class OkBrowser:
        def create_series_playlist(self, title: str, description: str = "") -> str:
            calls.append("browser.create")
            return "https://rutube.ru/plst/777"

        def inspect_categories(self) -> list[str]:
            calls.append("browser.cats")
            return ["Аниме", "Мультфильмы"]

        def login(self) -> None:
            calls.append("browser.login")

    # Режим strict "api": не откатывается на браузер при RutubeApiError, но login() идёт в браузер
    cfg.upload_engine = "api"
    hybrid_api = HybridRutubeUploader(cfg, api_uploader=FailingApi(), browser_uploader=OkBrowser())
    with pytest.raises(RutubeApiError):
        hybrid_api.create_series_playlist("Тест")
    assert hybrid_api.inspect_categories() == ["Аниме"]
    hybrid_api.login()
    assert calls == ["api.create", "api.cats", "browser.login"]

    # Режим strict "browser": вообще не вызывает API
    calls.clear()
    cfg.upload_engine = "browser"
    hybrid_browser = HybridRutubeUploader(cfg, api_uploader=FailingApi(), browser_uploader=OkBrowser())
    assert hybrid_browser.create_series_playlist("Тест") == "https://rutube.ru/plst/777"
    assert hybrid_browser.inspect_categories() == ["Аниме", "Мультфильмы"]
    assert calls == ["browser.create", "browser.cats"]


def test_api_cookie_rotation_no_duplicates_on_second_request_and_302_redirect(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cookies_file = _seed_cookies(cfg.profile_dir, jwt="jwt_1", csrf="csrf_1")
    seen_cookie_headers: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_cookie_headers.append(request.headers.get("cookie") or "")
        if request.url.path == "/api/v2/accounts/visitor/" and request.url.params.get("step") != "final":
            # Редирект 302 с Set-Cookie (Domain=studio.rutube.ru)
            return httpx.Response(
                302,
                headers=[
                    ("Location", "/api/v2/accounts/visitor/?client=vulp&step=final"),
                    ("Set-Cookie", "csrftoken=csrf_from_302; Domain=studio.rutube.ru; Path=/"),
                    ("Set-Cookie", "session_id=sess_from_302; Domain=.rutube.ru; Path=/"),
                ],
            )
        if request.url.path == "/api/v2/accounts/visitor/" and request.url.params.get("step") == "final":
            return httpx.Response(
                200,
                json={"id": 100001, "name": "demo_channel"},
                headers=[("Set-Cookie", "csrftoken=csrf_final; Domain=studio.rutube.ru; Path=/")],
            )
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 41, "name": "Аниме"}]})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))
    assert api.check_auth_status()["authorized"] is True
    # Второй запрос проверяет, что в заголовке Cookie нет дублей csrftoken и в CookieJar одна запись
    assert api._resolve_category_id("Аниме") == 41

    assert api._client is not None
    csrf_entries = [c for c in api._client.cookies.jar if c.name == "csrftoken"]
    assert len(csrf_entries) == 1
    assert csrf_entries[0].value == "csrf_final"

    second_cookie_hdr = seen_cookie_headers[-1]
    assert second_cookie_hdr.count("csrftoken=") == 1
    assert "csrftoken=csrf_final" in second_cookie_hdr
    assert "session_id=sess_from_302" in second_cookie_hdr

    saved = json.loads(cookies_file.read_text(encoding="utf-8"))
    saved_csrf = [c for c in saved if c["name"] == "csrftoken"]
    assert len(saved_csrf) == 1
    assert saved_csrf[0]["value"] == "csrf_final"
    saved_sess = [c for c in saved if c["name"] == "session_id"]
    assert saved_sess[0]["value"] == "sess_from_302"
    api.close()


def test_hybrid_post_publish_playlist_error_does_not_duplicate_and_pre_patch_error_cleans_up(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_engine = "auto"
    _seed_cookies(cfg.profile_dir)
    downloaded = _make_downloaded(tmp_path, payload=b"video_bytes", with_thumb=True)

    # Кейс A: PATCH прошёл (ролик опубликован), а привязка к плейлисту упала -> 0 дублей, без отката!
    playlist_attempts = {"count": 0}
    deleted_ids: list[str] = []
    browser_uploads: list[dict[str, Any]] = []

    def handler_post_publish_fail(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 10, "name": "demo_channel"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 41, "name": "Аниме"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "sid_pub", "video": "vid_already_live"})
        if request.method == "POST" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/sid_pub":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/sid_pub/u"})
        if request.method == "PATCH" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/sid_pub/u":
            return httpx.Response(204, headers={"Upload-Offset": str(len(b"video_bytes"))})
        if request.method == "POST" and request.url.path == "/api/video/vid_already_live/thumbnail/":
            return httpx.Response(200, json={"thumbnail_url": "https://pic/ok.jpg"})
        if request.method == "PATCH" and request.url.path == "/api/v2/video/vid_already_live/":
            return httpx.Response(200, json={"id": "vid_already_live"})
        if request.method == "POST" and request.url.path == "/api/playlist/custom/1000002/":
            playlist_attempts["count"] += 1
            return httpx.Response(502, text="Gateway error")
        if request.method == "DELETE" and request.url.path.startswith("/api/v2/video/"):
            deleted_ids.append(request.url.path)
            return httpx.Response(204)
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    class SpyBrowser:
        def upload_video(self, downloaded: DownloadedVideo, **kwargs: Any) -> UploadResult:
            browser_uploads.append(kwargs)
            return UploadResult(rutube_url="https://rutube.ru/video/from_browser/", status="published")

    api_a = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_post_publish_fail), retry_backoff_sec=0.0)
    hybrid_a = HybridRutubeUploader(cfg, api_uploader=api_a, browser_uploader=SpyBrowser())
    with pytest.raises(RutubePostPublishError, match="уже опубликовано"):
        hybrid_a.upload_video(
            downloaded,
            category="Аниме",
            playlist_url="https://rutube.ru/plst/1000002",
            playlist_title="Сериал 1",
        )
    assert playlist_attempts["count"] == 3
    assert browser_uploads == []
    assert deleted_ids == []
    api_a.close()

    # Кейс B: сбой ДО PATCH (на обложке) -> DELETE заготовки + откат в браузер с on_progress(0.0) и playlist_title
    progress_log: list[tuple[float, str]] = []

    def handler_pre_patch_fail(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 10, "name": "demo_channel"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 41, "name": "Аниме"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "sid_draft", "video": "vid_unfinished"})
        if request.method == "POST" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/sid_draft":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/sid_draft/u"})
        if request.method == "PATCH" and str(request.url) == f"{UPLOAD_BASE_URL}/upload/sid_draft/u":
            return httpx.Response(204, headers={"Upload-Offset": str(len(b"video_bytes"))})
        if request.method == "POST" and request.url.path == "/api/video/vid_unfinished/thumbnail/":
            return httpx.Response(500, text="Thumbnail service failed")
        if request.method == "DELETE" and request.url.path == "/api/v2/video/vid_unfinished/":
            assert request.url.params.get("client") == "vulp"
            deleted_ids.append("vid_unfinished")
            return httpx.Response(204)
        if request.method == "GET" and request.url.path == "/api/playlist/custom/1000002/":
            return httpx.Response(200, json={"id": 1000002, "title": "Восстановленный сериал"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api_b = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_pre_patch_fail), retry_backoff_sec=0.0)
    hybrid_b = HybridRutubeUploader(cfg, api_uploader=api_b, browser_uploader=SpyBrowser())
    fb_res = hybrid_b.upload_video(
        downloaded,
        category="Аниме",
        playlist_url="https://rutube.ru/plst/1000002",
        on_progress=lambda p, m: progress_log.append((p, m)),
    )
    assert fb_res.rutube_url == "https://rutube.ru/video/from_browser/"
    assert deleted_ids == ["vid_unfinished"]
    assert len(browser_uploads) == 1
    assert browser_uploads[0]["playlist_title"] == "Восстановленный сериал"
    assert any(p == 0.0 and "откат" in m.lower() for p, m in progress_log)
    api_b.close()


def test_api_401_refreshes_jwt_once_while_403_html_and_deep_captcha_are_handled(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cookies_file = cfg.profile_dir / API_COOKIES_FILENAME
    save_cookies_file(
        cookies_file,
        [
            {"name": "jwt", "value": "jwt_expired", "domain": ".rutube.ru", "path": "/"},
            {"name": "refreshToken", "value": "rt_valid", "domain": ".rutube.ru", "path": "/"},
            {"name": "csrftoken", "value": "csrf_1", "domain": "studio.rutube.ru", "path": "/"},
        ],
    )

    refresh_calls = {"count": 0}
    visitor_calls = {"count": 0}

    def handler_refresh(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and str(request.url) == TOKEN_REFRESH_URL:
            refresh_calls["count"] += 1
            assert "refreshToken=rt_valid" in (request.headers.get("cookie") or "")
            return httpx.Response(
                200,
                json={"ok": True},
                headers=[("Set-Cookie", "jwt=jwt_fresh; Domain=.rutube.ru; Path=/; HttpOnly")],
            )
        if request.url.path == "/api/v2/accounts/visitor/":
            visitor_calls["count"] += 1
            if "jwt=jwt_fresh" in (request.headers.get("cookie") or ""):
                return httpx.Response(200, json={"id": 100001, "name": "demo_channel"})
            return httpx.Response(401, json={"detail": "Token expired"})
        if request.url.path == "/api/playlist/custom/":
            return httpx.Response(403, json={"detail": "Forbidden"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_refresh))
    auth_res = api.check_auth_status()
    assert auth_res["authorized"] is True
    assert refresh_calls["count"] == 1
    assert visitor_calls["count"] == 2
    saved = json.loads(cookies_file.read_text(encoding="utf-8"))
    assert any(c["name"] == "jwt" and c["value"] == "jwt_fresh" for c in saved)

    # При 403 refresh НЕ вызывается, сразу AuthRequiredError
    with pytest.raises(AuthRequiredError, match="403"):
        api.create_series_playlist("Запрещено")
    assert refresh_calls["count"] == 1
    api.close()

    # Не-JSON HTML без маркеров капчи в check_auth_status() -> authorized=False (без HTTP 500)
    def handler_html(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<!doctype html><html><body><div>Техническая страница входа</div></body></html>",
            headers={"content-type": "text/html; charset=utf-8"},
        )

    api_html = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_html))
    html_res = api_html.check_auth_status()
    assert html_res["authorized"] is False
    assert "html" in (html_res["reason"] or "").lower()
    api_html.close()

    # Капча глубоко в теле ответа (дальше 4 КБ, но в пределах 64 КБ) -> AuthRequiredError
    deep_html = "<html><body>" + (" " * 10_000) + "<div>SmartCaptcha challenge</div></body></html>"

    def handler_deep_captcha(_req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text=deep_html,
            headers={"content-type": "text/html; charset=utf-8"},
        )

    api_deep = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_deep_captcha))
    with pytest.raises(AuthRequiredError, match="капч"):
        api_deep.inspect_categories()
    api_deep.close()


def test_api_playlist_videos_pagination_exact_title_search_and_incremental_series_mode(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    state = {
        "serial_content": True,
        "author_sort_order": "serial",
        "videos_page1": [
            {"id": "v1", "season": 1, "episode": 1},
            {"id": "v2", "season": 1, "episode": 2},
        ],
        "videos_page2": [
            {"id": "v3", "season": None, "episode": None},
        ],
        "persist_series": True,
    }
    saved_series_payloads: list[dict[str, Any]] = []
    order_calls: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 99, "name": "demo_channel"})
        if request.url.path == "/api/v2/playlist/user/99/":
            page = int(request.url.params.get("page") or 1)
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "results": [
                            {"id": 1010, "title": "Серия 10"},
                            {"id": 1011, "title": "Серия 11"},
                        ],
                        "has_next": True,
                    },
                )
            return httpx.Response(
                200,
                json={"results": [{"id": 1001, "title": "  Серия 1  "}], "has_next": False},
            )
        if request.method == "GET" and request.url.path == "/api/playlist/custom/500/":
            return httpx.Response(
                200,
                json={
                    "id": 500,
                    "videos_count": 3,
                    "serial_content": state["serial_content"],
                    "author_sort_order": state["author_sort_order"],
                },
            )
        if request.method == "GET" and request.url.path == "/api/v2/playlist/custom/500/videos/":
            page = int(request.url.params.get("page") or 1)
            if page == 1:
                return httpx.Response(200, json={"results": list(state["videos_page1"]), "has_next": True})
            return httpx.Response(200, json={"results": list(state["videos_page2"]), "has_next": False})
        if request.method == "PATCH" and request.url.path == "/api/playlist/custom/500/order/":
            order_calls.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"ok": True})
        if request.method == "PATCH" and request.url.path == "/api/playlist/500/series/":
            body = json.loads(request.content.decode("utf-8"))
            saved_series_payloads.append(body)
            if state["persist_series"]:
                for entry in body["results"]:
                    for item in state["videos_page1"] + state["videos_page2"]:
                        if item["id"] == entry["video_id"]:
                            item["season"] = entry["season"]
                            item["episode"] = entry["episode"]
            return httpx.Response(200, json={"ok": True})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))

    # Точный поиск не путает "Серия 1" с "Серия 10" и находит на 2-й странице
    assert api._find_playlist_id_by_title("Серия 1") == 1001
    assert api._find_playlist_id_by_title("Серия") is None

    # Пагинация _list_playlist_videos и догрузка 3-й серии в уже включённый сериал
    state["persist_series"] = False
    assert api.enable_series_mode("https://rutube.ru/plst/500", expected_videos=3) is False
    # Порядок не ломали (serial_content уже был True), существующие номера 1, 2 сохранены, новой серии выдан 3
    assert order_calls == []
    assert saved_series_payloads[-1] == {
        "switch": True,
        "results": [
            {"video_id": "v1", "season": 1, "episode": 1},
            {"video_id": "v2", "season": 1, "episode": 2},
            {"video_id": "v3", "season": 1, "episode": 3},
        ],
    }

    state["persist_series"] = True
    assert api.enable_series_mode("https://rutube.ru/plst/500", expected_videos=3) is True
    api.close()


def test_hybrid_no_fallback_on_local_upload_error_and_resets_user_after_login(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_engine = "auto"
    _seed_cookies(cfg.profile_dir, jwt="jwt_u1", csrf="csrf_u1")

    missing_downloaded = _make_downloaded(tmp_path, payload=b"x", with_thumb=False)
    missing_downloaded.video_path.unlink()

    browser_calls: list[str] = []

    class SpyBrowser:
        def login(self) -> None:
            browser_calls.append("login")
            _seed_cookies(cfg.profile_dir, jwt="jwt_u2", csrf="csrf_u2")

        def upload_video(self, *_a: Any, **_kw: Any) -> UploadResult:
            browser_calls.append("upload_video")
            return UploadResult(rutube_url="https://rutube.ru/video/nope/", status="published")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/accounts/visitor/":
            if "jwt=jwt_u2" in (request.headers.get("cookie") or ""):
                return httpx.Response(200, json={"id": 2002, "name": "user2"})
            return httpx.Response(200, json={"id": 1001, "name": "user1"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))
    hybrid = HybridRutubeUploader(cfg, api_uploader=api, browser_uploader=SpyBrowser())

    # 1. Локальная ошибка отсутствующего файла НЕ откатывается на браузер
    with pytest.raises(UploadError, match="не найден"):
        hybrid.upload_video(missing_downloaded, category="Аниме")
    assert browser_calls == []

    # 2. close() сбрасывает _user_id, _user_name, _tried_cookie_export; login() сбрасывает _api_uploader
    assert hybrid.check_auth_status()["user_id"] == 1001
    assert api._user_id == 1001
    hybrid.login()
    assert browser_calls == ["login"]
    assert api._user_id is None
    assert api._user_name is None
    assert api._tried_cookie_export is False
    assert hybrid._api_uploader is None

    # Новый клиент перечитывает свежие куки с диска
    api2 = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))
    assert api2.check_auth_status()["user_id"] == 2002
    api2.close()


def test_api_tus_partial_chunk_resume_post_head_retries_and_offset_upper_bound(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    raw_video = bytes((i % 251) for i in range(1500))
    downloaded = _make_downloaded(tmp_path, payload=raw_video, with_thumb=False)

    tus_received = bytearray()
    counts = {"post": 0, "head": 0, "patch": 0}
    patch_content_lengths: list[int] = []

    def handler_partial(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 1, "name": "u"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "s_part", "video": "v_part"})
        if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/s_part":
            assert "cookie" not in request.headers
            assert "x-csrftoken" not in request.headers
            counts["post"] += 1
            if counts["post"] == 1:
                return httpx.Response(503, text="Temporary error")
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/s_part/r1"})
        if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/s_part/r1":
            assert "cookie" not in request.headers
            assert "x-csrftoken" not in request.headers
            counts["patch"] += 1
            req_off = int(request.headers["upload-offset"])
            patch_content_lengths.append(int(request.headers["content-length"]))
            assert req_off == len(tus_received)
            payload_bytes = request.read()
            if counts["patch"] == 1:
                # Сервер успел принять первые 400 байт потока до обрыва соединения
                tus_received.extend(payload_bytes[:400])
                raise httpx.ReadTimeout("Обрыв потокового PATCH на 400-м байте")
            tus_received.extend(payload_bytes)
            return httpx.Response(204, headers={"Upload-Offset": str(len(tus_received))})
        if request.method == "HEAD" and url == f"{UPLOAD_BASE_URL}/upload/s_part/r1":
            assert "cookie" not in request.headers
            assert "x-csrftoken" not in request.headers
            counts["head"] += 1
            if counts["head"] == 1:
                return httpx.Response(503, text="HEAD retry")
            return httpx.Response(
                200,
                headers={"Upload-Offset": str(len(tus_received)), "Upload-Length": str(len(raw_video))},
            )
        if request.method == "PATCH" and request.url.path == "/api/v2/video/v_part/":
            return httpx.Response(200, json={"id": "v_part"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    api = RutubeApiUploader(
        cfg,
        transport=httpx.MockTransport(handler_partial),
        stream_buffer_size=300,
        max_chunk_retries=3,
        retry_backoff_sec=0.0,
    )
    res = api.upload_video(downloaded, category="Разное")
    assert res.rutube_url == "https://rutube.ru/video/v_part/"
    assert bytes(tus_received) == raw_video
    assert counts["post"] == 2
    assert counts["head"] == 2
    assert counts["patch"] == 2
    assert patch_content_lengths == [1500, 1100]
    api.close()

    # Проверка верхней границы: Upload-Offset > file_size -> RutubeApiError + DELETE заготовки
    cleaned = {"deleted": False}

    def handler_bad_offset(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 1, "name": "u"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "s_ovf", "video": "v_ovf"})
        if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/s_ovf":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/s_ovf/r1"})
        if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/s_ovf/r1":
            return httpx.Response(204, headers={"Upload-Offset": str(len(raw_video) + 50)})
        if request.method == "DELETE" and request.url.path == "/api/v2/video/v_ovf/":
            cleaned["deleted"] = True
            return httpx.Response(204)
        raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    api_ovf = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler_bad_offset), retry_backoff_sec=0.0)
    with pytest.raises(RutubeApiError, match="некорректное смещение"):
        api_ovf.upload_video(downloaded, category="Разное")
    assert cleaned["deleted"] is True
    api_ovf.close()


def test_api_tus_403_from_upload_host_triggers_cleanup_and_browser_fallback(tmp_path: Path) -> None:
    """HTTP 403 от u.rutube.ru - это ошибка TUS (RutubeApiError), а не разлогин на studio.rutube.ru."""
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_engine = "auto"
    _seed_cookies(cfg.profile_dir)
    downloaded = _make_downloaded(tmp_path, payload=b"video-data-for-403", with_thumb=False)

    deleted_ids: list[str] = []
    browser_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 100001, "name": "demo_channel"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 41, "name": "Аниме"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "sid_403", "video": "vid_tus_403"})
        if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/sid_403":
            assert "cookie" not in request.headers
            assert "x-csrftoken" not in request.headers
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/sid_403/item"})
        if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/sid_403/item":
            request.read()
            return httpx.Response(403, text="Forbidden: upload session already closed")
        if request.method == "DELETE" and request.url.path == "/api/v2/video/vid_tus_403/":
            deleted_ids.append("vid_tus_403")
            return httpx.Response(204)
        raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    # 1. Напрямую в RutubeApiUploader выбрасывается RutubeApiError (не AuthRequiredError!) с URL и телом
    api_direct = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler), retry_backoff_sec=0.0)
    with pytest.raises(RutubeApiError) as exc_info:
        api_direct.upload_video(downloaded, category="Аниме")
    assert not isinstance(exc_info.value, AuthRequiredError)
    assert "u.rutube.ru" in str(exc_info.value)
    assert "upload session already closed" in str(exc_info.value)
    assert deleted_ids == ["vid_tus_403"]
    api_direct.close()

    # 2. В гибридном режиме auto происходит очистка заготовки и автоматический откат на браузер
    deleted_ids.clear()

    class FallbackBrowser:
        def upload_video(self, *_a: Any, **_kw: Any) -> UploadResult:
            browser_calls.append("browser.upload_video")
            return UploadResult(rutube_url="https://rutube.ru/video/browser_saved/", status="published")

    api_hybrid = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler), retry_backoff_sec=0.0)
    hybrid = HybridRutubeUploader(cfg, api_uploader=api_hybrid, browser_uploader=FallbackBrowser())
    res = hybrid.upload_video(downloaded, category="Аниме")
    assert res.rutube_url == "https://rutube.ru/video/browser_saved/"
    assert deleted_ids == ["vid_tus_403"]
    assert browser_calls == ["browser.upload_video"]
    api_hybrid.close()


def test_api_tus_progress_throttling_limits_events_on_many_buffers(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)
    # 500 буферов по 100 байт (50 КБ): без троттлинга было бы 500+ событий, с троттлингом <= 102
    raw_video = b"a" * 50_000
    downloaded = _make_downloaded(tmp_path, payload=raw_video, with_thumb=False)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 1, "name": "u"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "s_thr", "video": "v_thr"})
        if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/s_thr":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/s_thr/u"})
        if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/s_thr/u":
            data = request.read()
            return httpx.Response(204, headers={"Upload-Offset": str(len(data))})
        if request.method == "PATCH" and request.url.path == "/api/v2/video/v_thr/":
            return httpx.Response(200, json={"id": "v_thr"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    events: list[float] = []
    api = RutubeApiUploader(
        cfg,
        transport=httpx.MockTransport(handler),
        stream_buffer_size=100,
        progress_interval_sec=60.0,
    )
    api.upload_video(downloaded, category="Разное", on_progress=lambda p, _m: events.append(p))
    assert events[0] == 0.0
    assert events[-1] == 100.0
    assert 50 <= len(events) <= 105
    api.close()


def test_api_tus_closes_file_stream_on_midstream_timeout_allowing_rmtree(tmp_path: Path) -> None:
    """Обрыв потокового PATCH посреди файла закрывает генератор в finally и не блокирует rmtree на Windows."""
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)
    downloaded = _make_downloaded(tmp_path, payload=b"z" * 2500, with_thumb=False)

    deleted = {"ok": False}
    # Удерживаем ссылку на request (как делает traceback или внешний клиент),
    # чтобы файл мог закрыться ТОЛЬКО за счёт явного stream.close() в finally, а не refcount/GC.
    held_requests: list[httpx.Request] = []

    class PartialReadTransport(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if request.url.path == "/api/v2/accounts/visitor/":
                return httpx.Response(200, json={"id": 1, "name": "u"})
            if request.url.path == "/pangolin/api/studio/form/options":
                return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
            if request.url.path == "/api/uploader/upload_session/":
                return httpx.Response(200, json={"sid": "s_mid", "video": "v_mid"})
            if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/s_mid":
                return httpx.Response(
                    201,
                    headers=[
                        ("Location", f"{UPLOAD_BASE_URL}/upload/s_mid/u"),
                        ("Set-Cookie", "tus_sticky=must_not_persist; Path=/"),
                    ],
                )
            if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/s_mid/u":
                held_requests.append(request)
                # Кука из Set-Cookie ответа POST должна быть сброшена до PATCH
                assert "cookie" not in request.headers
                # Читаем строго первый буфер (500 из 2500 байт): генератор остаётся открытым посреди файла
                first_chunk = next(iter(request.stream))
                assert len(first_chunk) == 500
                raise httpx.ReadTimeout("Обрыв соединения посреди потока")
            if request.method == "DELETE" and request.url.path == "/api/v2/video/v_mid/":
                deleted["ok"] = True
                return httpx.Response(204)
            raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    api = RutubeApiUploader(
        cfg,
        transport=PartialReadTransport(),
        stream_buffer_size=500,
        max_chunk_retries=0,
        retry_backoff_sec=0.0,
    )
    with pytest.raises(RutubeApiError, match="Обрыв соединения посреди потока"):
        api.upload_video(downloaded, category="Разное")

    assert len(held_requests) == 1
    assert deleted["ok"] is True
    assert api._tus_client is not None
    assert api._tus_client.follow_redirects is False
    assert len(api._tus_client.cookies) == 0

    # На Windows удаление без ignore_errors упадёт с WinError 32, если video.mp4 не закрыт через stream.close()
    shutil.rmtree(downloaded.work_dir)
    assert not downloaded.work_dir.exists()
    api.close()


def test_api_tus_progress_interval_sec_fires_for_sub_one_percent_steps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Интервал progress_interval_sec инициирует отправку прогресса даже при шагах меньше 1%."""
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)
    # 2000 байт с буфером 4 байта -> каждый шаг равен 0.2% (меньше порога 1%)
    downloaded = _make_downloaded(tmp_path, payload=b"b" * 2000, with_thumb=False)

    clock = {"now": 100.0}

    def fake_monotonic() -> float:
        val = clock["now"]
        clock["now"] += 0.8
        return val

    monkeypatch.setattr("yt2rutube.rutube_api.time.monotonic", fake_monotonic)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.url.path == "/api/v2/accounts/visitor/":
            return httpx.Response(200, json={"id": 1, "name": "u"})
        if request.url.path == "/pangolin/api/studio/form/options":
            return httpx.Response(200, json={"categories": [{"id": 13, "name": "Разное"}]})
        if request.url.path == "/api/uploader/upload_session/":
            return httpx.Response(200, json={"sid": "s_int", "video": "v_int"})
        if request.method == "POST" and url == f"{UPLOAD_BASE_URL}/upload/s_int":
            return httpx.Response(201, headers={"Location": f"{UPLOAD_BASE_URL}/upload/s_int/u"})
        if request.method == "PATCH" and url == f"{UPLOAD_BASE_URL}/upload/s_int/u":
            data = request.read()
            return httpx.Response(204, headers={"Upload-Offset": str(len(data))})
        if request.method == "PATCH" and request.url.path == "/api/v2/video/v_int/":
            return httpx.Response(200, json={"id": "v_int"})
        raise AssertionError(f"Неожиданный запрос: {request.method} {url}")

    events: list[float] = []
    api = RutubeApiUploader(
        cfg,
        transport=httpx.MockTransport(handler),
        stream_buffer_size=4,
        progress_interval_sec=1.5,
    )
    api.upload_video(downloaded, category="Разное", on_progress=lambda p, _m: events.append(p))

    assert events[0] == 0.0
    assert events[-1] == 100.0
    # Между 0% и 1% ровно 4 буфера (0.2%, 0.4%, 0.6%, 0.8%); с шагом часов 0.8 с и порогом 1.5 с
    # прогресс должен сработать на 0.4% и 0.8% (шаги < 1%, но не на каждом буфере)
    sub_one = [round(p, 2) for p in events if 0.0 < p < 1.0]
    assert sub_one == [0.4, 0.8]
    api.close()


def test_extract_rutube_video_id_supports_public_private_embed_and_rejects_invalid() -> None:
    vid = "aabbccdd11223344556677889900aabb"
    assert extract_rutube_video_id(f"https://rutube.ru/video/{vid}/") == vid
    assert extract_rutube_video_id(f"https://rutube.ru/video/{vid}") == vid
    assert extract_rutube_video_id(f"https://rutube.ru/video/private/{vid.upper()}/?p=secret") == vid
    assert extract_rutube_video_id(f"https://rutube.ru/play/embed/{vid}?skinColor=000") == vid
    assert extract_rutube_video_id(vid) == vid
    assert extract_rutube_video_id("https://rutube.ru/plst/1000002") is None
    assert extract_rutube_video_id("https://rutube.ru/video/not32hex/") is None
    assert extract_rutube_video_id("") is None
    assert extract_rutube_video_id(None) is None


def test_classify_rutube_video_status_handles_all_backend_quirks() -> None:
    vid = "aabbccdd11223344556677889900aabb"

    # 1. Обработка с is_deleted=True (особенность бэкенда RUTUBE!) -> processing, НЕ deleted
    st_proc_pct = classify_rutube_video_status(
        vid,
        action_reason={"id": 15, "name": "converting_video"},
        progress={"state": "encoding", "progress": 0.427},
        is_deleted=True,
        is_hidden=False,
    )
    assert st_proc_pct.status == "processing"
    assert st_proc_pct.progress_pct == 42.7
    assert st_proc_pct.reason_text is None

    st_proc_noprog = classify_rutube_video_status(
        vid,
        action_reason={"id": 15, "name": "converting_video"},
        progress=None,
        is_deleted=True,
    )
    assert st_proc_noprog.status == "processing"
    assert st_proc_noprog.progress_pct is None

    # 2. Модерация с is_deleted=True и штатной подсказкой в rejection_reason_text -> moderation, НЕ deleted и НЕ rejected
    st_mod = classify_rutube_video_status(
        vid,
        action_reason={"id": 32, "name": "moderation"},
        progress=None,
        is_deleted=True,
        is_hidden=False,
        rejection={"rejection_reason_text": "Обычно занимает от 2 минут до 1 часа", "link_details": None},
    )
    assert st_mod.status == "moderation"
    assert st_mod.progress_pct is None
    assert st_mod.reason_text is None

    # 3. Опубликованное видео (action_reason id=0, is_deleted=False, is_hidden=False)
    st_pub = classify_rutube_video_status(
        vid,
        action_reason={"id": 0, "name": ""},
        progress=None,
        is_deleted=False,
        is_hidden=False,
    )
    assert st_pub.status == "published"

    # 4. Черновик (is_hidden=True или draft_video id=107)
    st_draft_hidden = classify_rutube_video_status(
        vid,
        action_reason={"id": 0, "name": ""},
        is_deleted=False,
        is_hidden=True,
    )
    assert st_draft_hidden.status == "draft"
    st_draft_code = classify_rutube_video_status(
        vid,
        action_reason={"id": 107, "name": "draft_video"},
    )
    assert st_draft_code.status == "draft"

    # 5. Реально удалённые видео (id 3, 10, 11)
    for del_id, del_name in [
        (3, "user_deleted_video"),
        (10, "default_deleted_video"),
        (11, "default_does_not_exists_video"),
    ]:
        st_del = classify_rutube_video_status(
            vid,
            action_reason={"id": del_id, "name": del_name},
            is_deleted=True,
        )
        assert st_del.status == "deleted"

    # 6. Отклонённое модерацией видео с текстом причины
    st_rej = classify_rutube_video_status(
        vid,
        action_reason={"id": 55, "name": "UGC_copyright_abuse"},
        rejection={"rejection_reason_text": "Нарушение авторских прав правообладателя"},
        is_deleted=True,
    )
    assert st_rej.status == "rejected"
    assert st_rej.reason_text == "Нарушение авторских прав правообладателя"

    # 7. Ошибка обработки в объекте progress
    st_err = classify_rutube_video_status(
        vid,
        action_reason={"id": 15, "name": "converting_video"},
        progress={"state": "error", "error": "invalid file"},
    )
    assert st_err.status == "rejected"
    assert st_err.reason_text is not None
    assert "повреждённый" in st_err.reason_text.lower() or "неподдерживаемый" in st_err.reason_text.lower()


def test_api_get_video_status_and_sync_videos_statuses_paginated_index(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    vid_pub = "11111111111111111111111111111111"
    vid_proc = "22222222222222222222222222222222"
    vid_mod = "33333333333333333333333333333333"
    vid_del_code = "44444444444444444444444444444444"
    vid_del_404 = "55555555555555555555555555555555"
    vid_rej = "66666666666666666666666666666666"
    vid_old_page = "77777777777777777777777777777777"

    requested_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requested_paths.append(f"{request.method} {path}")

        if path == "/pangolin/api/studio/video/person/":
            page = int(request.url.params.get("page") or 1)
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "has_next": True,
                        "next": "/pangolin/api/studio/video/person/?limit=30&show_moderation=1&page=2",
                        "results": [
                            {
                                "id": vid_pub,
                                "video_url": f"https://rutube.ru/video/{vid_pub}/",
                                "is_deleted": False,
                                "is_hidden": False,
                                "action_reason": {"id": 0, "name": ""},
                            },
                            {
                                "id": vid_proc,
                                "video_url": f"https://rutube.ru/video/{vid_proc}/",
                                "is_deleted": True,
                                "is_hidden": False,
                                "action_reason": {"id": 15, "name": "converting_video"},
                                "displayed_status": {"code": "processing", "name": "в обработке"},
                            },
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "has_next": False,
                    "next": None,
                    "results": [
                        {
                            "id": vid_mod,
                            "video_url": f"https://rutube.ru/video/{vid_mod}/",
                            "is_deleted": True,
                            "is_hidden": False,
                            "action_reason": {"id": 32, "name": "moderation"},
                            "displayed_status": {"code": "moderation", "name": "на модерации"},
                        }
                    ],
                },
            )

        if path == f"/api/uploader/{vid_proc}/progress/":
            return httpx.Response(
                200,
                json={
                    "video_id": vid_proc,
                    "action_reason": {"id": 15, "name": "converting_video"},
                    "progress": {"state": "encoding", "progress": 0.654},
                },
            )
        if path == f"/api/uploader/{vid_mod}/progress/":
            return httpx.Response(
                200,
                json={
                    "video_id": vid_mod,
                    "action_reason": {"id": 32, "name": "moderation"},
                    "progress": None,
                },
            )
        if path == f"/api/uploader/{vid_del_code}/progress/":
            return httpx.Response(
                200,
                json={
                    "video_id": vid_del_code,
                    "action_reason": {"id": 3, "name": "user_deleted_video"},
                    "progress": None,
                },
            )
        if path == f"/api/uploader/{vid_del_404}/progress/":
            return httpx.Response(404, json={"detail": "Отсутствует видео"})
        if path == f"/api/uploader/{vid_rej}/progress/":
            return httpx.Response(
                200,
                json={
                    "video_id": vid_rej,
                    "action_reason": {"id": 55, "name": "UGC_copyright_abuse"},
                    "progress": None,
                },
            )
        if path == f"/api/video/{vid_rej}/action_reason/":
            return httpx.Response(
                200,
                json={
                    "video_id": vid_rej,
                    "action_reason": {"id": 55, "name": "UGC_copyright_abuse"},
                    "rejection": {"rejection_reason_text": "Жалоба правообладателя"},
                },
            )
        if path == f"/api/uploader/{vid_old_page}/progress/":
            return httpx.Response(
                200,
                json={
                    "video_id": vid_old_page,
                    "action_reason": {"id": 0, "name": ""},
                    "progress": None,
                },
            )
        if path == f"/api/v2/video/private/{vid_old_page}/":
            return httpx.Response(
                200,
                json={
                    "id": vid_old_page,
                    "video_url": f"https://rutube.ru/video/{vid_old_page}/",
                    "is_deleted": False,
                    "is_hidden": False,
                    "action_reason": {"id": 0, "name": ""},
                },
            )
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))
    result = api.sync_videos_statuses(
        [vid_pub, vid_proc, vid_mod, vid_del_code, vid_del_404, vid_rej, vid_old_page]
    )

    assert result[vid_pub].status == "published"
    assert result[vid_proc].status == "processing"
    assert result[vid_proc].progress_pct == 65.4
    assert result[vid_mod].status == "moderation"
    assert result[vid_del_code].status == "deleted"
    assert result[vid_del_404].status == "deleted"
    assert result[vid_rej].status == "rejected"
    assert result[vid_rej].reason_text == "Жалоба правообладателя"
    # Отсутствовавшее в индексе старое видео НЕ помечено удалённым, а подтверждено через get_video_status
    assert result[vid_old_page].status == "published"

    # Для опубликованного в индексе vid_pub не делалось ни одного доп. запроса!
    assert not any(vid_pub in p for p in requested_paths)
    api.close()


def test_hybrid_uploader_status_sync_browser_mode_without_cookies_and_auth_error(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    cfg.upload_engine = "browser"
    vid = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"

    browser_calls: list[str] = []

    class SpyBrowser:
        def export_cookies(self) -> list[dict[str, Any]]:
            browser_calls.append("export_cookies")
            return []

    # 1. В режиме browser без api_cookies.json Chrome НЕ запускается, возвращается безопасный результат
    hybrid_no_cookies = HybridRutubeUploader(cfg, browser_uploader=SpyBrowser())
    st_unknown = hybrid_no_cookies.get_video_status(vid)
    assert st_unknown.status == "unknown"
    assert hybrid_no_cookies.sync_videos_statuses([vid]) == {}
    assert browser_calls == []

    # 2. Если куки есть на диске, read-only API сверка работает и в режиме browser, а AuthRequiredError пробрасывается
    _seed_cookies(cfg.profile_dir)

    class AuthFailApi:
        def get_video_status(self, video_id: str) -> RutubeVideoStatus:
            raise AuthRequiredError("Токен истёк")

        def sync_videos_statuses(self, video_ids: list[str], max_pages: int = 20) -> dict[str, RutubeVideoStatus]:
            raise AuthRequiredError("Токен истёк")

    hybrid_auth_fail = HybridRutubeUploader(cfg, api_uploader=AuthFailApi(), browser_uploader=SpyBrowser())
    with pytest.raises(AuthRequiredError, match="Токен истёк"):
        hybrid_auth_fail.get_video_status(vid)
    with pytest.raises(AuthRequiredError, match="Токен истёк"):
        hybrid_auth_fail.sync_videos_statuses([vid])
    assert browser_calls == []


def test_classify_terminal_action_reason_wins_over_stale_progress() -> None:
    vid = "88888888888888888888888888888888"

    # Удалённое видео с оставшимся progress=done или progress=error -> строго deleted
    st_del_done = classify_rutube_video_status(
        vid,
        action_reason={"id": 3, "name": "user_deleted_video"},
        progress={"state": "done", "progress": 1.0},
    )
    assert st_del_done.status == "deleted"
    assert st_del_done.progress_pct is None

    st_del_err = classify_rutube_video_status(
        vid,
        action_reason={"id": 3, "name": "user_deleted_video"},
        progress={"state": "error", "error": "convert error"},
    )
    assert st_del_err.status == "deleted"

    # Черновик с оставшимся progress=done -> строго draft
    st_draft_done = classify_rutube_video_status(
        vid,
        action_reason={"id": 107, "name": "draft_video"},
        progress={"state": "done", "progress": 1.0},
    )
    assert st_draft_done.status == "draft"
    assert st_draft_done.progress_pct is None

    # Отклонённое видео с оставшимся progress=done -> строго rejected (не processing 100%)
    st_rej_done = classify_rutube_video_status(
        vid,
        action_reason={"id": 55, "name": "UGC_copyright_abuse"},
        progress={"state": "done", "progress": 1.0},
        rejection={"rejection_reason_text": "Жалоба правообладателя"},
    )
    assert st_rej_done.status == "rejected"
    assert st_rej_done.reason_text == "Жалоба правообладателя"

    # Ошибка загрузки с progress=error -> rejected с переведённой причиной из progress.error
    st_err_code = classify_rutube_video_status(
        vid,
        action_reason={"id": 6, "name": "error_upload_video"},
        progress={"state": "error", "error": "convert error"},
    )
    assert st_err_code.status == "rejected"
    assert st_err_code.reason_text is not None
    assert "конвертации" in st_err_code.reason_text.lower()


def test_api_get_video_status_private_v2_404_and_is_deleted_and_relative_next_and_invalid_urls(
    tmp_path: Path,
) -> None:
    cfg = load_config(root_dir=tmp_path)
    _seed_cookies(cfg.profile_dir)

    vid_pv404 = "99999999999999999999999999999991"
    vid_pv_del = "99999999999999999999999999999992"
    vid_p1 = "99999999999999999999999999999993"
    vid_p2 = "99999999999999999999999999999994"
    person_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/pangolin/api/studio/video/person/":
            person_urls.append(str(request.url))
            page = int(request.url.params.get("page") or 1)
            if page == 1:
                return httpx.Response(
                    200,
                    json={
                        "has_next": True,
                        "next": "?page=2",
                        "results": [
                            {
                                "id": vid_p1,
                                "video_url": f"https://rutube.ru/video/{vid_p1}/",
                                "is_deleted": False,
                                "is_hidden": False,
                                "action_reason": {"id": 0, "name": ""},
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "has_next": False,
                    "next": None,
                    "results": [
                        {
                            "id": vid_p2,
                            "video_url": f"https://rutube.ru/video/{vid_p2}/",
                            "is_deleted": False,
                            "is_hidden": False,
                            "action_reason": {"id": 0, "name": ""},
                        }
                    ],
                },
            )
        if path == f"/api/uploader/{vid_pv404}/progress/":
            return httpx.Response(200, json={"action_reason": {"id": 0, "name": ""}, "progress": None})
        if path == f"/api/v2/video/private/{vid_pv404}/":
            return httpx.Response(404, json={"detail": "Страница не найдена."})
        if path == f"/api/uploader/{vid_pv_del}/progress/":
            return httpx.Response(200, json={"action_reason": {"id": 0, "name": ""}, "progress": None})
        if path == f"/api/v2/video/private/{vid_pv_del}/":
            return httpx.Response(
                200,
                json={
                    "id": vid_pv_del,
                    "is_deleted": True,
                    "is_hidden": False,
                    "action_reason": {"id": 0, "name": ""},
                },
            )
        raise AssertionError(f"Неожиданный запрос: {request.method} {request.url}")

    api = RutubeApiUploader(cfg, transport=httpx.MockTransport(handler))

    # 1. Вторые запросы /api/v2/video/private/{vid}/: 404 и is_deleted=True при id=0 -> deleted
    assert api.get_video_status(vid_pv404).status == "deleted"
    assert api.get_video_status(vid_pv_del).status == "deleted"

    # 2. Относительный next="?page=2" корректно резолвится относительно пути /video/person/,
    # а невалидные URL (ссылка на плейлист, посторонний URL) отфильтровываются без запросов
    synced = api.sync_videos_statuses(
        [
            f"https://rutube.ru/video/{vid_p1}/",
            f"https://rutube.ru/video/{vid_p2}/",
            "https://rutube.ru/plst/1000002",
            "https://example.com/not-a-video",
        ]
    )
    assert set(synced.keys()) == {vid_p1, vid_p2}
    assert synced[vid_p1].status == "published"
    assert synced[vid_p2].status == "published"
    assert len(person_urls) == 2
    assert person_urls[1].endswith("/pangolin/api/studio/video/person/?page=2")
    api.close()


