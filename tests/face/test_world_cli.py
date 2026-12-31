"""World CLI, repo-scoped fleets, self-healing leases, and the chaos wall."""

from __future__ import annotations

from collections.abc import Callable
import contextlib
import hashlib
import io
import json
import os
from unittest.mock import patch
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

from tz.daemon.autostart import fleet_owner, mark_fleet, resolve_repo_fleet
from tz.daemon.leases import LeaseStore
from tz.hooks.install import run_hook
from tz.cli.output import dead_fleets, prune_fleets
from tz.cli.verbs import _typed_here, ask_key, format_snapshot, lapsed_claims, perception, reach_note, split_claim_args, token_count
from tz.daemon.lifecycle import stand_status, stand_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


def _git(cwd: str, *args: str) -> None:
    subprocess.check_call(["git", "-C", cwd, *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


class WorldTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzw", dir=tempfile.gettempdir())
        self.fleets: list[tuple[str, str]] = []
        self._saved_env = {k: os.environ.get(k) for k in ("TZ_FLEET", "TZ_HOME", "TZ_FLEET_HOME", "TZ_AGENT", "TZ_SEAT_FILE")}

    def tearDown(self) -> None:
        for fleet, home in self.fleets:
            try:
                stand_stop(fleet, home=home, wait=10)
            except Exception:
                pass
        for key, val in self._saved_env.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _track(self, fleet: str, home: str) -> None:
        self.fleets.append((fleet, home))

    def _env(self, home: str, agent: str = "solo") -> dict[str, str]:
        env = dict(os.environ)
        for key in ("TZ_FLEET", "TZ_HOME", "TZ_FLEET_HOME"):
            env.pop(key, None)
        env["PYTHONPATH"] = SRC
        env["TZ_AGENT"] = agent
        env["TZ_SEAT_FILE"] = os.path.join(home, f"seat-{agent}.json")
        return env

    def _tz(self, home: str, *args: str, agent: str = "solo", timeout: float = 20) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "tz", *args],
            cwd=home,
            env=self._env(home, agent),
            capture_output=True,
            text=True, encoding="utf-8",
            timeout=timeout,
        )


class TestSnapshotFormat(unittest.TestCase):
    def test_every_rule_shows_before_other_lists_fill(self) -> None:
        """Five rules used to compete with long contract rows, and one was shown."""
        snap = {
            "fleet": "f", "seq": 9, "active_seats": [], "hot_files": [],
            "rules": [f"rule/r{i}" for i in range(5)],
            "contracts": [f"contract/a-long-contract-name-{i} audit-fixer 3m" for i in range(9)],
            "frontiers": [f"frontier/a-long-frontier-name-{i} audit-fixer 3m" for i in range(9)],
            "dead_ends": [], "stale_handovers": [],
        }
        data = json.loads(format_snapshot(snap))
        self.assertEqual(data["rules"], snap["rules"])
        self.assertTrue(data["contracts"] and data["frontiers"])
        self.assertLess(token_count(format_snapshot(snap)), 150)

    def test_costly_list_does_not_empty_the_others(self) -> None:
        """Six long stale handovers used to push every list out of the snapshot."""
        seat = "f6941285-b6ec-4c11-88bf-7c59be68e39d"
        snap = {
            "fleet": "f",
            "seq": 9,
            "active_seats": ["a", "b"],
            "hot_files": [],
            "rules": [],
            "contracts": [f"contract/c{i} audit-fixer 3m" for i in range(7)],
            "frontiers": [f"frontier/f{i} audit-fixer 3m" for i in range(4)],
            "dead_ends": [],
            "stale_handovers": [{"seat": seat, "path": f"/Users/x/Development/proj/deep/dir/file-{i}.md", "intent": "edit " * 9, "sha": "0" * 12} for i in range(6)],
        }
        text = format_snapshot(snap)
        data = json.loads(text)
        self.assertLess(token_count(text), 150, text)
        self.assertEqual(data["contracts"][0], "contract/c0 audit-fixer 3m")  # newest first, whole row
        self.assertEqual(data["stale_handovers"][0], "f6941285:…/dir/file-0.md")
        for key in ("active_seats", "contracts", "frontiers", "stale_handovers"):
            self.assertTrue(data[key], text)
            self.assertEqual(len(data[key]) + data.get("more", {}).get(key, 0), len(snap[key]), text)


@unittest.skipUnless(shutil.which("git"), "git is not on PATH")
class TestClaimArgs(unittest.TestCase):
    def test_paths_that_exist_are_claimed_and_a_guess_is_refused(self) -> None:
        have = {"a.py", "b.py", "docs"}.__contains__
        self.assertEqual(split_claim_args(["a.py", "b.py", "docs", "edit them"], have), (["a.py", "b.py", "docs"], "edit them"))
        self.assertEqual(split_claim_args(["new.py", "start it"], have), (["new.py"], "start it"))
        self.assertEqual(split_claim_args(["a.py", "refactor"], have), (["a.py"], "refactor"))
        for words in (["a.py", "fix", "it"], ["a.py", "new.py", "x"], ["a.py", "new.py"], ["a.py", "lib/"]):
            with self.assertRaises(ValueError):
                split_claim_args(words, have)

    def test_a_quoted_intent_lets_new_files_stand_anywhere_and_a_bare_folder_is_not_guessed(self) -> None:
        have, folder = {"a.py", "b.py", "tests"}.__contains__, {"tests"}.__contains__
        self.assertEqual(split_claim_args(["a.py", "src/new.py", "tests/new_test.py", "two new files"], have, folder), (["a.py", "src/new.py", "tests/new_test.py"], "two new files"))
        with self.assertRaisesRegex(ValueError, "3 words after the paths"):  # an unquoted intent is still not claimed as files
            split_claim_args(["a.py", "fix", "the", "parser bug"], have, folder)
        with self.assertRaisesRegex(ValueError, "tests is a folder here.*write tests/"):  # was: the whole folder, claimed under the intent "claim"
            split_claim_args(["a.py", "tests"], have, folder)
        self.assertEqual(split_claim_args(["a.py", "tests", "move the tests"], have, folder), (["a.py", "tests"], "move the tests"))
        self.assertEqual(split_claim_args(["tests"], have, folder), (["tests"], ""))

    def test_an_intent_of_one_word_may_hold_a_slash(self) -> None:
        have = {"a.py", "src", ".", "/"}.__contains__
        self.assertEqual(split_claim_args(["a.py", "read/edit"], have), (["a.py"], "read/edit"))  # was: refused as a file that is not here
        for word in ("src/new", "lib/new.py", "lib/", "lib/Makefile", "./new", "/new", "gpu://host/0"):  # each may be a path, so it is still not guessed
            with self.subTest(word), self.assertRaisesRegex(ValueError, "is not a file here"):
                split_claim_args(["a.py", word], have)

    def test_a_word_the_locale_cannot_read_is_refused_in_plain_words(self) -> None:
        import contextlib, io, tempfile
        from tz.__main__ import _main

        cases = (
            (["claim", "caf\udcc3\udca9.py", "accent"], "tz claim: this shell's locale cannot read 'caf\u00e9.py'. Try: PYTHONUTF8=1 tz claim caf\u00e9.py ..."),
            (["claim", "bad\udcff.py", "x"], "tz claim: bad\\udcff.py is not UTF-8"),  # bytes no locale reads, so it is not told to change one
            (["claim", "a.py", "bad\udcff.py"], "tz claim: bad\\udcff.py is not UTF-8"),  # was a traceback: only the first two words were decoded with care
            (["send", "eve", "na\udcc3\udcafve plan"], "tz send: this shell's locale cannot read 'na\u00efve plan'. Try: PYTHONUTF8=1 tz send eve ..."),
        )
        with tempfile.TemporaryDirectory() as tmp:  # if the guard is ever lost, the call lands in a scratch home, not the real one
            for argv, said in cases:
                err = io.StringIO()
                with contextlib.redirect_stderr(err):
                    code = _main([*argv, "--home", tmp, "-f", "scr"])
                self.assertEqual(code, 2)
                self.assertIn(said, err.getvalue())


