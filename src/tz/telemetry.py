"""Anonymous usage counts, off until someone runs `tz telemetry on`. Docs: docs/TELEMETRY.md.

Each command adds one to its verb in a small file in tz's state folder. The first command after the UTC day
turns moves the finished day aside and hands it to a detached child, which posts it to our own collector at
t.thinkzero.ai (the Cloudflare Worker in telemetry-worker/) once and exits.
So an install sends at most one event a day, and no command waits on the network.

The event is the fields `payload` builds and nothing else: a random install ID, versions, OS, arch, a CI flag,
a harness label, verb counts, two size buckets and two yes/no flags. Never a name, path, key, host or text.
`TZ_TELEMETRY=0` and `DO_NOT_TRACK=1` keep it off whatever was saved. Up to 2.7.0 it was on by default: an install that
never chose is now off, and its first call deletes the ID and the counts that default had made.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Mapping

from ._home import user_home

HOST = "https://t.thinkzero.ai"  # telemetry-worker/: keeps the allowlisted fields, never the IP
PATH = "/v1/daily"
POST_TIMEOUT_S = 5.0  # the detached child's limit; a command never waits on it
LOCK_WAIT_S = 0.05  # a call that cannot get the counts file this fast skips its count
NAMES_MAX = 10  # distinct agent or fleet tags kept a day; the top bucket is 10+
HARNESS_MARKERS = (  # env var -> fixed label. Only presence is read, never the value
    ("CLAUDECODE", "claude-code"),
    ("CODEX_THREAD_ID", "codex"), ("CODEX_SESSION_ID", "codex"), ("CODEX_SANDBOX", "codex"),
    ("PI_CODING_AGENT", "pi"), ("PI_CODING_AGENT_DIR", "pi"),
    ("CURSOR_AGENT", "cursor"), ("CURSOR_CONVERSATION_ID", "cursor"),
)
HARNESSES = ("claude-code", "codex", "pi", "cursor", "none")
PROPS = (  # the allowlist: every field an event may carry. telemetry-worker/index.js checks the same list
    "id", "day", "tz_version", "python", "os", "arch", "ci", "harness", "harnesses", "calls", "verbs",
    "agents", "fleets", "wake", "mcp",
)
_CMD = re.compile(r"[a-z][a-z-]{0,23}")
_ID = re.compile(r"[0-9a-f]{32}")
_DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
_OFF_WORDS = ("0", "false", "off", "no")


def folder(env: Mapping[str, str] | None = None) -> str:
    """`<TZ_FLEET_HOME or TZ_HOME>/.telemetry` when either is set, so a scratch home keeps its own; else `<XDG_STATE_HOME>/thinkzero/telemetry`."""
    env = os.environ if env is None else env
    if base := env.get("TZ_FLEET_HOME") or env.get("TZ_HOME"):
        return os.path.join(os.path.abspath(os.path.expanduser(base)), ".telemetry")
    state = env.get("XDG_STATE_HOME") or os.path.join(user_home(), ".local", "state")
    return os.path.join(state, "thinkzero", "telemetry")


def env_off(env: Mapping[str, str] | None = None) -> str | None:
    """The variable that turns telemetry off, or None. It wins over `tz telemetry on`."""
    env = os.environ if env is None else env
    if env.get("TZ_TELEMETRY", "").strip().lower() in _OFF_WORDS:
        return "TZ_TELEMETRY=" + env["TZ_TELEMETRY"].strip()
    if (dnt := env.get("DO_NOT_TRACK", "").strip().lower()) and dnt not in _OFF_WORDS:
        return "DO_NOT_TRACK"
    return None


def _read(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write(path: str, data: dict) -> None:
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def _drop(tdir: str, *names: str) -> None:
    for name in names:
        try:
            os.remove(os.path.join(tdir, name))
        except FileNotFoundError:
            pass


_COUNTS = ("usage.json", "pending.json", "spool.jsonl", "sending.jsonl", "send.json")  # the last three: the old opt-in spool


def load(tdir: str) -> dict:
    """The saved choice: `on` (missing means off) and the install `id`."""
    return _read(os.path.join(tdir, "config.json"))


def enabled(tdir: str, env: Mapping[str, str] | None = None) -> bool:
    return env_off(env) is None and load(tdir).get("on") is True


def install_id(tdir: str, cfg: dict | None = None) -> str:
    """The random install ID, made once. Not made from the user, host, machine or repo."""
    cfg = load(tdir) if cfg is None else cfg
    if isinstance(cfg.get("id"), str) and _ID.fullmatch(cfg["id"]):
        return cfg["id"]
    import uuid

    cfg["id"] = uuid.uuid4().hex
    _write(os.path.join(tdir, "config.json"), cfg)
    return cfg["id"]


def set_on(tdir: str, on: bool) -> dict:
    """Save the choice. Off forgets the ID and drops the counts not yet sent."""
    cfg = {"on": bool(on)}
    if on and (before := load(tdir)).get("on") is True and isinstance(old := before.get("id"), str) and _ID.fullmatch(old):
        cfg["id"] = old
    _drop(tdir, *_COUNTS)
    _write(os.path.join(tdir, "config.json"), cfg)
    return cfg


def harness(env: Mapping[str, str]) -> str:
    """A fixed label for the agent harness that runs this call, from env markers only."""
    return next((label for var, label in HARNESS_MARKERS if env.get(var)), "none")


def in_ci(env: Mapping[str, str]) -> bool:
    ci = env.get("CI", "").strip().lower()
    return bool(ci and ci not in _OFF_WORDS) or bool(env.get("GITHUB_ACTIONS"))


def bucket(n: int) -> str:
    return "0" if n <= 0 else "1" if n == 1 else "2-3" if n <= 3 else "4-9" if n <= 9 else "10+"


def _tag(install: str, name: str) -> str:
    """A local stand-in for a name, so the day file can count distinct names without holding them. Never sent."""
    import hashlib

    return hashlib.sha256(f"{install}\0{name}".encode()).hexdigest()[:12]


def today(now: float) -> str:
    return time.strftime("%Y-%m-%d", time.gmtime(now))


def tally(day: dict, cmd: str, *, install: str, agent: str | None, fleet: str | None, env: Mapping[str, str], wake: bool, mcp: bool) -> dict:
    """Add one call to a day's counts, in place."""
    from . import __version__

    verbs = day.setdefault("verbs", {})
    verb = cmd if _CMD.fullmatch(cmd or "") else "other"
    verbs[verb] = int(verbs.get(verb, 0)) + 1
    hs = day.setdefault("harness", {})
    h = harness(env)
    hs[h] = int(hs.get(h, 0)) + 1
    for field, name in (("agents", agent), ("fleets", fleet)):
        tags = day.setdefault(field, [])
        if name and len(tags) < NAMES_MAX and (t := _tag(install, name)) not in tags:
            tags.append(t)
    day["ci"] = bool(day.get("ci")) or in_ci(env)
    day["wake"] = bool(day.get("wake")) or wake
    day["mcp"] = bool(day.get("mcp")) or mcp
    day["v"] = __version__
    if "build" not in day:  # once a day: it reads package metadata
        day["build"] = build_tag()
    return day


