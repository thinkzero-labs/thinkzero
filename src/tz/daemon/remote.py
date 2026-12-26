"""A fleet that lives on another of your machines, reached over your own SSH.

    machine two                                        machine one
    tz, hooks, MCP ─► face/sock ─── ssh -L ──────────► the daemon's socket
    reads ◄── log.jsonl (a copy) ◄── ssh stdout ◄───── tz link-host --stream

`tz join you@one:path/to/repo` writes `link.json` in the fleet folder here. From then on the link takes the
place of the daemon: it holds `stand.pid`, serves the same socket path, and nothing here writes the log.
"""
from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
from typing import Any, Callable

from .checks import EnvError
from .logcopy import CLOCK_FILE, LogCopy, private, send_log
from .paths import fleet_dir
from .repos import git_facts

LINK_FILE = "link.json"
REPO_MARK = "tz-link"  # in a git common dir: `<inode> <the same repo's git dir on the machine the fleet lives on>`
MACHINES_FILE = "machines.json"  # in the fleet folder: machine id -> its name in this fleet. "" is the machine the fleet lives on
_ID = re.compile(r"[0-9a-f]{16}")
GUEST = "this fleet was joined with an invite, so this machine runs no daemon for it and has no copy of its log. tz brief says what you may do here"
NO = "turned this machine away: "  # starts the reason a link ended when the other machine answered and refused
WAIT = 2.0  # seconds a call may wait on the far daemon, where a local one gets milliseconds
OPEN_S = 30.0  # a line that says nothing this long before it is up is dropped and dialled again
KEEP_S = 8 * 3600.0  # a link with no new record this long closes. The next tz call opens it again
_SSH = ("-T", "-C", "-o", "ConnectTimeout=5", "-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=3")
_TARGET = re.compile(r"(?P<host>[^\s:/-][^\s:/]*):(?P<path>\S.*)")


class LinkError(RuntimeError):
    """The other machine could not be joined or reached. The text says what to do."""


def parse_target(text: str) -> tuple[str, str] | None:
    """`you@host:path` as (host, path), or None when `text` is not one (a join code has no colon)."""
    m = _TARGET.fullmatch(text.strip())
    return (m["host"], m["path"]) if m else None


def link_of(folder: str) -> dict[str, Any] | None:
    """The link record of a fleet folder whose log lives on another machine, else None."""
    try:
        with open(os.path.join(folder, LINK_FILE), encoding="utf-8") as fh:
            data = json.loads(fh.read(65_536))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not all(isinstance(data.get(k), str) for k in ("host", "sock", "here", "there")):
        return None
    return None if data["host"].startswith("-") else data  # ssh would read such a host as an option, and `-oProxyCommand=` runs a command


def _mark_of(common: str) -> str | None:
    """The path `tz join` paired this git dir with, on the machine the fleet lives on."""
    try:
        with open(os.path.join(common, REPO_MARK), encoding="utf-8") as fh:
            ino, _, path = fh.read(4200).strip().partition(" ")
        return path if path and ino == str(os.stat(common).st_ino) else None  # a copied checkout is another repo
    except (OSError, ValueError):
        return None


def linked_repo(common: str) -> str:
    """The name the fleet knows this git dir by: its path on the machine the fleet lives on, else its own path."""
    return _mark_of(common) or common


def repo_facts(root: str | None, link: dict[str, Any] | None = None, *, wait: float = 1.0) -> dict[str, Any] | None:
    """What a claim says about its repo: `name`, the folder of its git dir, and its origin and first commits when it has them.
    On a joined machine (`link`) a folder that `tz join` did not pair says which machine it is on."""
    from .process import git_common_dir

    if not root:
        return None
    common = git_common_dir(root) if os.path.exists(os.path.join(root, ".git")) else None
    name = common or os.path.realpath(root)
    if link is not None:
        name = (_mark_of(common) if common else None) or f"{link['here']}:{name}"
    return {"name": name, **({"machine": link["here"]} if link else {}), **(git_facts(root, common, wait=wait) if common else {})}


def skew_of(folder: str) -> float:
    """Seconds the other machine's clock is ahead of this one, as the link last saw it. Under two seconds is travel time."""
    try:
        with open(os.path.join(folder, CLOCK_FILE), encoding="ascii") as fh:
            ahead = float(fh.read(40))
        return ahead if 2.0 <= abs(ahead) < 1e10 else 0.0
    except (OSError, ValueError):
        return 0.0


