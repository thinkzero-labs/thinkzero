"""What an ask can say about the step it wants a yes for: its kind, the option the asker recommends, and how to undo it.

The three fields ride at the end of the ask's own text, one `field: value` line each after a blank line, so every
harness and every older daemon still reads the ask as plain words. This file only writes and reads them. It decides nothing.
"""

from __future__ import annotations

KINDS = ("push", "merge", "local", "deploy", "release", "spend", "choice")
FIELDS = ("kind", "recommend", "undo")
CAP = 240  # one line a person reads on a card


def _line(value: object) -> str:
    """One printable line. A field never carries a line break, so it cannot forge the field after it."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())


def with_fields(text: str, kind: str | None = None, recommend: str | None = None, undo: str | None = None) -> str:
    """The ask text, then a blank line and one line per field given. With no field the text comes back unchanged."""
    given = {"kind": kind, "recommend": recommend, "undo": undo}
    lines = []
    for name in FIELDS:
        value = _line(given[name])
        if given[name] is None:
            continue
        if not value:
            raise ValueError(f"--{name} is empty")
        if len(value) > CAP:
            raise ValueError(f"--{name} is {len(value)} characters, the limit is {CAP}")
        if name == "kind" and value not in KINDS:
            raise ValueError(f"--kind {value} is not one of {', '.join(KINDS)}")
        lines.append(f"{name}: {value}")
    if not lines:
        return text
    question = fields(text)[0]  # flags replace fields already typed into the text, they never stack
    return question.rstrip() + "\n\n" + "\n".join(lines)


def fields(text: object) -> tuple[str, dict[str, str]]:
    """Split an ask into its question and its fields.

    Only the last block counts, and only when every line in it is a known field given once, in order. Anything else is
    the question, so a sentence that happens to start with `undo:` in the middle of an ask is never read as a field.
    An unknown kind is dropped, which leaves the ask with no kind: it waits for the person like any plain ask.
    """
    whole = str(text or "")
    head, gap, tail = whole.rstrip().rpartition("\n\n")
    if not gap:
        return whole, {}
    found: dict[str, str] = {}
    for row in tail.split("\n"):
        name, sep, value = row.partition(": ")
        value = _line(value)
        if not sep or name not in FIELDS or not value or len(value) > CAP:
            return whole, {}
        if name in found or any(FIELDS.index(name) < FIELDS.index(seen) for seen in found):
            return whole, {}
        found[name] = value
    if found.get("kind") not in (None, *KINDS):
        del found["kind"]
    return head, found
