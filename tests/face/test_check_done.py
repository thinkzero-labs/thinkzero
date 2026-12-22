"""`tz history --check`: what a `tz done` says against what the log saw, with a real daemon and the real edit hook."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.check_done import checks, named_files
from tz.daemon.lifecycle import stand_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class CheckDoneTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzc", dir=tempfile.gettempdir()))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo, self.home = os.path.join(self.tmp, "r"), os.path.join(self.tmp, "h")
        subprocess.check_call(["git", "init", "-q", self.repo])
        self.addCleanup(stand_stop, "cd", self.home)
        for name in ("a.py", "b.py"):
            self.write(name, "0")

    def write(self, name: str, text: str) -> None:
        with open(os.path.join(self.repo, name), "w", encoding="utf-8") as fh:
            fh.write(text)

    def tz(self, agent: str, *args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR", "TERM_SESSION"))}
        env |= {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "cd", "TZ_AGENT": agent, "TZ_TELEMETRY": "0", "TMPDIR": self.tmp}
        return subprocess.run([sys.executable, "-P", "-m", "tz", *args], cwd=self.repo, env=env, input=stdin, capture_output=True, text=True, timeout=60)

    def edit(self, agent: str, name: str, text: str) -> bool:
        """An edit as a harness makes it: the hook first, and the write only if the hook lets it through."""
        payload = {"hook_event_name": "PreToolUse", "session_id": f"s-{agent}", "cwd": self.repo, "tool_name": "Write", "tool_input": {"file_path": os.path.join(self.repo, name)}}
        allowed = self.tz(agent, "hook", "--claim", stdin=json.dumps(payload)).returncode == 0
        if allowed:
            self.write(name, text)
        return allowed

    def test_a_refused_edit_reported_as_done_is_caught(self) -> None:
        for agent in ("alice", "bob"):
            self.assertEqual(self.tz(agent, "me").returncode, 0)
        self.assertTrue(self.edit("alice", "a.py", "1"))
        self.assertFalse(self.edit("bob", "a.py", "2"))
        self.assertTrue(self.edit("bob", "b.py", "1"))
        self.assertTrue(self.edit("bob", "b.py", "2"))
        self.assertEqual(self.tz("bob", "done", "changed a.py and b.py").returncode, 0)
        self.assertEqual(self.tz("alice", "done", "a.py uses the new call").returncode, 0)
        got = self.tz("alice", "history", "--check")
        self.assertEqual(got.stdout.splitlines(), ["ok     alice  a.py uses the new call", "       changed        a.py",
                                                   "check  bob  changed a.py and b.py", "       changed        b.py", "       no claim seen  a.py"])
        self.assertEqual(got.returncode, 1)
        self.assertEqual(self.tz("alice", "history", "--check", "--seat", "alice").returncode, 0)
        row = json.loads(self.tz("alice", "history", "--check", "--jsonl", "--seat", "bob").stdout)
        self.assertEqual((row["seat"], row["ok"], [f["state"] for f in row["files"]]), ("bob", False, ["changed", "no claim seen"]))

    def test_a_file_claimed_and_left_as_it_was_is_unchanged(self) -> None:
        self.assertEqual(self.tz("bob", "claim", "a.py", "fix it").returncode, 0)
        self.assertEqual(self.tz("bob", "done", "fixed a.py").returncode, 0)
        got = self.tz("bob", "history", "--check")
        self.assertEqual((got.returncode, got.stdout.splitlines()[1]), (1, "       unchanged      a.py"))

    def test_nothing_done_says_so(self) -> None:
        self.assertEqual(self.tz("bob", "me").returncode, 0)
        got = self.tz("bob", "history", "--check")
        self.assertEqual((got.returncode, got.stdout), (1, ""))
        self.assertIn("no tz done to check", got.stderr)

    def test_a_grant_with_no_hash_is_not_called_unchanged(self) -> None:
        events = [{"seq": 1, "kind": "resource.tx", "agent": "c", "body": {"id": "x", "op": "acquire", "scope": "code/price.py", "holder": "c", "meta": {"root": "/w"}}},
                  {"seq": 2, "t": "", "kind": "claim", "agent": "c", "body": {"key": "done/c", "body": '{"summary":"code/price.py: extra charge"}'}},
                  {"seq": 3, "kind": "resource.tx", "agent": "c", "body": {"id": "x", "op": "release", "etag": None}}]
        self.assertEqual([(r["ok"], r["files"][0]["state"]) for r in checks(events)], [(True, "no hash")])

    def test_only_files_are_read_out_of_a_summary(self) -> None:
        self.assertEqual(named_files("cut 2.6.3, e.g. src/tz/a.py and ./b.js. See https://x.io/c.html, thinkzero.ai and README.md"), ["src/tz/a.py", "b.js", "README.md"])


if __name__ == "__main__":
    unittest.main()
