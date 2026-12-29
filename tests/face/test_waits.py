"""A report that says it waits on the person asks nobody, so tz tells its writer to ask. The rule on plain text, then the real CLI on a throwaway fleet."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from tz.cli.waits import asks_already, waits_on
from tz.daemon import autostart
from tz.daemon.lifecycle import stand_stop
from tz.daemon.paths import fleet_log_path

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))


class Rule(unittest.TestCase):
    def test_a_report_that_waits_on_the_person_is_seen(self) -> None:
        for text, says in {  # as agents wrote them, with the names and the subjects changed
            "Two commits need Ada's yes before a push, since they change an exit code.": "Two commits need Ada's yes before a push, since they change an exit code.",
            "Then a second seat reviews it (1a2b3c4); a push needs Ada's word.": "a push needs Ada's word.",
            "main is green. The package upload needs Ada's own approval.": "The package upload needs Ada's own approval.",
            "One job runs. nova waits for Ada to say if it may merge.": "nova waits for Ada to say if it may merge.",
            "Ada has not said yes to the words yet, so show them first.": "Ada has not said yes to the words yet, so show them first.",
            "**Waiting on @ada** to pick a name": "Waiting on @ada to pick a name",
        }.items():
            self.assertEqual((waits_on(text, ("ada", "adal")) or ("", ""))[:2], ("ada", says), text)

    def test_a_yes_already_given_a_rule_and_a_quote_are_not_a_wait(self) -> None:
        for text in ("The fleet runs 1a2b3c4 on Ada's standing yes (proposal/ada-updates).", "PR 12 merged on Ada's yes.", "Nothing there waits for Ada any more.", "Nothing to do unless Ada asks.",
                     "It no longer needs Ada's yes.", "It was waiting for Ada.", "Every release needs Ada's yes.", "A push must wait for Ada.", "If it needs Ada's yes, ask.", "The page shows what waits on Ada.",
                     "The test looks for \"a push needs Ada's yes\".", "It matches `waits on Ada`.", "> needs Ada's word", "```\nneeds Ada's word\n```", "No seat waits for Ada.", "Merged once Ada said yes.",
                     "It waits for ada/main to build.", "It waits for ada to build.", "It waits for Adapter.", "It needs reed's yes.", "Next: Ada can try it.",
                     "Next: Ada picks the price; the coordinator asked.", "Next: the coordinator, once Ada has seen the page.", "It stays out until Ada answers.", ""):
            self.assertIsNone(waits_on(text, ("ada", "adal")), text)
        self.assertIsNone(waits_on("It needs Ada's yes.", ()))

    def test_a_report_that_names_its_question_or_is_a_row_on_the_page_is_left_alone(self) -> None:
        self.assertTrue(asks_already("status/x", "A push needs Ada's yes, asked in ask/ada/reed-4.", ("ada",)))
        self.assertTrue(asks_already("handback/x", "Built. Next: Ada merges it.", ("ada",)))
        self.assertFalse(asks_already("plan/x", "Built. Next: Ada merges it.", ("ada",)))
        self.assertFalse(asks_already("handback/x", "A push needs Ada's yes.", ("ada",)))


class Cli(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzw")
        self.home, self.repo = os.path.join(self.tmp, "home"), os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.check_call(["git", "-C", self.repo, "init", "-q"])
        self.tz("ada", "brief", "--keep")
        self.page(me="ada")

    def tearDown(self) -> None:
        try:
            stand_stop("waitf", home=self.home, wait=10)
        except Exception:
            pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def page(self, **kept: str) -> None:
        with open(os.path.join(os.path.dirname(fleet_log_path("waitf", self.home)), "page.json"), "w", encoding="utf-8") as f:  # what `tz fleet --me ada` keeps
            json.dump(kept, f)

    def tz(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("TZ_FLEET_HOME", "TZ_SESSION")}
        env |= {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "waitf", "TZ_AGENT": seat, "TZ_TELEMETRY": "0", "TZ_SEAT_FILE": os.path.join(self.home, f"seat-{seat}.json")}
        return subprocess.run([sys.executable, "-W", "error", "-m", "tz", *args], cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def put(self, key: str, text: str, seat: str = "reed") -> str:
        r = self.tz(seat, "put", key, text)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue(r.stdout.startswith(f"ok put {key} "), r.stdout)  # the record is written either way, and stdout is as before
        return r.stderr

    def test_the_writer_is_told_to_ask_until_a_question_is_open(self) -> None:
        said = "next: tz ask ada \"...\" --title \"...\" --waits \"...\" if this waits on ada: \"A push needs Ada's word.\". A report asks nobody\n"
        self.assertEqual(self.put("handback/x", "Built. A push needs Ada's word."), said)
        self.assertEqual(self.put("change/x", "A push needs Ada's word."), "next: tz get change/x\n")  # no place where an agent says where it stands
        self.assertEqual(self.put("handback/x", "Pushed on Ada's word."), "next: tz get handback/x\n")
        self.assertEqual(self.put("status/ada", "A push needs Ada's word.", "ada"), "next: tz get status/ada\n")  # the person's own note
        self.assertEqual(self.tz("reed", "ask", "ada", "Push it?").returncode, 0)
        self.assertEqual(self.put("status/reed", "A push needs Ada's word."), "next: tz get status/reed\n")
        self.assertEqual(self.put("status/nova", "A push needs Ada's word.", "nova"), said)  # reed's question is not nova's
        self.assertEqual(self.tz("ada", "send", "reed", "Yes.").returncode, 0)
        self.assertEqual(self.put("status/reed", "The release needs Ada's word."), said.replace("A push", "The release"))  # that one is answered

    def test_the_name_agents_use_leads_to_the_seat_that_reads(self) -> None:
        self.page(me="ada", also="lovelace")
        self.assertIn("next: tz ask ada ", self.put("plan/x", "Waiting on Lovelace to pick a name."))

    def test_an_agent_on_mcp_reads_it_in_the_reply(self) -> None:
        from tz.mcp import stdio

        env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")} | {"TZ_AGENT": "reed", "TZ_TELEMETRY": "0", "TZ_HOME": self.home}
        with mock.patch.dict(os.environ, env, clear=True):
            got = stdio.day0_call("put", {"key": "plan/x", "fact": "It costs money and needs Ada's yes.", "about": []}, "waitf", self.home)
        self.assertIn("next: tz ask ada ", got["content"][0]["text"])


class Names(unittest.TestCase):
    def test_a_name_that_is_a_word_is_no_name(self) -> None:
        with tempfile.TemporaryDirectory() as home, mock.patch.object(autostart, "os_user", return_value="root"), mock.patch.object(autostart, "first_name", return_value="ada"):
            self.assertEqual(autostart.person_names("f", home), ("ada",))
