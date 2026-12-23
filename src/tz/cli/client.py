"""UNIX pipe-friendly client (`tz find | tz read`, `tz take`, `tz note`, `tz publish`, `tz finish`).

Lets shell-native agents compose multi-step world-state queries in a single model turn
with zero MCP schema overhead (`0` base-prompt tokens):

    tz find --about auth/ --jsonl | jq -r .address | tz read --jsonl
    tz note "editing jwt" --writes src/auth/jwt.py --writes src/auth/session.py
    tz finish "all tests pass"
"""

from __future__ import annotations

import json
import os
import contextlib
import fcntl
import glob
import re
import shlex
import socket
import sys
import time
from typing import Any, Iterator

from ..daemon.auth import (
    WIRE,
    TicketError,
    _unb64url,
    default_home,
    find_fleet_dir,
    read_join_code,
    read_secret_file,
    write_all_fsync,
)
from ..mcp.detect_harness import detect_harness
from ..daemon.paths import session_id
from ..daemon.auth import sock_path as _face_sock

_SKEW_SAID = False  # say a version mismatch once per process
LAST_AT: str | None = None  # the `at` stamp of the last view this process read, for the verb to print


def wire_skew(ack: dict[str, Any]) -> str | None:
    """One line when the daemon and this CLI disagree on the socket contract, else None.

    A daemon that sends `wire` is judged on that number alone, so a release that changes no call does not nag
    every agent to restart. A daemon from before `wire` is judged on its version, as it always was."""
    from .. import __version__

    theirs, version = ack.get("wire"), ack.get("version")
    if theirs is None:
        return f"tz: the daemon runs {version} and this cli is {__version__}. Restart the daemon: tz stop" if version and version != __version__ else None
    if theirs == WIRE:
        return None
    return f"tz: the daemon speaks wire {theirs} ({version or 'unknown version'}) and this cli speaks wire {WIRE} ({__version__}). Restart the daemon: tz stop"


def _state_path(fleet_name: str, explicit: str | None = None) -> str:
    if explicit:
        return os.path.abspath(explicit)
    env = os.environ.get("TZ_SEAT_FILE")
    if env:
        return os.path.abspath(env)
    sess = session_id()
    agent = (os.environ.get("TZ_AGENT") or "").strip()
    plain = session_seat_path(fleet_name, sess or "default")
    if not agent:
        return _own_seat_path(fleet_name, sess or "default")
    if not sess:
        # A pre-existing joined shell keeps its role. Local workers without a
        # harness ID must not overwrite each other's identity between calls.
        saved = _load_cli_seat(plain)
        if saved.get("fleet") == fleet_name and saved.get("role") != "local":
            return plain
    return agent_seat_path(fleet_name, sess or "default", agent)


def _seat_file(kind: str, fleet_name: str, session: str) -> str:
    """`$TMPDIR/tz-<kind>-<uid>-<fleet>-<session>.json`. A `*` fleet or session makes a glob pattern."""
    base, uid = os.environ.get("TMPDIR") or "/tmp", (os.getuid() if hasattr(os, "getuid") else 0)
    safe = session if session == "*" else "".join(c if c.isalnum() or c in "._-" else "_" for c in session)[:48]
    return os.path.join(base, f"tz-{kind}-{uid}-{fleet_name}-{safe}.json")


def session_seat_path(fleet_name: str, session: str) -> str:
    """The CLI seat file of one harness session, so its hook can find the seat its shell joined as."""
    return _seat_file("cli", fleet_name, session)


def _safe(text: str) -> str:
    return "".join(c if c.isalnum() or c in "._-" else "_" for c in text)


def _tmp_file(kind: str, fleet_name: str, tail: str) -> str:
    base, uid = os.environ.get("TMPDIR") or "/tmp", (os.getuid() if hasattr(os, "getuid") else 0)
    return os.path.join(base, f"tz-{kind}-{uid}-{fleet_name}-{tail}.json")


