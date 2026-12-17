"""The hook is passive by default: no lease per edit, news from the log file, no round trip when nothing changed."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.daemon.lifecycle import stand_status, stand_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class PassiveHookTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzp", dir=tempfile.gettempdir()))
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.check_call(["git", "-C", self.repo, "init", "-q"])
        for name in ("a.py", "b.py"):
            with open(os.path.join(self.repo, name), "w") as f:
                f.write("x = 1\n")

    def tearDown(self) -> None:
        try:
            stand_stop("pas", home=self.home, wait=3)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def env(self, agent: str, **extra: str) -> dict[str, str]:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_") and k != "TMPDIR"}
        return env | {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "pas", "TZ_AGENT": agent, "TZ_TELEMETRY": "0",
                      "TZ_SEAT_FILE": os.path.join(self.tmp, f"seat-{agent}.json"), "TMPDIR": self.tmp} | extra

    def tz(self, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=self.env(agent), capture_output=True, text=True, timeout=30)

    def hook(self, agent: str, rel: str, event: str = "PreToolUse", tool: str = "Edit", **extra: str) -> str:
        payload = {"hook_event_name": event, "tool_name": tool, "session_id": f"s-{agent}", "cwd": self.repo, "tool_input": {"file_path": os.path.join(self.repo, rel)}}
        done = subprocess.run([sys.executable, "-P", "-m", "tz", "hook", "--fleet", "pas"], input=json.dumps(payload), cwd=self.repo,
                              env=self.env(agent, **extra), capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout

    def kinds(self) -> list[str]:
        with open(os.path.join(self.home, "pas", "log.jsonl"), encoding="utf-8") as f:
            return [json.loads(line)["kind"] for line in f if line.strip()]

    def test_an_edit_takes_no_lease_unless_asked_and_an_exclusive_claim_still_stops_it(self) -> None:
        self.assertEqual(self.tz("alice", "me", "plan=x").returncode, 0)
        before = self.kinds().count("resource.tx")
        self.assertEqual(self.hook("alice", "a.py"), "")
        self.assertEqual(self.hook("alice", "a.py", event="PostToolUse"), "")
        self.assertEqual(self.kinds().count("resource.tx"), before)  # passive: nothing written for the edit
        self.hook("alice", "b.py", TZ_HOOK_LEASES="1")
        self.assertEqual(self.kinds().count("resource.tx"), before + 1)  # the old behaviour, on request
        self.assertEqual(self.tz("bob", "claim", "a.py", "rotate", "--mode", "exclusive").returncode, 0)
        out = json.loads(self.hook("alice", "a.py"))["hookSpecificOutput"]
        self.assertEqual(out["permissionDecision"], "deny")
        self.assertIn("bob holds a.py", out["permissionDecisionReason"])

    def test_a_steer_reaches_the_agent_once_and_a_quiet_call_does_not_wake_the_daemon(self) -> None:
        self.assertEqual(self.tz("alice", "me", "plan=x").returncode, 0)
        self.assertEqual(self.hook("alice", "a.py"), "")  # the marker starts here
        self.assertEqual(self.tz("lead", "steer", "Use JSON, not CSV.").returncode, 0)
        out = json.loads(self.hook("alice", "a.py", event="PostToolUse"))["hookSpecificOutput"]  # whichever call comes first carries it
        self.assertEqual(out["hookEventName"], "PostToolUse")
        self.assertIn("Use JSON, not CSV.", out["additionalContext"])
        self.assertEqual(self.hook("alice", "a.py"), "")  # told once, not again by the next call
        self.assertEqual(self.hook("alice", "a.py", event="PostToolUse"), "")
        brief = self.tz("alice", "brief").stdout
        self.assertIn("Use JSON, not CSV.", brief)
        self.assertNotIn("nothing new", brief)  # a direction above and "nothing new" below said two things
        stand_stop("pas", home=self.home, wait=3)
        self.assertEqual(self.hook("alice", "a.py"), "")
        self.assertFalse(stand_status("pas", home=self.home)["running"])  # nothing changed, so the hook never asked it anything


if __name__ == "__main__":
    unittest.main()
