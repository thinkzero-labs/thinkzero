"""Mail and its read mark on a busy machine: a seat's next command must not start from the old mark, and a command that is
stopped while it marks mail read must have shown that mail. Real daemon, real CLI."""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tz.core import Fleet
from tz.daemon.server import Server

SRC = str(Path(__file__).resolve().parents[2] / "src")


class Busy(Server):
    """A real server on a busy machine: it keeps a read mark `late` seconds after the reply is out, and once `stall` is set
    it takes `stall` seconds to answer the call that follows a reply with mail in it."""

    late = stall = 0.0
    told = False

    def _persist_cursor(self, seat_id: str, cursor: dict) -> None:
        self.told = bool(cursor.get("inbox"))
        time.sleep(self.late)
        super()._persist_cursor(seat_id, cursor)

    def _authenticate_seat(self, conn: socket.socket, hello: dict) -> object:
        if self.told:
            time.sleep(self.stall)
        return super()._authenticate_seat(conn, hello)


class ReadMarkRace(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.fleet = Fleet("race", home=self.home)
        self.server = Busy(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(lambda: (self.server.close(), self.fleet.close()))
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "race", "TZ_TELEMETRY": "0", "TMPDIR": self.home}
        for name in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE", "TZ_SESSION", "TZ_FLEET_HOME"):
            self.env.pop(name, None)
        self.tz("ann", "me", "plan=here")
        self.tz("bob", "me", "plan=here")
        self.tz("ann", "send", "bob", "the schema moved")
        time.sleep(0.3)  # bob's own mark is kept by now, so his next command starts from it

    def tz(self, seat: str, *args: str) -> str:
        done = subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.home, env=dict(self.env, TZ_AGENT=seat), capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def test_mail_is_handed_over_once_when_its_read_mark_is_kept_late(self) -> None:
        self.server.late = 0.3
        said = [self.tz("bob", "recv", "--all", "--jsonl") for _ in range(3)]
        self.assertEqual([s.count("the schema moved") for s in said], [1, 0, 0])

    def test_a_command_stopped_while_it_marks_mail_read_has_shown_the_mail(self) -> None:
        for args in (("wait", "--mail", "--timeout", "20"), ("recv", "--all")):
            with self.subTest(args[0]):
                self.server.stall, self.server.told = 6.0, False
                proc = subprocess.Popen([sys.executable, "-m", "tz", *args], cwd=self.home, env=dict(self.env, TZ_AGENT="bob"), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, encoding="utf-8")
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        proc.communicate(timeout=2.5)
                finally:
                    proc.kill()
                    said = proc.communicate()[0]
                self.assertIn("the schema moved", said)
                self.server.stall = 0.0
                self.assertNotIn("the schema moved", self.tz("bob", "recv", "--all", "--jsonl"))  # and it is not said again
                self.tz("ann", "send", "bob", "the schema moved")


if __name__ == "__main__":
    unittest.main()
