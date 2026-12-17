"""`tz agents`: one row per seat. When it last acted, how far behind the log it is, and what waits on it."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

from ..core.types import SYSTEM_NAMES
from .cards import cards_from, parent_of
from ..ui.seat_state import RUNNING_S, SeatState, seat_states
from ..ui.top import Snap, age, short

STALE_S = 600.0  # idle this long while claims, asks or mail wait on it: someone should know
RECENT_S = 3_600.0  # without --all, a seat shows if it acted this recently
OLD_S = 86_400.0  # or if something waits on it and it acted this recently; older ones are only counted


def seat_rows(snap: Snap, core: list[dict[str, Any]], now: float, cards: dict[str, dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """Pure. `core` is the agents rows of the replayed log: `behind` counts the events since the seat's calls were last told the news.

    `cards` are the seats' own cards. Each row carries its card whole, so a key this code does not know still reaches `--json`.
    """
    by_core = {str(r["name"]): r for r in core if isinstance(r, dict) and r.get("name")}
    holds: dict[str, int] = {}
    owes: dict[str, int] = {}
    for w in snap.work:
        if w.live:
            holds[w.seat] = holds.get(w.seat, 0) + 1
    for _asker, target, _q, _ts in snap.asks:
        owes[target] = owes.get(target, 0) + 1
    out = []
    names = (set(snap.heard) | set(by_core)) - SYSTEM_NAMES
    for name in names:
        c, s, acted = by_core.get(name, {}), short(name), snap.heard.get(name)
        row = {
            "seat": name,
            "acted_s": None if acted is None else max(0, round(now - acted)),
            "behind": c["behind"] if isinstance(c.get("behind"), int) else None,
            "unread": int(c.get("inbox_unread") or 0),
            "owes": max(int(c.get("owes") or 0), owes.get(s, 0)),
            "holds": holds.get(s, 0) + int(c.get("holds") or 0),
        }
        row["card"] = dict((cards or {}).get(name, {}))
        row["parent"] = parent_of(name, row["card"], names)
        row["harness"] = row["card"].get("harness") or (c.get("harness") if c.get("harness") != "unknown" else None)  # a seat with no card still said its harness when it joined
        row["joined"] = name in by_core  # false: the name wrote to the log (a resource lock, say) but never took a seat
        row["closed"] = c.get("closed") or None  # closed on purpose with tz leave or tz close: nothing waits on it
        row["stale"] = not row["closed"] and bool(row["holds"] or row["owes"] or row["unread"]) and (row["acted_s"] is None or row["acted_s"] > STALE_S)
        out.append(row)
    out.sort(key=lambda r: (r["acted_s"] is None, r["acted_s"] or 0, r["seat"]))
    return out


def with_states(rows: list[dict[str, Any]], events: list[dict[str, Any]], snap: Snap, hand: dict[str, Any], now: float) -> dict[str, SeatState]:
    """Adds `state` and `state_reason` to every row and returns the full result by seat. A name that never joined is `quiet`: it is not a seat."""
    live: dict[str, list[str]] = {}
    for w in snap.work:
        if w.live:
            live.setdefault(w.seat, []).append(w.target)
    real = [r for r in rows if r.get("joined", True)]
    got = seat_states(
        events, now, seats=[r["seat"] for r in real], live=live, closed={r["seat"]: str(r["closed"]) for r in real if r.get("closed")},
        unread={r["seat"]: r["unread"] for r in real}, asks=snap.asks, handoffs=hand["handoffs"], answered=hand["answered"],
    )
    for r in rows:
        st = got.get(r["seat"]) or SeatState("quiet", "never joined: it wrote to the log but took no seat")
        r["state"], r["state_reason"] = st.state, st.reason
    return got


def pick(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The default view: seats active in the last hour, stale ones from the last day, and closed ones that still hold or owe."""
    return [r for r in rows if r["acted_s"] is not None and ((r["holds"] or r["owes"]) and r["acted_s"] <= OLD_S if r.get("closed") else r["acted_s"] <= RECENT_S or (r["stale"] and r["acted_s"] <= OLD_S))]


