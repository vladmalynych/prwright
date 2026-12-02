"""Input sanitizer: untrusted GitHub text -> agent context (README 8.5).

The pipeline follows the spec's numbered steps exactly. `strip_invisible` (step 6)
is also used by the output neutralizer (README 8.6 d).
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import replace

from prwright.config import SanitizerConfig
from prwright.markers import ANY_BOT_MARKER
from prwright.models import Comment
from prwright.state import SanitizerCounts

TRUNCATION_MARKER = "\n[truncated by prwright]"
OWNER_ASSOCIATION = "OWNER"

_HTML_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_IMG_TAG = re.compile(r"<img\b[^>]*>", re.IGNORECASE)
_MD_IMAGE_ALT = re.compile(r"!\[[^\]]*\]\(")
_MD_LINK_TITLE = re.compile(r"\]\(\s*([^\s)]+)\s+(?:\"[^\"]*\"|'[^']*'|\([^)]*\))\s*\)")
# A tag name followed by whitespace, `/` or `>`; `<https://...>` autolinks do not match.
_HTML_TAG = re.compile(r"<(/?)([A-Za-z][A-Za-z0-9-]*)(?=[\s/>])([^>]*)>")
_HREF = re.compile(r"""\bhref\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", re.IGNORECASE)
_ANSI = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])")

_INVISIBLE_RANGES = (
    (0xE0000, 0xE007F),  # Tags
    (0x200B, 0x200F),  # zero-width and direction marks
    (0x202A, 0x202E),  # bidi embeddings and overrides
    (0x2060, 0x2064),  # word joiner and invisible operators
    (0xFEFF, 0xFEFF),  # BOM / zero-width no-break space
)


def _is_invisible(char: str) -> bool:
    code = ord(char)
    if any(low <= code <= high for low, high in _INVISIBLE_RANGES):
        return True
    return unicodedata.category(char) == "Cf"


def strip_invisible(text: str) -> tuple[str, int]:
    """Delete the characters of README 8.5 step 6. Returns the text and the removal count."""
    text, ansi = _ANSI.subn("", text)
    kept = [char for char in text if not _is_invisible(char)]
    return "".join(kept), ansi + len(text) - len(kept)


def truncate_utf8(text: str, max_bytes: int, marker: str = TRUNCATION_MARKER) -> tuple[str, bool]:
    """Cap `text` at `max_bytes` UTF-8 bytes (marker included) on a code-point boundary."""
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, False
    room = max(0, max_bytes - len(marker.encode("utf-8")))
    return data[:room].decode("utf-8", errors="ignore") + marker, True


class Sanitizer:
    """Runs the README 8.5 pipeline and keeps running counts for `state.sanitizer`."""

    def __init__(self, cfg: SanitizerConfig, owner: str) -> None:
        self._cfg = cfg
        self._owner = owner.casefold()
        self._allowed_tags = frozenset(tag.lower() for tag in cfg.html_allowlist)
        self.counts = SanitizerCounts()

    @property
    def hidden_content(self) -> int:
        """Hidden-content count; non-zero on an owner issue raises an alert (8.5 step 8)."""
        return self.counts.html_comments + self.counts.invisible_chars

    # Step 1 -----------------------------------------------------------------

    def filter_comments(self, comments: list[Comment]) -> list[Comment]:
        """Keep owner comments with association OWNER and no `prwright:` marker."""
        kept = [c for c in comments if self._is_trusted(c)]
        self.counts.dropped_comments += len(comments) - len(kept)
        return kept

    def _is_trusted(self, comment: Comment) -> bool:
        return (
            comment.author.casefold() == self._owner
            and comment.author_association == OWNER_ASSOCIATION
            and ANY_BOT_MARKER not in comment.body
        )

    # Steps 2-7 --------------------------------------------------------------

    def clean_text(self, text: str, max_bytes: int) -> str:
        """Run steps 2-7 on one field and cap it at `max_bytes`."""
        text = self._strip_markup(text)
        text = self._strip_markup(html.unescape(text))  # step 4: decode, then repeat 2-3
        text = unicodedata.normalize("NFKC", text)  # step 5
        text, removed = strip_invisible(text)  # step 6
        self.counts.invisible_chars += removed
        text, truncated = truncate_utf8(text, max_bytes)  # step 7
        if truncated:
            self.counts.truncated_fields += 1
        return text

    def clean_issue_body(self, text: str) -> str:
        return self.clean_text(text, self._cfg.max_issue_body_bytes)

    def clean_comment(self, comment: Comment) -> Comment:
        return replace(comment, body=self.clean_text(comment.body, self._cfg.max_comment_bytes))

    def _strip_markup(self, text: str) -> str:
        """Steps 2 and 3: HTML comments, images, link titles and disallowed tags."""
        text, comments = _HTML_COMMENT.subn("", text)
        self.counts.html_comments += comments
        text = _IMG_TAG.sub("", text)
        text = _MD_IMAGE_ALT.sub("![](", text)
        text = _MD_LINK_TITLE.sub(r"](\1)", text)
        return _HTML_TAG.sub(self._rewrite_tag, text)

    def _rewrite_tag(self, match: re.Match[str]) -> str:
        closing, name, attrs = match.group(1), match.group(2).lower(), match.group(3)
        if name not in self._allowed_tags:
            return ""
        if closing:
            return f"</{name}>"
        if name == "a":
            href = _HREF.search(attrs)
            if href:
                return f"<a href={href.group(1)}>"
        return f"<{name}>"
