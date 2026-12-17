"""Private prototype: `tz steer`, `tz handoff` and the short brief.

    human ── tz steer "text" ──► steer/now      ┐
    agent ── tz handoff "next" ► handoff/<seat> ┼─► log ─► .tz/brief.md in every workspace of the fleet
    anyone ─ tz brief ──────────────────────────┘        (a plain file, no socket, no daemon to read)

Both verbs are `tz put` underneath. The view is folded from the log, so each line keeps its author
and its order. Nothing here is in `core/`.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import time
from typing import Any, Callable, Iterable

STEER_KEY = "steer/now"
HANDOFF_PREFIX = "handoff/"
MIRROR_DIR = ".tz"
MAX_FILE = 64 * 1024 * 1024


# ---- pure: fold the log into one view ----

def _record(ev: dict[str, Any], load: Callable[[Any], Any]) -> dict[str, Any] | None:
    body = load(ev["body"].get("body"))
    if isinstance(body, str):
        try:
            body = json.loads(body)
        except ValueError:
            body = {"text": body, "next": body}  # a plain `tz put steer/now "..."` still counts
    if not isinstance(body, dict):
        return None
    return body | {"key": ev["body"]["key"], "seq": int(ev["seq"]), "t": ev.get("t"), "by": str(ev.get("agent") or "?")}


def fold(events: Iterable[dict[str, Any]], load: Callable[[Any], Any] = lambda b: b) -> dict[str, Any]:
    """Latest direction, live handoffs by key, and which handoff decisions a later steer answered."""
    direction, handoffs, answered = None, {}, {}
    for ev in events:
        body = ev.get("body")
        if ev.get("kind") != "claim" or not isinstance(body, dict) or body.get("board") is not None:
            continue
        key = body.get("key")
        if not isinstance(key, str) or not (key == STEER_KEY or key.startswith(HANDOFF_PREFIX)):
            continue
        if body.get("body") is None:  # withdrawn
            handoffs.pop(key, None)
            direction = None if key == STEER_KEY else direction
            continue
        rec = _record(ev, load)
        if rec is None:
            continue
        if key == STEER_KEY:
            direction = rec
            target = handoffs.get(rec.get("answers"))
            if target and rec["seq"] > target["seq"] and target.get("decider") in (None, "", rec["by"]):
                answered[target["key"]] = rec
        else:
            handoffs[key] = rec
            answered.pop(key, None)  # a new handoff asks again
    return {"direction": direction, "handoffs": handoffs, "answered": answered}


def build(events: list[dict[str, Any]], *, fleet: str, here: str, roots: dict[str, str],
          sha_of: Callable[[str], str | None], load: Callable[[Any], Any] = lambda b: b) -> dict[str, Any]:
    """The view one workspace sees. `sha_of(abs_path)` returns the file's SHA-256, or None if it cannot be read."""
    state = fold(events, load)
    direction, shown, needs = state["direction"], [], []

    def files(items: Any) -> list[dict[str, Any]]:
        out = []
        for item in items if isinstance(items, list) else []:
            root = item.get("root") or roots.get(here)
            base = next((p for p, n in roots.items() if n == root), None)
            now = sha_of(os.path.join(base, item["path"])) if base else None
            state = "same" if now is not None and now == item.get("sha256") else "changed" if now is not None else "missing" if base == here else "elsewhere"
            out.append({"path": item["path"], "root": root, "sha256": item.get("sha256"), "state": state})
        return out

    for key, h in sorted(state["handoffs"].items(), key=lambda kv: -kv[1]["seq"]):
        decision = state["answered"].get(key)
        waiting = bool(h.get("ask")) and decision is None
        superseded = bool(direction and direction["seq"] > h["seq"] and direction is not decision)
        row = {"key": key, "from": h["by"], "seq": h["seq"], "t": h.get("t"), "workspace": h.get("workspace"),
               "next": h.get("next"), "left": h.get("left") or [], "ask": h.get("ask"), "decider": h.get("decider"),
               "decision": decision and {"text": decision.get("text"), "by": decision["by"], "seq": decision["seq"]},
               "waiting": waiting, "superseded": superseded,
               "outputs": files(h.get("outputs")), "inputs": files(h.get("inputs"))}
        shown.append(row)
        if waiting:
            needs.append({"key": key, "from": h["by"], "ask": h["ask"], "decider": h.get("decider"), "seq": h["seq"], "t": h.get("t")})
    return {"v": 1, "fleet": fleet, "seq": int(events[-1]["seq"]) if events else 0, "workspace": roots.get(here) or os.path.basename(here),
            "direction": direction and {k: direction.get(k) for k in ("text", "by", "seq", "t", "answers")},
            "needs_you": needs, "handoffs": shown, "now": _now(direction, shown, needs)}


