"""Text sanitization for GitHub issue content passed to the coding agent.

Provides two layers of defense:
- ``hidden_markup`` rejects raw markdown containing HTML comments, collapsed
  blocks, hidden attributes, reference-link definitions, or invisible Unicode
  characters.
- ``visible`` strips HTML comments, ``<details>`` blocks, raw HTML tags, and
  non-rendering Unicode categories so only visible text reaches the agent.
"""

import re
import unicodedata

HIDDEN = re.compile(
    r"<!--|<details\b|<summary\b|<[A-Za-z][^>]*\bhidden\b|\[[^\]]*\]:\s*\S",
    re.IGNORECASE,
)

_INVISIBLE_CHARS = "\u200b\u200c\u200d\u2060\ufeff"
_HTML_COMMENT_RE = re.compile(r"<!--.*?(-->|$)", re.DOTALL)
_DETAILS_RE = re.compile(r"<details\b.*?(</details>|$)", re.DOTALL | re.IGNORECASE)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^>]*>")
_NON_RENDERING_CATEGORIES = ("Cc", "Cf", "Co", "Cn", "Cs")


def hidden_markup(raw: str) -> str | None:
    """Return a rejection reason if *raw* hides text a reader cannot see at a glance.

    Flags HTML comments, ``<details>``/``<summary>`` blocks, elements with a
    ``hidden`` attribute, markdown reference link definitions, Unicode tag
    characters (``U+E0000..U+E007F``), and zero-width or BOM characters.
    Returns ``None`` when no hidden markup or invisible characters are found.
    """
    if HIDDEN.search(raw) or any(
        0xE0000 <= ord(ch) <= 0xE007F or ch in _INVISIBLE_CHARS for ch in raw
    ):
        return "body hides text (comments, collapsed blocks or invisible characters)"
    return None


def visible(text) -> str:
    """Return only the text a maintainer saw when labelling an issue.

    Drops HTML comments (including unclosed ``<!--``), ``<details>`` blocks
    (including unclosed blocks), and raw HTML tags, and keeps only characters
    that render (preserving ``\\n`` and ``\\t`` while removing control, format,
    private-use, unassigned, and surrogate code points).
    """
    text = str(text or "")
    text = _HTML_COMMENT_RE.sub("", text)
    text = _DETAILS_RE.sub("", text)
    text = _HTML_TAG_RE.sub("", text)
    text = "".join(
        ch
        for ch in text
        if ch in "\n\t" or unicodedata.category(ch) not in _NON_RENDERING_CATEGORIES
    )
    return text.strip()
