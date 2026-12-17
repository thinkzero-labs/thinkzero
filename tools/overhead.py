#!/usr/bin/env python3.12
"""Measure what tz adds to one normal agent session, offline, and recount a real fleet log.

    python3.12 tools/overhead.py                      # run the scripted session, print a table
    python3.12 tools/overhead.py --json out.json      # also save the numbers
    python3.12 tools/overhead.py --baseline out.json  # print a before/after table
    python3.12 tools/overhead.py --leases             # same session with the old always-claim hook
    python3.12 tools/overhead.py --real-log [PATH]    # recount a live log.jsonl, read only

The session runs the real CLI and the real hook command (`python -m tz hook --fleet F`, as `tz init` writes it)
against a throwaway fleet under /tmp/lean. Nothing touches your fleets. Stdlib only, no network, no model.
"""

from __future__ import annotations

import argparse
import collections
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

SRC = str(Path(__file__).resolve().parent.parent / "src")
PY = sys.executable
STEER_TEXT = "Use JSON for the export, not CSV."
NEWS = {"direction": "STEER", "handoff": "HANDOFF"}

# Loaded into every tz process of the session through PYTHONPATH. It logs file opens and socket connects
# that fall under the sandbox, one line each, so the harness can count them without touching tz.
SITECUSTOMIZE = r'''
import os, sys
_t = os.environ.get("TZ_OVH_TRACE")
if _t:
    _root = os.path.realpath(os.environ["TZ_OVH_ROOT"])
    _skip = (os.path.realpath(_t), os.path.realpath(os.environ["TZ_OVH_INSTR"]))
    _fd = os.open(_t, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    _argv = " ".join(getattr(sys, "orig_argv", sys.argv))
    _role = "daemon" if " -m tz up" in _argv else "client"
    _step = os.environ.get("TZ_OVH_STEP", "?")
    _W = os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_APPEND | os.O_TRUNC

    def _emit(kind, detail):
        os.write(_fd, f"{os.getpid()}\t{_role}\t{_step}\t{kind}\t{detail}\n".encode())

    def _audit(event, args):
        try:
            if event == "open":
                path, mode, flags = args
                if not isinstance(path, (str, bytes, os.PathLike)):
                    return
                p = os.path.realpath(os.fsdecode(path))
                if p.startswith(_skip) or not p.startswith(_root):
                    return
                write = bool(flags & _W) if isinstance(flags, int) else any(c in str(mode) for c in "wax+")
                _emit("write" if write else "read", p[len(_root):])
            elif event == "socket.connect":
                addr = args[1]
                if isinstance(addr, (str, bytes)) and os.path.realpath(os.fsdecode(addr)).startswith(_root):
                    _emit("rpc", os.fsdecode(addr)[-24:])
        except Exception:
            pass

    sys.addaudithook(_audit)
'''


class Sandbox:
    def __init__(self, leases: bool) -> None:
        base = Path("/tmp/lean")
        base.mkdir(exist_ok=True)
        self.root = Path(tempfile.mkdtemp(prefix="ovh-", dir=base)).resolve()
        self.fleet = f"ovh{os.getpid()}"
        self.home = self.root / "home"
        self.repo = self.root / "repo"
        self.instr = self.root / "instr"
        self.trace = self.root / "trace.tsv"
        self.leases = leases
        self.instr.mkdir()
        (self.instr / "sitecustomize.py").write_text(SITECUSTOMIZE)
        self.repo.mkdir()
        (self.root / "tmp").mkdir()  # the hook keeps its marker and seen files here; without it they land in /tmp, uncounted
        subprocess.run(["git", "-C", str(self.repo), "init", "-q"], check=True)
        for i in range(10):
            (self.repo / f"mod{i}.py").write_text(f"def f{i}():\n    return {i}\n")
        subprocess.run(["git", "-C", str(self.repo), "add", "-A"], check=True)
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", "-C", str(self.repo), "commit", "-qm", "init"], check=True)
        self.step = "setup"

    def env(self, agent: str = "alice") -> dict[str, str]:
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE")) and k != "PYTHONPATH"}
        env = keep | {
            "PYTHONPATH": os.pathsep.join([str(self.instr), SRC]), "TZ_HOME": str(self.home), "TZ_FLEET": self.fleet,
            "TZ_AGENT": agent, "TZ_TELEMETRY": "0", "TZ_SEAT_FILE": str(self.root / f"seat-{agent}.json"),
            "TMPDIR": str(self.root / "tmp"), "TZ_OVH_TRACE": str(self.trace), "TZ_OVH_ROOT": str(self.root),
            "TZ_OVH_INSTR": str(self.instr), "TZ_OVH_STEP": self.step,
        }
        if self.leases:
            env["TZ_HOOK_LEASES"] = "1"
        return env

    def stop(self) -> None:
        """Stop the throwaway daemon by pid, then drop the sandbox."""
        pid_file = self.home / self.fleet / "stand.pid"
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, 15)
            for _ in range(50):
                time.sleep(0.05)
                try:
                    os.kill(pid, 0)
                except OSError:
                    break
        except (OSError, ValueError):
            pass
        shutil.rmtree(self.root, ignore_errors=True)


