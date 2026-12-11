"""The agent PR body, built by code (README 5.10).

The mechanical table comes from `GateReport` and the sanitizer counts, never from
the model, so a persuasive report cannot hide a risky change (threat T11). Agent
text appears only inside blockquotes, after the output neutralizer (README 8.6).
"""

from __future__ import annotations

from prwright.gates import GateReport
from prwright.markers import pr_marker
from prwright.neutralize import OutputNeutralizer
from prwright.steps.artifacts import RoundRecord, RunRecord

MINUS = "\N{MINUS SIGN}"

_REASON_TEXT = {
    "no_progress": "a fix round changed nothing",
    "max_fixes": "every fix round was used",
    "work_budget": "the work budget ran out",
    "reviewer_malformed": "the reviewer verdict was malformed",
    "diff_cap": "the diff is over the size caps",
}


def format_duration(seconds: float) -> str:
    """`22m 10s`, the run-summary time format."""
    total = round(seconds)
    return f"{total // 60}m {total % 60}s"


class PrBodyBuilder:
    """Renders the PR body of README 5.10 for one run."""

    def __init__(self, neutralizer: OutputNeutralizer, default_max_fixes: int) -> None:
        self._neutralizer = neutralizer
        self._default_max_fixes = default_max_fixes

    def build(self, *, issue: int, record: RunRecord, gate: GateReport, report: str) -> str:
        parts = [
            f"Closes #{issue}",
            self.mechanical_table(record, gate),
        ]
        if record.acceptance:
            parts.append(self.acceptance(record))
        if record.follow_ups:
            parts.append(
                "### Reviewer follow-ups\n"
                + self._neutralizer.blockquote("\n".join(record.follow_ups))
            )
        parts.append("### Agent report\n" + self._neutralizer.blockquote(report.strip() or "—"))
        parts.append(record.result_text().rstrip("\n"))
        parts.append(self.run_summary(record))
        if record.checkpoint.interrupted:
            parts.append(
                f"Checkpoint after round {record.checkpoint.after_round}; the run was still "
                "going. If this is the PR body, the run was interrupted."
            )
        parts.append(pr_marker(issue, record.run.id))
        return "\n\n".join(parts) + "\n"

    # --- sections ----------------------------------------------------------------------

    def acceptance(self, record: RunRecord) -> str:
        """The criteria the reviewer proved, ticked, with its evidence (V-REV-5)."""
        lines = [
            f"- [x] {check.id}: {check.text} — {check.evidence}" for check in record.acceptance
        ]
        return "### Acceptance criteria\n" + self._neutralizer.neutralize("\n".join(lines))

    def mechanical_table(self, record: RunRecord, gate: GateReport) -> str:
        counts = record.sanitizer
        max_fixes = record.max_fixes if record.max_fixes is not None else self._default_max_fixes
        rows = [
            ("Result", self.result_line(record)),
            (
                "Files changed",
                f"{len(gate.files)} (+{gate.lines_added} / {MINUS}{gate.lines_removed})",
            ),
            ("Dependencies changed", _paths_or(gate.deps_changed, "none")),
            ("Test-harness files changed", _paths_or(gate.test_harness_changed, "none")),
            ("Protected paths", _paths_or(gate.protected_hits, "none touched")),
            (
                "Inputs sanitised",
                f"{counts.html_comments} hidden HTML comments, "
                f"{counts.invisible_chars} invisible characters",
            ),
            ("Fix rounds", f"{record.fixes_used} of ≤{max_fixes}"),
            ("Engine", self._engine(record)),
        ]
        lines = ["| | |", "|---|---|", *(f"| {key} | {value} |" for key, value in rows)]
        return "\n".join(lines)

    @staticmethod
    def result_line(record: RunRecord) -> str:
        if record.result == "approved":
            return "**approved**: all checks passed and the reviewer approved"
        if record.result == "needs-human":
            reason = _REASON_TEXT.get(record.reason or "", record.reason or "see the report")
            return f"**needs-human**: {reason}"
        return "**error**: the run did not finish; see the report"

    def run_summary(self, record: RunRecord) -> str:
        duration = record.timing.duration_s
        if duration is None:
            duration = sum(r.duration_s for r in record.rounds)
        tokens = sum(r.tokens_out for r in record.rounds if r.phase == "developer")
        header = (
            f"**{record.result}** after {record.fixes_used} fix round(s) in "
            f"{round(duration / 60)} min; the developer generated {tokens} tokens."
        )
        rows = [
            f"| {r.n} | {r.phase} | {format_duration(r.duration_s)} | {_details(r)} |"
            for r in record.rounds
        ]
        table = "\n".join(
            ["| Round | Phase | Time | Details |", "| --- | --- | --- | --- |", *rows]
        )
        return f"## Run summary\n\n{header}\n\n{table}"

    @staticmethod
    def _engine(record: RunRecord) -> str:
        if record.engine is None:
            return "—"
        name = f"{record.engine.name} {record.engine.version}".strip()
        return f"{name} · {record.engine.model}" if record.engine.model else name


def _paths_or(paths: tuple[str, ...], empty: str) -> str:
    return ", ".join(f"`{path}`" for path in paths) if paths else empty


def _details(r: RoundRecord) -> str:
    """The Details cell of one run-summary row (README 5.10)."""
    if r.phase == "checks":
        return r.status or "not run"
    if r.phase == "reviewer" and r.verdict is not None:
        text = r.verdict
        if r.must:
            text += f", {r.must} MUST ({r.repeat} repeat)"
        if r.follow_up:
            text += f", {r.follow_up} follow-up"
        return text
    text = (
        f"{r.steps} steps, {r.tokens_out} tokens out (largest {r.tokens_out_max}), "
        f"peak context {r.peak_context}"
    )
    if r.status and r.status != "ok":
        text += f", {r.status}"
    if r.violation:
        text += ", contract violation"
    return text
