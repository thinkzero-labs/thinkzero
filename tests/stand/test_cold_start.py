"""A command that starts the daemon on a large log waits long enough for it, and does not read the log itself while it waits."""

from __future__ import annotations

import os
import tempfile
import unittest

from tz.core.log import Log
from tz.daemon.autostart import replay_wait
from tz.daemon.lifecycle import daemon_status
from tz.daemon.paths import fleet_dir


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


if __name__ == "__main__":
    unittest.main()
