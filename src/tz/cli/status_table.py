"""Single-source-of-truth board & NOW.md generator folded directly from `log.jsonl` or a live `Fleet`."""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any

from ..core.log import read_log
from ..core.types import SYSTEM_NAMES, FINAL_STATUSES, OPEN_STATUSES, head_line, scopes_intersect

START_MARKER = "<!-- tz:board:start -->"
END_MARKER = "<!-- tz:board:end -->"
MAX_ROW_LEN = 195
QUIET_AFTER_S = 300


def _tid(ref: Any) -> str:
    if not isinstance(ref, str):
        return ""
    return ref.split("/task/", 1)[1] if (ref.startswith("tz://") and "/task/" in ref) else ref


def _parse_ts(ts: Any) -> float | None:
    if not isinstance(ts, str) or not ts:
        return None
    try:
        dt = datetime.fromisoformat(ts[:-1] + "+00:00" if ts.endswith("Z") else ts)
        return (dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)).timestamp()
    except ValueError:
        return None


def _fmt_idle(idle_s: Any, quiet_after: int = QUIET_AFTER_S) -> str:
    if idle_s is None or isinstance(idle_s, bool) or not isinstance(idle_s, (int, float)):
        return "-"
    s = max(0, int(round(idle_s)))
    dur = f"{s}s" if s < 60 else (f"{s // 60}m" if s < 3600 else f"{s // 3600}h{(s % 3600) // 60}m")
    return f"{dur} QUIET" if s > quiet_after else dur


def _extract_cursor(body: dict[str, Any], list_key: str, marks: tuple[str, ...]) -> tuple[list[int], int | None]:
    raw, seqs, mark = body.get(list_key), [], None
    if isinstance(raw, list):
        for x in raw:
            if type(x) is int:
                seqs.append(x)
            elif isinstance(x, (list, tuple)) and len(x) >= 2 and type(x[1]) is int:
                seqs.append(x[1])
            elif isinstance(x, dict) and type(x.get("seq")) is int:
                seqs.append(x["seq"])
    elif type(raw) is int:
        mark = raw
    for k in marks:
        if type(body.get(k)) is int:
            mark = body[k] if mark is None else max(mark, body[k])
    return seqs, mark


def _recompute_blocked(tasks: dict[str, dict[str, Any]]) -> None:
    for t in tasks.values():
        if t["status"] in ("blocked", "ready"):
            ok = all(tasks.get(_tid(d), {}).get("status") == "completed" for d in t["needs"]) and all(
                tasks.get(_tid(d), {}).get("status") in FINAL_STATUSES for d in t["needs_any"]
            )
            t["status"] = "ready" if ok else "blocked"


