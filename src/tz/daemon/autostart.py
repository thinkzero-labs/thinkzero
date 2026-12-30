"""Repo-scoped auto-daemon, zero-join local seats, and self-healing TTL leases."""

from __future__ import annotations

import contextlib
import contextvars
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import socket
import stat
import sys
import threading
import time
from typing import Any, Iterator

from ..core.types import SYSTEM_NAMES, overlap_scope, valid_name
from .paths import default_home, fleet_dir, session_id
from .process import git_common_dir, popen_detached
from .auth import sock_path as _face_sock

DEFAULT_TTL = 120.0
LOCAL_ROLE = "local"
_HASH_CAP = 2_000_000
_LEASE_READ_CAP = 16 * 1_048_576  # an older build's unpruned file still loads, then prunes
_LEASE_WRITE_CAP = 1_048_576
_LEASE_PATHS = 64
_STALE_KEEP_S = 86_400.0


def _agent_name(raw: str) -> str | None:
    cleaned = "".join(c if c.isalnum() or c in "._-" else "-" for c in raw.strip())
    cleaned = cleaned.strip(".-_")[:64]
    if not cleaned or not cleaned[0].isalnum():
        cleaned = ("a" + cleaned)[:64]
    return cleaned if valid_name(cleaned) else None


_CONS, _VOWELS = "bdfghjklmnprstvz", "aeiou"
_NOT_NAMES = frozenset(("penis", "semen", "nazis", "rapes", "homos", "pubes", "negro", "kikes"))


def _five(raw: str, n: int) -> str:
    """Pure. The n-th 5 letter name for an id, consonant and vowel in turn so it can be said aloud."""
    h = hashlib.sha256(f"{raw}\n{n}".encode()).digest()
    return "".join((_CONS if i % 2 == 0 else _VOWELS)[h[i] % len(_CONS if i % 2 == 0 else _VOWELS)] for i in range(5))


_AUTO_NAME = re.compile(r"sh\d+|session-[0-9a-f-]+|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f-]+")  # what a shell or session gets with no TZ_AGENT


def given_names(home: str | None = None) -> set[str]:
    """The 5 letter names assigned_name gave out under `home`."""
    try:
        return set(os.listdir(os.path.join(os.path.abspath(home if home is not None else default_home()), ".names")))
    except OSError:
        return set()


def is_auto_name(name: str, given: set[str]) -> bool:
    """A name tz made for a session, not one a person or a program chose."""
    return bool(_AUTO_NAME.fullmatch(name)) or name in given


def assigned_name(raw: str, home: str | None = None) -> str:
    """The 5 letter seat name of a session id: the same id gets the same name on every fleet of this machine.

    `<home>/.names/<name>` holds the id's hash, so a second id that lands on a taken name gets its next one.
    With no folder to write to, the first name is used as it is.
    """
    owner, folder = hashlib.sha256(raw.encode()).hexdigest(), os.path.join(os.path.abspath(home if home is not None else default_home()), ".names")
    first = None
    for n in range(32):
        name = _five(raw, n)
        if name in _NOT_NAMES:
            continue
        first, spot = first or name, os.path.join(folder, name)
        try:
            with open(spot, encoding="utf-8") as f:
                if f.read().strip() == owner:
                    return name
            continue  # another id owns it
        except FileNotFoundError:
            pass
        except OSError:
            continue
        tmp = f"{spot}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            os.makedirs(folder, mode=0o700, exist_ok=True)
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(owner)
            try:
                os.link(tmp, spot)  # the name appears with its owner already in it, so no reader sees it empty
                return name
            finally:
                os.unlink(tmp)
        except FileExistsError:
            try:
                with open(spot, encoding="utf-8") as f:
                    if f.read().strip() == owner:
                        return name
            except OSError:
                pass
        except OSError:
            return name  # no folder to write to: this name is free as far as can be seen
    return f"{first}{int(owner[:6], 16) % 1000}"  # every name tried is another id's: a longer one, still the same for this id


_HARNESS_ENV = ("TZ_SESSION", "TZ_HARNESS", "TZ_HARNESS_PID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID", "CODEX_SHELL", "PI_CODING_AGENT",
                "HERMES_SESSION_ID", "OPENCODE_SESSION_ID", "QWEN_CODE_SESSION_ID", "CRUSH_SESSION_ID")


def os_user() -> str | None:
    """The OS user name, cleaned into a seat name. None when there is no usable one."""
    try:
        import pwd

        raw = pwd.getpwuid(os.getuid()).pw_name
    except (ImportError, KeyError, OSError):
        raw = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    name = _agent_name(raw) if raw.strip() else None
    return None if name in SYSTEM_NAMES else name  # `coach` and the program's own name are refused as a seat: fall back to an ordinary one


def person_seats(fleet: str, home: str | None = None) -> tuple[str, ...]:
    """The seats the person at this computer writes as on this fleet, the one the Fleet page uses first: the name they last gave
    `tz fleet --me` (kept in the page's own file), then the OS user name."""
    from .paths import fleet_log_path

    try:
        with open(os.path.join(os.path.dirname(fleet_log_path(fleet, home)), "page.json"), encoding="utf-8") as f:
            kept = json.load(f)["me"]
        kept = kept if isinstance(kept, str) and valid_name(kept) and kept.lower() not in {"human", *SYSTEM_NAMES} else None
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        kept = None
    return tuple(dict.fromkeys(name for name in (kept, os_user()) if name))


def first_name() -> str:
    """What agents may call the person at this computer: "ada" when the seat is `adalovelace`. It may be someone else's name, so the page asks before it reads for it."""
    try:
        import pwd

        return (pwd.getpwuid(os.getuid()).pw_gecos.split(",")[0].split() or [""])[0].lower()
    except (ImportError, KeyError, OSError):
        return ""


def person_names(fleet: str, home: str | None = None) -> tuple[str, ...]:
    """What agents may call the person at this computer in their notes, lower case: the name they gave the Fleet page, their seats and their first name.
    Good for a hint to an agent only. It gives nobody the person's say."""
    from .paths import fleet_log_path

    try:
        with open(os.path.join(os.path.dirname(fleet_log_path(fleet, home)), "page.json"), encoding="utf-8") as f:
            also = json.load(f)["also"]
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        also = ""
    names = [*person_seats(fleet, home), also if isinstance(also, str) else "", first_name()]
    return tuple(dict.fromkeys(n.lower() for n in names if len(n) > 1 and valid_name(n) and n.lower() not in {"human", "root", "user", "admin", *SYSTEM_NAMES}))


