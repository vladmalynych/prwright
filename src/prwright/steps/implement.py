"""`implement run` (the build loop, SPEC 6.4) and `implement apply` (publish, SPEC 6.5).

`ImplementLoop.run` executes in the work job without a write token. It drives the
developer, the checks and the reviewer, and writes a checkpoint (`run.json`,
`agent.patch`, `report.md`, `result.txt`) after every phase. `ImplementApply.apply`
treats that checkpoint as untrusted: it re-runs the patch gate and the secret scan
and returns the `ProposalSet` the Applier executes.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from prwright.checks import CheckReport, CheckRunner
from prwright.config import parse_duration
from prwright.context import RunContext
from prwright.contracts.verdict import MALFORMED, ReviewVerdict, parse_verdict
from prwright.criteria import brief_criteria, without_coverage
from prwright.engines.base import AgentEngine, AgentResult
from prwright.errors import ContractViolation, InfraError
from prwright.gates import GateReport, PatchGate, is_full_sha, parse_agent_branch
from prwright.git import GitRepo
from prwright.labels import desired_pr_labels
from prwright.markers import report_marker
from prwright.models import Comment, PullRequest, WorkflowRun
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import (
    ConvertToDraft,
    Dispatch,
    MarkReady,
    OpenPr,
    ProposalSet,
    PushBranch,
    UpdatePr,
)
from prwright.sanitize import Sanitizer, strip_invisible, truncate_utf8
from prwright.secrets import SecretScanner
from prwright.state import HaltReason, Phase, utcnow
from prwright.steps.artifacts import (
    CheckEntry,
    CriterionCheck,
    EngineInfo,
    GatesSummary,
    RoundRecord,
    RunArtifacts,
    RunMeta,
    RunRecord,
    RunResult,
    RunTarget,
)
from prwright.steps.pr_body import PrBodyBuilder
from prwright.steps.support import (
    FOLLOW_UPS_STATE_CHARS,
    AgentCaller,
    BriefLookup,
    ProposalBuilder,
    halt_patch,
    load_state,
    repair_prompt,
    snapshot_controls,
)

# Fixed notes of SPEC 6.4.
TIMEOUT_NOTE = "Developer timed out; its partial changes go to checks and review."
INCOMPLETE_NOTE = (
    "Developer did not finish (step limit or no final answer); "
    "its partial changes go to checks and review."
)
NO_PROGRESS_NOTE = "No progress after fix."
CHECKS_FAILED_VERDICT = "VERDICT: changes (checks failed)"
DEFAULT_FIX_REQUEST = "Resolve the unresolved MUST findings in the previous report."
CI_FAILED_CONCLUSIONS = frozenset({"failure", "timed_out"})
MAX_CI_LOG_BYTES = 32_768
REPORT_MARKER_PREFIX = "<!-- prwright:report v1"


# =========================================================================== work job


class ImplementLoop:
    """The build loop of SPEC 6.4 (escalation is out of MVP scope)."""

    def __init__(
        self,
        ctx: RunContext,
        engine: AgentEngine,
        checks: CheckRunner,
        git: GitRepo,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._ctx = ctx
        self._engine = engine
        self._checks = checks
        self._git = git
        self._clock = clock

    def run(
        self,
        issue: int,
        out_dir: Path,
        pr: int | None = None,
        request_comment: int | None = None,
        max_fixes: int | None = None,
        ci_run: int | None = None,
    ) -> RunRecord:
        """Run the loop for `issue` (or a fix on `pr`) and return the final `run.json`.

        A fix is driven by the owner's `/ai-fix` comment, or by `ci_run`: the failed CI run
        of the PR's head, whose failed-job logs the developer gets (SPEC 6.8).
        """
        if out_dir.resolve().is_relative_to(self._git.path.resolve()):
            raise ValueError("out_dir must be outside the working copy: `git add -A` stages it")
        cfg = self._ctx.config
        parent = self._ctx.github.get_parent(issue)
        record = RunRecord(
            run=RunMeta(id=self._ctx.run_id, url=self._ctx.run_url, workflow="agent-implement"),
            target=RunTarget(
                repo=self._ctx.repo,
                kind="fix" if pr is not None else "implement",
                issue=issue,
                parent=parent.number if parent else None,
                pr=pr,
            ),
            engine=EngineInfo(name=self._engine.name, model=cfg.agents.developer.model),
            max_fixes=cfg.loop.max_fixes if max_fixes is None else max_fixes,
        )
        artifacts = RunArtifacts(out_dir)
        artifacts.checkpoint(record, patch=b"", report="")  # seed: result=error (SPEC 5.11)

        # Snapshot trusted controls from the default branch BEFORE any PR head checkout.
        snapshot_controls(self._engine, self._git.path)
        pull = None
        if pr is not None:
            pull = self._ctx.github.get_pr(pr)
            problem = self._pr_problem(pull, issue)
            if problem is not None:
                return self._abort(record, artifacts, f"pr_guard: {problem}")
        ci = None
        if ci_run is not None:
            if pull is None:
                return self._abort(record, artifacts, "ci_guard: a CI fix needs the PR")
            ci = self._ctx.github.get_run(ci_run)
            problem = self._ci_problem(ci, pull)
            if problem is not None:
                return self._abort(record, artifacts, f"ci_guard: {problem}")
        if pull is not None:
            self._git.checkout_detached(pull.head_sha)
        if not self._checks.run_setup(cfg.setup).passed:
            return self._abort(record, artifacts, "setup_failed")

        record.base_sha = self._git.head_sha()
        record.last_checks = "not run"
        inputs = _Inputs(self._ctx, out_dir / "inputs", issue)
        run = _LoopRun(
            self._ctx, self._engine, self._checks, self._git, artifacts, record, inputs, self._clock
        )
        return run.execute(pull, request_comment, ci)

    @staticmethod
    def _ci_problem(run: WorkflowRun, pull: PullRequest) -> str | None:
        """The CI run must be a failed run of exactly the PR head being fixed."""
        if run.head_branch != pull.head_branch or run.head_sha != pull.head_sha:
            return f"run {run.id} is not on the current head of #{pull.number}"
        if run.conclusion not in CI_FAILED_CONCLUSIONS:
            return f"run {run.id} did not fail (conclusion {run.conclusion!r})"
        return None

    def _pr_problem(self, pull: PullRequest, issue: int) -> str | None:
        """The `/ai-fix` guard (SPEC 5.10 Base, 6.4 setup)."""
        if not pull.is_open:
            return "the PR is not open"
        if parse_agent_branch(pull.head_branch) != issue:
            return f"head branch {pull.head_branch!r} is not agent/issue-{issue}"
        if not is_full_sha(pull.head_sha):
            return "head SHA is not a full 40-hex SHA"
        if pull.base_branch != self._ctx.config.repository.default_branch:
            return f"base is {pull.base_branch!r}, not the default branch"
        if pull.cross_repo:
            return "the PR comes from another repository"
        return None

    @staticmethod
    def _abort(record: RunRecord, artifacts: RunArtifacts, reason: str) -> RunRecord:
        record.result, record.reason = "error", reason
        record.finish()
        artifacts.checkpoint(record)
        return record


class _Inputs:
    """Writes the developer and reviewer attachments of SPEC 5.6 and 5.7."""

    def __init__(self, ctx: RunContext, directory: Path, issue: int) -> None:
        self._ctx = ctx
        self._dir = directory
        self._dir.mkdir(parents=True, exist_ok=True)
        cfg = ctx.config
        self.sanitizer = Sanitizer(cfg.sanitizer, cfg.repository.owner)
        subject = ctx.github.get_issue(issue)
        brief = BriefLookup(ctx).find(issue, load_state(ctx, issue)) or ""
        #: (`AC-n`, text) of the brief: an approval must prove each one (V-REV-5).
        self.criteria = brief_criteria(brief)
        self.context = (
            f"# Issue: {subject.title}\n\n"
            f"{self.sanitizer.clean_issue_body(subject.body)}\n\n"
            f"{brief}"
        ).rstrip() + "\n"

    def write(self, name: str, text: str) -> Path:
        path = self._dir / name
        path.write_text(text, encoding="utf-8")
        return path

    def context_file(self) -> Path:
        return self.write("context.md", self.context)

    def fix_file(self, n: int, staged_stat: str, feedback: str) -> Path:
        return self.write(
            f"fix-{n}.md",
            f"{self.context}\n## Files you changed so far\n{staged_stat}\n\n"
            f"## Feedback to fix\n{feedback}\n",
        )

    def review_file(
        self, n: int, diff: str, previous_findings: list[str], changes_since: str | None
    ) -> Path:
        findings = "\n".join(previous_findings) or "None."
        text = f"{self.context}\n## Staged diff\n{diff}\n\n## Previous findings\n{findings}\n"
        if changes_since is not None:
            text += f"\n## Changes since previous review\n{changes_since}\n"
        return self.write(f"review-{n}.md", text)

    def request_file(self, pull: PullRequest, request_comment: int | None) -> Path:
        """The `/ai-fix` request file (SPEC 5.6, [Changed])."""
        comments = self._ctx.github.list_comments(pull.number)
        request = DEFAULT_FIX_REQUEST
        trusted = self.sanitizer.filter_comments([c for c in comments if c.id == request_comment])
        if trusted:
            text = _strip_command(self.sanitizer.clean_comment(trusted[0]).body)
            request = text or DEFAULT_FIX_REQUEST
        return self.write(
            "request.md",
            f"## Owner request\n{request}\n\n## Previous agent report\n"
            f"{self._latest_report(pull, comments)}\n",
        )

    def ci_request_file(self, pull: PullRequest, run: WorkflowRun) -> Path:
        """The request of a CI-driven fix: the failed jobs' log tails (SPEC 6.8).

        The log is output of the agent's own code, so it is untrusted like the issue: it
        loses invisible characters and is capped, and the prompt says so.
        """
        tail = self._ctx.config.ci.log_tail_lines
        jobs = self._ctx.github.failed_job_logs(run.id, tail)
        parts = [f"### {name}\n```\n{text}\n```" for name, text in jobs]
        log, _ = strip_invisible("\n\n".join(parts) or "No failed job log was available.")
        log, _ = truncate_utf8(log, MAX_CI_LOG_BYTES)
        comments = self._ctx.github.list_comments(pull.number)
        return self.write(
            "request.md",
            f"## CI failure\nCI run {run.url or run.id} failed on the PR head "
            f"`{run.head_sha[:12]}`. Last {tail} lines of each failed job:\n\n{log}\n\n"
            f"## Previous agent report\n{self._latest_report(pull, comments)}\n",
        )

    def _latest_report(self, pull: PullRequest, comments: list[Comment]) -> str:
        bot = self._ctx.config.identity.bot_login
        reports = [c for c in comments if c.author == bot and REPORT_MARKER_PREFIX in c.body]
        newest = max(reports, key=lambda c: c.id, default=None)
        return newest.body if newest is not None else pull.body


def _strip_command(text: str) -> str:
    """Drop the leading `/ai-fix` command word; the rest is the request."""
    stripped = text.strip()
    if stripped.startswith("/ai-fix"):
        stripped = stripped[len("/ai-fix") :]
    return stripped.strip()


class _LoopRun:
    """The mutable state of one loop execution (SPEC 6.4 `state:` line)."""

    def __init__(
        self,
        ctx: RunContext,
        engine: AgentEngine,
        checks: CheckRunner,
        git: GitRepo,
        artifacts: RunArtifacts,
        record: RunRecord,
        inputs: _Inputs,
        clock: Callable[[], float],
    ) -> None:
        cfg = ctx.config
        self._cfg = cfg
        self._checks = checks
        self._git = git
        self._artifacts = artifacts
        self._record = record
        self._inputs = inputs
        self._clock = clock
        self._started = clock()
        self._budget = parse_duration(cfg.loop.work_budget).total_seconds()
        self._developer = AgentCaller(engine, cfg.agents.developer, git.path)
        self._reviewer = AgentCaller(engine, cfg.agents.reviewer, git.path)
        self._report: list[str] = []
        self._n = 0
        self._reviewed_tree: str | None = None
        self._previous_findings: list[str] = []

    # --- the loop -------------------------------------------------------------------

    def execute(
        self, pull: PullRequest | None, request_comment: int | None, ci: WorkflowRun | None = None
    ) -> RunRecord:
        record = self._record
        max_fixes = record.max_fixes or 0
        context = self._inputs.context_file()
        if pull is None:
            developer = self._develop(self._cfg.prompts.implement, [context])
        elif ci is not None:
            request = self._inputs.ci_request_file(pull, ci)
            record.fixes_used = 1
            developer = self._develop(self._cfg.prompts.ci_fix, [context, request])
        else:
            request = self._inputs.request_file(pull, request_comment)
            record.fixes_used = 1
            developer = self._develop(self._cfg.prompts.owner_fix, [context, request])
        record.sanitizer = self._inputs.sanitizer.counts
        previous_tree: str | None = None

        while True:
            if developer.status == "timeout":
                self._note(TIMEOUT_NOTE)
            elif developer.status == "incomplete":
                if self._cfg.loop.on_incomplete_developer == "error":
                    return self._finish("error", "developer_incomplete")
                self._note(INCOMPLETE_NOTE)
            elif developer.status in ("failed", "infra_error"):
                return self._finish("error", f"developer_{developer.status}")

            tree = self._stage()
            self._checkpoint()
            if record.fixes_used > 0 and tree == previous_tree:
                self._note(NO_PROGRESS_NOTE)
                return self._finish("needs-human", "no_progress")

            checks = self._run_checks()
            if not checks.passed:
                feedback = checks.feedback
                self._report.append(CHECKS_FAILED_VERDICT)
            else:
                verdict = self._review()
                if verdict is None:
                    self._note(MALFORMED)
                    return self._finish("needs-human", "reviewer_malformed")
                if verdict.violation and self._cfg.loop.approve_with_must == "needs-human":
                    return self._finish("needs-human", "reviewer_approve_with_must")
                if not verdict.blocking:
                    return self._finish("approved", None)
                feedback = "\n".join(verdict.must)

            if record.fixes_used >= max_fixes:
                return self._finish("needs-human", "max_fixes")
            if self._clock() - self._started >= self._budget:
                return self._finish("needs-human", "work_budget")

            previous_tree = self._stage()
            record.fixes_used += 1
            fix_file = self._inputs.fix_file(self._n + 1, self._git.staged_stat(), feedback)
            developer = self._develop(self._cfg.prompts.fix_round, [fix_file])

    # --- phases ---------------------------------------------------------------------

    def _develop(self, prompt: str, attachments: list[Path]) -> AgentResult:
        n = self._n = len([r for r in self._record.rounds if r.phase == "developer"])
        call = self._developer.call(
            n=n,
            phase="developer",
            prompt=prompt,
            title=f"implement #{self._record.target.issue} round {n}",
            attachments=attachments,
        )
        self._record.rounds.append(call.record)
        if self._record.engine is not None and call.result.engine_version:
            self._record.engine.version = call.result.engine_version
        self._report = [call.result.final_text.strip()]
        self._checkpoint()
        return call.result

    def _run_checks(self) -> CheckReport:
        started = self._clock()
        report = self._checks.run()
        status = "passed" if report.passed else "timeout" if report.timed_out else "failed"
        self._record.last_checks = status
        self._record.rounds.append(
            RoundRecord(
                n=self._n,
                phase="checks",
                duration_s=round(self._clock() - started, 1),
                status=status,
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
        )
        for result in report.results:
            exit_text = "timed out" if result.timed_out else f"exit {result.exit_code}"
            self._report.append(f"\n{result.command} ({exit_text})")
        self._checkpoint()
        return report

    def _review(self) -> ReviewVerdict | None:
        """Run the reviewer with one repair re-prompt (V-REV-3). None means malformed."""
        tree = self._stage()
        changes_since = (
            self._git.out("diff", self._reviewed_tree, tree)
            if self._reviewed_tree is not None
            else None
        )
        review_file = self._inputs.review_file(
            self._n,
            self._git.staged_patch().decode("utf-8", errors="replace"),
            self._previous_findings,
            changes_since,
        )
        self._reviewed_tree = tree
        call = self._reviewer.call(
            n=self._n,
            phase="reviewer",
            prompt=self._cfg.prompts.review,
            title=f"review #{self._record.target.issue} round {self._n}",
            attachments=[review_file],
        )
        self._record.rounds.append(call.record)
        required = [ac_id for ac_id, _ in self._inputs.criteria]
        verdict = self._parse_verdict(call.result, call.record, required)
        if verdict is None and call.result.status not in ("failed", "infra_error"):
            call = self._reviewer.call(
                n=self._n,
                phase="reviewer",
                prompt=repair_prompt(call.record.violation or MALFORMED),
                title=f"review #{self._record.target.issue} round {self._n} (repair)",
                session=call.result.session_id,
            )
            self._record.rounds.append(call.record)
            verdict = self._parse_verdict(call.result, call.record, required)
        self._checkpoint()
        if verdict is None:
            return None
        self._report.append(call.result.final_text.strip())
        self._previous_findings = verdict.must
        self._record.follow_ups = verdict.follow_ups
        self._record.acceptance = (
            [
                CriterionCheck(
                    id=ac_id, text=without_coverage(text), evidence=verdict.passed[ac_id]
                )
                for ac_id, text in self._inputs.criteria
            ]
            if not verdict.blocking
            else []
        )
        if verdict.violation:
            self._note(verdict.violation)  # V-REV-4: logged, then treated as changes
        return verdict

    @staticmethod
    def _parse_verdict(
        result: AgentResult, record: RoundRecord, required: list[str]
    ) -> ReviewVerdict | None:
        try:
            verdict = parse_verdict(result.final_text, required)
        except ContractViolation as exc:
            record.violation = str(exc)
            return None
        record.verdict = verdict.decision
        record.must = len(verdict.must)
        record.repeat = verdict.repeats
        record.follow_up = len(verdict.follow_ups)
        record.violation = verdict.violation
        return verdict

    # --- bookkeeping ----------------------------------------------------------------

    def _stage(self) -> str:
        """`git add -A`, then the tree id of the index (no-progress detection)."""
        self._git.stage_all()
        return self._git.write_tree()

    def _note(self, text: str) -> None:
        self._record.notes.append(text)
        self._report.append(text)

    def _checkpoint(self) -> None:
        self._record.checkpoint.after_round = self._n
        self._git.stage_all()
        self._artifacts.checkpoint(
            self._record, patch=self._git.staged_patch(), report="\n".join(self._report) + "\n"
        )

    def _finish(self, result: RunResult, reason: str | None) -> RunRecord:
        self._record.result, self._record.reason = result, reason
        self._record.finish()
        self._checkpoint()
        return self._record


# =========================================================================== apply job


class ImplementApply:
    """Publishes a build-loop checkpoint (SPEC 6.5) as a `ProposalSet`."""

    def __init__(self, ctx: RunContext, gate: PatchGate, scanner: SecretScanner) -> None:
        self._ctx = ctx
        self._gate = gate
        self._scanner = scanner
        self._neutralizer = OutputNeutralizer(ctx.config.output, ctx.repo)
        self._bodies = PrBodyBuilder(self._neutralizer, ctx.config.loop.max_fixes)

    def apply(self, in_dir: Path, issue: int, pr: int | None = None) -> ProposalSet:
        """`issue` and `pr` come from the dispatch inputs (trusted target resolution)."""
        github = self._ctx.github
        artifacts = RunArtifacts(in_dir)
        parent = github.get_parent(issue)
        target = {"issue": issue} | ({"pr": pr} if pr is not None else {})
        out = _Publish(
            self._ctx,
            ProposalBuilder("implement", self._ctx.run_id, target),
            issue,
            parent.number if parent else None,
        )

        try:
            record = artifacts.read_run()
        except ContractViolation as exc:
            return out.fail(
                HaltReason.PUBLISH_FAILED, str(exc), f"failed: {self._ctx.run_url}", None
            )
        if record.target.issue != issue or record.target.pr != pr:
            return out.fail(
                HaltReason.CONTRACT_VIOLATION,
                "run.json names another target",
                f"failed: {self._ctx.run_url}",
                record,
            )

        pull = github.get_pr(pr) if pr is not None else None
        base = pull.head_sha if pull is not None else record.base_sha
        try:
            if base is None or not is_full_sha(base):
                raise InfraError("the run has no full base SHA")
            GitRepo(self._ctx.workdir).checkout_detached(base)
            gate = self._gate.inspect(artifacts.patch_path(), self._ctx.workdir)
        except InfraError as exc:
            return out.fail(
                HaltReason.PUBLISH_FAILED, str(exc), f"failed: {self._ctx.run_url}", record
            )

        report = artifacts.read_text(RunArtifacts.REPORT) or ""
        patch_text = artifacts.patch_path().read_bytes().decode("utf-8", errors="replace")
        secret_hits = sum(
            len(self._scanner.find(text)) for text in (patch_text, report, *record.follow_ups)
        )
        record.gates = GatesSummary.from_report(gate, secret_hits)
        artifacts.write_run(record)

        if secret_hits:  # fail closed: nothing derived from agent text (SPEC 6.5, R18)
            return out.fail(
                HaltReason.SECRET_DETECTED,
                f"{secret_hits} secret hit(s) in the run",
                "failed: secret_detected",
                record,
            )
        if gate.rejected:
            paths = ", ".join(f"`{p}`" for p in (*gate.protected_hits, *gate.shape_violations))
            detail = self._neutralizer.neutralize(f"offending paths: {paths}")
            return out.fail(
                HaltReason.PROTECTED_PATH, detail, f"halted: protected_path — {detail}", record
            )

        result, reason = record.result, record.reason
        if result not in ("approved", "needs-human", "error"):
            return out.fail(
                HaltReason.CONTRACT_VIOLATION,
                f"unexpected result {result!r}",
                f"failed: {self._ctx.run_url}",
                record,
            )
        if gate.empty:
            return out.empty_patch(record, self._report_comment(record, report, pr), pull)
        if gate.needs_human_cap:
            result, reason = "needs-human", "diff_cap"
        record.result, record.reason = result, reason

        body = self._bodies.build(issue=issue, record=record, gate=gate, report=report)
        if pull is None:
            master = github.get_default_branch_sha()
            if not self._applies_on(master, artifacts.patch_path()):
                state = load_state(self._ctx, issue)
                attempt = state.run.attempt if state.run is not None else 1
                return out.stale(record, master, attempt)
            out.open_pr(record, body, gate)
        else:
            out.update_pr(record, body, gate, pull, self._report_comment(record, report, pr))
        return out.set

    def _applies_on(self, sha: str, patch: Path) -> bool:
        """Trial-apply the patch on the master the PR will be based on.

        Builds run one at a time, but the previous PR merges while the next one builds,
        so master can move under a build. A commit this checkout lacks merged seconds
        ago; the push fetches it, so trust the push then.
        """
        git = GitRepo(self._ctx.workdir)
        if not git.has_commit(sha):
            return True
        git.checkout_detached(sha)
        try:
            return git.apply_patch(patch)
        finally:
            git.discard_changes()

    def _report_comment(self, record: RunRecord, report: str, pr: int | None) -> str:
        """A `report v1` comment (SPEC 5.6, 5.9). `pr=0` marks a report on the issue."""
        return (
            f"{record.result_text()}\n### Agent report\n"
            f"{self._neutralizer.blockquote(report.strip() or '—')}\n\n"
            f"{report_marker(pr or 0, record.run.id)}\n"
        )


#: Rebuilds of a slice whose patch went stale while it was built (then it halts).
STALE_REBUILDS = 1
IMPLEMENT_WORKFLOW = "agent-implement.yml"


class _Publish:
    """Builds the proposals of each SPEC 6.5 outcome for one issue."""

    def __init__(
        self, ctx: RunContext, out: ProposalBuilder, issue: int, parent: int | None
    ) -> None:
        self._ctx = ctx
        self._out = out
        self.set = out.set
        self._issue = issue
        self._parent = parent

    def _run_info(self, record: RunRecord | None, result: str) -> dict[str, Any]:
        return {
            "kind": record.target.kind if record else "implement",
            "run_id": record.run.id if record else self._ctx.run_id,
            "started_at": (record.timing.started_at if record else utcnow()).isoformat(),
            "result": result,
        }

    def stale(self, record: RunRecord, master: str, attempt: int) -> ProposalSet:
        """The patch conflicts with what merged during the build: rebuild once, then halt."""
        detail = f"the patch no longer applies on {master[:12]}: master changed during the build"
        if attempt >= STALE_REBUILDS + 1:
            return self.fail(
                HaltReason.PUBLISH_FAILED,
                f"{detail}, also after a rebuild",
                f"failed: {detail}",
                record,
            )
        run = {
            "kind": "implement",
            "run_id": 0,
            "attempt": attempt + 1,
            "started_at": utcnow().isoformat(),
            "result": None,
        }
        status = self._out.status_and_labels(
            self._issue,
            {"run": run, "phase": Phase.QUEUED.value},
            line=f"{detail}; rebuilding #{self._issue} on the new master",
        )
        self.set.add(
            Dispatch(
                id=self.set.next_id(),
                workflow=IMPLEMENT_WORKFLOW,
                inputs={"issue": str(self._issue)},
                depends_on=(status,),
            )
        )
        return self.set

    def fail(
        self, reason: HaltReason, detail: str, line: str, record: RunRecord | None
    ) -> ProposalSet:
        """Publish no code; halt the cascade target (the parent of a slice, or the issue)."""
        patch: dict[str, Any] = {"run": self._run_info(record, "error")}
        if self._parent is None:
            patch.update(halt_patch(reason, detail))
            self._out.status_and_labels(self._issue, patch, line=line)
        else:
            self._out.status_and_labels(self._issue, patch, line=line)
            self._out.halt(self._parent, reason, detail, line=line)
        return self.set

    def empty_patch(self, record: RunRecord, report: str, pull: PullRequest | None) -> ProposalSet:
        """Nothing to publish: post the report where the owner will see it (SPEC 6.5)."""
        result = "needs-human" if record.result == "approved" else record.result
        self._out.report(pull.number if pull else self._issue, report)
        if pull is not None and not pull.draft:
            # Nothing changed, so the PR needs the owner: a draft halts the cascade (6.3).
            self.set.add(ConvertToDraft(id=self.set.next_id(), pr=pull.number))
        self._out.status_and_labels(self._issue, {"run": self._run_info(record, result)})
        return self.set

    def open_pr(self, record: RunRecord, body: str, gate: GateReport) -> None:
        cfg = self._ctx.config
        branch = self._ctx.branch_for(self._issue)
        draft = record.result != "approved"
        push = self.set.add(
            PushBranch(
                id=self.set.next_id(),
                issue=self._issue,
                branch=branch,
                patch_file=RunArtifacts.PATCH,
                base_sha=self._ctx.github.get_default_branch_sha(),
                commit_message=self._commit_message(
                    cfg.publish.commit_subject_new.format(issue=self._issue), record
                ),
            )
        )
        opened = self.set.add(
            OpenPr(
                id=self.set.next_id(),
                issue=self._issue,
                title=self._ctx.github.get_issue(self._issue).title,
                head=branch,
                base=cfg.repository.default_branch,
                body=body,
                draft=draft,
                labels=self._pr_labels(record, gate),
                depends_on=(push,),
            )
        )
        # The PR number is only known once `open_pr` ran: the Applier records it in `pr`.
        pr_info = {
            "branch": branch,
            "draft": draft,
            "last_result": record.result,
            "passed": _passed(record),
            "follow_ups": _follow_ups(record),
        }
        self._after_publish(record, gate, pr_info, depends_on=opened)

    def update_pr(
        self, record: RunRecord, body: str, gate: GateReport, pull: PullRequest, report: str
    ) -> None:
        cfg = self._ctx.config
        push = self.set.add(
            PushBranch(
                id=self.set.next_id(),
                issue=self._issue,
                branch=pull.head_branch,
                patch_file=RunArtifacts.PATCH,
                base_sha=pull.head_sha,
                commit_message=self._commit_message(
                    cfg.publish.commit_subject_fix.format(pr=pull.number), record
                ),
                is_fix=True,
            )
        )
        self._out.report(pull.number, report, depends_on=(push,))
        updated = self.set.add(
            UpdatePr(
                id=self.set.next_id(),
                pr=pull.number,
                body=body,
                labels=self._pr_labels(record, gate),
                depends_on=(push,),
            )
        )
        approved = record.result == "approved"
        if approved and pull.draft:
            self.set.add(MarkReady(id=self.set.next_id(), pr=pull.number, depends_on=(updated,)))
        elif not approved and not pull.draft:
            # Like a new PR, a fixed PR the reviewer did not approve is a draft (SPEC 6.5).
            self.set.add(
                ConvertToDraft(id=self.set.next_id(), pr=pull.number, depends_on=(updated,))
            )
        pr_info = {
            "number": pull.number,
            "branch": pull.head_branch,
            "draft": not approved,
            "last_result": record.result,
            "passed": _passed(record),
            "follow_ups": _follow_ups(record),
        }
        self._after_publish(record, gate, pr_info, depends_on=push)

    def _after_publish(
        self, record: RunRecord, gate: GateReport, pr_info: dict[str, Any], *, depends_on: str
    ) -> None:
        """Issue status and labels; halt the parent on deps; advance the parent of a slice."""
        patch = {
            "pr": pr_info,
            "phase": Phase.PR_OPEN.value,
            "run": self._run_info(record, record.result),
        }
        status = self._out.status_and_labels(self._issue, patch, depends_on=(depends_on,))
        if self._parent is None:
            return
        if gate.deps_changed:
            self._out.halt(
                self._parent, HaltReason.DEPS_CHANGE, f"#{self._issue} changes dependencies"
            )
        self._out.advance(self._parent, depends_on=(status,))

    def _commit_message(self, subject: str, record: RunRecord) -> str:
        return f"{subject}\n\nWorkflow-Run: {self._ctx.repo_url}/actions/runs/{record.run.id}"

    @staticmethod
    def _pr_labels(record: RunRecord, gate: GateReport) -> tuple[str, ...]:
        return tuple(sorted(desired_pr_labels(record.result, bool(gate.deps_changed))))


def _follow_ups(record: RunRecord) -> list[str]:
    """The last review's follow-ups, cut to keep the state block small (MAX_STATE_BYTES)."""
    kept: list[str] = []
    size = 0
    for item in record.follow_ups:
        size += len(item)
        if size > FOLLOW_UPS_STATE_CHARS:
            break
        kept.append(item)
    return kept


def _passed(record: RunRecord) -> list[str]:
    """The criteria to tick at merge: only those an approving review proved."""
    return [check.id for check in record.acceptance] if record.result == "approved" else []
