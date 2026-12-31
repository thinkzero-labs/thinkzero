"""Errors, exit codes and the next-step lines the CLI prints."""

from __future__ import annotations

import contextlib
import io
import os
import shlex
import sys
import time
from typing import Any, TextIO

EXIT_OK = 0
EXIT_MISS = 1  # nothing found, or a wait timed out
EXIT_ERR = 2  # refused or failed
EXIT_OVERLAP = 3  # the claim landed, but another seat holds the same file


_KIND_RULES = (
    ("rule/", "decision", "standing"),
    ("contract/", "evidence", "high"),
    ("dead-end/", "evidence", "low"),
    ("frontier/", "evidence", "low"),
    ("ask/", "question", "high"),
    ("done/", "evidence", "low"),
)  # key prefix, kind, priority. Here, not in verbs, so building the help does not load every verb


def tz_command() -> str:
    """How to call this tz from a shell: `tz` when that is on PATH, else the one that is running now."""
    import shutil

    if shutil.which("tz"):
        return "tz"
    me = os.path.abspath(sys.argv[0] or "")
    return shlex.quote(me) if os.path.basename(me) == "tz" and os.access(me, os.X_OK) else f"{shlex.quote(sys.executable)} -m tz"


def fail(verb: str, reason: object, hint: str = "tz doctor", out: TextIO | None = None, code: int = EXIT_ERR) -> int:
    """Print `tz <verb>: <reason>. Try: <command>` on one line and return `code`."""
    text = " ".join(str(reason).split()).rstrip(".") or "failed"
    sys.stdout.flush()
    print(f"tz {verb}: {text}. Try: {hint}", file=out or sys.stderr)
    return code


def warn_new_fleet(verb: str, fleet: str | None, home: str | None) -> None:
    """A named fleet with no state yet is most often a typo, so say so before it is made."""
    from ..core.types import valid_name
    from ..daemon.paths import fleet_dir

    name = fleet or os.environ.get("TZ_FLEET")
    if name and valid_name(name) and not os.path.isdir(fleet_dir(name, home)):
        print(f"tz {verb}: fleet {name!r} is new, so no other agent is on it. Try: tz doctor", file=sys.stderr)


def ago(seconds: object) -> str:
    """`14s`, `3m`, `2h`, `4d`."""
    try:
        sec = max(0, int(float(seconds)))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return "?"
    for size, unit in ((86_400, "d"), (3_600, "h"), (60, "m")):
        if sec >= size:
            return f"{sec // size}{unit}"
    return f"{sec}s"


SEAT_CAP = 120  # a seat of an invited machine is <name>.<machine>, and a cut name in a command reaches nobody


def _clean(value: object, cap: int = 60) -> str:
    """Another seat wrote this, so keep it to one printable line."""
    from ..ui.text import clean_line

    return clean_line(value, cap)


def held_for(item: dict[str, Any], now: float) -> str:
    """`, held 2m, lapses in 8m` from a row's since_t and until_t, each left out if missing."""
    since, until = item.get("since_t"), item.get("until_t")
    return (f", held {ago(now - float(since))}" if isinstance(since, (int, float)) else "") + (f", lapses in {ago(float(until) - now)}" if isinstance(until, (int, float)) else "")


def overlap_line(item: dict[str, Any], now: float | None = None) -> str:
    """One sentence: who, which file, since when, until when, how long ago it acted, and the next command."""
    seat = _clean(item.get("seat"), SEAT_CAP) or "?"
    paths = [_clean(p, 120) for p in (item.get("paths") or []) if isinstance(p, str)][:4] or ["?"]
    when = item.get("updated_t")
    t = now or time.time()
    age = ago(t - float(when)) + " ago" if isinstance(when, (int, float)) else "recently"
    age += held_for(item, t)  # after the age: the Pi extension reads up to ", held "
    intent = f" ({_clean(item.get('intent'))})" if item.get("intent") else ""
    where = f" in {_clean(item.get('root'), 120)}" if item.get("elsewhere") and item.get("root") else ""
    path = paths[0]
    paths = ["the whole repo" if p == "." else p for p in paths]
    ask = shlex.quote(f"are you done with {paths[0]}?")
    if isinstance(item.get("sibling"), str):  # another editor under this same seat: asking yourself answers nothing
        from ..ui.text import clean_controls

        raw_sib = item["sibling"]
        disp_sib = clean_controls(raw_sib)
        raw_paths = [p for p in (item.get("paths") or []) if isinstance(p, str)]
        raw_within = item["within"] if isinstance(item.get("within"), str) else None
        disp_within = clean_controls(raw_within) if raw_within is not None else ""
        raw_target = raw_within if raw_within is not None else (raw_paths[0] if raw_paths else "")
        env = f"TZ_HOLDER={shlex.quote(disp_sib)}" if disp_sib else "TZ_HOLDER unset"
        what = f"holds {'the whole repo' if raw_within == '.' else 'the folder ' + disp_within} over" if raw_within is not None else "is editing"
        safe_cmd = raw_sib == disp_sib and bool(raw_target) and raw_target == clean_controls(raw_target)
        tail = (
            f". Finish there, or free it: {f'TZ_HOLDER={shlex.quote(raw_sib)}' if raw_sib else 'env -u TZ_HOLDER'} tz done {shlex.quote(raw_target)}"
            if safe_cmd
            else ". Finish there."
        )
        return f"overlap: your other editor ({env}) {what} {', '.join(paths)}{where}{intent}, active {age}{tail}"
    if isinstance(item.get("within"), str):  # name the folder, or the holder looks like it edits a file it never opened
        folder = "the whole repo" if item["within"] == "." else f"the folder {_clean(item['within'], 120).rstrip('/')}/"
        return f"overlap: {seat} holds {folder}{where}{intent}, which covers {', '.join(paths)}. Active {age}. Wait: tz wait {shlex.quote(path)}  Ask: tz ask {shlex.quote(seat)} {ask}"
    return f"overlap: {seat} is editing {', '.join(paths)}{where}{intent}, active {age}. Wait: tz wait {shlex.quote(path)}  Ask: tz ask {shlex.quote(seat)} {ask}"


