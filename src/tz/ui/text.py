"""Clean peer-written text before it reaches a terminal.

Fleet text is data, not terminal commands: C0 controls, DEL, C1 controls,
bidi overrides/isolates and Unicode line separators become spaces.
"""

from __future__ import annotations

import json
from typing import Any

BIDI = frozenset("\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
_LINE_SEPS = frozenset("\u2028\u2029")


def _is_control(ch: str) -> bool:
    return ch < " " or "\x7f" <= ch <= "\x9f" or ch in BIDI or ch in _LINE_SEPS


def clean_controls(value: object) -> str:
    """Replace control characters and bidi marks with spaces, keeping other spaces as written."""
    if value is None:
        return ""
    return "".join(" " if _is_control(ch) else ch for ch in str(value))


def clean_line(value: object, cap: int | None = None, *, ellipsis: str = "...") -> str:
    """One printable line: replace controls/bidi with spaces, collapse runs of whitespace, and clip to `cap`."""
    text = " ".join(clean_controls(value).split())
    if cap is None or len(text) <= cap:
        return text
    if cap <= len(ellipsis):
        return text[: max(0, cap)]
    return text[: cap - len(ellipsis)] + ellipsis


def clean_multiline(value: object) -> str:
    """Multi-line text with line breaks and tabs kept and every other control/bidi character turned to a space."""
    if value is None:
        return ""
    raw = str(value).replace("\r\n", "\n")
    return "".join(ch if ch in ("\n", "\t") or not _is_control(ch) else " " for ch in raw)


def safe_json(value: Any, *, indent: int | None = None, separators: tuple[str, str] | None = None) -> str:
    """JSON text with DEL, C1 controls (including 0x9b CSI), bidi marks and line separators \\uXXXX-escaped.

    Decodes to the exact same value under `json.loads`, while never writing raw control or bidi bytes to a terminal.
    """
    raw = json.dumps(value, ensure_ascii=False, indent=indent, separators=separators)
    return "".join(f"\\u{ord(ch):04x}" if "\x7f" <= ch <= "\x9f" or ch in BIDI or ch in _LINE_SEPS else ch for ch in raw)
