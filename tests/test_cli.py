"""CLI wiring: argument parsing, offline commands, and one command end to end."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from prwright import cli
from prwright.github.fake import FakeGitHub

CONFIG = "schema_version: 1\nrepository: {owner: owner}\nidentity: {app_slug: prwright}\n"


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "prwright.yml"
    path.write_text(CONFIG)
    return path


@pytest.fixture
def gh(monkeypatch: pytest.MonkeyPatch) -> FakeGitHub:
    fake = FakeGitHub(owner="owner", bot_login="prwright[bot]")
    monkeypatch.setattr(cli, "client_from_env", lambda: fake)
    monkeypatch.setenv("GITHUB_REPOSITORY", "owner/repo")
    monkeypatch.setenv("PRWRIGHT_ENABLED", "true")
    for name in ("AIB_DISPATCH_TOKEN", "AIB_GITHUB_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    return fake


def test_validate_config_ok(config_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--config", str(config_file), "validate-config"]) == 0
    assert "OK" in capsys.readouterr().out


def test_invalid_config_exits_2(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yml"
    bad.write_text("schema_version: 1\nrepository: {owner: o}\nunknown_key: 1\n")
    assert cli.main(["--config", str(bad), "validate-config"]) == 2


def test_schema_is_json(config_file: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert cli.main(["--config", str(config_file), "schema"]) == 0
    assert json.loads(capsys.readouterr().out)["title"] == "Config"


def test_command_end_to_end(config_file: Path, gh: FakeGitHub, tmp_path: Path) -> None:
    """An owner's `/ai-implement` on an unplanned issue dispatches the brief."""
    issue = gh.seed_issue("Add a feature", author="owner")
    comment = gh.seed_comment(
        issue.number, "/ai-implement", author="owner", author_association="OWNER"
    )
    event = {
        "action": "created",
        "issue": {"number": issue.number, "labels": []},
        "comment": {
            "id": comment.id,
            "body": "/ai-implement",
            "author_association": "OWNER",
            "user": {"login": "owner", "type": "User"},
        },
        "sender": {"login": "owner", "type": "User"},
    }
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps(event))

    assert cli.main(["--config", str(config_file), "command", "--event", str(event_path)]) == 0
    assert [workflow for workflow, _ in gh.dispatches] == ["agent-brief.yml"]


def test_dry_run_writes_nothing(config_file: Path, gh: FakeGitHub, tmp_path: Path) -> None:
    issue = gh.seed_issue("Add a feature", author="owner")
    assert (
        cli.main(
            ["--config", str(config_file), "--dry-run", "advance", "--target", str(issue.number)]
        )
        == 0
    )
    assert gh.dispatches == [] and gh.comments_on(issue.number) == []