def apart_line(items: list[dict[str, Any]]) -> str:
    """Other seats have the same file in their own copies: other worktrees here, or other machines. Their edits do not reach
    this copy, so the seat carries on. A seat of an invited machine reads no `tz ask` and cannot close one, so its note says
    `tz send`, which it does get, and what it said about the claim is left out: those are another person's words. One line for another machine's seat, one for every other copy."""
    lines = []
    for item in [i for i in items if i.get("machine")][:3]:
        seat, what = _clean(item.get("seat"), SEAT_CAP) or "?", ", ".join(_clean(p, 120) for p in ([item["within"]] if item.get("within") else item.get("paths") or [])[:4])
        what = "the whole repo" if what == "." else what
        lines.append(f"note: {seat} on machine {_clean(item['machine'], 40)} also has {what}. Across machines a claim never stops you. "
                     f"Same change as yours? tz send {shlex.quote(seat)} \"...\" (the answer shows in your next tz brief)")
    if copies := [i for i in items if not i.get("machine")]:
        who = []
        for item in copies[:3]:
            what = ", ".join(_clean(p, 120) for p in ([item["within"]] if item.get("within") else item.get("paths") or [])[:4])
            what = "the whole repo" if what == "." else what
            intent = f" ({_clean(item.get('intent'))})" if item.get("intent") else ""
            who.append(f"{_clean(item.get('seat'), 40) or '?'} has {what} in {_clean(os.path.basename(str(item.get('root') or '').rstrip('/')), 60) or 'another folder'}{intent}")
        more = f" (+{len(copies) - 3} more)" if len(copies) > 3 else ""
        said = "That is another copy" if len(copies) == 1 else "Those are other copies"
        lines.append(f"note: {'; '.join(who)}{more}. {said}, so carry on. tz says so when the branches will not merge. Same change as yours? tz ask {shlex.quote(str(_clean(copies[0].get('seat'), SEAT_CAP) or '?'))}")
    return "\n".join(lines)


def drift_line(item: dict[str, Any], git: bool = True) -> str:
    """The warning that a claimed file changed. `git` is False outside a repo, where `git diff` has nothing to say."""
    path = _clean(item.get("path"), 120) or "?"
    intent = f" ({_clean(item.get('intent'))})" if item.get("intent") else ""
    check = f" Check: git diff {shlex.quote(path)}" if git else ""
    if item.get("own"):  # the seat's own claim ran out, so the change may be its own edit or someone else's
        return f"drift: {path} changed since you claimed it{intent}, and that claim lapsed.{check}".rstrip()
    return f"drift: {path} changed since {_clean(item.get('seat'), 40) or '?'} claimed it{intent}.{check}".rstrip()


def merged_pipe() -> bool:
    """stderr is the same pipe or file as stdout (`tz find x 2>&1 | jq`), not a terminal: a line on stderr lands in the output."""
    try:
        out, err = os.fstat(sys.stdout.fileno()), os.fstat(sys.stderr.fileno())
        return (out.st_dev, out.st_ino) == (err.st_dev, err.st_ino) and not sys.stdout.isatty()
    except (OSError, ValueError, AttributeError):
        return False


def next_step(command: str) -> None:
    """The next command, on stderr so pipes stay clean."""
    sys.stdout.flush()
    print(f"next: {command}", file=sys.stderr, flush=True)


