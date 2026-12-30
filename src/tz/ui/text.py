"""Clean peer-written text before it reaches a terminal.

Fleet text is data, not terminal commands: C0 controls, DEL, C1 controls,
bidi overrides/isolates and Unicode line separators become spaces.
Characters a person cannot see (tags, zero-width, private use, unassigned) are dropped,
because a model still reads them: they can carry an instruction nobody sees.
A flag built from tag characters, such as England's, prints as a plain black flag.
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any

BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_LINE_SEPS = frozenset("\u2028\u2029")


# Drawn as nothing, yet not in a category that says so.
_BLANKS = frozenset("\u034f\u115f\u1160\u17b4\u17b5\u2065\u2800\u3164\uffa0\ufff0\ufff1\ufff2\ufff3\ufff4\ufff5\ufff6\ufff7\ufff8")
_JOINERS = "\u200c\u200d"
_STYLES = "\ufe0e\ufe0f"


def _is_control(ch: str) -> bool:
    return ch < " " or "\x7f" <= ch <= "\x9f" or ch in BIDI or ch in _LINE_SEPS or "\ud800" <= ch <= "\udfff"


def _is_hidden(ch: str) -> bool:
    if ch < "\xa0":
        return False
    return (
        ch in _BLANKS
        or "\u180b" <= ch <= "\u180f"
        or "\ufe00" <= ch <= "\ufe0f"
        or "\U000e0000" <= ch <= "\U000e0fff"
        or unicodedata.category(ch) in ("Cf", "Co", "Cn")
    )


def _keeps(raw: str, i: int) -> bool:
    """Whether the hidden character at `i` shapes its neighbours: an emoji's style or join, or a join inside a word."""
    ch, before, after = raw[i], raw[i - 1 : i], raw[i + 1 : i + 2]
    if ch in _STYLES:
        return before > " " and not _is_hidden(before) and not _is_control(before)
    if ch not in _JOINERS or after < "\xa0" or _is_hidden(after) or _is_control(after):
        return False
    return before >= "\xa0" and not _is_control(before) and (not _is_hidden(before) or before in _STYLES and _keeps(raw, i - 1))


def _clean(raw: str, keep: str = "") -> str:
    if raw.isascii() and raw.isprintable():
        return raw
    out = []
    for i, ch in enumerate(raw):
        if ch in keep:
            out.append(ch)
        elif _is_control(ch):
            out.append(" ")
        elif not _is_hidden(ch) or _keeps(raw, i):
            out.append(ch)
    return "".join(out)


def clean_controls(value: object) -> str:
    """Replace control characters and bidi marks with spaces, drop hidden characters, keep other spaces as written."""
    return "" if value is None else _clean(str(value))


def clean_line(value: object, cap: int | None = None, *, ellipsis: str = "...") -> str:
    """One printable line: replace controls/bidi with spaces, collapse runs of whitespace, and clip to `cap`."""
    text = " ".join(clean_controls(value).split())
    if cap is None or len(text) <= cap:
        return text
    if cap <= len(ellipsis):
        return text[: max(0, cap)]
    return text[: cap - len(ellipsis)] + ellipsis


def clean_multiline(value: object) -> str:
    """Multi-line text with line breaks and tabs kept, cleaned like `clean_controls` otherwise."""
    return "" if value is None else _clean(str(value).replace("\r\n", "\n"), "\n\t")


def safe_json(value: Any, *, indent: int | None = None, separators: tuple[str, str] | None = None) -> str:
    """JSON text with DEL, C1 controls (including 0x9b CSI), bidi marks, line separators and hidden characters escaped.

    Decodes to the exact same value under `json.loads`, while never writing those characters raw to a terminal.
    """
    raw = json.dumps(value, ensure_ascii=False, indent=indent, separators=separators)
    if raw.isascii() and "\x7f" not in raw:
        return raw
    return "".join(
        json.dumps(ch)[1:-1] if ch >= "\x7f" and (_is_control(ch) or _is_hidden(ch) and not _keeps(raw, i)) else ch
        for i, ch in enumerate(raw)
    )
