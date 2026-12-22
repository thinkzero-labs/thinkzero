"""A stand that answers late is not down: tz looks again with patience before it tries to start another one."""
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tz.core import Fleet
from tz.daemon.server import FaceServer

SRC = str(Path(__file__).resolve().parents[2] / "src")


class LateStand(FaceServer):
    """The real stand, with every answer held 200 ms: what a busy machine does to a 50 ms health look."""

    def _dispatch_hello(self, conn, line, rest):
        time.sleep(0.2)
        super()._dispatch_hello(conn, line, rest)


class SlowStandTests(unittest.TestCase):
    def test_a_call_to_a_stand_that_answers_late_goes_through(self):
        tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(tmp.cleanup)
        fleet = Fleet("demo", home=tmp.name)
        self.addCleanup(fleet.close)
        server = LateStand(fleet, home=tmp.name)
        server.start()
        self.addCleanup(server.close)
        env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": tmp.name, "TZ_FLEET": "demo", "TZ_AGENT": "bob", "TMPDIR": tmp.name}
        for k in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE"):
            env.pop(k, None)
        out = subprocess.run([sys.executable, "-m", "tz", "ask", "alice", "ready?"], cwd=tmp.name, env=env, capture_output=True, text=True, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("ok put ask/alice/bob-1", out.stdout)


if __name__ == "__main__":
    unittest.main()
