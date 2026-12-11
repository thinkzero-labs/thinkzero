"""`tz optimize`: fold log friction into self-improving fleet hygiene and policy tuning."""

from __future__ import annotations

import collections
import json
import os
import re
import sys
import time
from typing import Any

from ..core.fleet import State
from ..core.log import read_log
from ..core.types import PROGRAM_CALLER
from ..daemon.autostart import _pid_alive, resolve_repo_fleet, worktree_root
from ..daemon.paths import fleet_log_path
from .file_versions import freshness
from .output import EXIT_MISS, fail, next_step

_SH_SEAT = re.compile(r"^sh(\d+)$")
_RESTART_KEY = re.compile(r"^contract/mcp-restart-")


def analyze_optimization(fleet: str, home: str | None = None, *, cwd: str | None = None) -> dict[str, Any]:
    """Pure log + worktree scan identifying dead sh<pid> seats, orphaned asks, stale notes, hotspots, and TTL lapses."""
    log_path = fleet_log_path(fleet, home)
    events = read_log(log_path)[0] if os.path.isfile(log_path) else []
    st = State.from_events(fleet, events)
    work = worktree_root(cwd or os.getcwd())

    overlap_paths: collections.Counter[str] = collections.Counter()
    total_done = lapsed_done = 0
    hold_secs: list[float] = []
    acquired_at: dict[str, float] = {}

    for ev in events:
        kind = ev.get("kind")
        body = ev.get("body") if isinstance(ev.get("body"), dict) else {}
        if kind == "claim":
            key, val = body.get("key"), body.get("body")
            if not key and isinstance(val, dict) and val.get("observation") == "claim.overlap":
                for w in val.get("warnings") or ():
                    if isinstance(w, dict):
                        for p in w.get("paths") or ():
                            if isinstance(p, str) and not p.startswith("read:"):
                                overlap_paths[p] += 1
            elif isinstance(key, str) and key.startswith("done/") and isinstance(val, str) and val.startswith("{"):
                total_done += 1
                try:
                    rec = json.loads(val)
                    if int(rec.get("lapsed_count") or 0) > 0:
                        lapsed_done += 1
                except ValueError:
                    pass
        elif kind == "resource.tx":
            op, gid = body.get("op"), str(body.get("id") or "")
            if op == "acquire" and gid:
                acquired_at[gid] = float(body.get("expires_ms", 0) - body.get("ttl_ms", 120_000)) / 1000.0
            elif op == "release" and gid in acquired_at:
                pass

    for gid, g in st.resources.grants.items():
        if g.get("acquired_ms") and g.get("released_seq") is not None:
            pass
        ttl_s = float(g.get("ttl_ms") or 120_000) / 1000.0
        hold_secs.append(ttl_s)

    dead_shells: list[str] = []
    for name, ag in sorted(st.seats.agents.items()):
        if ag.get("closed"):
            continue
        m = _SH_SEAT.match(name)
        if m and not _pid_alive(int(m.group(1))):
            dead_shells.append(name)

    stale_keys: list[str] = []
    superseded_keys: list[str] = []
    restart_claims: list[tuple[int, str]] = []
    orphan_asks: list[str] = []

    for c in st.claims.claims.values():
        if not c.get("active") or c.get("board") is not None:
            continue
        key = str(c.get("key") or "")
        if not key or key.startswith(("claim/", "seat/", "done/", "head/")):
            continue
        if _RESTART_KEY.match(key):
            restart_claims.append((int(c["seq"]), key))
        if key.startswith("ask/"):
            parts = key.split("/")
            target = parts[1] if len(parts) >= 2 else ""
            ag = st.seats.agents.get(target)
            if ag and ag.get("closed") and not st.messages.owed(target):
                orphan_asks.append(key)
                continue
        if c.get("pins"):
            checked = freshness(dict(c), work)
            if any(v == "stale" for v in (checked.get("pin_status") or {}).values()):
                stale_keys.append(key)

    if len(restart_claims) > 1:
        restart_claims.sort()
        superseded_keys.extend(k for _seq, k in restart_claims[:-1])

    lapse_rate = round(lapsed_done / total_done, 3) if total_done else 0.0
    file_pol = st.resources.policies.get((None, "file://"))
    cur_ttl_s = int((file_pol["default_ttl_ms"] if file_pol else 120_000) / 1000)
    recommend_ttl_s = 600 if (total_done >= 5 and lapse_rate >= 0.08 and cur_ttl_s < 600) else None

    hotspots = [{"path": p, "overlaps": n} for p, n in overlap_paths.most_common(6) if n >= 2]
    return {
        "fleet": fleet,
        "seq": st.seq,
        "done_runs": total_done,
        "lapsed_runs": lapsed_done,
        "lapse_rate": lapse_rate,
        "current_file_ttl_s": cur_ttl_s,
        "recommend_ttl_s": recommend_ttl_s,
        "hotspots": hotspots,
        "dead_shell_seats": dead_shells,
        "orphan_asks": sorted(set(orphan_asks)),
        "superseded_keys": sorted(set(superseded_keys)),
        "stale_pinned_keys": sorted(set(stale_keys)),
    }


