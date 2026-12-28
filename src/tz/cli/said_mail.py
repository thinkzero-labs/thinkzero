"""An unread message, said once at the seat's next `tz claim`, `tz done` or edit.

An agent that only claims and finishes files never runs `tz brief` or `tz recv`, so a teammate's `tz send` would wait unseen
until it had stopped. The edit hook and MCP mark it read, so no wait wakes the seat for it again. The two shell verbs leave it
unread: a shell may cut or drop what they print (`| head -1`, a harness's deadline), and then `tz recv` still has it. A question
stays unread everywhere: the Stop hook still asks for its answer.
"""
from __future__ import annotations

import contextlib
import os
import re
from typing import Any

from ..core.types import SYSTEM_NAMES
from ..ui.text import clean_line

MOST, CAP = 3, 600  # messages at one call, and characters of each
LOOK = 4_000_000  # bytes of the log read at one call, about 15 ms: Pi waits 300 ms for a claim, and a 60 MB log takes 220 to read
_QUOTES = dict.fromkeys(map(ord, '"\u201c\u201d\u201e\u201f\u00ab\u00bb\uff02\u301d\u301e\u301f'), "'")


def _line(row: dict[str, Any], body: str, fleet: str, persons: tuple[str, ...] = ()) -> str:
    text = clean_line(body).translate(_QUOTES)  # one line, and nothing in it can end the quotes: this is another agent's text
    sender = clean_line(row["from"], 120)  # whole: the answer goes to this name
    more = f" Read it whole: tz read tz://{fleet}/msg/{row['id']}" if len(text) > CAP else ""
    reply = f' It is a question. Answer: tz send {sender} "..." --re {row["id"]}' if row["ask"] else ""
    label = "" if row["from"] in persons else " (another agent)"  # a terminal and the Fleet page send as the person whose machine this is
    return f'message from {sender}{label}: "{text[:CAP]}{"…" if len(text) > CAP else ""}"{more}{reply}'


def new_mail(fleet: str, home: str | None, seat: str, *, read: bool = True) -> list[str]:
    """The lines to print, or none. It reads only what the log gained since the last look, so with nothing new it is quick. Of a
    long log, at a first look or after a long gap, it reads the end. Mail from before that waits in `tz recv` and the brief. A
    seat whose place in the log cannot be saved hears nothing here: it would hear the same message at every call."""
    from ..daemon.autostart import person_seats
    from ..daemon.paths import fleet_log_path
    from .inbox import load_seen, save_seen
    from .wake import Mail, _mark_read

    mail, note = Mail(seat, fleet_log_path(fleet, home)), f"mail.{seat}"
    at = load_seen(fleet, home, note).get("at")
    with contextlib.suppress(OSError):
        log = os.stat(mail.path)
        known = isinstance(at, list) and len(at) == 2 and at[0] == log.st_ino and isinstance(at[1], int) and 0 <= at[1] <= log.st_size
        mail.ino, mail.offset = log.st_ino, max(at[1] if known else 0, log.st_size - LOOK)
    mail.refresh()
    here = [mail.ino, mail.offset - len(mail.rest)]  # a half-written line is read again next time
    if mail.ino is None or here == at:
        return []
    save_seen(fleet, home, note, at=here)
    rows = [r for r in mail.pending() if r["from"] not in SYSTEM_NAMES]
    if not rows or load_seen(fleet, home, note).get("at") != here:
        return []
    shown = rows[:MOST]
    if read and (ids := [r["id"] for r in shown if not r["ask"]]):
        _mark_read(fleet, home, seat, ids)
    closed = {r["id"] for r in shown if r["ask"] and r["id"] in mail.answered}  # this seat wrote to the asker before it was shown the question, which closed it
    shown = [{**r, "ask": False} if r["id"] in closed else r for r in shown]
    persons = person_seats(fleet, home)
    return [_line(r, mail.bodies.get(r["id"], r["head"]), fleet, persons) + (f' It was a question, and it is closed. If nothing you sent answers it: tz send {clean_line(r["from"], 120)} "..." --re {r["id"]}' if r["id"] in closed else "") for r in shown] + ([f"{len(rows) - MOST} more: tz recv --all"] if len(rows) > MOST else [])


def after_verb(fleet: str | None, home: str | None, words: list[str], *, read: bool = True) -> str:
    """What `tz claim` and `tz done` add after their own text, or "". A call that names a `read:` scope is a harness's own (the Pi
    extension's), and it drops the output."""
    if any(re.match(r"read:(?!//)", w) for w in words):
        return ""
    try:
        from ..daemon.autostart import resolve_repo_fleet
        from .verbs import _held_agent

        name = resolve_repo_fleet(fleet=fleet, root_needed=False)[0]
        return "".join(line + "\n" for line in new_mail(name, home, _held_agent(name, home), read=read))
    except Exception:
        return ""  # the claim or the done stands whatever happens here