class TestLapsedClaims(unittest.TestCase):
    def test_done_names_lapsed_paths_and_who_took_them(self) -> None:
        leases = [
            {"seat": "me", "status": "stale", "paths": ["a.py", "b.py"]},
            {"seat": "me", "status": "live", "paths": ["c.py", "a.py"]},
            {"seat": "bob", "status": "live", "paths": ["src/"]},
            {"seat": "eve", "status": "stale", "paths": ["d.py"]},
        ]
        live, lapsed, taken = lapsed_claims("me", leases, ["c.py", "src/x.py", "d.py"])
        self.assertEqual(live, ["a.py", "c.py"])
        self.assertEqual(lapsed, ["b.py", "d.py", "src/x.py"])
        self.assertEqual(taken, {"src/x.py": "bob"})


class TestHintsThatRun(unittest.TestCase):
    def test_lapsed_hint_uses_the_spelling_this_folder_can_claim(self) -> None:
        here = os.getcwd()
        rec = {"labels": {"/real/elsewhere/n.md": os.path.join(here, "linked", "n.md")}}
        self.assertEqual(_typed_here(rec, "/real/elsewhere/n.md"), os.path.join("linked", "n.md"))  # a full path typed under here is claimed by its short form
        self.assertEqual(_typed_here({}, "/real/elsewhere/n.md"), "/real/elsewhere/n.md")  # no way to do better than the path itself
        self.assertEqual(_typed_here({"labels": {"a.py": "docs/a.py"}}, "a.py"), "docs/a.py")
        here = os.getcwd()
        self.assertEqual(_typed_here({"root": os.path.dirname(here)}, os.path.join(os.path.basename(here), "x.py")), "x.py")  # a scope is from the repo root, the hint from this subfolder
        self.assertEqual(_typed_here({"root": here}, "src/x.py"), os.path.join("src", "x.py"))
        self.assertEqual(_typed_here({"root": here, "labels": {"x.py": os.path.join("..", os.path.basename(here), "x.py")}}, "x.py"), "x.py")  # typed from the parent folder, run from the repo

    def test_note_with_a_path_points_at_put_and_plain_words_at_one_quoted_line(self) -> None:
        from tz.__main__ import build_parser
        from tz.cli.output import note_misuse

        for argv, said in ((["note", "src/a.py", "why"], "tz put <key> why --about src/a.py"), (["note", "fixed", "the", "bug"], "tz note 'fixed the bug'")):
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                self.assertEqual(note_misuse(build_parser(), argv), 2)
            self.assertIn(said, err.getvalue())
        self.assertIsNone(note_misuse(build_parser(), ["note", "one quoted line"]))
        self.assertIsNone(note_misuse(build_parser(), ["note", "x", "--bogus"]))  # argparse names a stray option
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            note_misuse(build_parser(), ["note", "fixed a/b", "too"])
        self.assertIn("tz note 'fixed a/b too'", err.getvalue())  # text with a slash in it is still text
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            note_misuse(build_parser(), ["note", "src/a.py", "why", "--task", "t9"])
        self.assertIn("tz put <key> why --about src/a.py", err.getvalue())  # the value of --task is not text


class TestSkillRow(unittest.TestCase):
    def test_a_copy_that_differs_from_the_shipped_skill_is_named_and_a_matching_or_absent_one_is_quiet(self) -> None:
        from tz.cli.output import skill_row

        shipped = os.path.realpath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "skills", "tz", "SKILL.md"))
        with tempfile.TemporaryDirectory() as root:
            self.assertIsNone(skill_row(root))  # no copy, nothing to say
            os.makedirs(os.path.join(root, ".claude", "skills", "tz"))
            copy = os.path.join(root, ".claude", "skills", "tz", "SKILL.md")
            shutil.copy(shipped, copy)
            self.assertTrue(skill_row(root).startswith("ok"))
            with open(copy, "a", encoding="utf-8") as f:
                f.write("older line\n")
            row = skill_row(root)
            self.assertTrue(row.startswith("behind") and f"cp {shlex.quote(shipped)}" in row)


class TestAskKey(unittest.TestCase):
    def test_each_ask_gets_its_own_key_naming_the_asker(self) -> None:
        self.assertEqual(ask_key("bob", "alice", []), "ask/bob/alice-1")
        self.assertEqual(ask_key("bob", "alice", ["ask/bob/alice-1", "ask/bob/alice-9", "ask/bob/alice-x"]), "ask/bob/alice-10")
        self.assertEqual(ask_key("src/a.py", "carol", ["ask/bob/carol-3"]), "ask/src-a.py/carol-1")
        self.assertEqual(ask_key("ask/mine", "carol", []), "ask/mine")


class TestReachNote(unittest.TestCase):
    ROWS = [{"name": "lead", "role": "local", "seat": "s1", "phase": "gone"}, {"name": "mac", "role": "local", "seat": "s2", "phase": "idle"}, {"name": "me", "role": "local", "seat": "s3", "phase": "idle"}]

    def test_gone_seat_keeps_its_id_and_still_warns(self) -> None:
        note = reach_note("lead", "me", self.ROWS, {"lead": 0.0, "mac": 990.0, "me": 1000.0}, 1000.0) or ""
        self.assertIn("lead is idle (last active 16m ago, its connection is gone)", note)
        self.assertIn("Active now: mac.", note)

    def test_idle_seat_warns_and_active_seat_does_not(self) -> None:
        self.assertIn("mac is idle (last active 1h ago)", reach_note("mac", "me", self.ROWS, {"mac": 0.0}, 3600.0) or "")
        self.assertIsNone(reach_note("mac", "me", self.ROWS, {"mac": 3590.0}, 3600.0))
        for seat in ("mac", "bob"):  # idle, or never joined: mail starts its next turn
            self.assertIsNone(reach_note(seat, "me", self.ROWS, {"mac": 0.0}, 3600.0, waiting={seat}))
        self.assertIn("No other agent is active now.", reach_note("mac", "me", self.ROWS, {"me": 3600.0}, 3600.0) or "")

    def test_unknown_name_role_coach_and_seat_id(self) -> None:
        self.assertIn("no agent is named bob", reach_note("bob", "me", self.ROWS, {}, 0.0) or "")
        for target in ("local", "coach", "s2"):
            self.assertIsNone(reach_note(target, "me", self.ROWS, {}, 0.0))

    def test_a_seat_that_finished_is_said_to_be_finished(self) -> None:
        note = reach_note("mac", "me", self.ROWS, {"mac": 3590.0}, 3600.0, finished=15.0) or ""  # active seconds ago, and done
        self.assertIn("mac ran tz done 15s ago and holds nothing", note)
        self.assertIsNone(reach_note("mac", "me", self.ROWS, {"mac": 3590.0}, 3600.0, finished=600.0))  # calls since: at work on something else
        self.assertIsNone(reach_note("mac", "me", self.ROWS, {"mac": 3590.0}, 3600.0, finished=15.0, waiting={"mac"}))

    def test_row_idle_wins_over_the_log(self) -> None:  # a seat that only reads mail writes no claim, but its calls count
        rows = [dict(r, idle=5.0) for r in self.ROWS]
        self.assertIsNone(reach_note("mac", "me", rows, {}, 3600.0))
        self.assertIn("Active now: mac.", reach_note("lead", "me", rows, {}, 3600.0) or "")


