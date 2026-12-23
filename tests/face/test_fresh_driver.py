"""The fresh-worker driver through a real daemon and real processes: tz wake-driver --fresh SEAT --cap N -- CMD."""
import json
import os
from pathlib import Path
import queue
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tz.core import Fleet
from tz.daemon.server import FaceServer
from tz.runner.fresh_driver import running

SRC = str(Path(__file__).resolve().parents[2] / "src")
# The worker writes what it was given (stdin, then its seat) as one JSON line. "answer" answers each ask; "fail" exits 1.
CHILD = """import json, os, subprocess, sys
offer = json.loads(sys.stdin.read())
with open(sys.argv[1], "a") as f:
    f.write(json.dumps({"offer": offer, "agent": os.environ.get("TZ_AGENT")}) + "\\n")
if sys.argv[2:] == ["fail"]:
    sys.exit(1)
if sys.argv[2:] == ["answer"]:
    for key in offer["asks"]:
        asker = key.split("/")[2].rsplit("-", 1)[0]
        subprocess.run([sys.executable, "-m", "tz", "send", asker, "answered"], check=True, capture_output=True)
"""


class FreshDriverTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.fleet = Fleet("demo", home=self.home)
        self.addCleanup(self.fleet.close)
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(self.server.close)
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "demo",
                    "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": self.home}
        for k in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE"):
            self.env.pop(k, None)
        self.repo = Path(self.home) / "repo"
        self.repo.mkdir()
        self.marker = self.repo / "starts"

    def cli(self, agent, *args):
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=dict(self.env, TZ_AGENT=agent),
                              capture_output=True, text=True, timeout=20)

    def ask(self, agent, question):
        out = self.cli(agent, "ask", "coordinator", question)
        self.assertEqual(out.returncode, 0, out.stderr)  # an ask that never landed would read as a driver that never started

    def driver(self, *flags, mode=None, agent="alice", seat="coordinator"):
        cmd = [sys.executable, "-m", "tz", "wake-driver", "--fresh", seat, *flags, "--",
               sys.executable, "-c", CHILD, str(self.marker), *([mode] if mode else [])]
        proc = subprocess.Popen(cmd, cwd=self.repo, env=dict(self.env, TZ_AGENT=agent),
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        proc.lines = queue.Queue()
        threading.Thread(target=lambda: [proc.lines.put(line) for line in proc.stdout] and None, daemon=True).start()

        def stop():
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            proc.stdout.close()
            proc.stderr.close()
        self.addCleanup(stop)
        return proc

    def wait_for(self, proc, text, timeout=20):
        """Read the driver's lines until one contains `text`, for at most `timeout` seconds."""
        end, seen = time.time() + timeout, []
        while (left := end - time.time()) > 0:
            try:
                line = proc.lines.get(timeout=left)
            except queue.Empty:
                break
            seen.append(line)
            if text in line:
                return seen
        self.fail(f"driver never said {text!r}: {''.join(seen)}")

    def finish(self, proc, timeout=30):
        code = proc.wait(timeout=timeout)
        return code, proc.stderr.read()

    def stop(self, proc):
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(timeout=10), 143)

    def starts(self):
        return [json.loads(s) for s in self.marker.read_text().splitlines()] if self.marker.exists() else []

    def notes(self):
        return self.cli("alice", "get", "driver/coordinator", "--full").stdout

    def test_an_ask_to_a_seat_nobody_runs_starts_one_worker_as_that_seat_and_the_answer_comes_back(self):
        proc = self.driver("--once", mode="answer")
        self.wait_for(proc, "watching ask/coordinator/")
        self.ask("bob", "what is next?")
        code, err = self.finish(proc)
        self.assertEqual(code, 0, err)
        [start] = self.starts()
        self.assertEqual(start["agent"], "coordinator")
        self.assertEqual(start["offer"], {"seat": "coordinator", "asks": ["ask/coordinator/bob-1"], "start": 1, "cap": 3})
        self.assertIn("started coordinator: ask/coordinator/bob-1 (1 of 3 today)", self.notes())
        self.assertIn("answered", self.cli("bob", "recv").stdout)  # one ask, one answer, nobody relayed it

    def test_a_running_seat_answers_its_own_asks_and_no_worker_starts(self):
        self.assertEqual(self.cli("coordinator", "put", "status/coordinator", "working").returncode, 0)
        proc = self.driver("--cap", "2")
        self.wait_for(proc, "watching")
        self.ask("bob", "are you there?")
        self.wait_for(proc, "1 ask(s) for coordinator wait, and its seat is open, so it may still run. Nothing starts until it closes")
        self.stop(proc)
        self.assertEqual(self.starts(), [])

    def test_the_cap_holds_new_asks_says_so_once_and_survives_a_restart(self):
        proc = self.driver("--cap", "1")
        self.wait_for(proc, "watching")
        self.ask("bob", "one")
        self.wait_for(proc, "starting coordinator for ask/coordinator/bob-1 (1 of 1 today)")
        self.ask("carol", "two")
        self.wait_for(proc, "cap reached (1 of 1 starts today). ask/coordinator/carol-1 waits for coordinator")
        self.stop(proc)
        self.assertIn("cap reached", self.notes())
        again = self.driver("--cap", "1")  # the count is kept in the fleet folder
        self.wait_for(again, "cap reached (1 of 1 starts today)")
        self.stop(again)
        self.assertEqual(len(self.starts()), 1)

    def test_the_driver_outlives_a_daemon_restart(self):
        proc = self.driver("--cap", "2")
        self.wait_for(proc, "no new ask")
        self.server.close()
        self.fleet.close()
        self.wait_for(proc, "the fleet does not answer")
        fleet = Fleet("demo", home=self.home)
        self.addCleanup(fleet.close)
        server = FaceServer(fleet, home=self.home)
        server.start()
        self.addCleanup(server.close)
        self.ask("bob", "are you back?")
        self.wait_for(proc, "starting coordinator for ask/coordinator/bob-1 (1 of 2 today)", timeout=40)
        self.wait_for(proc, "no new ask for coordinator (1 of 2 starts today)")  # the worker has run
        self.stop(proc)
        self.assertEqual(len(self.starts()), 1)

    def test_a_failed_worker_leaves_its_ask_retriable_and_spends_no_second_start_until_asked(self):
        proc = self.driver("--cap", "3", mode="fail")
        self.wait_for(proc, "watching")
        self.ask("bob", "q")
        self.wait_for(proc, "coordinator's worker exited 1. ask/coordinator/bob-1 waits, retriable: tz put retry/coordinator ask/coordinator/bob-1")
        time.sleep(6)  # a pass or two goes by with no new start
        self.assertEqual(len(self.starts()), 1)
        self.assertIn("retriable", self.notes())
        self.cli("alice", "put", "retry/coordinator", "ask/coordinator/bob-1")
        self.wait_for(proc, "starting coordinator for ask/coordinator/bob-1 (2 of 3 today)")
        self.wait_for(proc, "exited 1")
        self.stop(proc)
        self.assertEqual(len(self.starts()), 2)

    def test_one_driver_per_seat_no_driver_as_its_own_seat_and_cap_needs_fresh(self):
        from tz.cli.wake import driven

        self.assertFalse(driven("demo", self.home, "coordinator"))
        proc = self.driver("--cap", "2")
        self.wait_for(proc, "watching")
        self.assertTrue(driven("demo", self.home, "coordinator"))  # the Fleet page's sign that a driver runs
        self.assertFalse(driven("demo", self.home, "reed"))
        second = self.driver("--once")
        code, err = self.finish(second)
        self.assertEqual(code, 2, err)
        self.assertIn("another driver already starts workers as coordinator", err)
        self.stop(proc)
        self.assertFalse(driven("demo", self.home, "coordinator"))  # its lock file stays, and nobody holds it
        itself = self.driver("--once", agent="coordinator")
        code, err = self.finish(itself)
        self.assertEqual(code, 2, err)
        self.assertIn("this driver runs as coordinator", err)
        plain = self.cli("alice", "wake-driver", "--cap", "2", "--", "true")
        self.assertEqual(plain.returncode, 2)
        self.assertIn("--cap goes with --fresh", plain.stderr)

    def test_only_a_closed_or_missing_seat_counts_as_not_running(self):
        self.assertFalse(running("c", [], 0.0))  # never joined
        self.assertFalse(running("c", [{"name": "c", "closed": "left", "idle": 1.0}], 0.0))
        # open but quiet, even gone for an hour, may still run (a seat in tz wait --mail shows gone): nothing starts
        self.assertTrue(running("c", [{"name": "c", "phase": "gone", "idle": 3600.0}], 0.0))
        self.assertTrue(running("c", [{"name": "c", "idle": 5.0}], 0.0))
        self.assertFalse(running("c", [{"name": "other", "idle": 5.0}], 0.0))

if __name__ == "__main__":
    unittest.main()
