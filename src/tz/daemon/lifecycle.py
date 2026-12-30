"""Fleet stand daemon lifecycle: program loader, pinned config guard, flock PID lock, jobs, grace timer, atomic backups."""

from __future__ import annotations

import ast
import faulthandler
import fcntl
import gc
import hashlib
import inspect
import json
import os
import re
import runpy
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from ..core.log import read_log
from ..core.types import Busy, Refused, valid_name
from .auth import ensure_sock_dir
from .auth import sock_path as _face_sock

PID_FILE = "stand.pid"
CODE_FILE = "stand.code"  # the tz source files this daemon has loaded, each with the mtime it had when first seen
AUTO_PROGRAM = "<stand-serve>"  # what an auto stand is called in place of a program path. No file: a repo can hold one with this name
PROGRAM_SHA = "program.sha256"  # of that file's bytes when it was started, and of this folder's inode: a later call starts it again only while they are the same
PROGRAM_FILE = "program"  # the program file this fleet was last started from, so a later call can start it again
BACKUPS_DIR = "backups"
BACKUPS_KEEP = 5  # the log only grows, so an older backup is a prefix of a newer one: a few newest cover recovery
PINNED_KEYS = ("boards", "rights", "captains")
DEFAULT_GRACE = 120.0
DEFAULT_STOP_WAIT = 30.0
STOP_DEADLINE = 25.0  # under DEFAULT_STOP_WAIT; a stand that has not stopped by then dumps its thread stacks to stand.log and exits
SPOOL_EVERY = 1.0  # seconds between git-hook spool scans
GONE_REASON = "exit"
DEFAULT_IDLE = 900.0  # an auto-started stand exits after this many seconds with no seat linked and no call
CODE_CHECK_EVERY = 30.0


def code_stamp() -> float:
    """Newest mtime of the installed `tz` sources. A stand older than this runs old code."""
    top = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    newest = 0.0
    for folder, _dirs, files in os.walk(top):
        for name in files:
            if name.endswith(".py"):
                try:
                    newest = max(newest, os.stat(os.path.join(folder, name)).st_mtime)
                except OSError:
                    pass
    return newest


def loaded_sources(seen: dict[str, float]) -> bool:
    """Add the tz source files this process has loaded since the last call to `seen`. True when any were new."""
    top = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) + os.sep
    new = False
    for mod in list(sys.modules.values()):
        path = getattr(mod, "__file__", None)
        if isinstance(path, str) and path.startswith(top) and path.endswith(".py") and path not in seen:
            try:
                seen[path] = os.stat(path).st_mtime
                new = True
            except OSError:
                pass
    return new


def daemon_stale(folder: str) -> bool:
    """Does the running daemon of this fleet folder hold code that has changed on disk since it loaded it?

    Only the files it loaded count. A file it has not loaded yet is read fresh on first use, so a change
    to the CLI's own text does not ask for a restart.
    """
    try:
        with open(os.path.join(folder, CODE_FILE), encoding="utf-8") as fh:
            seen = json.load(fh)
    except (OSError, ValueError):  # a daemon from before this file: it cannot say what it loaded, so any newer source counts
        try:
            return code_stamp() > os.stat(os.path.join(folder, PID_FILE)).st_mtime + 1.0
        except OSError:
            return False
    try:
        return any(os.stat(path).st_mtime > float(was) for path, was in seen.items())
    except (OSError, TypeError, ValueError, AttributeError):
        return True  # a loaded file is gone, or the list is not readable: the code moved


class DaemonError(Exception):
    """Daemon configuration or lifecycle failure."""


class DaemonBusyError(DaemonError):
    """Another live stand already holds `<fleet_dir>/stand.pid`."""


class ConfigMismatchError(DaemonError):
    """Reopening an existing log with changed security-critical options (`boards`, `rights`, `captains`)."""

    def __init__(self, message: str, diffs: list[str]) -> None:
        super().__init__(message)
        self.diffs = diffs


@dataclass(frozen=True, slots=True)
class Program:
    path: str
    name: str
    fleet: dict[str, Any] = field(default_factory=dict)
    tasks: list[dict[str, Any]] = field(default_factory=list)
    start: Callable[[Any], Any] | None = None
    jobs: list[dict[str, Any]] = field(default_factory=list)
    seats: dict[str, Any] = field(default_factory=dict)
    sha256: str = ""


