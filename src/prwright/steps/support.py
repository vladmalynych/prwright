"""Small helpers shared by the brief, implement and validate steps.

* `AgentCaller` builds `AgentRequest`s from `agents.<role>` and records rounds.
* `snapshot_controls` takes the trusted-controls snapshot before the first agent call.
* `BriefLookup` finds the current brief of an issue with the single rule of SPEC 5.3.
* `ProposalBuilder` adds the proposals every apply needs: status patches, halts,
  label projections and advance dispatches (SPEC 3.6, 6.2-6.6).
* `post_follow_ups` carries a merged PR's reviewer follow-ups to its feature issue;
  `open_follow_ups` reads back the unticked ones and `build_follow_ups` proposes the
  issue that builds them (`cascade.follow_ups: build`).
"""

from __future__ import annotations

import logging
import re
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from prwright.config import AgentConfig, parse_duration
from prwright.context import RunContext
from prwright.criteria import brief_criteria
from prwright.engines.base import AgentEngine, AgentRequest, AgentResult
from prwright.engines.opencode_cli import TrustedControls
from prwright.errors import GitHubError
from prwright.markers import BRIEF_MARKER, LEGACY_BRIEF_MARKER
from prwright.models import Comment
from prwright.proposals import (
    CreateFollowUpIssue,
    Dispatch,
    PostReportComment,
    ProjectLabels,
    ProposalSet,
    UpsertStatusComment,
)
from prwright.state import BotState, HaltReason, Role, RunInfo, utcnow
from prwright.steps.artifacts import RoundPhase, RoundRecord

log = logging.getLogger("prwright.steps.support")

ADVANCE_WORKFLOW = "agent-advance.yml"
#: Legacy brief author accepted until migration step 8 (SPEC 5.3).
LEGACY_BRIEF_AUTHOR = "github-actions[bot]"


def snapshot_controls(engine: AgentEngine, repo: Path) -> None:
    """Snapshot the trusted controls of `repo` (SPEC 3.7, 6.4 setup).

    Must run on the default-branch checkout, before any PR head is checked out and
    before the first agent call. Engines without trusted controls (the `FakeEngine`)
    need nothing.
    """
    controls = getattr(engine, "controls", None)
    if isinstance(controls, TrustedControls):
        controls.snapshot(repo, Path(tempfile.mkdtemp(prefix="prwright-controls-")))


@dataclass(frozen=True)
class AgentCall:
    """An agent result plus the round record that describes it in `run.json`."""

    result: AgentResult
    record: RoundRecord


class AgentCaller:
    """Runs one configured agent and times it (SPEC 3.5, 5.11 `rounds`)."""

    def __init__(self, engine: AgentEngine, agent: AgentConfig, workdir: Path) -> None:
        self._engine = engine
        self._agent = agent
        self._workdir = workdir

    def call(
        self,
        *,
        n: int,
        phase: RoundPhase,
        prompt: str,
        title: str,
        attachments: Sequence[Path] = (),
        session: str | None = None,
    ) -> AgentCall:
        request = AgentRequest(
            agent_id=self._agent.agent,
            prompt=prompt,
            workdir=self._workdir,
            timeout=parse_duration(self._agent.timeout),
            title=title,
            attachments=tuple(attachments),
            model=self._agent.model,
            session=session,
        )
        started = time.monotonic()
        result = self._engine.run(request)
        record = RoundRecord(
            n=n,
            phase=phase,
            duration_s=round(time.monotonic() - started, 1),
            agent=self._agent.agent,
            model=self._agent.model,
            status=result.status,
            exit_code=result.exit_code,
            steps=result.steps,
            tokens_out=result.tokens_out,
            tokens_out_max=result.tokens_out_max,
            peak_context=result.peak_context,
            subagent_calls=result.subagent_calls,
        )
        return AgentCall(result=result, record=record)


def repair_prompt(reason: str) -> str:
    """The one re-prompt a contract violation gets, in the same session (SPEC 5.3-5.8)."""
    return (
        f"Your previous output broke the output contract: {reason}. "
        "Reply again with the complete corrected output only, with no commentary."
    )


def acceptance_items(brief_text: str) -> list[str]:
    """The `AC-n: text` items of a brief's acceptance criteria, in order."""
    return [f"{ac_id}: {text}" for ac_id, text in brief_criteria(brief_text)]


