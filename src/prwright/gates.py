"""Patch gates and push guard (SPEC 6.5 "Gates", 8.4, threats T6/T7, R-PUSH-1, R7).

`PatchGate.inspect` looks at `agent.patch` with git itself, against a real
repository whose HEAD is the commit the patch was made from:

* `git apply --numstat -z` forward and reverse: paths (reverse output carries
  rename sources), line counts and binary entries (`-` counts);
* `git apply --summary`: mode changes and symlink/gitlink creation or deletion;
* `git apply --cached` into a throwaway index: the patch applies, plus the real
  old and new modes of every touched path and the new `pyproject.toml`.

The gate never decides what to publish; it reports, and `GateReport` exposes
the two verdicts the publish table needs (`rejected`, `needs_human_cap`).
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from prwright.config import DepsConfig, ProtectedPathsConfig, PublishConfig
from prwright.errors import GateRejection

_FORBIDDEN_MODES = {"120000": "symlink", "160000": "gitlink"}
_SUMMARY_CREATE_DELETE = re.compile(r"^ (create|delete) mode (\d{6}) (.*)$")
_SUMMARY_MODE_CHANGE = re.compile(r"^ mode change \d{6} => \d{6} (.*)$")


# --------------------------------------------------------------------------- globs


@cache
def _glob_regex(pattern: str) -> re.Pattern[str]:
    """Translate a glob into a regex anchored at the repository root.

    `**/` matches zero or more directories, a trailing `/**` everything below,
    `*` and `?` stay inside one path segment, `[...]` is a character class.
    Patterns are anchored, so `conftest.py` means the root file only and
    `**/conftest.py` means any depth (SPEC 8.4).
    """
    out: list[str] = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("/**", i) and i + 3 == len(pattern):
            out.append("/.*")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        elif pattern[i] == "[" and (end := pattern.find("]", i + 2)) != -1:
            body = pattern[i + 1 : end]
            if body.startswith("!"):
                body = "^" + body[1:]
            out.append(f"[{body.replace(chr(92), chr(92) * 2)}]")
            i = end + 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out) + r"\Z")


def glob_match(path: str, pattern: str) -> bool:
    """True if a repository-relative `path` matches the gitignore-style `pattern`."""
    return _glob_regex(pattern).match(path) is not None


def matches_any(path: str, patterns: Iterable[str]) -> bool:
    return any(glob_match(path, pattern) for pattern in patterns)


def path_shape_problem(path: str) -> str | None:
    """Return why a path has a forbidden shape (SPEC 8.4 item 1), or None."""
    if not path:
        return "empty path"
    if path.startswith("/"):
        return "absolute path"
    if "\\" in path:
        return "backslash in path"
    components = path.split("/")
    if any(part in ("", ".", "..") for part in components):
        return "'.', '..' or empty path component"
    return None


# --------------------------------------------------------------------------- report


@dataclass(frozen=True)
class GateReport:
    """What the gate found in one patch. Paths are repository-relative."""

    files: tuple[str, ...]
    lines_added: int
    lines_removed: int
    patch_bytes: int
    protected_hits: tuple[str, ...] = ()
    shape_violations: tuple[str, ...] = ()
    deps_changed: tuple[str, ...] = ()
    test_harness_changed: tuple[str, ...] = ()
    over_caps: bool = False

    @property
    def empty(self) -> bool:
        return not self.files and not self.shape_violations

    @property
    def rejected(self) -> bool:
        """Protected path or shape violation: publish no code (SPEC 6.5)."""
        return bool(self.protected_hits or self.shape_violations)

    @property
    def needs_human_cap(self) -> bool:
        """Over `max_files`/`max_changed_lines`: publish as a draft, `diff_cap`."""
        return self.over_caps and not self.rejected

    @property
    def changed_lines(self) -> int:
        return self.lines_added + self.lines_removed


@dataclass
class _Findings:
    """Mutable collector used while one patch is inspected."""

    protected: set[str] = field(default_factory=set)
    shape: list[str] = field(default_factory=list)
    deps: set[str] = field(default_factory=set)
    harness: set[str] = field(default_factory=set)
    #: Binary paths under `publish.allow_binary`; their new size is checked once applied.
    binaries: set[str] = field(default_factory=set)


# --------------------------------------------------------------------------- git


class _Git:
    """Thin wrapper around `git` in one repository."""

    def __init__(self, repo_dir: Path, env: Mapping[str, str] | None = None) -> None:
        self.repo_dir = repo_dir
        self._env = env

    def with_index(self, index_file: Path) -> _Git:
        return _Git(self.repo_dir, {**os.environ, "GIT_INDEX_FILE": str(index_file)})

    def run(self, *args: str) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", "--literal-pathspecs", *args],
            cwd=self.repo_dir,
            env=self._env,
            capture_output=True,
            check=False,
        )

    def output(self, *args: str) -> bytes | None:
        done = self.run(*args)
        return done.stdout if done.returncode == 0 else None


@dataclass(frozen=True)
class _NumstatEntry:
    added: int | None  # None for binary
    removed: int | None
    path: str


def _parse_numstat_z(raw: bytes) -> list[_NumstatEntry]:
    """Parse `git apply --numstat -z`: `added\\tremoved\\tpath\\0` per file."""
    entries: list[_NumstatEntry] = []
    for record in raw.decode("utf-8", errors="surrogateescape").split("\0"):
        if not record:
            continue
        added, removed, path = record.split("\t", 2)
        entries.append(
            _NumstatEntry(
                added=None if added == "-" else int(added),
                removed=None if removed == "-" else int(removed),
                path=path,
            )
        )
    return entries


# --------------------------------------------------------------------------- gate


class PatchGate:
    """Patch shape, protected paths, structured files, deps and size caps (SPEC 6.5, 8.4)."""

    def __init__(
        self,
        protected: ProtectedPathsConfig,
        deps: DepsConfig,
        publish: PublishConfig,
    ) -> None:
        self._protected = protected
        self._deps = deps
        self._publish = publish

    def inspect(self, patch_path: Path, repo_dir: Path) -> GateReport:
        """Inspect `patch_path` against the repository at `repo_dir` (its HEAD is the base)."""
        patch_bytes = patch_path.stat().st_size
        if patch_bytes == 0:
            return GateReport(files=(), lines_added=0, lines_removed=0, patch_bytes=0)
        git = _Git(repo_dir)
        patch = str(patch_path.resolve())
        findings = _Findings()
        if patch_bytes > self._publish.max_patch_bytes:
            findings.shape.append(
                f"patch is {patch_bytes} bytes, over max_patch_bytes "
                f"{self._publish.max_patch_bytes}"
            )

        forward = self._numstat(git, findings, "--numstat", "-z", patch)
        reverse = self._numstat(git, findings, "-R", "--numstat", "-z", patch)
        paths = sorted({entry.path for entry in (*forward, *reverse)})
        self._check_binaries(forward, reverse, self._publish.allow_binary, findings)
        self._check_summary(git, patch, findings)
        for path in paths:
            self._classify_path(path, findings)
        self._check_applied(git, patch, paths, findings)

        added = sum(entry.added or 0 for entry in forward)
        removed = sum(entry.removed or 0 for entry in forward)
        files = tuple(paths)
        over_caps = (
            len(files) > self._publish.max_files
            or added + removed > self._publish.max_changed_lines
        )
        return GateReport(
            files=files,
            lines_added=added,
            lines_removed=removed,
            patch_bytes=patch_bytes,
            protected_hits=tuple(sorted(findings.protected)),
            shape_violations=tuple(findings.shape),
            deps_changed=tuple(sorted(findings.deps)),
            test_harness_changed=tuple(sorted(findings.harness)),
            over_caps=over_caps,
        )

    # -- git apply views ------------------------------------------------------

    @staticmethod
    def _numstat(git: _Git, findings: _Findings, *args: str) -> list[_NumstatEntry]:
        done = git.run("apply", *args)
        if done.returncode != 0:
            findings.shape.append(
                f"git apply {' '.join(args[:-1])} failed: "
                f"{done.stderr.decode(errors='replace').strip()}"
            )
            return []
        return _parse_numstat_z(done.stdout)

    @staticmethod
    def _check_binaries(
        forward: Sequence[_NumstatEntry],
        reverse: Sequence[_NumstatEntry],
        allowed: Sequence[str],
        findings: _Findings,
    ) -> None:
        for entry in (*forward, *reverse):
            if entry.added is None or entry.removed is None:
                if path_shape_problem(entry.path) is None and matches_any(entry.path, allowed):
                    findings.binaries.add(entry.path)
                    continue
                message = f"binary file: {entry.path}"
                if message not in findings.shape:
                    findings.shape.append(message)

    @staticmethod
    def _check_summary(git: _Git, patch: str, findings: _Findings) -> None:
        raw = git.output("apply", "--summary", patch)
        for line in (raw or b"").decode(errors="replace").splitlines():
            if match := _SUMMARY_MODE_CHANGE.match(line):
                findings.shape.append(f"mode change: {match.group(1)}")
            elif (match := _SUMMARY_CREATE_DELETE.match(line)) and (
                kind := _FORBIDDEN_MODES.get(match.group(2))
            ):
                findings.shape.append(f"{kind}: {match.group(3)}")

    # -- per-path rules -------------------------------------------------------

    def _classify_path(self, path: str, findings: _Findings) -> None:
        if problem := path_shape_problem(path):
            findings.shape.append(f"{problem}: {path}")
            return
        if matches_any(path, self._protected.reject):
            findings.protected.add(path)
        elif matches_any(path, (rule.path for rule in self._protected.structured)):
            pass  # decided by _check_structured once the new content is known
        elif matches_any(path, (*self._deps.manifests, *self._deps.lockfiles)):
            findings.deps.add(path)
        if matches_any(path, self._protected.flag_only):
            findings.harness.add(path)

    def _check_applied(
        self, git: _Git, patch: str, paths: Sequence[str], findings: _Findings
    ) -> None:
        """Apply into a throwaway index to read real modes and structured files."""
        with tempfile.TemporaryDirectory(prefix="prwright-gate-") as tmp:
            staged = git.with_index(Path(tmp) / "index")
            if staged.run("read-tree", "HEAD").returncode != 0:
                findings.shape.append("cannot read HEAD of the repository")
                return
            done = staged.run("apply", "--cached", patch)
            if done.returncode != 0:
                findings.shape.append(
                    "patch does not apply to HEAD: " + done.stderr.decode(errors="replace").strip()
                )
                return
            safe = [path for path in paths if path_shape_problem(path) is None]
            self._check_modes(git, staged, safe, findings)
            self._check_binary_sizes(staged, sorted(findings.binaries), findings)
            for rule in self._protected.structured:
                for path in safe:
                    if glob_match(path, rule.path):
                        self._check_structured(git, staged, path, rule.allow_only_keys, findings)

    def _check_binary_sizes(self, staged: _Git, paths: Sequence[str], findings: _Findings) -> None:
        """An allowed binary may not grow past `publish.max_binary_bytes` (a deletion is fine)."""
        limit = self._publish.max_binary_bytes
        for path in paths:
            raw = staged.output("cat-file", "-s", f":{path}")
            if raw is not None and int(raw) > limit:
                findings.shape.append(
                    f"binary file {path} is {int(raw)} bytes, over max_binary_bytes {limit}"
                )

    @staticmethod
    def _check_modes(git: _Git, staged: _Git, paths: Sequence[str], findings: _Findings) -> None:
        """Catch symlinks and gitlinks the summary misses, such as an edited symlink."""
        if not paths:
            return
        old = git.output("ls-tree", "-z", "HEAD", "--", *paths) or b""
        new = staged.output("ls-files", "-s", "-z", "--", *paths) or b""
        for record in (*old.split(b"\0"), *new.split(b"\0")):
            if not record:
                continue
            meta, _, path = record.decode(errors="replace").partition("\t")
            kind = _FORBIDDEN_MODES.get(meta.split(" ", 1)[0])
            message = f"{kind}: {path}"
            if kind and message not in findings.shape:
                findings.shape.append(message)

    def _check_structured(
        self,
        git: _Git,
        staged: _Git,
        path: str,
        allowed_keys: Sequence[str],
        findings: _Findings,
    ) -> None:
        """SPEC 8.4 item 3: only the allowed keys may differ; they mean a deps change."""
        old = _load_toml(git.output("show", f"HEAD:{path}"))
        new = _load_toml(staged.output("show", f":{path}"))
        if old is None or new is None:
            findings.protected.add(path)  # created, deleted, renamed or unparsable
            return
        old_rest, old_allowed = _split_keys(old, allowed_keys)
        new_rest, new_allowed = _split_keys(new, allowed_keys)
        if old_rest != new_rest:
            findings.protected.add(path)
        elif old_allowed != new_allowed:
            findings.deps.add(path)


def _load_toml(raw: bytes | None) -> dict[str, Any] | None:
    if raw is None:
        return None
    try:
        return tomllib.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, tomllib.TOMLDecodeError):
        return None


def _split_keys(
    document: dict[str, Any], dotted_keys: Sequence[str]
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Return (document without `dotted_keys`, the removed values keyed by dotted name)."""
    rest = document  # freshly parsed, so it is safe to mutate
    removed: dict[str, Any] = {}
    for dotted in dotted_keys:
        *parents, leaf = dotted.split(".")
        table: Any = rest
        for part in parents:
            table = table.get(part) if isinstance(table, dict) else None
        if isinstance(table, dict) and leaf in table:
            removed[dotted] = table.pop(leaf)
    return rest, removed


