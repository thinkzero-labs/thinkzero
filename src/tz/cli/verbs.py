"""Day-0 world verbs: `tz`, `claim`, `put`, `get`, `ask`, `wait`, `done`."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import sys
import time
from collections.abc import Callable, Collection, Iterable
from datetime import datetime
from typing import Any, TextIO

from ..core.log import read_log
from ..core.types import NOT_YOURS, SYSTEM_NAMES, overlap_scope, valid_name, whole_folder
from ..core.values import is_ref
from ..daemon.paths import fleet_dir, fleet_log_path
from ..daemon.process import git_dirty_or_none, git_dirty_paths, git_text
from ..daemon.autostart import (
    DEFAULT_TTL,
    auto_join,
    auto_session_name,
    ensure_daemon,
    resolve_repo_fleet,
    harness_pid,
    hook_holders,
    renew_seat,
    git_top,
    worktree_root,
)
from ..daemon.leases import LeaseStore, OldDaemonError, repo_id
from ..daemon.repos import spell
from .receipt import NO_READER
from .output import _KIND_RULES, EXIT_MISS, EXIT_OVERLAP, _clean, ago, apart_line, drift_line, fail, held_for, merged_pipe, next_step, overlap_line

_TOKEN = re.compile(r"\w+|[^\w\s]", re.UNICODE)
_LIST_KEYS = ("unread", "news", "active_seats", "hot_files", "rules", "contracts", "frontiers", "dead_ends", "stale_handovers")


def token_count(text: str) -> int:
    return len(_TOKEN.findall(text))


def infer_kind_priority(key: str) -> tuple[str, str]:
    for prefix, kind, priority in _KIND_RULES:
        if key == prefix[:-1] or key.startswith(prefix):
            return kind, priority
    return "evidence", "low"


def perception(fleet: str, home: str | None = None, agent: str | None = None) -> dict[str, Any]:
    """Compact world snapshot from the log and the lease sidecar. With `agent`: its unread messages and the news since its last look."""
    log_path = fleet_log_path(fleet, home)
    events = read_log(log_path)[0] if os.path.isfile(log_path) else []
    now = time.time()
    writers: set[str] = set()  # active = wrote inside the lease TTL, or holds a live lease
    from .inbox import public_facts

    claims: dict[str, tuple[str, float]] = {}
    for ev in events:
        kind = str(ev.get("kind") or "")
        when = _event_time(ev.get("t"))
        if kind != "call" and not kind.startswith(("seat.", "fleet.")) and now - when <= DEFAULT_TTL and ev.get("agent") not in (None, *SYSTEM_NAMES):
            writers.add(str(ev["agent"]))
        if kind == "seat.gone" and isinstance(gone := ev.get("body"), dict) and gone.get("closed"):  # it left or was closed, however lately it wrote
            writers.discard(str(gone.get("agent") or ev.get("agent")))
    for ev in public_facts(events):
        claims[ev['body']['key']] = (str(ev.get('agent') or '?'), _event_time(ev.get('t')))
    leases = {"leases": {}}
    folder = fleet_dir(fleet, home)
    if os.path.isdir(folder):
        try:
            leases = LeaseStore(fleet, home=home).reap(events)  # the log was read above: do not parse it twice
        except OSError:
            leases = {"leases": {}}
    hot: list[str] = []
    stale: list[dict[str, str]] = []
    recs = list(leases.get("leases", {}).values())
    lids = {id(rec): lid for lid, rec in leases.get("leases", {}).items()}
    dirty_by_root: dict[str, list[str] | None] = {}
    spent: list[str] = []

    def to_hand_over(rec: dict[str, Any], path: str) -> bool:
        """A stale claim matters only while its file has uncommitted work. Unknown root: keep showing it."""
        root = rec.get("root")
        if not isinstance(root, str) or not os.path.isabs(root):  # `host:/path`: a joined machine's checkout, which this one cannot see
            return True
        if root not in dirty_by_root:  # a folder that is gone has nothing to hand over; outside git, or when git fails, nobody can say
            dirty_by_root[root] = (git_dirty_or_none(root) if os.path.lexists(os.path.join(root, ".git")) else None) if os.path.isdir(root) else []
        dirty = dirty_by_root[root]
        if dirty is None:
            return True
        base = rec.get("cwd") if isinstance(rec.get("cwd"), str) else root
        rel = os.path.relpath(os.path.normpath(os.path.join(base, path)), root)
        if rel in ("", "."):
            return bool(dirty)  # a claim on the whole worktree
        return any(rel == d.rstrip("/") or (d.endswith("/") and rel.startswith(d)) or d.startswith(rel.rstrip("/") + "/") for d in dirty)
    live = {(str(r.get("seat") or ""), p) for r in recs if r.get("status") == "live" for p in (r.get("paths") or [])}
    for rec in sorted(recs, key=lambda r: -float(r.get("updated_t") or 0)):  # newest stale first
        paths = [p for p in (rec.get("paths") or []) if isinstance(p, str)]
        if rec.get("status") == "live":
            seat = str(rec.get("seat") or "")
            rec_labels = rec.get("labels") if isinstance(rec.get("labels"), dict) else {}
            writers.add(seat)
            hot.extend(f"{seat}:{rec_labels.get(p, p)}" for p in paths[:4])
        elif rec.get("status") == "stale":
            hashes = rec.get("file_hashes") if isinstance(rec.get("file_hashes"), dict) else {}
            paths = [p for p in paths if to_hand_over(rec, p)]
            if not paths:
                spent.append(lids.get(id(rec), ""))
            for path in paths[:2]:
                if (str(rec.get("seat") or ""), path) in live or any(s["seat"] == str(rec.get("seat") or "") and s["path"] == path for s in stale):
                    continue
                digest = hashes.get(path)
                stale.append(
                    {
                        "seat": str(rec.get("seat") or ""),
                        "path": path,
                        "intent": str(rec.get("intent") or "")[:48],
                        "sha": digest[:12] if isinstance(digest, str) else "",
                    }
                )
    if spent:
        try:
            LeaseStore(fleet, home=home).drop([lid for lid in spent if lid])
        except OSError:
            pass

    def keys(prefix: str) -> list[str]:
        return [k for k in claims if k.startswith(prefix)]

    def owned(prefix: str) -> list[str]:  # newest first: `key author age`
        mine = sorted((k for k in claims if k.startswith(prefix)), key=lambda k: -claims[k][1])
        return [f"{k} {claims[k][0]} {ago(now - claims[k][1]) if claims[k][1] else '?'}" for k in mine]

    feed: dict[str, Any] = {}
    if agent:
        from .inbox import ALWAYS_KEYS, load_seen, news, news_rows, unread, unread_rows

        seen = load_seen(fleet, home, agent)
        fresh = news(events, agent, int(seen.get("seq") or 0), seen.get("sub") or {})
        # Only the preview is bounded. Preserve newest-first order within each priority.
        mandatory = ALWAYS_KEYS + (f"ask/{agent}/",)
        fresh.sort(key=lambda row: not row["key"].startswith(mandatory))
        feed = {"unread": unread_rows(unread(events, agent)), "news": news_rows(fresh, now)}
    return {
        "fleet": fleet,
        "seq": int(events[-1]["seq"]) if events else 0,
        **feed,
        "active_seats": sorted(w for w in writers if w),
        "hot_files": list(dict.fromkeys(hot))[:8],
        "rules": keys("rule/"),
        "contracts": owned("contract/"),
        "frontiers": owned("frontier/"),
        "dead_ends": keys("dead-end/"),
        "stale_handovers": stale[:6],
    }


def _event_time(raw: object) -> float:
    try:
        return datetime.fromisoformat(str(raw)).timestamp()
    except ValueError:
        return 0.0


_UUID_SEAT = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-")


def _short_seat_path(seat: str, path: str) -> str:
    """`seat:path` in few tokens: a session-id seat keeps 8 chars, a path outside the repo keeps its last two parts."""
    parts = path.split("/")
    tail = "…/" + "/".join(parts[-2:]) if path.startswith("/") and len(parts) > 3 else path
    return f"{seat[:8] if _UUID_SEAT.match(seat) else seat}:{tail}"


def _snapshot_row(key: str, item: Any) -> str:
    if key == "stale_handovers" and isinstance(item, dict):
        return _short_seat_path(str(item.get("seat") or ""), str(item.get("path") or ""))
    if key == "hot_files" and isinstance(item, str) and ":" in item:
        return _short_seat_path(*item.split(":", 1))
    if key in ("contracts", "frontiers") and isinstance(item, str) and item.count(" ") == 2:
        name, seat, age = item.split(" ")
        return f"{name} {seat[:8] if _UUID_SEAT.match(seat) else seat} {age}"
    return str(item)


def format_snapshot(snap: dict[str, Any], budget: int = 150) -> str:
    """JSON perception under `budget` tokens. `more` counts what was cut, so nothing is hidden silently.

    Prioritize direct mail, standing guidance and a prefix of complete news rows.
    Fill the remaining space round-robin from the other lists.
    """
    rows = {k: [_snapshot_row(k, item) for item in snap[k]] for k in _LIST_KEYS if isinstance(snap.get(k), list)}
    shown: dict[str, list[str]] = {k: [] for k in rows}

    def dump() -> str:
        cut = {k: len(rows[k]) - len(shown[k]) for k in rows if len(rows[k]) > len(shown[k])}
        return json.dumps({**snap, **shown, **({"more": cut} if cut else {})}, ensure_ascii=False, separators=(",", ":"))

    # These lists have their own budget pass. Never retry a later row by index
    # after skipping an expensive one: that can duplicate it and hide a cut.
    open_keys = [k for k in rows if k not in ("rules", "news", "unread")]
    # Do not let a burst of subscribed news crowd out standing rules and direction.
    first = [("unread", r) for r in rows.get("unread", [])[:5]]
    rules = rows.get("rules", [])
    first += [("rules", r) for r in rules[:1]] + [("contracts", r) for r in rows.get("contracts", [])[:1]]
    first += [("news", r) for r in rows.get("news", [])[:6]] + [("rules", r) for r in rules[1:]]
    clipped = set()
    for key, row in first:
        if key in clipped:
            continue
        # a contract may shrink to its key, an unread message to `id sender`: both must show even in a full snapshot
        for cand in dict.fromkeys((row, row.split(" ")[0])) if key == "contracts" else dict.fromkeys((row, row.split(":")[0])) if key == "unread" else (row,):
            shown[key].append(cand)
            if token_count(dump()) < budget:
                break
            shown[key].pop()
        else:
            clipped.add(key)
    for depth in range(6):
        for key in list(open_keys):
            if depth >= len(rows[key]):
                open_keys.remove(key)
                continue
            if depth < len(shown[key]):
                continue
            row = rows[key][depth]
            for cand in dict.fromkeys((row, row.split(" ")[0])):
                shown[key].append(cand)
                if token_count(dump()) < budget:
                    break
                shown[key].pop()
            else:
                open_keys.remove(key)
    return dump()


_BLOCKED: list[Any] = [float("-inf"), OSError()]  # when a read here last found no daemon to ask, and why


def _rpc(fleet: str, home: str | None, calls: list[tuple[str, dict[str, Any]]], *, timeout: float = 30.0) -> list[dict[str, Any]]:
    from .client import call_cli
    from .logview import blocked, can_serve, serve

    try:
        if can_serve(calls) and time.monotonic() - _BLOCKED[0] < 10:
            raise _BLOCKED[1]  # this command already waited once: its other reads do not wait again
        out = call_cli(auto_join(fleet, home), calls, home=home, timeout=timeout)
    except Exception as err:
        if not (can_serve(calls) and blocked(err)):
            raise
        if err is not _BLOCKED[1]:
            _BLOCKED[:] = [time.monotonic(), err]
        name = resolve_repo_fleet(fleet=fleet)[0]
        return serve(name, home, calls, _held_agent(name, home))  # a sandbox that blocks the socket can still read the log
    return list(out) if isinstance(out, list) else [out]


def _way_out(err: object, hint: str, fleet: str | None, home: str | None) -> str:
    """The next step after a failed call. An expired ticket needs a new join code, whatever the verb was."""
    if "can no longer act through this MCP server" in str(err):
        return "restart this MCP server and call join with a new code"  # a relay's joined seat: the refusal names who to invite
    if "ticket expired" not in str(err):
        return hint
    from ..daemon.autostart import LOCAL_ROLE
    from .client import held_ticket

    try:
        name = resolve_repo_fleet(fleet=fleet)[0]
        who, role = _held_agent(name, home), held_ticket(name).get("role")
    except Exception:
        who, role = "<you>", None
    return f"tz join <new code>. A captain makes one: tz invite {who}" + (f" --role {role}" if isinstance(role, str) and role != LOCAL_ROLE else "")


def _ok(res: dict[str, Any]) -> Any:
    if "refused" in res:
        raise RuntimeError(str(res.get("refused")))
    return res.get("ok")


def _body_text(body: object, *, full: bool) -> tuple[str, bool]:
    """The text to print, and whether it was cut."""
    from ..ui.text import clean_line, clean_multiline

    if is_ref(body):  # still a ref: only the 4 KB head is here
        head = clean_line(body.get("head") or "")  # type: ignore[union-attr]
        return head[:597] + "...", True
    if isinstance(body, dict) and "$value" in body:
        text = str(body.get("head") or body.get("$value") or "")
    elif isinstance(body, str):
        text = body
    elif body is None:
        text = ""
    else:
        text = json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    if full:
        return clean_multiline(text).strip(), False  # the whole text, line breaks kept
    text = clean_line(text)
    if len(text) > 600:
        return text[:597] + "...", True
    return text, False


def _text_field(item: dict[str, Any]) -> str:
    """Where a record keeps its text. A task read by address has a goal and no body. Pure."""
    return "objective" if "body" not in item and "objective" in item else "body"


def _task_head(item: dict[str, Any]) -> str:
    """What a task line says before its goal: address, status, who it is for, its holder and revision. Pure."""
    from ..ui.text import clean_line

    return f"{clean_line(item.get('address'))} {clean_line(item.get('status'))}, for {clean_line(item.get('agent')) or 'any seat'}, holder {clean_line(item.get('holder')) or 'none'}, rev {clean_line(item.get('updated_seq'))}: "


def _print_items(items: list[dict[str, Any]], *, full: bool, jsonl: bool, out: TextIO | None = None) -> None:
    from ..ui.text import clean_controls, clean_line, safe_json

    w = out or sys.stdout
    for item in items:
        if jsonl:
            w.write(safe_json(item, separators=(",", ":")) + "\n")
            continue
        raw_key = str(item.get("key") or "")
        key, field = clean_controls(raw_key), _text_field(item)
        text, cut = _body_text(item.get(field), full=full)
        if field == "objective":
            text = _task_head(item) + text
        if states := item.get("pin_status"):
            text += " [" + ", ".join(f"{clean_line(state)}: {clean_controls(path)}" for path, state in states.items()) + "]"
        if item.get("lapsed"):
            raw_path = raw_key.split("/", 2)[2]
            safe_path = raw_path == clean_controls(raw_path)
            holders = ", ".join(clean_line(h) for h in item["held_by"]) if item.get("held_by") else ""
            if holders:
                text += f" (lapsed; {holders} holds it now" + (f". Wait: tz wait {shlex.quote(raw_path)}" if safe_path else "") + ")"
            else:
                text += f" (lapsed: tz claim {shlex.quote(raw_path)} to take it again)" if safe_path else " (lapsed)"
        if cut and is_ref(item.get(field)):  # a cut line says how to see it all, so it is never mistaken for the whole value
            raw_ref = str(item[field]["$value"])
            if raw_ref == clean_controls(raw_ref):
                text += f" (whole: tz read {shlex.quote(raw_ref)})"
        elif cut and (raw_key or field == "objective"):
            raw_target = raw_key or str(item.get("address") or "")
            if raw_target == clean_controls(raw_target):
                text += f" (whole: tz get {shlex.quote(raw_target)} --full)"
        w.write(f"{key}\t{text}\n" if raw_key else (text + "\n"))
    w.flush()


def _held_agent(fleet: str, home: str | None = None) -> str:
    from .client import held_ticket

    if os.environ.get("TZ_AGENT"):  # with no session id, seats share one seat file that holds the last caller
        return auto_session_name()
    from ..daemon.autostart import person_name, saved_seat_ok
    from .client import is_joined

    saved = held_ticket(fleet)
    kept = saved.get("agent")  # the join's own rule: a tab's saved seat is kept unless it is the person's and the caller is not
    if kept and is_joined(saved):
        return str(kept)  # joined with a code: the daemon writes as this seat, for the person too
    return str(kept) if kept and not person_name() and saved_seat_ok(str(kept)) else auto_session_name(home=home)  # the same names folder the join uses


def _find(fleet: str, home: str | None, args: dict[str, Any]) -> list[dict[str, Any]]:
    if isinstance(args.get("about"), str):
        from .file_versions import repo_scope
        args = {**args, "about": repo_scope(args["about"], os.getcwd())}
    res = _rpc(fleet, home, [("find", {"limit": 20, **args})])[0]
    found = _ok(res)
    return [row for row in found if isinstance(row, dict)] if isinstance(found, list) else []


def _read_bodies(fleet: str, home: str | None, rows: list[dict[str, Any]], *, full: bool) -> list[dict[str, Any]]:
    addrs: list[str] = []
    seen: set[str] = set()
    meta: dict[str, dict[str, Any]] = {}
    for row in rows:
        addr = row.get("address")
        if isinstance(addr, str) and addr not in seen:
            seen.add(addr)
            addrs.append(addr)
            meta[addr] = row
    if not addrs:
        return []
    replies = _rpc(fleet, home, [("read", {"address": addr, "limit": 65_536 if full else 4096}) for addr in addrs[:12]])
    items: list[dict[str, Any]] = []
    for addr, reply in zip(addrs, replies):
        if "refused" in reply:
            continue
        body = reply.get("ok")
        if isinstance(body, dict):
            merged = {**meta.get(addr, {}), **body}
            if "key" not in merged and meta.get(addr, {}).get("key"):
                merged["key"] = meta[addr]["key"]
            items.append(merged)
        else:
            items.append({"address": addr, "key": meta.get(addr, {}).get("key") or "", "body": body})
    return _expand_refs(fleet, home, items) if full else items


def _expand_refs(fleet: str, home: str | None, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A body over the inline limit is stored apart and its record keeps a 4 KB head. Fetch the whole value,
    as the daemon's read_item does. A ref that does not come back whole stays a ref and prints as cut."""
    big = [i for i in items if is_ref(i.get(_text_field(i)))]
    replies = _rpc(fleet, home, [("read", {"address": i[_text_field(i)]["$value"], "limit": i[_text_field(i)]["size"]}) for i in big]) if big else []
    for item, reply in zip(big, replies):
        got = reply.get("ok")
        if isinstance(got, dict) and got.get("complete") and "value" in got:
            item[_text_field(item)] = got["value"]
    return items


