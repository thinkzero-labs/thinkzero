"""The fleet screen bare `tz` prints on a terminal, and the log fold `tz agents` and the narrator reuse.

Header, then WORK (live claims), ASKS (open asks), DONE (recent handbacks and
`tz done` records) and LOG (recent events in plain words). Empty sections are
left out. Rows that do not fit are cut with a count.
"""

from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any, TextIO

from ..core.types import SYSTEM_NAMES, head_line, overlap_scope
from ..mcp.detect_harness import clean_harness
from .text import BIDI as _BIDI, clean_controls

ACTIVE_S = 120.0  # a seat is active if it wrote or held a live lease this recently
SETTLED_S = 48 * 3600.0  # a lapsed claim or a settled handoff older than this is history, not work: no one has to sweep it
_QUIET = frozenset({"call", "usage", "transcript", "rules", "landed", "msg.read", "msg.cancel", "task.ready", "worker.lost"})
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
BOLD, DIM, RED, RST = "\033[1m", "\033[2m", "\033[31m", "\033[0m"


@dataclass
class Work:
    seat: str
    target: str
    intent: str
    ts: float
    live: bool
    overlaps: list[str] = field(default_factory=list)
    copy: str = ""  # the checkout this claim's file is in. Empty when it meets in every checkout: exclusive, or no such file there


@dataclass
class Snap:
    fleet: str
    now: float
    seq: int = 0
    daemon: bool = False
    active: int = 0
    work: list[Work] = field(default_factory=list)
    asks: list[tuple[str, str, str, float]] = field(default_factory=list)  # asker, target, question, ts
    done: list[tuple[str, str, float]] = field(default_factory=list)  # who, text, ts
    log: list[tuple[str, float]] = field(default_factory=list)  # words, ts
    heard: dict[str, float] = field(default_factory=dict)  # agent -> last event of any kind, reads and calls too
    harness: dict[str, str] = field(default_factory=dict)  # agent -> what its edit hook said it runs in, for a seat that never joined


def supports_style(stream: TextIO | None = None, environ: dict[str, str] | None = None) -> bool:
    env = os.environ if environ is None else environ
    if env.get("NO_COLOR") or env.get("TERM") in ("dumb", ""):
        return False
    return bool(getattr(stream if stream is not None else sys.stdout, "isatty", lambda: False)())


# --- snapshot -------------------------------------------------------------


def short(name: object) -> str:
    """A seat named by a bare uuid shows its first 8 characters."""
    return _UUID.sub(lambda m: m.group(0)[:8], str(name))


def _num(value: object, default: float = 0.0) -> float:
    ok = isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
    return float(value) if ok else default


def _ts(value: object, fallback: float) -> float:
    if isinstance(value, str):
        from datetime import datetime

        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return fallback
    return _num(value, fallback)


def _pid_alive(pid: object) -> bool:
    if type(pid) is not int or pid <= 0:
        return True  # a CLI claim has no pid; the TTL alone decides
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def done_rec(body: object) -> dict[str, Any] | None:
    """A `done/<seat>` value is JSON with a summary and sha, and with `paths` when `tz done` named its files."""
    text = body.get("head") if isinstance(body, dict) else body
    try:
        rec = json.loads(text) if isinstance(text, str) and text.startswith("{") else None
    except ValueError:
        rec = None
    return rec if isinstance(rec, dict) else None


def _done_text(body: object) -> str:
    """The summary and sha of a `done/<seat>` value; anything else is shown as its first line."""
    rec = done_rec(body)
    if isinstance(rec, dict) and rec.get("summary"):
        sha = str(rec.get("sha") or "")[:7]
        return head_line(rec["summary"], 120) + (f" ({sha})" if sha else "")
    return head_line(body, 120)


def _ask_parts(key: str, author: str) -> tuple[str, str]:
    """`ask/<target>/<asker>-<n>` names both ends. A free-form `ask/<topic>` is from its author."""
    parts = key.split("/")
    if len(parts) == 3 and "-" in parts[2] and parts[2].rsplit("-", 1)[1].isdigit():
        return parts[2].rsplit("-", 1)[0], parts[1]
    return author, "/".join(parts[1:]) or "anyone"


def overlap_with(body: dict[str, Any]) -> list[tuple[str, list[str]]] | None:
    """The `claim.overlap` record the CLI logs when a claim warns: who else held which paths. None for any other record."""
    inner = body.get("body")
    if body.get("key") or not isinstance(inner, dict) or inner.get("observation") != "claim.overlap":
        return None
    warnings = inner.get("warnings") if isinstance(inner.get("warnings"), list) else []  # any seat can write this record: trust no shape
    return [
        (str(w.get("seat") or w.get("holder") or "?"), [str(p) for p in w["paths"]] if isinstance(w.get("paths"), list) else [])
        for w in warnings
        if isinstance(w, dict)
    ]