class TestRepoFleet(WorldTest):
    def _commit_repo(self, path: str) -> None:
        os.makedirs(path, exist_ok=True)
        _git(path, "init", "-q")
        _git(path, "config", "user.email", "t@example.com")
        _git(path, "config", "user.name", "t")
        with open(os.path.join(path, "a.txt"), "w", encoding="utf-8") as handle:
            handle.write("a\n")
        _git(path, "add", "a.txt")
        _git(path, "commit", "-qm", "init")

    def test_worktrees_share_one_world_and_overrides_win(self) -> None:
        os.environ.pop("TZ_FLEET", None)
        main = os.path.join(self.tmp, "main")
        other = os.path.join(self.tmp, "other")
        linked = os.path.join(self.tmp, "linked")
        self._commit_repo(main)
        self._commit_repo(other)
        _git(main, "worktree", "add", "-q", linked, "HEAD")
        left, right = resolve_repo_fleet(main), resolve_repo_fleet(linked)
        self.assertEqual(left[0], right[0])
        self.assertTrue(left[0].startswith("repo-"))
        self.assertEqual(os.path.realpath(left[1]), os.path.realpath(right[1]))
        self.assertNotEqual(left[0], resolve_repo_fleet(other)[0])
        self.assertEqual(resolve_repo_fleet(main, fleet="explicit")[0], "explicit")
        os.environ["TZ_FLEET"] = "fromenv"
        self.assertEqual(resolve_repo_fleet(main)[0], "fromenv")
        loose = os.path.join(self.tmp, "loose")
        os.makedirs(loose)
        os.environ.pop("TZ_FLEET", None)
        self.assertTrue(resolve_repo_fleet(loose)[0].startswith("dir-"))

    def test_git_init_right_after_tz_init_keeps_the_fleet(self) -> None:
        # The hooks name the folder's fleet. A second fleet after `git init` hid the person's direction from every agent.
        # "no record" is a folder set up by 2.6.6, which did not write down whose fleet it is
        for case in ("right away", "no record", "no daemon"):
            with self.subTest(case):
                app, home, run = self._new_app(case)
                run("ann", "tz", "init", *(["--no-daemon"] if case == "no daemon" else []))
                (fleet,) = os.listdir(home)
                self._track(fleet, home)
                if case == "no record":
                    os.unlink(os.path.join(home, fleet, "repo-owner"))
                run("ann", "git", "init", "-q", ".")
                run("ann", "tz", "steer", "keep the cookie name")
                self.assertEqual([name for name in os.listdir(home) if name.startswith(("repo-", "dir-"))], [fleet])
                self.assertIn("keep the cookie name", run("ann", "tz", "hook", "--fleet", fleet, stdin=self._start(app)))

    def test_git_init_in_a_folder_in_use_keeps_its_records(self) -> None:
        app, home, run = self._new_app("in use")
        run("ann", "tz", "init")
        (fleet,) = os.listdir(home)
        self._track(fleet, home)
        run("ann", "tz", "put", "contract/api", "returns 201")
        run("ann", "tz", "claim", "app.py", "first draft")
        run("ann", "git", "init", "-q", ".")
        self.assertIn("ann is editing app.py", run("bob", "tz", "claim", "app.py", "rename", code=3))
        self.assertIn("names: ann (holds app.py)", run("bob", "tz", "done", "renamed app.py"))
        self.assertIn("returns 201", run("ann", "tz", "get", "contract/api"))
        moved, copy = (os.path.join(self.tmp, name) for name in ("moved app", "copy"))
        os.rename(app, moved)
        self.assertIn("returns 201", run("ann", "tz", "get", "contract/api", cwd=moved))
        self.assertEqual(fleet_owner(fleet, home)[1], os.path.join(os.path.realpath(moved), ".git"))  # or the cleanup of dead fleets would take it
        shutil.copytree(moved, copy)
        os.environ["TZ_HOME"] = home
        self.assertTrue(resolve_repo_fleet(copy)[0].startswith("repo-"))

    def _new_app(self, name: str) -> tuple[str, str, Callable[..., str]]:
        app, home = os.path.join(self.tmp, name, "new app"), os.path.join(self.tmp, name, "h")
        os.makedirs(app)
        os.makedirs(home)

        def run(agent: str, *args: str, cwd: str = app, stdin: str = "", code: int = 0) -> str:
            env = {**self._env(home, agent), "TZ_HOME": home}
            argv = [sys.executable, "-m", *args] if args[0] == "tz" else args
            done = subprocess.run(argv, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=30)
            self.assertEqual(done.returncode, code, done.stdout + done.stderr)
            return done.stdout + done.stderr

        return app, home, run

    @staticmethod
    def _start(cwd: str) -> str:
        return json.dumps({"session_id": "s1", "hook_event_name": "SessionStart", "source": "startup", "cwd": cwd})

    @unittest.skipIf(os.name == "nt", "fake git is a shell script")
    def test_slow_git_keeps_both_seats_in_one_fleet(self) -> None:
        # macOS CI, 12 Dec: seat a's first git call outran the 2s timeout, a joined
        # dir-<sha> while b joined repo-<sha>, and b claimed app.py with no overlap.
        repo, home, bin_dir = (os.path.join(self.tmp, p) for p in ("repo", "home", "slowbin"))
        self._commit_repo(repo)
        os.makedirs(home)
        os.makedirs(bin_dir)
        real_git = shutil.which("git")
        assert real_git
        slow = os.path.join(bin_dir, "git")
        with open(slow, "w", encoding="utf-8") as handle:
            handle.write(f'#!/bin/sh\ncase "$*" in *git-common-dir*) sleep 3;; esac\nexec {shlex.quote(real_git)} "$@"\n')
        os.chmod(slow, 0o755)
        fleet = resolve_repo_fleet(repo)[0]
        self._track(fleet, home)

        def tz(agent: str, path: str, *args: str) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, agent), "TZ_HOME": home, "PATH": path}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

        plain_path = os.environ.get("PATH", "")
        first = tz("a", bin_dir + os.pathsep + plain_path, "claim", "a.txt", "seat a edits")
        self.assertEqual(first.returncode, 0, first.stdout + first.stderr)
        second = tz("b", plain_path, "claim", "a.txt", "seat b edits")
        self.assertEqual(second.returncode, 3, second.stdout + second.stderr)
        self.assertIn("a is editing a.txt", second.stdout + second.stderr)
        self.assertEqual(sorted(n for n in os.listdir(home) if n.startswith(("repo-", "dir-"))), [fleet])


class TestWaitOnFreeFile(WorldTest):
    def test_wait_returns_at_once_when_the_holder_already_let_go(self) -> None:
        repo, home = os.path.join(self.tmp, "repo"), os.path.join(self.tmp, "home")
        TestRepoFleet._commit_repo(self, repo)  # type: ignore[arg-type]
        os.makedirs(home)

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            env = {**self._env(home, agent), "TZ_HOME": home}
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.assertEqual(tz("alice", "claim", "a.txt", "first").returncode, 0)
        self._track(resolve_repo_fleet(repo)[0], home)
        self.assertEqual(tz("bob", "claim", "a.txt", "second").returncode, 3)
        held = tz("bob", "wait", "a.txt", "--timeout", "0.3")  # alice still holds it: a miss
        self.assertEqual(held.returncode, 1, held.stdout + held.stderr)
        self.assertEqual(tz("alice", "done", "a.txt").returncode, 0)
        began = time.monotonic()
        free = tz("bob", "wait", "a.txt", "--timeout", "8")  # bob's own shared claim must not keep him waiting
        self.assertEqual(free.returncode, 0, free.stdout + free.stderr)
        self.assertIn("ok wait a.txt is free", free.stdout)
        self.assertLess(time.monotonic() - began, 4)
        self.assertEqual(tz("bob", "claim", "a.txt", "second").returncode, 0)


class TestDamagedLog(WorldTest):
    """A damaged line in the middle of the log must not silently hide the records after it."""

    def test_damaged_middle_line_is_refused_and_a_backup_restores(self) -> None:
        home = os.path.join(self.tmp, "my state in a folder with a long name, so the message is longer than most")
        os.makedirs(home)
        self._track("dl", home)
        at = ("-f", "dl", "--home", home)
        for n in range(3):
            self.assertEqual(self._tz(home, "put", f"k/{n}", f"value{n}", *at).returncode, 0)
        self._tz(home, "stop", *at)
        log = os.path.join(home, "dl", "log.jsonl")
        with open(log, "ab") as fh:
            fh.write(b'{"v":2,"seq":')  # a torn last line is normal after a crash
        self.assertEqual(self._tz(home, "get", "k/2", *at).returncode, 0)
        self._tz(home, "stop", *at)

        with open(log, "rb") as fh:
            lines = fh.read().split(b"\n")
        lines[2] = b"NOT A RECORD"
        with open(log, "wb") as fh:
            fh.write(b"\n".join(lines))
        size = os.path.getsize(log)
        got = self._tz(home, "get", "k/2", *at)
        self.assertNotEqual(got.returncode, 0)
        self.assertIn("damaged near line 3", got.stderr)
        self.assertIn("backups", got.stderr)
        self.assertEqual(os.path.getsize(log), size)  # nothing was written on top
        doctor = self._tz(home, "doctor", *at).stdout
        self.assertIn("damaged near line 3", doctor)

        self.assertIn("Copy it over: cp ", got.stderr)
        subprocess.run(["sh", "-c", got.stderr.rpartition("Copy it over: ")[2].rpartition(").")[0]], check=True)  # as printed, in a folder with a space
        back = self._tz(home, "get", "k/2", *at)
        self.assertEqual((back.returncode, "value2" in back.stdout), (0, True), back.stderr)