def agent_seat_path(fleet_name: str, session: str, agent: str) -> str:
    """The CLI seat file of one named seat inside a harness session. `*` as the agent makes a glob pattern."""
    return _tmp_file("cli", fleet_name, f"{_safe(session)[:48]}.{'*' if agent == '*' else _safe(agent)[:64]}")


def _own_seat_path(fleet_name: str, session: str) -> str:
    """The seat file of a call that names no seat: the session's own file, or the named file of that same seat if it has one.

    A session that ran `tz` and then `TZ_AGENT=<its own name> tz` had a key in each file, and every switch joined again
    and ended the other key."""
    plain = session_seat_path(fleet_name, session)
    saved = _load_cli_seat(plain)
    agent = saved.get("agent")
    if saved.get("fleet") == fleet_name and isinstance(agent, str) and agent and not is_joined(saved):
        if os.path.isfile(named := agent_seat_path(fleet_name, session, agent)):
            return named
    return plain


def _is_child(name: Any, session: str, own: Any = None, home: str | None = None) -> bool:
    """`arch.ada` is a helper that `ada` started, so it never speaks for `ada`'s own session.

    `own` is the name the session saved. With none saved, the session acts as the auto name of its id."""
    if not isinstance(name, str) or "." not in name:
        return False
    if not (isinstance(own, str) and own):
        from ..daemon.autostart import assigned_name

        own = assigned_name(session, home)
    return name.endswith("." + own)


def hook_seat_file(fleet_name: str, session: str, who: str | None = None) -> str:
    """The seat file a hook reads: the named seat's, else the only named seat the session has, else the session's own.

    The only named seat beats a local seat in the session's own file: one bare `tz` call saves an auto seat there, while
    every `TZ_AGENT=<name> tz` call writes only the named file. A seat joined with a code in the session's own file wins,
    and so does the session's own seat over a helper it named after itself (`arch.ada` in ada's session)."""
    if who:
        return agent_seat_path(fleet_name, session, who)
    plain = session_seat_path(fleet_name, session)
    if len(named := glob.glob(agent_seat_path(fleet_name, session, "*"))) == 1:
        own = _load_cli_seat(plain)
        if not is_joined(own) and not _is_child(_load_cli_seat(named[0]).get("agent"), session, own.get("agent")):
            return named[0]
    return _own_seat_path(fleet_name, session)


def _who_path(fleet_name: str, session: str) -> str:
    return _tmp_file("who", fleet_name, _safe(session)[:48])


_ASSIGN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=")
_SEAT_NAME = re.compile(r"[A-Za-z0-9._-]+")
_SCRATCH_CALL = re.compile(r"(?:^|[\s;&|(`/])tz\s+scratch\b")  # `tz scratch` sets its own fleet, so a line that runs it names no seat


def _runs_tz(words: list[str]) -> bool:
    """`tz`, a path ending in `/tz`, or `python* [-opts] -m tz`."""
    if not words:
        return False
    prog = words[0]
    if prog == "tz" or prog.endswith("/tz"):
        return True
    if not re.fullmatch(r"python[0-9.]*", prog.rsplit("/", 1)[-1]):
        return False
    i = 1
    while i < len(words) and words[i].startswith("-") and words[i] != "-m":
        i += 2 if words[i] in ("-W", "-X") else 1
    return words[i:i + 2] == ["-m", "tz"]


def _same_home(value: str, home: str | None) -> bool:
    """True when a `TZ_HOME=value` word points at the home the hook serves (`home`, else the default)."""
    if not value or "$" in value:
        return False
    return os.path.realpath(os.path.expanduser(value)) == os.path.realpath(home or default_home())


