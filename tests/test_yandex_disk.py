"""Тесты встроенной облачной синхронизации через Яндекс Диск (PKCE, DPAPI, слияние, sync_all)."""

from __future__ import annotations

import base64
import copy
import hashlib
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from yt2rutube.config import load_config
from yt2rutube.yandex_disk import (
    DEFAULT_YANDEX_CLIENT_ID,
    MAX_DOWNLOAD_BYTES,
    YANDEX_AUTH_URL,
    YANDEX_DISK_API_BASE,
    YANDEX_TOKEN_URL,
    TombstoneStore,
    YandexAuthTokens,
    YandexDiskAuthError,
    YandexDiskError,
    YandexDiskSyncClient,
    YandexTokenStore,
    create_pkce_session,
    exchange_code_for_token,
    get_disk_info,
    merge_history_payloads,
    merge_playlists_payloads,
    merge_queue_payloads,
    merge_tombstones,
    refresh_access_token,
    validate_yandex_client_id,
    validate_yandex_url,
)


def _md5_hex(data: bytes) -> str:
    return hashlib.md5(data).hexdigest().lower()


class _FakeYandexDiskServer:
    """In-memory эмулятор REST API Яндекс Диска (папка app:/) для httpx.MockTransport."""

    def __init__(self, *, initial_404_when_empty: bool = False) -> None:
        self.files: dict[str, bytes] = {}
        self.valid_tokens: set[str] = {"tok_valid_1"}
        self.refreshed_token: str = "tok_refreshed_2"
        self.expected_refresh_token: str = "ref_valid_1"
        self.initial_404_when_empty = initial_404_when_empty
        self.login: str = "demo-user"
        self.display_name: str = "Тестовый Пользователь"
        self.requests: list[httpx.Request] = []
        self.auth_leaks: list[str] = []
        self.redirect_download_to: str | None = None
        self.redirect_upload_to: str | None = None
        self.oversize_download: bool = False
        self.download_calls: int = 0
        self.upload_calls: int = 0
        self.on_download_hook: Any = None

    def make_client(self) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(self._handle),
            follow_redirects=False,
        )

    def _extract_app_name(self, raw_path: str) -> str:
        clean = (raw_path or "").strip()
        if clean.startswith("app:/"):
            return clean[len("app:/") :].lstrip("/")
        return clean.lstrip("/")

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = str(request.url)
        host = (request.url.host or "").lower()
        path = request.url.path
        auth_header = request.headers.get("Authorization")

        # Проверяем, что Authorization никогда не уходит за пределы cloud-api.yandex.net
        if auth_header and host != "cloud-api.yandex.net":
            self.auth_leaks.append(url)

        # 1. OAuth токен
        if url.startswith(YANDEX_TOKEN_URL):
            body = parse_qs(request.content.decode("utf-8"))
            if "client_secret" in body:
                return httpx.Response(400, json={"error": "secret_forbidden"})
            grant = (body.get("grant_type") or [""])[0]
            if grant == "refresh_token":
                ref = (body.get("refresh_token") or [""])[0]
                if ref != self.expected_refresh_token:
                    return httpx.Response(
                        400,
                        json={"error": "invalid_grant", "error_description": "Refresh token expired"},
                    )
                self.valid_tokens.add(self.refreshed_token)
                return httpx.Response(
                    200,
                    json={
                        "access_token": self.refreshed_token,
                        "refresh_token": self.expected_refresh_token,
                        "expires_in": 3600,
                        "token_type": "bearer",
                    },
                )
            return httpx.Response(400, json={"error": "unsupported_grant_type"})

        # 2. Signed download / upload хосты
        if host == "downloader.disk.yandex.ru":
            if self.redirect_download_to:
                target = self.redirect_download_to
                self.redirect_download_to = None
                return httpx.Response(302, headers={"Location": target})
            name = path.lstrip("/")
            if self.oversize_download:
                return httpx.Response(
                    200,
                    headers={"Content-Length": str(MAX_DOWNLOAD_BYTES + 1024)},
                    content=b"x",
                )
            if name not in self.files:
                return httpx.Response(404, text="not found")
            if callable(self.on_download_hook):
                self.on_download_hook(name)
            self.download_calls += 1
            return httpx.Response(200, content=self.files[name])

        if host == "uploader1.disk.yandex.net":
            if self.redirect_upload_to:
                target = self.redirect_upload_to
                self.redirect_upload_to = None
                return httpx.Response(307, headers={"Location": target})
            name = path.lstrip("/")
            self.files[name] = bytes(request.content)
            self.upload_calls += 1
            return httpx.Response(201)

        if host == "uploader2.disk.yandex.net":
            name = path.lstrip("/")
            self.files[name] = bytes(request.content)
            self.upload_calls += 1
            return httpx.Response(201)

        # 3. REST API Яндекс Диска (cloud-api.yandex.net)
        if host != "cloud-api.yandex.net":
            return httpx.Response(404, text="unexpected host")

        expected_prefix = "OAuth "
        if not auth_header or not auth_header.startswith(expected_prefix):
            return httpx.Response(401, json={"error": "UnauthorizedError"})
        token = auth_header[len(expected_prefix) :]
        if token not in self.valid_tokens:
            return httpx.Response(401, json={"error": "UnauthorizedError"})

        if path in {"/v1/disk", "/v1/disk/"}:
            return httpx.Response(
                200,
                json={
                    "total_space": 10_000_000_000,
                    "used_space": 123_456,
                    "user": {
                        "login": self.login,
                        "display_name": self.display_name,
                    },
                },
            )

        if path == "/v1/disk/resources":
            if self.initial_404_when_empty and not self.files:
                return httpx.Response(404, json={"error": "DiskNotFoundError"})
            items = [
                {
                    "name": fname,
                    "md5": _md5_hex(raw),
                    "size": len(raw),
                    "modified": "2026-12-17T12:00:00+00:00",
                }
                for fname, raw in self.files.items()
            ]
            return httpx.Response(200, json={"_embedded": {"items": items}})

        if path == "/v1/disk/resources/download":
            fname = self._extract_app_name(request.url.params.get("path", ""))
            if fname not in self.files:
                return httpx.Response(404, json={"error": "DiskNotFoundError"})
            return httpx.Response(
                200,
                json={"href": f"https://downloader.disk.yandex.ru/{fname}", "method": "GET"},
            )

        if path == "/v1/disk/resources/upload":
            fname = self._extract_app_name(request.url.params.get("path", ""))
            return httpx.Response(
                200,
                json={"href": f"https://uploader1.disk.yandex.net/{fname}", "method": "PUT"},
            )

        return httpx.Response(404, json={"error": "NotFound"})


