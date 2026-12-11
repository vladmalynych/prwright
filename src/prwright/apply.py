"""The Applier: the single writer that executes a `ProposalSet` (SPEC 3.6, 5.12).

Steps never write to GitHub; they emit proposals. The Applier

1. validates the whole set before any write: per-kind caps (R-APPLY-1), unique ids,
   and `depends_on` that is neither missing nor cyclic (R-APPLY-2);
2. passes every agent-derived text through the output neutralizer and the secret
   scan (R-APPLY-3), again rejecting the whole set on a hit;
3. renders a preview and stops in dry-run mode (R-APPLY-4);
4. executes in dependency order, reading back writes GitHub may drop silently
   (R-APPLY-5) and skipping the dependents of a failed proposal (R-APPLY-2).

Retries (R-APPLY-6) live where the failure is understood: the REST client retries
only requests that are safe to repeat, and `GitRepo.push` retries transient push
failures. Re-running a whole handler here could duplicate a comment, issue or PR.
"""

from __future__ import annotations

import json
import logging
import os
import time
from collections import Counter
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from prwright.context import RunContext
from prwright.contracts.split import truncate_title
from prwright.criteria import (
    brief_criteria,
    covered_items,
    only_ticks_changed,
    tick_brief,
    tick_issue_items,
)
from prwright.errors import (
    ConfigError,
    ContractViolation,
    GateRejection,
    GitHubError,
    PrwrightError,
    PublishError,
)
from prwright.gates import parse_agent_branch
from prwright.git import GitRepo
from prwright.github.port import GitHubPort
from prwright.labels import LabelChange, desired_issue_labels, diff_labels
from prwright.markers import (
    BRIEF_MARKER,
    Label,
    follow_ups_marker,
    slice_marker,
    validation_marker,
)
from prwright.models import Comment, Issue
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import (
    KIND_CAPS,
    AddReaction,
    CloseIssue,
    ConvertToDraft,
    CreateFixSlice,
    CreateFollowUpIssue,
    CreateSlices,
    Dispatch,
    MarkReady,
    MergePr,
    Noop,
    OpenPr,
    PostReportComment,
    ProjectLabels,
    Proposal,
    ProposalSet,
    PushBranch,
    RerunFailedJobs,
    SliceSpec,
    TickCriteria,
    UpdatePr,
    UpsertBriefComment,
    UpsertStatusComment,
)
from prwright.secrets import SecretScanner
from prwright.state import Approval, BotState, BriefInfo, Phase, PrInfo, Role, SliceRef, utcnow
from prwright.status import StatusStore

log = logging.getLogger("prwright.apply")

#: The only workflows a proposal may dispatch (SPEC 7.4).
DISPATCHABLE_WORKFLOWS: frozenset[str] = frozenset(
    {"agent-brief.yml", "agent-advance.yml", "agent-implement.yml", "agent-validate.yml"}
)
#: State keys a `state_patch` may never touch: identity and concurrency bookkeeping.
PROTECTED_STATE_KEYS: frozenset[str] = frozenset(
    {"schema_version", "issue", "revision", "status_comment_id"}
)
SLICE_SPACING_SECONDS = 1.0


# --- report ---------------------------------------------------------------------------------


@dataclass
class ApplyReport:
    """What happened to each proposal, by id (R-APPLY-2)."""

    done: list[str] = field(default_factory=list)
    failed: dict[str, str] = field(default_factory=dict)  # id -> error message
    skipped: list[str] = field(default_factory=list)
    outputs: dict[str, dict[str, Any]] = field(default_factory=dict)  # e.g. {"p3": {"pr": 65}}
    dry_run: bool = False
    preview: str = ""

    @property
    def ok(self) -> bool:
        return not self.failed and not self.skipped


# --- validation -----------------------------------------------------------------------------