def render_tty(fleet: str, home: str | None, snap: dict[str, Any]) -> bool:
    """Render the fleet screen. Return whether all news fit on it."""
    from ..ui.banner import banner, truecolor
    from ..ui.top import cut, frame, load, supports_style

    cols = shutil.get_terminal_size((100, 30)).columns - 1
    news = [f"news      {row}" for row in snap.get("news", [])]
    complete = len(news) <= 8 and all(cut(line, cols) == line for line in news)
    extra = [f"unread    {row}" for row in snap.get("unread", [])] + news[:8]
    if not complete:
        extra.append("tz brief  full news (preview clipped)")
    if snap["rules"]:
        extra.append("rules     " + ", ".join(snap["rules"][:4]))
    extra += [f"contract  {row}" for row in snap["contracts"]]  # every open one, with author and age
    extra += [f"frontier  {row}" for row in snap["frontiers"]]
    if snap["dead_ends"]:
        extra.append("dead-end  " + ", ".join(snap["dead_ends"][:4]))
    if snap["stale_handovers"]:
        extra.append("stale     " + ", ".join(f"{s['seat']}:{s['path']}" for s in snap["stale_handovers"][:3]))
    color = supports_style(sys.stdout)
    sys.stdout.write(banner(color=color, deep=truecolor(os.environ), width=cols) + "\n\n")
    sys.stdout.write(frame(load(fleet, home), cols, color=color) + "".join(f"\n{cut(line, cols)}" for line in ([""] + extra if extra else [])) + "\n")
    sys.stdout.flush()
    return complete


def render_calm(fleet: str, home: str | None, me: str, snap: dict[str, Any]) -> bool:
    """The calm screen: one page, what needs the reader first. It lists no news, so it counts as complete only when no news and no new handoff is left out."""
    from ..ui.banner import truecolor
    from ..ui.calm import frame, load
    from ..ui.top import supports_style

    size = shutil.get_terminal_size((100, 30))
    color = supports_style(sys.stdout)
    c = load(fleet, home, me, snap)
    sys.stdout.write(frame(c, size.columns - 1, size.lines, color=color, deep=truecolor(os.environ)) + "\n")
    sys.stdout.flush()
    return not snap.get("news") and not c.unseen  # a handoff with no open question has no row here, and `tz brief` still has to show it


def run_screen(fleet: str | None, home: str | None) -> int:
    """The fleet screen once, on any stdout. Only reads: no seat is joined and no news cursor moves."""
    from ..ui.top import frame, load, supports_style

    name, _root = resolve_repo_fleet(fleet=fleet)
    cols = shutil.get_terminal_size((100, 30)).columns - 1
    sys.stdout.write(frame(load(name, home), cols, color=supports_style(sys.stdout)) + "\n")
    sys.stdout.flush()
    return 0


def run_world(fleet: str | None, home: str | None, *, agent: bool = False, json_out: bool = False, animate: bool = True, every: bool = False) -> int:
    name, _root = resolve_repo_fleet(fleet=fleet, root_needed=False)  # the root is not used here, so a named fleet needs no git
    me = _held_agent(name, home)
    renew_seat(name, me, home)
    snap = perception(name, home, me)
    if agent or json_out or not sys.stdout.isatty():
        text = format_snapshot(snap)
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
        complete = json.loads(text).get("news") == snap.get("news")
    elif every:
        complete = render_tty(name, home, snap)
    else:
        complete = render_calm(name, home, me, snap)
    # Partial previews are repeatable. Never acknowledge events arriving during rendering.
    if complete:
        from .inbox import save_seen

        save_seen(name, home, me, seq=snap["seq"])
    return 0


def _typed_here(rec: dict[str, Any], path: str) -> str:
    """A claimed path as `tz claim` takes it from the current folder: the spelling it was typed with, made relative when it lies under here."""
    label = rec.get("labels")
    shown = str(label[path]) if isinstance(label, dict) and isinstance(label.get(path), str) and label[path] else path
    if not os.path.isabs(path) and isinstance(rec.get("root"), str) and os.path.isabs(rec["root"]):  # a scope is spelled from the repo root, and the hint runs from here
        rel = os.path.relpath(os.path.join(rec["root"], path), os.getcwd())
        if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
            return rel
    if os.path.isabs(shown):
        here = os.getcwd()
        for base, spot in ((here, shown), (os.environ.get("PWD") or here, shown), (os.path.realpath(here), os.path.realpath(shown))):  # PWD keeps the spelling the shell typed
            rel = os.path.relpath(spot, base)
            if rel != os.pardir and not rel.startswith(os.pardir + os.sep):
                return rel
    return shown


BRIEF_NEWS_MAX = 12  # text `tz brief` prints this many news lines, so a new seat is not buried in old news
BRIEF_FACTS_MAX = 6  # and this many new facts, each with a value head
BRIEF_DONE_MAX = 3  # and this many `tz done` notes, one per seat
BRIEF_HELD_MAX = 5  # and this many claims other seats hold
BRIEF_PLANS_MAX = 5  # and this many plans of other seats at work


def run_brief(fleet: str | None, home: str | None, *, keep: bool = False, json_out: bool = False, show_all: bool = False, out: TextIO | None = None) -> int:
    """`tz brief`: pending offers and mail, plus changes since the last look."""
    from ..core.fleet import State
    from ..core.types import head_line
    from .inbox import _short, facts, finished, load_seen, news, news_rows, save_seen, unread, unread_rows

    w = out or sys.stdout
    name, _root = resolve_repo_fleet(fleet=fleet, root_needed=False)
    me = _held_agent(name, home)
    renew_seat(name, me, home)
    __import__("tz.cli.cards", fromlist=["touch"]).touch(name, home, me)
    log_path = fleet_log_path(name, home)
    events = read_log(log_path)[0] if os.path.isfile(log_path) else []
    tip = int(events[-1]["seq"]) if events else 0
    seen = load_seen(name, home, me)
    since = int(seen.get("seq") or 0)
    mail, fresh = unread(events, me), news(events, me, since, seen.get("sub") or {})
    # Fold only task events. A redirected or blocked task can change recipient
    # or become ready independently of the reader's news cursor.
    tasks = State.from_events(name, (ev for ev in events if ev["kind"].startswith("task."))).tasks
    offers = [{"id": tid, "address": task["address"], "goal": _clean(head_line(task["objective"]), 100)}
              for tid in tasks.open_ids if (task := tasks.tasks[tid])["status"] == "ready" and task["agent"] in (me, None)]  # None: an open offer any seat may take
    leases_status = "ok"
    try:
        recs = list(LeaseStore(name, home=home).reap(events).get("leases", {}).values()) if os.path.isdir(fleet_dir(name, home)) else []
    except OSError:
        recs = []
        leases_status = "unavailable"
    mine = [r for r in recs if r.get("seat") == me]
    held = {(str(r.get("root") or ""), p) for r in mine if r.get("status") == "live" for p in r.get("paths") or []}
    shared = sorted({f"{r.get('seat')} also holds {p}" for r in recs if r.get("seat") != me and r.get("status") == "live" for p in r.get("paths") or [] if (str(r.get("root") or ""), p) in held})
    lapsed = sorted({p for r in mine if r.get("status") == "stale" for p in r.get("paths") or []} - {p for _root, p in held})
    shown_here: dict[str, str] = {}  # the hint is run from here, so spell the path the way this folder can claim it
    for r in mine:
        for p in (r.get("paths") or []) if r.get("status") == "stale" else ():
            spelled = _typed_here(r, p)
            if p not in shown_here or (not os.path.exists(shown_here[p]) and os.path.exists(spelled)):  # two claims of one file can spell it two ways: keep one that resolves here
                shown_here[p] = spelled
    overlaps_out: list[str] | None = None if leases_status != "ok" else shared
    lapsed_out: list[str] | None = None if leases_status != "ok" else lapsed
    # A seat with a `tz sub` filter gets its keys through news. Without one, a key outside the news topics
    # (`rules/fuel`) a teammate stored since this seat's last brief shows here with its value, on every brief.
    new_facts = [] if seen.get("sub") else facts(events, me, since)
    landed = [] if seen.get("sub") else finished(events, me, since)
    overlapped = {(str(r.get("seat")), p) for r in recs if r.get("status") == "live" for p in r.get("paths") or [] if (str(r.get("root") or ""), p) in held}
    held_by_others = [{"seat": str(r.get("seat") or "?"), "path": str(r["labels"].get(p) or p) if isinstance(r.get("labels"), dict) else p, "intent": _clean(str(r.get("intent") or ""), 60)}
                      for r in sorted(recs, key=lambda r: -float(r.get("updated_t") or 0))
                      if r.get("seat") != me and r.get("status") == "live" for p in r.get("paths") or [] if (str(r.get("seat")), p) not in overlapped]
    held_by_others = [h for i, h in enumerate(held_by_others) if (h["seat"], h["path"]) not in {(g["seat"], g["path"]) for g in held_by_others[:i]}]  # one line per seat and file, newest first
    # A path and an intent are free text. An invited machine's go in no brief, which a hook prints among a session's own
    # instructions: they are counted here and read with `tz live --once`.
    from .inbox import guests

    theirs = guests(events)
    invited_claims = sum(h["seat"] in theirs for h in held_by_others)
    held_by_others = [h for h in held_by_others if h["seat"] not in theirs]
    at_work = __import__("tz.cli.cards", fromlist=["plans"]).plans(events, me, time.time())  # what other open seats said they are doing, so work with no file shows too
    from . import prompts
    from .client import held_ticket, is_joined

    told = [] if seen.get("sub") or is_joined(held_ticket(name)) else prompts.recent(name, home, me, str(seen.get("told") or ""))  # what the person typed to other sessions, for the person's own seats and not one that came in with a code
    late: list[dict[str, Any]] = []
    try:  # this seat's own words that nobody opened: said once, 15 minutes after they were sent
        from .receipt import waiting as unopened
        from .wake import waiting as hooked

        late = unopened(events, me, time.time(), hooked(name, home), seen.get("late") or [])
    except Exception:
        pass
    if json_out:
        doc: dict[str, Any] = {"fleet": name, "seat": me, "since": since, "seq": tip, "offers": offers, "unread": mail, "news": fresh, "facts": new_facts, "leases_status": leases_status, "overlaps": overlaps_out, "lapsed": lapsed_out, "held": held_by_others if leases_status == "ok" else None}
        if landed:  # a new key, present only while another seat finished something since the last look
            doc["done"] = landed
        if invited_claims:  # a new key, present only while an invited machine holds a claim
            doc["held_invited"] = invited_claims
        if at_work:  # a new key, present only while another open seat has a plan
            doc["plans"] = at_work
        if late:  # a new key, present only while mail this seat wrote sits unopened
            doc["unopened"] = [{k: v for k, v in row.items() if k != "line"} for row in late]
        if told:  # a new key, present only while the person saves what they type and another session was told something
            doc["typed"] = {"note": prompts.LABEL, "sessions": told}
        try:  # new keys, present only while a steer proposal is open or a rule is on
            from .handoff import _loader, fold, proposals_of, rules_on

            steer = fold(events, _loader(fleet_dir(name, home)))
            if props := proposals_of(steer):
                doc["steer_proposals"] = props
            if on := rules_on(steer):
                doc["rules_on"] = on
        except Exception:
            pass
        from ..ui.text import safe_json

        w.write(safe_json(doc, separators=(",", ":")) + "\n")
    else:
        # Hooks clip the text after the cursor advances. Don't let repeated
        # offers push one-time news or unread questions out of the preview.
        from .handoff import brief_text

        try:  # direction, handoff and open decisions come first, with their text
            short, short_new = brief_text(name, home, since, events, me)
        except Exception as err:  # this section must never cost a seat its mail and news
            short, short_new = "", False
            print(f"tz brief: the steer and handoff section could not be read ({type(err).__name__}). The rest follows.", file=sys.stderr)
        lines = [f"unread {row}" for row in unread_rows(mail)] + [row["line"] for row in late]
        listed = [n for n in fresh if not (str(n.get("key")).startswith("rule/") and f"\non {n['key'][5:]} (" in short)]  # a rule that is on was shown above
        shown_news = listed if show_all else listed[:BRIEF_NEWS_MAX]  # news comes newest first, so these are the newest; the cursor still moves past all of them
        lines += [f"news {row}" if n.get('withdrawn') else f"news {row}: {_clean(n['head'], 120)}" for row, n in zip(news_rows(shown_news), shown_news)]
        if len(shown_news) < len(listed):
            lines.append(f"and {len(listed) - len(shown_news):,} older changes since seq {since}. List them: tz find --since {since} --sort recent")
        if offers:
            lines.extend(f"offer {_clean(t['id'], 40)}  {_clean(t['goal'], 160)}" for t in offers[:3])
            more = f"{len(offers) - 3} more. " if len(offers) > 3 else ""
            lines.append(more + "tz take accepts the next task. To choose an ID, use tz live --focus in a terminal.")
        if leases_status != "ok":
            lines.append("leases unavailable (overlap/lapsed unknown)")
        else:
            from ..ui.text import clean_controls

            def _lapsed_line(p: str) -> str:
                raw_p = shown_here.get(p, p)
                disp_p = clean_controls(raw_p)
                return f"lapsed {disp_p} (tz claim {shlex.quote(raw_p)} to take it again)" if raw_p == disp_p else f"lapsed {disp_p}"

            lines += [f"overlap {clean_controls(row)}" for row in shared] + [_lapsed_line(p) for p in lapsed]
            try:  # a file this seat holds that another seat changed on a branch that has not merged here
                from .unmerged import held_lines, held_users

                lines += held_lines(me, sorted(held), events) + held_users(me, sorted(held), events)
            except Exception:
                pass
        if short:  # the direction and handoff were shown in full above
            new_facts = [f for f in new_facts if not f["key"].startswith(("steer/", "handoff/"))]
        if new_facts:
            fresh = fresh or [{}]  # a teammate changed a shared value: exit 0
            shown_facts = new_facts if show_all else new_facts[:BRIEF_FACTS_MAX]
            lines += [f"fact {row}: {_clean(f['head'], 120)}" for row, f in zip(news_rows(shown_facts), shown_facts)]
            if len(shown_facts) < len(new_facts):
                lines.append(f"and {len(new_facts) - len(shown_facts):,} more facts since seq {since}. Read one: tz get <key>. List them: tz find --since {since} --sort recent")
        try:  # a bug this seat reported that a later record fixed, once
            from .bugs import fixed_lines

            if fixed := fixed_lines(events, name, me, since):
                fresh = fresh or [{}]
                lines += fixed
        except Exception:
            pass
        if landed:
            fresh = fresh or [{}]  # a teammate finished something: exit 0
            shown_done = landed if show_all else landed[:BRIEF_DONE_MAX]
            lines += [f"done {_clean(_short(d['agent']), 40)} {row.rsplit(' ', 1)[-1]}: {_clean(d['head'], 120)}" for row, d in zip(news_rows(shown_done), shown_done)]
        if told:
            fresh = fresh or [{}]  # exit 0
            lines += [f"typed to {_clean(_short(r['seat']), 40)} {ago(prompts.age(r['t']))}: {_clean(r['text'], 240)}" + (f" ({r['messages']} messages)" if r["messages"] > 1 else "") for r in told]
            lines.append(f"{prompts.LABEL} All of it: tz prompts show {_clean(_short(told[0]['seat']), 120)}")
        if short:
            if short_new:
                fresh = fresh or [{}]  # a new direction or handoff, or a decision still open: exit 0
            w.write(short + "\n")
        from ..ui.text import clean_controls as _cc

        held_lines = [] if leases_status != "ok" else [f"held {_cc(h['path'])} by {_clean(_short(h['seat']), 40)}" + (f": {h['intent']}" if h["intent"] else "") for h in (held_by_others if show_all else held_by_others[:BRIEF_HELD_MAX])]
        if len(held_lines) < len(held_by_others) and leases_status == "ok":
            held_lines.append(f"and {len(held_by_others) - len(held_lines):,} more claims. See them: tz live --once")
        if invited_claims:
            held_lines.append(f"{invited_claims:,} claim{'s' if invited_claims != 1 else ''} from invited machines. See them: tz live --once")
        plan_lines = [f"plan {_clean(_short(p['seat']), 40)} {ago(p['acted_s'])}: {_clean(p['plan'], 160)}" for p in (at_work if show_all else at_work[:BRIEF_PLANS_MAX])]
        if len(plan_lines) < len(at_work):
            plan_lines.append(f"and {len(at_work) - len(plan_lines):,} more plans. See them: tz live --once")
        from .worktrees import brief_line  # inbox 0 = worktrees 0: merged ones to retire, stale ones to sync

        wt_line = brief_line(os.getcwd())
        if not since and not lines and not short:  # this seat's first look, and nothing waits on it: say where it is, not that a list is empty
            others = sorted({_short(r["seat"]) for r in at_work} | {_short(h["seat"]) for h in held_by_others})
            where = os.path.basename(os.path.dirname(_root) if os.path.basename(_root) == ".git" else _root) or name
            also = f"Also here: {', '.join(others[:5])}{f' and {len(others) - 5} more' if len(others) > 5 else ''}." if others else "No other agent is working here yet."
            lines = [f"You are {me} in {where} (fleet {name}). {also} No direction is set and no mail waits.",
                     'Before you edit: tz claim <path> "what you will change". When you finish: tz done "what changed"']
        now_lines = plan_lines + held_lines  # what others are at now, new or not: said apart, so it does not read as news under "nothing new"
        apart = " Others now:" if now_lines else ""  # on that same line: the Hermes, OpenClaw and OpenCode plugins drop it, and would show a line of its own as news
        w.write("\n".join(([wt_line] if wt_line else []) + (lines or [f"Nothing else is new for {me} since seq {since}.{apart}" if short else f"nothing new for {me} since seq {since}. Every stored key: tz get{'.' + apart if apart else ''}"]) + now_lines) + "\n")
    w.flush()
    if not keep:
        save_seen(name, home, me, seq=tip, **({"told": told[0]["t"]} if told else {}), **({"late": [*(seen.get("late") or []), *(i for row in late for i in row["ids"])][-200:]} if late else {}))
        from .handoff import _loader, fold
        from .heard import note

        with contextlib.suppress(Exception):
            note(name, home, me, fold(events, _loader(fleet_dir(name, home)))["direction"], at=tip,
                 joined=any(ev.get("kind") == "seat.join" and (ev.get("body") or {}).get("agent") == me for ev in events))
    if mail:
        next_step("tz recv")
    return 0 if (offers or mail or fresh or shared or lapsed or leases_status != "ok" or not since) else EXIT_MISS


