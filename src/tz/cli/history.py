"""`tz history`: what landed, newest first, one lane per seat, like `git log --graph` for a fleet.

`rows` picks the events and `lanes` places the seats; both are pure. `run_history` reads the log and prints:
the graph on a terminal, one plain line per row in a pipe, JSON lines with `--jsonl`.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from dataclasses import dataclass
from typing import Any

from ..ui.top import DIM, RST, _QUIET, _done_text, _ts, _words, cut, done_rec, head_line, short
from .live import Tail, _kind

COLORS = ("\033[36m", "\033[33m", "\033[35m", "\033[32m", "\033[34m", "\033[31m")
MAX_LANES = 8  # seats past this still get a row, only no lane


@dataclass
class Row:
    t: float
    seq: int
    seat: str
    kind: str  # handback, done, landed, task, commit; with --all or a path also claim, release, ask, put, ...
    text: str
    paths: tuple[str, ...] = ()


def _clean(path: str) -> str:
    return path.removeprefix("read:").split("#", 1)[0]


def _strs(v: object) -> list[str]:
    return [p for p in v if isinstance(p, str)] if isinstance(v, (list, tuple)) else []


class Seen:
    """What the log said before an event, so a later event knows its files: each seat's live claims (a done
    releases them) and each task's files (its end names none)."""

    def __init__(self) -> None:
        self.held: dict[str, dict[str, None]] = {}
        self.tasks: dict[str, list[str]] = {}

    def paths(self, ev: dict, kind: str, key: str, body: dict[str, Any]) -> tuple[str, ...]:
        """The files an event is about. A claim: its path. A done: the paths it names, else the claims it releases,
        which its seat still holds when the done is written. A commit: the files it changed. A task: its about and writes. A grant
        refused: its scope. Any other record: its `about`."""
        tid = ev.get("task") if isinstance(ev.get("task"), str) else ""
        if kind == "commit":
            out = _strs(body.get("files"))
        elif kind.startswith("task."):
            out = self.tasks.get(tid, []) + _strs(body.get("about")) + _strs(body.get("writes"))
        elif kind == "resource.tx":
            scope = body.get("scope")
            out = [scope] if isinstance(scope, str) and "://" not in scope else []
        elif kind != "claim" or key.startswith("head/"):
            return ()  # head/: the commit event says the same
        elif key.startswith("claim/") and key.count("/") >= 2:
            out = [key.split("/", 2)[2]]
        elif key.startswith("done/"):
            named = (done_rec(body.get("body")) or {}).get("paths")  # `tz done a.py "why"` names the files it released
            out = _strs(named) if named else list(self.held.get(key[5:], ()))  # not `about` or `dirty`: those are the files left uncommitted
        else:
            out = _strs(body.get("about"))
        return tuple(dict.fromkeys(_clean(p) for p in out))

    def add(self, ev: dict, kind: str, key: str, value: object, body: dict[str, Any], about: tuple[str, ...]) -> None:
        """Run after `paths`: a done is written before the releases it causes."""
        if kind == "claim" and key.startswith("claim/") and key.count("/") >= 2:
            _c, owner, path = key.split("/", 2)
            mine = self.held.setdefault(owner, {})
            if value is None:
                mine.pop(path, None)
            else:
                mine[path] = None
        elif kind.startswith("task.") and isinstance(ev.get("task"), str):
            self.tasks[ev["task"]] = list(about)


def _landed(kind: str, key: str, value: object, body: dict[str, Any], gone: bool) -> tuple[str, str] | None:
    """(kind, text) when the event is work that landed."""
    if kind == "claim" and not gone:
        if key.startswith("handback/"):
            return "handback", head_line(value, 160)
        if key.startswith("done/"):
            return "done", _done_text(value)
        if key.startswith("change/") and head_line(value, 10).startswith("LANDED"):
            return "landed", head_line(value, 160)
    if kind == "task.end" and body.get("status") == "completed":
        return "task", head_line(body.get("result") or "", 160)
    if kind == "commit":
        return "commit", f"{str(body.get('sha') or '')[:7]} on {body.get('branch') or '?'}"
    return None


def under(path: str, want: str) -> bool:
    """`want` and `path` are files or folders, relative to the repo root. They match when one holds the other,
    so a folder claim shows under a file in it. `.` is the whole tree."""
    want, path = want.strip().removeprefix("./").strip("/"), path.strip().removeprefix("./").strip("/")
    return want in ("", ".") or path in ("", ".") or path == want or path.startswith(want + "/") or want.startswith(path + "/")


