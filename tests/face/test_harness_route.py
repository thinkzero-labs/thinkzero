"""Wake offers are capped per harness. A bad harness_wakes value is refused when the daemon starts."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tz.core import Fleet
from tz.daemon.server import FaceServer
from tz.daemon.worker import WorkerWorld, cap_for, harness_of
from tz.mcp.transport import UnixTransport
from tz.mcp.worker_stdio import rpc

SRC = str(Path(__file__).resolve().parents[2] / "src")
WINDOW = 6.0


class HarnessCap(unittest.TestCase):
    def test_only_harness_wakes_sets_a_cap(self):
        self.assertIsNone(cap_for({"wakes": 50}, "claude"))
        self.assertIsNone(cap_for({"wakes": 1, "harness_wakes": {"pi": 2}}, "claude"))
        self.assertEqual(cap_for({"harness_wakes": {"claude": 3}}, "claude"), 3)
        self.assertIsNone(cap_for({"harness_wakes": {"claude": None}}, "claude"))
        self.assertEqual(cap_for({"harness_wakes": {"Claude": 3}}, "claude"), 3)
        for table in ({"Open Code!": 0}, {"Claude": None, "claude": 3}):  # one would cap unknown seats, the other hides a cap
            with self.assertRaises(ValueError):
                cap_for({"harness_wakes": table}, "claude")
        self.assertIsNone(cap_for({}, "pi"))

    def test_a_bad_cap_is_refused(self):
        for bad in ({"claude": "3"}, {"claude": -1}, {"claude": 1.5}, ["claude", 1]):
            with self.assertRaises(ValueError):
                cap_for({"harness_wakes": bad}, "claude")

    def test_harness_of_reads_the_current_seat(self):
        tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(tmp.cleanup)
        with Fleet("demo", home=tmp.name, limits={"harness_wakes": {"claude": 4}}) as fleet:
            fleet.join("ada", harness="claude")
            fleet.join("ned", harness="pi")
            self.assertEqual(harness_of(fleet, "ada"), "claude")
            self.assertEqual(harness_of(fleet, "ned"), "pi")
            self.assertEqual(harness_of(fleet, "ghost"), "unknown")

    def test_the_daemon_refuses_a_bad_harness_wakes_table(self):
        tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(tmp.cleanup)
        with Fleet("bad", home=tmp.name, limits={"harness_wakes": {"claude": "3"}}) as fleet:
            with self.assertRaises(ValueError):
                WorkerWorld(fleet, b"k" * 32)


class HarnessOfferLimit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.fleet = Fleet("demo", home=self.home, limits={"harness_wakes": {"claude": 1}, "wake_window_s": WINDOW})
        self.ada = self.fleet.join("ada", harness="claude")
        self.ned = self.fleet.join("ned", harness="pi")
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(lambda: (self.server.close(), self.fleet.close()))
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "demo", "TZ_HARNESS": "unknown", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": self.home}
        for name in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE"):
            self.env.pop(name, None)
        self.repo = Path(self.home) / "repo"
        self.repo.mkdir()

    def cli(self, agent, *args, harness="unknown"):
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=dict(self.env, TZ_AGENT=agent, TZ_HARNESS=harness), capture_output=True, text=True, timeout=10)

    def offer_once(self, agent):
        transport = UnixTransport(self.server.path, self.server.ticket(agent))
        token = rpc(transport, "tz/driver.register", {})["driver"]
        offer = rpc(transport, "tz/driver.next", {"driver": token, "timeout_ms": 3000})
        if offer.get("id"):
            rpc(transport, "tz/driver.ack", {"driver": token, "offer": offer["id"]})
        rpc(transport, "tz/driver.unregister", {"driver": token})
        return offer

    def test_a_full_claude_window_still_offers_a_pi_seat(self):
        sent = self.cli("dana", "send", "ada", "review this", "--wake", harness="cursor")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        first = self.offer_once("ada")
        self.assertEqual(first.get("count"), 1, first)
        self.assertNotIn("route", first)
        sent = self.cli("dana", "send", "ada", "and this", "--wake", harness="cursor")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        held = UnixTransport(self.server.path, self.server.ticket("ada"))
        token = rpc(held, "tz/driver.register", {})["driver"]
        self.assertEqual(rpc(held, "tz/driver.next", {"driver": token, "timeout_ms": 300}), {"status": "timeout"})
        rpc(held, "tz/driver.unregister", {"driver": token})
        sent = self.cli("dana", "send", "ned", "your turn", "--wake", harness="cursor")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        pi = self.offer_once("ned")
        self.assertEqual(pi.get("count"), 1, pi)  # pi has no cap, so Claude's full window does not hold it


if __name__ == "__main__":
    unittest.main()