def log_records(box: Sandbox) -> list[dict[str, Any]]:
    path = box.home / box.fleet / "log.jsonl"
    try:
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    except OSError:
        return []


def trace_rows(box: Sandbox) -> list[list[str]]:
    try:
        return [x.split("\t") for x in box.trace.read_text().splitlines()]
    except OSError:
        return []


def run_session(leases: bool = False) -> dict[str, Any]:
    """One scripted session. Returns per-step rows and totals."""
    box = Sandbox(leases)
    steps: list[dict[str, Any]] = []
    steer_seen_at: int | None = None
    edits_after_steer = 0
    state = {"steered": False, "edit": 0}
    hook_cmd = [PY, "-P", "-m", "tz", "hook", "--fleet", box.fleet]
    sid = "sess-alice"

    def go(label: str, cmd: list[str], agent: str = "alice", stdin: str | None = None, kind: str = "cli") -> tuple[str, int]:
        box.step = label
        before_n, before_t = len(log_records(box)), len(trace_rows(box))
        t0 = time.perf_counter()
        p = subprocess.run(cmd, cwd=box.repo, env=box.env(agent), input=stdin, capture_output=True, text=True, timeout=60)
        wall = time.perf_counter() - t0
        recs = log_records(box)[before_n:]
        rows = trace_rows(box)[before_t:]
        ctx = p.stdout + p.stderr
        if kind == "hook":  # the agent sees the additionalContext string, not the JSON wrapper
            try:
                ctx = json.loads(p.stdout)["hookSpecificOutput"]["additionalContext"] if p.stdout.strip() else ""
            except (ValueError, KeyError):
                ctx = p.stdout
        kinds = collections.Counter(r["kind"] for r in recs)
        client = [r for r in rows if len(r) > 3 and r[1] == "client"]
        daemon = [r for r in rows if len(r) > 3 and r[1] == "daemon"]
        steps.append({
            "step": label, "agent": agent, "kind": kind, "rc": p.returncode, "wall_s": round(wall, 3),
            "records": dict(kinds), "records_total": len(recs),
            "rpcs": sum(1 for r in client if r[3] == "rpc"),
            "reads": sum(1 for r in client if r[3] == "read"), "writes": sum(1 for r in client if r[3] == "write"),
            "daemon_reads": sum(1 for r in daemon if r[3] == "read"), "daemon_writes": sum(1 for r in daemon if r[3] == "write"),
            "ctx_chars": len(ctx), "ctx": ctx, "captain": agent != "alice",
        })
        return ctx, p.returncode

    def payload(event: str, tool: str, rel: str | None = None, command: str | None = None) -> str:
        tin: dict[str, Any] = {"file_path": str(box.repo / rel)} if rel else {"command": command}
        return json.dumps({"hook_event_name": event, "tool_name": tool, "session_id": sid, "cwd": str(box.repo), "tool_input": tin})

    def hook(label: str, event: str, tool: str, rel: str | None = None, command: str | None = None) -> str:
        nonlocal steer_seen_at, edits_after_steer
        ctx, _ = go(label, hook_cmd, stdin=payload(event, tool, rel, command), kind="hook")
        if state["steered"] and steer_seen_at is None and STEER_TEXT in ctx:
            steer_seen_at = state["edit"]
        return ctx

    try:
        # session start: join the fleet through the daemon, then read the brief
        go("start: tz init", [PY, "-P", "-m", "tz", "init", "--fleet", box.fleet], kind="setup")
        steps.pop()  # init is machine setup, done once per repo, not per session
        go("start: tz me", [PY, "-m", "tz", "me", "model=m", "plan=export"])
        go("start: tz brief", [PY, "-m", "tz", "brief"])
        for i in range(10):
            state["edit"] = i + 1
            if i in (2, 5, 8):  # three reads
                hook(f"read {i // 3 + 1} pre", "PreToolUse", "Read", f"mod{i}.py")
                hook(f"read {i // 3 + 1} post", "PostToolUse", "Read", f"mod{i}.py")
            if i in (1, 4, 6, 7, 9):  # five ordinary shell calls
                hook(f"bash {i}", "PreToolUse", "Bash", command="python -m pytest -q")
            if state["steered"] and steer_seen_at is None:
                edits_after_steer += 1  # this edit starts after the steer and the agent has not seen it
            hook(f"edit {i + 1} pre", "PreToolUse", "Edit", f"mod{i}.py")
            with (box.repo / f"mod{i}.py").open("a") as f:
                f.write(f"# edit {i}\n")
            hook(f"edit {i + 1} post", "PostToolUse", "Edit", f"mod{i}.py")
            if i == 4:  # a captain changes direction mid-session
                go("captain: tz steer", [PY, "-m", "tz", "steer", STEER_TEXT], agent="lead")
                state["steered"] = True
        go("end: tz handoff", [PY, "-m", "tz", "handoff", "Finish the JSON export", "--made", "mod9.py"])
        go("end: tz done", [PY, "-m", "tz", "done", "export finished"])
        go("end: tz leave", [PY, "-m", "tz", "leave"])
        log = log_records(box)
        kinds_all = collections.Counter(r["kind"] for r in log)
        return {"steps": steps, "steer_seen_at_edit": steer_seen_at, "edits_after_steer_unseen": edits_after_steer,
                "log_records": len(log), "log_kinds": dict(kinds_all), "log_bytes": (box.home / box.fleet / "log.jsonl").stat().st_size,
                "leases": leases}
    finally:
        box.stop()


