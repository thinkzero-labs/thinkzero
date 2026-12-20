import json
import os
import subprocess
import sys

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
