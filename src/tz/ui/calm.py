"""The calm fleet screen `tz world` prints on a terminal: one screen, what needs the reader first, the rest counted.

    log ─► load() ─► Calm (plain data) ─► frame() ─► text      `tz world --all` keeps the long view

`frame` is pure: data in, string out. With `color=False` it prints the same text the colour frame does once the
ANSI codes are stripped. Contracts, rules, lapsed claims and quiet seats are counted in the last line, not listed.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from .banner import EMBER, EMBER_256, truecolor
from .seat_state import OLD_ASK_S, SeatState
from .top import SYSTEM_NAMES, Snap, _col, _w, age, cut, short

RECENT_S = 3600.0  # a seat is working if it acted this recently, or holds a live claim
ASK_FRESH_S = 86400.0  # an ask for someone else shows only while it is this young
CONTRACT_S = 7200.0  # a contract changed this recently is an event like any other
GREEN_S, YELLOW_S = 600.0, 3600.0
AIM = 25  # lines: one screen, with room under it
EVENT_CAP = 3
NAME = 16  # cells a seat name may take on this screen; a longer one ends in `…`
TOPIC = 48  # and what it works on
PALETTE = ((86, 182, 194), (229, 192, 123), (198, 120, 221), (152, 195, 121), (97, 175, 239), (224, 108, 117), (209, 154, 102), (130, 190, 170))  # one per seat, picked by name
SPARK = "▁▂▃▄▅▆▇█"
RST, BOLD, DIM = "\033[0m", "\033[1m", "\033[2m"
_LABELS = {  # hidden count -> its words, one and many
    "lapsed claims": ("lapsed claim", "lapsed claims"),
    "asks older than a day": ("ask older than a day", "asks older than a day"),
    "contracts": ("contract", "contracts"),
    "rules": ("rule", "rules"),
    "decisions waiting on others": ("decision waiting on others", "decisions waiting on others"),
    "unread": ("unread mail", "unread mail"),
    "news": ("news item", "news items"),
    "blocked or assigned for over a day": ("seat blocked or assigned for over a day", "seats blocked or assigned for over a day"),
    "finished seats": ("finished seat", "finished seats"),
    "seats with only mail": ("seat with only mail", "seats with only mail"),
    "quiet seats": ("quiet seat", "quiet seats"),
    "names that never joined": ("name that never joined", "names that never joined"),
}
GROUPS = (("running", "RUNNING"), ("blocked", "BLOCKED"), ("assigned", "ASSIGNED"))  # the states this screen lists, in order. The others are counted
_NOISE = {"claim", "join"}  # a claim or a join is not news in LATELY


@dataclass
class SeatRow:
    seat: str
    harness: str
    acted_s: float | None
    holds: list[tuple[str, str]] = field(default_factory=list)  # target, intent
    state: str = "running"  # running, blocked or assigned: the group it is listed in
    on: str | None = None  # blocked: who it waits on. assigned: who gave it the work
    since: float | None = None  # blocked or assigned: when the ask or the work arrived
    what: str = ""  # blocked or assigned: the question or the task


@dataclass
class Calm:
    fleet: str
    me: str
    now: float
    daemon: bool = False
    direction: dict[str, Any] | None = None
    mine: list[dict[str, Any]] = field(default_factory=list)  # handoffs whose decision waits on me
    others: list[dict[str, Any]] = field(default_factory=list)  # handoffs whose decision waits on someone else
    steers: list[dict[str, Any]] = field(default_factory=list)  # open steer proposals: ones the reader may accept, or ones that wait on a captain
    can_accept: bool = False  # the reader may steer, so `steers` are their move
    captains: str = ""  # who may steer, for the WAITING ON line
    seats: list[SeatRow] = field(default_factory=list)  # running, then blocked, then assigned; newest first in each
    asks: list[tuple[str, str, str, float]] = field(default_factory=list)  # asker, target, question, ts; open and worth showing
    trend: list[int] = field(default_factory=list)  # events a minute, oldest first
    latest: list[tuple[float, str, str]] = field(default_factory=list)  # ts, seat, words; newest first
    hidden: dict[str, int] = field(default_factory=dict)
    topics: dict[str, str] = field(default_factory=dict)  # what each seat works on (cli/labels.py)
    guard: list[tuple[str, str, str]] = field(default_factory=list)  # harness, on/warns/ready/OFF, why: for the harnesses at work now
    unseen: int = 0  # handoffs newer than the reader's cursor that this screen does not show


# --- load -----------------------------------------------------------------


def _when(raw: object) -> float | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def waits_on(handoff: dict[str, Any], me: str) -> bool:
    """The decision is the reader's: the named decider, or with none, anyone but the seat that asked."""
    return handoff["decider"] == me if handoff.get("decider") else handoff["by"] != me


