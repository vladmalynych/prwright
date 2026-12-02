"""Output neutralizer: model text -> GitHub (README 8.6).

Every piece of agent text the bot posts (brief, slice bodies, reports, follow-ups,
acceptance evidence) goes through `OutputNeutralizer.neutralize`; reports go
through `blockquote`.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from urllib.parse import urlsplit

from prwright.config import OutputConfig
from prwright.sanitize import strip_invisible
from prwright.secrets import SecretScanner

TRUNCATION_MARKER = "\n[truncated by prwright]"

_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)
_LEADING_SLASH = re.compile(r"^([ \t]*)/", re.MULTILINE)
_MENTION = re.compile(
    r"(?<![\w`@/.-])@([A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?(?:/[A-Za-z0-9][\w.-]*)?)"
)
_LINK = re.compile(
    r"\[(?P<text>[^\]\n]*)\]\((?P<target>[^)\s]+)(?:\s+\"[^\"\n]*\")?\)"
    r"|(?P<url>(?:https?://|www\.)[^\s<>`\"')\]]+)",
    re.IGNORECASE,
)
_TRAILING_PUNCTUATION = ".,;:!?"


class OutputNeutralizer:
    """Applies README 8.6 (a)-(f) to model text before it is posted."""

    def __init__(
        self,
        cfg: OutputConfig,
        repo_full_name: str,
        *,
        scanner: SecretScanner | None = None,
    ) -> None:
        self._cfg = cfg
        self._repo_path = "/" + repo_full_name.strip("/").lower()
        self._hosts = frozenset(host.lower() for host in cfg.allowed_link_hosts)
        self._scanner = scanner

    def neutralize(self, text: str) -> str:
        """Return `text` safe to post; raises `GateRejection` on a secret hit (f)."""
        return self._finish(self._neutralize(text))

    def blockquote(self, text: str) -> str:
        """Neutralize `text` and quote every line with `> ` (used for reports)."""
        quoted = "\n".join(f"> {line}".rstrip() for line in self._neutralize(text).split("\n"))
        return self._finish(quoted)

    # Steps --------------------------------------------------------------------

    def _neutralize(self, text: str) -> str:
        text, _ = strip_invisible(text)  # (d) first, so hidden characters cannot mask (a)-(c)
        if self._cfg.escape_leading_slash:
            text = _LEADING_SLASH.sub(r"\1\\/", text)  # (a)
        text = _map_prose(text, lambda prose: _LINK.sub(self._rewrite_link, prose))  # (c)
        if self._cfg.neutralize_mentions:
            text = _map_prose(text, lambda prose: _MENTION.sub(r"`@\1`", prose))  # (b)
        return text

    def _finish(self, text: str) -> str:
        text = self._cap(text)  # (e)
        if self._scanner is not None:
            self._scanner.assert_clean(text)  # (f)
        return text

    def _cap(self, text: str) -> str:
        limit = self._cfg.max_comment_chars
        if len(text) <= limit:
            return text
        return text[: max(0, limit - len(TRUNCATION_MARKER))] + TRUNCATION_MARKER

    # Links ----------------------------------------------------------------------

    def _rewrite_link(self, match: re.Match[str]) -> str:
        url = match.group("url")
        if url is None:
            target = match.group("target")
            if self.is_allowed_url(target):
                return match.group(0)
            return f"{match.group('text')} (`{target}`)"
        trailing = ""
        while url and url[-1] in _TRAILING_PUNCTUATION:
            url, trailing = url[:-1], url[-1] + trailing
        if self.is_allowed_url(url):
            return url + trailing
        return f"`{url}`{trailing}"

    def is_allowed_url(self, url: str) -> bool:
        """True for relative links and for URLs on an allowed host.

        On github.com only this repository's paths are allowed.
        """
        if url.lower().startswith("www."):
            url = "https://" + url
        parts = urlsplit(url)
        if not parts.scheme and not parts.netloc:
            return not url.startswith("//")  # relative link within the page or repo
        host = (parts.hostname or "").lower()
        if parts.scheme.lower() not in ("http", "https") or host not in self._hosts:
            return False
        if host != "github.com":
            return True
        path = parts.path.lower()
        return path == self._repo_path or path.startswith(self._repo_path + "/")


def _map_prose(text: str, transform: Callable[[str], str]) -> str:
    """Apply `transform` to the text outside fenced blocks and inline code spans."""
    pieces: list[str] = []
    position = 0
    for code in _CODE.finditer(text):
        pieces.append(transform(text[position : code.start()]))
        pieces.append(code.group(0))
        position = code.end()
    pieces.append(transform(text[position:]))
    return "".join(pieces)