def render(rows: list[dict[str, Any]], fleet: str, seq: int, hidden: list[dict[str, Any]]) -> str:
    """Seats that never joined are not rows: they are counted on the last line, with the hidden ones."""
    nameless = [r for r in rows + hidden if not r.get("joined", True)]
    hidden = [r for r in hidden if r.get("joined", True)]
    cols = ("SEAT", "ACTED", "BEHIND", "UNREAD", "OWES", "HOLDS")
    rows = [r for r in rows if r.get("joined", True)]  # a name that never joined is counted below, not listed as a seat
    w = max([14] + [len(short(r["seat"])) for r in rows])
    t = lambda v: "-" if v is None else age(v)  # noqa: E731
    lines = [f"tz agents  {fleet}  seq {seq}", f"{cols[0]:<{w}}  " + "  ".join(f"{c:>6}" for c in cols[1:]) + f"  {'STATE':<8}  WHY"]
    for r in rows:
        cells = (t(r["acted_s"]), "-" if r["behind"] is None else str(r["behind"]), str(r["unread"]), str(r["owes"]), str(r["holds"]))
        lines.append(f"{short(r['seat']):<{w}}  " + "  ".join(f"{c:>6}" for c in cells) + f"  {r.get('state', '-'):<8}  {r.get('state_reason', '')}" + ("  stale" if r["stale"] else "") + (f"  closed ({r['closed']})" if r.get("closed") and str(r["closed"]) not in r.get("state_reason", "") else ""))
    if not rows:
        lines.append("no seat acted in the last hour")
    if hidden:
        old, shut = sum(1 for r in hidden if r["stale"]), sum(1 for r in hidden if r.get("closed"))
        quiet = [f"+{len(hidden) - shut} quiet seats" + (f", {old} of them with asks, mail or claims left for a day or more" if old else "")] * bool(len(hidden) - shut) + [f"+{shut} closed"] * bool(shut)
        lines.append(", ".join(quiet) + ": tz agents --all")
    if nameless:
        lines.append(f"+{len(nameless)} names never joined, so they are not seats. They wrote to the log, a resource lock say. Nothing to close")
    if rows:
        lines.append("harness, model, worktree and plan of each: tz agents --tree")
    if any(r.get("closed") and r["holds"] for r in rows):
        lines.append("closed with holds: its claims were released when it closed. A task it holds stays until a captain cancels it: tz cancel <task>")
    if rows:
        lines.append(f"state is read from the log. running: a write in the last {age(RUNNING_S)}. blocked: an open ask or decision. It cannot see a process")
    if any(r["stale"] for r in rows):
        lines.append(f"stale: idle {age(STALE_S)}+ while claims, asks or mail wait on it. Mail reaches it on its next tz call. If its session is over, a captain closes it: tz close <seat> \"why\"")
    return "\n".join(lines)


def tree(rows: list[dict[str, Any]]) -> list[tuple[int, dict[str, Any]]]:
    """Pure. Rows in tree order with their depth. A seat whose parent is not among the rows sits at the top."""
    by_name = {r["seat"]: r for r in rows}
    kids: dict[str | None, list[dict[str, Any]]] = {}
    for r in rows:
        kids.setdefault(r["parent"] if r["parent"] in by_name and r["parent"] != r["seat"] else None, []).append(r)
    out: list[tuple[int, dict[str, Any]]] = []
    done: set[str] = set()

    def walk(parent: str | None, depth: int) -> None:
        for r in kids.get(parent, []):
            if r["seat"] not in done:
                done.add(r["seat"])
                out.append((depth, r))
                walk(r["seat"], depth + 1)

    walk(None, 0)
    for r in rows:  # two cards that name each other as parent: show them rather than lose them
        if r["seat"] not in done:
            done.add(r["seat"])
            out.append((0, r))
            walk(r["seat"], 1)
    return out


def render_tree(rows: list[dict[str, Any]], fleet: str, seq: int, hidden: int, closed: int = 0, nameless: int = 0) -> str:
    nameless += sum(1 for r in rows if not r.get("joined", True))
    rows = [r for r in rows if r.get("joined", True)]  # a name that never joined is counted, not listed as a seat
    placed = tree(rows)
    names = ["  " * d + short(r["seat"]) for d, r in placed]
    cells = [(n, r["card"].get("harness") or r.get("harness") or "-", r["card"].get("model", "-"), "@".join(x for x in (r["card"].get("worktree"), r["card"].get("branch")) if x) or "-") for n, (_d, r) in zip(names, placed)]
    wide = [max([len(c[i]) for c in cells] + [4]) for i in range(4)]
    lines = [f"tz agents  {fleet}  seq {seq}"]
    for c, (_d, r) in zip(cells, placed):
        left = [f"holds {r['holds']}"] * bool(r["holds"]) + [f"owes {r['owes']}"] * bool(r["owes"]) + [f"unread {r['unread']}"] * bool(r["unread"]) + ["stale"] * r["stale"] + [f"closed ({r.get('closed')})"] * bool(r.get("closed")) + []
        tail = [("-" if r["acted_s"] is None else age(r["acted_s"])), *([r["state"]] if r.get("state") else []), *left] + [f"plan: {p[:80]}" for p in (r["card"].get("plan"),) if p]
        lines.append("  ".join(f"{v:<{w}}" for v, w in zip(c, wide)) + "  " + "  ".join(tail))
    if not rows:
        lines.append("no seat acted in the last hour")
    if hidden:
        lines.append(", ".join([f"+{hidden - closed} quiet seats"] * bool(hidden - closed) + [f"+{closed} closed"] * bool(closed)) + ": tz agents --tree --all")
    if nameless:
        lines.append(f"+{nameless} names never joined, so they are not seats")
    if any("model" not in r["card"] for r in rows):
        lines.append("- means the seat has not said. A seat fills in its own card: tz me model=<model id> plan=\"...\". Every field of every card: tz agents --json")
    return "\n".join(lines)