class ProposalValidator:
    """Checks a set as a whole and returns it in execution order (R-APPLY-1, R-APPLY-2)."""

    def ordered(self, proposals: list[Proposal]) -> list[Proposal]:
        self._check_caps(proposals)
        by_id = self._index(proposals)
        for p in proposals:
            self._check_payload(p)
            for dep in p.depends_on:
                if dep not in by_id:
                    raise GateRejection(f"proposal {p.id} depends on unknown proposal {dep!r}")
        return self._topological(proposals)

    @staticmethod
    def _check_caps(proposals: list[Proposal]) -> None:
        counts = Counter(p.kind for p in proposals)
        for kind, count in counts.items():
            cap = KIND_CAPS[kind]
            if cap is not None and count > cap:
                raise GateRejection(f"{count} proposals of kind {kind}; the cap is {cap}")

    @staticmethod
    def _index(proposals: list[Proposal]) -> dict[str, Proposal]:
        by_id: dict[str, Proposal] = {}
        for p in proposals:
            if p.id in by_id:
                raise GateRejection(f"duplicate proposal id {p.id!r}")
            by_id[p.id] = p
        return by_id

    @staticmethod
    def _check_payload(p: Proposal) -> None:
        if isinstance(p, UpsertStatusComment):
            touched = PROTECTED_STATE_KEYS & p.state_patch.keys()
            if touched:
                raise GateRejection(f"proposal {p.id} patches protected keys {sorted(touched)}")
        elif isinstance(p, Dispatch) and p.workflow not in DISPATCHABLE_WORKFLOWS:
            raise GateRejection(f"proposal {p.id} dispatches unknown workflow {p.workflow!r}")

    @staticmethod
    def _topological(proposals: list[Proposal]) -> list[Proposal]:
        """Kahn's algorithm, stable with respect to the file order."""
        pending = list(proposals)
        placed: set[str] = set()
        ordered: list[Proposal] = []
        while pending:
            ready = [p for p in pending if all(d in placed for d in p.depends_on)]
            if not ready:
                ids = ", ".join(p.id for p in pending)
                raise GateRejection(f"cyclic depends_on among proposals: {ids}")
            for p in ready:
                ordered.append(p)
                placed.add(p.id)
            pending = [p for p in pending if p.id not in placed]
        return ordered


# --- text gate ------------------------------------------------------------------------------


class TextGate:
    """Neutralizes and scans every agent-derived text field (R-APPLY-3, SPEC 8.6, 8.7)."""

    def __init__(self, neutralizer: OutputNeutralizer, scanner: SecretScanner) -> None:
        self._neutralizer = neutralizer
        self._scanner = scanner

    def prepare(self, p: Proposal) -> Proposal:
        """Return `p` with its text fields made safe; raises `GateRejection` on a secret."""
        if isinstance(p, UpsertBriefComment):
            return p.model_copy(update={"body": self.brief(p.body, p.id)})
        if isinstance(p, PostReportComment | UpdatePr):
            return p.model_copy(update={"body": self.text(p.body, p.id)})
        if isinstance(p, OpenPr):
            return p.model_copy(
                update={"title": self.text(p.title, p.id), "body": self.text(p.body, p.id)}
            )
        if isinstance(p, CreateSlices):
            slices = tuple(
                SliceSpec(title=self.text(s.title, p.id), body=self.text(s.body, p.id))
                for s in p.slices
            )
            return p.model_copy(update={"slices": slices})
        if isinstance(p, CreateFixSlice | CreateFollowUpIssue):
            return p.model_copy(
                update={"title": self.text(p.title, p.id), "body": self.text(p.body, p.id)}
            )
        if isinstance(p, PushBranch):
            self._scanner.assert_clean(p.commit_message, what=f"{p.id} commit message")
        if isinstance(p, UpsertStatusComment):
            self._scanner.assert_clean(p.status_line, what=f"{p.id} status line")
            self._scanner.assert_clean(json.dumps(p.state_patch), what=f"{p.id} state patch")
        return p

    def text(self, text: str, where: str) -> str:
        safe = self._neutralizer.neutralize(text)
        self._scanner.assert_clean(safe, what=where)
        return safe

    def brief(self, body: str, where: str) -> str:
        """Keep line 1 (`STATUS: ...`) and line 2 (the marker) byte-for-byte (SPEC 5.3)."""
        lines = body.split("\n", 2)
        if len(lines) >= 2 and lines[0].startswith("STATUS:"):
            header = "\n".join(lines[:2])
            rest = self.text(lines[2], where) if len(lines) == 3 else ""
            self._scanner.assert_clean(header, what=where)
            return f"{header}\n{rest}" if len(lines) == 3 else header
        return self.text(body, where)


