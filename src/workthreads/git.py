from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
import os
import shutil
import stat
import subprocess
import sys
import tempfile

from .errors import WTError, UsageError


@dataclass(frozen=True)
class CommandResult:
    args: list[str]
    returncode: int
    stdout: str
    stderr: str


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str | None = None
    branch: str | None = None
    detached: bool = False
    bare: bool = False
    prunable_reason: str | None = None

    @property
    def name(self) -> str:
        if self.branch:
            return self.branch.rsplit("/", 1)[-1]
        return self.path.name

    @property
    def is_prunable(self) -> bool:
        return self.prunable_reason is not None


@dataclass(frozen=True)
class RepoContext:
    current_root: Path
    main_root: Path
    worktrees: list[Worktree]

    @property
    def current_worktree(self) -> Worktree:
        current = self.current_root.resolve()
        for worktree in self.worktrees:
            if worktree.path.resolve() == current:
                return worktree
        return Worktree(path=current)

    @property
    def main_worktree(self) -> Worktree:
        return self.worktrees[0]

    @property
    def in_linked_worktree(self) -> bool:
        return self.current_root.resolve() != self.main_root.resolve()


def run_command(
    args: list[str],
    *,
    cwd: Path | str | None = None,
    env: dict[str, str] | None = None,
    check: bool = True,
    input_text: str | None = None,
) -> CommandResult:
    merged_env = os.environ.copy()
    if env:
        merged_env.update(env)

    command = " ".join(args)
    try:
        completed = subprocess.run(
            args,
            cwd=str(cwd) if cwd is not None else None,
            env=merged_env,
            input=input_text,
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as error:
        raise WTError(f"failed to run command: {command}", details=str(error)) from error

    result = CommandResult(
        args=args,
        returncode=completed.returncode,
        stdout=completed.stdout,
        stderr=completed.stderr,
    )
    if check and result.returncode != 0:
        raise WTError(
            f"command failed: {command}",
            details=(result.stderr or result.stdout).strip() or None,
        )
    return result


def run_git(
    args: list[str],
    *,
    cwd: Path | str | None = None,
    check: bool = True,
    input_text: str | None = None,
) -> CommandResult:
    return run_command(["git", *args], cwd=cwd, check=check, input_text=input_text)


def require_repo(cwd: Path | str | None = None) -> RepoContext:
    root_result = run_git(["rev-parse", "--show-toplevel"], cwd=cwd, check=False)
    if root_result.returncode != 0:
        raise UsageError(
            "not inside a git repository",
            hint="run wt inside a git repository",
            details=root_result.stderr.strip() or None,
        )

    current_root = Path(root_result.stdout.strip()).resolve()
    worktrees = list_worktrees(current_root)
    if not worktrees:
        raise WTError("git did not return any worktrees")

    return RepoContext(
        current_root=current_root,
        main_root=worktrees[0].path.resolve(),
        worktrees=worktrees,
    )


def try_repo(cwd: Path | str | None = None) -> RepoContext | None:
    try:
        return require_repo(cwd)
    except UsageError:
        return None


def list_worktrees(cwd: Path | str | None = None) -> list[Worktree]:
    result = run_git(["worktree", "list", "--porcelain"], cwd=cwd)
    return parse_worktree_porcelain(result.stdout)


def parse_worktree_porcelain(output: str) -> list[Worktree]:
    worktrees: list[Worktree] = []
    current: dict[str, object] = {}

    def flush() -> None:
        nonlocal current
        if "path" not in current:
            current = {}
            return
        worktrees.append(
            Worktree(
                path=Path(str(current["path"])).resolve(),
                head=current.get("head") if isinstance(current.get("head"), str) else None,
                branch=current.get("branch") if isinstance(current.get("branch"), str) else None,
                detached=bool(current.get("detached", False)),
                bare=bool(current.get("bare", False)),
                prunable_reason=(
                    current.get("prunable_reason")
                    if isinstance(current.get("prunable_reason"), str)
                    else None
                ),
            )
        )
        current = {}

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            flush()
            continue
        if line.startswith("worktree "):
            if current:
                flush()
            current["path"] = line.removeprefix("worktree ")
        elif line.startswith("HEAD "):
            current["head"] = line.removeprefix("HEAD ")
        elif line.startswith("branch "):
            branch_ref = line.removeprefix("branch ")
            current["branch"] = branch_ref.removeprefix("refs/heads/")
        elif line == "detached":
            current["detached"] = True
        elif line == "bare":
            current["bare"] = True
        elif line == "prunable":
            current["prunable_reason"] = ""
        elif line.startswith("prunable "):
            current["prunable_reason"] = line.removeprefix("prunable ")
    if current:
        flush()
    return worktrees


def is_worktree_available(worktree: Worktree) -> bool:
    return not worktree.is_prunable and worktree.path.is_dir()


def branch_exists(branch: str, cwd: Path | str) -> bool:
    result = run_git(["show-ref", "--verify", "--quiet", f"refs/heads/{branch}"], cwd=cwd, check=False)
    return result.returncode == 0


def ref_exists(ref: str, cwd: Path | str) -> bool:
    result = run_git(["rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}"], cwd=cwd, check=False)
    return result.returncode == 0


def infer_default_base(cwd: Path | str) -> str:
    for candidate in ("origin/main", "origin/master", "main", "master", "HEAD"):
        if ref_exists(candidate, cwd):
            return candidate
    raise UsageError("could not infer a base ref", hint="pass --base <ref>")


def remotes(cwd: Path | str) -> list[str]:
    result = run_git(["remote"], cwd=cwd, check=False)
    if result.returncode != 0:
        return []
    return [line.strip() for line in result.stdout.splitlines() if line.strip()]


def remote_for_base(base: str, cwd: Path | str) -> str | None:
    if "/" not in base:
        return None
    candidate = base.split("/", 1)[0]
    return candidate if candidate in remotes(cwd) else None


def status_porcelain(cwd: Path | str) -> str:
    return run_git(["status", "--porcelain"], cwd=cwd).stdout


def is_dirty(cwd: Path | str) -> bool:
    return bool(status_porcelain(cwd).strip())


def current_branch(cwd: Path | str) -> str | None:
    result = run_git(["branch", "--show-current"], cwd=cwd, check=False)
    branch = result.stdout.strip()
    return branch or None


def common_dir(cwd: Path | str) -> Path:
    result = run_git(["rev-parse", "--git-common-dir"], cwd=cwd)
    path = Path(result.stdout.strip())
    if not path.is_absolute():
        path = Path(cwd) / path
    return path.resolve()


def add_worktree(branch: str, path: Path, base: str, cwd: Path | str) -> None:
    run_git(["worktree", "add", "-b", branch, str(path), base], cwd=cwd)


_BACKGROUND_RMTREE_SCRIPT = """
import os, shutil, stat, sys

def _make_writable(target: str) -> None:
    if not os.path.islink(target):
        mode = os.lstat(target).st_mode
        os.chmod(target, mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)

def _onexc(func, target, _exc):
    try:
        parent = os.path.dirname(target)
        if parent:
            _make_writable(parent)
        _make_writable(target)
        func(target)
    except OSError:
        pass

shutil.rmtree(sys.argv[1], onexc=_onexc)
""".strip()


def _same_volume_temp_dir(path: Path) -> Path | None:
    try:
        target_dev = os.stat(path).st_dev
    except OSError:
        return None
    seen: set[Path] = set()
    for candidate in (Path(tempfile.gettempdir()), Path("/tmp")):
        try:
            resolved = candidate.resolve()
            if resolved in seen:
                continue
            seen.add(resolved)
            if os.stat(resolved).st_dev == target_dev:
                return resolved
        except OSError:
            continue
    return None


def _resolve_worktree_admin_dir(path: Path, cwd: Path | str) -> Path | None:
    git_file = path / ".git"
    if not git_file.is_file() or git_file.is_symlink():
        return None
    try:
        first_line = git_file.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return None
    if not first_line.startswith("gitdir:"):
        return None

    raw_admin = first_line.removeprefix("gitdir:").strip()
    admin_dir = Path(raw_admin)
    if not admin_dir.is_absolute():
        admin_dir = path / admin_dir
    try:
        admin_dir = admin_dir.resolve()
        worktrees_admin_root = (common_dir(cwd) / "worktrees").resolve()
    except (OSError, WTError):
        return None

    if admin_dir.parent != worktrees_admin_root or not admin_dir.is_dir():
        return None

    gitdir_backlink = admin_dir / "gitdir"
    if not gitdir_backlink.is_file():
        return None
    try:
        recorded = Path(gitdir_backlink.read_text(encoding="utf-8").strip())
        if not recorded.is_absolute():
            recorded = admin_dir / recorded
        if recorded.resolve() != git_file.resolve():
            return None
    except OSError:
        return None
    return admin_dir


def _rmtree_force(path: Path) -> None:
    def _onexc(func, target: str, _exc: BaseException) -> None:
        try:
            parent = os.path.dirname(target)
            if parent and not os.path.islink(parent):
                os.chmod(parent, os.lstat(parent).st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            if not os.path.islink(target):
                os.chmod(target, os.lstat(target).st_mode | stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
            func(target)
        except OSError:
            pass

    shutil.rmtree(path, onexc=_onexc)


def _spawn_background_rmtree(trash_dir: Path, *, temp_root: Path) -> None:
    try:
        subprocess.Popen(
            [sys.executable, "-c", _BACKGROUND_RMTREE_SCRIPT, str(trash_dir)],
            cwd=str(temp_root),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
    except OSError:
        _rmtree_force(trash_dir)


def _try_fast_remove_worktree(path: Path, cwd: Path | str, *, force: bool) -> bool:
    if os.name != "posix":
        return False
    admin_dir = _resolve_worktree_admin_dir(path, cwd)
    if admin_dir is None:
        return False
    # Delegate locked worktrees and repos with submodules to `git worktree remove`
    # so Git's native safety checks and error messages are preserved.
    if (admin_dir / "locked").exists():
        return False
    if (path / ".gitmodules").exists() or (admin_dir / "modules").exists():
        return False
    if not force and is_dirty(path):
        return False

    temp_root = _same_volume_temp_dir(path)
    if temp_root is None:
        return False

    try:
        trash_dir = Path(tempfile.mkdtemp(prefix="wt-trash-", dir=str(temp_root)))
    except OSError:
        return False

    staged_path = trash_dir / "worktree"
    try:
        os.rename(path, staged_path)
    except OSError:
        try:
            trash_dir.rmdir()
        except OSError:
            pass
        return False

    try:
        shutil.rmtree(admin_dir)
    except OSError:
        try:
            os.rename(staged_path, path)
            trash_dir.rmdir()
        except OSError:
            pass
        return False

    try:
        admin_dir.parent.rmdir()
    except OSError:
        pass

    _spawn_background_rmtree(trash_dir, temp_root=temp_root)
    return True


def remove_worktree(path: Path, cwd: Path | str, *, force: bool = False) -> None:
    if _try_fast_remove_worktree(path, cwd, force=force):
        return
    args = ["worktree", "remove"]
    if force:
        args.append("--force")
    args.append(str(path))
    run_git(args, cwd=cwd)


def delete_branch(branch: str, cwd: Path | str, *, force: bool = True) -> None:
    flag = "-D" if force else "-d"
    run_git(["branch", flag, branch], cwd=cwd)


def _exclude_pathspecs(exclude_paths: Iterable[Path]) -> list[str]:
    specs = list(
        dict.fromkeys(
            f":(exclude,literal){path.as_posix()}"
            for path in exclude_paths
            if path.parts
        )
    )
    if not specs:
        return []
    return ["--", ".", *specs]


def _parse_nul_paths(output: str) -> list[Path]:
    return [Path(entry.rstrip("/")) for entry in output.split("\0") if entry]


def _drop_ancestor_paths(paths: list[Path]) -> list[Path]:
    ancestors: set[Path] = set()
    for path in paths:
        ancestors.update(path.parents)
    return [path for path in paths if path not in ancestors]


def ignored_files(cwd: Path | str, *, exclude_paths: Iterable[Path] = ()) -> list[Path]:
    result = run_git(
        [
            "ls-files",
            "-z",
            "--others",
            "-i",
            "--exclude-standard",
            "--directory",
            *_exclude_pathspecs(exclude_paths),
        ],
        cwd=cwd,
    )
    return _drop_ancestor_paths(_parse_nul_paths(result.stdout))


def untracked_files(cwd: Path | str, *, exclude_paths: Iterable[Path] = ()) -> list[Path]:
    result = run_git(
        [
            "ls-files",
            "-z",
            "--others",
            "--exclude-standard",
            *_exclude_pathspecs(exclude_paths),
        ],
        cwd=cwd,
    )
    return _parse_nul_paths(result.stdout)


def files_matching_exclude_patterns(
    cwd: Path | str,
    patterns: Iterable[str],
    *,
    exclude_paths: Iterable[Path] = (),
) -> list[Path]:
    exclude_args = [f"--exclude={pattern}" for pattern in patterns]
    if not exclude_args:
        return []
    result = run_git(
        [
            "ls-files",
            "-z",
            "--others",
            "--ignored",
            "--directory",
            *exclude_args,
            *_exclude_pathspecs(exclude_paths),
        ],
        cwd=cwd,
    )
    return _parse_nul_paths(result.stdout)


def _escape_gitignore_literal(posix_path: str) -> str:
    escaped = posix_path.replace("\\", "\\\\")
    for special in ("*", "?", "["):
        escaped = escaped.replace(special, f"\\{special}")
    return escaped


def is_ignored(path: Path, cwd: Path | str) -> bool:
    result = run_git(["check-ignore", "--quiet", "--", path.as_posix()], cwd=cwd, check=False)
    return result.returncode == 0


def ensure_info_exclude(repo_root: Path | str, relative_paths: Iterable[Path]) -> None:
    patterns = [
        f"/{_escape_gitignore_literal(path.as_posix())}"
        for path in relative_paths
        if path.parts
    ]
    if not patterns:
        return
    exclude_file = common_dir(repo_root) / "info" / "exclude"
    exclude_file.parent.mkdir(parents=True, exist_ok=True)
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    existing_lines = set(existing.splitlines())
    missing = [pattern for pattern in dict.fromkeys(patterns) if pattern not in existing_lines]
    if not missing:
        return
    prefix = "" if not existing or existing.endswith("\n") else "\n"
    with exclude_file.open("a", encoding="utf-8") as handle:
        handle.write(prefix + "\n".join(missing) + "\n")
