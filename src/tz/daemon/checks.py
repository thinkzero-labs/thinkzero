"""Can this machine run tz? Locks, state folder, home, socket path, git. Run at daemon start and by `tz doctor`."""

from __future__ import annotations

import errno
import fcntl
import os
import shlex
import shutil
import sys

from .._home import NO_HOME
from .auth import MAX_SUN_PATH, sock_path

MIN_GIT = (2, 5)  # `git rev-parse --git-common-dir`, which names one fleet for all worktrees of a repo


class EnvError(ValueError):
    """The machine cannot run tz as set up. The text names the operation, the path and the fix."""


def check_home() -> None:
    """With no HOME and no passwd entry (some containers), `~` stays a literal `~` and state would land in the cwd."""
    if not any(os.environ.get(k) for k in ("TZ_FLEET_HOME", "TZ_HOME", "XDG_STATE_HOME")) and os.path.expanduser("~").startswith("~"):
        raise EnvError(NO_HOME)


WALL = "a sandbox or a read-only disk"


def refused(what: str, at: str, why: str) -> EnvError:
    """The error for a write that `at` refused. When its own permissions allow the write, changing them helps nobody: a harness's
    sandbox or a read-only mount is in the way, so say that and who can let tz through."""
    try:
        st = os.stat(at)
        shift = 6 if st.st_uid == os.geteuid() else 3 if st.st_gid in {os.getegid(), *os.getgroups()} else 0
        allowed = st.st_mode >> shift & 0o3 == 0o3
    except OSError:
        allowed = False
    if allowed:
        return EnvError(f"{what}: {why}. Its permissions allow it, so {WALL} is in the way. Run tz outside the sandbox, or have the person let it through: "
                        "tz doctor prints the lines to add. Do not point TZ_HOME elsewhere to dodge this: that opens a separate fleet")
    return EnvError(f"{what}: {why}. Fix its permissions, or set TZ_HOME to another folder")


def check_parent(folder: str) -> str:
    """The first path at or above a missing state folder that exists. It must be a folder we can make folders in:
    a file or a dangling link there makes every claim fail too."""
    parent = os.path.abspath(folder)
    while not os.path.lexists(parent) and parent != os.path.dirname(parent):
        parent = os.path.dirname(parent)
    if not os.path.isdir(parent):
        raise EnvError(f"cannot create the state folder {folder}: {parent} is {'a link to nothing' if os.path.islink(parent) else 'a file'}, not a folder. Move it, or set TZ_HOME to another folder")
    if not os.access(parent, os.W_OK | os.X_OK):
        raise refused(f"cannot create the state folder {folder}", parent, f"{parent} takes no writes")
    return parent


