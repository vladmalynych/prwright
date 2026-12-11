"""`validate(parent)`: the acceptance check of a finished split (README 6.6, contract 5.8).

`ValidateStep.run` executes in the work job without a write token: it runs the
checks on the default-branch HEAD and the acceptance agent, and writes `report.md`
(the verdict), `checks.log` and `run.json`. `ValidateStep.apply` re-derives the
criterion ids from GitHub, re-parses the verdict and returns the `ProposalSet`.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from prwright.checks import CheckReport, CheckRunner
from prwright.context import RunContext
from prwright.contracts.acceptance import AcceptanceVerdict, parse_acceptance
from prwright.contracts.split import truncate_title
from prwright.criteria import issue_criteria
from prwright.engines.base import AgentEngine
from prwright.errors import ContractViolation
from prwright.gates import is_full_sha
from prwright.git import GitRepo
from prwright.markers import BRIEF_MARKER, LEGACY_BRIEF_MARKER, validation_marker
from prwright.models import Issue
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import CloseIssue, CreateFixSlice, ProposalSet, TickCriteria
from prwright.sanitize import Sanitizer
from prwright.secrets import SecretScanner
from prwright.state import HaltReason, Phase, Role
from prwright.steps.artifacts import (
    CheckEntry,
    EngineInfo,
    RoundRecord,
    RunArtifacts,
    RunMeta,
    RunRecord,
    RunTarget,
)
from prwright.steps.support import (
    AgentCaller,
    BriefLookup,
    ProposalBuilder,
    acceptance_items,
    build_follow_ups,
    halt_patch,
    load_state,
    open_follow_ups,
    repair_prompt,
    snapshot_controls,
)

FIX_TITLE_PREFIX = "[fix "
MAX_LOG_LINES = 150
MAX_STAT_LINES = 200


@dataclass(frozen=True)
class Criterion:
    id: str  # P-AC-n or S<k>-AC-n
    text: str


@dataclass(frozen=True)
class SliceCriteria:
    k: int
    issue: Issue
    merged_pr: int | None
    criteria: tuple[Criterion, ...]


@dataclass(frozen=True)
class CriteriaSet:
    """Every criterion the acceptance agent must decide, in input order (V-ACC-2)."""

    parent: tuple[Criterion, ...]
    slices: tuple[SliceCriteria, ...]

    @property
    def ids(self) -> list[str]:
        return [c.id for c in self.parent] + [c.id for s in self.slices for c in s.criteria]


#: The parent's criteria, numbered P-AC-n in this order (README 5.1, 5.8).
parent_acceptance_criteria = issue_criteria


class CriteriaCollector:
    """Numbers the criteria of README 5.8 from the parent body and each slice brief."""

    def __init__(self, ctx: RunContext) -> None:
        self._ctx = ctx

    def collect(self, parent: Issue) -> CriteriaSet:
        parent_items = tuple(
            Criterion(f"P-AC-{n}", text)
            for n, text in enumerate(parent_acceptance_criteria(parent.body), start=1)
        )
        lookup = BriefLookup(self._ctx)
        slices = []
        for k, sub in enumerate(self._ctx.github.list_sub_issues(parent.number), start=1):
            brief = lookup.find(sub.number, load_state(self._ctx, sub.number, Role.SLICE)) or ""
            criteria = tuple(
                Criterion(f"S{k}-{item.split(':', 1)[0]}", item.split(":", 1)[1].strip())
                for item in acceptance_items(brief)
            )
            pr = self._ctx.github.find_pr_by_head(self._ctx.branch_for(sub.number))
            merged = pr.number if pr is not None and pr.merged else None
            slices.append(SliceCriteria(k=k, issue=sub, merged_pr=merged, criteria=criteria))
        return CriteriaSet(parent=parent_items, slices=tuple(slices))


class ValidateStep:
    """Validates a parent once every slice is merged (README 6.6)."""

    def __init__(
        self,
        ctx: RunContext,
        engine: AgentEngine,
        checks: CheckRunner,
        git: GitRepo,
        *,
        scanner: SecretScanner | None = None,
    ) -> None:
        self._ctx = ctx
        self._engine = engine
        self._checks = checks
        self._git = git
        self._scanner = scanner or SecretScanner([], ctx.config.secrets)

    # --- work job ---------------------------------------------------------------------

    def run(self, parent: int, out_dir: Path) -> RunRecord:
        cfg = self._ctx.config
        artifacts = RunArtifacts(out_dir)
        snapshot_controls(self._engine, self._git.path)
        head = self._git.head_sha()
        state = load_state(self._ctx, parent, Role.PARENT)
        base = state.split_base_sha if state.split_base_sha else head
        record = RunRecord(
            run=RunMeta(id=self._ctx.run_id, url=self._ctx.run_url, workflow="agent-validate"),
            target=RunTarget(repo=self._ctx.repo, kind="validate", issue=parent),
            base_sha=base,
            head_sha=head,
            engine=EngineInfo(name=self._engine.name, model=cfg.agents.acceptance.model),
        )
        artifacts.checkpoint(record)
        if not self._checks.run_setup(cfg.setup).passed:
            record.reason = "setup_failed"
            record.finish()
            artifacts.checkpoint(record)
            return record

        checks = self._checks.run()
        record.last_checks = "passed" if checks.passed else "failed"
        record.rounds.append(_checks_round(checks))
        artifacts.write_text(RunArtifacts.CHECKS_LOG, checks.feedback)

        issue = self._ctx.github.get_issue(parent)
        criteria = CriteriaCollector(self._ctx).collect(issue)
        record.criteria = criteria.ids
        sanitizer = Sanitizer(cfg.sanitizer, cfg.repository.owner)
        input_file = out_dir / "inputs" / "acceptance.md"
        input_file.parent.mkdir(parents=True, exist_ok=True)
        input_file.write_text(
            self._input_text(
                issue,
                state_brief=BriefLookup(self._ctx).find(parent, state),
                criteria=criteria,
                checks=checks,
                base=base,
                head=head,
                sanitizer=sanitizer,
            ),
            encoding="utf-8",
        )
        record.sanitizer = sanitizer.counts
        artifacts.checkpoint(record)

        text = self._ask_acceptance(record, input_file, criteria.ids, checks.passed)
        record.finish()
        artifacts.checkpoint(record, report=text)
        return record

    def _ask_acceptance(
        self, record: RunRecord, input_file: Path, ids: list[str], checks_passed: bool
    ) -> str:
        """Run the agent with one repair re-prompt (V-ACC-4). Sets `record.result`."""
        caller = AgentCaller(self._engine, self._ctx.config.agents.acceptance, self._git.path)
        title = f"validate #{record.target.issue}"
        call = caller.call(
            n=0,
            phase="acceptance",
            prompt=self._ctx.config.prompts.accept,
            title=title,
            attachments=[input_file],
        )
        record.rounds.append(call.record)
        for attempt in range(2):
            if not call.result.ok:
                record.result, record.reason = "error", f"acceptance_{call.result.status}"
                return call.result.final_text
            try:
                verdict = parse_acceptance(call.result.final_text, ids, checks_passed)
            except ContractViolation as exc:
                call.record.violation = str(exc)
                if attempt == 0:
                    call = caller.call(
                        n=0,
                        phase="acceptance",
                        prompt=repair_prompt(str(exc)),
                        title=f"{title} (repair)",
                        session=call.result.session_id,
                    )
                    record.rounds.append(call.record)
                continue
            call.record.verdict = verdict.decision
            record.result, record.reason = verdict.decision, None
            return call.result.final_text
        record.result, record.reason = "error", "contract_violation"
        return call.result.final_text

    def _input_text(
        self,
        parent: Issue,
        *,
        state_brief: str | None,
        criteria: CriteriaSet,
        checks: CheckReport,
        base: str,
        head: str,
        sanitizer: Sanitizer,
    ) -> str:
        """The acceptance input file of README 5.8."""
        cfg = self._ctx.config
        lines = ["## Parent issue", sanitizer.clean_issue_body(parent.body), ""]
        lines += ["### Parent acceptance criteria"]
        lines += [f"- {c.id}: {c.text}" for c in criteria.parent] or ["None."]
        brief = "\n".join(
            line
            for line in (state_brief or "").split("\n")
            if line not in (BRIEF_MARKER, LEGACY_BRIEF_MARKER)
        )
        lines += ["", "## Split plan", brief.strip() or "None.", "", "## Slice acceptance criteria"]
        fixes = []
        for s in criteria.slices:
            merged = f", merged in PR #{s.merged_pr}" if s.merged_pr else ""
            lines.append(f"### {s.issue.title} (#{s.issue.number}{merged})")
            lines += [f"- {c.id}: {c.text}" for c in s.criteria] or ["None."]
            if s.issue.title.startswith(FIX_TITLE_PREFIX):
                fixes.append(f"- #{s.issue.number} {s.issue.title}")
        lines += ["", "## Fix slices so far", *(fixes or ["None."]), ""]
        lines.append(f"## Check results on {cfg.repository.default_branch} @ {head[:12]}")
        for r in checks.results:
            status = "timed out" if r.timed_out else f"exit {r.exit_code}"
            lines.append(f"{r.command} ({status})")
        lines += [
            "",
            "## Range",
            f"base {base} head {head}   (inspect with git diff/log; a stat is attached below)",
            self._git.diff_stat(base, head, MAX_STAT_LINES) if base != head else "",
        ]
        return "\n".join(lines).rstrip() + "\n"

    # --- apply job --------------------------------------------------------------------

    def apply(self, in_dir: Path) -> ProposalSet:
        artifacts = RunArtifacts(in_dir)
        record = artifacts.read_run()
        number = record.target.issue
        out = ProposalBuilder("validate", self._ctx.run_id, {"parent": number})
        if record.target.kind != "validate":
            raise ContractViolation(f"run.json is a {record.target.kind} run, not validate")

        parent = self._ctx.github.get_issue(number)
        state = load_state(self._ctx, number, Role.PARENT)
        text = artifacts.read_text(RunArtifacts.REPORT)
        if record.result == "error" or text is None:
            reason = (
                HaltReason.INFRA_ERROR
                if (record.reason or "").startswith(("acceptance_", "setup"))
                else HaltReason.CONTRACT_VIOLATION
            )
            out.halt(number, reason, f"validation of #{number} failed: {record.reason}")
            return out.set
        if self._scanner.find(text):
            out.halt(
                number,
                HaltReason.SECRET_DETECTED,
                "secret detected in the acceptance verdict",
                line="failed: secret_detected",
            )
            return out.set
        head = record.head_sha or ""
        criteria = CriteriaCollector(self._ctx).collect(parent)
        try:
            if not is_full_sha(head):
                raise ContractViolation("run.json has no full head SHA")
            verdict = parse_acceptance(text, criteria.ids, record.last_checks == "passed")
        except ContractViolation as exc:
            out.halt(number, HaltReason.CONTRACT_VIOLATION, str(exc))
            return out.set

        neutralizer = OutputNeutralizer(self._ctx.config.output, self._ctx.repo)
        round_ = state.validation.rounds + 1
        validation = state.validation.model_dump(mode="json")
        validation["last_verdict"] = verdict.decision
        comment = _validation_comment(verdict, round_, head, record.last_checks, neutralizer)

        if verdict.accepted:
            validation["validated_sha"] = head
            status = out.status_and_labels(
                number, {"validation": validation, "phase": Phase.DONE.value}
            )
            out.report(number, comment)
            passed = tuple(
                int(r.criterion.removeprefix("P-AC-"))
                for r in verdict.results
                if r.outcome == "PASS" and r.criterion.startswith("P-AC-")
            )
            if passed:
                out.set.add(
                    TickCriteria(
                        id=out.set.next_id(), issue=number, items=passed, depends_on=(status,)
                    )
                )
            items = open_follow_ups(
                self._ctx.github.list_comments(number), self._ctx.config.identity.bot_login
            )
            build_follow_ups(self._ctx, out.set, number, state, items, depends_on=(status,))
            out.set.add(CloseIssue(id=out.set.next_id(), issue=number, depends_on=(status,)))
        elif state.validation.rounds < self._ctx.config.cascade.max_validation_rounds:
            validation["rounds"] = round_
            status = out.status_and_labels(
                number, {"validation": validation, "phase": Phase.ADVANCING.value}
            )
            out.report(number, comment)
            fix = out.set.add(
                self._fix_slice(out.set, parent, round_, verdict, record, artifacts, neutralizer)
            )
            out.advance(number, depends_on=(fix, status))
        else:
            patch: dict[str, Any] = {"validation": validation}
            patch.update(
                halt_patch(
                    HaltReason.VALIDATION_EXHAUSTED,
                    f"rejected after {state.validation.rounds} fix round(s)",
                )
            )
            out.status_and_labels(number, patch)
            out.report(number, comment)
        return out.set

    def _fix_slice(
        self,
        proposals: ProposalSet,
        parent: Issue,
        round_: int,
        verdict: AcceptanceVerdict,
        record: RunRecord,
        artifacts: RunArtifacts,
        neutralizer: OutputNeutralizer,
    ) -> CreateFixSlice:
        """One `[fix r]` sub-issue whose ACs are the FAIL criteria (README 5.5, 6.6)."""
        cfg = self._ctx.config
        failures = verdict.failures
        if failures:
            summary = "Unmet " + ", ".join(f.criterion for f in failures)
        else:
            summary = f"Failing checks on {cfg.repository.default_branch}"
        title = truncate_title(f"[fix {round_}] {summary}", cfg.split.title_max_chars)

        lines = [
            f"Fix round {round_} of #{parent.number} ({parent.title}).",
            "",
            "### Acceptance criteria",
        ]
        for n, failure in enumerate(failures, start=1):
            detail = failure.detail.replace("\n", "\n  ")
            lines.append(f"- [ ] AC-{n}: {failure.criterion}: {detail}")
        if not failures:
            lines.append(
                f"- [ ] AC-1: every configured check passes on {cfg.repository.default_branch}"
            )
        log = artifacts.read_text(RunArtifacts.CHECKS_LOG) or ""
        if record.last_checks != "passed" and log.strip():
            tail = "\n".join(log.strip().splitlines()[-MAX_LOG_LINES:])
            lines += ["", "### Failing checks", "```text", tail.replace("```", "'''"), "```"]
        return CreateFixSlice(
            id=proposals.next_id(),
            parent=parent.number,
            round=round_,
            title=title,
            body=neutralizer.neutralize("\n".join(lines)),
        )


def _checks_round(report: CheckReport) -> RoundRecord:
    return RoundRecord(
        n=0,
        phase="checks",
        duration_s=round(sum(r.duration_s for r in report.results), 1),
        status="passed" if report.passed else "failed",
        results=[
            CheckEntry(
                name=r.name,
                command=r.command,
                exit=r.exit_code,
                timed_out=r.timed_out,
                duration_s=r.duration_s,
                rerun=r.reran,
            )
            for r in report.results
        ],
    )


def _validation_comment(
    verdict: AcceptanceVerdict,
    round_: int,
    head: str,
    last_checks: str,
    neutralizer: OutputNeutralizer,
) -> str:
    """The `validation v1` comment with the per-criterion table (README 5.9, 6.6)."""
    forced = " (forced: the checks failed)" if verdict.forced_by_checks else ""
    rows = [
        f"| {r.criterion} | {r.outcome} | {_cell(neutralizer.neutralize(r.detail))} |"
        for r in verdict.results
    ]
    return (
        "\n".join(
            [
                f"### Acceptance validation, round {round_}",
                "",
                f"**{verdict.decision}**{forced} at `{head[:12]}`; checks {last_checks}.",
                "",
                "| Criterion | Result | Evidence |",
                "| --- | --- | --- |",
                *rows,
                "",
                validation_marker(round_),
            ]
        )
        + "\n"
    )


def _cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\n", "<br>")
