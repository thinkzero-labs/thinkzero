"""Walled deterministic `check-seat` and resilient SSH Unix-socket forwarder `link` for Thinkzero v2."""

from __future__ import annotations

import argparse
import base64
import fcntl
import itertools
import json
import math
import os
import re
import secrets
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import threading
import time
from typing import Any

from ..core.types import NAME_RE
from .harnesses import SECRET_RE

COMMIT_RE = re.compile(r"[0-9a-f]{40}\Z")
CORES_RE = re.compile(r"[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*\Z")
TASK_ADDR_RE = re.compile(r"tz://([A-Za-z0-9][A-Za-z0-9._-]{0,63})/task/(t[0-9]{1,9})\Z")

COMMIT_SLOT, INPUTS_SLOT = "{commit}", "{inputs}"
OBJECTIVE_MAX, INPUTS_MAX_KEYS, LIST_MAX, TICKET_MAX = 4096, 64, 1 << 20, 4096
PROTOCOL = "2025-06-18"
REPLY_TIMEOUT, CONNECT_RETRY = 120.0, (0.05, 5.0)
IDLE_WAIT, IDLE_INITIAL, CHECK_TIMEOUT = 60.0, 0.2, 3600.0
NICE, TAIL = 10, (20, 4000)

DEFAULT_CHECK_HOME = os.path.join("~", "tz", "check")
DEFAULT_CHECK_REPO = os.path.join("~", "tz", "harness.git")
KEEP_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TERM", "USER", "LOGNAME")
OK, FAILED, BAD, REFUSED = 0, 1, 2, 3

SSH_OPTIONS: tuple[str, ...] = (
    "BatchMode=yes", "ExitOnForwardFailure=yes", "StreamLocalBindMask=0177",
    "ServerAliveInterval=15", "ServerAliveCountMax=3", "ConnectTimeout=15",
)
LINK_RETRY = (1.0, 60.0)
STOP_CODES: dict[int, str] = {
    0: "the remote agent stopped cleanly",
    2: "the remote agent refused its arguments; not restarting",
    3: "the remote agent's ticket was refused; not restarting",
}


class BadCheck(Exception):
    """Raised when a check list, objective, commit, or input fails strict validation."""


class ConnectionDown(Exception):
    """Raised when the MCP relay connection ends or times out."""


class TicketRefused(Exception):
    """Raised when the server refuses the seat ticket (terminal, exit 3)."""


class FleetRefusal(Exception):
    """Raised when the fleet returns a `refused` response to a tool call."""


class StopRequested(Exception):
    """Raised on SIGTERM / SIGINT."""


# ---- Strict pure validation & formatting helpers ----

def _no_dup_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for k, v in pairs:
        if k in out:
            raise ValueError(f"duplicate key {k!r}")
        out[k] = v
    return out


def _short(x: object) -> str:
    text = repr(x)
    return text if len(text) <= 80 else text[:77] + "..."


def load_check_list(path: str) -> dict[str, list[str]]:
    """Load and validate a trusted JSON check-list `{name: argv_list}`."""
    try:
        with open(path, "rb") as fh:
            data = fh.read(LIST_MAX + 1)
    except OSError as err:
        raise BadCheck(f"{path}: {err.strerror or err}") from None
    if len(data) > LIST_MAX:
        raise BadCheck(f"{path}: exceeds {LIST_MAX} bytes")
    try:
        checks = json.loads(data, object_pairs_hook=_no_dup_keys)
    except (ValueError, RecursionError) as err:
        raise BadCheck(f"{path}: invalid JSON: {err}") from None
    if not isinstance(checks, dict) or not checks:
        raise BadCheck(f"{path}: must be a non-empty JSON object of checks")
    validated: dict[str, list[str]] = {}
    for name, argv in checks.items():
        if not isinstance(name, str) or NAME_RE.fullmatch(name) is None:
            raise BadCheck(f"{path}: invalid check name {name!r}")
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) and a and "\0" not in a for a in argv)):
            raise BadCheck(f"{path}: {name}: argv must be a non-empty list of non-empty strings")
        for slot in (COMMIT_SLOT, INPUTS_SLOT):
            if argv[0] == slot or argv.count(slot) > 1:
                raise BadCheck(f"{path}: {name}: {slot} may appear at most once and never as argv[0]")
        validated[name] = list(argv)
    return validated