def _door_fleet(command: object, fallback: str) -> tuple[str, str]:
    """The `--fleet` a hook or relay command names, else the fleet it resolves from its cwd."""
    parts = shlex.split(command) if isinstance(command, str) else [str(p) for p in command] if isinstance(command, list) else []
    if "--fleet" in parts[:-1]:
        return parts[parts.index("--fleet") + 1], "--fleet"
    return fallback, "from the repo"


def init_plan(directory: str, fleet: str | None, home: str | None) -> list[str]:
    """What `tz init` would write here, without writing it."""
    import copy

    from ..hooks import install as ih
    from ..daemon.lifecycle import daemon_status
    from ..daemon.autostart import resolve_repo_fleet, wired_fleet

    named = bool(fleet or os.environ.get("TZ_FLEET") or wired_fleet(directory))
    name = resolve_repo_fleet(directory, fleet=fleet)[0]
    abs_home = os.path.abspath(os.path.expanduser(home)) if home else None
    hook_cmd = ih._hook_command(name, abs_home)
    typed = __import__("tz.cli.prompts", fromlist=["choice"]).choice(name, abs_home).get("on") is True
    plan: list[str] = []
    if named and not os.path.exists(os.path.join(directory, "fleet_program.py")) and not daemon_status(name, home=abs_home).get("running"):
        plan.append("make fleet_program.py")
    def relay(d: dict[str, Any]) -> None:
        ih.set_tz_server(d, ih._mcp_server_spec(name if named else None, abs_home))

    use_cursor = ih.wants_cursor(directory, ih.inspect_environment())
    for rel, build in (
        (".mcp.json", relay),
        *([(ih.CURSOR_MCP, relay)] if use_cursor else []),
        (".claude/settings.local.json", lambda d: d.__setitem__("hooks", ih.claude_hooks(d["hooks"] if isinstance(d.get("hooks"), dict) else {}, hook_cmd, prompts=typed))),
        (".claude-plugin/plugin.json", None),
    ):
        path = os.path.join(directory, rel)
        try:
            have = ih._load_json_dict(path)
        except (OSError, ValueError):
            plan.append(f"refuse {rel} (not a JSON object)")
            continue
        want = ih._plugin_manifest(name if named else None, hook_cmd, abs_home) if build is None else copy.deepcopy(have)
        if build is not None:
            build(want)
        if want != have:
            plan.append(f"{'change' if os.path.exists(path) else 'make'} {rel}")
    if (shipped := ih.shipped_skill_path()) is not None:
        spath = os.path.join(directory, ih.SKILL_REL)
        if not os.path.exists(spath):
            plan.append(f"make {ih.SKILL_REL}")
        elif ih._is_tz_skill(spath) and os.path.realpath(spath) != shipped:
            try:
                with open(spath, "rb") as a, open(shipped, "rb") as b:
                    if a.read() != b.read():
                        plan.append(f"change {ih.SKILL_REL}")
            except OSError:
                pass
    spec = ih._mcp_server_spec(name if named else None, abs_home)
    try:
        extra = ih.harness_files(directory, ih.inspect_environment(), spec, hook_cmd, fleet=name if named else None, home=abs_home, prompts=typed)
    except (OSError, ValueError):
        extra = {}
        plan.append(f"refuse {ih.CODEX_HOOKS} (not a JSON object)")
    for rel, text in extra.items():
        try:
            with open(os.path.join(directory, rel), encoding="utf-8") as fh:
                if fh.read() != text:
                    plan.append(f"change {rel}")
        except (OSError, ValueError):
            plan.append(f"make {rel}")
    if use_cursor:
        crule = os.path.join(directory, ih.CURSOR_RULE)
        if not os.path.exists(crule):
            plan.append(f"make {ih.CURSOR_RULE}")
        elif ih._is_tz_cursor_rule(crule):
            try:
                with open(crule, encoding="utf-8") as fh:
                    if fh.read() != ih.CURSOR_RULE_BODY:
                        plan.append(f"change {ih.CURSOR_RULE}")
            except OSError:
                pass
    return plan


DEAD_AFTER_S = 7 * 86_400.0  # a fleet folder is dead when its repo is gone or moved and nothing wrote to it for a week


def dead_fleets(home: str | None = None, *, min_age: float = DEAD_AFTER_S) -> list[tuple[str, str, str]]:
    """`(name, folder, repo path)` of auto fleets whose repo is no longer at its path. Named fleets are never listed.

    Any call from a moved repo rewrites its path (`follow_move`), so this lists a moved repo only when nothing
    ran in it since the move. That is why the caller only moves these folders aside. A path whose parent folder is missing (a disk that is not mounted) is left alone.
    """
    from ..daemon.paths import default_home
    from ..daemon.lifecycle import daemon_status
    from ..daemon.autostart import fleet_owner

    base = os.path.abspath(home if home is not None else default_home())
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return []
    out: list[tuple[str, str, str]] = []
    for name in names:
        folder = os.path.join(base, name)
        try:
            ino, path = fleet_owner(name, home)
            if not path:
                continue
            try:
                if str(os.stat(path).st_ino) == ino:
                    continue
            except OSError:
                pass
            if not os.path.isdir(os.path.dirname(os.path.dirname(path.rstrip(os.sep))) or os.sep):
                continue  # the folder that held the repo is gone too: maybe a disk that is not mounted
            newest = max(os.stat(os.path.join(folder, f)).st_mtime for f in os.listdir(folder))
            if time.time() - newest >= min_age and not daemon_status(name, home=home).get("running"):
                out.append((name, folder, path))
        except (OSError, ValueError):
            continue
    return out


