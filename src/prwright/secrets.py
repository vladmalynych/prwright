"""Secret scanning of agent text and patches (README 8.7 a and b).

gitleaks (8.7 c) runs as a separate process and is not part of this module.
Hit descriptions never contain the secret itself.
"""

from __future__ import annotations

import re

from prwright.config import SecretsConfig
from prwright.errors import GateRejection

REDACTED = "[REDACTED]"
_DEFAULT_TOKEN = re.compile(SecretsConfig().token_regex)


class SecretScanner:
    """Finds known secret values (and every window of them) and GitHub tokens."""

    def __init__(self, secret_values: list[str], cfg: SecretsConfig) -> None:
        self._window = cfg.key_window_chars
        self._token = re.compile(cfg.token_regex)
        self._secrets = [value for value in secret_values if value]
        # (a) every `window`-character slice of each secret, mapped to the secret's index
        self._windows: dict[str, int] = {}
        for index, value in enumerate(self._secrets):
            for start in range(len(value) - self._window + 1):
                self._windows.setdefault(value[start : start + self._window], index)

    def find(self, text: str) -> list[str]:
        """Return a description of each hit; an empty list means clean."""
        exact = {index for index, value in enumerate(self._secrets) if value in text}
        hits = [f"exact match of secret #{index + 1}" for index in sorted(exact)]
        for index in sorted(self._window_hits(text) - exact):
            hits.append(f"{self._window}-character window of secret #{index + 1}")
        for match in self._token.finditer(text):
            hits.append(f"GitHub token pattern at offset {match.start()}")
        return hits

    def assert_clean(self, text: str, *, what: str = "text") -> None:
        """Fail closed on any hit (README 8.7: halt with `secret_detected`)."""
        hits = self.find(text)
        if hits:
            raise GateRejection(f"secret_detected in {what}: " + "; ".join(hits))

    @staticmethod
    def redact(text: str) -> str:
        """Mask every match of the default GitHub token regex, keeping its prefix."""
        return _DEFAULT_TOKEN.sub(lambda m: m.group(0)[:4] + REDACTED, text)

    def _window_hits(self, text: str) -> set[int]:
        if not self._windows:
            return set()
        size = self._window
        return {
            self._windows[text[start : start + size]]
            for start in range(len(text) - size + 1)
            if text[start : start + size] in self._windows
        }