def _validate_inputs(raw: object) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise BadCheck("objective 'inputs' must be a JSON object")
    if len(raw) > INPUTS_MAX_KEYS:
        raise BadCheck(f"objective 'inputs' exceeds {INPUTS_MAX_KEYS} keys")
    clean: dict[str, Any] = {}
    for k, v in raw.items():
        if not isinstance(k, str) or NAME_RE.fullmatch(k) is None:
            raise BadCheck(f"invalid input key: {_short(k)}")
        if v is None or isinstance(v, (bool, int)):
            clean[k] = v
        elif isinstance(v, float):
            if not math.isfinite(v):
                raise BadCheck(f"non-finite float in input {k!r}")
            clean[k] = v
        elif isinstance(v, str):
            if "\0" in v:
                raise BadCheck(f"NUL byte in input {k!r}")
            clean[k] = v
        else:
            raise BadCheck(f"input {k!r} must be a scalar JSON value")
    return clean


def parse_objective(objective: object, checks: dict[str, list[str]]) -> tuple[str, str, dict[str, Any] | None]:
    """Validate strict JSON objective `{"check": NAME, "commit": "<40 hex>"[, "inputs": {...}]}`."""
    if not isinstance(objective, str):
        raise BadCheck("objective must be a JSON string")
    if len(objective) > OBJECTIVE_MAX:
        raise BadCheck(f"objective exceeds {OBJECTIVE_MAX} characters")
    try:
        obj = json.loads(objective, object_pairs_hook=_no_dup_keys)
    except (ValueError, RecursionError):
        raise BadCheck('objective must be JSON like {"check": NAME, "commit": "<40 lowercase hex>"}') from None
    if not isinstance(obj, dict) or not ({"check", "commit"} <= set(obj) <= {"check", "commit", "inputs"}):
        raise BadCheck('objective keys must be {"check", "commit"} (optional "inputs" only)')
    name, commit = obj["check"], obj["commit"]
    if not isinstance(name, str) or NAME_RE.fullmatch(name) is None or name not in checks:
        raise BadCheck(f"check not on trusted list: {_short(name)}")
    if not isinstance(commit, str) or COMMIT_RE.fullmatch(commit) is None:
        raise BadCheck(f"commit must be 40 lowercase hex digits: {_short(commit)}")
    return name, commit, (_validate_inputs(obj["inputs"]) if "inputs" in obj else None)


def argv_for(
    checks: dict[str, list[str]],
    name: str,
    commit: str,
    *,
    cores: str | None = None,
    nice: int = NICE,
    inputs_file: str | None = None,
) -> list[str]:
    argv: list[str] = []
    for elem in checks[name]:
        if elem == COMMIT_SLOT:
            argv.append(commit)
        elif elem == INPUTS_SLOT:
            if not inputs_file:
                raise BadCheck(f"check {name!r} requires an inputs file")
            argv.append(inputs_file)
        else:
            argv.append(elem)
    prefix = (["taskset", "-c", cores] if cores is not None else []) + ["nice", "-n", str(nice)]
    return prefix + argv


def summary(text: str) -> str:
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    for i in range(len(lines) - 1, -1, -1):
        if re.match(r"Ran \d+ tests? in [0-9.]+s\Z", lines[i]):
            after = next((ln for ln in lines[i + 1:] if re.match(r"(OK|FAILED)\b", ln)), None)
            return lines[i] + (f" {after}" if after else "")
    return lines[-1][:300] if lines else ""


def tail(text: str) -> str:
    return "\n".join(text.splitlines()[-TAIL[0]:])[-TAIL[1]:]


def ticket_expired(path: str, now: float | None = None) -> bool:
    try:
        with open(path, "rb") as fh:
            body = fh.read(TICKET_MAX + 1).decode("ascii").strip().split(".")[0]
        exp = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))["exp"]
    except (OSError, ValueError, KeyError, TypeError, IndexError, RecursionError):
        return False
    return type(exp) is int and exp <= (time.time() if now is None else now)


def task_id(address: object) -> str | None:
    m = TASK_ADDR_RE.fullmatch(address) if isinstance(address, str) else None
    return f"{m.group(1)}.{m.group(2)}" if m else None


def _clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = {k: os.environ[k] for k in KEEP_ENV if k in os.environ and not SECRET_RE.search(k)}
    for k, v in (extra or {}).items():
        if not SECRET_RE.search(k):
            env[k] = v
    return env


