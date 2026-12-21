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

from typing import Any

from ..core.resources import _iso_to_ms
from ..core.types import PROGRAM_CALLER, Refused

STALE_MS = 48 * 3600 * 1000  # same as tz.ui.top.SETTLED_S
HANDLED = "handled/"
_SETTLE = ("done/", "handback/")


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