# ---------------------------------------------------------------------------
# 1. Валидация client_id и URL
# ---------------------------------------------------------------------------


def test_validate_yandex_client_id_valid_and_invalid() -> None:
    assert validate_yandex_client_id(DEFAULT_YANDEX_CLIENT_ID) == DEFAULT_YANDEX_CLIENT_ID
    assert validate_yandex_client_id("  a1b2c3d4e5f60718  ") == "a1b2c3d4e5f60718"

    for bad in ("", "   ", "short123", "z" * 32, "a1b2c3d4e5f60718\n", "a" * 65):
        with pytest.raises(ValueError):
            validate_yandex_client_id(bad)


def test_validate_yandex_url_allows_trusted_and_blocks_untrusted() -> None:
    for ok in (
        "https://cloud-api.yandex.net/v1/disk/resources",
        "https://downloader.disk.yandex.ru/file.json",
        "https://uploader42.disk.yandex.net/upload/abc",
        "https://oauth.yandex.ru/authorize",
        "https://disk.yandex.com/download/123",
    ):
        assert validate_yandex_url(ok) == ok

    for bad in (
        "",
        "http://cloud-api.yandex.net/v1/disk/",
        "https://evil.example.com/yandex.ru",
        "https://notyandex.ru/file",
        "https://yandex.ru.evil.com/file",
        "https://user:pass@cloud-api.yandex.net/v1/disk/",
        "https://cloud-api.yandex.net/v1/disk/ space",
        "https://cloud-api.yandex.net/v1/disk/\r\nX-Injected: 1",
    ):
        with pytest.raises(YandexDiskError):
            validate_yandex_url(bad)


# ---------------------------------------------------------------------------
# 2. OAuth 2.0 PKCE без client_secret и get_disk_info
# ---------------------------------------------------------------------------