def decisions(state: dict[str, Any], me: str) -> tuple[dict[str, Any] | None, list[dict[str, Any]], list[dict[str, Any]]]:
    """Pure. The direction, the open decisions that wait on `me`, and the ones that wait on someone else."""
    d = state.get("direction")
    direction = {"text": d["text"], "by": d["by"], "ts": _when(d.get("t"))} if d else None
    mine: list[dict[str, Any]] = []
    others: list[dict[str, Any]] = []
    for k, h in sorted(state["handoffs"].items(), key=lambda kv: -kv[1]["seq"]):
        if h.get("ask") and k not in state["answered"]:
            row = {"key": h["key"], "from": h["by"], "ask": h["ask"], "decider": h.get("decider"), "ts": _when(h.get("t"))}
            (mine if waits_on(h, me) else others).append(row)
    return direction, mine, others


def load(fleet: str, home: str | None, me: str, snap: dict[str, Any] | None = None, now: float | None = None) -> Calm:
    """Read the log once and fold it. `snap` is the world snapshot `tz world --agent` prints: it counts rules, contracts and news."""
    from ..cli import handoff
    from ..cli.live import log_rows, trends
    from ..core.fleet import State
    from ..core.log import read_log
    from ..core.sync import build_agents
    from ..core.types import PROGRAM_CALLER
    from ..cli.inbox import load_seen
    from ..daemon.leases import rows_from_events
    from ..daemon.paths import fleet_dir, fleet_log_path
    from .top import build, daemon_up

    now = time.time() if now is None else now
    path = fleet_log_path(fleet, home)
    events = read_log(path)[0] if os.path.isfile(path) else []
    top = build(fleet, events, rows_from_events(fleet, events, now, home), now, daemon=daemon_up(fleet, home))
    state = handoff.fold(events, handoff._loader(fleet_dir(fleet, home)))
    since = int(load_seen(fleet, home, me).get("seq") or 0)
    closed: set[str] = set()
    core: list[dict[str, Any]] = []
    try:  # the same classification `tz agents` uses: a seat closed on purpose is not working
        core = build_agents(State.from_events(fleet, events), PROGRAM_CALLER, include_gone=True)
        closed = {str(r["name"]) for r in core if isinstance(r, dict) and r.get("closed")}
    except (KeyError, TypeError, ValueError, AttributeError):
        pass
    from ..cli.agents import seat_rows, with_states

    from ..cli.cards import cards_from
    from ..cli.labels import add_labels, titles

    rows = seat_rows(top, core, now, cards_from(events))  # the same rows and the same state `tz agents` shows
    states = with_states(rows, events, top, state, now)
    joined = {r["seat"] for r in rows if r.get("joined", True)}
    harness = {str(ev["body"].get("agent")): str(ev["body"].get("harness") or "") for ev in events if ev.get("kind") == "seat.join" and isinstance(ev.get("body"), dict)}
    c = fold(top, state, harness, log_rows(events, now), trends(events, now)["events"], me, snap or {}, closed, since, states, joined)
    from ..cli.claude_trust import guard_now

    add_labels(rows, top.work, titles(fleet, home))
    c.topics = {short(r["seat"]): r["topic"] for r in rows if r["topic"]}
    c.guard = guard_now(fleet, home, {s.harness for s in c.seats if s.state == "running"}, now)
    return c


