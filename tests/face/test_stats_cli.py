import contextlib
import gc
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from tz.__main__ import main
from tz.core.log import Log
from tz.daemon.paths import fleet_log_path


class StatsResolutionTests(unittest.TestCase):
    """`tz stats` reads a log path first, then a fleet name, then --fleet. `tz report` is the same verb."""

    def setUp(self) -> None:
        self.home = tempfile.mkdtemp()
        for fleet, n in (("alpha", 1), ("beta", 2)):
            log = Log(fleet_log_path(fleet, self.home))
            for i in range(n):
                log.append(log.make(fleet, "claim", {"key": f"claim/a/f{i}.py", "body": "go"}, agent="a"))
            log.close()
        patch = mock.patch.dict(os.environ, {}, clear=False)
        patch.start()
        self.addCleanup(patch.stop)
        os.environ.pop("TZ_FLEET", None)

    def run_tz(self, *argv: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = main(list(argv))
        return rc, out.getvalue(), err.getvalue()

    def events(self, *argv: str) -> int:
        rc, out, err = self.run_tz(*argv, "--json")
        self.assertEqual(rc, 0, err)
        return json.loads(out)["events"]

    def test_a_path_a_fleet_name_and_fleet_flag_each_pick_their_log(self) -> None:
        self.assertEqual(self.events("stats", fleet_log_path("alpha", self.home)), 1)
        self.assertEqual(self.events("stats", "beta", "--home", self.home), 2)
        self.assertEqual(self.events("stats", "-f", "alpha", "--home", self.home), 1)

    def test_report_is_the_same_verb(self) -> None:
        self.assertEqual(self.run_tz("report", "beta", "--home", self.home, "--json"), self.run_tz("stats", "beta", "--home", self.home, "--json"))

    def test_a_read_view_pauses_gc_and_leaves_the_caller_collector_as_it_was(self) -> None:
        seen: list[bool] = []
        with mock.patch("tz.__main__._cmd_stats", side_effect=lambda _a: seen.append(gc.isenabled()) or 0):
            self.assertEqual(self.run_tz("stats", "beta", "--home", self.home)[0], 0)
            self.assertEqual(seen, [False])
            self.assertTrue(gc.isenabled())
            gc.disable()
            try:
                self.run_tz("report", "beta", "--home", self.home)
                self.assertFalse(gc.isenabled())
            finally:
                gc.enable()
        self.assertEqual(seen, [False, False])

    def test_a_name_and_fleet_flag_together_are_refused_and_a_bad_name_says_so(self) -> None:
        rc, _out, err = self.run_tz("stats", "beta", "-f", "alpha", "--home", self.home)
        self.assertEqual(rc, 2)
        self.assertIn("not both. Try: tz stats beta", err)
        rc, _out, err = self.run_tz("stats", "..", "--home", self.home)
        self.assertEqual(rc, 1)
        self.assertIn(".. is not a log file or a fleet name", err)


if __name__ == "__main__":
    unittest.main()