def _now(direction: dict | None, handoffs: list[dict], needs: list[dict]) -> str:
    """One line: what a fresh agent does first."""
    latest = handoffs[0] if handoffs else None
    if needs:
        who = needs[0]["decider"] or "the human"
        return f"Stop. {who} has not decided: {needs[0]['ask']} Do not guess. Do only work that does not depend on it."
    if direction and (latest is None or latest["superseded"]):
        return f"Follow the direction from {direction['by']}: {direction['text']}" + (" It is newer than the handoff." if latest else "")
    if latest:
        changed = [f["path"] for f in latest["inputs"] + latest["outputs"] if f["state"] in ("changed", "missing")]
        return (f"Files changed since the handoff ({', '.join(changed)}). Check them, then: {latest['next']}" if changed
                else f"Continue the handoff from {latest['from']}: {latest['next']}")
    return "No direction and no handoff yet."


def _ago(t: str | None, now: float | None) -> str:
    if now is None:  # a file is read later: give the time, not "2m ago"
        return str(t)[:16].replace("T", " ") + " UTC"
    try:
        from datetime import datetime
        s = now - datetime.fromisoformat(str(t).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return "?"
    for unit, n in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= n:
            return f"{int(s // n)}{unit} ago"
    return "just now"


def render(view: dict[str, Any], now: float | None = None) -> str:
    """The brief as text. Same words on the terminal and in .tz/brief.md. With no `now`, times are absolute."""
    out = [f"# Brief: {view['fleet']} at seq {view['seq']}", "", f"Now: {view['now']}"]
    if view["needs_you"]:
        out += ["", "## Needs you"]
        for n in view["needs_you"]:
            out += [f"- {n['from']} asks{' ' + n['decider'] if n['decider'] else ''}: {n['ask']} ({_ago(n['t'], now)})",
                    f"  Answer: tz steer --answer {n['key']} \"your decision\""]
    if d := view["direction"]:
        out += ["", "## Direction", f"{d['by']}, {_ago(d['t'], now)} (seq {d['seq']}): {d['text']}"]
    for h in view["handoffs"][:3]:
        where = f" in {h['workspace']}" if h["workspace"] and h["workspace"] != view["workspace"] else ""
        out += ["", "## Handoff", f"From {h['from']}{where}, {_ago(h['t'], now)} (seq {h['seq']})."]
        if h["superseded"]:
            out.append("Written before the direction above. Where they differ, the direction wins.")
        out.append(f"Next: {h['next']}")
        out += [f"Left: {item}" for item in h["left"]]
        if h["decision"]:
            out.append(f"Decided by {h['decision']['by']} (seq {h['decision']['seq']}): {h['decision']['text']}")
        elif h["ask"]:
            out.append(f"Blocked on: {h['ask']}")
        for label, items in (("Made", h["outputs"]), ("Used", h["inputs"])):
            if items:
                out.append(f"{label}: " + ", ".join(
                    f"{f['path']} ({f['state']}{' in ' + f['root'] if f['state'] == 'elsewhere' else ''})" for f in items))
    if len(view["handoffs"]) > 3:
        out.append(f"\n{len(view['handoffs']) - 3} older handoffs: tz get handoff/")
    return "\n".join(out) + "\n"


# ---- files, registry, mirror ----

def file_sha(path: str) -> str | None:
    try:
        if os.path.getsize(path) > MAX_FILE:
            return None
        with open(path, "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return None


def workspace_root(cwd: str | None = None) -> str:
    here = os.path.realpath(cwd or os.getcwd())
    try:
        top = subprocess.run(["git", "-C", here, "rev-parse", "--show-toplevel"], capture_output=True, text=True, timeout=10)
        if top.returncode == 0 and top.stdout.strip():
            return os.path.realpath(top.stdout.strip())
    except (OSError, subprocess.TimeoutExpired):
        pass
    return here


def _atomic(path: str, text: str) -> None:
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _registry(folder: str) -> str:
    return os.path.join(folder, "workspaces.json")


def roots_of(folder: str) -> dict[str, str]:
    try:
        with open(_registry(folder), encoding="utf-8") as f:
            data = json.load(f)
        return {p: n for p, n in data.items() if isinstance(p, str) and isinstance(n, str)}
    except (OSError, ValueError):
        return {}


def register(folder: str, root: str) -> dict[str, str]:
    """Remember that this workspace reads this fleet. A second folder with the same name gets a suffix."""
    roots = roots_of(folder)
    if root not in roots:
        os.makedirs(folder, exist_ok=True, mode=0o700)  # `tz brief` already keeps its read cursor here
        name, taken, n = os.path.basename(root) or "workspace", set(roots.values()), 2
        while name in taken:
            name, n = f"{os.path.basename(root)}-{n}", n + 1
        roots[root] = name
        _atomic(_registry(folder), json.dumps(roots, indent=1, sort_keys=True))
    return roots


def _loader(folder: str) -> Callable[[Any], Any]:
    from ..core.values import is_ref

    def load(body: Any) -> Any:
        if not is_ref(body):
            return body
        try:
            with open(os.path.join(folder, "values", body["sha"]), "rb") as f:
                return json.loads(f.read().decode("utf-8"))
        except (OSError, ValueError, KeyError):
            return body.get("head")
    return load


def view_for(fleet: str, home: str | None, root: str) -> dict[str, Any]:
    from ..core.log import read_log
    from ..daemon.paths import fleet_dir, fleet_log_path

    folder, log_path = fleet_dir(fleet, home), fleet_log_path(fleet, home)
    events = read_log(log_path)[0] if os.path.isfile(log_path) else []
    return build(events, fleet=fleet, here=root, roots=register(folder, root), sha_of=file_sha, load=_loader(folder))


def write_mirrors(fleet: str, home: str | None, here: str) -> dict[str, Any]:
    """Rewrite .tz/brief.md and .tz/brief.json in every workspace of the fleet. Returns this workspace's view."""
    from ..daemon.paths import fleet_dir

    mine = view_for(fleet, home, here)
    for root in roots_of(fleet_dir(fleet, home)):
        if not os.path.isdir(root):
            continue
        view = mine if root == here else view_for(fleet, home, root)
        try:
            os.makedirs(os.path.join(root, MIRROR_DIR), exist_ok=True)
            if not os.path.exists(ignore := os.path.join(root, MIRROR_DIR, ".gitignore")):
                _atomic(ignore, "*\n")
            _atomic(os.path.join(root, MIRROR_DIR, "brief.md"), render(view))
            _atomic(os.path.join(root, MIRROR_DIR, "brief.json"), json.dumps(view, indent=1, sort_keys=True) + "\n")
        except OSError:
            continue  # a read-only or vanished workspace does not block the others
    return mine


# ---- verbs ----

def _put(fleet: str | None, home: str | None, key: str, body: dict[str, Any], **kw: Any) -> int:
    from .verbs import run_put

    return run_put(fleet, home, key, json.dumps(body, ensure_ascii=False, sort_keys=True), about=[], hint=False, out=io.StringIO(), **kw)


def _refs(paths: list[str] | None, roots: dict[str, str]) -> list[dict[str, str]]:
    """Pin files by SHA-256. A file may live in any workspace of the fleet, so a handoff can cross repositories."""
    out = []
    for raw in paths or []:
        full = os.path.realpath(raw)
        root = max((r for r in roots if full.startswith(r + os.sep)), key=len, default=None)
        if root is None or (sha := file_sha(full)) is None:
            raise ValueError(f"{raw} is not a readable file in a workspace of this fleet")
        out.append({"root": roots[root], "path": os.path.relpath(full, root), "sha256": sha})
    return out


def _context(fleet: str | None, home: str | None) -> tuple[str, str, dict[str, str], str]:
    from ..daemon.autostart import resolve_repo_fleet
    from ..daemon.paths import fleet_dir
    from .verbs import _held_agent

    name, _ = resolve_repo_fleet(fleet=fleet)
    root = workspace_root()
    os.makedirs(fleet_dir(name, home), exist_ok=True, mode=0o700)
    return name, root, register(fleet_dir(name, home), root), _held_agent(name, home)


def run_steer(fleet: str | None, home: str | None, text: str, *, answer: str | None = None, out=None) -> int:
    """`tz steer`: the direction every seat reads first. `--answer KEY` settles the decision a handoff asked for."""
    import sys

    w = out or sys.stdout
    name, root, _roots, _me = _context(fleet, home)
    if answer and not answer.startswith(HANDOFF_PREFIX):
        answer = HANDOFF_PREFIX + answer
    if answer and answer not in fold_now(name, home)["handoffs"]:
        from .output import fail
        return fail("steer", f"no handoff is stored at {answer}", "tz brief")
    code = _put(fleet, home, STEER_KEY, {"v": 1, "text": text, "answers": answer}, kind="decision", priority="high")
    if code:
        return code
    view = write_mirrors(name, home, root)
    w.write(f"ok steer seq={view['direction']['seq']}. Every seat reads it in tz brief and in {MIRROR_DIR}/brief.md\n")
    if view["needs_you"]:
        w.write(f"still open: {view['needs_you'][0]['ask']} Answer: tz steer --answer {view['needs_you'][0]['key']} \"...\"\n")
    return 0


def run_handoff(fleet: str | None, home: str | None, nxt: str, *, left: list[str] | None = None, ask: str | None = None,
                decider: str | None = None, made: list[str] | None = None, used: list[str] | None = None, out=None) -> int:
    """`tz handoff`: stop here so another seat, on any harness, can start. Pins the files it names by SHA-256."""
    import sys

    from .output import fail

    w = out or sys.stdout
    name, root, roots, me = _context(fleet, home)
    try:
        body = {"v": 1, "next": nxt, "left": left or [], "ask": ask, "decider": decider, "workspace": roots[root],
                "outputs": _refs(made, roots), "inputs": _refs(used, roots),
                "epoch": (fold_now(name, home)["direction"] or {}).get("seq", 0)}
    except ValueError as err:
        return fail("handoff", err, "tz handoff -h")
    code = _put(fleet, home, HANDOFF_PREFIX + me, body)
    if code:
        return code
    view = write_mirrors(name, home, root)
    w.write(f"ok handoff {HANDOFF_PREFIX}{me} seq={view['handoffs'][0]['seq']}. The next seat starts from tz brief or {MIRROR_DIR}/brief.md\n")
    if ask:
        w.write(f"waiting on {decider or 'the human'}: tz steer --answer {HANDOFF_PREFIX}{me} \"...\"\n")
    return 0


def fold_now(fleet: str, home: str | None) -> dict[str, Any]:
    from ..core.log import read_log
    from ..daemon.paths import fleet_dir, fleet_log_path

    log_path = fleet_log_path(fleet, home)
    return fold(read_log(log_path)[0] if os.path.isfile(log_path) else [], _loader(fleet_dir(fleet, home)))


def brief_text(fleet: str, home: str | None) -> str:
    """The short section `tz brief` prints first. Empty when the fleet has no direction and no handoff."""
    view = write_mirrors(fleet, home, workspace_root())
    return render(view, now=time.time()) if view["direction"] or view["handoffs"] else ""