def _fsync_dir(path: str) -> None:
    try:
        dfd = os.open(path, os.O_RDONLY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except OSError:
        pass


# ---- Stdio MCP Relay Client ----

class RelayConn:
    """Speaks MCP JSON-RPC over a relay child process's stdin/stdout."""

    def __init__(self, argv: list[str], env: dict[str, str]) -> None:
        self.proc = subprocess.Popen(
            argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, start_new_session=True,
        )
        self._ids = itertools.count(1)
        self._got: dict[int, dict[str, Any]] = {}
        self._cv = threading.Condition()
        self._eof = False
        self._err = b""
        self._out_t = threading.Thread(target=self._read, daemon=True)
        self._err_t = threading.Thread(target=self._read_err, daemon=True)
        self._out_t.start()
        self._err_t.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        try:
            for raw in self.proc.stdout:
                try:
                    msg = json.loads(raw)
                except (ValueError, RecursionError):
                    continue
                if isinstance(msg, dict) and "id" in msg and ("result" in msg or "error" in msg):
                    with self._cv:
                        self._got[msg["id"]] = msg
                        self._cv.notify_all()
        except (OSError, ValueError):
            pass
        with self._cv:
            self._eof = True
            self._cv.notify_all()

    def _read_err(self) -> None:
        assert self.proc.stderr is not None
        try:
            self._err = self.proc.stderr.read()
        except (OSError, ValueError):
            pass

    def _send(self, msg: dict[str, Any]) -> None:
        assert self.proc.stdin is not None
        try:
            self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
        except (OSError, ValueError):
            raise ConnectionDown("relay stdin closed") from None

    def request(self, method: str, params: dict[str, Any] | None = None, timeout: float = REPLY_TIMEOUT) -> Any:
        rid = next(self._ids)
        self._send({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}})
        deadline = time.monotonic() + timeout
        with self._cv:
            while rid not in self._got and not self._eof:
                left = deadline - time.monotonic()
                if left <= 0:
                    raise ConnectionDown(f"no answer to {method} in {timeout:g}s")
                self._cv.wait(left)
            msg = self._got.pop(rid, None)
        if msg is None:
            raise ConnectionDown("relay connection closed")
        if "error" in msg:
            err = msg["error"] or {}
            raise ConnectionDown(f"{method}: error {err.get('code')}: {err.get('message')}")
        return msg["result"]

    def notify(self, method: str) -> None:
        self._send({"jsonrpc": "2.0", "method": method, "params": {}})

    def tool(self, name: str, args: dict[str, Any], timeout: float = REPLY_TIMEOUT) -> dict[str, Any]:
        res = self.request("tools/call", {"name": name, "arguments": args}, timeout=timeout)
        try:
            return json.loads(res["content"][0]["text"])
        except (KeyError, IndexError, TypeError, ValueError):
            raise ConnectionDown(f"{name}: malformed fleet reply") from None

    def why_ended(self, wait: float = 5.0) -> tuple[int | None, str]:
        try:
            code = self.proc.wait(wait)
        except subprocess.TimeoutExpired:
            return None, ""
        self._err_t.join(wait)
        return code, self._err.decode("utf-8", "replace").strip()

    def close(self) -> None:
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except (OSError, ValueError):
            pass
        try:
            self.proc.wait(5.0)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(self.proc.pid, signal.SIGKILL)
            except OSError:
                self.proc.kill()
            self.proc.wait()
        self._out_t.join(2.0)
        self._err_t.join(2.0)
        for pipe in (self.proc.stdout, self.proc.stderr):
            try:
                if pipe:
                    pipe.close()
            except (OSError, ValueError):
                pass


# ---- Walled CheckSeat ----

