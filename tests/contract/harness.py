"""A scratch fleet in a temp dir for the contract fixtures. Never touches the live fleet."""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from dataclasses import dataclass

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
BIN = os.environ.get("TZ_CONTRACT_BIN")  # an installed tz to hold to the same contract; default: this checkout
FLEET = "fx"


@dataclass
class R:
    rc: int
    out: str
    err: str

    def json(self):
        return json.loads(self.out)


def addr(text: str) -> str:
    """The first tz:// address in a line of output."""
    m = re.search(r"tz://\S+?(?=[.,]?(\s|$))", text)
    assert m, text
    return m.group(0)


def norm(text: str) -> str:
    """Strip what changes between runs: ids, hashes, clocks, pids, paths."""
    text = re.sub(r"\b[0-9a-f]{16}\b", "<id>", text)
    text = re.sub(r"\bat: \d+:<id>", "at: <seq>:<id>", text)
    text = re.sub(r"\d{4}-\d\d-\d\dT[\d:.]+Z", "<time>", text)
    text = re.sub(r"\bpid \d+", "pid <n>", text)
    text = re.sub(r"\b\d+[smh]\b(?= ago|,|\.| |$)", "<dur>", text)
    return text


# Harness markers and config homes. A fixture must print the same under Claude Code, Codex, Pi or a plain shell,
# and must never read or write the real ~/.claude, ~/.codex, ~/.pi or ~/.local/state.
_DROP = ("TZ_", "CLAUDE", "CODEX", "PI_CODING_AGENT", "CURSOR_", "AI_AGENT", "XDG_", "DO_NOT_TRACK")


def env_for(home: str, seat: str, fleet: str = FLEET) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith(_DROP) and k not in ("PYTHONPATH", "HOME", "CI", "GITHUB_ACTIONS")}
    user = os.path.join(os.path.dirname(home), "user")  # a scratch $HOME next to the scratch TZ_HOME
    os.makedirs(user, exist_ok=True)
    env.update(TZ_HOME=home, TZ_FLEET=fleet, TZ_AGENT=seat, TZ_TELEMETRY="0", HOME=user,
               XDG_STATE_HOME=os.path.join(user, ".local", "state"), XDG_CACHE_HOME=os.path.join(user, ".cache"),
               XDG_CONFIG_HOME=os.path.join(user, ".config"), GIT_CONFIG_NOSYSTEM="1")
    if not BIN:  # an installed tz brings its own code
        env["PYTHONPATH"] = SRC
    return env


def interpreter() -> list[str]:
    """The Python that runs the tz under test: this one for the checkout, the shebang of an installed script."""
    if not BIN:
        return [sys.executable]
    with open(BIN, encoding="utf-8", errors="replace") as fh:
        first = fh.readline()
    if not first.startswith("#!") or "python" not in first:
        raise unittest.SkipTest(f"{BIN} is not a Python script, so its parser cannot be read")
    return first[2:].split()


class Scratch(unittest.TestCase):
    """One scratch fleet and one tiny git repo per test class. Seats are just names."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.mkdtemp(prefix="tz-contract-")
        cls.home = os.path.join(cls.tmp, "home")
        cls.repo = os.path.join(cls.tmp, "repo")
        os.makedirs(cls.home)
        os.makedirs(cls.repo)
        git = ["git", "-c", "user.name=t", "-c", "user.email=t@t.test", "-c", "init.defaultBranch=main"]
        genv = env_for(cls.home, "ctl")
        subprocess.run([*git, "init", "-q", "."], cwd=cls.repo, check=True, env=genv)
        subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "init"], cwd=cls.repo, check=True, env=genv)
        cls.tz("ctl", "up")

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tz("ctl", "stop", timeout=45)  # above the stand's own stop wait (30s), so its "did not stop" line prints
        shutil.rmtree(cls.tmp, ignore_errors=True)

    @classmethod
    def tz(cls, seat: str, *args: str, stdin: str | None = None, timeout: float = 30, extra_env: dict | None = None) -> R:
        cmd = [BIN] if BIN else [sys.executable, "-m", "tz"]
        env = {**env_for(cls.home, seat), **(extra_env or {})}
        p = subprocess.run([*cmd, *args], cwd=cls.repo, env=env, input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=timeout)
        return R(p.returncode, p.stdout, p.stderr)

    def show(self, r: R, *argv: str) -> str:
        return f"$ tz {shlex.join(argv)}\nrc={r.rc}\nout={r.out!r}\nerr={r.err!r}"


class Seats(Scratch):
    """Hands each test its own seat names and paths, so tests share one fleet without sharing state."""

    _n = 0

    def seat(self, tag: str = "s") -> str:
        Seats._n += 1
        return f"{tag}{Seats._n}"

    def path(self, ext: str = "py") -> str:
        Seats._n += 1
        return f"f{Seats._n}.{ext}"

    def fresh(self) -> str:
        """A new seat whose news cursor is at the tip: its first brief shows the backlog, the second moves past it."""
        b = self.seat()
        self.tz(b, "brief")
        self.tz(b, "brief")
        return b

    def ok(self, seat: str, *args: str, **kw) -> R:
        r = self.tz(seat, *args, **kw)
        self.assertEqual(r.rc, 0, self.show(r, *args))
        return r
