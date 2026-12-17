"""Тесты журнала истории загрузок."""

import json
from pathlib import Path

from yt2rutube.history import HistoryEntry, HistoryStore


def test_empty_store_returns_not_published(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "history.json")

    assert store.is_published("abc123") is False
    assert store.get("abc123") is None


def test_record_and_read_preserves_existing_entries(tmp_path: Path) -> None:
    history_path = tmp_path / "history.json"
    store = HistoryStore(history_path)

    first = HistoryEntry(
        youtube_id="vid1",
        youtube_url="https://youtu.be/vid1",
        title="Первое видео",
        category="Технологии",
        status="published",
        rutube_url="https://rutube.ru/video/111/",
        uploaded_at="2026-12-16T10:00:00Z",
    )
    second = HistoryEntry(
        youtube_id="vid2",
        youtube_url="https://youtu.be/vid2",
        title="Второе видео",
        category="Обучение",
        status="draft",
        rutube_url="https://rutube.ru/video/222/",
        uploaded_at="2026-12-16T10:05:00Z",
    )

    store.record(first)
    store.record(second)

    reloaded = HistoryStore(history_path)
    assert reloaded.get("vid1") == first
    assert reloaded.get("vid2") == second

    raw = json.loads(history_path.read_text(encoding="utf-8"))
    assert set(raw.keys()) == {"vid1", "vid2"}


def test_is_published_only_true_for_published_status(tmp_path: Path) -> None:
    store = HistoryStore(tmp_path / "history.json")

    store.record(
        HistoryEntry(
            youtube_id="pub1",
            youtube_url="https://youtu.be/pub1",
            title="Опубликовано",
            category="Разное",
            status="published",
            rutube_url="https://rutube.ru/video/pub1/",
            uploaded_at="2026-12-16T10:00:00Z",
        )
    )
    store.record(
        HistoryEntry(
            youtube_id="draft1",
            youtube_url="https://youtu.be/draft1",
            title="Черновик",
            category="Разное",
            status="draft",
            rutube_url="https://rutube.ru/video/draft1/",
            uploaded_at="2026-12-16T10:01:00Z",
        )
    )
    store.record(
        HistoryEntry(
            youtube_id="fail1",
            youtube_url="https://youtu.be/fail1",
            title="Ошибка",
            category="Разное",
            status="failed",
            rutube_url=None,
            uploaded_at="2026-12-16T10:02:00Z",
            error="Таймаут загрузки",
        )
    )

    assert store.is_published("pub1") is True
    assert store.is_published("draft1") is False
    assert store.is_published("fail1") is False


def test_record_updates_existing_entry_atomically(tmp_path: Path) -> None:
    history_path = tmp_path / "history.json"
    store = HistoryStore(history_path)

    store.record(
        HistoryEntry(
            youtube_id="vid1",
            youtube_url="https://youtu.be/vid1",
            title="Ролик",
            category="Разное",
            status="failed",
            rutube_url=None,
            uploaded_at="2026-12-16T10:00:00Z",
            error="Сбой сети",
        )
    )
    assert store.is_published("vid1") is False

    store.record(
        HistoryEntry(
            youtube_id="vid1",
            youtube_url="https://youtu.be/vid1",
            title="Ролик",
            category="Технологии",
            status="published",
            rutube_url="https://rutube.ru/video/999/",
            uploaded_at="2026-12-16T10:10:00Z",
        )
    )

    assert store.is_published("vid1") is True
    entry = store.get("vid1")
    assert entry is not None
    assert entry.rutube_url == "https://rutube.ru/video/999/"
    assert entry.error is None
    # После атомарной записи временных файлов рядом оставаться не должно
    assert list(tmp_path.glob("*.tmp")) == []


def test_history_file_ends_with_trailing_newline(tmp_path: Path) -> None:
    history_path = tmp_path / "history.json"
    store = HistoryStore(history_path)
    store.record(
        HistoryEntry(
            youtube_id="nl1",
            youtube_url="https://youtu.be/nl1",
            title="Тест переноса",
            category="Разное",
            status="published",
            rutube_url="https://rutube.ru/video/nl1/",
            uploaded_at="2026-12-16T10:00:00Z",
        )
    )
    assert history_path.read_text(encoding="utf-8").endswith("\n")