class TestProgramFleetRestart(WorldTest):
    """A fleet started from a program file starts again on the next call, from that file."""

    def test_stopped_program_fleet_comes_back(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        prog = os.path.join(self.tmp, "prog.py")
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write('from tz import StandingRules\nNAME = "pf"\nFLEET = {"admins": ["lead"], "boards": {"runner": []}, "rules": StandingRules()}\nTASKS = []\n')
        self._track("pf", home)
        at = ("-f", "pf", "--home", home)
        self.assertEqual(self._tz(home, "up", prog, "--daemon", "--home", home).returncode, 0)
        self.assertEqual(self._tz(home, "put", "k/one", "hello", *at).returncode, 0)
        stop = self._tz(home, "stop", *at)
        self.assertEqual((stop.returncode, "stopped the daemon of fleet pf" in stop.stderr), (0, True), stop.stderr)
        self.assertIn("has no running daemon", self._tz(home, "stop", *at).stderr)  # a second stop says so, it is not silent
        self.assertIn(f"starts it from {prog}", self._tz(home, "doctor", *at).stdout)
        back = self._tz(home, "get", "k/one", *at)  # the auto stand would refuse this log: boards and rights differ
        self.assertEqual((back.returncode, "hello" in back.stdout), (0, True), back.stderr)

        self._tz(home, "stop", *at)
        os.rename(os.path.join(home, "pf", "program"), os.path.join(self.tmp, "record"))  # a fleet from before the record
        old = self._tz(home, "get", "k/one", *at)
        self.assertNotEqual(old.returncode, 0)
        self.assertIn("tz up <its program.py> --daemon", old.stderr)
        self.assertNotIn("refusing to reopen", old.stderr)
        os.rename(os.path.join(self.tmp, "record"), os.path.join(home, "pf", "program"))
        with open(prog, "a", encoding="utf-8") as fh:
            fh.write('NAME = "other"\n')  # the file now names another fleet: do not start that one
        self._track("other", home)
        renamed = self._tz(home, "get", "k/one", *at)
        self.assertNotEqual(renamed.returncode, 0)
        self.assertIn("is not the one it was last started from", renamed.stderr)  # refused before it runs, so its name is not read
        self.assertFalse(stand_status("other", home=home)["running"])
        os.rename(prog, prog + ".moved")
        gone = self._tz(home, "get", "k/one", *at)
        self.assertNotEqual(gone.returncode, 0)
        self.assertIn(f"program file {prog} is gone", gone.stderr)

    def test_doctor_asks_for_a_restart_only_when_code_the_daemon_loaded_changed(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        src = os.path.join(self.tmp, "src")  # a copy, so the test can change source files
        shutil.copytree(os.path.join(SRC, "tz"), os.path.join(src, "tz"), ignore=shutil.ignore_patterns("__pycache__"))
        prog = os.path.join(self.tmp, "prog.py")
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write('from tz import StandingRules\nNAME = "pf"\nFLEET = {"admins": ["lead"], "boards": {"runner": []}, "rules": StandingRules()}\nTASKS = []\n')
        self._track("pf", home)
        env = {**self._env(home), "PYTHONPATH": src}

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args, "--home", home], cwd=home, env=env, capture_output=True, text=True, timeout=20)

        self.assertEqual(tz("up", prog, "--daemon").returncode, 0)
        self.assertEqual(tz("put", "k/one", "hello", "-f", "pf").returncode, 0)
        later = time.time() + 5
        for name in ("cli/verbs.py", "ui/fold.py"):  # the daemon never loaded these: a change to them is not its code
            os.utime(os.path.join(src, "tz", name), (later, later))
        self.assertNotIn("runs older code", tz("doctor", "-f", "pf").stdout)
        os.utime(os.path.join(src, "tz", "daemon", "lifecycle.py"), (later, later))
        older = next(line for line in tz("doctor", "-f", "pf").stdout.split("\n") if "runs older code" in line)
        stop_it, start_it = older.split("Restart it: ")[1].split(", then ")
        for printed in (stop_it, start_it):  # the two commands doctor prints run as printed, with tz on PATH or not
            ran = subprocess.run(f"{printed} --home {shlex.quote(home)}", shell=True, cwd=home, env=env, capture_output=True, text=True, timeout=20)
            self.assertEqual(ran.returncode, 0, f"{printed}: {ran.stderr}")
        self.assertNotIn("runs older code", tz("doctor", "-f", "pf").stdout)
        tz("stop", "-f", "pf")


