from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
import ctypes
import errno
import os
import shutil
import stat
import sys

from .errors import UsageError, WTError
from . import git


EXCLUDED_COPY_PARTS = {".git", ".worktrees", ".workthreads"}
_DARWIN_CLONEFILE: Callable[[bytes, bytes, int], int] | None = None


@dataclass(frozen=True)
class CopyCounts:
    ignored: int = 0
    untracked: int = 0


@dataclass(frozen=True)
class CopySelection:
    files: dict[Path, str]
    exclude_paths: tuple[Path, ...] = ()

    @property
    def counts(self) -> CopyCounts:
        ignored = sum(1 for category in self.files.values() if category == "ignored")
        untracked = sum(1 for category in self.files.values() if category == "untracked")
        return CopyCounts(ignored=ignored, untracked=untracked)


def resolve_symlink_paths(
    raw_paths: Iterable[str],
    *,
    exclude_paths: Iterable[Path] = (),
) -> tuple[Path, ...]:
    normalized: list[Path] = []
    seen: set[Path] = set()
    exclude_set = frozenset(exclude_paths)

    for raw in raw_paths:
        cleaned = raw.strip()
        if not cleaned or cleaned.startswith(("/", "\\")):
            raise UsageError(
                f"defaults.symlinkLocal entries must be repo-relative paths: {raw!r}",
                hint="use a relative path such as '.local' or 'api/target'",
            )
        normalized_str = cleaned.replace("\\", "/").rstrip("/")
        if not normalized_str:
            raise UsageError(
                f"defaults.symlinkLocal entries must be repo-relative paths: {raw!r}",
                hint="use a relative path such as '.local' or 'api/target'",
            )
        path = Path(normalized_str)
        if path.is_absolute() or not path.parts or path == Path(".") or ".." in path.parts:
            raise UsageError(
                f"defaults.symlinkLocal entries must stay within the repository: {raw!r}",
                hint="use a relative path without '..' segments",
            )
        if not should_copy(path, exclude_paths=exclude_set):
            raise UsageError(
                f"cannot symlink reserved path in defaults.symlinkLocal: {raw!r}",
                hint="remove .git, .worktrees, .workthreads, or worktree paths from defaults.symlinkLocal",
            )
        if path not in seen:
            seen.add(path)
            normalized.append(path)

    selected_set = frozenset(normalized)
    return tuple(
        path
        for path in normalized
        if not any(parent in selected_set for parent in path.parents)
    )


def symlink_local_paths(
    main_root: Path,
    destination_root: Path,
    relative_paths: Iterable[Path],
    *,
    overwrite: bool,
) -> int:
    resolved_main = main_root.resolve()
    linked = 0
    needs_exclude: list[Path] = []

    for relative_path in relative_paths:
        source = resolved_main / relative_path
        if not source.exists():
            continue

        destination = destination_root / relative_path
        try:
            destination_mode = destination.lstat().st_mode
        except (FileNotFoundError, NotADirectoryError):
            pass
        else:
            if not overwrite:
                raise WTError(
                    f"destination already exists while symlinking local path: {destination}",
                    hint="pass --overwrite to replace existing files or remove the path from defaults.symlinkLocal",
                )
            if stat.S_ISDIR(destination_mode):
                shutil.rmtree(destination)
            else:
                destination.unlink()

        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.symlink_to(source, target_is_directory=source.is_dir())
        linked += 1

        # Directory-only .gitignore rules (e.g. `/.local/`) do not match symlinks.
        # Record an anchored exclude rule in .git/info/exclude so the new worktree stays clean.
        if (
            source.is_dir()
            and git.is_ignored(relative_path, resolved_main)
            and not git.is_ignored(relative_path, destination_root)
        ):
            needs_exclude.append(relative_path)

    if needs_exclude:
        git.ensure_info_exclude(resolved_main, needs_exclude)

    return linked


