"""A thin, explicit wrapper around the git CLI for one working copy.

Pushes authenticate through `GIT_ASKPASS`, so a token never appears in argv,
in a remote URL or in logs (R-TOK-3). Only `agent/issue-*` refs can be pushed
(R-PUSH-1).
"""

from __future__ import annotations

import os
import stat
import subprocess
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from prwright.errors import GitHubError, InfraError, PublishError
from prwright.gates import PushGuard

#: Push attempts: one try plus at most two retries of transient failures (R-APPLY-6).
PUSH_ATTEMPTS = 3
#: stderr fragments that mean the remote refused the update; retrying cannot help.
_REJECTION_MARKERS = ("stale info", "[rejected]", "! [remote rejected]", "non-fast-forward")

_ASKPASS_SCRIPT = (
    '#!/bin/sh\ncase "$1" in Username*) echo x-access-token ;; *) echo "$AIB_PUSH_TOKEN" ;; esac\n'
)


class GitRepo:
    """Runs git commands in `path`. Hooks and signing are always disabled."""

    def __init__(self, path: Path, *, sleep: Callable[[float], None] = time.sleep) -> None:
        self.path = path
        self._sleep = sleep

    # --- low level -------------------------------------------------------------
    def run(
        self,
        *args: str,
        env: dict[str, str] | None = None,
        check: bool = True,
    ) -> subprocess.CompletedProcess[bytes]:
        argv = ["git", "-c", "core.hooksPath=/dev/null", "-c", "commit.gpgsign=false", *args]
        result = subprocess.run(
            argv,
            cwd=self.path,
            env={**os.environ, **(env or {})},
            capture_output=True,
            check=False,
        )
        if check and result.returncode != 0:
            raise InfraError(f"git {args[0]} failed: {result.stderr.decode(errors='replace')}")
        return result

    def out(self, *args: str) -> str:
        return self.run(*args).stdout.decode().strip()

    # --- work side -------------------------------------------------------------
    def head_sha(self) -> str:
        return self.out("rev-parse", "HEAD")

    def stage_all(self) -> None:
        self.run("add", "-A")

    def write_tree(self) -> str:
        """Tree id of the index: used to detect a fix round that changed nothing."""
        return self.out("write-tree")

    def staged_patch(self) -> bytes:
        return self.run("diff", "--cached", "--binary").stdout

    def staged_stat(self) -> str:
        return self.out("diff", "--cached", "--stat")

    def diff_stat(self, base: str, head: str, max_lines: int = 200) -> str:
        lines = self.out("diff", "--stat", f"{base}..{head}").splitlines()
        return "\n".join(lines[:max_lines])

    # --- publish side ----------------------------------------------------------
    def checkout_detached(self, sha: str) -> None:
        self.run("checkout", "--detach", "--force", sha)

    def apply_patch(self, patch: Path) -> bool:
        """Apply to the index and tree, merging three-way where the context moved.

        The patch carries full blob ids (`git diff --binary`), so edits next to changes
        merged since the build still apply; only a real conflict returns False, and it
        may leave conflict markers behind: check out again before reusing the tree.
        """
        return self.run("apply", "--index", "--3way", str(patch), check=False).returncode == 0

    def has_commit(self, sha: str) -> bool:
        return self.run("cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0

    def fetch_commit(self, remote_url: str, sha: str, token: str) -> None:
        """Fetch one commit the checkout does not have yet (master moved since it began)."""
        with tempfile.TemporaryDirectory() as tmp:
            env = self._askpass_env(Path(tmp), token)
            self.run("fetch", "--no-tags", "--quiet", remote_url, sha, env=env)

    def discard_changes(self) -> None:
        """Drop a trial apply: tracked changes, conflict state and new files."""
        self.run("reset", "--hard", "--quiet")
        self.run("clean", "-fdq")

    def commit(self, message: str, author_name: str, author_email: str) -> str:
        identity = {
            "GIT_AUTHOR_NAME": author_name,
            "GIT_AUTHOR_EMAIL": author_email,
            "GIT_COMMITTER_NAME": author_name,
            "GIT_COMMITTER_EMAIL": author_email,
        }
        self.run("commit", "--no-verify", "-m", message, env=identity)
        return self.head_sha()

    def push(self, remote_url: str, branch: str, token: str, expected_old: str = "") -> None:
        """Push HEAD to `refs/heads/<branch>` with a lease.

        An empty `expected_old` means the branch must not exist yet (new PR);
        otherwise the remote must still point at `expected_old` (/ai-fix).
        A lease or fast-forward rejection raises `PublishError` at once; transient
        failures (network, 5xx) are retried with backoff.
        """
        ref = PushGuard.check_refspec(f"refs/heads/{branch}")
        argv = ("push", f"--force-with-lease={ref}:{expected_old}", remote_url, f"HEAD:{ref}")
        with tempfile.TemporaryDirectory() as tmp:
            env = self._askpass_env(Path(tmp), token)
            for attempt in range(1, PUSH_ATTEMPTS + 1):
                result = self.run(*argv, env=env, check=False)
                if result.returncode == 0:
                    return
                stderr = result.stderr.decode(errors="replace")
                if any(marker in stderr for marker in _REJECTION_MARKERS):
                    raise PublishError(f"push to {ref} was rejected: the branch moved or exists")
                if attempt < PUSH_ATTEMPTS:
                    self._sleep(2.0 ** (attempt - 1))
        raise GitHubError(f"push to {ref} failed after {PUSH_ATTEMPTS} attempts")

    @staticmethod
    def _askpass_env(directory: Path, token: str) -> dict[str, str]:
        """Credentials through `GIT_ASKPASS`: never in argv or the remote URL (R-TOK-3)."""
        askpass = directory / "askpass.sh"
        askpass.write_text(_ASKPASS_SCRIPT)
        askpass.chmod(stat.S_IRWXU)
        return {"GIT_ASKPASS": str(askpass), "AIB_PUSH_TOKEN": token, "GIT_TERMINAL_PROMPT": "0"}
