from __future__ import annotations

import errno
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys

import pytest

from conftest import init_repo, run_git
from workthreads import git
from workthreads.errors import WTError


@pytest.mark.skipif(os.name != "posix", reason="fast rename removal is POSIX-only")
def test_fast_remove_stages_privately_preserves_prunable_and_cleans_readonly(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = init_repo(tmp_path / "repo")
    stale = tmp_path / "threads" / "stale"
    run_git(["worktree", "add", "-b", "feature/stale", str(stale), "HEAD"], cwd=repo)
    shutil.rmtree(stale)

    target = tmp_path / "threads" / "fast"
    run_git(["worktree", "add", "-b", "feature/fast", str(target), "HEAD"], cwd=repo)
    (target / ".env").write_text("SECRET=1\n", encoding="utf-8")
    readonly_dir = target / "ro-dir"
    readonly_dir.mkdir()
    readonly_file = readonly_dir / "locked.txt"
    readonly_file.write_text("readonly\n", encoding="utf-8")
    readonly_file.chmod(0o444)
    readonly_dir.chmod(0o555)

    staged_calls: list[tuple[Path, Path]] = []

    def run_reaper_sync(trash_dir: Path, *, temp_root: Path) -> None:
        staged_calls.append((trash_dir, temp_root))
        assert stat.S_IMODE(trash_dir.stat().st_mode) == 0o700
        assert (trash_dir / "worktree" / ".env").exists()
        subprocess.run(
            [sys.executable, "-c", git._BACKGROUND_RMTREE_SCRIPT, str(trash_dir)],
            cwd=str(temp_root),
            check=True,
        )

    monkeypatch.setattr(git, "_spawn_background_rmtree", run_reaper_sync)

    git.remove_worktree(target, repo, force=True)

    assert not target.exists()
    assert len(staged_calls) == 1
    trash_dir, _ = staged_calls[0]
    assert not trash_dir.exists()

    remaining_branches = {wt.branch for wt in git.list_worktrees(repo)}
    assert "feature/fast" not in remaining_branches
    assert "feature/stale" in remaining_branches


def test_remove_worktree_preserves_locked_worktree_refusal(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    target = tmp_path / "threads" / "locked"
    run_git(["worktree", "add", "-b", "feature/locked", str(target), "HEAD"], cwd=repo)
    run_git(["worktree", "lock", str(target)], cwd=repo)

    with pytest.raises(WTError):
        git.remove_worktree(target, repo, force=True)

    assert target.exists()
    assert any(wt.branch == "feature/locked" for wt in git.list_worktrees(repo))


def test_remove_worktree_falls_back_when_cross_device_or_rename_fails(
    tmp_path: Path,
    monkeypatch,
) -> None:
    repo = init_repo(tmp_path / "repo")

    first = tmp_path / "threads" / "no-temp"
    run_git(["worktree", "add", "-b", "feature/no-temp", str(first), "HEAD"], cwd=repo)
    monkeypatch.setattr(git, "_same_volume_temp_dir", lambda _path: None)

    git.remove_worktree(first, repo, force=True)
    assert not first.exists()
    assert all(wt.branch != "feature/no-temp" for wt in git.list_worktrees(repo))

    if os.name == "posix":
        second = tmp_path / "threads" / "exdev"
        run_git(["worktree", "add", "-b", "feature/exdev", str(second), "HEAD"], cwd=repo)
        isolated_tmp = tmp_path / "isolated-tmp"
        isolated_tmp.mkdir()
        monkeypatch.setattr(git, "_same_volume_temp_dir", lambda _path: isolated_tmp)

        def fail_rename(_src, _dst):
            raise OSError(errno.EXDEV, "Invalid cross-device link")

        monkeypatch.setattr(git.os, "rename", fail_rename)

        git.remove_worktree(second, repo, force=True)
        assert not second.exists()
        assert list(isolated_tmp.iterdir()) == []
        assert all(wt.branch != "feature/exdev" for wt in git.list_worktrees(repo))


def test_remove_worktree_refuses_dirty_worktree_without_force(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    target = tmp_path / "threads" / "dirty"
    run_git(["worktree", "add", "-b", "feature/dirty", str(target), "HEAD"], cwd=repo)
    (target / "untracked.txt").write_text("dirty\n", encoding="utf-8")

    with pytest.raises(WTError):
        git.remove_worktree(target, repo, force=False)

    assert target.exists()
    assert (target / "untracked.txt").exists()
