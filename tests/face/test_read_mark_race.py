"""A seat's next command can reach the daemon before the read mark of its last reply is kept. It must not start from the old mark."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tz.core import Fleet
from tz.daemon.server import Server

SRC = str(Path(__file__).resolve().parents[2] / "src")


class SlowMark(Server):
    """A real server on a busy machine: keeping the read mark starts late, after the reply is out."""

    late = 0.0

    def _persist_cursor(self, seat_id: str, cursor: dict) -> None:
        time.sleep(self.late)
        super()._persist_cursor(seat_id, cursor)


class ReadMarkRace(unittest.TestCase):
    def test_mail_is_handed_over_once_when_its_read_mark_is_kept_late(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            fleet = Fleet("race", home=home)
            server = SlowMark(fleet, home=home)
            server.start()
            try:
                env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": home, "TZ_FLEET": "race", "TZ_TELEMETRY": "0", "TMPDIR": home}
                for name in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE", "TZ_SESSION", "TZ_FLEET_HOME"):
                    env.pop(name, None)

                def tz(seat: str, *args: str) -> str:
                    done = subprocess.run([sys.executable, "-m", "tz", *args], cwd=home, env=dict(env, TZ_AGENT=seat), capture_output=True, text=True, encoding="utf-8", timeout=60)
                    self.assertEqual(done.returncode, 0, done.stderr)
                    return done.stdout

                tz("ann", "me", "plan=here")
                tz("bob", "me", "plan=here")
                tz("ann", "send", "bob", "the schema moved")
                time.sleep(0.3)  # bob's own mark is kept by now, so his next command starts from it
                server.late = 0.3
                said = [tz("bob", "recv", "--all", "--jsonl") for _ in range(3)]
            finally:
                server.close()
                fleet.close()
        self.assertEqual([s.count("the schema moved") for s in said], [1, 0, 0])


if __name__ == "__main__":
    unittest.main()
