"""Ask expiry: close an ask the log shows nobody needs answered any more.

An open ask record `ask/<target>/<asker>-<n>` closes on the daemon's sweep when one of these holds:

- answered: a later done or handback record, written by the asker or the asked seat, cites the ask (its record or its
  message address or its key, as `--cites` writes). Only a cite counts: text that mentions the key may say it still waits.
- stale: nobody replied for two days. The same age at which the brief stops showing a settled handoff.

An asker that left is not a reason: `tz leave` already returns its asks, and a lost connection may still be running.

Each close writes `handled/<ask key>`, one line on why, so a person can see what tz did without them (`tz get handled/`),
and the asker gets one message per sweep listing its closed asks. The ask's message is cancelled, so the asked seat owes
nothing. Run under the fleet's lock.
"""

from __future__ import annotations

import os
from typing import Any

from ..core.resources import _iso_to_ms
from ..core.types import PROGRAM_CALLER, Caller, Refused

STALE_MS = 48 * 3600 * 1000  # same as tz.ui.top.SETTLED_S
HANDLED = "handled/"
_SETTLE = ("done/", "handback/")
QUIET_ASK_MS = 15 * 60 * 1000  # close only when an unread ask addressed to the seat is itself this old
AGENT_MARK = "agent"  # seat card key the seat sets on itself; harness is not this mark
MARKED = frozenset(("yes", "true", "1"))


def parts(key: str) -> tuple[str, str] | None:
    """`ask/<target>/<asker>-<n>` to (target, asker), or None for any other key."""
    bits = key.split("/")
    if len(bits) != 3 or bits[0] != "ask" or "-" not in bits[2]:
        return None
    asker, _, n = bits[2].rpartition("-")
    return (bits[1], asker) if asker and n.isdecimal() else None


def moot(state: Any, now_ms: int) -> list[tuple[dict[str, Any], str]]:
    """Pure over the fleet state. Each open ask the log shows is moot, with the reason in a few words."""
    claims = list(state.claims.claims.values())
    settles = [c for c in claims if str(c["key"] or "").startswith(_SETTLE) and c["board"] is None and c["body"] is not None]
    out: list[tuple[dict[str, Any], str]] = []
    for c in claims:
        if not c["active"] or c["kind"] != "question" or c["board"] is not None or not (ends := parts(str(c["key"] or ""))):
            continue
        target, asker = ends
        mine = {c["address"], c["key"], *c["cites"]}  # its record, its key, or its message
        hit = next((s for s in settles if s["seq"] > c["seq"] and s["agent"] in (asker, target) and mine & set(s["cites"])), None)
        if hit:
            out.append((c, f"answered in {hit['key']}"))
            continue
        try:
            age = now_ms - _iso_to_ms(c["t"])
        except (TypeError, ValueError):
            continue
        if age >= STALE_MS:
            out.append((c, f"no reply in {age // 86_400_000} days" if age >= 2 * 86_400_000 else "no reply in 2 days"))
    return out


def _unknown_harness(fl: Any, name: str) -> bool:
    """True when this seat ever joined with no known harness. A person at a plain shell looks like that."""
    return any(s.get("agent") == name and s.get("harness") in (None, "unknown") for s in fl.state.seats.seats.values())


def _self_marked_agent(fl: Any, name: str) -> bool:
    """True when this seat wrote seat/<name> with agent=yes. Another writer's note is not a mark."""
    from ..cli.cards import parse

    cid = fl.state.claims.by_board_key.get((None, f"seat/{name}"))
    claim = fl.state.claims.claims.get(cid) if cid else None
    if not claim or not claim.get("active") or claim.get("agent") != name:
        return False
    body = claim.get("body")
    if isinstance(body, dict):
        body = body.get("head") or ""
    return parse(body).get(AGENT_MARK) in MARKED


def _may_quiet_close(fl: Any, name: str, given: set[str]) -> bool:
    """Auto names, or a chosen name the seat marked as an agent's. Unmarked chosen names stay open."""
    from .autostart import is_auto_name

    return is_auto_name(name, given) or _self_marked_agent(fl, name)


def listening(fl: Any) -> set[str]:
    """The seats that a wake hook or `tz wait --mail` on this machine is waiting for."""
    from ..cli.wake import waiting

    try:
        return waiting(fl.name, os.path.dirname(fl.folder))
    except OSError:
        return set()