def rows(events: list[dict], now: float, *, every: bool = False, paths: list[str] | None = None, seat: str = "", since: float | None = None) -> list[Row]:
    """The events worth a history line, newest first. A path asks what happened to it, so its claims show too."""
    out: list[Row] = []
    seen = Seen()
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        key, value = str(body.get("key") or ""), body.get("body")
        about = seen.paths(ev, kind, key, body)
        seen.add(ev, kind, key, value, body, about)
        if kind in _QUIET:
            continue
        t = _ts(ev.get("t"), now)
        if since is not None and t < since:
            continue
        who = short(ev.get("agent") or "?")
        if seat and not who.lower().startswith(seat.lower()):
            continue
        if paths and not any(under(p, w) for p in about for w in paths):
            continue
        hit = _landed(kind, key, value, body, value is None)
        if hit is None and (every or paths) and (words := _words(ev, body, kind)):
            words = words[len(who) + 1 :] if words.startswith(who + " ") else words
            hit = (_kind(kind, body), words)
        if hit is not None:
            seq = ev.get("seq")
            out.append(Row(t, seq if isinstance(seq, int) else 0, who, hit[0], hit[1], about))
    out.reverse()
    return out


def lanes(shown: list[Row]) -> dict[str, int]:
    """A column per seat, held from its newest row to its oldest. A column is reused after one empty row, so two seats never touch."""
    span: dict[str, list[int]] = {}
    for i, r in enumerate(shown):
        span.setdefault(r.seat, [i, i])[1] = i
    ends: list[int] = []  # the last row each column is busy until
    col = {}
    for seat, (a, b) in sorted(span.items(), key=lambda kv: kv[1][0]):
        free = next((c for c, end in enumerate(ends) if end < a - 1), None)
        if free is None:
            if len(ends) >= MAX_LANES:
                continue
            free = len(ends)
            ends.append(b)
        ends[free] = b
        col[seat] = free
    return col


def graph(shown: list[Row], *, width: int = 100, color: bool = False) -> list[str]:
    """The terminal view: a day line when the day turns, then a row per event with the lanes on the left."""
    col = lanes(shown)
    span: dict[str, list[int]] = {}
    for i, r in enumerate(shown):
        span.setdefault(r.seat, [i, i])[1] = i
    by_col: dict[int, list[str]] = {}
    for seat, c in col.items():
        by_col.setdefault(c, []).append(seat)
    n = max(col.values(), default=-1) + 1
    if 2 * n > width - 20:  # too narrow for lanes: the rows matter more
        col, n = {}, 0
    sw = min(14, max([4] + [len(r.seat) for r in shown]))

    def paint(text: str, seat: str | None, style: str = "") -> str:
        if not color:
            return text
        if seat is not None:
            return COLORS[sum(map(ord, seat)) % len(COLORS)] + text + RST  # by seat, so a reused column changes colour
        return style + text + RST if style else text

    def rails(i: int, mark: Row | None) -> str:
        cells = []
        for c in range(n):
            here = next((s for s in by_col.get(c, ()) if span[s][0] <= i <= span[s][1]), None)
            if mark is not None and col.get(mark.seat) == c:
                cells.append(paint("●", mark.seat))
            else:
                cells.append(paint("│", here) if here else " ")
        return " ".join(cells) + " " if n else ""

    room = max(1, width - 2 * n)
    out, day = [], None
    for i, r in enumerate(shown):
        d = time.strftime("%a %d %b", time.localtime(r.t))
        if d != day:
            day = d
            out.append(rails(i, None) + paint(cut(d, room), None, DIM))
        line = cut(f"{time.strftime('%H:%M', time.localtime(r.t))}  {cut(r.seat, sw):<{sw}}  {r.kind:<8}  {r.text}", room)
        head, name, rest = line[:7], line[7 : 7 + sw], line[7 + sw :]
        out.append(rails(i, r) + head + paint(name, r.seat) + rest)
    return out


def _safe(text: str) -> str:
    """Log text with control characters turned to spaces, so a record cannot drive the reader's terminal."""
    return "".join(" " if ch < " " or "\x7f" <= ch <= "\x9f" else ch for ch in text)


def plain(r: Row) -> str:
    return _safe(f"{time.strftime('%Y-%m-%d %H:%M', time.localtime(r.t))}  {r.seat}  {r.kind}  {r.text}")


_SINCE = re.compile(r"^(\d+(?:\.\d+)?)([smhdw]?)$")