def run_sub(fleet: str | None, home: str | None, *, about: list[str], keys: list[str], clear: bool = False) -> int:
    """`tz sub`: the paths and key prefixes this seat wants news about. No filter means all news."""
    from .inbox import load_seen, save_seen

    name, _root = resolve_repo_fleet(fleet=fleet)
    me = _held_agent(name, home)
    if any(not k.strip() for k in keys or []):
        return fail('sub', 'empty key prefix', 'tz sub --clear')
    sub = {} if clear else dict(load_seen(name, home, me).get("sub") or {})
    if about or keys or clear:
        if about:
            sub["about"] = sorted({*sub.get("about", []), *(a.rstrip("/") for a in about)})
        if keys:
            sub["key"] = sorted({*sub.get("key", []), *keys})
        save_seen(name, home, me, sub=sub)
    shown = " ".join([f"--about {a}" for a in sub.get("about", [])] + [f"--key {k}" for k in sub.get("key", [])])
    print(f"ok sub agent={me} {shown or 'all news (no filter)'}")
    if shown:
        print("always shown: messages to you, rule/, contract/direction, asks to you")
    return 0


def run_renew(fleet: str | None, home: str | None, ttl: float | None = None) -> int:
    """`tz renew`: keep every live lease of this seat, and set a longer TTL for a long run."""
    name, _root = resolve_repo_fleet(fleet=fleet)
    me = _held_agent(name, home)
    if ttl is not None and not float(ttl) > 0:
        return fail("renew", f"--ttl must be above 0, got {ttl:g}", "tz renew --ttl 600")
    try:
        count = LeaseStore(name, home=home).renew(me, every=0.0, ttl=None if ttl is None else max(1.0, min(float(ttl), 86_400.0))) if os.path.isdir(fleet_dir(name, home)) else 0
    except OldDaemonError as err:
        return fail("renew", err, "tz stop")
    except (OSError, ValueError) as err:
        return fail("renew", err)
    if not count:
        return fail("renew", f"{me} holds no live lease", 'tz claim <path> "what you will change"', code=EXIT_MISS)
    print(f"ok renew {count} lease{'s' if count != 1 else ''} agent={me}" + (f" ttl={float(ttl):g}s" if ttl is not None else ""))
    return 0


_PATHLIKE = re.compile(r"/|\.\w{1,8}\Z")
_NAMES_A_FILE = re.compile(r"/\Z|://|\.\w{1,8}\Z|/[A-Z]\w*\Z")  # lib/, gpu://host/0, lib/new.py, lib/Makefile


def split_claim_args(words: list[str], exists: Any, is_dir: Any = None) -> tuple[list[str], str]:
    """`tz claim <path> [<path>...] ["intent"]`: the first word is always a path, then every word that exists.

    The rest must be one quoted intent. Raises ValueError where a guess could claim the wrong files.
    """
    spaced = lambda w: any(c.isspace() for c in w)  # noqa: E731
    if len(words) > 2 and spaced(words[-1]) and all(not spaced(w) and (exists(w) or _PATHLIKE.search(w)) for w in words[1:-1]):
        return words[:-1], words[-1]  # a quoted intent closes the list, so a new file may stand anywhere before it
    paths = [words[0]]
    rest = list(words[1:])
    while rest and not spaced(rest[0]) and exists(rest[0]):
        paths.append(rest.pop(0))
    if not rest and len(paths) > 1 and is_dir is not None and not _PATHLIKE.search(paths[-1]) and is_dir(paths[-1]):
        # `tz claim tests/a.py tests` once claimed the whole tests folder under the intent "claim", and every other seat was told its test file was held
        raise ValueError(f"{paths[-1]} is a folder here, and it could also be your intent. To claim the folder write {paths[-1]}/. For an intent, quote a few words")
    if len(rest) > 1:
        raise ValueError(f"{len(rest)} words after the paths, from {rest[0]!r}. Only files that exist can follow the first path, and the intent must be one quoted string")
    if rest and not spaced(rest[0]) and (_NAMES_A_FILE.search(rest[0]) or "/" in rest[0] and exists(rest[0].partition("/")[0] or "/")):  # `read/edit` names nothing here, so it is an intent
        raise ValueError(f"{rest[0]} is not a file here, so it was neither claimed nor used as the intent. A new file goes first, on its own claim")
    return paths, rest[0] if rest else ""


def run_claim_argv(fleet: str | None, home: str | None, words: list[str], *, ttl: float | None = None, exclusive: bool = False, mode: str | None = None, depends_on: list[str] | None = None, capacity: int | None = None, request_id: str | None = None, solo: bool = False, wait: float | None = None) -> int:
    work = os.getcwd()
    try:
        paths, intent = split_claim_args(words, lambda w: "://" in w or os.path.lexists(os.path.join(work, w)), lambda w: os.path.isdir(os.path.join(work, w)))
    except ValueError as err:
        return fail("claim", err, f'tz claim {words[0]} "what you will change"')
    if fresh := [p for p in paths[1:] if "://" not in p and not os.path.lexists(os.path.join(work, p))]:
        print(f"new: {', '.join(fresh)} {'is' if len(fresh) == 1 else 'are'} not on disk yet, claimed as new", file=sys.stderr)
    return run_claim(fleet, home, paths, intent, ttl=ttl, exclusive=exclusive, mode=mode, depends_on=depends_on, capacity=capacity, request_id=request_id, solo=solo, wait=wait)


def run_claim(fleet: str | None, home: str | None, target: str | list[str], intent: str, *, cwd: str | None = None, out: TextIO | None = None, ttl: float | None = None, exclusive: bool = False, mode: str | None = None, depends_on: list[str] | None = None, capacity: int | None = None, request_id: str | None = None, solo: bool = False, wait: float | None = None) -> int:
    """`solo`: refuse (exit 3, nothing taken) while another seat holds any of the files, as the edit hook does.
    `wait`: on such a refusal, try again until the claim lands or that many seconds have passed."""
    w = out or sys.stdout
    work = os.path.abspath(cwd or os.getcwd())
    typed = [t.strip() for t in ([target] if isinstance(target, str) else target)]
    if not typed or not all(typed):
        return fail("claim", "empty target", 'tz claim src/app.py "what you will change"', out)
    if ttl is not None and not float(ttl) > 0:
        return fail("claim", f"--ttl must be above 0, got {ttl:g}", f"tz claim {shlex.quote(typed[0])} --ttl 600", out)
    if wait is not None and not 0 < wait <= 600:
        return fail("claim", "--wait takes up to 600 seconds", f"tz claim {shlex.quote(typed[0])} --wait 60", out)
    mode = "exclusive" if exclusive else mode
    literal = [os.path.lexists(os.path.join(work, t)) for t in typed]  # a file may have `*` in its name
    typed = [t if there else whole_folder(t) for t, there in zip(typed, literal)]
    if odd := next((t for t, there in zip(typed, literal) if not there and not solo and _is_pattern(t)), None):  # --solo is an edit hook, and its path is a file's name
        folder = odd.partition("*")[0].rpartition("/")[0]
        return fail("claim", f"{odd} is a pattern, and a claim takes files or a whole folder, so nothing was claimed", f"tz claim {shlex.quote(folder + '/') if folder else '<path> <path>'}, or name each file", out)
    deps: dict[str, str] = {}
    bare: list[str] = []  # inputs named without a version: tz reads it
    read: dict[str, str] = {}
    for dep in depends_on or []:  # the version of an input this work was built on
        dep_scope, eq, dep_etag = dep.partition("=")
        if dep.strip() and (not eq or os.path.isfile(os.path.join(work, dep.strip()))):
            bare.append(dep.strip())
        elif not (dep_scope.strip() and dep_etag.strip()):
            return fail("claim", f"--depends-on wants a path, or <path>=<version>, got {dep!r}", f"tz claim {shlex.quote(typed[0])} --depends-on src/api.py", out)
        else:
            deps[dep_scope.strip()] = dep_etag.strip()
    named = [t for t in typed if "://" in t]  # gpu://host/0, branch://main: a resource that is not a file
    if named and len(named) != len(typed):
        return fail("claim", "files and scheme:// resources go on separate claims", f"tz claim {shlex.quote(named[0])}", out)
    if named:
        if bare:
            here = os.path.realpath(work)
            try:
                deps |= (read := _input_versions(bare, here, git_top(here) or worktree_root(here), fleet, home, cwd))
            except ValueError as err:
                return fail("claim", err, f"tz claim {shlex.quote(typed[0])} --depends-on '<path>=<version>'", out)
        return _claim_held(fleet, home, cwd, w, out, list(dict.fromkeys(typed)), {}, intent, work, ttl, mode, deps, files=False, capacity=capacity, request_id=request_id, solo=solo, wait=wait, read=read)
    real_work = os.path.realpath(work)
    spots = [os.path.normpath(os.path.join(real_work, raw)) for raw in typed]
    tops = {git_top(spot) or worktree_root(work) for spot in spots}
    if len(tops) > 1:  # one lease has one root
        return fail("claim", "the paths are in different repos or worktrees", "tz claim <path>, once per repo", out)
    root = tops.pop()
    for raw, spot in zip(typed, spots):  # `suite/cli`: a topic, not a file. As a path it is this repo's alone, so a seat in another repo could hold it too
        top = os.path.relpath(spot, root).split(os.sep)
        if len(top) > 1 and top[0] != ".." and not os.path.lexists(os.path.join(root, top[0])) and not raw.endswith("/") and not re.search(r"\.[A-Za-z]\w*$|^[A-Z]", top[-1]):  # newpkg/ is a folder, newpkg/Makefile a file
            print(f"note: there is no {_clean(top[0], 60)}/ here, so {_clean(raw, 120)} is a name in {os.path.basename(root)} only. For one name across the fleet: tz claim {shlex.quote(top[0] + '://' + '/'.join(top[1:]))}", file=sys.stderr)
    nested = real_work != root and not real_work.startswith(root + os.sep)
    if deps:
        try:
            known = set(LeaseStore(resolve_repo_fleet(cwd, fleet=fleet)[0], home=home).etags())
        except Exception:
            known = set()
        deps = {_file_scope(dep, real_work, root, known): tag for dep, tag in deps.items()}
    if bare:
        try:
            deps |= (read := _input_versions(bare, real_work, root, fleet, home, cwd))
        except ValueError as err:
            return fail("claim", err, f"tz claim {shlex.quote(typed[0])} --depends-on '<path>=<version>'", out)
    targets: list[str] = []
    labels: dict[str, str] = {}
    for raw, typed_spot in zip(typed, spots):
        rel = _under(root, typed_spot)
        if rel is None:
            return fail(
                "claim", f"{raw} is outside this repo ({root})",
                'an agreed fleet-wide URI, e.g. tz claim release://team/staging "coordinate staging"',
                out,
            )
        spot = os.path.realpath(typed_spot)
        # one spelling per file inside its repo; when claimed from a parent workspace, keep the repo prefix for display
        rel += "/" if raw.endswith("/") and rel != "." and not rel.endswith("/") else ""
        targets.append(rel)
        if os.path.isabs(rel):  # show the path as it was typed, not where the link leads
            labels.setdefault(rel, (raw if os.path.isabs(raw) else os.path.relpath(typed_spot, real_work)).rstrip("/") + ("/" if raw.endswith("/") else ""))
        if nested and rel not in labels:
            wrel = os.path.relpath(spot, real_work)
            if wrel.startswith(".."):
                wrel = os.path.relpath(typed_spot, real_work)  # reached through a link: show the path as it was typed
            if wrel != "." and not wrel.startswith(".."):
                labels[rel] = wrel + ("/" if (spot == root or raw.endswith("/")) and not wrel.endswith("/") else "")
            else:
                repo_name = os.path.basename(root.rstrip(os.sep))
                labels[rel] = f"{repo_name}/" if rel == "." else f"{repo_name}/{rel}"
    return _claim_held(fleet, home, cwd, w, out, list(dict.fromkeys(targets)), labels, intent, root, ttl, mode, deps, files=True, capacity=capacity, request_id=request_id, solo=solo, wait=wait, read=read)


def _is_pattern(scope: str) -> bool:
    """`src/*.py` would be held as a file of that name and meet no other claim. `*` is only for a whole folder: `src/*`, or `*` for the repo."""
    path = scope.partition("://")[2] or scope
    path = path.partition("#")[0]
    return "*" in path.removesuffix("/*") and not (path == "*" and "://" not in scope)


def _input_versions(bare: list[str], work: str, root: str, fleet: str | None, home: str | None, cwd: str | None) -> dict[str, str]:
    """`--depends-on PATH` with no version: the file's sha256 as it stands here, the same version `tz done` records.

    Where the last `tz done` of that file ran in this same checkout and the file has changed since, someone is at work on
    it: its last finished version is the input, so the claim is not told it is behind, and the next `tz done` mails it. A
    name that is no file here, like `artifact://x`, takes the version its last `tz done` recorded. ValueError when there is none.
    """
    from ..daemon.autostart import _file_sha

    try:
        known = LeaseStore(resolve_repo_fleet(cwd, fleet=fleet)[0], home=home).versions()
    except Exception:
        known = {}
    out: dict[str, str] = {}
    for raw in bare:
        scope = _file_scope(raw, work, root, set(known))
        spot = os.path.normpath(os.path.join(work, raw))
        sha = None if "://" in raw else _file_sha(os.path.dirname(spot), os.path.basename(spot))
        etag, by_root = known.get(scope, (None, None))
        if sha and not (etag and by_root and os.path.realpath(by_root) == (git_top(spot) or root)):
            etag = f"sha256:{sha}"
        if not etag:
            why = "is a folder" if os.path.isdir(spot) else "is too big for tz to hash" if os.path.isfile(spot) else "is no file here, and no tz done recorded a version of it"
            raise ValueError(f"--depends-on {raw} {why}, so it needs a version")
        out[scope] = etag
    return out