class BriefLookup:
    """SPEC 5.3: `state.brief.comment_id` first, then the newest trusted marked comment."""

    def __init__(self, ctx: RunContext) -> None:
        self._ctx = ctx
        self._bot = ctx.config.identity.bot_login

    def find(self, issue: int, state: BotState | None = None) -> str | None:
        comments = self._ctx.github.list_comments(issue)
        if state is not None and state.brief is not None and state.brief.comment_id is not None:
            for comment in comments:
                if comment.id == state.brief.comment_id and self._is_brief(comment):
                    return comment.body
        candidates = [c for c in comments if self._is_brief(c)]
        newest = max(candidates, key=lambda c: c.id, default=None)
        return newest.body if newest is not None else None

    def _is_brief(self, comment: Comment) -> bool:
        lines = comment.body.split("\n", 2)
        marker = lines[1].strip() if len(lines) > 1 else ""
        if comment.author == self._bot:
            return marker in (BRIEF_MARKER, LEGACY_BRIEF_MARKER)
        return comment.author == LEGACY_BRIEF_AUTHOR and marker == LEGACY_BRIEF_MARKER


def load_state(ctx: RunContext, issue: int, role: Role = Role.SINGLE) -> BotState:
    """The issue's state, or a fresh one when it has no status comment yet."""
    loaded = ctx.store.load(issue, default=BotState(issue=issue, role=role))
    assert loaded is not None  # a default was given
    return loaded.state


def halt_patch(reason: HaltReason, detail: str) -> dict[str, Any]:
    """The state patch that halts an issue (SPEC 4.3 `halted`)."""
    return {
        "halted": {
            "reason": reason.value,
            "detail": detail,
            "at": utcnow().isoformat(),
            "auto_clear": reason.clears_automatically,
        },
        "phase": "halted",
    }


class ProposalBuilder:
    """Adds proposals to a `ProposalSet` and returns their ids for `depends_on`."""

    def __init__(self, step: str, run_id: int, target: dict[str, int]) -> None:
        self.set = ProposalSet(step=step, run_id=run_id, target=target)

    def status(
        self,
        issue: int,
        patch: dict[str, Any],
        *,
        line: str = "",
        depends_on: Sequence[str] = (),
    ) -> str:
        return self.set.add(
            UpsertStatusComment(
                id=self.set.next_id(),
                issue=issue,
                state_patch=patch,
                status_line=line,
                depends_on=tuple(depends_on),
            )
        )

    def labels(self, issue: int, *, depends_on: Sequence[str] = ()) -> str:
        return self.set.add(
            ProjectLabels(id=self.set.next_id(), issue=issue, depends_on=tuple(depends_on))
        )

    def status_and_labels(
        self,
        issue: int,
        patch: dict[str, Any],
        *,
        line: str = "",
        depends_on: Sequence[str] = (),
    ) -> str:
        """A status patch followed by the label projection it implies. Returns the status id."""
        status_id = self.status(issue, patch, line=line, depends_on=depends_on)
        self.labels(issue, depends_on=(status_id,))
        return status_id

    def report(self, issue: int, body: str, *, depends_on: Sequence[str] = ()) -> str:
        """A `report v1` or `validation v1` comment on an issue or PR."""
        return self.set.add(
            PostReportComment(
                id=self.set.next_id(), issue=issue, body=body, depends_on=tuple(depends_on)
            )
        )

    def halt(self, issue: int, reason: HaltReason, detail: str, *, line: str = "") -> str:
        return self.status_and_labels(issue, halt_patch(reason, detail), line=line)

    def advance(self, target: int, *, depends_on: Sequence[str] = ()) -> str:
        return self.set.add(
            Dispatch(
                id=self.set.next_id(),
                workflow=ADVANCE_WORKFLOW,
                inputs={"target": str(target)},
                depends_on=tuple(depends_on),
            )
        )


#: Stored follow-up text per PR; the comment links the PR for anything cut.
FOLLOW_UPS_STATE_CHARS = 4000
_FOLLOW_UP_PREFIX = "- [FOLLOW-UP] "
_FOLLOW_UPS_HEADER = "Reviewer follow-ups from #"


def post_follow_ups(
    proposals: ProposalSet,
    feature: int,
    pr: int,
    follow_ups: Sequence[str],
    *,
    depends_on: Sequence[str] = (),
) -> str | None:
    """Post the reviewer follow-ups of merged PR `pr` on `feature` as a checklist.

    Follow-ups never block a merge, and the PR body that lists them is closed with the
    PR; the feature issue stays open until acceptance, so the owner decides there.
    The Applier neutralizes the agent text like every report.
    """
    if not follow_ups:
        return None
    items = "\n".join(f"- [ ] {item.removeprefix(_FOLLOW_UP_PREFIX)}" for item in follow_ups)
    body = (
        f"{_FOLLOW_UPS_HEADER}{pr}, now merged. They did not block the merge and "
        "nothing builds them: open one as a new issue to have it built, or tick it off "
        f"here. The full review is in #{pr}.\n\n{items}\n"
    )
    return proposals.add(
        PostReportComment(
            id=proposals.next_id(), issue=feature, body=body, depends_on=tuple(depends_on)
        )
    )