def run_agents(fleet: str | None, home: str | None, *, every: bool = False, json_out: bool = False, as_tree: bool = False) -> int:
    from ..core.fleet import State
    from ..core.log import read_log
    from ..core.sync import build_agents
    from ..core.types import PROGRAM_CALLER
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.leases import rows_from_events
    from ..daemon.paths import fleet_dir
    from ..ui.top import build, daemon_up

    name = fleet or resolve_repo_fleet()[0]
    folder, now = fleet_dir(name, home), time.time()
    log_path = os.path.join(folder, "log.jsonl")
    if not os.path.isfile(log_path):
        print(f"tz agents: fleet {name} has no log yet. Start: tz claim <path> \"what you will change\"", file=sys.stderr)
        return 1
    events = read_log(log_path)[0]
    snap = build(name, events, rows_from_events(name, events, now), now, daemon=daemon_up(name, home))
    try:
        core = build_agents(State.from_events(name, events), PROGRAM_CALLER, include_gone=True)  # the log alone answers, the same with the daemon up or down
    except (KeyError, TypeError, ValueError, AttributeError):
        core = []  # a damaged field: still show who acted and what they hold
        print("tz agents: the log has a damaged entry, so BEHIND, UNREAD and task counts are left out. Check it: tz doctor", file=sys.stderr)
    rows = seat_rows(snap, core, now, cards_from(events))
    from . import handoff

    with_states(rows, events, snap, handoff.fold(events, handoff._loader(folder)), now)
    shown = rows if every else pick(rows)
    if json_out:
        print(json.dumps({"fleet": name, "seq": snap.seq, "agents": shown}, ensure_ascii=False))
    elif as_tree:
        left = [r for r in rows if r.get("joined", True) and r not in shown]
        print(render_tree(shown, name, snap.seq, len(left), sum(1 for r in left if r.get("closed")), sum(1 for r in rows if not r.get("joined", True) and r not in shown)))
    else:
        print(render(shown, name, snap.seq, [r for r in rows if r not in shown]))
    return 0


def _joined(fleet: str, home: str | None, agent: str) -> bool:
    """True when the fleet's log has this agent. Reads the log file, so it joins nothing."""
    from ..core.log import read_log
    from ..daemon.paths import fleet_dir

    path = os.path.join(fleet_dir(fleet, home), "log.jsonl")
    return os.path.isfile(path) and any(ev.get("kind") == "seat.join" and (ev.get("body") or {}).get("agent") == agent for ev in read_log(path)[0])


def _heard(fleet: str, home: str | None, agent: str) -> bool:
    """True when some record in the fleet's log is by this name. Reads the log file."""
    from ..core.log import read_log
    from ..daemon.paths import fleet_dir

    path = os.path.join(fleet_dir(fleet, home), "log.jsonl")
    return os.path.isfile(path) and any(ev.get("agent") == agent for ev in read_log(path)[0])


def run_leave(fleet: str | None, home: str | None, target: str | None, why: str, *, json_out: bool = False) -> int:
    """`tz leave` closes this seat. `tz close <seat>` closes another one, which takes the steer right. The seat's next tz call brings it back."""
    from ..daemon.autostart import resolve_repo_fleet
    from .client import held_ticket
    from .output import fail, next_step
    from .verbs import _ok, _rpc

    verb = "leave" if target is None else "close"
    if target is not None and not target.strip():
        return fail("close", "name the seat to close", "tz agents --all")
    try:
        name = fleet or resolve_repo_fleet()[0]
        me = os.environ.get("TZ_AGENT") or held_ticket(name).get("agent")
        if target is None and not (me and _joined(name, home, str(me))):  # asking the daemon would join the seat only to close it
            print(f"tz leave: {'no seat named ' + str(me) + ' has joined' if me else 'this session has no seat on'} fleet {name}. Nothing to close")
            return 0
        res = _ok(_rpc(name, home, [("leave", {**({"agent": target} if target is not None else {}), "why": why})])[0])
    except Exception as err:
        text = str(err)
        if "no agent named" in text:
            if target is not None and _heard(name, home, target):  # tz agents --all lists it, so say why it cannot be closed
                print(f"tz close: {target} has no seat on fleet {name}. It wrote to the log but never joined. Nothing to close")
                return 0
            return fail(verb, text.split(". tz agents")[0], "tz agents --all", code=1)
        old = "unknown tool" in text
        return fail(verb, "the daemon runs older code and does not know this call" if old else err, "tz doctor" if old else ("tz agents --all" if target else "tz doctor"))
    if json_out:
        print(json.dumps({"fleet": name, **res}, ensure_ascii=False))
        return 0
    n, c = int(res.get("asks_returned") or 0), int(res.get("asks_cancelled") or 0)
    print(f"ok {verb} {res['agent']}: {res['closed']}" + (f". {n} open ask{'s' if n != 1 else ''} sent back to the asker" if n else "") + (f". {c} ask{'s' if c != 1 else ''} it sent cancelled" if c else ""))
    next_step("tz agents" if target else "nothing. Your next tz call brings this seat back")
    return 0