def test_backward_compatibility_and_scheduled_batch_counting(tmp_path: Path) -> None:
    from datetime import timezone

    history_path = tmp_path / "history.json"
    # Имитируем старую запись без полей playlist_url, batch_id, trigger
    history_path.write_text(
        json.dumps(
            {
                "legacy1": {
                    "youtube_id": "legacy1",
                    "youtube_url": "https://youtu.be/legacy1",
                    "title": "Старый ролик",
                    "category": "Аниме",
                    "status": "published",
                    "rutube_url": "https://rutube.ru/video/legacy1/",
                    "uploaded_at": "2026-12-16T08:00:00Z",
                    "error": None,
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = HistoryStore(history_path)
    legacy = store.get("legacy1")
    assert legacy is not None
    assert legacy.trigger == "manual"
    assert legacy.batch_id is None
    assert legacy.playlist_url is None

    # Записываем сериал из 3 серий по расписанию с единым batch_id
    for idx in (1, 2, 3):
        store.record(
            HistoryEntry(
                youtube_id=f"ep{idx}",
                youtube_url=f"https://youtu.be/ep{idx}",
                title=f"Серия {idx}",
                category="Аниме",
                status="published",
                rutube_url=f"https://rutube.ru/video/ep{idx}/",
                uploaded_at=f"2026-12-16T18:0{idx}:00Z",
                playlist_url="https://rutube.ru/plst/100",
                batch_id="series-slot-1",
                trigger="scheduled",
            )
        )

    # Одиночное видео по расписанию без batch_id в тот же день
    store.record(
        HistoryEntry(
            youtube_id="single_sched",
            youtube_url="https://youtu.be/single_sched",
            title="Одиночное по расписанию",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/single_sched/",
            uploaded_at="2026-12-16T19:00:00Z",
            trigger="scheduled",
        )
    )

    # Неудачная попытка по расписанию и запись за другой день не должны учитываться
    store.record(
        HistoryEntry(
            youtube_id="failed_sched",
            youtube_url="https://youtu.be/failed_sched",
            title="Упало",
            category="Аниме",
            status="failed",
            rutube_url=None,
            uploaded_at="2026-12-16T20:00:00Z",
            trigger="scheduled",
            error="Сбой",
        )
    )
    store.record(
        HistoryEntry(
            youtube_id="prev_day",
            youtube_url="https://youtu.be/prev_day",
            title="Вчерашнее",
            category="Аниме",
            status="published",
            rutube_url="https://rutube.ru/video/prev_day/",
            uploaded_at="2026-12-15T18:00:00Z",
            trigger="scheduled",
        )
    )

    # Сериал из 3 серий = 1 слот + 1 одиночное = 2 слота за 2026-12-16
    assert store.count_scheduled_batches_on_date("2026-12-16", tz_info=timezone.utc) == 2
    assert store.count_scheduled_batches_on_date("2026-12-15", tz_info=timezone.utc) == 1

    entries = store.list_entries()
    assert entries[0].youtube_id == "failed_sched"
    assert len(entries) == 7


def test_history_statuses_duplicate_protection_slot_counting_and_update_status(tmp_path: Path) -> None:
    from datetime import timezone

    store = HistoryStore(tmp_path / "history.json")
    cases = [
        ("v_pub", "published", True, True),
        ("v_proc", "processing", True, True),
        ("v_mod", "moderation", True, True),
        ("v_del", "deleted", False, False),
        ("v_rej", "rejected", False, False),
        ("v_fail", "failed", False, False),
        ("v_draft", "draft", False, False),
    ]
    for idx, (yt_id, st, _exp_pub, _exp_slot) in enumerate(cases, start=1):
        store.record(
            HistoryEntry(
                youtube_id=yt_id,
                youtube_url=f"https://youtu.be/{yt_id}",
                title=f"Видео {st}",
                category="Аниме",
                status=st,
                rutube_url=f"https://rutube.ru/video/{idx:032x}/",
                uploaded_at=f"2026-12-17T10:0{idx}:00Z",
                error="Причина" if st in {"rejected", "failed"} else None,
                playlist_url="https://rutube.ru/plst/1000002",
                batch_id=f"batch_{yt_id}",
                trigger="scheduled",
            )
        )

    for yt_id, _st, exp_pub, _exp_slot in cases:
        assert store.is_published(yt_id) is exp_pub

    # Только published, processing и moderation занимают слоты расписания (ровно 3)
    assert store.count_scheduled_batches_on_date("2026-12-17", tz_info=timezone.utc) == 3

    # update_status атомарно меняет status и error, сохраняя uploaded_at, playlist_url, batch_id, trigger
    updated = store.update_status("v_mod", "published", error=None)
    assert updated is not None
    assert updated.status == "published"
    assert updated.error is None
    assert updated.uploaded_at == "2026-12-17T10:03:00Z"
    assert updated.playlist_url == "https://rutube.ru/plst/1000002"
    assert updated.batch_id == "batch_v_mod"
    assert updated.trigger == "scheduled"

    # Перевод в deleted освобождает защиту от дублей и слот расписания
    deleted_entry = store.update_status("v_pub", "deleted", error="Удалено на RUTUBE")
    assert deleted_entry is not None
    assert deleted_entry.status == "deleted"
    assert deleted_entry.error == "Удалено на RUTUBE"
    assert store.is_published("v_pub") is False
    assert store.count_scheduled_batches_on_date("2026-12-17", tz_info=timezone.utc) == 2

    # Для несуществующего youtube_id возвращает None
    assert store.update_status("missing_id", "deleted") is None