def open_follow_ups(comments: Sequence[Comment], bot_login: str) -> list[str]:
    """The unticked items of the bot's own follow-up comments, one line each.

    Only comments the bot wrote count; the owner skips an item by ticking it.
    """
    groups: list[list[str]] = []
    for comment in comments:
        if comment.author != bot_login or not comment.body.startswith(_FOLLOW_UPS_HEADER):
            continue
        current: list[str] | None = None
        for line in comment.body.splitlines():
            if line.startswith("- [ ] "):
                current = [line.removeprefix("- [ ] ")]
                groups.append(current)
            elif current is not None and line[:1].isspace() and line.strip():
                current.append(line)
            else:
                current = None  # a ticked item, or the end of the list
    return [_one_line(group) for group in groups]


def merged_follow_ups(follow_ups: Sequence[str]) -> list[str]:
    """The follow-ups of a PR's last review (`state.pr.follow_ups`), one line each."""
    return [_one_line(item.removeprefix(_FOLLOW_UP_PREFIX).splitlines()) for item in follow_ups]


def _one_line(lines: Sequence[str]) -> str:
    return " ".join(line.strip() for line in lines if line.strip())


def build_follow_ups(
    ctx: RunContext,
    proposals: ProposalSet,
    feature: int,
    state: BotState,
    items: Sequence[str],
    *,
    depends_on: Sequence[str] = (),
) -> str | None:
    """Propose the issue that builds `feature`'s open follow-ups, when configured.

    Never for an issue that itself builds follow-ups, so the chain stops after one.
    Each item becomes one issue criterion, so the brief must cover all of them (V-BRIEF-8).
    """
    if ctx.config.cascade.follow_ups != "build" or state.follow_ups_of is not None or not items:
        return None
    title = ctx.github.get_issue(feature).title
    criteria = "\n".join(f"- [ ] {item}" for item in items)
    body = (
        f"Reviewer follow-ups raised while #{feature} was built. They did not block its pull "
        "requests; each one below is an acceptance criterion of this issue.\n\n"
        f"### Acceptance criteria\n{criteria}"
    )
    return proposals.add(
        CreateFollowUpIssue(
            id=proposals.next_id(),
            feature=feature,
            title=f"Follow-ups for #{feature}: {title}",
            body=body,
            depends_on=tuple(depends_on),
        )
    )


#: The workflow each recorded run kind runs in.
RUN_WORKFLOWS = {
    "implement": "agent-implement.yml",
    "fix": "agent-implement.yml",
    "brief": "agent-brief.yml",
    "validate": "agent-validate.yml",
}
#: How long a dispatched run may take to appear on GitHub.
DISPATCH_GRACE = timedelta(minutes=10)
_RUN_TITLE_ISSUE = re.compile(r"#([0-9]+)\s*$")


def run_alive(ctx: RunContext, issue: int, run: RunInfo) -> bool:
    """Whether the run recorded on `issue` is still queued or running on GitHub.

    A run with a known id is asked for directly. A dispatched run (`run_id == 0`) is
    alive while its workflow has an active run named `... #<issue>` (`run-name:`), or
    within `DISPATCH_GRACE` of the dispatch. An active run without an issue in its name
    (a workflow without `run-name:`) might be it, so it keeps the run alive; and
    nothing outlives `loop.job_timeout`.
    """
    if run.result is not None:
        return False
    if run.run_id:
        try:
            return ctx.github.run_in_progress(run.run_id)
        except GitHubError as exc:
            log.warning("cannot read run %d, treating it as ended: %s", run.run_id, exc)
            return False
    age = datetime.now(UTC) - run.started_at
    if age < DISPATCH_GRACE:
        return True
    if age > parse_duration(ctx.config.loop.job_timeout):
        return False
    try:
        active = ctx.github.list_active_runs(RUN_WORKFLOWS.get(run.kind, "agent-implement.yml"))
    except GitHubError as exc:
        log.warning("cannot list runs for #%d, treating its run as alive: %s", issue, exc)
        return True
    for active_run in active:
        match = _RUN_TITLE_ISSUE.search(active_run.title)
        if match is None or int(match.group(1)) == issue:
            return True
    return False


def dead_run_patch(ctx: RunContext, state: BotState) -> dict[str, Any] | None:
    """The state patch that records a run GitHub no longer has, or None."""
    run = state.run
    if run is None or run.result is not None or run_alive(ctx, state.issue, run):
        return None
    return {"run": {"result": "error"}}
