"""Автоподбор обязательной категории Rutube по метаданным ролика YouTube."""

from __future__ import annotations

import json
import re
from pathlib import Path

from yt2rutube.downloader import VideoMetadata


DEFAULT_RUTUBE_CATEGORIES: list[str] = [
    "Обзоры и распаковки товаров",
    "Лайфстайл",
    "Недвижимость",
    "Здоровье",
    "Природа",
    "Дизайн",
    "Техника и оборудование",
    "Бизнес и предпринимательство",
    "Культура",
    "Религия",
    "Строительство и ремонт",
    "Сад и огород",
    "Аудиокниги",
    "Еда",
    "Интервью",
    "Развлечения",
    "Лайфхаки",
    "Эзотерика",
    "Охота и рыбалка",
    "Наука",
    "Политика",
    "Психология",
    "Аудио",
    "Технологии и интернет",
    "Красота",
    "Телепередачи",
    "Детям",
    "Аниме",
    "Хобби",
    "Видеоигры",
    "Юмор",
    "Обучение",
    "Спорт",
    "Разное",
    "Путешествия",
    "Животные",
    "Новости и СМИ",
    "Мультфильмы",
    "Музыка",
    "Сериалы",
    "Фильмы",
    "Авто-мото",
]

# Сопоставление внутренней темы с фрагментами реальных названий категорий Rutube
_TOPIC_TO_RUTUBE_HINTS: dict[str, list[str]] = {
    "tech": ["технолог", "интернет", "гаджет"],
    "education": ["обучен", "образован", "наук"],
    "science": ["наук", "технолог", "обучен"],
    "business": ["бизнес", "предпринимат", "финанс", "экономик"],
    "games": ["видеоигр", "игр"],
    "auto": ["авто", "мото"],
    "travel": ["путешеств", "туризм"],
    "food": ["еда", "кулинар", "рецепт"],
    "sport": ["спорт", "фитнес"],
    "music": ["музык"],
    "news": ["новост", "сми", "политик"],
    "movies": ["фильм", "кино", "сериал"],
    "anime": ["аниме"],
    "animals": ["животн", "питомц", "природ"],
    "humor": ["юмор", "комед"],
    "entertainment": ["развлечен", "тв-шоу"],
    "lifestyle": ["лайфстайл", "красот", "хобби"],
    "diy": ["лайфхак", "строительств", "ремонт", "хобби"],
    "health": ["здоров", "психолог"],
    "kids": ["детям", "мультфильм"],
}

# Веса для стандартных категорий YouTube: (тема, вес)
_YOUTUBE_CATEGORY_MAP: dict[str, tuple[str, int]] = {
    "science & technology": ("tech", 4),
    "education": ("education", 4),
    "gaming": ("games", 5),
    "autos & vehicles": ("auto", 5),
    "travel & events": ("travel", 4),
    "sports": ("sport", 5),
    "music": ("music", 5),
    "news & politics": ("news", 4),
    "film & animation": ("movies", 2),
    "pets & animals": ("animals", 5),
    "comedy": ("humor", 4),
    "entertainment": ("entertainment", 3),
    "howto & style": ("diy", 2),
    "people & blogs": ("lifestyle", 1),
}

# Ключевые слова и основы для уточнения темы по заголовку, тегам и описанию
_TOPIC_KEYWORDS: dict[str, list[str]] = {
    "tech": [
        "python", "javascript", "программир", "код", "нейросет", "искусственн",
        "процессор", "смартфон", "iphone", "android", "ноутбук", "компьютер",
        "технолог", "гаджет", "софт", "приложен", "сервер", "api", "chatgpt",
        "linux", "windows", "ai", "обзор техник",
    ],
    "education": [
        "урок", "курс", "обучен", "гайд", "инструкц", "как сделать", "разбор",
        "лекц", "туториал", "tutorial", "математик", "английск", "экзамен", "егэ",
    ],
    "business": [
        "бизнес", "маркетинг", "продаж", "инвестиц", "акции", "крипт", "стартап",
        "деньги", "заработ", "предпринимат", "экономик", "финанс",
    ],
    "games": [
        "игра", "игры", "геймплей", "прохожден", "стрим", "gameplay", "walkthrough",
        "minecraft", "dota", "cs2", "gta", "playstation", "xbox", "steam",
    ],
    "auto": [
        "авто", "машин", "автомобил", "тест-драйв", "двигател", "мотоцикл",
        "гараж", "bmw", "mercedes", "toyota", "lada",
    ],
    "travel": [
        "путешеств", "поездк", "туризм", "отель", "перелёт", "перелет",
        "отпуск", "город", "страна", "влог из", "экскурс",
    ],
    "food": [
        "рецепт", "готов", "кулинар", "еда", "кухн", "выпечк", "ужин",
        "завтрак", "обед", "торт", "паста", "шашлык", "суп", "блюд",
    ],
    "sport": [
        "спорт", "тренировк", "фитнес", "футбол", "хоккей", "теннис",
        "бег", "бокс", "матч", "турнир", "зал",
    ],
    "music": [
        "музык", "песня", "клип", "концерт", "кавер", "гитар", "пианин",
        "альбом", "трек", "official video", "cover",
    ],
    "news": [
        "новост", "событ", "политик", "интервью", "аналитик", "репортаж", "сводк",
    ],
    "movies": [
        "фильм", "кино", "трейлер", "сериал", "актер", "актёр", "режиссер",
        "trailer", "мультфильм",
    ],
    "anime": [
        "аниме", "anime", "манга", "manga", "манхва", "manhwa", "исекай",
        "isekai", "переродивш", "отаку", "сёнэн", "сенен", "дунхуа", "donghua",
        "культивац",
    ],
    "animals": [
        "кот", "кошк", "собак", "щенок", "котенок", "котёнок", "животн", "зоопарк", "питомц",
    ],
    "humor": [
        "юмор", "прикол", "смешн", "стендап", "комед", "мем", "шутк", "пранк",
    ],
    "health": [
        "здоров", "врач", "медицин", "психолог", "витамин", "лечен", "сон",
    ],
    "diy": [
        "ремонт", "своими руками", "лайфхак", "стройк", "мастер-класс", "инструмент", "diy",
    ],
}