def check_writable(folder: str) -> None:
    """Create, write and sync one small file. A full disk, a read-only mount or a wrong owner fails here by name."""
    probe = os.path.join(folder, f".tz-write-test-{os.getpid()}")
    step = "create a file in"
    try:
        fd = os.open(probe, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            step = "write to"
            os.write(fd, b"tz\n")
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as err:
        if err.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
            raise refused(f"cannot {step} the state folder {folder}", folder, str(err.strerror)) from None
        raise EnvError(f"cannot {step} the state folder {folder} ({err.strerror}). Free space or fix its permissions, or set TZ_HOME to another folder") from None
    finally:
        try:
            os.unlink(probe)
        except OSError:
            pass


def check_locks(folder: str) -> None:
    """tz has one writer per fleet, held by `flock`. NFS without a lock daemon, some Docker bind mounts and
    WSL `/mnt/c` refuse the lock. Take one and name the refusal."""
    probe = os.path.join(folder, f".tz-lock-test-{os.getpid()}")
    try:
        fd = os.open(probe, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    except OSError as err:
        raise EnvError(f"cannot create a lock file in the state folder {folder} ({err.strerror})") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as err:
        raise EnvError(f"file locks are refused in the state folder {folder} ({err.strerror}). This happens on NFS, Docker bind mounts and WSL /mnt/c. Set TZ_HOME to a folder on a local disk") from None
    finally:
        os.close(fd)
        try:
            os.unlink(probe)
        except OSError:
            pass


def check_state(folder: str) -> None:
    """Refuse to start a daemon on a state folder that cannot hold its log or its lock."""
    check_writable(folder)
    check_locks(folder)


def check_git() -> str:
    """The git version string. Raises when git is missing or older than `MIN_GIT`."""
    need = ".".join(map(str, MIN_GIT))
    if not (git := shutil.which("git")):
        raise EnvError(f"git is not on PATH. tz names a repo's fleet with git. Install git {need} or newer")
    # A cold macOS Git shim can exceed the hot-path 2s budget. Doctor is
    # explicit and must distinguish a slow start from a broken executable.
    import subprocess

    try:
        result = subprocess.run([git, "--version"], capture_output=True, text=True, errors="replace", timeout=10)
    except subprocess.TimeoutExpired:
        raise EnvError(f"{git} --version timed out after 10s. Check Git startup and retry tz doctor") from None
    except OSError as exc:
        raise EnvError(f"cannot run {git}: {exc.strerror}") from None
    if result.returncode:
        raise EnvError(f"{git} --version failed (exit {result.returncode})")
    if not (text := result.stdout.strip()):
        raise EnvError(f"{git} --version returned no version")
    digits = [int(p) for p in text.removeprefix("git version ").split(".")[:2] if p.isdigit()]
    if len(digits) == 2 and tuple(digits) < MIN_GIT:
        raise EnvError(f"{text} is too old. tz needs git {need} or newer")
    return text


def _scan_log(path: str) -> tuple[int, int, int]:
    """`(records read, line of the first bad line, whole records lost after it)` for one log file."""
    import json

    from ..core.log import valid_envelope

    with open(path, "rb") as fh:
        data = fh.read()
    seq = bad = lost = 0
    for n, raw in enumerate(data.split(b"\n"), 1):
        if not raw:
            continue
        try:
            ev = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            ev = None
        if ev is not None and valid_envelope(ev, seq + 1):
            seq += 1
        elif isinstance(ev, dict) and isinstance(ev.get("seq"), int) and ev["seq"] > seq + 1:
            lost += 1  # a whole record that no reader will ever return
        elif not lost:
            bad = n
    return seq, bad, lost


def check_chain(folder: str) -> str:
    """Raise `EnvError` when a `log.head` mark does not match the lines before it: the log was changed after it was written."""
    from ..core.log import Chain, scan_bytes

    try:
        with open(os.path.join(folder, "log.jsonl"), "rb") as fh:
            chain = Chain()
            scan_bytes(fh.read(), chain=chain)
    except FileNotFoundError:
        return "no log yet"
    head = f"head {chain.head.hex()[:16]} at seq {chain.seq}"
    if chain.broken:
        first, last = chain.broken
        raise EnvError(f"records {first} to {last} were changed after they were written: the mark at seq {last + 1} does not match them. {head}. Compare with a backup in {os.path.join(folder, 'backups')}")
    if not chain.marks:
        return f"{head}, no mark yet (the next write adds one)"
    return f"{head}, {chain.marks} mark{'s match' if chain.marks != 1 else ' matches'}, {chain.seq - chain.marked} record{'s' if chain.seq - chain.marked != 1 else ''} since the last"


def head_at(folder: str, seq: int | None = None) -> tuple[int, str | None, int]:
    """`(seq asked, full head there or None, last seq)` read from `log.jsonl`. No daemon needed."""
    from ..core.log import Chain, scan_bytes

    class Probe(Chain):
        found: str | None = None

        def add(self, ev: dict, raw: bytes) -> None:
            super().add(ev, raw)
            if self.seq == seq:
                self.found = self.head.hex()

    probe = Probe()
    try:
        with open(os.path.join(folder, "log.jsonl"), "rb") as fh:
            scan_bytes(fh.read(), chain=probe)
    except FileNotFoundError:
        pass
    if seq is None:
        return probe.seq, (probe.head.hex() if probe.seq else None), probe.seq
    return seq, probe.found, probe.seq


def check_log(folder: str) -> str:
    """Raise `EnvError` when a damaged line in `log.jsonl` hides the records after it.

    Each record must carry the next seq, so one bad line in the middle makes every later record
    unreadable. A torn last line, or a torn line that later writes continued past, is normal crash
    recovery and passes."""
    path = os.path.join(folder, "log.jsonl")
    try:
        seq, bad, lost = _scan_log(path)
    except FileNotFoundError:
        return "no log yet"
    if not lost:
        return f"{seq} records read"
    bdir, best = os.path.join(folder, "backups"), (0, "")
    try:
        names = [f for f in os.listdir(bdir) if f.startswith("log.") and f.endswith(".jsonl")]
    except OSError:
        names = []
    for name in names:  # a backup taken after the damage is damaged too: offer the whole one with the most records
        try:
            got, _, gone = _scan_log(os.path.join(bdir, name))
        except OSError:
            continue
        if not gone and got > best[0]:
            best = (got, os.path.join(bdir, name))
    fix = f"The best whole backup has {best[0]} records. Copy it over: cp {shlex.quote(best[1])} {shlex.quote(path)}" if best[1] else f"No whole backup is in {bdir}. Repair or remove that line by hand"
    raise EnvError(f"{path} is damaged near line {bad or 1}, and {lost} record{'s' if lost != 1 else ''} after it cannot be read. tz will not start on this log, so nothing is written on top. Keep a copy of the file first. {fix}")


def env_report(folder: str) -> list[tuple[str, bool, str]]:
    """One `(name, ok, detail)` row per check, for `tz doctor`. Never raises."""
    rows: list[tuple[str, bool, str]] = [("python", sys.version_info >= (3, 12), f"{sys.version.split()[0]} at {sys.executable}")]

    def row(name: str, fn, good) -> None:
        try:
            rows.append((name, True, good(fn())))
        except (EnvError, OSError) as err:
            rows.append((name, False, str(err)))

    row("home", check_home, lambda _: os.environ.get("TZ_HOME") or os.environ.get("TZ_FLEET_HOME") or os.path.expanduser("~"))
    if os.path.isdir(folder):
        row("write", lambda: check_writable(folder), lambda _: f"the state folder {folder} takes writes")
        row("locks", lambda: check_locks(folder), lambda _: "file locks hold")
        row("log", lambda: check_log(folder), lambda text: text)
        row("chain", lambda: check_chain(folder), lambda text: text)
    else:
        row("write", lambda: check_parent(folder), lambda parent: f"no state folder yet ({folder}); {parent} takes it, so the first claim makes it")
    path, real = os.path.join(os.path.abspath(folder), "face", "sock"), os.path.join(os.path.realpath(folder), "face", "sock")
    short = sock_path(folder)
    rows.append(("socket", True, short if short in (path, real) else f"{short} (the real state path is {len(os.fsencode(real))} bytes, over the {MAX_SUN_PATH - 1} a Unix socket allows)"))
    row("git", check_git, lambda text: text)
    return rows