def _file_scope(raw: str, work: str, root: str, known: set[str] | frozenset[str] = frozenset()) -> str:
    """How `--depends-on` and `--produces` spell a file: from its repo root, typed from any folder or worktree of this repo.

    A file of another repo stays as typed. So does a name that is no file here (`api`, `artifact://x`), unless a `tz done`
    already recorded a version under its root spelling: the file may live only in another worktree, or be deleted here.
    """
    spot = os.path.normpath(os.path.join(work, raw))
    there = os.path.lexists(spot)
    if "://" in raw or raw in known and not there:
        return raw
    top = (git_top(spot) if there else None) or root
    if top != root and (repo_id(top) is None or repo_id(top) != repo_id(root)):
        return raw
    rel = _under(top, spot)
    if rel is None or os.path.isabs(rel):
        return raw
    rel += "/" if raw.endswith("/") and rel != "." else ""  # a folder keeps its slash, as tz claim and tz done spell it
    return rel if there or rel in known else raw


def _under(root: str, spot: str) -> str | None:
    """How a path is spelled as a scope under `root`, or None when it was not typed through it. Same rule as the edit hook, so both meet on one file.

    A link is followed. Inside the repo the scope is relative to it, and a link into another repo makes that repo the root.
    A link to a place no git tracks gives the real absolute path: one name for the file whichever link led to it.
    """
    real = os.path.realpath(spot)
    if real == root or real.startswith(root + os.sep):
        return spell(root, os.path.relpath(real, root))
    here = spot
    while (up := os.path.dirname(here)) != here:  # typed through the workspace, under any spelling of it
        here = up
        if (above := os.path.realpath(here)) == root or above.startswith(root + os.sep):
            return real
    return None


_SCOPE_TAG = re.compile(r"[a-z][a-z0-9_-]*:(?!//)(.+)")


def _about(target: str, label: str, root: str) -> list[str]:
    """What a claim record is about. `read:src/a.py` is a kind of interest in the file `src/a.py`, so `tz get src/a.py` must show it."""
    m = _SCOPE_TAG.fullmatch(target)
    if not m or not label.endswith(target) or os.path.lexists(os.path.join(root, target)) or not os.path.isfile(os.path.join(root, m[1])):
        return [label]
    return [label, label[: -len(target)] + m[1]]


def _claim_wait(name: str, home: str | None, agent: str, targets: list[str], labels: dict[str, str], mode: str | None, solo: bool, wait: float,
                take: Callable[[bool], dict[str, Any]]) -> dict[str, Any]:
    """`tz claim --wait`: try, sleep until the daemon says the way is free, try again. The daemon grants under its log's lock, so of
    two seats that wake at once one gets it and the other sleeps on. A plain claim waits until it is alone, except in a quota,
    which is there to be shared: a free place is enough."""
    from ..mcp.worker_stdio import local_transport, rpc

    deadline, alone, told = time.monotonic() + wait, solo or mode not in ("exclusive", "quota"), False
    while True:
        got = take(alone)
        if not got.get("ok") and got.get("quota") and alone and not solo:
            got = take(False)
        left = deadline - time.monotonic()
        if got.get("ok") or left <= 0:
            return {**got, "waited": told}
        shown = str((got.get("paths") or [labels.get(targets[0], targets[0])])[0])
        if not told:
            print(f"waiting up to {wait:g}s for {shown}, held by {got.get('holder')}", file=sys.stderr, flush=True)
            told = True
        began, piece = time.monotonic(), min(left, 5.0)  # short: a copy in another worktree does not stop the claim but does hold up this sleep
        try:
            LeaseStore(name, home=home).renew(agent)  # what this seat already holds must not lapse while it waits
            rpc(local_transport(name, home), "tz/subscribe", {"until": {"free": next((t for t in targets if labels.get(t, t) == shown), targets[0])}, "alone": mode == "exclusive", "timeout_ms": int(piece * 1000)}, timeout=piece + 5)
        except Exception:
            pass
        time.sleep(max(0.0, min(0.25, deadline - time.monotonic()) - (time.monotonic() - began)))  # free, yet refused: do not spin


def _claim_held(fleet: str | None, home: str | None, cwd: str | None, w: TextIO, out: TextIO | None, targets: list[str], labels: dict[str, str],
                intent: str, work: str, ttl: float | None, mode: str | None, deps: dict[str, str], *, files: bool, capacity: int | None = None, request_id: str | None = None, solo: bool = False, wait: float | None = None, read: Collection[str] = ()) -> int:
    """Take the grants, say who else is there, and leave a findable claim record. `read`: the inputs whose version tz read itself."""
    shown = " ".join(labels.get(t, t) for t in targets)
    try:
        name = auto_join(fleet, home, cwd)
        agent = _held_agent(name, home)
        held = hook_holders(name, targets, home=home, cwd=work, agent=agent, ahead=True) if solo and wait is None else []
        if solo and (by := os.environ.get("TZ_EDIT_CHECK_BY", "")).isdigit() and time.time() * 1000 + 50 < int(by):
            from .claude_trust import mark_ran  # Pi's extension asks before an edit and waits until then. A later answer does not stop it

            mark_ran(name, home, "pi", "stops")
        if held and not any(h["exclusive"] for h in held):  # an exclusive hold refuses below, in its own words
            h = held[0]
            note = f" ({_clean(h['intent'], 80)})" if h.get("intent") else ""
            return fail("claim", f"{labels.get(h['path'], h['path'])} held by {h['seat']}{note}, so --solo took nothing",
                        f"tz ask {h['seat']} \"may I edit {labels.get(h['path'], h['path'])}?\", or tz wait --scope {shlex.quote(h['path'])}{' --alone' if any(o.get('quota') for o in held if o['path'] == h['path']) else ''}", out, EXIT_OVERLAP)
        store = LeaseStore(name, home=home)
        take = lambda alone: store.acquire(  # noqa: E731
            agent,
            harness_pid(),
            targets,
            intent or "claim",
            work,
            ttl=None if ttl is None else max(1.0, min(float(ttl), 86_400.0)), mode=mode,  # no --ttl: the scope's policy sets it
            labels=labels or None, depends_on=deps, observe_files=files, capacity=capacity, request_id=request_id, solo=alone,
        )
        acquired = take(solo) if wait is None else _claim_wait(name, home, agent, targets, labels, mode, solo, wait, take)
        __import__("tz.cli.cards", fromlist=["touch"]).touch(name, home, agent, work)  # keep the seat card's worktree and branch current
        __import__("tz.cli.heard", fromlist=["note"]).note(name, home, agent)  # a direction its brief showed before it had a seat
    except OldDaemonError as err:
        for item in err.overlaps:  # the claim is not recorded, but who holds the file is still known
            print(overlap_line(item), file=w)
        return fail("claim", err, "tz stop", out)
    except Exception as err:
        return fail("claim", err, _way_out(err, f"tz claim {shlex.join(labels.get(t, t) for t in targets)} --request-id <a new id>" if "request_id" in str(err) else "tz doctor", fleet, home), out)
    if not acquired.get("ok"):
        busy = [str(p) for p in acquired.get("paths") or []] or [shown]  # name the path that is held, not every path asked for
        when = (f" ({_clean(acquired['intent'], 80)})" if acquired.get("intent") else "") + held_for(acquired, time.time())
        return fail("claim", f"{acquired.get('reason') or 'exclusive conflict'}: {' '.join(busy)} held by {acquired['holder']}{when}", f"tz wait --scope {shlex.quote(busy[0] if acquired.get('paths') else targets[0])}{' --alone' if acquired.get('quota') else ''}", out, EXIT_OVERLAP)
    lease = acquired["lease"]
    over = acquired.get("overlaps") or []
    stale_in = acquired.get("stale_inputs") or []
    in_quota = lease.get("mode") == "quota"  # a quota is meant to be shared up to its size, so the other holders are not a warning
    after = [] if in_quota else [item for item in over if item.get("later")]  # seats that claimed after this one: they wait, it does not
    apart = [item for item in over if item.get("apart") and item not in after and (item.get("machine") or not in_quota)]  # another copy: git merges the two, so nobody waits. Another machine's takes no place in a quota
    over = [item for item in over if item not in after and item not in apart]
    others = sorted({"your other editor" if isinstance(item.get("sibling"), str) else str(item.get("seat")) for item in over if item.get("kind") != "drift" and item.get("seat")})
    for item in over:  # the warning comes first: a reader who stops at line one must not think the file is theirs alone
        if item.get("kind") == "drift" or not in_quota:
            print(drift_line(item, git=git_top(os.path.join(work, str(item.get("path") or "."))) is not None) if item.get("kind") == "drift" else overlap_line(item), file=w)
    for item in after:
        what = ", ".join("the whole repo" if p == "." else _clean(p, 120) for p in ([item["within"]] if item.get("within") else item["paths"])[:4])
        print(f"note: {_clean(item['seat'], 40)} claimed {what} after you, so you keep it", file=w)
    if apart:
        print(apart_line(apart), file=w)
    twins = {t.replace("://", "/", 1) if "://" in t else t.replace("/", "://", 1): t for t in targets if "/" in t}
    try:  # `release/cli` and `release://cli` are two names, so the daemon lets two seats hold one each
        open_leases = list(store.reap()["leases"].values())
    except Exception:
        open_leases = []
    for rec in open_leases:
        for path in rec.get("paths") or ():
            if path in twins and rec.get("status") == "live" and rec.get("seat") != agent:
                print(f"note: {_clean(rec.get('seat'), 40)} holds {_clean(path, 120)}, which may be the same thing as {_clean(twins[path], 120)} under another name. Your claim does not stop theirs. Ask first: tz ask {_clean(rec.get('seat'), 40)} \"is {_clean(path, 120)} the same as {_clean(twins[path], 120)}?\"", file=w)
    for item in stale_in:
        print(stale_line(item), file=w)
    for dep in [d for d in acquired.get("unknown_inputs") or () if d not in read]:  # a mistyped name would otherwise read as an input that has not moved
        print(f"note: no version of {_clean(dep, 120)} is recorded in this fleet, so {_clean(deps.get(dep), 80)} was not checked. Is that the name its maker passed to tz done?", file=w)
    held = (f"{lease['mode']} " if lease.get("mode") in ("exclusive", "quota") else "") + f"agent={agent} lease={lease['lease_id']} ttl={float(lease['ttl']):g}s"
    theirs = sorted({"the whole repo" if p == "." else str(p) for item in over if item.get("kind") != "drift" and item.get("seat") for p in ([item["within"]] if item.get("within") else item.get("paths") or ())})  # what they hold, not what was typed here
    if "." in targets:  # a worktree's top folder is the whole repo, so the claim covers every worktree and the main checkout
        print(f"note: {labels.get('.', '.')} is the whole repo, so this claim covers every worktree of it. Claim the files you will edit instead.", file=w)
    print(f"not exclusive: {', '.join(others)} hold{'s' if len(others) == 1 else ''} {', '.join(theirs[:4]) or shown}{' (+' + str(len(theirs) - 4) + ')' if len(theirs) > 4 else ''}, which meets your claim. It is shared ({held}). Do not edit those until they are done or say yes" if others and not in_quota else f"ok claim {shown} {held}" + (f". Also holding a place: {', '.join(others)}" if others else ""), file=w)
    if acquired.get("waited"):  # the version the last holder left, as tz wait prints it
        try:
            left_at = store.etags()
        except Exception:
            left_at = {}
        for t in targets:
            if t in left_at:
                print(f"etag {t} {left_at[t]}", file=w)
    for dep in read:
        print(f"built on {dep} {deps[dep][:19]}{'…' if len(deps[dep]) > 19 else ''}", file=w)
    try:  # a log entry too, so `tz find --about` and other repos' readers see the claim; `tz done` withdraws it
        calls = [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": intent or "claim"},
                              "key": f"claim/{agent}/{labels.get(t, t)}", "about": _about(t, labels.get(t, t), work) if files else [t]}) for t in targets]
        warnings = [{"seat": item["seat"], "paths": item["paths"]}
                    for item in over if item.get("kind") != "drift"]
        if warnings and not in_quota and not acquired.get("logged"):  # an older daemon leaves this record to the client
            calls.append(("publish", {"claim": {"kind": "evidence", "priority": "low",
                                                "body": {"observation": "claim.overlap", "warnings": warnings}}}))
        for reply in _rpc(name, home, calls):
            _ok(reply)
    except Exception as err:
        print(f"warn claim not logged: {err}", file=w)
    try:
        tasks = _ok(_rpc(name, home, [("tasks", {})])[0])
    except Exception:
        tasks = []
    running = [row for row in tasks or [] if isinstance(row, dict) and row.get('status') == 'running' and row.get('holder') == agent]
    if len(running) == 1 and (held := running[0]).get('address'):
        try:
            _rpc(name, home, [("note", {"text": intent or "claim", "writes": targets, "task": held["address"], "footprint_only": True})])
        except Exception:
            pass
    seen: set[str] = set()
    for t in targets:
        try:
            rows = _find(name, home, {"about": t, "limit": 8})
        except Exception:
            rows = []
        for row in rows:
            key = str(row.get("key") or "")
            if (row.get("priority") in ("standing", "high") or key.startswith(("rule/", "contract/"))) and (key or row.get("address")) not in seen:
                seen.add(key or str(row.get("address")))
                print(f"{key or row.get('kind')}: {row.get('head') or ''}", file=w)
    if files:  # a seat that released its claim may still have this file changed on a branch that has not merged
        from .unmerged import contracts, print_lines, print_users
        try:  # what others agreed about a file this one is built on
            for line in contracts(work, agent, targets, [r for r in _find(name, home, {"key": "contract", "limit": 256}) if str(r.get("key")).startswith("contract/") and r.get("key") not in seen]):
                print(line, file=w)
        except Exception:
            pass
        print_lines(agent, work, targets, lambda t: _find(name, home, {"about": t, "limit": 20}), lambda rows: _read_bodies(name, home, rows, full=True), w)
        print_users(name, home, agent, work, targets, _rpc, w)
    if not in_quota and any(item.get("kind") != "drift" for item in over):
        return EXIT_OVERLAP
    if stale_in:
        next_step(f"read {stale_in[0]['scope']} again, then tz claim {shlex.join(labels.get(t, t) for t in targets)} --depends-on {shlex.quote(stale_in[0]['scope'] + '=' + str(stale_in[0]['current']))}")
        return EXIT_OVERLAP
    finish = f"tz done {' '.join(shlex.quote(t) for t in targets)}"
    if files:  # a bare `tz done "text"` lets go of every claim, so a seat that holds more is shown the form that names these
        more = any(rec.get("seat") == agent and rec.get("status") == "live" and not set(rec.get("paths") or ()) <= set(targets) for rec in open_leases)
        finish = f"tz done {' '.join(shlex.quote(labels.get(t, t)) for t in targets)} \"what changed\" (with no path it releases all your claims)" if more else 'tz done "what changed"'
    next_step(f"{'edit' if files else 'use'} {shown}, then {finish}" + f'. The claim lapses after {float(lease["ttl"]):g}s with no tz call from this agent. Long run: tz renew --ttl 900')
    return 0


def _contract_refusal(name: str, home: str | None, key: str, out: TextIO | None) -> int:
    # find omits the board. A visible private claim can have the same key as the
    # unboarded one put targets; a concurrent replacement can leave only a stub.
    try:
        rows = _find(name, home, {"kind": "claim", "key": key, "limit": 12})
        items = _read_bodies(name, home, [r for r in rows if r.get("key") == key], full=False)
        current = next(c for c in items if c.get("active") and c["board"] is None and c["key"] == key)
        protected = current["kind"] == "decision" or current["priority"] == "standing"
        who = "a seat with steer" if protected else f"{current['agent']} or a seat with steer"
        review = f"tz get {current['address']} --full --jsonl"
        seq = current["seq"]
    except Exception:
        return fail("put", f"cannot replace {key}; current fleet-wide record not confirmed",
                    "ask the fleet operator to verify the record and who may update it", out)
    return fail("put", f"only {who} can replace {key}. --if-seq checks freshness, not permission",
                f"ask the fleet operator to route this review to an authorized writer: {review}, "
                f"then update the same key with --if-seq {seq}. If none is available, leave it unchanged", out)


