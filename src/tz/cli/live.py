"""`tz live`: the fleet screen that keeps itself current, like a process monitor.

The pure parts (`trends`, `log_rows`, `matches`, `screen`) take what the log holds and return text. `run_live` owns
the terminal: the alternate screen, the keys, Ctrl-Z, and a reload when the log moved or every 10 seconds, never on a key.
Piped, `--once` or TERM=dumb, it prints one frame.
"""

from __future__ import annotations

import os
import re
import select
import shutil
import signal
import sys
import time
from dataclasses import dataclass, field
from typing import Any

from ..ui.top import BOLD, DIM, RED, RST, _QUIET, Snap, _share, _ts, _words, age, cut, overlap_with, short
from .agents import pick, seat_rows, tree
from .labels import known_as, named, plan_of

SPARK = "▁▂▃▄▅▆▇█"
ANSI = re.compile(r"\033\[[0-9;]*m")
BUCKET_S = 60  # one trend cell a minute
WINDOW_S = 3600  # trends cover the last hour
TRENDS = (("events", "what the log shows"), ("claims", "files claimed"), ("overlaps", "claims and task notes that warned: another agent held the file"), ("asks", "questions asked"), ("landed", "done and handback records, finished tasks, commits"))
KINDS = ("claim", "overlap", "ask", "done", "put", "msg", "task", "join", "refused", "commit")
CAPS = {"SEATS": 12, "HOLDS": 8, "ASKS": 6, "LOG": 10}  # rows per section when nothing sets a height (piped)
KEYS = "q quit  f filter  c clear  t tree/flat  a all seats"
LIVE_ROWS = 4  # decisions listed in the block: the numbers `d` offers are these rows
KEYS_STEER = "  s steer"  # `d decide` goes in front when a decision waits on this seat
FILTER_HELP = "seat=<name> kind=<kind>[,<kind>] (" + " ".join(KINDS) + "), other words match the text"


@dataclass
class View:
    filter: str = ""
    flat: bool = False
    every: bool = False  # all seats, not only the ones that acted in the last hour
    typing: str | None = None  # the filter being typed; None when not typing
    entry: calm.Entry | None = None  # a decision or a steer being typed on the bottom row
    note: str = ""  # what the last send said, shown in the footer until the next key


@dataclass
class World:
    snap: Snap
    seats: list[dict[str, Any]] = field(default_factory=list)
    trends: dict[str, list[int]] = field(default_factory=dict)
    log: list[tuple[float, str, str, str]] = field(default_factory=list)  # (ts, seat, kind, words), newest first
    damaged: bool = False
    guard: list[tuple[str, str, str]] = field(default_factory=list)  # claude_trust.guard_rows of the harnesses at work
    calm: calm.Calm | None = None  # the direction and the decisions, when the seat is known


def _calm() -> Any:
    """The calm screen's module, loaded when a decision block or a prompt is drawn: `tz history` shares this file and does not need it."""
    from ..ui import calm

    return calm


# --- pure -----------------------------------------------------------------


def _kind(kind: str, body: dict[str, Any]) -> str:
    if kind == "claim":
        key = str(body.get("key") or "")
        if overlap_with(body) is not None:
            return "overlap"
        return "claim" if key.startswith("claim/") else "ask" if key.startswith("ask/") else "done" if key.startswith(("done/", "handback/")) else "put"
    if kind.startswith("task."):
        return "task"
    return {"seat.join": "join", "resource.tx": "refused"}.get(kind, kind)


def log_rows(events: list[dict], now: float) -> list[tuple[float, str, str, str]]:
    """Every event worth a line, newest first, with who and what kind, so the screen can filter them."""
    out = []
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        if kind in _QUIET:
            continue
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        words = _words(ev, body, kind)
        if words:
            seat = short(ev.get("agent") or "?")
            words = words[len(seat) + 1 :] if words.startswith(seat + " ") else words  # the seat has its own column
            out.append((_ts(ev.get("t"), now), seat, _kind(kind, body), words))
    out.reverse()
    return out