def _words(ev: dict[str, Any], body: dict[str, Any], kind: str) -> str | None:
    """One event in plain words, or None when it is not worth a log line."""
    who = short(ev.get("agent") or "?")
    if kind == "claim":
        key = str(body.get("key") or "")
        gone = body.get("body") is None
        hit = overlap_with(body)
        if hit is not None:
            return f"{who} overlapped " + "; ".join(f"{short(s)} on {', '.join(p) or '?'}" for s, p in hit)
        if key.startswith("claim/") and key.count("/") >= 2:
            target = key.split("/", 2)[2]
            return f"{who} released {target}" if gone else f"{who} claimed {target}: {head_line(body.get('body'), 80)}"
        if key.startswith("ask/"):
            asker, target = _ask_parts(key, who)
            return f"{who} closed ask {key}" if gone else f"{asker} asked {target}: {head_line(body.get('body'), 80)}"
        if key.startswith("done/"):
            return None if gone else f"{who} done: {_done_text(body.get('body'))}"
        if key.startswith("seat/"):
            return None  # a seat card is read with tz agents --tree, not as an event on the screen
        return f"{who} withdrew {key}" if gone else f"{who} put {key}: {head_line(body.get('body'), 80)}"
    if kind == "msg":
        return None if body.get("ask") else f"{who} told {body.get('to') or '?'}: {head_line(body.get('body'), 80)}"
    task = str(ev.get("task") or body.get("id") or "")
    if kind == "task.add":
        return f"{who} added task {task}: {head_line(body.get('objective'), 80)}"
    if kind == "task.take":
        return f"{short(body.get('agent') or who)} took task {task}"
    if kind == "task.hand":
        return f"{who} handed task {task} to {body.get('to') or '?'}"
    if kind == "task.end":
        return f"{who} finished task {task}: {head_line(body.get('result') or body.get('text') or '', 80)}".rstrip(": ")
    if kind == "task.cancel":
        return f"{who} cancelled task {task}"
    if kind == "task.note" and body.get("overlaps"):
        return f"{who} hit an overlap on task {task}"
    if kind == "seat.join":
        return f"{who} joined" + (f" ({body['harness']})" if body.get("harness") else "")
    if kind == "resource.tx" and body.get("op") == "refuse":
        return f"{who} was refused {body.get('scope') or '?'}: {', '.join(body.get('held_by') or ['?'])} holds it"
    if kind == "commit":
        return f"{who} committed {str(body.get('sha') or '')[:7]} on {body.get('branch') or '?'}"
    return None


