"""The dial: `rule/autonomy` lets `tz ask` record the recommended option instead of asking. Real CLI on a throwaway fleet."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.asks import KINDS, LEVELS, auto_body, auto_key, auto_read, covered, level, names, with_fields
from tz.daemon.autostart import os_user
from tz.daemon.lifecycle import stand_stop
from tz.daemon.paths import fleet_log_path

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
NOW = 1_800_000_000.0  # 15 Jan 2027, 08:00 UTC
ASK = ("--recommend", "Rebuild it", "--undo", "start the old build again")


def ask(kind: str | None = "local", recommend: str | None = "Rebuild it", undo: str | None = "start the old build again") -> str:
    return with_fields("Rebuild the daemon from the trunk?", kind, recommend, undo)


class DialTest(unittest.TestCase):
    def test_a_level_holds_only_when_it_is_plain_and_in_time(self) -> None:
        self.assertEqual(level("level: autopilot", NOW), "autopilot")
        self.assertEqual(level("level: review\nuntil: 2027-01-15T09:00:00Z\nnote: back at nine", NOW), "review")
        self.assertEqual(level("level: autopilot\nuntil: 2027-01-15T03:30:00-05:00", NOW), "autopilot")  # 08:30 UTC
        self.assertEqual(level("level: autopilot\nuntil: 2027-01-15T08:30:00", NOW), "autopilot")  # no zone reads as UTC
        for off in ("", None, "autopilot", "level: full", "level: autopilot\nlevel: ask", "level: autopilot\nuntil: soon",
                    "level: autopilot\nuntil: 2027-01-15T08:00:00Z",  # ends now
                    "level: autopilot\nuntil: 2027-01-15T07:59:59",
                    "level: autopilot\nuntil: 2027-01-16T00:00:00Z\nuntil: 2028-01-01T00:00:00Z"):
            self.assertEqual(level(off, NOW), "ask", off)

    def test_no_level_answers_a_step_that_leaves_the_machine_or_costs_money(self) -> None:
        self.assertEqual(LEVELS, {"ask": (), "review": ("local",), "autopilot": ("local", "choice")})
        for kind in KINDS:
            for name in LEVELS:
                got = covered(ask(kind), "dana", "ann", f"level: {name}", "dana", NOW)
                self.assertEqual(got, name if kind in LEVELS[name] else None, (kind, name))
        for held in ("push", "merge", "deploy", "release", "spend"):
            self.assertFalse(any(held in kinds for kinds in LEVELS.values()), held)

    def test_an_ask_is_answered_only_for_the_seat_that_set_the_dial_and_only_with_all_three_fields(self) -> None:
        dial = "level: autopilot"
        self.assertEqual(covered(ask(), "dana", "ann", dial, "dana", NOW), "autopilot")
        self.assertIsNone(covered(ask(), "dana", "ann", dial, "bob", NOW))  # another seat wrote the dial
        self.assertIsNone(covered(ask(), "dana", "ann", dial, None, NOW))
        self.assertIsNone(covered(ask(), "dana", "dana", dial, "dana", NOW))  # nobody answers their own ask
        self.assertIsNone(covered(ask(undo=None), "dana", "ann", dial, "dana", NOW))  # it cannot be undone
        self.assertIsNone(covered(ask(recommend=None), "dana", "ann", dial, "dana", NOW))
        self.assertIsNone(covered(ask(kind=None), "dana", "ann", dial, "dana", NOW))
        self.assertIsNone(covered("Rebuild?\n\nkind: wipe\nrecommend: yes\nundo: no", "dana", "ann", dial, "dana", NOW))  # an unknown kind is no kind
        self.assertIsNone(covered(ask(), "dana", "ann", "level: autopilot\nuntil: 2027-01-15T07:00:00Z", "dana", NOW))
        self.assertIsNone(covered("why " * 8000 + ask(), "dana", "ann", dial, "dana", NOW))  # too long for the log to keep in the record, so the away list could not show it

    def test_only_the_persons_own_seat_answers_for_another_name(self) -> None:
        dial = "level: autopilot\nnames: dana, boss"
        self.assertEqual(names(dial), ("dana", "boss"))
        self.assertEqual(names("level: autopilot"), ())
        self.assertEqual(covered(ask(), "dana", "ann", dial, "danaf", NOW, ("danaf",)), "autopilot")  # the page writes as danaf, agents ask dana
        self.assertEqual(covered(ask(), "boss", "ann", dial, "danaf", NOW, ("danaf",)), "autopilot")
        self.assertEqual(covered(ask(), "danaf", "ann", dial, "danaf", NOW, ("danaf",)), "autopilot")  # and its own name still counts
        self.assertIsNone(covered(ask(), "dana", "ann", dial, "lead", NOW, ("danaf",)))  # an agent seat names dana: no
        self.assertIsNone(covered(ask(), "dana", "ann", dial, "danaf", NOW))  # tz cannot tell who the person is here
        self.assertIsNone(covered(ask(), "bob", "ann", dial, "danaf", NOW, ("danaf",)))  # a name the dial does not list
        self.assertIsNone(covered(ask(), "dana", "danaf", dial, "danaf", NOW, ("danaf",)))  # the person's own ask
        self.assertEqual(covered(ask(), "boss", "ann", dial, "dana", NOW, ("dana", "danaf")), "autopilot")  # the person's page sends as dana, their terminal as danaf
        self.assertIsNone(covered(ask(), "boss", "danaf", dial, "dana", NOW, ("dana", "danaf")))
        self.assertIsNone(covered(ask(), "dana", "ann", dial + "\nnames: bob", "danaf", NOW, ("danaf",)))  # a line twice is no dial
        self.assertEqual(level(dial + "\nnames: bob", NOW), "ask")

    def test_the_record_reads_back(self) -> None:
        self.assertEqual(auto_key("ann", []), "proposal/auto-ann-1")
        self.assertEqual(auto_key("ann", ["proposal/auto-ann-1", "proposal/auto-ann-7", "proposal/auto-ann-x", "proposal/auto-annie-9"]), "proposal/auto-ann-8")
        body = auto_body(ask("choice"), "autopilot", "dana")
        self.assertEqual(body, "auto: autopilot for dana\n\nRebuild the daemon from the trunk?\n\nkind: choice\nrecommend: Rebuild it\nundo: start the old build again")
        self.assertEqual(auto_read(body), {"level": "autopilot", "for": "dana", "question": "Rebuild the daemon from the trunk?", "kind": "choice", "recommend": "Rebuild it", "undo": "start the old build again"})
        for other in ("", None, "Dana said yes", "auto: full for dana\n\n" + ask(), "auto: review\n\n" + ask(), "auto: review for dana\n\nno fields here", body.replace("auto: ", "auto ")):
            self.assertIsNone(auto_read(other), other)


class AutoCli(unittest.TestCase):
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

    def test_with_the_dial_on_a_safe_ask_is_recorded_and_not_sent(self) -> None:
        self.tz("dana", "brief", "--keep")
        sent = self.tz("ann", "ask", "dana", "Rebuild the daemon?", "--kind", "local", *ASK)  # no dial yet: it waits for dana
        self.assertIn("ok put ask/dana/ann-1", sent.stdout, sent.stderr)
        self.assertIn("Rebuild the daemon?", self.tz("dana", "recv").stdout)

        self.assertEqual(self.tz("dana", "put", "rule/autonomy", "level: autopilot").returncode, 0)
        auto = self.tz("ann", "ask", "dana", "Rebuild it again?", "--kind", "local", *ASK)
        self.assertEqual(auto.returncode, 0, auto.stderr)
        self.assertRegex(auto.stdout, r"^ok auto proposal/auto-ann-1 tz://askf/claim/\w+\nanswered by rule/autonomy \(autopilot\), not sent to dana: Rebuild it\n")
        self.assertIn("next: take that option now, no mail will come. Undo: start the old build again", auto.stdout + auto.stderr)
        self.assertNotIn("Rebuild it again?", self.tz("dana", "recv").stdout)  # nothing reached dana
        self.assertNotIn("ask/dana/ann-2", self.tz("dana", "get", "ask/").stdout)
        record = self.tz("dana", "get", "proposal/auto-ann-1", "--raw").stdout
        self.assertEqual(auto_read(record), {"level": "autopilot", "for": "dana", "question": "Rebuild it again?", "kind": "local", "recommend": "Rebuild it", "undo": "start the old build again"})
        self.assertIn("ok auto proposal/auto-ann-2 ", self.tz("ann", "ask", "dana", "Take the short name?", "--kind", "choice", *ASK).stdout)

        for kind in ("push", "merge", "deploy", "release", "spend"):  # these wait for dana at every level
            held = self.tz("ann", "ask", "dana", f"May I {kind}?", "--kind", kind, *ASK)
            self.assertIn("ok put ask/dana/ann-", held.stdout, held.stderr)
            self.assertNotIn("ok auto", held.stdout)
        no_undo = self.tz("ann", "ask", "dana", "Drop the old logs?", "--kind", "local", "--recommend", "Drop them")
        self.assertIn("ok put ask/dana/ann-", no_undo.stdout, no_undo.stderr)
        got = self.tz("dana", "recv").stdout
        for text in ("May I push?", "May I spend?", "Drop the old logs?"):
            self.assertIn(text, got)

    def test_the_dial_counts_only_from_the_asked_seat_at_its_level_and_in_its_time(self) -> None:
        self.tz("dana", "brief", "--keep")
        self.assertEqual(self.tz("bob", "put", "rule/autonomy", "level: autopilot").returncode, 0)  # bob turns it on for dana
        self.assertIn("ok put ask/dana/ann-1", self.tz("ann", "ask", "dana", "Rebuild?", "--kind", "local", *ASK).stdout)

        self.assertEqual(self.tz("dana", "put", "rule/autonomy", "level: review").returncode, 0)
        self.assertIn("ok auto proposal/auto-ann-1 ", self.tz("ann", "ask", "dana", "Rebuild now?", "--kind", "local", *ASK).stdout)
        self.assertIn("ok put ask/dana/ann-2", self.tz("ann", "ask", "dana", "Short name?", "--kind", "choice", *ASK).stdout)  # review does not choose
        self.assertIn("ok put ask/bob/ann-1", self.tz("ann", "ask", "bob", "Rebuild yours?", "--kind", "local", *ASK).stdout)  # bob set no dial

        self.assertEqual(self.tz("dana", "put", "rule/autonomy", "level: autopilot\nuntil: 2020-01-01T00:00:00Z").returncode, 0)
        self.assertIn("ok put ask/dana/ann-3", self.tz("ann", "ask", "dana", "Rebuild late?", "--kind", "local", *ASK).stdout)  # dana is back
        self.assertEqual(self.tz("dana", "put", "rule/autonomy", "level: ask").returncode, 0)
        self.assertIn("ok put ask/dana/ann-4", self.tz("ann", "ask", "dana", "Rebuild once more?", "--kind", "local", *ASK).stdout)
        self.assertEqual(self.tz("dana", "put", "rule/autonomy", "level: autopilot").returncode, 0)
        self.assertIn("ok done rule/autonomy", self.tz("dana", "done", "rule/autonomy").stdout)  # closing the record turns it off too
        self.assertIn("ok put ask/dana/ann-5", self.tz("ann", "ask", "dana", "Rebuild after all?", "--kind", "local", *ASK).stdout)
        self.assertNotIn("proposal/auto-ann-2", self.tz("dana", "get", "proposal/auto-").stdout)  # one answer in this whole test

    @unittest.skipUnless(os_user(), "this account has no seat name of its own")
    def test_the_persons_seat_answers_for_the_name_agents_ask(self) -> None:
        me = str(os_user())
        self.tz("dana", "brief", "--keep")
        self.assertEqual(self.tz("bob", "put", "rule/autonomy", "level: autopilot\nnames: dana").returncode, 0)  # an agent seat names dana
        self.assertIn("ok put ask/dana/ann-1", self.tz("ann", "ask", "dana", "Rebuild?", "--kind", "local", *ASK).stdout)
        self.assertEqual(self.tz(me, "put", "rule/autonomy", "level: autopilot\nnames: dana").returncode, 0)  # the person does
        auto = self.tz("ann", "ask", "dana", "Rebuild now?", "--kind", "local", *ASK)
        self.assertIn("ok auto proposal/auto-ann-1 ", auto.stdout, auto.stderr)
        self.assertIn("not sent to dana: Rebuild it", auto.stdout)
        self.assertEqual((auto_read(self.tz("dana", "get", "proposal/auto-ann-1", "--raw").stdout) or {}).get("for"), "dana")
        self.assertIn("ok put ask/bob/ann-1", self.tz("ann", "ask", "bob", "Rebuild yours?", "--kind", "local", *ASK).stdout)  # bob is not named
        with open(os.path.join(os.path.dirname(fleet_log_path("askf", self.home)), "page.json"), "w") as f:  # what `tz fleet --me kim` keeps
            json.dump({"me": "kim"}, f)
        self.assertEqual(self.tz("kim", "put", "rule/autonomy", "level: autopilot\nnames: bob").returncode, 0)
        self.assertIn("ok auto proposal/auto-ann-2 ", self.tz("ann", "ask", "bob", "Rebuild yours now?", "--kind", "local", *ASK).stdout)


if __name__ == "__main__":
    unittest.main()