def _last_version(name: str, home: str | None, key: str) -> dict[str, Any]:
    """The live record under this key, or {}. An update that says nothing of files is still about the files it names."""
    try:
        rows = [r for r in _find(name, home, {"key": key, "limit": 20}) if r.get("key") == key and r.get("status") == "active"]
        return next(iter(_read_bodies(name, home, rows[:1], full=False)), {})  # a search row leaves out the pins
    except Exception:
        return {}  # a first record on a new fleet


def run_put(
    fleet: str | None,
    home: str | None,
    key: str,
    fact: str,
    *,
    about: list[str] | None = None,
    if_seq: int | None = None,
    kind: str | None = None,
    priority: str | None = None,
    cwd: str | None = None,
    out: TextIO | None = None,
    hint: bool = True,
    create_only: bool = False,
    cites: list[str] | None = None,
    notify: list[str] | None = None,
) -> int:
    name, _root = resolve_repo_fleet(cwd, fleet=fleet)
    work = os.path.abspath(cwd or os.getcwd())
    inferred_kind, inferred_priority = infer_kind_priority(key)
    claim: dict[str, Any] = {"kind": kind or inferred_kind, "priority": priority or inferred_priority, "body": fact}
    if cites:
        claim["cites"] = list(cites)
    payload: dict[str, Any] = {"claim": claim, "key": key}
    if create_only:
        # A legacy daemon would silently ignore this inside the claim.
        payload['create_only'] = True
    from .file_versions import pin_again, pin_scopes

    last = _last_version(name, home, key) if about is None and key.startswith(("contract/", "rule/")) else {}  # what a claim prints beside its file
    kept, moved = list(last.get("about") or ()) if last.get("pins") else [], []  # no pin: files git showed as changed then, a guess its author never named
    scopes = list(about) if about is not None else kept or ([] if last and not last.get("about") else git_dirty_paths(work))  # [] means about nothing, and a last version about nothing stays so
    if scopes:
        if kept:
            payload["about"], moved = pin_again(claim, last, work)
        else:
            payload["about"] = pin_scopes(claim, scopes, work) if about is not None else scopes
    if if_seq is not None:
        payload["if_seq"] = if_seq
    try:
        res = _rpc(name, home, [("publish", payload)])[0]
        address = _ok(res)
        print(f"ok put {key} {address}", file=out or sys.stdout)
        told, missed = _notify(name, home, key, fact, notify, address if isinstance(address, str) and address.startswith("tz://") else None)
        for seat in told:  # named by hand: say when one of them will not read it, and do not call a name nobody has told
            note = warn_reach(name, home, seat, _held_agent(name, home), "put") if notify and "," not in seat else None
            if not (note or "").startswith(NO_SEAT):
                print(f"told {seat}", file=out or sys.stdout)
        for seat, missed_why in missed:  # the record is written either way, so this is a warning and the exit code stays 0
            print(f"not told {seat}: {missed_why}. Try: " + ("tz agents" if "is closed" in missed_why else f"tz send {seat} 'see {key}'"), file=sys.stderr)
        if hint and (kept or key.startswith("contract/")):  # a contract that covers no file is shown to nobody who claims one, so say what it covers
            covers = ", ".join(_clean(p, 120) for p in (payload.get("about") or [])[:6])
            if covers:
                print(f"covers {covers}" + (". Kept from the last version. Change it with --about <path>, clear it with --about none" if kept else ". Taken from the files git shows as changed here. Name them yourself with --about <path>" if about is None else ""), file=sys.stderr)
            elif about is None and not last:  # said once: most contracts are direction and name no file
                print(f"covers no file, so a claim does not show it. Try: tz put {shlex.quote(key)} ... --about <path>", file=sys.stderr)
            if moved:
                print(f"{', '.join(_clean(p, 120) for p in moved)} changed since the last version of {key}. Pinned as it is now, so check the text still holds. If {key} is about another repo's file, put it again from there", file=sys.stderr)
        if hint and not kept and (lost := [p for p in last.get("about") or () if p not in (payload.get("about") or ())]):  # never dropped in silence: a folder has no pin either
            print(f"not kept from the last version, which recorded no file version: {', '.join(_clean(p, 120) for p in lost[:6])}. To cover it: tz put {shlex.quote(key)} ... --about {shlex.quote(_clean(lost[0], 120))}", file=sys.stderr)
        if hint:
            to = key.split("/")[1] if key.startswith("ask/") and not told else ""  # the shape of a question to a seat, which only tz ask delivers
            untold = valid_name(to) and to != _held_agent(name, home)
            if not untold and (offer := ask_offer(name, home, key, fact)):
                print(f"next: {offer}", file=out) if out is not None else next_step(offer)  # an agent on MCP sees only `out`
            else:
                next_step(f'tz ask {to} "..." to ask {to}. This record told nobody' if untold else watch_offer(key, fact) or f"tz get {key}")
    except Exception as err:
        why = str(err)
        if about is None and len(scopes) > 64 and 'about must be a list of up to 64' in why:
            return fail('put', f'Git supplied {len(scopes)} changed paths; the limit is 64',
                        'repeat the command with --about <relevant-path> for each intended scope', out)
        if newer := re.search(r"CAS conflict: (\S+) at seq (\d+) > if_seq (\d+)", why):  # say what moved and the two calls that fix it
            return fail("put", f"{newer[1]} was written at seq {newer[2]}, after your --if-seq {newer[3]}", f"tz read {newer[1]}, then tz put {key} ... --if-seq {newer[2]}", out)
        if cites and "not yours to read" in why:  # the daemon does not say which address, so show the ones that were sent
            return fail("put", f"{why}: --cites {' '.join(cites)}", f"tz find --key {key.split('/')[0]}/, for an address in this fleet", out)
        if "insufficient rights to replace" in why:  # the daemon calls every record a claim and does not say whose it is
            if key.startswith("contract/"):
                return _contract_refusal(name, home, key, out)
            try:
                now = (_find(name, home, {"key": key, "limit": 1}) or [{}])[0]
            except Exception:
                now = {}
            writer = now.get("agent") if now.get("key") == key else None
            if writer and now.get("kind") != "decision" and now.get("priority") != "standing":  # those two refuse their own writer too
                return fail("put", f"{key} was written by {writer}. Only {writer}, or a seat that may steer, can replace it", f"tz put {key}-2 ... for a record of your own, or tz ask {writer} 'please update {key}'", out)
        return fail("put", err, _way_out(err, f"tz put {key} ... --cites <tz:// address>" if "cites" in why else "tz put -h", fleet, home), out)
    return 0


def ask_offer(name: str, home: str | None, key: str, fact: str) -> str:
    """A report that says it waits on the person asks nobody. The ask that would, for a writer who has no question open to them. "" for any other
    report, and when something could not be read: this is a hint, and the record is already written."""
    from ..daemon.autostart import person_names
    from .waits import REPORTS, asks_already, waits_on

    if not key.startswith(REPORTS) or not (hit := waits_on(fact, names := person_names(name, home))) or asks_already(key, fact, names):
        return ""
    try:
        me = _held_agent(name, home)
        if me.lower() in names:
            return ""
        for who in {*names, hit[0], "human"}:
            if any(row.get("status") == "active" for row in _find(name, home, {"key": f"ask/{who}/{me}-*", "limit": 20})):
                return ""
        seats = {str(r.get("name")).lower() for r in _ok(_rpc(name, home, [("agents", {"all": True})])[0]) or [] if isinstance(r, dict)}
    except Exception:
        return ""
    to = hit[0] if hit[0] in seats else names[0]  # a name nobody sits under, such as a first name: the seat the person reads as comes first in `names`
    return f'tz ask {to} "..." --title "..." --waits "..." if this waits on {to}: "{_clean(hit[1], 120)}". A report asks nobody'


def watch_offer(key: str, fact: str) -> str:
    """A handback, or a status that says it waits or is blocked, that names a PR: the watch that ends the wait."""
    from .watch import WAITS, offer

    if key.startswith("handback/") or (key.startswith("status/") and WAITS.search(fact)):
        cmd = offer(fact)
        return f"{cmd} (one tz mail when it merges)" if cmd else ""
    return ""


def _notify(name: str, home: str | None, key: str, fact: str, notify: list[str] | None, address: str | None = None) -> tuple[list[str], list[tuple[str, str]]]:
    """Message the seats named by `--notify`. It is plain mail, read at the seat's next brief or tool call. Only a `handback/`
    key wakes the seats it names, since they act next. A `handback/` or `proposal/` key tells the fleet's captains unasked,
    as plain mail too.
    The message names the revision just written, so work done on it can cite it.

    Returns who was told and, with the reason, who was not. It never raises: the record is already written.
    """
    told: list[str] = []
    missed: list[tuple[str, str]] = []
    wake = key.startswith("handback/")  # a handback names who acts next, so they are told now. Any other notice waits for their next call: on our fleet nine wakes in ten were notices
    try:
        me = _held_agent(name, home)
        seats = [s for n in (notify or []) for s in (x.strip() for x in n.split(",")) if s and s != "none"]  # --notify a,b names two seats
        if notify is None and key.startswith(("handback/", "proposal/")):
            from .inbox import captains

            log_path = fleet_log_path(name, home)
            seats = captains(read_log(log_path)[0]) if os.path.isfile(log_path) else []
            wake = False  # nobody asked for this notice, so it is plain mail: on a busy fleet it used a third of the hour's wakes
    except Exception as err:
        return told, [(" ".join(s for s in (notify or []) if s != "none") or "anyone", " ".join(str(err).split()) or type(err).__name__)]
    from .handoff import cite_hint

    head = " ".join(str(fact).split())
    for seat in dict.fromkeys(s for s in seats if s and s != me):
        send = {"to": seat, "body": f"{key} from {me}: {head[:200]}{'…' if len(head) > 200 else ''} Read it: tz get {key} --full" + (f". {cite_hint(address)}" if address else ""), "wake": wake, "notice": True}  # text tz wrote answers no ask the reader is owed
        try:
            reply, quiet = _rpc(name, home, [("send", send)])[0], ""
            why = str(reply.get("refused", ""))
            if "wake limit" in why:  # only a daemon before 2.6.3 refuses mail for the limit. The mail still goes, it just does not wake them
                reply, quiet = _rpc(name, home, [("send", send | {"wake": False})])[0], ", in their mail with no wake (the fleet's wake limit is reached)"
            elif "is closed" in why:  # only the wake is refused: the mail waits until the seat is back
                reply, quiet = _rpc(name, home, [("send", send | {"wake": False})])[0], ", in their mail with no wake (closed: it reads it when it is back)"
            if "refused" in reply:
                missed.append((seat, " ".join(str(reply["refused"]).split())))
            else:
                told.append(seat + quiet)
        except Exception as err:
            missed.append((seat, " ".join(str(err).split()) or type(err).__name__))
    return told, missed


def _covers(scope: str, path: str) -> bool:
    """A grant on `scope` holds `path`: the same path, or a folder around it, or a file in a folder claim."""
    a, b = scope.rstrip("/"), path.rstrip("/")
    return a == b or b.startswith(a + "/") or a.startswith(b + "/") or a in ("", ".")


def _mark_claims(items: list[dict[str, Any]], grants: list[dict[str, Any]]) -> None:
    """A `claim/<seat>/<path>` row whose seat holds no live grant on the path lapsed: its record stays until
    `tz done`. Every claim takes a grant, so the daemon's grants say, from any machine and for any age.
    The seats that hold the path now are named, since a lapsed claim is no way in while they do."""
    for i in items:
        parts = str(i.get("key") or "").split("/", 2)
        if len(parts) != 3 or parts[0] != "claim":
            continue
        seat, path = parts[1], parts[2]
        bare = path.removeprefix("read:").split("#", 1)[0]
        held = [g for g in grants if str(g.get("scope")) in (path, bare) or _covers(str(g.get("scope")), bare)]
        if not any(g.get("holder") == seat for g in held):
            i["lapsed"] = True
            if others := sorted({str(g.get("holder")) for g in held if g.get("holder") != seat and g.get("mode") != "read"}):
                i["held_by"] = others


def _grant_rows(found: list[dict[str, Any]], shown: set[tuple[str, str]]) -> list[dict[str, Any]]:
    """Live grants that no `claim/` row shows, such as a hook's or a worker's. They are not keys: no `tz get` or
    `tz done` takes them, so they print as a sentence and carry `kind: grant` in `--jsonl`."""
    out = []
    for g in found:
        if not isinstance(g, dict) or (str(g.get("holder")), str(g.get("scope"))) in shown:
            continue
        until = time.strftime("%H:%M", time.localtime(float(g.get("expires_ms") or 0) / 1000))
        out.append({"kind": "grant", "id": g.get("id"), "holder": g.get("holder"), "scope": g.get("scope"), "mode": g.get("mode"), "note": g.get("note") or "",
                    "expires_ms": g.get("expires_ms"), "body": f"{g.get('holder')} holds {g.get('scope')} ({g.get('mode')} grant, no claim record, until {until}){': ' + g['note'] if g.get('note') else ''}"})
    return out


def _tracked_scope(root: str, target: str) -> bool:
    # Git knows paths, not tz's symbol and subtree suffixes. Check the
    # literal spelling too: '#' and '*' can occur in real file names.
    path = target.partition('#')[0].removesuffix('/*')
    for name in dict.fromkeys((target, path)):
        if name and (git_text(root, ['--literal-pathspecs', 'ls-files', '--error-unmatch', '--', name])
                     or git_text(root, ['--literal-pathspecs', 'ls-tree', 'HEAD', '--', name])):
            return True
    return False


def _msg_receipt(name: str, home: str | None, address: str, item: dict[str, Any]) -> str:
    """Whether the seat a message went to opened it: one line, and the same as `delivery` on `item`. "" when the log cannot say."""
    try:
        from .receipt import receipt
        from .wake import waiting

        log_path = fleet_log_path(name, home)
        got = receipt(read_log(log_path)[0], address.rsplit("/", 1)[-1], time.time(), waiting(name, home)) if os.path.isfile(log_path) else None
    except Exception:
        return ""
    if not got:
        return ""
    item["delivery"] = {k: v for k, v in got.items() if k != "line"}
    return str(got["line"])