def fold(top: Snap, state: dict[str, Any], harness: dict[str, str], rows: list[tuple[float, str, str, str]], trend: list[int], me: str, snap: dict[str, Any], closed: set[str] | frozenset[str] = frozenset(), since: int = 0,
         states: dict[str, SeatState] | None = None, joined: set[str] | None = None) -> Calm:
    """Pure. Decide what shows and count what does not. `snap` is the full perception, so its lists are whole.

    `states` are the seats' states from `seat_states`. Running, blocked and assigned seats are listed; finished, mail-only and quiet seats are counted.
    `joined` are the seats that took a seat: other names that wrote to the log are counted, not listed. With no `states`, a seat that acted this hour is listed as running."""
    now, mine_name = top.now, short(me)
    c = Calm(top.fleet, me, now, top.daemon, trend=trend)
    c.direction, c.mine, c.others = decisions(state, me)
    c.steers = [{"seat": p["seat"], "text": p["text"], "seq": p["seq"], "ts": _when(p.get("t"))} for p in sorted((state.get("proposals") or {}).values(), key=lambda p: -p["seq"])]
    c.can_accept = me in (state.get("stewards") or [])
    c.captains = ", ".join(state.get("stewards") or [])
    c.unseen = sum(1 for h in state["handoffs"].values() if h["seq"] > since and not (h.get("ask") and h["key"] not in state["answered"]))  # a plain handoff has no section here
    shut = {short(n) for n in closed}
    live: dict[str, list[tuple[str, str]]] = {}
    lapsed = 0
    for w in top.work:
        if w.live:
            live.setdefault(w.seat, []).append((w.target, w.intent))
        else:
            lapsed += 1
    names = {short(n) for n in top.heard} | {short(n) for n in harness}
    names -= {short(n) for n in SYSTEM_NAMES}
    heard = {short(n): t for n, t in top.heard.items()}
    if states is None:
        working = [s for s in names if s in live or (s in heard and now - heard[s] <= RECENT_S)]
        working = [s for s in working if (s != mine_name or s in live) and s not in shut]
        working.sort(key=lambda s: (now - heard.get(s, 0.0), s))
        marks: dict[str, SeatState] = {s: SeatState("running", "") for s in working}
        nameless = 0
    else:
        by_short = {short(n): st for n, st in states.items()}
        nameless = len({short(n) for n in top.heard} - {short(n) for n in SYSTEM_NAMES} - set(by_short)) if joined is not None else 0  # wrote to the log, never took a seat
        names = set(by_short)
        marks = {s: st for s, st in by_short.items() if st.state in ("running", "blocked", "assigned") and (s != mine_name or s in live)
                 and (st.state == "running" or st.since is None or now - st.since < ASK_FRESH_S)}  # a day-old ask or task is counted, not listed
        order = {g: i for i, (g, _t) in enumerate(GROUPS)}
        working = sorted(marks, key=lambda s: (order[marks[s].state], now - heard.get(s, 0.0), s))
    short_harness = {short(k): v for k, v in harness.items()}
    for s in working:
        holds = live.get(s, [])
        real = [h for h in holds if h[1].strip().lower() != "edit"]  # an auto-claim says only `edit`: show it when it is all there is
        m = marks[s]
        c.seats.append(SeatRow(s, short_harness.get(s, ""), now - heard[s] if s in heard else None, real or holds, m.state, m.on, m.since, m.what))
    for asker, target, text, ts in top.asks:
        if target == mine_name or now - ts < ASK_FRESH_S:
            c.asks.append((asker, target, text, ts))
    meaningful = [r for r in rows if r[2] not in _NOISE and not r[3].startswith(("put handoff/", "put steer/", "put proposal/steer-"))]  # those have their own sections
    c.latest = [(ts, seat, words) for ts, seat, _k, words in meaningful[:EVENT_CAP]]
    fresh = next(((ts, seat, words) for ts, seat, _k, words in meaningful[EVENT_CAP:] if now - ts <= CONTRACT_S and words.startswith(("put contract/", "put frontier/"))), None)
    if fresh:  # a contract changed in the last two hours is shown, however many events came after it
        c.latest.append(fresh)
    h = c.hidden
    h["lapsed claims"] = lapsed
    h["asks older than a day"] = sum(1 for a in top.asks if a not in c.asks)
    h["contracts"] = len(snap.get("contracts") or [])
    h["rules"] = len(snap.get("rules") or [])
    h["decisions waiting on others"] = (len(c.others) + len(c.steers) * (not c.can_accept)) if c.mine else 0
    h["quiet seats"] = len(names - set(working) - {mine_name}) if states is None else sum(1 for s, st in by_short.items() if s != mine_name and st.state == "quiet")
    if states is not None:
        h["blocked or assigned for over a day"] = sum(1 for s, st in by_short.items() if s != mine_name and st.state in ("blocked", "assigned") and s not in marks)
        h["finished seats"] = sum(1 for s, st in by_short.items() if s != mine_name and st.state == "finished")
        h["seats with only mail"] = sum(1 for s, st in by_short.items() if s != mine_name and st.state == "has mail")
        h["names that never joined"] = nameless
    h["unread"] = len(snap.get("unread") or [])
    h["news"] = len(snap.get("news") or [])
    return c


