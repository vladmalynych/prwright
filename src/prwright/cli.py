"""Command-line entry point (README 3.4).

The CLI only parses arguments and wires objects together. Work commands
(`* run`) write artifacts and never hold a write token; apply commands hand a
`ProposalSet` to the Applier, the only code that writes to GitHub.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from prwright.apply import Applier
from prwright.checks import CheckRunner
from prwright.config import Config
from prwright.context import RunContext
from prwright.engines import build_engine
from prwright.engines.base import AgentEngine
from prwright.errors import GateRejection, PrwrightError
from prwright.gates import PatchGate
from prwright.git import GitRepo
from prwright.github.rest import GitHubRestClient, client_from_env
from prwright.markers import LABEL_COLOR, Label
from prwright.neutralize import OutputNeutralizer
from prwright.proposals import ProposalSet
from prwright.reconciler import Reconciler
from prwright.secrets import SecretScanner
from prwright.snapshot import SnapshotBuilder
from prwright.steps.advance import AdvanceStep
from prwright.steps.brief import BriefStep
from prwright.steps.ci import CiStep
from prwright.steps.command import CommandStep
from prwright.steps.event import EventStep
from prwright.steps.implement import ImplementApply, ImplementLoop
from prwright.steps.reconcile import ReconcileStep
from prwright.steps.validate import ValidateStep

log = logging.getLogger("prwright")


def _optional_int(value: str | None) -> int | None:
    """Workflow inputs arrive as strings; an empty string means "not given"."""
    return int(value) if value not in (None, "") else None


class Prwright:
    """Builds the collaborators for one CLI invocation and runs a command."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.config = Config.load(Path(args.config))
        self.workdir = Path.cwd()
        self._ctx: RunContext | None = None

    # --- wiring -----------------------------------------------------------------------

    @property
    def ctx(self) -> RunContext:
        """GitHub access is created lazily, so offline commands need no token."""
        if self._ctx is None:
            github = client_from_env()
            self._ctx = RunContext(
                config=self.config,
                github=github,
                repo=os.environ["GITHUB_REPOSITORY"],
                workdir=self.workdir,
                run_id=RunContext.run_id_from_env(),
                server_url=os.environ.get("GITHUB_SERVER_URL", "https://github.com"),
                dry_run=self.args.dry_run,
            )
        return self._ctx

    def scanner(self) -> SecretScanner:
        secret_names = (self.config.llm.key_env, "AIB_GITHUB_TOKEN", "AIB_DISPATCH_TOKEN")
        values = [os.environ[name] for name in secret_names if os.environ.get(name)]
        return SecretScanner(values, self.config.secrets)

    def engine(self, logs: Path) -> AgentEngine:
        engine = build_engine(self.config)
        if hasattr(engine, "log_dir"):
            engine.log_dir = logs
        return engine

    def checks(self, logs: Path) -> CheckRunner:
        return CheckRunner(self.config.checks, self.workdir, logs)

    def apply(self, proposals: ProposalSet, patch_dir: Path | None = None) -> int:
        scanner = self.scanner()
        neutralizer = OutputNeutralizer(self.config.output, self.ctx.repo, scanner=scanner)
        dispatch_token = os.environ.get("AIB_DISPATCH_TOKEN")
        dispatcher = GitHubRestClient(dispatch_token, self.ctx.repo) if dispatch_token else None
        applier = Applier(
            self.ctx,
            scanner=scanner,
            neutralizer=neutralizer,
            dispatcher=dispatcher,
            git=GitRepo(self.workdir),
            push_token=os.environ.get("AIB_GITHUB_TOKEN", ""),
            patch_dir=patch_dir,
        )
        report = applier.apply(proposals)
        for pid, message in report.failed.items():
            log.error("::error::proposal %s failed: %s", pid, message)
        return 0 if report.ok else 5

    @staticmethod
    def _logs_dir(out: Path) -> Path:
        """Logs live beside the artifacts, outside the working copy."""
        logs = out.parent / f"{out.name}-logs"
        logs.mkdir(parents=True, exist_ok=True)
        return logs

    # --- commands ---------------------------------------------------------------------

    def cmd_command(self) -> int:
        return self.apply(CommandStep(self.ctx).handle(_read_event(self.args.event)))

    def cmd_event(self) -> int:
        return self.apply(EventStep(self.ctx).handle(_read_event(self.args.event)))

    def cmd_ci(self) -> int:
        return self.apply(CiStep(self.ctx).handle(_read_event(self.args.event)))

    def cmd_advance(self) -> int:
        return self.apply(AdvanceStep(self.ctx).run(self.args.target))

    def cmd_reconcile(self) -> int:
        step = ReconcileStep(self.ctx)
        issues = step.managed_open_issues() if self.args.all else [self.args.issue]
        codes = [self.apply(proposals) for proposals in step.run(issues)]
        return max(codes, default=0)

    def cmd_plan(self) -> int:
        snapshot = SnapshotBuilder(self.ctx.github, self.ctx.store, self.config).build(
            self.args.issue
        )
        print(Reconciler().plan(snapshot))
        return 0

    def cmd_brief_run(self) -> int:
        out = _out_dir(self.args.out)
        self.checks(self._logs_dir(out)).run_setup(self.config.setup)
        step = BriefStep(self.ctx, self.engine(self._logs_dir(out)), scanner=self.scanner())
        step.run(self.args.issue, out, note=self.args.note or None)
        return 0

    def cmd_brief_apply(self) -> int:
        step = BriefStep(self.ctx, self.engine(Path(tempfile.mkdtemp())), scanner=self.scanner())
        return self.apply(step.apply(Path(self.args.in_dir)))

    def cmd_implement_run(self) -> int:
        out = _out_dir(self.args.out)
        logs = self._logs_dir(out)
        loop = ImplementLoop(self.ctx, self.engine(logs), self.checks(logs), GitRepo(self.workdir))
        loop.run(
            self.args.issue,
            out,
            pr=_optional_int(self.args.pr),
            request_comment=_optional_int(self.args.request_comment),
            max_fixes=_optional_int(self.args.max_fixes),
            ci_run=_optional_int(self.args.ci_run),
        )
        return 0

    def cmd_implement_apply(self) -> int:
        in_dir = Path(self.args.in_dir)
        gate = PatchGate(self.config.protected_paths, self.config.deps, self.config.publish)
        step = ImplementApply(self.ctx, gate, self.scanner())
        issue = self.args.issue or int(os.environ["ISSUE"])
        pr = _optional_int(self.args.pr) or _optional_int(os.environ.get("PR"))
        return self.apply(step.apply(in_dir, issue, pr), patch_dir=in_dir)

    def cmd_validate_run(self) -> int:
        out = _out_dir(self.args.out)
        logs = self._logs_dir(out)
        step = ValidateStep(
            self.ctx,
            self.engine(logs),
            self.checks(logs),
            GitRepo(self.workdir),
            scanner=self.scanner(),
        )
        step.run(self.args.parent, out)
        return 0

    def cmd_validate_apply(self) -> int:
        logs = Path(tempfile.mkdtemp())
        step = ValidateStep(
            self.ctx,
            self.engine(logs),
            self.checks(logs),
            GitRepo(self.workdir),
            scanner=self.scanner(),
        )
        return self.apply(step.apply(Path(self.args.in_dir)))

    def cmd_setup(self) -> int:
        """Create missing bot labels once (R-LABEL-3); never recolour existing ones."""
        for label in Label:
            self.ctx.github.create_label(label.value, LABEL_COLOR)
        print(f"ensured {len(Label)} labels")
        return 0

    def cmd_validate_config(self) -> int:
        print(f"{self.args.config}: OK (owner {self.config.repository.owner})")
        return 0

    def cmd_schema(self) -> int:
        print(json.dumps(Config.model_json_schema(), indent=2))
        return 0


