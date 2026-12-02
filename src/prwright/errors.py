"""Exception hierarchy. Each error maps to a CLI exit code (README 3.4)."""

from __future__ import annotations


class PrwrightError(Exception):
    """Base class for every error the bot raises on purpose."""

    exit_code = 1


class ConfigError(PrwrightError):
    """`prwright.yml` is missing, malformed or fails a cross-check."""

    exit_code = 2


class ContractViolation(PrwrightError):
    """An agent output does not match its text contract (README 5.3-5.8)."""

    exit_code = 3


class GateRejection(PrwrightError):
    """A patch or text was rejected by a gate: protected path, secret or cap."""

    exit_code = 4


class GitHubError(PrwrightError):
    """A GitHub API call failed after retries."""

    exit_code = 5


class InfraError(PrwrightError):
    """LiteLLM, OpenCode or the runner failed."""

    exit_code = 6


class StateCorrupt(PrwrightError):
    """The hidden state block could not be decoded. Never guess (R-STATE-1)."""

    exit_code = 5


class PublishError(PrwrightError):
    """Publishing cannot succeed as proposed: the patch no longer applies, or the
    branch moved under the push lease. Never retried; the target halts with
    `publish_failed` (README 6.5)."""

    exit_code = 5