# --------------------------------------------------------------------------- push / branches

_PUSH_REF = re.compile(r"^refs/heads/agent/issue-[1-9][0-9]*\Z")
_AGENT_BRANCH = re.compile(r"^agent/issue-([1-9][0-9]*)\Z")
_FULL_SHA = re.compile(r"^[0-9a-f]{40}\Z")


class PushGuard:
    """R-PUSH-1: the bot pushes only to `refs/heads/agent/issue-<N>`."""

    @staticmethod
    def check_refspec(ref: str) -> str:
        """Return `ref` if it is an agent branch ref; otherwise abort with `GateRejection`."""
        if _PUSH_REF.match(ref) is None:
            raise GateRejection(f"refusing to push to {ref!r}: not refs/heads/agent/issue-<N>")
        return ref


def parse_agent_branch(name: str) -> int | None:
    """R7: the issue number of an `agent/issue-<N>` branch, or None.

    Rejects `agent/issue-0`, leading zeros, suffixes such as `agent/issue-12x`
    and anything with a `refs/` prefix.
    """
    match = _AGENT_BRANCH.match(name)
    return int(match.group(1)) if match else None


def is_full_sha(value: str) -> bool:
    """R7: a head SHA must be the full 40-hex lowercase form."""
    return _FULL_SHA.match(value) is not None