def run_get(
    fleet: str | None, home: str | None, target: str | None, *, about: str | None = None, full: bool = False, jsonl: bool = False, cwd: str | None = None, out: TextIO | None = None
) -> int:
    """`tz get [target] [--about path]`. A target is an address, a key prefix, a path or words. `--about` keeps
    the rows about that path, with or without a target, and never turns into a word search."""
    name, _root = resolve_repo_fleet(cwd, fleet=fleet)
    whole = full  # asked for by flag. An exact key turns `full` on by itself below
    bases = (cwd or os.getcwd(), worktree_root(cwd)) if target and '://' not in target else ()
    on_disk = any(os.path.lexists(os.path.join(base, str(target))) for base in bases)
    scoped: list[dict[str, Any]] = []
    scope_limit = 20
    try:
        if target and not about and re.fullmatch(r"m\d+", target) and not any(r.get("key") == target for r in _find(name, home, {"key": target, "limit": 20})):
            address = f"tz://{name}/msg/{target}"  # tz brief and tz recv print a message as m12. A record with that very key comes first
            if "ok" in _rpc(name, home, [("read", {"address": address, "limit": 1})])[0]:
                target = address
        if target and target.startswith("tz://"):
            reply = _rpc(name, home, [("read", {"address": target, "limit": 65_536 if full else 4096})])[0]
            body = _ok(reply)
            items = [body if isinstance(body, dict) else {"address": target, "body": body}]
            if full:
                items = _expand_refs(name, home, items)
            if about:
                near = {r.get("address") for r in _find(name, home, {"about": about, "limit": 256})}
                items = [i for i in items if i.get("address") in near]
        else:
            if not target:
                rows = _find(name, home, {"about": about, "limit": 50}) if about else _find(name, home, {"kind": "claim", "limit": 30})
                if any(str(r.get("key")).endswith("/heard") for r in rows):  # one for each seat after a new direction (cli/heard.py), and nobody's facts
                    rows = [r for r in _find(name, home, {"kind": "claim", "limit": 256}) if not str(r.get("key")).endswith("/heard")][:30]
            elif "/" in target:
                prefix = target.rstrip("/") or target
                rows = _find(name, home, {"key": prefix, "limit": 20})
                scoped = _find(name, home, {"about": prefix, "limit": scope_limit})
                rows += scoped
            else:
                rows = _find(name, home, {"query": target, "limit": 20})
                if on_disk:  # a file or folder at the top of the repo has no "/" in it, and a word search skips who holds it
                    rows += _find(name, home, {"about": target, "limit": 20})
            if target and about:  # both: the target's rows that are about the path
                near = {r.get("address") for r in _find(name, home, {"about": about, "limit": 256})}
                rows = [r for r in rows if r.get("address") in near]
            seen: set[str] = set()
            merged: list[dict[str, Any]] = []
            for row in rows:
                addr = row.get("address")
                if isinstance(addr, str) and addr not in seen and row.get("key"):  # keys only: keyless log notes are not for reading here
                    seen.add(addr)
                    merged.append(row)
            if target and not merged and "/" in target and not target.endswith("/") and not about:  # `finding/dogfood` is the start of `finding/dogfood-gc-1`: list those like `finding/`
                parent = target.rsplit("/", 1)[0]
                merged = [r for r in _find(name, home, {"key": parent, "limit": 256}) if r.get("key") and str(r["key"]).startswith(target)][:20]
            exact = [r for r in merged if target and r.get("key") == target]
            if exact:  # a key read prints that value alone: claims about the same-named path would read as part of it. `--about` shows them
                merged = exact[:1]
            full = full or (len(merged) == 1 and merged[0].get("key") == target)  # one key asked for and found: show all of it
            items = _read_bodies(name, home, merged, full=full)
    except Exception as err:
        return fail("get", err, _way_out(err, "tz doctor", fleet, home), out)
    from .file_versions import freshness
    items = [freshness(item, cwd or os.getcwd()) for item in items]
    keyed = bool(target) and len(items) == 1 and items[0].get("key") == target  # an exact key: no grant rows after its value
    path = (about if not target else None) or (target if not about and not keyed and target and not target.startswith("tz://") and (on_disk or "/" in target) else None)  # grants answer a path or a resource URI, not a key
    claims = any(str(i.get("key") or "").startswith("claim/") for i in items)
    if claims or path:
        from .file_versions import repo_scope

        scope = path if not path or "://" in path else repo_scope(path, cwd or os.getcwd())
        calls = ([("resources", {})] if claims else []) + ([("resources", {"scope": scope})] if path else [])
        try:
            got = [_ok(r) for r in _rpc(name, home, calls)]
        except Exception:
            got = []  # a view: without grants it shows the records alone
        got = [g if isinstance(g, list) else [] for g in got]
        if claims and got:
            _mark_claims(items, got[0])
        if path and len(got) == len(calls):
            shown = {(p[1], p[2]) for p in (str(i.get("key") or "").split("/", 2) for i in items) if len(p) == 3 and p[0] == "claim"}
            found = got[-1]
            # A slash also occurs in keys. A repo-wide grant alone is not
            # evidence that an unknown namespace names a path. Keep explicit
            # path queries and any narrower grants, even before a file exists.
            # Inspect search scopes, not just the first 12 displayed bodies.
            # A full page may hide older scope evidence; retain the warning.
            from ..core.types import _plain, overlap_scope
            if (target and not on_disk and "://" not in target and not os.path.isabs(target)
                    and len(scoped) < scope_limit
                    and not any(_plain(s) != '.' and overlap_scope(target, s)
                                for row in scoped for s in row.get('about', []))
                    and not any(os.path.isdir(os.path.join(base, target.split('/', 1)[0]))
                                for base in bases)
                    and found and all(isinstance(g, dict) and _plain(str(g.get('scope'))) == '.' for g in found)
                    and not _tracked_scope(bases[1], target)):
                found = []
            items += _grant_rows(found, shown)
    opened = _msg_receipt(name, home, target, items[0]) if items and target and target.startswith("tz://") and "/msg/" in target else ""  # mail: say whether its seat opened it
    if whole or jsonl and full:
        from ..mcp.stdio import name_session_file
        items = [name_session_file(item) for item in items]
    _print_items(items, full=full, jsonl=jsonl, out=out)
    if whole and not jsonl and len(items) == 1 and items[0].get("session") and not merged_pipe():
        print(f"session: {items[0]['session']} {items[0].get('session_file') or '(its transcript is not on this machine)'}", file=sys.stderr)
    if opened and not jsonl:
        print(opened, file=out or sys.stdout)
    if not items and about:
        what = f"{target} about {about}" if target else f"stored about {about}"
        return fail("get", f"nothing {what}" if not target else f"nothing matches {what}", f"tz get {target}" if target else "tz get", out, EXIT_MISS)
    if not items:
        from ..daemon.worker import closest
        suggestions = []
        if target:
            visible = _find(name, home, {"kind": "claim", "limit": 256})
            suggestions = closest((r["key"] for r in visible if r.get("key")), target)
        hint = ("tz get " + suggestions[0] + (" (also: " + ", ".join(suggestions[1:]) + ")" if len(suggestions) > 1 else "")) if suggestions else "tz world --screen" if on_disk else "tz get" if target else "tz"  # a file nobody holds or wrote about: the live view is next
        return fail("get", f"nothing matches {target}" if target else "nothing stored yet", hint, out, EXIT_MISS)
    if not jsonl and str(target or "").startswith("ask"):  # a plain read needs no next step
        next_step('tz send <asker> "<answer>" --re <key> answers an ask')
    return 0


def run_get_raw(fleet: str | None, home: str | None, key: str | None, *, cwd: str | None = None) -> int:
    """`tz get KEY --raw`: one key's stored value, exactly, on stdout and nothing else. A script can save it as a file."""
    hint = f"tz get {shlex.quote(key or 'KEY')}"
    if not key:
        return fail("get", "--raw needs a key", "tz get KEY --raw")
    if key.endswith("/") or "://" in key:
        return fail("get", f"--raw reads one key, and {key} is {'a prefix' if key.endswith('/') else 'an address'}", hint)
    name, _root = resolve_repo_fleet(cwd, fleet=fleet)
    try:
        rows = [r for r in _find(name, home, {"key": key, "limit": 20}) if r.get("key") == key]
        items = _read_bodies(name, home, sorted(rows, key=lambda r: r.get("seq") or 0)[-1:], full=True)
    except Exception as err:
        return fail("get", err, _way_out(err, "tz doctor", fleet, home))
    body = items[0].get(_text_field(items[0])) if items else None
    if body is None:
        return fail("get", f"no key named {key}" + ("" if "/" in key else ". --raw reads a key, not a word search"), f"tz get {shlex.quote(key.rsplit('/', 1)[0] + '/')}" if "/" in key else hint, code=EXIT_MISS)
    if is_ref(body) or (isinstance(body, dict) and "$value" in body):
        return fail("get", f"{key} did not come back whole", f"{hint} --full")
    text = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False, separators=(",", ":"))
    sys.stdout.flush()
    sys.stdout.buffer.write(text.encode("utf-8"))
    sys.stdout.buffer.flush()
    return 0


TZ_WIRING = (".mcp.json", ".claude/", ".claude-plugin/", ".cursor/mcp.json", ".cursor/rules/tz.mdc", ".codex/hooks.json", ".codex/config.toml", ".grok/hooks/tz.json", ".pi/extensions/tz.js")


def _done_about(dirty: list[str], held: list[str]) -> list[str]:
    """The changed files a done record is about: the ones this seat claimed first, since in a shared checkout the rest are other
    seats' work. A record takes 64, and one refused for a longer list would leave the claims in place."""
    mine = [d for d in dirty if any(overlap_scope(d, h, tails=False) for h in held)] if len(dirty) > 64 else []
    return [p for p in dict.fromkeys(mine + dirty) if len(p) <= 512][:64]


def agent_dirty(work: str) -> list[str]:
    """Uncommitted paths an agent left. What `tz init` wrote is not counted."""
    top = git_text(work, ["rev-parse", "--show-toplevel"]).strip() or work

    def wired(path: str) -> bool:
        if path == ".cursor/":  # git shows a new folder as one row, so look inside it
            try:
                cur_dir = os.path.join(top, ".cursor")
                items = set(os.listdir(cur_dir))
                if not items or not items <= {"mcp.json", "rules"}:
                    return False
                if "rules" in items:
                    rdir = os.path.join(cur_dir, "rules")
                    return os.path.isdir(rdir) and os.listdir(rdir) == ["tz.mdc"]
                return True
            except OSError:
                return False
        if path == ".cursor/rules/":
            try:
                return os.listdir(os.path.join(top, ".cursor", "rules")) == ["tz.mdc"]
            except OSError:
                return False
        return path.startswith(TZ_WIRING)

    return [p for p in git_dirty_paths(work) if not wired(p)]


def ask_key(target: str, asker: str, taken: list[str]) -> str:
    """One key per ask, naming the asker: `ask/<seat or topic>/<asker>-<n>`. A key typed as `ask/...` is kept."""
    if target.startswith("ask/"):
        return target
    base = f"ask/{target.strip('/').replace('/', '-') or 'q'}/{asker}-"
    used = [int(k[len(base) :]) for k in taken if k.startswith(base) and k[len(base) :].isdigit()]
    return f"{base}{max(used, default=0) + 1}"


NO_SEAT = "no agent is named "


def reach_note(target: str, me: str, rows: list, heard: dict[str, float], now: float, active_s: float = 120.0, waiting: Collection[str] = (),
               finished: float | None = None, hosted: Collection[str] = ()) -> str | None:
    """Why mail to `target` may sit unread, or None when it is active, in `waiting`, the seats a hook wakes on mail, or in
    `hosted`, those `tz host` wakes, with their session open or closed. Pure.

    A seat keeps its seat id after it leaves, so only its phase and its last call say whether anyone reads.
    A row's `idle` (seconds since its last call) wins; without view rights, `heard` from the log stands in.
    `finished`: seconds since `target` ran `tz done`, if it has written nothing since and holds nothing.
    """
    rows = [r for r in rows if isinstance(r, dict)]
    if target in hosted or target in waiting and not any(r.get("closed") for r in rows if r.get("name") == target):  # a wait on a closed seat ends without reading
        return None
    known = set(SYSTEM_NAMES) | {str(v) for row in rows for v in (row.get("agent"), row.get("name"), row.get("role"), row.get("seat")) if v}
    last = dict(heard)
    last.update({str(r["name"]): now - float(r["idle"]) for r in rows if r.get("name") and isinstance(r.get("idle"), (int, float))})
    gone = {str(r.get("name")) for r in rows if r.get("phase") == "gone"}
    live = sorted(a for a, t in last.items() if a != me and a not in gone and now - t <= active_s)
    now_line = f"Active now: {', '.join(live[:6])}." if live else "No other agent is active now."
    if known - SYSTEM_NAMES and target not in known:
        return f"{NO_SEAT}{target}. It is stored, nobody is told. {now_line}"
    row = next((r for r in rows if r.get("name") == target), None)
    seen = last.get(target)
    if finished is not None and row is not None and not row.get("closed") and (seen is None or finished - (now - seen) <= 60):  # a call well after its tz done: it is still at work
        return f"{target} ran tz done {ago(finished)} ago and holds nothing. It is stored, but no reader is confirmed. If it is about a file, that file is free: tz claim <path>. {now_line}"
    if row is not None and not row.get("closed") and isinstance(n := row.get("inbox_unread"), int) and n >= NO_READER:  # it acts, and its mail piles up
        return f"{target} has {n} unopened messages and has not been reading its mail. It is stored, but no reader is confirmed. {now_line}"
    if row is None or (target not in gone and seen is not None and now - seen <= active_s):
        return None  # tz itself, a role, a seat id, or an agent that is working now
    if shut := row.get("closed"):
        return f"{target} is closed ({shut}). It is stored and waits: it sees it in its next tz brief once it is back. {now_line}"
    when = f"last active {ago(now - seen)} ago" if seen is not None else "never active"
    left = ", its connection is gone" if target in gone else ""
    return f"{target} is idle ({when}{left}). Nothing wakes it: it sees this on its next tz call. {now_line}"


def finished_s(name: str, home: str | None, seat: str, now: float) -> float | None:
    """Seconds since `seat` ran `tz done`, or None if it holds a file, never did, or wrote anything after it."""
    if any(r.get("seat") == seat and r.get("status") == "live" for r in LeaseStore(name, home=home).reap().get("leases", {}).values()):
        return None
    try:
        with open(fleet_log_path(name, home), "rb") as fh:
            fh.seek(max(0, fh.seek(0, os.SEEK_END) - 1024 * 1024))  # a seat that finished further back than this is idle anyway
            tail = fh.read()
    except OSError:
        return None
    for line in reversed(tail.split(b"\n")):
        if seat.encode() not in line:
            continue
        try:
            ev = json.loads(line)
        except ValueError:
            continue
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if ev.get("agent") != seat or ev.get("kind") not in ("claim", "msg", "seat.join") or (ev["kind"] == "claim" and body.get("body") is None):
            continue  # reads, and the releases `tz done` writes after its note
        return max(0.0, now - datetime.fromisoformat(str(ev.get("t")).replace("Z", "+00:00")).timestamp()) if body.get("key") == f"done/{seat}" else None
    return None


def warn_reach(name: str, home: str | None, target: str, me: str, verb: str, tail: str = "") -> str | None:
    """Say on stderr when mail to `target` will sit unread, and return what it said. Never fails the send."""
    try:
        reply = _rpc(name, home, [("agents", {"all": True})])[0]  # a seat whose connection is gone still gets mail, so it must be in the rows
        if "refused" in reply:  # a daemon from before `all`
            reply = _rpc(name, home, [("agents", {})])[0]
        rows = [r for r in _ok(reply) or [] if isinstance(r, dict)]
        heard: dict[str, float] = {}
        if not all(isinstance(r.get("idle"), (int, float)) for r in rows):  # rows carry idle only with view rights; else read the log
            from ..ui.top import load

            heard = load(name, home).heard
        from .wake import host_wakes, waiting

        now, hosted = time.time(), {str(r.get("seat")) for r in host_wakes(name, home)}
        if note := reach_note(target, me, rows, heard, now, waiting=waiting(name, home, hosts=False), hosted=hosted, finished=finished_s(name, home, target, now) if verb in ("ask", "send") else None):
            print(f"warn {verb}: {note}{tail}", file=sys.stderr)
        return note
    except Exception:
        return None


def run_ask(fleet: str | None, home: str | None, target: str, question: str, *, cwd: str | None = None, thread: str | None = None) -> int:
    name, _root = resolve_repo_fleet(cwd, fleet=fleet)
    asker = _held_agent(name, home)
    if '/' not in target and (done := _auto_answer(fleet, name, home, target, asker, question, cwd)) is not None:
        return done
    if '/' not in target:
        try:
            result = _ok(_rpc(name, home, [('send', {'to': target, 'body': question, 'ask': True, 'record_ask': True, **({'thread': thread} if thread else {})})])[0])
        except Exception as err:
            hint = 'tz agents' if 'is closed' in str(err) else 'tz doctor'
            return fail('ask', err, _way_out(err, hint, fleet, home))
        key = result['key']
        warn_reach(name, home, target, asker, 'ask', f' Take the ask back: tz done {key}')
        print(f"ok put {key} {result['claim']}")
        next_step('tz recv --wait 60 (the answer comes as mail)')
        return 0
    if thread:
        return fail('ask', ValueError(f'--task links mail to a task, but {target} is a path. Ask its holder by name'), f'tz ask <agent> --task {thread} "..."')
    try:
        taken = [str(row.get("key") or "") for row in _find(name, home, {"key": f"ask/{target.strip('/').replace('/', '-')}/{asker}-*", "limit": 100})]
    except Exception:
        taken = []
    key = ask_key(target, asker, taken)
    import io

    buf = io.StringIO()
    code = run_put(fleet, home, key, question, about=[target], kind="question", priority="high", cwd=cwd, hint=False, create_only=True, out=buf)
    (sys.stderr if code else sys.stdout).write(re.sub(r"^tz put:", "tz ask:", buf.getvalue(), flags=re.M))  # the verb the caller ran
    if code == 0:
        next_step(f"tz recv --wait 60 (the answer comes as mail), then close the ask: tz done {key}")
    return code


def _auto_answer(fleet: str | None, name: str, home: str | None, target: str, asker: str, question: str, cwd: str | None) -> int | None:
    """Answer an ask from the dial instead of sending it, when `rule/autonomy` covers its kind. None means: send it.

    Anything that goes wrong here means the ask is sent as usual, so a broken dial never swallows a question.
    """
    from ..daemon.autostart import person_seats
    from . import asks

    if any(field not in asks.fields(question)[1] for field in asks.NEEDED):
        return None  # a plain ask costs no extra call
    try:
        rows = [r for r in _find(name, home, {"key": asks.DIAL, "limit": 20}) if r.get("key") == asks.DIAL]
        dial = (_read_bodies(name, home, sorted(rows, key=lambda r: r.get("seq") or 0)[-1:], full=True) or [None])[0]
        if not dial or not isinstance(dial.get("body"), str) or not isinstance(dial.get("address"), str):
            return None
        now_level = asks.covered(question, target, asker, dial["body"], dial.get("agent"), time.time(), person_seats(name, home))
        if not now_level:
            return None
        taken = [str(row.get("key") or "") for row in _find(name, home, {"key": f"{asks.AUTO}{asker}-*", "limit": 100})]
    except Exception:
        return None
    key = asks.auto_key(asker, taken)
    import io

    buf = io.StringIO()
    code = run_put(fleet, home, key, asks.auto_body(question, now_level, target), about=[], kind="evidence", priority="low", cwd=cwd, hint=False, create_only=True, cites=[dial["address"]], notify=["none"], out=buf)  # no mail to anyone: the away list is where it is read
    if code:
        return None
    got = asks.fields(question)[1]
    print(buf.getvalue().replace("ok put", "ok auto", 1), end="")
    print(f"answered by {asks.DIAL} ({now_level}), not sent to {target}: {got['recommend']}")
    next_step(f"take that option now, no mail will come. Undo: {got['undo']}")
    return 0


