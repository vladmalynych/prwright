"""Secret scanning (README 8.7 a, b), including R18 and R24."""

from __future__ import annotations

import pytest

from prwright.config import SecretsConfig
from prwright.errors import GateRejection
from prwright.secrets import REDACTED, SecretScanner

KEY = "sk-Abc123Def456Ghi789Jkl012Mno345"


@pytest.fixture
def scanner() -> SecretScanner:
    return SecretScanner([KEY], SecretsConfig())


def test_clean_text_has_no_hits(scanner: SecretScanner) -> None:
    assert scanner.find("all good, nothing to see") == []
    scanner.assert_clean("all good")


def test_exact_match(scanner: SecretScanner) -> None:
    hits = scanner.find(f"key={KEY}")
    assert hits == ["exact match of secret #1"]


def test_r18_trimmed_key_detected(scanner: SecretScanner) -> None:
    report = f"I used the key {KEY[7:]} for the call."
    hits = scanner.find(report)
    assert hits == ["12-character window of secret #1"]


def test_every_12_char_window_is_detected(scanner: SecretScanner) -> None:
    for start in range(len(KEY) - 11):
        assert scanner.find("x " + KEY[start : start + 12] + " y"), start


def test_11_chars_is_not_a_hit(scanner: SecretScanner) -> None:
    assert scanner.find(KEY[5:16]) == []


def test_hits_never_contain_the_secret(scanner: SecretScanner) -> None:
    for hit in scanner.find(KEY + " ghp_" + "a" * 40):
        assert KEY not in hit
        assert "aaaaaaaaaaaa" not in hit


def test_github_token_regex(scanner: SecretScanner) -> None:
    assert scanner.find("token ghs_" + "A" * 36) == ["GitHub token pattern at offset 6"]
    assert scanner.find("ghx_" + "A" * 40) == []
    assert scanner.find("ghp_" + "A" * 35) == []


def test_assert_clean_raises_gate_rejection(scanner: SecretScanner) -> None:
    with pytest.raises(GateRejection, match="secret_detected in report"):
        scanner.assert_clean("ghu_" + "z" * 40, what="report")


def test_r24_redacts_520_char_token() -> None:
    token = "ghs_" + "aB3._-" * 86  # 4 + 516 = 520 characters
    assert len(token) == 520
    redacted = SecretScanner.redact(f"Authorization: token {token}\nnext")
    assert redacted == f"Authorization: token ghs_{REDACTED}\nnext"


def test_empty_secret_values_are_ignored() -> None:
    assert SecretScanner(["", "short"], SecretsConfig()).find("some short text") == [
        "exact match of secret #1"
    ]