def _mail_waiter_alive(fl: Any, seat: str) -> bool:
    return seat in listening(fl)


def _unread_ask_old(msg: dict[str, Any], now_ms: int) -> bool:
    """True when this unread ask was sent to the seat by name and is itself at least 15 minutes old. One the seat answered
    without opening its mail, as from the text of a wake, does not count."""
    if not msg.get("ask") or msg.get("answered_by") or msg.get("target_kind") not in ("agent", "name"):
        return False
    try:
        return now_ms - _iso_to_ms(str(msg.get("t") or "")) >= QUIET_ASK_MS
    except (TypeError, ValueError):
        return False


def release_quiet_asks(fl: Any, now_ms: int, given: set[str] | None = None) -> list[str]:
    """Close a quiet auto seat, or a chosen name marked as an agent's, when an unread ask is itself 15 minutes old.

    An unmarked chosen name stays open, including copper, dana and lead. Harness is not the mark.
    A seat that ever joined with harness None or unknown stays open: a person at a plain shell gets a name like sh4242.
    Unread notes and an owed ask the seat already read do not close a seat. A live claim or a held task keeps it open.
    A person seat and a captain stay open. Closing returns owed asks to their senders. Unread mail stays for when
    the seat returns. The next tz call opens the seat again. A live `tz wait --mail` means the chat can still be
    woken, so it is left alone.
    """
    from .autostart import given_names

    closed: list[str] = []
    st = fl.state
    live = {g["holder"] for g in st.resources.active(now_ms=now_ms)}
    names = given if given is not None else given_names(os.path.dirname(fl.folder))
    for name, ag in list(st.seats.agents.items()):
        if ag.get("closed") or not ag.get("seat") or not _may_quiet_close(fl, name, names):
            continue
        if name in st.captains or name in st._rights or name in live or st.tasks.open_held.get(name) or _unknown_harness(fl, name):
            continue
        heard = st.heard.get(name)
        if heard is None:
            continue
        try:
            quiet = now_ms - _iso_to_ms(heard)
        except (TypeError, ValueError):
            continue
        if quiet < QUIET_ASK_MS:
            continue
        if _mail_waiter_alive(fl, name):
            continue
        try:
            unread = st.messages.unread(Caller(name), st._boards, ag.get("inbox_mark") or 0, ag.get("inbox_ahead") or {})
        except Exception:
            continue
        if not any(_unread_ask_old(m, now_ms) for m in unread):
            continue
        try:
            fl.leave(name, "quiet with an unread ask at least 15m old and no mail waiter", _caller=PROGRAM_CALLER)
            closed.append(name)
        except (Refused, ValueError):
            pass
    return closed


def expire(fl: Any, now_ms: int) -> list[str]:
    """Close every moot ask. Returns the keys it closed."""
    closed: list[str] = []
    told: dict[str, list[str]] = {}
    msgs = fl.state.messages.messages
    for c, why in moot(fl.state, now_ms):
        key = str(c["key"])
        target, asker = parts(key) or ("?", "?")
        try:
            cited = [a for a in c["cites"] if a.rsplit("/", 1)[-1] in msgs and not msgs[a.rsplit("/", 1)[-1]]["cancelled"]]
            for addr in cited:
                fl.cancel(addr, _caller=PROGRAM_CALLER)  # also closes the record that cites it
            if fl.state.claims.claims[c["id"]]["active"]:
                fl.cancel(c["address"], _caller=PROGRAM_CALLER)
            fl.publish({"kind": "evidence", "priority": "low", "body": f"Closed ask {key} from {asker} to {target}: {why}.", "cites": [c["address"]]},
                       key=HANDLED + key, _caller=PROGRAM_CALLER)
        except (Refused, ValueError, KeyError):
            continue
        closed.append(key)
        if asker in fl.state.seats.agents:
            told.setdefault(asker, []).append(f"{key} to {target}: {why}")
    for asker, lines in told.items():  # one message per asker, however many closed
        head = f"tz closed your ask {lines[0]}." if len(lines) == 1 else f"tz closed {len(lines)} of your asks: " + "; ".join(lines[:5]) + (f"; and {len(lines) - 5} more (tz get handled/)." if len(lines) > 5 else ".")
        try:
            fl.send(asker, head + " Ask again if you still need it: tz ask", _caller=PROGRAM_CALLER)
        except Refused:
            pass  # the program's message limit: the handled records still say it
    return closed
