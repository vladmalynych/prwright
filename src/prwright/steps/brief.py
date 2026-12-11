"""`brief run` / `brief apply` (README 6.2, with the formats of 5.2-5.5).

`BriefStep.run` executes in the work job without a write token: it builds
`issue.json`, calls the enhancer and writes `brief.md` and `run.json`.
`BriefStep.apply` re-validates those files as untrusted input and returns the
`ProposalSet` the Applier executes.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from prwright.context import RunContext
from prwright.contracts.brief import Brief, parse_brief
from prwright.contracts.split import SplitPlan, parse_split
from prwright.criteria import brief_criteria, coverage_problem, issue_criteria
from prwright.engines.base import AgentEngine
from prwright.errors import ContractViolation
from prwright.gates import is_full_sha
from prwright.git import GitRepo
from prwright.markers import BRIEF_MARKER, LEGACY_BRIEF_MARKER
from prwright.models import Issue
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import CreateSlices, ProposalSet, SliceSpec, UpsertBriefComment
from prwright.sanitize import Sanitizer
from prwright.secrets import SecretScanner
from prwright.state import HaltReason, Phase, Role, utcnow
from prwright.steps.artifacts import EngineInfo, RunArtifacts, RunMeta, RunRecord, RunTarget
from prwright.steps.support import (
    AgentCaller,
    BriefLookup,
    ProposalBuilder,
    halt_patch,
    load_state,
    repair_prompt,
    snapshot_controls,
)

ISSUE_JSON = "issue.json"

_HALT_FOR_STATUS = {
    "plan:needs-info": HaltReason.NEEDS_INFO,
    "plan:blocked": HaltReason.BLOCKED,
}


class IssueContextBuilder:
    """Builds the enhancer's `issue.json` (README 5.2) from sanitised GitHub data."""

    def __init__(self, ctx: RunContext, sanitizer: Sanitizer) -> None:
        self._ctx = ctx
        self._sanitizer = sanitizer

    def build(self, issue: Issue, parent: Issue | None, note: str | None) -> dict[str, Any]:
        github = self._ctx.github
        comments = self._sanitizer.filter_comments(github.list_comments(issue.number))
        context: dict[str, Any] = {
            "number": issue.number,
            "url": f"{self._ctx.repo_url}/issues/{issue.number}",
            "state": issue.state.upper(),
            "title": self._clean(issue.title),
            "body": self._sanitizer.clean_issue_body(issue.body),
            "author": {"login": issue.author},
            "labels": [{"name": name} for name in issue.labels],
            "comments": [
                {
                    "author": {"login": c.author},
                    "body": self._sanitizer.clean_comment(c).body,
                    "createdAt": c.created_at.isoformat(),
                }
                for c in comments
            ],
            "parent": self._parent(parent),
            "earlier_slices": self._earlier_slices(issue, parent),
        }
        if note:
            context["owner_note"] = self._clean(note)
        return context

    def _parent(self, parent: Issue | None) -> dict[str, Any] | None:
        if parent is None:
            return None
        state = load_state(self._ctx, parent.number, Role.PARENT)
        brief = BriefLookup(self._ctx).find(parent.number, state)
        return {
            "number": parent.number,
            "title": self._clean(parent.title),
            "brief": self._sanitizer.clean_issue_body(_drop_marker(brief)) if brief else "",
        }

    def _earlier_slices(self, issue: Issue, parent: Issue | None) -> list[dict[str, Any]]:
        """Completed siblings before this slice, with the PR that landed each one."""
        if parent is None:
            return []
        earlier: list[dict[str, Any]] = []
        for sibling in self._ctx.github.list_sub_issues(parent.number):
            if sibling.number == issue.number:
                break
            if sibling.is_open or sibling.state_reason != "completed":
                continue
            pr = self._ctx.github.find_pr_by_head(self._ctx.branch_for(sibling.number))
            earlier.append(
                {
                    "number": sibling.number,
                    "title": self._clean(sibling.title),
                    "merged_pr": pr.number if pr is not None and pr.merged else None,
                }
            )
        return earlier

    def _clean(self, text: str) -> str:
        return self._sanitizer.clean_text(text, self._ctx.config.sanitizer.max_comment_bytes)


def _drop_marker(brief: str) -> str:
    """Remove the bot's own marker line so the sanitizer does not count it as hidden."""
    lines = brief.split("\n")
    return "\n".join(line for line in lines if line not in (BRIEF_MARKER, LEGACY_BRIEF_MARKER))


