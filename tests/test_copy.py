from __future__ import annotations

import os
from pathlib import Path
import stat
import sys

import pytest

from conftest import init_repo, run_git
from workthreads import copy as copy_module
from workthreads.copy import (
    CopySelection,
    copy_one,
    copy_selected_files,
    resolve_symlink_paths,
    select_local_files,
    symlink_local_paths,
)
from workthreads.errors import UsageError, WTError


def test_select_and_copy_ignored_and_untracked_files(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".env.local\n", encoding="utf-8")
    run_git(["add", ".gitignore"], cwd=repo)
    run_git(["commit", "-m", "ignore local env"], cwd=repo)

    (repo / ".env.local").write_text("SECRET=value\n", encoding="utf-8")
    (repo / "notes.txt").write_text("scratch\n", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()

    selection = select_local_files(repo, copy_ignored=True, copy_untracked=True)
    counts = copy_selected_files(repo, destination, selection, overwrite=False)

    assert selection.files[Path(".env.local")] == "ignored"
    assert selection.files[Path("notes.txt")] == "untracked"
    assert counts.ignored == 1
    assert counts.untracked == 1
    assert (destination / ".env.local").read_text(encoding="utf-8") == "SECRET=value\n"
    assert (destination / "notes.txt").read_text(encoding="utf-8") == "scratch\n"


def test_copy_exclude_patterns_support_negation_and_root_anchoring(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / "tmp").mkdir()
    (repo / "tmp" / "root.txt").write_text("exclude\n", encoding="utf-8")
    (repo / "nested" / "tmp").mkdir(parents=True)
    (repo / "nested" / "tmp" / "nested.txt").write_text("keep\n", encoding="utf-8")
    (repo / "nested" / "deep" / "drop.generated").parent.mkdir(parents=True)
    (repo / "nested" / "deep" / "drop.generated").write_text("exclude\n", encoding="utf-8")
    (repo / "debug.copyexclude").write_text("exclude\n", encoding="utf-8")
    (repo / "important.copyexclude").write_text("keep\n", encoding="utf-8")

    selection = select_local_files(
        repo,
        copy_ignored=False,
        copy_untracked=True,
        exclude_patterns=(
            "/tmp/",
            "nested/**/drop.generated",
            "*.copyexclude",
            "!important.copyexclude",
        ),
    )

    assert selection.files == {
        Path("important.copyexclude"): "untracked",
        Path("nested/tmp/nested.txt"): "untracked",
    }


def test_select_local_files_skips_default_worktrees_directory(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".env.local\n.worktrees/\n", encoding="utf-8")
    run_git(["add", ".gitignore"], cwd=repo)
    run_git(["commit", "-m", "ignore local files"], cwd=repo)

    (repo / ".env.local").write_text("SECRET=value\n", encoding="utf-8")
    nested_worktree = repo / ".worktrees" / "feature-demo"
    nested_worktree.mkdir(parents=True)
    (nested_worktree / "local-cache.txt").write_text("large local cache\n", encoding="utf-8")
    destination = tmp_path / "destination"
    destination.mkdir()

    selection = select_local_files(
        repo,
        copy_ignored=True,
        copy_untracked=True,
        exclude_paths=(Path(".worktrees"), Path(".worktrees/feature-demo")),
        exclude_patterns=("!.worktrees/",),
    )
    counts = copy_selected_files(repo, destination, selection, overwrite=False)

    if os.name != "nt":
        assert selection.exclude_paths == ()
    assert selection.files == {Path(".env.local"): "ignored"}
    assert counts.ignored == 1
    assert counts.untracked == 0
    assert (destination / ".env.local").exists()
    assert not (destination / ".worktrees").exists()


def test_copy_tree_skips_excluded_children(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    (source / "keep.txt").write_text("keep\n", encoding="utf-8")
    (source / ".git").mkdir()
    (source / ".git" / "config").write_text("private git data\n", encoding="utf-8")
    (source / ".worktrees" / "feature").mkdir(parents=True)
    (source / ".worktrees" / "feature" / "cache.txt").write_text("cache\n", encoding="utf-8")
    (source / ".workthreads").mkdir()
    (source / ".workthreads" / "cache.txt").write_text("cache\n", encoding="utf-8")

    copy_one(source, destination, overwrite=False)

    assert (destination / "keep.txt").read_text(encoding="utf-8") == "keep\n"
    assert not (destination / ".git").exists()
    assert not (destination / ".worktrees").exists()
    assert not (destination / ".workthreads").exists()


def test_selection_exclude_paths_apply_during_recursive_copy(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    (source / ".local").mkdir()
    (source / ".local" / "config.json").write_text("{}\n", encoding="utf-8")
    configured_worktrees = source / ".local" / "worktrees" / "feature-demo"
    configured_worktrees.mkdir(parents=True)
    (configured_worktrees / "cache.txt").write_text("cache\n", encoding="utf-8")
    destination.mkdir()

    selection = CopySelection(
        files={Path(".local"): "ignored"},
        exclude_paths=(Path(".local/worktrees"),),
    )
    counts = copy_selected_files(source, destination, selection, overwrite=False)

    assert counts.ignored == 1
    assert (destination / ".local" / "config.json").exists()
    assert not (destination / ".local" / "worktrees").exists()


def test_copy_selected_files_preserves_destination_git_file(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "destination"
    source.mkdir()
    nested = source / "scratch"
    nested.mkdir()
    (nested / "keep.txt").write_text("keep\n", encoding="utf-8")
    (nested / ".git").mkdir()
    (nested / ".git" / "config").write_text("private git data\n", encoding="utf-8")
    destination.mkdir()
    (destination / ".git").write_text("gitdir: existing-worktree\n", encoding="utf-8")

    selection = CopySelection(files={Path("scratch"): "untracked"})
    counts = copy_selected_files(source, destination, selection, overwrite=False)

    assert counts.untracked == 1
    assert (destination / ".git").read_text(encoding="utf-8") == "gitdir: existing-worktree\n"
    assert (destination / "scratch" / "keep.txt").exists()
    assert not (destination / "scratch" / ".git").exists()


def test_copy_one_uses_clone_fast_path_when_available(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    source.write_text("source\n", encoding="utf-8")
    calls: list[tuple[Path, Path]] = []

    def fake_clone(clone_source: Path, clone_destination: Path) -> bool:
        calls.append((clone_source, clone_destination))
        clone_destination.write_text("cloned\n", encoding="utf-8")
        return True

    monkeypatch.setattr(copy_module, "try_clone_file", fake_clone)

    copy_one(source, destination, overwrite=False)

    assert calls == [(source, destination)]
    assert destination.read_text(encoding="utf-8") == "cloned\n"


def test_copy_one_falls_back_when_clone_is_unavailable(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    source.write_text("source\n", encoding="utf-8")
    monkeypatch.setattr(copy_module, "try_clone_file", lambda _source, _destination: False)

    copy_one(source, destination, overwrite=False)

    assert destination.read_text(encoding="utf-8") == "source\n"


def test_copy_one_does_not_follow_destination_symlink_on_overwrite(tmp_path: Path) -> None:
    source = tmp_path / "new.txt"
    source.write_text("replacement", encoding="utf-8")
    target = tmp_path / "original.txt"
    target.write_text("keep", encoding="utf-8")
    destination = tmp_path / "destination.txt"
    destination.symlink_to(target)

    with pytest.raises(WTError, match="destination already exists"):
        copy_one(source, destination, overwrite=False)
    assert destination.is_symlink()

    copy_one(source, destination, overwrite=True)
    assert not destination.is_symlink()
    assert destination.read_text(encoding="utf-8") == "replacement"
    assert target.read_text(encoding="utf-8") == "keep"


@pytest.mark.skipif(sys.platform != "darwin", reason="uses Darwin clonefile")
@pytest.mark.parametrize("mode", [0o751, 0o4751])
def test_darwin_clone_keeps_permissions_and_timestamps(tmp_path: Path, mode: int) -> None:
    source = tmp_path / "source.txt"
    source.write_text("original", encoding="utf-8")
    source.chmod(mode)
    os.utime(source, ns=(1714000000234567890, 1725000000123456789))
    original = source.stat()
    destination = tmp_path / "clone.txt"

    if not copy_module.try_clone_file(source, destination):
        pytest.skip("test filesystem does not support Darwin clones")

    cloned = destination.stat()
    assert stat.S_IMODE(cloned.st_mode) == stat.S_IMODE(original.st_mode)
    assert cloned.st_atime_ns == original.st_atime_ns
    assert cloned.st_mtime_ns == original.st_mtime_ns
    destination.write_text("changed", encoding="utf-8")
    assert source.read_text(encoding="utf-8") == "original"


def test_select_and_copy_handles_ignored_directories_nested_gitignore_and_mixed_dirs(
    tmp_path: Path,
) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(
        "cache/\nonly_ign/*.ign\nmixed/*.ign\ntracked_ign/\n",
        encoding="utf-8",
    )
    (repo / "tracked_ign").mkdir()
    (repo / "tracked_ign" / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    run_git(["add", ".gitignore"], cwd=repo)
    run_git(["add", "-f", "tracked_ign/tracked.txt"], cwd=repo)
    run_git(["commit", "-m", "configure ignore patterns"], cwd=repo)

    (repo / "cache" / "sub").mkdir(parents=True)
    (repo / "cache" / "sub" / "data.bin").write_text("cached\n", encoding="utf-8")
    (repo / "only_ign").mkdir()
    (repo / "only_ign" / "a.ign").write_text("ignored\n", encoding="utf-8")
    (repo / "self_ign" / "nested").mkdir(parents=True)
    (repo / "self_ign" / ".gitignore").write_text("*\n", encoding="utf-8")
    (repo / "self_ign" / "nested" / "item.bin").write_text("self-ignored\n", encoding="utf-8")
    (repo / "tracked_ign" / "local.txt").write_text("local-only\n", encoding="utf-8")
    (repo / "mixed").mkdir()
    (repo / "mixed" / "a.ign").write_text("mixed-ignored\n", encoding="utf-8")
    (repo / "mixed" / "b.txt").write_text("mixed-untracked\n", encoding="utf-8")

    ignored_only = select_local_files(repo, copy_ignored=True, copy_untracked=False)
    assert Path("cache") in ignored_only.files
    assert Path("only_ign") not in ignored_only.files
    assert Path("self_ign") not in ignored_only.files
    assert Path("tracked_ign") not in ignored_only.files
    assert Path("mixed/b.txt") not in ignored_only.files

    dest_ignored = tmp_path / "dest-ignored"
    (dest_ignored / "tracked_ign").mkdir(parents=True)
    (dest_ignored / "tracked_ign" / "tracked.txt").write_text("tracked\n", encoding="utf-8")
    copy_selected_files(repo, dest_ignored, ignored_only, overwrite=False)

    assert (dest_ignored / "cache" / "sub" / "data.bin").read_text(encoding="utf-8") == "cached\n"
    assert (dest_ignored / "only_ign" / "a.ign").read_text(encoding="utf-8") == "ignored\n"
    assert (dest_ignored / "self_ign" / "nested" / "item.bin").read_text(encoding="utf-8") == "self-ignored\n"
    assert (dest_ignored / "tracked_ign" / "tracked.txt").read_text(encoding="utf-8") == "tracked\n"
    assert (dest_ignored / "tracked_ign" / "local.txt").read_text(encoding="utf-8") == "local-only\n"
    assert (dest_ignored / "mixed" / "a.ign").read_text(encoding="utf-8") == "mixed-ignored\n"
    assert not (dest_ignored / "mixed" / "b.txt").exists()

    untracked_only = select_local_files(repo, copy_ignored=False, copy_untracked=True)
    assert untracked_only.files == {Path("mixed/b.txt"): "untracked"}


def test_copy_exclude_filters_nested_paths_inside_ignored_directories(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text(".local/\nall_dropped/\n", encoding="utf-8")
    run_git(["add", ".gitignore"], cwd=repo)
    run_git(["commit", "-m", "ignore local dirs"], cwd=repo)

    (repo / ".local" / "fit-check").mkdir(parents=True)
    (repo / ".local" / "fit-check" / "big.json").write_text("skip\n", encoding="utf-8")
    (repo / ".local" / "logs").mkdir(parents=True)
    (repo / ".local" / "logs" / "debug.log").write_text("skip\n", encoding="utf-8")
    (repo / ".local" / "logs" / "important.log").write_text("keep\n", encoding="utf-8")
    (repo / ".local" / "notes").mkdir(parents=True)
    (repo / ".local" / "notes" / "memo.txt").write_text("memo\n", encoding="utf-8")
    (repo / ".local" / "config.json").write_text("{}\n", encoding="utf-8")
    (repo / "all_dropped" / "sub").mkdir(parents=True)
    (repo / "all_dropped" / "sub" / "drop.log").write_text("skip\n", encoding="utf-8")

    selection = select_local_files(
        repo,
        copy_ignored=True,
        copy_untracked=True,
        exclude_patterns=(".local/fit-check/", "*.log", "!important.log"),
    )
    destination = tmp_path / "destination"
    destination.mkdir()
    copy_selected_files(repo, destination, selection, overwrite=False)

    assert (destination / ".local" / "config.json").read_text(encoding="utf-8") == "{}\n"
    assert (destination / ".local" / "notes" / "memo.txt").read_text(encoding="utf-8") == "memo\n"
    assert (destination / ".local" / "logs" / "important.log").read_text(encoding="utf-8") == "keep\n"
    assert not (destination / ".local" / "fit-check").exists()
    assert not (destination / ".local" / "logs" / "debug.log").exists()
    assert not (destination / "all_dropped").exists()


def test_select_and_copy_preserves_non_ascii_paths(tmp_path: Path) -> None:
    repo = init_repo(tmp_path / "repo")
    (repo / ".gitignore").write_text("本地/\n", encoding="utf-8")
    run_git(["add", ".gitignore"], cwd=repo)
    run_git(["commit", "-m", "ignore non-ascii dir"], cwd=repo)

    (repo / "本地").mkdir()
    (repo / "本地" / "配置.json").write_text('{"ok": true}\n', encoding="utf-8")
    (repo / "草稿.txt").write_text("hello\n", encoding="utf-8")

    selection = select_local_files(repo, copy_ignored=True, copy_untracked=True)
    destination = tmp_path / "destination"
    destination.mkdir()
    copy_selected_files(repo, destination, selection, overwrite=False)

    assert (destination / "本地" / "配置.json").read_text(encoding="utf-8") == '{"ok": true}\n'
    assert (destination / "草稿.txt").read_text(encoding="utf-8") == "hello\n"


def test_copy_tree_clones_clean_subdirectories_and_skips_nested_safety_dirs(
    tmp_path: Path,
    monkeypatch,
) -> None:
    source = tmp_path / "source"
    (source / "clean_dir").mkdir(parents=True)
    (source / "clean_dir" / "item.txt").write_text("clean\n", encoding="utf-8")
    (source / "nested_repo" / ".git").mkdir(parents=True)
    (source / "nested_repo" / ".git" / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    (source / "nested_repo" / "code.py").write_text("print(1)\n", encoding="utf-8")
    (source / "link.txt").symlink_to("clean_dir/item.txt")

    cloned_dirs: list[Path] = []

    def fake_clone_dir(clone_source: Path, clone_destination: Path) -> bool:
        cloned_dirs.append(clone_source)
        clone_destination.mkdir()
        (clone_destination / "item.txt").write_text("cloned-dir\n", encoding="utf-8")
        return True

    monkeypatch.setattr(copy_module.sys, "platform", "darwin")
    monkeypatch.setattr(copy_module, "try_clone_directory", fake_clone_dir)

    destination = tmp_path / "destination"
    copy_one(source, destination, overwrite=False)

    assert cloned_dirs == [source / "clean_dir"]
    assert (destination / "clean_dir" / "item.txt").read_text(encoding="utf-8") == "cloned-dir\n"
    assert (destination / "nested_repo" / "code.py").read_text(encoding="utf-8") == "print(1)\n"
    assert not (destination / "nested_repo" / ".git").exists()
    assert (destination / "link.txt").is_symlink()
    assert os.readlink(destination / "link.txt") == "clean_dir/item.txt"

    fallback_destination = tmp_path / "fallback"
    monkeypatch.setattr(copy_module, "try_clone_directory", lambda _s, _d: False)
    copy_one(source / "clean_dir", fallback_destination, overwrite=False)
    assert (fallback_destination / "item.txt").read_text(encoding="utf-8") == "clean\n"


@pytest.mark.skipif(sys.platform != "darwin", reason="uses Darwin clonefile")
def test_darwin_directory_clone_preserves_symlinks_metadata_and_cow(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "sub").mkdir(parents=True)
    (source / "sub" / "file.txt").write_text("original", encoding="utf-8")
    (source / "link_file").symlink_to("sub/file.txt")
    (source / "link_dir").symlink_to("sub")
    (source / "link_broken").symlink_to("/nonexistent/target")
    source.chmod(0o751)
    os.utime(source, ns=(1714000000234567890, 1725000000123456789))
    original = source.stat()

    destination = tmp_path / "cloned"
    if not copy_module.try_clone_directory(source, destination):
        pytest.skip("test filesystem does not support Darwin clones")

    cloned = destination.stat()
    assert stat.S_IMODE(cloned.st_mode) == stat.S_IMODE(original.st_mode)
    assert cloned.st_mtime_ns == original.st_mtime_ns
    assert (destination / "link_file").is_symlink()
    assert os.readlink(destination / "link_file") == "sub/file.txt"
    assert (destination / "link_dir").is_symlink()
    assert os.readlink(destination / "link_dir") == "sub"
    assert (destination / "link_broken").is_symlink()
    assert os.readlink(destination / "link_broken") == "/nonexistent/target"
    (destination / "sub" / "file.txt").write_text("changed", encoding="utf-8")
    assert (source / "sub" / "file.txt").read_text(encoding="utf-8") == "original"


def test_resolve_symlink_paths_normalizes_deduplicates_and_rejects_invalid() -> None:
    resolved = resolve_symlink_paths(
        [".local/notes/", "./.local/", ".env", ".local"],
        exclude_paths=(Path("threads"),),
    )
    assert resolved == (Path(".local"), Path(".env"))

    for invalid in ("", ".", "/", "/.local", "../escape", "a/../b", ".git", ".worktrees", "threads/sub"):
        with pytest.raises(UsageError):
            resolve_symlink_paths([invalid], exclude_paths=(Path("threads"),))


def test_symlink_local_paths_skips_missing_and_enforces_overwrite(tmp_path: Path) -> None:
    main_root = tmp_path / "main"
    destination = tmp_path / "worktree"
    (main_root / "nested").mkdir(parents=True)
    (main_root / "nested" / "config.json").write_text('{"v": 1}\n', encoding="utf-8")
    (destination / "nested").mkdir(parents=True)
    (destination / "nested" / "config.json").write_text("existing\n", encoding="utf-8")

    linked_missing = symlink_local_paths(
        main_root,
        destination,
        (Path("does-not-exist"),),
        overwrite=False,
    )
    assert linked_missing == 0
    assert not (destination / "does-not-exist").exists()

    with pytest.raises(WTError, match="destination already exists while symlinking"):
        symlink_local_paths(main_root, destination, (Path("nested/config.json"),), overwrite=False)

    linked = symlink_local_paths(main_root, destination, (Path("nested/config.json"),), overwrite=True)
    assert linked == 1
    link_path = destination / "nested" / "config.json"
    assert link_path.is_symlink()
    assert link_path.resolve() == (main_root / "nested" / "config.json").resolve()
    assert (main_root / "nested" / "config.json").read_text(encoding="utf-8") == '{"v": 1}\n'