class TestPutOnAnotherSeatsKey(WorldTest):
    def test_the_refusal_names_the_writer_and_its_two_ways_out_work(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        prog = os.path.join(self.tmp, "prog.py")
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write('from tz import StandingRules\nNAME = "pf"\nFLEET = {"admins": ["lead"], "boards": {"runner": []}, "rules": StandingRules()}\nTASKS = []\n')
        self._track("pf", home)
        at = ("-f", "pf", "--home", home)
        self.assertEqual(self._tz(home, "up", prog, "--daemon", "--home", home).returncode, 0)
        self.assertEqual(self._tz(home, "put", "handback/x", "ann's", *at, agent="ann").returncode, 0)
        no = self._tz(home, "put", "handback/x", "bob's", *at, agent="bob")
        self.assertEqual(no.returncode, 2)
        self.assertIn("handback/x was written by ann. Only ann, or a seat that may steer, can replace it. Try: tz put handback/x-2 ... for a record of your own, or tz ask ann 'please update handback/x'", no.stderr)
        self.assertEqual(self._tz(home, "put", "handback/x-2", "bob's", *at, agent="bob").returncode, 0)
        self.assertEqual(self._tz(home, "ask", "ann", "please update handback/x", *at, agent="bob").returncode, 0)
        self.assertEqual(self._tz(home, "put", "handback/x", "ann again", *at, agent="ann").returncode, 0)  # the writer still can
        self._tz(home, "stop", *at)


class TestPathAsk(WorldTest):
    def test_a_path_ask_is_answered_by_mail_and_closed_by_its_asker_as_printed(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        prog = os.path.join(self.tmp, "prog.py")
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write('from tz import StandingRules\nNAME = "pf"\nFLEET = {"admins": ["lead"], "boards": {"runner": []}, "rules": StandingRules()}\nTASKS = []\n')
        self._track("pf", home)
        at = ("-f", "pf", "--home", home)
        self.assertEqual(self._tz(home, "up", prog, "--daemon", "--home", home).returncode, 0)
        asked = self._tz(home, "ask", "src/app.py", "is the port 8080?", *at, agent="ann")
        self.assertEqual(asked.returncode, 0, asked.stderr)
        key = "ask/src-app.py/ann-1"
        self.assertIn(f"next: tz recv --wait 60 (the answer comes as mail), then close the ask: tz done {key}", asked.stderr)
        no = self._tz(home, "done", key, *at, agent="bob")  # a peer that is no captain cannot close it, and is told who can
        self.assertEqual(no.returncode, 2)
        self.assertIn(f"tz done: {key} was written by ann. Only ann, or a seat that may steer, can close it. Try: tz ask ann 'please close {key}'", no.stderr)
        sent = self._tz(home, "send", "ann", "yes, 8080", *at, agent="bob")  # one ok line, not the daemon's raw reply
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertRegex(sent.stdout, r"\Aok send tz://\S+/msg/m\d+(\. \d+ unread: tz recv)?\n\Z")
        self.assertIn("yes, 8080", self._tz(home, "recv", "--wait", "5", *at, agent="ann").stdout)
        done = self._tz(home, "done", key, *at, agent="ann")
        self.assertEqual((done.returncode, done.stdout.strip()), (0, f"ok done {key} closed"))
        self._tz(home, "stop", *at)


class TestReplyClosesOneAsk(WorldTest):
    def test_a_reply_closes_the_record_of_the_ask_it_answers_and_no_other(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        self._track("pf", home)
        at = ("-f", "pf", "--home", home)
        for q in ("which port?", "which db?"):
            self.assertEqual(self._tz(home, "ask", "bob", q, *at, agent="alice").returncode, 0)
        self.assertEqual(self._tz(home, "send", "alice", "5432", *at, agent="bob").returncode, 2)  # to which one?
        sent = self._tz(home, "send", "alice", "5432", "--re", "ask/bob/alice-2", *at, agent="bob")
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertEqual([ln for ln in sent.stderr.splitlines() if ln.startswith("closed ")], ["closed ask/bob/alice-2"])
        left = [json.loads(ln) for ln in self._tz(home, "find", "--key", "ask/bob/", "--jsonl", *at, agent="alice").stdout.splitlines()]
        self.assertEqual([r["key"] for r in left if r["status"] == "active"], ["ask/bob/alice-1"])
        self._tz(home, "stop", *at)


class TestMailToAGoneSeat(WorldTest):
    def test_send_says_the_seat_is_gone_not_that_no_agent_has_that_name(self) -> None:
        import socket

        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        prog = os.path.join(self.tmp, "prog.py")
        with open(prog, "w", encoding="utf-8") as fh:
            fh.write('from tz import StandingRules\nNAME = "pf"\nFLEET = {"admins": ["lead"], "boards": {"runner": []}, "rules": StandingRules()}\nTASKS = []\n')
        self._track("pf", home)
        at = ("-f", "pf", "--home", home)
        self.assertEqual(self._tz(home, "up", prog, "--daemon", "--home", home).returncode, 0)
        self.assertEqual(self._tz(home, "put", "k/a", "hi", *at, agent="ann").returncode, 0)
        with open(os.path.join(home, "seat-ann.json"), encoding="utf-8") as fh:
            ticket = json.load(fh)["ticket"]
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:  # a session of ann's that ends: its seat is gone
            conn.settimeout(10)
            conn.connect(stand_status("pf", home=home)["socket"])
            conn.sendall((json.dumps({"tz": 2, "ticket": ticket}) + "\n").encode())
            self.assertIn(b'"ok":true', conn.recv(4096))
        sent = None
        for _ in range(50):  # the daemon marks the seat gone a moment after the socket closes
            sent = self._tz(home, "send", "ann", "are you there", *at, agent="bob")
            if "connection is gone" in sent.stderr:
                break
            time.sleep(0.1)
        self.assertEqual(sent.returncode, 0, sent.stderr)
        self.assertIn("ann is idle", sent.stderr)
        self.assertIn("its connection is gone", sent.stderr)
        self.assertNotIn("no agent is named ann", sent.stderr)
        self._tz(home, "stop", *at)


class TestOneSeatTwoCalls(WorldTest):
    def test_a_second_call_from_one_seat_does_not_cut_the_first(self) -> None:
        import socket

        home = os.path.join(self.tmp, "h")
        os.makedirs(home)
        self._track("sr", home)
        at = ("-f", "sr", "--home", home)
        self.assertEqual(self._tz(home, "put", "k/one", "hello", *at).returncode, 0)
        with open(os.path.join(home, "seat-solo.json"), encoding="utf-8") as fh:
            seat = json.load(fh)
        first = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)  # a call from this seat that is still open
        self.addCleanup(first.close)
        first.settimeout(10)
        first.connect(stand_status("sr", home=home)["socket"])
        lines = first.makefile("r", encoding="utf-8")
        self.addCleanup(lines.close)
        first.sendall((json.dumps({"tz": 2, "ticket": seat["ticket"], "seat": seat["seat"]}) + "\n").encode())
        self.assertTrue(json.loads(lines.readline())["ok"])
        self.assertEqual(self._tz(home, "put", "k/two", "there", *at).returncode, 0)  # a hook in the background, same seat
        try:
            first.sendall((json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "tasks", "arguments": {}}}) + "\n").encode())
            reply = lines.readline()
        except OSError as err:
            reply = f"cut: {err}"
        self.assertIn('"result"', reply, "the second call closed the first one")