def select_local_files(
    source_root: Path,
    *,
    copy_ignored: bool,
    copy_untracked: bool,
    exclude_paths: Iterable[Path] = (),
    exclude_patterns: Iterable[str] = (),
) -> CopySelection:
    files: dict[Path, str] = {}
    # Built-in exclusions already cover their descendants. On Windows, keep explicit
    # paths because pathlib's case-insensitive matching can exclude additional paths.
    normalized_exclude_paths = tuple(
        path for path in exclude_paths if os.name == "nt" or should_copy(path)
    )
    if not (copy_ignored or copy_untracked):
        return CopySelection(files=files, exclude_paths=normalized_exclude_paths)

    git_exclude_paths = (
        Path(".worktrees"),
        Path(".workthreads"),
        *normalized_exclude_paths,
    )
    pattern_excluded = (
        git.files_matching_exclude_patterns(
            source_root,
            exclude_patterns,
            exclude_paths=git_exclude_paths,
        )
        if exclude_patterns
        else []
    )
    all_excluded = frozenset((*normalized_exclude_paths, *pattern_excluded))

    if copy_ignored:
        for path in git.ignored_files(source_root, exclude_paths=git_exclude_paths):
            if should_copy(path, exclude_paths=all_excluded):
                files[path] = "ignored"
    if copy_untracked:
        for path in git.untracked_files(source_root, exclude_paths=git_exclude_paths):
            if should_copy(path, exclude_paths=all_excluded) and path not in files:
                files[path] = "untracked"

    nested_pattern_excludes = _nested_excludes_for_selection(files, pattern_excluded)
    final_exclude_paths = (
        (*normalized_exclude_paths, *nested_pattern_excludes)
        if nested_pattern_excludes
        else normalized_exclude_paths
    )
    return CopySelection(files=files, exclude_paths=final_exclude_paths)


def _nested_excludes_for_selection(
    selected: dict[Path, str],
    pattern_excluded: list[Path],
) -> tuple[Path, ...]:
    if not selected or not pattern_excluded:
        return ()
    pattern_set = frozenset(pattern_excluded)
    nested: list[Path] = []
    for path in pattern_excluded:
        if any(parent in pattern_set for parent in path.parents):
            continue
        if any(parent in selected for parent in path.parents):
            nested.append(path)
    return tuple(nested)


def _is_path_excluded(path: Path, excluded: frozenset[Path] | set[Path]) -> bool:
    if not excluded:
        return False
    return path in excluded or any(parent in excluded for parent in path.parents)


def should_copy(path: Path, *, exclude_paths: Iterable[Path] = ()) -> bool:
    if any(part in EXCLUDED_COPY_PARTS for part in path.parts):
        return False
    if isinstance(exclude_paths, (frozenset, set)):
        return not _is_path_excluded(path, exclude_paths)
    return not any(
        path == excluded_path or path.is_relative_to(excluded_path)
        for excluded_path in exclude_paths
    )


def copy_selected_files(
    source_root: Path,
    destination_root: Path,
    selection: CopySelection,
    *,
    overwrite: bool,
    on_clone_fallback: Callable[[], None] | None = None,
) -> CopyCounts:
    fallback_reported = False

    def report_clone_fallback() -> None:
        nonlocal fallback_reported
        if fallback_reported:
            return
        fallback_reported = True
        if on_clone_fallback is not None:
            on_clone_fallback()

    counts = {"ignored": 0, "untracked": 0}
    prepared_parents: set[Path] | None = None if overwrite else set()
    exclude_set = frozenset(selection.exclude_paths)
    for relative_path, category in selection.files.items():
        copy_one(
            source_root / relative_path,
            destination_root / relative_path,
            overwrite=overwrite,
            relative_path=relative_path,
            exclude_paths=exclude_set,
            on_clone_fallback=report_clone_fallback,
            prepared_parents=prepared_parents,
        )
        counts[category] += 1
    return CopyCounts(ignored=counts["ignored"], untracked=counts["untracked"])


