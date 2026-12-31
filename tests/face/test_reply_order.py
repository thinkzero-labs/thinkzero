"""Answers that come back in another order than the questions: each one reaches its asker and closes its own question."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest

SRC = os.path.join(os.path.dirname(__file__), "..", "..", "src")


class ReplyOrderTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(dir="/tmp")
        self.addCleanup(tmp.cleanup)
        self.repo = os.path.join(tmp.name, "r")
        os.mkdir(self.repo)
        keep = {k: v for k, v in os.environ.items() if not k.startswith(("TZ_", "CLAUDE", "CODEX", "CURSOR"))}
        self.env = {**keep, "HOME": tmp.name, "TZ_HOME": os.path.join(tmp.name, "h"), "TZ_FLEET": "order", "TZ_TELEMETRY": "0", "PYTHONPATH": os.path.abspath(SRC)}
        self.addCleanup(self.tz, "rev", "stop")
        for seat in ("one", "two", "rev"):
            self.tz(seat, "brief")

    def run_py(self, seat: str, *argv: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, *argv], cwd=self.repo, env={**self.env, "TZ_AGENT": seat}, capture_output=True, text=True, timeout=60)

    def tz(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        return self.run_py(seat, "-m", "tz", *args)

    def ok(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        got = self.tz(seat, *args)
        self.assertEqual(got.returncode, 0, got.stderr)
        return got

    def put(self, seat: str, key: str, fact: str) -> dict:
        code = "import json, sys; from tz.mcp.stdio import day0_call; print(json.dumps(day0_call('put', {'key': sys.argv[1], 'fact': sys.argv[2]}, 'order', None)))"
        return json.loads(self.run_py(seat, "-c", code, key, fact).stdout)

    def mail(self, seat: str) -> list[tuple[str, str]]:
        return [(m["body"], str(m.get("re") or "").rsplit("/", 1)[-1]) for m in json.loads(self.ok(seat, "recv", "--all").stdout)["ok"]]

    def test_long_mail_says_it_is_cut_and_read_gives_it_whole(self) -> None:
        long = "x" * 65_520 + "the end"  # over 32 KB the log keeps the text apart, and the message holds its first 4 KB. tz send takes up to 64 KB
        self.ok("one", "send", "rev", long)
        got = self.ok("rev", "recv")
        self.assertNotIn("the end", got.stdout)
        self.assertIn("note: m1 is 65 KB and shown cut. Whole: tz read m1", got.stderr)
        self.assertEqual(json.loads(self.ok("rev", "read", "m1").stdout)["body"], long)  # was: the same first 4 KB
        self.assertIsInstance(json.loads(self.ok("rev", "read", "m1", "--limit", "5000").stdout)["body"], dict)  # over the limit asked for
        self.ok("one", "send", "rev", "short")
        self.assertNotIn("cut", self.ok("rev", "recv").stderr)

    def still_open(self) -> str:
        return self.tz("rev", "get", "ask/").stdout

    def test_two_threads_get_their_own_review_in_reverse_order(self) -> None:
        self.ok("one", "ask", "rev", "review aaa")
        self.ok("two", "ask", "rev", "review bbb")
        self.assertIn('tz send one "<your answer>" --re m1; tz send two "<your answer>" --re m2', self.ok("rev", "recv", "--all").stderr)
        self.assertIn("closed ask/rev/two-1", self.ok("rev", "send", "two", "bbb is good").stderr)  # one ask from that seat: no --re needed
        self.assertIn("closed ask/rev/one-1", self.ok("rev", "send", "one", "aaa has a bug", "--re", "m1").stderr)
        self.assertEqual(self.mail("one"), [("aaa has a bug", "m1")])
        self.assertEqual([body for body, _ in self.mail("two")], ["bbb is good"])

    def test_two_reviews_for_one_thread_close_by_name_in_any_order(self) -> None:
        self.ok("one", "ask", "rev", "review aaa")
        self.ok("one", "send", "rev", "review bbb", "--ask")  # an ask with no record counts too
        self.assertIn("from one (ask): review bbb [ask m2]", self.ok("rev", "wait", "--mail", "--timeout", "5").stdout)
        for to in ("one", "two,one"):
            got = self.tz("rev", "send", to, "looks good")
            self.assertEqual((got.returncode, got.stdout), (2, ""))
            self.assertIn('--re m1 ("review aaa"), --re m2 ("review bbb")', got.stderr)
        self.assertEqual((self.mail("one"), self.mail("two")), ([], []))  # refused before any copy went out
        self.ok("rev", "send", "one", "looks good", "--re", "m2")
        self.assertIn("review aaa", self.still_open())
        self.assertIn("(answers m2): looks good", self.ok("one", "wait", "--mail", "--timeout", "5").stdout)
        self.ok("rev", "send", "one", "aaa has a bug")  # one left: no --re needed
        self.assertNotIn("review aaa", self.still_open())

    def test_news_to_a_seat_that_is_owed_two_answers_closes_neither(self) -> None:
        self.ok("one", "ask", "rev", "review aaa")
        self.ok("one", "ask", "rev", "review bbb")
        self.ok("rev", "put", "status/rev", "ten more minutes", "--notify", "one")
        self.assertEqual(self.still_open().count("review"), 2)

    def test_an_answer_that_would_miss_its_asker_is_refused(self) -> None:
        self.ok("one", "ask", "rev", "review aaa")
        got = self.tz("rev", "send", "two", "aaa has a bug", "--re", "ask/rev/one-1")
        self.assertEqual((got.returncode, got.stdout), (2, ""))
        self.assertIn("m1 is a question from one", got.stderr)
        self.assertEqual(self.mail("two"), [])
        self.assertIn("review aaa", self.still_open())
        self.ok("rev", "send", "two,one", "aaa has a bug", "--re", "m1")
        self.ok("rev", "send", "two", "more on aaa", "--re", "m1")  # answered already: nothing is lost

    def test_the_put_tool_names_an_ask_too(self) -> None:
        self.ok("one", "ask", "rev", "review aaa")
        self.ok("one", "ask", "rev", "review bbb")
        got = self.put("rev", "reply/one", "looks good")
        self.assertTrue(got["isError"])
        self.assertIn('key reply/one/m2 ("review bbb")', got["content"][0]["text"])
        self.assertTrue(self.put("rev", "reply/two/m2", "looks good")["isError"])
        self.assertFalse(self.put("rev", "reply/one/m2", "looks good")["isError"])
        self.assertEqual(self.mail("one"), [("looks good", "m2")])
        self.assertFalse(self.put("rev", "reply/one", "aaa has a bug")["isError"])
        self.assertNotIn("review", self.still_open())


if __name__ == "__main__":
    unittest.main()