def load_categories(path: Path) -> list[str]:
    """Загружает список категорий Rutube из JSON-файла или возвращает резервный список."""
    file_path = Path(path)
    if not file_path.is_file():
        return list(DEFAULT_RUTUBE_CATEGORIES)
    raw = json.loads(file_path.read_text(encoding="utf-8"))
    if isinstance(raw, list) and all(isinstance(item, str) and item.strip() for item in raw):
        return [item.strip() for item in raw]
    return list(DEFAULT_RUTUBE_CATEGORIES)


def _find_exact_category(target: str, available: list[str]) -> str | None:
    needle = target.strip().lower()
    for cat in available:
        if cat.strip().lower() == needle:
            return cat
    return None


def _resolve_topic_to_category(topic: str, available: list[str]) -> str | None:
    hints = _TOPIC_TO_RUTUBE_HINTS.get(topic, [])
    for hint in hints:
        for cat in available:
            if hint in cat.lower():
                return cat
    return None


def _split_camel_case(text: str) -> str:
    """Разделяет слитные CamelCase-слова в хештегах вроде #КитайскоеДунхуа и #ОбзорAI."""
    return re.sub(r"([a-zа-яё])([A-ZА-ЯЁ])", r"\1 \2", text)


def _extract_hashtags_text(text: str) -> str:
    """Извлекает хештеги из текста, чтобы учитывать их с весом тегов."""
    if not text:
        return ""
    tags = re.findall(r"#([\wА-Яа-яЁё]+)", text)
    return " ".join(_split_camel_case(tag) for tag in tags)


def _count_keyword_hits(text: str, keywords: list[str]) -> int:
    if not text:
        return 0
    lowered = _split_camel_case(text).lower()
    hits = 0
    for kw in keywords:
        if len(kw) <= 3:
            if re.search(rf"\b{re.escape(kw)}\b", lowered):
                hits += 1
        elif kw in lowered:
            hits += 1
    return hits


def choose_category(
    meta: VideoMetadata,
    available_categories: list[str],
    fallback: str = "Разное",
    override: str | None = None,
) -> str:
    """Подбирает точное название категории из available_categories по метаданным видео."""
    if not available_categories:
        raise ValueError("Список доступных категорий Rutube пуст.")

    if override is not None and override.strip():
        matched = _find_exact_category(override, available_categories)
        if matched is None:
            raise ValueError(
                f"Неизвестная категория '{override.strip()}'. "
                f"Доступны: {', '.join(available_categories)}"
            )
        return matched

    scores: dict[str, int] = {}

    for yt_cat in meta.youtube_categories:
        mapped = _YOUTUBE_CATEGORY_MAP.get(yt_cat.strip().lower())
        if mapped:
            topic, weight = mapped
            scores[topic] = scores.get(topic, 0) + weight

    desc_sample = meta.description[:1500]
    hashtags_in_text = " ".join(
        part
        for part in (_extract_hashtags_text(meta.title), _extract_hashtags_text(desc_sample))
        if part
    )
    tags_text = " ".join(part for part in (" ".join(meta.tags), hashtags_in_text) if part)
    for topic, keywords in _TOPIC_KEYWORDS.items():
        title_hits = _count_keyword_hits(meta.title, keywords)
        tag_hits = _count_keyword_hits(tags_text, keywords)
        desc_hits = _count_keyword_hits(desc_sample, keywords)
        delta = title_hits * 3 + tag_hits * 2 + desc_hits
        if delta > 0:
            scores[topic] = scores.get(topic, 0) + delta

    for topic, _score in sorted(scores.items(), key=lambda pair: pair[1], reverse=True):
        resolved = _resolve_topic_to_category(topic, available_categories)
        if resolved is not None:
            return resolved

    fb = _find_exact_category(fallback, available_categories)
    if fb is not None:
        return fb
    return available_categories[0]
