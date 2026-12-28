from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import unittest

from tz.gym.ablation import _run_blind_session
from tz.gym.pilot_meter import Meter

INIT_KEY = {"type": "system", "subtype": "init", "apiKeySource": "ANTHROPIC_API_KEY", "tools": ["Bash", "WebFetch", "Agent"]}
INIT_OK = {"type": "system", "subtype": "init", "apiKeySource": "none", "tools": ["Read", "Bash"]}
INIT_BARE = {"type": "system", "subtype": "init"}
ASSISTANT = {"type": "assistant", "message": {}}
RESULT = {"type": "result", "usage": {"input_tokens": 5, "output_tokens": 7}}


def _fake(tmp: str, lines: list[dict], sleep: int = 0) -> str:
    """A fake `claude`: prints the lines, records its pid, then sleeps."""
    path = os.path.join(tmp, "fakeclaude")
    with open(path, "w", encoding="utf-8") as f:
        f.write("#!/bin/sh\n" + "".join(f"echo '{json.dumps(x)}'\n" for x in lines))
        f.write(f"echo $$ > '{tmp}/pid'\n")
        if sleep:
            f.write(f"sleep {sleep}\n")
    os.chmod(path, 0o700)
    return path


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _run(tmp: str, fake: str, timeout: float = 20.0) -> dict:
    return _run_blind_session(
        agent="a", harness="claude", seat_opts={"bin": fake}, prompt="p", cwd=tmp,
        run_root=os.path.join(tmp, "run"), timeout=timeout,
    )


class TestBlindSessionGuards(unittest.TestCase):
    def test_api_key_and_extra_tools_stop_the_session_and_are_a_fault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t0 = time.monotonic()
            res = _run(tmp, _fake(tmp, [INIT_KEY], sleep=30))
            self.assertLess(time.monotonic() - t0, 15)
            self.assertTrue(any("apiKeySource" in f for f in res["faults"]), res["faults"])

    def test_clean_init_runs_to_the_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run(tmp, _fake(tmp, [INIT_OK, RESULT]))
            self.assertEqual((res["returncode"], res["faults"]), (0, []))

    def test_token_cap_kill_is_named_not_silent(self) -> None:
        over = {"type": "assistant", "message": {"id": "m1", "usage": {"input_tokens": 1, "output_tokens": 50}}}
        with tempfile.TemporaryDirectory() as tmp:
            meter = Meter("claude", 10)
            res = _run_blind_session(
                agent="a", harness="claude", seat_opts={"bin": _fake(tmp, [INIT_OK, over], sleep=30), "pilot_meter": meter},
                prompt="p", cwd=tmp, run_root=os.path.join(tmp, "run"), timeout=20.0,
            )
            self.assertTrue(meter.receipt().get("budget_exhausted"))
            self.assertEqual((res["returncode"], res["faults"]), (-signal.SIGKILL, ["worker token cap exceeded"]))

    def test_init_without_api_key_source_is_not_stopped(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run(tmp, _fake(tmp, [INIT_BARE, ASSISTANT, RESULT]))
            self.assertEqual((res["returncode"], res["faults"]), (0, []))

    def test_output_before_any_init_stops_the_session(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            res = _run(tmp, _fake(tmp, [ASSISTANT], sleep=30))
            self.assertTrue(any("before its init" in f for f in res["faults"]), res["faults"])

    def test_children_die_when_the_bench_is_terminated_or_killed(self) -> None:
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGKILL):
            with self.subTest(sig=sig.name), tempfile.TemporaryDirectory() as tmp:
                fake = _fake(tmp, [INIT_OK], sleep=60)
                code = (
                    "import sys; from tz.gym.ablation import _run_blind_session as r\n"
                    f"r(agent='a', harness='claude', seat_opts={{'bin': {fake!r}}}, prompt='p', cwd={tmp!r}, run_root={tmp + '/run'!r}, timeout=60)\n"
                )
                bench = subprocess.Popen([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)})
                try:
                    for _ in range(100):
                        if _read(f"{tmp}/pid"):
                            break
                        time.sleep(0.1)
                    pid = int(_read(f"{tmp}/pid"))
                    self.assertTrue(_alive(pid))
                    bench.send_signal(sig)
                    bench.wait(10)
                    for _ in range(80):
                        if not _alive(pid):
                            break
                        time.sleep(0.1)
                    self.assertFalse(_alive(pid), "child outlived the bench")
                finally:
                    if bench.poll() is None:
                        bench.kill()
                        bench.wait()

    def test_a_bench_killed_before_it_names_the_child_leaves_nothing_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake = _fake(tmp, [], sleep=60)  # silent, so a closed pipe does not stop it
            code = (  # the bench dies the moment the child exists, before it can tell the guard
                "import os, signal, subprocess; from tz.gym import ablation\n"
                "start = subprocess.Popen\n"
                "def popen(argv, *a, **k):\n"
                "    p = start(argv, *a, **k)\n"
                f"    if {fake!r} in argv:\n"
                f"        open({tmp + '/child'!r}, 'w').write(str(p.pid))\n"
                "        os.kill(os.getpid(), signal.SIGKILL)\n"
                "    return p\n"
                "subprocess.Popen = popen\n"
                f"ablation._run_blind_session(agent='a', harness='claude', seat_opts={{'bin': {fake!r}}}, prompt='p', cwd={tmp!r}, run_root={tmp + '/run'!r}, timeout=60)\n"
            )
            bench = subprocess.run([sys.executable, "-c", code], env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)}, timeout=30)
            self.assertEqual(bench.returncode, -signal.SIGKILL)
            pid = int(_read(f"{tmp}/child"))
            try:
                for _ in range(80):
                    if not _alive(pid):
                        break
                    time.sleep(0.1)
                self.assertFalse(_alive(pid), "child outlived the bench")
                self.assertEqual(_read(f"{tmp}/pid"), "", "the harness ran with nobody watching it")
            finally:
                if _alive(pid):
                    os.killpg(pid, signal.SIGKILL)

    def test_a_missing_harness_is_an_error_not_an_empty_run(self) -> None:
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(FileNotFoundError):
            _run(tmp, os.path.join(tmp, "nothing-here"))


if __name__ == "__main__":
    unittest.main()
