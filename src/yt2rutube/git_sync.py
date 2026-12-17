"""Изолированный автокоммит и автопуш указанных файлов в git."""

from __future__ import annotations

import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any


@dataclass
class GitSyncResult:
    """Итог автокоммита и автопуша для набора файлов."""

    status: str  # "synced" | "committed" | "noop" | "not_a_repo" | "push_failed" | "error" | "disabled"
    committed: bool
    pushed: bool
    commit_hash: str | None
    message: str


def _subprocess_creationflags() -> int:
    """Возвращает CREATE_NO_WINDOW на Windows, чтобы фоновый git не открывал окно консоли."""
    if sys.platform == "win32":
        return int(getattr(subprocess, "CREATE_NO_WINDOW", 0))
    return 0


def _run_git(
    repo_dir: Path,
    args: list[str],
    timeout_sec: int = 60,
) -> subprocess.CompletedProcess[str]:
    extra_kwargs: dict[str, Any] = {}
    flags = _subprocess_creationflags()
    if flags:
        extra_kwargs["creationflags"] = flags

    last_proc: subprocess.CompletedProcess[str] | None = None
    for attempt in range(4):
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_dir,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            **extra_kwargs,
        )
        last_proc = proc
        if proc.returncode == 0:
            return proc
        err_low = (proc.stderr or proc.stdout or "").lower()
        if attempt < 3 and (
            "index.lock" in err_low
            or "another git process seems to be running" in err_low
        ):
            time.sleep(0.35)
            continue
        return proc
    assert last_proc is not None
    return last_proc


def _has_git_marker(path: Path) -> bool:
    """Быстро проверяет наличие .git в папке или её родителях без запуска процесса git."""
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return False
    if not resolved.exists():
        return False
    current = resolved if resolved.is_dir() else resolved.parent
    for candidate in (current, *current.parents):
        if (candidate / ".git").exists():
            return True
    return False


def is_git_repo(path: Path) -> bool:
    """Проверяет, является ли каталог рабочим деревом Git (без исключений при отсутствии git)."""
    try:
        resolved = Path(path).expanduser().resolve()
    except OSError:
        return False
    if not resolved.is_dir():
        return False
    if not _has_git_marker(resolved):
        return False
    try:
        inside = _run_git(resolved, ["rev-parse", "--is-inside-work-tree"], timeout_sec=10)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired):
        return False
    return inside.returncode == 0 and inside.stdout.strip().lower() == "true"


def _to_rel_posix(repo_dir: Path, path: Path) -> str:
    resolved_root = repo_dir.resolve()
    resolved_path = path.resolve()
    return resolved_path.relative_to(resolved_root).as_posix()


def sync_files(
    repo_dir: Path,
    paths: list[Path],
    message: str,
    push: bool = True,
    timeout_sec: int = 60,
) -> GitSyncResult:
    """Коммитит строго указанные файлы и при необходимости отправляет их в удалённый репозиторий."""
    if not paths:
        return GitSyncResult(
            status="noop",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Не передано файлов для синхронизации",
        )

    if not _has_git_marker(repo_dir):
        return GitSyncResult(
            status="not_a_repo",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Каталог не является git-репозиторием",
        )

    try:
        inside = _run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"], timeout_sec=15)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=None,
            message=f"Не удалось вызвать git: {exc}",
        )

    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        return GitSyncResult(
            status="not_a_repo",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Каталог не является git-репозиторием",
        )

    try:
        rel_paths = [_to_rel_posix(repo_dir, Path(p)) for p in paths]
    except ValueError as exc:
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=None,
            message=f"Файл находится за пределами репозитория: {exc}",
        )

    status_proc = _run_git(repo_dir, ["status", "--porcelain", "--", *rel_paths], timeout_sec=15)
    if status_proc.returncode != 0:
        err = (status_proc.stderr or status_proc.stdout).strip()
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=None,
            message=f"Не удалось проверить статус git: {err}",
        )

    if not status_proc.stdout.strip():
        return GitSyncResult(
            status="noop",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Нет изменений в указанных файлах",
        )

    add_proc = _run_git(repo_dir, ["add", "--", *rel_paths], timeout_sec=15)
    if add_proc.returncode != 0:
        err = (add_proc.stderr or add_proc.stdout).strip()
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=None,
            message=f"Не удалось проиндексировать файлы: {err}",
        )

    commit_proc = _run_git(
        repo_dir,
        ["commit", "--only", "-m", message, "--", *rel_paths],
        timeout_sec=30,
    )
    if commit_proc.returncode != 0:
        err = (commit_proc.stderr or commit_proc.stdout).strip()
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=None,
            message=f"Не удалось создать коммит: {err}",
        )

    rev_proc = _run_git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout_sec=15)
    commit_hash = rev_proc.stdout.strip() if rev_proc.returncode == 0 else None

    if not push:
        return GitSyncResult(
            status="committed",
            committed=True,
            pushed=False,
            commit_hash=commit_hash,
            message="Коммит создан локально (отправка отключена)",
        )

    remotes_proc = _run_git(repo_dir, ["remote"], timeout_sec=15)
    if remotes_proc.returncode != 0 or not remotes_proc.stdout.strip():
        return GitSyncResult(
            status="committed",
            committed=True,
            pushed=False,
            commit_hash=commit_hash,
            message="Коммит создан локально (удалённый репозиторий не настроен)",
        )

    try:
        push_proc = _run_git(repo_dir, ["push"], timeout_sec=timeout_sec)
    except subprocess.TimeoutExpired:
        return GitSyncResult(
            status="push_failed",
            committed=True,
            pushed=False,
            commit_hash=commit_hash,
            message="Коммит создан локально, но отправка (git push) превысила таймаут",
        )

    if push_proc.returncode != 0:
        err = (push_proc.stderr or push_proc.stdout).strip()
        return GitSyncResult(
            status="push_failed",
            committed=True,
            pushed=False,
            commit_hash=commit_hash,
            message=f"Коммит создан локально, но отправка (git push) не удалась: {err}",
        )

    return GitSyncResult(
        status="synced",
        committed=True,
        pushed=True,
        commit_hash=commit_hash,
        message="Изменения закоммичены и отправлены в удалённый репозиторий",
    )


