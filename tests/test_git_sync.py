"""Тесты модуля изолированного автокоммита и автопуша."""

from __future__ import annotations

import subprocess
from pathlib import Path

from yt2rutube.git_sync import sync_files


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=True,
    )


def _init_repo_with_remote(tmp_path: Path) -> tuple[Path, Path]:
    """Создаёт локальный git-репозиторий с подключённым bare-remote origin."""
    remote = tmp_path / "remote.git"
    repo = tmp_path / "repo"
    remote.mkdir()
    repo.mkdir()

    _git(remote, "init", "--bare")
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "remote", "add", "origin", str(remote))

    (repo / "README.md").write_text("# Тест\n", encoding="utf-8")
    (repo / "history.json").write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "README.md", "history.json")
    _git(repo, "commit", "-m", "chore: первый коммит")
    _git(repo, "push", "-u", "origin", "master")
    return repo, remote


def test_sync_files_commits_and_pushes_to_remote(tmp_path: Path) -> None:
    repo, remote = _init_repo_with_remote(tmp_path)
    history_path = repo / "history.json"
    history_path.write_text('{"vid1": {"title": "Аниме обзор"}}\n', encoding="utf-8")

    result = sync_files(
        repo_dir=repo,
        paths=[history_path],
        message="chore(history): отметить published vid1",
        push=True,
    )

    assert result.status == "synced"
    assert result.committed is True
    assert result.pushed is True
    assert result.commit_hash is not None

    remote_log = _git(remote, "log", "-1", "--pretty=%s", "master").stdout.strip()
    assert remote_log == "chore(history): отметить published vid1"


def test_sync_files_isolates_only_target_files_from_dirty_worktree(tmp_path: Path) -> None:
    repo, _remote = _init_repo_with_remote(tmp_path)
    history_path = repo / "history.json"
    readme_path = repo / "README.md"
    staged_other = repo / "staged.txt"
    untracked_other = repo / "draft.txt"

    # Посторонние изменения всех трёх типов: staged, unstaged и untracked
    staged_other.write_text("должен остаться в индексе\n", encoding="utf-8")
    _git(repo, "add", "staged.txt")
    readme_path.write_text("# Локальная правка\n", encoding="utf-8")
    untracked_other.write_text("неотслеживаемый файл\n", encoding="utf-8")

    history_path.write_text('{"vid2": {}}\n', encoding="utf-8")

    result = sync_files(
        repo_dir=repo,
        paths=[history_path],
        message="chore(history): отметить published vid2",
        push=True,
    )

    assert result.status == "synced"
    committed_files = _git(repo, "show", "--name-only", "--pretty=format:", "HEAD").stdout.strip().splitlines()
    assert committed_files == ["history.json"]

    # Посторонние правки остались на месте и не попали в коммит
    status_lines = _git(repo, "status", "--porcelain").stdout.splitlines()
    assert any(line.endswith("staged.txt") and line.startswith("A ") for line in status_lines)
    assert any(line.endswith("README.md") and "M" in line for line in status_lines)
    assert any(line.endswith("draft.txt") and line.startswith("??") for line in status_lines)


def test_sync_files_returns_noop_when_nothing_changed(tmp_path: Path) -> None:
    repo, _remote = _init_repo_with_remote(tmp_path)

    result = sync_files(
        repo_dir=repo,
        paths=[repo / "history.json"],
        message="chore(history): пустой вызов",
        push=True,
    )

    assert result.status == "noop"
    assert result.committed is False
    assert result.pushed is False
    assert result.commit_hash is None


def test_sync_files_returns_not_a_repo_outside_git(tmp_path: Path) -> None:
    plain_dir = tmp_path / "not_git"
    plain_dir.mkdir()
    history_path = plain_dir / "history.json"
    history_path.write_text("{}\n", encoding="utf-8")

    result = sync_files(
        repo_dir=plain_dir,
        paths=[history_path],
        message="chore(history): вне git",
        push=True,
    )

    assert result.status == "not_a_repo"
    assert result.committed is False
    assert result.pushed is False


def test_sync_files_without_push_or_remote_commits_locally(tmp_path: Path) -> None:
    repo = tmp_path / "local_only"
    repo.mkdir()
    _git(repo, "init", "-b", "master")
    _git(repo, "config", "user.name", "Test User")
    _git(repo, "config", "user.email", "test@example.com")
    history_path = repo / "history.json"
    history_path.write_text("{}\n", encoding="utf-8")
    _git(repo, "add", "history.json")
    _git(repo, "commit", "-m", "chore: старт")

    history_path.write_text('{"vid3": {}}\n', encoding="utf-8")
    result = sync_files(
        repo_dir=repo,
        paths=[history_path],
        message="chore(history): отметить published vid3",
        push=True,
    )

    assert result.status == "committed"
    assert result.committed is True
    assert result.pushed is False
    assert result.commit_hash is not None


