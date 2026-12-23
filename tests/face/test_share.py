"""`tz init --share`: a note about tz in the repo's rules files, for teammates' agents. Only on the person's yes."""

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
RULES = "# Rules\n\nBe kind.\n"


class ShareTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzsh", dir="/tmp"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = os.path.join(self.tmp, "app")
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR", "PI_", "PI"))}
        self.env.update(PYTHONPATH=os.path.join(ROOT, "src"), HOME=self.tmp, TZ_HOME=os.path.join(self.tmp, "h"), TZ_TELEMETRY="0", TZ_NO_OPEN="1",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        os.mkdir(self.repo)
        self.git("init", "-q", "-b", "main", ".")
        self.addCleanup(self.tz, "stop")

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, encoding="utf-8", check=True).stdout

    def tz(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=self.env, capture_output=True, text=True, encoding="utf-8", stdin=subprocess.DEVNULL, timeout=60)

    def write(self, name: str, text: str) -> None:
        with open(os.path.join(self.repo, name), "w", newline="") as fh:
            fh.write(text)

    def read(self, name: str) -> str:
        with open(os.path.join(self.repo, name), newline="") as fh:
            return fh.read()

    def files(self) -> list[str]:
        return sorted(n for n in os.listdir(self.repo) if n.endswith(".md"))

    def person(self, answer: str) -> str:
        """`tz init` typed at a terminal, with `answer` typed at the question."""
        pid, fd = pty.fork()
        if pid == 0:
            os.chdir(self.repo)
            os.execve(sys.executable, [sys.executable, "-m", "tz", "init", "--no-open"], self.env)
        said, sent, end = "", False, time.time() + 60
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
            if not sent and "[y/N]" in said:
                os.write(fd, (answer + "\n").encode())
                sent = True
        os.close(fd)
        self.assertEqual(os.waitpid(pid, 0)[1], 0, said)
        return said

    def test_yes_adds_one_note_and_no_takes_it_out_again(self) -> None:
        for rules in (RULES, RULES.replace("\n", "\r\n")):
            self.write("AGENTS.md", rules)
            self.write("CLAUDE.md", "Short answers.\n")
            self.assertIn("added the tz note to AGENTS.md and CLAUDE.md. Commit it", self.tz("init", "--share", "yes").stdout)
            for name in ("AGENTS.md", "CLAUDE.md"):
                self.assertEqual(self.read(name).count("then `tz init` in this repo"), 1)
            self.assertTrue(self.read("AGENTS.md").startswith(rules))
            self.assertIn("already there", self.tz("init", "--share", "yes").stdout)
            self.assertIn("took the tz note out of AGENTS.md and CLAUDE.md", self.tz("init", "--share", "no").stdout)
            self.assertEqual(self.read("AGENTS.md"), rules)
            self.assertEqual(self.read("CLAUDE.md"), "Short answers.\n")
        self.assertIn("no tz note here", self.tz("init", "--share", "no").stdout)

    def test_files_it_made_go_and_an_import_gets_no_second_copy(self) -> None:
        self.tz("init", "--share", "yes")
        self.assertEqual(self.files(), ["AGENTS.md", "CLAUDE.md"])
        self.tz("init", "--share", "no")
        self.assertEqual(self.files(), [])
        self.write("CLAUDE.md", "@AGENTS.md\n")
        self.assertIn("added the tz note to AGENTS.md. Commit", self.tz("init", "--share", "yes").stdout)
        self.assertEqual(self.read("CLAUDE.md"), "@AGENTS.md\n")

    def test_a_broken_or_quoted_marker_never_takes_the_teams_text(self) -> None:
        self.tz("init", "--share", "yes")
        lost = self.read("AGENTS.md").replace("<!-- tz: end -->\n", "") + "\n## Team rules\nnever push\n"
        quoted = "The block opens with <!-- tz: start --> and is not ours.\n\n## Team rules\nnever push\n"
        for before in (lost, quoted):
            self.write("AGENTS.md", before)
            self.assertEqual(self.tz("init", "--share", "yes").returncode, 0)
            self.assertTrue(self.read("AGENTS.md").startswith(before))
            self.assertEqual(self.tz("init", "--share", "no").returncode, 0)
            self.assertEqual(self.read("AGENTS.md"), before)

    def test_a_link_out_of_the_repo_is_left_alone(self) -> None:
        mine = os.path.join(self.tmp, "mine.md")
        with open(mine, "w") as fh:
            fh.write(RULES)
        os.symlink(mine, os.path.join(self.repo, "CLAUDE.md"))
        got = self.tz("init", "--share", "yes")
        self.assertEqual(got.returncode, 2)
        self.assertIn("links to a file outside this repo", got.stderr)
        self.assertNotIn("AGENTS.md", self.files())
        with open(mine) as fh:
            self.assertEqual(fh.read(), RULES)

    def test_init_asks_a_person_once_and_only_a_yes_writes(self) -> None:
        self.assertNotIn("[y/N]", self.person(""))  # no remote: nobody clones it
        self.git("remote", "add", "origin", "https://example.com/app.git")
        self.tz("init")  # an agent, or a script: nothing is asked and nothing written
        self.assertEqual(self.files(), [])
        said = self.person("")
        self.assertIn("This note would go in AGENTS.md and CLAUDE.md:", said)
        self.assertIn("curl -LsSf https://thinkzero.ai/install | sh", said)
        self.assertIn("Nothing added. Later: tz init --share yes", said)
        self.assertEqual(self.files(), [])
        self.assertNotIn("[y/N]", self.person("y"))  # asked once

    def test_a_yes_at_the_question_adds_it(self) -> None:
        self.git("remote", "add", "origin", "https://example.com/app.git")
        self.assertIn("added the tz note to AGENTS.md and CLAUDE.md", self.person("y"))
        self.assertIn("The tz note in AGENTS.md and CLAUDE.md stays", self.tz("init", "--remove").stdout)
        self.assertEqual(self.files(), ["AGENTS.md", "CLAUDE.md"])
        self.assertEqual(self.git("diff", "--cached", "--name-only"), "")  # never staged, never committed


if __name__ == "__main__":
    unittest.main()