def prune_fleets(home: str | None = None, *, min_age: float = DEAD_AFTER_S, out: TextIO | None = None) -> int:
    """Move dead fleet folders to `<home>-trash/<date>-<name>`. Nothing is deleted."""
    moved = 0
    for name, folder, path in dead_fleets(home, min_age=min_age):
        trash = os.path.dirname(folder).rstrip(os.sep) + "-trash"
        dest = os.path.join(trash, f"{time.strftime('%Y-%m-%d')}-{name}")
        try:
            os.makedirs(trash, mode=0o700, exist_ok=True)
            if os.path.exists(dest):
                dest += f"-{os.getpid()}"
            os.rename(folder, dest)
            moved += 1
            print(f"moved {name} (was {path}) to {dest}\n  put it back: mv {shlex.quote(dest)} {shlex.quote(folder)}", file=out or sys.stdout)
        except OSError as err:
            print(f"warn prune {name}: {err}", file=sys.stderr)
    print(f"ok prune: {moved} dead fleet folder{'s' if moved != 1 else ''} moved", file=out or sys.stdout)
    return 0


def run_head(fleet: str | None, home: str | None, at: str | None = None, out: TextIO | None = None) -> int:
    """Print `seq:hash` for the whole log, or say whether the log still holds the history a reply's `at` stamp names."""
    from ..daemon.checks import head_at
    from ..daemon.paths import fleet_dir

    out, folder = out or sys.stdout, fleet_dir(fleet, home)
    if at is None:
        seq, head, _ = head_at(folder)
        if head is None:
            return fail("head", "no log yet", "tz claim <file> \"what you will change\"", code=EXIT_MISS)
        print(f"{seq}:{head}", file=out)
        return 0
    num, _, want = at.partition(":")
    if not (num.isdigit() and int(num) > 0 and len(want) >= 8 and all(c in "0123456789abcdef" for c in want)):
        return fail("head", f"--at takes SEQ:HASH as a reply gives it, like 42:1b267d417d1c0a55, not {at!r}", "tz head")
    seq, head, last = head_at(folder, int(num))
    if head is None:
        return fail("head", f"this log is at seq {last} and has not reached seq {seq}", "tz head", code=EXIT_MISS)
    if not head.startswith(want):
        return fail("head", f"this log has another history at seq {seq}: its hash there is {head[:len(want)]}, not {want}. The log was changed, or the stamp is from another fleet", "tz doctor")
    print(f"ok head {at} is part of this log, now at seq {last}", file=out)
    return 0


def skill_row(root: str) -> str | None:
    """How this folder's copy of the tz skill compares to the shipped skill (from wheel package data or checkout)."""
    from ..hooks.install import shipped_skill_path

    copy = os.path.join(root, ".claude", "skills", "tz", "SKILL.md")
    shipped = shipped_skill_path()
    if not shipped or not os.path.isfile(copy) or os.path.realpath(copy) == shipped:
        return None
    try:
        with open(copy, "rb") as a, open(shipped, "rb") as b:
            if a.read() == b.read():
                return "ok: .claude/skills/tz/SKILL.md matches the shipped skill"
    except OSError:
        return None
    return f"behind: .claude/skills/tz/SKILL.md differs from the shipped skill. Refresh it: cp {shlex.quote(shipped)} {shlex.quote(copy)} (or tz init)"


def open_offer(fleet: str, home: str | None, seat: str) -> str | None:
    """When the wake offer to `seat` that nobody confirmed or released was made, read from the log. None when there is none."""
    import json

    from ..daemon.paths import fleet_log_path

    since = None
    try:
        with open(fleet_log_path(fleet, home), encoding="utf-8") as f:
            for line in f:
                if '"worker.' in line and (e := json.loads(line)).get("agent") == seat and e.get("kind") in ("worker.offer", "worker.landed", "worker.release"):
                    since = e.get("t") if e["kind"] == "worker.offer" else None
    except (OSError, ValueError):
        return None
    return since


