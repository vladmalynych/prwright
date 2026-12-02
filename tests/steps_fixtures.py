"""Shared builders for the step tests: a temp git repo, config, context and briefs."""

from __future__ import annotations

import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from prwright.config import Config
from prwright.context import RunContext
from prwright.github.fake import FakeGitHub
from prwright.proposals import ProposalSet
from prwright.state import Approval, BotState, BriefInfo, Role

PY = sys.executable
BOT = "prwright[bot]"
NOW = datetime(2026, 12, 2, tzinfo=UTC)

READY_BRIEF = """\
STATUS: plan:ready
<!-- issue-enhancer -->
## Implementation brief

`feature · S · low risk · base 0123456789ab`

### Goal
Add a greeting.

### Acceptance criteria
- [ ] AC-1: hello() returns "hi".

### Where to change
- [app.py:1](https://github.com/owner/repo/blob/abc/app.py#L1): add hello

### Steps
1. app.py / hello: return "hi" (AC-1)

### Tests
- tests/test_app.py: test_hello: asserts "hi" (AC-1)
"""

NEEDS_INFO_BRIEF = """\
STATUS: plan:needs-info
<!-- issue-enhancer -->
## Implementation brief

`feature · S · low risk · base 0123456789ab`

### Goal
Add a greeting.

### Acceptance criteria
- [ ] AC-1: hello() returns a greeting.

### Where to change
- [app.py:1](https://github.com/owner/repo/blob/abc/app.py#L1): add hello

### Questions
- Which greeting?
"""

SPLIT_BRIEF = """\
STATUS: plan:split
<!-- issue-enhancer -->
## Split plan

Two independent parts.

### 1. Add the model
Create the model.
- it stores tasks

### 2. Show the list
Render the list.
- it shows tasks
"""


def git(repo: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


def make_repo(root: Path) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "app.py").write_text("def hello():\n    return 'nope'\n")
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


def check_cmd(code: str) -> dict[str, Any]:
    return {"name": "check", "run": [PY, "-c", code]}


#: Passes when app.py returns "hi".
HI_CHECK = check_cmd("import sys; sys.exit(0 if 'hi' in open('app.py').read() else 1)")


def make_config(**overrides: Any) -> Config:
    raw: dict[str, Any] = {
        "schema_version": 1,
        "repository": {"owner": "owner"},
        "engine": {"kind": "fake"},
        "checks": {"commands": [HI_CHECK]},
    }
    raw.update(overrides)
    return Config.model_validate(raw)


def make_ctx(config: Config, github: FakeGitHub, workdir: Path) -> RunContext:
    return RunContext(config=config, github=github, repo="owner/repo", workdir=workdir, run_id=42)


def save_state(
    ctx: RunContext, issue: int, role: Role = Role.SINGLE, *, approved: bool = False, **fields: Any
) -> BotState:
    state = BotState(issue=issue, role=role, **fields)
    if approved:
        state.approved = Approval(by="owner", comment_id=1, at=NOW)
    ctx.store.save(state)
    return state


def seed_brief(
    github: FakeGitHub,
    ctx: RunContext,
    issue: int,
    text: str = READY_BRIEF,
    role: Role = Role.SINGLE,
    **state_fields: Any,
) -> None:
    """Post a brief as the bot would and record it in the issue state."""
    lines = text.split("\n")
    lines[1] = "<!-- prwright:brief v1 -->"
    comment_id = github.create_comment(issue, "\n".join(lines))
    status = text.split("\n", 1)[0].removeprefix("STATUS: ")
    save_state(
        ctx,
        issue,
        role,
        brief=BriefInfo(status=status, comment_id=comment_id, at=NOW),  # type: ignore[arg-type]
        **state_fields,
    )


def kinds(proposals: ProposalSet) -> list[str]:
    ids = [p.id for p in proposals.proposals]
    assert len(ids) == len(set(ids)), f"duplicate proposal ids: {ids}"
    return [p.kind for p in proposals.proposals]


def only(proposals: ProposalSet, kind: str) -> Any:
    kinds(proposals)  # also checks that ids are unique
    found = [p for p in proposals.proposals if p.kind == kind]
    assert len(found) == 1, f"expected one {kind}, got {kinds(proposals)}"
    return found[0]


def all_of(proposals: ProposalSet, kind: str) -> list[Any]:
    return [p for p in proposals.proposals if p.kind == kind]
