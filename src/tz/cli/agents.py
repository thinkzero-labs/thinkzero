"""`tz agents`: one row per seat. When it last acted, how far behind the log it is, and what waits on it."""

from __future__ import annotations

import json
import os
import sys
import time
from typing import Any

from ..core.types import SYSTEM_NAMES
from .cards import cards_from, parent_of
from ..ui.seat_state import RUNNING_S, SeatState, _clip, seat_states
from ..ui.text import clean_line, safe_json
from ..ui.top import Snap, age, short

STALE_S = 600.0  # idle this long while claims, asks or mail wait on it: someone should know
RECENT_S = 3_600.0  # without --all, a seat shows if it acted this recently
OLD_S = 86_400.0  # or if something waits on it and it acted this recently; older ones are only counted


def seat_rows(snap: Snap, core: list[dict[str, Any]], now: float, cards: dict[str, dict[str, str]] | None = None, threads: dict[str, dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Pure. `core` is the agents rows of the replayed log: `behind` counts the events since the seat's calls were last told the news.

    `cards` are the seats' own cards. Each row carries its card whole, so a key this code does not know still reaches `--json`.
    `threads` are registered threads tz cannot see run (tz thread add): each is a row on harness `cloud` with `thread: true`.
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
        row["harness"] = row["card"].get("harness") or (c.get("harness") if c.get("harness") != "unknown" else None) or snap.harness.get(name)  # a seat with no card still said its harness when it joined, or when its hook claimed a file
        row["joined"] = name in by_core  # false: the name wrote to the log (a resource lock, say) but never took a seat
        row["closed"] = c.get("closed") or None  # closed on purpose with tz leave or tz close: nothing waits on it
        row["stale"] = not row["closed"] and bool(row["holds"] or row["owes"] or row["unread"]) and (row["acted_s"] is None or row["acted_s"] > STALE_S)
        out.append(row)
    for name, th in (threads or {}).items():  # a thread tz cannot see run, registered by a seat that can
        if name in names:
            continue
        card = dict(th.get("card") or {})
        try:
            from datetime import datetime
            acted = max(0, round(now - datetime.fromisoformat(str(th.get("t")).replace("Z", "+00:00")).timestamp()))
        except ValueError:
            acted = None
        card.setdefault("plan", card.get("title", ""))
        out.append({"seat": name, "acted_s": acted, "behind": None, "unread": 0, "owes": 0, "holds": 0, "card": card, "parent": th.get("by"),
                    "harness": card.get("where") or "cloud", "joined": False, "closed": None, "stale": False, "thread": True})
    out.sort(key=lambda r: (r["acted_s"] is None, r["acted_s"] or 0, r["seat"]))
    return out


def with_states(rows: list[dict[str, Any]], events: list[dict[str, Any]], snap: Snap, hand: dict[str, Any], now: float) -> dict[str, SeatState]:
    """Adds `state` and `state_reason` to every row and returns the full result by seat. A name that never joined is judged too: its claims are work."""
    live: dict[str, list[str]] = {}
    for w in snap.work:
        if w.live:
            live.setdefault(w.seat, []).append(w.target)
    got = seat_states(
        events, now, seats=[r["seat"] for r in rows], live=live, closed={r["seat"]: str(r["closed"]) for r in rows if r.get("closed")},
        unread={r["seat"]: r["unread"] for r in rows}, asks=snap.asks, handoffs=hand["handoffs"], answered=hand["answered"],
    )
    for r in rows:
        st = got[r["seat"]]
        r["state"], r["state_reason"] = st.state, st.reason
        if r.get("thread"):  # the log cannot say what it is doing: say where it runs and who registered it
            where = clean_line(r.get("harness") or "cloud") or "cloud"
            by = clean_line(r.get("parent") or "?") or "?"
            title = clean_line(r["card"].get("title") or r["card"].get("plan") or "")
            r["state"], r["state_reason"] = "unseen", f"{where} thread registered by {by}: {title}".rstrip(": ")
    return got


def pick(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The default view: seats active in the last hour, stale ones from the last day, and closed ones that still hold or owe."""
    return [r for r in rows if r["acted_s"] is not None and ((r["holds"] or r["owes"]) and r["acted_s"] <= OLD_S if r.get("closed") else r["acted_s"] <= RECENT_S or (r["stale"] and r["acted_s"] <= OLD_S))]


def render(rows: list[dict[str, Any]], fleet: str, seq: int, hidden: list[dict[str, Any]]) -> str:
    cols = ("SEAT", "ACTED", "BEHIND", "UNREAD", "OWES", "HOLDS")
    from .labels import named

    names = [named(r) for r in rows]
    w = max([14] + [len(n) for n in names])
    t = lambda v: "-" if v is None else age(v)  # noqa: E731
    lines = [f"tz agents  {clean_line(fleet)}  seq {seq}", f"{cols[0]:<{w}}  " + "  ".join(f"{c:>6}" for c in cols[1:]) + f"  {'STATE':<8}  WHY"]
    for seat, r in zip(names, rows):
        cells = (t(r["acted_s"]), "-" if r["behind"] is None else str(r["behind"]), str(r["unread"]), str(r["owes"]), str(r["holds"]))
        reason = clean_line(r.get("state_reason", ""))
        closed = clean_line(r["closed"]) if r.get("closed") else ""
        lines.append(f"{seat:<{w}}  " + "  ".join(f"{c:>6}" for c in cells) + f"  {clean_line(r.get('state', '-')):<8}  {reason}" + ("  stale" if r["stale"] else "") + (f"  closed ({closed})" if closed and closed not in reason else "") + ("" if r.get("joined", True) or r.get("thread") else "  no seat"))
    if not rows:
        lines.append("no seat acted in the last hour")
    if hidden:
        old, shut = sum(1 for r in hidden if r["stale"]), sum(1 for r in hidden if r.get("closed"))
        quiet = [f"+{len(hidden) - shut} quiet seats" + (f", {old} of them with asks, mail or claims left for a day or more" if old else "")] * bool(len(hidden) - shut) + [f"+{shut} closed"] * bool(shut)
        lines.append(", ".join(quiet) + ": tz agents --all")
    if rows:
        lines.append("harness, model, worktree and plan of each: tz agents --tree")
    if any(r.get("closed") and r["holds"] for r in rows):
        lines.append("closed with holds: its claims were released when it closed. A task it holds stays until a captain cancels it: tz cancel <task>")
    if not all(r.get("joined", True) for r in rows):
        lines.append("no seat: the name wrote to the log but never joined. There is nothing to close")
    if rows:
        lines.append(f"state is read from the log. running: a write in the last {age(RUNNING_S)}. blocked: an open ask or decision. It cannot see a process")
    if any(r.get("state") == "gone" for r in rows):
        lines.append("gone: it held files in a Claude Code or Codex window on this computer whose process has ended, and it has not called tz since. Its work is free to take")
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


def render_tree(rows: list[dict[str, Any]], fleet: str, seq: int, hidden: int, closed: int = 0) -> str:
    placed = tree(rows)
    names = ["  " * d + clean_line(short(r["seat"])) for d, r in placed]
    cells = [
        (
            n,
            clean_line(r["card"].get("harness") or r.get("harness")) or "-",
            clean_line(r["card"].get("model")) or "-",
            "@".join(x for x in (clean_line(r["card"].get("worktree")), clean_line(r["card"].get("branch"))) if x) or "-",
        )
        for n, (_d, r) in zip(names, placed)
    ]
    wide = [max([len(c[i]) for c in cells] + [4]) for i in range(4)]
    lines = [f"tz agents  {clean_line(fleet)}  seq {seq}"]
    for c, (_d, r) in zip(cells, placed):
        closed_s = clean_line(r.get("closed")) if r.get("closed") else ""
        left = [f"holds {r['holds']}"] * bool(r["holds"]) + [f"owes {r['owes']}"] * bool(r["owes"]) + [f"unread {r['unread']}"] * bool(r["unread"]) + ["stale"] * r["stale"] + [f"closed ({closed_s})"] * bool(closed_s) + ["no seat"] * (not r.get("joined", True))
        plan = clean_line(r["card"].get("plan"))
        tail = [("-" if r["acted_s"] is None else age(r["acted_s"])), *([clean_line(r["state"])] if r.get("state") else []), *left] + ([f"plan: {plan[:80]}"] if plan else [])
        lines.append("  ".join(f"{v:<{w}}" for v, w in zip(c, wide)) + "  " + "  ".join(tail))
    if not rows:
        lines.append("no seat acted in the last hour")
    if hidden:
        lines.append(", ".join([f"+{hidden - closed} quiet seats"] * bool(hidden - closed) + [f"+{closed} closed"] * bool(closed)) + ": tz agents --tree --all")
    if any("model" not in r["card"] for r in rows):
        lines.append("- means the seat has not said. A seat fills in its own card: tz me model=<model id> plan=\"...\". Every field of every card: tz agents --json")
    return "\n".join(lines)


def _load_rows(fleet: str | None, home: str | None, verb: str) -> tuple[str, Any, list[dict[str, Any]], list[dict[str, Any]], float] | None:
    """The seat rows of the fleet's log, read from the file so it joins nothing. None, after a line on stderr, when there is no log."""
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
        print(f"tz {verb}: fleet {name} has no log yet. Start: tz claim <path> \"what you will change\"", file=sys.stderr)
        return None
    events = read_log(log_path)[0]
    snap = build(name, events, rows_from_events(name, events, now, home), now, daemon=daemon_up(name, home))
    try:
        core = build_agents(State.from_events(name, events), PROGRAM_CALLER, include_gone=True)  # the log alone answers, the same with the daemon up or down
    except (KeyError, TypeError, ValueError, AttributeError):
        core = []  # a damaged field: still show who acted and what they hold
        print(f"tz {verb}: the log has a damaged entry, so BEHIND, UNREAD and task counts are left out. Check it: tz doctor", file=sys.stderr)
    from .labels import add_labels, titles
    from .threads import threads_from

    rows = seat_rows(snap, core, now, cards_from(events), threads_from(events))
    add_labels(rows, snap.work, titles(name, home))
    from . import handoff

    states = with_states(rows, events, snap, handoff.fold(events, handoff._loader(folder)), now)
    mark_gone(rows, gone_windows(name, home, events, now, snap.heard), states)
    return name, snap, rows, events, now


def run_agents(fleet: str | None, home: str | None, *, every: bool = False, json_out: bool = False, as_tree: bool = False) -> int:
    got = _load_rows(fleet, home, "agents")
    if got is None:
        return 1
    name, snap, rows, events, _now = got
    from ..daemon.paths import fleet_dir
    from . import handoff
    from .receipt import in_sync, sync_line

    try:  # how many of the agents at work have the current direction
        from .inbox import load_seen

        briefed = {r["seat"]: int(load_seen(name, home, r["seat"]).get("seq") or 0) for r in rows if not r.get("closed")}
        sync = in_sync(events, handoff.fold(events, handoff._loader(fleet_dir(name, home)))["direction"], rows, briefed)
    except Exception:
        sync = None
    shown = rows if every else pick(rows)
    if json_out:
        print(safe_json({"fleet": name, "seq": snap.seq, "agents": shown, **({"sync": sync} if sync else {})}))
    elif as_tree:
        print(render_tree(shown, name, snap.seq, len(rows) - len(shown), sum(1 for r in rows if r not in shown and r.get("closed"))))
    else:
        print(render(shown, name, snap.seq, [r for r in rows if r not in shown]))
        if line := sync_line(sync):
            print(line)
    return 0


def alive(row: dict[str, Any] | None, name: str, now: float, gone: int = 0, hosted: bool = False) -> tuple[bool, str, str]:
    """Pure. Whether another seat may still be running (so nobody takes its work over), its state, and one line that says
    so and what to do. The state is wake.seat_state's: a closed seat is free to take over. A quiet open seat is unknown,
    since a session that sits in `tz wait --mail` makes no call. `gone` counts the files this seat held in a window whose
    process has ended (`gone_windows`). With those and nothing else held, the seat is gone, however recently it acted.
    `hosted`: `tz host` wakes it, so a closed session is not the end of its work."""
    from .wake import seat_state

    seat = clean_line(name)
    if row is not None and row.get("thread"):  # tz cannot see it run, so it may well be working
        where = clean_line(row.get("harness") or "cloud") or "cloud"
        parent = clean_line(row.get("parent") or "?") or "?"
        ask_who = clean_line(row.get("parent")) or "its coordinator"
        return True, "thread", f"{seat}: a {where} thread registered by {parent}, which tz cannot see run. Do not take over: ask {ask_who}"
    if row is None:  # a name that wrote to the log without a seat (a lease, say) still has a row, and its state
        return False, "absent", f"{seat}: not in this fleet. Nothing to take over"
    acted, holds = row.get("acted_s"), int(row.get("holds") or 0)
    when = "never acted" if acted is None else f"last acted {age(acted)} ago"
    state = seat_state(row, now, None if acted is None else now - acted)
    if state == "closed" and hosted:
        return True, "quiet", f"{seat}: its session is closed, {when}, and tz host opens it again when mail comes. Do not take over: tz ask {seat}"
    if state == "closed":
        return False, state, f"{seat}: closed ({_clip(str(row['closed']), 60)}), {when}. Nobody runs it, so its work is free to take"
    if gone and not holds:
        files = "1 file" if gone == 1 else f"{gone} files"
        return False, "gone", f"{seat}: its window is gone. The process that held {files} has ended, {when}. Nobody runs that work, so it is free to take"
    if state == "active":
        return True, state, f"{seat}: active, {when}, holds {holds}. Do not take over: tz ask {seat}"
    return True, state, f"{seat}: no reply yet, {when}, holds {holds}. It may still be running: tz ask {seat} first"


def mark_gone(rows: list[dict[str, Any]], gone: dict[str, int], states: dict[str, SeatState]) -> None:
    """Pure. Gives a seat that `gone_windows` counts, and that holds nothing else, the state `gone` and the count as `gone`,
    so `tz agents` and `tz alive` say the same. A seat that waits on a gone one is told that no answer will come."""
    left = {short(r["seat"]) for r in rows if gone.get(short(r["seat"])) and not r["holds"] and not r.get("closed") and not r.get("thread")}
    for r in rows:
        seat, st = short(r["seat"]), states.get(r["seat"])
        if seat in left:
            n, owes = gone[seat], int(r.get("owes") or 0)
            files = "1 file" if n == 1 else f"{n} files"
            owed = f". It owes {owes} answer{'s' * (owes != 1)} that will not come unless it comes back" if owes else ""
            r["gone"], r["state"] = n, "gone"
            r["state_reason"] = f"its window's process has ended, holding {files}. Nobody runs that work{owed}"
        elif st is not None and st.state == "blocked" and st.on in left:
            r["state_reason"] += f" ({st.on} is gone: its window's process has ended)"


def gone_windows(fleet: str, home: str | None, events: list[dict[str, Any]], now: float, heard: dict[str, float]) -> dict[str, int]:
    """Per seat, the files it held in a harness window whose process has ended. The daemon frees those at once, so the
    seat holds 0, yet its last call may be seconds old. The daemon ends such a claim on its next call from any seat, so
    the claim's end is when the fleet learned of it: a seat heard from since then (`heard`: when each last acted) runs
    somewhere else and is left out. So is a seat that a wake hook or a `tz wait --mail` on this machine still waits
    for. A seat that went on in a second window, mid-turn and holding nothing, reads as gone until its next tz call.
    On a joined machine a claim carries no pid, so nothing is counted there."""
    from ..daemon.autostart import _pid_alive
    from ..daemon.leases import rows_from_events
    from .wake import waiting

    last: dict[str, float] = {}
    for name, t in heard.items():
        last[short(name)] = max(last.get(short(name), 0.0), t)
    out: dict[str, int] = {}
    for r in rows_from_events(fleet, events, now, home).values():
        ended = r["updated_t"] + r["ttl"]  # in the future: the daemon has not looked since the window ended
        if r.get("pid") is not None and r.get("status") == "stale" and not _pid_alive(r["pid"]) and (ended > now or last.get(r["seat"], 0.0) <= ended):
            out[r["seat"]] = out.get(r["seat"], 0) + 1
    for seat in waiting(fleet, home) if out else ():
        out.pop(seat, None)
    return out


def run_alive(fleet: str | None, home: str | None, names: list[str], *, json_out: bool = False) -> int:
    """Exit 0 when a named seat may still be running (active, quiet, a cloud thread, or woken by `tz host`), 1 when every one is closed, absent
    or gone (its window's process has ended)."""
    got = _load_rows(fleet, home, "alive")
    if got is None:
        return 1
    from .wake import host_wakes

    name, _snap, rows, _events, now = got
    by, hosted = {r["seat"]: r for r in rows}, {r.get("seat") for r in host_wakes(name, home)}
    out, any_alive = [], False
    for seat in names:
        ok, state, line = alive(by.get(seat), seat, now, int((by.get(seat) or {}).get("gone") or 0), seat in hosted)
        any_alive |= ok
        out.append({"name": seat, "alive": ok, "state": state, "says": line})
    if json_out:
        print(safe_json({"alive": any_alive, "seats": out}))
    else:
        print("\n".join(o["says"] for o in out))
    return 0 if any_alive else 1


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
        print(safe_json({"fleet": name, **res}))
        return 0
    n, c = int(res.get("asks_returned") or 0), int(res.get("asks_cancelled") or 0)
    print(f"ok {verb} {clean_line(res['agent'])}: {clean_line(res['closed'])}" + (f". {n} open ask{'s' if n != 1 else ''} sent back to the asker" if n else "") + (f". {c} ask{'s' if c != 1 else ''} it sent cancelled" if c else "") + (f". Back to ready: {' '.join(clean_line(t) for t in back)}" if (back := res.get("tasks_returned")) else ""))
    next_step("tz agents" if target else "nothing. Your next tz call brings this seat back")
    return 0