def run_doctor(fleet: str | None, home: str | None, *, cwd: str | None = None, out: TextIO | None = None, prune: bool = False) -> int:
    """Which fleet the CLI, the hook and the MCP door each use, the daemon, and what init would change."""
    import json

    from ..daemon.paths import fleet_dir
    from ..daemon.lifecycle import code_stamp, daemon_stale, daemon_status, recorded_program

    if prune:
        return prune_fleets(home, out=out)
    from ..daemon.autostart import follow_move, resolve_repo_fleet, session_seat, daemon_command, wired_fleet, worktree_root
    from .client import live_relays

    w = out or sys.stdout
    here = os.path.abspath(cwd or os.getcwd())
    root = worktree_root(here)
    try:
        cli, _ = resolve_repo_fleet(here, fleet=fleet)
    except ValueError as err:
        return fail("doctor", err, "tz doctor -f <name of letters, digits, . _ ->")
    repo, _ = resolve_repo_fleet(here, fleet=None, wired=False) if not fleet else (cli, "")
    why = "-f" if fleet else "$TZ_FLEET" if os.environ.get("TZ_FLEET") else "wired here by tz init" if cli == wired_fleet(here) else "this repo"
    rows = [("cli", cli, why)]

    def load(rel: str) -> dict[str, Any]:
        try:
            with open(os.path.join(root, rel), encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    from ..hooks.install import _is_tz_hook_entry, harness_rows, inspect_environment, wake_missing

    for door, rel in (("hook", ".claude/settings.local.json"), ("plugin", ".claude-plugin/plugin.json")):
        entries = (load(rel).get("hooks") or {}).get("PreToolUse") or []
        cmds = [h.get("command") for e in entries if _is_tz_hook_entry(e) for h in e["hooks"] if isinstance(h, dict)]
        if cmds:
            name, how = _door_fleet(cmds[0], repo)
            rows.append((door, name, f"{rel}, {how}"))
        elif door == "hook":
            rows.append((door, "", "not wired"))
    for door, rel in (("mcp", ".mcp.json"), ("cursor", ".cursor/mcp.json")):
        spec = ((load(rel).get("mcpServers") or {}).get("tz")) or {}
        if isinstance(spec, dict) and spec:
            env_fleet = (spec.get("env") or {}).get("TZ_FLEET") if isinstance(spec.get("env"), dict) else None
            name, how = (env_fleet, "env TZ_FLEET") if env_fleet else _door_fleet(spec.get("args") or [], repo)
            rows.append((door, name, f"{rel}, {how}"))
        elif door == "mcp":  # Cursor is optional: no row when it is not wired
            rows.append((door, "", "not wired"))
    for door, name, how in rows:
        print(f"{door:<8} {name or '-':<20} {how}", file=w)
    from .claude_trust import guard_rows, joined, ran, trust_note

    if (wired := next((name for door, name, _how in rows if door == "hook"), "")) and (note := trust_note(root, wired, home)):
        print(f"{'claude':<8} {note}", file=w)
    marks = ran(cli, home)
    harnesses = harness_rows(inspect_environment(), directory=root, ran=marks)
    for mark, name, detail in harnesses:
        print(f"{name:<8} {'ok: ' if mark == 'ok' else ''}{detail}", file=w)
    for name, state, detail in guard_rows({h.partition(".")[0] for h in marks} | joined(cli, home), marks, time.time()):
        print(f"{'guard':<8} {name} {state}: {detail}", file=w)
    for name, rel, fix in wake_missing(root):
        print(f"{'wake':<8} {name}: mail does not wake an idle session, because the Stop hook with --wake is missing from {rel}. Put it back: {fix}", file=w)
    status = daemon_status(cli, home=home)
    prog = recorded_program(fleet_dir(cli, home))
    try:
        from_prog = "--expect" in daemon_command(cli, home)
        down = f"down, the next tz call starts it from {prog}" if from_prog else "down, the first tz claim starts it"
    except ValueError as err:
        down = str(err).partition(" is ")[2] or str(err)
    print(f"{'daemon':<8} {'up, pid ' + str(status.get('pid')) if status.get('running') else down}", file=w)
    stamp = code_stamp()
    try:
        if status.get("running") and daemon_stale(fleet_dir(cli, home)):
            tz = tz_command()  # a bare `tz` that is not on PATH gives "command not found"
            print(f"{'':<8} it runs older code than this CLI. Restart it: {tz} stop -f {cli}, then {tz + ' up ' + shlex.quote(prog) + ' --daemon' if prog else 'run any tz call'}", file=w)
    except (OSError, ValueError):
        pass
    if old := [str(pid) for pid, joined in live_relays(cli) if stamp > joined + 1.0]:
        print(f"{'relay':<8} {len(old)} MCP relay{'s run' if len(old) != 1 else ' runs'} older code (pid {', '.join(old)}). Restart that session, or reconnect tz in its /mcp menu", file=w)
    follow_move(cli, here, home)
    if dead := dead_fleets(home):
        print(f"{'dead':<8} {len(dead)} fleet folder{'s' if len(dead) != 1 else ''} whose repo is gone or moved, quiet for a week. Move aside: tz doctor --prune", file=w)
    seat = session_seat(cli, None, home)
    print(f"{'agent':<8} {seat}", file=w)
    if since := open_offer(cli, home, seat):
        print(f"{'wake':<8} an offer to {seat} is open since {since}. If no resume is running for it, offer its mail again: tz wake-driver --release", file=w)
    from ..daemon.checks import WALL, env_report
    from .sandbox import sandbox_rows

    def allow() -> None:  # what a sandboxed shell must allow before tz can write from it
        for harness, detail in sandbox_rows(cli, home):
            print(f"{'sandbox':<8} {harness}: {detail}", file=w)

    env_rows = env_report(fleet_dir(cli, home))
    for name, good, detail in env_rows:
        print(f"{name:<8} {'ok' if good else 'FAIL'}: {detail}", file=w)
    if bad := [name for name, good, _detail in env_rows if not good]:
        if any(WALL in detail for _name, good, detail in env_rows if not good):
            allow()
        return fail("doctor", f"this machine fails {len(bad)} check{'s' if len(bad) != 1 else ''} ({', '.join(bad)}), see the FAIL lines", "fix them, then tz doctor")
    if skill := skill_row(root):
        print(f"{'skill':<8} {skill}", file=w)
    allow()
    plan = init_plan(root, fleet, home)
    print(f"{'init':<8} {'; '.join(plan) if plan else 'nothing to change'}", file=w)
    used = {name for _door, name, _how in rows if name}
    if len(used) > 1:
        odd = ", ".join(f"{door} uses {name}" for door, name, _how in rows if name and name != cli)
        return fail("doctor", f"the cli uses {cli} but the {odd}", "tz init" if not fleet else f"tz init -f {cli}")
    if any(not name for _door, name, _how in rows):
        print(f"ok: the cli uses {cli}. Some doors are not wired.", file=w)
        next_step("tz init")
    else:
        print(f"ok: every door uses {cli}.", file=w)
    return 0


_GROUPS = (
    ("Look", ("live", "fleet", "launch", "history", "agents", "world", "find", "query", "read", "doctor")),
    ("Work", ("brief", "steer", "handoff", "claim", "renew", "put", "get", "ask", "wait", "watch", "done", "sub", "send", "broadcast", "recv", "me", "wt", "leave", "close")),
)
_MORE = (  # `tz help --all`
    ("Setup", ("init", "up", "stop", "join", "invite", "thread", "board", "stats", "narrate", "prompts", "telemetry", "scratch", "host")),
    ("Tasks", ("offer", "take", "note", "finish", "tasks", "cancel", "publish", "heard", "alive", "bug", "bugs")),
    ("Plumbing", ("hook", "peek", "head", "verify", "relay", "git-hook", "link", "wake-driver")),
    ("Bench", ("gym", "bench")),
)
_INTERNAL = ("stand-serve", "link-host", "help")  # run by tz itself, or this very verb
_HIDDEN = ("status", "dogfood", "optimize", "check-agent", "audit-tasks")  # off the help, kept for scripts until a release drops them
_LIST_ONLY = {  # the verb list only: these verbs keep their full parser help on -h
    "agents": "Every seat: last act, mail, asks owed, claims held. --tree: who started whom",
    "alive": "Before a takeover: is that seat still working? Exit 0 yes, 1 no",
    "thread": "Register a cloud thread tz cannot see, so seats see its work",
    "me": "Show or set this seat's card: harness, model, plan",
    "wt": "Worktrees: sync to the latest main, retire merged ones",
    "leave": "Close your seat when you are done",
    "close": "Close another seat whose session is over",
    "narrate": "Post a plain summary of what the fleet did (status/digest)",
    "wake-driver": "Run one command per wake batch",
    "host": "Experimental: agent sessions that wake when mail comes and that you can open. start, run, open, stop",
}
_SHORT = {  # the verb list and -h
    "history": "What landed, newest first, a lane per seat. tz history <path>: what happened to it",
    "fleet": "The fleet as a page in your browser: what changed, what needs you, projects and threads. --demo to look around",
    "live": "The fleet screen, kept current. --focus for task handoffs. Keys: q quit, f filter the log, c clear it, t tree or flat, a all seats, d answer a decision, s steer",
    "status": "Is the fleet daemon up?",
    "claim": "Take a file before you edit it. Others see it",
    "brief": "The direction, the last handoff, what waits on you, then offers, mail and changes",
    "steer": "Change direction. Every seat reads it first",
    "heard": "Who was told the direction, who moved on it, who still works without it. --wait SECS",
    "handoff": "Stop here so another seat, on any harness, can start",
    "renew": "Keep your claims alive through a long run",
    "sub": "Pick the paths and keys you want news about",
    "put": "Store a fact under a key, like contract/api",
    "get": "Read what is stored under a key or about a file",
    "ask": "Ask an agent or a topic a question",
    "bug": "Report something tz got wrong, as dogfood/<you>-<n>. Whoever fixes it cites it",
    "bugs": "List open and fixed bugs, newest first",
    "wait": "Block until a key, or any key under a prefix/, changes, or a file is free. --mail: until you get mail, to wake an idle seat",
    "watch": "Get one tz mail when a PR merges, checks finish, a key is written or a time comes. No id: list yours",
    "done": "Release your files and record HEAD",
    "doctor": "Show the fleet each door uses, machine checks, and what init would change",
    "world": "Same as a bare tz: one calm screen on a terminal (--all: the long view), JSON when piped. --screen: plain fleet screen, --agent: JSON snapshot",
    "init": "Wire this repo's hook, MCP and plugin to its fleet. --remove undoes it",
    "prompts": "Save what you type to agents here, on this machine only: on, off, show, clear",
    "telemetry": "Anonymous daily usage counts, off unless you turn them on: status to see what would be sent, on, or off",
    "scratch": "A throwaway fleet home: own HOME, TMPDIR, TZ_HOME. eval its exports, or tz scratch [DIR] -- CMD",
    "up": "Start a fleet daemon by hand (claim starts one for you)",
    "stop": "Stop the fleet daemon",
    "join": "Join a fleet with a one-time code",
    "invite": "Make a one-time join code for an agent",
    "find": "Search the log. Pipe into tz read",
    "query": "Ask the log anything in SQL, read-only. No SQL shows what is in it",
    "read": "Read whole items by address, or from tz find --jsonl",
    "offer": "Offer a goal as a task: to one seat, or to any seat that takes it",
    "take": "Take the next ready task",
    "note": "Set your task status and the files you touch",
    "publish": "Store a claim with full options (put is the short form)",
    "send": "Message an agent, a role or a board",
    "broadcast": "Tell every active seat one thing, from your seat",
    "recv": "Read your unread messages",
    "cancel": "Cancel a task or message, or withdraw a claim",
    "finish": "Finish your task and release its files",
    "tasks": "List tasks",
    "board": "Print the board as markdown or JSON",
    "stats": "Lag, collisions and tokens from the log. --daily: one row per day",
    "optimize": "Fold log friction into fleet hygiene, TTL tuning and dead-seat cleanup",
    "hook": "The PreToolUse hook tz init wires in",
    "peek": "Fast urgent-update check for hooks",
    "head": "The log's seq:hash, or check the `at` stamp of a reply",
    "verify": "Check each record was signed by the seat that wrote it and is unchanged. --export: receipts, AAT, OpenTelemetry",
    "relay": "The stdio MCP door",
    "audit-tasks": "Run every audit gate on mined benchmark task bundles",
}
_EXAMPLES = """
examples:
  tz claim src/auth.py "rotate keys"           take a file before you edit it
  tz put contract/api "POST /login returns 201"  tell every agent a fact
  tz get contract/                             read what others stored
  tz done "keys rotated"                       release your files, record HEAD

A bare tz prints the banner and the fleet screen. Piped, it prints the JSON snapshot agents read.
Exit codes: 0 ok, 1 nothing found or timed out, 2 refused or failed, 3 overlap.
A refused take, note, finish, cancel or publish exits 1."""


def polish_help(parser: Any) -> Any:
    """Group `tz --help` by use, add examples, and list the key prefixes on `put -h`."""
    import argparse

    sub = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))
    helps = {a.dest: a.help or "" for a in sub._choices_actions}
    for name, sp in sub.choices.items():
        sp.description = sp.description or _SHORT.get(name) or helps.get(name)
    sub._choices_actions.clear()
    sub.metavar = "<verb>"
    sub.help = argparse.SUPPRESS
    width = max(len(n) for _g, names in (*_GROUPS, *_MORE) for n in names) + 2

    def render(groups: tuple) -> list[str]:
        out: list[str] = []
        for group, names in groups:
            out.append(f"{group.lower()}:")
            out += [f"  {n:<{width}}{_SHORT.get(n) or _LIST_ONLY.get(n) or helps.get(n, '')}" for n in names if n in sub.choices]
            out.append("")
        return out

    lines = render(_GROUPS) + ["more: tz help --all   (setup, tasks, plumbing, bench)", ""]
    everything = "\n".join(render(_GROUPS + _MORE + (("Kept for scripts", _HIDDEN),))) + _EXAMPLES
    hp = sub.choices.get("help")
    if hp is not None:
        def show(a: Any) -> int:
            if a.verb is None:
                print(everything if a.all else parser.format_help().rstrip())
                return 0
            if a.verb in sub.choices:
                sub.choices[a.verb].print_help()
                return 0
            why, near, hint = _unknown(a.verb, sub)
            return fail("help", f"no verb {a.verb}" + ("" if why == "unknown verb" else f", {why}"), hint or (f"tz help {near}" if near else "tz help --all"))

        hp.set_defaults(fn=show)
    parser.formatter_class = argparse.RawDescriptionHelpFormatter
    parser.usage = "tz [<verb>] [options]   (tz <verb> -h for one verb)"
    parser.description = "thinkzero: keep your coding agents in sync. One shared log they can all search, from any harness."
    parser.epilog = "\n".join(lines) + _EXAMPLES
    put = sub.choices.get("put")
    if put is not None:
        put.formatter_class = argparse.RawDescriptionHelpFormatter
        rules = "\n".join(f"  {p:<12} kind={k}, priority={pr}" for p, k, pr in _KIND_RULES)
        put.epilog = f"key prefixes:\n{rules}\n  other        kind=evidence, priority=low\n\nexample:\n  tz put contract/api \"POST /login returns 201\""
    return parser