class CheckSeat:
    """Deterministic walled check executor with atomic exactly-once result state and event-driven idle wait."""

    def __init__(
        self,
        *,
        checks: dict[str, list[str]],
        socket_path: str,
        ticket_file: str,
        home: str,
        repo: str,
        cores: str | None = None,
        nice: int = NICE,
        idle: float = IDLE_WAIT,
        timeout: float = CHECK_TIMEOUT,
        relay_cmd: list[str] | None = None,
        install_signals: bool = True,
    ) -> None:
        self.checks = dict(checks)
        self.socket_path, self.ticket_file = socket_path, ticket_file
        self.home = os.path.abspath(os.path.expanduser(home))
        self.repo = os.path.abspath(os.path.expanduser(repo))
        self.cores, self.nice = cores, nice
        self.idle, self.timeout = float(idle), float(timeout)
        self.relay_cmd = list(relay_cmd) if relay_cmd else None
        self.install_signals = install_signals
        self.stop = threading.Event()
        self.conn: RelayConn | None = None
        self._logfh: Any = None
        self._child: subprocess.Popen[bytes] | None = None

    def path(self, *parts: str) -> str:
        return os.path.join(self.home, *parts)

    def log(self, text: str) -> None:
        line = f"{time.strftime('%Y-%m-%dT%H:%M:%S')} [{os.getpid()}] {text}\n"
        for fh, s in ((self._logfh, line), (sys.stderr, f"check: {text}\n")):
            if fh is not None:
                try:
                    fh.write(s)
                    fh.flush()
                except (OSError, ValueError):
                    pass

    def run(self) -> int:
        if self.install_signals:
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, lambda _s, _f: self.stop.set())
            signal.signal(signal.SIGHUP, signal.SIG_IGN)
        for sub in ("", "trees", "runs", "results"):
            os.makedirs(self.path(sub), mode=0o700, exist_ok=True)
        self._logfh = open(self.path("check.log"), "a", encoding="utf-8")
        lock_fd = os.open(self.path("seat.lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            if not self._acquire_lock(lock_fd):
                return OK
            os.ftruncate(lock_fd, 0)
            os.pwrite(lock_fd, f"{os.getpid()}\n".encode("ascii"), 0)
            self.log(f"up: pid {os.getpid()}, checks={','.join(sorted(self.checks))}, socket={self.socket_path}")
            if ticket_expired(self.ticket_file):
                self.log("stopped: ticket expired")
                return REFUSED
            try:
                self._serve()
            except TicketRefused as err:
                self.log(f"stopped: ticket refused ({err})")
                return REFUSED
            except StopRequested:
                self.log("stopped on signal")
                return OK
        finally:
            os.close(lock_fd)
            if self._logfh is not None:
                self._logfh.close()
                self._logfh = None
        return OK

    def _acquire_lock(self, fd: int) -> bool:
        logged = False
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                pass
            if not logged:
                holder = os.pread(fd, 32, 0).decode("ascii", "replace").strip()
                self.log(f"another agent holds {self.home} (pid {holder or '?'}); waiting")
                logged = True
            if self.stop.wait(0.1):
                return False

    def _connect(self) -> RelayConn:
        argv = self.relay_cmd or [
            sys.executable, "-m", "tz", "relay", "--socket", self.socket_path, "--ticket-file", self.ticket_file,
        ]
        pkg_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
        conn = RelayConn(argv, _clean_env({"PYTHONPATH": pkg_root}))
        try:
            conn.request("initialize", {"protocolVersion": PROTOCOL, "capabilities": {}, "clientInfo": {"name": "tz-check-seat", "version": "2.0"}})
            conn.notify("notifications/initialized")
        except ConnectionDown:
            code, err = conn.why_ended()
            conn.close()
            if code == 2 and "closed" not in err.lower():
                raise TicketRefused(err or "ticket refused") from None
            raise ConnectionDown(err or "relay ended during handshake") from None
        return conn

    def _call_raw(self, tool: str, timeout: float = REPLY_TIMEOUT, **args: Any) -> dict[str, Any]:
        assert self.conn is not None
        reply = self.conn.tool(tool, args, timeout=timeout)
        if "refused" in reply:
            raise FleetRefusal(str(reply["refused"]))
        return reply

    def call(self, tool: str, timeout: float = REPLY_TIMEOUT, **args: Any) -> Any:
        return self._call_raw(tool, timeout=timeout, **args).get("ok")

    def _serve(self) -> None:
        backoff, tries = CONNECT_RETRY[0], 0
        while not self.stop.is_set():
            try:
                self.conn = self._connect()
            except ConnectionDown as err:
                if tries == 0:
                    self.log(f"disconnected: {err}; retrying")
                tries += 1
                if self.stop.wait(backoff):
                    raise StopRequested()
                backoff = min(backoff * 2, CONNECT_RETRY[1])
                continue

            self.log("connected" + (f" after {tries + 1} tries" if tries else ""))
            backoff, tries = CONNECT_RETRY[0], 0
            try:
                self._deliver_pending()
                idle_wait, need_take = min(IDLE_INITIAL, self.idle), True
                while not self.stop.is_set():
                    if need_take:
                        task = self.call("take")
                        if task is not None:
                            self._handle_task(task)
                            idle_wait, need_take = min(IDLE_INITIAL, self.idle), True
                            continue
                        need_take = False

                    # Event-driven idle wait via recv(wait=...) instead of spamming `take` (fixes v1 Limit 141).
                    reply = self._call_raw("recv", timeout=max(REPLY_TIMEOUT, idle_wait + 30.0), wait=idle_wait)
                    if self.stop.is_set():
                        raise StopRequested()
                    has_news = isinstance(reply.get("news"), list) and len(reply["news"]) > 0
                    if reply.get("ok") or has_news:
                        idle_wait, need_take = min(IDLE_INITIAL, self.idle), True
                    else:
                        idle_wait = min(idle_wait * 2, self.idle)
            except ConnectionDown as err:
                self.log(f"connection ended: {err}")
            finally:
                if self.conn is not None:
                    self.conn.close()
                    self.conn = None
        raise StopRequested()

    def _handle_task(self, task: dict[str, Any]) -> None:
        address = task.get("address")
        tid = task_id(address)
        if tid is None:
            self.log(f"refused malformed task address: {_short(address)}")
            if isinstance(address, str):
                self._fail(address, "check: invalid task address")
            return

        existing = self._load(tid)
        if existing is not None:
            if existing.get("state") in ("delivered", "kept"):
                self.log(f"{tid}: result already terminal ({existing['state']}); skipping")
                return
            if existing.get("state") == "done":
                self.log(f"{tid}: result already computed; delivering")
                self._deliver(existing)
                return

        try:
            name, commit, inputs = parse_objective(task.get("objective"), self.checks)
        except BadCheck as err:
            self.log(f"{tid}: rejected objective (0 processes started): {err}")
            self._fail(address, f"check: {err}")
            return
        try:
            self.call("note", text=f"check {name} @ {commit[:12]}", task=address)
        except FleetRefusal as err:
            self.log(f"{tid}: note refused ({err}); proceeding")
        try:
            tree = self._prepare_tree(tid, commit)
        except BadCheck as err:
            self.log(f"{tid}: {err}; check not started")
            self._fail(address, f"check: {err}")
            return
        self._deliver(self._execute(tid, address, name, commit, tree, inputs))

    def _fail(self, address: str, why: str) -> None:
        try:
            self.call("fail", note=why, task=address)
        except FleetRefusal as err:
            self.log(f"fail refused: {err}")

    # ---- Git verification & cached clean tree extraction ----

    def _git(self, tid: str, args: list[str], *, stdin_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
        env = _clean_env({
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_TERMINAL_PROMPT": "0", "HOME": self.home,
        })
        self.log(f"{tid}: git {shlex.join(args)}")
        return subprocess.run(
            ["git", *args], env=env, input=stdin_bytes,
            stdin=None if stdin_bytes is not None else subprocess.DEVNULL, capture_output=True, timeout=600,
        )

    def _prepare_tree(self, tid: str, commit: str) -> str:
        repo_dir = self.path("repo.git")
        if not os.path.isfile(os.path.join(repo_dir, "HEAD")):
            res = self._git(tid, ["init", "--bare", "-q", repo_dir])
            if res.returncode != 0:
                raise BadCheck(f"git init failed: {res.stderr.decode(errors='replace').strip()[-300:]}")
        res = self._git(tid, ["-C", repo_dir, "fetch", "-q", "--prune", "--no-tags", self.repo, "+refs/heads/*:refs/heads/*"])
        if res.returncode != 0:
            raise BadCheck(f"git fetch failed: {res.stderr.decode(errors='replace').strip()[-300:]}")
        res = self._git(tid, ["-C", repo_dir, "cat-file", "--batch-check=%(objectname) %(objecttype)"], stdin_bytes=(commit + "\n").encode("ascii"))
        if res.returncode != 0 or res.stdout.decode(errors="replace").strip() != f"{commit} commit":
            raise BadCheck(f"commit {commit} not found in {self.repo}")

        tree = self.path("trees", commit)
        if os.path.isdir(tree):
            return tree
        part = f"{tree}.part.{os.getpid()}"
        if os.path.isdir(part):
            shutil.rmtree(part)
        os.mkdir(part, 0o700)
        env = _clean_env({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "HOME": self.home})
        proc = subprocess.Popen(["git", "-C", repo_dir, "archive", "--format=tar", commit], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, env=env)
        try:
            assert proc.stdout is not None
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                tar.extractall(part, filter="data")
        except (tarfile.TarError, OSError) as err:
            proc.kill()
            shutil.rmtree(part, True)
            raise BadCheck(f"git archive of {commit} failed: {err}") from None
        finally:
            if proc.stdout:
                proc.stdout.close()
            proc.wait()
        if proc.returncode != 0:
            shutil.rmtree(part, True)
            raise BadCheck(f"git archive of {commit} exited {proc.returncode}")
        try:
            os.rename(part, tree)
        except OSError:
            shutil.rmtree(part, True)
            if not os.path.isdir(tree):
                raise
        return tree

    # ---- Isolated execution ----

    def _execute(
        self, tid: str, address: str, name: str, commit: str, tree: str, inputs: dict[str, Any] | None,
    ) -> dict[str, Any]:
        run_dir = self.path("runs", f"{tid}.{time.strftime('%Y%m%d-%H%M%S')}-{os.getpid()}")
        for sub in ("", "home", "tmp"):
            os.makedirs(os.path.join(run_dir, sub), mode=0o700, exist_ok=True)
        run_home, run_tmp = os.path.join(run_dir, "home"), os.path.join(run_dir, "tmp")

        inputs_file: str | None = None
        if inputs is not None or INPUTS_SLOT in self.checks[name]:
            inputs_file = os.path.join(run_dir, "inputs.json")
            fd = os.open(inputs_file, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(inputs if inputs is not None else {}, fh, sort_keys=True)
                fh.write("\n")

        extra = {
            "HOME": run_home, "TMPDIR": run_tmp,
            "XDG_STATE_HOME": os.path.join(run_home, ".local", "state"),
            "XDG_CACHE_HOME": os.path.join(run_home, ".cache"),
            "XDG_CONFIG_HOME": os.path.join(run_home, ".config"),
            "TZ_CHECK_NAME": name, "TZ_CHECK_COMMIT": commit,
        }
        if inputs_file is not None:
            extra["TZ_CHECK_INPUTS"] = inputs_file
        argv = argv_for(self.checks, name, commit, cores=self.cores, nice=self.nice, inputs_file=inputs_file)
        out_path, result_file = os.path.join(run_dir, "out"), self.path("results", f"{tid}.json")

        record: dict[str, Any] = {
            "v": 2, "task": address, "check": name, "commit": commit, "argv": argv,
            "out": out_path, "file": result_file, "state": "running", "started": time.time(),
        }
        if inputs is not None:
            record["inputs"] = inputs
        self._save(tid, record)
        self.log(f"{tid}: start {shlex.join(argv)} (cwd={tree})")

        t0 = time.monotonic()
        with open(out_path, "wb") as fh:
            try:
                self._child = subprocess.Popen(
                    argv, cwd=tree, env=_clean_env(extra), stdin=subprocess.DEVNULL,
                    stdout=fh, stderr=subprocess.STDOUT, start_new_session=True,
                )
            except OSError as err:
                fh.write(f"check: failed to start: {err}\n".encode("utf-8"))
                self._child = None

        code, timed_out = self._wait_child(t0) if self._child is not None else (None, False)
        seconds = round(time.monotonic() - t0, 3)
        if self.stop.is_set():
            record.update(state="stopped", ended=time.time())
            self._save(tid, record)
            raise StopRequested()

        with open(out_path, "rb") as fh:
            fh.seek(max(0, os.fstat(fh.fileno()).st_size - 65536))
            text = fh.read().decode("utf-8", "replace")

        res_payload: dict[str, Any] = {
            "check": name, "commit": commit, "code": code, "ok": code == 0 and not timed_out,
            "line": summary(text), "tail": tail(text), "seconds": seconds, "file": result_file,
        }
        if inputs is not None:
            res_payload["inputs"] = inputs
        if timed_out:
            res_payload["timeout"] = self.timeout
        record.update(result=res_payload, state="done", ended=time.time())
        self._save(tid, record)
        self.log(f"{tid}: done exit={code}{' (timeout)' if timed_out else ''} in {seconds}s: {res_payload['line']}")
        return record

    def _wait_child(self, t0: float) -> tuple[int, bool]:
        proc = self._child
        assert proc is not None
        timed_out = False
        while True:
            try:
                proc.wait(0.1)
                break
            except subprocess.TimeoutExpired:
                pass
            over = time.monotonic() - t0 > self.timeout
            if self.stop.is_set() or over:
                timed_out = over and not self.stop.is_set()
                try:
                    os.killpg(proc.pid, signal.SIGTERM)
                except OSError:
                    pass
                try:
                    proc.wait(1.0)
                except subprocess.TimeoutExpired:
                    try:
                        os.killpg(proc.pid, signal.SIGKILL)
                    except OSError:
                        pass
                    proc.wait()
                break
        self._child = None
        return proc.returncode, timed_out

    # ---- Atomic result persistence & exactly-once delivery ----

    def _load(self, tid: str) -> dict[str, Any] | None:
        try:
            with open(self.path("results", f"{tid}.json"), encoding="utf-8") as fh:
                data = json.load(fh)
        except (FileNotFoundError, OSError, ValueError):
            return None
        return data if isinstance(data, dict) else None

    def _save(self, tid: str, record: dict[str, Any]) -> None:
        rdir = self.path("results")
        path, tmp = os.path.join(rdir, f"{tid}.json"), os.path.join(rdir, f"{tid}.json.{os.getpid()}.tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(record, fh, indent=1, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        _fsync_dir(rdir)

    def _deliver_pending(self) -> None:
        for fname in sorted(os.listdir(self.path("results"))):
            if fname.endswith(".json"):
                rec = self._load(fname[:-5])
                if rec is not None and rec.get("state") == "done":
                    self._deliver(rec)

    def _deliver(self, record: dict[str, Any]) -> None:
        if record.get("state") in ("delivered", "kept"):
            return
        task_addr = record.get("task")
        tid = task_id(task_addr)
        if not isinstance(task_addr, str) or tid is None:
            return
        try:
            self.call("recv")
        except FleetRefusal as err:
            self.log(f"{tid}: recv refused ({err})")
        try:
            self.call("finish", result=record["result"], task=task_addr)
            record["state"] = "delivered"
            self.log(f"{tid}: delivered")
        except FleetRefusal as err:
            why = str(err)
            if "completed" in why.lower():
                record.update(state="delivered", note="a retry was told it is completed")
                self.log(f"{tid}: already completed on fleet; marked delivered")
            elif self._try_reclaim_and_finish(tid, task_addr, record):
                return
            else:
                record.update(state="kept", why=why)
                self.log(f"{tid}: task cancelled or handed over ({why}); kept at {record['file']}")
        record["told"] = time.time()
        self._save(tid, record)

    def _try_reclaim_and_finish(self, tid: str, task_addr: str, record: dict[str, Any]) -> bool:
        try:
            info = self.call("read", address=task_addr)
        except FleetRefusal:
            return False
        if not isinstance(info, dict):
            return False
        if info.get("status") == "completed":
            record.update(state="delivered", note="confirmed completed on reconnect", told=time.time())
            self._save(tid, record)
            return True
        if info.get("status") == "ready":
            taken = self.call("take")
            if isinstance(taken, dict) and taken.get("address") == task_addr:
                try:
                    self.call("finish", result=record["result"], task=task_addr)
                    record.update(state="delivered", note="reclaimed after drop and finished", told=time.time())
                    self._save(tid, record)
                    self.log(f"{tid}: reclaimed after drop and delivered")
                    return True
                except FleetRefusal as err2:
                    if "completed" in str(err2).lower():
                        record.update(state="delivered", note="a retry was told it is completed", told=time.time())
                        self._save(tid, record)
                        return True
        return False


def run_check_seat(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `tz check-seat`."""
    p = argparse.ArgumentParser(prog="tz check-agent", description="Walled deterministic check agent.")
    p.add_argument("--list", required=True)
    p.add_argument("--ticket-file", required=True)
    p.add_argument("--socket", required=True)
    p.add_argument("--home", default=DEFAULT_CHECK_HOME)
    p.add_argument("--repo", default=DEFAULT_CHECK_REPO)
    p.add_argument("--cores")
    p.add_argument("--nice", type=int, default=NICE)
    p.add_argument("--idle", type=float, default=IDLE_WAIT)
    p.add_argument("--timeout", type=float, default=CHECK_TIMEOUT)
    try:
        args = p.parse_args(argv)
    except SystemExit as exc:
        return BAD if exc.code else OK

    def refuse(why: str) -> int:
        sys.stderr.write(f"check: refused: {why}\n")
        return BAD

    if args.cores is not None and (CORES_RE.fullmatch(args.cores) is None or shutil.which("taskset") is None):
        return refuse(f"--cores {args.cores!r} invalid or taskset missing")
    if not 0 <= args.nice <= 19:
        return refuse("--nice must be 0..19")
    if not (args.idle > 0 and args.timeout > 0):
        return refuse("--idle and --timeout must be > 0")
    try:
        checks = load_check_list(args.list)
    except BadCheck as err:
        return refuse(str(err))
    try:
        return CheckSeat(
            checks=checks, socket_path=args.socket, ticket_file=args.ticket_file,
            home=args.home, repo=args.repo, cores=args.cores, nice=args.nice, idle=args.idle, timeout=args.timeout,
        ).run()
    except OSError as err:
        sys.stderr.write(f"check: failed: {err}\n")
        return FAILED


# ---- Resilient SSH Unix-Socket Forwarder (`link`) ----

def _say_link(text: str) -> None:
    try:
        sys.stderr.write(f"link: {text}\n")
        sys.stderr.flush()
    except (OSError, ValueError):
        pass


def round_argv(ssh: list[str], host: str, remote_dir: str, local_socket: str, far_cmd: list[str], sock_name: str) -> list[str]:
    """Build one SSH forward round argv with atomic remote `sock` symlink swap."""
    remote_shell = (
        f"cd {shlex.quote(remote_dir)} && "
        f"ln -s {shlex.quote(sock_name)} sock.tmp.$$ && "
        f"mv -f sock.tmp.$$ sock && "
        f"exec {' '.join(shlex.quote(a) for a in far_cmd)}"
    )
    argv = list(ssh)
    for opt in SSH_OPTIONS:
        argv += ["-o", opt]
    return argv + ["-R", f"{remote_dir}/{sock_name}:{local_socket}", host, remote_shell]


class Link:
    """Keeps an SSH Unix-socket forward + remote seat alive with exponential backoff."""

    def __init__(
        self, ssh: list[str], host: str, remote_dir: str, local_socket: str, far_cmd: list[str],
        *, retry: tuple[float, float] = LINK_RETRY, install_signals: bool = True,
    ) -> None:
        self.ssh, self.host, self.remote_dir, self.local_socket, self.far_cmd = list(ssh), host, remote_dir, local_socket, list(far_cmd)
        self.retry, self.install_signals = retry, install_signals
        self.stop = threading.Event()
        self.proc: subprocess.Popen[bytes] | None = None
        self.rounds = 0
        self.waits: list[float] = []

    def _on_stop(self, signum: int, frame: Any) -> None:
        self.stop.set()
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except OSError:
                pass

    def run(self) -> int:
        if self.install_signals:
            for sig in (signal.SIGTERM, signal.SIGINT):
                signal.signal(sig, self._on_stop)
        wait = self.retry[0]
        while not self.stop.is_set():
            self.rounds += 1
            sock_name = f"s.{secrets.token_hex(4)}"
            argv = round_argv(self.ssh, self.host, self.remote_dir, self.local_socket, self.far_cmd, sock_name)
            t0 = time.monotonic()
            try:
                self.proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL)
            except OSError as err:
                _say_link(f"round {self.rounds}: cannot start {self.ssh[0]}: {err}")
                code: int | None = None
            else:
                _say_link(f"round {self.rounds}: pid {self.proc.pid} ({self.remote_dir}/{sock_name} -> {self.local_socket})")
                code = self._wait_proc()
            lasted = time.monotonic() - t0
            if self.stop.is_set():
                break
            if code in STOP_CODES:
                _say_link(f"round {self.rounds}: exit {code}: {STOP_CODES[code]}")
                return code
            if lasted >= self.retry[1]:
                wait = self.retry[0]
            self.waits.append(wait)
            _say_link(f"round {self.rounds}: dropped (exit {code}) after {lasted:.1f}s; retry in {wait:g}s")
            if self.stop.wait(wait):
                break
            wait = min(wait * 2, self.retry[1])
        _say_link("stopped on signal")
        return OK

    def _wait_proc(self) -> int:
        proc = self.proc
        assert proc is not None
        while True:
            try:
                code = proc.wait(0.2)
                break
            except subprocess.TimeoutExpired:
                if self.stop.is_set():
                    try:
                        code = proc.wait(5.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        code = proc.wait()
                    break
        self.proc = None
        return code


def run_link(argv: list[str] | None = None) -> int:
    """CLI entrypoint for `tz link`."""
    raw = sys.argv[1:] if argv is None else list(argv)
    far: list[str] = []
    if "--" in raw:
        cut = raw.index("--")
        raw, far = raw[:cut], raw[cut + 1:]
    p = argparse.ArgumentParser(
        prog="tz link",
        usage="tz link --host USER@HOST --remote-dir DIR (--socket SOCK | --fleet NAME [--home H]) [--ssh CMD] [--retry FIRST,MOST] -- FAR_CMD...",
    )
    p.add_argument("--host", required=True)
    p.add_argument("--remote-dir", required=True)
    p.add_argument("--socket")
    p.add_argument("--fleet")
    p.add_argument("--home")
    p.add_argument("--ssh", default="ssh")
    p.add_argument("--retry", default=f"{LINK_RETRY[0]:g},{LINK_RETRY[1]:g}")
    try:
        args = p.parse_args(raw)
    except SystemExit as exc:
        return BAD if exc.code else OK

    def refuse(why: str) -> int:
        _say_link(f"refused: {why}")
        return BAD

    if not far:
        return refuse("provide remote command after --")
    if args.socket is None:
        if args.fleet is None:
            return refuse("provide --socket or --fleet")
        base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
        from ..daemon.auth import sock_path

        args.socket = sock_path(os.path.join(os.path.abspath(args.home or os.path.join(base, "thinkzero", "fleets")), args.fleet))
    elif args.fleet is not None or args.home is not None:
        return refuse("--socket cannot be combined with --fleet or --home")
    local_socket, remote_dir = os.path.abspath(args.socket), args.remote_dir.rstrip("/")
    if not remote_dir.startswith("/"):
        return refuse(f"--remote-dir {args.remote_dir!r} must be an absolute path")
    for label, path in (("--remote-dir", remote_dir), ("--socket", local_socket)):
        if ":" in path or any(ch.isspace() for ch in path):
            return refuse(f"{label} {path!r} must not contain ':' or whitespace")
    if not args.host or args.host.startswith("-"):
        return refuse(f"invalid --host {args.host!r}")
    try:
        first, most = (float(x) for x in args.retry.split(",", 1))
    except ValueError:
        return refuse("--retry must be FIRST,MOST seconds")
    if not (math.isfinite(first) and math.isfinite(most) and 0 < first <= most):
        return refuse("--retry requires 0 < FIRST <= MOST")
    return Link(shlex.split(args.ssh), args.host, remote_dir, local_socket, far, retry=(first, most)).run()
