"""`tz try`: a ten-second collision demo in a throwaway repo. Here, not in face/, because it runs subprocesses."""

from __future__ import annotations

import os
import shlex
import subprocess
import sys
import tempfile
import time
from typing import TextIO

from ..daemon.autostart import _pkg_parent
from ..cli.output import EXIT_OVERLAP, fail, next_step


def run_try(*, out: TextIO | None = None) -> int:
    """Two seats in two worktrees claim one file in a throwaway repo. Nothing outside a temp dir is touched."""
    w = out or sys.stdout
    t0 = time.monotonic()
    base = tempfile.mkdtemp(prefix="tz-try-")
    home, repo, other = (os.path.join(base, n) for n in ("state", "wt-a", "wt-b"))
    env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE_CODE_SESSION", "TERM_SESSION"))}
    env.update({"TZ_HOME": home, "TMPDIR": base, "PYTHONPATH": _pkg_parent(), "GIT_CONFIG_GLOBAL": os.devnull})

    def git(*argv: str, cwd: str = repo) -> None:
        subprocess.run(["git", "-c", "user.name=tz", "-c", "user.email=tz@localhost", *argv], cwd=cwd, env=env, check=True, capture_output=True)

    def tz(agent: str, cwd: str, *argv: str) -> subprocess.CompletedProcess[str]:
        print(f"$ cd {os.path.basename(cwd)} && TZ_AGENT={agent} tz {' '.join(shlex.quote(a) for a in argv)}", file=w)
        proc = subprocess.run([sys.executable, "-P", "-m", "tz", *argv], cwd=cwd, env={**env, "TZ_AGENT": agent}, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=20)
        w.write(proc.stdout + proc.stderr)
        return proc

    try:
        os.makedirs(os.path.join(repo, "src"))
        with open(os.path.join(repo, "src", "auth.py"), "w", encoding="utf-8") as f:
            f.write("def login():\n    return True\n")
        git("init", "-q")
        git("add", ".")
        git("commit", "-qm", "start")
        git("worktree", "add", "-q", other)
        print(f"tz try: two agents, two worktrees, one file. All in {base}\n", file=w)
        tz("alice", repo, "claim", "src/auth.py", "rotate keys")
        hit = tz("bob", other, "claim", "src/auth.py", "fix login")
    except (OSError, subprocess.SubprocessError) as err:
        return fail("try", err, "tz doctor")
    finally:
        subprocess.run([sys.executable, "-P", "-m", "tz", "stop", "--home", home, "--wait", "5"], cwd=repo, env=env, capture_output=True, timeout=20)
    took = time.monotonic() - t0
    if hit.returncode != EXIT_OVERLAP:
        return fail("try", f"bob saw no overlap (exit {hit.returncode}, {took:.1f}s)", "tz doctor")
    print(f"\ntz try: bob saw alice's claim before he edited, in {took:.1f}s. The scratch repo stays in {base}.", file=w)
    next_step("tz init in your repo, then tz claim <path> before you edit")
    return 0