def load_program(path: str) -> Program:
    """Load and validate a fleet program module via `runpy.run_path`."""
    abs_path = os.path.abspath(path)
    if not os.path.isfile(abs_path):
        raise DaemonError(f"program file not found: {abs_path}")
    sha256 = _sha256_of(abs_path)
    ns = runpy.run_path(abs_path, run_name="__tz_program__")

    name = ns.get("NAME")
    if not valid_name(name):
        raise DaemonError(f"{abs_path}: NAME must be a valid fleet name, got {name!r}")

    fleet_opts = ns.get("FLEET") or {}
    if not isinstance(fleet_opts, dict):
        raise DaemonError(f"{abs_path}: FLEET must be a dict")

    raw_tasks = ns.get("TASKS") or []
    if not isinstance(raw_tasks, (list, tuple)):
        raise DaemonError(f"{abs_path}: TASKS must be a list of dicts")
    tasks: list[dict[str, Any]] = []
    seen: set[str] = set()
    for i, item in enumerate(raw_tasks):
        if not isinstance(item, dict):
            raise DaemonError(f"{abs_path}: TASKS[{i}] must be a dict")
        key = item.get("key")
        if not isinstance(key, str) or not key.strip() or key in seen:
            raise DaemonError(f"{abs_path}: TASKS[{i}] needs unique non-empty string 'key'")
        if not isinstance(item.get("objective"), str):
            raise DaemonError(f"{abs_path}: TASKS[{i}] ({key!r}) needs string 'objective'")
        seen.add(key)
        tasks.append(dict(item))

    start_fn = ns.get("START")
    if start_fn is not None and not callable(start_fn):
        raise DaemonError(f"{abs_path}: START must be callable or None")

    raw_jobs = ns.get("JOBS") or []
    if not isinstance(raw_jobs, (list, tuple)):
        raise DaemonError(f"{abs_path}: JOBS must be a list of dicts")
    jobs: list[dict[str, Any]] = []
    for i, item in enumerate(raw_jobs):
        if not isinstance(item, dict):
            raise DaemonError(f"{abs_path}: JOBS[{i}] must be a dict")
        jname, every, run_fn = item.get("name"), item.get("every"), item.get("run")
        if not isinstance(jname, str) or not jname.strip():
            raise DaemonError(f"{abs_path}: JOBS[{i}] needs non-empty string 'name'")
        if not isinstance(every, (int, float)) or isinstance(every, bool) or every <= 0:
            raise DaemonError(f"{abs_path}: JOBS[{i}] ({jname!r}) 'every' must be > 0")
        if not callable(run_fn):
            raise DaemonError(f"{abs_path}: JOBS[{i}] ({jname!r}) 'run' must be callable")
        jobs.append({"name": jname, "every": float(every), "run": run_fn})

    seats = ns.get("SEATS") or {}
    if not isinstance(seats, dict):
        raise DaemonError(f"{abs_path}: SEATS must be a dict")

    return Program(abs_path, name, dict(fleet_opts), tasks, start_fn, jobs, dict(seats), sha256)


def _canonical(val: Any) -> Any:
    if isinstance(val, dict):
        return {str(k): _canonical(v) for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))}
    if isinstance(val, (set, frozenset, list, tuple)):
        items = [_canonical(v) for v in val]
        try:
            return sorted(items)
        except TypeError:
            return sorted(items, key=repr)
    return val


def _extract_pinned(src: dict[str, Any]) -> dict[str, Any]:
    nested = src.get("options") if isinstance(src.get("options"), dict) else {}
    alt = src.get("config") if isinstance(src.get("config"), dict) else {}
    defaults: dict[str, Any] = {"boards": {}, "rights": {}, "captains": []}
    out: dict[str, Any] = {}
    for k in PINNED_KEYS:
        names = (k, "admins") if k == "captains" else (k,)  # fleets opened before 2.1 pin `admins`
        raw = next((d[n] for d in (src, nested, alt) for n in names if n in d and d[n] is not None), defaults[k])
        out[k] = _canonical(raw)
    return out


def recorded_program(folder: str) -> str:
    """Path of the program file the fleet in `folder` was last started from, or `""` for an auto stand."""
    try:
        with open(os.path.join(folder, PROGRAM_FILE), encoding="utf-8") as fh:
            path = fh.read(4200).strip()
    except (OSError, ValueError):
        return ""
    return "" if os.path.basename(path) == AUTO_PROGRAM else path  # tz before 2.6.5 recorded a repo's file of that name as the auto stand's


def _record_program(folder: str, path: str, sha256: str = "") -> None:
    for name, text in ((PROGRAM_SHA, _program_mark(folder, sha256)), (PROGRAM_FILE, os.path.abspath(path))):  # the path last: it never stands beside another file's hash for long
        tmp = os.path.join(folder, f"{name}.tmp.{os.getpid()}")
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text + "\n")
        os.replace(tmp, os.path.join(folder, name))


