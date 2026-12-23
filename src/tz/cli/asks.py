"""What an ask can say about the step it wants a yes for: a plain title, its kind, the option the asker recommends,
how to undo it, and what waits until it is answered.

The fields ride at the end of the ask's own text, one `field: value` line each after a blank line, so every
harness and every older daemon still reads the ask as plain words. `title` and `waits` are for the person who
answers: a decision queue shows the title as the row and the rest behind it. tz acts only on the other three.

The second half is the dial. The person's seat may write `rule/autonomy`: `level: ask`, `review` or `autopilot`, an
optional `until:` time, and `names:` for the other names that person is asked by. When that level covers an ask's
kind, `tz ask` records the recommended option as `proposal/auto-<asker>-<n>` and sends nothing. With no such record
every ask waits for its person, as before.
Everything here is a plain function: the reading and the writing of records is in `verbs.run_ask`.
"""

from __future__ import annotations

import json

KINDS = ("push", "merge", "local", "deploy", "release", "spend", "choice")
FIELDS = ("title", "kind", "recommend", "undo", "waits")  # the order they are written and read in
NEEDED = ("kind", "recommend", "undo")  # what the dial needs before it answers for a person
CAP = 240  # one line a person reads on a card
TITLE_CAP = 80  # one row of a decision queue
DIAL = "rule/autonomy"
# What each level answers. Only kinds that are safe when taken wrongly: nothing here leaves the machine or costs
# money. `push`, `merge`, `deploy`, `release` and `spend` wait for the person at every level, and no record changes that.
LONG = 30_000  # bytes of an ask as the log writes it. A longer record is stored beside the log, where no list shows it
LEVELS: dict[str, tuple[str, ...]] = {"ask": (), "review": ("local",), "autopilot": ("local", "choice")}
AUTO = "proposal/auto-"


def _line(value: object) -> str:
    """One printable line. A field never carries a line break, so it cannot forge the field after it."""
    return " ".join("".join(c if c.isprintable() else " " for c in str(value or "")).split())


def _cap(name: str) -> int:
    return TITLE_CAP if name == "title" else CAP


def with_fields(text: str, kind: str | None = None, recommend: str | None = None, undo: str | None = None,
                title: str | None = None, waits: str | None = None) -> str:
    """The ask text, then a blank line and one line per field given. With no field the text comes back unchanged."""
    given = {"title": title, "kind": kind, "recommend": recommend, "undo": undo, "waits": waits}
    lines = []
    for name in FIELDS:
        value = _line(given[name])
        if given[name] is None:
            continue
        if not value:
            raise ValueError(f"--{name} is empty")
        if len(value) > _cap(name):
            raise ValueError(f"--{name} is {len(value)} characters, the limit is {_cap(name)}")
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
        if not sep or name not in FIELDS or not value or len(value) > _cap(name):
            return whole, {}
        if name in found or any(FIELDS.index(name) < FIELDS.index(seen) for seen in found):
            return whole, {}
        found[name] = value
    if found.get("kind") not in (None, *KINDS):
        del found["kind"]
    return head, found


def _dial(text: object) -> dict[str, str] | None:
    """The dial's own lines: `level`, `until` and `names`. None when one is there twice, which reads as no dial."""
    found: dict[str, str] = {}
    for row in str(text or "").split("\n"):
        name, sep, value = row.partition(":")
        if sep and name.strip() in ("level", "until", "names"):
            if name.strip() in found:
                return None
            found[name.strip()] = value.strip()
    return found


def level(dial: object, now: float) -> str:
    """The level a `rule/autonomy` text sets at time `now`: `ask` unless it says otherwise, plainly and in time.

    One `level:` line and at most one `until:` line (ISO time, UTC when it names no zone). A level tz does not know,
    a line given twice, a time it cannot read or a time that has passed all mean `ask`.
    """
    found = _dial(dial)
    if found is None or found.get("level") not in LEVELS:
        return "ask"
    if "until" in found and not (ends(dial) or 0) > now:
        return "ask"
    return found["level"]


def ends(dial: object) -> float | None:
    """When the dial runs out, as a timestamp. None when it names no time, or one that tz cannot read."""
    import datetime

    try:
        end = datetime.datetime.fromisoformat((_dial(dial) or {})["until"])
        return (end if end.tzinfo else end.replace(tzinfo=datetime.timezone.utc)).timestamp()
    except (KeyError, ValueError, OverflowError):
        return None


def names(dial: object) -> tuple[str, ...]:
    """The other seat names the dial's writer answers for: `names: dana, dana2`. Only the person's own seat may use it."""
    return tuple(name for name in (_dial(dial) or {}).get("names", "").replace(",", " ").split() if name)


def covered(text: object, target: str, asker: str, dial: object, writer: object, now: float, persons: tuple[str, ...] = ()) -> str | None:
    """The level that answers this ask, or None when it waits for its person.

    An ask is answered only when all of this holds. The seat it is addressed to wrote the dial itself, or the
    person's own seat (`persons`, the names a bare terminal and the Fleet page write as) wrote it and names the
    asked seat in `names:`. So no agent seat can make tz answer for another seat. The asker is neither of the two.
    The ask states its kind, the option it recommends and how to undo it, and the dial's level covers that kind.
    An ask too long to be kept whole in the log (LONG) is sent: the away list could not show it.
    """
    mine = writer == target or (writer in persons and target in names(dial))
    if not target or not writer or asker in (target, writer) or (writer in persons and asker in persons) or not mine:
        return None
    got = fields(text)[1]
    if any(name not in got for name in NEEDED):
        return None
    if len(json.dumps(text)) > LONG:
        return None
    now_level = level(dial, now)
    return now_level if got["kind"] in LEVELS[now_level] else None


def auto_key(asker: str, taken: list[str]) -> str:
    """One key per auto answer, naming the seat that asked: `proposal/auto-<asker>-<n>`. Never `proposal/dana-*`."""
    base = f"{AUTO}{asker}-"
    used = [int(k[len(base) :]) for k in taken if k.startswith(base) and k[len(base) :].isdigit()]
    return f"{base}{max(used, default=0) + 1}"


def auto_body(text: str, now_level: str, target: str) -> str:
    """What the record says: one line naming the level and the seat it answered for, then the ask as it was typed."""
    return f"auto: {now_level} for {_line(target)}\n\n{text}"


def auto_read(body: object) -> dict[str, str] | None:
    """Read an auto answer back: `level`, `for`, `question`, `kind`, `recommend`, `undo`, and `title` and `waits` when
    the ask carried them. None when it is not one."""
    first, gap, rest = str(body or "").partition("\n\n")
    now_level, sep, target = first.removeprefix("auto: ").partition(" for ")
    question, got = fields(rest)
    if not first.startswith("auto: ") or not gap or not sep or now_level not in LEVELS or not target or any(name not in got for name in NEEDED):
        return None
    return {"level": now_level, "for": target, "question": question, **got}
