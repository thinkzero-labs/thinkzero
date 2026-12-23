"""The two harnesses `tz host` can wake: Codex through its local app-server, Claude Code through its background sessions.

Each one answers the same calls: start a session, say what state it is in, start its next turn, stop it, open it. A state
is idle, working, prompt (it waits for a person), closed, or unknown. Unknown never gets a wake.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import subprocess
import time
from typing import Any, Callable

from .codex_rpc import Client, Refused, RpcError

SETTLE = 20.0  # Claude Code revives a killed session after about 11 s. Until then "no process" does not mean closed
GAP = 90.0  # looks further apart than this, as when the Mac slept, could miss a revive, so the SETTLE wait starts again


class HostError(RuntimeError):
    pass


class Unsure(HostError):
    """The wake may have reached the session, so it counts as a try."""


class Codex:
    """Sessions in the local Codex app-server. Loaded threads stay up with nobody attached."""

    name = "codex"

    def __init__(self, home: str | None = None, binary: str = "codex") -> None:
        self.home = home or os.environ.get("CODEX_HOME") or os.path.expanduser("~/.codex")
        self.bin = binary
        self.sock = os.path.join(self.home, "app-server-control", "app-server-control.sock")

    def _env(self) -> dict[str, str]:
        # The app-server outlives this command and serves every Codex session, so it must not carry one seat's name.
        return {k: v for k, v in os.environ.items() if not k.startswith("CLAUDE") and k not in ("TZ_AGENT", "TZ_FLEET", "TZ_SEAT_FILE")} | {"CODEX_HOME": self.home}

    def _client(self, up: bool = False) -> Client:
        try:
            return Client(self.sock, 20)
        except (OSError, RpcError):
            if not up:
                raise
        p = subprocess.run([self.bin, "app-server", "daemon", "start"], env=self._env(), capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120)
        try:
            return Client(self.sock, 20)
        except OSError as err:
            raise HostError(f"Codex's app-server is not running and did not start: {(p.stderr or p.stdout).strip()[-200:] or err}") from None

    def _opts(self, rec: dict[str, Any]) -> dict[str, Any]:
        """Sent on every start and resume: a thread loaded again after a crash has lost its tz tools otherwise."""
        config: dict[str, Any] = {"mcp_servers": {"tz": {"command": rec["relay"][0], "args": rec["relay"][1:], "env": rec["env"],
                                                         "default_tools_approval_mode": "approve"}}}
        if rec.get("effort"):
            config["model_reasoning_effort"] = rec["effort"]
        out = {"cwd": rec["cwd"], "config": config, "approvalPolicy": rec.get("approval") or "on-request", "sandbox": rec.get("sandbox") or "workspace-write"}
        return out | ({"model": rec["model"]} if rec.get("model") else {})

    def start(self, rec: dict[str, Any], prompt: str) -> str:
        with self._client(up=True) as c:
            sid = c.call("thread/start", self._opts(rec))["thread"]["id"]
            c.call("turn/start", {"threadId": sid, "input": [{"type": "text", "text": prompt}]})
        return sid

    @staticmethod
    def _status(c: Client, sid: str) -> str:
        try:
            st = c.call("thread/read", {"threadId": sid})["thread"]["status"]
        except RpcError as err:
            return "working" if "is empty" in str(err) else "unknown"  # empty: its first turn has not reached the disk
        if st["type"] == "active":
            return "prompt" if st.get("activeFlags") else "working"
        return {"idle": "idle", "notLoaded": "closed", "systemError": "closed"}.get(st["type"], "unknown")

    def states(self, recs: list[dict[str, Any]]) -> dict[str, str]:
        out = {r["session"]: "unknown" for r in recs}
        try:
            if out:
                with self._client() as c:
                    for sid in out:
                        out[sid] = self._status(c, sid)
        except (FileNotFoundError, ConnectionRefusedError):
            return dict.fromkeys(out, "closed")  # no app-server: every session is closed, and saved
        except (OSError, RpcError):
            pass
        return out

    def load(self, rec: dict[str, Any]) -> None:
        with self._client(up=True) as c:
            c.call("thread/resume", {"threadId": rec["session"], "excludeTurns": True, **self._opts(rec)})

    def wake(self, rec: dict[str, Any], state: str, text: str, commit: Callable[[], None]) -> bool:
        with self._client(up=True) as c:
            if state == "closed":
                c.call("thread/resume", {"threadId": rec["session"], "excludeTurns": True, **self._opts(rec)})
            if self._status(c, rec["session"]) != "idle":  # someone may have typed since the host looked
                return False
            commit()
            try:
                c.call("turn/start", {"threadId": rec["session"], "input": [{"type": "text", "text": text}]})
            except Refused:
                raise
            except (OSError, RpcError) as err:
                raise Unsure(f"no clear answer to the wake: {err}") from err
        return True

    def hint(self, rec: dict[str, Any]) -> str:
        return "Open the session and look"

    def stop(self, rec: dict[str, Any]) -> bool:
        return False  # nothing is closed here: Codex unloads a thread nobody uses

    def attach(self, rec: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
        return [self.bin, "resume", "--remote", f"unix://{self.sock}", "-C", rec["cwd"], rec["session"]], {"CODEX_HOME": self.home}


class Claude:
    """Claude Code background sessions. An open one wakes itself through the Stop hook `tz init` wires. A closed one is resumed.

    Claude Code starts a copy, so a second agent on the same seat, when a session is resumed while it runs, resumed with
    any flag, or resumed in the seconds before it revives a killed one. So: no flags, only once it is surely closed, and
    a copy that appears anyway is stopped at once. An open session is never stopped: this cannot see who is using it."""

    name = "claude"
    nap = 0.25
    every = 5.0  # seconds one session list is used for. A listing starts a process, and a seat can be held for hours

    def __init__(self, binary: str = "claude", clock: Callable[[], float] = time.time) -> None:
        self.bin, self.clock = binary, clock
        self.gone: dict[str, float] = {}  # session -> when its process was first missing. 0: stopped on purpose
        self.looked = 0.0
        self.seen: dict[str, tuple[float, list[dict[str, Any]]]] = {}  # folder -> when it was listed, and the list

    def _env(self) -> dict[str, str]:
        # Started from inside another Claude session, its variables would describe that one.
        return {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "TZ_"))}

    def _run(self, args: list[str], cwd: str, timeout: float = 60) -> str:
        p = subprocess.run([self.bin, *args], cwd=cwd, env=self._env(), capture_output=True, text=True, encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL, timeout=timeout)
        if p.returncode:
            raise HostError((p.stderr or p.stdout).strip()[-300:] or f"claude exited {p.returncode}")
        return p.stdout

    def _rows(self, cwd: str) -> list[dict[str, Any]]:
        try:
            rows = json.loads(self._run(["agents", "--json", "--all", "--cwd", cwd], cwd, 20))
        except ValueError as err:
            raise HostError(f"cannot read claude's session list: {err}") from None
        if not isinstance(rows, list):
            raise HostError("cannot read claude's session list")
        return [r for r in rows if isinstance(r, dict)]

    def _args(self, rec: dict[str, Any], text: str) -> list[str]:
        args = ["--bg", "-n", f"tz-host-{rec['seat']}", "--settings", json.dumps({**(rec.get("settings") or {}), "env": rec["env"]})]
        args += ["--model", rec["model"]] if rec.get("model") else []
        return [*args, text, *(rec.get("args") or [])]  # the text goes first: a flag that takes a list would swallow it

    def start(self, rec: dict[str, Any], prompt: str) -> str:
        name, rows = f"tz-host-{rec['seat']}", self._rows(rec["cwd"])
        if alive := [r for r in rows if r.get("name") == name and r.get("pid")]:
            raise HostError(f"a session named {name} already runs in this folder. If it is yours to close: claude stop {alive[0].get('id')}")
        before = {r.get("sessionId") for r in rows}
        self._run(self._args(rec, prompt), rec["cwd"])
        for _ in range(40):
            with contextlib.suppress(HostError, OSError, subprocess.SubprocessError):  # it runs now, so keep looking for it
                new = [r for r in self._rows(rec["cwd"]) if r.get("sessionId") and r["sessionId"] not in before and r.get("name") == name]
                if new:
                    return str(new[0]["sessionId"])
            time.sleep(self.nap)
        raise HostError(f"claude started {name} but does not list it, so it is not hosted. Find it in `claude agents` and stop it before you start {rec['seat']} again")

    def states(self, recs: list[dict[str, Any]]) -> dict[str, str]:
        out = {r["session"]: "unknown" for r in recs}  # not listed, or no list: it may be running
        now, before = self.clock(), self.looked
        self.looked = now
        self.seen = {cwd: (t, rows) for cwd, (t, rows) in self.seen.items() if now - t < self.every}
        # A session nobody looked at for a while, as when the Mac slept, may have run and died again: its old time means nothing.
        self.gone = {sid: t for sid, t in self.gone.items() if now - before < GAP}
        for cwd in {r["cwd"] for r in recs}:
            try:
                if cwd not in self.seen:
                    self.seen[cwd] = now, self._rows(cwd)
            except (HostError, OSError, subprocess.SubprocessError):
                continue
            rows = self.seen[cwd][1]
            for r in sorted(rows, key=lambda r: bool(r.get("pid"))):
                sid = r.get("sessionId")
                if sid in out and r.get("pid"):
                    out[sid] = {"busy": "working", "waiting": "prompt", "idle": "idle"}.get(str(r.get("status")), "unknown")
                    self.gone.pop(sid, None)
                elif sid in out:
                    out[sid] = "closed"
                    self.gone[sid] = 0 if r.get("state") == "stopped" else self.gone.get(sid) or now
        return out

    def load(self, rec: dict[str, Any]) -> None:
        pass  # claude attach opens a stopped session itself

    def wake(self, rec: dict[str, Any], state: str, text: str, commit: Callable[[], None]) -> bool:
        sid, cwd = rec["session"], rec["cwd"]
        if state != "closed":
            return False  # its own Stop hook holds this mail
        if self.clock() - self.gone.get(sid, self.clock()) < SETTLE:
            return False
        rows = self._rows(cwd)
        if any(r.get("pid") for r in rows if r.get("sessionId") == sid) or sid not in {r.get("sessionId") for r in rows}:
            return False  # it came back since the host looked
        self.gone.pop(sid, None)
        self.seen.pop(cwd, None)
        commit()
        try:  # No flags: the session keeps the ones it was started with. With flags, or while it runs, Claude Code starts a copy.
            out = self._run(["--bg", "--resume", sid, text], cwd)
        except subprocess.TimeoutExpired as err:
            raise Unsure("claude did not answer the wake in time") from err
        short = re.search(r"backgrounded \W+ ?([0-9a-f]{8})\b", out)
        if short and sid.startswith(short[1]):
            return True
        self._stop_copies(cwd, {r.get("id") for r in rows}, short[1] if short else "", text)
        return True

    def _stop_copies(self, cwd: str, before: set[Any], told: str, text: str) -> None:
        """Two agents on one seat is worse than a late wake. Stops only what this wake made: the id claude printed, or a
        new session in this folder named after this wake's text, as Claude Code names every copy."""
        head = text.splitlines()[0]

        def ours(name: str) -> bool:  # the name can be cut short
            return name.startswith(head) or len(name) >= 20 and head.startswith(name.rstrip(".… "))

        try:
            new = {str(r["id"]) for r in self._rows(cwd) if r.get("id") and r["id"] not in before and ours(str(r.get("name")))}
        except (HostError, OSError, subprocess.SubprocessError):
            new = set()
        left, copies = [], sorted(new | ({told} - before - {""}))
        for short in copies:
            try:
                self._run(["stop", short], cwd)
            except (HostError, OSError, subprocess.SubprocessError):
                left.append(short)
        if left:
            raise Unsure(f"Claude Code made a copy of this session and it did not stop. Stop it: claude stop {' '.join(left)}")
        if copies:
            raise Unsure(f"the session was already running again, so Claude Code made a copy ({', '.join(copies)}). Stopped the copy")
        raise Unsure("cannot read Claude Code's answer to the wake")

    def hint(self, rec: dict[str, Any]) -> str:
        return f"It may not hear mail, as after a crash. If nobody is using it, run `claude stop {rec['session'][:8]}` and the next pass wakes it"

    def _short(self, rec: dict[str, Any]) -> str:
        return next((str(r["id"]) for r in self._rows(rec["cwd"]) if r.get("sessionId") == rec["session"] and r.get("id")), "")

    def stop(self, rec: dict[str, Any]) -> bool:
        short = self._short(rec)
        if short:
            self._run(["stop", short], rec["cwd"])
        return bool(short)

    def attach(self, rec: dict[str, Any]) -> tuple[list[str], dict[str, str]]:
        short = self._short(rec)
        return ([self.bin, "attach", short] if short else [self.bin, "--resume", rec["session"]]), {}