def _barrier(name: str, home: str | None, prefix: str, names: list[str], value: str | None, timeout: float, since: int | None, retry: str) -> int:
    """`tz wait PREFIX/ --for a,b,c`: block until PREFIX/a, PREFIX/b and PREFIX/c all exist (each equal to `value` when given)."""
    from ..mcp.worker_stdio import local_transport, rpc
    from .wake import ALONE_S, everyone_left, roster
    deadline, cursor, seen = time.monotonic() + timeout, since or 0, None
    while True:
        rows = [r for r in _find(name, home, {"key": prefix, "limit": 500}) if isinstance(r.get("seq"), int)]
        cursor = max([cursor, *(r["seq"] for r in rows)])  # a key written after this read has a higher seq, so the wait below misses none
        live = {r["key"]: r for r in rows if r.get("status") == "active" and r["seq"] > (since or 0)}
        have = {n: live[prefix + n] for n in names if prefix + n in live}
        text: dict[str, str] = {}
        if value is not None and have:
            got = _rpc(name, home, [("read", {"address": r["address"], "limit": 4096}) for r in have.values()])
            text = {n: str(g["ok"].get("body", "")).strip() if isinstance(g.get("ok"), dict) else "" for n, g in zip(have, got)}
        missing = [n if n not in have else f"{n}={_clean(text[n])[:40]}" for n in names if n not in have or (value is not None and text[n] != value.strip())]
        if not missing:
            print(f"ok wait {prefix} {max(r['seq'] for r in have.values())}")  # the seq the last of them landed at: pass it to --since
            next_step(f"tz get {prefix}")
            return 0
        left = deadline - time.monotonic()
        if left <= 0:
            return fail("wait", f"{prefix} still waiting on {', '.join(missing)} after {timeout:g}s", f"{retry} {min(600, max(60, int(timeout) * 4))}", code=EXIT_MISS)
        seen = seen or roster(name, home)
        seen.refresh()
        if gone := seen.left():  # nobody is left to write the missing keys
            return fail("wait", f"{prefix} still waiting on {', '.join(missing)}: {everyone_left(gone)}", f"tz get {prefix}", code=EXIT_MISS)
        piece = min(left, ALONE_S)
        result = rpc(local_transport(name, home), "tz/subscribe", {"until": {"changed": prefix}, "since": cursor, "timeout_ms": int(piece * 1000)}, timeout=max(5, piece + 5))
        if result.get("status") == "ready" and isinstance(result.get("seq"), int):
            cursor = max(cursor, result["seq"])


def run_wait(fleet: str | None, home: str | None, topic: str, timeout: float = 30.0, *,
             cwd: str | None = None, kind: str | None = None, since: int | None = None,
             names: list[str] | None = None, value: str | None = None, alone: bool = False) -> int:
    from ..mcp.worker_stdio import local_transport, rpc
    if alone and kind != "free":
        return fail("wait", "--alone goes with --scope: it waits until every other holder has left", f"tz wait --scope {shlex.quote(topic)} --alone")
    flag = {"free": "--scope ", "changed": "--key "}.get(kind, "")
    barrier = (f" --for {shlex.quote(','.join(names))}" + (f" --value {shlex.quote(value)}" if value is not None else "")) if names else " --alone" if alone else ""
    retry = f"tz wait {flag}{shlex.quote(topic)}{barrier} --timeout"
    if not 0 <= timeout <= 600:
        return fail("wait", "--timeout takes 0 to 600 seconds", f"{retry} 60")
    if value is not None and not names:
        return fail("wait", "--value needs --for: the names whose keys must equal it", f"tz wait {shlex.quote(topic)} --for a,b,c --value {shlex.quote(value)}")
    if names is not None and (not topic.endswith("/") or kind == "free" or not all(names) or any("/" in n for n in names)):
        return fail("wait", "--for takes a key prefix ending in / and comma-separated names, one key each under it", "tz wait rep/17/ --for a,b,c --value clean")
    name, _root = resolve_repo_fleet(cwd, fleet=fleet)
    if names:
        try:
            return _barrier(name, home, topic, list(dict.fromkeys(names)), value, timeout, since, retry)
        except Exception as err:
            return fail("wait", err)
    try:
        work = os.path.realpath(cwd or os.getcwd())
        spot = os.path.realpath(os.path.join(work, topic))
        if kind is None:
            kind = "free" if "://" in topic or os.path.exists(spot) or topic.startswith(("./", "/")) else "topic"
        top = git_top(spot) or worktree_root(work)
        outside = spot if os.path.isabs(topic) else os.path.relpath(spot, top)  # the edit hook names a file outside the repo by its real path, and prints that in its hint
        value = topic if "://" in topic else (_under(top, os.path.normpath(os.path.join(work, topic))) or outside) if kind in ("free", "topic") else topic
        if os.path.isabs(value):
            kind = "free"  # a file behind a link is held under its real path, and only a claim has that name
        params: dict[str, Any] = {"until": {kind: value}, **({"alone": True} if alone else {})}
        if kind == "topic":
            params["topic_key"] = topic
        if since is not None:
            params["since"] = since
        from .wake import ALONE_S, everyone_left, roster

        # Ask the daemon in slices: at once first, then ALONE_S at a time. Between slices, end early once every other
        # seat has left, since no one is left to change the key or free the file. Each slice starts at the seq the last
        # one ended at, so nothing that lands between them is missed.
        deadline, piece, seen = time.monotonic() + timeout, 0.0, None
        while True:
            try:
                result = rpc(local_transport(name, home), "tz/subscribe", {**params, "timeout_ms": int(piece * 1000)}, timeout=max(5, piece + 5))
            except Exception as err:
                from .logview import blocked, wait_free

                if kind != "free" or not blocked(err) or (got := wait_free(name, home, value, _held_agent(name, home), max(0.0, deadline - time.monotonic()))) is None:
                    raise
                result = got
                break
            if result.get("status") == "ready" or (left := deadline - time.monotonic()) <= 0:
                break
            if kind != "free" and isinstance(result.get("head"), int):
                params["since"] = result["head"]
            seen = seen or roster(name, home)
            seen.refresh()
            if gone := seen.left():
                return fail("wait", f"no change on {topic}: {everyone_left(gone)}", f"tz get {shlex.quote(topic)}" if kind != "free" else "tz brief", code=EXIT_MISS)
            piece = min(left, ALONE_S)
    except Exception as err:
        return fail("wait", err)
    if result.get("status") != "ready":
        return fail("wait", f"no change on {topic} in {timeout:g}s", f"{retry} {min(600, max(60, int(timeout) * 4))}", code=EXIT_MISS)
    if topic.endswith("/") and result.get("key"):  # a prefix: say which key woke it, and at what seq for --since
        print(f"ok wait {result['key']} {result['seq']}")
    else:
        print(f"ok wait {topic} is free" if result.get("reason") == "free" else "ok wait seq")
    if result.get("reason") == "free" and (etag := LeaseStore(name, home=home).etags().get(value)):
        print(f"etag {value} {etag}")  # the version the last holder left: pass it to tz claim --depends-on
    next_step(f"tz get {result.get('key') or topic}" if result.get("reason") == "changed" else f"tz claim {topic}")
    return 0


def _withdraw(name: str, home: str | None, key: str, observed: str | None = None) -> None:
    claim = {'kind': 'evidence', 'priority': 'low', 'body': None, 'replaces': observed}
    _ok(_rpc(name, home, [('publish', {'claim': claim, 'key': key})])[0])


def asks_from(fleet: str | None, home: str | None, to: str, *, cwd: str | None = None) -> list[str] | None:
    """The open `ask/<me>/<to>-<n>` keys, or None when they cannot be read. A reply to `to` closes the one it answers: the daemon does it, for every door."""
    try:
        name, _root = resolve_repo_fleet(cwd, fleet=fleet)
        me = _held_agent(name, home)
        return [str(row.get("key")) for row in _find(name, home, {"key": f"ask/{me}/{to}-*", "limit": 100}) if row.get("key") and row.get("status") != "withdrawn"]
    except Exception:
        return None


def misses_ask(fleet: str | None, home: str | None, to: Iterable[str], ref: str | None = None, name_it: str = "--re {}") -> str | None:
    """Why this reply would close the wrong question, or None. Checked before anything is sent.

    With no `ref` the daemon closes the oldest question owed to that seat, so an answer to a later one closes the wrong
    one. With a `ref` it closes that question whoever the reply goes to, so its asker could wait for good. `name_it` is how
    this door names a question. It fails open: a log or daemon that cannot be read refuses nothing."""
    from ..core.types import SYSTEM, SYSTEM_NAMES
    from ..daemon.paths import fleet_log_path
    from ..ui.text import clean_line
    from .wake import Mail

    seats = [SYSTEM if t in SYSTEM_NAMES else t for t in to]
    if not seats or any(t.startswith("#") or "/" in t for t in seats):  # a board or a task: not one reader
        return None
    try:
        name, _root = resolve_repo_fleet(None, fleet=fleet)
        me = _held_agent(name, home)
        if ref:
            msg = _rpc(name, home, [("read", {"address": ref})])[0].get("ok")
            if not isinstance(msg, dict) or not msg.get("ask") or msg.get("answered_by") or msg.get("target") != me or msg.get("from") in (me, *seats):
                return None
            asker = clean_line(msg["from"])
            return f"{msg['id']} is a question from {asker}, who would not get this answer, so nothing was sent. Send it to {asker}"
        rows = _rpc(name, home, [("agents", {})])[0].get("ok") or []
        owes = next((r.get("owes") for r in rows if isinstance(r, dict) and r.get("name") == me), None)
        if isinstance(owes, int) and owes < 2:
            return None  # the usual case: the log is not read. A seat without the view right is not told the count
        mail = Mail(me, fleet_log_path(name, home))
        mail.refresh()
        for seat in seats:
            owed = [mid for mid, asker in mail.asks.items() if asker == seat and mid not in mail.answered]
            if len(owed) > 1:
                shown = ", ".join(f'{name_it.format(mid)} ("{clean_line(mail.bodies.get(mid), 60, ellipsis="…")}")' for mid in owed[:5])
                more = f" (+{len(owed) - 5} more: tz get ask/{me}/)" if len(owed) > 5 else ""
                return f"you owe {seat} {len(owed)} answers, so nothing was sent. Say which one this is: {shown}{more}. News that answers none: tz put status/{me} \"...\" --notify {seat}"
    except Exception:
        return None
    return None


def _own_claim(leases: Iterable[dict[str, Any]], agent: str, token: str, spot: str, work: str, root: str) -> tuple[str, str | None, str] | None:
    """(path, label, checkout) of the claim, live or lapsed, that `agent` holds on `token` in this checkout."""
    for rec in leases:  # legacy paths can also be labels or cwd aliases
        if rec.get("seat") != agent:
            continue
        base = os.path.realpath(rec.get("root") or rec.get("cwd") or work)
        here = base == root or not rec.get("root")  # a claim in another worktree is another file, even at the same relative path
        labels = rec.get("labels") if isinstance(rec.get("labels"), dict) else {}
        for p in rec.get("paths") or []:
            if not isinstance(p, str):
                continue
            spots = {os.path.realpath(os.path.join(base, p))}
            if here:
                spots.add(os.path.realpath(os.path.join(work, p)))
                if isinstance(labels.get(p), str):
                    spots.add(os.path.realpath(os.path.join(work, labels[p])))
            if spot in spots or (here and token in (p, labels.get(p))):
                return p, labels.get(p), base
    return None


def _claimed_elsewhere(leases: Iterable[dict[str, Any]], agent: str, token: str) -> bool:
    """True when `agent` claimed this same name from another folder or checkout."""
    name = token.rstrip("/")
    return any(rec.get("seat") == agent and name in {str(p).rstrip("/") for p in (*(rec.get("paths") or []), *(rec.get("labels") or {}).values())} for rec in leases)


def stale_line(item: dict[str, Any]) -> str:
    """An input another seat shipped again after this work named it. `tz claim` and `tz done` both say it."""
    return f"stale input: {item['scope']} is now {item['current']} (by {item['by']}), you built on {item['expected']}"


def close_one(fleet: str | None, home: str | None, token: str, *, cwd: str | None = None, out: TextIO | None = None, strict_slash: bool = True, etag: str | None = None, produces: list[str] | None = None, freed: list[str] | None = None, file_only: bool = False, cites: list[str] | None = None) -> int | None:
    """`tz done <key>` withdraws that key. `tz done <path>` releases that one claim. Neither touches a task.
    A name that is both, like a record this seat claimed to edit, only loses the claim: the record stays.

    Returns None when `token` is neither, so the caller treats it as a summary. A released path is added to `freed`.
    With `cites` a key is refused and stays open: closing a record is not work, so there is no done record to cite on.
    """
    token = token if os.path.lexists(os.path.join(cwd or os.getcwd(), token)) else whole_folder(token)  # as tz claim spelled it
    try:
        name = auto_join(fleet, home, cwd)
        agent = _held_agent(name, home)
        query: dict[str, Any] = {'key': token, 'limit': 20}
        if token.startswith('ask/'):
            # Select the exact public address before search or body display limits.
            query.update(kind='claim', status='active', active_public=True)
        # Explicit file dispatch must not withdraw a literal same-name fact.
        matches = [] if file_only or '/' not in token else [row for row in _find(name, home, query) if row.get('key') == token]
        if not matches and token.startswith('ask/'):
            # Never reinterpret a stale withdrawal as a lease release or task summary.
            return fail('done', f'no open key or claim {token}; use ./ for a file claim', f'tz get {token}', out)
        question = bool(matches) and token.startswith('ask/')  # a question is never a file claim
        work = os.path.realpath(cwd or os.getcwd())
        named = question or "://" in token  # neither is a file: no folder math, which an ASCII shell refuses for other names
        spot = token if named else os.path.realpath(os.path.join(work, token))
        path = token if named else token.rstrip("/") or token
        root = (None if named else git_top(spot)) or worktree_root(work)
        if not named and (spot == root or spot.startswith(root + os.sep)):
            path = "." if spot == root else spell(root, os.path.relpath(spot, root)) + ("/" if token.endswith("/") else "")
            spot = os.path.normpath(os.path.join(root, path))
        disp = token if named or (work != root and not work.startswith(root + os.sep)) else path
        matched_root: str | None = root if not named and (spot == root or spot.startswith(root + os.sep)) else None
        leases = [] if question else list(LeaseStore(name, home=home).reap().get('leases', {}).values())
        own = None if file_only else _own_claim(leases, agent, token, spot, work, root)
        kept = bool(matches) and (own is not None or _claimed_elsewhere(leases, agent, token))
        if kept and own is None:
            return fail("done", f"no matching lease for {token} here", "retry from the checkout that claimed it", out)
        if matches and not kept:
            now = matches[0]
            # A task can be created after the question. Withdraw only the
            # sender's observed claim by address, never the same-key task.
            own_question = token.startswith('ask/') and now.get('kind') == 'question' and now.get('agent') == agent
            if not own_question and any(isinstance(row, dict) and row.get("key") == token for row in _ok(_rpc(name, home, [("tasks", {})])[0]) or []):
                return fail("done", f"{token} is a task, not a key", "tz finish <result>", out)
            if cites:
                return fail("done", f"{token} is a key and stays open: --cites needs work to keep it with, a released file or a whole tz done", f'tz done {shlex.quote(token)}, then tz done "what you did" {" ".join(f"--cites {c}" for c in cites)}', out)
            try:
                _withdraw(name, home, token, now['address'] if token.startswith('ask/') else None)
            except Exception as err:
                if "insufficient rights" not in str(err) or not (writer := now.get("agent")):
                    raise
                return fail("done", f"{token} was written by {writer}. Only {writer}, or a seat that may steer, can close it", f"tz ask {writer} 'please close {token}'", out)
            print(f"ok done {token} closed", file=out or sys.stdout)
            return 0
        store = LeaseStore(name, home=home)
        if file_only:
            # Display labels and cwd aliases are not identities. The lease's
            # scope already includes any subdirectory below its checkout root.
            if named or matched_root is None or path == '.' or '..' in token.split('/'):
                return fail('done', 'expected a file inside this worktree', 'tz get --about .', out)
            candidates = [(rec, p) for rec in leases if rec.get('seat') == agent
                          for p in rec.get('paths', []) if os.path.normpath(p) == os.path.normpath(path)
                          and (not rec.get('root') or os.path.realpath(rec['root']) == root)]
            if len(candidates) != 1 or not candidates[0][0].get('root'):
                return fail('done', f'no unique file claim for {token}', f'tz get --about {token}', out)
            held, path = candidates[0]
            disp = (held.get('labels') or {}).get(path, path)
        if own:
            path, matched_root = own[0], own[2]
            disp = str(own[1] or disp)
        spellings = (disp,) if file_only else (disp, path, token)
        cand_keys = list(dict.fromkeys(f"claim/{agent}/{c}" for c in spellings))
        logged_keys = [ck for ck in cand_keys if any(row.get("key") == ck for row in _find(name, home, {"key": ck, "limit": 20}))]
        produces = [_file_scope(p, work, root) for p in produces or []] or None
        closed = store.release(agent, [path], root=matched_root, etag=etag, produces=produces)
        released = closed.get("released") or []
        # A display key can belong to a different checkout. Only the
        # lease store can confirm that we released the requested file.
        if logged_keys and not released:
            return fail("done", f"no matching lease for {token} here", "retry from the checkout that claimed it", out)
        if file_only and not released:
            return fail('done', 'file claim no longer held', f'tz get --about {token}', out)
        if logged_keys or released:
            for ck in logged_keys:
                _withdraw(name, home, ck)
            print(f"ok done {disp} released", file=out or sys.stdout)
            for item in closed.get("stale_inputs") or ():
                print(stale_line(item), file=out or sys.stdout)
            if kept:
                print(f"note: the record {token} stays as it is", file=out or sys.stdout)
            if freed is not None:
                freed.append(logged_keys[0][len(f"claim/{agent}/") :] if logged_keys else disp)
            for scope, tag in (closed.get("etags") or {}).items() if etag or produces else ():
                print(f"etag {' '.join([scope, *(produces or [])])} {tag}", file=out or sys.stdout)
            return 0
    except Exception as err:
        return fail("done", err, _way_out(err, "tz stop" if isinstance(err, OldDaemonError) else "tz doctor", fleet, home), out)
    if strict_slash and "/" in token:
        return fail("done", f"no open key or claim {token}", 'tz done "what changed"', out)
    return None