def _count(d: object) -> int:
    return d if isinstance(d, int) and not isinstance(d, bool) and d > 0 else 0


def build_tag() -> str:
    """Where this copy came from, so our own builds can be told apart from releases: nothing for a release from an
    index, `+g<sha>` from git, `+local` from a folder, `+direct` from any other URL, `+src` for a source checkout."""
    from .cli.buildid import local_tag

    here = os.path.dirname(os.path.abspath(__file__))
    if not {"site-packages", "dist-packages"} & set(here.split(os.sep)):
        return "+src"
    try:
        from importlib.metadata import distribution

        rec = distribution("thinkzero").read_text("direct_url.json")
    except Exception:
        return ""
    return "" if rec is None else local_tag(rec) or "+direct"  # PEP 610: an index install writes no direct_url.json


def payload(day: dict, install: str) -> dict:
    """The event for one finished day. Only `PROPS`; a value that does not fit its shape is dropped or replaced."""
    verbs = {k: _count(v) for k, v in (day.get("verbs") or {}).items() if isinstance(k, str) and _CMD.fullmatch(k) and _count(v)}
    seen = {k: _count(v) for k, v in (day.get("harness") or {}).items() if k in HARNESSES and _count(v)}
    stamp = day.get("day") if isinstance(day.get("day"), str) and _DAY.fullmatch(day["day"]) else today(time.time())
    return {
        "id": install,
        "day": stamp,
        "tz_version": v if re.fullmatch(r"[0-9A-Za-z.+-]{1,32}", v := str(day.get("v") or "") + str(day.get("build") or "")) else "other",
        "python": f"{sys.version_info[0]}.{sys.version_info[1]}",
        "os": sys.platform if sys.platform in ("darwin", "linux") else "other",
        "arch": a if (a := os.uname().machine.lower()) in ("arm64", "aarch64", "x86_64", "amd64", "i686", "armv7l") else "other",
        "ci": day.get("ci") is True,
        "harness": max(seen, key=lambda k: (seen[k], k)) if seen else "none",
        "harnesses": sorted(seen),
        "calls": sum(verbs.values()),
        "verbs": verbs,
        "agents": bucket(len(day.get("agents") or [])),
        "fleets": bucket(len(day.get("fleets") or [])),
        "wake": day.get("wake") is True,
        "mcp": day.get("mcp") is True,
    }