class BriefStep:
    """Plans one issue with the enhancer agent (README 6.2)."""

    def __init__(
        self,
        ctx: RunContext,
        engine: AgentEngine,
        *,
        scanner: SecretScanner | None = None,
    ) -> None:
        self._ctx = ctx
        self._engine = engine
        self._scanner = scanner or SecretScanner([], ctx.config.secrets)

    # --- work job ---------------------------------------------------------------------

    def run(self, issue: int, out_dir: Path, note: str | None = None) -> RunRecord:
        """Build `issue.json`, call the enhancer, validate, and write the artifacts."""
        cfg = self._ctx.config
        artifacts = RunArtifacts(out_dir)
        base_sha = GitRepo(self._ctx.workdir).head_sha()
        snapshot_controls(self._engine, self._ctx.workdir)

        subject = self._ctx.github.get_issue(issue)
        parent = self._ctx.github.get_parent(issue)
        record = RunRecord(
            run=RunMeta(id=self._ctx.run_id, url=self._ctx.run_url, workflow="agent-brief"),
            target=RunTarget(
                repo=self._ctx.repo,
                kind="brief",
                issue=issue,
                parent=parent.number if parent else None,
            ),
            base_sha=base_sha,
            engine=EngineInfo(name=self._engine.name, model=cfg.agents.enhancer.model),
        )
        artifacts.checkpoint(record)

        sanitizer = Sanitizer(cfg.sanitizer, cfg.repository.owner)
        context = IssueContextBuilder(self._ctx, sanitizer).build(subject, parent, note)
        record.sanitizer = sanitizer.counts
        issue_json = out_dir / "inputs" / ISSUE_JSON
        issue_json.parent.mkdir(parents=True, exist_ok=True)
        issue_json.write_text(json.dumps(context, indent=2, ensure_ascii=False), encoding="utf-8")

        text, problem = self._ask_enhancer(
            record,
            issue_json,
            has_parent=parent is not None,
            issue_criteria=len(issue_criteria(subject.body)),
        )
        if text is not None:
            artifacts.write_text(RunArtifacts.BRIEF, text)
        if problem is not None:
            record.notes.append(problem)
        record.finish()
        artifacts.checkpoint(record)
        return record

    def _ask_enhancer(
        self, record: RunRecord, issue_json: Path, *, has_parent: bool, issue_criteria: int = 0
    ) -> tuple[str | None, str | None]:
        """Call the enhancer, with one repair re-prompt in the same session (README 6.2 step 5).

        Returns the final text (None if the engine failed) and the remaining problem.
        Sets `record.result` and `record.reason`.
        """
        caller = AgentCaller(self._engine, self._ctx.config.agents.enhancer, self._ctx.workdir)
        prompt = self._ctx.config.prompts.brief.format(
            base_sha=record.base_sha, repo_url=self._ctx.repo_url
        )
        call = caller.call(
            n=0,
            phase="enhancer",
            prompt=prompt,
            title=f"brief #{record.target.issue}",
            attachments=[issue_json],
        )
        record.rounds.append(call.record)
        for attempt in range(2):
            if not call.result.ok:
                record.result, record.reason = "error", f"enhancer_{call.result.status}"
                return None, call.result.error or f"enhancer ended {call.result.status}"
            problem = self.contract_problem(
                call.result.final_text, has_parent=has_parent, issue_criteria=issue_criteria
            )
            if problem is None:
                record.result, record.reason = "ok", None
                return call.result.final_text, None
            if attempt == 0:
                call = caller.call(
                    n=0,
                    phase="enhancer",
                    prompt=repair_prompt(problem),
                    title=f"brief #{record.target.issue} (repair)",
                    session=call.result.session_id,
                )
                call.record.violation = problem
                record.rounds.append(call.record)
        record.result, record.reason = "error", "contract_violation"
        return call.result.final_text, problem

    def contract_problem(
        self, text: str, *, has_parent: bool, issue_criteria: int = 0
    ) -> str | None:
        """The first contract violation in `text` (README 5.3, 5.4), or None.

        A ready brief must cover each of the issue's `issue_criteria` (V-BRIEF-8).
        """
        try:
            brief = parse_brief(text, has_parent=has_parent)
            if brief.is_split:
                parse_split(text, self._ctx.config.split)
        except ContractViolation as exc:
            return str(exc)
        if brief.status == "plan:ready":
            return coverage_problem(brief_criteria(text), issue_criteria)
        return None

    # --- apply job --------------------------------------------------------------------

    def apply(self, in_dir: Path) -> ProposalSet:
        """Re-validate the brief and derive the proposals of README 6.2 `apply`."""
        artifacts = RunArtifacts(in_dir)
        record = artifacts.read_run()
        number = record.target.issue
        github = self._ctx.github
        issue = github.get_issue(number)
        parent = github.get_parent(number)
        state = load_state(self._ctx, number)
        parent_state = load_state(self._ctx, parent.number, Role.PARENT) if parent else None
        cascade = parent.number if parent else number
        approved = (parent_state or state).approved is not None

        out = ProposalBuilder("brief", self._ctx.run_id, {"issue": number})
        text = artifacts.read_text(RunArtifacts.BRIEF)
        if record.result != "ok" or text is None:
            reason = (
                HaltReason.CONTRACT_VIOLATION
                if record.reason == "contract_violation"
                else HaltReason.INFRA_ERROR
            )
            return self._halt(out, number, cascade, reason, f"brief of #{number} failed")
        if self._scanner.find(text):
            return self._halt(
                out,
                number,
                cascade,
                HaltReason.SECRET_DETECTED,
                f"secret detected in the brief of #{number}",
                line="failed: secret_detected",
            )
        try:
            brief = parse_brief(text, has_parent=parent is not None)
            plan = parse_split(text, self._ctx.config.split) if brief.is_split else None
        except ContractViolation as exc:
            return self._halt(out, number, cascade, HaltReason.CONTRACT_VIOLATION, str(exc))

        neutralizer = OutputNeutralizer(self._ctx.config.output, self._ctx.repo)
        brief_id = out.set.add(
            UpsertBriefComment(
                id=out.set.next_id(), issue=number, body=neutralizer.neutralize(brief.posted_body())
            )
        )
        patch = self._state_patch(record, brief, role=state.role, parent=parent)
        halt_reason = _HALT_FOR_STATUS.get(brief.status) if approved else None
        if halt_reason is not None and cascade == number:
            patch.update(halt_patch(halt_reason, f"brief status is {brief.status}"))
        status_id = out.status_and_labels(number, patch, depends_on=(brief_id,))

        if plan is not None:
            slices_id = out.set.add(self._create_slices(out.set, issue, plan, neutralizer))
            if approved:
                out.advance(number, depends_on=(slices_id, status_id))
        elif brief.status == "plan:ready" and approved:
            out.advance(cascade, depends_on=(brief_id, status_id))
        elif halt_reason is not None and cascade != number:
            out.halt(cascade, halt_reason, f"slice #{number} brief is {brief.status}")
        return out.set

    def _state_patch(
        self, record: RunRecord, brief: Brief, *, role: Role, parent: Issue | None
    ) -> dict[str, Any]:
        base_sha = record.base_sha if record.base_sha and is_full_sha(record.base_sha) else None
        if brief.is_split:
            role = Role.PARENT
        elif parent is not None and role != Role.FIX:
            role = Role.SLICE
        patch: dict[str, Any] = {
            "brief": {
                "status": brief.status,
                "base_sha": base_sha,
                "at": utcnow().isoformat(),
                "run_id": self._ctx.run_id,
            },
            "phase": (Phase.PLANNING if brief.is_split else Phase.PLANNED).value,
            "role": role.value,
            "sanitizer": record.sanitizer.model_dump(),
        }
        if parent is not None:
            patch["parent"] = parent.number
        if brief.is_split:
            patch["split_base_sha"] = base_sha
        return patch

    @staticmethod
    def _create_slices(
        proposals: ProposalSet, issue: Issue, plan: SplitPlan, neutralizer: OutputNeutralizer
    ) -> CreateSlices:
        """One spec per slice: the plain title and the neutralised body.

        The Applier renders the README 5.5 form itself (`[k/N]` title prefix,
        `Part k of N of #P` header and slice marker), exactly as
        `SplitPlan.render_slice` would, so the specs carry only the slice content.
        """
        specs = tuple(
            SliceSpec(title=s.title, body=neutralizer.neutralize(s.body)) for s in plan.slices
        )
        return CreateSlices(id=proposals.next_id(), parent=issue.number, slices=specs)

    @staticmethod
    def _halt(
        out: ProposalBuilder,
        issue: int,
        cascade: int,
        reason: HaltReason,
        detail: str,
        *,
        line: str = "",
    ) -> ProposalSet:
        """Halt the cascade target (the parent of a slice, or the issue itself)."""
        out.halt(cascade, reason, detail, line=line)
        if cascade != issue:
            out.labels(issue)
        return out.set