def totals(run: dict[str, Any]) -> dict[str, Any]:
    agent = [s for s in run["steps"] if not s["captain"]]
    allsteps = run["steps"]
    kinds: collections.Counter[str] = collections.Counter()
    for s in allsteps:
        kinds.update(s["records"])
    ctx = sum(s["ctx_chars"] for s in agent)
    hooks = [s for s in agent if s["kind"] == "hook"]
    return {
        "rpcs": sum(s["rpcs"] for s in allsteps), "records": sum(s["records_total"] for s in allsteps),
        "records_by_kind": dict(kinds), "reads": sum(s["reads"] for s in allsteps), "writes": sum(s["writes"] for s in allsteps),
        "daemon_writes": sum(s["daemon_writes"] for s in allsteps),
        "ctx_chars": ctx, "ctx_tokens": round(ctx / 4), "wall_s": round(sum(s["wall_s"] for s in allsteps), 2),
        "hook_calls": len(hooks), "hook_rpcs": sum(s["rpcs"] for s in hooks), "hook_records": sum(s["records_total"] for s in hooks),
        "hook_ctx_chars": sum(s["ctx_chars"] for s in hooks), "hook_wall_s": round(sum(s["wall_s"] for s in hooks), 2),
        "hook_reads": sum(s["reads"] for s in hooks), "hook_writes": sum(s["writes"] for s in hooks),
        "steer_ctx_chars": sum(s["ctx_chars"] for s in hooks if STEER_TEXT in s["ctx"]),
        "steer_seen_at_edit": run["steer_seen_at_edit"], "edits_after_steer_unseen": run["edits_after_steer_unseen"],
    }


ROWS = [("rpcs", "RPCs to the daemon"), ("records", "log records written"), ("reads", "files opened to read"),
        ("writes", "files opened to write"), ("ctx_chars", "chars into agent context"), ("ctx_tokens", "tokens (chars/4)"),
        ("wall_s", "wall time, s"), ("hook_calls", "hook calls"), ("hook_rpcs", "  RPCs from hooks"), ("hook_records", "  records from hooks"),
        ("hook_ctx_chars", "  chars from hooks"), ("hook_wall_s", "  wall time of hooks, s"),
        ("steer_ctx_chars", "chars that carried the steer to the agent"), ("edits_after_steer_unseen", "edits after the steer, before the agent saw it")]