# --- dry run --------------------------------------------------------------------------------


class DryRunRenderer:
    """Renders a staged-mode preview of every proposal (R-APPLY-4)."""

    def render(self, proposals: ProposalSet, ordered: list[Proposal]) -> str:
        target = ", ".join(f"{k} #{v}" for k, v in proposals.target.items())
        parts = [f"## prwright dry run · `{proposals.step}` · {target}", ""]
        parts.append(f"{len(ordered)} proposal(s); no write was made.")
        for p in ordered:
            fields = p.model_dump(mode="json", exclude={"id", "kind", "depends_on"})
            deps = f" (after {', '.join(p.depends_on)})" if p.depends_on else ""
            parts += [
                "",
                f"### {p.id} · `{p.kind}`{deps}",
                "",
                "```json",
                json.dumps(fields, indent=2, ensure_ascii=False),
                "```",
            ]
        return "\n".join(parts) + "\n"

    @staticmethod
    def publish(preview: str) -> None:
        path = os.environ.get("GITHUB_STEP_SUMMARY")
        if path:
            with open(path, "a", encoding="utf-8") as summary:
                summary.write(preview)


# --- labels ---------------------------------------------------------------------------------


def apply_labels(
    github: GitHubPort,
    n: int,
    current: tuple[str, ...],
    desired: frozenset[str],
    read_back: Callable[[], tuple[str, ...]],
) -> LabelChange:
    """Add and remove labels one by one, then verify they stuck (R-LABEL-1, R-APPLY-5)."""
    change = diff_labels(current, desired)
    if change.add:
        github.add_labels(n, sorted(change.add))
    for label in sorted(change.remove):
        github.remove_label(n, label)
    if not change.empty:
        left = diff_labels(read_back(), desired)
        if not left.empty:
            raise GitHubError(
                f"labels on #{n} did not stick: missing {sorted(left.add)}, "
                f"unexpected {sorted(left.remove)}"
            )
    return change


def project_issue_labels(github: GitHubPort, store: StatusStore, issue: int) -> LabelChange:
    """Project an issue's state onto its bot-owned labels (SPEC 4.5).

    An issue without a status comment is not managed and keeps its labels.
    """
    loaded = store.load(issue)
    if loaded is None:
        return LabelChange(frozenset(), frozenset())
    desired = desired_issue_labels(loaded.state)
    current = github.get_issue(issue).labels
    return apply_labels(github, issue, current, desired, lambda: github.get_issue(issue).labels)


def deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Merge `patch` into a copy of `base`: nested dicts merge, anything else replaces."""
    merged = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


# --- the applier ----------------------------------------------------------------------------


class Applier:
    """Executes a validated `ProposalSet` as the App (SPEC 3.6)."""

    def __init__(
        self,
        ctx: RunContext,
        *,
        scanner: SecretScanner,
        neutralizer: OutputNeutralizer,
        dispatcher: GitHubPort | None = None,
        git: GitRepo | None = None,
        push_token: str = "",
        patch_dir: Path | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._ctx = ctx
        self._github = ctx.github
        self._store = ctx.store
        self._dispatcher = dispatcher or ctx.github
        self._git = git
        self._push_token = push_token
        self._patch_dir = patch_dir or ctx.workdir
        self._sleep = sleep
        self._validator = ProposalValidator()
        self._text = TextGate(neutralizer, scanner)
        self._handlers: dict[str, Callable[[Any], dict[str, Any] | None]] = {
            "upsert_status_comment": self._upsert_status,
            "upsert_brief_comment": self._upsert_brief,
            "post_report_comment": self._post_report,
            "project_labels": self._project_labels,
            "create_slices": self._create_slices,
            "create_fix_slice": self._create_fix_slice,
            "create_follow_up_issue": self._create_follow_up_issue,
            "close_issue": self._close_issue,
            "push_branch": self._push_branch,
            "open_pr": self._open_pr,
            "update_pr": self._update_pr,
            "mark_ready": self._mark_ready,
            "tick_criteria": self._tick_criteria,
            "convert_to_draft": self._convert_to_draft,
            "merge_pr": self._merge_pr,
            "rerun_failed_jobs": self._rerun_failed_jobs,
            "add_reaction": self._add_reaction,
            "dispatch": self._dispatch,
            "noop": self._noop,
        }

    @property
    def _actor(self) -> str:
        return f"run {self._ctx.run_id}"

    # --- entry point ----------------------------------------------------------------------

    def apply(self, proposals: ProposalSet) -> ApplyReport:
        """Validate the whole set, then execute it (or only preview it in dry-run mode)."""
        ordered = self._validator.ordered(list(proposals.proposals))
        ordered = [self._text.prepare(p) for p in ordered]
        if self._ctx.dry_run:
            preview = DryRunRenderer().render(proposals, ordered)
            DryRunRenderer.publish(preview)
            return ApplyReport(skipped=[p.id for p in ordered], dry_run=True, preview=preview)

        report = ApplyReport()
        blocked: set[str] = set()
        for p in ordered:
            if blocked.intersection(p.depends_on):
                log.warning("skipping %s (%s): a prerequisite failed", p.id, p.kind)
                report.skipped.append(p.id)
                blocked.add(p.id)
                continue
            try:
                output = self._handlers[p.kind](p)
            except PrwrightError as exc:
                log.error("proposal %s (%s) failed: %s", p.id, p.kind, exc)
                report.failed[p.id] = str(exc)
                blocked.add(p.id)
                continue
            report.done.append(p.id)
            if output:
                report.outputs[p.id] = output
        return report

    # --- state helpers --------------------------------------------------------------------

    def _default_state(self, issue: int) -> BotState:
        """The state of an issue that has no status comment yet (SPEC 6.1)."""
        parent = self._github.get_parent(issue)
        if parent is None:
            return BotState(issue=issue, role=Role.SINGLE)
        return BotState(issue=issue, role=Role.SLICE, parent=parent.number)

    def _load(self, issue: int) -> tuple[BotState, int | None]:
        """The current state and its revision (None when no status comment exists)."""
        loaded = self._store.load(issue)
        if loaded is None:
            return self._default_state(issue), None
        return loaded.state, loaded.state.revision

    def _save(self, state: BotState, revision: int | None, status_line: str = "") -> int:
        return self._store.save(state, expected_revision=revision, status_line=status_line)

    # --- handlers -------------------------------------------------------------------------

    def _upsert_status(self, p: UpsertStatusComment) -> dict[str, Any]:
        """Deep-merge `state_patch` into the state, re-validate and save (SPEC 4.2)."""
        state, revision = self._load(p.issue)
        patch = dict(p.state_patch)
        phase = patch.pop("phase", None)
        merged = deep_merge(state.model_dump(mode="json", by_alias=True), patch)
        try:
            new_state = BotState.model_validate(merged)
            if phase is not None:
                new_state.move_to(Phase(phase), by=self._actor)
        except (ValidationError, ValueError) as exc:
            raise ContractViolation(f"state patch for #{p.issue} is invalid: {exc}") from exc
        comment_id = self._save(new_state, revision, p.status_line)
        return {"comment_id": comment_id}

    def _upsert_brief(self, p: UpsertBriefComment) -> dict[str, Any]:
        """PATCH the known brief comment or create one, then cache its id in the state."""
        state, revision = self._load(p.issue)
        comment_id = state.brief.comment_id if state.brief else None
        if comment_id is None:
            comment_id = self._find_brief_comment(p.issue)
        if comment_id is not None:
            self._github.update_comment(comment_id, p.body)
        else:
            comment_id = self._github.create_comment(p.issue, p.body)
        if state.brief is not None:
            state.brief.comment_id = comment_id
        else:
            status = p.body.split("\n", 1)[0].removeprefix("STATUS:").strip()
            try:
                state.brief = BriefInfo.model_validate(
                    {"status": status, "comment_id": comment_id, "at": utcnow()}
                )
            except ValidationError as exc:
                raise ContractViolation(f"brief STATUS line is invalid: {status!r}") from exc
        self._save(state, revision)
        return {"comment_id": comment_id}

    def _find_brief_comment(self, issue: int) -> int | None:
        """Resume after a partial apply: the newest bot comment carrying the brief marker."""
        bot = self._ctx.config.identity.bot_login
        ids = [
            c.id
            for c in self._github.list_comments(issue)
            if c.author == bot and BRIEF_MARKER in c.body
        ]
        return max(ids, default=None)

    def _post_report(self, p: PostReportComment) -> dict[str, Any]:
        """`mention_owner` adds the one mention the neutralizer would otherwise disarm."""
        body = f"@{self._ctx.config.repository.owner} {p.body}" if p.mention_owner else p.body
        return {"comment_id": self._github.create_comment(p.issue, body)}

    def _project_labels(self, p: ProjectLabels) -> dict[str, Any]:
        change = project_issue_labels(self._github, self._store, p.issue)
        return {"added": sorted(change.add), "removed": sorted(change.remove)}

    def _create_slices(self, p: CreateSlices) -> dict[str, Any]:
        """Create only the missing slices, found by marker, and link them (SPEC 5.5, R22)."""
        parent = self._github.get_issue(p.parent)
        total = len(p.slices)
        existing: dict[int, Issue] = {}
        for sub in self._github.list_sub_issues(p.parent):
            for k in range(1, total + 1):
                if slice_marker(p.parent, k, total) in sub.body:
                    existing.setdefault(k, sub)
        refs: list[SliceRef] = []
        previous: Issue | None = None
        wrote = False
        for k, spec in enumerate(p.slices, start=1):
            issue = existing.get(k)
            if issue is None:
                if wrote:
                    self._sleep(SLICE_SPACING_SECONDS)
                issue = self._create_task(
                    title=self._cap_title(f"[{k}/{total}] {spec.title}"),
                    body=(
                        f"Part {k} of {total} of #{parent.number} ({parent.title}).\n"
                        f"{spec.body}\n\n{slice_marker(parent.number, k, total)}"
                    ),
                    type_name=self._ctx.config.split.slice_issue_type,
                )
                wrote = True
            wrote = self._link(parent.number, issue, previous) or wrote
            refs.append(SliceRef(k=k, issue=issue.number, id=issue.id, title=spec.title))
            previous = issue

        state, revision = self._load(parent.number)
        state.role = Role.PARENT
        state.parent = None
        state.slices = refs
        if p.base_sha:
            state.split_base_sha = p.base_sha
        self._save(state, revision)
        return {"slices": [r.issue for r in refs]}

    def _create_fix_slice(self, p: CreateFixSlice) -> dict[str, Any]:
        """Create a `[fix r]` slice blocked by the parent's last slice (SPEC 5.5, 6.6)."""
        marker = validation_marker(p.round)
        subs = self._github.list_sub_issues(p.parent)
        issue = next((s for s in subs if marker in s.body), None)
        if issue is None:
            blocker = subs[-1] if subs else None
            title = p.title if p.title.startswith("[fix") else f"[fix {p.round}] {p.title}"
            issue = self._create_task(
                title=self._cap_title(title),
                body=f"Fix for #{p.parent} (validation round {p.round}).\n{p.body}\n\n{marker}",
                type_name=self._ctx.config.cascade.fix_issue_type,
            )
        else:
            index = subs.index(issue)
            blocker = subs[index - 1] if index > 0 else None
        self._link(p.parent, issue, blocker)

        state, revision = self._load(p.parent)
        if issue.number not in state.validation.fix_slices:
            state.validation.fix_slices.append(issue.number)
        self._save(state, revision)
        return {"issue": issue.number}

    def _create_follow_up_issue(self, p: CreateFollowUpIssue) -> dict[str, Any]:
        """Open the issue that builds `feature`'s follow-ups, approved as the feature was.

        Found again by marker, so a repeated apply neither duplicates it nor re-dispatches
        a brief that already started. The issue's own follow-ups are only posted.
        """
        feature = self._store.load(p.feature)
        if feature is None or feature.state.approved is None:
            raise GateRejection(f"create_follow_up_issue: #{p.feature} is not an approved feature")
        if feature.state.follow_ups_of is not None:
            raise GateRejection(f"create_follow_up_issue: #{p.feature} already builds follow-ups")
        marker = follow_ups_marker(p.feature)
        issue = next((i for i in self._github.list_open_issues() if marker in i.body), None)
        if issue is None:
            issue = self._create_task(
                title=self._cap_title(p.title),
                body=f"{p.body}\n\n{marker}",
                type_name=self._ctx.config.cascade.fix_issue_type,
            )
        if self._store.load(issue.number) is not None:
            return {"issue": issue.number}
        state = BotState(
            issue=issue.number,
            role=Role.SINGLE,
            approved=Approval(by=feature.state.approved.by, at=utcnow()),
            follow_ups_of=p.feature,
        )
        state.move_to(Phase.PLANNING, by=self._actor)
        self._save(state, None, f"approved automatically (follow-ups of #{p.feature})")
        project_issue_labels(self._github, self._store, issue.number)
        ref = self._ctx.config.repository.default_branch
        self._dispatcher.dispatch("agent-brief.yml", ref, {"issue": str(issue.number)})
        self._github.create_comment(
            p.feature, f"The open reviewer follow-ups are built in #{issue.number}."
        )
        return {"issue": issue.number}

    def _create_task(self, *, title: str, body: str, type_name: str) -> Issue:
        """POST /issues, then read back the type, which GitHub may drop (R-APPLY-5)."""
        created = self._github.create_issue(title, body, type_name)
        if self._github.get_issue(created.number).type_name != type_name:
            log.warning("issue #%d was created without type %s", created.number, type_name)
        return created

    def _link(self, parent: int, child: Issue, blocker: Issue | None) -> bool:
        """Ensure the sub-issue link and the `blocked_by` link; verify both (R-APPLY-5).

        Returns True when a write was made.
        """
        wrote = False
        if child.number not in {s.number for s in self._github.list_sub_issues(parent)}:
            self._github.add_sub_issue(parent, child.id)
            wrote = True
        if blocker is not None and blocker.number not in self._blockers(child.number):
            self._github.add_blocked_by(child.number, blocker.id)
            wrote = True
        if child.number not in {s.number for s in self._github.list_sub_issues(parent)}:
            raise GitHubError(f"sub-issue link #{parent} -> #{child.number} did not stick")
        if blocker is not None and blocker.number not in self._blockers(child.number):
            raise GitHubError(f"#{child.number} blocked_by #{blocker.number} did not stick")
        return wrote

    def _blockers(self, n: int) -> set[int]:
        return {b.number for b in self._github.list_blocked_by(n)}

    def _cap_title(self, title: str) -> str:
        return truncate_title(title, self._ctx.config.split.title_max_chars)

    def _close_issue(self, p: CloseIssue) -> None:
        """Close a parent `completed`, and only after an `accept` verdict (R-APPLY-1)."""
        loaded = self._store.load(p.issue)
        if loaded is None or loaded.state.role != Role.PARENT:
            raise GateRejection(f"close_issue #{p.issue}: only a managed parent may be closed")
        if loaded.state.validation.last_verdict != "accept":
            raise GateRejection(f"close_issue #{p.issue}: no accept verdict recorded")
        self._github.close_issue(p.issue, p.reason)

    def _push_branch(self, p: PushBranch) -> dict[str, Any]:
        """Re-apply the gated patch on `base_sha`, commit as the App and push with a lease."""
        if self._git is None:
            raise ConfigError("push_branch needs a git working copy")
        if p.branch != self._ctx.branch_for(p.issue):
            raise GateRejection(f"push_branch: {p.branch!r} is not the branch of #{p.issue}")
        patch_dir = self._patch_dir.resolve()
        patch = (patch_dir / p.patch_file).resolve()
        if not patch.is_relative_to(patch_dir) or not patch.is_file():
            raise GateRejection(f"push_branch: patch file {p.patch_file!r} is not in the run dir")

        if not self._git.has_commit(p.base_sha):  # master moved after the job checked out
            self._git.fetch_commit(f"{self._ctx.repo_url}.git", p.base_sha, self._push_token)
        self._git.checkout_detached(p.base_sha)
        if not self._git.apply_patch(patch):
            raise PublishError(f"patch no longer applies on {p.base_sha[:12]}")
        bot = self._ctx.config.identity.bot_login
        head = self._git.commit(p.commit_message, bot, f"{bot}@users.noreply.github.com")
        lease = self._git.out("rev-parse", "HEAD~1") if p.is_fix else ""
        self._git.push(f"{self._ctx.repo_url}.git", p.branch, self._push_token, lease)
        return {"head_sha": head}

    def _open_pr(self, p: OpenPr) -> dict[str, Any]:
        """Open the PR (or adopt the open one from an earlier attempt) and record it."""
        pr = self._github.find_pr_by_head(p.head)
        if pr is not None and pr.is_open:
            self._github.update_pr_body(pr.number, p.body)
        else:
            pr = self._github.create_pr(p.title, p.head, p.base, p.body, p.draft)
        self._sync_pr_labels(pr.number, pr.labels, p.labels)

        loaded = self._store.load(p.issue)
        if loaded is not None:
            state = loaded.state
            state.pr = PrInfo(number=pr.number, branch=p.head, head_sha=pr.head_sha, draft=p.draft)
            self._save(state, state.revision)
        return {"pr": pr.number}

    def _update_pr(self, p: UpdatePr) -> None:
        self._github.update_pr_body(p.pr, p.body)
        self._sync_pr_labels(p.pr, self._github.get_pr(p.pr).labels, p.labels)

    def _sync_pr_labels(self, n: int, current: tuple[str, ...], labels: Iterable[str]) -> None:
        desired = frozenset(labels)
        apply_labels(self._github, n, current, desired, lambda: self._github.get_pr(n).labels)

    def _mark_ready(self, p: MarkReady) -> None:
        self._github.mark_ready_for_review(p.pr)

    def _tick_criteria(self, p: TickCriteria) -> dict[str, Any]:
        """Tick proved criteria on the brief and on the issue (SPEC 5.3).

        A brief `AC-n` also ticks the issue criteria its `(issue n, m)` suffix names. Only
        `[ ]` -> `[x]` may change: any other difference in the owner's text is refused.
        """
        items = set(p.items)
        if p.brief_acs:
            comment = self._own_brief_comment(p.issue)
            if comment is not None:
                ticked = tick_brief(comment.body, p.brief_acs)
                self._check_ticks(comment.body, ticked, f"the brief of #{p.issue}")
                if ticked != comment.body:
                    self._github.update_comment(comment.id, ticked)
                for ac_id, text in brief_criteria(comment.body):
                    if ac_id in p.brief_acs:
                        items.update(covered_items(text))
        if items:
            issue = self._github.get_issue(p.issue)
            body = tick_issue_items(issue.body, items)
            self._check_ticks(issue.body, body, f"#{p.issue}")
            if body != issue.body:
                self._github.update_issue_body(p.issue, body)
        return {"brief": sorted(p.brief_acs), "items": sorted(items)}

    def _own_brief_comment(self, issue: int) -> Comment | None:
        """The issue's brief, only if this bot wrote it."""
        loaded = self._store.load(issue)
        comment_id = loaded.state.brief.comment_id if loaded and loaded.state.brief else None
        if comment_id is None:
            comment_id = self._find_brief_comment(issue)
        comment = self._github.get_comment(comment_id) if comment_id is not None else None
        if comment is None or comment.author != self._ctx.config.identity.bot_login:
            return None
        return comment

    @staticmethod
    def _check_ticks(before: str, after: str, where: str) -> None:
        if not only_ticks_changed(before, after):
            raise GateRejection(f"tick_criteria: {where} would change more than checkboxes")

    def _convert_to_draft(self, p: ConvertToDraft) -> None:
        pr = self._github.get_pr(p.pr)
        issue = parse_agent_branch(pr.head_branch)
        if issue is None or pr.head_branch != self._ctx.branch_for(issue) or pr.cross_repo:
            raise GateRejection(f"convert_to_draft: #{p.pr} is not an agent PR")
        self._github.convert_to_draft(p.pr)

    def _merge_pr(self, p: MergePr) -> dict[str, Any]:
        """Re-check every precondition against live data, then merge (R-MERGE-1).

        Only with `ci.auto_merge` on, and only the open, ready, same-repo agent PR of
        `issue` into the default branch, still at the head CI passed on, labelled
        ready-for-human and recorded as approved by the reviewer. The branch is deleted
        afterwards, because an existing agent branch blocks a later publication.
        """
        cfg = self._ctx.config
        branch = self._ctx.branch_for(p.issue)
        pr = self._github.get_pr(p.pr)
        loaded = self._store.load(p.issue)
        last_result = loaded.state.pr.last_result if loaded and loaded.state.pr else None
        problems = [
            ("ci.auto_merge is off", not cfg.ci.auto_merge),
            ("the PR is not open", not pr.is_open),
            ("the PR is a draft", pr.draft),
            ("the PR comes from another repository", pr.cross_repo),
            (f"head branch is not {branch}", pr.head_branch != branch),
            ("base is not the default branch", pr.base_branch != cfg.repository.default_branch),
            ("the head moved after CI passed", pr.head_sha != p.head_sha),
            ("the PR is not labelled ready-for-human", Label.READY_FOR_HUMAN not in pr.labels),
            ("the reviewer did not approve", last_result != "approved"),
        ]
        failed = [text for text, bad in problems if bad]
        if failed:
            raise GateRejection(f"merge_pr #{p.pr}: {'; '.join(failed)}")
        self._github.merge_pr(p.pr, p.head_sha, cfg.ci.merge_method)
        self._github.delete_branch(branch)
        return {"merged": p.pr}

    def _rerun_failed_jobs(self, p: RerunFailedJobs) -> None:
        """Needs `actions: write`, which the dispatch token (GITHUB_TOKEN) has."""
        self._dispatcher.rerun_failed_jobs(p.run_id)

    def _add_reaction(self, p: AddReaction) -> None:
        self._github.add_reaction(p.comment_id, p.content)

    def _dispatch(self, p: Dispatch) -> None:
        """`workflow_dispatch` on the default branch, normally with GITHUB_TOKEN (R-ID-1)."""
        ref = self._ctx.config.repository.default_branch
        self._dispatcher.dispatch(p.workflow, ref, dict(p.inputs))

    def _noop(self, p: Noop) -> None:
        log.info("noop %s: %s", p.id, p.reason)
