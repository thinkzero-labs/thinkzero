import json
import os
import subprocess
import sys
import unittest

from tz.daemon.autostart import resolve_repo_fleet

from . import test_world_cli as base  # a class imported by name would run its tests twice

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


class BriefShowsTeammatesFacts(base.WorldTest):
    """Team Shifts: a seat that read only `tz brief` never saw the rule a teammate stored, and quoted with the old one."""

    def _tz(self, repo: str, home: str, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**self._env(home, agent), "TZ_HOME": home, "PYTHONPATH": SRC}
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

    def test_a_later_brief_shows_a_teammates_new_value_and_what_they_hold(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        self.assertEqual(self._tz(repo, home, "ann", "put", "rules/fuel", "fuel 1.40 per km").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        lines = lambda r, kind: [line for line in r.stdout.splitlines() if line.startswith(kind + " ")]  # noqa: E731

        first = self._tz(repo, home, "bob", "brief")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual([line.split(":", 1)[1].strip() for line in lines(first, "fact")], ["fuel 1.40 per km"])

        self.assertEqual(self._tz(repo, home, "ann", "put", "rules/fuel", "fuel 1.55 per km from Monday " + "x" * 200).returncode, 0)
        self.assertEqual(self._tz(repo, home, "ann", "claim", "a.txt", "reprice the night shift").returncode, 0)
        self.assertEqual(self._tz(repo, home, "bob", "put", "rules/bob-own", "mine").returncode, 0)
        later = self._tz(repo, home, "bob", "brief")
        self.assertEqual(later.returncode, 0, later.stderr)
        facts = lines(later, "fact")
        self.assertEqual(len(facts), 1, later.stdout)  # a seat's own key is not news to it
        self.assertTrue(facts[0].startswith("fact rules/fuel ann "), facts)
        self.assertIn(": fuel 1.55 per km from Monday x", facts[0])
        self.assertLess(len(facts[0]), 140)  # the value is cut to a head
        self.assertEqual(lines(later, "held"), ["held a.txt by ann: reprice the night shift"])

        quiet = self._tz(repo, home, "bob", "brief")
        self.assertEqual((quiet.returncode, lines(quiet, "fact")), (1, []), quiet.stdout)  # nothing new, but the claim still shows
        self.assertEqual(len(lines(quiet, "held")), 1, quiet.stdout)

        for i in range(9):
            self.assertEqual(self._tz(repo, home, "ann", "put", f"rates/r{i}", f"rate {i}").returncode, 0)
        many = self._tz(repo, home, "bob", "brief", "--keep")
        self.assertEqual([line.split()[1] for line in lines(many, "fact")], [f"rates/r{i}" for i in range(8, 2, -1)])  # newest six
        self.assertEqual(len([line for line in many.stdout.splitlines() if line.startswith("and 3 more facts since seq ")]), 1, many.stdout)
        doc = json.loads(self._tz(repo, home, "bob", "brief", "--json").stdout)
        self.assertEqual(len(doc["facts"]), 9)
        self.assertEqual(doc["held"], [{"seat": "ann", "path": "a.txt", "intent": "reprice the night shift"}])

    @unittest.skipIf(sys.getfilesystemencoding() == "ascii", "this locale cannot pass such a name to a program")
    def test_a_claim_on_a_name_with_an_odd_space_or_a_joined_emoji_is_logged(self) -> None:
        # macOS writes a narrow space before AM in a screenshot's name. The claim held, but its record was refused.
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        for name in ("shot 9.41\u202fAM.png", "\U0001f469\u200d\U0001f4bb.md"):
            got = self._tz(repo, home, "ann", "claim", name, "crop it")
            self._track(resolve_repo_fleet(repo)[0], home)
            self.assertEqual((got.returncode, "not logged" in got.stdout + got.stderr), (0, False), got.stdout + got.stderr)
            self.assertEqual(self._tz(repo, home, "bob", "get", f"claim/ann/{name}").returncode, 0)
            self.assertEqual(self._tz(repo, home, "ann", "done", name).returncode, 0)

    def test_a_fresh_seat_sees_what_another_seat_finished(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        self.assertEqual(self._tz(repo, home, "ann", "claim", "a.txt", "add the total").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(self._tz(repo, home, "ann", "done", "total added, tests pass").returncode, 0)
        self.assertEqual(self._tz(repo, home, "ann", "leave").returncode, 0)

        doc = json.loads(self._tz(repo, home, "bob", "brief", "--json", "--keep").stdout)
        self.assertEqual([(d["agent"], d["head"]) for d in doc["done"]], [("ann", "total added, tests pass")])
        first = self._tz(repo, home, "bob", "brief")
        self.assertEqual(first.returncode, 0, first.stdout)
        self.assertRegex(first.stdout, r"(?m)^done ann \S+: total added, tests pass$")
        again = self._tz(repo, home, "bob", "brief")
        self.assertEqual(again.returncode, 1, again.stdout)
        self.assertNotIn("done ann", again.stdout)
        own = self._tz(repo, home, "ann", "brief")
        self.assertNotIn("done ann", own.stdout)  # a seat's own note is not news to it

    def test_a_brief_shows_what_other_open_seats_say_they_are_doing(self) -> None:
        """Two seats nearly cut one release: the plan was on the release seat's card, and only tz live showed it."""
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        self.assertEqual(self._tz(repo, home, "ann", "me", "plan=cut the 2.6.0 release").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(self._tz(repo, home, "bob", "me", "plan=review docs").returncode, 0)
        plan_lines = lambda r: [line for line in r.stdout.splitlines() if line.startswith("plan ")]  # noqa: E731

        seen = self._tz(repo, home, "bob", "brief")
        self.assertEqual(seen.stderr, "")
        self.assertRegex("\n".join(plan_lines(seen)), r"\Aplan ann \d+s: cut the 2\.6\.0 release\Z")  # bob's own plan is not shown to bob
        quiet = self._tz(repo, home, "bob", "brief")
        self.assertEqual((quiet.returncode, len(plan_lines(quiet))), (1, 1), quiet.stdout)  # a plan is not news: it shows, and the exit stays 1
        doc = json.loads(self._tz(repo, home, "bob", "brief", "--json").stdout)
        self.assertEqual([(p["seat"], p["plan"]) for p in doc["plans"]], [("ann", "cut the 2.6.0 release")])

        self.assertEqual(self._tz(repo, home, "ann", "leave").returncode, 0)
        after = self._tz(repo, home, "bob", "brief", "--keep")
        self.assertEqual(plan_lines(after), [], after.stdout)  # a seat that left is not working on it
        self.assertNotIn("plans", json.loads(self._tz(repo, home, "bob", "brief", "--json").stdout))