# --- paint ----------------------------------------------------------------


def _rgb(rgb: tuple[int, int, int], deep: bool) -> str:
    if deep:
        return "\033[38;2;%d;%d;%dm" % rgb
    r, g, b = rgb
    return f"\033[38;5;{16 + 36 * round(r / 255 * 5) + 6 * round(g / 255 * 5) + round(b / 255 * 5)}m"


def seat_rgb(name: str) -> tuple[int, int, int]:
    """The same seat is the same colour in every section."""
    return PALETTE[sum(map(ord, name)) % len(PALETTE)]


class Ink:
    """Style name to ANSI code. Off: every name is empty."""

    def __init__(self, color: bool, deep: bool = True) -> None:
        self.color, self.deep = color, deep

    def code(self, style: str) -> str:
        if not self.color or not style:
            return ""
        if style.startswith("seat:"):
            return _rgb(seat_rgb(style[5:]), self.deep)
        ember = EMBER if self.deep else EMBER_256
        return {"ember": BOLD + ember, "wordmark": BOLD + ember, "dim": DIM, "bold": BOLD, "move": "\033[1;33m", "green": "\033[32m", "yellow": "\033[33m", "red": "\033[31m", "spark": ember}.get(style, "")


Seg = tuple[str, str]  # text, style


def _size(segs: list[Seg]) -> int:
    return sum(_w(ch) for text, _s in segs for ch in text)


def _fit(segs: list[Seg], width: int) -> list[Seg]:
    """Cut to `width` cells, ending in `…` when anything went. Never wraps."""
    if _size(segs) <= width:
        return segs
    out: list[Seg] = []
    room = width - 1
    for text, style in segs:
        piece = cut(text, room + 1)
        if piece != text:
            piece = cut(text, room)[:-1] if room > 0 else ""
            out.append((piece, style))
            break
        out.append((text, style))
        room -= _size([(text, style)])
    return out + [("…", out[-1][1] if out else "")]


def _clean(segs: list[Seg]) -> list[Seg]:
    """Fleet text is data, not terminal commands: a control character becomes a space, however short the text is."""
    return [(cut(t, 1 << 30), st) for t, st in segs]


