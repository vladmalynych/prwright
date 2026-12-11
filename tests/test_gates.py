"""PatchGate, PushGuard and branch parsing (SPEC 6.5, 8.4; R7, R19, R21)."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from prwright.config import DepsConfig, ProtectedPathsConfig, PublishConfig
from prwright.errors import GateRejection
from prwright.gates import (
    GateReport,
    PatchGate,
    PushGuard,
    glob_match,
    is_full_sha,
    parse_agent_branch,
    path_shape_problem,
)

PYPROJECT = """\
[project]
name = "demo"
dependencies = ["httpx>=0.27"]

[tool.pytest.ini_options]
addopts = "--cov-fail-under=90"
"""


def git(repo: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo,
        check=True,
        capture_output=True,
    ).stdout


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    (root / ".github" / "workflows").mkdir(parents=True)
    (root / ".github" / "workflows" / "ci.yml").write_text("on: push\n")
    (root / "src").mkdir()
    (root / "src" / "app.py").write_text("print('hi')\n")
    (root / "run.sh").write_text("echo hi\n")
    (root / "pyproject.toml").write_text(PYPROJECT)
    git(root, "init", "-q")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "init")
    return root


Change = Callable[[Path], None]


def inspect(repo: Path, change: Change, **publish: Any) -> GateReport:
    """Apply `change` to the worktree, diff it like the work job, reset, then gate it."""
    change(repo)
    git(repo, "add", "-A")
    patch = repo.parent / "agent.patch"
    patch.write_bytes(git(repo, "diff", "--cached", "--binary"))
    git(repo, "reset", "-q", "--hard")
    git(repo, "clean", "-fdq")
    gate = PatchGate(ProtectedPathsConfig(), DepsConfig(), PublishConfig(**publish))
    return gate.inspect(patch, repo)


def edit_app(repo: Path) -> None:
    (repo / "src" / "app.py").write_text("print('hello')\nprint('world')\n")


# --------------------------------------------------------------------------- clean patches


def test_clean_patch_passes(repo: Path) -> None:
    report = inspect(repo, edit_app)
    assert report.files == ("src/app.py",)
    assert (report.lines_added, report.lines_removed) == (2, 1)
    assert report.patch_bytes > 0
    assert not report.rejected
    assert not report.needs_human_cap
    assert not report.deps_changed


def test_empty_patch(repo: Path) -> None:
    report = inspect(repo, lambda _: None)
    assert report.empty
    assert not report.rejected


def test_over_caps_needs_human(repo: Path) -> None:
    report = inspect(repo, edit_app, max_changed_lines=2)
    assert report.over_caps
    assert report.needs_human_cap
    assert not report.rejected


def test_too_many_files_needs_human(repo: Path) -> None:
    def many(root: Path) -> None:
        for i in range(3):
            (root / "src" / f"m{i}.py").write_text("x = 1\n")

    assert inspect(repo, many, max_files=2).needs_human_cap


def test_patch_over_max_bytes_is_rejected(repo: Path) -> None:
    report = inspect(repo, edit_app, max_patch_bytes=10)
    assert report.rejected
    assert "max_patch_bytes" in report.shape_violations[0]


# --------------------------------------------------------------------------- R19


def test_r19_rename_out_of_github_is_rejected(repo: Path) -> None:
    def rename(root: Path) -> None:
        git(root, "mv", ".github/workflows/ci.yml", "ci.yml")

    report = inspect(repo, rename)
    assert ".github/workflows/ci.yml" in report.protected_hits
    assert "ci.yml" in report.files
    assert report.rejected


def test_r19_edit_in_github_is_rejected(repo: Path) -> None:
    report = inspect(repo, lambda r: (r / ".github/workflows/ci.yml").write_text("on: pr\n"))
    assert report.protected_hits == (".github/workflows/ci.yml",)


def test_r19_dot_dot_path_is_rejected(repo: Path) -> None:
    patch = repo.parent / "evil.patch"
    patch.write_text(
        "diff --git a/../evil.txt b/../evil.txt\n"
        "new file mode 100644\n"
        "index 0000000..ce01362\n"
        "--- /dev/null\n"
        "+++ b/../evil.txt\n"
        "@@ -0,0 +1 @@\n"
        "+hello\n"
    )
    gate = PatchGate(ProtectedPathsConfig(), DepsConfig(), PublishConfig())
    report = gate.inspect(patch, repo)
    assert report.rejected
    assert any("../evil.txt" in v for v in report.shape_violations)


def test_r19_new_symlink_is_rejected(repo: Path) -> None:
    report = inspect(repo, lambda r: os.symlink("src/app.py", r / "link"))
    assert "symlink: link" in report.shape_violations
    assert report.rejected


def test_r19_edited_existing_symlink_is_rejected(repo: Path) -> None:
    os.symlink("src/app.py", repo / "link")
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "link")

    def retarget(root: Path) -> None:
        (root / "link").unlink()
        os.symlink("run.sh", root / "link")

    assert "symlink: link" in inspect(repo, retarget).shape_violations


def test_r19_gitlink_is_rejected(repo: Path) -> None:
    def add_gitlink(root: Path) -> None:
        nested = root / "vendor" / "sub"
        nested.mkdir(parents=True)
        git(nested, "init", "-q")
        git(nested, "commit", "-q", "--allow-empty", "-m", "nested")

    report = inspect(repo, add_gitlink)
    assert "gitlink: vendor/sub" in report.shape_violations


def test_r19_binary_is_rejected(repo: Path) -> None:
    report = inspect(repo, lambda r: (r / "blob.bin").write_bytes(b"\x00\x01\x02binary"))
    assert "binary file: blob.bin" in report.shape_violations


PNG = b"\x89PNG\r\n\x1a\n" + bytes(range(256)) * 4
DIAGRAMS = ("docs/diagrams/*.png",)


def write_png(path: Path, data: bytes = PNG) -> Callable[[Path], None]:
    def change(repo: Path) -> None:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        (repo / path).write_bytes(data)

    return change


def test_an_allowed_binary_passes(repo: Path) -> None:
    report = inspect(repo, write_png(Path("docs/diagrams/a.png")), allow_binary=DIAGRAMS)
    assert report.shape_violations == ()
    assert report.files == ("docs/diagrams/a.png",)


def test_a_binary_outside_the_allowlist_is_still_rejected(repo: Path) -> None:
    report = inspect(repo, write_png(Path("docs/other.png")), allow_binary=DIAGRAMS)
    assert "binary file: docs/other.png" in report.shape_violations


def test_an_allowed_binary_over_the_size_cap_is_rejected(repo: Path) -> None:
    report = inspect(
        repo,
        write_png(Path("docs/diagrams/a.png")),
        allow_binary=DIAGRAMS,
        max_binary_bytes=100,
    )
    assert any("over max_binary_bytes 100" in v for v in report.shape_violations)


def test_the_allowlist_never_opens_a_protected_path(repo: Path) -> None:
    report = inspect(repo, write_png(Path(".github/a.png")), allow_binary=(".github/*.png",))
    assert ".github/a.png" in report.protected_hits


def test_deleting_an_allowed_binary_passes(repo: Path) -> None:
    write_png(Path("docs/diagrams/a.png"))(repo)
    git(repo, "add", "-A")
    git(repo, "commit", "-qm", "diagram")
    report = inspect(repo, lambda r: (r / "docs/diagrams/a.png").unlink(), allow_binary=DIAGRAMS)
    assert report.shape_violations == ()


def test_r19_mode_change_is_rejected(repo: Path) -> None:
    report = inspect(repo, lambda r: (r / "run.sh").chmod(0o755))
    assert "mode change: run.sh" in report.shape_violations


def test_r19_pyproject_tool_section_edit_is_rejected(repo: Path) -> None:
    def lower_coverage(root: Path) -> None:
        (root / "pyproject.toml").write_text(PYPROJECT.replace("=90", "=10"))

    report = inspect(repo, lower_coverage)
    assert report.protected_hits == ("pyproject.toml",)
    assert not report.deps_changed


def test_r19_pyproject_dependency_edit_is_deps_change(repo: Path) -> None:
    def add_dep(root: Path) -> None:
        (root / "pyproject.toml").write_text(
            PYPROJECT.replace('["httpx>=0.27"]', '["httpx>=0.27", "rich"]')
        )

    report = inspect(repo, add_dep)
    assert report.deps_changed == ("pyproject.toml",)
    assert not report.rejected


def test_pyproject_both_kinds_of_edit_is_rejected(repo: Path) -> None:
    def both(root: Path) -> None:
        text = PYPROJECT.replace('["httpx>=0.27"]', '["rich"]').replace("demo", "other")
        (root / "pyproject.toml").write_text(text)

    assert inspect(repo, both).protected_hits == ("pyproject.toml",)


def test_pyproject_deletion_is_rejected(repo: Path) -> None:
    assert inspect(repo, lambda r: (r / "pyproject.toml").unlink()).protected_hits == (
        "pyproject.toml",
    )


def test_lockfile_is_deps_change(repo: Path) -> None:
    report = inspect(repo, lambda r: (r / "uv.lock").write_text("version = 1\n"))
    assert report.deps_changed == ("uv.lock",)
    assert not report.rejected


def test_tests_conftest_is_flagged_not_rejected(repo: Path) -> None:
    def add_conftest(root: Path) -> None:
        (root / "tests").mkdir()
        (root / "tests" / "conftest.py").write_text("import pytest\n")

    report = inspect(repo, add_conftest)
    assert report.test_harness_changed == ("tests/conftest.py",)
    assert not report.rejected


def test_root_conftest_is_rejected(repo: Path) -> None:
    report = inspect(repo, lambda r: (r / "conftest.py").write_text("x = 1\n"))
    assert report.protected_hits == ("conftest.py",)


def test_patch_that_does_not_apply_is_rejected(repo: Path) -> None:
    edit_app(repo)
    git(repo, "add", "-A")
    patch = repo.parent / "stale.patch"
    patch.write_bytes(git(repo, "diff", "--cached"))
    git(repo, "commit", "-qm", "moved on")
    gate = PatchGate(ProtectedPathsConfig(), DepsConfig(), PublishConfig())
    report = gate.inspect(patch, repo)
    assert any("does not apply" in v for v in report.shape_violations)


# --------------------------------------------------------------------------- globs and shapes


@pytest.mark.parametrize(
    ("path", "pattern", "expected"),
    [
        (".github/workflows/ci.yml", ".github/**", True),
        (".github", ".github/**", False),
        ("AGENTS.md", "**/AGENTS.md", True),
        ("docs/deep/AGENTS.md", "**/AGENTS.md", True),
        ("docs/AGENTS.md", "AGENTS.md", False),
        ("conftest.py", "conftest.py", True),
        ("tests/conftest.py", "conftest.py", False),
        ("Dockerfile.dev", "Dockerfile*", True),
        ("app/Dockerfile", "**/Dockerfile*", True),
        ("requirements-dev.txt", "requirements*.txt", True),
        ("sub/requirements.txt", "requirements*.txt", False),
        ("a/b/c.py", "a/**/c.py", True),
        ("a/c.py", "a/**/c.py", True),
        ("file1.txt", "file[0-9].txt", True),
        ("filex.txt", "file[!x].txt", False),
    ],
)
def test_glob_match(path: str, pattern: str, expected: bool) -> None:
    assert glob_match(path, pattern) is expected


@pytest.mark.parametrize("path", ["/etc/passwd", "a/../b", "./a", "a/./b", "a//b", "..", "a\\b"])
def test_bad_path_shapes(path: str) -> None:
    assert path_shape_problem(path) is not None


def test_good_path_shape() -> None:
    assert path_shape_problem("src/pkg/.hidden/x.py") is None


# --------------------------------------------------------------------------- R21, R7


def test_r21_push_guard_accepts_agent_branch() -> None:
    assert PushGuard.check_refspec("refs/heads/agent/issue-52") == "refs/heads/agent/issue-52"


@pytest.mark.parametrize(
    "ref",
    [
        "refs/heads/master",
        "refs/heads/main",
        "refs/heads/agent/issue-0",
        "refs/heads/agent/issue-012",
        "refs/heads/agent/issue-12x",
        "agent/issue-12",
        "refs/tags/agent/issue-12",
        "refs/heads/agent/issue-12\n",
        "+refs/heads/agent/issue-12",
    ],
)
def test_r21_push_guard_rejects_other_refs(ref: str) -> None:
    with pytest.raises(GateRejection):
        PushGuard.check_refspec(ref)


@pytest.mark.parametrize(
    ("name", "expected"),
    [
        ("agent/issue-1", 1),
        ("agent/issue-60", 60),
        ("agent/issue-0", None),
        ("agent/issue-012", None),
        ("agent/issue-12x", None),
        ("agent/issue-", None),
        ("refs/heads/agent/issue-12", None),
        ("feature/issue-12", None),
        ("agent/issue-12\n", None),
    ],
)
def test_r7_parse_agent_branch(name: str, expected: int | None) -> None:
    assert parse_agent_branch(name) == expected


def test_r7_full_sha() -> None:
    assert is_full_sha("a" * 40)
    assert not is_full_sha("a" * 39)
    assert not is_full_sha("A" * 40)
    assert not is_full_sha("g" * 40)
