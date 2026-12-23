"""A person at a bare terminal is one seat with their own name; an agent's seat is not touched."""

from __future__ import annotations

import io
import os
import tempfile
import unittest
from unittest import mock

from tz.daemon.autostart import auto_session_name, ensure_local_seat, os_user, person_name, person_seats, session_seat
from tz.daemon.lifecycle import load_program
import json

from tz.hooks.install import run_init, run_init_remove

_ENV = ("TZ_AGENT", "TZ_SESSION", "TZ_HARNESS", "TZ_HARNESS_PID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID", "CODEX_SHELL", "PI_CODING_AGENT", "HERMES_SESSION_ID", "OPENCODE_SESSION_ID", "QWEN_CODE_SESSION_ID", "CRUSH_SESSION_ID", "TERM_SESSION_ID")


class PersonSeat(unittest.TestCase):
    def env(self, tty: bool = True, **extra: str):
        clean = {k: "" for k in _ENV}
        stdin = mock.patch("sys.stdin", mock.Mock(isatty=lambda: tty))
        stdin.start()
        self.addCleanup(stdin.stop)
        patch = mock.patch.dict("os.environ", clean | extra)
        patch.start()
        self.addCleanup(patch.stop)
        user = mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_name="Ada.Byron"))
        user.start()
        self.addCleanup(user.stop)

    def test_bare_terminals_share_the_person_name(self) -> None:
        self.env(TERM_SESSION_ID="tab-1")
        one = auto_session_name(home="/nonexistent")
        self.env(TERM_SESSION_ID="tab-2")
        self.assertEqual((one, auto_session_name(home="/nonexistent")), ("Ada.Byron", "Ada.Byron"))

    def test_agents_keep_their_own_names(self) -> None:
        self.env(TERM_SESSION_ID="tab-1", CODEX_THREAD_ID="t")  # a harness in a terminal
        self.assertNotEqual(auto_session_name(home="/nonexistent"), "Ada.Byron")
        self.env(TERM_SESSION_ID="tab-1", CLAUDECODE="1")
        self.assertNotEqual(auto_session_name(home="/nonexistent"), "Ada.Byron")
        self.env(TERM_SESSION_ID="tab-1")
        self.assertNotEqual(auto_session_name("hook-session", home="/nonexistent"), "Ada.Byron")  # a hook passes its session id
        self.env(tty=False, TERM_SESSION_ID="tab-1")  # a program tz does not know, with no terminal on stdin
        self.assertNotEqual(auto_session_name(home="/nonexistent"), "Ada.Byron")
        self.env(TERM_SESSION_ID="tab-1", TZ_AGENT="ann")
        self.assertEqual(session_seat("f", None, "/nonexistent"), "ann")

    def test_a_harness_with_a_terminal_is_not_the_person(self) -> None:
        self.env()
        self.assertEqual(person_name(), "Ada.Byron")
        for var in ("HERMES_SESSION_ID", "OPENCODE_SESSION_ID", "QWEN_CODE_SESSION_ID", "CRUSH_SESSION_ID", "PI_CODING_AGENT"):
            with self.subTest(var), mock.patch.dict("os.environ", {var: "s-1"}):
                self.assertIsNone(person_name())

    def test_the_name_the_person_gave_comes_first_and_a_bad_file_gives_none(self) -> None:
        self.env()
        with tempfile.TemporaryDirectory() as home:
            os.makedirs(os.path.join(home, "f"))
            for text, want in (('{"me": "dana"}', ("dana", "Ada.Byron")), ('{"me": "human"}', ("Ada.Byron",)), ('{"me": 5}', ("Ada.Byron",)), ("[1]", ("Ada.Byron",)), ("[" * 200_000, ("Ada.Byron",))):
                with self.subTest(text[:20]):
                    with open(os.path.join(home, "f", "page.json"), "w", encoding="utf-8") as f:
                        f.write(text)
                    self.assertEqual(person_seats("f", home), want)

    def test_a_tab_seat_is_not_handed_between_person_and_harness(self) -> None:
        with tempfile.TemporaryDirectory() as work, mock.patch.dict("os.environ", {"HOME": work, "XDG_STATE_HOME": work, "XDG_CACHE_HOME": work, "TZ_HOME": work}):
            tab = {"TERM_SESSION_ID": "tab-1"}
            self.env(**tab)
            self.assertEqual(ensure_local_seat("f", work)["agent"], "Ada.Byron")
            self.env(tty=False, CODEX_THREAD_ID="th", **tab)  # a harness inherits the tab id: not the person
            self.assertNotEqual(ensure_local_seat("f", work)["agent"], "Ada.Byron")
            self.env(tty=False, **tab)  # a program with no terminal and no marker
            self.assertNotEqual(ensure_local_seat("f", work)["agent"], "Ada.Byron")
            self.env(**tab)  # the person is back, whatever the tab saved last
            self.assertEqual(ensure_local_seat("f", work)["agent"], "Ada.Byron")

    def test_an_os_user_that_is_not_a_seat_name_is_nobody(self) -> None:
        self.env()
        with mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_name="coach")):
            self.assertIsNone(os_user())
            self.assertNotEqual(auto_session_name(home="/nonexistent"), "coach")

    def test_init_makes_the_person_a_captain_of_a_named_fleet(self) -> None:
        for extra in ({}, {"CLAUDECODE": "1"}):  # the person can steer even when an agent ran init for them
            want = ["lead", "Ada.Byron"]
            self.env(**extra)
            with tempfile.TemporaryDirectory() as work:
                run_init(directory=work, fleet="steerable", home=os.path.join(work, "h"), no_daemon=True, stream=io.StringIO(), environ={"HOME": work}, home_dir=work, which_fn=lambda _n: None)
                self.assertEqual(load_program(os.path.join(work, "fleet_program.py")).fleet["captains"], want)

    def test_init_of_an_existing_fleet_keeps_its_captains(self) -> None:
        self.env()
        with tempfile.TemporaryDirectory() as work:
            home = os.path.join(work, "h")
            os.makedirs(os.path.join(home, "old"))
            with open(os.path.join(home, "old", "log.jsonl"), "w") as fh:
                fh.write(json.dumps({"kind": "fleet.open", "body": {"captains": ["lead"]}}) + "\n")
            run_init(directory=work, fleet="old", home=home, no_daemon=True, stream=io.StringIO(), environ={"HOME": work}, home_dir=work, which_fn=lambda _n: None)
            self.assertEqual(load_program(os.path.join(work, "fleet_program.py")).fleet["captains"], ["lead"])

    def test_remove_takes_out_a_seeded_brief_only(self) -> None:
        with tempfile.TemporaryDirectory() as work:
            folder = os.path.join(work, ".tz")
            os.makedirs(folder)
            for name, text in (("brief.md", "x"), (".gitignore", "*\n"), ("brief.json", json.dumps({"fleet": "f", "direction": None, "handoffs": []}))):
                with open(os.path.join(folder, name), "w") as fh:
                    fh.write(text)
            with open(os.path.join(folder, "brief.json"), "w") as fh:
                fh.write(json.dumps({"fleet": "f", "direction": {"text": "go"}, "handoffs": []}))
            run_init_remove(directory=work, stream=io.StringIO())
            self.assertTrue(os.path.exists(os.path.join(folder, "brief.md")))  # a steered brief is the team's
            with open(os.path.join(folder, "brief.json"), "w") as fh:
                fh.write(json.dumps({"fleet": "f", "direction": None, "handoffs": []}))
            run_init_remove(directory=work, stream=io.StringIO())
            self.assertFalse(os.path.exists(folder))

    def test_remove_from_a_subfolder_finds_the_brief_init_seeded_at_the_root(self) -> None:
        import subprocess

        with tempfile.TemporaryDirectory() as work:
            work = os.path.realpath(work)
            subprocess.run(["git", "init", "-q", work], check=True)
            folder, deep = os.path.join(work, ".tz"), os.path.join(work, "sub", "deep")
            os.makedirs(folder)
            os.makedirs(deep)
            for name, text in (("brief.md", "x"), (".gitignore", "*\n"), ("brief.json", json.dumps({"fleet": "f", "direction": None, "handoffs": []}))):
                with open(os.path.join(folder, name), "w") as fh:
                    fh.write(text)
            run_init_remove(directory=deep, stream=io.StringIO())
            self.assertFalse(os.path.exists(folder), "the seeded files go and so does the empty folder")


