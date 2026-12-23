import json
import os
import stat
import subprocess
import sys
import unittest

from tz.daemon.autostart import resolve_repo_fleet
from tz.daemon.checks import WALL, EnvError, check_parent, refused
from tz.ui.top import daemon_up

from . import test_world_cli as base  # a class imported by name would run its tests twice

SRC = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")


class StateParent(base.WorldTest):
    def test_a_missing_state_folder_under_a_read_only_parent_fails_the_write_check(self) -> None:
        ro = os.path.join(self.tmp, "ro")
        os.makedirs(ro)
        os.chmod(ro, stat.S_IRUSR | stat.S_IXUSR)
        try:
            if os.access(ro, os.W_OK):
                self.skipTest("running as a user that writes anywhere")
            with self.assertRaisesRegex(EnvError, "Fix its permissions"):
                check_parent(os.path.join(ro, "home", "repo-x"))
        finally:
            os.chmod(ro, stat.S_IRWXU)
        self.assertEqual(check_parent(os.path.join(ro, "home", "repo-x")), ro)

    def test_a_file_or_a_dangling_link_in_the_way_fails_the_write_check(self) -> None:
        afile, link = os.path.join(self.tmp, "afile"), os.path.join(self.tmp, "link")
        with open(afile, "w", encoding="utf-8") as fh:
            fh.write("x")
        os.symlink(os.path.join(self.tmp, "nowhere"), link)
        for state in (os.path.join(afile, "repo-x"), os.path.join(link, "repo-x"), afile):  # under a file, under a dangling link, the state path itself a file
            with self.assertRaises(EnvError, msg=state):
                check_parent(state)


    def test_a_sandbox_is_not_blamed_on_permissions(self) -> None:
        # Inside Claude Code's Bash sandbox the folder's own permissions are fine, and "fix its permissions" sent the reader the wrong way.
        said = str(refused("cannot create the state folder x", self.tmp, "Read-only file system"))
        self.assertIn(f"{WALL} is in the way", said)
        self.assertNotIn("Fix its permissions", said)

    @unittest.skipUnless(os.access("/usr/bin/sandbox-exec", os.X_OK), "needs the macOS sandbox")
    def test_inside_a_sandbox_doctor_and_claim_say_how_to_let_tz_through(self) -> None:
        repo, home = os.path.join(self.tmp, "app"), os.path.join(self.tmp, "home")
        os.makedirs(repo), os.makedirs(home)
        rules = f'(version 1)(allow default)(deny file-write* (subpath {json.dumps(os.path.realpath(home))}))'
        env = {**self._env(home, "ada"), "TZ_HOME": os.path.join(home, "state"), "PYTHONPATH": SRC}

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(["/usr/bin/sandbox-exec", "-p", rules, sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)

        probe = subprocess.run(["/usr/bin/sandbox-exec", "-p", rules, "/usr/bin/true"], capture_output=True, text=True)
        if probe.returncode:
            self.skipTest("already inside a sandbox, which cannot start another")
        doctor, claim = tz("doctor"), tz("claim", "a.py", "rename")
        self.assertIn(WALL, doctor.stdout)
        self.assertIn("excludedCommands", doctor.stdout)
        self.assertIn(WALL, claim.stderr)
        self.assertNotIn("Fix its permissions", doctor.stdout + claim.stderr)


class ViewsOnADaemon(base.WorldTest):
    def _tz(self, repo: str, home: str, agent: str, *args: str, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {**self._env(home, agent), "TZ_HOME": home, "PYTHONPATH": SRC}
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=cwd or repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

    def test_brief_after_stop_starts_no_daemon_and_refusals_exit_2(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        self.assertEqual(self._tz(repo, home, "alice", "claim", "a.txt", "edit").returncode, 0)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)
        refused = self._tz(repo, home, "alice", "read", f"tz://{fleet}/msg/m999")
        self.assertEqual(refused.returncode, 2, refused.stdout + refused.stderr)
        self.assertEqual(self._tz(repo, home, "alice", "stop", "-f", fleet).returncode, 0)
        self._tz(repo, home, "newseat", "brief")  # a cold card for a new seat used to start the daemon to write it
        self.assertFalse(daemon_up(fleet, home))

    def test_a_new_seats_text_brief_keeps_the_newest_twelve_news_lines(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        base.TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)
        for i in range(30):
            self.assertEqual(self._tz(repo, home, "ann", "put", f"finding/n{i:02d}", f"change {i}").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        news = lambda r: [line for line in r.stdout.splitlines() if line.startswith("news ")]  # noqa: E731
        first = self._tz(repo, home, "bob", "brief")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual([line.split()[1] for line in news(first)], [f"finding/n{i:02d}" for i in range(29, 17, -1)])  # newest first, as before
        older = [line for line in first.stdout.splitlines() if line.startswith("and 18 older changes since seq 0.")]
        self.assertEqual(len(older), 1, first.stdout)
        self.assertIn("tz find --since 0", older[0])
        self.assertEqual(len(news(self._tz(repo, home, "cy", "brief", "--all"))), 30)
        listed = json.loads(self._tz(repo, home, "dee", "brief", "--json").stdout)
        self.assertEqual(len(listed["news"]), 30)
        again = self._tz(repo, home, "bob", "brief")  # the cursor moved past the cut lines too
        self.assertEqual((again.returncode, news(again)), (1, []))

    def test_a_deleted_folder_says_so_once(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        gone = os.path.join(self.tmp, "gone")
        os.makedirs(gone)
        os.makedirs(home)
        env = {**self._env(home, "alice"), "TZ_HOME": home, "TZ_FLEET": "anyfleet", "PYTHONPATH": SRC}

        def run(*args: str, stdin: str = "") -> subprocess.CompletedProcess[str]:
            os.makedirs(gone, exist_ok=True)
            shell = f'cd "{gone}" && rmdir "{gone}" && exec "{sys.executable}" -m tz "$@"'
            return subprocess.run(["/bin/sh", "-c", shell, "sh", *args], input=stdin, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

        got = run("get")
        self.assertEqual(got.returncode, 2)
        self.assertIn("the folder you are in was deleted", got.stderr)
        self.assertNotIn("Errno", got.stderr)
        event = '{"tool_name":"Edit","tool_input":{"file_path":"/tmp/x"},"hook_event_name":"PreToolUse"}'
        hook = run("hook", stdin=event)  # exit 2 from a PreToolUse hook blocks the call, and the cd out is that call
        self.assertEqual((hook.returncode, hook.stdout, hook.stderr), (0, "", ""))
        block = run("hook", "--block", stdin=event)  # block mode fails closed: it cannot check the holder, so it denies
        self.assertEqual(block.returncode, 0, block.stderr)
        self.assertEqual(json.loads(block.stdout)["hookSpecificOutput"]["permissionDecision"], "deny")
        self.assertEqual(run("--version").returncode, 0)
        self.assertEqual(run("-h").returncode, 0)