def _collisions(tasks: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    running = [t for t in tasks.values() if t["status"] == "running" and t["writes"]]
    out, seen = [], set()
    for i, ta in enumerate(running):
        aa = ta["holder"] or ta["agent"] or ""
        for tb in running[i + 1 :]:
            ab = tb["holder"] or tb["agent"] or ""
            if aa and ab and aa == ab:
                continue
            ov = scopes_intersect(ta["writes"], tb["writes"])
            pair = (min(ta["id"], tb["id"]), max(ta["id"], tb["id"]))
            if ov and pair not in seen:
                seen.add(pair)
                out.append({"tasks": [ta["id"], tb["id"]], "agents": [aa or "-", ab or "-"], "scopes": ov})
    return out


def _fold_log(log_file: str, *, now: float | None = None) -> dict[str, Any]:
    events, _ = read_log(log_file)
    fleet, last_seq, closed, last_ts = "", 0, False, None
    tasks: dict[str, dict[str, Any]] = {}
    agents: dict[str, dict[str, Any]] = {}
    seat_to_agent: dict[str, str] = {}
    active_claims: dict[int, dict[str, Any]] = {}
    keyed_seq: dict[tuple[str | None, str], int] = {}
    claim_id_seq: dict[str, int] = {}
    p_state: dict[str, set[int]] = {}
    p_inbox: dict[str, set[int]] = {}
    msg_id_seq: dict[str, int] = {}
    msg_recips: dict[int, list[str]] = {}

    def ag(name: str) -> dict[str, Any]:
        if name not in agents:
            agents[name] = {"name": name, "seat": None, "phase": "idle", "holds": [], "tokens": 0, "ctx_window": 0, "sm": 0, "im": 0, "last_ts": None}
            p_state[name], p_inbox[name] = set(), set()
        return agents[name]

    def drop_claim(cseq: int | None) -> None:
        if cseq is not None and active_claims.pop(cseq, None) is not None:
            for ps in p_state.values():
                ps.discard(cseq)

    for ev in events:
        seq, kind, body, who = ev["seq"], ev["kind"], ev["body"], ev["agent"]
        last_seq = seq
        ev_ts = _parse_ts(ev.get("t"))
        if ev_ts is not None:
            last_ts = ev_ts if last_ts is None else max(last_ts, ev_ts)
        if not fleet and ev["fleet"]:
            fleet = ev["fleet"]
        tid = _tid(ev["task"] or body.get("id") or body.get("task"))

        if kind == "fleet.close":
            closed = True
            continue
        closed = False

        if isinstance(who, str) and who and who not in SYSTEM_NAMES and kind != "seat.gone" and ev_ts is not None:
            ag(who)["last_ts"] = ev_ts

        if kind == "seat.join":
            name = who or body.get("agent")
            if isinstance(name, str) and name:
                a = ag(name)
                a["seat"], a["phase"] = body.get("seat"), ("working" if a["holds"] else "idle")
                a.pop("closed", None)
                if ev_ts is not None:
                    a["last_ts"] = ev_ts
                if isinstance(a["seat"], str) and a["seat"]:
                    seat_to_agent[a["seat"]] = name
                for cseq, c in active_claims.items():
                    if c["priority"] in ("standing", "high") and c["by"] != name and cseq > a["sm"]:
                        p_state[name].add(cseq)

        elif kind == "seat.gone":
            st = body.get("seat")
            name = who or body.get("agent") or (seat_to_agent.get(st) if isinstance(st, str) else None)
            if isinstance(name, str) and name in agents and (not st or agents[name]["seat"] in (None, st)):
                agents[name]["phase"], agents[name]["seat"] = "gone", None
            if isinstance(name, str) and name in agents and body.get("closed"):
                agents[name]["closed"] = True  # closed on purpose: the call that closed it must not show it as back

        elif kind == "seat.phase":
            name, ph = who or body.get("agent"), body.get("phase")
            if isinstance(name, str) and name and isinstance(ph, str):
                ag(name)["phase"] = ph

        elif kind == "task.add":
            tid = tid or f"t{seq}"
            needs, needs_any = [_tid(x) for x in (body.get("needs") or [])], [_tid(x) for x in (body.get("needs_any") or [])]
            target, st = body.get("agent"), body.get("status")
            tasks[tid] = {
                "id": tid, "key": body.get("key") or "", "agent": target or "", "holder": None,
                "status": st if st in OPEN_STATUSES else ("blocked" if (needs or needs_any) else "ready"),
                "needs": needs, "needs_any": needs_any, "writes": list(body.get("writes") or []),
                "head": head_line(body.get("objective") or body.get("head") or ""), "updated_ts": ev_ts,
            }
            _recompute_blocked(tasks)
            if isinstance(target, str) and target and target != who and target in agents:
                p_state[target].add(seq)

        elif kind == "task.take" and tid in tasks:
            holder = who or body.get("agent") or body.get("holder")
            tasks[tid]["status"], tasks[tid]["updated_ts"] = "running", ev_ts
            if isinstance(holder, str) and holder:
                tasks[tid]["holder"] = tasks[tid]["agent"] = holder
                a = ag(holder)
                if tid not in a["holds"]:
                    a["holds"].append(tid)
                a["phase"] = "working"

        elif kind == "task.note" and tid in tasks:
            t = tasks[tid]
            t["updated_ts"] = ev_ts
            if txt := (body.get("text") or body.get("note") or body.get("head")):
                t["head"] = head_line(txt)
            if body.get("writes") is not None:
                t["writes"] = list(body["writes"])
            holder = t["holder"] or t["agent"] or who
            if body.get("overlap") or body.get("collisions") or body.get("overlaps"):
                for n, a in agents.items():
                    if a["phase"] != "gone" and n != who:
                        p_state[n].add(seq)
            elif t["status"] == "running" and t["writes"]:
                for ot in tasks.values():
                    oh = ot["holder"] or ot["agent"]
                    if ot["id"] != tid and ot["status"] == "running" and ot["writes"] and oh != holder and scopes_intersect(t["writes"], ot["writes"]):
                        for x in (oh, holder):
                            if x in p_state:
                                p_state[x].add(seq)

        elif kind == "task.wait":
            if tid in tasks:
                tasks[tid]["status"], tasks[tid]["updated_ts"] = "waiting", ev_ts
            if isinstance(who, str) and who in agents:
                agents[who]["phase"] = "waiting"

        elif kind == "task.hand" and tid in tasks:
            to = body.get("to") or body.get("agent")
            if isinstance(to, str) and to:
                t = tasks[tid]
                t["updated_ts"] = ev_ts
                if t["holder"] in agents and tid in agents[t["holder"]]["holds"]:
                    agents[t["holder"]]["holds"].remove(tid)
                t["agent"] = to
                if t["holder"] is not None:
                    t["holder"] = to
                    if tid not in ag(to)["holds"]:
                        ag(to)["holds"].append(tid)
                if to in p_state:
                    p_state[to].add(seq)

        elif kind in ("task.end", "task.cancel") and tid in tasks:
            t = tasks[tid]
            st = body.get("status")
            t["status"] = "cancelled" if kind == "task.cancel" else (st if st in FINAL_STATUSES else ("failed" if body.get("failed") else "completed"))
            t["writes"] = []
            if t["holder"] in agents:
                a = agents[t["holder"]]
                if tid in a["holds"]:
                    a["holds"].remove(tid)
                if not a["holds"] and a["phase"] != "gone":
                    a["phase"] = "idle"
            _recompute_blocked(tasks)

        elif kind == "claim":
            board, key, prio = body.get("board"), body.get("key"), body.get("priority", "low")
            by = who or body.get("agent") or body.get("by") or ""
            if isinstance(key, str) and key:
                drop_claim(keyed_seq.pop((board, key), None))
            if (rep := body.get("replaces")) is not None:
                drop_claim(rep if type(rep) is int else claim_id_seq.get(str(rep)))
            if not body.get("withdrawn") and ("body" not in body or body.get("body") is not None):
                raw_h = body.get("head") or body.get("claim") or body.get("body") or body.get("value") or ""
                active_claims[seq] = {"key": key or "", "kind": body.get("kind", "finding"), "priority": prio, "by": by, "seq": seq, "head": head_line(raw_h)}
                if isinstance(key, str) and key:
                    keyed_seq[(board, key)] = seq
                if isinstance(body.get("id"), str) and body["id"]:
                    claim_id_seq[body["id"]] = seq
                if prio in ("standing", "high"):
                    for n, a in agents.items():
                        if a["phase"] != "gone" and n != by:
                            p_state[n].add(seq)

        elif kind == "msg":
            to = body.get("to")
            if isinstance(body.get("id"), str) and body["id"]:
                msg_id_seq[body["id"]] = seq
            recips: list[str] = []
            if isinstance(to, str) and to:
                if to == "all" or to.startswith("#"):
                    recips = [n for n, a in agents.items() if a["phase"] != "gone" and n != who]
                elif to.startswith("tz://") and "/task/" in to:
                    t = tasks.get(_tid(to))
                    if t and (t["holder"] or t["agent"]):
                        recips = [t["holder"] or t["agent"]]
                else:
                    ag(to)
                    recips = [to]
            for r in recips:
                p_inbox[r].add(seq)
            msg_recips[seq] = recips

        elif kind in ("msg.cancel", "msg.read"):
            mseq = body.get("seq") if type(body.get("seq")) is int else msg_id_seq.get(str(body.get("id", "")))
            if type(mseq) is int:
                if kind == "msg.cancel":
                    for r in msg_recips.get(mseq, ()):
                        p_inbox.get(r, set()).discard(mseq)
                elif (who or body.get("agent")) in p_inbox:
                    p_inbox[who or body.get("agent")].discard(mseq)

        elif kind == "call":
            caller = who or body.get("agent")
            if isinstance(caller, str) and caller:
                a = ag(caller)
                if ev_ts is not None:
                    a["last_ts"] = ev_ts
                if isinstance(body.get("seat"), str) and body["seat"]:
                    a["seat"] = body["seat"]
                    seat_to_agent[body["seat"]] = caller
                if a["phase"] == "gone" and not a.get("closed"):
                    a["phase"] = "working" if a["holds"] else "idle"
                ss, sm = _extract_cursor(body, "told_state", ("state_receipt", "state_mark", "state_cursor"))
                isq, im = _extract_cursor(body, "told_inbox", ("inbox_receipt", "inbox_mark", "inbox_cursor"))
                if ss:
                    p_state[caller].difference_update(ss)
                    a["sm"] = max(a["sm"], max(ss))
                if sm is not None:
                    a["sm"] = max(a["sm"], sm)
                    p_state[caller] = {s for s in p_state[caller] if s > a["sm"]}
                if isq:
                    p_inbox[caller].difference_update(isq)
                    a["im"] = max(a["im"], max(isq))
                if im is not None:
                    a["im"] = max(a["im"], im)
                    p_inbox[caller] = {s for s in p_inbox[caller] if s > a["im"]}

        elif kind == "usage":
            name = who or body.get("agent")
            if isinstance(name, str) and name:
                a = ag(name)
                tok = body.get("tokens")
                a["tokens"] += int(tok) if tok is not None else sum(int(body.get(k) or 0) for k in ("input", "cache_read", "cache_write", "output"))
                if (ctx := int(body.get("ctx_window") or 0)) > 0:
                    a["ctx_window"] = ctx

    ref_ts = float(now) if now is not None else (last_ts if (closed and last_ts is not None) else max(time.time(), last_ts or 0.0))

    def task_idle(t: dict[str, Any]) -> int | None:
        h = t["holder"] or t["agent"]
        cands = [x for x in (t.get("updated_ts"), agents.get(h, {}).get("last_ts") if h else None) if x is not None]
        return int(round(max(0.0, ref_ts - max(cands)))) if cands else None

    def agent_idle(a: dict[str, Any]) -> int | None:
        return int(round(max(0.0, ref_ts - a["last_ts"]))) if a.get("last_ts") is not None else None

    return {
        "fleet": fleet,
        "seq": last_seq,
        "tasks": [
            {"id": t["id"], "key": t["key"], "agent": t["holder"] or t["agent"], "status": t["status"], "idle_s": task_idle(t), "needs": t["needs"] + t["needs_any"], "writes": t["writes"], "head": t["head"]}
            for t in tasks.values()
            if t["status"] in OPEN_STATUSES
        ],
        "agents": [
            {"name": a["name"], "phase": a["phase"], "idle_s": (idl := agent_idle(a)), "quiet": bool(idl is not None and idl > QUIET_AFTER_S), "holds": list(a["holds"]), "inbox_unread": len(p_inbox[a["name"]]), "behind": len(p_state[a["name"]]), "tokens": a["tokens"], "ctx_window": a["ctx_window"]}
            for a in sorted(agents.values(), key=lambda x: x["name"])
            if a["phase"] != "gone" or a["holds"]
        ],
        "standing_claims": [
            {"key": c["key"], "kind": c["kind"], "by": c["by"], "seq": c["seq"], "head": c["head"]}
            for c in sorted(active_claims.values(), key=lambda x: (x["key"], x["seq"]))
            if c["priority"] == "standing" and c["key"]
        ],
        "collisions": _collisions(tasks),
    }


def _from_fleet(fleet: Any) -> dict[str, Any]:
    task_map, open_tasks = {}, []
    for t in (fleet.tasks(all=False) if hasattr(fleet, "tasks") else ()):
        if isinstance(t, dict) and t.get("status", "ready") in OPEN_STATUSES:
            tid = _tid(t.get("id") or t.get("address") or "")
            row = {"id": tid, "key": t.get("key") or "", "agent": t.get("holder") or t.get("agent") or "", "holder": t.get("holder"), "status": t.get("status", "ready"), "idle_s": t.get("idle_s"), "needs": [_tid(x) for x in (t.get("needs") or [])], "writes": list(t.get("writes") or []), "head": head_line(t.get("head") or t.get("objective") or "")}
            task_map[tid] = row
            open_tasks.append({k: row[k] for k in ("id", "key", "agent", "status", "idle_s", "needs", "writes", "head")})
    live_agents = []
    for a in (fleet.agents() if hasattr(fleet, "agents") else ()):
        if not isinstance(a, dict):
            continue
        holds = list(a.get("holds") or []) if not isinstance(a.get("holds"), int) else ([str(a["holds"])] if a["holds"] else [])
        if a.get("phase") == "gone" and not holds:
            continue
        raw_idle = a.get("idle_s") if a.get("idle_s") is not None else a.get("idle")
        idl = int(round(float(raw_idle))) if isinstance(raw_idle, (int, float)) else None
        live_agents.append({"name": a.get("name") or a.get("agent") or "", "phase": a.get("phase") or "idle", "idle_s": idl, "quiet": bool(idl is not None and idl > QUIET_AFTER_S), "holds": holds, "inbox_unread": int(a.get("inbox_unread") or 0), "behind": int(a.get("behind") or 0), "tokens": int(a.get("tokens") or 0), "ctx_window": int(a.get("ctx_window") or 0)})
    raw_claims = fleet.find(kind="claim", limit=200) if hasattr(fleet, "find") else ()
    standing = [
        {"key": c["key"], "kind": c.get("kind") or "finding", "by": c.get("by") or c.get("agent") or "", "seq": int(c.get("seq") or 0), "head": head_line(c.get("head") or "")}
        for c in raw_claims
        if isinstance(c, dict) and c.get("priority") == "standing" and c.get("key")
    ]
    return {"fleet": getattr(fleet, "name", "") or "", "seq": getattr(fleet, "seq", 0) if isinstance(getattr(fleet, "seq", 0), int) else 0, "tasks": open_tasks, "agents": live_agents, "standing_claims": standing, "collisions": _collisions(task_map)}


def build_board(log_path_or_fleet: str | os.PathLike[str] | Any, *, now: float | None = None) -> dict[str, Any]:
    """Build board dict from a `log.jsonl` path, fleet directory, or live `Fleet`."""
    if isinstance(log_path_or_fleet, (str, os.PathLike)):
        p = os.fspath(log_path_or_fleet)
        return _fold_log(os.path.join(p, "log.jsonl") if os.path.isdir(p) else p, now=now)
    lp = getattr(getattr(log_path_or_fleet, "log", None), "path", None) or getattr(log_path_or_fleet, "log_path", None)
    return _fold_log(lp, now=now) if (isinstance(lp, str) and os.path.isfile(lp)) else _from_fleet(log_path_or_fleet)


def _cell(val: Any) -> str:
    from ..ui.text import clean_line

    return clean_line(str(val if val is not None else "").replace("|", "/")) or "-"


def _clist(items: list[str], limit: int = 2) -> str:
    if not items:
        return "-"
    head = ",".join(_cell(x) for x in items[:limit])
    return head if len(items) <= limit else f"{head}(+{len(items) - limit})"


def _fmt_row(cells: list[str], trim: tuple[int, ...] = ()) -> str:
    cols = [_cell(c) for c in cells]
    line = "| " + " | ".join(cols) + " |"
    if len(line) <= MAX_ROW_LEN:
        return line
    for i in list(trim) + [j for j in range(len(cols)) if j not in trim]:
        excess = len(line) - MAX_ROW_LEN
        if excess <= 0:
            break
        cur = cols[i]
        can = len(cur) - min(4, len(cur))
        if can <= 0:
            continue
        keep = len(cur) - min(can, excess)
        cols[i] = (cur[: keep - 3].rstrip() + "...") if keep >= 4 else cur[:keep]
        line = "| " + " | ".join(cols) + " |"
    return line if len(line) <= MAX_ROW_LEN else line[: MAX_ROW_LEN - 4].rstrip() + "...|"


def _table(title: str, headers: list[str], rows: list[list[str]], empty: str, trim: tuple[int, ...]) -> str:
    if not rows:
        return f"### {title}\n{empty}"
    lines = [f"### {title}", _fmt_row(headers), "| " + " | ".join("---" for _ in headers) + " |"]
    lines.extend(_fmt_row(r, trim) for r in rows)
    return "\n".join(lines)


def render_board_markdown(data: dict[str, Any]) -> str:
    """Render compact markdown tables (`<200` chars per row) for tasks, agents, standing claims, and collisions."""
    sections = [
        _table(
            "Tasks",
            ["id", "key", "agent", "status", "idle", "needs", "writes", "head"],
            [[t.get("id"), t.get("key"), t.get("agent"), t.get("status"), _fmt_idle(t.get("idle_s")), _clist(list(t.get("needs") or [])), _clist(list(t.get("writes") or [])), t.get("head")] for t in (data.get("tasks") or ())],
            "_No active or blocked tasks._",
            (7, 6, 5, 1),
        ),
        _table(
            "Agents",
            ["name", "phase", "idle", "holds", "inbox_unread", "behind", "tokens", "ctx_window"],
            [[a.get("name"), a.get("phase"), _fmt_idle(a.get("idle_s")), _clist(list(a.get("holds") or []), 3), a.get("inbox_unread", 0), a.get("behind", 0), a.get("tokens", 0), a.get("ctx_window", 0)] for a in (data.get("agents") or ())],
            "_No attached agents._",
            (3, 0),
        ),
        _table(
            "Standing Claims",
            ["key", "kind", "by", "seq", "head"],
            [[c.get("key"), c.get("kind"), c.get("by"), c.get("seq", 0), c.get("head")] for c in (data.get("standing_claims") or ())],
            "_No active keyed standing claims._",
            (4, 0),
        ),
    ]
    if cols := data.get("collisions"):
        sections.append(
            _table(
                "Write Collisions",
                ["tasks", "agents", "scopes"],
                [[",".join(c.get("tasks") or ()), ",".join(c.get("agents") or ()), _clist(list(c.get("scopes") or ()), 3)] for c in cols],
                "",
                (2, 1, 0),
            )
        )
    return "\n\n".join(sections) + "\n"


def render_now_block(data: dict[str, Any]) -> str:
    """Render compact summary + tables suitable for embedding inside `NOW.md` / `README.md` markers."""
    header = (
        f"**Fleet `{_cell(data.get('fleet') or 'fleet')}`** · seq `{data.get('seq', 0)}` · "
        f"tasks `{len(data.get('tasks') or ())}` · agents `{len(data.get('agents') or ())}` · "
        f"standing `{len(data.get('standing_claims') or ())}` · collisions `{len(data.get('collisions') or ())}`"
    )
    if len(header) > MAX_ROW_LEN:
        header = header[: MAX_ROW_LEN - 3] + "..."
    return f"{header}\n\n{render_board_markdown(data)}"


def update_board_markers(
    file_path: str,
    block: str,
    *,
    start_marker: str = START_MARKER,
    end_marker: str = END_MARKER,
    append_if_missing: bool = True,
) -> str:
    """Atomically replace bounded marker content in `file_path` via temp file + `fsync` + `os.replace`."""
    abs_path = os.path.abspath(file_path)
    parent = os.path.dirname(abs_path) or "."
    os.makedirs(parent, exist_ok=True)
    replacement = f"{start_marker}\n{block.rstrip()}\n{end_marker}"

    if os.path.exists(abs_path):
        with open(abs_path, "r", encoding="utf-8") as f:
            existing = f.read()
        s_i, e_i = existing.find(start_marker), existing.find(end_marker)
        if s_i != -1 or e_i != -1:
            if s_i == -1 or e_i == -1 or e_i < s_i:
                raise ValueError(f"{abs_path}: malformed board markers")
            updated = existing[:s_i] + replacement + existing[e_i + len(end_marker) :]
        elif append_if_missing:
            sep = "" if (not existing or existing.endswith("\n\n")) else ("\n" if existing.endswith("\n") else "\n\n")
            updated = existing + sep + replacement + "\n"
        else:
            raise ValueError(f"{abs_path}: missing markers")
    else:
        if not append_if_missing:
            raise FileNotFoundError(abs_path)
        updated = replacement + "\n"

    tmp = os.path.join(parent, f".tz-board.{os.getpid()}.{time.monotonic_ns()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o644)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(updated)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, abs_path)
    return abs_path


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(prog="tz-board", description="Render live fleet board from log.jsonl")
    p.add_argument("log_path")
    p.add_argument("--json", action="store_true", dest="as_json")
    p.add_argument("--now", action="store_true")
    p.add_argument("--update", metavar="FILE")
    args = p.parse_args(argv)
    data = build_board(args.log_path)
    if args.as_json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    out = render_now_block(data) if (args.now or args.update) else render_board_markdown(data)
    update_board_markers(args.update, out) if args.update else sys.stdout.write(out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