def _read_event(path: str) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(Path(path).read_text(encoding="utf-8"))
    return data


def _out_dir(path: str) -> Path:
    out = Path(path)
    out.mkdir(parents=True, exist_ok=True)
    return out


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="prwright", description=__doc__)
    parser.add_argument("--config", default=".github/prwright.yml")
    parser.add_argument("--dry-run", action="store_true", help="render proposals, write nothing")
    parser.add_argument("--log-format", choices=("json", "console"), default="console")
    sub = parser.add_subparsers(dest="command", required=True)

    def add(
        name: str, handler: Callable[[Prwright], int], parent: Any = sub
    ) -> argparse.ArgumentParser:
        p: argparse.ArgumentParser = parent.add_parser(name)
        p.set_defaults(handler=handler)
        return p

    add("command", Prwright.cmd_command).add_argument("--event", required=True)
    add("event", Prwright.cmd_event).add_argument("--event", required=True)
    add("ci", Prwright.cmd_ci).add_argument("--event", required=True)
    add("advance", Prwright.cmd_advance).add_argument("--target", type=int, required=True)

    reconcile = add("reconcile", Prwright.cmd_reconcile)
    scope = reconcile.add_mutually_exclusive_group(required=True)
    scope.add_argument("--all", action="store_true")
    scope.add_argument("--issue", type=int)

    add("plan", Prwright.cmd_plan).add_argument("--issue", type=int, required=True)
    add("setup", Prwright.cmd_setup)
    add("validate-config", Prwright.cmd_validate_config)
    add("schema", Prwright.cmd_schema)

    brief = sub.add_parser("brief").add_subparsers(dest="action", required=True)
    p = add("run", Prwright.cmd_brief_run, brief)
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--note", default="")
    p.add_argument("--out", required=True)
    add("apply", Prwright.cmd_brief_apply, brief).add_argument("--in", dest="in_dir", required=True)

    implement = sub.add_parser("implement").add_subparsers(dest="action", required=True)
    p = add("run", Prwright.cmd_implement_run, implement)
    p.add_argument("--issue", type=int, required=True)
    p.add_argument("--pr", default="")
    p.add_argument("--request-comment", default="")
    p.add_argument("--max-fixes", default="")
    p.add_argument("--ci-run", default="", help="failed CI run of the PR head to fix")
    p.add_argument("--out", required=True)
    p = add("apply", Prwright.cmd_implement_apply, implement)
    p.add_argument("--in", dest="in_dir", required=True)
    p.add_argument("--issue", type=int, default=None, help="defaults to $ISSUE (lost runner)")
    p.add_argument("--pr", default="")

    validate = sub.add_parser("validate").add_subparsers(dest="action", required=True)
    p = add("run", Prwright.cmd_validate_run, validate)
    p.add_argument("--parent", type=int, required=True)
    p.add_argument("--out", required=True)
    add("apply", Prwright.cmd_validate_apply, validate).add_argument(
        "--in", dest="in_dir", required=True
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    logging.basicConfig(
        level=logging.INFO,
        format='{"level":"%(levelname)s","logger":"%(name)s","msg":"%(message)s"}'
        if args.log_format == "json"
        else "%(levelname)s %(name)s: %(message)s",
    )
    try:
        handler: Callable[[Prwright], int] = args.handler
        return handler(Prwright(args))
    except GateRejection as exc:
        log.error("::error::%s", exc)
        return exc.exit_code
    except PrwrightError as exc:
        log.error("::error::%s: %s", type(exc).__name__, exc)
        return exc.exit_code


if __name__ == "__main__":
    sys.exit(main())
