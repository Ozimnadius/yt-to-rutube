"""Загрузка видео, метаданных и обложек с YouTube через yt-dlp и ffmpeg."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from yt2rutube.config import AppConfig


class DownloadError(RuntimeError):
    """Ошибка получения метаданных или скачивания видео с YouTube."""


@dataclass
class VideoMetadata:
    """Метаданные ролика YouTube."""

    youtube_id: str
    youtube_url: str
    title: str
    description: str
    youtube_categories: list[str]
    tags: list[str]
    duration_sec: int | None
    thumbnail_url: str | None = None


@dataclass
class DownloadedVideo:
    """Локально скачанные файлы видео и обложки вместе с метаданными."""

    metadata: VideoMetadata
    video_path: Path
    thumbnail_path: Path | None
    work_dir: Path


def truncate_text(text: str, max_len: int) -> str:
    """Безопасно обрезает текст до max_len символов по границе слова."""
    cleaned = text.strip()
    if not cleaned or max_len <= 0:
        return ""
    if len(cleaned) <= max_len:
        return cleaned
    if max_len <= 3:
        return cleaned[:max_len]

    limit = max_len - 3
    prefix = cleaned[:limit]
    match = re.search(r"\s+\S*$", prefix)
    if match and match.start() > 0:
        cut = prefix[: match.start()].rstrip()
    else:
        cut = prefix.rstrip()
    if not cut:
        cut = cleaned[:limit]
    return f"{cut}..."


def _subprocess_creationflags() -> int:
    """Возвращает CREATE_NO_WINDOW на Windows, чтобы не всплывали чёрные окна консоли."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _subprocess_hidden_kwargs() -> dict[str, Any]:
    kwargs: dict[str, Any] = {"stdin": subprocess.DEVNULL}
    flags = _subprocess_creationflags()
    if flags:
        kwargs["creationflags"] = flags
    return kwargs


def resolve_yt_dlp_bin(config: AppConfig | None = None) -> str:
    """Находит yt-dlp: пользовательский bin -> вшитый bundle/bin -> рядом с Python/exe -> системный PATH."""
    candidates: list[Path] = []
    if config is not None:
        for base in (config.bin_dir, config.bundle_dir / "bin"):
            candidates.append(base / "yt-dlp.exe")
            candidates.append(base / "yt-dlp")

    exe_dir = Path(sys.executable).resolve().parent
    candidates.extend(
        [
            exe_dir / "yt-dlp.exe",
            exe_dir / "yt-dlp",
            exe_dir / "bin" / "yt-dlp.exe",
            exe_dir / "bin" / "yt-dlp",
        ]
    )

    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    return "yt-dlp"


def _resolve_yt_dlp_bin(config: AppConfig | None = None) -> str:
    """Совместимая обёртка для resolve_yt_dlp_bin()."""
    return resolve_yt_dlp_bin(config)


def resolve_ffmpeg_location(config: AppConfig | None = None) -> str | None:
    """Возвращает каталог с локальным ffmpeg (bin_dir -> bundle/bin -> exe/bin), либо None для системного PATH."""
    dirs: list[Path] = []
    if config is not None:
        dirs.extend([config.bin_dir, config.bundle_dir / "bin"])
    dirs.append(Path(sys.executable).resolve().parent / "bin")

    for folder in dirs:
        if (folder / "ffmpeg.exe").is_file() or (folder / "ffmpeg").is_file():
            return str(folder)
    return None


def _resolve_ffmpeg_bin(config: AppConfig | None = None) -> str:
    """Возвращает путь к исполняемому файлу ffmpeg или имя команды в PATH."""
    ffmpeg_dir = resolve_ffmpeg_location(config)
    if ffmpeg_dir:
        folder = Path(ffmpeg_dir)
        for name in ("ffmpeg.exe", "ffmpeg"):
            candidate = folder / name
            if candidate.is_file():
                return str(candidate)
    return "ffmpeg"


def _base_yt_dlp_args(config: AppConfig) -> list[str]:
    args = [resolve_yt_dlp_bin(config), "--no-playlist", "--no-update"]
    ffmpeg_loc = resolve_ffmpeg_location(config)
    if ffmpeg_loc:
        args.extend(["--ffmpeg-location", ffmpeg_loc])
    if config.cookies_from_browser:
        args.extend(["--cookies-from-browser", config.cookies_from_browser])
    if config.proxy:
        args.extend(["--proxy", config.proxy])
    return args


def fetch_metadata(url: str, config: AppConfig) -> VideoMetadata:
    """Получает метаданные ролика YouTube через yt-dlp без скачивания видео."""
    cmd = [*_base_yt_dlp_args(config), "--dump-json", "--skip-download", url]
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **_subprocess_hidden_kwargs(),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "Неизвестная ошибка yt-dlp").strip()
        raise DownloadError(f"Не удалось получить метаданные видео: {err}")

    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DownloadError(f"Некорректный JSON от yt-dlp: {exc}") from exc

    youtube_id = str(info.get("id") or "").strip()
    if not youtube_id:
        raise DownloadError("yt-dlp не вернул идентификатор видео (id).")

    raw_duration = info.get("duration")
    duration_sec = int(raw_duration) if isinstance(raw_duration, (int, float)) else None
    raw_thumb = info.get("thumbnail")
    thumbnail_url = str(raw_thumb).strip() if raw_thumb else None

    return VideoMetadata(
        youtube_id=youtube_id,
        youtube_url=url,
        title=str(info.get("title") or "").strip(),
        description=str(info.get("description") or "").strip(),
        youtube_categories=[str(c) for c in (info.get("categories") or []) if c],
        tags=[str(t) for t in (info.get("tags") or []) if t],
        duration_sec=duration_sec,
        thumbnail_url=thumbnail_url,
    )


