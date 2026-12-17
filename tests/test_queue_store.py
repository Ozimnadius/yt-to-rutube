"""Тесты хранилищ очереди задач (queue.json) и подписок на плейлисты (playlists.json)."""

from __future__ import annotations

from pathlib import Path

import pytest

from yt2rutube.queue_store import (
    PlaylistStore,
    QueueStore,
    QueueVideo,
)


def _sample_video(idx: int, category: str = "Аниме") -> QueueVideo:
    return QueueVideo(
        youtube_id=f"yt_{idx}",
        youtube_url=f"https://youtu.be/yt_{idx}",
        title=f"Серия {idx}",
        description=f"Описание {idx}",
        category=category,
        thumbnail_url=f"https://i.ytimg.com/vi/yt_{idx}/hqdefault.jpg",
        duration_sec=1200 + idx,
    )


def test_queue_store_add_single_and_series_reorder_and_remove(tmp_path: Path) -> None:
    q_path = tmp_path / "queue.json"
    store = QueueStore(q_path)

    single = store.add_single(_sample_video(1, category="Фильмы"))
    series = store.add_series(
        series_title="Тестовый сериал",
        videos=[_sample_video(2), _sample_video(3)],
    )

    assert q_path.read_text(encoding="utf-8").endswith("\n")
    items = store.list_items()
    assert [it.id for it in items] == [single.id, series.id]
    assert items[0].kind == "single"
    assert items[1].kind == "series"
    assert items[1].series_title == "Тестовый сериал"
    assert len(items[1].videos) == 2

    # Перестановка элементов очереди
    store.reorder([series.id, single.id])
    next_item = store.get_next_pending()
    assert next_item is not None
    assert next_item.id == series.id

    # Обновление категории, названия сериала и порядка серий внутри сериала
    updated = store.update_item(
        series.id,
        series_title="Тестовый сериал (полная версия)",
        video_updates=[
            {"youtube_id": "yt_3", "category": "Мультфильмы", "title": "Финал"},
            {"youtube_id": "yt_2", "category": "Аниме", "title": "Начало"},
        ],
        reorder_video_ids=["yt_3", "yt_2"],
    )
    assert updated.series_title == "Тестовый сериал (полная версия)"
    assert [v.youtube_id for v in updated.videos] == ["yt_3", "yt_2"]
    assert updated.videos[0].category == "Мультфильмы"
    assert updated.videos[0].title == "Финал"

    # Удаление элемента
    assert store.remove(single.id) is True
    assert [it.id for it in store.list_items()] == [series.id]


def test_queue_store_preserves_partial_series_progress_on_resume(tmp_path: Path) -> None:
    store = QueueStore(tmp_path / "queue.json")
    series = store.add_series(
        series_title="Сериал из 3 частей",
        videos=[_sample_video(1), _sample_video(2), _sample_video(3)],
    )

    # Имитируем: плейлист создан, 1-я серия опубликована, на 2-й серии выпала капча
    store.set_item_playlist_url(series.id, "https://rutube.ru/plst/777")
    store.mark_video_status(
        series.id,
        youtube_id="yt_1",
        status="published",
        rutube_url="https://rutube.ru/video/r1/",
    )
    store.mark_video_status(
        series.id,
        youtube_id="yt_2",
        status="paused_auth",
        error="Обнаружена капча",
    )
    store.set_item_status(series.id, "paused_auth")

    # Пока карточка на паузе авторизации, get_next_pending её не берёт
    assert store.get_next_pending() is None

    # После прохождения входа пользователь возобновляет задачу
    resumed = store.resume_item(series.id)
    assert resumed.status == "pending"
    assert resumed.rutube_playlist_url == "https://rutube.ru/plst/777"
    assert resumed.videos[0].status == "published"
    assert resumed.videos[0].rutube_url == "https://rutube.ru/video/r1/"
    assert resumed.videos[1].status == "pending"
    assert resumed.videos[1].error is None
    assert resumed.videos[2].status == "pending"