class TestDay0AndChaos(WorldTest):
    def test_day0_flow_snapshot_wait_and_done(self) -> None:
        home = os.path.join(self.tmp, "h")
        work = os.path.join(self.tmp, "work")
        os.makedirs(os.path.join(work, "src"), exist_ok=True)
        with open(os.path.join(work, "src", "api.py"), "w", encoding="utf-8") as handle:
            handle.write("api\n")
        self._track("day0", home)
        env = self._env(home)

        def tz(*args: str, timeout: float = 20) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "tz", *args, "--fleet", "day0", "--home", home],
                cwd=work,
                env=env,
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=timeout,
            )

        up = tz("up")
        self.assertEqual(up.returncode, 0, up.stderr)
        self.assertTrue(stand_status("day0", home=home)["running"])
        log = os.path.join(home, "day0", "log.jsonl")
        with open(log, encoding="utf-8") as handle:
            self.assertIn('"score":true', handle.read().replace(" ", ""))

        claimed = tz("claim", "src/api.py", "ship api")
        self.assertEqual(claimed.returncode, 0, claimed.stderr)
        self.assertIn("ok claim src/api.py", claimed.stdout)
        put = tz("put", "contract/api", "ship the api")
        self.assertEqual(put.returncode, 0, put.stderr)
        self.assertIn("ok put contract/api", put.stdout)
        rule = tz("put", "rule/frozen", "edit v2 only")
        self.assertEqual(rule.returncode, 0, rule.stderr)
        got = tz("get", "contract/")
        self.assertEqual(got.returncode, 0, got.stderr)
        self.assertIn("ship the api", got.stdout)
        self.assertEqual(tz("put", "frontier/sub2", "split the parser").returncode, 0)
        self.assertEqual(tz("put", "dead-end/cache", "cache does not hold").returncode, 0)
        stale = tz("put", "contract/api", "too old", "--if-seq", "0")
        self.assertNotEqual(stale.returncode, 0)
        self.assertRegex(stale.stderr, r"was written at seq (\d+), after your --if-seq 0\. Try: tz read tz://\S+, then tz put contract/api \.\.\. --if-seq \1")

        joins = subprocess.run([sys.executable, "-m", "tz", "recv", "--fleet", "day0", "--home", home], cwd=work, env={**env, "TZ_AGENT": "bob", "TZ_SEAT_FILE": os.path.join(self.tmp, "bob.json")}, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertIn(joins.returncode, (0, 1), joins.stderr)  # an empty inbox. Bob is a seat now, so he can be told
        # mail spends no wake slot: after 60 wake sends, --notify still goes and says nothing else
        self.assertIn("told bob\n", tz("put", "finding/first", "seen", "--notify", "bob").stdout)
        empty = tz("put", "finding/first", "")  # clearing a record is tz done, and the refusal says so
        self.assertIn("To close finding/first instead. Try: tz done finding/first", empty.stderr)
        self.assertIn("ok done finding/first closed", tz("done", "finding/first").stdout)
        both = tz("put", "finding/both", "seen", "--notify", "bob,ada")  # a comma list, as briefs write it. No seat is called ada
        self.assertEqual((both.stdout.count("told bob\n"), both.stdout.count("told ada\n"), "no agent is named ada" in both.stderr), (1, 0, True), both.stderr)
        spend = f"from tz.cli.verbs import _rpc\nfor i in range(60): _rpc('day0', {home!r}, [('send', {{'to': 'bob', 'body': f'wake {{i}}', 'wake': True}})])"
        spent = subprocess.run([sys.executable, "-c", spend], cwd=work, env=env, capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(spent.returncode, 0, spent.stderr)
        late = tz("put", "finding/late", "seen", "--notify", "bob")
        self.assertEqual(late.returncode, 0, late.stderr)
        self.assertEqual((late.stdout.count("told bob\n"), "no wake" in late.stdout), (1, False), late.stdout)

        snap = tz("world", "--json")
        self.assertEqual(snap.returncode, 0, snap.stderr)
        text = snap.stdout.strip()
        self.assertLess(token_count(text), 150, text)
        data = json.loads(text)
        self.assertEqual(data["fleet"], "day0")
        self.assertGreater(data["seq"], 0)
        self.assertIn("solo", data["active_seats"])
        self.assertTrue(any("src/api.py" in item for item in data["hot_files"]))
        self.assertIn("rule/frozen", data["rules"])
        self.assertTrue(any(row.startswith("contract/api solo ") for row in data["contracts"]), data)
        self.assertTrue(any(row.startswith("frontier/sub2 solo ") for row in data["frontiers"]), data)
        self.assertIn("dead-end/cache", data["dead_ends"])

        bare = subprocess.run([sys.executable, "-m", "tz"], cwd=work, env={**env, "TZ_FLEET": "day0", "TZ_HOME": home}, capture_output=True, text=True, encoding="utf-8", timeout=15)
        self.assertEqual(bare.returncode, 0, bare.stderr)
        self.assertLess(token_count(bare.stdout.strip()), 150)
        self.assertIn("contract/api", bare.stdout)

        box: dict[str, subprocess.CompletedProcess[str]] = {}

        def waiter() -> None:
            box["wait"] = tz("wait", "contract/api", "--timeout", "8")

        thread = threading.Thread(target=waiter)
        thread.start()
        time.sleep(0.6)
        revised = tz("put", "contract/api", "ship the api v2")
        self.assertEqual(revised.returncode, 0, revised.stderr)
        thread.join(12)
        self.assertEqual(box["wait"].returncode, 0, box["wait"].stderr)
        self.assertIn("ok wait", box["wait"].stdout)

        done = tz("done", "shipped")
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("released=", done.stdout)
        live = [rec for rec in LeaseStore("day0", home=home).reap()["leases"].values() if rec.get("status") == "live" and rec.get("seat") == "solo"]
        self.assertEqual(live, [])
        closed = tz("get", "done/solo")
        self.assertIn("shipped", closed.stdout)

    def test_sigkill_respawn_torn_log_and_dead_pid_lease(self) -> None:
        home = os.path.join(self.tmp, "h")
        work = os.path.join(self.tmp, "work")
        os.makedirs(work, exist_ok=True)
        self._track("chaos", home)
        env = self._env(home)

        def tz(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "tz", *args, "--fleet", "chaos", "--home", home],
                cwd=work,
                env=env,
                capture_output=True,
                text=True, encoding="utf-8",
                timeout=20,
            )

        first = tz("put", "contract/keep", "alpha-survives")
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(tz("put", "frontier/note", "still-here").returncode, 0)
        status = stand_status("chaos", home=home)
        self.assertTrue(status["running"])
        os.kill(int(status["pid"]), signal.SIGKILL)
        for _ in range(100):
            if not stand_status("chaos", home=home)["running"]:
                break
            time.sleep(0.02)
        else:
            self.fail("daemon still held the lock after SIGKILL")
        try:
            os.waitpid(int(status["pid"]), os.WNOHANG)
        except ChildProcessError:
            pass
        with open(os.path.join(home, "chaos", "log.jsonl"), "ab") as handle:
            handle.write(b'{"v":2,"seq":999,"torn')
        kept = tz("get", "contract/keep")
        self.assertEqual(kept.returncode, 0, kept.stderr)
        self.assertIn("alpha-survives", kept.stdout)
        note = tz("get", "frontier/note")
        self.assertIn("still-here", note.stdout)
        nxt = tz("put", "contract/next", "beta")
        self.assertEqual(nxt.returncode, 0, nxt.stderr)
        self.assertIn("beta", tz("get", "contract/next").stdout)

        code = (
            "import os, sys, time\n"
            "from tz.daemon.leases import LeaseStore\n"
            "LeaseStore(sys.argv[1], home=sys.argv[2]).acquire('child', os.getpid(), ['src/held.py'], 'editing', os.getcwd())\n"
            "time.sleep(30)\n"
        )
        child = subprocess.Popen([sys.executable, "-c", code, "chaos", home], cwd=work, env=env)
        store = LeaseStore("chaos", home=home)
        for _ in range(50):
            found = [rec for rec in store.reap()["leases"].values() if rec.get("seat") == "child" and rec.get("status") != "stale"]
            if found:
                break
            time.sleep(0.05)
        else:
            child.kill()
            child.wait(timeout=5)
            self.fail("child never acquired a lease")
        os.kill(child.pid, signal.SIGKILL)
        child.wait(timeout=5)
        reaped = store.reap()
        stale = next(rec for rec in reaped["leases"].values() if rec.get("seat") == "child")
        self.assertEqual(stale["status"], "stale")
        self.assertEqual(stale["intent"], "editing")
        again = tz("claim", "src/held.py", "take over")
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertNotIn("child is editing", again.stdout)
        live_child = [rec for rec in store.reap()["leases"].values() if rec.get("seat") == "child" and rec.get("status") == "live"]
        self.assertEqual(live_child, [])

    def test_hash_drift_and_post_hook_refreshes_sha(self) -> None:
        home = os.path.join(self.tmp, "h")
        repo = os.path.join(self.tmp, "repo")
        path = os.path.join(repo, "src", "a.py")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("one\n")
        os.makedirs(os.path.join(home, "hk"), exist_ok=True)
        store = LeaseStore("hk", home=home)
        first = store.acquire("alpha", os.getpid(), ["src/a.py"], "first", repo)
        self.assertEqual(first["overlaps"], [])
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("two\n")
        second = store.acquire("beta", os.getpid(), ["src/a.py"], "second", repo)
        self.assertTrue(any(item.get("seat") == "alpha" and "src/a.py" in item.get("paths", []) for item in second["overlaps"]))
        self.assertTrue(any(item.get("kind") == "drift" and item.get("path") == "src/a.py" for item in second["overlaps"]))
        digest = hashlib.sha256(b"two\n").hexdigest()
        pre = json.dumps({"hook_event_name": "PreToolUse", "session_id": "s1", "cwd": repo, "tool_name": "Edit", "tool_input": {"file_path": path}})
        with patch.dict(os.environ, {"TZ_HOOK_LEASES": "1"}):  # the hook refreshes a lease only when asked to take one
            self.assertEqual(run_hook("hk", home=home, repo=repo, stdin=io.StringIO(pre), stream=io.StringIO()), 0)
            with open(path, "w", encoding="utf-8") as handle:
                handle.write("three\n")
        post = json.dumps({"hook_event_name": "PostToolUse", "session_id": "s1", "cwd": repo, "tool_name": "Edit", "tool_input": {"file_path": path}})
        out = io.StringIO()
        with patch.dict(os.environ, {"TZ_HOOK_LEASES": "1"}):
            self.assertEqual(run_hook("hk", home=home, repo=repo, stdin=io.StringIO(post), stream=out), 0)
        self.assertEqual(out.getvalue(), "")
        fresh = hashlib.sha256(b"three\n").hexdigest()
        hashes = []
        for rec in store.reap()["leases"].values():
            if rec.get("status") == "live":
                hashes.extend(rec.get("file_hashes", {}).values())
        self.assertIn(fresh, hashes)
        self.assertNotEqual(digest, fresh)


class TestHookWall(WorldTest):
    def test_concurrent_corrupt_and_unwritable_hooks_exit_zero(self) -> None:
        home = os.path.join(self.tmp, "h")
        repo = os.path.join(self.tmp, "repo")
        os.makedirs(os.path.join(home, "wall"), exist_ok=True)
        os.makedirs(repo, exist_ok=True)
        blocked = os.path.join(self.tmp, "nowrite")
        os.makedirs(blocked)
        os.chmod(blocked, 0)
        file_home = os.path.join(self.tmp, "not-a-dir")
        with open(file_home, "w", encoding="utf-8") as handle:
            handle.write("x")
        script = (
            "import io, sys\n"
            "from tz.hooks.install import run_hook\n"
            "raw = sys.stdin.read()\n"
            "rc = run_hook(sys.argv[1], home=sys.argv[2], repo=sys.argv[3], stdin=io.StringIO(raw), stream=io.StringIO())\n"
            "raise SystemExit(rc)\n"
        )
        procs: list[subprocess.Popen[str]] = []
        try:
            for i in range(12):
                if i % 3 == 0:
                    payload = "{not-json"
                    hook_home = home
                elif i % 3 == 1:
                    payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": os.path.join(blocked, "x.py")}, "cwd": repo})
                    hook_home = file_home
                else:
                    payload = json.dumps(
                        {
                            "hook_event_name": "PreToolUse" if i % 2 == 0 else "PostToolUse",
                            "session_id": f"wall-{i}",
                            "cwd": repo,
                            "tool_name": "MultiEdit",
                            "tool_input": {"file_path": os.path.join(repo, "src", f"f{i}.py")},
                        }
                    )
                    hook_home = home
                proc = subprocess.Popen(
                    [sys.executable, "-c", script, "wall", hook_home, repo],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True, encoding="utf-8",
                    env={**os.environ, "PYTHONPATH": SRC},
                )
                assert proc.stdin is not None
                proc.stdin.write(payload)
                proc.stdin.close()
                procs.append(proc)
            codes = []
            for proc in procs:
                err = proc.stderr.read() if proc.stderr is not None else ""
                if proc.stdout is not None:
                    proc.stdout.read()
                proc.wait(timeout=20)
                for pipe in (proc.stdin, proc.stdout, proc.stderr):
                    if pipe is not None and not pipe.closed:
                        pipe.close()
                codes.append(proc.returncode)
                self.assertEqual(proc.returncode, 0, err)
            self.assertEqual(codes, [0] * 12)
        finally:
            for proc in procs:
                if proc.poll() is None:
                    proc.kill()
            os.chmod(blocked, 0o755)

class TestFleetMarkAndRelease(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = os.path.realpath(tempfile.mkdtemp(prefix="tzmark-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        saved = os.environ.pop("TZ_FLEET", None)
        if saved is not None:
            self.addCleanup(os.environ.__setitem__, "TZ_FLEET", saved)

    def _repo(self, name: str) -> str:
        path = os.path.join(self.tmp, name)
        os.makedirs(path)
        subprocess.run(["git", "init", "-q", "."], cwd=path, check=True, capture_output=True)
        return path

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_moved_repo_keeps_its_fleet_and_a_copy_does_not(self) -> None:
        """The name came from the path alone, so a renamed repo got a new, empty fleet."""
        repo = self._repo("a")
        name, common = resolve_repo_fleet(repo)
        mark_fleet(common, name)
        moved = os.path.join(self.tmp, "b")
        os.rename(repo, moved)
        self.assertEqual(resolve_repo_fleet(moved)[0], name)
        copied = os.path.join(self.tmp, "c")
        shutil.copytree(moved, copied)
        self.assertNotEqual(resolve_repo_fleet(copied)[0], name)
        self.assertEqual(resolve_repo_fleet(moved, fleet="tz")[0], "tz")

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_new_repo_at_the_old_path_gets_its_own_fleet(self) -> None:
        """The moved repo keeps the old path's name, so a new repo there must not share it."""
        home = os.path.join(self.tmp, "fleets")
        saved = os.environ.get("TZ_HOME")
        os.environ["TZ_HOME"] = home
        self.addCleanup(lambda: os.environ.__setitem__("TZ_HOME", saved) if saved is not None else os.environ.pop("TZ_HOME", None))
        os.environ.pop("TZ_FLEET_HOME", None)
        repo = self._repo("a")
        name, common = resolve_repo_fleet(repo)
        os.makedirs(os.path.join(home, name))
        mark_fleet(common, name, home)
        os.rename(repo, os.path.join(self.tmp, "b"))
        fresh, fresh_common = resolve_repo_fleet(self._repo("a"))
        self.assertNotEqual(fresh, name)
        mark_fleet(fresh_common, fresh, home)
        self.assertEqual(resolve_repo_fleet(os.path.join(self.tmp, "a"))[0], fresh)
        self.assertEqual(resolve_repo_fleet(os.path.join(self.tmp, "b"))[0], name)

    def test_release_one_path_keeps_the_rest_and_done_clears_stale(self) -> None:
        """Releasing one path dropped every claim, and a finished seat stayed a stale handover."""
        store = LeaseStore("marks", home=self.tmp)
        store.acquire("alice", None, ["src/a.py"], "a", self.tmp, ttl=600)
        store.acquire("alice", None, ["src/b.py"], "b", self.tmp, ttl=1)
        self.assertEqual([(r["paths"], r["ttl"]) for r in store.reap()["leases"].values()], [(["src/a.py"], 600.0), (["src/b.py"], 1.0)])  # one grant per path
        store.release("alice", ["src/a.py"])
        self.assertEqual([r["paths"] for r in store.reap()["leases"].values()], [["src/b.py"]])
        time.sleep(1.1)  # past the 1 s TTL, inside the 24 h keep
        self.assertEqual([r["status"] for r in store.reap()["leases"].values()], ["stale"])
        store.release("alice")
        self.assertEqual(store.reap()["leases"], {})

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_stale_claim_shows_only_while_its_file_is_dirty(self) -> None:
        """A dead seat's claim on a clean file has nothing to hand over. It used to show for a day."""
        repo = self._repo("w")
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *a], cwd=repo, check=True, capture_output=True)
        def write(name: str, text: str) -> None:
            with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
                fh.write(text)

        def go_stale(seat: str, paths: list[str]) -> list[str]:
            store.acquire(seat, None, paths, "edit", repo, ttl=0.1)
            time.sleep(0.15)
            return [s["path"] for s in perception("stale", self.tmp)["stale_handovers"]]

        # The name outside ASCII is checked where the locale can spell it. With LC_ALL=C and PYTHONUTF8=0 Python
        # cannot even create that file, and a claim on such a name is refused there (a known limit).
        utf8 = sys.getfilesystemencoding().lower().replace("-", "") == "utf8"
        accented = ["é.py"] if utf8 else []
        for name in ("a.py", "b.py", *accented):
            write(name, "x = 1\n")
        git("add", "-A")
        git("commit", "-qm", "base")
        write("b.py", "x = 2\n")
        for name in accented:
            write(name, "x = 2\n")
        store = LeaseStore("stale", home=self.tmp)
        self.assertEqual(go_stale("alice", ["a.py", "b.py", *accented]), ["b.py", *accented])
        git("commit", "-qam", "done")
        self.assertEqual(perception("stale", self.tmp)["stale_handovers"], [])
        self.assertEqual(store.reap()["leases"], {})
        write("a.py", "x = 3\n")
        self.assertEqual(go_stale("bob", ["."]), ["."])  # a claim on the whole worktree
        store.release("bob")
        with open(os.path.join(repo, ".git", "index"), "wb") as fh:
            fh.write(b"junk")  # git status now fails: nobody can say, so the handover stays
        self.assertEqual(go_stale("carol", ["b.py"]), ["b.py"])
        self.assertEqual(len(store.reap()["leases"]), 1)

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_dead_fleets_are_listed_and_moved_aside_not_deleted(self) -> None:
        home = os.path.join(self.tmp, "fleets")
        alive_repo = self._repo("alive")
        old = time.time() - 7200
        gone = os.path.join(self.tmp, "gone", ".git")
        for name, owner in (("repo-dead00000000", f"1 {gone}"), ("repo-fresh0000000", f"1 {gone}"), ("repo-nodisk00000", "1 /nonexistent-volume/r/.git"),
                            ("repo-alive0000000", f"{os.stat(alive_repo).st_ino} {alive_repo}"), ("named", "")):
            os.makedirs(os.path.join(home, name))
            if owner:
                with open(os.path.join(home, name, "repo-owner"), "w", encoding="utf-8") as fh:
                    fh.write(owner + "\n")
                if name != "repo-fresh0000000":
                    os.utime(os.path.join(home, name, "repo-owner"), (old, old))
        self.assertEqual([row[0] for row in dead_fleets(home, min_age=3600)], ["repo-dead00000000"])
        prune_fleets(home, min_age=3600, out=io.StringIO())
        self.assertEqual(sorted(os.listdir(home)), ["named", "repo-alive0000000", "repo-fresh0000000", "repo-nodisk00000"])
        self.assertEqual(len(os.listdir(home + "-trash")), 1)


class TestReleasePolishDogfood(WorldTest):
    def test_find_about_takes_the_full_path_of_a_repo_file(self) -> None:
        home = os.path.join(os.path.realpath(self.tmp), "h")
        repo = os.path.join(home, "R")
        os.makedirs(os.path.join(repo, "src"))
        _git(repo, "init", "-q")
        with open(os.path.join(repo, "src", "api.py"), "w", encoding="utf-8") as fh:
            fh.write("x = 1\n")
        _git(repo, "add", "-A")
        _git(repo, "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "-qm", "init")
        self._track("fp3", home)

        def run(*args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args, "-f", "fp3", "--home", home], cwd=repo, env=self._env(home), capture_output=True, text=True, encoding="utf-8", timeout=20)

        full = os.path.join(repo, "src", "api.py")
        self.assertEqual(run("put", "contract/api", "v1", "--about", full).returncode, 0)
        rel = run("find", "--about", "src/api.py")
        self.assertIn("contract/api", rel.stdout, rel.stderr)
        for about in (full, os.path.join(repo, "src") + "/"):  # records carry the repo-relative path, so the full path must be read as it
            self.assertEqual(run("find", "--about", about).stdout, rel.stdout, about)
        self.assertIn("contract/api", run("get", full).stdout)

        new = os.path.join(repo, "src", "new.py")  # not tracked yet: put and find must still agree on its name
        self.assertEqual(run("put", "note/new", "wip", "--about", new).returncode, 0)
        for about in (new, "src/new.py"):
            self.assertIn("note/new", run("find", "--about", about).stdout, about)

    def test_find_and_read_exit_1_when_empty_and_accept_json_array_pipe(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home, exist_ok=True)
        self._track("fp1", home)
        at = ("-f", "fp1", "--home", home)
        self.assertEqual(self._tz(home, "put", "contract/api", "v1", "--about", "src/api.py", *at).returncode, 0)

        miss = self._tz(home, "find", "--about", "kernels/spmm/tile.cu", "--key", "contract/", "--jsonl", *at)
        self.assertEqual(miss.returncode, 1)
        self.assertEqual(miss.stdout, "")

        env = self._env(home)
        read_empty = subprocess.run(
            [sys.executable, "-m", "tz", "read", "--jsonl", *at],
            input=miss.stdout, cwd=home, env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(read_empty.returncode, 1)
        self.assertIn("nothing to read", read_empty.stderr)

        hit_json = self._tz(home, "find", "--about", "src/api.py", *at)
        self.assertEqual(hit_json.returncode, 0)
        full = os.path.join(home, "sub", "plain.py")  # no repo here: a full path has no root to be relative to, so it stays as typed
        self.assertEqual(self._tz(home, "put", "note/plain", "x", "--about", full, *at).returncode, 0)
        self.assertEqual([self._tz(home, "find", "--about", a, "--key", "note/", *at).returncode for a in (full, "plain.py")], [0, 1])
        read_arr = subprocess.run(
            [sys.executable, "-m", "tz", "read", "--jsonl", *at],
            input=hit_json.stdout, cwd=home, env=env, capture_output=True, text=True, encoding="utf-8", timeout=15,
        )
        self.assertEqual(read_arr.returncode, 0, read_arr.stderr)
        self.assertIn('"v1"', read_arr.stdout)

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_nested_repo_claim_preserves_prefix_in_claim_top_and_single_path_done(self) -> None:
        home = os.path.join(self.tmp, "h")
        parent = os.path.join(self.tmp, "ws")
        site_dir = os.path.join(parent, "site")
        lab_dir = os.path.join(parent, "site-lab")
        os.makedirs(os.path.join(lab_dir, "shared"), exist_ok=True)
        os.makedirs(site_dir, exist_ok=True)
        for repo in (site_dir, lab_dir):
            _git(repo, "init", "-q")
        with open(os.path.join(lab_dir, "shared", "docs.js"), "w", encoding="utf-8") as fh:
            fh.write("// docs\n")
        self._track("fp2", home)
        env = self._env(home, agent="site")

        def run(*args: str, agent: str = "site", cwd: str = parent) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, "-m", "tz", *args, "-f", "fp2", "--home", home],
                cwd=cwd, env=self._env(home, agent=agent), capture_output=True, text=True, encoding="utf-8", timeout=15,
            )

        c1 = run("claim", "site/", "resync")
        self.assertEqual(c1.returncode, 0, c1.stderr)
        self.assertIn("ok claim site/", c1.stdout)

        c2 = run("claim", "site-lab/shared/docs.js", "shared js")
        self.assertEqual(c2.returncode, 0, c2.stderr)
        self.assertIn("ok claim site-lab/shared/docs.js", c2.stdout)

        # Separate nested repo does not falsely collide on '.'
        other = run("claim", "site-lab/", "lab root", agent="bob")
        self.assertEqual(other.returncode, 3, other.stderr)  # overlaps site's site-lab/shared/docs.js, NOT site/
        self.assertIn("site-lab/shared/docs.js", other.stdout)
        self.assertIn("site-lab/shared/docs.js, which meets your claim. It is shared", other.stdout)  # names the file the other seat holds, not the folder typed here
        run("done", "site-lab/", agent="bob")

        top = run("world", "--screen")
        self.assertEqual(top.returncode, 0, top.stderr)
        self.assertIn("site/", top.stdout)
        self.assertIn("site-lab/shared/docs.js", top.stdout)
        self.assertNotIn("LAPSED", top.stdout)

        # `tz done <path> "summary"` releases only <path>, keeping the second claim alive
        d1 = run("done", "site/", "finished site root")
        self.assertEqual(d1.returncode, 0, d1.stderr)
        self.assertIn("ok done site/ released", d1.stdout)
        top_after = run("world", "--screen")
        self.assertIn("site-lab/shared/docs.js", top_after.stdout)

        d2 = run("done", "all resynced")
        self.assertEqual(d2.returncode, 0, d2.stderr)
        self.assertIn("released=1 file", d2.stdout)

    def test_recv_skips_already_answered_messages_by_default(self) -> None:
        home = os.path.join(self.tmp, "h")
        os.makedirs(home, exist_ok=True)
        self._track("fp3", home)
        at = ("-f", "fp3", "--home", home)

        # alice asks lead m1, bob sends lead m2, lead replies to alice before calling recv
        self.assertEqual(self._tz(home, "ask", "lead", "merge timeline?", *at, agent="alice").returncode, 0)
        self.assertEqual(self._tz(home, "send", "lead", "fresh handback ready", *at, agent="bob").returncode, 0)
        self.assertEqual(self._tz(home, "send", "alice", "already merged", *at, agent="lead").returncode, 0)

        # Default `tz recv` skips the already-answered ask from alice and returns bob's unanswered message!
        got = self._tz(home, "recv", *at, agent="lead")
        self.assertEqual(got.returncode, 0, got.stderr)
        payload = json.loads(got.stdout)["ok"]
        self.assertEqual(payload["from"], "bob")
        self.assertIn("fresh handback ready", payload["body"])

        # Subsequent `tz recv` is empty (alice's answered ask was acknowledged while skipping)
        empty = self._tz(home, "recv", *at, agent="lead")
        self.assertEqual(empty.returncode, 0, empty.stderr)
        self.assertIsNone(json.loads(empty.stdout)["ok"])


if __name__ == "__main__":
    unittest.main()