def command_seat(command: str, fleet: str | None = None, home: str | None = None) -> str | None:
    """The seat a Bash command names for a real `tz` call, or None.

    A call counts when only `NAME=value` words (optionally after `env`) come before `tz`, a path ending in `/tz`,
    or `python* -m tz`. Earlier `export` and `unset` in the same command carry over. A `TZ_HOME` other than `home`, or a
    `TZ_FLEET` other than `fleet` (the home and fleet the hook serves), marks a scratch run, which names no one. Heredoc bodies and
    commands that do not parse never count. The last counting call wins. On fleet `tz`,
    `export TZ_FLEET=tz TZ_AGENT=amy; tz brief` names amy, and `TZ_FLEET=scr TZ_AGENT=amy tz brief` does not. A command
    that mentions `tz scratch` anywhere (`eval "$(tz scratch d)"; TZ_AGENT=amy tz brief`) is scratch too.
    """
    if "TZ_AGENT" not in command or _SCRATCH_CALL.search(command):  # most Bash calls name no seat; skip the parse
        return None
    lex = shlex.shlex(command, posix=True, punctuation_chars=";&|()<>\n")
    lex.whitespace, lex.whitespace_split = " \t\r", True
    exported: dict[str, str] = {}
    found: str | None = None
    words: list[str] = []

    def assign(env: dict[str, str], i: int) -> int:
        """Read `NAME=value` words from `i` into `env`; return the index of the first other word."""
        while i < len(words) and _ASSIGN.match(words[i]):
            k, _, v = words[i].partition("=")
            env[k] = v
            i += 1
        return i

    def end() -> None:
        nonlocal found
        if words[:1] == ["unset"]:
            for w in words[1:]:
                exported.pop(w, None)
            return
        if words[:1] == ["export"]:
            exported.update(w.partition("=")[::2] for w in words[1:] if _ASSIGN.match(w))
            return
        env = dict(exported)
        i = assign(env, 0)
        if words[i:i + 1] == ["env"]:
            i = assign(env, i + 1)
        name = env.get("TZ_AGENT", "")
        scratch = ("TZ_HOME" in env and not _same_home(env["TZ_HOME"], home)) or ("TZ_FLEET" in env and env["TZ_FLEET"] != fleet)
        if _runs_tz(words[i:]) and _SEAT_NAME.fullmatch(name) and not scratch:
            found = name

    try:
        while (tok := lex.get_token()) is not None:
            if "<<" in tok:
                break
            if tok and all(c in lex.punctuation_chars for c in tok):
                end()
                words = []
            else:
                words.append(tok)
    except ValueError:
        return None
    end()
    return found


def hook_who(fleet_name: str, session: str, agent_id: str | None, command: str | None = None, home: str | None = None) -> str | None:
    """Which seat a hook call speaks for. `$TZ_AGENT` wins. Else the name this agent last gave on a real
    `TZ_AGENT=<name> tz ...` call (rules in `command_seat`), kept per subagent id (`main` for the session's own agent).
    A session that runs one line as its helper (`TZ_AGENT=arch.ada` in ada's session) stays ada."""
    if env := (os.environ.get("TZ_AGENT") or "").strip():
        return env
    path, key = _who_path(fleet_name, session), agent_id or "main"
    seen = _load_cli_seat(path)
    own = seen.get("main") or _load_cli_seat(session_seat_path(fleet_name, session)).get("agent")
    if command and (name := command_seat(command, fleet_name, home)) and seen.get(key) != name and not (key == "main" and _is_child(name, session, own, home)):
        seen[key] = name
        try:
            _save_cli_seat(path, seen)
        except OSError:
            pass
    who = seen.get(key)
    return who if isinstance(who, str) and who else None


def session_agent(fleet_name: str, session: str, *, joined: bool = False) -> str | None:
    """The seat name the CLI, then the MCP relay, saved for `session`. Never reads out the ticket.

    `joined` asks only for a seat that came in with a code (`tz join`), not a local one.
    """
    for p in (hook_seat_file(fleet_name, session), _mcp_ticket_path(fleet_name, session)):
        saved = _load_cli_seat(p)
        if saved.get("fleet") == fleet_name and isinstance(saved.get("agent"), str) and saved["agent"] and (not joined or is_joined(saved)):
            return saved["agent"]
    return None


def is_joined(saved: dict[str, Any]) -> bool:
    """A saved seat that came in with a code. The daemon writes as it, whoever is typing."""
    return isinstance(saved.get("ticket"), str) and "role" in saved and saved["role"] != "local"  # the CLI always saves a role, None for a plain invite. The relay's own file has none.


