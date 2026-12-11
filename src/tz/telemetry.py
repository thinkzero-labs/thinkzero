"""Opt-in usage counts. Off unless the user says yes.

A command appends one small JSON line to a spool file and never touches the network. The daemon sends
the spool at most once an hour in a background thread, with a short timeout, and drops it after
`MAX_FAILS` failed tries. With no daemon the spool waits, capped at `SPOOL_MAX` bytes.

Each event is `FIELDS` and nothing else: the tz version, the verb (never its arguments), the exit code,
the error class name, a random install ID and the hour. Never the log, a path, a seat, fleet or repo name.
`TZ_TELEMETRY=0` and `DO_NOT_TRACK=1` turn it off whatever the saved answer says.
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping

from ._home import user_home

ENDPOINT = "https://t.thinkzero.ai/v1/events"
FIELDS = ("v", "cmd", "exit", "err", "id", "hour", "n")
ROTATE_S = 90 * 86400  # the install ID is replaced after this many seconds
SEND_EVERY_S = 3600.0  # at most one send try per hour, across every daemon on the machine
MAX_FAILS = 3  # failed tries in a row before the waiting events are dropped
SPOOL_MAX = 128 * 1024  # bytes; a full spool takes no new events until it is sent
MAX_BATCH = 200  # rows per send; the Worker stores at most this many
POST_TIMEOUT_S = 5.0
AGENT_VARS = (  # set in shells an agent runs: never ask there
    "TZ_AGENT", "TZ_HARNESS", "TZ_SESSION", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID",
    "CURSOR_AGENT", "CURSOR_CONVERSATION_ID", "PI_CODING_AGENT_DIR",
)
_ERR = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}")
_CMD = re.compile(r"[a-z][a-z-]{0,23}")
_OFF_WORDS = ("0", "false", "off", "no")
QUESTION = (
    "Help improve tz? Send anonymous usage counts: tz version, command name, exit code, error name.\n"
    "Never your files, paths, names or the log. Change it any time: tz telemetry on|off. [y/N] "
)


def folder(env: Mapping[str, str] | None = None) -> str:
    """`<TZ_FLEET_HOME or TZ_HOME>/.telemetry` when either is set, so a scratch home keeps its own; else `<XDG_STATE_HOME>/thinkzero/telemetry`."""
    env = os.environ if env is None else env
    if base := env.get("TZ_FLEET_HOME") or env.get("TZ_HOME"):
        return os.path.join(os.path.abspath(os.path.expanduser(base)), ".telemetry")
    state = env.get("XDG_STATE_HOME") or os.path.join(user_home(), ".local", "state")
    return os.path.join(state, "thinkzero", "telemetry")


def env_off(env: Mapping[str, str] | None = None) -> str | None:
    """The variable that forces telemetry off, or None. It wins over a saved yes."""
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
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def load(tdir: str) -> dict:
    """The saved answer: `asked`, `on`, and while on, `id` and `id_at`."""
    return _read(os.path.join(tdir, "config.json"))


def enabled(tdir: str, env: Mapping[str, str] | None = None) -> bool:
    return env_off(env) is None and load(tdir).get("on") is True


def _new_id() -> str:
    import secrets

    return secrets.token_hex(16)  # random, not made from the user, host, machine or repo


def set_on(tdir: str, on: bool, now: float | None = None) -> dict:
    """Save the answer. Yes makes a fresh install ID. No forgets the ID and drops the spool."""
    cfg = {"asked": True, "on": bool(on)}
    if on:
        cfg.update(id=_new_id(), id_at=int(time.time() if now is None else now))
    # Both ways: no event made under an older answer or ID goes out with the new one.
    for name in ("spool.jsonl", "sending.jsonl"):
        try:
            os.remove(os.path.join(tdir, name))
        except FileNotFoundError:
            pass
    _write(os.path.join(tdir, "config.json"), cfg)
    return cfg


def current_id(tdir: str, cfg: dict, now: float) -> str:
    """The install ID, replaced with a new random one once it is `ROTATE_S` old."""
    made = cfg.get("id_at")
    if isinstance(cfg.get("id"), str) and isinstance(made, int) and 0 <= now - made < ROTATE_S:
        return cfg["id"]
    cfg.update(id=_new_id(), id_at=int(now))
    if load(tdir).get("on") is True:  # a `tz telemetry off` since this call read the config wins
        _write(os.path.join(tdir, "config.json"), cfg)
    return cfg["id"]


def event(version: str, cmd: str, code: int, err: str | None, install_id: str, now: float) -> dict:
    """One event, exactly `FIELDS`. A verb or error name that does not look like one is sent as `other`."""
    return {
        "v": str(version)[:32],
        "cmd": cmd if _CMD.fullmatch(cmd or "") else "other",
        "exit": code if isinstance(code, int) and 0 <= code <= 255 else 255,
        "err": "" if not err else err if _ERR.fullmatch(err) else "other",
        "id": install_id,
        "hour": int(now) // 3600 * 3600,
        "n": 1,
    }


def record(cmd: str, code: int, err: str | None = None, *, env: Mapping[str, str] | None = None, now: float | None = None) -> bool:
    """Append one event to the spool when telemetry is on. Never raises, never waits on the network."""
    try:
        if env_off(env) is not None:
            return False
        tdir = folder(env)
        cfg = load(tdir)
        if cfg.get("on") is not True:
            return False
        t = time.time() if now is None else now
        from . import __version__

        line = json.dumps(event(__version__, cmd, code, err, current_id(tdir, cfg, t), t), separators=(",", ":")) + "\n"
        fd = os.open(os.path.join(tdir, "spool.jsonl"), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            if os.fstat(fd).st_size + len(line) > SPOOL_MAX:
                return False
            os.write(fd, line.encode())
        finally:
            os.close(fd)
        if load(tdir).get("on") is not True:  # `tz telemetry off` ran while this wrote: drop what it left
            set_on(tdir, False)
            return False
        return True
    except Exception:
        return False


def _lines(path: str) -> list[dict]:
    out = []
    try:
        with open(path, encoding="utf-8") as fh:
            for raw in fh:
                try:
                    ev = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(ev, dict) and set(ev) == set(FIELDS):
                    out.append(ev)
    except OSError:
        pass
    return out


def batch(events: list[dict]) -> list[dict]:
    """Fold equal events into one row with a count, so an hour of `tz claim` is one row. At most `MAX_BATCH` rows."""
    rows: dict[tuple, dict] = {}
    for ev in events:
        k = tuple(ev[f] for f in FIELDS if f != "n")
        if k in rows:
            rows[k]["n"] += ev["n"]
        elif len(rows) < MAX_BATCH:
            rows[k] = {f: ev[f] for f in FIELDS}
    return list(rows.values())


def _post(rows: list[dict]) -> bool:
    import urllib.request

    from . import __version__

    req = urllib.request.Request(
        ENDPOINT, data=json.dumps({"events": rows}, separators=(",", ":")).encode(), method="POST",
        headers={"content-type": "application/json", "user-agent": f"tz/{__version__}"},
    )
    try:
        with urllib.request.urlopen(req, timeout=POST_TIMEOUT_S) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


def flush(tdir: str | None = None, *, env: Mapping[str, str] | None = None, now: float | None = None, post: Callable[[list[dict]], bool] | None = None) -> str:
    """Send the spool if telemetry is on and the last try is an hour old. One try, no loop. Returns what it did."""
    if env_off(env) is not None:
        return "off"
    tdir = folder(env) if tdir is None else tdir
    if load(tdir).get("on") is not True:
        return "off"
    import fcntl

    t = time.time() if now is None else now
    fd = os.open(os.path.join(tdir, "send.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return "busy"
        state_path = os.path.join(tdir, "send.json")
        state = _read(state_path)
        if 0 <= t - float(state.get("tried", 0)) < SEND_EVERY_S:
            return "wait"
        spool, sending = os.path.join(tdir, "spool.jsonl"), os.path.join(tdir, "sending.jsonl")
        if not os.path.exists(sending):  # a batch that failed last time goes first; new events wait for the next hour
            try:
                os.replace(spool, sending)
            except FileNotFoundError:
                return "empty"
        rows, sent, fails = batch(_lines(sending)), state.get("sent"), 0
        if not rows:
            result = "empty"
        elif (post or _post)(rows):
            result, sent = "sent", int(t)
        else:
            fails = int(state.get("fails", 0)) + 1
            result = "failed" if fails < MAX_FAILS else "dropped"
        if result != "failed":
            # A command that opened the spool just before the rename may have written here after the read. That
            # event is dropped with the batch: a small loss, never a second send.
            try:
                os.remove(sending)
            except FileNotFoundError:  # `tz telemetry off` ran during the send
                pass
            fails = 0
        _write(state_path, {"tried": int(t), "sent": sent, "fails": fails})
        return result
    finally:
        os.close(fd)


def _count(path: str) -> int:
    try:
        with open(path, "rb") as fh:
            return sum(1 for _ in fh)
    except OSError:
        return 0


def _age(seconds: float) -> str:
    days = int(seconds // 86400)
    hours = int(seconds // 3600)
    return f"{days} day{'s' * (days != 1)}" if days else (f"{hours} h" if hours else "under an hour")


def status(tdir: str | None = None, *, env: Mapping[str, str] | None = None, now: float | None = None) -> list[str]:
    """What `tz telemetry status` prints: on or off and why, the ID age, the spool count and one event as it would be sent."""
    from . import __version__

    tdir = folder(env) if tdir is None else tdir
    t = time.time() if now is None else now
    cfg, forced = load(tdir), env_off(env)
    on = forced is None and cfg.get("on") is True
    why = f"{forced} is set" if forced else ("you turned it on" if on else ("you turned it off" if cfg.get("asked") else "never turned on"))
    out = [f"telemetry: {'on' if on else 'off'} ({why})"]
    if isinstance(cfg.get("id_at"), int) and cfg.get("id"):
        out.append(f"install id: made {_age(t - cfg['id_at'])} ago, replaced after 90 days")
    waiting = _count(os.path.join(tdir, "spool.jsonl")) + _count(os.path.join(tdir, "sending.jsonl"))
    sent = _read(os.path.join(tdir, "send.json")).get("sent")
    last = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(sent)) if isinstance(sent, int) else "never"
    out.append(f"waiting to send: {waiting} event{'s' * (waiting != 1)}, last sent: {last}")
    queued = _lines(os.path.join(tdir, "spool.jsonl"))
    sample = queued[-1] if queued else event(__version__, "claim", 0, None, cfg["id"] if on and cfg.get("id") else "<random id made when you turn it on>", t)
    out.append(f"{'last event' if queued else 'sample event'}: " + json.dumps(sample, separators=(",", ":")))
    out.append(f"sent to: {ENDPOINT}, at most once an hour, by the tz daemon")
    out.append(f"unset {forced.split('=')[0]} to let the saved answer count" if forced else "turn off: tz telemetry off, or TZ_TELEMETRY=0" if on else "turn on: tz telemetry on")
    return out


def may_ask(env: Mapping[str, str] | None = None, stdin=None, stdout=None) -> bool:
    """Ask only a person at a terminal: not in CI, not in an agent's shell, not when env already says off."""
    env = os.environ if env is None else env
    stdin, stdout = (sys.stdin if stdin is None else stdin), (sys.stdout if stdout is None else stdout)
    if env_off(env) or any(env.get(v) for v in AGENT_VARS):
        return False
    if (ci := env.get("CI", "").strip().lower()) and ci not in _OFF_WORDS:
        return False
    try:
        return bool(stdin and stdout and stdin.isatty() and stdout.isatty())
    except (AttributeError, ValueError, OSError):
        return False


def ask_once(tdir: str | None = None, *, env: Mapping[str, str] | None = None, stdin=None, stdout=None, read: Callable[[str], str] | None = None) -> bool | None:
    """`tz init` asks once, default no. None when it did not ask."""
    tdir = folder(env) if tdir is None else tdir
    if load(tdir).get("asked") or not may_ask(env, stdin, stdout):
        return None
    try:
        answer = (read or input)(QUESTION)
    except (EOFError, KeyboardInterrupt, OSError):
        answer = ""
    yes = answer.strip().lower() in ("y", "yes")
    set_on(tdir, yes)
    return yes
