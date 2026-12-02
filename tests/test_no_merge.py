"""R21 / R-MERGE-1: the package source never calls merge, auto-merge or review approval."""

from __future__ import annotations

from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "src" / "prwright"
FORBIDDEN = ("/merge", "mergePullRequest", "enablePullRequestAutoMerge", 'event="APPROVE"')
SOURCES = sorted(PACKAGE.rglob("*.py"))


def test_package_sources_found() -> None:
    assert SOURCES, f"no sources under {PACKAGE}"


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(PACKAGE)))
def test_source_has_no_merge_call(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    found = [needle for needle in FORBIDDEN if needle in text]
    assert not found, f"{path} contains forbidden {found} (R-MERGE-1)"