def machine_id(home: str | None = None) -> str:
    """A random id this machine keeps, so it gets the same name each time it joins a fleet, whatever its host is called that day."""
    path = os.path.join(os.path.dirname(fleet_dir("x", home)), ".machine")
    try:
        with open(path, encoding="ascii") as fh:
            if _ID.fullmatch(got := fh.read(64).strip()):
                return got
    except (OSError, ValueError):
        pass
    os.makedirs(os.path.dirname(path), exist_ok=True)
    private(path, (new := os.urandom(8).hex()).encode())
    return new


def name_machine(folder: str, mid: str, want: str) -> tuple[str, str]:
    """(this machine's name, the name for machine `mid`) in one fleet. No two machines share one, and each keeps its own."""
    path = os.path.join(folder, MACHINES_FILE)
    lock = os.open(folder, os.O_RDONLY)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            with open(path, encoding="utf-8") as fh:
                names = {k: v for k, v in json.load(fh).items() if isinstance(v, str)}
        except (OSError, ValueError, AttributeError):
            names = {}
        was = dict(names)
        mine = names.setdefault("", short_host())
        if mid not in names:
            base, taken = re.sub(r"[^A-Za-z0-9._-]", "", want)[:40] or "machine", {n.casefold() for n in names.values()}
            names[mid] = next(n for i in range(1, 10_000) if (n := base if i == 1 else f"{base}-{i}").casefold() not in taken)
        if names != was:
            private(path, json.dumps(names).encode())
        return mine, names[mid]
    finally:
        os.close(lock)


def short_host() -> str:
    return socket.gethostname().partition(".")[0].replace(":", "") or "here"


def _repos(base: str) -> dict[str, dict[str, Any]]:
    """The git checkouts at `base` and one folder below it: relative path -> git dir, first commits and origin."""
    from .process import git_common_dir

    out: dict[str, dict[str, Any]] = {}
    try:
        inner = sorted(e.name for e in os.scandir(base) if e.is_dir() and not e.name.startswith("."))[:200]
    except OSError:
        inner = []
    for rel in (".", *inner):
        top = base if rel == "." else os.path.join(base, rel)
        if not os.path.isdir(os.path.join(top, ".git")):  # a worktree's `.git` is a file, and its repo is found by its own folder
            if rel != "." or not os.path.isfile(os.path.join(top, ".git")):
                continue
        if common := git_common_dir(top):
            facts = git_facts(top, common, wait=20.0)
            out[rel] = {"common": common, "roots": facts.get("roots") or [], "origin": facts.get("url") or ""}
    return out


def _same_repo(a: dict[str, Any], b: dict[str, Any]) -> bool:
    """The person named both folders, so one shared first commit is enough here, also for a fork."""
    return bool(set(a["roots"]) & set(b["roots"])) or bool(a["origin"] and a["origin"] == b["origin"])


# ---- the machine the fleet lives on: run by the other one over ssh ----


def host_info(path: str, home: str | None = None, *, machine: str = "", name: str = "") -> dict[str, Any]:
    """What a second machine needs to join the fleet of `path`. Holds the fleet's key, so it goes down the ssh pipe only."""
    from .auth import ensure_key, sock_path
    from .autostart import ensure_daemon, git_top, mark_fleet, resolve_repo_fleet

    base = os.path.realpath(os.path.expanduser(path))
    if not os.path.isdir(base):
        raise LinkError(f"no folder {path} there")
    base = git_top(base) or base
    fleet, root = resolve_repo_fleet(base)
    folder = fleet_dir(fleet, home)
    if link_of(folder):
        raise LinkError(f"{path} there has itself joined another machine. Join that one: {link_of(folder)['host']}")
    ensure_daemon(fleet, home=home)
    mark_fleet(root, fleet, home)
    from .. import __version__

    ours, yours = name_machine(folder, machine, name) if _ID.fullmatch(machine) else (short_host(), None)
    return {"tz": __version__, "fleet": fleet, "base": base, "sock": sock_path(folder), "name": ours, "you": yours, "key": ensure_key(folder).hex(),
            "repos": _repos(base), "ready": os.path.isfile(os.path.join(base, ".mcp.json"))}