def test_create_pkce_session_uses_s256_and_default_client_id() -> None:
    sess = create_pkce_session()
    assert sess.client_id == DEFAULT_YANDEX_CLIENT_ID
    assert len(sess.code_verifier) >= 43

    expected_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(sess.code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    assert sess.code_challenge == expected_challenge

    parsed = urlparse(sess.auth_url)
    assert f"{parsed.scheme}://{parsed.netloc}{parsed.path}" == YANDEX_AUTH_URL
    qs = parse_qs(parsed.query)
    assert qs["response_type"] == ["code"]
    assert qs["client_id"] == [DEFAULT_YANDEX_CLIENT_ID]
    assert qs["code_challenge"] == [expected_challenge]
    assert qs["code_challenge_method"] == ["S256"]
    assert qs["state"] == [sess.state]
    assert qs["force_confirm"] == ["yes"]

    dt_created = datetime.fromisoformat(sess.created_at.replace("Z", "+00:00"))
    dt_expires = datetime.fromisoformat(sess.expires_at.replace("Z", "+00:00"))
    delta_sec = (dt_expires - dt_created).total_seconds()
    assert 895 <= delta_sec <= 905


def test_exchange_code_for_token_pkce_without_client_secret() -> None:
    captured_bodies: list[dict[str, list[str]]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == YANDEX_TOKEN_URL
        body = parse_qs(request.content.decode("utf-8"))
        captured_bodies.append(body)
        assert "client_secret" not in body
        if body.get("code") == ["1234567"]:
            return httpx.Response(
                200,
                json={
                    "access_token": "tok_pkce_ok",
                    "refresh_token": "ref_pkce_ok",
                    "expires_in": 31536000,
                    "token_type": "bearer",
                },
            )
        return httpx.Response(
            400,
            json={"error": "invalid_grant", "error_description": "Code has expired"},
        )

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    sess = create_pkce_session()

    # Успешный обмен (с пробелами вокруг кода)
    tokens = exchange_code_for_token("  1234567 \n", sess.code_verifier, client=client)
    assert tokens.access_token == "tok_pkce_ok"
    assert tokens.refresh_token == "ref_pkce_ok"
    assert tokens.expires_at is not None
    assert tokens.login is None
    assert captured_bodies[0]["grant_type"] == ["authorization_code"]
    assert captured_bodies[0]["code"] == ["1234567"]
    assert captured_bodies[0]["client_id"] == [DEFAULT_YANDEX_CLIENT_ID]
    assert captured_bodies[0]["code_verifier"] == [sess.code_verifier]

    # Пустой код -> YandexDiskAuthError
    with pytest.raises(YandexDiskAuthError):
        exchange_code_for_token("   ", sess.code_verifier, client=client)

    # Неверный/просроченный код -> YandexDiskAuthError
    with pytest.raises(YandexDiskAuthError):
        exchange_code_for_token("0000000", sess.code_verifier, client=client)


def test_refresh_access_token_without_client_secret_and_errors() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        body = parse_qs(request.content.decode("utf-8"))
        assert "client_secret" not in body
        assert body["grant_type"] == ["refresh_token"]
        if body.get("refresh_token") == ["ref_good"]:
            return httpx.Response(
                200,
                json={"access_token": "tok_new", "expires_in": 3600},
            )
        return httpx.Response(401, json={"error": "invalid_grant"})

    client = httpx.Client(transport=httpx.MockTransport(_handler))
    refreshed = refresh_access_token("ref_good", client=client)
    assert refreshed.access_token == "tok_new"
    # Если новый refresh_token не пришёл - сохраняется исходный
    assert refreshed.refresh_token == "ref_good"

    with pytest.raises(YandexDiskAuthError):
        refresh_access_token("ref_bad", client=client)


def test_get_disk_info_success_and_auth_error() -> None:
    srv = _FakeYandexDiskServer()
    client = srv.make_client()

    info = get_disk_info("tok_valid_1", client=client)
    assert info["login"] == "demo-user"
    assert info["display_name"] == "Тестовый Пользователь"
    assert info["total_space"] == 10_000_000_000
    assert info["used_space"] == 123_456

    with pytest.raises(YandexDiskAuthError):
        get_disk_info("tok_invalid", client=client)


# ---------------------------------------------------------------------------
# 3. Хранение токенов (DPAPI round-trip на Windows + fallback)
# ---------------------------------------------------------------------------


def test_token_store_dpapi_roundtrip_and_clear(tmp_path: Path) -> None:
    store = YandexTokenStore(tmp_path)
    assert store.load() is None

    original = YandexAuthTokens(
        access_token="secret_access_token_demo_12345",
        refresh_token="secret_refresh_token_demo_67890",
        expires_at="2027-01-01T00:00:00Z",
        login="demo-user",
        display_name="Демо",
    )
    store.save(original)

    raw_text = (tmp_path / "yandex_disk_auth.json").read_text(encoding="utf-8")
    raw_json = json.loads(raw_text)
    assert original.access_token not in raw_text
    assert original.refresh_token not in raw_text

    if sys.platform == "win32":
        assert raw_json["access_token"].startswith("dpapi:")
        assert raw_json["refresh_token"].startswith("dpapi:")

    loaded = store.load()
    assert loaded is not None
    assert loaded.access_token == original.access_token
    assert loaded.refresh_token == original.refresh_token
    assert loaded.expires_at == original.expires_at
    assert loaded.login == "demo-user"
    assert loaded.display_name == "Демо"

    store.clear()
    assert not (tmp_path / "yandex_disk_auth.json").exists()
    assert store.load() is None


def test_token_store_fallback_when_dpapi_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube import yandex_disk as yd_mod

    monkeypatch.setattr(yd_mod, "_dpapi_protect", lambda _raw: (_ for _ in ()).throw(OSError("DPAPI off")))
    store = YandexTokenStore(tmp_path)
    original = YandexAuthTokens(
        access_token="fallback_access_token",
        refresh_token="fallback_refresh_token",
        expires_at="2027-01-01T00:00:00Z",
        login="demo-fallback",
    )
    store.save(original)

    raw_json = json.loads((tmp_path / "yandex_disk_auth.json").read_text(encoding="utf-8"))
    assert raw_json["access_token"].startswith("plain:")
    loaded = store.load()
    assert loaded is not None
    assert loaded.access_token == "fallback_access_token"
    assert loaded.refresh_token == "fallback_refresh_token"


# ---------------------------------------------------------------------------
# 4. Чистые функции слияния и tombstones
# ---------------------------------------------------------------------------


def test_merge_tombstones_and_store_pruning(tmp_path: Path) -> None:
    now = datetime(2026, 12, 17, 12, 0, 0, tzinfo=timezone.utc)
    recent_1 = (now - timedelta(days=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    recent_2 = (now - timedelta(days=1)).strftime("%Y-%m-%dT%H:%M:%SZ")
    expired = (now - timedelta(days=75)).strftime("%Y-%m-%dT%H:%M:%SZ")

    merged = merge_tombstones(
        {
            "queue_deleted": {"q1": recent_1, "q_old": expired},
            "playlists_deleted": {"p1": recent_2},
        },
        {
            "queue_deleted": {"q1": recent_2, "q2": recent_1},
            "playlists_deleted": {"p1": recent_1, "p_old": expired},
        },
        max_age_days=60,
        now=now,
    )
    assert merged["queue_deleted"] == {"q1": recent_2, "q2": recent_1}
    assert merged["playlists_deleted"] == {"p1": recent_2}

    store = TombstoneStore(tmp_path)
    store.record_deletion("queue", "q_del_1")
    store.record_deletion("playlists", "p_del_1")
    loaded = store.load()
    assert "q_del_1" in loaded["queue_deleted"]
    assert "p_del_1" in loaded["playlists_deleted"]


def test_merge_history_payloads_latest_timestamp_and_status_priority() -> None:
    local = {
        "yt_only_local": {
            "youtube_id": "yt_only_local",
            "status": "published",
            "uploaded_at": "2026-12-16T10:00:00Z",
        },
        "yt_same_time": {
            "youtube_id": "yt_same_time",
            "status": "processing",
            "uploaded_at": "2026-12-17T10:00:00Z",
        },
        "yt_older": {
            "youtube_id": "yt_older",
            "status": "failed",
            "uploaded_at": "2026-12-15T10:00:00Z",
        },
        "yt_deleted_vs_pub": {
            "youtube_id": "yt_deleted_vs_pub",
            "status": "published",
            "uploaded_at": "2026-12-17T08:00:00Z",
        },
    }
    remote = {
        "yt_only_remote": {
            "youtube_id": "yt_only_remote",
            "status": "moderation",
            "uploaded_at": "2026-12-17T11:00:00Z",
        },
        "yt_same_time": {
            "youtube_id": "yt_same_time",
            "status": "published",
            "uploaded_at": "2026-12-17T10:00:00Z",
        },
        "yt_older": {
            "youtube_id": "yt_older",
            "status": "moderation",
            "uploaded_at": "2026-12-17T09:00:00Z",
        },
        "yt_deleted_vs_pub": {
            "youtube_id": "yt_deleted_vs_pub",
            "status": "deleted",
            "uploaded_at": "2026-12-17T08:00:00Z",
        },
    }
    local_snapshot = copy.deepcopy(local)
    remote_snapshot = copy.deepcopy(remote)

    merged = merge_history_payloads(local, remote)
    assert set(merged.keys()) == {
        "yt_only_local",
        "yt_only_remote",
        "yt_same_time",
        "yt_older",
        "yt_deleted_vs_pub",
    }
    assert merged["yt_same_time"]["status"] == "published"
    assert merged["yt_older"]["status"] == "moderation"
    assert merged["yt_deleted_vs_pub"]["status"] == "deleted"
    # Входные словари не мутированы
    assert local == local_snapshot
    assert remote == remote_snapshot


def test_merge_queue_payloads_tombstones_order_and_tiebreak() -> None:
    local = {
        "items": [
            {
                "id": "q_keep",
                "kind": "single",
                "status": "pending",
                "created_at": "2026-12-17T08:00:00Z",
                "updated_at": "2026-12-17T09:00:00Z",
                "videos": [{"youtube_id": "v1", "status": "pending"}],
            },
            {
                "id": "q_deleted",
                "kind": "single",
                "status": "pending",
                "created_at": "2026-12-17T08:00:00Z",
                "updated_at": "2026-12-17T08:30:00Z",
                "videos": [{"youtube_id": "v2", "status": "pending"}],
            },
            {
                "id": "q_tie",
                "kind": "series",
                "status": "processing",
                "created_at": "2026-12-17T08:00:00Z",
                "updated_at": "2026-12-17T10:00:00Z",
                "rutube_playlist_url": None,
                "videos": [
                    {"youtube_id": "s1", "status": "published"},
                    {"youtube_id": "s2", "status": "pending"},
                ],
            },
        ]
    }
    remote = {
        "items": [
            {
                "id": "q_deleted",
                "kind": "single",
                "status": "pending",
                "created_at": "2026-12-17T08:00:00Z",
                "updated_at": "2026-12-17T08:30:00Z",
                "videos": [{"youtube_id": "v2", "status": "pending"}],
            },
            {
                "id": "q_tie",
                "kind": "series",
                "status": "moderation",
                "created_at": "2026-12-17T08:00:00Z",
                "updated_at": "2026-12-17T10:00:00Z",
                "rutube_playlist_url": "https://rutube.ru/plst/100/",
                "videos": [
                    {"youtube_id": "s1", "status": "published"},
                    {"youtube_id": "s2", "status": "moderation"},
                ],
            },
            {
                "id": "q_remote_new",
                "kind": "single",
                "status": "pending",
                "created_at": "2026-12-17T11:00:00Z",
                "updated_at": "2026-12-17T11:00:00Z",
                "videos": [{"youtube_id": "v3", "status": "pending"}],
            },
        ]
    }
    queue_deleted = {"q_deleted": "2026-12-17T09:00:00Z"}

    merged = merge_queue_payloads(local, remote, queue_deleted)
    ids = [it["id"] for it in merged["items"]]
    assert ids == ["q_keep", "q_tie", "q_remote_new"]
    tie_item = next(it for it in merged["items"] if it["id"] == "q_tie")
    assert tie_item["rutube_playlist_url"] == "https://rutube.ru/plst/100/"
    assert tie_item["status"] == "moderation"


def test_merge_playlists_payloads_tombstones_and_nonempty_fields() -> None:
    local = {
        "playlists": [
            {
                "id": "pl_1",
                "playlist_url": "https://www.youtube.com/playlist?list=PL1",
                "title": "Локальное имя",
                "category_override": "Аниме",
                "enabled": True,
                "added_at": "2026-12-16T10:00:00Z",
            },
            {
                "id": "pl_del",
                "playlist_url": "https://www.youtube.com/playlist?list=PLDEL",
                "title": "Удалённый",
                "category_override": None,
                "enabled": True,
                "added_at": "2026-12-16T10:00:00Z",
            },
        ]
    }
    remote = {
        "playlists": [
            {
                "id": "pl_1",
                "playlist_url": "https://www.youtube.com/playlist?list=PL1",
                "title": "",
                "category_override": None,
                "enabled": False,
                "added_at": "2026-12-16T10:00:00Z",
                "last_checked_at": "2026-12-17T12:00:00Z",
            },
            {
                "id": "pl_del",
                "playlist_url": "https://www.youtube.com/playlist?list=PLDEL",
                "title": "Удалённый",
                "category_override": None,
                "enabled": True,
                "added_at": "2026-12-16T10:00:00Z",
            },
            {
                "id": "pl_2",
                "playlist_url": "https://www.youtube.com/playlist?list=PL2",
                "title": "Новый с 2-го ПК",
                "category_override": "Игры",
                "enabled": True,
                "added_at": "2026-12-17T09:00:00Z",
            },
        ]
    }

    merged = merge_playlists_payloads(local, remote, {"pl_del": "2026-12-17T08:00:00Z"})
    ids = [p["id"] for p in merged["playlists"]]
    assert ids == ["pl_1", "pl_2"]
    pl1 = merged["playlists"][0]
    assert pl1["enabled"] is False
    # Непустые title и category_override сохраняются
    assert pl1["title"] == "Локальное имя"
    assert pl1["category_override"] == "Аниме"


# ---------------------------------------------------------------------------
# 5. Полный цикл YandexDiskSyncClient.sync_all()
# ---------------------------------------------------------------------------


def test_sync_all_disabled_when_no_token(tmp_path: Path) -> None:
    cfg = load_config(root_dir=tmp_path)
    sync_client = YandexDiskSyncClient()
    res = sync_client.sync_all(cfg)
    assert res.status == "disabled"
    assert res.pulled == []
    assert res.pushed == []


def test_sync_all_two_pcs_upload_pull_merge_tombstone_and_noop(tmp_path: Path) -> None:
    srv = _FakeYandexDiskServer(initial_404_when_empty=True)
    pc1_cfg = load_config(root_dir=tmp_path / "pc1")
    pc2_cfg = load_config(root_dir=tmp_path / "pc2")

    tokens = YandexAuthTokens(
        access_token="tok_valid_1",
        refresh_token="ref_valid_1",
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        login="demo-user",
    )
    YandexTokenStore(pc1_cfg.profile_dir).save(tokens)
    YandexTokenStore(pc2_cfg.profile_dir).save(tokens)

    # 1. ПК1 создаёт начальную базу и выгружает в пустой app:/ (где сначала 404)
    pc1_cfg.history_path.write_text(
        json.dumps(
            {
                "yt_1": {
                    "youtube_id": "yt_1",
                    "youtube_url": "https://youtu.be/yt_1",
                    "title": "Видео 1",
                    "category": "Аниме",
                    "status": "published",
                    "rutube_url": "https://rutube.ru/video/111/",
                    "uploaded_at": "2026-12-17T08:00:00Z",
                }
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    pc1_cfg.queue_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "q_old",
                        "kind": "single",
                        "status": "pending",
                        "created_at": "2026-12-17T08:00:00Z",
                        "updated_at": "2026-12-17T08:00:00Z",
                        "videos": [{"youtube_id": "yt_q1", "status": "pending"}],
                    }
                ]
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )

    sync_client = YandexDiskSyncClient()
    res1 = sync_client.sync_all(pc1_cfg, client=srv.make_client())
    assert res1.status == "synced"
    assert sorted(res1.pushed) == ["history.json", "queue.json"]
    assert res1.pulled == []
    assert srv.auth_leaks == []

    # 2. Повторная синхронизация ПК1 без изменений -> noop, 0 скачиваний/выгрузок!
    dl_before, ul_before = srv.download_calls, srv.upload_calls
    res1_noop = sync_client.sync_all(pc1_cfg, client=srv.make_client())
    assert res1_noop.status == "noop"
    assert srv.download_calls == dl_before
    assert srv.upload_calls == ul_before

    # 3. ПК2 (чистый) подтягивает базу с Яндекс Диска
    res2 = sync_client.sync_all(pc2_cfg, client=srv.make_client())
    assert res2.status == "synced"
    assert sorted(res2.pulled) == ["history.json", "queue.json"]
    assert "yt_1" in json.loads(pc2_cfg.history_path.read_text(encoding="utf-8"))
    assert [it["id"] for it in json.loads(pc2_cfg.queue_path.read_text(encoding="utf-8"))["items"]] == ["q_old"]

    # 4. Параллельные изменения:
    # - ПК1 добавляет в историю yt_2 и удаляет q_old (с записью tombstone!)
    h1 = json.loads(pc1_cfg.history_path.read_text(encoding="utf-8"))
    h1["yt_2"] = {
        "youtube_id": "yt_2",
        "youtube_url": "https://youtu.be/yt_2",
        "title": "Видео 2",
        "category": "Аниме",
        "status": "published",
        "rutube_url": "https://rutube.ru/video/222/",
        "uploaded_at": "2026-12-17T09:00:00Z",
    }
    pc1_cfg.history_path.write_text(json.dumps(h1, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pc1_cfg.queue_path.write_text(json.dumps({"items": []}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    TombstoneStore(pc1_cfg.profile_dir).record_deletion("queue", "q_old", deleted_at="2026-12-17T10:00:00Z")

    # - ПК2 в это время добавил в очередь q_from_pc2 (при этом q_old ещё лежит в его локальном queue.json)
    q2 = json.loads(pc2_cfg.queue_path.read_text(encoding="utf-8"))
    q2["items"].append(
        {
            "id": "q_from_pc2",
            "kind": "single",
            "status": "pending",
            "created_at": "2026-12-17T09:30:00Z",
            "updated_at": "2026-12-17T09:30:00Z",
            "videos": [{"youtube_id": "yt_q2", "status": "pending"}],
        }
    )
    pc2_cfg.queue_path.write_text(json.dumps(q2, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    # ПК1 синхронизируется первым
    r1_b = sync_client.sync_all(pc1_cfg, client=srv.make_client())
    assert r1_b.status == "synced"

    # ПК2 синхронизируется вторым -> получает yt_2, удаляет q_old по tombstone, сохраняет q_from_pc2 и пушит его
    r2_b = sync_client.sync_all(pc2_cfg, client=srv.make_client())
    assert r2_b.status == "synced"
    h2_after = json.loads(pc2_cfg.history_path.read_text(encoding="utf-8"))
    q2_after = json.loads(pc2_cfg.queue_path.read_text(encoding="utf-8"))
    assert set(h2_after.keys()) == {"yt_1", "yt_2"}
    assert [it["id"] for it in q2_after["items"]] == ["q_from_pc2"]

    # ПК1 подтягивает результат -> у обоих ПК абсолютно идентичная база без воскресшего q_old
    r1_c = sync_client.sync_all(pc1_cfg, client=srv.make_client())
    assert r1_c.status == "synced"
    q1_after = json.loads(pc1_cfg.queue_path.read_text(encoding="utf-8"))
    assert [it["id"] for it in q1_after["items"]] == ["q_from_pc2"]
    assert srv.auth_leaks == []


def test_sync_all_auto_refresh_expired_token_and_401_auth_required(tmp_path: Path) -> None:
    srv = _FakeYandexDiskServer()
    cfg = load_config(root_dir=tmp_path)
    store = YandexTokenStore(cfg.profile_dir)

    # 1. Истёкший токен с валидным refresh_token -> автоматически обновляется и синхронизируется
    store.save(
        YandexAuthTokens(
            access_token="tok_expired",
            refresh_token="ref_valid_1",
            expires_at=(datetime.now(timezone.utc) - timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            login="demo-user",
        )
    )
    sync_client = YandexDiskSyncClient()
    res = sync_client.sync_all(cfg, client=srv.make_client())
    assert res.status == "noop"
    updated = store.load()
    assert updated is not None
    assert updated.access_token == "tok_refreshed_2"

    # 2. Невалидный токен и невалидный refresh -> auth_required
    store.save(
        YandexAuthTokens(
            access_token="tok_dead",
            refresh_token="ref_dead",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            login="demo-user",
        )
    )
    res_auth = sync_client.sync_all(cfg, client=srv.make_client())
    assert res_auth.status == "auth_required"


def test_sync_all_blocks_evil_redirect_and_preserves_local_on_corrupted_remote_json(tmp_path: Path) -> None:
    srv = _FakeYandexDiskServer()
    cfg = load_config(root_dir=tmp_path)
    YandexTokenStore(cfg.profile_dir).save(
        YandexAuthTokens(
            access_token="tok_valid_1",
            refresh_token="ref_valid_1",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            login="demo-user",
        )
    )
    original_local = json.dumps({"yt_safe": {"youtube_id": "yt_safe", "status": "published"}}, indent=2) + "\n"
    cfg.history_path.write_text(original_local, encoding="utf-8")

    # 1. Битый JSON на Диске -> ошибка, но локальный файл 100% не тронут!
    srv.files["history.json"] = b"{broken json"
    sync_client = YandexDiskSyncClient()
    res_bad_json = sync_client.sync_all(cfg, client=srv.make_client())
    assert res_bad_json.status == "error"
    assert cfg.history_path.read_text(encoding="utf-8") == original_local

    # 2. Редирект на чужой домен при скачивании -> блокируется, Authorization не утёк, локальный файл цел
    srv.files["history.json"] = b'{"yt_other": {"youtube_id": "yt_other", "status": "published"}}'
    srv.redirect_download_to = "https://evil.example.com/steal"
    res_redir = sync_client.sync_all(cfg, client=srv.make_client())
    assert res_redir.status == "error"
    assert srv.auth_leaks == []
    assert cfg.history_path.read_text(encoding="utf-8") == original_local

    # 3. Превышение лимита 20 МБ по Content-Length -> блокируется, локальный файл цел
    srv.oversize_download = True
    res_big = sync_client.sync_all(cfg, client=srv.make_client())
    assert res_big.status == "error"
    assert cfg.history_path.read_text(encoding="utf-8") == original_local


def test_sync_all_upload_redirects_401_refresh_and_stream_size_limit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from yt2rutube import yandex_disk as yd_mod

    srv = _FakeYandexDiskServer()
    cfg = load_config(root_dir=tmp_path)
    store = YandexTokenStore(cfg.profile_dir)

    # 1. Токен формально не истёк, но сервер отдаёт 401 -> 1 попытка refresh + успешная выгрузка через доверенный редирект
    store.save(
        YandexAuthTokens(
            access_token="tok_revoked_but_future",
            refresh_token="ref_valid_1",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            login="demo-user",
        )
    )
    cfg.history_path.write_text(
        json.dumps({"yt_r1": {"youtube_id": "yt_r1", "status": "published"}}, indent=2) + "\n",
        encoding="utf-8",
    )
    srv.redirect_upload_to = "https://uploader2.disk.yandex.net/history.json"

    sync_client = YandexDiskSyncClient()
    res = sync_client.sync_all(cfg, client=srv.make_client())
    assert res.status == "synced"
    assert res.pushed == ["history.json"]
    assert srv.auth_leaks == []
    assert store.load().access_token == "tok_refreshed_2"  # type: ignore[union-attr]

    # 2. Редирект на чужой домен при выгрузке -> блокируется с ошибкой, без утечки Authorization
    cfg.queue_path.write_text(json.dumps({"items": []}, indent=2) + "\n", encoding="utf-8")
    srv.redirect_upload_to = "https://evil.example.com/upload"
    res_evil = sync_client.sync_all(cfg, client=srv.make_client())
    assert res_evil.status == "error"
    assert srv.auth_leaks == []

    # 3. Потоковый лимит размера без Content-Length
    monkeypatch.setattr(yd_mod, "MAX_DOWNLOAD_BYTES", 32)
    srv.files["playlists.json"] = b'{"playlists": [{"id": "p1", "title": "Very long payload over 32 bytes"}]}'
    res_stream = sync_client.sync_all(cfg, client=srv.make_client())
    assert res_stream.status == "error"
    assert not cfg.playlists_path.exists()


def test_validate_yandex_url_rejects_leading_dot_backslash_and_bad_labels() -> None:
    for bad in (
        "https://.yandex.ru/file",
        "https://evil.com\\a.yandex.net/file",
        "https://evil.com\\.yandex.ru/file",
        "https://bad_label.yandex.ru/file",
        "https://-bad.yandex.ru/file",
        "https://bad-.yandex.ru/file",
    ):
        with pytest.raises(YandexDiskError):
            validate_yandex_url(bad)


def test_sync_all_converges_to_noop_with_real_stores_crlf_and_different_key_orders(
    tmp_path: Path,
) -> None:
    """Регрессия: CRLF/LF и разный порядок ключей JSON на двух ПК не вызывают ping-pong."""
    from yt2rutube.history import HistoryEntry, HistoryStore
    from yt2rutube.queue_store import QueueStore, QueueVideo

    srv = _FakeYandexDiskServer()
    pc1_cfg = load_config(root_dir=tmp_path / "pc1")
    pc2_cfg = load_config(root_dir=tmp_path / "pc2")
    tokens = YandexAuthTokens(
        access_token="tok_valid_1",
        refresh_token="ref_valid_1",
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        login="demo-user",
    )
    YandexTokenStore(pc1_cfg.profile_dir).save(tokens)
    YandexTokenStore(pc2_cfg.profile_dir).save(tokens)

    # 1. ПК1 записывает данные через реальные HistoryStore / QueueStore (плюс имитируем старый CRLF и обратный порядок ключей)
    h1 = HistoryStore(pc1_cfg.history_path)
    h1.record(
        HistoryEntry(
            youtube_id="yt_b",
            youtube_url="https://youtu.be/yt_b",
            title="Видео B",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb/",
            uploaded_at="2026-12-17T08:00:00Z",
        )
    )
    h1.record(
        HistoryEntry(
            youtube_id="yt_a",
            youtube_url="https://youtu.be/yt_a",
            title="Видео A",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa/",
            uploaded_at="2026-12-17T08:05:00Z",
        )
    )
    q1 = QueueStore(pc1_cfg.queue_path)
    q1.add_single(
        QueueVideo(
            youtube_id="yt_q1",
            youtube_url="https://youtu.be/yt_q1",
            title="В очереди 1",
            description="Описание",
            category="Аниме",
        )
    )
    # Проверяем, что реальные сторы сами пишут только LF (без CRLF)
    assert b"\r\n" not in pc1_cfg.history_path.read_bytes()
    assert b"\r\n" not in pc1_cfg.queue_path.read_bytes()

    # Имитируем старый CRLF-файл с обратным порядком ключей на ПК1 и прямой порядок с CRLF на ПК2
    pc1_raw_hist = pc1_cfg.history_path.read_text(encoding="utf-8").replace("\n", "\r\n")
    pc1_cfg.history_path.write_bytes(pc1_raw_hist.encode("utf-8"))

    pc2_hist_dict = json.loads(pc1_cfg.history_path.read_text(encoding="utf-8"))
    pc2_sorted_crlf = (
        json.dumps({"yt_a": pc2_hist_dict["yt_a"], "yt_b": pc2_hist_dict["yt_b"]}, ensure_ascii=False, indent=2)
        + "\n"
    ).replace("\n", "\r\n")
    pc2_cfg.history_path.write_bytes(pc2_sorted_crlf.encode("utf-8"))

    # Разный порядок ключей в локальных tombstones
    (pc1_cfg.profile_dir / "yandex_tombstones.json").write_bytes(
        (
            json.dumps(
                {"queue_deleted": {"z_del": "2026-12-17T09:00:00Z", "a_del": "2026-12-17T09:00:00Z"}, "playlists_deleted": {}},
                indent=2,
            )
            + "\n"
        )
        .replace("\n", "\r\n")
        .encode("utf-8")
    )
    (pc2_cfg.profile_dir / "yandex_tombstones.json").write_bytes(
        (
            json.dumps(
                {"queue_deleted": {"a_del": "2026-12-17T09:00:00Z", "z_del": "2026-12-17T09:00:00Z"}, "playlists_deleted": {}},
                indent=2,
            )
            + "\n"
        ).encode("utf-8")
    )

    sync_client = YandexDiskSyncClient()
    sync_client.sync_all(pc1_cfg, client=srv.make_client())
    sync_client.sync_all(pc2_cfg, client=srv.make_client())
    sync_client.sync_all(pc1_cfg, client=srv.make_client())

    # Проверяем, что оба ПК нормализовались в LF и идентичные байты
    assert b"\r\n" not in pc1_cfg.history_path.read_bytes()
    assert b"\r\n" not in pc2_cfg.history_path.read_bytes()
    assert pc1_cfg.history_path.read_bytes() == pc2_cfg.history_path.read_bytes()
    assert list(json.loads(pc1_cfg.history_path.read_text(encoding="utf-8")).keys()) == ["yt_a", "yt_b"]

    # Следующие прогоны на обоих ПК обязаны дать noop и строго 0 скачиваний/выгрузок!
    dl_before, ul_before = srv.download_calls, srv.upload_calls
    r_pc2 = sync_client.sync_all(pc2_cfg, client=srv.make_client())
    r_pc1 = sync_client.sync_all(pc1_cfg, client=srv.make_client())
    assert r_pc2.status == "noop"
    assert r_pc1.status == "noop"
    assert srv.download_calls == dl_before
    assert srv.upload_calls == ul_before


def test_sync_all_propagates_playlist_update_enabled_false_between_two_pcs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регрессия: обновление подписки (enabled=False) через PlaylistStore.update_playlist доезжает на 2-й ПК."""
    from yt2rutube import queue_store as qs_mod
    from yt2rutube.queue_store import PlaylistStore

    srv = _FakeYandexDiskServer()
    pc1_cfg = load_config(root_dir=tmp_path / "pc1")
    pc2_cfg = load_config(root_dir=tmp_path / "pc2")
    tokens = YandexAuthTokens(
        access_token="tok_valid_1",
        refresh_token="ref_valid_1",
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        login="demo-user",
    )
    YandexTokenStore(pc1_cfg.profile_dir).save(tokens)
    YandexTokenStore(pc2_cfg.profile_dir).save(tokens)

    clock_val = {"iso": "2026-12-17T10:00:00Z"}
    monkeypatch.setattr(qs_mod, "_utc_now_iso", lambda: clock_val["iso"])

    p1 = PlaylistStore(pc1_cfg.playlists_path)
    sub = p1.add_playlist("https://www.youtube.com/playlist?list=PL_SYNC_1", title="Мой плейлист")
    assert sub.updated_at == "2026-12-17T10:00:00Z"

    sync_client = YandexDiskSyncClient()
    sync_client.sync_all(pc1_cfg, client=srv.make_client())
    sync_client.sync_all(pc2_cfg, client=srv.make_client())

    p2 = PlaylistStore(pc2_cfg.playlists_path)
    assert p2.get_playlist(sub.id).enabled is True  # type: ignore[union-attr]

    # ПК1 выключает подписку -> updated_at увеличивается -> ПК2 получает enabled=False
    clock_val["iso"] = "2026-12-17T10:05:00Z"
    updated = p1.update_playlist(sub.id, enabled=False)
    assert updated.updated_at == "2026-12-17T10:05:00Z"

    sync_client.sync_all(pc1_cfg, client=srv.make_client())
    r2 = sync_client.sync_all(pc2_cfg, client=srv.make_client())
    assert r2.status == "synced"
    assert "playlists.json" in r2.pulled
    assert p2.get_playlist(sub.id).enabled is False  # type: ignore[union-attr]

    # Повторные прогоны -> noop (0 запросов)
    dl_before, ul_before = srv.download_calls, srv.upload_calls
    assert sync_client.sync_all(pc1_cfg, client=srv.make_client()).status == "noop"
    assert sync_client.sync_all(pc2_cfg, client=srv.make_client()).status == "noop"
    assert srv.download_calls == dl_before
    assert srv.upload_calls == ul_before


def test_sync_all_converges_queue_order_on_reorder_and_conflict_without_ping_pong(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регрессия: reorder() доезжает на 2-й ПК, а конфликт [A,B] vs [B,A] сходится без ping-pong."""
    from yt2rutube import queue_store as qs_mod
    from yt2rutube.queue_store import QueueStore, QueueVideo

    srv = _FakeYandexDiskServer()
    pc1_cfg = load_config(root_dir=tmp_path / "pc1")
    pc2_cfg = load_config(root_dir=tmp_path / "pc2")
    tokens = YandexAuthTokens(
        access_token="tok_valid_1",
        refresh_token="ref_valid_1",
        expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        login="demo-user",
    )
    YandexTokenStore(pc1_cfg.profile_dir).save(tokens)
    YandexTokenStore(pc2_cfg.profile_dir).save(tokens)

    clock_val = {"iso": "2026-12-17T11:00:00Z"}
    monkeypatch.setattr(qs_mod, "_utc_now_iso", lambda: clock_val["iso"])

    q1 = QueueStore(pc1_cfg.queue_path)
    it_a = q1.add_single(QueueVideo("vA", "https://youtu.be/vA", "A", "", "Аниме"))
    it_b = q1.add_single(QueueVideo("vB", "https://youtu.be/vB", "B", "", "Аниме"))

    sync_client = YandexDiskSyncClient()
    sync_client.sync_all(pc1_cfg, client=srv.make_client())
    sync_client.sync_all(pc2_cfg, client=srv.make_client())

    # 1. ПК2 меняет порядок на [B, A] через reorder()
    clock_val["iso"] = "2026-12-17T11:05:00Z"
    q2 = QueueStore(pc2_cfg.queue_path)
    q2.reorder([it_b.id, it_a.id])

    sync_client.sync_all(pc2_cfg, client=srv.make_client())
    sync_client.sync_all(pc1_cfg, client=srv.make_client())
    assert [it.id for it in q1.list_items()] == [it_b.id, it_a.id]
    assert [it.id for it in q2.list_items()] == [it_b.id, it_a.id]

    dl_before, ul_before = srv.download_calls, srv.upload_calls
    assert sync_client.sync_all(pc1_cfg, client=srv.make_client()).status == "noop"
    assert sync_client.sync_all(pc2_cfg, client=srv.make_client()).status == "noop"
    assert srv.download_calls == dl_before
    assert srv.upload_calls == ul_before

    # 2. Прямой конфликт [A, B] на ПК1 vs [B, A] на ПК2 при равном order_updated_at -> сходится без ping-pong
    pc1_conflict = {
        "items": [
            {"id": "aaa", "kind": "single", "status": "pending", "created_at": "2026-12-17T12:00:00Z", "updated_at": "2026-12-17T12:00:00Z", "videos": []},
            {"id": "bbb", "kind": "single", "status": "pending", "created_at": "2026-12-17T12:00:00Z", "updated_at": "2026-12-17T12:00:00Z", "videos": []},
        ]
    }
    pc2_conflict = {
        "items": [
            {"id": "bbb", "kind": "single", "status": "pending", "created_at": "2026-12-17T12:00:00Z", "updated_at": "2026-12-17T12:00:00Z", "videos": []},
            {"id": "aaa", "kind": "single", "status": "pending", "created_at": "2026-12-17T12:00:00Z", "updated_at": "2026-12-17T12:00:00Z", "videos": []},
        ]
    }
    pc1_cfg.queue_path.write_text(json.dumps(pc1_conflict, indent=2) + "\n", encoding="utf-8")
    pc2_cfg.queue_path.write_text(json.dumps(pc2_conflict, indent=2) + "\n", encoding="utf-8")

    sync_client.sync_all(pc1_cfg, client=srv.make_client())
    sync_client.sync_all(pc2_cfg, client=srv.make_client())
    sync_client.sync_all(pc1_cfg, client=srv.make_client())

    order_1 = [it["id"] for it in json.loads(pc1_cfg.queue_path.read_text(encoding="utf-8"))["items"]]
    order_2 = [it["id"] for it in json.loads(pc2_cfg.queue_path.read_text(encoding="utf-8"))["items"]]
    assert order_1 == order_2

    dl_before, ul_before = srv.download_calls, srv.upload_calls
    assert sync_client.sync_all(pc2_cfg, client=srv.make_client()).status == "noop"
    assert sync_client.sync_all(pc1_cfg, client=srv.make_client()).status == "noop"
    assert srv.download_calls == dl_before
    assert srv.upload_calls == ul_before


def test_sync_all_preserves_concurrent_local_webapp_edit_during_download(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Регрессия: правка queue.json во время HTTP-скачивания и прямо в момент слияния не затирается."""
    srv = _FakeYandexDiskServer()
    cfg = load_config(root_dir=tmp_path)
    YandexTokenStore(cfg.profile_dir).save(
        YandexAuthTokens(
            access_token="tok_valid_1",
            refresh_token="ref_valid_1",
            expires_at=(datetime.now(timezone.utc) + timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            login="demo-user",
        )
    )
    cfg.queue_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "q_initial",
                        "kind": "single",
                        "status": "pending",
                        "created_at": "2026-12-17T08:00:00Z",
                        "updated_at": "2026-12-17T08:00:00Z",
                        "videos": [],
                    }
                ]
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    srv.files["queue.json"] = (
        json.dumps(
            {
                "items": [
                    {
                        "id": "q_from_cloud",
                        "kind": "single",
                        "status": "pending",
                        "created_at": "2026-12-17T09:00:00Z",
                        "updated_at": "2026-12-17T09:00:00Z",
                        "videos": [],
                    }
                ]
            },
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    # 1. Имитируем параллельное добавление карточки во время HTTP GET queue.json
    injected_dl = {"done": False}

    def _mutate_local_during_download(fname: str) -> None:
        if fname == "queue.json" and not injected_dl["done"]:
            injected_dl["done"] = True
            cur = json.loads(cfg.queue_path.read_text(encoding="utf-8"))
            cur["items"].append(
                {
                    "id": "q_concurrent_ui",
                    "kind": "single",
                    "status": "pending",
                    "created_at": "2026-12-17T10:00:00Z",
                    "updated_at": "2026-12-17T10:00:00Z",
                    "videos": [],
                }
            )
            cfg.queue_path.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")

    srv.on_download_hook = _mutate_local_during_download

    # 2. Дополнительно имитируем правку прямо МЕЖДУ чтением файла и атомарной записью (проверка retry-пересливания)
    sync_client = YandexDiskSyncClient()
    orig_merge = sync_client._merge_file_payload
    injected_mid_merge = {"done": False}

    def _merge_with_mid_edit(fname: str, local_p: Any, remote_p: Any, ts: Any) -> Any:
        result = orig_merge(fname, local_p, remote_p, ts)
        if fname == "queue.json" and remote_p is not None and not injected_mid_merge["done"]:
            injected_mid_merge["done"] = True
            cur = json.loads(cfg.queue_path.read_text(encoding="utf-8"))
            cur["items"].append(
                {
                    "id": "q_concurrent_mid_merge",
                    "kind": "single",
                    "status": "pending",
                    "created_at": "2026-12-17T10:05:00Z",
                    "updated_at": "2026-12-17T10:05:00Z",
                    "videos": [],
                }
            )
            cfg.queue_path.write_text(json.dumps(cur, indent=2) + "\n", encoding="utf-8")
        return result

    monkeypatch.setattr(sync_client, "_merge_file_payload", _merge_with_mid_edit)

    res = sync_client.sync_all(cfg, client=srv.make_client())
    assert res.status == "synced"

    expected = {"q_initial", "q_from_cloud", "q_concurrent_ui", "q_concurrent_mid_merge"}
    local_ids = {it["id"] for it in json.loads(cfg.queue_path.read_text(encoding="utf-8"))["items"]}
    remote_ids = {it["id"] for it in json.loads(srv.files["queue.json"].decode("utf-8"))["items"]}
    assert local_ids == expected
    assert remote_ids == expected


