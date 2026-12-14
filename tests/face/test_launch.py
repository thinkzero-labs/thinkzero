"""`tz launch` reads the log without starting workers."""

import contextlib
import io
import os
import tempfile
import unittest

from tz.__main__ import main
from tz.core import Caller, Fleet


class TestLaunch(unittest.TestCase):
    def test_presence_and_work_waiting(self) -> None:
        with tempfile.TemporaryDirectory() as home:
            with Fleet("demo", home=home) as fl:
                for name in ("ada", "bob", "cy", "dee", "eve"):
                    fl.join(name)
                fl.acquire_resource("a.py", meta={"pid": 2_147_483_647}, note="fix parser", _caller=Caller("ada"))
                fl.acquire_resource("b.py", meta={"pid": os.getpid()}, note="old plan", _caller=Caller("bob"))
                fl.publish({"kind": "evidence", "body": "plan: run tests"}, key="seat/bob", _caller=Caller("bob"))
                fl.acquire_resource("c.py", _caller=Caller("cy"))
                fl.send("dee", "Ready?", ask=True, _caller=Caller("bob"))
                fl.acquire_resource("e.py", now_ms=1, meta={"pid": os.getpid()}, _caller=Caller("eve"))
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["launch", "--fleet", "demo", "--home", home]), 0)
        self.assertNotIn("start worker", out.getvalue())
        rows = {line.split()[0]: " ".join(line.split()) for line in out.getvalue().splitlines()[2:]}
        self.assertIn("ada unknown 1 0", rows["ada"])
        self.assertIn("verify", rows["ada"])
        self.assertIn("fix parser", rows["ada"])
        self.assertIn("bob pid-seen 1 0", rows["bob"])
        self.assertIn("run tests", rows["bob"])
        self.assertNotIn("start worker", rows["bob"])
        self.assertIn("cy unknown 1 0", rows["cy"])
        self.assertIn("verify", rows["cy"])
        self.assertIn("dee unknown 0 1", rows["dee"])
        self.assertIn("verify", rows["dee"])
        self.assertIn("eve unknown 0 0", rows["eve"])
        self.assertNotIn("start worker", rows["eve"])

    def test_old_ask_survives_and_private_notes_stay_private(self):
        from tz.cli.launch import render
        from tz.core.log import read_log
        from tz.daemon.paths import fleet_log_path
        import time
        with tempfile.TemporaryDirectory() as home:
            with Fleet("demo", home=home, boards={"private": ["ada"]}) as fl:
                fl.join("ada")
                fl.join("ben")
                fl.send("ben", "Check?", ask=True, _caller=Caller("ada"))
                fl.acquire_resource("hidden", board="private", note="private text", _caller=Caller("ada"))
            events, _ = read_log(fleet_log_path("demo", home))
            self.assertNotIn("private text", render("demo", events, time.time()))
            self.assertIn("ben", render("demo", events, time.time()+172800))