def host_stream(fleet: str, home: str | None = None) -> int:
    """Send this fleet's log down stdout and keep its daemon up, until the other side hangs up.

    The other side says first what it has. Lines that start with `{"$` are the link's own; the rest are the log, byte for byte.
    After the stdin reader starts, leave with os._exit: returning would close stdin while that thread still holds it, and CPython aborts.
    """
    out = sys.stdout.buffer
    have = json.loads(sys.stdin.buffer.readline())
    threading.Thread(target=lambda: (sys.stdin.buffer.read(), os._exit(0)), daemon=True).start()

    def leave(code: int) -> None:
        with contextlib.suppress(OSError):
            out.flush()
        with contextlib.suppress(OSError):
            sys.stderr.flush()
        os._exit(code)

    try:
        code = _host_stream(fleet, home, have, out)
    except (BrokenPipeError, KeyboardInterrupt):
        leave(0)
    except Exception as err:
        print(f"tz link-host: {err}", file=sys.stderr)
        leave(2)
    leave(code)


def _host_stream(fleet: str, home: str | None, have: dict[str, Any], out: Any) -> int:
    from .autostart import ensure_daemon
    from .lifecycle import daemon_status

    ensure_daemon(fleet, home=home)
    folder = fleet_dir(fleet, home)

    def keep() -> None:
        if not daemon_status(fleet, home=home).get("running"):
            ensure_daemon(fleet, home=home)

    return send_log(folder, have, out, keep=keep)


# ---- the machine that joins ----


def _far(argv: list[str]) -> str:
    """The far command line. An ssh command gets no login shell, so look where the installers put tz, and use sh whatever the login shell is."""
    script = 'PATH="$HOME/.local/bin:$HOME/.cargo/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"; export PATH; exec ' + shlex.join(["tz", *argv])
    return "sh -c " + shlex.quote(script)


def _why(host: str, code: int, err: str) -> str:
    """One line on why ssh or the far tz failed, with the way out."""
    said = next((line.strip() for line in reversed(err.splitlines()) if line.strip()), "")
    if code == 255:
        if "Permission denied" in err:
            return f"{host} refused the login. tz needs an SSH key there. Run: ssh-copy-id {host}"
        if "Host key verification failed" in err:
            return f"this machine does not know {host} yet. Run: ssh {host}"
        if "resolve hostname" in err:
            return f"no machine called {host.rpartition('@')[2]} was found. Check the name, or use its IP address"
        return f"cannot reach {host} over SSH ({said or 'no answer'}). On a Mac, turn on System Settings > General > Sharing > Remote Login there"
    if code == 127:
        return f"tz is not installed on {host}. Install it there first: curl -LsSf https://thinkzero.ai/install | sh"
    if "invalid choice" in err or "unknown command" in err:
        return f"tz on {host} is too old for this. Update it there: uv tool upgrade thinkzero"
    return f"{host} said: {said.removeprefix('tz link-host: ') or f'exit {code}'}"


def _ask_host(host: str, path: str, home: str | None = None) -> dict[str, Any]:
    ssh = shlex.split(os.environ.get("TZ_SSH") or "ssh")
    asks = sys.stdin.isatty()  # a person can accept the host key or type a password; a script must not hang on it
    proc = subprocess.run([*ssh, *_SSH, *([] if asks else ["-o", "BatchMode=yes"]), host, _far(["link-host", "--machine", machine_id(home), "--as", short_host(), "--", "./" + path if path.startswith("-") else path])], stdin=None if asks else subprocess.DEVNULL, capture_output=True)
    if proc.returncode:
        raise LinkError(_why(host, proc.returncode, proc.stderr.decode("utf-8", "replace")))
    try:
        info = json.loads(proc.stdout.decode("utf-8").strip().splitlines()[-1])  # a login file may print above it
        info["fleet"], info["repos"], bytes.fromhex(info["key"])
        return info
    except (ValueError, KeyError, IndexError, TypeError):
        raise LinkError(f"{host} did not answer as tz does. Try: ssh {host} tz --version") from None


