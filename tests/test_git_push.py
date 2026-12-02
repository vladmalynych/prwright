"""GitRepo.push: the lease, the refspec guard and transient-failure retries (R-PUSH-1)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from prwright.errors import GateRejection, GitHubError, PublishError
from prwright.git import PUSH_ATTEMPTS, GitRepo

BRANCH = "agent/issue-7"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> tuple[GitRepo, str, list[float]]:
    """A working copy with one commit, plus a bare remote it can push to."""
    remote = tmp_path / "remote.git"
    git(tmp_path, "init", "--bare", "-q", str(remote))
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q")
    (work / "a.txt").write_text("a\n")
    git(work, "add", "a.txt")
    git(work, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init")
    sleeps: list[float] = []
    return GitRepo(work, sleep=sleeps.append), remote.as_uri(), sleeps


def test_new_branch_is_pushed(repo: tuple[GitRepo, str, list[float]]) -> None:
    git_repo, remote, sleeps = repo
    git_repo.push(remote, BRANCH, token="unused")
    assert git(git_repo.path, "ls-remote", remote, BRANCH)
    assert sleeps == []


def test_existing_branch_is_rejected_without_retry(
    repo: tuple[GitRepo, str, list[float]],
) -> None:
    """The empty lease means "must not exist": a second new-PR push is a publish failure."""
    git_repo, remote, sleeps = repo
    git_repo.push(remote, BRANCH, token="unused")
    (git_repo.path / "a.txt").write_text("b\n")
    git_repo.run("add", "a.txt")
    git_repo.commit("change", "bot", "bot@example.com")
    with pytest.raises(PublishError):
        git_repo.push(remote, BRANCH, token="unused")
    assert sleeps == []


def test_unreachable_remote_is_retried_then_fails(
    repo: tuple[GitRepo, str, list[float]], tmp_path: Path
) -> None:
    git_repo, _, sleeps = repo
    with pytest.raises(GitHubError):
        git_repo.push((tmp_path / "missing.git").as_uri(), BRANCH, token="unused")
    assert len(sleeps) == PUSH_ATTEMPTS - 1


def test_only_agent_branches_can_be_pushed(repo: tuple[GitRepo, str, list[float]]) -> None:
    git_repo, remote, _ = repo
    with pytest.raises(GateRejection):
        git_repo.push(remote, "master", token="unused")