def test_sync_files_preserves_commit_when_push_rejected(tmp_path: Path) -> None:
    repo, remote = _init_repo_with_remote(tmp_path)

    # Второй клон уводит origin/master вперёд
    other = tmp_path / "other"
    _git(tmp_path, "clone", str(remote), str(other))
    _git(other, "config", "user.name", "Other User")
    _git(other, "config", "user.email", "other@example.com")
    (other / "README.md").write_text("# Обновлено с другого ПК\n", encoding="utf-8")
    _git(other, "add", "README.md")
    _git(other, "commit", "-m", "docs: обновление с другого ПК")
    _git(other, "push", "origin", "master")

    # Теперь локальный репозиторий отстаёт от origin/master
    history_path = repo / "history.json"
    history_path.write_text('{"vid4": {}}\n', encoding="utf-8")

    result = sync_files(
        repo_dir=repo,
        paths=[history_path],
        message="chore(history): отметить published vid4",
        push=True,
    )

    assert result.status == "push_failed"
    assert result.committed is True
    assert result.pushed is False
    assert result.commit_hash is not None
    assert "git push" in result.message.lower() or "отправ" in result.message.lower()

    # Локальный коммит сохранён, а remote не перезаписан принудительно
    local_head_msg = _git(repo, "log", "-1", "--pretty=%s").stdout.strip()
    remote_head_msg = _git(remote, "log", "-1", "--pretty=%s", "master").stdout.strip()
    assert local_head_msg == "chore(history): отметить published vid4"
    assert remote_head_msg == "docs: обновление с другого ПК"


def test_pull_ff_only_pulls_clean_and_detects_dirty_or_diverged(tmp_path: Path) -> None:
    from yt2rutube.git_sync import pull_ff_only

    repo, remote = _init_repo_with_remote(tmp_path)
    history_path = repo / "history.json"

    # Когда удалённых изменений нет -> up_to_date
    up_res = pull_ff_only(repo, tracked_paths=[history_path])
    assert up_res.status == "up_to_date"

    # Второй ПК пушит обновление history.json
    other = tmp_path / "other_pc"
    _git(tmp_path, "clone", str(remote), str(other))
    _git(other, "config", "user.name", "Home PC")
    _git(other, "config", "user.email", "home@example.com")
    (other / "history.json").write_text('{"from_home": {"status": "published"}}\n', encoding="utf-8")
    _git(other, "add", "history.json")
    _git(other, "commit", "-m", "chore(history): обновление с домашнего ПК")
    _git(other, "push", "origin", "master")

    # Если локально файл грязный -> статус dirty без затирания
    history_path.write_text('{"unsaved_local": {}}\n', encoding="utf-8")
    dirty_res = pull_ff_only(repo, tracked_paths=[history_path])
    assert dirty_res.status == "dirty"

    # Возвращаем чистое состояние и подтягиваем коммит второго ПК
    _git(repo, "checkout", "--", "history.json")
    pulled_res = pull_ff_only(repo, tracked_paths=[history_path])
    assert pulled_res.status == "pulled"
    assert "from_home" in history_path.read_text(encoding="utf-8")

    # Имитируем расхождение веток (diverged) между двумя ПК
    (other / "history.json").write_text('{"pc2": {}}\n', encoding="utf-8")
    _git(other, "add", "history.json")
    _git(other, "commit", "-m", "chore: коммит ПК 2")
    _git(other, "push", "origin", "master")

    history_path.write_text('{"pc1": {}}\n', encoding="utf-8")
    _git(repo, "add", "history.json")
    _git(repo, "commit", "-m", "chore: офлайн коммит ПК 1")

    div_res = pull_ff_only(repo, tracked_paths=[history_path])
    assert div_res.status == "diverged"
    # Локальный коммит не уничтожен
    assert "pc1" in history_path.read_text(encoding="utf-8")


def test_run_git_retries_transient_index_lock_and_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Кратковременный .git/index.lock от фонового сканера IDE не должен срывать автокоммит воркера."""
    import yt2rutube.git_sync as gs

    calls = {"count": 0}
    real_run = subprocess.run

    def flaky_run(cmd, *args, **kwargs):
        calls["count"] += 1
        if calls["count"] == 1:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=128,
                stdout="",
                stderr="fatal: Unable to create '.git/index.lock': File exists.",
            )
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="true\n", stderr="")

    monkeypatch.setattr(gs.subprocess, "run", flaky_run)
    monkeypatch.setattr(gs.time, "sleep", lambda _s: None, raising=False)

    proc = gs._run_git(tmp_path, ["rev-parse", "--is-inside-work-tree"])
    assert proc.returncode == 0
    assert calls["count"] == 2
    assert real_run is not None


def test_run_git_passes_create_no_window_on_win32(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import yt2rutube.git_sync as gs

    captured_kwargs: list[dict] = []

    def spy_run(cmd, *args, **kwargs):
        captured_kwargs.append(dict(kwargs))
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="true\n", stderr="")

    monkeypatch.setattr(gs.subprocess, "run", spy_run)
    monkeypatch.setattr(gs.sys, "platform", "win32")
    monkeypatch.setattr(gs.subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)

    gs._run_git(tmp_path, ["status"])
    assert captured_kwargs[-1].get("creationflags") == 0x08000000
    assert captured_kwargs[-1].get("stdin") == subprocess.DEVNULL

    monkeypatch.setattr(gs.sys, "platform", "linux")
    gs._run_git(tmp_path, ["status"])
    assert "creationflags" not in captured_kwargs[-1]