def person_name() -> str | None:
    """The seat name of the person at a bare terminal: the OS user name. None for anything that is not a person typing.

    A person typing has a terminal on stdin and no harness marker. Such a shell gets one stable name (`tz steer`
    reads "from <name>") instead of a new one per tab. A program with no `TZ_AGENT` (an agent from a harness tz does
    not know, a script, cron) has no terminal on stdin, so it keeps a made-up name and cannot write as the person.
    """
    if any(os.environ.get(k, "").strip() for k in _HARNESS_ENV):
        return None
    try:
        if not sys.stdin.isatty():
            return None
    except (AttributeError, ValueError, OSError):
        return None
    return os_user()


def auto_session_name(session: str | None = None, home: str | None = None) -> str:
    """The local seat name, with no join code. `$TZ_AGENT` wins. A bare terminal is its person, by OS user name.

    A harness session id gets its 5 letter name. A shell with neither is `sh<pid>`.
    """
    if (raw := os.environ.get("TZ_AGENT")) and raw.strip() and (name := _agent_name(raw)):
        return name
    if session is None and (name := person_name()):
        return name
    if (raw := session if isinstance(session, str) and session.strip() else session_id()):
        return assigned_name(raw.strip(), home)
    return _agent_name(f"sh{os.getppid()}") or "local"


def saved_seat_ok(name: str | None) -> bool:
    """May a caller reuse this saved seat? The person's seat only goes to a caller that is the person right now.

    A tab id outlives the process that saved it: a harness inheriting `TERM_SESSION_ID` must not get the person's seat.
    """
    return bool(name) and (name != os_user() or person_name() is not None)


def session_seat(fleet: str, session: str | None = None, home: str | None = None) -> str:
    """The seat a harness session acts as, the same for its hook and its shell.

    `$TZ_AGENT` wins. A person at a bare terminal is next, whatever the tab saved. A hook rarely has `TZ_AGENT`, so
    next comes the seat the session's CLI or MCP relay joined as.
    """
    sess = session or session_id()
    if not os.environ.get("TZ_AGENT") and sess:
        from ..cli.client import session_agent

        if (saved := session_agent(fleet, sess, joined=True)) and (name := _agent_name(saved)):
            return name  # a seat joined with a code is the tab's seat, for the person too: the daemon writes as it
        if not (session is None and person_name()) and (saved := session_agent(fleet, sess)) and (name := _agent_name(saved)) and saved_seat_ok(name):
            return name
    return auto_session_name(session, home)


def harness_pid() -> int | None:
    """`$TZ_HARNESS_PID` when it names a live long-lived harness, else None.

    An agent's shell call or hook is one-shot, so its parent PID dies when the call returns.
    Such leases live by TTL alone, renewed by any `tz` call or hook from the same seat.
    """
    raw = os.environ.get("TZ_HARNESS_PID", "")
    pid = int(raw) if raw.isdigit() else 0
    return pid if pid > 1 and _pid_alive(pid) else None


_SHELLS = frozenset(("sh", "bash", "zsh", "dash", "ksh", "fish", "env"))


def hook_pid() -> int | None:
    """The process of the session an edit hook runs for, so its claims end when that window is killed: no SessionEnd hook
    runs then. The nearest parent that is no shell, and only one known to live as long as its session: Claude Code or the
    `codex` in a terminal. None for the rest, whose claims live by TTL alone as before. A Codex app-server outlives its windows."""
    import subprocess

    def ps(pid: int, what: str) -> str:
        return subprocess.run(["ps", "-ww", "-o", what, "-p", str(pid)], stdin=subprocess.DEVNULL, capture_output=True, text=True, errors="replace", timeout=1.0).stdout.strip()

    if pid := harness_pid():
        return pid
    pid, claude = os.getppid(), os.environ.get("CLAUDE_PID", "")
    try:
        for _ in range(4):
            if pid <= 1:
                return None
            if str(pid) == claude:
                return pid
            up, _, command = ps(pid, "ppid=,comm=").partition(" ")
            verb = os.path.basename(command.strip()).lstrip("-")
            if verb not in _SHELLS:
                if claude.isdigit() and _pid_alive(int(claude)):
                    return None  # an agent another live session started: that one may go on with the file
                return pid if verb == "claude" or (verb == "codex" and "app-server" not in ps(pid, "args=")) else None
            pid = int(up)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def git_top(path: str) -> str | None:
    """Nearest folder holding `.git` at or above a file or folder, or None. Stat only, no git call.

    Every door spells a file relative to this folder, so the hook and `tz claim` agree from any cwd.
    """
    here = os.path.realpath(path)
    if not os.path.isdir(here):
        here = os.path.dirname(here)
    while True:
        if os.path.lexists(os.path.join(here, ".git")):
            return here
        up = os.path.dirname(here)
        if up == here:
            return None
        here = up


def worktree_root(path: str | None) -> str:
    """Nearest folder holding `.git` (a worktree top), else the path itself."""
    start = os.path.realpath(path or os.getcwd())
    return git_top(start) or start


def _pid_alive(pid: object) -> bool:
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


_FLEET_OWNER = "repo-owner"  # in the fleet folder: `<inode> <path>` of the git dir (or plain folder) the fleet belongs to
_FLEET_MARK = "tz-fleet"  # in the git common dir: `<fleet name> <inode of that dir>`


def marked_fleet(common: str) -> str | None:
    """The fleet name a repo was first given, if the mark still belongs to this git dir.

    A moved repo keeps its inode, so it keeps its fleet. A copy gets a new inode, so it gets its own.
    """
    try:
        with open(os.path.join(common, _FLEET_MARK), encoding="utf-8") as fh:
            name, _, ino = fh.read(200).strip().partition(" ")
        return name if valid_name(name) and ino == str(os.stat(common).st_ino) else None
    except (OSError, ValueError):
        return None


def _repo_names(common: str) -> tuple[str, str]:
    """The fleet name from the path alone, and the one used when another repo already owns that name."""
    try:
        ino = os.stat(common).st_ino
    except OSError:
        ino = 0
    plain, fresh = (hashlib.sha256(text.encode("utf-8")).hexdigest()[:12] for text in (common, f"{common}\0{ino}"))
    return f"repo-{plain}", f"repo-{fresh}"


