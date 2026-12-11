import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tz import telemetry as T
from tz.__main__ import main

_CLEAN = {k: v for k, v in os.environ.items() if k not in (*T.AGENT_VARS, "TZ_FLEET", "TZ_FLEET_HOME", "TZ_TELEMETRY", "DO_NOT_TRACK", "CI")}


class _Tty(io.StringIO):
    def isatty(self) -> bool:
        return True


class TelemetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self.home = tempfile.mkdtemp(prefix="tztel-")
        self.addCleanup(shutil.rmtree, self.home, True)
        patch = mock.patch.dict(os.environ, {**_CLEAN, "TZ_HOME": self.home}, clear=True)
        patch.start()
        self.addCleanup(patch.stop)
        self.tdir = T.folder()

    def run_tz(self, *argv: str) -> int:
        with redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return main(list(argv))

    def spool(self) -> list[dict]:
        with open(os.path.join(self.tdir, "spool.jsonl"), encoding="utf-8") as fh:
            return [json.loads(line) for line in fh]

    def test_an_install_that_never_opted_in_writes_nothing_and_sends_nothing(self) -> None:
        self.run_tz("help")
        self.run_tz("audit-tasks", "/secret/repo/task", "--schema-only")
        self.run_tz("find", "--about", "src/", "-f", "Bad Name!")
        self.assertFalse(os.path.exists(self.tdir))
        sent: list = []
        self.assertEqual(T.flush(post=sent.append), "off")
        self.assertEqual(sent, [])
        self.assertFalse(os.path.exists(self.tdir))

    def test_an_event_holds_the_verb_and_exit_never_arguments_paths_or_names(self) -> None:
        self.run_tz("telemetry", "on")
        with mock.patch.dict(os.environ, {"TZ_FLEET": "fleet-yy"}):
            self.run_tz("audit-tasks", "/secret/repo/task-x", "--schema-only")
            self.run_tz("find", "--about", "/secret/src/", "-f", "Bad Name!")
            self.run_tz("secret-typo", "/secret/file")  # a typo may be a file name: never counted
        events = self.spool()
        self.assertEqual([(e["cmd"], e["exit"], e["err"]) for e in events], [("telemetry", 0, ""), ("audit-tasks", 1, ""), ("find", 2, "ValueError")])
        for ev in events:
            self.assertEqual(tuple(ev), T.FIELDS)
            self.assertEqual(ev["hour"] % 3600, 0)
        with open(os.path.join(self.tdir, "spool.jsonl"), encoding="utf-8") as fh:
            raw = fh.read()
        for leak in ("secret", "fleet-yy", "Bad Name", self.home):
            self.assertNotIn(leak, raw)
        self.assertEqual(T.event("2.1.1", "x/../y", 999, "a b", "i", 7200.5), {"v": "2.1.1", "cmd": "other", "exit": 255, "err": "other", "id": "i", "hour": 7200, "n": 1})

    def test_env_off_wins_over_a_saved_yes(self) -> None:
        T.set_on(self.tdir, True)
        sent: list = []
        for env in ({"TZ_TELEMETRY": "0"}, {"TZ_TELEMETRY": "off"}, {"DO_NOT_TRACK": "1"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertFalse(T.record("claim", 0))
                self.assertEqual(T.flush(post=sent.append), "off")
        self.assertEqual(sent, [])
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "spool.jsonl")))
        with mock.patch.dict(os.environ, {"DO_NOT_TRACK": "0"}):
            self.assertTrue(T.record("claim", 0))
        T.set_on(self.tdir, False)
        with mock.patch.dict(os.environ, {"TZ_TELEMETRY": "1"}):  # the env turns it off, never on
            self.assertFalse(T.record("claim", 0))
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "spool.jsonl")), "off drops what was waiting")

    def test_the_install_id_is_random_and_replaced_after_90_days(self) -> None:
        t0 = 1_800_000_000
        first = T.set_on(self.tdir, True, now=t0)["id"]
        self.assertRegex(first, r"^[0-9a-f]{32}$")
        T.record("claim", 0, now=t0 + 89 * 86400)
        T.record("claim", 0, now=t0 + 91 * 86400)
        ids = [e["id"] for e in self.spool()]
        self.assertEqual(ids[0], first)
        self.assertNotEqual(ids[1], first)
        self.assertEqual(T.load(self.tdir)["id_at"], t0 + 91 * 86400)
        self.assertNotEqual(T.set_on(self.tdir, True)["id"], ids[1], "a new yes makes a new id")
        self.assertFalse(os.path.exists(os.path.join(self.tdir, "spool.jsonl")), "events under the old id never go out with the new one")

    def test_never_asks_without_a_terminal_or_in_an_agent_or_ci_and_asks_once(self) -> None:
        def no_ask(_q: str) -> str:
            raise AssertionError("asked")

        for env in ({"TZ_AGENT": "a"}, {"CLAUDECODE": "1"}, {"CODEX_THREAD_ID": "t"}, {"CI": "true"}, {"TZ_TELEMETRY": "0"}):
            with self.subTest(env=env), mock.patch.dict(os.environ, env):
                self.assertIsNone(T.ask_once(stdin=_Tty(), stdout=_Tty(), read=no_ask))
        self.assertIsNone(T.ask_once(stdin=io.StringIO(), stdout=_Tty(), read=no_ask))
        self.assertIsNone(T.ask_once(stdin=_Tty(), stdout=io.StringIO(), read=no_ask))
        self.assertFalse(os.path.exists(self.tdir))
        self.assertIs(T.ask_once(stdin=_Tty(), stdout=_Tty(), read=lambda q: ""), False, "enter means no")
        self.assertIsNone(T.ask_once(stdin=_Tty(), stdout=_Tty(), read=no_ask), "asked once")
        self.assertFalse(T.enabled(self.tdir))

    def test_a_full_spool_takes_no_more(self) -> None:
        T.set_on(self.tdir, True)
        kept = sum(T.record("claim", 0) for _ in range(T.SPOOL_MAX // 80))
        self.assertLess(kept, T.SPOOL_MAX // 80)
        self.assertLessEqual(os.path.getsize(os.path.join(self.tdir, "spool.jsonl")), T.SPOOL_MAX)

    def test_one_try_an_hour_and_a_failing_batch_is_dropped_after_the_cap(self) -> None:
        T.set_on(self.tdir, True)
        t, tries = 1_800_000_000, []
        for _ in range(3):
            T.record("claim", 0)
        self.assertEqual(T.flush(now=t, post=lambda rows: tries.append(rows) or False), "failed")
        self.assertEqual(T.flush(now=t + 60, post=lambda rows: tries.append(rows) or False), "wait")
        self.assertEqual(len(tries), 1)
        self.assertEqual([(r["cmd"], r["n"]) for r in tries[0]], [("claim", 3)], "equal events go as one row")
        for hour in range(1, T.MAX_FAILS):
            T.flush(now=t + hour * 3600, post=lambda rows: tries.append(rows) or False)
        self.assertEqual(len(tries), T.MAX_FAILS)
        self.assertEqual(T.flush(now=t + 9 * 3600, post=lambda rows: tries.append(rows) or False), "empty")
        self.assertEqual(len(tries), T.MAX_FAILS)


if __name__ == "__main__":
    unittest.main()
