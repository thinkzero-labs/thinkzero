"""One state for every seat, with a one-line reason. `tz agents` and `tz world` both read it.

    log + live claims + open asks + unread mail ─► seat_states() ─► {seat: SeatState}

The states, from the first rule that fits (the order below is the precedence):

    finished   the seat was closed on purpose, and nothing runs
    running    it holds a live claim and wrote in the last RUNNING_S seconds
    blocked    it waits on a named seat or on the human: an ask it sent that nobody answered,
               or a handoff of its own whose decision is open
    assigned   work was handed or asked to it, and it has written nothing since
    quiet      it holds a live claim but has not written for RUNNING_S seconds
    finished   its last real write was a `tz done`, handback or handoff, and nothing is open
    running    it wrote something in the last RUNNING_S seconds
    has mail   nothing but unread mail
    quiet      everything else

What a state does NOT mean. The log cannot see a process.
- running: a recent write, nothing more. A live claim alone is not running, since a claim outlives the work on it. A seat that only reads is not running. A seat that
  is thinking for ten minutes without a write reads as quiet.
- blocked: an open question in the log. A seat parked in `tz wait` writes no record, so it is not seen
  as blocked unless it also has an open ask or decision.
- assigned: the work is in the log. It does not say that the seat's session exists or has read it.
- finished: it said so. It does not say the work is merged, only that the seat holds nothing. A seat the daemon
  closed after an hour of quiet did not say so, and reads as quiet.
- has mail: unread messages. It does not say they matter.

Pure: nothing is read from disk and no clock is called.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Mapping

from ..core.types import SYSTEM_NAMES
from .text import clean_line
from .top import _ts, age, short

RUNNING_S = 300.0  # a write this recent makes a seat running. Reads do not count
OLD_ASK_S = 7200.0  # an ask or decision unanswered this long is shown as old. The daemon closes an ask only after 2 days (daemon/asks.py)
AUTO_CLOSE_PREFIX = "quiet "  # the daemon's own close reason ("quiet 1h with no live claim"): a close nobody chose
STATES = ("running", "blocked", "assigned", "finished", "has mail", "quiet")  # the order the screens list them in
_WORK_KINDS = frozenset({"claim", "msg", "task.add", "task.take", "task.end", "task.cancel", "task.note", "commit", "resource.tx"})
_DONE_KEYS = ("done/", "handback/", "handoff/")


@dataclass(frozen=True)
class SeatState:
    state: str  # one of STATES
    reason: str  # one line, no trailing period
    on: str | None = None  # blocked: who it waits on
    since: float | None = None  # blocked or assigned: when the ask or the work arrived
    what: str = ""  # blocked or assigned: the question or the task, clipped


def _clip(text: str, n: int = 60) -> str:
    return clean_line(text, n, ellipsis="…")


def seat_states(
    events: Iterable[dict[str, Any]],
    now: float,
    *,
    seats: Iterable[str],
    live: Mapping[str, list[str]],
    closed: Mapping[str, str],
    unread: Mapping[str, int],
    asks: Iterable[tuple[str, str, str, float]],
    handoffs: Mapping[str, dict[str, Any]],
    answered: Mapping[str, Any],
) -> dict[str, SeatState]:
    """`seats` are the names to judge. `live` maps a seat to the targets of its live claims, `closed` to why it was closed,
    `unread` to its unread count. `asks` are the open asks (asker, target, question, ts). `handoffs` and `answered` are
    from `cli.handoff.fold`. Seat names are matched after `short()`, so a uuid name and its short form are one seat."""
    last_write: dict[str, float] = {}  # any write, a release or a withdrawal too
    last_work: dict[str, float] = {}  # a write that is more work
    last_done: dict[str, float] = {}  # a done, handback, handoff or task end
    tasks: dict[str, tuple[str, str, float, str]] = {}  # open task id -> assignee, who gave it, when, its words
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind, who = str(ev.get("kind") or ""), short(ev.get("agent") or "")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        tid = str(ev.get("task") or body.get("id") or "")
        if kind == "task.add" and body.get("agent") and who:  # tasks first: the program adds some, and a hand is not a write
            tasks[tid] = (short(body["agent"]), who, _ts(ev.get("t"), now), _clip(body.get("objective") or ""))
        elif kind == "task.hand" and body.get("to") and who:
            tasks[tid] = (short(body["to"]), who, _ts(ev.get("t"), now), tasks[tid][3] if tid in tasks else "")
        elif kind in ("task.end", "task.cancel"):
            tasks.pop(tid, None)
        if kind not in _WORK_KINDS or not who or who in SYSTEM_NAMES:
            continue
        when = _ts(ev.get("t"), -1.0)
        if when < 0:
            continue  # no usable time: it cannot make a seat running or finished
        last_write[who] = max(last_write.get(who, 0.0), when)
        key = str(body.get("key") or "") if kind == "claim" else ""
        if (kind == "claim" and body.get("body") is None) or (kind == "resource.tx" and body.get("op") not in ("acquire", "renew")):
            pass  # a release or a withdrawal is the end of work, not more of it
        elif key.startswith(_DONE_KEYS) or (kind == "task.end" and body.get("status") != "failed"):
            last_done[who] = max(last_done.get(who, 0.0), when)
        else:
            last_work[who] = max(last_work.get(who, 0.0), when)
    sent: dict[str, list[tuple[float, str, str]]] = {}  # asker -> (ts, waits on, what)
    arrived: dict[str, list[tuple[float, str, str, str]]] = {}  # target -> (ts, from, verb, text)
    for asker, target, text, ts in asks:
        sent.setdefault(short(asker), []).append((ts, short(target), _clip(text)))
        arrived.setdefault(short(target), []).append((ts, short(asker), "asked", _clip(text)))
    for key, h in handoffs.items():
        if h.get("ask") and key not in answered:
            ts, by, decider = _ts(h.get("t"), now), short(h["by"]), h.get("decider")
            sent.setdefault(by, []).append((ts, short(decider) if decider else "the human", _clip(h["ask"])))
            if decider:
                arrived.setdefault(short(decider), []).append((ts, by, "asked for a decision", _clip(h["ask"])))
    for tid, (assignee, giver, when, text) in tasks.items():
        if assignee != giver:
            arrived.setdefault(assignee, []).append((when, giver, "handed task " + tid, text))
    out: dict[str, SeatState] = {}
    shut = frozenset(short(n) for n, why in closed.items() if why)  # mail to a closed seat waits for it, so an ask to one is not old
    for name in seats:
        s = short(name)
        out[name] = _one(s, now, last_write.get(s), last_work.get(s, 0.0), last_done.get(s, 0.0), live.get(s) or live.get(name) or [], closed.get(s) or closed.get(name),
                         int(unread.get(s, unread.get(name, 0)) or 0), sorted(sent.get(s, []), reverse=True), sorted(arrived.get(s, []), reverse=True), shut)
    return out


def _one(seat: str, now: float, wrote: float | None, work: float, done: float, live: list[str], closed: str | None, unread: int,
         sent: list[tuple[float, str, str]], arrived: list[tuple[float, str, str, str]], shut: frozenset[str] = frozenset()) -> SeatState:
    ago = lambda t: age(now - t)  # noqa: E731
    if closed and not live:
        why = clean_line(closed)
        waits = f", {n} waiting for it" if (n := unread + sum(a[2].startswith("handed task") for a in arrived)) else ""  # mail it has not read, and work handed to it
        if closed.startswith(AUTO_CLOSE_PREFIX):
            return SeatState("quiet", f"closed by the daemon ({why}); it did not hand off{waits}")
        return SeatState("finished", f"closed ({why}){waits}")
    holds = f"holds {len(live)} live claim{'s' * (len(live) != 1)}: {_clip(live[0], 40)}" if live else ""
    if live and wrote is not None and now - wrote <= RUNNING_S:
        return SeatState("running", f"{holds}, wrote {ago(wrote)} ago")
    if sent:
        ts, on, what = sent[0]
        on_s = clean_line(on)
        oldest = min((x[0] for x in sent if x[1] not in shut), default=now)  # mail to a closed seat waits for it: never old
        more = f" (+{len(sent) - 1} more{f', oldest {ago(oldest)}' * (now - oldest >= OLD_ASK_S)})" if len(sent) > 1 else ""
        old = now - ts >= OLD_ASK_S and on not in shut
        return SeatState("blocked", f"waits on {on_s} for {ago(ts)}{' (old)' * old}{' (closed, mail waits)' * (on in shut)}: {what}{more}", on_s, ts, what)
    fresh = [a for a in arrived if wrote is None or a[0] > wrote]
    if fresh:
        ts, giver, verb, what = fresh[0]
        giver_s, verb_s = clean_line(giver), clean_line(verb)
        return SeatState("assigned", f"{giver_s} {verb_s} {ago(ts)} ago, nothing written since" + (f": {what}" if what else ""), giver_s, ts, what)
    if live:  # a claim outlives the work on it: holding one without a recent write is not running
        return SeatState("quiet", f"{holds}, " + ("never wrote" if wrote is None else f"last wrote {ago(wrote)} ago"))
    if done and done >= work and (wrote is not None):
        return SeatState("finished", f"handed off {ago(done)} ago, holds nothing")
    if wrote is not None and now - wrote <= RUNNING_S:
        return SeatState("running", f"wrote {ago(wrote)} ago")
    if unread:
        return SeatState("has mail", f"{unread} unread")
    return SeatState("quiet", "never wrote" if wrote is None else f"last wrote {ago(wrote)} ago")