def fleet_owner(name: str, home: str | None = None) -> tuple[str, str]:
    """`(inode, path)` of the folder a fleet was made for, or `("", "")` when it has no owner record."""
    try:
        with open(os.path.join(fleet_dir(name, home), _FLEET_OWNER), encoding="utf-8") as fh:
            ino, _, path = fh.read(4200).strip().partition(" ")
        return ino, path
    except (OSError, ValueError):
        return "", ""


def _owned_by_other(name: str, common: str, home: str | None = None) -> bool:
    """True when the fleet folder says a different git dir (by inode) took this name first."""
    try:
        owner = fleet_owner(name, home)[0]
        return bool(owner) and owner != str(os.stat(common).st_ino)
    except OSError:
        return False


def _folder_name(folder: str) -> str:
    """The fleet name of a folder outside git, from its path."""
    return f"dir-{hashlib.sha256(folder.encode('utf-8')).hexdigest()[:12]}"


def folder_fleet(common: str, home: str | None = None) -> str | None:
    """The fleet this folder had before `git init` made it a repo, if it had one.

    Its hooks name that fleet, so a new one would split the agents from the shell.
    """
    top, leaf = os.path.split(common)
    if leaf != ".git":
        return None
    name = _folder_name(top)
    owner = fleet_owner(name, home)
    if not owner[1]:  # set up by a tz that did not write down the owner yet
        return name if os.path.isdir(fleet_dir(name, home)) else None
    try:  # `mark_fleet` hands the fleet from the folder to its git dir. Both count, for a call that comes in between
        return name if owner[0] == str(os.stat(top).st_ino) or owner == (str(os.stat(common).st_ino), common) else None
    except OSError:
        return None


def _keep(path: str, text: str) -> None:
    """Write `text` to `path` unless it is there already or the folder is missing. Fail open."""
    tmp = f"{path}.{os.getpid()}"
    try:
        if not os.path.isdir(os.path.dirname(path)):
            return
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                if fh.read(len(text) + 1) == text:
                    return
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)


def mark_fleet(common: str, name: str, home: str | None = None, *, named_init: bool = False) -> None:
    """Remember this repo's fleet: the mark in the git dir, the owner inode in the fleet folder.

    Fail open: a read-only git dir just keeps the path-derived name.
    """
    try:
        ino = os.stat(common).st_ino
        owner = os.path.join(fleet_dir(name, home), _FLEET_OWNER)
    except (OSError, ValueError):
        return
    from .remote import link_of, linked_repo

    now = marked_fleet(common)
    if not named_init and now != name and (linked_repo(common) != common or (now and link_of(fleet_dir(now, home)))):
        return  # it joined another machine's fleet: a look at its old one with --fleet must not take it back
    adopted = now in (None, name) and name == folder_fleet(common, home)
    if named_init or adopted or name in _repo_names(common):
        _keep(os.path.join(common, _FLEET_MARK), f"{name} {ino}\n")
    elif name != _folder_name(common) and now != name:
        return  # a named fleet, not this folder's own
    if not named_init and (adopted or not _owned_by_other(name, common, home)):  # first folder to use the name owns it; a move updates the path
        _keep(owner, f"{ino} {common}\n")


def follow_move(fleet: str, cwd: str | None, home: str | None = None) -> None:
    """After the repo moved, point the fleet folder at its new path. A read and a stat when nothing moved."""
    ino, path = fleet_owner(fleet, home)
    try:
        if not path or str(os.stat(path).st_ino) == ino:
            return
    except OSError:
        pass
    if common := git_common_dir(os.path.realpath(cwd or os.getcwd())):
        mark_fleet(common, fleet, home)  # writes only when this git dir is the owner by inode


def _named_fleet(parts: object) -> str | None:
    """The value after `--fleet` in a command line or argv list, if it is a valid fleet name."""
    try:
        argv = shlex.split(parts) if isinstance(parts, str) else [str(p) for p in parts] if isinstance(parts, list) else []
    except ValueError:
        return None
    name = argv[argv.index("--fleet") + 1] if "--fleet" in argv[:-1] else None
    return name if name and valid_name(name) and not name.startswith(("repo-", "dir-")) else None


def _search_folders(here: str) -> list[str]:
    """Folders from `here` (and its git common repo) upward, stopping before `$HOME` and system temp roots."""
    import tempfile
    from .._home import user_home

    stops = {os.path.realpath(p) for p in (os.environ.get("HOME"), tempfile.gettempdir(), "/tmp", "/var/tmp") if p}
    with contextlib.suppress(Exception):
        stops.add(os.path.realpath(user_home()))
    seeds = [here, worktree_root(here)]
    if common := git_common_dir(here):
        seeds.append(os.path.dirname(os.path.realpath(common)))
    seen: list[str] = []
    for start in seeds:
        cur = os.path.realpath(start)
        while cur and cur not in stops and os.path.dirname(cur) != cur:
            if cur not in seen:
                seen.append(cur)
            cur = os.path.dirname(cur)
    return seen


def wired_fleet(cwd: str | None = None) -> str | None:
    """The named fleet `tz init` wired this folder, its worktree top, or an enclosing workspace to.

    A baked `repo-`/`dir-` name is skipped: the folder's own name is derived fresh, so a copied repo gets its own.
    """
    here = os.path.realpath(cwd or os.getcwd())
    for folder in _search_folders(here):
        for rel in (".mcp.json", os.path.join(".claude", "settings.local.json")):
            try:
                with open(os.path.join(folder, rel), encoding="utf-8") as fh:
                    data = json.loads(fh.read(1_048_576))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            if rel == ".mcp.json":
                spec = (data.get("mcpServers") or {}).get("tz") if isinstance(data.get("mcpServers"), dict) else None
                if isinstance(spec, dict):
                    env = spec.get("env") if isinstance(spec.get("env"), dict) else {}
                    name = _named_fleet(["--fleet", env["TZ_FLEET"]]) if isinstance(env.get("TZ_FLEET"), str) else _named_fleet(spec.get("args"))
                    if name:
                        return name
                continue
            hooks = data.get("hooks") if isinstance(data.get("hooks"), dict) else {}
            for entry in hooks.get("PreToolUse") or []:
                for h in (entry.get("hooks") or []) if isinstance(entry, dict) else []:
                    cmd = h.get("command") if isinstance(h, dict) else None
                    if isinstance(cmd, str) and " hook --fleet " in cmd and (name := _named_fleet(cmd)):
                        return name
    return None


