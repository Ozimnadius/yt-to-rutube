"""Локальный журнал истории загруженных видео с атомарным сохранением."""

from __future__ import annotations

import json
import os
import tempfile
from dataclasses import asdict, dataclass, fields
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any


# Статусы, при которых ролик считается уже выгруженным на канал (защита от дублей и учёт слота)
ACTIVE_PUBLISHED_STATUSES = frozenset({"published", "processing", "moderation"})


@dataclass
class HistoryEntry:
    """Запись о попытке или факте переноса одного видео YouTube."""

    youtube_id: str
    youtube_url: str
    title: str
    category: str
    status: str  # "published" | "processing" | "moderation" | "rejected" | "deleted" | "failed" | "draft"
    rutube_url: str | None
    uploaded_at: str
    error: str | None = None
    playlist_url: str | None = None
    batch_id: str | None = None
    trigger: str = "manual"  # "manual" | "scheduled"


_ENTRY_FIELD_NAMES = {f.name for f in fields(HistoryEntry)}


def _entry_from_dict(raw: dict[str, Any]) -> HistoryEntry:
    filtered = {k: v for k, v in raw.items() if k in _ENTRY_FIELD_NAMES}
    return HistoryEntry(**filtered)


def _parse_iso_datetime(value: str) -> datetime | None:
    cleaned = (value or "").strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = f"{cleaned[:-1]}+00:00"
    try:
        return datetime.fromisoformat(cleaned)
    except ValueError:
        return None


class HistoryStore:
    """Хранилище истории в JSON-файле, индексированное по youtube_id."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def _load_all(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        raw = self.path.read_text(encoding="utf-8").strip()
        if not raw:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict):
            return {}
        return data

    def _save_all(self, data: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            dir=str(self.path.parent),
            prefix=f".{self.path.name}.",
            suffix=".tmp",
        )
        try:
            ordered = {k: data[k] for k in sorted(data.keys())}
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(ordered, handle, ensure_ascii=False, indent=2)
                handle.write("\n")
            os.replace(tmp_name, self.path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

    def get(self, youtube_id: str) -> HistoryEntry | None:
        """Возвращает запись по youtube_id или None."""
        raw = self._load_all().get(youtube_id)
        if raw is None or not isinstance(raw, dict):
            return None
        return _entry_from_dict(raw)

    def list_entries(self) -> list[HistoryEntry]:
        """Возвращает все записи истории, отсортированные от новых к старым."""
        entries = [
            _entry_from_dict(item)
            for item in self._load_all().values()
            if isinstance(item, dict)
        ]
        entries.sort(key=lambda e: e.uploaded_at or "", reverse=True)
        return entries

    def is_published(self, youtube_id: str) -> bool:
        """Возвращает True, если ролик уже опубликован или проходит обработку/модерацию на RUTUBE."""
        entry = self.get(youtube_id)
        return entry is not None and entry.status in ACTIVE_PUBLISHED_STATUSES

    def record(self, entry: HistoryEntry) -> None:
        """Сохраняет или обновляет запись истории атомарно."""
        data = self._load_all()
        data[entry.youtube_id] = asdict(entry)
        self._save_all(data)

    def update_status(
        self,
        youtube_id: str,
        status: str,
        error: str | None = None,
    ) -> HistoryEntry | None:
        """Атомарно обновляет статус и ошибку существующей записи без потери остальных метаданных."""
        data = self._load_all()
        raw = data.get(youtube_id)
        if not isinstance(raw, dict):
            return None
        updated = dict(raw)
        updated["status"] = status
        updated["error"] = error
        data[youtube_id] = updated
        self._save_all(data)
        return _entry_from_dict(updated)

    def count_scheduled_batches_on_date(
        self,
        local_date_iso: str,
        tz_info: tzinfo | None = None,
    ) -> int:
        """Считает число занятых по расписанию слотов (сериал = 1 слот) за указанную дату."""
        batch_keys: set[str] = set()
        for entry in self.list_entries():
            if entry.status not in ACTIVE_PUBLISHED_STATUSES or entry.trigger != "scheduled":
                continue
            dt = _parse_iso_datetime(entry.uploaded_at)
            if dt is None:
                continue
            local_dt = dt.astimezone(tz_info) if dt.tzinfo else dt
            if local_dt.date().isoformat() != local_date_iso:
                continue
            key = entry.batch_id if entry.batch_id else f"single:{entry.youtube_id}"
            batch_keys.add(key)
        return len(batch_keys)
