"""Everything a step needs, wired once by the CLI and passed down explicitly."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from functools import cached_property
from pathlib import Path

from prwright.config import Config
from prwright.github.port import GitHubPort
from prwright.status import StatusStore


@dataclass
class RunContext:
    config: Config
    github: GitHubPort
    repo: str  # "owner/name"
    workdir: Path = field(default_factory=Path.cwd)
    run_id: int = 0
    server_url: str = "https://github.com"
    dry_run: bool = False

    @cached_property
    def store(self) -> StatusStore:
        """One store per run, so status-comment ids found once are reused."""
        return StatusStore(self.github, self.config.identity.bot_login)

    @property
    def repo_url(self) -> str:
        return f"{self.server_url}/{self.repo}"

    @property
    def run_url(self) -> str:
        return f"{self.repo_url}/actions/runs/{self.run_id}"

    def branch_for(self, issue: int) -> str:
        return f"{self.config.publish.branch_prefix}{issue}"

    @classmethod
    def run_id_from_env(cls) -> int:
        return int(os.environ.get("GITHUB_RUN_ID", "0") or 0)