def resolve_repo_fleet(cwd: str | None = None, *, fleet: str | None = None, wired: bool = True, root_needed: bool = True) -> tuple[str, str]:
    """Return `(fleet_name, identity_root)`.

    Worktrees of one repo share `repo-<sha12>` of the git common dir, kept in a mark
    there so a moved repo keeps its fleet. Outside git, the name is `dir-<sha12>` of
    the cwd, and a later `git init` there keeps it. An explicit `fleet` argument wins, then `$TZ_FLEET`, then the fleet
    `tz init` wired this folder to (skip that with `wired=False`). A caller that drops the root
    (`root_needed=False`) and names the fleet skips the two git calls that find it.
    """
    here = os.path.realpath(cwd or os.getcwd())
    named = bool(fleet or os.environ.get("TZ_FLEET"))
    common = None if named and not root_needed else git_common_dir(here)
    root = common or here
    override = fleet if fleet else os.environ.get("TZ_FLEET")
    if override:
        if not valid_name(override):
            raise ValueError(f"invalid fleet name: {override!r}")
        return override, root
    if wired and (name := wired_fleet(here)):
        return name, root
    if common and (kept := marked_fleet(common)):
        return kept, root
    if common and (kept := folder_fleet(common)):
        return kept, root  # tz was here before git
    if common:
        plain, fresh = _repo_names(common)
        return (fresh if _owned_by_other(plain, common) else plain), root  # a moved repo keeps the old path's name
    return _folder_name(root), root


def _pkg_parent() -> str:
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def _child_env() -> dict[str, str]:
    env = dict(os.environ)
    parent = _pkg_parent()
    parts = [p for p in env.get("PYTHONPATH", "").split(os.pathsep) if p]
    if parent not in parts:
        env["PYTHONPATH"] = os.pathsep.join([parent, *parts])
    return env


def _check_socket_access(path: str, folder: str) -> None:
    """Raise an actionable EnvError when a sandbox or directory permissions block the stand socket."""
    from .checks import EnvError

    try:
        st = os.lstat(path)
    except PermissionError as err:
        raise EnvError(
            f"sandbox or permissions blocked access to the stand socket {path} ({err.strerror}). "
            f"Allow {folder} in your sandbox, or run tz outside the sandbox (a different TZ_HOME opens separate state)"
        ) from None
    except OSError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        return
    probe = None
    try:
        probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # Claude Code's sandbox on Linux refuses this call already
        probe.settimeout(0.05)
        probe.connect(path)
    except PermissionError as err:
        from ..cli.sandbox import claude_fix

        raise EnvError(
            f"sandbox or permissions blocked access to the live stand socket {path} ({err.strerror}). "
            f"Reads still work from the log; a write needs the socket. In Claude Code and Codex, tz's own tools run outside the sandbox: claim, done, and put (key ask/<seat> asks, reply/<seat> answers). "
            f"To let the shell through, the person {claude_fix(path)} in Claude Code, or sets network_access = true under [sandbox_workspace_write] in Codex. tz doctor prints the exact lines. "
            f"Do not point TZ_HOME elsewhere to dodge this: that opens a separate fleet"
        ) from None
    except OSError:
        return
    finally:
        if probe is not None:
            probe.close()


def _socket_alive(path: str, timeout: float = 0.05) -> bool:
    if not os.path.exists(path):
        return False
    try:
        from ..hooks.install import check_socket_health
    except Exception:
        return False
    try:
        ok, _ms = check_socket_health(path, timeout=timeout)
    except Exception:
        return False
    return bool(ok)


def _drop_stale_socket(path: str) -> None:
    """Unlink a dead AF_UNIX socket. Live sockets and non-sockets stay put."""
    try:
        st = os.lstat(path)
    except OSError:
        return
    if not stat.S_ISSOCK(st.st_mode):
        return
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.05)
    try:
        probe.connect(path)
    except OSError as err:
        if err.errno in (errno.ECONNREFUSED, errno.ENOENT) or isinstance(err, ConnectionRefusedError):
            try:
                os.unlink(path)
            except OSError:
                pass
    finally:
        probe.close()