def _mcp_ticket_path(fleet_name: str, session: str) -> str:
    """Where the MCP relay leaves its ticket so hooks in the same session may name its seat."""
    return _seat_file("mcp", fleet_name, session)


def held_ticket(fleet_name: str, *, agent: str | None = None, session: str | None = None) -> dict[str, Any]:
    """The seat file this process holds for `fleet_name`: the CLI seat file, then the MCP relay's file for `session`."""
    for p in [_state_path(fleet_name)] + ([_mcp_ticket_path(fleet_name, session)] if session else []):
        saved = _load_cli_seat(p)
        if saved.get("fleet") == fleet_name and isinstance(saved.get("ticket"), str) and agent in (None, saved.get("agent")):
            return saved
    return {}


def _load_cli_seat(path: str) -> dict[str, Any]:
    try:
        raw = read_secret_file(path, max_bytes=65_536)
        data = json.loads(raw) if raw else {}
        return data if isinstance(data, dict) else {}
    except (FileNotFoundError, TicketError, ValueError):
        return {}


def _stale_seat(data: dict[str, Any], now: float) -> bool:
    """A seat file is stale when its ticket has expired or the relay that wrote it (`pid`) is gone."""
    try:
        exp = json.loads(_unb64url(str(data.get("ticket") or "").split(".")[0])).get("exp")
    except (ValueError, AttributeError):
        return True
    if not isinstance(exp, int) or exp <= now:
        return True
    pid = data.get("pid")
    if isinstance(pid, int) and pid > 0:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        except OSError:
            pass
    return False


def sweep_seat_files() -> None:
    """Remove this user's stale CLI and MCP seat files in $TMPDIR."""
    now = time.time()
    for path in glob.glob(_seat_file("cli", "*", "*")) + glob.glob(_seat_file("mcp", "*", "*")):
        if _stale_seat(_load_cli_seat(path), now):
            with contextlib.suppress(OSError):
                os.unlink(path)
    for path in glob.glob(_tmp_file("who", "*", "*")):  # which seat each agent of a session speaks as
        with contextlib.suppress(OSError):
            if now - os.stat(path).st_mtime > 7 * 86400:
                os.unlink(path)


def live_relays(fleet_name: str) -> list[tuple[int, float]]:
    """`(pid, joined_at)` of this user's MCP relays on `fleet_name` that still run, from the seat files they left."""
    out: list[tuple[int, float]] = []
    for path in glob.glob(_seat_file("mcp", fleet_name, "*")):
        data = _load_cli_seat(path)
        if data.get("fleet") == fleet_name and isinstance(data.get("pid"), int) and not _stale_seat(data, time.time()):
            try:
                out.append((data["pid"], os.stat(path).st_mtime))
            except OSError:
                pass
    return sorted(out)


def _save_cli_seat(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, mode=0o700, exist_ok=True)
    if not os.path.exists(path):  # a seat joins: a cheap moment to clear seat files left by others
        sweep_seat_files()
    tmp = f"{path}.{os.getpid()}.tmp"
    raw = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
    try:
        write_all_fsync(fd, raw)
    finally:
        os.close(fd)
    os.replace(tmp, path)