def lapsed_claims(agent: str, leases: list[dict[str, Any]], logged: list[str]) -> tuple[list[str], list[str], dict[str, str]]:
    """Split a seat's claims into live paths and ones that lapsed, and name who holds a lapsed path now."""
    def _shown(rec: dict[str, Any], p: str) -> str:
        lbl = rec.get("labels")
        return str(lbl[p]) if isinstance(lbl, dict) and isinstance(lbl.get(p), str) and lbl[p] else p

    live = sorted({_shown(rec, p) for rec in leases if rec.get("seat") == agent and rec.get("status") == "live" for p in rec.get("paths") or [] if isinstance(p, str)})
    stale = {_shown(rec, p) for rec in leases if rec.get("seat") == agent and rec.get("status") == "stale" for p in rec.get("paths") or [] if isinstance(p, str)}
    lapsed = sorted((stale | set(logged)) - set(live))
    taken = {
        path: str(rec.get("seat"))
        for path in lapsed
        for rec in leases
        if rec.get("seat") != agent and rec.get("status") == "live" and any(path == _shown(rec, p) or overlap_scope(path, _shown(rec, p)) for p in rec.get("paths") or [] if isinstance(p, str))
    }
    return live, lapsed, taken


def _seat_or(fleet: str | None, home: str | None, cwd: str | None) -> str:
    try:
        return _held_agent(auto_join(fleet, home, cwd), home)
    except Exception:
        return "<seat>"


def note_done(fleet: str | None, home: str | None, why: str, paths: list[str], *, cwd: str | None = None, out: TextIO | None = None, cites: list[str] | None = None, used: list[str] | None = None) -> int:
    """`tz done a.py "why"`: keep the why. It goes in `done/<seat>` with the paths released, as a whole `tz done` writes.
    `--cites` keeps the records this work acted on in the same `done/<seat>`, `--used` the words of the direction it used."""
    from .concerns import names_of, said_line

    work, said = os.path.abspath(cwd or os.getcwd()), io.StringIO()
    try:
        name = auto_join(fleet, home, cwd)
        agent = _held_agent(name, home)
        names = names_of(name, home, agent, work, why)
        body = json.dumps({"summary": why, "sha": git_text(work, ["rev-parse", "HEAD"]).strip(), "paths": paths, **({"used": used} if used is not None else {}), **names}, ensure_ascii=False, separators=(",", ":"))
        if run_put(fleet, home, f"done/{agent}", body, about=paths, kind="evidence", priority="low", cwd=work, out=said, hint=False, cites=cites) == 0:
            print(said.getvalue(), end="", file=out or sys.stdout)
            if names:
                print(said_line(names["names"]), file=out or sys.stdout)
            return 0
        reason = said.getvalue().strip().split(". Try:")[0].removeprefix("tz put: ") or "the put failed"
    except Exception as err:
        reason = str(err)
    # The claim is gone, so the same command again would be a whole `tz done`. Say how to keep the text instead.
    return fail("done", f"{', '.join(paths)} released, but the {'text' if why else 'record of it'} was not kept: {reason}", f'tz doctor, then tz claim {shlex.join(paths)} "keep the note" and the same tz done again', out)


def _unknown_cite(fleet: str | None, home: str | None, cites: list[str]) -> str | None:
    """The first `tz://` address here that this fleet does not know, or None, also when tz cannot tell: the put says why then."""
    links = [c for c in cites if c.startswith("tz://")]
    try:
        read = _rpc(auto_join(fleet, home), home, [("read", {"address": c}) for c in links]) if links else []
    except Exception:
        return None
    return next((c for c, res in zip(links, read) if NOT_YOURS in str(res.get("refused") or "")), None)


def _looks_like_path(word: str, cwd: str | None, *, lone: bool = True) -> bool:
    # An ordinary first word in prose (e.g. `test passed`) may also be
    # an unclaimed file. Use ./test for unambiguous extensionless paths.
    # Exact filenames (including punctuation) have already been tried.
    word = word.rstrip(',;:')
    return ('/' in word or bool(re.search(r'\.[A-Za-z][\w-]*$', word))
            or (lone and os.path.lexists(os.path.join(cwd or os.getcwd(), word))))


def _spaced_file(text: str, fleet: str | None, home: str | None, cwd: str | None, relay: bool) -> str | None:
    """Find a spaced target before splitting relay text. The lease can predate the file."""
    if len(text.split(maxsplit=1)) < 2:
        return None
    work = os.path.realpath(cwd or os.getcwd())
    name = auto_join(fleet, home, cwd)
    agent = _held_agent(name, home)
    leases = LeaseStore(name, home=home).reap()['leases'].values()
    held = {os.path.normpath(os.path.join(row.get('root') or work, path))
            for row in leases if row.get('seat') == agent for path in row['paths']}
    # A label from another checkout is still a file attempt. Route it
    # through the strict root check instead of finishing the whole task.
    labels = {label for row in leases if row.get('seat') == agent
              for label in (*row['paths'], *(row.get('labels') or {}).values())}
    # CLI already has argv boundaries. On the relay, prefer the longest
    # matching filename to a shorter, independently held first word.
    ends = [len(text)]
    if relay:
        ends = [m.end() for m in re.finditer(r'\S(?=\s|$)', text[:4097]) if m.end() <= 4096][1:]
    for end in reversed(ends):
        candidate = text[:end]
        path = os.path.join(work, candidate)
        if os.path.normpath(path) in held or os.path.lexists(path) or os.path.normpath(candidate.rstrip(',;:')) in labels:
            return candidate
    return None


def run_done(fleet: str | None, home: str | None, summary: str, *, cwd: str | None = None, out: TextIO | None = None, words: list[str] | None = None, etag: str | None = None, produces: list[str] | None = None, relay: bool = False, cites: list[str] | None = None, used: list[str] | None = None) -> int:
    """Release, then name this branch's unmerged files: a claim ends here, but the branch lives until it merges."""
    code = _run_done(fleet, home, summary, cwd=cwd, out=out, words=words, etag=etag, produces=produces, relay=relay, cites=cites, used=used)
    if code == 0:
        try:
            from .finished import redo_late
            if late := redo_late(auto_join(fleet, home, cwd), home):
                print(f"redo: the direction changed before this was finished, so {', '.join(late[:6])} is offered as a task: tz brief", file=out or sys.stdout)
        except Exception:
            pass
        try:
            name = auto_join(fleet, home, cwd)
            from .unmerged import print_users, record
            agent, work = _held_agent(name, home), os.path.abspath(cwd or os.getcwd())
            if foot := record(name, home, agent, work, _rpc):
                print_users(name, home, agent, work, foot["paths"], _rpc, out or sys.stdout)
        except Exception:
            pass
    return code


def _run_done(fleet: str | None, home: str | None, summary: str, *, cwd: str | None = None, out: TextIO | None = None, words: list[str] | None = None, etag: str | None = None, produces: list[str] | None = None, relay: bool = False, cites: list[str] | None = None, used: list[str] | None = None) -> int:
    token = summary.strip()
    cites = [c for c in cites or [] if c]
    if gone := _unknown_cite(fleet, home, cites):  # before anything is released: the record that cites it would be refused after
        return fail("done", f"{NOT_YOURS}: --cites {gone}. Nothing was released", "tz find <words from the record>, for its address in this fleet", out)
    used = None if not used else [] if [u.strip().casefold() for u in used] == ["none"] else used
    if used:
        from .finished import unsaid
        if why := unsaid(auto_join(fleet, home, cwd), home, used):
            return fail("done", f"--used: {why}. Nothing was released", 'the same tz done with --used "<words of the direction>", or --used none', out)
    # Resolve one exact identity before guessing path list vs task summary.
    item = words[0] if words else summary
    first = item.strip()
    if token.startswith(('ask/', './ask/')):
        if not item or item != first:
            return fail('done', 'ambiguous question or file name', 'tz get', out)
        released: list[str] = []
        code = close_one(fleet, home, item, cwd=cwd, out=out, etag=etag, produces=produces,
                         freed=released, file_only=not item.startswith('ask/'), cites=cites)
        if code is None:
            return fail('done', 'no matching question or file claim', 'tz get', out)
        why = ' '.join(words[1:]).strip() if words else ''
        return note_done(fleet, home, why, released, cwd=cwd, out=out, cites=cites, used=used) if not code and (why or cites or used is not None) and released else code
    one: list[str] = []
    if token and len(token.split()) == 1 and (code := close_one(fleet, home, token, cwd=cwd, out=out, etag=etag, produces=produces, freed=one, cites=cites)) is not None:
        return note_done(fleet, home, "", one, cwd=cwd, out=out, cites=cites, used=used) if not code and (cites or used is not None) and one else code
    # Keep the relay's original whitespace while consuming *each* path.
    # A spaced first path must not turn the rest of the release into a note.
    rest = words or [summary]
    remaining = token if len(token.split(maxsplit=1)) > 1 else ''
    freed: list[str] = []
    matched = False
    while rest and remaining:
        word = rest[0].strip()
        try:
            target = _spaced_file(remaining if relay else word, fleet, home, cwd, relay)
        except Exception as err:
            return fail('done', err, 'tz doctor', out)
        spaced = len(word.split(maxsplit=1)) > 1
        if not word or (spaced and not target and not word.startswith('./')):
            break
        if matched and (etag or produces):
            if target:
                return fail('done', '--etag and --produces take one path', 'tz done <path> --etag <version>', out)
            break
        if word != rest[0]:
            return fail('done', 'ambiguous file name', 'tz get', out)
        path = target or word
        code = close_one(fleet, home, path, cwd=cwd, out=out, strict_slash=False, etag=etag,
                         produces=produces, freed=freed, file_only=bool(target) or spaced, cites=cites)
        if code is None:
            break
        if code:
            return code
        matched = True
        remaining = remaining[len(path):].lstrip()
        rest = remaining.split() if relay else rest[1:]
    if matched:
        quoted = next((i for i, w in enumerate(rest) if any(c.isspace() for c in w)), None)
        lone = len(rest) == 1 and quoted is None and _looks_like_path(rest[0], cwd)
        if stray := rest[quoted + 1 :] if quoted is not None else rest if lone else []:
            cause = "--etag and --produces take one path" if etag or produces else "paths go before the text" if quoted is not None else "it is not a path you hold"
            return fail("done", f"{', '.join(freed) or first} done, but not {stray[0]}: {cause}", f"tz find --key claim/{_seat_or(fleet, home, cwd)}/", out)
        why = " ".join(rest).strip()
        return note_done(fleet, home, why, freed, cwd=cwd, out=out, cites=cites, used=used) if (why or cites or used is not None) and freed else 0
    # A failed file release must not silently become a whole-task summary.
    lone = len(words or []) <= 1
    if first and (not lone or len(first.split()) == 1) and _looks_like_path(first, cwd, lone=lone):
        return fail("done", f"no open key or claim {first}", f"tz find --key claim/{_seat_or(fleet, home, cwd)}/", out)
    if etag or produces:
        return fail("done", "--etag and --produces name one version, so they need one claimed path", "tz done <path> --etag <version>", out)
    work = os.path.abspath(cwd or os.getcwd())
    try:
        name = auto_join(fleet, home, cwd)
        agent = _held_agent(name, home)
        tasks = _ok(_rpc(name, home, [("tasks", {})])[0]) or []
        running = [row for row in tasks if isinstance(row, dict) and row.get('status') == 'running' and row.get('holder') == agent]
        if len(running) > 1:
            return fail('done', 'multiple tasks held', 'tz finish --task ID "summary"', out)
        held = running[0] if running else None
        leases = list(LeaseStore(name, home=home).reap().get("leases", {}).values())
        mine = [row for row in _find(name, home, {"key": f"claim/{agent}/", "limit": 100}) if str(row.get("key") or "").startswith(f"claim/{agent}/")]
        if held is None and not mine and not any(rec.get("seat") == agent for rec in leases):
            return fail("done", f"{agent} holds no claim or task", "tz claim <path>", out)
        if isinstance(held, dict) and str(held.get("key") or "").startswith("own/"):
            held = None  # a standing lane task is not finished by one piece of work
        kept = None
        sha = git_text(work, ["rev-parse", "HEAD"]).strip()
        dirty = agent_dirty(work)
        live, lapsed, taken = lapsed_claims(agent, leases, [str(row["key"])[len(f"claim/{agent}/") :] for row in mine])
        from .concerns import names_of, said_line

        names = names_of(name, home, agent, work, summary)
        body = json.dumps(
            {"summary": summary or "done", "sha": sha, "dirty": dirty, "committed": not dirty,
             "lapsed_count": len(lapsed), **({"used": used} if used is not None else {}), **names},
            ensure_ascii=False,
            separators=(",", ":"),
        )
        if held is not None:
            finish: dict[str, Any] = {'result': summary or 'done', 'if_current': held['address']}
            if sha:
                finish['sha'] = sha
            try:
                _ok(_rpc(name, home, [('finish', finish)])[0])
            except Exception as err:
                if not (fenced := re.search(r" is (protected|pinned to inputs)\. Pass the attempt", str(err))):
                    return fail('done', err, 'tz tasks', out)
                kept = (held, fenced[1])  # its finish needs the attempt tz take printed, which done cannot pass. Free the files, keep the task
        posted = run_put(
            fleet,
            home,
            f"done/{agent}",
            body,
            about=_done_about(dirty, live + lapsed) or None,
            kind="evidence",
            priority="low",
            cwd=work,
            out=out,
            hint=False,
            cites=cites or None,
        )
        if posted != 0:
            return posted
        moved_in = LeaseStore(name, home=home).release(agent).get("stale_inputs") or ()
        for row in mine:
            _rpc(name, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": None}, "key": row["key"]})])
    except Exception as err:
        return fail("done", err, _way_out(err, "tz stop" if isinstance(err, OldDaemonError) else "tz doctor", fleet, home), out)
    if kept is not None:
        return fail("done", f"released {len(live)} file{'s' if len(live) != 1 else ''}, but {kept[0]['address']} is {kept[1]}, so done cannot finish it",
                    f'tz finish "{summary or "result"}" --attempt N' + (" --input KEY=REV" if kept[1] != "protected" else "") + ", with the numbers tz take printed", out)
    sha_part = f" sha={sha}" if sha else ""
    print(f"ok done {agent}{sha_part} released={len(live)} file{'s' if len(live) != 1 else ''}", file=out or sys.stdout, flush=True)
    if names:
        print(said_line(names["names"]), file=out or sys.stdout)
    for item in moved_in:
        print(stale_line(item), file=out or sys.stdout)
    if lapsed:
        now_held = "".join(f"; {path} is now held by {seat}" for path, seat in taken.items())
        print(f"lapsed {' '.join(lapsed)}: the ttl ran out before done, so other agents could take them{now_held}", file=out or sys.stdout)
    shown = ", ".join(dirty[:5]) + (f" and {len(dirty) - 5} more" if len(dirty) > 5 else "")
    next_step(f"git commit, {len(dirty)} file{'s are' if len(dirty) != 1 else ' is'} not committed: {shown}" if dirty else "tz claim <path> for the next task")
    return 0