def kick_daemon(fleet: str, home: str | None = None) -> bool:
    """Start this repo's stand again without waiting for it. For the hook, after an idle exit.

    Only for a fleet that an earlier call made for a repo (it has an owner record). Never raises.
    """
    try:
        from .lifecycle import daemon_status

        folder = fleet_dir(fleet, home)
        if not fleet_owner(fleet, home)[1] or daemon_status(fleet, home=home, seq=False).get("running"):
            return False
        lock_fd = os.open(os.path.join(folder, "daemon.lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            popen_detached(daemon_command(fleet, home, check=False), os.path.join(folder, "stand.log"), _child_env())
            return True
        finally:
            os.close(lock_fd)
    except Exception:
        return False


def _idle_seconds() -> str:
    """`$TZ_IDLE_EXIT` in seconds, 0 to keep the stand up. Default 900."""
    try:
        return f"{max(0.0, float(os.environ.get('TZ_IDLE_EXIT', '900'))):g}"
    except ValueError:
        return "900"


def serve_auto_stand(fleet: str, *, home: str | None = None, grace: float = 120.0, idle: float = 900.0) -> None:
    """Foreground stand for one repo fleet: CollisionRules, score on, local steer role."""
    from ..core.sync import CollisionRules
    from .lifecycle import AUTO_PROGRAM, Daemon, Program

    if not valid_name(fleet):
        raise ValueError(f"invalid fleet name: {fleet!r}")
    from .remote import link_of, serve_link

    if link_of(fleet_dir(fleet, home)):
        return serve_link(fleet, home=home)
    opts = {**_AUTO_OPTIONS, "rules": CollisionRules()}
    Daemon(Program(path=AUTO_PROGRAM, name=fleet, fleet=opts), home=home, grace=grace, idle=idle, auto=True).run()


_AUTO_OPTIONS: dict[str, Any] = {"captains": ["lead"], "score": True, "rights": {LOCAL_ROLE: ["view", "steer"]}}


def daemon_command(fleet: str, home: str | None = None, *, check: bool = True) -> list[str]:
    """The command that starts this fleet's stand: `tz up <its program>` when it was started from one, else the auto stand.

    A fleet started from a program file pins options the auto stand does not have, so the auto stand
    would refuse its log. With `check`, that case fails here with the command to run.
    """
    from .lifecycle import ConfigMismatchError, check_pinned_config, program_sha, recorded_program, trusted_program
    from .checks import EnvError

    folder = fleet_dir(fleet, home)
    from .remote import link_of

    linked = link_of(folder) is not None  # the daemon and its program are on the other machine
    prog = None if linked else recorded_program(folder)
    if prog and os.path.isfile(prog):
        if not trusted_program(folder, fleet, prog):
            why = "is not the one it was last started from. A pull or another branch can change it" if program_sha(folder) else "is not one tz has a record of yet"
            raise EnvError(
                f"fleet {fleet!r} is down and its program file {prog} {why}. It is code, so tz did not run it. Read it, then start it once: "
                f"tz up {shlex.quote(prog)} --daemon. After that tz starts it again by itself"
            )
        cmd = [sys.executable, "-P", "-m", "tz", "up", prog, "--grace", "120", "--expect", fleet]
    else:
        if (check and not linked) or prog:
            try:
                check_pinned_config(os.path.join(folder, "log.jsonl"), _AUTO_OPTIONS)
            except ConfigMismatchError:
                why = f"its program file {prog} is gone" if prog else "was started from a program file, so tz cannot start it on its own yet"
                raise EnvError(
                    f"fleet {fleet!r} is down and {why}. Start it once: tz up <its program.py> --daemon. After that tz starts it again by itself"
                ) from None
            except Exception:
                pass  # an unreadable log is the stand's to report
        cmd = [sys.executable, "-P", "-m", "tz", "stand-serve", "--fleet", fleet, "--grace", "120", "--idle", _idle_seconds()]
    if home is not None:
        cmd += ["--home", os.path.abspath(home)]
    return cmd


def replay_wait(folder: str) -> float:
    """Extra seconds to wait for a starting stand, which reads its whole log before it listens. Measured on a busy laptop at 5 to 9 MB a
    second, for 36 MB (100,000 events) and for 183 MB alike, so 2 MB a second leaves room on a slower machine. Without it the first command on a large log failed and the second worked."""
    try:
        return os.path.getsize(os.path.join(folder, "log.jsonl")) / 2e6
    except OSError:
        return 0.0


def ensure_daemon(fleet: str, *, home: str | None = None, timeout: float = 15.0) -> dict[str, Any]:
    """Return a live stand for `fleet`, respawning when the socket is dead. A start that fails exits and ends the wait at once, so
    `timeout` only matters on a busy computer, where a healthy start took over 5 s: at 3 s the first command there failed."""
    from .lifecycle import daemon_status

    if not valid_name(fleet):
        raise ValueError(f"invalid fleet name: {fleet!r}")
    folder = fleet_dir(fleet, home)
    from .remote import ensure_link, link_of

    if link_of(folder):
        return ensure_link(fleet, home=home)
    sock = _face_sock(folder)
    from .checks import check_state, refused

    lock_path = os.path.join(folder, "daemon.lock")
    try:
        os.makedirs(folder, mode=0o700, exist_ok=True)
        lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as err:
        at = folder
        while not os.path.lexists(at) and at != os.path.dirname(at):
            at = os.path.dirname(at)
        raise refused(f"cannot create the state folder {folder} or its lock file", at, str(err.strerror)) from None
    try:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
        except OSError:
            check_state(folder)  # names a filesystem with no working locks
            raise
        status = daemon_status(fleet, home=home, seq=False)
        # A stand holds its lock while it starts and while it writes its last backup. One that another command started, such as a hook that was
        # cut off at its time limit, may still be reading a large log, so this wait grows with the log as the wait below does
        wait_until = time.monotonic() + 10.0 + replay_wait(folder)
        while status.get("running") and not _socket_alive(sock) and time.monotonic() < wait_until:
            time.sleep(0.05)
            status = daemon_status(fleet, home=home, seq=False)
        if status.get("running") and _socket_alive(sock):
            return {"ok": True, "fleet": fleet, "pid": status.get("pid"), "socket": sock, "spawned": False, "dir": folder}
        if not status.get("running"):
            # A stand served inside another process holds no lock. The first look gave it 50 ms, which a busy machine misses:
            # look once more, with patience. A missing or dead socket answers no at once, so this costs a real start nothing
            if _socket_alive(sock, 5.0):
                return {"ok": True, "fleet": fleet, "pid": None, "socket": sock, "spawned": False, "dir": folder}
            _drop_stale_socket(sock)
        check_state(folder)  # a full disk, a read-only mount or a lock-less filesystem fails here by name
        log_out = os.path.join(folder, "stand.log")
        cmd = daemon_command(fleet, home)
        try:
            log_from = os.path.getsize(log_out)
        except OSError:
            log_from = 0
        proc = popen_detached(cmd, log_out, _child_env())
        deadline = time.monotonic() + max(0.2, float(timeout)) * (2 if "up" in cmd[:5] else 1) + replay_wait(folder)  # a program may import and run START
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            info = daemon_status(fleet, home=home, seq=False)
            if info.get("running") and _socket_alive(sock):
                threading.Thread(target=proc.wait, name=f"tz-reap-{fleet}", daemon=True).start()
                return {"ok": True, "fleet": fleet, "pid": info.get("pid"), "socket": sock, "spawned": True, "dir": folder}
            time.sleep(0.03)
        if proc.poll() is None:
            threading.Thread(target=proc.wait, name=f"tz-reap-{fleet}", daemon=True).start()
            raise TimeoutError(f"the daemon of fleet {fleet!r} is still starting, because this computer is busy. Run the same command again")
        # It may have been refused because another stand holds the lock, one the first look missed. Use that one, and wait for it if it is still starting
        while (info := daemon_status(fleet, home=home, seq=False)).get("running") and time.monotonic() < deadline:
            if _socket_alive(sock, 1.0):
                return {"ok": True, "fleet": fleet, "pid": info.get("pid"), "socket": sock, "spawned": False, "dir": folder}
            time.sleep(0.03)
        tail = ""
        try:
            with open(log_out, "rb") as logf:
                logf.seek(log_from)  # only what this start wrote, not an older stand's lines
                tail = logf.read().decode("utf-8", "replace").strip()
                tail = tail[min(max(0, len(tail) - 400), tail.rfind("\n") + 1):]  # the last line whole, however long its paths: it names the fault and the fix
        except OSError:
            pass
        raise TimeoutError(f"stand for {fleet!r} did not become ready ({tail.strip()})")
    finally:
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        except OSError:
            pass
        os.close(lock_fd)


# (seat file, ticket, agent, role) of the joined seat an MCP relay runs a day-0 verb as, or None.
# While it is set no local seat is minted: the call acts as that seat or is refused.
PINNED_SEAT: contextvars.ContextVar[tuple[str, str, str, str | None] | None] = contextvars.ContextVar("tz_pinned_seat", default=None)


def joined_seat_lost(seat_file: str | None, ticket: str | None, agent: str | None, role: str | None) -> str | None:
    """Why a relay's joined seat may not act through `seat_file` any more, as a refusal with the way out, or None."""
    from ..cli.client import _load_cli_seat, _stale_seat

    saved = _load_cli_seat(seat_file) if seat_file else {}
    if not seat_file or saved.get("ticket") != ticket:
        why = f"its seat file {seat_file or '(none)'} is gone or holds another seat"
    elif _stale_seat(saved, time.time()):
        why = "its ticket expired"
    else:
        return None
    return f"{agent} can no longer act through this MCP server: {why}. Nothing was done. Ask a captain for a new code (tz invite {agent}{f' --role {role}' if role else ''}), restart this MCP server and call join with it"


def _refuse_if_pinned() -> None:
    if pin := PINNED_SEAT.get():
        from .auth import TicketError

        raise TicketError(joined_seat_lost(*pin) or joined_seat_lost(pin[0], None, pin[2], pin[3]))  # never mint here, whatever the file says now


def ensure_local_seat(fleet: str, home: str | None = None) -> dict[str, Any]:
    """Mint or reuse a localhost ticket signed by this fleet's own key. Refused while a relay pins its joined seat."""
    from ..cli.client import _load_cli_seat, _save_cli_seat, _state_path, joining
    from .auth import ensure_key, issue_ticket, resolve_fleet_dir, verify_ticket

    _refuse_if_pinned()
    if not valid_name(fleet):
        raise ValueError(f"invalid fleet name: {fleet!r}")
    fdir = resolve_fleet_dir(fleet, home=home)
    os.makedirs(fdir, mode=0o700, exist_ok=True)
    path = _state_path(fleet)
    saved = _load_cli_seat(path)
    sess = session_id()
    kept = saved.get("agent") if sess and not os.environ.get("TZ_AGENT") and saved.get("fleet") == fleet and not person_name() else None  # a session that joined before names were assigned keeps the one it has
    agent = kept if isinstance(kept, str) and valid_name(kept) and saved_seat_ok(kept) else auto_session_name(home=home)
    key = ensure_key(fdir)

    def good(saved: dict[str, Any]) -> bool:
        if saved.get("fleet") != fleet or saved.get("agent") != agent or not isinstance(saved.get("ticket"), str):
            return False
        try:
            return verify_ticket(key, saved["ticket"], fleet).get("role") == LOCAL_ROLE
        except Exception:
            return False

    if good(saved):
        return saved
    with joining(fdir):
        if good(now := _load_cli_seat(path)):
            return now  # another call of this seat was first
        data: dict[str, Any] = {"fleet": fleet, "agent": agent, "role": LOCAL_ROLE, "ticket": issue_ticket(key, fleet, agent, role=LOCAL_ROLE)}
        if now.get("fleet") == fleet and now.get("agent") == agent and isinstance(now.get("seat"), str):
            data["seat"] = now["seat"]
        _save_cli_seat(path, data)
    return data


def auto_join(fleet: str | None = None, home: str | None = None, cwd: str | None = None) -> str:
    """Resolve the fleet, make sure its stand is up and this session holds a seat. Return the fleet name.

    The CLI verbs and the MCP relay call this before they talk to the stand. `tz init` and the hook
    only need the name, so they call `resolve_repo_fleet` (the hook must not spawn or mint).
    A seat joined with a code (`tz join`, `--ticket-file`, `$TZ_JOIN_CODE`) is kept, not replaced.
    """
    from ..cli.client import _load_cli_seat, _state_path

    name, root = resolve_repo_fleet(cwd, fleet=fleet)
    mark_fleet(root, name, home)  # this repo's own fleet: remember it, so a later move keeps it
    if (pin := PINNED_SEAT.get()) and (lost := joined_seat_lost(*pin)):
        from .auth import TicketError

        raise TicketError(lost)  # the joined seat is gone: refuse, never fall back to a local seat
    saved = _load_cli_seat(_state_path(name))
    lent = saved.get("fleet") == name and saved.get("role") == LOCAL_ROLE and not os.environ.get("TZ_AGENT") and not saved_seat_ok(saved.get("agent"))
    if os.environ.get("TZ_TICKET_FILE") or (os.environ.get("TZ_JOIN_CODE") and not lent):  # the tab holds the person's seat and the caller is not the person: go on and give it its own
        return name
    if saved.get("fleet") == name and isinstance(saved.get("ticket"), str) and saved.get("role") != LOCAL_ROLE:
        renew_seat(name, str(saved.get("agent") or ""), home)
        return name  # a joined seat wins over $TZ_AGENT; never respawn its stand as an auto stand
    folder = fleet_dir(name, home)
    sock = _face_sock(folder)
    from .remote import link_of, patience

    if not _socket_alive(sock, patience(folder)[0] if link_of(folder) else 0.05):
        _check_socket_access(sock, folder)
        ensure_daemon(name, home=home)
        mark_fleet(root, name, home)  # the fleet folder exists now, so the owner record can land
    renew_seat(name, str(ensure_local_seat(name, home).get("agent") or ""), home)
    return name


def renew_seat(fleet: str, seat: str, home: str | None = None) -> int:
    """Any `tz` call or hook from a seat keeps its leases live. Fail-open; returns leases renewed."""
    if not seat or not os.path.isdir(fleet_dir(fleet, home)):
        return 0
    try:
        from .leases import LeaseStore

        return LeaseStore(fleet, home=home, timeout=0.25).renew(seat) if os.path.isfile(os.path.join(fleet_dir(fleet, home), "log.jsonl")) else 0
    except (OSError, ValueError):
        return 0


def _saved_in_git(root: str, paths: list[str]) -> list[str]:
    """Which of `paths` hold no work that is only on disk: git tracks the file, watches it, and sees nothing staged or
    changed. None of them when git cannot say within a second."""
    import subprocess

    env = {**os.environ, "GIT_OPTIONAL_LOCKS": "0"}  # never the index lock: a commit may be running
    found = []
    for args in (["ls-files", "-v", "-z", "--"], ["status", "--porcelain", "-z", "--no-renames", "--"]):  # the state last, so little can change before the release
        try:
            out = subprocess.run(["git", "--literal-pathspecs", "-C", root, *args, *paths], env=env, stdin=subprocess.DEVNULL, capture_output=True, timeout=1.0)
        except (OSError, ValueError, subprocess.SubprocessError):
            return []
        if out.returncode:
            return []
        found.append([row for row in os.fsdecode(out.stdout).split("\0") if row])
    watched = {row[2:] for row in found[0] if row.startswith("H ")}  # another letter: assume-unchanged, skip-worktree or a conflict
    changed = [f"/{row[3:]}" for row in found[1]]  # from the top of the checkout, which may be above `root`
    return [p for p in paths if p in watched and not any(row.endswith(f"/{p}") for row in changed)]


def _committed_since(root: str, since: dict[str, float]) -> list[str]:
    """Which paths a commit on this branch changed at or after their time. A clean file nobody changed is not among them."""
    from .process import git_text

    when, out = 0.0, []
    for row in git_text(root, ["-c", "core.quotePath=false", "log", "-n", "50", "--no-merges", "--relative", "--format=@%ct", "--name-only"]).splitlines():
        if row[:1] == "@" and row[1:].isdigit():
            when = float(row[1:])
        elif row in since and when >= int(since[row]):  # git keeps whole seconds
            out.append(row)
    return list(dict.fromkeys(out))


def _hook_mark(session: str | None) -> str | None:
    return hashlib.sha256(session.encode("utf-8", "replace")).hexdigest()[:16] if session else None


def free_saved_claims(fleet: str, seat: str, session: str | None, home: str | None = None) -> dict[str, list[str]]:
    """At a turn's end, free the files the edit hook claimed for this session whose work is all committed. The next edit
    claims them again, and until then nobody waits for a seat that sits idle. A claim the agent made itself stays, and
    so does a file with uncommitted work. Returns {worktree root: freed paths that were committed since their claim}."""
    from .leases import LeaseStore

    mark = _hook_mark(session)
    if not mark or not os.path.isfile(os.path.join(fleet_dir(fleet, home), "log.jsonl")):
        return {}
    store = LeaseStore(fleet, home=home, timeout=0.5)
    by_root: dict[str, dict[str, float]] = {}
    for rec in store.reap()["leases"].values():
        if rec.get("seat") == seat and rec.get("hook") == mark and rec.get("status") == "live" and isinstance(rec.get("root"), str):
            by_root.setdefault(rec["root"], {}).update(dict.fromkeys(rec["paths"], rec.get("since_t", time.time())))
    done: dict[str, list[str]] = {}
    for root, since in by_root.items():
        if saved := _saved_in_git(root, list(since)):
            store.release(seat, saved, root=root)
            if mine := _committed_since(root, {p: since[p] for p in saved}):
                done[root] = mine
    return done


def _file_sha(cwd: str, rel: str) -> str | None:
    path = rel if os.path.isabs(rel) else os.path.normpath(os.path.join(cwd, rel))
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_size > _HASH_CAP:
        return None
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            while chunk := handle.read(65536):
                digest.update(chunk)
    except OSError:
        return None
    return digest.hexdigest()


def _paths_hit(left: list[str], right: list[str], *, tails: bool = True) -> list[str]:
    hits: list[str] = []
    for path in left:
        for other in right:
            if path == other or "." in (path, other) or overlap_scope(path, other, tails=tails):
                hits.append(other if path == "." and other != "." else path)
                break
    return list(dict.fromkeys(hits))


def hook_holders(fleet: str, paths: list[str], *, home: str | None = None, session: str | None = None, cwd: str | None = None, agent: str | None = None, ahead: bool = False) -> list[dict[str, Any]] | None:
    """Other seats' live leases on `paths`, read from the lease log: `{seat, path, intent, exclusive}` rows. Takes
    nothing and writes nothing. [] when clear or there is no fleet, None when the log cannot be read. `ahead`: only seats
    that held a path before this one did. A later shared claim must not stop the first holder, or each waits for the other.
    `ahead` also leaves out a shared claim on another worktree's copy of a file that is here too, since git merges the two,
    and an invited machine's claims: across machines a claim is a note, never a stop."""
    from .leases import LeaseStore, _inside, repo_id
    from .remote import link_of, repo_facts
    from .repos import same_clone

    if not os.path.isfile(os.path.join(fleet_dir(fleet, home), "log.jsonl")):
        return []
    me = (_agent_name(agent) if agent else None) or session_seat(fleet, session, home)
    try:
        top = worktree_root(os.path.abspath(cwd or os.getcwd()))
        mine = repo_facts(top, link_of(fleet_dir(fleet, home)))
        here = {p for p in paths if os.path.exists(os.path.join(top, p))} if ahead else set()
    except Exception:
        return []
    try:
        rows = list(LeaseStore(fleet, home=home, timeout=0.25).reap()["leases"].values())
    except Exception:  # a bad record of any shape: an overflow, a wrong type, a line nested too deep
        return None
    own: list[tuple[int, list[str], bool]] = []  # since which log line, what is held, and whether its root is unknown
    theirs: list[tuple[int, list[str], bool, dict[str, Any]]] = []
    for at, rec in enumerate(rows):
        if rec.get("status") != "live" or not isinstance(rec.get("paths"), list) or (ahead and rec.get("machine")):  # an invited machine's claim is told, never a stop
            continue
        root = rec.get("root") if isinstance(rec.get("root"), str) else None
        if mine and root and not rec.get("any_root") and not same_clone(mine, rec.get("known") or {"names": [rec.get("repo") or repo_id(root)]}):
            continue
        since = first if type(first := rec.get("first")) is int else at  # an older daemon sends no `first`, but its rows come in order
        held = [p for p in rec["paths"] if isinstance(p, str)]
        tails = not (mine and root)
        if rec.get("seat") == me or (ahead and _same_session(fleet, session, str(rec.get("seat")))):  # a subagent's place in line is its session's
            own.append((since, held, tails))
        else:
            theirs.append((since, held, tails, rec))
    out: list[dict[str, Any]] = []
    for since, held, tails, rec in theirs:
        apart = here - {p for p in here if _paths_hit([p], [x for x in rec.get("exclusive") or [] if isinstance(x, str)], tails=tails)} if isinstance(rec.get("root"), str) and rec["root"] != top else ()
        left = [p for p in paths if p not in apart and not any(s < since and _paths_hit([p], [x for x in h if not _inside(x, p)], tails=t) for s, h, t in own)] if ahead else paths
        if not (hit := _paths_hit(left, held, tails=tails)):
            continue
        out.append({"seat": str(rec.get("seat")), "path": hit[0], "intent": str(rec.get("intent") or ""),
                    "exclusive": bool(not rec.get("machine") and rec.get("exclusive") and _paths_hit(left, [p for p in rec["exclusive"] if isinstance(p, str)], tails=tails)),
                    **({"quota": True} if rec.get("mode") == "quota" else {})})
    return out


def hook_check(fleet: str, paths: list[str], *, home: str | None = None, session: str | None = None, cwd: str | None = None, agent: str | None = None) -> str | None:
    """Read the lease log for another seat's hold on `paths`. Takes nothing and writes nothing. Returns the deny text
    for an exclusive hold, a `lease:` warning for a shared one or a log that cannot be read, None when clear."""
    held = hook_holders(fleet, paths, home=home, session=session, cwd=cwd, agent=agent)
    if held is None:
        return "lease: the lease log is unreadable, overlap unknown"  # never fail open silently
    if ex := next((h for h in held if h["exclusive"]), None):
        return f"exclusive: {ex['seat']} holds {ex['path']}. Run tz wait {shlex.quote(ex['path'])}."
    shared = [f"{h['seat']} holds {h['path']}" for h in held]
    return ("lease: " + "; ".join(list(dict.fromkeys(shared))[:3])) if shared else None


CLAIM_TTL = 900.0  # an edit hook's claim: long enough to read and think between edits, renewed by each edit and turn end


def _same_session(fleet: str, session: str | None, seat: str) -> bool:
    """Whether `seat` has acted from this harness session: `TZ_AGENT=<seat> tz ...` in its shell left a seat file
    for the pair. Claude Code runs every hook as the parent session, so a subagent's own claim must not block it."""
    from ..cli.client import agent_seat_path

    return bool(session and seat) and os.path.isfile(agent_seat_path(fleet, session, seat))


def hook_claim(fleet: str, paths: list[str], *, home: str | None = None, session: str | None = None, cwd: str | None = None, agent: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    """The edit hook's claim. ("held", []) once this seat holds every path; ("busy", holders) when another seat held
    one first, and nothing is taken; ("unknown", []) when the log cannot be read or written; ("off", []) with no fleet log."""
    from ..mcp.detect_harness import detect_harness
    from .leases import LeaseStore, LogBusyError

    if not os.path.isfile(os.path.join(fleet_dir(fleet, home), "log.jsonl")):
        return "off", []
    held = hook_holders(fleet, paths, home=home, session=session, cwd=cwd, agent=agent, ahead=True)
    if held is None:
        return "unknown", []
    if held:
        return "busy", held
    if len(paths) > 1:  # a subagent of this session may hold some of them under its own TZ_AGENT name: claim the rest
        mates = {p for p in paths if any(_same_session(fleet, session, h["seat"]) for h in hook_holders(fleet, [p], home=home, session=session, cwd=cwd, agent=agent) or [])}
        paths = [p for p in paths if p not in mates]
        if not paths:
            return "held", []
    seat = (_agent_name(agent) if agent else None) or session_seat(fleet, session, home)
    pid, harness = hook_pid(), detect_harness()  # a session whose only tz call is this claim never joins, so the claim says it
    until = time.monotonic() + 3.0
    while True:
        try:
            res = LeaseStore(fleet, home=home, timeout=0.5).acquire(seat, pid, paths, "edit", cwd or os.getcwd(), soft=True, ttl=CLAIM_TTL, solo=True, harness=harness, hook=_hook_mark(session))
            break
        except LogBusyError:  # no daemon, and another call has the log: it may be claiming this very file, so wait for it
            if time.monotonic() > until:
                return "unknown", []
            time.sleep(0.05)
        except Exception:
            return "unknown", []
    if not res.get("ok"):
        if _same_session(fleet, session, str(res.get("holder"))):
            return "held", []  # a subagent of this session claimed it under its own TZ_AGENT name: the edit is its own
        # another seat took it in the gap
        return "busy", [{"seat": str(res.get("holder") or "another seat"), "path": (res.get("paths") or paths)[0], "intent": str(res.get("intent") or ""), "exclusive": True}]
    return "held", []


def hook_touch(
    fleet: str,
    path: str | None,
    *,
    home: str | None = None,
    session: str | None = None,
    cwd: str | None = None,
    agent: str | None = None,
) -> str | None:
    """Refresh a 120s soft lease (or, with no path, renew the seat). Return a warning line, or None when clear."""
    from .leases import LeaseFileError, LeaseStore, LogBusyError, OldDaemonError

    if not os.path.isfile(os.path.join(fleet_dir(fleet, home), "log.jsonl")):
        return None
    seat = (_agent_name(agent) if agent else None) or session_seat(fleet, session, home)
    if not path:
        renew_seat(fleet, seat, home)
        return None
    try:
        res = LeaseStore(fleet, home=home, timeout=0.25).acquire(seat, harness_pid(), [path], "edit", cwd or os.getcwd(), soft=True, ttl=DEFAULT_TTL)
    except (TimeoutError, LogBusyError):  # a busy daemon or log must not stall the edit
        from .remote import link_of

        link = link_of(fleet_dir(fleet, home))
        return f"lease: {link['there']} does not answer, so nobody sees this edit until it does" if link else None
    except OldDaemonError:
        return "lease: the tz daemon is older than this tz, so edits are not leased. Run tz stop"
    except LeaseFileError:
        return "lease: the lease log is unreadable, overlap unknown"
    except (OSError, ValueError):
        return None
    if not res.get("ok"):
        return f"exclusive: {res['holder']} holds {path}. Run tz wait {shlex.quote(path)}."
    bits: list[str] = []
    for item in res.get("overlaps") or []:
        if item.get("kind") == "drift":
            bits.append(f"drift {item.get('path')} was {str(item.get('was') or '')[:8]}")
        elif item.get("seat") and item.get("seat") != seat:
            held = ("the repo" if item["within"] == "." else f"folder {item['within']}") if isinstance(item.get("within"), str) else ",".join(str(p) for p in (item.get("paths") or [])[:2])
            at = str(item.get("root") or "")
            where = f" {f'in {os.path.basename(at)}' if os.path.isabs(at) or ':' not in at else 'on ' + at.partition(':')[0]}" if item.get("elsewhere") else ""
            bits.append(f"{item.get('seat')} holds {held}{where}")
    if not bits:
        return None
    return "lease: " + "; ".join(list(dict.fromkeys(bits))[:3])


# Old names, kept so code written for 2.0 still imports.
stand_command = daemon_command

