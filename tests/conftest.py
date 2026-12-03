"""Shared test setup."""

from __future__ import annotations

import os

import pytest


@pytest.fixture(autouse=True)
def _isolate_from_outer_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """Drop GIT_* variables a git hook exports (GIT_INDEX_FILE, GIT_DIR, ...).

    Under the pre-commit hook they leak into the scratch repos tests create,
    and `git add` there wrote into this repository's own index.
    """
    for name in [n for n in os.environ if n.startswith("GIT_")]:
        monkeypatch.delenv(name)
