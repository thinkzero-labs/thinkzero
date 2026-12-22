"""An ask can say what a yes allows, what the asker recommends and how to undo it. Real CLI on a throwaway fleet."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.asks import CAP, KINDS, fields, with_fields
from tz.daemon.lifecycle import stand_stop

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class FieldsTest(unittest.TestCase):
    def test_fields_ride_after_the_question_and_read_back(self) -> None:
        text = with_fields("Push branch wake-notice and open its PR?", "push", "Push and open the PR", "delete the branch on origin")
        self.assertEqual(text, "Push branch wake-notice and open its PR?\n\nkind: push\nrecommend: Push and open the PR\nundo: delete the branch on origin")
        self.assertEqual(fields(text), ("Push branch wake-notice and open its PR?", {"kind": "push", "recommend": "Push and open the PR", "undo": "delete the branch on origin"}))
        self.assertEqual(with_fields("plain ask"), "plain ask")  # no flag, no change
        self.assertEqual(fields("plain ask"), ("plain ask", {}))
        self.assertEqual(fields(with_fields("Ship?", kind="release")), ("Ship?", {"kind": "release"}))  # no undo: it cannot be undone

    def test_only_a_clean_last_block_counts(self) -> None:
        for text in ("Two parts.\n\nundo: is a word I use\nand more words",  # a sentence, not fields
                     "Ask\n\nkind: push\nkind: merge",  # a field twice
                     "Ask\n\nundo: x\nkind: push",  # out of order
                     "Ask\n\nowner: bob",  # not a field
                     "Ask\n\nundo: " + "x" * (CAP + 1),  # longer than a card line
                     "kind: push"):  # no question before it
            self.assertEqual(fields(text), (text, {}), text)
        self.assertEqual(fields("Ask\n\nkind: wipe\nundo: no"), ("Ask", {"undo": "no"}))  # an unknown kind is no kind: the ask waits
        self.assertEqual(fields("Ask\n\nkind: push\n\nkind: merge")[1], {"kind": "merge"})  # the last block only
        self.assertEqual(fields(None), ("", {}))

    def test_flags_are_checked_and_replace_typed_fields(self) -> None:
        for bad in ({"kind": "wipe"}, {"undo": "  "}, {"recommend": "x" * (CAP + 1)}):
            with self.assertRaises(ValueError):
                with_fields("Ask", **bad)
        self.assertEqual(with_fields("Ask\n\nkind: push", kind="merge"), "Ask\n\nkind: merge")
        self.assertEqual(with_fields("Ask", undo="revert\nkind: release"), "Ask\n\nundo: revert kind: release")  # one line: a value cannot add a field
        self.assertEqual(KINDS, ("push", "merge", "local", "deploy", "release", "spend", "choice"))


class AskCli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzq")
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.check_call(["git", "-C", self.repo, "init", "-q"])

    def tearDown(self) -> None:
        try:
            stand_stop("askf", home=self.home, wait=10)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tz(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("TZ_FLEET_HOME", "TZ_SESSION")}
        env |= {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "askf", "TZ_AGENT": seat, "TZ_TELEMETRY": "0",
                "TZ_SEAT_FILE": os.path.join(self.home, f"seat-{seat}.json")}
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def test_an_ask_with_fields_reaches_the_other_seat_as_plain_text(self) -> None:
        self.tz("bob", "brief", "--keep")
        asked = self.tz("ann", "ask", "bob", "Push wake-notice and open its PR?", "--kind", "push", "--recommend", "Push and open the PR", "--undo", "delete the branch on origin")
        self.assertEqual(asked.returncode, 0, asked.stderr)
        got = self.tz("bob", "recv", "--jsonl").stdout
        self.assertIn("Push wake-notice and open its PR?", got)
        body = next(part for part in got.split('"') if part.startswith("Push wake-notice")).encode().decode("unicode_escape")
        self.assertEqual(fields(body), ("Push wake-notice and open its PR?", {"kind": "push", "recommend": "Push and open the PR", "undo": "delete the branch on origin"}))
        plain = self.tz("ann", "ask", "bob", "Is the API 201 or 200?")  # today's ask is unchanged
        self.assertEqual(plain.returncode, 0, plain.stderr)
        self.assertNotIn("kind:", self.tz("bob", "recv").stdout)

    def test_a_kind_tz_does_not_know_is_refused_before_anything_is_sent(self) -> None:
        self.tz("bob", "brief", "--keep")
        bad = self.tz("ann", "ask", "bob", "Wipe it?", "--kind", "wipe")
        self.assertEqual((bad.returncode, bad.stdout), (2, ""))
        self.assertIn("tz ask: --kind wipe is not one of push, merge, local, deploy, release, spend, choice", bad.stderr)
        self.assertNotIn("Wipe it?", self.tz("bob", "recv").stdout)


if __name__ == "__main__":
    unittest.main()
