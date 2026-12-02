"""Output neutralizer (README 8.6)."""

from __future__ import annotations

import pytest

from prwright.config import OutputConfig, SecretsConfig
from prwright.errors import GateRejection
from prwright.neutralize import OutputNeutralizer
from prwright.secrets import SecretScanner


@pytest.fixture
def neutralizer() -> OutputNeutralizer:
    return OutputNeutralizer(OutputConfig(), "octo/repo")


def test_leading_slash_is_escaped(neutralizer: OutputNeutralizer) -> None:
    text = "/ai-implement\n   /ai-fix now\nnot a/command"
    assert neutralizer.neutralize(text) == "\\/ai-implement\n   \\/ai-fix now\nnot a/command"


def test_r12_no_command_survives_inside_fence(neutralizer: OutputNeutralizer) -> None:
    assert neutralizer.neutralize("```\n/ai-fix\n```") == "```\n\\/ai-fix\n```"


def test_mentions_wrapped(neutralizer: OutputNeutralizer) -> None:
    text = "ping @alice and @org/team, mail bob@example.com"
    assert neutralizer.neutralize(text) == ("ping `@alice` and `@org/team`, mail bob@example.com")


def test_mentions_inside_code_untouched(neutralizer: OutputNeutralizer) -> None:
    assert neutralizer.neutralize("use `foo @bar` here") == "use `foo @bar` here"


def test_hidden_char_cannot_mask_slash(neutralizer: OutputNeutralizer) -> None:
    assert neutralizer.neutralize("\u200b/ai-implement") == "\\/ai-implement"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see https://github.com/octo/repo/pull/3.", "see https://github.com/octo/repo/pull/3."),
        ("see https://github.com/OCTO/Repo", "see https://github.com/OCTO/Repo"),
        ("see https://github.com/evil/repo", "see `https://github.com/evil/repo`"),
        ("see https://github.com/octo/repo-evil", "see `https://github.com/octo/repo-evil`"),
        ("go to https://evil.example/x?y=1, now", "go to `https://evil.example/x?y=1`, now"),
        ("www.evil.example", "`www.evil.example`"),
        ("[click](https://evil.example/a)", "click (`https://evil.example/a`)"),
        ("[file](src/a.py#L3)", "[file](src/a.py#L3)"),
        (
            "[pr](https://github.com/octo/repo/pull/1)",
            "[pr](https://github.com/octo/repo/pull/1)",
        ),
    ],
)
def test_links(neutralizer: OutputNeutralizer, text: str, expected: str) -> None:
    assert neutralizer.neutralize(text) == expected


def test_cap(neutralizer: OutputNeutralizer) -> None:
    small = OutputNeutralizer(OutputConfig(max_comment_chars=50), "octo/repo")
    out = small.neutralize("x" * 200)
    assert len(out) == 50
    assert out.endswith("[truncated by prwright]")


def test_blockquote(neutralizer: OutputNeutralizer) -> None:
    assert neutralizer.blockquote("line one\n\n/cmd @bob") == ("> line one\n>\n> \\/cmd `@bob`")


def test_secret_scan_fails_closed() -> None:
    scanner = SecretScanner(["sk-litellm-0123456789abcdef"], SecretsConfig())
    guarded = OutputNeutralizer(OutputConfig(), "octo/repo", scanner=scanner)
    with pytest.raises(GateRejection, match="secret_detected"):
        guarded.neutralize("report: litellm-0123456789abcdef")