def pull_ff_only(
    repo_dir: Path,
    tracked_paths: list[Path] | None = None,
    timeout_sec: int = 60,
) -> GitSyncResult:
    """Безопасно подтягивает изменения через git pull --ff-only без деструктивных действий."""
    if not _has_git_marker(repo_dir):
        return GitSyncResult(
            status="not_a_repo",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Каталог не является git-репозиторием",
        )

    try:
        inside = _run_git(repo_dir, ["rev-parse", "--is-inside-work-tree"], timeout_sec=15)
    except (FileNotFoundError, OSError, subprocess.TimeoutExpired) as exc:
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=None,
            message=f"Не удалось вызвать git: {exc}",
        )

    if inside.returncode != 0 or inside.stdout.strip().lower() != "true":
        return GitSyncResult(
            status="not_a_repo",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Каталог не является git-репозиторием",
        )

    if tracked_paths:
        try:
            rel_paths = [_to_rel_posix(repo_dir, Path(p)) for p in tracked_paths]
        except ValueError as exc:
            return GitSyncResult(
                status="error",
                committed=False,
                pushed=False,
                commit_hash=None,
                message=f"Файл находится за пределами репозитория: {exc}",
            )
        status_proc = _run_git(repo_dir, ["status", "--porcelain", "--", *rel_paths], timeout_sec=15)
        if status_proc.returncode == 0 and status_proc.stdout.strip():
            return GitSyncResult(
                status="dirty",
                committed=False,
                pushed=False,
                commit_hash=None,
                message="Есть незакоммиченные локальные правки в файлах данных",
            )

    remotes_proc = _run_git(repo_dir, ["remote"], timeout_sec=15)
    if remotes_proc.returncode != 0 or not remotes_proc.stdout.strip():
        return GitSyncResult(
            status="up_to_date",
            committed=False,
            pushed=False,
            commit_hash=None,
            message="Удалённый репозиторий не настроен",
        )

    before_proc = _run_git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout_sec=15)
    before_hash = before_proc.stdout.strip() if before_proc.returncode == 0 else None

    try:
        pull_proc = _run_git(repo_dir, ["pull", "--ff-only"], timeout_sec=timeout_sec)
    except subprocess.TimeoutExpired:
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=before_hash,
            message="Таймаут при выполнении git pull --ff-only",
        )

    if pull_proc.returncode != 0:
        err = (pull_proc.stderr or pull_proc.stdout).strip()
        lowered = err.lower()
        if any(
            token in lowered
            for token in (
                "not possible to fast-forward",
                "diverging",
                "diverged",
                "ff-only",
                "fast-forward",
            )
        ):
            return GitSyncResult(
                status="diverged",
                committed=False,
                pushed=False,
                commit_hash=before_hash,
                message=f"Ветки Git разошлись, требуется ручная сверка: {err}",
            )
        if "overwritten by merge" in lowered or "local changes" in lowered:
            return GitSyncResult(
                status="dirty",
                committed=False,
                pushed=False,
                commit_hash=before_hash,
                message=f"Локальные изменения мешают git pull: {err}",
            )
        return GitSyncResult(
            status="error",
            committed=False,
            pushed=False,
            commit_hash=before_hash,
            message=f"Ошибка git pull --ff-only: {err}",
        )

    after_proc = _run_git(repo_dir, ["rev-parse", "--short", "HEAD"], timeout_sec=15)
    after_hash = after_proc.stdout.strip() if after_proc.returncode == 0 else before_hash

    if after_hash != before_hash:
        return GitSyncResult(
            status="pulled",
            committed=False,
            pushed=False,
            commit_hash=after_hash,
            message="Свежие изменения успешно подтянуты из Git",
        )

    return GitSyncResult(
        status="up_to_date",
        committed=False,
        pushed=False,
        commit_hash=after_hash,
        message="Локальная ветка уже актуальна",
    )
