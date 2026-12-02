"""PrBodyBuilder renders the PR body of README 5.10."""

from __future__ import annotations

from prwright.config import OutputConfig
from prwright.gates import GateReport
from prwright.neutralize import OutputNeutralizer
from prwright.state import SanitizerCounts
from prwright.steps.artifacts import (
    EngineInfo,
    RoundRecord,
    RunMeta,
    RunRecord,
    RunTarget,
    Timing,
)
from prwright.steps.pr_body import PrBodyBuilder, format_duration

GATE = GateReport(
    files=("a.py", "b.py", "c.py", "pyproject.toml"),
    lines_added=120,
    lines_removed=18,
    patch_bytes=18234,
    deps_changed=("pyproject.toml",),
)


def record(**overrides: object) -> RunRecord:
    base = RunRecord(
        run=RunMeta(id=46893784387),
        target=RunTarget(repo="owner/repo", kind="implement", issue=52),
        engine=EngineInfo(name="OpenCode", version="2.4.3", model="litellm/chatgpt-6.2-sol#high"),
        result="approved",
        fixes_used=1,
        max_fixes=10,
        last_checks="passed",
        sanitizer=SanitizerCounts(html_comments=2, invisible_chars=3),
        follow_ups=["- [FOLLOW-UP] app.py:3 consider caching"],
        rounds=[
            RoundRecord(
                n=0,
                phase="developer",
                duration_s=1330,
                steps=41,
                tokens_out=61000,
                tokens_out_max=9000,
                peak_context=98000,
            ),
            RoundRecord(n=0, phase="checks", duration_s=182, status="failed"),
            RoundRecord(
                n=1,
                phase="developer",
                duration_s=480,
                steps=10,
                tokens_out=23900,
                tokens_out_max=4000,
                peak_context=50000,
            ),
            RoundRecord(n=1, phase="checks", duration_s=181, status="passed"),
            RoundRecord(n=1, phase="reviewer", duration_s=80, verdict="approve", follow_up=1),
        ],
        timing=Timing(duration_s=2220),
    )
    base.checkpoint.interrupted = False
    return base.model_copy(update=overrides)


def build(rec: RunRecord, report: str = "Added the cards.\nCC @someone") -> str:
    neutralizer = OutputNeutralizer(OutputConfig(), "owner/repo")
    return PrBodyBuilder(neutralizer, default_max_fixes=10).build(
        issue=52, record=rec, gate=GATE, report=report
    )


def test_body_matches_the_spec_layout() -> None:
    body = build(record())

    assert body.startswith("Closes #52\n\n| | |\n|---|---|\n")
    for row in (
        "| Result | **approved**: all checks passed and the reviewer approved |",
        "| Files changed | 4 (+120 / \N{MINUS SIGN}18) |",
        "| Dependencies changed | `pyproject.toml` |",
        "| Test-harness files changed | none |",
        "| Protected paths | none touched |",
        "| Inputs sanitised | 2 hidden HTML comments, 3 invisible characters |",
        "| Fix rounds | 1 of \N{LESS-THAN OR EQUAL TO}10 |",
        "| Engine | OpenCode 2.4.3 · litellm/chatgpt-6.2-sol#high |",
    ):
        assert row in body
    assert "### Reviewer follow-ups\n> - [FOLLOW-UP] app.py:3 consider caching" in body
    assert "### Agent report\n> Added the cards.\n> CC `@someone`" in body
    assert "Result: approved\nFixes used: 1\nLast checks: passed" in body
    assert (
        "## Run summary\n\n**approved** after 1 fix round(s) in 37 min; "
        "the developer generated 84900 tokens."
    ) in body
    assert "| Round | Phase | Time | Details |\n| --- | --- | --- | --- |\n" in body
    assert (
        "| 0 | developer | 22m 10s | 41 steps, 61000 tokens out (largest 9000), "
        "peak context 98000 |"
    ) in body
    assert "| 0 | checks | 3m 2s | failed |" in body
    assert "| 1 | reviewer | 1m 20s | approve, 1 follow-up |" in body
    assert "Checkpoint after round" not in body
    assert body.endswith("\n\n<!-- prwright:pr v1 issue=52 run=46893784387 -->\n")


def test_interrupted_checkpoint_carries_the_note() -> None:
    rec = record(result="error")
    rec.checkpoint.interrupted = True
    rec.checkpoint.after_round = 1

    body = build(rec)

    assert "| Result | **error**:" in body
    assert (
        "Checkpoint after round 1; the run was still going. "
        "If this is the PR body, the run was interrupted."
    ) in body


def test_needs_human_result_line_names_the_reason() -> None:
    body = build(record(result="needs-human", reason="diff_cap", follow_ups=[]))
    assert "| Result | **needs-human**: the diff is over the size caps |" in body
    assert "Reviewer follow-ups" not in body


def test_format_duration() -> None:
    assert format_duration(1330) == "22m 10s"
    assert format_duration(59.6) == "1m 0s"
