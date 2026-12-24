"""`tz broadcast`: one message to every active seat, sent as plain `tz send` messages from the caller's seat.

It claims nothing about who typed it. Any seat can run it, so the message names its sender like any other.
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
from typing import Any

MARK = "(to every seat) "
SESSION_ENDED = "left: session ended"  # how the SessionEnd hook closes a seat (hooks/install.py)
WINDOW_S = 600  # the same text again within ten minutes is a retry, not a new message


def recipients(rows: list[dict[str, Any]], me: str | None, *, every: bool = False) -> list[str]:
    """Seats that would read it: not closed, joined, not the sender. Without `every`, only the ones `tz agents` shows."""
    from .agents import pick

    shown = rows if every else pick(rows)
    return sorted(r["seat"] for r in shown if not r.get("closed") and r.get("joined", True) and r["seat"] != me)


def resting(rows: list[dict[str, Any]], me: str | None) -> list[str]:
    """Seats whose harness session ended in the last day. The agent did not say it was done, as `tz leave` does: a loop of
    `claude -p --resume` ends a session after each turn. The message waits in the mail of the session that comes back."""
    from .agents import OLD_S

    return sorted(r["seat"] for r in rows if str(r.get("closed") or "").startswith(SESSION_ENDED) and r.get("joined", True)
                  and r["acted_s"] is not None and r["acted_s"] <= OLD_S and r["seat"] != me)


def key_for(text: str, now: float, seat: str) -> str:
    """An idempotency key per recipient, since the daemon keys by sender: a retry inside the window sends nothing new,
    the same words later are a new message."""
    return f"broadcast-{hashlib.sha256(text.encode()).hexdigest()[:16]}-{int(now // WINDOW_S)}-{seat}"


def already(events: list[dict], me: str | None, text: str, now: float) -> set[str]:
    """Seats this sender already told the same words to, inside the window. `key_for` cuts time into fixed slots, so a
    retry just after a slot ends has a new key: a key from the slot before counts too, while its message is that recent."""
    from .wake import _when

    told = set()
    for ev in events:
        if not (isinstance(ev, dict) and ev.get("kind") == "msg" and ev.get("agent") == me and isinstance(body := ev.get("body"), dict)):
            continue
        to, key = str(body.get("to")), body.get("key")
        if key == key_for(text, now, to) or (key == key_for(text, now - WINDOW_S, to) and now - _when(ev.get("t")) < WINDOW_S):
            told.add(to)
    return told


def run_broadcast(args: Any, text: str, *, every: bool = False) -> int:
    from ..core.fleet import State
    from ..core.sync import build_agents
    from ..core.types import PROGRAM_CALLER
    from ..daemon.leases import rows_from_events
    from ..daemon.paths import fleet_dir
    from ..ui.top import build, daemon_up
    from .agents import seat_rows
    from .cards import cards_from
    from .live import Tail
    from .output import fail
    from .verbs import _held_agent

    text = text.strip()
    if not text:
        return fail("broadcast", "nothing to send: give the text", 'tz broadcast "stop and run the suite"')
    path = os.path.join(fleet_dir(args.fleet, args.home), "log.jsonl")
    tail = Tail(path)
    tail.read()
    now = time.time()
    events = tail.events
    snap = build(args.fleet, events, rows_from_events(args.fleet, events, now, args.home), now, daemon=daemon_up(args.fleet, args.home))
    try:
        core = build_agents(State.from_events(args.fleet, events), PROGRAM_CALLER, include_gone=True)
    except (KeyError, TypeError, ValueError, AttributeError):
        return fail("broadcast", "the log has a damaged entry, so the seats cannot be listed", "tz doctor")
    me = _held_agent(args.fleet, args.home)  # the seat the daemon will send as
    rows = seat_rows(snap, core, now, cards_from(events))
    asleep = resting(rows, me)
    to = recipients(rows, me, every=every) + asleep
    if not to:
        hint = "tz agents --all" if every else f'tz broadcast --all "{text[:40]}"'
        print(f"tz broadcast: no other {'open' if every else 'active'} seat on fleet {args.fleet}, so nothing was sent. Try: {hint}", file=sys.stderr)
        return 1
    from ..__main__ import _cli_call_helper

    jsonl = bool(getattr(args, "jsonl", False))
    told = already(events, me, text, now)
    done_before = [seat for seat in to if seat in told]
    if not (fresh := [seat for seat in to if seat not in told]):
        if jsonl:
            print(json.dumps({"sent": [], "already": done_before, "refused": []}))
            return 0
        print(f"ok already sent to {len(to)} seat{'s' * (len(to) != 1)} in the last {WINDOW_S // 60} minutes, so nothing new was sent. Replies: tz recv")
        return 0
    to = fresh
    res = _cli_call_helper(args, [("send", {"to": seat, "body": MARK + text, "key": key_for(text, now, seat), "notice": True}) for seat in to])  # a notice answers no ask
    sent, refused = [], []
    for seat, r in zip(to, res):
        if isinstance(r, dict) and "refused" in r:
            refused.append(f"{seat} ({r['refused']})")
        else:
            sent.append(seat)
    if jsonl:
        print(json.dumps({"sent": sent, "already": done_before, "refused": refused}))
        return 2 if refused else 0
    if sent:
        later = [seat for seat in sent if seat in asleep]
        print(f"ok sent to {len(sent)} seat{'s' * (len(sent) != 1)} as {me}: {', '.join(sent)}" + (f" ({len(done_before)} already had it)" if done_before else "") + ". Replies come to you: tz recv"
              + (f"\nsession ended: {', '.join(later)}. The message waits for {'it' if len(later) == 1 else 'them'} to come back" if later else ""))
    if refused:
        print(f"tz broadcast: {len(refused)} refused: {'; '.join(refused)}. Check them: tz agents --all", file=sys.stderr)
        return 2
    return 0