def test_playlist_store_crud_and_deduplication(tmp_path: Path) -> None:
    p_path = tmp_path / "playlists.json"
    p_store = PlaylistStore(p_path)

    sub = p_store.add_playlist(
        playlist_url="https://www.youtube.com/playlist?list=PL_DEMO_PLAYLIST_01",
        title="Аниме плейлист",
        category_override="Аниме",
    )
    assert p_path.read_text(encoding="utf-8").endswith("\n")
    assert len(p_store.list_playlists()) == 1
    assert len(p_store.list_enabled()) == 1

    # Повторное добавление того же URL вызывает ValueError
    with pytest.raises(ValueError, match="уже добавлен"):
        p_store.add_playlist(
            playlist_url="https://www.youtube.com/playlist?list=PL_DEMO_PLAYLIST_01",
            title="Дубль",
        )

    toggled = p_store.update_playlist(sub.id, enabled=False, title="Обновлённый лист")
    assert toggled.enabled is False
    assert toggled.title == "Обновлённый лист"
    assert p_store.list_enabled() == []

    assert p_store.remove_playlist(sub.id) is True
    assert p_store.list_playlists() == []


def test_queue_store_processing_pct_backward_compat_and_resume_preserves_in_flight(tmp_path: Path) -> None:
    import json

    q_path = tmp_path / "queue.json"
    # Имитируем старый queue.json без поля processing_pct
    q_path.write_text(
        json.dumps(
            {
                "items": [
                    {
                        "id": "legacy0001",
                        "kind": "series",
                        "series_title": "Старый сериал",
                        "rutube_playlist_url": "https://rutube.ru/plst/100",
                        "status": "failed",
                        "created_at": "2026-12-17T08:00:00Z",
                        "updated_at": "2026-12-17T08:00:00Z",
                        "videos": [
                            {
                                "youtube_id": "v1",
                                "youtube_url": "https://youtu.be/v1",
                                "title": "Серия 1",
                                "description": "",
                                "category": "Аниме",
                                "status": "published",
                                "rutube_url": "https://rutube.ru/video/11111111111111111111111111111111/",
                            },
                            {
                                "youtube_id": "v2",
                                "youtube_url": "https://youtu.be/v2",
                                "title": "Серия 2",
                                "description": "",
                                "category": "Аниме",
                                "status": "processing",
                                "rutube_url": "https://rutube.ru/video/22222222222222222222222222222222/",
                            },
                            {
                                "youtube_id": "v3",
                                "youtube_url": "https://youtu.be/v3",
                                "title": "Серия 3",
                                "description": "",
                                "category": "Аниме",
                                "status": "moderation",
                                "rutube_url": "https://rutube.ru/video/33333333333333333333333333333333/",
                            },
                            {
                                "youtube_id": "v4",
                                "youtube_url": "https://youtu.be/v4",
                                "title": "Серия 4",
                                "description": "",
                                "category": "Аниме",
                                "status": "rejected",
                                "error": "Отклонено",
                            },
                        ],
                    }
                ]
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    store = QueueStore(q_path)
    loaded = store.get_item("legacy0001")
    assert loaded is not None
    assert loaded.videos[1].processing_pct is None

    store.mark_video_status("legacy0001", "v2", status="processing", processing_pct=55.5)
    after_pct = store.get_item("legacy0001")
    assert after_pct is not None
    assert after_pct.videos[1].processing_pct == 55.5

    # resume_item сохраняет published, processing и moderation, сбрасывая только rejected/failed
    resumed = store.resume_item("legacy0001")
    assert resumed.status == "pending"
    assert [v.status for v in resumed.videos] == ["published", "processing", "moderation", "pending"]
    assert resumed.videos[1].processing_pct == 55.5
    assert resumed.videos[3].error is None
