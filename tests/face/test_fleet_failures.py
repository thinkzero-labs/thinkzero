"""Failures a real fleet hit more than once, each replayed from the outside with real daemons.

A test marked `expectedFailure` is a failure that is still open. It turns into an error the day somebody fixes it, and
then the mark comes off.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest
from collections.abc import Callable

from . import test_world_cli as base  # a class imported by name would run its tests twice

FLEET = "ff"


def still_open(why: str) -> Callable[[Callable[..., None]], Callable[..., None]]:
    """The failure is known and not fixed yet. `why` says what goes wrong today."""
    return unittest.expectedFailure


class FleetFailures(base.WorldTest):
    def setUp(self) -> None:
        super().setUp()
        self.home, self.repo = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "repo")
        os.makedirs(self.home)
        base.TestRepoFleet._commit_repo(self, self.repo)  # type: ignore[arg-type]
        self._track(FLEET, self.home)

    def run_tz(self, seat: str, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in self._env(self.home, seat).items() if not k.startswith("CLAUDE")}
        env |= {"TZ_HOME": self.home, "TZ_FLEET": FLEET, "TZ_SESSION": f"s-{seat}", "TZ_TELEMETRY": "0", "TMPDIR": self.tmp}
        return subprocess.run([sys.executable, "-P", "-m", "tz", *args], cwd=self.repo, env=env, input=stdin,
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def ok(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        got = self.run_tz(seat, *args)
        self.assertEqual(got.returncode, 0, got.stdout + got.stderr)
        return got

    def hook(self, seat: str, event: str, *flags: str, **fields: object) -> str:
        """What the hook puts in front of the agent, as one string."""
        payload = json.dumps({"session_id": f"s-{seat}", "hook_event_name": event, "cwd": self.repo, **fields})
        got = self.run_tz(seat, "hook", "--fleet", FLEET, *flags, stdin=payload)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got.stdout

    def start(self, seat: str) -> str:
        return self.hook(seat, "SessionStart", source="startup")

    def edit(self, seat: str, **fields: object) -> str:
        path = os.path.join(self.repo, f"{seat}.txt")
        return self.hook(seat, "PreToolUse", "--claim", tool_name="Edit", tool_input={"file_path": path}, **fields)

    def stop(self, seat: str) -> str:
        return self.hook(seat, "Stop", stop_hook_active=False)

    def test_a_correction_reaches_every_kind_of_worker_once_and_the_next_one_sees_only_the_last(self) -> None:
        self.ok("ann", "steer", "round to cents")
        for seat in ("editor", "typist", "boss", "idler"):
            self.assertIn("round to cents", self.start(seat))
        self.ok("ann", "steer", "round to tenths")

        def heard(seat: str) -> list[str]:
            """The places that said it, for a seat that works in its own way and then ends its turn."""
            ways = {
                "editor": [("edit", lambda: self.edit(seat)), ("next edit", lambda: self.edit(seat))],
                "typist": [("command", lambda: self.ok(seat, "put", "note/t", "x").stderr), ("next command", lambda: self.ok(seat, "put", "note/t", "y").stderr)],
                # only its helpers edit, and what they hear is theirs, not the session's
                "boss": [("helper", lambda: self.edit(seat, agent_id="h1", agent_type="worker") and "")],
                "idler": [],
            }[seat]
            return [name for name, call in [*ways, ("stop", lambda: self.stop(seat)), ("next stop", lambda: self.stop(seat))] if "round to tenths" in call()]

        self.assertEqual({s: heard(s) for s in ("editor", "typist", "boss", "idler")},
                         {"editor": ["edit"], "typist": ["command"], "boss": ["stop"], "idler": ["stop"]})
        late = self.start("late")
        self.assertIn("round to tenths", late)
        self.assertNotIn("round to cents", late)  # the replaced direction is gone for the next worker

    def test_a_helper_that_was_at_work_hears_the_new_direction_at_its_next_edit(self) -> None:
        self.ok("ann", "put", "note/a", "x")
        self.start("boss")
        self.assertEqual(self.edit("boss", agent_id="h1", agent_type="worker"), "")
        self.ok("ann", "steer", "round to tenths")
        self.assertIn("round to tenths", self.edit("boss", agent_id="h1", agent_type="worker"))
        self.assertIn("round to tenths", self.stop("boss"))  # and the session that started it is told too

    def test_a_session_opened_before_the_first_record_hears_the_first_direction(self) -> None:
        # as in a fresh clone whose hooks are already in the repo: the agent opens first, the person steers after
        self.start("early")
        self.ok("ann", "steer", "round to tenths")
        self.assertIn("round to tenths", self.edit("early") + self.stop("early"))

    def test_a_question_written_as_a_record_says_that_nobody_was_told(self) -> None:
        self.start("bob")
        for key in ("ask/bob", "ask/bob/ann-1"):
            self.assertIn('next: tz ask bob "..." to ask bob. This record told nobody', self.ok("ann", "put", key, "which format?").stderr)
        for who, key, *more in (("ann", "ask/bob", "--notify", "bob"), ("ann", "note/format"), ("bob", "ask/bob/own"), ("ann", "ask/$(id)")):
            self.assertNotIn("told nobody", self.ok(who, "put", key, "commas", *more).stderr, key)

    def test_mail_sent_to_a_seat_that_has_not_started_waits_for_it(self) -> None:
        warned = self.ok("ann", "ask", "bob", "which format?")
        self.assertIn("no agent is named bob", warned.stderr)
        self.ok("ann", "put", "note/format", "commas", "--notify", "bob")
        first = self.start("bob")
        self.assertIn("which format?", first)
        self.assertIn("note/format", first)
        self.assertIn("which format?", self.ok("bob", "recv").stdout)

    def test_put_does_not_say_it_told_a_seat_that_is_not_there(self) -> None:
        got = self.ok("ann", "put", "note/a", "x", "--notify", "ghost")
        self.assertIn("nobody is told", got.stderr)
        self.assertNotIn("told ghost", got.stdout)

    def test_a_reply_can_name_the_ask_by_the_key_the_ask_printed(self) -> None:
        self.start("bob")
        key = self.ok("ann", "ask", "bob", "which format?").stdout.split()[2]
        self.assertTrue(key.startswith("ask/bob/"), key)
        self.assertIn(f"closed {key}", self.ok("bob", "send", "ann", "commas", "--re", key).stderr)
        again = self.run_tz("bob", "send", "ann", "commas", "--re", key)
        self.assertEqual((again.returncode, again.stdout), (2, ""))
        self.assertIn(f"no open ask is {key}", again.stderr)

    def test_a_reply_to_several_names_by_the_key_reaches_each_of_them(self) -> None:
        self.start("bob")
        self.start("cy")
        key = self.ok("ann", "ask", "bob", "which format?").stdout.split()[2]
        self.assertIn(f"closed {key}", self.ok("bob", "send", "ann,cy", "commas", "--re", key).stderr)
        for name in ("ann", "cy"):
            self.assertIn("commas", self.ok(name, "recv").stdout)

    def test_a_reply_can_name_the_record_of_the_ask_and_no_other_record(self) -> None:
        self.start("bob")
        record = self.ok("ann", "ask", "bob", "which format?").stdout.split()[3]
        note = self.ok("ann", "put", "note/a", "x").stdout.split()[3]
        self.assertIn("/claim/", record)
        self.assertEqual(self.run_tz("bob", "send", "ann", "commas", "--re", note).returncode, 2)
        self.assertIn("closed ask/bob/", self.ok("bob", "send", "ann", "commas", "--re", record).stderr)

    def test_wait_takes_the_lengths_of_time_that_watch_takes(self) -> None:
        self.ok("ann", "put", "note/a", "x")
        got = self.run_tz("ann", "wait", "--mail", "--timeout", "1s")
        self.assertEqual((got.returncode, got.stdout), (1, ""), got.stderr)
        for word in ("soon", "1w", "nan", "-1m"):
            self.assertIn("a number of seconds, or a length like 90s, 30m or 3h", self.run_tz("ann", "wait", "note/a", f"--timeout={word}").stderr)

    def test_an_empty_inbox_says_so(self) -> None:
        self.ok("ann", "put", "note/a", "x")
        self.ok("ann", "recv")
        got = self.ok("ann", "recv")
        self.assertRegex(got.stdout + got.stderr, r"(?i)no (new |unread )?(mail|messages?)|nothing|empty")