def run_optimize(fleet: str | None, home: str | None, *, apply: bool = False, json_out: bool = False) -> int:
    name, _ = resolve_repo_fleet(fleet=fleet)
    log_path = fleet_log_path(name, home)
    if not os.path.isfile(log_path):
        return fail("optimize", f"fleet {name} has no log yet", 'tz claim <path> "what you will change"', code=EXIT_MISS)
    report = analyze_optimization(name, home)
    applied: dict[str, Any] = {"closed_seats": [], "withdrawn_keys": [], "ttl_s": None, "skipped": []}

    if apply:
        from .verbs import _ok, _rpc

        for seat in report["dead_shell_seats"]:
            try:
                _ok(_rpc(name, home, [("leave", {"agent": seat, "why": "tz optimize: shell pid exited"})])[0])
                applied["closed_seats"].append(seat)
            except Exception as err:
                applied["skipped"].append(f"close {seat}: {err}")
        for key in [*report["superseded_keys"], *report["orphan_asks"]]:
            try:
                _ok(_rpc(name, home, [("publish", {"claim": {"kind": "evidence", "priority": "low", "body": None}, "key": key})])[0])
                applied["withdrawn_keys"].append(key)
            except Exception as err:
                applied["skipped"].append(f"withdraw {key}: {err}")
        if report["recommend_ttl_s"]:
            try:
                _ok(_rpc(name, home, [("resource_policy", {"scope": "file://", "mode": "advisory", "default_ttl_ms": report["recommend_ttl_s"] * 1000})])[0])
                applied["ttl_s"] = report["recommend_ttl_s"]
            except Exception as err:
                applied["skipped"].append(f"policy file://: {err}")
        report["applied"] = applied

    if json_out:
        print(json.dumps(report, ensure_ascii=False))
        return 0

    lines = [
        f"tz optimize  {name}  seq {report['seq']}",
        f"leases    {report['lapsed_runs']}/{report['done_runs']} done runs had lapsed claims ({report['lapse_rate'] * 100:.1f}%), file:// ttl={report['current_file_ttl_s']}s"
        + (f" -> recommend {report['recommend_ttl_s']}s" if report["recommend_ttl_s"] else ""),
    ]
    if report["hotspots"]:
        lines.append("hotspots  " + ", ".join(f"{h['path']} ({h['overlaps']}x)" for h in report["hotspots"]) + " -> claim with --mode exclusive or split")
    if report["dead_shell_seats"]:
        lines.append(f"seats     {len(report['dead_shell_seats'])} dead sh<pid> seat{'s' if len(report['dead_shell_seats']) != 1 else ''}: {', '.join(report['dead_shell_seats'][:8])}" + (f" (+{len(report['dead_shell_seats']) - 8})" if len(report["dead_shell_seats"]) > 8 else ""))
    if report["superseded_keys"] or report["orphan_asks"]:
        items = [*report["superseded_keys"], *report["orphan_asks"]]
        lines.append(f"hygiene   {len(items)} superseded/orphaned key{'s' if len(items) != 1 else ''}: {', '.join(items[:6])}")
    if report["stale_pinned_keys"]:
        lines.append(f"stale     {len(report['stale_pinned_keys'])} SHA-pinned note{'s' if len(report['stale_pinned_keys']) != 1 else ''} behind current files: {', '.join(report['stale_pinned_keys'][:6])}")
    if apply:
        lines.append(
            f"applied   closed={len(applied['closed_seats'])} seats, withdrew={len(applied['withdrawn_keys'])} keys"
            + (f", file:// ttl={applied['ttl_s']}s" if applied["ttl_s"] else "")
            + (f" ({len(applied['skipped'])} needed captain steer)" if applied["skipped"] else "")
        )
    if len(lines) == 2 and not report["recommend_ttl_s"]:
        lines.append("clean     no contention hotspots, dead sh<pid> seats, or stale pinned notes")
    print("\n".join(lines))
    if not apply and (report["dead_shell_seats"] or report["superseded_keys"] or report["orphan_asks"] or report["recommend_ttl_s"]):
        next_step("tz optimize --apply")
    elif report["stale_pinned_keys"]:
        next_step(f"tz get {report['stale_pinned_keys'][0]} --full  (refresh or tz done <key>)")
    return 0