def _rpc_once(
    socket_path: str,
    hello: dict[str, Any],
    calls: list[tuple[str, dict[str, Any]]],
    timeout: float = 30.0,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Connect, authenticate (keep/reconnect or ticket), execute 1..N MCP tool calls, close."""
    from ..daemon.paths import trace_id

    if trace := trace_id():  # each call says its own, since two sessions can share a seat. A daemon that does not know the field ignores it
        hello = {**hello, "trace": trace}
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect(socket_path)
        sock.sendall((json.dumps(hello, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
        buf = bytearray()

        def read_line() -> dict[str, Any]:
            while True:
                nl = buf.find(b"\n")
                if nl != -1:
                    raw = bytes(buf[:nl])
                    del buf[: nl + 1]
                    if raw.strip():
                        return json.loads(raw.decode("utf-8"))
                    continue
                chunk = sock.recv(65_536)
                if not chunk:
                    raise RuntimeError("connection closed by server")
                buf.extend(chunk)

        ack = read_line()
        if not ack.get("ok"):
            return ack, []

        results: list[dict[str, Any]] = []
        for idx, (tool, arguments) in enumerate(calls, start=1):
            req = {"jsonrpc": "2.0", "id": idx, "method": "tools/call", "params": {"name": tool, "arguments": arguments}}
            sock.sendall((json.dumps(req, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
            resp = read_line()
            if "error" in resp:
                raise RuntimeError(resp["error"].get("message", "RPC error"))
            text = resp["result"]["content"][0]["text"]
            results.append(json.loads(text))
        return ack, results
    finally:
        sock.close()


@contextlib.contextmanager
def joining(folder: str, patience: float = 5.0) -> Iterator[None]:
    """One process at a time gives a seat its ticket and its connection id. When several calls of a new seat start at the
    same moment, each would join, and every join ends the connection of the one before it with its call unanswered.
    A folder that takes no lock, or a holder that hangs, does not stop the call."""
    fd = None
    try:
        with contextlib.suppress(OSError):
            fd = os.open(folder, os.O_RDONLY)
        until = time.monotonic() + patience
        while fd is not None and time.monotonic() < until:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.02)
            except OSError:
                break
        yield
    finally:
        if fd is not None:
            os.close(fd)


def call_cli(
    fleet_name: str,
    calls: list[tuple[str, dict[str, Any]]],
    *,
    home: str | None = None,
    socket_path: str | None = None,
    code: str | None = None,
    ticket_file: str | None = None,
    seat_file: str | None = None,
    timeout: float = 30.0,
    return_ack: bool = False,
) -> Any:
    """Execute one or more fleet tool calls from the CLI, preserving seat identity across invocations."""
    fdir = find_fleet_dir(fleet_name, home=home, prefer=("sock", "joins"))
    sock_path = os.path.abspath(socket_path) if socket_path else _face_sock(fdir)
    spath = _state_path(fleet_name, seat_file)
    saved = _load_cli_seat(spath)
    if saved.get("role") == "local" and not os.environ.get("TZ_AGENT"):
        from ..daemon.autostart import saved_seat_ok

        if not saved_seat_ok(saved.get("agent")):
            saved = {}  # the person's own seat is never lent to a harness on the same tab, whatever let it get this far

    ticket = None
    seat_id = None
    eff_code = code
    if code:
        try:
            ticket = read_join_code(fdir, code)
        except FileNotFoundError:
            # Codes work once. Re-running `tz join CODE` with the seat file it made reuses that seat.
            if saved.get("code") != code or not isinstance(saved.get("ticket"), str):
                raise TicketError(f"join code not found or already used: {code}. A code works on the machine that made it. From another machine: tz join you@that-machine:path/to/repo") from None
            ticket = saved["ticket"]
        if saved.get("ticket") == ticket and saved.get("code") in (None, code):
            seat_id = saved.get("seat")
    elif ticket_file or os.environ.get("TZ_TICKET_FILE"):
        tf = ticket_file or os.environ["TZ_TICKET_FILE"]
        ticket = read_secret_file(tf)
        if saved.get("ticket") == ticket:
            seat_id = saved.get("seat")
    elif saved.get("ticket"):
        ticket = saved["ticket"]
        seat_id = saved.get("seat")
        eff_code = saved.get("code")
    elif os.environ.get("TZ_JOIN_CODE"):
        eff_code = os.environ["TZ_JOIN_CODE"]
        ticket = read_join_code(fdir, eff_code)
    else:
        from ..daemon.autostart import _refuse_if_pinned

        _refuse_if_pinned()  # a relay's joined seat whose file the sweep just took: say so, not "not joined"
        raise TicketError("not joined: run `tz join <CODE> -f <FLEET>` first (or set TZ_JOIN_CODE / --ticket-file)")

    local = saved.get("role") == "local" and saved.get("ticket") == ticket  # a seat this machine made. A hub elsewhere answers with no role for it

    def remember(ack: dict[str, Any]) -> None:
        _save_cli_seat(
            spath,
            {
                "fleet": fleet_name,
                "seat": ack["seat"],
                "agent": ack["agent"],
                "role": "local" if local else ack.get("role"),
                "ticket": ticket,
                **({"code": eff_code} if eff_code else {}),
                **({"pid": saved["pid"]} if saved.get("ticket") == ticket and isinstance(saved.get("pid"), int) else {}),  # a relay's file: the sweep spares it while that process lives
            },
        )

    def join() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        """Get the seat a connection id, or take the one another call of this seat just got, then make the calls."""
        nonlocal ticket
        with joining(fdir):
            now = _load_cli_seat(spath)
            if not (local and now.get("role") == "local" and now.get("fleet") == fleet_name and now.get("agent") == saved.get("agent")
                    and isinstance(now.get("ticket"), str) and now.get("seat") not in (None, seat_id)):
                ack, _ = _rpc_once(sock_path, keep_hello, [], timeout=timeout)
                if not ack.get("ok"):
                    return ack, []
                remember(ack)
                if not calls:
                    return ack, []
                now = {"seat": ack["seat"], "ticket": ticket}
        ticket = now["ticket"]
        return _rpc_once(sock_path, {"tz": 2, "ticket": ticket, "seat": now["seat"]}, calls, timeout=timeout)

    keep_hello: dict[str, Any] = {"tz": 2, "ticket": ticket, "keep": True, "harness": detect_harness(), **({"code": eff_code} if eff_code else {})}

    def first() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        return _rpc_once(sock_path, {"tz": 2, "ticket": ticket, "seat": seat_id}, calls, timeout=timeout) if seat_id else join()

    try:
        ack, out = first()
    except (FileNotFoundError, ConnectionRefusedError):  # nobody took the call, so nothing was sent
        from ..daemon.remote import ensure_link, link_of

        if socket_path or link_of(fdir) is None:
            raise
        ensure_link(fleet_name, home=home)  # the link dropped since this command looked: wait for it, or say why it stays down
        ack, out = first()
    if not ack.get("ok") and seat_id and ack.get("end") in ("gone", "denied", "replaced"):
        ack, out = join()
    if not ack.get("ok") and "invalid ticket signature" in str(ack.get("error")) and saved.get("role") == "local" and not (code or ticket_file or seat_file):
        # Seat files are named by fleet, session and agent, not by home. A fleet of the same name in another home can
        # rewrite the file between the local seat check and this read. Mint again from this fleet's key, once
        from ..daemon.autostart import ensure_local_seat

        ticket, eff_code = ensure_local_seat(fleet_name, home)["ticket"], None
        ack, out = _rpc_once(sock_path, {"tz": 2, "ticket": ticket, "keep": True, "harness": detect_harness()}, calls, timeout=timeout)
    if not ack.get("ok"):
        raise TicketError(ack.get("error") or "authentication failed")
    global _SKEW_SAID
    if not _SKEW_SAID and (skew := wire_skew(ack)):
        _SKEW_SAID = True
        print(skew, file=sys.stderr)

    remember(ack)
    global LAST_AT
    for reply in out if isinstance(out, list) else ():
        if isinstance(reply, dict) and isinstance(reply.get("at"), str):
            LAST_AT = reply["at"]
    return (ack, out) if return_ack else out


def emit_output(items: Any, *, jsonl: bool = False) -> None:
    """Emit JSONL (1 record per line for UNIX pipes) or compact JSON."""
    from ..ui.text import safe_json

    if jsonl and isinstance(items, list):
        for row in items:
            sys.stdout.write(safe_json(row, separators=(",", ":")) + "\n")
    else:
        sys.stdout.write(safe_json(items, indent=None if jsonl else 2) + "\n")
    sys.stdout.flush()
