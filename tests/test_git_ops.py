import subprocess
from pathlib import Path

import pytest

from app.git_ops import (
    GitError,
    SyncResult,
    _is_ancestor,
    changed_files_in_dir,
    changed_top_level_dirs,
    is_dirty,
    show_file,
    sync_repo,
)


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-C", str(cwd), *args],
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


@pytest.fixture
def git_repos(tmp_path: Path) -> tuple[Path, Path]:
    remote = tmp_path / "remote.git"
    local = tmp_path / "local"
    _git(tmp_path, "init", "--bare", "-b", "master", str(remote))
    _git(tmp_path, "clone", str(remote), str(local))
    _git(local, "config", "user.email", "test@example.com")
    _git(local, "config", "user.name", "Test")

    (local / "paperless").mkdir()
    (local / "paperless" / "compose.yml").write_text("services: {}\n")
    _git(local, "add", ".")
    _git(local, "commit", "-m", "initial")
    _git(local, "push", "-u", "origin", "master")
    return remote, local


def _push_upstream_commit(tmp_path: Path, remote: Path, files: dict[str, str]) -> str:
    writer = tmp_path / "writer"
    if not writer.exists():
        _git(tmp_path, "clone", str(remote), str(writer))
        _git(writer, "config", "user.email", "test@example.com")
        _git(writer, "config", "user.name", "Test")
    else:
        _git(writer, "pull", "--ff-only")

    for rel_path, content in files.items():
        target = writer / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    _git(writer, "add", ".")
    _git(writer, "commit", "-m", "update")
    _git(writer, "push")
    return _git(writer, "rev-parse", "HEAD")


def test_sync_repo_returns_none_when_up_to_date(git_repos: tuple[Path, Path]) -> None:
    _, local = git_repos
    assert is_dirty(local) is False
    assert sync_repo(local, "origin", "master") is None


def test_sync_repo_raises_on_dirty_working_tree(tmp_path: Path, git_repos: tuple[Path, Path]) -> None:
    remote, local = git_repos
    _push_upstream_commit(tmp_path, remote, {"paperless/Dockerfile": "FROM scratch\n"})
    (local / "paperless" / "compose.yml").write_text("services: {dirty: {}}\n")

    assert is_dirty(local) is True
    with pytest.raises(GitError, match=r"uncommitted changes[\s\S]*paperless/compose\.yml"):
        sync_repo(local, "origin", "master")


def test_sync_repo_fast_forwards_and_reports_changed_dirs(tmp_path: Path, git_repos: tuple[Path, Path]) -> None:
    remote, local = git_repos
    old_rev = _git(local, "rev-parse", "HEAD")
    new_rev = _push_upstream_commit(
        tmp_path,
        remote,
        {
            "README.md": "root change\n",
            "paperless/Dockerfile": "FROM scratch\n",
            "traefik/sub/nginx.conf": "server {}\n",
        },
    )

    result = sync_repo(local, "origin", "master")
    assert result == SyncResult(
        old_rev=old_rev,
        new_rev=new_rev,
        changed_dirs=["paperless", "traefik"],
    )
    assert _git(local, "rev-parse", "HEAD") == new_rev
    assert changed_top_level_dirs(local, old_rev, new_rev) == ["paperless", "traefik"]
    assert changed_files_in_dir(local, old_rev, new_rev, "traefik") == [(local / "traefik/sub/nginx.conf").resolve()]
    assert show_file(local, new_rev, Path("paperless/Dockerfile")) == "FROM scratch\n"
    assert show_file(local, old_rev, Path("paperless/Dockerfile")) is None


def test_sync_repo_raises_when_branch_diverged(tmp_path: Path, git_repos: tuple[Path, Path]) -> None:
    remote, local = git_repos
    _push_upstream_commit(tmp_path, remote, {"remote.txt": "upstream\n"})
    (local / "local.txt").write_text("local\n")
    _git(local, "add", ".")
    _git(local, "commit", "-m", "local commit")

    with pytest.raises(GitError, match="has diverged from"):
        sync_repo(local, "origin", "master")


def test_sync_repo_raises_when_local_ahead(git_repos: tuple[Path, Path]) -> None:
    _, local = git_repos
    (local / "local.txt").write_text("unpushed\n")
    _git(local, "add", ".")
    _git(local, "commit", "-m", "local ahead commit")

    with pytest.raises(GitError, match="is ahead of"):
        sync_repo(local, "origin", "master")


def test_sync_repo_raises_on_wrong_branch_and_detached_head(git_repos: tuple[Path, Path]) -> None:
    _, local = git_repos
    _git(local, "checkout", "-b", "feature")
    with pytest.raises(GitError, match="checked out feature"):
        sync_repo(local, "origin", "master")

    _git(local, "checkout", "--detach", "HEAD")
    with pytest.raises(GitError, match="detached HEAD"):
        sync_repo(local, "origin", "master")


def test_is_ancestor_raises_on_git_error(git_repos: tuple[Path, Path]) -> None:
    _, local = git_repos
    with pytest.raises(GitError, match="merge-base --is-ancestor"):
        _is_ancestor(local, "nonexistent-a", "nonexistent-b")


def test_sync_repo_raises_on_missing_branch(git_repos: tuple[Path, Path]) -> None:
    _, local = git_repos
    _git(local, "checkout", "-b", "does-not-exist")
    with pytest.raises(GitError, match="fetch"):
        sync_repo(local, "origin", "does-not-exist")