def _sha256_of(path: str) -> str:
    try:
        with open(path, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return ""


def program_text(fleet: str, captains: list[str]) -> str:
    return (
        '"""Thinkzero v2 fleet program generated by `tz init`."""\n\n'
        "from tz.core import StandingRules\n\n"
        f"NAME = {fleet!r}\n"
        f"FLEET = {{\"captains\": {captains!r}, \"rules\": StandingRules()}}\n"
        "TASKS = []\n"
    )


def _init_wrote(path: str, fleet: str) -> bool:
    """True when `path` is, byte for byte, the program init writes for `fleet`: it names captains and runs nothing else."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(65_537)
        if len(data) > 65_536:  # what is compared must be all that would run, never only the start of a longer file
            return False
        text = data.decode("utf-8")
        found = re.search(r'^FLEET = \{"captains": (\[.*\]), "rules": StandingRules\(\)\}$', text, re.M)
        captains = ast.literal_eval(found[1]) if found else None
    except (OSError, ValueError, SyntaxError, RecursionError, MemoryError):
        return False
    if not isinstance(captains, list) or not all(isinstance(c, str) for c in captains):
        return False
    texts = [program_text(fleet, captains)]
    if captains == ["lead"]:  # 2.1.0 to 2.2.0 wrote this one line with double quotes
        texts.append(texts[0].replace("['lead']", '["lead"]'))
    return data in [text.encode("utf-8") for text in texts]


def program_sha(folder: str) -> str:
    """The mark of the program the fleet in `folder` was last started from, or `""`: tz before 2.6.5 kept none."""
    try:
        with open(os.path.join(folder, PROGRAM_SHA), encoding="utf-8") as fh:
            return fh.read(100).strip()
    except (OSError, ValueError):
        return ""


def _program_mark(folder: str, sha256: str) -> str:
    """What stands in `program.sha256`: the program's hash together with this fleet folder's inode number. A folder that came
    with a download holds the number of another disk, so the record in it proves nothing here."""
    try:
        return hashlib.sha256(f"{sha256} {os.stat(folder).st_ino}".encode("ascii")).hexdigest() if sha256 else ""
    except OSError:
        return ""


def trusted_program(folder: str, fleet: str, path: str) -> bool:
    """May tz start `path` for `fleet` with nobody naming the file? It is Python, and a clone, a pull or another branch can
    put any text there. So only the program init writes, or the very bytes this fleet was last started from with `tz up`."""
    if _init_wrote(path, fleet):
        return True
    ran = recorded_program(folder)
    if not os.path.isabs(ran) or os.path.realpath(ran) != os.path.realpath(path):
        return False
    want = program_sha(folder)
    return bool(want) and want == _program_mark(folder, _sha256_of(path))


def check_pinned_config(log_path: str, fleet_opts: dict[str, Any], *, allow_config_change: bool = False) -> list[str]:
    """Refuse reopen if `boards`, `rights`, or `captains` differ from the last `fleet.open` line."""
    if not os.path.exists(log_path):
        return []
    events, _ = read_log(log_path)
    last_open = next((ev for ev in reversed(events) if ev["kind"] == "fleet.open"), None)
    if last_open is None:
        return []
    existing, requested = _extract_pinned(last_open["body"]), _extract_pinned(fleet_opts)
    diffs = [
        f"  - {k}: existing={existing[k]!r} != requested={requested[k]!r}"
        for k in PINNED_KEYS
        if existing[k] != requested[k]
    ]
    if diffs and not allow_config_change:
        raise ConfigMismatchError(
            f"refusing to reopen {log_path} with changed pinned options (last fleet.open seq={last_open['seq']}):\n"
            + "\n".join(diffs)
            + "\npass allow_config_change=True (--allow-config-change) to explicitly migrate",
            diffs=diffs,
        )
    return diffs


def _read_pid(fd: int) -> int | None:
    try:
        os.lseek(fd, 0, os.SEEK_SET)
        raw = os.read(fd, 64).decode("ascii", errors="ignore").strip()
    except OSError:
        return None
    first = raw.splitlines()[0].strip() if raw else ""
    return int(first) if first.isdigit() else None


def acquire_pid_lock(folder: str, fleet_name: str) -> int:
    """Take the exclusive flock on `<folder>/stand.pid` and write our PID. A live stand is refused at once, a passing check is waited out."""
    os.makedirs(folder, mode=0o700, exist_ok=True)
    from .checks import check_state

    check_state(folder)
    fd = os.open(os.path.join(folder, PID_FILE), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    until = time.monotonic() + 5.0
    while True:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            break
        except OSError:
            try:  # `lock_holder_pid` shares the lock for an instant to ask who has it. Only a live stand refuses to share it
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                fcntl.flock(fd, fcntl.LOCK_UN)
                if time.monotonic() < until:
                    time.sleep(0.001)
                    continue
            except OSError:
                pass
        pid = None
        for _ in range(5):
            if (pid := _read_pid(fd)) is not None:
                break
            time.sleep(0.01)
        os.close(fd)
        raise DaemonBusyError(f"stand for fleet {fleet_name!r} is already running ({f'pid {pid}' if pid else 'locked'})") from None
    os.ftruncate(fd, 0)
    os.lseek(fd, 0, os.SEEK_SET)
    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
    os.fsync(fd)
    return fd


def release_pid_lock(fd: int | None) -> None:
    if fd is None:
        return
    for fn in (lambda: os.ftruncate(fd, 0), lambda: fcntl.flock(fd, fcntl.LOCK_UN), lambda: os.close(fd)):
        try:
            fn()
        except OSError:
            pass


def lock_holder_pid(folder: str) -> int | None:
    """Return PID of live stand holding `stand.pid`, or None if unlocked (never trusts stale PID)."""
    pid_path = os.path.join(folder, PID_FILE)
    if not os.path.exists(pid_path):
        return None
    try:
        fd = os.open(pid_path, os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError:
            for _ in range(5):
                if (pid := _read_pid(fd)) is not None:
                    return pid
                time.sleep(0.01)
            return 0
        fcntl.flock(fd, fcntl.LOCK_UN)
        return None
    finally:
        os.close(fd)


def not_back(
    attached: dict[str, str],
    current: dict[str, str],
    connected: set[str],
    back: set[str] | frozenset[str] = frozenset(),
) -> list[str]:
    """Seats attached at start that are still current and did not reconnect via `connected` or `back`."""
    return [s for a, s in sorted(attached.items()) if current.get(a) == s and s not in connected and s not in back]


def _check_log_readable(folder: str) -> None:
    from .checks import EnvError, check_log

    try:
        check_log(folder)
    except EnvError as err:
        raise DaemonError(str(err)) from None


def atomic_backup(log_file: str, folder: str, seq: int) -> str | None:
    """Atomically copy `log_file` to `<folder>/backups/log.<seq>.jsonl` without overwriting prior backups."""
    if not os.path.isfile(log_file):
        return None
    bdir = os.path.join(folder, BACKUPS_DIR)
    os.makedirs(bdir, mode=0o700, exist_ok=True)
    target, n = os.path.join(bdir, f"log.{seq}.jsonl"), 2
    while os.path.exists(target):
        target, n = os.path.join(bdir, f"log.{seq}-{n}.jsonl"), n + 1
    part = os.path.join(bdir, f".log.{seq}.{os.getpid()}.{time.monotonic_ns()}.part")
    fd = os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_CLOEXEC, 0o600)
    with os.fdopen(fd, "wb") as dst, open(log_file, "rb") as src:
        while chunk := src.read(1 << 20):
            dst.write(chunk)
        dst.flush()
        os.fsync(dst.fileno())
    os.replace(part, target)
    _prune_backups(bdir, BACKUPS_KEEP, target)
    try:
        dfd = os.open(bdir, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass
    return target


def _prune_backups(bdir: str, keep: int, made: str) -> None:
    """Remove all but the `keep` newest `log.<seq>[-n].jsonl` backups, never `made`. Every stop copies the whole log,
    so without this the folder grows by a full log per restart (71 copies, 747 MB on the dogfood fleet by 20 Dec)."""
    rows = []
    for name in os.listdir(bdir):
        path = os.path.join(bdir, name)
        if path != made and (m := re.fullmatch(r"log\.(\d+)(?:-(\d+))?\.jsonl", name)):
            try:
                rows.append((int(m[1]), os.stat(path).st_mtime_ns, int(m[2] or 1), path))
            except OSError:
                pass
    for *_, path in sorted(rows)[: max(0, len(rows) - (keep - 1))]:
        try:
            os.remove(path)
        except OSError:
            pass


def _log_snapshot(log_file: str) -> tuple[set[str], dict[str, str], int]:
    if not os.path.isfile(log_file):
        return set(), {}, 0
    events, _ = read_log(log_file)
    root_keys: set[str] = set()
    attached: dict[str, str] = {}
    seat_to_agent: dict[str, str] = {}
    for ev in events:
        kind, body = ev["kind"], ev["body"]
        if kind == "task.add" and body.get("parent") is None and isinstance(body.get("key"), str) and body["key"]:
            root_keys.add(body["key"])
        elif kind == "seat.join":
            ag, st = ev["agent"] or body.get("agent"), body.get("seat")
            if isinstance(ag, str) and isinstance(st, str) and st:
                attached[ag], seat_to_agent[st] = st, ag
        elif kind == "seat.gone":
            st = body.get("seat")
            ag = ev["agent"] or body.get("agent") or (seat_to_agent.get(st) if isinstance(st, str) else None)
            if isinstance(ag, str) and (st is None or attached.get(ag) == st):
                attached.pop(ag, None)
    return root_keys, attached, (events[-1]["seq"] if events else 0)


def _fleet_rows(fleet: Any, method: str, **kw: Any) -> list[dict[str, Any]]:
    fn = getattr(fleet, method, None)
    if not callable(fn):
        return []
    try:
        res = fn(**kw)
    except TypeError:
        res = fn()
    except Exception:
        return []
    items = res.values() if isinstance(res, dict) else (res if isinstance(res, (list, tuple)) else ())
    return [r for r in items if isinstance(r, dict)]


def _fleet_attached(fleet: Any) -> dict[str, str]:
    out: dict[str, str] = {}
    for r in _fleet_rows(fleet, "agents"):
        ag, st = r.get("name") or r.get("agent"), r.get("seat")
        if isinstance(ag, str) and isinstance(st, str) and st and r.get("phase") != "gone":
            out[ag] = st
    return out


def _fleet_root_keys(fleet: Any) -> set[str]:
    return {r["key"] for r in _fleet_rows(fleet, "tasks", all=True) if r.get("parent") is None and isinstance(r.get("key"), str) and r["key"]}


def _reopen_key(fleet: Any, key: str) -> str | None:
    """A standing `own/` task that was completed comes back under `<key>#<n>`, since core keeps a completed key closed."""
    if not key.startswith("own/"):
        return None
    lane = [r for r in _fleet_rows(fleet, "tasks", all=True) if r.get("parent") is None and str(r.get("key") or "").partition("#")[0] == key]
    return f"{key}#{len(lane) + 1}" if lane and lane[-1].get("status") == "completed" else None


def _fleet_seq(fleet: Any, log_file: str) -> int:
    for obj in (fleet, getattr(fleet, "log", None), getattr(fleet, "state", None)):
        if isinstance(getattr(obj, "seq", None), int):
            return obj.seq
    return _log_snapshot(log_file)[2]


def _invoke_job(run_fn: Callable[..., Any], fleet: Any) -> None:
    try:
        params = [p for p in inspect.signature(run_fn).parameters.values() if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL)]
        if not params:
            run_fn()
            return
    except (TypeError, ValueError):
        pass
    run_fn(fleet)


def _default_fleet(name: str, home: str, **kw: Any) -> Any:
    from ..core.fleet import Fleet  # type: ignore[import-not-found]
    from ..proof.receipts import attach

    fleet = Fleet(name, home=home, **kw)
    attach(fleet)  # a signed receipt per record, by the seat that wrote it (tz verify)
    return fleet


def _default_serve(fleet: Any, sock: str) -> Any:
    from .server import Server  # type: ignore[import-not-found]
    srv = Server(fleet, path=sock)
    srv.start()
    return srv


class Daemon:
    """Single-instance daemon owning one fleet: lock, config guard, Fleet, face, standing tasks, jobs, grace, backup."""

    def __init__(
        self,
        program: Program,
        *,
        home: str | None = None,
        grace: float = DEFAULT_GRACE,
        idle: float = 0.0,
        auto: bool = False,
        allow_config_change: bool = False,
        fleet_factory: Callable[..., Any] | None = None,
        serve_factory: Callable[[Any, str], Any] | None = None,
        say: Callable[[str], None] | None = None,
    ) -> None:
        from .paths import default_home

        self.program = program
        self.home = os.path.abspath(home if home is not None else default_home())
        self.folder = os.path.join(self.home, program.name)
        self.log_file = os.path.join(self.folder, "log.jsonl")
        self.socket_path = _face_sock(self.folder)
        self.grace = float(grace)
        self.idle = float(idle)  # 0 = never exit for being idle
        self.auto = auto  # started on demand, so the next call starts a new one: safe to exit when unattended
        self.exit_reason = ""
        self._next_check = 0.0
        self._next_code_check = 0.0
        self._code_t = code_stamp() if auto else 0.0
        self._code_seen: dict[str, float] = {}
        self.allow_config_change = allow_config_change
        self.seats = dict(program.seats)
        self._fleet_factory = fleet_factory or _default_fleet
        self._serve_factory = serve_factory or _default_serve
        self._say = say or (lambda msg: print(msg, file=sys.stderr, flush=True))

        self._lock_fd: int | None = None
        self.fleet: Any = None
        self.door: Any = None
        self._stopping = threading.Event()
        self._signalled = False
        self._stopped = False
        self._fleet_opened = False
        self._job_threads: list[threading.Thread] = []
        self._grace_timer: threading.Timer | None = None
        self.attached_at_start: dict[str, str] = {}
        self.added_tasks: list[str] = []
        self.reported_gone: list[str] = []
        self.job_errors: list[tuple[str, str]] = []
        self.backup_path: str | None = None

    def start(self) -> Daemon:
        from .remote import link_of

        if link := link_of(self.folder):
            raise DaemonError(f"fleet {self.program.name!r} lives on {link['host']}. Start it there")
        self._lock_fd = acquire_pid_lock(self.folder, self.program.name)
        self._code_seen.clear()  # from here `tz doctor` sees this daemon as up, so the list must be its own, not the last one's
        self._note_code()
        try:
            collecting = gc.isenabled()
            gc.disable()  # the reads below hold the whole log in memory. At 500,000 events the collector walking that heap doubled the start time
            try:
                _check_log_readable(self.folder)
                check_pinned_config(self.log_file, self.program.fleet, allow_config_change=self.allow_config_change)
                prior_keys, prior_attached, _ = _log_snapshot(self.log_file)
                for left in range(40, -1, -1):  # this daemon holds the pid lock, so a holder of the log is a no-daemon lease call that ends in well under a second
                    try:
                        self.fleet = self._fleet_factory(self.program.name, self.home, **self.program.fleet)
                        break
                    except Busy:
                        if not left:
                            raise
                        time.sleep(0.05)
            finally:
                if collecting:
                    gc.enable()
            self._fleet_opened = True
            if not self.auto and os.path.isfile(self.program.path):  # an auto stand has none
                _record_program(self.folder, self.program.path, self.program.sha256)
            self.attached_at_start = {**prior_attached, **_fleet_attached(self.fleet)}

            existing = prior_keys | _fleet_root_keys(self.fleet)
            for spec in self.program.tasks:
                key = spec["key"]
                if key in existing and (fresh := _reopen_key(self.fleet, key)):
                    spec, key = {**spec, "key": fresh}, fresh
                if key not in existing:
                    self.fleet.spawn(spec["objective"], **{k: v for k, v in spec.items() if k != "objective"})
                    existing.add(key)
                    self.added_tasks.append(key)

            if self.program.start is not None:
                self.program.start(self.fleet)
            self._ingest_spool()


            ensure_sock_dir(self.socket_path)
            self.door = self._serve_factory(self.fleet, self.socket_path)

            for job in self.program.jobs:
                t = threading.Thread(target=self._run_job, args=(job,), name=f"tz-job-{job['name']}", daemon=True)
                t.start()
                self._job_threads.append(t)
            t = threading.Thread(target=self._spool_loop, name="tz-spool", daemon=True)
            t.start()
            self._job_threads.append(t)

            if self.attached_at_start and self.grace >= 0:
                if self.grace == 0:
                    self._expire_grace()
                else:
                    self._grace_timer = threading.Timer(self.grace, self._expire_grace)
                    self._grace_timer.daemon = True
                    self._grace_timer.start()

            self._say(f"stand up: {self.program.name} (pid={os.getpid()}, socket={self.socket_path})")
            from .listen import reopen

            reopen(self.program.name, self.home)  # other machines reach this fleet through it, when a person opened it
            return self
        except BaseException:
            self.stop(backup=False)
            raise

    def _note_code(self) -> None:
        """Keep `stand.code` current, so `tz doctor` can tell a daemon on old code from a CLI-only change. Never raises."""
        if not loaded_sources(self._code_seen):
            return
        path = os.path.join(self.folder, CODE_FILE)
        try:
            with open(path + ".tmp", "w", encoding="utf-8") as fh:
                json.dump(self._code_seen, fh)
            os.replace(path + ".tmp", path)
        except OSError as err:
            self._say(f"could not write {CODE_FILE}: {err}")

    def _ingest_spool(self) -> None:
        """Publish commits the git hook spooled to `<fleet>/spool/`. Never raises."""
        from ..hooks.git_commit import ingest_spool

        try:
            ingest_spool(self.fleet, self.folder)
        except Exception as err:
            self._say(f"spool ingest failed: {type(err).__name__}: {err}")

    def _spool_loop(self) -> None:
        while not self._stopping.wait(SPOOL_EVERY):
            self._ingest_spool()

    def _run_job(self, job: dict[str, Any]) -> None:
        while not self._stopping.wait(job["every"]):
            try:
                _invoke_job(job["run"], self.fleet)
            except BaseException as err:
                if self._stopping.is_set() and isinstance(err, Refused):
                    return
                msg = f"{type(err).__name__}: {err}"
                self.job_errors.append((job["name"], msg))
                self._say(f"job {job['name']} failed: {msg}")

    def _expire_grace(self) -> None:
        if self._stopping.is_set() or self.fleet is None:
            return
        connected: set[str] = set()
        back: set[str] = set()
        if self.door is not None:
            for item in (self.door.seats() if hasattr(self.door, "seats") else ()):
                s = item if isinstance(item, str) else (item.get("seat") if isinstance(item, dict) else None)
                if isinstance(s, str):
                    connected.add(s)
            lock = getattr(self.door, "_lock", None)
            raw_back = getattr(self.door, "back", ())
            if lock is not None:
                with lock:
                    back = set(raw_back)
            else:
                back = set(raw_back)
        current = _fleet_attached(self.fleet) or _log_snapshot(self.log_file)[1]
        for seat in not_back(self.attached_at_start, current, connected, back):
            if self._stopping.is_set():
                return
            try:
                if self.fleet.gone(seat, GONE_REASON) is not False:
                    self.reported_gone.append(seat)
            except (ValueError, Refused) as err:
                self._say(f"grace: connection {seat}: {err}")

    def _should_exit(self) -> str:
        """Why this stand should exit by itself, or "". Checked once a second from `run`.

        Orphan: the fleet folder or the socket file is gone or replaced, so no caller can reach this process.
        Idle and old code apply to an auto-started stand only, and only while no seat is linked.
        """
        now = time.monotonic()
        if now < self._next_check:
            return ""
        self._next_check = now + 1.0
        try:
            if self._lock_fd is not None and not os.path.samestat(os.stat(os.path.join(self.folder, PID_FILE)), os.fstat(self._lock_fd)):
                return "orphan: the fleet folder was replaced"
            bound = getattr(self.door, "_sock_stat", None)
            if bound is not None and (st := os.stat(self.socket_path)) and (st.st_dev, st.st_ino) != tuple(bound):
                return "orphan: the socket was replaced"
        except OSError:
            return "orphan: the fleet folder or socket is gone"
        self._note_code()
        if not self.auto or self.door is None or not hasattr(self.door, "last_activity"):
            return ""
        quiet = now - float(self.door.last_activity)
        if self.door.seats():
            return ""
        if self.idle > 0 and quiet > self.idle:
            return f"idle: no agent and no call for {int(quiet)} s"
        if quiet > 5.0 and now >= self._next_code_check:
            self._next_code_check = now + CODE_CHECK_EVERY
            if code_stamp() > self._code_t:
                return "code: the tz sources changed, the next call starts a fresh stand"
        return ""

    def stop(self, *, backup: bool = True) -> str | None:
        if self._stopped:
            return self.backup_path
        self._stopped = True
        self._stopping.set()
        try:
            if self._grace_timer is not None:
                self._grace_timer.cancel()
                self._grace_timer = None
            for t in self._job_threads:
                t.join(timeout=2.0)
            self._job_threads.clear()
            if self.door is not None:
                try:
                    self.door.close()
                finally:
                    self.door = None
            seq = _fleet_seq(self.fleet, self.log_file) if self.fleet is not None else 0
            if self.fleet is not None:
                try:
                    self.fleet.close()
                finally:
                    seq = max(seq, _fleet_seq(self.fleet, self.log_file), _log_snapshot(self.log_file)[2])
                    self.fleet = None
            if backup and self._fleet_opened:
                self.backup_path = atomic_backup(self.log_file, self.folder, seq)
            return self.backup_path
        finally:
            release_pid_lock(self._lock_fd)
            self._lock_fd = None

    def run(self) -> str | None:
        """Start stand, ignore SIGHUP, handle SIGTERM/SIGINT cleanly, write atomic backup, release lock."""
        in_main = threading.current_thread() is threading.main_thread()
        prev: dict[int, Any] = {}
        if in_main:
            if hasattr(signal, "SIGHUP"):
                prev[signal.SIGHUP] = signal.signal(signal.SIGHUP, signal.SIG_IGN)
            for sig in (signal.SIGTERM, signal.SIGINT):
                # No lock in a handler: Event.set() takes the Lock that _stopping.wait() below may hold, and never returns.
                prev[sig] = signal.signal(sig, lambda _s, _f: setattr(self, "_signalled", True))
        started = False
        try:
            self.start()
            started = True
            while not self._signalled and not self._stopping.wait(0.2):
                if why := self._should_exit():
                    self.exit_reason = why
                    self._say(f"stand exit: {why}")
                    break
            if in_main:
                faulthandler.dump_traceback_later(STOP_DEADLINE, exit=True)
            return self.stop(backup=not self.exit_reason.startswith("orphan"))
        finally:
            if not self._stopped:
                self.stop(backup=started)
            if in_main:
                faulthandler.cancel_dump_traceback_later()
            for sig, handler in prev.items():
                signal.signal(sig, handler)


def daemon_status(fleet_name: str, home: str | None = None, *, seq: bool = True) -> dict[str, Any]:
    """Live stand status, trusting `stand.pid` ONLY while `flock` is held. `seq=False` skips reading the whole log for callers that only ask whether it runs."""
    from .paths import fleet_dir

    folder = fleet_dir(fleet_name, home)
    pid = lock_holder_pid(folder)
    log_file = os.path.join(folder, "log.jsonl")
    sock = _face_sock(folder)
    return {
        "fleet": fleet_name,
        "dir": folder,
        "running": pid is not None,
        "pid": pid,
        "socket": sock,
        "socket_exists": os.path.exists(sock),
        "log": log_file,
        "log_exists": os.path.isfile(log_file),
        "seq": _log_snapshot(log_file)[2] if seq and os.path.isfile(log_file) else 0,
    }


def daemon_stop(fleet_name: str, home: str | None = None, wait: float = DEFAULT_STOP_WAIT) -> dict[str, Any]:
    """SIGTERM the live stand holding `stand.pid` and wait up to `wait` seconds for clean lock release."""
    from .paths import fleet_dir

    folder = fleet_dir(fleet_name, home)
    pid = lock_holder_pid(folder)
    if pid is None:
        return {"fleet": fleet_name, "was_running": False, "stopped": False, "pid": None}
    if pid <= 0:
        raise DaemonError(f"stand for {fleet_name!r} holds lock but has no readable pid")
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    deadline = time.monotonic() + max(0.0, float(wait))
    while time.monotonic() <= deadline:
        if lock_holder_pid(folder) is None:
            return {"fleet": fleet_name, "was_running": True, "stopped": True, "pid": pid}
        time.sleep(0.05)
    raise TimeoutError(f"stand for {fleet_name!r} (pid {pid}) did not stop within {wait:g}s")


def running_elsewhere(home: str | None = None) -> list[tuple[str, str]]:
    """Each fleet under this home whose daemon runs, with one folder that uses it ("" when it has none on record)."""
    from ..cli.handoff import roots_of
    from .paths import default_home, valid_name

    base = os.path.abspath(home if home is not None else default_home())
    try:
        names = sorted(n for n in os.listdir(base) if valid_name(n) and os.path.isfile(os.path.join(base, n, "log.jsonl")))
    except OSError:
        return []
    return [(n, next(iter(sorted(roots_of(os.path.join(base, n)))), "")) for n in names if lock_holder_pid(os.path.join(base, n)) is not None]


def start_daemon(
    program_path: str,
    *,
    home: str | None = None,
    grace: float = DEFAULT_GRACE,
    log_file: str | None = None,
    allow_config_change: bool = False,
    wait: float = 5.0,
) -> int:
    """Launch `tz up` in a detached session (`start_new_session=True`) and wait for live socket."""
    from .paths import fleet_dir

    abs_prog = os.path.abspath(program_path)
    prog = load_program(abs_prog)
    if log_file:
        log_out = os.path.abspath(os.path.expanduser(log_file))
    elif home is not None:
        log_out = os.path.join(fleet_dir(prog.name, home), "stand.log")
    else:
        log_out = os.path.expanduser(f"~/.cache/thinkzero/{prog.name}-stand.log")
    os.makedirs(os.path.dirname(log_out), mode=0o700, exist_ok=True)

    pkg_parent = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    pp_parts = [p for p in existing_pp.split(os.pathsep) if p] if existing_pp else []
    if pkg_parent not in pp_parts:
        env["PYTHONPATH"] = os.pathsep.join([pkg_parent, *pp_parts])

    cmd = [sys.executable, "-P", "-m", "tz", "up", abs_prog, "--grace", str(grace)]
    if home is not None:
        cmd += ["--home", os.path.abspath(home)]
    if allow_config_change:
        cmd.append("--allow-config-change")

    with open(log_out, "ab") as lf:
        log_from = lf.tell()
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=lf,
            stderr=lf,
            env=env,
            start_new_session=True,
            close_fds=True,
        )
    deadline = time.monotonic() + max(0.1, float(wait))
    while time.monotonic() < deadline:
        info = daemon_status(prog.name, home=home)
        if info.get("running") and info.get("socket_exists"):
            threading.Thread(target=proc.wait, name=f"tz-reap-{prog.name}", daemon=True).start()
            return int(info["pid"])
        if proc.poll() is not None:
            break
        time.sleep(0.03)
    if proc.poll() is None:
        threading.Thread(target=proc.wait, name=f"tz-reap-{prog.name}", daemon=True).start()
    why = ""
    try:
        with open(log_out, "rb") as logf:
            logf.seek(log_from)  # only what this start wrote, not an older one's lines
            why = logf.read().decode("utf-8", "replace").strip()
    except OSError:
        pass
    refused = why.rfind("tz up: refused: ")  # a refusal can take several lines, and its first names the fault
    why = why[refused if refused >= 0 else why.rfind("\n") + 1:]
    raise DaemonError(f"failed to start stand daemon for {prog.name!r} (see {log_out})" + (f": {why}" if why else ""))


# Old names, kept so code written for 2.0 still imports.
Stand = Daemon
StandError = DaemonError
StandBusyError = DaemonBusyError
stand_status = daemon_status
stand_stop = daemon_stop
start_stand_daemon = start_daemon