def fetch_playlist_entries(
    url: str,
    config: AppConfig,
) -> tuple[str, list[dict[str, str]]]:
    """Считывает плоский список роликов YouTube-плейлиста без скачивания видео."""
    cmd = [resolve_yt_dlp_bin(config), "--flat-playlist", "--dump-single-json", "--no-update"]
    if config.cookies_from_browser:
        cmd.extend(["--cookies-from-browser", config.cookies_from_browser])
    if config.proxy:
        cmd.extend(["--proxy", config.proxy])
    cmd.append(url)

    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        **_subprocess_hidden_kwargs(),
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "Неизвестная ошибка yt-dlp").strip()
        raise DownloadError(f"Не удалось получить список плейлиста: {err}")

    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise DownloadError(f"Некорректный JSON плейлиста от yt-dlp: {exc}") from exc

    playlist_title = str(info.get("title") or "Плейлист YouTube").strip()
    entries: list[dict[str, str]] = []
    for raw_entry in info.get("entries") or []:
        if not isinstance(raw_entry, dict):
            continue
        vid = str(raw_entry.get("id") or "").strip()
        if not vid:
            continue
        title = str(raw_entry.get("title") or vid).strip()
        if title.lower() in {"[deleted video]", "[private video]"}:
            continue
        raw_url = str(raw_entry.get("url") or "").strip()
        full_url = raw_url if raw_url.startswith("http") else f"https://www.youtube.com/watch?v={vid}"
        entries.append({"youtube_id": vid, "url": full_url, "title": title})

    return playlist_title, entries


def _find_and_prepare_thumbnail(work_dir: Path, config: AppConfig | None = None) -> Path | None:
    """Находит скачанную обложку и при необходимости конвертирует WebP в JPG."""
    for ext in (".jpg", ".jpeg", ".png"):
        candidate = work_dir / f"video{ext}"
        if candidate.is_file():
            return candidate

    webp_path = work_dir / "video.webp"
    if webp_path.is_file():
        jpg_path = work_dir / "thumbnail.jpg"
        proc = subprocess.run(
            [_resolve_ffmpeg_bin(config), "-y", "-i", str(webp_path), str(jpg_path)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **_subprocess_hidden_kwargs(),
        )
        if proc.returncode == 0 and jpg_path.is_file():
            return jpg_path

    return None


_PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


def download_video(
    url: str,
    config: AppConfig,
    max_height: int | None = None,
    metadata: VideoMetadata | None = None,
    on_progress: Callable[[float, str], None] | None = None,
) -> DownloadedVideo:
    """Скачивает видео в MP4 и обложку в рабочую подпапку tmp/<youtube_id>/."""
    meta = metadata or fetch_metadata(url, config)
    height = max_height if max_height is not None else config.max_height

    work_dir = config.tmp_dir / meta.youtube_id
    work_dir.mkdir(parents=True, exist_ok=True)
    for leftover in list(work_dir.glob("*.part")) + list(work_dir.glob("*.ytdl")):
        leftover.unlink(missing_ok=True)

    fmt = (
        f"bestvideo[height<={height}][ext=mp4][protocol=https]"
        f"+bestaudio[ext=m4a][protocol=https][language^=ru]/"
        f"bestvideo[height<={height}][ext=mp4][protocol=https]"
        f"+bestaudio[ext=m4a][protocol=https]/"
        f"bestvideo[height<={height}][protocol=https]+bestaudio[protocol=https]/"
        f"best[height<={height}]/best"
    )
    out_template = str(work_dir / "video.%(ext)s")

    cmd = [
        *_base_yt_dlp_args(config),
        "-f",
        fmt,
        "-S",
        f"vcodec:h264,res:{height},proto:https",
        "--merge-output-format",
        "mp4",
        "--write-thumbnail",
    ]
    if on_progress is not None:
        cmd.append("--newline")
    cmd.extend(["-o", out_template, url])

    if on_progress is None:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **_subprocess_hidden_kwargs(),
        )
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "Неизвестная ошибка yt-dlp").strip()
            raise DownloadError(f"Не удалось скачать видео {meta.youtube_id}: {err}")
    else:
        tail_lines: list[str] = []
        with subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            **_subprocess_hidden_kwargs(),
        ) as popen_proc:
            if popen_proc.stdout is not None:
                for raw_line in popen_proc.stdout:
                    clean_line = raw_line.strip()
                    if clean_line:
                        tail_lines.append(clean_line)
                        if len(tail_lines) > 20:
                            tail_lines.pop(0)
                    match = _PROGRESS_RE.search(raw_line)
                    if match:
                        on_progress(float(match.group(1)), clean_line)
            ret = popen_proc.wait()
        if ret != 0:
            err = "\n".join(tail_lines) or "Неизвестная ошибка yt-dlp"
            raise DownloadError(f"Не удалось скачать видео {meta.youtube_id}: {err}")

    video_path = work_dir / "video.mp4"
    if not video_path.is_file():
        candidates = [
            p
            for p in work_dir.glob("video.*")
            if p.suffix.lower() in {".mp4", ".mkv", ".webm", ".mov"}
        ]
        if not candidates:
            raise DownloadError(f"Видеофайл не найден после скачивания в {work_dir}")
        video_path = candidates[0]

    thumbnail_path = _find_and_prepare_thumbnail(work_dir, config=config)
    return DownloadedVideo(
        metadata=meta,
        video_path=video_path,
        thumbnail_path=thumbnail_path,
        work_dir=work_dir,
    )