def note_misuse(parser: Any, argv: list[str]) -> int | None:
    """`tz note <path> <text>` is a guess at a note on a file. `tz note` sets a task status line, so name the verb that stores one."""
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            ns, extra = parser.parse_known_args(argv)
    except SystemExit:
        return None  # a missing text or a bad option: argparse says so
    words = [str(ns.text), *(w for w in extra if not w.startswith("-"))]  # option values were taken by the parser, so they are not text
    if len(words) < 2:
        return None  # only stray options: argparse names them
    if not any(c.isspace() for c in words[0]) and ("/" in words[0] or os.path.exists(words[0])):  # a path first, then the text
        return fail("note", "tz note sets the status line of your task. It does not attach a note to a file", f"tz put <key> {shlex.quote(' '.join(words[1:]))} --about {shlex.quote(words[0])}")
    return fail("note", f"tz note takes one quoted text, not {len(words)} words", f"tz note {shlex.quote(' '.join(words))}")


def _unknown(verb: str, sub: Any) -> tuple[str, str | None, str | None]:
    """Why `verb` is not a verb, the visible verb it is closest to, and a whole hint command when one fits better."""
    import difflib

    if verb == "studio":
        return "removed in 2.1. Read the fleet in the terminal", None, "tz world --screen"
    if verb in ("who", "top", "log", "watch"):  # things people ask for that tz agents, live and history answer
        return "unknown verb", None, {"who": "tz agents", "log": "tz history"}.get(verb, "tz live")
    if verb in ("reply", "answer", "respond"):  # an agent that owes an ask types this first
        return "unknown verb. Answer with tz send, naming the message tz recv showed", None, 'tz send <seat> "text" --re m123'
    if verb == "tell":  # `tz put --notify` says "told ana", so agents type this
        return "unknown verb. Send a message with tz send", None, 'tz send <seat> "text"'
    if verb == "spawn":
        return (
            "unknown verb. Ask an existing seat from the CLI or create a task with Python Fleet.spawn()",
            None,
            'tz ask <seat> "take this task"',
        )
    first: dict[int, str] = {}
    for name, target in sub.choices.items():
        first.setdefault(id(target), name)  # an alias shares its parser, and the current name comes first
    shown = [n for n in first.values() if n not in _HIDDEN and n not in _INTERNAL]  # never point at a verb the help hides
    near = difflib.get_close_matches(verb, shown, n=1)
    return "unknown verb", near[0] if near else None, None