def join_machine(target: str, *, directory: str = ".", home: str | None = None) -> dict[str, Any]:
    """Make this checkout share the fleet of the same repo on another machine. Safe to run again."""
    from .autostart import git_top

    host, path = parse_target(target) or (_ for _ in ()).throw(LinkError(f"{target!r} is not user@host:path"))
    here = os.path.realpath(directory)
    here = git_top(here) or here
    info = _ask_host(host, path, home)
    fleet, there = info["fleet"], info["repos"]
    mine = _repos(here)
    pairs = [(mine[rel]["common"], there[rel]["common"]) for rel in mine if rel in there and _same_repo(mine[rel], there[rel])]
    if not pairs:
        raise LinkError(f"{here} is not a clone of {target}, so there is nothing to share. Run this inside your clone. To make one: git clone {target}")
    if (pin := set_to(here)) and pin != fleet:
        raise LinkError(_unset(pin))
    folder = fleet_dir(fleet, home)
    if link_of(folder) is None:
        with contextlib.suppress(OSError), open(os.path.join(folder, "face", "key"), "rb") as fh:
            if fh.read().hex() == info["key"]:
                raise LinkError(f"{host} is this machine, and this repo is already in fleet {fleet}. Run: tz init")
    link = {"host": host, "path": path, "sock": info["sock"], "here": info.get("you") or short_host(), "there": info["name"]}
    link = settle(fleet, link, {"key": bytes.fromhex(info["key"])}, pairs, here, home=home)
    return {**link, "fleet": fleet, "dir": here, "repos": len(pairs), "tz": info["tz"], "ready": info["ready"]}


def set_to(here: str) -> str | None:
    """The fleet this checkout is told to use by name. It wins over the mark a join leaves, so tz here would never look at the other machine."""
    from .autostart import wired_fleet

    return os.environ.get("TZ_FLEET") or wired_fleet(here)


def _unset(pin: str) -> str:
    return f"this checkout is set to fleet {pin}. First run: {'unset TZ_FLEET' if os.environ.get('TZ_FLEET') else 'tz init --remove'}"


def settle(fleet: str, link: dict[str, Any], keys: dict[str, bytes], pairs: list[tuple[str, str | None]], here: str, *, home: str | None = None) -> dict[str, Any]:
    """The part of a join that changes this machine: the fleet folder becomes a copy that follows `link`, and the repos in
    `pairs` (git dir here, its path there when known) use it. A first join that cannot connect is undone. Returns the link."""
    from .auth import ensure_face_dir
    from .autostart import _FLEET_MARK, _keep, mark_fleet, resolve_repo_fleet
    from .lifecycle import daemon_status, daemon_stop

    was = {ours: resolve_repo_fleet(os.path.dirname(ours))[0] for ours, _ in pairs}
    folder = fleet_dir(fleet, home)
    old, aside = link_of(folder), None
    if daemon_status(fleet, home=home).get("running"):
        daemon_stop(fleet, home=home)
    if old is None and os.path.isdir(folder):  # this machine's own fleet took the name (same path on both): keep it, out of the way, also when it has no log yet
        aside = f"{folder}-before-join-{time.strftime('%Y%m%d-%H%M%S')}"
        os.rename(folder, aside)
    elif old is None:  # another path, another name: that fleet stays where it is, and no tz call here reads it any more
        aside = next((d for n in was.values() if os.path.isfile(os.path.join(d := fleet_dir(n, home), "log.jsonl")) and not link_of(d)), None)
    link = {**link, "aside": aside or (old or {}).get("aside"), "was": {**was, **((old or {}).get("was") or {})}}
    os.makedirs(folder, mode=0o700, exist_ok=True)
    private(os.path.join(folder, LINK_FILE), json.dumps(link).encode())  # first: from here nothing on this machine writes a log in this folder
    ensure_face_dir(folder)
    for name, data in keys.items():
        private(os.path.join(folder, "face", name), data)
    for ours, theirs in pairs:
        ino = os.stat(ours).st_ino
        if theirs:
            _keep(os.path.join(ours, REPO_MARK), f"{ino} {theirs}\n")
        else:  # the other machine knows a clone by its origin and first commits. A pairing from an earlier join is not about this fleet
            with contextlib.suppress(OSError):
                os.unlink(os.path.join(ours, REPO_MARK))
        _keep(os.path.join(ours, _FLEET_MARK), f"{fleet} {ino}\n")
    mark_fleet(pairs[0][0], fleet, home)
    try:
        if link.get("net"):
            from ..cli.member import bare_seat
            from .netline import ask_hub

            ask_hub(fleet, bare_seat(fleet, home), [{"op": "hello"}], home=home)
        else:
            ensure_link(fleet, home=home, timeout=60.0)
    except Exception as err:
        if old is not None:
            raise
        leave_machine(here, home=home)  # the first join did not work: leave this machine as it was
        why = str(err).partition("the copy here. ")[2] or (str(err) if not isinstance(err, FarOff) else "")
        raise LinkError(f"{link['host']} answered, but the connection that carries the fleet did not come up. Nothing changed here. {why}".rstrip()) from err
    return link


