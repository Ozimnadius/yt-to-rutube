"""Тесты автоподбора категории Rutube."""

import json
from pathlib import Path

import pytest

from yt2rutube.categorizer import (
    DEFAULT_RUTUBE_CATEGORIES,
    choose_category,
    load_categories,
)
from yt2rutube.downloader import VideoMetadata


SAMPLE_CATEGORIES = [
    "Технологии и интернет",
    "Обучение",
    "Бизнес и предпринимательство",
    "Видеоигры",
    "Авто-мото",
    "Путешествия",
    "Еда",
    "Спорт",
    "Музыка",
    "Новости и СМИ",
    "Фильмы",
    "Аниме",
    "Мультфильмы",
    "Животные",
    "Юмор",
    "Развлечения",
    "Лайфстайл",
    "Разное",
]


def _meta(
    title: str = "",
    description: str = "",
    categories: list[str] | None = None,
    tags: list[str] | None = None,
) -> VideoMetadata:
    return VideoMetadata(
        youtube_id="test1",
        youtube_url="https://youtu.be/test1",
        title=title,
        description=description,
        youtube_categories=categories or [],
        tags=tags or [],
        duration_sec=120,
    )


def test_override_returns_canonical_case_and_rejects_unknown() -> None:
    meta = _meta(title="Любое видео")

    assert (
        choose_category(meta, SAMPLE_CATEGORIES, override="  видеоигры  ") == "Видеоигры"
    )

    with pytest.raises(ValueError, match="Неизвестная категория"):
        choose_category(meta, SAMPLE_CATEGORIES, override="Несуществующая")


def test_maps_youtube_science_and_technology_category() -> None:
    meta = _meta(
        title="Обзор нового процессора",
        categories=["Science & Technology"],
    )
    assert choose_category(meta, SAMPLE_CATEGORIES) == "Технологии и интернет"


def test_keywords_in_title_refine_generic_people_and_blogs() -> None:
    meta = _meta(
        title="Рецепт домашней пасты карбонара за 15 минут",
        description="Готовим вкусный ужин дома",
        categories=["People & Blogs"],
        tags=["кулинария", "рецепт"],
    )
    assert choose_category(meta, SAMPLE_CATEGORIES) == "Еда"


def test_falls_back_when_no_signals_match() -> None:
    meta = _meta(title="Запись 001", description="", categories=[], tags=[])

    assert choose_category(meta, SAMPLE_CATEGORIES, fallback="Разное") == "Разное"
    # Если заданный fallback отсутствует в списке, берётся первый элемент
    assert choose_category(meta, ["Технологии", "Спорт"], fallback="НетТакой") == "Технологии"


def test_load_categories_uses_file_or_defaults(tmp_path: Path) -> None:
    missing = tmp_path / "categories.json"
    assert load_categories(missing) == DEFAULT_RUTUBE_CATEGORIES

    custom = ["Технологии", "Разное"]
    missing.write_text(json.dumps(custom, ensure_ascii=False), encoding="utf-8")
    assert load_categories(missing) == custom


def test_maps_anime_video_to_anime_category() -> None:
    meta = _meta(
        title="Обзор нового фэнтези-сериала: первые впечатления",
        description="Лучшие моменты аниме, Anime Review, новые аниме 2026",
        categories=["Film & Animation"],
        tags=["аниме", "anime"],
    )
    assert choose_category(meta, SAMPLE_CATEGORIES) == "Аниме"


def test_maps_camelcase_donghua_and_short_hashtags() -> None:
    donghua_meta = _meta(
        title="Боевой мастер духовного континента: прорыв небес",
        description="Все серии подряд #КитайскоеДунхуа #ОригинальноеАниме #Культивация",
        categories=["Film & Animation"],
        tags=[],
    )
    assert choose_category(donghua_meta, SAMPLE_CATEGORIES) == "Аниме"

    ai_meta = _meta(
        title="Новинки недели #ОбзорAI",
        description="",
        categories=["People & Blogs"],
        tags=[],
    )
    assert choose_category(ai_meta, SAMPLE_CATEGORIES) == "Технологии и интернет"