def print_table(now: dict[str, Any], before: dict[str, Any] | None = None, out=sys.stdout) -> None:
    if before:
        out.write(f"{'per session':<48}{'before':>9}{'after':>9}\n")
        for key, label in ROWS:
            out.write(f"{label:<48}{before[key]!s:>9}{now[key]!s:>9}\n")
        kinds = sorted(set(before["records_by_kind"]) | set(now["records_by_kind"]))
        out.write("records by kind\n")
        for k in kinds:
            out.write(f"  {k:<46}{before['records_by_kind'].get(k, 0):>9}{now['records_by_kind'].get(k, 0):>9}\n")
        out.write(f"steer reached the agent at edit: before {before['steer_seen_at_edit']}, after {now['steer_seen_at_edit']}\n")
    else:
        out.write(f"{'per session':<48}{'value':>9}\n")
        for key, label in ROWS:
            out.write(f"{label:<48}{now[key]!s:>9}\n")
        out.write("records by kind\n")
        for k, n in sorted(now["records_by_kind"].items(), key=lambda kv: -kv[1]):
            out.write(f"  {k:<46}{n:>9}\n")
        out.write(f"steer reached the agent at edit: {now['steer_seen_at_edit']}\n")


# ---- recount a real log. Own code, read only. ----

READ_ONLY = frozenset(("find", "read", "recv", "agents", "tasks", "resources", "wait"))


def _scopes_meet(a: str, b: str) -> bool:
    a, b = a.rstrip("/"), b.rstrip("/")
    return a == b or a.startswith(b + "/") or b.startswith(a + "/")