def copy_one(
    source: Path,
    destination: Path,
    *,
    overwrite: bool,
    relative_path: Path | None = None,
    exclude_paths: Iterable[Path] = (),
    on_clone_fallback: Callable[[], None] | None = None,
    prepared_parents: set[Path] | None = None,
) -> None:
    try:
        destination_mode = destination.lstat().st_mode
    except (FileNotFoundError, NotADirectoryError):
        pass
    else:
        if not overwrite:
            raise WTError(
                f"destination already exists while copying local file: {destination}",
                hint="pass --overwrite to replace existing copied files",
            )
        if stat.S_ISDIR(destination_mode):
            shutil.rmtree(destination)
        else:
            destination.unlink()

    parent = destination.parent
    if prepared_parents is None or parent not in prepared_parents:
        parent.mkdir(parents=True, exist_ok=True)
        if prepared_parents is not None:
            prepared_parents.add(parent)
    source_mode = source.lstat().st_mode
    if stat.S_ISLNK(source_mode):
        destination.symlink_to(source.readlink())
    elif stat.S_ISDIR(source_mode):
        exclude_set = (
            exclude_paths
            if isinstance(exclude_paths, frozenset)
            else frozenset(exclude_paths)
        )
        copy_tree(
            source,
            destination,
            relative_path=relative_path,
            exclude_paths=exclude_set,
            on_clone_fallback=on_clone_fallback,
        )
    else:
        copy_file(source, destination, on_clone_fallback=on_clone_fallback)


def _find_blocked_directories(
    source: Path,
    relative_path: Path | None,
    exclude_paths: frozenset[Path],
) -> set[str]:
    """Return directory paths under source that contain an excluded entry.

    Directories absent from the returned set contain no built-in safety names
    or explicit exclusions and can be cloned wholesale on macOS.
    """
    blocked: set[str] = set()
    source_str = str(source)
    exclude_abs: set[str] = set()
    for excluded in exclude_paths:
        if relative_path is None:
            rel_tail = excluded
        elif excluded == relative_path:
            blocked.add(source_str)
            continue
        elif excluded.is_relative_to(relative_path):
            rel_tail = excluded.relative_to(relative_path)
        else:
            continue
        if rel_tail.parts:
            exclude_abs.add(os.path.join(source_str, *rel_tail.parts))
        else:
            blocked.add(source_str)

    stack: list[tuple[str, tuple[str, ...]]] = [(source_str, ())]
    while stack:
        current_dir, ancestors = stack.pop()
        next_ancestors = (*ancestors, current_dir)
        try:
            with os.scandir(current_dir) as entries:
                for entry in entries:
                    name = entry.name
                    if name in EXCLUDED_COPY_PARTS or (exclude_abs and entry.path in exclude_abs):
                        blocked.update(next_ancestors)
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        stack.append((entry.path, next_ancestors))
        except OSError:
            blocked.update(next_ancestors)
    return blocked


def copy_tree(
    source: Path,
    destination: Path,
    *,
    relative_path: Path | None = None,
    exclude_paths: frozenset[Path] | Iterable[Path] = (),
    on_clone_fallback: Callable[[], None] | None = None,
    blocked_dirs: set[str] | None = None,
    allow_dir_clone: bool = True,
) -> None:
    exclude_set = (
        exclude_paths
        if isinstance(exclude_paths, frozenset)
        else frozenset(exclude_paths)
    )
    can_dir_clone = allow_dir_clone and sys.platform == "darwin"
    if can_dir_clone and blocked_dirs is None:
        blocked_dirs = _find_blocked_directories(source, relative_path, exclude_set)

    if can_dir_clone and blocked_dirs is not None and str(source) not in blocked_dirs:
        if try_clone_directory(source, destination):
            return
        can_dir_clone = False

    destination.mkdir()
    with os.scandir(source) as entries:
        for entry in entries:
            name = entry.name
            if name in EXCLUDED_COPY_PARTS:
                continue
            child_relative_path = (
                relative_path / name
                if relative_path is not None
                else Path(name)
            )
            if exclude_set and _is_path_excluded(child_relative_path, exclude_set):
                continue
            child_source = Path(entry.path)
            child_destination = destination / name
            if entry.is_symlink():
                child_destination.symlink_to(os.readlink(entry.path))
            elif entry.is_dir(follow_symlinks=False):
                copy_tree(
                    child_source,
                    child_destination,
                    relative_path=child_relative_path,
                    exclude_paths=exclude_set,
                    on_clone_fallback=on_clone_fallback,
                    blocked_dirs=blocked_dirs,
                    allow_dir_clone=can_dir_clone,
                )
            else:
                copy_file(child_source, child_destination, on_clone_fallback=on_clone_fallback)
    shutil.copystat(source, destination, follow_symlinks=False)