_WRONG_FLAGS = {("done", "--notify"): ("does not take --notify. A handback tells who acts", 'tz put handback/<name> "what changed" --notify <seat>')}


def flag_misuse(argv: list[str]) -> int | None:
    """A flag people put on the wrong verb gets the verb that takes it, not argparse's "unrecognized arguments". Exit 2, before any fleet state changes."""
    words = argv[: argv.index("--")] if "--" in argv else argv  # after --, a flag is plain text
    if {"-h", "--help"} & set(words):
        return None  # help wins
    for (verb, flag), (why, hint) in _WRONG_FLAGS.items():
        if words[:1] == [verb] and any(w == flag or w.startswith(flag + "=") for w in words[1:]):
            return fail(verb, why, hint, code=2)
    return None


def verbs(parser: Any) -> Any:
    """The parser's verb table: argparse keeps it in a private action, so only this reads it."""
    import argparse

    return next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction))


def did_you_mean(parser: Any, argv: list[str]) -> int | None:
    """An unknown verb gets one line with the closest verb, not argparse's list of 35."""
    if not argv or argv[0].startswith("-"):
        return None
    sub = verbs(parser)
    if argv[0] in sub.choices:
        return None
    why, near, hint = _unknown(argv[0], sub)
    return fail(argv[0], why, hint or (f"tz {near}" if near else "tz --help"))

