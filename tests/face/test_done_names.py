"""A `tz done` whose text names a file another seat holds, or that seat, reaches it once at its next hook or tz command."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import time
import unittest

from tests.face import test_init_hooks as hooks
from tz.daemon.member_ops import RIGHTS

BREAKS = "a.load now takes a path. b.py still passes an open file, so b.py fails until it is updated"


class DoneNamesTest(unittest.TestCase):
    setUp, tearDown = hooks.InitHooksTest.setUp, hooks.InitHooksTest.tearDown
    env, tz, hook, edit = hooks.InitHooksTest.env, hooks.InitHooksTest.tz, hooks.InitHooksTest.hook, hooks.InitHooksTest.edit

    def start(self, *seats: str) -> None:
        self.assertEqual(self.tz("ann", "put", "plan", "start").returncode, 0)
        for seat in seats:
            self.hook(seat, {"hook_event_name": "SessionStart", "source": "startup"})

    def names(self, text: str) -> str:
        """The `names:` line `tz done` prints for this text, or ""."""
        self.assertEqual(self.tz("ann", "claim", "a.py", "work").returncode, 0)
        ran = self.tz("ann", "done", "a.py", text)
        self.assertEqual(ran.returncode, 0, ran.stderr)
        return next((line for line in ran.stdout.splitlines() if line.startswith("names: ")), "")

    def add(self, *paths: str) -> None:
        for path in paths:
            os.makedirs(os.path.dirname(os.path.join(self.repo, path)) or self.repo, exist_ok=True)
            with open(os.path.join(self.repo, path), "w") as f:
                f.write("x = 1\n")
        subprocess.check_call(["git", "-C", self.repo, "add", "-A"])

    def test_the_seat_that_holds_the_named_file_hears_it_once_at_its_next_edit(self) -> None:
        self.start("bob", "carol")
        self.edit("bob", "b.py")
        self.add("c.py")
        self.edit("carol", "c.py")
        self.edit("ann", "a.py")
        ran = self.tz("ann", "done", BREAKS)
        self.assertIn("names: bob (holds b.py). tz shows them this text at their next edit, tz command or stop", ran.stdout)
        said = self.edit("bob", "b.py")
        self.assertEqual(said.returncode, 0)
        self.assertIn(f'ann is done and names b.py, which you hold: \\"{BREAKS}\\"', said.stdout)
        self.assertEqual(self.edit("bob", "b.py").stdout, "")
        self.assertEqual(self.edit("carol", "c.py").stdout, "")  # it names nothing of hers
        self.assertEqual(self.edit("ann", "a.py").stdout, "")

    def test_a_seat_with_no_edit_left_hears_it_at_a_tz_command_or_when_it_stops(self) -> None:
        self.start("bob")
        self.edit("bob", "b.py")
        stop = {"hook_event_name": "Stop", "stop_hook_active": False}
        self.assertTrue(self.names("b.py fails until it is updated"))
        self.assertIn("ann is done and names b.py", self.tz("bob", "put", "note/b", "1", TZ_SESSION="s-bob").stderr)
        self.assertNotIn("ann is done", self.hook("bob", stop).stdout)
        self.assertTrue(self.names("b.py now fails on import"))
        self.assertIn("b.py now fails on import", self.hook("bob", stop).stdout)
        self.assertNotIn("ann is done", self.hook("bob", stop).stdout)

    def test_a_wait_goes_on(self) -> None:
        self.start("bob")
        self.edit("bob", "b.py")
        wait = hooks.InitHooksTest.wait_mail(self, "bob", CLAUDE_CODE_SESSION_ID="s-bob")
        time.sleep(3)
        self.assertTrue(self.names(BREAKS))
        time.sleep(4)
        self.assertIsNone(wait.poll())  # it asks nothing of an idle seat
        self.assertIn("ann is done and names b.py", self.edit("bob", "b.py").stdout)

    def test_whom_a_text_names(self) -> None:
        self.add("api/parcels.py", "api/util.py", "web/util.py", "docs/guide.md")
        self.start("bob")
        self.assertEqual(self.names("bob, api/parcels.py fails"), "")  # he holds nothing: there is nothing left to change
        for path in ("api/parcels.py", "api/util.py"):
            self.assertEqual(self.tz("bob", "claim", path, "work").returncode, 0)
        self.assertEqual(self.tz("carol", "claim", "docs/", "write").returncode, 0)
        for text in ("api/parcels.py fails", "see ./api/parcels.py.", "`parcels.py` fails", "(parcels.py:12)", "check api/util.py"):
            self.assertIn("names: bob (holds api/", self.names(text), text)
        for text in ("bob must rerun it", "ask @bob", "over to bob."):
            self.assertIn("names: bob. ", self.names(text), text)
        self.assertIn("names: carol (holds docs/)", self.names("docs/guide.md is old now"))
        self.assertIn("names: bob (holds api/parcels.py), carol. ", self.names("parcels.py fails, tell carol"))
        for text in ("util.py fails", "web/util.py fails", "api/parcels.pyi fails", "old-parcels.py fails", "x/api/parcels.py fails",
                     "parcels are ready", "bobcat is ready", "see bob.md", "see x/bob", "a.py is ready"):
            self.assertEqual(self.names(text), "", text)  # util.py is two files, and the rest is somebody else's

    def test_a_name_that_reads_like_a_pattern_a_folder_and_a_path_from_the_root(self) -> None:
        self.add("app/users/[id].tsx", "app/posts/[id].tsx", "src/api/x.py", "src/api/y.py")
        self.start("bob")
        for path in ("app/users/[id].tsx", "src/api", "release/2.6.3"):  # a folder claimed with no slash, and a topic
            self.assertEqual(self.tz("bob", "claim", path, "work").returncode, 0)
        self.assertEqual(self.names("[id].tsx fails"), "")  # two files end that way
        self.assertIn("(holds app/users/[id].tsx)", self.names("users/[id].tsx fails"))
        for text in ("src/api/x.py fails", f"{self.repo}/src/api/x.py fails", "look at src/api."):
            self.assertIn("(holds src/api", self.names(text), text)
        self.assertEqual(self.names("api is ready, and 2.6.3 has it"), "")
        self.assertIn("(holds release/2.6.3)", self.names("release/2.6.3 has it"))

    def test_two_seats_in_one_session_each_hear_what_names_them(self) -> None:
        self.start("bob")
        self.edit("bob", "b.py")
        self.assertEqual(self.tz("bob.sub", "put", "note/s", "0", TZ_SESSION="s-bob").returncode, 0)
        self.assertTrue(self.names("b.py must pass a path"))
        self.assertNotIn("ann is done", self.tz("bob.sub", "put", "note/s", "1", TZ_SESSION="s-bob").stderr)
        self.assertIn("ann is done and names b.py", self.edit("bob", "b.py").stdout)

    def test_each_text_of_one_seat_is_said_and_a_long_one_says_where_it_is_whole(self) -> None:
        self.start("bob")
        self.edit("bob", "b.py")
        for text in ("b.py must pass a path", "b.py must close nothing itself", "all finished"):
            self.names(text)
        said = self.edit("bob", "b.py").stdout
        self.assertIn("must pass a path", said)
        self.assertIn("must close nothing itself", said)
        self.assertNotIn("all finished", said)
        self.assertNotIn("Read it", said)  # it was shown whole
        long = "b.py must pass a path. " + "The loader closes the file itself. " * 12 + "The end."
        self.assertTrue(self.names(long))
        self.names("all finished")
        said = json.loads(self.edit("bob", "b.py").stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertNotIn("The end.", said)
        self.assertIn("The end.", self.tz("bob", *shlex.split(said.split("Read it whole: tz ")[1])).stdout)
        row = json.loads(self.tz("bob", "brief", "--json").stdout)["done"][0]
        self.assertTrue(row["names_you"] and row["head"].startswith("b.py must pass a path. The loader"), row)  # not "all finished"

    def test_no_invite_may_write_a_done(self) -> None:
        for kind, rights in RIGHTS.items():  # that list is all that keeps a guest's text out of this line
            self.assertFalse([p for p in rights["prefixes"] if "done/".startswith(p) or p.startswith("done")], kind)

    def test_an_interest_in_a_file_or_the_whole_repo_is_not_named(self) -> None:
        self.start("bob")
        self.assertEqual(self.tz("bob", "claim", "read:b.py", "read it").returncode, 0)
        self.assertEqual(self.names("b.py fails"), "")

    def test_the_brief_shows_it_first_and_whole(self) -> None:
        self.start("bob")
        self.edit("bob", "b.py")
        self.tz("bob", "brief")
        long = "the loader takes a path now and closes the file itself, which every caller has to know about; b.py still passes an open file"
        self.assertTrue(self.names(long))
        self.assertEqual(self.tz("carol", "claim", "c.py", "work").returncode, 0)
        self.assertEqual(self.tz("carol", "done", "c.py", "a newer note about something else").returncode, 0)
        rows = json.loads(self.tz("bob", "brief", "--json").stdout)["done"]
        self.assertEqual((rows[0]["agent"], rows[0]["head"], rows[0]["names_you"]), ("ann", long, True))
        self.assertNotIn("names_you", rows[1])


if __name__ == "__main__":
    unittest.main()