class PersonTab(unittest.TestCase):
    """The real CLI on one terminal tab: who writes, and as whom."""

    def test_a_joined_person_keeps_the_joined_name_and_a_harness_with_a_join_code_does_not_steer(self) -> None:
        import pty
        import subprocess
        import sys

        from tz.daemon.lifecycle import stand_stop

        me = os_user()
        if not me:
            self.skipTest("this OS user name is not a seat name")
        with tempfile.TemporaryDirectory() as tmp:
            tmp = os.path.realpath(tmp)
            repo, home, user = (os.path.join(tmp, d) for d in ("repo", "fleets", "user"))
            for d in (repo, home, user, os.path.join(tmp, "t")):
                os.makedirs(d)
            subprocess.run(["git", "init", "-q", repo], check=True)
            src = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "src")
            base = {"PATH": os.environ["PATH"], "HOME": user, "TZ_HOME": home, "TMPDIR": os.path.join(tmp, "t"), "PYTHONPATH": src, "TZ_TELEMETRY": "0", "LANG": "en_US.UTF-8"}
            master, slave = pty.openpty()
            self.addCleanup(os.close, master)
            self.addCleanup(os.close, slave)

            def tz(*args: str, tty: bool = True, **env: str) -> str:
                r = subprocess.run([sys.executable, "-P", "-m", "tz", *args], cwd=repo, env=base | env, stdin=slave if tty else subprocess.DEVNULL,
                                   capture_output=True, encoding="utf-8", timeout=60)  # the child prints UTF-8 whatever locale the suite runs in
                return r.stdout + r.stderr

            try:
                tz("init", "-f", "demo", TERM_SESSION_ID="tab-1")
                self.assertIn("ok steer", tz("steer", "first", "-f", "demo", TERM_SESSION_ID="tab-1"))
                carol, bob = (tz("invite", n, "-f", "demo", TERM_SESSION_ID="tab-1").split()[0] for n in ("carol", "bob"))
                # a person who joined with a code is that seat, in what tz says and in what it writes
                self.assertIn("as carol", tz("join", carol, "-f", "demo", TERM_SESSION_ID="tab-2"))
                self.assertIn("seat/carol", tz("me", "-f", "demo", TERM_SESSION_ID="tab-2"))
                self.assertIn("ok handoff handoff/carol", tz("handoff", "x", "-f", "demo", TERM_SESSION_ID="tab-2"))
                # a harness on the person's tab is not the person, with a real join code or a made-up one
                for code, marker in ((bob, {"CODEX_THREAD_ID": "th9"}), ("aaaa-bbbb-cccc", {"CLAUDECODE": "1"})):
                    out = tz("steer", "not mine", "-f", "demo", tty=False, TERM_SESSION_ID="tab-1", TZ_JOIN_CODE=code, **marker)
                    self.assertIn("Proposed, not steered", out)
                self.assertIn("ok steer", tz("steer", "last", "-f", "demo", TERM_SESSION_ID="tab-1"))  # the person still steers after it
                with open(os.path.join(home, "demo", "log.jsonl"), encoding="utf-8") as fh:
                    steers = [json.loads(line) for line in fh if '"steer/now"' in line]
                self.assertEqual({e["agent"] for e in steers if e.get("kind") == "claim"}, {me})
            finally:
                stand_stop("demo", home=home, wait=10.0)


if __name__ == "__main__":
    unittest.main()
