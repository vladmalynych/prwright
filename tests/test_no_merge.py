"""R21 / R-MERGE-1: merging lives in exactly one gated place.

The merge endpoint is called only by `GitHubRestClient.merge_pr`, and `merge_pr` is called
only by the Applier, which re-checks `ci.auto_merge` and the PR before merging. Auto-merge
and review approval are never called.
"""

from __future__ import annotations

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "prwright"
FORBIDDEN = ("mergePullRequest", "enablePullRequestAutoMerge", 'event="APPROVE"')
SOURCES = sorted(PACKAGE.rglob("*.py"))
MERGE_ENDPOINT_FILES = {"github/rest.py"}
MERGE_CALL_FILES = {"github/port.py", "github/rest.py", "github/fake.py", "apply.py"}


def _rel(path: Path) -> str:
    return path.relative_to(PACKAGE).as_posix()


def test_package_sources_found() -> None:
    assert SOURCES, f"no sources under {PACKAGE}"


@pytest.mark.parametrize("path", SOURCES, ids=_rel)
def test_source_has_no_auto_merge_or_approval(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    found = [needle for needle in FORBIDDEN if needle in text]
    assert not found, f"{path} contains forbidden {found} (R-MERGE-1)"


@pytest.mark.parametrize("path", SOURCES, ids=_rel)
def test_merge_is_only_reachable_through_the_applier(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    if _rel(path) not in MERGE_ENDPOINT_FILES:
        assert "/merge" not in text, f"{path} calls the merge endpoint (R-MERGE-1)"
    if _rel(path) not in MERGE_CALL_FILES:
        assert "merge_pr(" not in text, f"{path} merges outside the Applier (R-MERGE-1)"
