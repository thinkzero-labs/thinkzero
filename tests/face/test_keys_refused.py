"""A key-like text is refused on every way in, by a real daemon, and no file of the fleet or the repo keeps it."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tz.daemon.lifecycle import stand_stop
from tz.mcp.stdio import DAY0_NAMES, LOCAL_NAMES, PRE_JOIN_TOOLS, day0_call, run_join_relay

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
KEY = "ghp_" + "Zq7" * 12  # made up


class KeysRefused(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home, self.repo = os.path.join(tmp.name, "h"), os.path.join(tmp.name, "r")
        os.makedirs(os.path.join(self.repo, "s"))
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE", "CODEX", "PI_", "TZ_", "GROK", "CURSOR"))}
        self.env |= {"PYTHONPATH": SRC, "TZ_FLEET": "kr", "TZ_HOME": self.home, "TZ_AGENT": "ann", "TZ_TELEMETRY": "0", "HOME": tmp.name}
        with open(os.path.join(self.repo, "s", "a.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        for cmd in (["init", "-q"], ["add", "."], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "i"]):
            subprocess.run(["git", *cmd], cwd=self.repo, env=self.env, check=True)
        self.addCleanup(stand_stop, "kr", self.home)

    def tz(self, *args: str, stdin: str | None = None, **env: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=self.env | env, input=stdin, capture_output=True, text=True, timeout=60)

    def kept(self) -> list[str]:
        out = []
        for top in (self.home, self.repo):
            for folder, _dirs, names in os.walk(top):
                for name in names:
                    path = os.path.join(folder, name)
                    if os.path.isfile(path):
                        with open(path, "rb") as fh:
                            if KEY.encode() in fh.read():
                                out.append(path)
        return out

    def test_every_command_refuses_it_and_no_file_keeps_it(self) -> None:
        self.assertEqual(self.tz("put", "note/first", "hello").returncode, 0)
        for args in (("put", "note/x", KEY), ("put", f"note/{KEY}", "x"), ("put", "note/big", "a " * 20_000 + KEY), ("claim", "s/a.py", f"use {KEY}"), ("send", "bob", KEY),
                     ("ask", "bob", f"{KEY}?"), ("bug", KEY), ("steer", KEY), ("offer", KEY), ("leave", KEY)):
            with self.subTest(args[0]):
                got = self.tz(*args)
                self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
                self.assertIn("looks like it holds a key", got.stdout + got.stderr)
                self.assertNotIn(KEY, got.stdout + got.stderr)
        self.assertNotEqual(self.tz("put", "note/y", "hi", TZ_AGENT=KEY).returncode, 0)
        self.assertEqual(self.kept(), [])

    def test_a_refused_done_keeps_the_claim_and_a_second_one_finishes(self) -> None:
        self.assertEqual(self.tz("claim", "s/a.py", "edit it").returncode, 0)
        got = self.tz("done", f"now uses {KEY}")
        self.assertEqual(got.returncode, 2, got.stdout + got.stderr)
        self.assertNotIn(KEY, got.stdout + got.stderr)
        got = self.tz("done", "now reads the key from the vault")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("released=1", got.stdout)
        self.assertEqual(self.kept(), [])

    def test_the_refusal_sends_an_agent_to_a_person_and_a_person_can_allow_it(self) -> None:
        got = self.tz("put", "note/x", KEY)
        self.assertIn("stop and ask a person", got.stderr)
        self.assertNotIn("allow/key", got.stdout + got.stderr)
        ident = got.stderr.split("by its id (")[1].split(")")[0]
        self.assertEqual(self.tz("put", f"allow/key/{ident}", "made up, for the parser tests").returncode, 0)
        self.assertEqual(self.tz("put", "note/x", KEY).returncode, 0)
        self.assertIn(KEY, self.tz("get", "note/x", "--full").stdout)

    def test_the_mcp_tools_refuse_it(self) -> None:
        self.assertEqual(self.tz("put", "note/first", "hello").returncode, 0)
        with mock.patch.dict(os.environ, self.env, clear=True):
            for tool, args in (("put", {"key": "note/m", "fact": KEY}), ("claim", {"files": ["s/a.py"], "about": KEY})):
                got = day0_call(tool, args, "kr", self.home)
                self.assertTrue(got["isError"], got)
                self.assertNotIn(KEY, json.dumps(got))
            self.assertIn("looks like it holds a key", json.dumps(day0_call("put", {"key": "note/m", "fact": KEY}, "kr", self.home)))
        self.assertEqual(self.kept(), [])


if __name__ == "__main__":
    unittest.main()