def build(fleet: str, events: list[dict], leases: dict[str, dict], now: float, *, daemon: bool = False, keep: int = 30) -> Snap:
    """Fold the log and the lease file into what the screen shows. Pure: no files, no clock."""
    snap = Snap(fleet=fleet, now=now, daemon=daemon)
    claims: dict[tuple[str, str], tuple[str, float]] = {}  # (seat, target) -> intent, ts
    asks: dict[str, tuple[str, str, str, float]] = {}
    seen: dict[str, float] = {}
    for ev in events:
        if not isinstance(ev, dict):
            continue
        kind = str(ev.get("kind") or "")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        when = _ts(ev.get("t"), now)
        if isinstance(ev.get("seq"), int):
            snap.seq = ev["seq"]
        agent = ev.get("agent")
        if isinstance(agent, str) and agent and agent not in SYSTEM_NAMES and kind not in _QUIET and not kind.startswith(("seat.", "fleet.")):
            seen[agent] = max(seen.get(agent, 0.0), when)
        if isinstance(agent, str) and agent and agent not in SYSTEM_NAMES and kind != "worker.lost" and not (kind == "seat.gone" and body.get("by") not in (None, agent)):  # a captain closing a seat is not that seat acting, nor is the daemon noting its driver went silent
            snap.heard[agent] = max(snap.heard.get(agent, 0.0), when)
        if kind == "resource.tx" and isinstance(agent, str) and isinstance(body.get("meta"), dict) and (said := clean_harness(body["meta"].get("harness"))) != "unknown":
            snap.harness[agent] = said
        if kind == "seat.gone" and body.get("closed"):  # it left, or a captain closed it: not active, however lately it wrote. A later write brings it back
            seen.pop(who := str(body.get("agent") or agent), None)
            if body.get("by") not in SYSTEM_NAMES:  # closing let go of its claims. A quiet seat the daemon closed had let them lapse
                claims = {k: v for k, v in claims.items() if k[0] != who}
        if kind == "claim" and isinstance(body.get("key"), str):
            key, gone = body["key"], body.get("body") is None
            if key.startswith("claim/") and key.count("/") >= 2:
                seat, target = key.split("/", 2)[1:]
                if gone:
                    claims.pop((seat, target), None)
                else:
                    claims[(seat, target)] = (head_line(body.get("body"), 120), when)
            elif key.startswith("ask/"):
                if gone:
                    asks.pop(key, None)
                else:
                    asker, target = _ask_parts(key, str(agent or "?"))
                    asks[key] = (short(asker), short(target), head_line(body.get("body"), 120), when)
            elif not gone and key.startswith(("done/", "handback/")):
                text = _done_text(body.get("body")) if key.startswith("done/") else head_line(body.get("body"), 120)
                snap.done.append((short(agent or key.split("/", 1)[1]), text, when))
        words = None if kind in _QUIET else _words(ev, body, kind)
        if words:
            snap.log.append((words, when))
    # leases say which claims are live and when the seat last renewed them
    renewed: dict[tuple[str, str], float] = {}
    copies: dict[tuple[str, str], str] = {}
    touched: dict[tuple[str, str], float] = {}  # the last renewal of each claim, live or not
    for rec in leases.values():
        if not isinstance(rec, dict):
            continue
        seat, updated, ttl = str(rec.get("seat") or ""), _num(rec.get("updated_t")), _num(rec.get("ttl"), ACTIVE_S)
        live = rec.get("status") == "live" and now - updated <= ttl and _pid_alive(rec.get("pid"))
        rec_labels = rec.get("labels") if isinstance(rec.get("labels"), dict) else {}
        for path in rec.get("paths") or []:
            if not isinstance(path, str):
                continue
            disp = rec_labels.get(path) if isinstance(rec_labels.get(path), str) and rec_labels.get(path) else path
            if (seat, disp) not in claims and (seat, path) in claims:
                disp = path
            touched[(seat, disp)] = max(touched.get((seat, disp), 0.0), updated)
            if live:
                root = rec.get("root")
                own = isinstance(root, str) and path not in (rec.get("exclusive") or ()) and os.path.exists(os.path.join(root, path))
                copies[(seat, disp)] = str(root) if own and copies.get((seat, disp), root) == root else ""
                renewed[(seat, disp)] = max(renewed.get((seat, disp), 0.0), updated)
                seen[seat] = max(seen.get(seat, 0.0), updated)
            claims.setdefault((seat, disp), (head_line(rec.get("intent") or "", 120), updated))
    for (seat, target), (intent, ts) in claims.items():
        live = (seat, target) in renewed
        last = renewed[(seat, target)] if live else max(ts, touched.get((seat, target), 0.0))
        if not live and now - last > SETTLED_S:
            continue  # its seat left it days ago: listing it as LAPSED forever only buries the live rows
        snap.work.append(Work(short(seat), target, intent, last, live, copy=copies.get((seat, target), "")))
    for row in snap.work:
        row.overlaps = sorted({o.seat for o in snap.work if o.live and row.live and o.seat != row.seat and overlap_scope(o.target, row.target)
                               and not (o.copy and row.copy and o.copy != row.copy)})  # another worktree's copy is no overlap: git merges the two
    snap.work.sort(key=lambda w: (not w.live, -w.ts))
    snap.asks = sorted(asks.values(), key=lambda a: -a[3])
    snap.done = sorted(snap.done, key=lambda d: -d[2])[:keep]
    snap.log = list(reversed(snap.log[-keep:]))
    snap.active = sum(1 for t in seen.values() if now - t <= ACTIVE_S)
    return snap


def load(fleet: str, home: str | None = None, now: float | None = None) -> Snap:
    from ..core.log import read_log
    from ..daemon.paths import fleet_dir

    folder = fleet_dir(fleet, home)
    path = os.path.join(folder, "log.jsonl")
    events = read_log(path)[0] if os.path.isfile(path) else []
    from ..daemon.leases import rows_from_events

    return build(fleet, events, rows_from_events(fleet, events, now, home), time.time() if now is None else now, daemon=daemon_up(fleet, home))


def daemon_up(fleet: str, home: str | None = None) -> bool:
    from ..daemon.paths import fleet_dir
    from ..daemon.lifecycle import lock_holder_pid

    folder = fleet_dir(fleet, home)
    return os.path.isdir(folder) and lock_holder_pid(folder) is not None


def sources(fleet: str, home: str | None = None) -> tuple:
    """Size and mtime of the log: reload only when it moves. Leases are in the log."""
    from ..daemon.paths import fleet_dir

    folder = fleet_dir(fleet, home)
    out = []
    for name in ("log.jsonl",):
        try:
            st = os.stat(os.path.join(folder, name))
            out.append((st.st_size, st.st_mtime_ns))
        except OSError:
            out.append(None)
    return tuple(out)


