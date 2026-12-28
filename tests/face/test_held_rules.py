"""A contract about a file reaches the seat that holds it, and a claim says which registered thread touches the same path. Real processes, a real daemon."""
from __future__ import annotations

import json
import os
import subprocess
import unittest

from tests.face import test_init_hooks as hooks
from tz.cli.threads import FRESH_S, threads_from, touching
from tz.daemon.member_ops import RIGHTS
from tz.hooks.install import _HELD_KEYS

RULE = "Amounts are integer cents"


class HeldRulesTest(unittest.TestCase):
    setUp, tearDown = hooks.InitHooksTest.setUp, hooks.InitHooksTest.tearDown
    env, tz, hook, edit = hooks.InitHooksTest.env, hooks.InitHooksTest.tz, hooks.InitHooksTest.hook, hooks.InitHooksTest.edit

    def start(self, *seats: str) -> None:
        self.assertEqual(self.tz("ann", "put", "plan", "start").returncode, 0)
        for seat in seats:
            self.hook(seat, {"hook_event_name": "SessionStart", "source": "startup"})

    def put(self, key: str, text: str, about: str, agent: str = "ann") -> None:
        ran = self.tz(agent, "put", key, text, "--about", about)
        self.assertEqual(ran.returncode, 0, ran.stderr)

    def test_the_holder_hears_it_once_at_its_next_edit_of_any_file(self) -> None:
        self.start("bob", "carol")
        self.edit("bob", "b.py")
        self.put("contract/amount", RULE, "b.py")
        self.assertEqual(self.edit("carol", "a.py").stdout, "")  # she holds another file
        with open(os.path.join(self.repo, "c.py"), "w") as f:
            f.write("x = 1\n")
        said = json.loads(self.edit("bob", "c.py").stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertEqual(said, f'tz news: ann wrote contract/amount about b.py, which you hold: "{RULE}"')
        self.assertEqual(self.edit("bob", "b.py").stdout, "")

    def test_its_newest_text_stands_and_a_withdrawn_or_own_or_other_record_is_silent(self) -> None:
        self.start("bob")
        self.edit("bob", "b.py")
        self.put("contract/amount", "Amounts are floats", "b.py")
        self.put("contract/amount", RULE, "b.py")
        said = self.edit("bob", "b.py").stdout
        self.assertIn(RULE, said)
        self.assertNotIn("floats", said)
        self.put("contract/gone", "never mind", "b.py")
        self.assertEqual(self.tz("ann", "done", "contract/gone").returncode, 0)
        self.put("contract/mine", "bob wrote this", "b.py", agent="bob")
        self.put("note/b", "just a note", "b.py")
        self.put("contract/a", "about another file", "a.py")
        self.assertEqual(self.edit("bob", "b.py").stdout, "")

    def test_a_folder_a_dead_end_and_a_long_text(self) -> None:
        os.makedirs(os.path.join(self.repo, "api"))
        with open(os.path.join(self.repo, "api", "x.py"), "w") as f:
            f.write("x = 1\n")
        self.start("bob")
        self.edit("bob", "api/x.py")
        self.put("dead-end/cache", "Caching here is slower. " * 20 + "The end.", "api/")
        said = json.loads(self.edit("bob", "api/x.py").stdout)["hookSpecificOutput"]["additionalContext"]
        self.assertIn("ann wrote dead-end/cache about api/x.py, which you hold", said)
        self.assertNotIn("The end.", said)
        self.assertTrue(said.endswith("Read it whole: tz get dead-end/cache --full"), said)
        self.assertIn("The end.", self.tz("bob", "get", "dead-end/cache", "--full").stdout)

    def test_a_seat_that_finishes_without_another_edit_hears_it_at_its_done(self) -> None:
        subprocess.check_call(["git", "-C", self.repo, "add", "-A"])
        self.start("bob")
        self.assertEqual(self.tz("bob", "claim", "b.py", "work", TZ_SESSION="s-bob").returncode, 0)
        self.put("contract/amount", RULE, "b.py")
        ran = self.tz("bob", "done", "b.py", "finished", TZ_SESSION="s-bob")
        self.assertIn(f'ann wrote contract/amount about b.py, which you just freed: "{RULE}"', ran.stderr)
        self.put("contract/later", "too late for bob", "b.py")
        self.assertNotIn("contract/later", self.tz("bob", "put", "note/b", "1", TZ_SESSION="s-bob").stderr)

    def test_a_claim_that_prints_the_contract_does_not_say_it_twice(self) -> None:
        self.start("bob")
        self.put("contract/amount", RULE, "b.py")
        ran = self.tz("bob", "claim", "b.py", "work", TZ_SESSION="s-bob")
        self.assertIn(f"contract/amount: {RULE}", ran.stdout)
        self.assertNotIn("contract/amount", ran.stderr)

    def test_no_invite_may_write_these_keys(self) -> None:
        for kind, rights in RIGHTS.items():  # that list is all that keeps a guest's text out of this line
            for key in _HELD_KEYS:
                name = key.decode().split('"')[-1]
                self.assertFalse([p for p in rights["prefixes"] if name.startswith(p) or p.startswith(name)], kind)

    def test_a_claim_names_the_registered_thread_that_touches_the_path(self) -> None:
        self.assertEqual(self.tz("ann", "thread", "add", "homepage", "title=Rewrite", "branch=homepage", "touches=./b.py,site/").returncode, 0)
        ran = self.tz("bob", "claim", "b.py", "work")
        self.assertEqual(ran.returncode, 0, ran.stderr)  # a warning: tz cannot tell whether the thread still runs
        lines = ran.stdout.splitlines()
        self.assertTrue(lines[0].startswith("ok claim b.py"), ran.stdout)
        self.assertIn("note: thread homepage (cloud) says it touches b.py. tz cannot see it run or stop it. Look at its branch homepage, or ask ann, who registered it", lines)
        self.assertNotIn("thread homepage", self.tz("carol", "claim", "a.py", "work").stdout)
        self.assertEqual(self.tz("ann", "thread", "done", "homepage").returncode, 0)
        self.assertNotIn("thread homepage", self.tz("bob", "claim", "b.py", "more work").stdout)

    def test_sub_says_that_it_wakes_nobody(self) -> None:
        self.assertIn("wakes nobody", self.tz("bob", "sub", "--key", "state/").stdout)
        self.assertNotIn("wakes nobody", self.tz("bob", "sub", "--clear").stdout)


class TouchingTest(unittest.TestCase):
    def note(self, name: str, touches: str, t: str = "2026-12-28T00:00:00Z") -> dict:
        return {"kind": "claim", "agent": "ann", "t": t, "body": {"key": f"thread/{name}", "board": None, "body": f"title: x\ntouches: {touches}"}}

    def test_paths_age_and_how_many(self) -> None:
        now = 1_798_416_000.0  # 2026-12-28T00:00:00Z
        one = threads_from([self.note("site", "site/ docs/guide.md")])
        for path in ("site/index.html", "site", "docs/guide.md", "docs"):
            self.assertEqual(len(touching(one, [path], now)), 1, path)
        for path in ("web/site/index.html", "sites/x.html", "docs/other.md"):
            self.assertEqual(touching(one, [path], now), [], path)
        self.assertEqual(len(touching(one, ["site"], now + FRESH_S)), 1)
        self.assertEqual(touching(one, ["site"], now + FRESH_S + 1), [])
        self.assertEqual(touching(threads_from([self.note("site", "site/", t="soon")]), ["site"], now), [])
        self.assertEqual(touching(threads_from([self.note("site", "")]), ["site"], now), [])
        many = touching(threads_from([self.note(f"t{n}", "site/") for n in range(5)]), ["site"], now)
        self.assertEqual((len(many), many[-1]), (4, "note: 2 more threads say so: tz thread"))


if __name__ == "__main__":
    unittest.main()
