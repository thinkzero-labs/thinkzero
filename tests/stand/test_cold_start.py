"""A command that starts the daemon on a large log waits long enough for it, and does not read the log itself while it waits."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

from tz.core.log import Log
from tz.daemon.autostart import replay_wait
from tz.daemon.lifecycle import daemon_status
from tz.daemon.paths import fleet_dir

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


class ColdStart(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = tmp.name
        self.folder = fleet_dir("cold", self.home)
        os.makedirs(self.folder, mode=0o700)
        self.log = os.path.join(self.folder, "log.jsonl")

    def test_status_gives_seq_only_when_asked(self) -> None:
        log = Log(self.log)
        log.append(log.make("cold", "fleet.open", {"boards": {}, "rights": {}, "admins": []}, agent="coach"))
        log.append(log.make("cold", "seat.join", {"seat": "s-alice"}, agent="alice"))
        log.close()
        self.assertEqual(daemon_status("cold", home=self.home)["seq"], 2)
        quick = daemon_status("cold", home=self.home, seq=False)
        self.assertEqual((quick["running"], quick["seq"], quick["log_exists"]), (False, 0, True))

    def test_the_wait_grows_with_the_log(self) -> None:
        self.assertEqual(replay_wait(self.folder), 0.0)  # no log yet
        with open(self.log, "wb") as f:
            f.truncate(36_000_000)  # the size of a 100,000 event log. Only the size is read, so a sparse file will do
        self.assertEqual(replay_wait(self.folder), 18.0)

    def test_the_first_command_waits_for_a_daemon_that_starts_slowly(self) -> None:
        """A busy computer took over 3 s to start a healthy daemon, and the first claim failed."""
        slow, repo = os.path.join(self.home, "slow"), os.path.join(self.home, "repo")
        os.makedirs(slow)
        subprocess.check_call(["git", "init", "-q", repo])
        with open(os.path.join(slow, "sitecustomize.py"), "w", encoding="utf-8") as f:  # Python runs it as it starts
            f.write("import sys, time\nif 'stand-serve' in sys.orig_argv:\n    time.sleep(5)\n")
        env = {**os.environ, "TZ_HOME": self.home, "TZ_AGENT": "ada", "PYTHONPATH": os.pathsep.join([SRC, slow])}
        for key in ("TZ_FLEET", "TZ_FLEET_HOME", "TZ_SEAT_FILE"):
            env.pop(key, None)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)

        self.addCleanup(tz, "stop")
        first = tz("claim", "a.py", "the first call here")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)


if __name__ == "__main__":
    unittest.main()
