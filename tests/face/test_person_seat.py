"""A person at a bare terminal is one seat with their own name; an agent's seat is not touched."""

from __future__ import annotations

import unittest
from unittest import mock

from tz.daemon.autostart import auto_session_name, session_seat

_ENV = ("TZ_AGENT", "TZ_SESSION", "TZ_HARNESS", "TZ_HARNESS_PID", "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SESSION_ID", "CURSOR_AGENT", "CURSOR_CONVERSATION_ID", "TERM_SESSION_ID")


class PersonSeat(unittest.TestCase):
    def env(self, **extra: str):
        clean = {k: "" for k in _ENV}
        patch = mock.patch.dict("os.environ", clean | extra)
        patch.start()
        self.addCleanup(patch.stop)
        user = mock.patch("pwd.getpwuid", return_value=mock.Mock(pw_name="Sam.Fazel"))
        user.start()
        self.addCleanup(user.stop)

    def test_bare_terminals_share_the_person_name(self) -> None:
        self.env(TERM_SESSION_ID="tab-1")
        one = auto_session_name(home="/nonexistent")
        self.env(TERM_SESSION_ID="tab-2")
        self.assertEqual((one, auto_session_name(home="/nonexistent")), ("Sam.Fazel", "Sam.Fazel"))

    def test_agents_keep_their_own_names(self) -> None:
        self.env(TERM_SESSION_ID="tab-1", CODEX_THREAD_ID="t")  # a harness in a terminal
        self.assertNotEqual(auto_session_name(home="/nonexistent"), "Sam.Fazel")
        self.env(TERM_SESSION_ID="tab-1", CLAUDECODE="1")
        self.assertNotEqual(auto_session_name(home="/nonexistent"), "Sam.Fazel")
        self.env(TERM_SESSION_ID="tab-1")
        self.assertNotEqual(auto_session_name("hook-session", home="/nonexistent"), "Sam.Fazel")  # a hook passes its session id
        self.env(TERM_SESSION_ID="tab-1", TZ_AGENT="ann")
        self.assertEqual(session_seat("f", None, "/nonexistent"), "ann")


if __name__ == "__main__":
    unittest.main()