def since_seconds(text: str) -> float:
    """`--since`: `90m`, `6h`, `2d`, `1w` or plain seconds. argparse shows the error."""
    import argparse

    m = _SINCE.match(text.strip().lower())
    if not m:
        raise argparse.ArgumentTypeError(f"{text!r} is not a time span. Try: 30m, 6h, 2d or 1w")
    if float(m.group(1)) <= 0:
        raise argparse.ArgumentTypeError(f"{text!r} covers no time. Try: 30m, 6h, 2d or 1w")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)]


def _repo_path(arg: str) -> str:
    """A path the user typed, made relative to the repo root. It need not exist: a deleted file still has history."""
    full = os.path.abspath(arg)
    root = full
    while not os.path.isdir(root) and root != os.path.dirname(root):
        root = os.path.dirname(root)
    while root != os.path.dirname(root) and not os.path.exists(os.path.join(root, ".git")):
        root = os.path.dirname(root)
    if not os.path.exists(os.path.join(root, ".git")):
        return arg
    rel = os.path.relpath(full, root)
    return "." if rel == "." else rel


def run_history(fleet: str | None, home: str | None, paths: list[str], *, seat: str = "", since_s: float | None = None, limit: int = 30, every: bool = False, jsonl: bool = False, check: bool = False) -> int:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_dir
    from ..ui.top import supports_style
    from .output import fail

    if limit < 1:
        return fail("history", f"-n {limit} shows no rows", "tz history -n 30")
    name = fleet or resolve_repo_fleet()[0]
    path = os.path.join(fleet_dir(name, home), "log.jsonl")
    if not os.path.isfile(path):
        print(f"tz history: fleet {name} has no log yet. Start: tz claim <path> \"what you will change\"", file=sys.stderr)
        return 1
    tail = Tail(path)
    tail.read()
    now = time.time()
    if check:
        return _run_check(tail.events, seat, None if since_s is None else now - since_s, limit, jsonl)
    want = [_repo_path(p) for p in paths]
    found = rows(tail.events, now, every=every, paths=want, seat=seat, since=None if since_s is None else now - since_s)
    shown = found[:limit]
    if not shown:
        what = " ".join(want + [f"--seat {seat}"] * bool(seat)) or "this fleet"
        if seat:
            hint = "tz agents --all, for seat names"
        elif since_s is not None:
            hint = " ".join(["tz history"] + want + ["--all"] * every)
        elif want:
            hint = " ".join(["tz history", os.path.dirname(want[0].rstrip("/")) + "/"]).rstrip(" /")  # the folder around it, else the whole fleet
        else:
            hint = "tz history --all" if not every else 'tz claim <path> "what you will change"'
        verb = "nothing happened to" if want and not seat else "nothing landed for"
        print(f"tz history: {verb} {what}" + (" in that span" if since_s is not None else "") + f". Try: {hint}", file=sys.stderr)
        return 1
    more = len(found) - len(shown)
    out = sys.stdout
    if jsonl:
        for r in shown:
            out.write(json.dumps({"t": r.t, "seq": r.seq, "seat": r.seat, "kind": r.kind, "text": r.text, "paths": list(r.paths)}) + "\n")
    elif not out.isatty():
        out.write("\n".join(plain(r) for r in shown) + "\n")
    if jsonl or not out.isatty():
        if more:  # on stderr, so a script reading stdout gets rows only
            print(f"tz history: {len(shown)} of {len(found)} rows. More: tz history -n {len(found)}", file=sys.stderr)
        return 0
    import shutil

    width = shutil.get_terminal_size((100, 30)).columns - 1
    lines = graph(shown, width=width, color=supports_style(out))
    if more:
        lines.append(f"+{more} older. Try: tz history -n {len(found)}")
    out.write("\n".join(lines) + "\n")
    return 0


def _run_check(events: list[dict], seat: str, since: float | None, limit: int, jsonl: bool) -> int:
    """`--check`: the newest done records, and what the log saw of the files they name. Exit 1 when it did not see one change."""
    from .check_done import checks, lines
    from .wake import _when

    found = [r for r in checks(events, seat) if since is None or _when(r["t"]) >= since][::-1][:limit]
    if not found:
        print("tz history --check: no tz done to check. Try: tz history", file=sys.stderr)
        return 1
    for r in found:
        print(json.dumps(r, ensure_ascii=False) if jsonl else "\n".join(lines(r)))
    return 0 if all(r["ok"] for r in found) else 1
