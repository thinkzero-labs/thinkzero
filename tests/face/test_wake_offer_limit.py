"""A harness wake cap counts wakes offered to a driver, not mail sent with a wake. Real daemon, real sockets."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

from tz.core import Fleet
from tz.daemon.server import FaceServer
from tz.mcp.transport import UnixTransport
from tz.mcp.worker_stdio import rpc

SRC = str(Path(__file__).resolve().parents[2] / "src")
WINDOW = 6.0
CAPS = {"unknown": 1, "cursor": 1, "claude": 1, "codex": 1, "pi": 1}


class WakeOfferLimit(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.fleet = Fleet("demo", home=self.home, limits={"wakes": 50, "harness_wakes": CAPS, "wake_window_s": WINDOW})
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(lambda: (self.server.close(), self.fleet.close()))
        self.alice, self.bob = self.server.ticket("alice"), self.server.ticket("bob")
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "demo", "TZ_HARNESS": "unknown", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": self.home}
        for name in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE"):
            self.env.pop(name, None)
        self.repo = Path(self.home) / "repo"
        self.repo.mkdir()

    def cli(self, agent, *args):
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=dict(self.env, TZ_AGENT=agent), capture_output=True, text=True, timeout=10)

    def offers(self):
        with open(self.fleet.path, encoding="utf-8") as f:
            return [e for e in map(json.loads, f) if e["kind"] == "worker.offer"]

    def test_mail_spends_no_wake_and_a_full_window_holds_the_next_offer_across_a_restart(self):
        plain = self.cli("alice", "send", "bob", "main moved", "--wake")
        asked = self.cli("alice", "send", "bob", "is the API 201 or 200?", "--ask", "--wake", "--jsonl")
        self.assertEqual((plain.returncode, asked.returncode), (0, 0), plain.stderr + asked.stderr)  # two wake mails on a cap of one: neither is refused
        self.assertEqual(self.offers(), [])  # nobody runs a driver for bob, so no wake was spent
        bob = UnixTransport(self.server.path, self.bob)
        token = rpc(bob, "tz/driver.register", {})["driver"]
        offer = rpc(bob, "tz/driver.next", {"driver": token})
        self.assertEqual(offer["count"], 2)  # one offer carries both mails, and it is the one wake of this window
        offered = time.time()
        self.assertEqual(rpc(bob, "tz/driver.ack", {"driver": token, "offer": offer["id"]})["outcome"], "received")
        answer = self.cli("bob", "send", "alice", "201", "--re", json.loads(asked.stdout.splitlines()[0])["ok"])  # bob adds no --wake
        self.assertEqual(answer.returncode, 0, answer.stderr)
        self.server.close()
        self.fleet.close()
        self.fleet = Fleet("demo", home=self.home)  # a new daemon reads the offer from the log
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        alice = UnixTransport(self.server.path, self.alice)
        token = rpc(alice, "tz/driver.register", {})["driver"]
        self.assertEqual(rpc(alice, "tz/driver.next", {"driver": token, "timeout_ms": 300}), {"status": "timeout"})  # the answer would wake alice, but this harness's window is full
        self.assertLess(time.time() - offered, WINDOW, "the machine was too slow for this check to mean anything")
        self.assertEqual(rpc(alice, "tz/driver.status", {}), {"status": "queued", "offer": None})  # the mail waits, and a driver is told nothing new
        self.assertEqual(len(self.offers()), 1)
        late = rpc(alice, "tz/driver.next", {"driver": token, "timeout_ms": 15000})
        self.assertEqual(late.get("count"), 1, late)  # the slot freed and the same answer is offered, with no new mail
        self.assertGreaterEqual(time.time() - offered, WINDOW - 0.2)
        self.assertEqual(len(self.offers()), 2)

    def test_a_fleet_with_no_harness_cap_offers_at_once_even_when_wakes_is_50(self):
        self.server.close()
        self.fleet.close()
        self.fleet = Fleet("free", home=self.home, limits={"wakes": 50})
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        bob = UnixTransport(self.server.path, self.server.ticket("bob"))
        for text in ("one", "two"):
            sent = self.cli("alice", "send", "bob", text, "--wake", "--fleet", "free")
            self.assertEqual(sent.returncode, 0, sent.stderr)
            token = rpc(bob, "tz/driver.register", {})["driver"]
            offer = rpc(bob, "tz/driver.next", {"driver": token, "timeout_ms": 3000})
            self.assertEqual(offer.get("count"), 1, offer)
            rpc(bob, "tz/driver.ack", {"driver": token, "offer": offer["id"]})
            rpc(bob, "tz/driver.unregister", {"driver": token})

    def test_the_old_fleet_wakes_limit_does_not_hold_an_offer(self):
        self.server.close()
        self.fleet.close()
        self.fleet = Fleet("old", home=self.home, limits={"wakes": 1, "wake_window_s": WINDOW})
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        bob = UnixTransport(self.server.path, self.server.ticket("bob"))
        for text in ("one", "two"):
            sent = self.cli("alice", "send", "bob", text, "--wake", "--fleet", "old")
            self.assertEqual(sent.returncode, 0, sent.stderr)
            token = rpc(bob, "tz/driver.register", {})["driver"]
            offer = rpc(bob, "tz/driver.next", {"driver": token, "timeout_ms": 3000})
            self.assertEqual(offer.get("count"), 1, offer)
            rpc(bob, "tz/driver.ack", {"driver": token, "offer": offer["id"]})
            rpc(bob, "tz/driver.unregister", {"driver": token})


if __name__ == "__main__":
    unittest.main()