def _lock(tdir: str) -> int | None:
    """An exclusive lock on the counts, or None after `LOCK_WAIT_S`. The caller closes the fd."""
    import fcntl

    fd = os.open(os.path.join(tdir, "usage.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    end = time.monotonic() + LOCK_WAIT_S
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return fd
        except BlockingIOError:
            if time.monotonic() >= end:
                os.close(fd)
                return None
            time.sleep(0.002)


def record(cmd: str, *, agent: str | None = None, fleet: str | None = None, wake: bool = False, mcp: bool = False,
           env: Mapping[str, str] | None = None, now: float | None = None) -> str:
    """Count one call, and start the send of a finished day if none ran today. Never raises, prints or waits on the network."""
    try:
        env = os.environ if env is None else env
        tdir = folder(env)
        cfg = load(tdir)
        if cfg and "on" not in cfg:  # an ID the old default made, and nobody chose: forget it and its counts
            _drop(tdir, "config.json", *_COUNTS)
        if env_off(env) or cfg.get("on") is not True:
            return "off"
        os.makedirs(tdir, mode=0o700, exist_ok=True)
        install, date = install_id(tdir, cfg), today(time.time() if now is None else now)
        if (fd := _lock(tdir)) is None:
            return "busy"
        try:
            path, pending = os.path.join(tdir, "usage.json"), os.path.join(tdir, "pending.json")
            day = _read(path)
            if day.get("day") != date:
                if day.get("verbs"):  # a newer finished day replaces one that never got out
                    _write(pending, {k: v for k, v in day.items() if k != "tried"})
                day = {"day": date, "tried": day.get("tried")}
            tally(day, cmd, install=install, agent=agent, fleet=fleet, env=env, wake=wake, mcp=mcp)
            job = None
            if day.get("tried") != date and (done := _read(pending)).get("verbs"):
                day["tried"] = date  # one try a day, whatever it brings
                job = {"url": HOST.rstrip("/") + PATH, "body": payload(done, install), "pending": pending, "day": done.get("day")}
            _write(path, day)
        finally:
            os.close(fd)
        if job is None:
            return "counted"
        _spawn(job)
        return "sending"
    except Exception:
        return "error"


def _spawn(job: dict) -> None:
    """Start `python -m tz.telemetry` in its own process group with the job on stdin, and do not wait for it."""
    data = json.dumps(job, separators=(",", ":")).encode()
    r, w = os.pipe()
    try:
        os.posix_spawn(
            sys.executable, [sys.executable, "-P", "-m", "tz.telemetry"], dict(os.environ),
            file_actions=[(os.POSIX_SPAWN_DUP2, r, 0), (os.POSIX_SPAWN_OPEN, 1, os.devnull, os.O_WRONLY, 0), (os.POSIX_SPAWN_OPEN, 2, os.devnull, os.O_WRONLY, 0)],
            setpgroup=0,  # a Ctrl-C at the terminal does not reach it
        )
        os.close(r)
        r = -1
        os.write(w, data)  # one small job; the pipe holds it without blocking
    finally:
        os.close(w)
        if r >= 0:
            os.close(r)


def _send(job: dict) -> bool:
    """Post one day once. On success, drop it, unless a newer day replaced it meanwhile."""
    import urllib.request

    from . import __version__

    req = urllib.request.Request(job["url"], data=json.dumps(job["body"], separators=(",", ":")).encode(), method="POST",
                                 headers={"content-type": "application/json", "user-agent": f"tz/{__version__}"})
    with urllib.request.urlopen(req, timeout=POST_TIMEOUT_S) as resp:
        if not 200 <= resp.status < 300:
            return False
    tdir = os.path.dirname(job["pending"])
    if (fd := _lock(tdir)) is not None:
        try:
            if _read(job["pending"]).get("day") == job["day"]:
                _drop(tdir, os.path.basename(job["pending"]))
        finally:
            os.close(fd)
    return True


def status(tdir: str | None = None, *, env: Mapping[str, str] | None = None) -> list[str]:
    """What `tz telemetry status` prints: on or off and why, today's count, and the event as it would be sent."""
    from . import __version__

    env = os.environ if env is None else env
    tdir = folder(env) if tdir is None else tdir
    cfg, forced = load(tdir), env_off(env)
    on = enabled(tdir, env)
    why = f"{forced} is set" if forced else "you turned it off" if cfg.get("on") is False else "you turned it on" if cfg.get("on") is True else "the default"
    out = [f"telemetry: {'on' if on else 'off'} ({why})"]
    day, pending = _read(os.path.join(tdir, "usage.json")), _read(os.path.join(tdir, "pending.json"))
    calls = sum(_count(v) for v in (day.get("verbs") or {}).values())
    out.append(f"counted today: {calls} call{'s' * (calls != 1)}" + (f", waiting to send: {pending['day']}" if pending.get("day") else ""))
    sample = pending if pending.get("verbs") else day if day.get("verbs") else {"day": today(time.time()), "verbs": {"claim": 1}, "harness": {harness(env): 1}, "v": __version__}
    shown = payload(sample, cfg["id"] if isinstance(cfg.get("id"), str) else "<random id>")
    out.append("event as sent: " + json.dumps(shown, separators=(",", ":")))
    out.append(f"sent to: {HOST}{PATH}, at most once a day, by the first tz call after the UTC day turns")
    out.append(f"unset {forced.split('=')[0]}, then: tz telemetry on" if forced and cfg.get("on") is not True else f"unset {forced.split('=')[0]} to turn it back on" if forced else "turn off: tz telemetry off, or TZ_TELEMETRY=0" if on else "turn on: tz telemetry on")
    return out


if __name__ == "__main__":  # the detached sender `_spawn` starts
    try:
        _send(json.loads(sys.stdin.read() or "{}"))
    except Exception:
        pass
    raise SystemExit(0)