def leave_machine(directory: str, *, home: str | None = None) -> dict[str, Any] | None:
    """Undo `tz join you@host:path` for the repo of `directory`: it goes back to the fleet it had. None when it never joined.

    The copied key is dropped. The copy of the log is kept under another name, and the other machine keeps the real one.
    """
    from .autostart import _FLEET_MARK, _keep, git_top, marked_fleet
    from .lifecycle import daemon_status, daemon_stop
    from .process import git_common_dir

    here = os.path.realpath(directory)
    common = git_common_dir(here)
    fleet = marked_fleet(common) if common else None
    if fleet is None and (repo := next(iter(_repos(git_top(here) or here).values()), None)):  # a folder of repos
        fleet = marked_fleet(repo["common"])
    folder = fleet_dir(fleet, home) if fleet else ""
    if not fleet or not (link := link_of(folder)):
        return None
    was = link.get("was") or {}
    for ours, name in was.items():
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(ours, REPO_MARK))
        if marked_fleet(ours) == fleet:
            _keep(os.path.join(ours, _FLEET_MARK), f"{name} {os.stat(ours).st_ino}\n")
    if daemon_status(fleet, home=home).get("running"):
        daemon_stop(fleet, home=home)
    for name in (os.path.join("face", "key"), os.path.join("face", "machine.key"), LINK_FILE):
        with contextlib.suppress(OSError):
            os.unlink(os.path.join(folder, name))
    copy = None
    if os.path.isfile(os.path.join(folder, "log.jsonl")):
        copy = f"{folder}-copy-{time.strftime('%Y%m%d-%H%M%S')}"
        os.rename(folder, copy)
    else:  # the join never got as far as a copy, and it moved what was here before aside, so all of this is its own
        shutil.rmtree(folder, ignore_errors=True)
    if (aside := link.get("aside")) and aside.startswith(f"{folder}-before-join-") and os.path.isdir(aside):
        os.rename(aside, folder)
    return {"host": link["host"], "there": link["there"], "copy": copy, "fleet": next(iter(was.values()), None)}


class FarOff(EnvError):
    """The machine this fleet lives on does not answer. Reads can use the copy of the log here."""


def patience(folder: str) -> tuple[float, float]:
    """Seconds to wait for one answer, and for the link to come back. Short for a while after a wait that failed, so
    every call does not pay for a machine that is off. The link keeps trying by itself."""
    try:
        down = time.time() - os.path.getmtime(os.path.join(folder, "link.down")) < 30
    except OSError:
        down = False
    return (0.5, 2.0) if down else (WAIT, 4.0)