# --- frame ----------------------------------------------------------------


def age(seconds: float) -> str:
    s = max(0, int(seconds))
    return f"{s}s" if s < 60 else f"{s // 60}m" if s < 3600 else f"{s // 3600}h" if s < 86400 else f"{s // 86400}d"


def _w(ch: str) -> int:
    if unicodedata.combining(ch) or ch in "\u200b\u200d\ufe0f":
        return 0
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def cut(text: str, width: int) -> str:
    """Cut plain text to `width` cells, ending in `…` when anything was dropped. Control characters become spaces,
    and so do the marks that reorder text on screen (bidi overrides and isolates)."""
    text = clean_controls(text)
    if width <= 0:
        return ""
    if sum(_w(ch) for ch in text) <= width:
        return text
    out, used = [], 0
    for ch in text:
        if used + _w(ch) > width - 1:
            break
        out.append(ch)
        used += _w(ch)
    return "".join(out) + "…"


def _col(text: str, width: int) -> str:
    text = cut(text, width)
    return text + " " * (width - sum(_w(ch) for ch in text))


def section(title: str, rows: list[str], width: int, room: int) -> list[str]:
    """A titled block that keeps to `room` lines. When rows are cut, the title says how many: `WORK  +3 more`."""
    if not rows or room < 2:
        return []
    shown = rows[: room - 1]
    more = f"  +{len(rows) - len(shown)} more" if len(shown) < len(rows) else ""
    return [cut(title + more, width)] + [cut("  " + r, width) for r in shown]


def frame(snap: Snap, width: int = 100, height: int | None = None, *, color: bool = False, footer: str = "") -> str:
    """The whole screen as text. `height=None` caps each section instead of fitting a terminal."""
    width = max(20, width)
    now = snap.now
    head = (
        f"tz  {snap.fleet}  daemon {'up' if snap.daemon else 'down'}  "
        f"{snap.active} agent{'' if snap.active == 1 else 's'} active  {snap.seq} events  {time.strftime('%H:%M', time.localtime(now))}"
    )
    sw = min(14, max([4] + [len(w.seat) for w in snap.work]))
    tw = min(max(16, width // 3), max([4] + [len(w.target) for w in snap.work]))

    def mark(w: Work) -> str:
        if w.overlaps:
            return "OVERLAP " + ",".join(w.overlaps) + "  "
        return "" if w.live else "LAPSED  "

    work = [f"{_col(w.seat, sw)}  {_col(w.target, tw)}  {age(now - w.ts):>4}  {mark(w)}{w.intent}" for w in snap.work]
    asks = [f"{a[0]} -> {a[1]}  {age(now - a[3])}  {a[2]}" for a in snap.asks]
    done = [f"{who}  {age(now - ts)}  {text}" for who, text, ts in snap.done]
    log = [f"{age(now - ts):>4}  {words}" for words, ts in snap.log]
    blocks = [("WORK", work, 12), ("ASKS", asks, 6), ("DONE", done, 5), ("LOG", log, 8)]
    blocks = [b for b in blocks if b[1]]
    if height is None:
        rooms = [cap + 1 for _t, _r, cap in blocks]
    else:
        rooms = _share([len(rows) + 1 for _t, rows, _c in blocks], height - 1 - (1 if footer else 0) - len(blocks))
    lines = [cut(head, width)]
    for (title, rows, _cap), room in zip(blocks, rooms):
        lines.append("")
        lines += section(title, rows, width, room)
    if not blocks:
        lines += ["", "No claims, asks or events yet."]
    if height is not None:
        lines = lines[: max(1, height - (1 if footer else 0))]
        if footer:
            lines += [""] * (height - 1 - len(lines)) + [cut(footer, width)]
    elif footer:
        lines += ["", footer]
    return "\n".join(_paint(line) for line in lines) if color else "\n".join(lines)


def _share(wants: list[int], room: int) -> list[int]:
    """Split `room` lines between sections: each gets 2 first, then the rest goes one by one to whoever wants more."""
    got = [min(2, w) for w in wants]
    left = max(0, room - sum(got))
    while left > 0 and any(g < w for g, w in zip(got, wants)):
        for i, w in enumerate(wants):
            if left > 0 and got[i] < w:
                got[i] += 1
                left -= 1
    return got


def _paint(line: str) -> str:
    if line.split("  +")[0] in ("WORK", "ASKS", "DONE", "LOG") or line.startswith("tz  "):
        return BOLD + line + RST
    for word in ("OVERLAP ", "LAPSED  "):
        if word in line:
            i = line.index(word)
            j = line.find("  ", i + len(word) - 1) if word == "OVERLAP " else i + len(word)
            j = len(line) if j < 0 else j
            return line[:i] + RED + line[i:j] + RST + line[j:]
    return line
