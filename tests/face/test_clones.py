"""Two clones of one repo on one machine: `tz init` asks if they should share a fleet, `tz join <folder>` does it."""

import json
import os
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
ASKED = "Should agents there and here see each other's claims and mail?"


class ClonesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzcl", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR", "PI_", "PI"))}
        self.env.update(PYTHONPATH=os.path.join(ROOT, "src"), HOME=self.tmp, TZ_HOME=os.path.join(self.tmp, "h"), TZ_TELEMETRY="0", TZ_NO_OPEN="1",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        self.repo("one")
        self.git("one", "remote", "add", "origin", "https://example.com/ada/app.git")
        self.assertEqual(self.tz("one", "init").returncode, 0)
        self.two = self.clone("two")

    def git(self, where: str, *args: str) -> str:
        return subprocess.run(["git", "-c", "user.name=ada", "-c", "user.email=ada@example.com", *args], cwd=os.path.join(self.tmp, where),
                              env=self.env, capture_output=True, text=True, encoding="utf-8", check=True).stdout

    def repo(self, name: str) -> None:
        os.mkdir(os.path.join(self.tmp, name))
        self.git(name, "init", "-q", "-b", "main", ".")
        with open(os.path.join(self.tmp, name, "a.py"), "w") as fh:
            fh.write(f"x = '{name}'\n")
        self.git(name, "add", "a.py")
        self.git(name, "commit", "-q", "-m", name)
        self.addCleanup(self.tz, name, "stop")

    def clone(self, name: str, url: str = "https://example.com/ada/app.git") -> str:
        self.git(".", "clone", "-q", "one", name)
        self.git(name, "remote", "set-url", "origin", url)
        self.addCleanup(self.tz, name, "stop")
        return os.path.join(self.tmp, name)

    def tz(self, where: str, *args: str, agent: str = "", **env: str) -> subprocess.CompletedProcess:
        env = {**self.env, **({"TZ_AGENT": agent} if agent else {}), **env}
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=os.path.join(self.tmp, where), env=env, capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)

    def fleet(self, where: str) -> str:
        code = "from tz.daemon.autostart import resolve_repo_fleet as r; print(r()[0])"
        return subprocess.run([sys.executable, "-c", code], cwd=os.path.join(self.tmp, where), env=self.env, capture_output=True, text=True, encoding="utf-8", check=True).stdout.strip()

    def person(self, where: str, answer: str) -> str:
        """`tz init` typed at a terminal: `answer` to the question about the clone, no to the others."""
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(os.path.join(self.tmp, where))
            os.execve(sys.executable, [sys.executable, "-m", "tz", "init", "--no-open"], self.env)
        said, asked, end = "", 0, time.time() + 60
        while time.time() < end:
            if not select.select([fd], [], [], 0.2)[0]:
                continue
            try:
                data = os.read(fd, 65536)
            except OSError:
                break
            if not data:
                break
            said += data.decode("utf-8", "replace")
            if (n := said.count("[Y/n]") + said.count("[y/N]")) > asked:
                asked = n
                os.write(fd, ((answer if said.rfind("[Y/n]") > said.rfind("[y/N]") else "n") + "\n").encode())
        os.close(fd)
        self.assertEqual(os.waitpid(pid, 0)[1], 0, said)
        return said

    def test_setup_asks_and_a_yes_shares_the_fleet(self) -> None:
        said = self.person("two", "")
        self.assertIn(f"Another clone of this repo is set up on this machine: {self.tmp}/one", said)
        self.assertIn(ASKED, said)
        self.assertEqual(self.fleet("two"), self.fleet("one"))
        self.assertEqual(self.tz("two", "claim", "a.py", "parser", agent="bob").returncode, 0)
        note = self.tz("one", "claim", "a.py", "lexer", agent="dana")
        self.assertEqual(note.returncode, 0, note.stderr)  # each clone has its own copy of the file, as two worktrees do
        self.assertIn("bob has a.py in two (parser)", note.stdout + note.stderr)
        self.tz("one", "send", "bob", "hello", agent="dana")
        self.assertIn('"body": "hello"', self.tz("two", "recv", agent="bob").stdout)
        self.assertNotIn(ASKED, self.tz("two", "init").stdout)

    def test_no_keeps_them_apart_and_is_asked_once(self) -> None:
        self.assertIn(f"To share later: tz join {self.tmp}/one", self.person("two", "n"))
        self.assertNotEqual(self.fleet("two"), self.fleet("one"))
        self.assertNotIn(ASKED, self.tz("two", "init").stdout)

    def test_with_nobody_to_ask_setup_changes_nothing_and_names_the_command(self) -> None:
        got = self.tz("two", "init")
        self.assertIn(ASKED, got.stdout)
        self.assertIn(f"If yes: tz join {self.tmp}/one", got.stdout)
        self.assertNotEqual(self.fleet("two"), self.fleet("one"))
        old = self.fleet("two")
        got = self.tz("two", "join", "../one")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn(f"tz find --fleet {old}", got.stdout)
        self.assertEqual(self.fleet("two"), self.fleet("one"))
        left = self.tz("two", "init", "--remove")
        self.assertIn(f"left the fleet of {self.tmp}/one", left.stdout)
        self.assertEqual(self.fleet("two"), old)

    def test_a_named_fleet_is_offered_and_a_chosen_name_is_not_questioned(self) -> None:
        self.assertEqual(self.tz("one", "init", "--fleet", "acme").returncode, 0)
        self.assertNotIn(ASKED, self.tz("two", "init", "--fleet", "mine").stdout)
        self.clone("three")
        self.assertEqual(json.loads(self.tz("three", "join", "../one", "--jsonl").stdout)["ok"]["fleet"], "acme")
        self.assertEqual(self.fleet("three"), "acme")

    def test_another_project_is_never_offered_or_joined(self) -> None:
        self.repo("other")
        self.clone("child", "https://example.com/ada/made-from-template.git")
        for name in ("other", "child"):
            with self.subTest(name):
                self.assertNotIn(ASKED, self.tz(name, "init").stdout)
                got = self.tz(name, "join", "../one")
                self.assertEqual(got.returncode, 2)
                self.assertIn("are not clones of one repo", got.stderr)

    def test_join_says_what_is_wrong_and_changes_nothing(self) -> None:
        mine = self.fleet("two")
        for target, why in (("../gone", "is not a git repo"), (".", "is this same repo"), ("../one", "unset TZ_FLEET")):
            with self.subTest(target):
                got = self.tz("two", "join", target, **({"TZ_FLEET": "x"} if target == "../one" else {}))
                self.assertEqual(got.returncode, 2)
                self.assertIn(why, got.stderr)
        self.assertEqual(self.fleet("two"), mine)

    def test_a_clone_that_shares_one_fleet_leaves_it_before_it_joins_another(self) -> None:
        self.assertEqual(self.tz("two", "join", "../one").returncode, 0)
        self.assertEqual(self.tz("two", "join", "../one").returncode, 0)  # again: nothing to do
        self.clone("three")
        got = self.tz("two", "join", "../three")
        self.assertEqual(got.returncode, 2)
        self.assertIn(f"this clone shares the fleet of {self.tmp}/one. First run: tz init --remove", got.stderr)
        self.assertEqual(self.fleet("two"), self.fleet("one"))

    def test_a_clone_that_was_moved_gets_its_first_fleet_back_when_it_leaves(self) -> None:
        self.tz("two", "claim", "a.py", "x", agent="bob")
        mine = self.fleet("two")
        self.tz("two", "stop")
        os.rename(self.two, os.path.join(self.tmp, "moved"))
        self.addCleanup(os.rename, os.path.join(self.tmp, "moved"), self.two)  # the other cleanups run in it
        self.assertEqual(self.fleet("moved"), mine)
        self.assertEqual(self.tz("moved", "join", "../one").returncode, 0)
        self.assertEqual(self.fleet("moved"), self.fleet("one"))
        self.assertEqual(self.tz("moved", "init", "--remove").returncode, 0)
        self.assertEqual(self.fleet("moved"), mine)

    def test_a_join_whose_setup_fails_is_undone(self) -> None:
        with open(os.path.join(self.two, ".mcp.json"), "w") as fh:
            fh.write("{ not json")
        mine = self.fleet("two")
        self.assertEqual(self.tz("two", "join", "../one").returncode, 2)
        self.assertEqual(self.fleet("two"), mine)

    def test_a_clone_others_joined_does_not_leave_them_behind(self) -> None:
        self.assertEqual(self.tz("two", "init").returncode, 0)
        three = self.clone("three")
        self.assertEqual(self.tz("three", "join", "../two").returncode, 0)
        mine = self.fleet("two")
        got = self.tz("two", "join", "../one")
        self.assertEqual(got.returncode, 2)
        self.assertIn(f"{three} shares this clone's fleet and would be left behind. First run there: tz init --remove, then tz join {self.tmp}/one", got.stderr)
        self.assertEqual((self.fleet("two"), self.fleet("three")), (mine, mine))
        self.tz("three", "init", "--remove")
        self.assertEqual(self.tz("two", "join", "../one").returncode, 0)
        self.assertEqual(self.tz("three", "join", "../one").returncode, 0)
        self.assertEqual({self.fleet(n) for n in ("one", "two", "three")}, {self.fleet("one")})

    def test_a_join_from_a_worktree_is_undone_and_names_the_main_checkout(self) -> None:
        self.git("two", "worktree", "add", "-q", "../tree")
        bad = os.path.join(self.tmp, "tree", ".mcp.json")
        with open(bad, "w") as fh:
            fh.write("{ not json")
        mine = self.fleet("two")
        self.assertEqual(self.tz("tree", "join", "../one").returncode, 2)
        self.assertEqual((self.fleet("two"), self.fleet("tree")), (mine, mine))
        os.unlink(bad)
        self.assertEqual(self.tz("tree", "join", "../one").returncode, 0)
        self.clone("three")
        self.assertIn(f"First run, in {self.two}: tz init --remove", self.tz("tree", "join", "../three").stderr)

    def test_a_clone_never_set_up_can_be_joined_and_left(self) -> None:
        self.clone("three")
        got = self.tz("three", "join", "../two")
        self.assertIn(f"agents in {self.two} are not set up yet. There, run: tz init", got.stdout, got.stderr)
        self.assertEqual(self.fleet("three"), self.fleet("two"))
        self.assertIn(f"left the fleet of {self.two}", self.tz("three", "init", "--remove").stdout)
        self.assertNotEqual(self.fleet("three"), self.fleet("two"))


if __name__ == "__main__":
    unittest.main()