def ensure_link(fleet: str, *, home: str | None = None, timeout: float | None = None) -> dict[str, Any]:
    """The link's `ensure_daemon`: return once the far daemon answers on the local socket."""
    from .auth import sock_path
    from .autostart import _child_env, _socket_alive, daemon_command
    from .lifecycle import daemon_status
    from .process import popen_detached

    folder = fleet_dir(fleet, home)
    if (link_of(folder) or {}).get("net"):
        raise LinkError(GUEST)
    probe, usual = patience(folder)
    timeout, down = usual if timeout is None else timeout, os.path.join(folder, "link.down")
    host, sock, log = (link_of(folder) or {}).get("host", "the other machine"), sock_path(folder), os.path.join(folder, "stand.log")
    began, until = time.time(), time.monotonic() + timeout
    proc, held, poked = None, False, False
    lock_fd = os.open(os.path.join(folder, "daemon.lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        while (left := until - time.monotonic()) > 0:
            st = daemon_status(fleet, home=home)
            if st.get("running") and _socket_alive(sock, min(probe, left)):
                with contextlib.suppress(OSError):
                    os.unlink(down)
                if proc is not None:
                    threading.Thread(target=proc.wait, daemon=True).start()
                return {"ok": True, "fleet": fleet, "pid": st.get("pid"), "socket": sock, "spawned": proc is not None, "dir": folder}
            if not held:  # one call at a time opens the link. The others watch for it, each for no longer than its own limit
                try:
                    fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    held = True
                except OSError:
                    time.sleep(0.05)
                    continue
                if _mtime(down) > began:
                    break  # the call before this one tried while this one waited: take its answer
                continue  # look again before touching anything: that call may have opened it
            if not poked:
                poked = True
                with contextlib.suppress(OSError), open(os.path.join(folder, "link.poke"), "w"):
                    pass  # a link that is waiting, or stuck, tries again now
            if not st.get("running") and (proc is None or proc.poll() is not None):
                if proc is not None:
                    break
                proc = popen_detached(daemon_command(fleet, home), log, _child_env())
            time.sleep(0.05)
        if held:  # before the lock goes, so the next call in line finds this answer
            with contextlib.suppress(OSError), open(down, "w"):
                os.utime(down)
    finally:
        os.close(lock_fd)
    said = ""
    with contextlib.suppress(OSError), open(log, "rb") as fh:
        fh.seek(max(0, os.path.getsize(log) - 600))
        said = next((ln.removeprefix("tz stand-serve: ") for ln in reversed(fh.read().decode("utf-8", "replace").splitlines()) if ln.strip()), "")
    said = "" if said.startswith("link: up") else said.partition("trying again. ")[2] or said
    if said.startswith(NO):
        raise FarOff(f"{(link_of(folder) or {}).get('there', host)} {said}. Nothing was written. Reads still work from the copy here")
    raise FarOff(f"this fleet lives on {host}, which does not answer, so nothing was written. Reads still work from the copy here. {said}".rstrip())


def serve_link(fleet: str, *, home: str | None = None) -> None:
    """Foreground link for one joined fleet, in the daemon's place. The first try must work; after that a dropped line is retried."""
    from .auth import ensure_face_dir, sock_path
    from .lifecycle import acquire_pid_lock, release_pid_lock

    folder = fleet_dir(fleet, home)
    link = link_of(folder)
    if link is None:
        raise LinkError(f"{folder} has no link")
    if link.get("net"):
        raise LinkError(GUEST)
    ensure_face_dir(folder)
    lock_fd = acquire_pid_lock(folder, fleet)
    line = SshLine(fleet, folder, link, sock_path(folder))
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: line.hang_up(final=True))
    try:
        delay, was_up = 0.5, False
        while not line.done:
            asked = time.time()  # from before the dial: a call that came while it was failing counts too
            up, why = line.run()
            if line.done:
                return
            if line.barred or not (up or was_up):
                raise LinkError(why)
            was_up, delay = True, 0.5 if up else min(delay * 2, 30.0)
            print(f"link: lost {link['host']}, trying again. {why}", file=sys.stderr, flush=True)
            until = time.monotonic() + delay
            while not line.done and time.monotonic() < until and _mtime(os.path.join(folder, "link.poke")) < asked:
                time.sleep(0.1)
    finally:
        line.hang_up(final=True)
        release_pid_lock(lock_fd)


def _mtime(path: str) -> float:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return 0.0


class Line:
    """One connection at a time to the machine the fleet lives on. It keeps the log copy, and serves the daemon's socket here
    while it is up. A subclass says how to dial, how to hang up, and how the socket opens once the copy is whole."""

    def __init__(self, fleet: str, folder: str, link: dict[str, Any], sock: str) -> None:
        self.fleet, self.folder, self.link, self.sock = fleet, folder, link, sock
        self.wait_sock = os.path.join(os.path.dirname(sock), "ln") if not sock.endswith(".sock") else sock[:-5] + ".ln"  # the socket is made here, and takes the real name once the copy is whole
        self.done = False
        self.up_t: float | None = None  # when this connection came up, on the clock file times use

    def dial(self, have: dict[str, Any]) -> Callable[[], bytes]:
        """Connect, say what the copy holds, and return what reads the next bytes (b"" at the end)."""
        raise NotImplementedError

    def open_door(self) -> None:
        """Serve `self.sock`: the copy is whole."""
        raise NotImplementedError

    def drop(self) -> None:
        """Close the connection, if there is one. Any thread may call it, more than once."""
        raise NotImplementedError

    def why(self, said: str) -> str:
        """One line on why the connection ended. `said` is the error on this side, if any."""
        return said

    def hang_up(self, *, final: bool = False) -> None:
        self.done = self.done or final
        self.drop()
        with contextlib.suppress(OSError):
            os.unlink(self.sock)

    def run(self) -> tuple[bool, str]:
        """Hold one connection until it drops. Returns (did it come up, why it ended)."""
        self.hang_up()
        self.up_t = None
        copy, said, over, heard = LogCopy(self.folder), "", threading.Event(), [time.monotonic()]
        try:
            read = self.dial(copy.have)
            threading.Thread(target=self._close_when_quiet, args=(over, heard), daemon=True).start()
            while chunk := read():
                heard[0] = time.monotonic()
                if copy.take(chunk):
                    self.open_door()
                    self.up_t = time.time()
                    print(f"link: up, {self.link['host']} fleet {self.fleet}", file=sys.stderr, flush=True)
        except (OSError, ValueError, LinkError) as err:
            said = str(err) if isinstance(err, LinkError) else f"{type(err).__name__}: {err}"
        finally:
            over.set()
            self.hang_up()
            copy.close()
        return copy.ready, self.why(said)

    def _close_when_quiet(self, over: threading.Event, heard: list[float]) -> None:
        while not over.wait(0.25):
            if self.up_t is None and time.monotonic() - heard[0] > OPEN_S:
                return self.hang_up()  # the other machine took the call and then said nothing
            if time.monotonic() - heard[0] > KEEP_S:
                return self.hang_up(final=True)
            if self.up_t is not None and _mtime(os.path.join(self.folder, "link.poke")) > self.up_t:
                return self.hang_up()  # up, yet a tz call got no answer through it: a laptop woke or changed networks. Dial again now


class SshLine(Line):
    """One ssh process: the socket forward and the log copy."""

    def __init__(self, fleet: str, folder: str, link: dict[str, Any], sock: str) -> None:
        super().__init__(fleet, folder, link, sock)
        self.proc: subprocess.Popen[bytes] | None = None
        self.said: list[bytes] = []
        self.ears: threading.Thread | None = None
        self.barred = False  # ssh logged in, and the far sshd will not carry a socket: no later try can work

    def dial(self, have: dict[str, Any]) -> Callable[[], bytes]:
        ssh = shlex.split(os.environ.get("TZ_SSH") or "ssh")
        proc = self.proc = subprocess.Popen(
            [*ssh, *_SSH, "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes", "-o", "StreamLocalBindUnlink=yes", "-L", f"{self.wait_sock}:{self.link['sock']}",
             self.link["host"], _far(["link-host", "--stream", "--fleet", self.fleet])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        assert proc.stdin and proc.stdout and proc.stderr
        said, err, fd = [], proc.stderr, proc.stdout.fileno()  # type: list[bytes], Any, int

        def hear() -> None:
            for line in err:
                said.append(line)
                if b"open failed: administratively prohibited" in line:  # said at the first call through the socket, and the log copy goes on as if all were well
                    self.barred = True
                    proc.terminate()

        self.said, self.ears = said, threading.Thread(target=hear, daemon=True)
        self.ears.start()
        proc.stdin.write(json.dumps(have).encode() + b"\n")
        proc.stdin.flush()
        return lambda: os.read(fd, 1 << 20)

    def open_door(self) -> None:
        os.rename(self.wait_sock, self.sock)

    def drop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            self.proc.terminate()
        with contextlib.suppress(OSError):
            os.unlink(self.wait_sock)

    def why(self, said: str) -> str:
        code = self.proc.wait() if self.proc is not None else 0
        if self.ears is not None:
            self.ears.join(1.0)
        if self.barred:
            return (f"the SSH server on {self.link['host']} refused to forward a socket. There, set AllowStreamLocalForwarding yes in sshd_config, "
                    "or take no-port-forwarding or restrict off this key in ~/.ssh/authorized_keys")
        return _why(self.link["host"], code, b"".join([*self.said, said.encode()]).decode("utf-8", "replace"))
