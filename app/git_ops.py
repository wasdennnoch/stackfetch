import subprocess
from dataclasses import dataclass
from pathlib import Path


class GitError(RuntimeError):
    """Raised when a git command fails."""


@dataclass(frozen=True, slots=True)
class SyncResult:
    old_rev: str
    new_rev: str
    changed_dirs: list[str]


def _run_git(repo_dir: Path, *args: str) -> str:
    cmd = ["git", "-c", f"safe.directory={repo_dir}", "-C", str(repo_dir), *args]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        detail = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
        raise GitError(f"git {' '.join(args)} failed: {detail}")
    return result.stdout.strip()


def _is_ancestor(repo_dir: Path, ancestor: str, descendant: str) -> bool:
    cmd = [
        "git",
        "-c",
        f"safe.directory={repo_dir}",
        "-C",
        str(repo_dir),
        "merge-base",
        "--is-ancestor",
        ancestor,
        descendant,
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    detail = "\n".join(part.strip() for part in (result.stdout, result.stderr) if part.strip())
    raise GitError(f"git merge-base --is-ancestor {ancestor} {descendant} failed: {detail}")


def is_dirty(repo_dir: Path) -> bool:
    return bool(_run_git(repo_dir, "status", "--porcelain"))


def changed_top_level_dirs(repo_dir: Path, old_rev: str, new_rev: str) -> list[str]:
    output = _run_git(repo_dir, "diff", "--name-only", old_rev, new_rev)
    dirs = {Path(line).parts[0] for line in output.splitlines() if len(Path(line).parts) > 1}
    return sorted(dirs)


def changed_files_in_dir(repo_dir: Path, old_rev: str, new_rev: str, dir_name: str) -> list[Path]:
    output = _run_git(repo_dir, "diff", "--name-only", old_rev, new_rev, "--", dir_name)
    return [(repo_dir / line).resolve() for line in output.splitlines() if line.strip()]


def show_file(repo_dir: Path, rev: str, relative_path: Path) -> str | None:
    cmd = ["git", "-c", f"safe.directory={repo_dir}", "-C", str(repo_dir), "show", f"{rev}:{relative_path.as_posix()}"]
    result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if result.returncode != 0:
        return None
    return result.stdout


def sync_repo(repo_dir: Path, remote: str, branch: str) -> SyncResult | None:
    current_branch = _run_git(repo_dir, "branch", "--show-current")
    if current_branch != branch:
        actual = current_branch or "detached HEAD"
        raise GitError(f"Expected branch {branch!r} in {repo_dir}, but checked out {actual}")

    status = _run_git(repo_dir, "status", "--porcelain")
    if status:
        raise GitError(f"Working tree in {repo_dir} has uncommitted changes:\n{status}")

    _run_git(repo_dir, "fetch", "--quiet", remote, branch)

    remote_ref = f"{remote}/{branch}"
    old_rev = _run_git(repo_dir, "rev-parse", "HEAD")
    new_rev = _run_git(repo_dir, "rev-parse", remote_ref)
    if old_rev == new_rev:
        return None

    if not _is_ancestor(repo_dir=repo_dir, ancestor=old_rev, descendant=new_rev):
        if _is_ancestor(repo_dir=repo_dir, ancestor=new_rev, descendant=old_rev):
            raise GitError(f"Local branch {branch!r} is ahead of {remote_ref} ({old_rev[:7]} vs {new_rev[:7]})")
        raise GitError(f"Local branch {branch!r} has diverged from {remote_ref} ({old_rev[:7]} vs {new_rev[:7]})")

    _run_git(repo_dir, "merge", "--ff-only", "--quiet", remote_ref)
    return SyncResult(
        old_rev=old_rev,
        new_rev=new_rev,
        changed_dirs=changed_top_level_dirs(repo_dir=repo_dir, old_rev=old_rev, new_rev=new_rev),
    )
