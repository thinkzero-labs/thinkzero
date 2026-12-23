"""The Claude Code hook: which seat a Bash line names, and what `tz hook --block` lets through. Real hook processes, a real daemon socket."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from tz.cli.client import command_seat
from tz.core import Fleet
from tz.daemon.server import FaceServer

SRC = str(Path(__file__).resolve().parents[2] / "src")


class ShellSeatTests(unittest.TestCase):
    def test_named_shells_do_not_share_the_default_slot(self):
        from unittest.mock import patch
        from tz.cli.client import _state_path, agent_seat_path, session_seat_path

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TMPDIR": tmp}, clear=True):
            default = session_seat_path("demo", "default")
            self.assertEqual(_state_path("demo"), default)
            os.environ["TZ_AGENT"] = "ada"
            first = _state_path("demo")
            os.environ["TZ_AGENT"] = "ben"
            self.assertNotEqual(first, _state_path("demo"))
            self.assertNotEqual(first, default)
            os.environ["TZ_SESSION"] = "named"
            self.assertEqual(_state_path("demo"), agent_seat_path("demo", "named", "ben"))
            self.assertEqual(_state_path("demo", tmp), tmp)

    def test_preexisting_joined_default_keeps_precedence(self):
        from unittest.mock import patch
        from tz.cli.client import _state_path, session_seat_path

        with patch.dict(os.environ, {"TZ_AGENT": "ben"}, clear=True), \
                patch("tz.cli.client._load_cli_seat", return_value={"fleet": "demo", "role": "reader"}):
            self.assertEqual(_state_path("demo"), session_seat_path("demo", "default"))

    def test_a_session_that_sometimes_names_its_own_seat_joins_once_for_it(self):
        with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
            env = {**{k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE"))}, "PYTHONPATH": SRC, "TMPDIR": tmp, "HOME": tmp,
                   "TZ_HOME": tmp, "TZ_FLEET": "demo", "TZ_SESSION": "s1", "DO_NOT_TRACK": "1"}

            def tz(*args, **more):
                return subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args], env={**env, **more}, cwd=tmp, capture_output=True, text=True, timeout=60)

            def joined():
                with open(Path(tmp, "demo", "log.jsonl"), encoding="utf-8") as fh:
                    return [e["agent"] for e in map(json.loads, fh) if e["kind"] == "seat.join"]

            try:
                self.assertEqual(tz("me", "plan=x").returncode, 0)
                own = joined()[0]
                self.assertEqual(tz("me", "plan=y", TZ_AGENT=own).returncode, 0)
                before = joined()
                for n in range(2):
                    self.assertEqual(tz("me", f"plan=bare{n}").returncode, 0)
                    self.assertEqual(tz("me", f"plan=named{n}", TZ_AGENT=own).returncode, 0)
                self.assertEqual(joined(), before)
                self.assertEqual(tz("me", "plan=z", TZ_AGENT="zed").returncode, 0)  # a helper is still a seat of its own
                self.assertEqual(tz("me", "plan=again").returncode, 0)
                self.assertEqual(joined(), [*before, "zed"])
            finally:
                tz("stop")


class CommandSeatTests(unittest.TestCase):
    def test_only_a_leading_assignment_on_a_real_tz_call_names_the_seat(self):
        cases = {
            "TZ_AGENT=bob tz claim a.py x": "bob",
            "TZ_AGENT=bob python3.12 -m tz claim a.py x": "bob",
            "TZ_AGENT=bob python3.12 -P -W error -m tz claim a.py x": "bob",
            "cd /r && TZ_AGENT=bob ~/.local/bin/tz claim a.py 'two words'": "bob",
            "env TZ_AGENT=bob tz brief": "bob",
            "export TZ_AGENT=bob; tz brief": "bob",
            "TZ_AGENT=bob tz get x; TZ_AGENT=amy tz get y": "amy",
            "TZ_AGENT=bob tz claim a.py x <<EOF\nit's\nEOF": "bob",
            "cat <<EOF\nTZ_AGENT=xena tz claim a.py x\nEOF": None,
            "TZ_AGENT=xena TZ_HOME=/tmp/x tz claim a.py x": None,
            "TZ_AGENT=xena TZ_FLEET=scr python3.12 -m tz claim a.py x": None,
            "export TZ_FLEET=tz TZ_AGENT=bob; unset TZ_HOME; tz brief": "bob",
            "TZ_FLEET=tz TZ_AGENT=bob tz claim a.py x": "bob",
            "export TZ_FLEET=scr TZ_AGENT=xena; tz brief": None,
            "export TZ_FLEET=tz TZ_HOME=/tmp/x TZ_AGENT=xena; tz brief": None,
            "export TZ_HOME=/tmp/x; TZ_AGENT=xena tz get": None,
            "echo TZ_AGENT=xena": None,
            "echo 'TZ_AGENT=xena tz claim a.py x'": None,
            "TZ_AGENT=xena ls": None,
            "TZ_AGENT=xena python3.12 script.py -m tz": None,
            "TZ_AGENT=$SEAT tz brief": None,
            "export TZ_AGENT=xena": None,
            "TZ_AGENT=xena tz claim 'unclosed": None,
        }
        self.assertEqual({c: command_seat(c, "tz") for c in cases}, cases)
        self.assertIsNone(command_seat("TZ_FLEET=tz TZ_AGENT=bob tz brief"))  # no fleet known: any TZ_FLEET is scratch
        self.assertEqual(command_seat("TZ_HOME=/h/./ TZ_AGENT=bob tz brief", "tz", "/h"), "bob")  # the hook's own home is not scratch
        self.assertIsNone(command_seat("TZ_HOME=/other TZ_AGENT=bob tz brief", "tz", "/h"))


class HookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.fleet = Fleet("demo", home=self.home)
        self.addCleanup(self.fleet.close)
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(self.server.close)
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "demo",
                    "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": self.home, "TZ_HOOK_LEASES": "1"}  # these check which seat a lease names
        for k in ("TZ_AGENT", "TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE", "TZ_SESSION"):
            self.env.pop(k, None)
        self.repo = Path(self.home) / "repo"
        (self.repo / ".git").mkdir(parents=True)
        for name in ("a.txt", "b.txt", "c.txt"):
            (self.repo / name).write_text("before\n")

    def tz(self, args, stdin=None, agent=None):
        env = dict(self.env, TZ_AGENT=agent) if agent else self.env
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=env, input=stdin,
                              capture_output=True, text=True, timeout=20)

    def event(self, tool, tool_input, session="s1"):
        return json.dumps({"session_id": session, "hook_event_name": "PreToolUse", "cwd": str(self.repo),
                           "tool_name": tool, "tool_input": tool_input})

    def edit(self, name, *flags):
        return self.tz(["hook", "--fleet", "demo", "--repo", str(self.repo), *flags],
                       self.event("Edit", {"file_path": str(self.repo / name)}))

    def holders(self, scope):
        return {g["holder"] for g in self.fleet.resources(scope)}

    def test_a_scratch_probe_does_not_rename_the_session_and_a_real_tz_call_does(self):
        probe = "cd /tmp/x && TZ_AGENT=xena TZ_HOME=/tmp/x python3.12 -m tz claim a.txt probe"
        self.assertEqual(self.tz(["hook", "--fleet", "demo"], self.event("Bash", {"command": probe})).returncode, 0)
        self.assertEqual(self.edit("a.txt").returncode, 0)
        self.assertNotIn("xena", self.holders("a.txt"))
        self.assertEqual(len(self.holders("a.txt")), 1)
        real = "TZ_AGENT=bob tz claim b.txt 'fix the parser'"
        self.assertEqual(self.tz(["hook", "--fleet", "demo"], self.event("Bash", {"command": real})).returncode, 0)
        self.assertEqual(self.edit("c.txt").returncode, 0)
        self.assertEqual(self.holders("c.txt"), {"bob"})

    def test_the_start_line_on_the_hooks_own_fleet_names_the_session(self):
        start = "export TZ_FLEET=demo TZ_AGENT=amy; unset TZ_HOME; tz brief"
        self.assertEqual(self.tz(["hook", "--fleet", "demo"], self.event("Bash", {"command": start})).returncode, 0)
        self.assertEqual(self.edit("a.txt").returncode, 0)
        self.assertEqual(self.holders("a.txt"), {"amy"})
        other = "export TZ_FLEET=scr TZ_AGENT=xena; tz brief"
        self.assertEqual(self.tz(["hook", "--fleet", "demo"], self.event("Bash", {"command": other})).returncode, 0)
        self.assertEqual(self.edit("b.txt").returncode, 0)
        self.assertEqual(self.holders("b.txt"), {"amy"})

    def test_a_helper_named_after_the_session_does_not_take_it_over(self):
        def bash(command):
            self.assertEqual(self.tz(["hook", "--fleet", "demo"], self.event("Bash", {"command": command})).returncode, 0)

        bash("TZ_AGENT=amy tz brief")
        bash("TZ_AGENT=arch.amy tz brief")
        self.assertEqual(self.edit("a.txt").returncode, 0)
        self.assertEqual(self.holders("a.txt"), {"amy"})
        bash("TZ_AGENT=bob tz brief")  # any other name still renames the session
        self.assertEqual(self.edit("b.txt").returncode, 0)
        self.assertEqual(self.holders("b.txt"), {"bob"})

    def test_a_helper_does_not_take_over_a_session_that_only_has_its_auto_name(self):
        from tz.daemon.autostart import assigned_name

        me = assigned_name("s1", self.home)
        self.assertEqual(self.tz(["hook", "--fleet", "demo"], self.event("Bash", {"command": f"TZ_AGENT=arch.{me} tz brief"})).returncode, 0)
        self.assertEqual(self.edit("a.txt").returncode, 0)
        self.assertEqual(self.holders("a.txt"), {me})

    def test_a_helpers_seat_file_does_not_beat_the_sessions_own_seat(self):
        from unittest.mock import patch
        from tz.cli.client import agent_seat_path, hook_seat_file, session_agent, session_seat_path
        from tz.daemon.autostart import assigned_name

        with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, {"TMPDIR": tmp, "TZ_HOME": tmp}, clear=True):
            def seat(path, agent):
                Path(path).write_text(json.dumps({"fleet": "demo", "agent": agent, "ticket": "t", "role": "local"}))
                os.chmod(path, 0o600)

            seat(session_seat_path("demo", "s1"), "amy")
            seat(agent_seat_path("demo", "s1", "arch.amy"), "arch.amy")
            self.assertEqual(hook_seat_file("demo", "s1"), session_seat_path("demo", "s1"))
            self.assertEqual(session_agent("demo", "s1"), "amy")
            seat(session_seat_path("demo", "s2"), "amy")
            seat(agent_seat_path("demo", "s2", "bob"), "bob")
            self.assertEqual(session_agent("demo", "s2"), "bob")
            child = "arch." + assigned_name("s3")  # s3 saved no seat of its own, only its helper's
            seat(agent_seat_path("demo", "s3", child), child)
            self.assertIsNone(session_agent("demo", "s3"))

    def deny(self, done):
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)["hookSpecificOutput"]["permissionDecisionReason"]

    def test_block_lets_a_free_file_through_and_denies_another_seats_exclusive_hold(self):
        free = self.edit("a.txt", "--block")
        self.assertEqual((free.returncode, free.stdout, free.stderr), (0, "", ""))
        self.assertEqual(self.tz(["claim", "b.txt", "--block"], agent="amy").returncode, 0)
        reason = self.deny(self.edit("b.txt", "--block"))
        self.assertIn("exclusive conflict on b.txt held by amy", reason)
        self.assertIn("Run tz wait --scope b.txt", reason)
        two = self.tz(["hook", "--fleet", "demo", "--repo", str(self.repo), "--block", "--exit-2"],
                      self.event("Edit", {"file_path": str(self.repo / "b.txt")}))
        self.assertEqual((two.returncode, two.stdout), (2, ""))
        self.assertIn("Run tz wait --scope b.txt", two.stderr)

    def test_block_patch_deny_names_the_held_file(self):
        self.assertEqual(self.tz(["claim", "b.txt", "--block"], agent="amy").returncode, 0)
        patch = "*** Begin Patch\n*** Update File: a.txt\n*** Update File: b.txt\n*** End Patch"
        reason = self.deny(self.tz(["hook", "--fleet", "demo", "--repo", str(self.repo), "--block"],
                                   self.event("apply_patch", {"command": patch})))
        self.assertIn("Run tz wait --scope b.txt", reason)
        free = "*** Begin Patch\n*** Update File: c.txt\n*** End Patch"
        done = self.tz(["hook", "--fleet", "demo", "--repo", str(self.repo), "--block"], self.event("apply_patch", {"command": free}))
        self.assertEqual((done.returncode, done.stdout), (0, ""))

    def test_block_denies_when_the_daemon_cannot_be_reached(self):
        self.server.close()
        self.fleet.close()
        reason = self.deny(self.edit("a.txt", "--block"))
        self.assertIn("daemon for demo is not running", reason)
        self.assertIn("Run tz up -f demo --daemon", reason)
        patch = "*** Begin Patch\n*** Update File: a.txt\n*** End Patch"
        reason = self.deny(self.tz(["hook", "--fleet", "demo", "--repo", str(self.repo), "--block"],
                                   self.event("apply_patch", {"command": patch})))
        self.assertIn("Run tz up -f demo --daemon", reason)


if __name__ == "__main__":
    unittest.main()