def recount(path: str) -> dict[str, Any]:
    kinds: collections.Counter[str] = collections.Counter()
    tools: collections.Counter[str] = collections.Counter()
    empty_by: collections.Counter[str] = collections.Counter()
    seats: set[str] = set()
    msgs: list[tuple[int, str]] = []
    top_receipt: dict[str, list[tuple[int, int]]] = collections.defaultdict(list)  # agent -> [(call seq, highest inbox seq told)]
    refused: collections.Counter[str] = collections.Counter()
    # leases: id -> [scope, holder, start_t, end_t]; legacy claim/<seat>/<path> keyed the same way
    open_l: dict[str, list[Any]] = {}
    spans: list[list[Any]] = []
    legacy_open: dict[str, list[Any]] = {}
    ex_refusals = ex_acquires = legacy_claims = 0
    first = last = None
    n = 0

    def secs(t: str) -> float:
        import datetime
        return datetime.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()

    with open(path, "rb") as f:  # read only
        for line in f:
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            n += 1
            kind, b, seq, ag = ev.get("kind"), ev.get("body") or {}, ev.get("seq", 0), ev.get("agent")
            kinds[kind] += 1
            first = first or ev.get("t")
            last = ev.get("t")
            if kind == "seat.join":
                seats.add(str(b.get("agent")))
            elif kind == "call":
                tl = str(b.get("tool"))
                tools[tl] += 1
                told_i = b.get("told_inbox") or []
                if not (b.get("told_state") or told_i):
                    empty_by[tl] += 1
                top = max([b.get("inbox_receipt") or 0] + [x[1] for x in told_i if isinstance(x, list) and len(x) > 1 and isinstance(x[1], int)])
                if top:
                    top_receipt[str(ag)].append((seq, top))
            elif kind == "msg":
                if b.get("target_kind") == "agent":
                    msgs.append((seq, str(b.get("target"))))
            elif kind == "refused":
                refused[str(b.get("reason"))[:40]] += 1
            elif kind == "resource.tx":
                op, t = b.get("op"), secs(ev["t"])
                if op == "acquire":
                    ex_acquires += b.get("mode") == "exclusive"
                    open_l[b["id"]] = [str(b.get("scope")), str(b.get("holder") or ag), t, t + (b.get("ttl_ms") or 0) / 1000]
                    spans.append(open_l[b["id"]])
                elif op == "renew":
                    for i in [b.get("id"), *(b.get("also") or [])]:
                        if i in open_l:
                            open_l[i][3] = max(open_l[i][3], b.get("expires_ms", 0) / 1000)
                elif op == "release" and b.get("id") in open_l:
                    open_l[b["id"]][3] = min(open_l[b["id"]][3], t)
            elif kind == "claim":
                key = b.get("key") or ""
                if key.startswith("claim/"):
                    legacy_claims += 1
                    seat, _, scope = key[6:].partition("/")
                    t = secs(ev["t"])
                    if b.get("body") is None:
                        if key in legacy_open:
                            legacy_open.pop(key)[3] = t
                    else:
                        legacy_open[key] = [scope, seat, t, t + 3600]  # a legacy claim has no ttl: allow an hour unless withdrawn
                        spans.append(legacy_open[key])
    # a refused exclusive grant is a refused record naming the lease, not the wake limit
    ex_refusals = sum(v for k, v in refused.items() if "exclusive" in k or "holds" in k)
    spans.sort(key=lambda s: s[2])
    overlapped = 0
    live: list[list[Any]] = []
    for s in spans:
        live = [x for x in live if x[3] > s[2]]
        if any(x[1] != s[1] and _scopes_meet(x[0], s[0]) for x in live):
            overlapped += 1
        live.append(s)
    mutating = sum(v for k, v in tools.items() if k not in READ_ONLY)
    ro_total = sum(v for k, v in tools.items() if k in READ_ONLY)
    ro_empty = sum(v for k, v in empty_by.items() if k in READ_ONLY)
    unread = 0
    import bisect
    marks = {a: ([x[0] for x in v], [max(y[1] for y in v[: i + 1]) for i in range(len(v))]) for a, v in top_receipt.items()}
    for seq, target in msgs:
        seqs, highs = marks.get(target, ([], []))
        i = bisect.bisect_right(seqs, seq)  # calls after the mail arrived
        if not (i < len(seqs) and highs[-1] >= seq):
            unread += 1
    return {
        "events": n, "from": first, "to": last, "seats": len(seats), "kinds": dict(kinds.most_common()),
        "call_share_pct": round(100 * kinds["call"] / n, 1), "read_only_calls": ro_total, "read_only_empty": ro_empty,
        "read_only_empty_pct": round(100 * ro_empty / max(1, ro_total), 1),
        "lease_records": kinds["resource.tx"] + legacy_claims, "lease_spans": len(spans), "lease_spans_overlapped": overlapped,
        "lease_overlap_pct": round(100 * overlapped / max(1, len(spans)), 1), "exclusive_acquires": ex_acquires,
        "exclusive_refusals": ex_refusals, "mutating_calls_with_receipt": mutating,
        "direct_mail": len(msgs), "direct_mail_unread": unread, "direct_mail_unread_pct": round(100 * unread / max(1, len(msgs)), 1),
        "refused": sum(refused.values()), "wake_limit_refusals": refused.get("wake limit (50) reached", 0),
        "wake_limit_pct": round(100 * refused.get("wake limit (50) reached", 0) / max(1, sum(refused.values())), 1),
    }


def default_log() -> str:
    return os.path.expanduser("~/.local/state/thinkzero/fleets/tz/log.jsonl")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--json", help="write the numbers here")
    ap.add_argument("--baseline", help="a file written by --json; print before and after")
    ap.add_argument("--leases", action="store_true", help="run with the old always-claim hook (TZ_HOOK_LEASES=1)")
    ap.add_argument("--steps", action="store_true", help="print every step")
    ap.add_argument("--real-log", nargs="?", const=default_log(), help="recount a live log.jsonl, read only")
    args = ap.parse_args(argv)
    if args.real_log:
        print(json.dumps(recount(args.real_log), indent=1))
        return 0
    t0 = time.perf_counter()
    run = run_session(leases=args.leases)
    now = totals(run)
    if args.steps:
        for s in run["steps"]:
            print(f"{s['step']:<22}{'(captain)' if s['captain'] else '':<10} rpc={s['rpcs']} rec={s['records_total']} r/w={s['reads']}/{s['writes']} ctx={s['ctx_chars']} {s['wall_s']}s {s['records']}")
    before = json.loads(Path(args.baseline).read_text()) if args.baseline else None
    print_table(now, before)
    if args.json:
        Path(args.json).write_text(json.dumps(now, indent=1))
    print(f"(took {time.perf_counter() - t0:.1f}s)", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
