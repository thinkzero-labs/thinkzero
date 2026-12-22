"""The one Needs you list: what needs the person, a preview before each send, a tracker after it, and what tz handled alone."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from tz.cli import handoff
from tz.cli.asks import with_fields
from tz.core.fleet import State
from tz.core.log import encode_line
from tz.daemon.paths import fleet_log_path
from tz.web import needs
from tz.web.page import Demo, Local, Refused, World, make, wire_say

SRC = str(Path(__file__).resolve().parents[2] / "src")


class View(unittest.TestCase):
    def setUp(self) -> None:
        self.d = Demo(tempfile.mkdtemp(prefix="tz-view-test-"))
        self.w = World(self.d.path, Local(self.d.folder / "local.json"), Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")

    def tearDown(self) -> None:
        shutil.rmtree(self.d.folder, ignore_errors=True)

    def f(self) -> needs.Fleet:
        return self.w.fleet_read()

    def row(self, kind: str, seat: str | None = None) -> dict:
        return next(r for r in self.f().needs() if r["kind"] == kind and (seat is None or seat in r["seats"]))

    def act(self, **data: str) -> dict:
        return needs.act(data, self.f, self.d.say, self.w.set_aside)

    def test_each_kind_of_need_shows_with_buttons_that_name_seats(self) -> None:
        f = self.f()
        self.assertEqual({r["kind"] for r in f.needs()}, {"clash", "handoff", "answer", "sync", "record", "thread", "turn", "mention"})
        clash = self.row("clash")
        self.assertEqual([o["label"] for o in clash["options"]], ["claude first", "reed first"])
        self.assertEqual(clash["files"], ["src/ledger/export.py"])
        handoff = self.row("handoff", "kai")
        self.assertEqual([o["label"] for o in handoff["options"]], ["Ask coordinator to resume", "Ask kai"])
        msg = handoff["options"][0]["messages"][0]
        self.assertEqual((msg["to"]["seat"], msg["to"]["state"], msg["ask"]), ("coordinator", "active", True))
        self.assertIn("tz ask kai", msg["text"])
        self.assertIn("keeps the work", handoff["sub"])  # a quiet seat is unknown: it keeps its work
        both = next(r for r in f.needs() if r["kind"] == "answer" and len(r["seats"]) == 2)
        self.assertEqual((both["seats"], both["options"][0]["label"]), (["nova", "claude"], "Answer both"))
        self.assertEqual(f.view()["coordinator"]["seat"], "coordinator")
        self.assertEqual(len(f.handled()), 3)  # two closed asks and one seat tz closed

    def test_a_send_moves_the_row_to_sent_and_only_its_own_replies_count(self) -> None:
        clash = self.row("clash")
        got = self.act(op="send", id=clash["id"], option=clash["options"][0]["id"])
        self.assertEqual(len(got["sent"]), 2)
        f = self.f()
        self.assertNotIn(clash["id"], [r["id"] for r in f.needs()])
        t = f.tracker()[0]
        reed = next(p for p in t["people"] if p["seat"] == "reed")
        self.assertEqual((reed["seen"], reed["replied"], reed["acted"], t["undo"]), (False, False, False, True))
        self.d.read("reed", reed["mid"])
        self.d.note("reed", "status/reed", "Fixing unrelated docs. Demo record.", 0)  # other work is not progress
        self.d.ev("check.run", dict(commit="c0ffee", check="unit", ok=True, passed=3, failed_ids=[], seconds=1.0), "reed")
        reed = next(p for p in self.f().tracker()[0]["people"] if p["seat"] == "reed")
        self.assertEqual((reed["seen"], reed["replied"], reed["acted"]), (True, False, False))
        address = f"tz://demo/msg/{reed['mid']}"
        self.d.msg("reed", "ada", "Paused.", re=reed["mid"])
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Waiting on claude. Demo record.", key="status/reed", cites=[address]), "reed")
        reed = next(p for p in self.f().tracker()[0]["people"] if p["seat"] == "reed")
        self.assertEqual((reed["replied"], reed["acted"]), (True, True))
        self.assertFalse(self.f().tracker()[0]["undo"])
        with self.assertRaises(Refused) as e:
            self.act(op="undo", id=clash["id"])
        self.assertEqual(e.exception.code, "read")

    def test_a_quiet_seat_that_nothing_wakes_and_that_owes_a_read_waits_for_the_person_to_drive(self) -> None:
        says = lambda seat="kai": next(a["drive"] for a in self.w.view()["agents"] if a["seat"] == seat)
        self.assertEqual(says(), "")  # nobody looked at who listens, so the page does not guess
        self.w.ears = set
        self.assertRegex(says(), r"^1 ask unread, for \d+ min\. Its session is not listening\.")
        self.assertEqual(says("nova"), "")  # quiet, and it owes nothing
        self.w.ears = lambda: {"kai"}
        self.assertEqual(says(), "")
        self.w.ears = set
        mid = next(m["id"] for m in self.w.state.messages.messages.values() if m["target"] == "kai" and m["ask"])
        self.d.read("kai", mid, 1200)  # it knows, so it is not stuck on being woken
        self.assertEqual(says(), "")

    def test_an_agent_that_asks_the_person_or_holds_a_task_keeps_its_place(self) -> None:
        self.assertTrue(next(a["task"] for a in self.w.view()["agents"] if a["seat"] == "kai"))
        self.d.join("copper", "cursor")
        self.d.msg("copper", self.d.ME, "Which logo?", ask=True, ago=2 * 86400)
        f = self.f()
        f.s.heard["copper"] = f.s.messages.messages[f"m{self.d.mid}"]["t"]
        self.assertIn("copper", [a["seat"] for a in f.view()["agents"]])
        self.assertNotIn("copper", [a["seat"] for a in f.seats()])
        row = next(r for r in f.view()["needs"] if r["seats"] == ["copper"])
        needs.act(dict(op="send", id=row["id"], option="answer", text="The blue one."), lambda: f, self.d.say, lambda _: None)
        f = self.f()
        f.s.heard["copper"] = time.time() - 2 * 86400
        self.assertFalse([r for r in f.needs() if r["seats"] == ["copper"]])
        self.assertIn("copper", [a["seat"] for a in f.view()["agents"]])  # still there to send a correction

    def test_an_agent_quiet_for_days_with_only_a_task_stays_listed(self) -> None:
        f = self.f()
        f.s.heard["kai"], f.grants = f.now - 8 * 86400, {}
        self.assertIn("kai", [a["seat"] for a in f.seats()])
        f.s.tasks.open_held.clear()
        self.assertNotIn("kai", [a["seat"] for a in f.seats()])

    def test_only_an_old_ask_counts_and_the_words_fit_the_harness(self) -> None:
        self.w.ears = set
        self.d.join("copper", "cursor")
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Reading. Demo record.", key="status/copper"), "copper", 3000)
        says = lambda: next((a["drive"] for a in self.w.view(time.time() + 1800)["agents"] if a["seat"] == "copper"), None)
        self.d.msg("nova", "copper", "A note. Demo record.", ago=2400)
        self.assertEqual(says(), "")  # nobody waits on a note
        self.d.msg("nova", "copper", "Is the build done?", ask=True)
        self.d.msg("claude", "copper", "May I take the build?", ask=True)
        now = next(a["drive"] for a in self.w.view(time.time() + 600)["agents"] if a["seat"] == "copper")
        self.assertEqual(now, "")  # ten minutes is not long
        self.assertRegex(says(), r"^2 asks unread, the oldest for \d+ min\. Nothing on this computer can wake it\. Open its window")

    def test_ask_coordinator_to_resume_records_an_ask_and_kai_keeps_its_work(self) -> None:
        handoff = self.row("handoff", "kai")
        got = self.act(op="send", id=handoff["id"], option="handoff")
        self.assertEqual(len(got["sent"]), 1)
        f = self.f()
        rec = [r for r in f.s.claims.claims.values() if r["active"] and str(r["key"]).startswith("ask/coordinator/ada-")]
        self.assertEqual(len(rec), 1)
        person = f.tracker()[0]["people"][0]
        self.assertEqual((person["seat"], person["queued"], person["replied"]), ("coordinator", True, False))
        self.assertIn("tests/ledger/test_export.py", f.grants["kai"])  # nothing moved: kai still holds its file
        n = self.d.n
        with self.assertRaises(Refused):
            self.act(op="send", id=handoff["id"], option="handoff")  # a second click writes nothing
        self.assertEqual(self.d.n, n)
        self.act(op="undo", id=handoff["id"])  # taking it back closes the ask record too
        self.assertFalse([r for r in self.f().s.claims.claims.values() if r["active"] and str(r["key"]).startswith("ask/coordinator/ada-")])

    def test_a_preview_binds_its_recipient_and_text(self) -> None:
        handoff = self.row("handoff", "kai")
        self.d.note("nova", "role/builder", "reed kai", 0)  # old role notes change nothing: buttons name seats
        self.assertEqual(self.row("handoff", "kai")["id"], handoff["id"])
        self.d.note("kai", "status/kai", "Back on it.", 0)  # the seat acted, so the row is gone and the old preview is refused
        with self.assertRaises(Refused) as e:
            self.act(op="send", id=handoff["id"], option="handoff")
        self.assertEqual(e.exception.code, "moved")

    def test_only_identical_questions_share_an_answer(self) -> None:
        for seat, sha in [("reed", "ab593dd"), ("kai", "f9545aa")]:
            self.d.msg(seat, "ada", f"Push the billing branch at {sha} and open a pull request?", ask=True)
        for r in self.f().needs():
            if r["kind"] == "answer":
                self.assertFalse({"reed", "kai"} <= set(r["seats"]))
        self.assertTrue(needs.same_question("Ship it behind a flag?", "  ship it behind a  FLAG"))

    def test_a_note_to_a_seat_does_not_answer_its_ask(self) -> None:
        clash = self.row("clash")
        self.act(op="send", id=clash["id"], option=clash["options"][0]["id"])  # claude is told to go first. claude's ask to ada stays open
        both = next(r for r in self.f().needs() if r["kind"] == "answer" and len(r["seats"]) == 2)
        self.assertIn("claude", both["seats"])

    def test_answer_both_closes_both_asks_and_cannot_be_taken_back(self) -> None:
        both = next(r for r in self.f().needs() if r["kind"] == "answer" and len(r["seats"]) == 2)
        with self.assertRaises(Refused):
            self.act(op="send", id=both["id"], option="answer", text="  ")
        self.act(op="send", id=both["id"], option="answer", text="Behind a flag for one week.")
        self.w.read()
        s = self.w.state.messages
        self.assertEqual(s.open_asks.get("ada", set()) & {m for m in s.messages if s.messages[m]["from"] in ("nova", "claude")
                                                           and "CSV" in str(s.messages[m]["body"])}, set())
        self.assertFalse(self.f().tracker()[0]["undo"])

    def test_undo_takes_back_an_unread_send_and_the_row_returns(self) -> None:
        sync = self.row("sync")
        self.act(op="send", id=sync["id"], option="sync")
        self.assertNotIn(sync["id"], [r["id"] for r in self.f().needs()])
        self.assertEqual(len(self.act(op="undo", id=sync["id"])["cancelled"]), 1)
        self.assertIn(sync["id"], [r["id"] for r in self.f().needs()])
        self.assertEqual(self.f().tracker(), [])

    def test_a_row_that_changed_is_not_sent(self) -> None:
        with self.assertRaises(Refused) as e:
            self.act(op="send", id="0" * 12, option="sync")
        self.assertEqual(e.exception.code, "moved")
        for bad in (dict(op="send"), dict(op="send", id="../x", option="a"), dict(op="drop", id="0" * 12), dict(op="send", id="0" * 12, option=1)):
            with self.assertRaises(Refused):
                needs.act(bad, self.f, self.d.say, self.w.set_aside)

    def test_one_file_in_two_worktrees_is_not_a_choice_for_the_person(self) -> None:
        clashes = lambda: {f for r in self.f().needs() if r["kind"] == "clash" for f in r["files"]}
        before = clashes()
        self.d.grant("kai", "src/a.py", 0, "/w/one")
        self.d.grant("iris", "src/a.py", 0, "/w/two")
        self.assertEqual(clashes(), before)
        agents = {a["seat"]: a for a in self.f().seats()}
        self.assertEqual((agents["kai"]["apart"], agents["iris"]["apart"], agents["kai"]["clash"]), (["iris"], ["kai"], False))
        self.d.grant("nova", "src/a.py", 0, "/w/two")  # the same checkout as iris: that one is a choice
        row = next(r for r in self.f().needs() if r["files"] == ["src/a.py"])
        self.assertEqual(row["seats"], ["iris", "nova"])
        self.d.grant("reed", "src/b.py", 0, "/w/one")
        self.d.grant("nova", "src/b.py", 0)  # a claim that names no checkout may be in the same one
        self.assertIn("src/b.py", clashes())

    def test_before_the_first_agent_the_page_says_how_to_open_one(self) -> None:
        self.assertIsNone(self.w.view()["start"])
        folder = Path(tempfile.mkdtemp(prefix="tz-view-new-"))
        self.addCleanup(shutil.rmtree, folder, ignore_errors=True)
        log = folder / "log.jsonl"
        tools = [dict(name="claude", label="Claude Code", command="claude"), dict(name="cursor", label="Cursor", command="")]
        with log.open("wb") as f:
            f.write(encode_line({**json.loads(self.d.path.read_bytes().splitlines()[0]), "fleet": "new"}))
        w = World(log, Local(folder / "local.json"), "new", "ada")
        handoff.register(str(folder), "/w/my shop")
        with mock.patch("tz.hooks.install.open_commands", return_value=tools):
            v = w.view()
        self.assertEqual((v["start"]["repo"], [t["command"] for t in v["start"]["tools"]]), ("my shop", ["cd '/w/my shop' && claude", ""]))
        self.assertIsNone(v["coordinator"])  # none is set up, so the page names none

    def test_an_active_agent_offers_sync_and_a_quiet_one_also_resume(self) -> None:
        agents = {a["seat"]: a for a in self.f().seats()}
        self.assertEqual([o["id"] for o in agents["claude"]["row"]["options"]], ["write", "sync"])
        self.assertEqual([o["id"] for o in agents["kai"]["row"]["options"]], ["write", "sync", "handoff"])
        self.assertTrue(agents["claude"]["clash"] and agents["reed"]["clash"])
        self.assertTrue(any(t["mark"] == "check" for t in agents["claude"]["ticks"]))

    def test_a_plan_from_tz_me_shows_when_there_is_no_status(self) -> None:
        plan = lambda seat: next(a["plan"] for a in self.f().seats() if a["seat"] == seat)
        self.assertEqual(plan("reed"), "")
        self.d.note("reed", "seat/reed", "harness: claude\nplan: Fix the export header.", 0)
        self.assertEqual(plan("reed"), "Fix the export header")
        self.d.note("reed", "status/reed", "Export header fixed.", 0)
        self.assertEqual(plan("reed"), "Export header fixed")

    def test_it_does_not_matter_sets_the_row_aside_here_only(self) -> None:
        sync = self.row("sync")
        n = self.d.n
        self.assertEqual(self.act(op="send", id=sync["id"], option="skip")["sent"], [])
        self.assertEqual(self.d.n, n)  # nothing written to the fleet
        self.assertNotIn(sync["id"], [r["id"] for r in self.f().needs()])

    def turns(self, called: str = "") -> list[str]:
        self.w.local.apply(dict(op="also", name=called or Demo.ME), self.w)
        w = World(self.d.path, self.w.local, Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        return [r["record"]["key"] for r in w.fleet_read().needs() if r["kind"] == "turn"]

    def test_another_name_counts_once_the_person_says_it_is_theirs(self) -> None:
        w = World(self.d.path, self.w.local, Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo", hint="dana")
        self.d.note("reed", "handback/dana", "Done. Next: Dana merges #7. Demo record.", 0)
        self.d.note("reed", "proposal/dana-ship", "Ship it. Demo record.", 0)
        got = lambda: (any(r["record"] and r["record"]["key"] == "handback/dana" for r in w.view()["needs"]), any(d["key"] == "proposal/dana-ship" for d in w.view()["decisions"]))
        self.assertEqual((got(), w.view()["local"]["hint"]), ((False, False), "dana"))  # asked, not guessed
        for bad in ("", "a b", "../x", "human", 7):
            with self.assertRaises(Refused):
                w.local.apply(dict(op="also", name=bad), w)
        w.local.apply(dict(op="also", name="Dana"), w)
        self.assertEqual((got(), w.view()["local"]["also"]), ((True, True), "dana"))
        w.local.apply(dict(op="also", name=Demo.ME), w)
        self.assertEqual(got(), (False, False))

    def test_one_thing_is_one_row_however_many_places_name_it(self) -> None:
        rows = self.f().rows()
        self.assertEqual(len({r["id"] for r in rows}), len(rows))
        refs = [ref for r in rows for ref in set(r["refs"])]
        self.assertEqual(len(set(refs)), len(refs), "two rows are about the same message or record")
        mid = self.d.msg("reed", "ada", "Rename the export column?", ask=True)
        mid = mid["mid"] if isinstance(mid, dict) else mid or f"m{self.d.m}"
        before = len(self.f().needs())
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Rename the export column? Demo record.", key="ask/ada/reed-1",
                                cites=[f"tz://demo/msg/{mid}"]), "reed")  # what tz ask --record-ask writes beside its message
        f = self.f()
        self.assertEqual(len(f.needs()), before)
        row = next(r for r in f.needs() if "Rename the export column" in r["sub"])
        self.assertEqual((row["kind"], row["record"]["key"], row["options"][0]["id"]), ("answer", "ask/ada/reed-1", "answer"))  # the row that can answer wins

    def test_an_ask_that_says_what_it_would_do_can_be_answered_yes(self) -> None:
        words = "Publish 2.7?\nThe suite passed."
        for who, more in (("reed", dict(kind="release", recommend="publish it now", undo="yank it")), ("kai", dict(kind="release", recommend="wait a day")), ("claude", {}), ("nova", {})):
            self.d.msg(who, "ada", with_fields(words, **more), ask=True)
        rows = {tuple(r["seats"]): r for r in self.f().needs() if r["kind"] == "answer" and "Publish 2.7" in r["sub"]}
        self.assertEqual(set(rows), {("reed",), ("kai",), ("claude", "nova")})  # the same question with another suggestion is another question
        reed, both = rows["reed",], rows["claude", "nova"]
        self.assertEqual(reed["asks"], dict(text=words, kind="release", recommend="publish it now", undo="yank it"))
        self.assertEqual((reed["sub"], [o["label"] for o in reed["options"]]), ("Publish 2.7? The suite passed.", ["Yes", "Answer", "Set aside"]))
        self.assertEqual((both["asks"], [o["id"] for o in both["options"]]), (dict(text=words), ["answer", "skip"]))
        [mid] = self.act(op="send", id=reed["id"], option="yes")["sent"]
        f = self.f()
        said = f.s.messages.messages[mid]
        self.assertEqual((said["target"], said["body"]), ("reed", "Yes: publish it now"))
        self.assertIsNotNone(f.s.messages.messages[said["re"].rsplit("/", 1)[-1]]["answered_by"])
        self.assertNotIn(reed["id"], {r["id"] for r in f.needs()})
        self.assertIn(rows["kai",]["id"], {r["id"] for r in f.needs()})

    def test_the_one_list_has_what_only_one_old_page_showed(self) -> None:
        rows = {r["kind"]: r for r in self.f().needs()}
        self.assertIn("src/ledger/export.py", rows["clash"]["title"])  # only /view showed file clashes
        self.assertTrue(rows["thread"]["href"].startswith("#/t/"))  # only / showed stopped threads
        self.assertTrue(rows["record"]["record"]["key"])
        self.assertEqual([o["id"] for o in rows["turn"]["options"]], ["answer", "skip"])
        for kind in ("thread", "record", "turn", "mention"):
            self.assertEqual([(o["id"], o["messages"]) for o in rows[kind]["options"] if o["id"] != "answer"], [("skip", [])])  # nothing to send, so nothing is sent
            n = self.d.n
            self.assertEqual(self.act(op="send", id=rows[kind]["id"], option="skip")["sent"], [])
            self.assertEqual(self.d.n, n)

    def test_a_handback_that_names_the_person_next_is_a_row_read_from_text(self) -> None:
        row = self.row("turn")
        self.assertEqual(row["title"], "Next: Ada picks the flag name, then Claude merges")
        self.assertEqual(row["sub"], "Read from handback/demo-csv-flag, not a sent ask. iris has closed, so your answer goes to coordinator")
        yes = ["Done. Next: Ada merges.", "Done.\nNext actor: Ada, read it.", "Done. Next is Ada: pick one.", "Done. Next is Ada's: push it.", "Done. Who acts next: Ada.",
               "Done. Ada acts next.", "All green. " * 600 + "Next: Ada merges.",
               "Done.\n**Next:** Ada merges.", "Done.\n- Next: Ada merges.", "Done. Next: @ada merges.",
               "Done. Waiting on Ada: go or no-go.", "Done.\n- **Open for Ada:** the flag name.", "Done. Left for Ada: delete the old copy.", "Done. Needs Ada: a cap for the run."]
        no = ["Done. Next: Ada can try the preview.", "Done. Next: reed reviews, then Ada merges.", "Merged on Ada's word.", "Done. Next: Ada's branch gets a review from reed.",
              "Done. Next: Adam merges.", "Done. Ada may want to look.", "Next steps are in the doc Ada wrote.",
              "Next: ada-like errors for tz get.", "Next: human eval by reed.", "Done. Next: Ada does not need to act.",
              "Done. Open for Ada: none.", "Done. Open for Ada: **none**.", "Done.\n**Open for Ada:** none", "Done. Open for Ada: (none).", "Done. Waiting on Ada: no open questions.", "Done. Waiting on Ada: nothing.", "Shipped while waiting on Ada: it took a day.", "A pass for Ada: the numbers.", "Done. Open for Adam: the name."]
        for n, text in enumerate(yes + no):
            self.d.note("reed", f"handback/t{n}", text, 0)
        self.assertEqual(sorted(k for k in self.turns() if k.startswith("handback/t")), sorted(f"handback/t{n}" for n in range(len(yes))))

    def test_a_handback_row_leaves_when_the_log_shows_it_is_over(self) -> None:
        key = "handback/demo-csv-flag"
        self.assertEqual(self.turns(), [key])
        old = self.row("turn")["refs"][0]
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Ada picked the name. Next: reed merges. Demo record.", key=key, replaces=old), "iris")
        self.assertEqual(self.turns(), [])
        self.d.note("iris", "handback/pr", "Ready. Next: Ada merges lab/cli#12 and lab/cli#13. Demo record.", 0)
        self.d.note("reed", "watch-fired/pr12", "lab/cli#12 is merged. Demo record.", 0)
        self.d.note("reed", "watch-fired/other", "lab/site#13 is merged. Demo record.", 0)  # the same number in another repo
        self.assertEqual(self.turns(), ["handback/pr"])  # one of the two is still open
        self.d.note("reed", "watch-fired/pr13", "lab/cli#13 is merged. Demo record.", 0)
        self.assertEqual(self.turns(), [])
        self.d.note("iris", "handback/bare", "Ready. Next: Ada merges #12. Demo record.", 0)  # which repo? keep it
        self.assertEqual(self.turns(), ["handback/bare"])
        self.d.note("iris", "handback/own", "#14 merged since. Next: Ada merges #14. Demo record.", 0)
        self.assertEqual(self.turns(), ["handback/bare"])
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        self.d.note("iris", "handback/name", "Ready. Next: Ada names it. Demo record.", 0)
        rec = next(r for r in self.f().s.claims.claims.values() if r["active"] and r["key"] == "handback/name")
        self.d.ev("claim", dict(kind="decision", id=str(self.d.n + 1), priority="low", body="Ada: call it ledger. Demo record.", key="proposal/ada-name", cites=[rec["address"]]), "nova")
        self.assertEqual(self.turns(), [])  # the person's recorded answer cites it

    def test_an_answer_to_a_handback_reaches_its_author_and_is_filed(self) -> None:
        self.d.note("reed", "handback/price", "Done. Next: Ada picks the price. Demo record.", 0)
        row = self.row("turn", "reed")
        o = row["options"][0]
        self.assertEqual(([m["to"]["seat"] for m in o["messages"]], o["messages"][0]["text"], bool(o["messages"][0].get("ask"))), (["reed"], "On handback/price: ", False))
        for text, why in (("", "empty"), ("AKIA" + "ABCDEFGHIJKLMNOP", "secret")):
            n = self.d.n
            with self.assertRaisesRegex(Refused, why):
                self.act(op="send", id=row["id"], option="answer", text=text)
            self.assertEqual(self.d.n, n)
        got = self.act(op="send", id=row["id"], option="answer", text="40 dollars.\nNo more.")
        f = self.f()
        m = f.s.messages.messages[got["sent"][0]]
        self.assertEqual((m["target"], m["body"], m["ask"]), ("reed", "On handback/price: 40 dollars. No more.", False))
        rec = next(r for r in f.s.claims.claims.values() if r["active"] and r["key"] == o["record"]["key"])
        self.assertEqual((rec["agent"], rec["body"], rec["cites"]), (self.d.ME, m["body"], [o["record"]["cites"], m["address"]]))
        self.assertTrue(rec["key"].startswith("proposal/ada-price-"))
        self.assertNotIn("handback/price", self.turns())
        self.assertFalse(next(t for t in f.tracker() if t["id"] == row["id"])["undo"])
        with self.assertRaisesRegex(Refused, "stands"):
            self.act(op="undo", id=row["id"])  # the record would still say it, seen or not

    def test_a_question_that_is_only_a_record_takes_an_answer(self) -> None:
        key = "ask/ada/nova-1"
        row = self.row("record")
        o, skip = row["options"]
        self.assertEqual((row["record"]["key"], o["id"], o["messages"][0]["to"]["seat"], o["messages"][0]["text"], skip["id"]), (key, "answer", "nova", f"On {key}: ", "skip"))
        got = self.act(op="send", id=row["id"], option="answer", text="Approved.")
        f = self.f()
        m = f.s.messages.messages[got["sent"][0]]
        self.assertEqual((m["target"], m["body"], m["ask"], got["filed"]), ("nova", f"On {key}: Approved.", False, True))
        rec = next(r for r in f.s.claims.claims.values() if r["active"] and r["key"] == o["record"]["key"])
        self.assertEqual((rec["agent"], rec["key"].startswith("proposal/ada-ada-nova-1-"), rec["cites"]), (self.d.ME, True, [row["refs"][0], m["address"]]))
        listed = lambda: [r["record"]["key"] for r in self.f().needs() if r["record"]]
        self.assertNotIn(key, listed())
        self.w.local.save(dict(self.w.local.BLANK))
        self.assertNotIn(key, listed())  # the record ends it for everyone, not a note on this machine
        self.d.note("nova", key, "Approve Stage 3 too? Demo record.", 0)
        self.assertIn(key, listed())  # asked again since

    def test_a_recorded_question_whose_author_closed_goes_to_the_coordinator_and_stays_aside(self) -> None:
        self.d.note("kai", "needs/ada/budget", "Approve the 40 dollar run? Demo record.", 0)
        self.d.note("kai", "request/ada/name", "Which name? Demo record.", 0)
        find = lambda key: next((r for r in self.f().needs() if r["record"] and r["record"]["key"] == key), None)
        self.act(op="send", id=find("request/ada/name")["id"], option="skip")
        self.d.close("kai")
        self.assertIsNone(find("request/ada/name"))
        row = find("needs/ada/budget")
        self.assertEqual((row["options"][0]["messages"][0]["to"]["seat"], row["sub"]), ("coordinator", "Asked by kai. kai has closed, so your answer goes to coordinator"))

    def test_an_answer_to_a_closed_author_is_a_question_to_the_coordinator(self) -> None:
        row = self.row("turn")
        got = self.act(op="send", id=row["id"], option="answer", text="Call it ledger.")
        m = self.f().s.messages.messages[got["sent"][0]]
        self.assertEqual((m["target"], m["ask"], m["body"]), ("coordinator", True, "iris has closed, so this comes to you. On handback/demo-csv-flag: Call it ledger."))
        self.assertEqual(self.turns(), [])

    def test_a_handback_that_is_replaced_refuses_the_old_answer(self) -> None:
        self.d.note("reed", "handback/price", "Done. Next: Ada picks the price. Demo record.", 0)
        old = self.row("turn", "reed")
        self.d.note("reed", "handback/price", "Done. Next: Ada picks the price and the date. Demo record.", 0)
        n = self.d.n
        with self.assertRaisesRegex(Refused, "moved"):
            self.act(op="send", id=old["id"], option="answer", text="40 dollars.")
        self.assertEqual(self.d.n, n)
        self.assertNotEqual(self.row("turn", "reed")["id"], old["id"])

    def test_pressing_again_after_a_lost_reply_sends_nothing_twice(self) -> None:
        def sends(who: str) -> int:
            return sum(m["from"] == self.d.ME and m["target"] == who for m in self.f().s.messages.messages.values())

        def lossy(lose: str):  # the first call of this kind lands, or never gets there, and the page hears nothing
            left = [lose]

            def say(calls):
                if left and calls[0][0] == left[0]:
                    left.clear()
                    self.d.say(calls)
                    raise RuntimeError("Unconfirmed")
                return self.d.say(calls)
            return say

        for author in ("reed", "claude"):
            self.d.note(author, "handback/" + author, "Done. Next: Ada picks the price. Demo record.", 0)
        self.d.note("kai", "handback/kai", "Done. Next: Ada picks the price. Demo record.", 0)
        self.d.close("kai")
        for kind, seat, to, lose in (("turn", "reed", "reed", "send"), ("turn", "claude", "claude", "publish"), ("turn", "iris", "coordinator", "send"), ("turn", "kai", "coordinator", "publish"), ("clash", "claude", "claude", "send")):
            row = self.row(kind, seat)
            o = row["options"][0]
            data = dict(op="send", id=row["id"], option=o["id"]) | (dict(text="Forty.") if o.get("write") else {})
            say, before = lossy(lose), sends(to)
            got = needs.act(data, self.f, say, self.w.set_aside)
            self.assertEqual((sends(to), len(set(got["sent"])), got["filed"]), (before + 1, len(o["messages"]), True if o.get("record") else None), (kind, seat, lose))
            if o.get("record"):
                self.assertEqual(sum(r["active"] and r["key"] == o["record"]["key"] for r in self.f().s.claims.claims.values()), 1)

    def test_words_that_went_out_but_could_not_be_filed_are_said_and_sent_once(self) -> None:
        def refuse(what: str, how: str):
            def say(calls):
                if calls[0][0] != what:
                    return self.d.say(calls)
                if how == "raise":
                    raise RuntimeError("Unconfirmed")
                return [dict(refused="no")]
            return say

        mine = lambda: [m["id"] for m in self.f().s.messages.messages.values() if m["from"] == self.d.ME]
        files = lambda: [r["key"] for r in self.f().s.claims.claims.values() if r["agent"] == self.d.ME and (r["key"] or "").startswith("proposal/")]
        for how in ("raise", "refuse"):
            self.d.note("reed", "handback/price", f"Done. Next: Ada picks the price, {how}. Demo record.", 0)
            row, n, was = self.row("turn", "reed"), len(mine()), files()
            data = dict(op="send", id=row["id"], option="answer", text="Forty.")
            with self.assertRaises(RuntimeError):
                needs.act(data, self.f, refuse("send", how), self.w.set_aside)
            self.assertEqual((len(mine()), files()), (n, was), "words that did not go out were filed")
            got = needs.act(data, self.f, refuse("publish", how), self.w.set_aside)
            self.assertEqual((got["sent"], got["filed"], len(mine())), (mine()[-1:], False, n + 1))
            f = self.f()
            self.assertNotIn(row["id"], {r["id"] for r in f.needs()})
            self.assertTrue(next(t for t in f.tracker() if t["id"] == row["id"])["undo"])
            self.act(op="undo", id=row["id"])
            self.assertIn(row["id"], {r["id"] for r in self.f().needs()})
            self.assertNotEqual(self.act(**data)["sent"], got["sent"])  # taken back, so the same words are a new message

    def test_the_same_words_to_one_agent_go_again_a_day_later(self) -> None:
        def sync(now: float) -> list[str]:
            f = self.w.fleet_read(now)
            return needs.act(dict(op="send", id=next(a["row"]["id"] for a in f.seats() if a["seat"] == "nova"), option="sync"), lambda: f, self.d.say, self.w.set_aside)["sent"]

        ids, later = sync(time.time()), needs.DAY + 60
        self.d.note("nova", "status/nova", "Still here. Demo record.", -later)
        ids += sync(time.time() + later)
        for n in range(220):
            self.w.set_aside(f"n:{n}")  # page.json keeps the last 200, so the notes of both sends are gone
        ids += sync(time.time() + later)
        self.assertEqual(len(set(ids)), 3)

    def test_a_closed_coordinators_own_handback_says_nothing_odd(self) -> None:
        self.d.note("coordinator", "handback/price", "Done. Next: Ada picks the price. Demo record.", 0)
        self.d.close("coordinator")
        [msg] = self.row("turn", "coordinator")["options"][0]["messages"]
        self.assertEqual((msg["to"]["seat"], msg["ask"], msg["text"]), ("coordinator", True, "On handback/price: "))

    def test_places_in_a_quota_are_no_clash(self) -> None:
        for n, who in enumerate(("nova", "claude")):
            self.d.ev("resource.tx", dict(op="acquire", id=f"q{n}", scope="suite/cli", mode="quota", capacity=3, holder=who, seat=self.d.seat[who],
                                          expires_ms=int((time.time() + 3600) * 1000), ttl_ms=3_600_000), who)
        self.assertNotIn(["suite/cli"], [r["files"] for r in self.f().needs() if r["kind"] == "clash"])

    def test_a_message_to_an_agent_is_a_notice_that_goes_once(self) -> None:
        agent = lambda who: next(a["row"] for a in self.f().seats() if a["seat"] == who)
        mine = lambda: [m for m in self.f().s.messages.messages.values() if m["from"] == self.d.ME and m["target"] == "claude"]
        row, n = agent("claude"), len(mine())
        self.d.note("claude", "status/claude", "On to the next step. Demo record.", 0)
        self.assertEqual(agent("claude")["id"], row["id"])  # its own work does not refuse words that are being typed

        def lost(calls):
            self.d.say(calls)
            raise RuntimeError("Unconfirmed")

        data = dict(op="send", id=row["id"], option="write", text="Use the new name.")
        needs.act(data, self.f, lost, lambda _: None)
        self.assertEqual((len(mine()), mine()[-1]["body"], mine()[-1]["ask"]), (n + 1, "Use the new name.", False))
        self.assertEqual([p["mid"] for t in self.f().tracker() if t["id"] == row["id"] for p in t["people"]], [mine()[-1]["id"]])  # nothing was noted here, and the list has it
        with self.assertRaisesRegex(Refused, "moved"):
            self.act(**data)  # it is out, so the same press again is not a second one
        self.act(op="send", id=agent("claude")["id"], option="write", text="Use the new name.")  # said again on purpose
        self.assertEqual(len(mine()), n + 2)
        with self.assertRaisesRegex(Refused, "secret"):
            self.act(op="send", id=agent("claude")["id"], option="write", text="AKIA" + "ABCDEFGHIJKLMNOP")
        self.d.close("kai")
        self.assertNotIn("write", [o["id"] for o in agent("kai")["options"]])

    def test_a_choice_stays_until_every_agent_it_goes_to_has_its_message(self) -> None:
        row = self.row("clash", "claude")
        o = row["options"][0]
        data = dict(op="send", id=row["id"], option=o["id"])
        mine = lambda: [m["target"] for m in self.f().s.messages.messages.values() if m["from"] == self.d.ME and m["key"] and row["id"] in m["key"]]
        for half in (lambda calls: [*self.d.say(calls[:1]), dict(refused="no")], lambda calls: self.d.say(calls[:0]) or [dict(refused="no")]):
            with self.assertRaises(RuntimeError):
                needs.act(data, self.f, half, lambda _: None)
            self.assertEqual((mine(), self.row("clash", "claude")["id"]), ([o["messages"][0]["to"]["seat"]], row["id"]))
        self.act(**data)  # only the half that is missing goes
        self.assertEqual(mine(), [m["to"]["seat"] for m in o["messages"]])
        self.assertNotIn(row["id"], {r["id"] for r in self.f().needs()})
        later = time.time() + needs.DAY + 60  # they meet on the file again, or still do. It asks again, and that choice is a new one
        for n, who in enumerate(row["seats"]):
            self.d.ev("resource.tx", dict(op="acquire", id=f"l{n}", scope=row["files"][0], mode="advisory", holder=who, seat=self.d.seat[who],
                                          expires_ms=int((later + 3600) * 1000), ttl_ms=3_600_000), who)
        again = next(r for r in self.w.fleet_read(later).needs() if r["kind"] == "clash" and r["files"] == row["files"])
        self.assertNotEqual(again["id"], row["id"])

    def test_half_of_each_order_never_pauses_both(self) -> None:
        row = self.row("clash", "claude")
        a, b = row["options"][:2]
        half = lambda calls: [*self.d.say(calls[:1]), dict(refused="no")]
        with self.assertRaises(RuntimeError):
            needs.act(dict(op="send", id=row["id"], option=a["id"]), self.f, half, self.w.set_aside)
        now = self.row("clash", "claude")
        self.assertEqual((now["id"], [o["id"] for o in now["options"]], now["sub"]), (row["id"], [a["id"]], "Only part of your choice went out. Send the rest."))
        with self.assertRaisesRegex(Refused, "moved"):  # from a window that still shows both
            self.act(op="send", id=row["id"], option=b["id"])
        self.act(op="undo", id=row["id"])
        self.assertEqual(self.row("clash", "claude")["options"], row["options"])

    def clash_at(self, later: float) -> dict | None:
        """The row for the same two seats on the same file at a later time, both still holding it."""
        for n, who in enumerate(("claude", "reed")):
            self.d.ev("resource.tx", dict(op="acquire", id=f"l{later}{n}", scope="src/ledger/export.py", mode="advisory", holder=who, seat=self.d.seat[who],
                                          expires_ms=int((later + 3600) * 1000), ttl_ms=3_600_000), who)
        return next((r for r in self.w.fleet_read(later).needs() if r["kind"] == "clash"), None)

    def act_later(self, hours: float, **data: str) -> dict:
        """The same press, landing in the log this many hours from now."""
        now = time.time()

        def say(calls: list) -> list:
            with mock.patch("tz.web.page.time.time", lambda: now + hours * 3600):
                return self.d.say(calls)
        return needs.act(data, self.f, say, self.w.set_aside)

    def test_a_choice_that_went_in_two_halves_rests_a_day_from_the_second(self) -> None:
        row, now = self.row("clash"), time.time()
        data = dict(op="send", id=row["id"], option=row["options"][0]["id"])
        with self.assertRaises(RuntimeError):
            needs.act(data, self.f, lambda calls: [*self.d.say(calls[:1]), dict(refused="no")], self.w.set_aside)
        self.act_later(23, **data)
        self.assertIsNone(self.clash_at(now + 25 * 3600))  # the first half is over a day old, the choice is not
        self.assertNotEqual(self.clash_at(now + 48 * 3600)["id"], row["id"])

    def test_a_choice_taken_back_and_made_again_rests_a_day_from_the_second(self) -> None:
        row, now = self.row("clash"), time.time()
        data = dict(op="send", id=row["id"], option=row["options"][0]["id"])
        self.act(**data)
        self.act(op="undo", id=row["id"])
        self.assertEqual(self.row("clash")["id"], row["id"])
        self.act_later(23, **data)
        self.assertIsNone(self.clash_at(now + 25 * 3600))

    def test_undo_says_whether_it_was_seen_or_is_an_answer(self) -> None:
        ask = next(r for r in self.f().needs() if r["kind"] == "answer")
        self.act(op="send", id=ask["id"], option="answer", text="Both.")  # nobody has seen it
        with self.assertRaisesRegex(Refused, "stands"):
            self.act(op="undo", id=ask["id"])
        clash = self.row("clash")
        sent = self.act(op="send", id=clash["id"], option=clash["options"][0]["id"])["sent"]
        self.d.read(self.f().s.messages.messages[sent[0]]["target"], sent[0])
        with self.assertRaisesRegex(Refused, "read"):
            self.act(op="undo", id=clash["id"])

    def test_a_question_that_waits_is_not_offered_again_until_a_day_later(self) -> None:
        listed = lambda f: [r["id"] for r in f.needs() if r["kind"] == "handoff" and r["seats"] == ["kai"]]
        agent = lambda: next(a["row"] for a in self.f().seats() if a["seat"] == "kai")
        for option, left in (("handoff", ["write", "sync"]), ("wait", ["write", "sync", "handoff"])):
            was, row = listed(self.f()), agent()
            self.assertEqual([o["id"] for o in row["options"]], ["write", "sync", "handoff"])
            sent = self.act(op="send", id=row["id"] if option == "handoff" else was[0], option=option)["sent"]
            self.assertEqual((listed(self.f()), [o["id"] for o in agent()["options"]]), ([], left))
            self.assertEqual(listed(self.w.fleet_read(time.time() + 7200)), [])  # its claim lapsed, and the question still waits
            f = self.w.fleet_read(time.time() + needs.DAY + 60)
            [back] = listed(f)  # no answer in a day, also when the one asked has closed since: it asks again
            self.assertNotEqual(needs.act(dict(op="send", id=back, option=option), lambda: f, self.d.say, lambda _: None)["sent"], sent)
            self.d.build()
            self.w.local.save(dict(self.w.local.BLANK))

    def test_a_handback_set_aside_stays_aside_when_its_author_closes(self) -> None:
        self.d.note("kai", "handback/price", "Done. Next: Ada picks the price. Demo record.", 0)
        self.act(op="send", id=self.row("turn", "kai")["id"], option="skip")
        self.assertNotIn("handback/price", self.turns())
        self.d.close("kai")
        self.assertNotIn("handback/price", self.turns())

    def test_a_row_id_moves_when_the_record_it_files_does(self) -> None:
        row = lambda key: needs.seal(dict(kind="turn", options=[dict(id="answer", messages=[], record=dict(key=key))]))["id"]
        self.assertNotEqual(row("proposal/ada-x-1"), row("proposal/dana-x-1"))

    def test_each_record_is_its_own_row_even_when_two_cite_one_ask(self) -> None:
        ask = next(r for r in self.f().needs() if r["kind"] == "answer" and len(r["seats"]) == 1)
        cite = lambda key, body: self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body=body, key=key, cites=[ask["refs"][0]]), "reed")
        cite("handback/a", "Next: Ada merges it. See handback/b. Demo record.")
        cite("handback/b", "Next: Ada picks the price. See handback/a. Demo record.")
        cite("needs/ada/budget", "Approve the 40 dollar run? Demo record.")
        self.assertLessEqual({"handback/a", "handback/b", "needs/ada/budget"}, {r["record"]["key"] for r in self.f().needs() if r["record"]})
        self.assertIn(ask["id"], [r["id"] for r in self.f().needs()])

    def test_an_ask_to_another_seat_offers_no_answer(self) -> None:
        self.d.msg("reed", "human", "Ship the CSV export behind a flag, or to everyone at once?", ask=True)  # the daemon lets only `human` answer this
        row = next(r for r in self.f().needs() if "only that seat can answer" in r["sub"])
        self.assertEqual((row["kind"], [o["id"] for o in row["options"]]), ("record", ["skip"]))
        self.assertEqual(next(r for r in self.f().needs() if r["kind"] == "answer" and len(r["seats"]) == 2)["seats"], ["nova", "claude"])

    def test_what_the_old_pages_set_aside_stays_aside_and_can_come_back(self) -> None:
        rows = {k: self.row(k) for k in ("record", "thread")}
        for r in rows.values():
            self.w.local.apply(dict(op="aside", id=r["was"], on=True), self.w)
        v = self.w.view()
        self.assertFalse({r["id"] for r in rows.values()} & {r["id"] for r in v["needs"]})
        self.assertEqual(set(v["aside"]), {r["was"] for r in rows.values()})
        for k in v["aside"]:
            self.w.local.apply(dict(op="aside", id=k, on=False), self.w)
        self.assertLessEqual({r["id"] for r in rows.values()}, {r["id"] for r in self.f().needs()})

    def test_an_ask_record_is_its_message_only_when_that_went_to_the_person(self) -> None:
        def ask(to: str, key: str, body: str) -> str:
            self.d.msg("nova", to, body, ask=True)
            mid = list(self.f().s.messages.messages)[-1]
            self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body=body, key=key, cites=[f"tz://{Demo.FLEET}/msg/{mid}"]), "nova")
            return mid
        ask("reed", "ask/ada/one", "Which rounding rule? Demo record.")
        mid = list(self.f().s.messages.messages)[-1]
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Which currency? Demo record.", key="ask/ada/two", cites=[f"tz://{Demo.FLEET}/msg/{mid}"]), "nova")
        self.assertLessEqual({"ask/ada/one", "ask/ada/two"}, {r["record"]["key"] for r in self.f().needs() if r["record"]})  # two questions, two rows
        mid = ask(Demo.ME, "ask/ada/three", "Ship it on Monday? Demo record.")
        row = next(r for r in self.f().needs() if r["record"] and r["record"]["key"] == "ask/ada/three")
        self.assertEqual((row["kind"], row["refs"]), ("answer", [f"tz://{Demo.FLEET}/msg/{mid}"]))
        self.w.local.apply(dict(op="aside", id=f"n:{row['record']['seq']}", on=True), self.w)  # what the old page wrote
        self.assertNotIn(row["id"], [r["id"] for r in self.f().needs()])
        self.d.msg("iris", Demo.ME, "Ship it on Monday? Demo record.", ask=True)  # a second seat asks the same: its question still shows
        self.assertIn(["nova", "iris"], [r["seats"] for r in self.f().needs()])

    def test_a_sent_clash_stays_sent_when_one_of_the_two_acts(self) -> None:
        clash = self.row("clash")
        self.act(op="send", id=clash["id"], option="claude")
        self.d.note("reed", "status/reed", "Still on it. Demo record.", 0)
        self.assertNotIn("clash", [r["kind"] for r in self.f().needs()])

    def test_catch_up_settles_handbacks_but_not_asks(self) -> None:
        asks = [r["id"] for r in self.f().needs() if r["kind"] in ("answer", "record")]
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        self.assertEqual(self.turns(), [])
        self.assertEqual([r["id"] for r in self.f().needs() if r["kind"] in ("answer", "record")], asks)

    def test_agents_may_call_the_person_by_a_name_that_is_not_the_seat(self) -> None:
        self.d.note("reed", "handback/dana", "Ready. Next: Dana merges. Demo record.", 0)
        self.assertNotIn("handback/dana", self.turns())
        self.assertIn("handback/dana", self.turns("Dana"))
        self.d.note("reed", "handback/mc", "Ready. Next: McAllen merges. Demo record.", 0)
        self.d.note("reed", "handback/verb", "Ready. Next: mark it done. Demo record.", 0)
        self.assertIn("handback/mc", self.turns("mcallen"))  # the computer's name arrives in lower case
        self.assertNotIn("handback/verb", self.turns("mark"))


class Http(unittest.TestCase):
    def test_view_routes(self) -> None:
        with make(0, demo=True) as s:
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            origin = "http://" + s.addr
            try:
                def call(path: str, headers: dict = {}, verb: str = "GET", body: str | None = None) -> tuple[int, bytes]:
                    c = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
                    try:
                        c.request(verb, path, body=body, headers=headers)
                        r = c.getresponse()
                        return r.status, r.read()
                    finally:
                        c.close()
                c = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
                c.request("GET", "/view")  # a browser keeps the #agents part of an old link through this redirect
                r = c.getresponse()
                self.assertEqual((r.status, r.getheader("Location")), (302, "/"))
                c.close()
                for gone in ("/view.json", "/view.js", "/view.css"):
                    self.assertEqual(call(gone)[0], 404)
                self.assertEqual(call("/live.json", {"Sec-Fetch-Site": "cross-site"})[0], 403)
                status, body = call("/live.json")
                v = json.loads(body)
                self.assertEqual((status, v["mode"]), (200, "demo"))
                harness = {a["seat"]: a["harness"] for a in v["agents"]}
                self.assertEqual((harness["nova"], harness["reed"]), ("codex", "claude"))  # the seat record's harness, which colors each agent
                rid = v["needs"][0]["id"]
                send = dict(op="send", id=rid, option=v["needs"][0]["options"][0]["id"])
                hdr = {"Origin": origin, "Content-Type": "application/json", "X-Fleet-Action": "needs"}
                self.assertEqual(call("/needs", hdr | {"X-Fleet-Action": "send"}, "POST", json.dumps(send))[0], 403)
                self.assertEqual(call("/needs", hdr | {"Origin": "http://wrong.invalid"}, "POST", json.dumps(send))[0], 403)
                status, body = call("/needs", hdr, "POST", json.dumps(send))
                self.assertEqual((status, len(json.loads(body)["sent"])), (200, len(v["needs"][0]["options"][0]["messages"])))
                status, body = call("/needs", hdr, "POST", json.dumps(send))
                self.assertEqual((status, json.loads(body)), (409, {"error": "moved"}))
                self.assertEqual(call("/needs", hdr, "POST", json.dumps(dict(op="undo", id=rid)))[0], 200)
            finally:
                s.shutdown()
                t.join()


class RealDaemon(unittest.TestCase):
    """The page's own send path against a real daemon: a notice from the person's seat, a recorded ask, then cancels."""

    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tz-vw-", dir="/tmp")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.run(["git", "init", "-q", self.repo], check=True)
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("TZ_")} | {
            "HOME": self.tmp, "TZ_HOME": os.path.join(self.tmp, "home"), "PYTHONPATH": SRC, "TZ_TELEMETRY": "0"}

    def tz(self, agent: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "tz", *args, "--fleet", "vw"], cwd=self.repo, env=self.env | {"TZ_AGENT": agent},
                              capture_output=True, text=True, encoding="utf-8", timeout=60)

    def tearDown(self) -> None:
        subprocess.run([sys.executable, "-m", "tz", "stop", "--fleet", "vw"], cwd=self.repo, env=self.env, capture_output=True, timeout=60)
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_send_is_a_notice_and_cancel_takes_it_back(self) -> None:
        self.assertEqual(self.tz("bob", "ask", "ada", "ship it?").returncode, 0)
        with mock.patch.dict(os.environ, self.env, clear=True):
            say = wire_say("vw", os.path.join(self.tmp, "home"), "ada")
            sent = say([("send", dict(to="bob", body="Pause on a.py.", key="fleet:0123456789ab:x:0", notice=True))])
            mid = str(sent[0]["ok"])
            self.assertRegex(mid, r"^tz://vw/msg/m\d+$")
            st = State.from_log("vw", fleet_log_path("vw", os.path.join(self.tmp, "home")))
            self.assertTrue(st.messages.open_asks.get("ada"))  # bob's ask is still owed: a notice answers none
            self.assertNotIn("refused", say([("cancel", dict(item=mid))])[0])
        st = State.from_log("vw", fleet_log_path("vw", os.path.join(self.tmp, "home")))
        self.assertTrue(st.messages.messages[mid.rsplit("/", 1)[-1]]["cancelled"])

    def test_an_answer_to_a_handback_lands_with_its_record_and_a_second_press_adds_nothing(self) -> None:
        self.assertEqual(self.tz("bob", "put", "handback/a", "Done. Next: Ada picks the price.").returncode, 0)
        home = os.path.join(self.tmp, "home")
        with mock.patch.dict(os.environ, self.env, clear=True):
            w = World(fleet_log_path("vw", home), Local(Path(self.tmp) / "local.json"), "vw", "ada", {}, mode="live")
            say = wire_say("vw", home, "ada")
            for closed, to in ((False, "bob"), (True, "coordinator")):
                if closed:
                    self.assertEqual(self.tz("bob", "put", "handback/a", "Done. Next: Ada picks the date.").returncode, 0)
                    self.assertEqual(self.tz("bob", "leave").returncode, 0)
                f = w.fleet_read()
                row = next(r for r in f.needs() if r["kind"] == "turn")
                self.assertEqual(row["options"][0]["messages"][0]["to"]["seat"], to)
                data = dict(op="send", id=row["id"], option="answer", text="Forty.")
                first = needs.act(data, w.fleet_read, say, lambda _: None)["sent"]  # nothing noted here, as when the page never heard back
                if not closed:
                    with self.assertRaisesRegex(Refused, "moved"):  # the log says it is answered
                        needs.act(data, w.fleet_read, say, lambda _: None)
                st = w.fleet_read().s
                m, key = st.messages.messages[first[0]], row["options"][0]["record"]["key"]
                rec = [r for r in st.claims.claims.values() if r["active"] and r["key"] == key]
                self.assertEqual((m["target"], len(rec), rec[0]["agent"], rec[0]["body"]), (to, 1, "ada", "On handback/a: Forty."))
                self.assertNotIn("turn", {r["kind"] for r in w.fleet_read().needs()})

    def test_resume_is_a_recorded_ask_a_driver_can_see_even_when_the_coordinator_is_closed(self) -> None:
        self.assertEqual(self.tz("coordinator", "leave").returncode, 0)
        with mock.patch.dict(os.environ, self.env, clear=True):
            say = wire_say("vw", os.path.join(self.tmp, "home"), "ada")
            got = say([("send", dict(to="coordinator", body="kai is quiet. Ask it first.", ask=True, record_ask=True))])[0]["ok"]
            self.assertEqual(got["key"], "ask/coordinator/ada-1")
            st = State.from_log("vw", fleet_log_path("vw", os.path.join(self.tmp, "home")))
            self.assertTrue(any(r["active"] and r["key"] == "ask/coordinator/ada-1" for r in st.claims.claims.values()))
            say([("cancel", dict(item=got["message"]))])
        st = State.from_log("vw", fleet_log_path("vw", os.path.join(self.tmp, "home")))
        self.assertFalse(any(r["active"] and r["key"] == "ask/coordinator/ada-1" for r in st.claims.claims.values()))


if __name__ == "__main__":
    unittest.main()