def matches(row: tuple[float, str, str, str], text: str) -> bool:
    """`seat=<name>` matches a seat by its start, `kind=a,b` by kind, any other word anywhere in the line."""
    _ts_, seat, kind, words = row
    for tok in text.split():
        key, eq, val = tok.partition("=")
        if eq and key == "seat":
            if not seat.lower().startswith(val.lower()):
                return False
        elif eq and key == "kind":
            if kind not in val.lower().split(","):
                return False
        elif tok.lower() not in f"{seat} {words}".lower():
            return False
    return True


def trends(events: list[dict], now: float, *, window: float = WINDOW_S, bucket: float = BUCKET_S) -> dict[str, list[int]]:
    """Counts per minute over the last hour, oldest first. An overlap is the warning the CLI logs when a claim meets another holder."""
    n = int(window // bucket)
    out = {name: [0] * n for name, _ in TRENDS}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        if kind in _QUIET:
            continue
        when = _ts(ev.get("t"), now)
        i = n - 1 - int(max(0.0, now - when) // bucket)
        if i < 0:
            continue
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if kind == "claim" and body.get("body") is not None:
            key = str(body.get("key") or "")
            hit = overlap_with(body)
            if hit is not None:
                out["overlaps"][i] += any(not path.startswith("read:") for _seat, paths in hit for path in paths)  # a read overlap is not a write conflict
            elif key.startswith("claim/"):
                out["claims"][i] += 1
            elif key.startswith("ask/"):
                out["asks"][i] += 1
            elif key.startswith(("done/", "handback/")):
                out["landed"][i] += 1
        elif kind == "commit" or (kind == "task.end" and body.get("status") == "completed"):
            out["landed"][i] += 1
        elif kind == "task.note" and body.get("overlaps"):
            out["overlaps"][i] += 1
        if _words(ev, body, kind):
            out["events"][i] += 1
    return out


def spark(counts: list[int]) -> str:
    """One cell per count, scaled to the largest. Zero is a space, so a quiet minute reads as empty."""
    top = max(counts, default=0)
    if not top:
        return " " * len(counts)
    return "".join(" " if c == 0 else SPARK[min(len(SPARK) - 1, (c * len(SPARK) - 1) // top)] for c in counts)


def _seat_lines(rows: list[dict[str, Any]], flat: bool) -> list[str]:
    placed = [(0, r) for r in rows] if flat else tree(rows)
    names = ["  " * d + named(r) for d, r in placed]
    nw = min(56, max([4] + [len(n) for n in names]))
    out = []
    for name, (_d, r) in zip([cut(n, nw) for n in names], placed):
        tags = [f"holds {r['holds']}"] * bool(r["holds"]) + [f"owes {r['owes']}"] * bool(r["owes"]) + [f"unread {r['unread']}"] * bool(r["unread"])
        tags += ["STALE"] * bool(r["stale"]) + [f"closed ({r['closed']})"] * bool(r.get("closed"))
        acted = "-" if r["acted_s"] is None else age(r["acted_s"])
        plan = plan_of(r)
        out.append(f"{name:<{nw}}  {acted:>4}  " + "  ".join(tags + [f"plan: {plan}"] * bool(plan)))
    return out


def screen(world: World, view: View, now: float, *, width: int = 100, height: int | None = None, color: bool = False, every_s: float = 2.0) -> str:
    """The whole screen as text. `height=None` caps each section (one frame for a pipe); a number fits a terminal."""
    width = max(1, width)
    snap = world.snap
    shown = world.seats if view.every else pick(world.seats)
    live = [w for w in snap.work if w.live]
    overlaps = sum(1 for w in live if w.overlaps)
    hour = sum(world.trends.get("events", []))
    head = f"tz live  {snap.fleet}  daemon {'up' if snap.daemon else 'down'}  seq {snap.seq}  {time.strftime('%H:%M:%S', time.localtime(now))}"
    stats = f"{snap.active} active of {len(world.seats)} seats  {len(live)} claims held" + (f", {overlaps} overlapping" if overlaps else "") + f"  {len(snap.asks)} asks open  {hour} events in the last hour"

    guard = ["guard: edits to held files  " + " · ".join(f"{h} {state}" for h, state, _why in world.guard) + ("  why: tz doctor" if any(r[1] == "OFF" for r in world.guard) else "")] if world.guard else []

    seat_title = "SEATS" + (f"  {len(shown)} of {len(world.seats)}, a: all" if len(shown) < len(world.seats) else "") + ("  flat" if view.flat else "")
    seats = _seat_lines(shown, view.flat) or ["no seat acted in the last hour. a: all seats"]
    room = max(10, width - 2 - 10 - 8)
    trend = [f"{name:<9} {spark(world.trends.get(name, [])[-room:])}  {sum(world.trends.get(name, []))}" for name, _ in TRENDS]
    sw = min(14, max([4] + [len(w.seat) for w in live]))
    tw = min(max(16, width // 3), max([4] + [len(w.target) for w in live]))
    holds = [f"{cut(w.seat, sw):<{sw}}  {cut(w.target, tw):<{tw}}  {age(now - w.ts):>4}  " + (f"OVERLAP {','.join(w.overlaps)}  " if w.overlaps else "") + w.intent for w in live]
    known = known_as(world.seats)
    asks = [f"{known.get(a[0], a[0])} -> {known.get(a[1], a[1])}  {age(now - a[3])}  {a[2]}" for a in snap.asks]
    rows = [r for r in world.log if matches(r, view.filter)] if view.filter else world.log
    log = [f"{time.strftime('%H:%M', time.localtime(ts))}  {cut(seat, 12):<12}  {kind:<7}  {words}" for ts, seat, kind, words in rows]
    log_title = "LOG" + (f"  filter: {view.filter}  ({len(rows)} of {len(world.log)})" if view.filter else "")
    if not log:
        log = [f"nothing matches {view.filter!r}. c: clear the filter" if view.filter else "no events yet"]

    blocks = [("SEATS", seat_title, seats), ("TRENDS", "TRENDS  last hour, one cell a minute", trend), ("HOLDS", "HOLDS", holds), ("ASKS", "ASKS", asks), ("LOG", log_title, log)]
    blocks = [b for b in blocks if b[2]]
    mine = world.calm.mine if world.calm else []
    footer = KEYS + ("  d decide" if mine else "") + KEYS_STEER * bool(world.calm) + f"   every {every_s:g}s"
    if view.note:
        footer = view.note
    if view.entry is not None:
        footer = _calm().prompt(view.entry, width)
    elif view.typing is not None:
        typed = view.typing if len(view.typing) < width - 10 else "…" + view.typing[-max(1, width - 11) :]  # the end is what is being typed
        footer = f"filter: {typed}_   Enter apply  Esc cancel  ({FILTER_HELP})"
    from ..ui.banner import truecolor

    block = _calm().move_lines(world.calm, width, _calm().Ink(color, deep=truecolor(os.environ)), LIVE_ROWS) if world.calm else []
    if height is None:
        rooms = [min(len(rows) + 1, CAPS.get(name, len(rows)) + 1) for name, _t, rows in blocks]
    else:
        fixed = {"TRENDS": len(trend) + 1}
        wants = [fixed.get(name, len(rows) + 1) for name, _t, rows in blocks]
        rooms = _share(wants, height - 3 - 1 - len(blocks) - len(block) - len(guard))  # head, stats, blank before the footer, footer; one blank per block
        rooms = [min(r, w) for r, w in zip(rooms, wants)]
    lines = [head, stats, *guard]
    for (name, title, rows), room in zip(blocks, rooms):
        if room < 2:
            continue
        shown_rows = rows[: room - 1]
        more = f"  +{len(rows) - len(shown_rows)} more" if len(shown_rows) < len(rows) else ""
        lines += ["", title + more] + ["  " + r for r in shown_rows]
    if world.damaged:
        lines.append("the log has a damaged entry: BEHIND, UNREAD and task counts are left out. Check it: tz doctor")
    lines = [cut(line, width) for line in lines]
    fixed_at = 2 + len(guard) if block else 0  # the block is painted already and is not cut again; `_paint` leaves it alone
    lines[fixed_at:fixed_at] = block
    if height is not None:
        body = lines[: max(0, height - 1)]
        lines = (body + [""] * (height - 1 - len(body)) + [cut(footer, width)])[-height:] if height > 0 else []
    titles = {t for _n, t, _r in blocks}
    return "\n".join(line if fixed_at <= i < fixed_at + len(block) else _paint(line, titles) for i, line in enumerate(lines)) if color else "\n".join(_strip(line) for line in lines)


def _strip(line: str) -> str:
    return ANSI.sub("", line)


def _paint(line: str, titles: set[str]) -> str:
    if line.startswith("tz live  ") or line.split("  +")[0] in titles or line.split("  ")[0] in ("SEATS", "TRENDS", "LOG"):
        return BOLD + line + RST
    for word in ("OFF",) if line.startswith("guard: ") else ("OVERLAP ", "STALE"):
        if word in line:
            i = line.index(word)
            j = line.find("  ", i + len(word))
            j = len(line) if j < 0 else j
            return line[:i] + RED + line[i:j] + RST + line[j:]
    if line.startswith((KEYS, "filter: ", "decide ", "answer", "steer: ")):
        return DIM + line + RST
    return line


# --- the log --------------------------------------------------------------


class Tail:
    """The log, read whole once, then only the bytes added since. A log that shrank or was replaced is read again."""

    def __init__(self, path: str) -> None:
        self.path, self.events, self.offset, self.seq, self.ino = path, [], 0, 0, None

    def read(self) -> bool:
        """True when new events arrived. A line still being written is left for the next read."""
        from ..core.log import scan_bytes

        try:
            st = os.stat(self.path)
            if st.st_ino != self.ino or st.st_size < self.offset:
                self.events, self.offset, self.seq, self.ino = [], 0, 0, st.st_ino
            if st.st_size == self.offset:
                return False
            with open(self.path, "rb") as f:
                f.seek(self.offset)
                data = f.read(st.st_size - self.offset)
        except OSError:
            return False
        new, _torn, used, self.seq = scan_bytes(data, self.seq, final=False)
        self.offset += used
        self.events += new
        return bool(new)


def load_world(fleet: str, home: str | None, now: float, events: list[dict], me: str | None = None) -> World:
    from ..core.fleet import State
    from ..core.sync import build_agents
    from ..core.types import PROGRAM_CALLER
    from ..daemon.leases import rows_from_events
    from ..ui.top import build, daemon_up
    from .cards import cards_from

    snap = build(fleet, events, rows_from_events(fleet, events, now, home), now, daemon=daemon_up(fleet, home))
    damaged = False
    try:
        core = build_agents(State.from_events(fleet, events), PROGRAM_CALLER, include_gone=True)
    except (KeyError, TypeError, ValueError, AttributeError):
        core, damaged = [], True
    mood = None
    if me:
        from ..daemon.paths import fleet_dir
        from . import handoff

        mood = _calm().Calm(fleet, me, now, snap.daemon)
        mood.direction, mood.mine, mood.others = _calm().decisions(handoff.fold(events, handoff._loader(fleet_dir(fleet, home))), me)
    from .labels import add_labels, titles
    from .threads import threads_from

    from .claude_trust import guard_now

    rows = seat_rows(snap, core, now, cards_from(events), threads_from(events))
    add_labels(rows, snap.work, titles(fleet, home))
    guard = guard_now(fleet, home, {str(r.get("harness")) for r in rows if r.get("acted_s") is not None and r["acted_s"] < WINDOW_S and not r.get("closed")}, now)
    return World(snap, rows, trends(events, now), log_rows(events, now), damaged, guard, mood)


# --- the terminal ---------------------------------------------------------


def _key(view: View, data: str, mine: list[str] | None = None, can_steer: bool = False) -> bool:
    """Apply keys to the view. False means quit. `mine` are the keys of the decisions that wait on this seat."""
    mine = (mine or [])[:LIVE_ROWS]
    if view.entry is not None:  # nothing is written here: a finished entry (`sent`) is the loop's to send
        view.entry = _calm().step(view.entry, data, mine)
        if view.entry is not None and view.entry.stale:
            view.entry, view.note = None, "that decision is no longer waiting on you. Nothing sent"
        return True
    if view.typing is not None:
        if data.startswith("\x1b"):
            if data == "\x1b":
                view.typing = None  # Esc alone cancels; arrow keys and the like are ignored
            return True
        for ch in data:
            if ch in "\r\n":
                view.filter, view.typing = view.typing.strip(), None
                break
            if ch in "\x7f\x08":
                view.typing = view.typing[:-1]
            elif ch.isprintable():
                view.typing += ch
        return True
    if data.startswith("\x1b"):
        return True  # F-keys and arrows: \x1b[1;5Q holds a Q that must not quit
    view.note = ""
    for ch in data:
        if ch in "qQ":
            return False
        if ch == "d" and mine:
            view.entry = _calm().Entry("decide", "", len(mine), mine[0] if len(mine) == 1 else None)
            return True
        if ch == "s" and can_steer:
            view.entry = _calm().Entry("steer")
            return True
        if ch in "f/":
            view.typing = view.filter
            return True
        if ch == "c":
            view.filter = ""
        elif ch == "t":
            view.flat = not view.flat
        elif ch == "a":
            view.every = not view.every
    return True


def send(fleet: str | None, home: str | None, entry: calm.Entry) -> str:
    """Run what `tz steer` runs, for a finished entry, and return its words for the status line."""
    import contextlib
    import io

    from . import handoff

    out, err = io.StringIO(), io.StringIO()
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = handoff.run_steer(fleet, home, entry.text, answer=entry.key if entry.kind == "decide" else None, out=out)
    except Exception as exc:  # the screen stays up whatever the daemon says
        return f"steer failed: {exc}"
    said = (out.getvalue() if code == 0 else err.getvalue() or out.getvalue()).strip().splitlines()
    first = said[0] if said else f"steer exited {code}"
    if code and "right" in first.lower():  # the fleet's own words name a core rule; say what it means here
        return "refused: this seat has no right to steer on this fleet. Nothing sent"
    return first


def waiting(fleet: str, home: str | None, me: str | None, events: list[dict]) -> list[str]:
    """The keys of the decisions that wait on `me` in this log, newest first."""
    from ..daemon.paths import fleet_dir
    from . import handoff

    if not me:
        return []
    return [r["key"] for r in _calm().decisions(handoff.fold(events, handoff._loader(fleet_dir(fleet, home))), me)[1]]


def _seat(fleet: str, home: str | None) -> str | None:
    """The seat this terminal speaks as, read without joining or renewing anything."""
    from .verbs import _held_agent

    try:
        return _held_agent(fleet, home)
    except Exception:
        return None


def seconds(text: str) -> float:
    """`-n`: a redraw interval argparse can refuse before the screen opens."""
    import argparse

    try:
        value = float(text)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds") from None
    if not 0.2 <= value <= 3600:  # also refuses nan and inf
        raise argparse.ArgumentTypeError(f"{text} is out of range: give 0.2 to 3600 seconds")
    return value


def run_live(fleet: str | None, home: str | None, *, every_s: float = 2.0, text: str = "", all_seats: bool = False, once: bool = False) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_dir
    from ..ui.top import supports_style

    name = fleet or resolve_repo_fleet()[0]
    path = os.path.join(fleet_dir(name, home), "log.jsonl")
    if not os.path.isfile(path):
        print(f"tz live: fleet {name} has no log yet. Start: tz claim <path> \"what you will change\"", file=sys.stderr)
        return 1
    view = View(filter=text, every=all_seats)
    me = _seat(name, home)
    every_s = max(0.2, every_s)  # -n 0 would spin a core redrawing the same frame
    tail = Tail(path)
    tail.read()
    out = sys.stdout
    if once or not (out.isatty() and sys.stdin.isatty()) or os.environ.get("TERM", "") in ("", "dumb"):
        now = time.time()
        cols = shutil.get_terminal_size((100, 30)).columns - 1
        out.write(screen(load_world(name, home, now, tail.events, me), view, now, width=cols, color=supports_style(out), every_s=every_s) + "\n")
        return 0
    import termios
    import tty

    import codecs

    decoder = codecs.getincrementaldecoder("utf-8")("ignore")
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    wake_r, wake_w = os.pipe()  # a signal writes here, so select wakes at once and nothing runs mid-draw
    for end in (wake_r, wake_w):
        os.set_blocking(end, False)
    stops = (signal.SIGTERM, signal.SIGHUP, signal.SIGQUIT)
    caught = (signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT) + stops
    old = {sig: signal.getsignal(sig) for sig in caught}
    flags: set[int] = set()

    def on_stop(signum: int, _frame: object) -> None:
        raise SystemExit(128 + signum)  # kill or a closed terminal: leave through finally, which puts the terminal back

    def enter() -> None:
        tty.setcbreak(fd)
        out.write("\033[?1049h\033[?25l")

    def leave() -> None:
        """Put the terminal back. A hung-up terminal fails every step; the process is leaving anyway."""
        for step in (lambda: out.write("\033[?25h\033[?1049l"), out.flush, lambda: termios.tcsetattr(fd, termios.TCSADRAIN, saved)):
            try:
                step()
            except (OSError, termios.error):
                pass

    world, built, gap = None, 0.0, max(2.0, every_s)  # a busy fleet writes every second: fold at most every `gap` seconds
    keyed = False
    color = supports_style(out)
    old_wake = signal.set_wakeup_fd(wake_w)
    try:
        for sig in (signal.SIGWINCH, signal.SIGTSTP, signal.SIGCONT):
            signal.signal(sig, lambda signum, _f: flags.add(signum))  # the wakeup fd wakes the loop, which acts on the flag
        for sig in stops:
            signal.signal(sig, on_stop)
        enter()
        while True:
            if signal.SIGTSTP in flags:  # Ctrl-Z: give the shell its terminal back, stop, and come back where we were
                leave()
                signal.signal(signal.SIGTSTP, signal.SIG_DFL)
                os.kill(os.getpid(), signal.SIGTSTP)  # stops here until fg
                signal.signal(signal.SIGTSTP, lambda signum, _f: flags.add(signum))
                flags.add(signal.SIGCONT)
            if signal.SIGCONT in flags:  # also after a SIGSTOP the shell reset the terminal
                enter()
            flags.clear()
            now = time.time()
            if world is None or (not keyed and (now - built >= 10 or (now - built >= gap and tail.read()))):  # a key only redraws
                tail.read()
                world, built = load_world(name, home, now, tail.events, me), now
            size = shutil.get_terminal_size((100, 30))
            frame_ = screen(world, view, now, width=size.columns - 1, height=size.lines, color=color, every_s=every_s)
            out.write("\033[H" + "\033[K\n".join(frame_.split("\n")) + "\033[K\033[J")
            out.flush()
            ready, _, _ = select.select([fd, wake_r], [], [], every_s)
            if wake_r in ready:
                try:
                    os.read(wake_r, 512)
                except OSError:
                    pass
            keyed = fd in ready
            mine = [r["key"] for r in world.calm.mine] if world.calm else []
            if keyed:
                typed = decoder.decode(os.read(fd, 64))  # a character split between two reads is kept for the next
                if view.entry is not None and view.entry.key is not None:  # judge a decision against the log as it is now, not as drawn
                    tail.read()
                    mine = waiting(name, home, me, tail.events)
                if not _key(view, typed, mine, bool(me)):
                    break
            if view.entry is not None and view.entry.sent:  # Enter on a finished line is the only thing that writes
                view.note, view.entry, world = send(name, home, view.entry), None, None
                termios.tcflush(fd, termios.TCIFLUSH)  # what was typed ahead was not meant for the next prompt or for a view key
    except KeyboardInterrupt:
        pass
    finally:
        for sig in caught:
            signal.signal(sig, signal.SIG_IGN)  # no second signal may cut the restore short
        leave()
        signal.set_wakeup_fd(old_wake)
        for sig in caught:
            signal.signal(sig, old[sig])
        os.close(wake_r)
        os.close(wake_w)
    return 0
