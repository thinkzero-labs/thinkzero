"""Several calls of a new seat may start at the same moment: an agent that runs commands side by side, or a hook and a shell."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections import Counter

from tz.daemon.lifecycle import daemon_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class TestFirstCalls(unittest.TestCase):
    def setUp(self) -> None:
        self.home = os.path.realpath(tempfile.mkdtemp(prefix="tzf", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.home, True)
        self.repo = os.path.join(self.home, "repo")
        subprocess.run(["git", "init", "-q", self.repo], check=True, capture_output=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "XDG_"))} | {"HOME": self.home, "PYTHONPATH": SRC, "TZ_TELEMETRY": "0"}
        self.homes = os.path.join(self.home, ".local", "state", "thinkzero", "fleets")

    def start(self, seat: str, *args: str) -> subprocess.Popen[str]:
        return subprocess.Popen([sys.executable, "-W", "error", "-m", "tz", *args], cwd=self.repo, env={**self.env, "TZ_AGENT": seat}, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)

    def test_a_new_seat_joins_once_and_no_call_is_lost(self) -> None:
        first = self.start("first", "put", "notes/a", "x")
        said = first.communicate(timeout=60)[1]
        self.assertEqual(first.returncode, 0, said)
        [fleet] = os.listdir(self.homes)
        self.addCleanup(daemon_stop, fleet, home=self.homes, wait=10)
        calls = [self.start(f"s{n % 4}", "put", f"notes/n{n}", "x") for n in range(24)]
        lost = [said for c in calls if (said := c.communicate(timeout=90)[1]) is not None and c.returncode]
        self.assertEqual(lost, [])
        with open(os.path.join(self.homes, fleet, "log.jsonl"), encoding="utf-8") as fh:
            events = [json.loads(line) for line in fh]
        # Each join ends the connection before it, with the call on it unanswered, so a second join is a call that can be lost.
        self.assertEqual(Counter(e["agent"] for e in events if e["kind"] == "seat.join"), Counter(["first", "s0", "s1", "s2", "s3"]))
        self.assertEqual(len({e["body"]["key"] for e in events if e["kind"] == "claim" and str(e["body"].get("key")).startswith("notes/n")}), 24)


if __name__ == "__main__":
    unittest.main()
