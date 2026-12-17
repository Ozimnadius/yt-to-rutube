"""Атомарные хранилища очереди задач (queue.json) и подписок на плейлисты (playlists.json)."""

from __future__ import annotations

import json
import os
import tempfile
import uuid
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _new_short_id() -> str:
    return uuid.uuid4().hex[:10]


def _atomic_write_json(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


_UPLOADED_VIDEO_STATUSES = frozenset({"published", "processing", "moderation"})


@dataclass
class QueueVideo:
    """Один видеоролик YouTube внутри карточки очереди."""

    youtube_id: str
    youtube_url: str
    title: str
    description: str
    category: str
    thumbnail_url: str | None = None
    duration_sec: int | None = None
    status: str = "pending"  # "pending" | "running" | "processing" | "moderation" | "published" | "rejected" | "failed" | "paused_auth"
    rutube_url: str | None = None
    error: str | None = None
    processing_pct: float | None = None


@dataclass
class QueueItem:
    """Карточка очереди: одиночное видео (single) или многосерийный сериал (series)."""

    id: str
    kind: str  # "single" | "series"
    videos: list[QueueVideo]
    series_title: str | None = None
    rutube_playlist_url: str | None = None
    status: str = "pending"  # "pending" | "running" | "processing" | "moderation" | "awaiting_series" | "published" | "rejected" | "failed" | "paused_auth"
    created_at: str = ""
    updated_at: str = ""


@dataclass
class PlaylistSubscription:
    """Подписка на YouTube-плейлист для дозированного автопостинга."""

    id: str
    playlist_url: str
    title: str
    category_override: str | None = None
    enabled: bool = True
    added_at: str = ""
    updated_at: str = ""


_VIDEO_FIELDS = {f.name for f in fields(QueueVideo)}
_ITEM_FIELDS = {f.name for f in fields(QueueItem)}
_PLAYLIST_FIELDS = {f.name for f in fields(PlaylistSubscription)}


def _video_from_dict(raw: dict[str, Any]) -> QueueVideo:
    filtered = {k: v for k, v in raw.items() if k in _VIDEO_FIELDS}
    return QueueVideo(**filtered)


def _item_from_dict(raw: dict[str, Any]) -> QueueItem:
    filtered = {k: v for k, v in raw.items() if k in _ITEM_FIELDS and k != "videos"}
    raw_videos = raw.get("videos") or []
    videos = [_video_from_dict(v) for v in raw_videos if isinstance(v, dict)]
    return QueueItem(videos=videos, **filtered)


def _playlist_from_dict(raw: dict[str, Any]) -> PlaylistSubscription:
    filtered = {k: v for k, v in raw.items() if k in _PLAYLIST_FIELDS}
    return PlaylistSubscription(**filtered)


class QueueStore:
    """Хранилище очереди публикаций в queue.json."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load_payload(self) -> tuple[list[QueueItem], str | None]:
        if not self.path.is_file():
            return ([], None)
        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            return ([], None)
        data = json.loads(raw)
        order_updated_at: str | None = None
        if isinstance(data, dict):
            raw_list = data.get("items", [])
            raw_order_ts = data.get("order_updated_at")
            if isinstance(raw_order_ts, str) and raw_order_ts.strip():
                order_updated_at = raw_order_ts.strip()
        else:
            raw_list = data
        if not isinstance(raw_list, list):
            return ([], order_updated_at)
        return (
            [_item_from_dict(it) for it in raw_list if isinstance(it, dict)],
            order_updated_at,
        )

    def _load_items(self) -> list[QueueItem]:
        items, _order_ts = self._load_payload()
        return items

    def _save_items(
        self,
        items: list[QueueItem],
        *,
        order_updated_at: str | None = ...,  # type: ignore[assignment]
    ) -> None:
        if order_updated_at is ...:
            _prev_items, effective_order_ts = self._load_payload()
        else:
            effective_order_ts = order_updated_at
        payload: dict[str, Any] = {"items": [asdict(it) for it in items]}
        if effective_order_ts:
            payload["order_updated_at"] = effective_order_ts
        _atomic_write_json(self.path, payload)

    def list_items(self) -> list[QueueItem]:
        """Возвращает все карточки очереди в текущем порядке."""
        return self._load_items()

    def get_item(self, item_id: str) -> QueueItem | None:
        """Находит карточку очереди по идентификатору."""
        for item in self._load_items():
            if item.id == item_id:
                return item
        return None

    def get_next_pending(self) -> QueueItem | None:
        """Возвращает первую ожидающую карточку со статусом pending."""
        for item in self._load_items():
            if item.status == "pending":
                return item
        return None

    def add_single(self, video: QueueVideo) -> QueueItem:
        """Добавляет одиночное видео в конец очереди."""
        now = _utc_now_iso()
        item = QueueItem(
            id=_new_short_id(),
            kind="single",
            videos=[video],
            series_title=None,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        items = self._load_items()
        items.append(item)
        self._save_items(items)
        return item

    def add_series(self, series_title: str, videos: list[QueueVideo]) -> QueueItem:
        """Добавляет сериал из нескольких видео в конец очереди."""
        clean_title = series_title.strip()
        if not clean_title:
            raise ValueError("Название сериала не может быть пустым.")
        if not videos:
            raise ValueError("Сериал должен содержать хотя бы одну серию.")

        now = _utc_now_iso()
        item = QueueItem(
            id=_new_short_id(),
            kind="series",
            videos=list(videos),
            series_title=clean_title,
            status="pending",
            created_at=now,
            updated_at=now,
        )
        items = self._load_items()
        items.append(item)
        self._save_items(items)
        return item

    def reorder(self, ordered_ids: list[str]) -> list[QueueItem]:
        """Меняет порядок карточек очереди согласно переданному списку ID."""
        items = self._load_items()
        old_pos = {it.id: idx for idx, it in enumerate(items)}
        by_id = {it.id: it for it in items}
        reordered: list[QueueItem] = []
        seen: set[str] = set()
        for item_id in ordered_ids:
            if item_id in by_id and item_id not in seen:
                reordered.append(by_id[item_id])
                seen.add(item_id)
        for it in items:
            if it.id not in seen:
                reordered.append(it)
        now = _utc_now_iso()
        for new_idx, it in enumerate(reordered):
            if old_pos.get(it.id) != new_idx:
                it.updated_at = now
        self._save_items(reordered, order_updated_at=now)
        return reordered

    def update_item(
        self,
        item_id: str,
        series_title: str | None = None,
        video_updates: list[dict[str, Any]] | None = None,
        reorder_video_ids: list[str] | None = None,
    ) -> QueueItem:
        """Обновляет заголовок сериала, поля отдельных видео и порядок серий."""
        items = self._load_items()
        target: QueueItem | None = None
        for item in items:
            if item.id == item_id:
                target = item
                break
        if target is None:
            raise KeyError(f"Элемент очереди '{item_id}' не найден.")

        if series_title is not None and target.kind == "series":
            clean = series_title.strip()
            if not clean:
                raise ValueError("Название сериала не может быть пустым.")
            target.series_title = clean

        if video_updates:
            by_vid = {v.youtube_id: v for v in target.videos}
            for patch in video_updates:
                vid = str(patch.get("youtube_id") or "")
                video = by_vid.get(vid)
                if video is None:
                    continue
                for field_name in ("title", "description", "category"):
                    if field_name in patch and patch[field_name] is not None:
                        setattr(video, field_name, str(patch[field_name]))

        if reorder_video_ids:
            by_vid = {v.youtube_id: v for v in target.videos}
            new_videos: list[QueueVideo] = []
            seen: set[str] = set()
            for vid in reorder_video_ids:
                if vid in by_vid and vid not in seen:
                    new_videos.append(by_vid[vid])
                    seen.add(vid)
            for v in target.videos:
                if v.youtube_id not in seen:
                    new_videos.append(v)
            target.videos = new_videos

        target.updated_at = _utc_now_iso()
        self._save_items(items)
        return target

    def set_item_status(self, item_id: str, status: str) -> QueueItem:
        """Обновляет статус карточки очереди."""
        items = self._load_items()
        for item in items:
            if item.id == item_id:
                item.status = status
                item.updated_at = _utc_now_iso()
                self._save_items(items)
                return item
        raise KeyError(f"Элемент очереди '{item_id}' не найден.")

    def set_item_playlist_url(self, item_id: str, playlist_url: str) -> QueueItem:
        """Сохраняет ссылку на созданный плейлист-сериал RUTUBE для безопасного догруза."""
        items = self._load_items()
        for item in items:
            if item.id == item_id:
                item.rutube_playlist_url = playlist_url
                item.updated_at = _utc_now_iso()
                self._save_items(items)
                return item
        raise KeyError(f"Элемент очереди '{item_id}' не найден.")

    def mark_video_status(
        self,
        item_id: str,
        youtube_id: str,
        status: str,
        rutube_url: str | None = None,
        error: str | None = None,
        processing_pct: float | None = None,
    ) -> QueueItem:
        """Фиксирует статус конкретной серии/ролика внутри карточки очереди."""
        items = self._load_items()
        for item in items:
            if item.id == item_id:
                for video in item.videos:
                    if video.youtube_id == youtube_id:
                        video.status = status
                        if rutube_url is not None:
                            video.rutube_url = rutube_url
                        video.error = error
                        video.processing_pct = processing_pct
                        break
                item.updated_at = _utc_now_iso()
                self._save_items(items)
                return item
        raise KeyError(f"Элемент очереди '{item_id}' не найден.")

    def resume_item(self, item_id: str) -> QueueItem:
        """Возвращает упавшую или приостановленную карточку в pending, сохраняя уже загруженные серии."""
        items = self._load_items()
        for item in items:
            if item.id == item_id:
                item.status = "pending"
                for video in item.videos:
                    if video.status not in _UPLOADED_VIDEO_STATUSES:
                        video.status = "pending"
                        video.error = None
                        video.processing_pct = None
                item.updated_at = _utc_now_iso()
                self._save_items(items)
                return item
        raise KeyError(f"Элемент очереди '{item_id}' не найден.")

    def remove(self, item_id: str) -> bool:
        """Удаляет карточку из очереди. Возвращает True, если карточка существовала."""
        items = self._load_items()
        filtered = [it for it in items if it.id != item_id]
        if len(filtered) == len(items):
            return False
        self._save_items(filtered)
        return True


class PlaylistStore:
    """Хранилище подписок на YouTube-плейлисты в playlists.json."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load_all(self) -> list[PlaylistSubscription]:
        if not self.path.is_file():
            return []
        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            return []
        data = json.loads(raw)
        raw_list = data.get("playlists", []) if isinstance(data, dict) else data
        if not isinstance(raw_list, list):
            return []
        return [_playlist_from_dict(pl) for pl in raw_list if isinstance(pl, dict)]

    def _save_all(self, playlists: list[PlaylistSubscription]) -> None:
        payload = {"playlists": [asdict(pl) for pl in playlists]}
        _atomic_write_json(self.path, payload)

    def list_playlists(self) -> list[PlaylistSubscription]:
        """Возвращает все сохранённые подписки на плейлисты."""
        return self._load_all()

    def list_enabled(self) -> list[PlaylistSubscription]:
        """Возвращает только активные подписки."""
        return [pl for pl in self._load_all() if pl.enabled]

    def get_playlist(self, playlist_id: str) -> PlaylistSubscription | None:
        for pl in self._load_all():
            if pl.id == playlist_id:
                return pl
        return None

    def add_playlist(
        self,
        playlist_url: str,
        title: str,
        category_override: str | None = None,
    ) -> PlaylistSubscription:
        """Добавляет новую подписку на YouTube-плейлист без дублей по URL."""
        clean_url = playlist_url.strip()
        if not clean_url:
            raise ValueError("Ссылка на плейлист не может быть пустой.")

        existing = self._load_all()
        if any(pl.playlist_url == clean_url for pl in existing):
            raise ValueError(f"Плейлист '{clean_url}' уже добавлен.")

        now = _utc_now_iso()
        sub = PlaylistSubscription(
            id=_new_short_id(),
            playlist_url=clean_url,
            title=title.strip() or "Плейлист YouTube",
            category_override=category_override.strip() if category_override else None,
            enabled=True,
            added_at=now,
            updated_at=now,
        )
        existing.append(sub)
        self._save_all(existing)
        return sub

    def update_playlist(
        self,
        playlist_id: str,
        enabled: bool | None = None,
        title: str | None = None,
        category_override: str | None = ...,  # type: ignore[assignment]
    ) -> PlaylistSubscription:
        """Обновляет параметры подписки на плейлист."""
        playlists = self._load_all()
        for pl in playlists:
            if pl.id == playlist_id:
                if enabled is not None:
                    pl.enabled = bool(enabled)
                if title is not None and title.strip():
                    pl.title = title.strip()
                if category_override is not ...:
                    pl.category_override = (
                        str(category_override).strip() if category_override else None
                    )
                pl.updated_at = _utc_now_iso()
                self._save_all(playlists)
                return pl
        raise KeyError(f"Плейлист '{playlist_id}' не найден.")

    def remove_playlist(self, playlist_id: str) -> bool:
        """Удаляет подписку по идентификатору."""
        playlists = self._load_all()
        filtered = [pl for pl in playlists if pl.id != playlist_id]
        if len(filtered) == len(playlists):
            return False
        self._save_all(filtered)
        return True