def _line(segs: list[Seg], width: int, ink: Ink, age_text: str = "", show_age: bool = True) -> str:
    """One row: the left part cut to fit, the age flush right. Below 60 columns the age goes."""
    segs, age_text = _clean(segs), cut(age_text, 1 << 30)
    if age_text and show_age and _size([(age_text, "")]) * 2 <= width:
        aw = _size([(age_text, "")])
        left = _fit(segs, max(1, width - aw - 2))
        gap = width - _size(left) - aw
        segs = left + [(" " * max(1, gap), ""), (age_text, "dim")]
    else:
        segs = _fit(segs, width)
    return "".join(f"{ink.code(s)}{t}{RST}" if ink.code(s) and t else t for t, s in segs)


def spark(counts: list[int]) -> str:
    top = max(counts, default=0)
    return "".join(" " if not top or not c else SPARK[min(len(SPARK) - 1, (c * len(SPARK) - 1) // top)] for c in counts)


def _plural(n: int, one: str, many: str | None = None) -> str:
    return f"{n} {one if n == 1 else many or one + 's'}"


def _since(ts: float | None, now: float) -> str:
    return "" if ts is None else age(now - ts)


def _waiting(ts: float | None, now: float) -> str:
    """The age of an ask or decision that still waits, with `old` once it has waited OLD_ASK_S. It stays on the screen."""
    return _since(ts, now) + ("  old" if ts is not None and now - ts >= OLD_ASK_S else "")


# --- frame ----------------------------------------------------------------


def frame(c: Calm, width: int = 100, height: int | None = None, *, color: bool = False, deep: bool = True) -> str:
    """The screen as text, at most `height - 2` lines. Pure: nothing is read, nothing is drawn but the string."""
    width = min(110, max(20, width))  # past this the age column sits too far from its row to read
    limit = AIM if height is None else max(6, min(AIM, height - 2))
    tries = ((5, 6, 2, 4, 3), (5, 6, 2, 4, 2), (5, 6, 1, 3, 2), (5, 5, 1, 3, 2), (5, 4, 1, 2, 2), (5, 4, 1, 2, 1), (5, 3, 1, 1, 1), (3, 3, 0, 1, 1), (2, 2, 0, 1, 0), (1, 1, 0, 1, 0))  # row, seat, hold, ask, event caps, loosest first
    for caps in tries:
        lines = _lines(c, width, Ink(color, deep), *caps)
        if len(lines) <= limit:
            break
    if height is not None and len(lines) > limit:  # a tiny terminal: keep the top and the last line
        lines = lines[: limit - 1] + lines[-1:]
    return "\n".join(lines)


def guard_line(rows: list[tuple[str, str, str]]) -> list[Seg]:
    """GUARD: is an edit to a held file checked in each harness at work now? One line, and it names the fix when one is off."""
    style = {"on": "green", "warns": "yellow", "ready": "dim", "OFF": "red"}
    segs: list[Seg] = [(" GUARD", "ember"), ("  edits to held files", "dim")]
    for i, (harness, state, _why) in enumerate(rows):
        segs += [(" · " if i else "  ", "dim"), (harness + " ", ""), (state, style[state])]
    return segs + [("  why: tz doctor", "dim")] * any(state == "OFF" for _h, state, _w in rows)


def move_lines(c: Calm, width: int, ink: Ink, row_cap: int = 5) -> list[str]:
    """DIRECTION, then YOUR MOVE (or WAITING ON someone). Empty when there is neither. `tz live` shows the same block."""
    now, wide = c.now, width >= 60
    out: list[str] = []

    def put(segs: list[Seg], age_text: str = "") -> None:
        out.append(_line(segs, width, ink, age_text, wide))

    def head(title: str, note: str = "", style: str = "ember") -> None:
        out.append("")
        put([(" " + title, style)] + [("  " + note, "bold" if style == "move" else "")] * bool(note))

    if c.direction:
        d = c.direction
        out.append("")
        put([(" DIRECTION", "ember"), ("  " + d["text"], "")], f"{cut(d['by'], NAME)}  {_since(d['ts'], now)}".strip())
    props = [{"key": "proposal/steer-" + p["seat"], "from": p["seat"], "ask": "proposes: " + p["text"], "ts": p["ts"], "seq": p["seq"], "steer": True} for p in c.steers]
    if c.mine or c.others or props:
        mine = bool(c.mine or (props and c.can_accept))
        rows = (c.mine + (props if c.can_accept else [])) if mine else c.others + props
        if mine:
            n_dec, n_prop = len(c.mine), len(props) * c.can_accept
            note = (_plural(n_dec, "decision waits", "decisions wait") if not n_prop else _plural(n_prop, "steer proposal waits", "steer proposals wait") if not n_dec
                    else f"{n_dec + n_prop} items wait") + " on you"
            head("YOUR MOVE", note, "move")
        else:
            who = {r["decider"] for r in rows if not r.get("steer")} | ({c.captains or "a captain"} if props else set())
            head("WAITING ON " + (next(iter(who)) if len(who) == 1 and None not in who else "others"), _plural(len(rows), "item" if props else "decision"))
        shown = rows[:row_cap]
        names = [r["from"] if r.get("steer") else r["key"].split("/", 1)[-1] for r in shown]
        kw = min(14, max(sum(_w(ch) for ch in n) for n in names))
        for i, (r, name) in enumerate(zip(shown, names), 1):
            put([(f"  {i}" if mine else "   ", "move"), ("  ", ""), (_col(name, kw), f"seat:{short(r['from'])}"), ("  ", ""), (r["ask"], "")], _waiting(r["ts"], now))
        if len(rows) > len(shown):
            put([(f"     +{len(rows) - len(shown)} more: tz brief", "dim")])
        if mine:
            decs = [r for r in shown if not r.get("steer")]
            if decs:
                put([("     " + ("answer one:  " if len(c.mine) > 1 else "answer:  "), "dim"), (f'tz steer --answer {decs[0]["key"]} "your decision"', "")])
            if steers := [r for r in shown if r.get("steer")]:
                put([("     accept:  ", "dim"), (f"tz steer --accept {steers[0]['from']}:{steers[0]['seq']}", "")])
    return out


def _lines(c: Calm, width: int, ink: Ink, row_cap: int, seat_cap: int, hold_cap: int, ask_cap: int, event_cap: int) -> list[str]:
    now, wide = c.now, width >= 60
    me = short(c.me)
    out: list[str] = []

    def put(segs: list[Seg], age_text: str = "") -> None:
        out.append(_line(segs, width, ink, age_text, wide))

    clock = time.strftime("%H:%M", time.localtime(now))
    dot, up = ("●", "green") if c.daemon else ("○", "dim")
    right = [(dot, up), (f" daemon {'up' if c.daemon else 'down'}   {clock}", "dim")]
    left: list[Seg] = [(" thinkzero", "wordmark"), (f"  {c.fleet}", "dim")]
    gap = width - _size(left) - _size(right)
    out.append(_line(left + [(" " * gap, "")] + right, width, ink) if gap >= 2 else _line(left, width, ink))
    out.append(_line([(" " + "─" * (width - 2), "dim")], width, ink))

    def head(title: str, note: str = "", style: str = "ember") -> None:
        out.append("")
        put([(" " + title, style)] + [("  " + note, "bold" if style == "move" else "")] * bool(note))

    out += move_lines(c, width, ink, row_cap)
    if c.seats and seat_cap:
        left, first = seat_cap, True
        for state, title in GROUPS:
            group = [s for s in c.seats if s.state == state]
            if not group or left <= 0:
                continue
            if first:
                out.append("")
                first = False
            put([(" " + title, "ember")] + [("  " + _plural(len(group), "seat"), "")] )
            for s in group[:left]:
                a = s.acted_s
                if state == "running":
                    dot, style = ("●", "green") if a is not None and a < GREEN_S else ("●", "yellow") if a is not None and a < YELLOW_S else ("○", "dim")
                    put([("  ", ""), (dot, style), (" " + cut(s.seat, NAME), f"seat:{s.seat}")] + [(" · " + cut(x, w), "dim") for x, w in ((s.harness, 10), (c.topics.get(s.seat, ""), TOPIC)) if x not in ("", "unknown")], "" if a is None else age(a))
                    if hold_cap:
                        tw = min(24, max(sum(_w(ch) for ch in t) for t, _i in s.holds)) if s.holds else 0
                        for target, intent in s.holds[:hold_cap]:
                            put([("      " + _col(target, tw), "dim"), ("  " + intent, "")])
                        if len(s.holds) > hold_cap:
                            put([(f"      +{len(s.holds) - hold_cap} more holds", "dim")])
                    continue
                old = state == "blocked" and s.since is not None and now - s.since >= OLD_ASK_S
                lead = "waits on " if state == "blocked" else "from "
                put([("  ", ""), ("●" if state == "blocked" else "○", "yellow" if state == "blocked" else "dim"), (" " + cut(s.seat, NAME), f"seat:{s.seat}"), ("  " + lead, "dim"),
                     (cut(s.on or "?", NAME), f"seat:{s.on}" if s.on and s.on != "the human" else "bold"), ("  " + s.what, "")], "" if s.since is None else age(now - s.since) + ("  old" if old else ""))
            left -= len(group[:left])
        if len(c.seats) > seat_cap:
            put([(f"  +{len(c.seats) - seat_cap} more: tz agents", "dim")])
    if c.guard:
        out += ["", _line(guard_line(c.guard), width, ink, "", wide)]
    if c.asks and ask_cap:
        head("ASKS", f"{len(c.asks)} open")
        for asker, target, text, ts in c.asks[:ask_cap]:
            a, t = ("you" if asker == me else asker), ("you" if target == me else target)
            put([("  ", ""), (cut(a, NAME), f"seat:{asker}" if a != "you" else "bold"), (" → ", "dim"), (cut(t, NAME), f"seat:{target}" if t != "you" else "bold"), ("  " + text, "")], _waiting(ts, now))
        if len(c.asks) > ask_cap:
            put([(f"  +{len(c.asks) - ask_cap} more: tz agents", "dim")])
    if sum(c.trend) or (c.latest and event_cap):
        total = sum(c.trend)
        room = max(0, min(len(c.trend), width - 30))
        out.append("")
        put([(" LATELY", "ember"), ("  ", ""), (spark(c.trend[len(c.trend) - room :]), "spark"), (f"   {_plural(total, 'event')} this hour", "dim")] if total else [(" LATELY", "ember")])
        for ts, seat, words in c.latest[: max(event_cap, 0) + (1 if len(c.latest) > EVENT_CAP and event_cap else 0)]:
            sw = 14
            put([("  " + time.strftime("%H:%M", time.localtime(ts)), "dim"), ("  ", ""), (_col(seat, sw), f"seat:{seat}"), ("  ", ""), (words, "")])
    parts = [f"{n} {one if n == 1 else many}" for key, (one, many) in _LABELS.items() if (n := c.hidden.get(key, 0))]
    if parts:
        out.append("")
        rows, row = [], ""
        for p in parts:  # pack the counts onto as many lines as they need, so none is cut
            if row and len(row) + 3 + len(p) > width - 11:
                rows.append(row)
                row = ""
            row += (" · " if row else "") + p
        rows.append(row)
        for i, row in enumerate(rows):
            put([(" hidden   " if i == 0 else "          ", "dim"), (row, "dim")])
        tips = ["tz world --all  everything"] + ["tz brief  news and mail"] * bool(c.hidden.get("news") or c.hidden.get("unread")) + ["tz live  watch"]
        put([("          " + " · ".join(tips), "dim")])
    if len(out) == 2:  # nobody has worked here: say how to start, not a blank screen
        out.append("")
        put([(" No agent has worked here yet.", "")])
        put([("  tz init", "bold"), ("   sets this repo up. Then open your coding agents here", "dim")])
        put([("  tz steer", "bold"), ('  "what to build" tells them all', "dim")])
    return out


# --- typing a line (tz live: d decide, s steer) -----------------------------


@dataclass(frozen=True)
class Entry:
    """A line being typed on the bottom row. `kind` is `decide` (pick a number, then answer it) or `steer`."""

    kind: str
    text: str = ""
    picks: int = 0  # decide: how many decisions can be picked (the rows on screen)
    key: str | None = None  # decide: the handoff key chosen
    sent: bool = False  # Enter pressed on a line with text
    stale: bool = False  # the decision it answers is no longer waiting on this seat: nothing may be sent


def prompt(e: Entry, width: int | None = None) -> str:
    """The bottom row's words for this state. Text ends in `_`, the cursor; a long line shows its end, so the cursor stays on screen."""
    if e.kind == "decide" and e.key is None:
        label, hint = f"decide 1-{e.picks}", "   Enter pick  Esc cancel"
    else:
        label, hint = ("steer" if e.kind == "steer" else f"answer {e.key.split('/', 1)[-1]}" if e.key else "answer"), "   Enter send  Esc cancel"
    text = "".join(" " if ch < " " or "\x7f" <= ch <= "\x9f" else ch for ch in e.text)
    head = f"{label}: "
    if width is None:
        return f"{head}{text}_{hint}"
    room = max(1, width - sum(_w(c) for c in head) - 1)
    if sum(_w(c) for c in text) > room:
        kept, used = [], 1  # the `…` takes a cell
        for ch in reversed(text):
            if used + _w(ch) > room:
                break
            kept.append(ch)
            used += _w(ch)
        text = "…" + "".join(reversed(kept))
    line = f"{head}{text}_"
    return line + hint if sum(_w(c) for c in line + hint) <= width else line


_NEWLINE = re.compile(r"\r\n|\r|\n")


def step(e: Entry, data: str, keys: list[str]) -> Entry | None:
    """Pure. One read of keys moves the entry on. None: cancelled. A `sent` entry is the caller's to act on; nothing is written here.

    `keys` are the handoff keys that wait on this seat now. An entry whose key is not among them is `stale` and never sent.
    Printable characters add, Backspace removes, a lone Enter at the end of the read finishes a line that has text. A read
    with text after a newline is a paste: its newlines become spaces and it waits for a lone Enter. An escape sequence
    (arrow keys, paste markers) is dropped; Esc followed by anything else, or alone, cancels.
    """
    if (e.key is not None and e.key not in keys) or (e.kind == "decide" and e.key is None and not keys):
        return replace(e, stale=True, sent=False)
    out, i = [], 0
    while i < len(data):
        ch = data[i]
        if ch == "\x1b":
            nxt = data[i + 1 : i + 2]
            if nxt == "[":
                i += 2
                while i < len(data) and not "@" <= data[i] <= "~":
                    i += 1
                i += 1
                continue
            if nxt == "O":
                i += 3
                continue
            return None
        out.append(ch)
        i += 1
    text = "".join(out)
    tail = _NEWLINE.search(text)
    enter = bool(tail) and tail.end() == len(text) and not _NEWLINE.search(text[: tail.start()])
    body = text[: tail.start()] if enter and tail else text
    for ch in _NEWLINE.sub(" ", body).replace("\t", " "):
        if ch in "\x7f\x08":
            e = replace(e, text=e.text[:-1])
        elif ch.isprintable() and not (e.kind == "decide" and e.key is None and not ch.isdigit()):
            e = replace(e, text=e.text + ch)
    if not enter or not e.text.strip():
        return e
    if e.kind == "decide" and e.key is None:
        n = int(e.text) if e.text.isdigit() else 0
        return Entry("decide", "", e.picks, keys[n - 1]) if 1 <= n <= min(e.picks, len(keys)) else Entry("decide", "", e.picks)  # off the list: ask again
    return replace(e, text=e.text.strip(), sent=True)