def copy_file(
    source: Path,
    destination: Path,
    *,
    on_clone_fallback: Callable[[], None] | None = None,
) -> None:
    if try_clone_file(source, destination):
        return
    if on_clone_fallback is not None:
        on_clone_fallback()
    shutil.copy2(source, destination)


def try_clone_directory(source: Path, destination: Path) -> bool:
    if sys.platform != "darwin":
        return False
    try:
        clone_directory_darwin(source, destination)
        return True
    except AttributeError:
        remove_partial_clone(destination)
    except OSError as error:
        if error.errno != errno.EEXIST:
            remove_partial_clone(destination)
    return False


def clone_directory_darwin(source: Path, destination: Path) -> None:
    result = darwin_clonefile()(os.fsencode(source), os.fsencode(destination), 0)
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), str(destination))
    shutil.copystat(source, destination, follow_symlinks=False)


def try_clone_file(source: Path, destination: Path) -> bool:
    try:
        if sys.platform == "darwin":
            clone_file_darwin(source, destination)
            return True
        if sys.platform.startswith("linux"):
            clone_file_linux(source, destination)
            return True
    except AttributeError:
        remove_partial_clone(destination)
    except OSError as error:
        if error.errno != errno.EEXIST:
            remove_partial_clone(destination)
    return False


def clone_file_darwin(source: Path, destination: Path) -> None:
    result = darwin_clonefile()(os.fsencode(source), os.fsencode(destination), 0)
    if result != 0:
        error_number = ctypes.get_errno()
        raise OSError(error_number, os.strerror(error_number), str(destination))
    # clonefile already preserves regular-file metadata, except that it clears set-ID bits.
    mode = source.lstat().st_mode
    if not stat.S_ISREG(mode) or mode & (stat.S_ISUID | stat.S_ISGID):
        shutil.copystat(source, destination, follow_symlinks=False)


def darwin_clonefile() -> Callable[[bytes, bytes, int], int]:
    global _DARWIN_CLONEFILE
    if _DARWIN_CLONEFILE is None:
        libc = ctypes.CDLL("libc.dylib", use_errno=True)
        clonefile = libc.clonefile
        clonefile.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint32]
        clonefile.restype = ctypes.c_int
        _DARWIN_CLONEFILE = clonefile
    return _DARWIN_CLONEFILE


def clone_file_linux(source: Path, destination: Path) -> None:
    import fcntl

    ficlone = 0x40049409
    mode = stat.S_IMODE(source.stat().st_mode)
    with source.open("rb") as source_file:
        destination_fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
        try:
            fcntl.ioctl(destination_fd, ficlone, source_file.fileno())
        finally:
            os.close(destination_fd)
    shutil.copystat(source, destination, follow_symlinks=False)


def remove_partial_clone(destination: Path) -> None:
    try:
        destination.unlink()
    except FileNotFoundError:
        return
    except IsADirectoryError:
        return
    except OSError as error:
        if error.errno != errno.ENOENT:
            raise
