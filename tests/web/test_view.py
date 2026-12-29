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
from tz.daemon.autostart import os_user, person_seats
from tz.daemon.paths import fleet_log_path
from tz.web import needs, tools
from tz.web.page import Demo, Local, Refused, World, be, make, person_of, wire_say
from tz.web.reader import clean, safe, secret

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
        self.assertEqual({r["kind"] for r in f.needs()}, {"handoff", "answer", "sync", "record", "thread", "turn", "mention"})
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
        sync = self.row("sync", "reed")
        got = self.act(op="send", id=sync["id"], option="sync")
        self.assertEqual(len(got["sent"]), 1)
        f = self.f()
        self.assertNotIn(sync["id"], [r["id"] for r in f.needs()])
        t = f.tracker()[0]
        reed = next(p for p in t["people"] if p["seat"] == "reed")
        self.assertEqual((reed["seen"], reed["replied"], reed["acted"], t["undo"]), (False, False, False, True))
        self.d.read("reed", reed["mid"])
        self.d.note("reed", "status/reed", "Fixing unrelated docs. Demo record.", 0)  # other work is not progress
        self.d.ev("check.run", dict(commit="c0ffee", check="unit", ok=True, passed=3, failed_ids=[], seconds=1.0), "reed")
        reed = next(p for p in self.f().tracker()[0]["people"] if p["seat"] == "reed")
        self.assertEqual((reed["seen"], reed["replied"], reed["acted"]), (True, False, False))
        address = f"tz://demo/msg/{reed['mid']}"
        self.d.msg("reed", "ada", "Read it.", re=reed["mid"])
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Read it. Demo record.", key="status/reed", cites=[address]), "reed")
        reed = next(p for p in self.f().tracker()[0]["people"] if p["seat"] == "reed")
        self.assertEqual((reed["replied"], reed["acted"]), (True, True))
        self.assertFalse(self.f().tracker()[0]["undo"])
        with self.assertRaises(Refused) as e:
            self.act(op="undo", id=sync["id"])
        self.assertEqual(e.exception.code, "read")

    def test_a_quiet_seat_that_nothing_wakes_and_that_owes_a_read_waits_for_the_person_to_drive(self) -> None:
        says = lambda seat="kai": next(a["drive"] for a in self.w.view()["agents"] if a["seat"] == seat)
        self.assertEqual(says(), "")  # nobody looked at who listens, so the page does not guess
        self.w.ears = set
        self.assertRegex(says(), r"^1 ask unread, for \d+ min\. Nothing here is waiting for its mail\.")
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
        claude = next(a["row"] for a in self.f().seats() if a["seat"] == "claude")
        self.act(op="send", id=claude["id"], option="write", text="Use the new name.")  # claude's ask to ada stays open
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

    def test_who_goes_first_on_a_file_is_settled_by_the_claims(self) -> None:
        def on(file: str) -> dict[str, tuple[list[str], list[str]]]:
            """Per agent, whom it goes after on this file and whom it goes before."""
            pick = lambda pairs: [who for f, who in pairs if f == file]
            return {a["seat"]: (pick(a["after"]), pick(a["before"])) for a in self.f().seats() if pick(a["after"]) or pick(a["before"])}

        rows = lambda: [r["id"] for r in self.f().needs() if r["kind"] not in ("handoff", "sync")]
        before = rows()
        self.assertEqual(on("src/ledger/export.py"), {"reed": ([], ["claude"]), "claude": (["reed"], [])})  # reed claimed it first
        self.d.grant("kai", "src/a.py", 0, "/w/one")
        self.d.grant("iris", "src/a.py", 0, "/w/two")
        self.assertEqual(on("src/a.py"), {})  # one file in two checkouts: the page names no order there
        agents = {a["seat"]: a for a in self.f().seats()}
        self.assertEqual((agents["kai"]["apart"], agents["iris"]["apart"]), (["iris"], ["kai"]))
        self.d.grant("nova", "src/a.py", 0, "/w/two")  # the same checkout as iris
        self.assertEqual(on("src/a.py"), {"iris": ([], ["nova"]), "nova": (["iris"], [])})
        self.d.grant("reed", "src/b.py", 0, "/w/one")
        self.d.grant("nova", "src/b.py", 0)  # a claim that names no checkout may be in the same one
        self.d.grant("claude", "src/b.py", 0)
        self.assertEqual(on("src/b.py"), {"reed": ([], ["nova", "claude"]), "nova": (["reed"], ["claude"]), "claude": (["reed", "nova"], [])})
        self.assertEqual(rows(), before)  # and none of it is a question to the person

    def test_the_order_is_the_one_tz_told_the_agents(self) -> None:
        """Read as the daemon reads it: a folder held earlier counts for its files, and a claim in another repository does not."""
        order = lambda file: {a["seat"]: [who for f, who in a["after"] if f == file] for a in self.f().seats() if any(f == file for f, _ in a["after"])}

        def claim(who: str, scope: str, space: str | None = None) -> None:
            self.d.ev("resource.tx", dict(op="acquire", id=f"o{self.d.n}", scope=scope, mode="advisory", holder=who, seat=self.d.seat[who], space=space, meta=dict(root="/w/" + (space or "one")),
                                          expires_ms=int((time.time() + 3600) * 1000), ttl_ms=3_600_000), who)
        claim("iris", "lib")
        claim("nova", "lib/a.py")
        claim("iris", "lib/a.py")  # as its edit hook claims the file it is about to change
        self.assertEqual(order("lib/a.py"), {"nova": ["iris"]})  # iris held the folder first, so nova was told to wait
        claim("kai", "NOTES.md", "r1")
        claim("nova", "NOTES.md", "r2")
        claim("kai", "NOTES.md", "r2")
        self.assertEqual(order("NOTES.md"), {"kai": ["nova"]})  # in r2 nova was first. What kai holds in r1 is another file

    def test_an_agent_behind_a_file_the_person_holds_is_a_row(self) -> None:
        self.assertNotIn("yours", [r["kind"] for r in self.f().needs()])
        self.d.grant(self.d.ME, "src/mine.py", 0)
        self.d.grant("kai", "src/mine.py", 0)
        row = next(r for r in self.f().needs() if r["kind"] == "yours")
        self.assertEqual((row["kind"], row["title"], row["seats"], row["files"], row["href"], [o["id"] for o in row["options"]]),
                         ("yours", "kai waits for a file you hold", ["kai"], ["src/mine.py"], "#/a/kai", ["skip"]))
        self.assertIn(f"You hold src/mine.py. kai goes on when you run tz done.", row["sub"])
        self.assertEqual(sum(r["kind"] == "yours" for r in self.f().needs()), 1)
        there = [r["id"] for r in self.f().needs()]
        self.act(op="send", id=row["id"], option="skip")
        self.assertEqual([r["id"] for r in self.f().needs()], [i for i in there if i != row["id"]])  # set aside, as any row

    def test_the_first_claim_goes_first_after_it_is_renewed(self) -> None:
        first = next(g for g in self.f().s.resources.active(now_ms=int(time.time() * 1000)) if g["holder"] == "reed")
        self.d.ev("resource.tx", dict(op="release", id=first["id"]), "reed")
        self.d.ev("resource.tx", dict(op="acquire", id="renewed", scope=first["scope"], mode="advisory", holder="reed", seat=self.d.seat["reed"], meta=dict(first=first["fence"]),
                                      expires_ms=int((time.time() + 3600) * 1000), ttl_ms=3_600_000), "reed")  # as tz claim writes it again
        agents = {a["seat"]: a for a in self.f().seats()}
        self.assertEqual((agents["claude"]["after"], agents["reed"]["after"]), ([(first["scope"], "reed")], []))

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

    def test_the_page_still_reads_a_fleet_whose_idle_daemon_left(self) -> None:
        """An idle daemon closes the fleet and exits. The log is all there, and the next tz call opens it again."""
        before = self.w.snapshot()
        self.d.ev("fleet.close", {}, None, 0)
        asleep = self.w.snapshot()
        self.assertEqual((asleep["seq"], len(asleep["seats"])), (before["seq"] + 1, len(before["seats"])))
        self.d.ev("fleet.open", {"salt": "demo"}, None, 0)
        self.assertEqual(self.w.snapshot()["seq"], before["seq"] + 2)

    def test_an_active_agent_offers_sync_and_a_quiet_one_also_resume(self) -> None:
        agents = {a["seat"]: a for a in self.f().seats()}
        self.assertEqual([o["id"] for o in agents["claude"]["row"]["options"]], ["write", "sync"])
        self.assertEqual([o["id"] for o in agents["kai"]["row"]["options"]], ["write", "sync", "handoff"])
        self.assertTrue(any(t["mark"] == "check" for t in agents["claude"]["ticks"]))

    def test_a_plan_from_tz_me_shows_when_there_is_no_status(self) -> None:
        plan = lambda seat: next(a["plan"] for a in self.f().seats() if a["seat"] == seat)
        self.assertEqual(plan("reed"), "")
        self.d.note("reed", "seat/reed", "harness: claude\nplan: Fix the export header.", 0)
        self.assertEqual(plan("reed"), "Fix the export header")
        self.d.note("reed", "status/reed", "Export header fixed.", 0)
        self.assertEqual(plan("reed"), "Export header fixed")

    def test_an_agent_is_called_by_its_tool_and_model_and_nothing_is_guessed(self) -> None:
        for raw, says in {"claude-opus-5-6[1m]": "Opus 5.6", "claude-haiku-4-5-20251001": "Haiku 4.5", "claude-3-5-sonnet-20241022": "Sonnet 3.5", "claude-opus-4-7-thinking-max": "Opus 4.7 Thinking Max",
                          "openai-codex/gpt-5.4": "GPT-5.4", "gpt-5.4-codex": "GPT-5.4 Codex", "grok-4.7": "Grok 4.7", "gemini-4-pro-high": "Gemini 4 Pro High", "claude-fable-5-2": "Fable 5.2",
                          "Opus 5.6": "Opus 5.6", "haiku": "Haiku", "": "", None: "", "5": "5"}.items():
            self.assertEqual(tools.model(raw), says, raw)
        self.assertEqual([tools.kind(h, m) for h, m in (("claude", "claude-opus-5-6"), ("codex", None), (None, "grok-4.7"), ("unknown", ""), ("goose", None))],
                         ["Claude Code · Opus 5.6", "Codex", "Grok 4.7", "", "goose"])
        kind = lambda seat: next(a["kind"] for a in self.f().seats() if a["seat"] == seat)
        self.assertEqual(kind("reed"), "Claude Code")
        self.d.note("reed", "seat/reed", "model: claude-opus-5-6", 0)
        self.assertEqual(kind("reed"), "Claude Code · Opus 5.6")
        self.assertEqual(next(s["harness"] for s in self.w.view()["seats"] if s["seat"] == "reed"), "Claude Code · Opus 5.6")
        self.d.note("nova", "seat/reed", "model: gpt-5.4", 0)  # another seat wrote it: not reed's word
        self.assertEqual(kind("reed"), "Claude Code")
        self.d.note("reed", "seat/reed", "harness: shell", 0)  # a plain shell that Claude Code started: its own word wins, as in tz live
        self.assertEqual(kind("reed"), "shell")
        self.assertEqual(next(s["harness"] for s in self.w.view()["seats"] if s["seat"] == "reed"), "shell")

    def test_the_end_of_a_session_is_not_something_the_agent_did(self) -> None:
        at = lambda: next((a["ended"], a["acted"], a["state"]) for a in self.f().seats() if a["seat"] == "kai")
        was = at()
        self.assertFalse(was[0])
        self.d.ev("seat.gone", dict(seat=self.d.seat["kai"], agent="kai", why="exit"), "kai", 0)
        self.assertEqual(at(), (True, was[1], was[2]))
        self.d.note("kai", "status/kai", "Back on it.", 0)
        self.assertEqual((at()[0], at()[2]), (False, "active"))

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
        row = next(r for r in f.needs() if "Rename the export column" in r["title"])
        self.assertEqual((row["kind"], row["record"]["key"], row["options"][0]["id"]), ("answer", "ask/ada/reed-1", "answer"))  # the row that can answer wins

    def test_an_ask_that_says_what_it_would_do_can_be_answered_yes(self) -> None:
        words = "Publish 2.7?\nThe suite passed."
        for who, more in (("reed", dict(kind="release", recommend="publish it now", undo="yank it")), ("kai", dict(kind="release", recommend="wait a day")), ("claude", {}), ("nova", {})):
            self.d.msg(who, "ada", with_fields(words, **more), ask=True)
        rows = {tuple(r["seats"]): r for r in self.f().needs() if r["kind"] == "answer" and "Publish 2.7" in r["title"]}
        self.assertEqual(set(rows), {("reed",), ("kai",), ("claude", "nova")})  # the same question with another suggestion is another question
        reed, both = rows["reed",], rows["claude", "nova"]
        self.assertEqual(reed["asks"], dict(text=words, kind="release", recommend="publish it now", undo="yank it"))
        self.assertEqual((reed["title"], reed["asks"]["text"], [o["label"] for o in reed["options"]]), ("Publish 2.7?", "Publish 2.7?\nThe suite passed.", ["Yes", "Answer", "Set aside"]))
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
        self.assertTrue(rows["thread"]["href"].startswith("#/t/"))  # only / showed stopped threads
        self.assertTrue(rows["record"]["record"]["key"])
        self.assertEqual([o["id"] for o in rows["turn"]["options"]], ["answer", "skip"])
        for kind in ("thread", "record", "turn", "mention"):
            self.assertEqual([(o["id"], o["messages"]) for o in rows[kind]["options"] if o["id"] not in ("answer", "plain")], [("skip", [])])  # nothing to send, so nothing is sent
            n = self.d.n
            self.assertEqual(self.act(op="send", id=rows[kind]["id"], option="skip")["sent"], [])
            self.assertEqual(self.d.n, n)

    def test_a_handback_that_names_the_person_next_is_a_row_read_from_text(self) -> None:
        row = self.row("turn")
        self.assertEqual((row["title"], row["what"], row["unclear"]), ("Pick the flag name", "Decide", ""))
        self.assertEqual(row["sub"], "From Iris’s report. iris has closed, so your answer goes to coordinator")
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

    def seen(self, pr: str) -> None:
        """What the relay files when a watch fires, as it writes it."""
        self.d.note("watch", f"watch-fired/{self.d.n}", json.dumps(dict(sub=5, end="fired", note=f"{pr} is merged", last=1797736412.2, count=1)), 0)

    def test_a_handback_row_leaves_when_the_log_shows_it_is_over(self) -> None:
        key = "handback/demo-csv-flag"
        self.assertEqual(self.turns(), [key])
        old = self.row("turn")["refs"][0]
        self.d.ev("claim", dict(kind="question", id=str(self.d.n + 1), priority="low", body="Ada picked the name. Next: reed merges. Demo record.", key=key, replaces=old), "iris")
        self.assertEqual(self.turns(), [])
        self.d.note("iris", "handback/pr", "Ready. Next: Ada merges lab/cli#12 and lab/cli#13. Demo record.", 0)
        self.seen("lab/cli#12")
        self.seen("lab/site#13")  # the same number in another repo
        self.assertEqual(self.turns(), ["handback/pr"])  # one of the two is still open
        self.seen("lab/cli#13")
        self.assertEqual(self.turns(), [])
        self.d.note("iris", "handback/bare", "Ready. Next: Ada merges #12. Demo record.", 0)  # which repo? keep it
        self.assertEqual(self.turns(), ["handback/bare"])
        self.d.note("iris", "handback/own", "#14 merged as a1b2c3d. Next: Ada merges #14. Demo record.", 0)
        self.assertEqual(sorted(self.turns()), ["handback/bare", "handback/own"])  # its own word for it is not what tz saw
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        self.d.note("iris", "handback/name", "Ready. Next: Ada names it. Demo record.", 0)
        rec = next(r for r in self.f().s.claims.claims.values() if r["active"] and r["key"] == "handback/name")
        self.d.ev("claim", dict(kind="decision", id=str(self.d.n + 1), priority="low", body="Ada: call it ledger. Demo record.", key="proposal/ada-name", cites=[rec["address"]]), "nova")
        self.assertEqual(self.turns(), [])  # the person's recorded answer cites it

    def test_a_report_never_clears_its_own_merge_and_a_long_one_is_still_read(self) -> None:
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        # Each of these once cleared the row, or was a wording a reader found that did. Some are true reports and some are a local merge, another repository's number, a plan or a question
        for text in ("#12 was merged as a1b2c3d.", "PR #12 merged 07:12Z; worktree retired.", "- PR #12 merged to main as b75cd24 on 17 Dec.", "#12 is now merged (5cdb1c4, one commit).", "Once PR #12 is merged I rebase.",
                     "Opened lab/cli#12. The cli PR #12 merged as a1b2c3d.", "Opened lab/cli#12. lab/cli#12 merged as a1b2c3d.", "The envs PR #12 merged as a1b2c3d.", "#12 merged as a1b2c3d, not pushed.", "#12 merged as a1b2c3d locally.",
                     "#12 merged as a1b2c3d, not on main yet.", "#12 merged as a1b2c3d, then rolled back.", "#12 merged 20261222.", "#12 merged 07:12Z hopefully.", "Is PR #12 merged as a1b2c3d?"):
            self.d.note("iris", "handback/pr", text + "\nNext: Ada merges #12.", 0)
            self.assertEqual(self.turns(), ["handback/pr"], text)
        self.d.note("iris", "handback/pr", "Opened lab/cli#12. PR #12 merged as a1b2c3d. Next: Ada merges #12.", 0)
        self.seen("lab/cli#12")
        self.assertEqual(self.turns(), [])  # tz saw it land

        self.d.note("iris", "handback/pr", "Done." + "\n" * 9000 + "Next: Ada merges #12.", 0)
        at = time.monotonic()
        self.assertEqual(self.turns(), ["handback/pr"])
        self.assertLess(time.monotonic() - at, 2)
        for pad in (" " * 13000 + "\n", "\n" * 13000):  # blank padding does not push the Next line out of reach
            self.d.note("iris", "handback/pr", "Done." + pad + "Next: Ada merges #12.", 0)
            self.assertEqual(self.turns(), ["handback/pr"])
        self.assertEqual(safe("a " + " " * 13000 + "b"), "a b")
        self.assertEqual(clean("Done." + "\n" * 13000 + "Next: go.", 500), "Done.\nNext: go.")
        self.assertTrue(secret(" " * 13000 + "x" * 40))  # what the page would hide is still found behind padding
        at = time.monotonic()
        clean("x" + "\n" * 1_000_000 + "y", 500)  # a blank line costs nothing
        self.assertLess(time.monotonic() - at, 1)
        self.assertEqual(len(safe("word " * 9000, 99999)), 11999)  # still only the first 12,000 characters of a long text
        self.assertEqual(len(safe("word " * 2399 + "abcdefgh " * 5, 99999)), 12000)  # the cut may fall inside a word, as before

    def test_a_handback_row_leaves_when_the_push_log_saw_its_pull_request_merge_on_github(self) -> None:
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)

        def out(what: str, repo: object, number: object, agent: str = "watch", **more: object) -> None:  # as tz.cli.outbound writes it: no key, a body of fields
            body = dict(observation="out", what=what, did=f"PR {number} merged into main at a1b2c3d4 on {repo}, on GitHub as account ada. The log has no seat for it", repo=repo, number=number, **more)
            self.d.ev("claim", dict(kind="evidence", id=str(self.d.n + 1), priority="low", body=body, about=["main", f"{repo}#{number}"]), agent)

        self.d.note("iris", "handback/pr", "Opened Lab/CLI#12 and lab/cli#13. Next: Ada merges #12 and #13.", 0)
        out("pr", "lab/cli", 12)  # opened, not merged
        out("merge", "lab/site", 12)  # the same number in another repository
        out("merge", "lab/cli", "12")
        out("merge", "lab/cli", True)
        out("merge", None, 12)
        self.d.note("reed", "note/said", json.dumps(dict(observation="out", what="merge", repo="lab/cli", number=12)), 0)  # a note that spells the fields is words, not a record of the push log
        self.d.ev("claim", dict(kind="evidence", id=str(self.d.n + 1), priority="low", key="note/fields", body=dict(observation="out", what="merge", repo="lab/cli", number=12), about=[]), "reed")  # the same fields under a key
        self.d.ev("claim", dict(kind="intent", id=str(self.d.n + 1), priority="low", body=dict(observation="out", what="merge", repo="lab/cli", number=12), about=[]), "reed")  # and as a plan, not as something seen
        self.assertEqual(self.turns(), ["handback/pr"])
        out("merge", "lab/cli", 12)
        self.assertEqual(self.turns(), ["handback/pr"])  # #13 is still open
        out("merge", "lab/cli", 13)
        self.assertEqual(self.turns(), [])
        self.d.note("iris", "handback/bare", "Ready. Next: Ada merges #12.", 0)  # which repository? keep it
        self.assertEqual(self.turns(), ["handback/bare"])

    def test_a_handback_row_leaves_when_its_full_pr_name_is_said_once_or_a_handled_record_cites_it(self) -> None:
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        self.d.note("iris", "handback/one", "Opened lab/cli#12. Next: Ada merges #12. Demo record.", 0)
        self.d.note("iris", "handback/two", "Opened lab/cli#13 and lab/site#13. Next: Ada merges #13. Demo record.", 0)
        for n, early in enumerate(("Rebase after lab/cli#12 is merged.", "As soon as lab/cli#12 is merged I cut it.", "After lab/cli#11 and lab/cli#12 merged I rebase.", "I need lab/cli#12 merged.", "Not started until PR lab/cli#12 merged.")):
            self.d.note("reed", f"watch-fired/pr{n}", early + " Demo record.", 0)  # not yet
        self.assertEqual(sorted(self.turns()), ["handback/one", "handback/two"])
        for pr in ("lab/cli#12", "lab/cli#13"):
            self.seen(pr)
        self.assertEqual(self.turns(), ["handback/two"])  # it names two repos with a #13
        rec = next(r for r in self.f().s.claims.claims.values() if r["active"] and r["key"] == "handback/two")
        self.d.ev("claim", dict(kind="evidence", id="c1", priority="low", body="I read handback/two. Demo record.", key="finding/x", cites=[rec["address"]]), "nova")
        self.assertEqual(self.turns(), ["handback/two"])  # a note that only cites it settles nothing
        self.d.ev("claim", dict(kind="evidence", id="c2", priority="low", body="Both were merged on Tuesday. Demo record.", key="handled/two", cites=[rec["address"]]), "nova")
        self.assertEqual(self.turns(), [])

    def test_what_an_agent_wrote_becomes_a_title_the_person_can_read_or_is_folded_away(self) -> None:
        said = {  # as agents really wrote them, with the names changed
            "Next: Ada reads the revised workspace spec before it becomes a PR (10 min), then reed opens it.": ("Read the revised workspace spec before it becomes a PR", "Read", "10 min"),
            "Waiting on Ada: go or no-go on cloud fleets.": ("Decide: go or no-go on cloud fleets", "Decide", ""),
            "Next: Ada merges PR 106 once CI is green.": ("Merge PR 106 once CI is green", "Say go", ""),
            "Next: Ada approves the $20/month plan (only if the audit passes).": ("Approve the $20/month plan", "Say go", ""),
            "Next: Ada picks light/dark for the launch page.": ("Pick light/dark for the launch page", "Decide", ""),
            "Next: Ada decides go/no-go on the launch.": ("Decide go/no-go on the launch", "Decide", ""),
            "Next: Ada approves the Node.js upgrade.": ("Approve the Node.js upgrade", "Say go", ""),
            "Next: Ada approves the Claude budget.": ("Approve the Claude budget", "Say go", ""),  # an agent here is called claude
            "Next: Ada merges lab/site#12.": ("Merge site#12", "Say go", ""),  # lab/cli has a #12 too
            "Next: Ada says when to push.": ("Say when to push", "Decide", ""),
            "Next: Ada says go (delete the old customer table).": ("Say go: delete the old customer table", "Say go", ""),
            "Next: Ada says go.": ("", "", ""),  # to what?
            "Next: Ada reads docs/plan.": ("", "", ""),
            "Next: Ada merges the fix from claude.": ("", "", ""),
            "Next: Ada reviews and merges.": ("", "", ""),  # what?
            "Next: Ada reads it.": ("", "", ""),
            "Who acts: Ada, push the two branches, rebuild tz, name who runs drivers.": ("", "", ""),  # three things
            "Open for Ada: tz doctor says .claude/skills/tz/SKILL.md is behind the shipped one.": ("", "", ""),  # a path
            "Left for Ada: the five questions in data/x/HANDOFF.md.": ("", "", ""),
        }
        for n, text in enumerate(said):
            self.d.note("reed", f"handback/s{n}", "Done. " + text, 0)
        rows = {r["record"]["key"]: r for r in self.f().needs() if r["kind"] == "turn"}
        for n, (text, (title, what, mins)) in enumerate(said.items()):
            row = rows[f"handback/s{n}"]
            self.assertEqual((row["title"] if title else "", row["what"], row["mins"], bool(row["unclear"])), (title, what, mins, not title), text)
            self.assertEqual([o["id"] for o in row["options"]], ["answer", "skip"] if title else ["answer", "plain", "skip"])
        self.d.note("reed", "handback/s0", "Done. Next: Ada reads the long text in a/b.md.\n\ntitle: Is the price page ready to show people?\nkind: choice\nrecommend: show it on Monday\nwaits: The launch note.", 0)
        row = next(r for r in self.f().needs() if r["title"].startswith("Is the price page"))
        self.assertEqual((row["what"], row["waits"], row["unclear"], [o["id"] for o in row["options"]]), ("Decide", "The launch note.", "", ["yes", "answer", "skip"]))
        got = self.act(op="send", id=row["id"], option="yes", text="")
        f = self.f()
        self.assertEqual((f.s.messages.messages[got["sent"][0]]["body"], got["filed"], row["options"][0]["key"]), ("On handback/s0: Yes: show it on Monday", True, "y"))  # its own key, so 1 still means Answer

    def test_an_unclear_note_goes_back_to_the_seat_that_wrote_it(self) -> None:
        self.d.note("reed", "handback/x", "Done. Next: Ada reads it.", 0)
        row = next(r for r in self.f().needs() if r["title"].startswith("Next: Ada reads it"))
        got = self.act(op="send", id=row["id"], option="plain")
        m = self.f().s.messages.messages[got["sent"][0]]
        self.assertEqual((m["target"], m["ask"]), ("reed", False))
        self.assertIn("tz ask ada", m["body"])

    def maybe(self) -> dict[str, dict]:
        return {r["record"]["key"]: r for r in self.f().needs() if r["kind"] == "maybe"}

    def test_a_report_that_waits_on_the_person_in_passing_may_need_them(self) -> None:
        said = {  # as agents really wrote them, with the names and the subjects changed
            "plan/words": "Next: the next seat that works on the docs takes this. Ada has not said yes to the word choices yet, so show them first. Nobody holds it.",
            "finding/count": "Next: the coordinator asks Ada whether to build the single-row fix.",
            "handback/rules": "Next: the coordinator, once Ada has seen the review page and confirmed or corrected decision 1 there.",
            "handback/loose": "- Page fix: a second seat reviews it, then reed asks Ada about a push (handback/page-fix).",
            "handback/page-fix": "Then a second seat reviews page-fix (1a2b3c4) before any PR; a push needs Ada's word.",
            "handback/small": "Two commits need Ada's yes before a push, since they change an exit code: 1a2b3c4 and 5d6e7f8.",
            "handback/quick": "Next: reed asks Ada once for both changes, after 1.2.0 is out; no other seat acts.",
            "handback/release": "Next: reed publishes the 1.2.0 release once main's own test run passes. The package upload needs Ada's own approval.",
            "handback/launch": "One test job is still running. nova waits for Ada to say if it may merge like that (status/nova).",
            "handback/loop": "No real run has been made; that costs money and needs Ada's yes.",
        }
        nobody = {
            "plan/price": "Three price tiers. Proposed, not yet approved.",
            "proposal/names": "**Next:** the owner picks a name.",
            "handback/pay": "The plan was built and needs the owner's approval.",
            "note/upload": "The upload is ready. It needs approval before I push.",
            "spec/api": "I hold it until you approve.",
        }
        self.assertEqual(self.maybe(), {})
        for key, text in (said | nobody).items():
            self.d.note("reed", key, text, 0)
        rows = self.maybe()
        self.assertEqual(set(rows), {*said, *nobody})
        self.assertEqual({k for k, r in rows.items() if r["unclear"] == needs.PASSING}, set(said))
        self.assertEqual({k for k, r in rows.items() if r["unclear"] == needs.NOBODY}, set(nobody))
        self.assertEqual((rows["handback/loop"]["title"], rows["handback/loop"]["sub"], [o["id"] for o in rows["handback/loop"]["options"]]), ("That costs money and needs Ada's yes.", "From Reed’s report", ["plain", "skip"]))
        got = self.act(op="send", id=rows["plan/price"]["id"], option="plain")
        m = self.f().s.messages.messages[got["sent"][0]]
        self.assertEqual(m["target"], "reed")
        self.assertIn("does not say whose", m["body"])
        self.assertIn("handback/pay", {c["key"] for c in self.w.snapshot()["changes"]})  # a guess does not take a report out of the feed
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        self.assertEqual(self.maybe(), {})

    def test_a_yes_already_given_and_a_wait_for_an_agent_do_not_need_the_person(self) -> None:
        for n, text in enumerate((
                "Live: the fleet runs 1a2b3c4 since 5:21 PM, one restart, on Ada's standing yes (proposal/ada-updates).", "PR 12 merged as 1a2b3c4, on Ada's yes (proposal/ada-push-page).",
                "This takes the place of handback/page-link: nothing there waits for Ada any more.", "Nothing to do unless Ada asks.", "It needs approval from kai.", "kai needs approval.", "It no longer needs Ada's yes.",
                "It was waiting for approval.", "It doesn't need approval.", "No approval needed.", "When a seat needs approval, the page shows a row.", "The form needs the user to sign in.", "Next: the owner can try it.",
                "Waiting for the owner of a.py.", "Closed. It needs the owner's approval.")):
            self.d.note("reed", f"handback/n{n}", "Demo record. " * (not text.startswith("Closed")) + text, 0)
        self.d.note("reed", "status/reed", "It needs the owner's approval.", 0)  # no report
        self.d.note("reed", "finding/drift-x", "It needs the owner's approval.", 0)
        self.assertEqual(self.maybe(), {})

    def test_a_report_that_may_need_the_person_leaves_when_it_is_answered_handled_merged_or_replaced(self) -> None:
        for key in ("said", "handled", "again"):
            self.d.note("reed", "handback/" + key, "It needs the owner's approval.", 0)
        self.d.note("reed", "handback/pr", "Opened lab/cli#12. Next: the owner merges #12.", 0)
        at = {r["key"]: r["address"] for r in self.f().s.claims.claims.values() if r["active"] and r["key"]}
        self.assertEqual(len(self.maybe()), 4)
        self.d.ev("claim", dict(kind="decision", id="m1", priority="low", body="Yes.", key="proposal/ada-said", cites=[at["handback/said"]]), "nova")
        self.d.ev("claim", dict(kind="evidence", id="m2", priority="low", body="Settled in chat.", key="handled/it", cites=[at["handback/handled"]]), "nova")
        self.d.note("reed", "handback/again", "Pushed.", 0)
        self.seen("lab/cli#12")
        self.assertEqual(self.maybe(), {})

    def test_reports_that_wait_on_the_same_go_are_one_row_and_other_steps_stay_apart(self) -> None:
        self.d.note("reed", "handback/a", "Ready. Next: Ada lifts the freeze.", 0)
        self.d.note("nova", "handback/b", "Built. Next: Ada lifts the freeze.", 0)
        self.d.note("iris", "handback/c", "Built. Next: Ada lifts the freeze.", 0)  # iris has closed
        for n, who in enumerate(("reed", "nova")):
            self.d.note(who, f"handback/m{n}", "Next: Ada merges the docs branch. Demo record.", 0)
        self.d.note("reed", "handback/site", "Next: Ada lifts the site freeze. Demo record.", 0)  # another freeze
        self.d.note("nova", "handback/aside", "Next: Ada lifts the freeze (for the docs only). Demo record.", 0)  # the title leaves something out
        self.d.note("nova", "handback/kind", "Next: Ada lifts the freeze.\n\nkind: deploy\nrecommend: deploy the site", 0)  # it suggests its own yes
        self.d.note("reed", "handback/more", "Next: Ada lifts the freeze, then nova deletes the old customer table. Demo record.", 0)  # more follows from it
        self.d.note("reed", "handback/limit", "Next: Ada lifts the freeze. It is only for the site.", 0)  # the next sentence limits it
        self.d.note("reed", "handback/titled", "Next: Ada approves the 900 dollar plan. Demo record.\n\ntitle: Lift the freeze", 0)  # its title says something else
        rows = self.f().needs()
        self.assertEqual(sum(r["title"] == "Merge the docs branch" for r in rows), 2)
        self.assertEqual(sorted(r["record"]["key"] for r in rows if r["title"].startswith("Lift the") and not r["also"]), ["handback/aside", "handback/kind", "handback/limit", "handback/more", "handback/site", "handback/titled"])
        self.assertEqual(next(r["suggest"] for r in rows if r["title"] == "Lift the freeze" and r["suggest"]), dict(kind="deploy", recommend="deploy the site"))
        for key, who in dict(aside="nova", kind="nova", site="reed", more="reed", limit="reed", titled="reed").items():
            self.d.note(who, "handback/" + key, "Done. Demo record.", 0)
        row = next(r for r in rows if r["sub"].startswith("3 reports"))
        self.assertEqual((row["what"], sorted(row["seats"]), len(row["also"])), ("Say go", ["iris", "nova", "reed"], 2))
        got = self.act(op="send", id=row["id"], option="answer", text="Go.")
        f = self.f()
        out = [f.s.messages.messages[i] for i in got["sent"]]
        self.assertEqual(sorted((m["target"], m["body"], m["ask"]) for m in out), [
            ("coordinator", "iris has closed, so this comes to you. On handback/c: Go.", True), ("nova", "On handback/b: Go.", False), ("reed", "On handback/a: Go.", False)])
        self.assertFalse(any(r["title"].startswith("Lift the") for r in f.needs()))  # the one record cites all three
        self.d.note("reed", "handback/a", "Ready again. Next: Ada lifts the freeze.", 0)
        self.d.note("nova", "handback/b", "Built again. Next: Ada lifts the freeze.", 0)
        row = next(r for r in self.f().needs() if r["sub"].startswith("2 reports"))
        self.act(op="send", id=row["id"], option="skip")
        self.assertFalse(any(r["title"].startswith("Lift the") for r in self.f().needs()))

    def test_a_question_to_one_agent_about_the_report_of_another_answers_nothing(self) -> None:
        self.d.note("reed", "handback/day", "Next: Ada picks the release day.", 0)
        row = next(a["row"] for a in self.f().seats() if a["seat"] == "nova")
        self.act(op="send", id=row["id"], option="write", text="On handback/day: is this day right?")
        ask = self.row("answer", "nova")
        self.act(op="send", id=ask["id"], option="answer", text="On handback/day: ask reed.")
        for to in ("nova", "coordinator"):  # the same from a terminal, with tz ask
            self.d.say([("send", dict(to=to, body="On handback/day: is this day right?", ask=True, record_ask=True))])
        self.assertIn("handback/day", self.turns())

    def test_an_answer_that_went_out_and_was_not_filed_is_not_asked_again_when_another_report_waits_on_the_same(self) -> None:
        rows = lambda: [(sorted(r["seats"]), r["id"]) for r in self.f().needs() if r["title"] == "Lift the freeze"]
        said = lambda: sorted(m["target"] for m in self.f().s.messages.messages.values() if m["from"] == self.d.ME and "On handback/" in str(m["body"]) and not m["cancelled"])
        unfiled = lambda calls: [dict(refused="no")] if calls[0][0] == "publish" else self.d.say(calls)
        half = lambda calls: [*self.d.say(calls[:1]), *(dict(refused="no") for _ in calls[1:])]
        report = lambda who: self.d.note(who, "handback/" + who, "Next: Ada lifts the freeze.", 0)
        report("reed")
        first = rows()[0][1]
        needs.act(dict(op="send", id=first, option="answer", text="No, wait."), self.f, unfiled, self.w.set_aside)
        report("nova")
        self.assertEqual([r[0] for r in rows()], [["nova"]])
        report("claude")
        both = rows()
        self.assertEqual([r[0] for r in both], [["claude", "nova"]])
        with self.assertRaises(RuntimeError):
            needs.act(dict(op="send", id=both[0][1], option="answer", text="Go."), self.f, half, self.w.set_aside)
        rest = rows()
        self.assertEqual([r[0] for r in rest], [["nova"]])  # half of it went out: only the other half is asked again
        needs.act(dict(op="send", id=rest[0][1], option="answer", text="Go."), self.f, unfiled, self.w.set_aside)
        self.assertEqual((rows(), said()), ([], ["claude", "nova", "reed"]))  # each heard once
        self.act(op="undo", id=first)
        self.assertEqual([r[0] for r in rows()], [["reed"]])  # taken back, so it is asked again
        report("nova")  # a newer report is a new question
        self.assertEqual([r[0] for r in rows()], [["nova", "reed"]])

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
        self.assertEqual((rec["agent"], rec["body"], rec["cites"]), (self.d.ME, m["body"], [*o["record"]["cites"], m["address"]]))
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
        self.d.ev("claim", dict(kind="contract", id=str(self.d.n + 1), priority="low", body="Rows carry tax now. Demo record.", key="contract/demo-tax", about=["src/ledger/"]), "nova")
        for kind, seat, to, lose in (("turn", "reed", "reed", "send"), ("turn", "claude", "claude", "publish"), ("turn", "iris", "coordinator", "send"), ("turn", "kai", "coordinator", "publish"), ("sync", "reed", "reed", "send")):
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

    def test_a_message_to_a_coordinator_that_a_driver_starts_goes_as_a_question(self) -> None:
        def box(now: float | None = None) -> dict | None:
            row = next((a["row"] for a in self.w.fleet_read().seats() if a["seat"] == "coordinator"), None) if now is None else next((a["row"] for a in self.w.view(now)["agents"] if a["seat"] == "coordinator"), None)
            return row and next((dict(o, row=row["id"]) for o in row["options"] if o["id"] == "write"), None)
        send = lambda text: self.act(op="send", id=box()["row"], option="write", text=text)
        self.w.driven = lambda: True
        self.assertNotIn("ask", box()["messages"][0])  # it runs, so a plain note reaches it
        self.d.close("coordinator")
        self.w.driven = lambda: False
        self.assertIsNone(box())  # nothing would start it
        self.w.driven = lambda: True
        self.assertIsNotNone(box(time.time() + 3 * 86400))  # also when it last ran days ago
        mid = send("Who has the ledger?")["sent"][0]
        m = self.f().s.messages.messages[mid]
        self.assertEqual((m["to"], m["body"], m["ask"]), ("coordinator", "Who has the ledger?", True))
        self.assertIn(mid, self.f().s.messages.open_asks["coordinator"])  # what the driver looks for
        self.assertEqual(send("Who has the ledger?")["sent"], [mid])  # a retry asks once
        self.d.note("alice", "driver/coordinator", "cap reached (3 of 3 starts today). ask/coordinator/ada-2 waits for coordinator.", 0)
        self.assertIsNone(box())

    def test_a_coordinator_that_never_ran_can_be_started_from_the_page(self) -> None:
        self.w.driven = lambda: True
        f = self.f()
        f.agents.pop("coordinator")
        del f.__dict__["starts"]  # what the read worked out while it was there
        self.assertEqual(f.state("coordinator"), "absent")
        a = next(a for a in f.seats() if a["seat"] == "coordinator")
        self.assertTrue(a["row"]["options"][0]["messages"][0]["ask"])
        json.dumps(a)
        self.d.msg(self.d.ME, "coordinator", "Who has the ledger?", ask=True)
        f = self.f()
        f.agents.pop("coordinator", None)
        self.assertEqual(f.talk()["coordinator"][-1]["body"], "Who has the ledger?")  # it shows at once, before the first one has joined

    def test_the_first_message_from_the_page_starts_a_coordinator_no_one_has_seen(self) -> None:
        d = Demo(tempfile.mkdtemp(prefix="tz-view-first-"))
        self.addCleanup(shutil.rmtree, d.folder, ignore_errors=True)
        d.path.write_bytes(b"".join(d.path.read_bytes().splitlines(True)[:5]))  # only the fleet's start and its first four agents
        d.n = 5
        w = World(d.path, Local(d.folder / "local.json"), Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        there = lambda: next((a["row"] for a in w.view()["agents"] if a["seat"] == "coordinator"), None)
        self.assertIsNone(there())
        w.driven = lambda: True
        got = needs.act(dict(op="send", id=there()["id"], option="write", text="Who has the ledger?"), w.fleet_read, d.say, w.set_aside)
        self.assertIn(got["sent"][0], w.fleet_read().s.messages.open_asks["coordinator"])
        self.assertEqual([m["body"] for m in w.view()["talk"]["coordinator"]], ["Who has the ledger?"])

    def test_the_coordinator_is_said_to_start_when_asked_only_while_its_driver_is_seen_running(self) -> None:
        import fcntl

        from tz.cli.wake import driven
        from tz.web.page import seldom
        self.assertEqual((self.w.view()["coordinator"]["state"], "driver" in self.w.view()["coordinator"]), ("active", False))
        self.w.driven = lambda: True
        self.assertNotIn("driver", self.w.view()["coordinator"])  # it runs, so nothing has to start it
        self.d.close("coordinator")
        self.assertEqual({k: self.w.view()["coordinator"][k] for k in ("seat", "state", "driver")}, dict(seat="coordinator", state="closed", driver=True))
        self.d.note("alice", "driver/coordinator", "started coordinator: ask/coordinator/ada-1 (1 of 3 today)", 0)
        self.assertTrue(self.w.view()["coordinator"]["driver"])
        self.d.note("alice", "driver/coordinator", "cap reached (3 of 3 starts today). ask/coordinator/ada-2 waits for coordinator. Raise it: tz wake-driver --fresh coordinator --cap 4 -- ...", 0)
        self.assertNotIn("driver", self.w.view()["coordinator"])  # at its cap it starts nothing more today, so the page does not say it would
        self.assertTrue(self.w.view(time.time() + 2 * 86400)["coordinator"]["driver"])  # the cap is a day's
        self.d.note("alice", "driver/coordinator", "started coordinator: ask/coordinator/ada-2 (1 of 1 today)", 0)
        self.assertNotIn("driver", self.w.view()["coordinator"])  # its last start of the day leaves none for the next question
        self.assertTrue(self.w.view(time.time() + 2 * 86400)["coordinator"]["driver"])
        self.d.note("alice", "driver/coordinator", "started coordinator: ask/coordinator/ada-2 (2 of 4 today)", 0)
        self.assertTrue(self.w.view()["coordinator"]["driver"])
        self.d.note("alice", "driver/coordinator", "coordinator's worker exited 1. ask/coordinator/ada-2 waits, retriable: tz put retry/coordinator ask/coordinator/ada-2", 0)
        self.assertNotIn("driver", self.w.view()["coordinator"])  # a failure says no count, so the page does not promise a start
        self.d.note("alice", "driver/coordinator", "started coordinator: ask/coordinator/ada-2 (1 of 4 today)", 0)
        self.assertTrue(self.w.view()["coordinator"]["driver"])
        kept = self.w.snapshot()
        self.assertIs(self.w.snapshot(), kept)  # nothing changed, so the read is kept
        self.w.driven = lambda: False
        self.assertNotIn("driver", self.w.snapshot()["coordinator"])  # a driver that died is not in the log, and the kept read is dropped for it
        self.assertEqual((self.w.view()["coordinator"]["state"], "driver" in self.w.view()["coordinator"]), ("closed", False))
        home = str(self.d.folder / "home")  # the sign itself: the lock a driver holds for its whole life
        self.assertFalse(driven("vw", home, "coordinator"))  # no such fleet, no driver
        os.makedirs(os.path.join(home, "vw", "drivers"))
        with open(os.path.join(home, "vw", "drivers", "coordinator.lock"), "a") as lock:
            self.assertFalse(driven("vw", home, "coordinator"))  # a lock file that a driver left behind
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            self.assertFalse(driven("vw", home, "coordinator"))  # another look at the same moment is not a driver
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self.assertTrue(driven("vw", home, "coordinator"))
            self.assertFalse(driven("vw", home, "reed"))
        self.assertFalse(driven("vw", home, "coordinator"))
        with open(os.path.join(home, "vw", "drivers", "coordinator.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # a look that found nothing does not stand in a driver's way
        said = iter([False, True, True, False])
        ask = seldom(lambda: next(said), every=0.2)
        self.assertEqual([ask(), ask()], [False, False])  # after a no it does not look again at once
        time.sleep(0.25)
        self.assertEqual([ask(), ask()], [True, True])  # and while it says yes it looks every time, so a driver that stopped is seen at once
        self.assertEqual([ask(), ask()], [False, False])

    def test_a_closed_coordinators_own_handback_says_nothing_odd(self) -> None:
        self.d.note("coordinator", "handback/price", "Done. Next: Ada picks the price. Demo record.", 0)
        self.d.close("coordinator")
        [msg] = self.row("turn", "coordinator")["options"][0]["messages"]
        self.assertEqual((msg["to"]["seat"], msg["ask"], msg["text"]), ("coordinator", True, "On handback/price: "))

    def test_nobody_goes_first_in_a_quota(self) -> None:
        for n, who in enumerate(("nova", "claude")):
            self.d.ev("resource.tx", dict(op="acquire", id=f"q{n}", scope="suite/cli", mode="quota", capacity=3, holder=who, seat=self.d.seat[who],
                                          expires_ms=int((time.time() + 3600) * 1000), ttl_ms=3_600_000), who)
        self.assertNotIn("suite/cli", str([(a["after"], a["before"]) for a in self.f().seats()]))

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
        for who in ("reed", "kai"):
            self.d.note(who, "handback/" + who, "Done. Next: Ada lifts the freeze.", 0)
        joined = lambda: next(r for r in self.f().needs() if r["kind"] == "turn" and "reed" in r["seats"])
        row = joined()
        o = row["options"][0]
        self.assertEqual((o["id"], [m["to"]["seat"] for m in o["messages"]]), ("answer", ["kai", "reed"]))
        data = dict(op="send", id=row["id"], option=o["id"], text="It is lifted.")
        mine = lambda: [m["target"] for m in self.f().s.messages.messages.values() if m["from"] == self.d.ME and m["key"] and row["id"] in m["key"]]
        for half in (lambda calls: [*self.d.say(calls[:1]), dict(refused="no")], lambda calls: self.d.say(calls[:0]) or [dict(refused="no")]):
            with self.assertRaises(RuntimeError):
                needs.act(data, self.f, half, lambda _: None)
            now = joined()
            self.assertEqual((mine(), now["id"], now["sub"], [o["id"] for o in now["options"]]), (["kai"], row["id"], "Only part of your choice went out. Send the rest.", ["answer"]))
        with self.assertRaisesRegex(Refused, "moved"):  # from a window that still shows both choices: the half that went decides
            self.act(op="send", id=row["id"], option="skip")
        self.act(**data)  # only the half that is missing goes
        self.assertEqual(mine(), ["kai", "reed"])
        self.assertNotIn(row["id"], {r["id"] for r in self.f().needs()})

    def sync_at(self, later: float) -> dict | None:
        """The row for the same missed change at a later time, reed still holding the file."""
        self.d.ev("resource.tx", dict(op="acquire", id=f"l{later}", scope="src/ledger/export.py", mode="advisory", holder="reed", seat=self.d.seat["reed"],
                                      expires_ms=int((later + 3600) * 1000), ttl_ms=3_600_000), "reed", 3600)
        return next((r for r in self.w.fleet_read(later).needs() if r["kind"] == "sync" and "reed" in r["seats"]), None)

    def act_later(self, hours: float, **data: str) -> dict:
        """The same press, landing in the log this many hours from now."""
        now = time.time()

        def say(calls: list) -> list:
            with mock.patch("tz.web.page.time.time", lambda: now + hours * 3600):
                return self.d.say(calls)
        return needs.act(data, self.f, say, self.w.set_aside)

    def two(self) -> tuple[dict, dict]:
        """A choice that goes to two agents, and the press for it."""
        for who in ("reed", "kai"):
            self.d.note(who, "handback/" + who, "Done. Next: Ada lifts the freeze.", 0)
        row = next(r for r in self.f().needs() if r["kind"] == "turn" and "reed" in r["seats"])
        return row, dict(op="send", id=row["id"], option="answer", text="It is lifted.")

    def test_a_choice_that_went_in_two_halves_rests_a_day_from_the_second(self) -> None:
        (row, data), now = self.two(), time.time()
        with self.assertRaises(RuntimeError):
            needs.act(data, self.f, lambda calls: [*self.d.say(calls[:1]), dict(refused="no")], self.w.set_aside)

        def late(calls: list) -> list:  # the rest lands 23 hours later, and its filing fails, so only the two messages stand for the choice
            if calls[0][0] == "publish":
                return [dict(refused="no")]
            with mock.patch("tz.web.page.time.time", lambda: now + 23 * 3600):
                return self.d.say(calls)
        self.assertFalse(needs.act(data, self.f, late, self.w.set_aside)["filed"])
        shows = lambda at: [len(r["options"]) for r in self.w.fleet_read(at).needs() if r["id"] == row["id"]]
        self.assertEqual((shows(now + 25 * 3600), shows(now + 48 * 3600)), ([], [len(row["options"])]))  # the first half is over a day old, the choice is not. A day after the second it asks again, whole

    def test_undo_takes_back_every_message_of_a_send(self) -> None:
        row, data = self.two()
        got = needs.act(data, self.f, lambda calls: [dict(refused="no")] if calls[0][0] == "publish" else self.d.say(calls), self.w.set_aside)
        self.assertEqual((len(got["sent"]), got["filed"]), (2, False))
        self.assertEqual(sorted(self.act(op="undo", id=row["id"])["cancelled"]), sorted(got["sent"]))
        self.assertEqual([bool(self.f().s.messages.messages[m]["cancelled"]) for m in got["sent"]], [True, True])
        self.assertIn(row["id"], {r["id"] for r in self.f().needs()})

    def test_a_choice_taken_back_and_made_again_rests_a_day_from_the_second(self) -> None:
        row, now = self.row("sync"), time.time()
        data = dict(op="send", id=row["id"], option=row["options"][0]["id"])
        self.act(**data)
        self.act(op="undo", id=row["id"])
        self.assertEqual(self.row("sync")["id"], row["id"])
        self.act_later(23, **data)
        self.assertIsNone(self.sync_at(now + 25 * 3600))

    def test_undo_says_whether_it_was_seen_or_is_an_answer(self) -> None:
        ask = next(r for r in self.f().needs() if r["kind"] == "answer")
        self.act(op="send", id=ask["id"], option="answer", text="Both.")  # nobody has seen it
        with self.assertRaisesRegex(Refused, "stands"):
            self.act(op="undo", id=ask["id"])
        sync = self.row("sync")
        sent = self.act(op="send", id=sync["id"], option=sync["options"][0]["id"])["sent"]
        self.d.read(self.f().s.messages.messages[sent[0]]["target"], sent[0])
        with self.assertRaisesRegex(Refused, "read"):
            self.act(op="undo", id=sync["id"])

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

    def test_a_report_that_waits_on_the_name_agents_use_is_a_row(self) -> None:
        self.d.note("reed", "status/reed", "Waiting on Dana: keep the old column? Demo record.", 0)
        says = lambda: [r["title"] for r in self.f().needs() if r["kind"] == "mention" and "reed" in r["seats"]]
        self.assertEqual(says(), [])
        self.w.local.apply(dict(op="also", name="Dana"), self.w)
        self.w = World(self.d.path, self.w.local, Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        self.assertIn("Waiting on Dana", says()[0])

    def dial(self, option: str) -> dict:
        row = self.f().view()["dial"]["row"]
        return self.act(op="send", id=row["id"], option=option)

    def test_the_dial_is_off_until_the_person_sets_it_and_off_again_when_it_runs_out(self) -> None:
        d = self.f().view()["dial"]
        self.assertEqual((d["level"], d["until"], [(o["id"], o["same"]) for o in d["row"]["options"]]), ("ask", 0, [("ask", True), ("review", False), ("auto4", False), ("auto12", False), ("auto", False)]))  # this morning's ran out
        with self.assertRaisesRegex(Refused, "moved"):  # it is set to that now, so nothing is written
            self.dial("ask")
        self.assertEqual(self.dial("auto4"), dict(ok=True, sent=[]))
        f = self.f()
        d, rec = f.view()["dial"], next(r for r in f.s.claims.claims.values() if r["active"] and r["key"] == "rule/autonomy")
        self.assertEqual((d["level"], rec["agent"], rec["kind"], rec["priority"]), ("autopilot", self.d.ME, "decision", "standing"))
        self.assertAlmostEqual(d["until"], time.time() + 4 * 3600, delta=5)
        self.assertEqual(needs.level(rec["body"], time.time() + 4 * 3600 + 5), "ask")
        self.dial("auto")
        self.assertEqual((self.f().view()["dial"]["until"], [o["id"] for o in self.f().view()["dial"]["row"]["options"] if o["same"]]), (0, ["auto"]))  # every setting keeps its place, and only this one would change nothing
        with self.assertRaisesRegex(Refused, "moved"):
            self.dial("auto")
        self.dial("ask")
        self.assertEqual(self.f().view()["dial"]["level"], "ask")

    def test_code_freeze_is_a_rule_the_person_sets_and_a_note_under_its_key_is_not_it(self) -> None:
        z = self.f().view()["freeze"]
        self.assertEqual((z["on"], z["may"], z["by"], [o["id"] for o in z["row"]["options"]]), (False, True, "", ["on"]))
        self.d.note("reed", "rule/code-freeze", "on: stop everything", 0)  # tz gives a decision only to a seat that may steer, so this is news and no switch
        z = self.f().view()["freeze"]
        self.assertEqual((z["on"], z["by"]), (False, ""))
        self.assertEqual(self.act(op="send", id=z["row"]["id"], option="on"), dict(ok=True, sent=[]))
        f = self.f()
        on, rec = f.view()["freeze"], next(r for r in f.s.claims.claims.values() if r["active"] and r["key"] == "rule/code-freeze")
        self.assertEqual((on["on"], on["by"], on["text"], [o["id"] for o in on["row"]["options"]]), (True, self.d.ME, needs.FROZEN, ["off"]))
        self.assertEqual((rec["agent"], rec["kind"], rec["priority"], rec["body"]), (self.d.ME, "decision", "standing", "on: " + needs.FROZEN))  # the words the panel showed, as tz reads a switch
        self.assertAlmostEqual(on["at"], time.time(), delta=5)
        with self.assertRaisesRegex(Refused, "moved"):  # a panel from before it went on sets nothing
            self.act(op="send", id=z["row"]["id"], option="on")
        self.act(op="send", id=on["row"]["id"], option="off")
        off = self.f().view()["freeze"]
        self.assertEqual((off["on"], off["text"], off["by"], [o["id"] for o in off["row"]["options"]]), (False, "", self.d.ME, ["on"]))
        other = World(self.d.path, Local(self.d.folder / "other.json"), Demo.FLEET, "bo", {}, mode="demo").fleet_read().view()["freeze"]
        self.assertEqual((other["may"], other["row"]["options"]), (False, []))  # a seat that may not steer is offered nothing to press
        self.d.ev("claim", dict(id="sw1", kind="decision", priority="standing", board=None, key="rule/switches", about=[], cites=[], replaces=None, if_seq=None, body="seats: bo"), self.d.ME)
        named = World(self.d.path, Local(self.d.folder / "named.json"), Demo.FLEET, "bo", {}, mode="demo").fleet_read().view()
        self.assertEqual((named["freeze"]["may"], [o["id"] for o in named["freeze"]["row"]["options"]], bool(named["dial"]["row"]["options"])), (True, ["on"], True))  # until a seat that may steer names it

    def test_a_message_passed_on_is_no_answer_and_says_to_whom(self) -> None:
        mid = self.d.msg(self.d.ME, "coordinator", "Who takes the ledger?", ask=True)
        land = lambda: next(m for m in self.f().view()["talk"]["coordinator"] if m["mid"] == mid)
        self.assertEqual((land()["back"], land()["passed"]), (False, []))
        self.d.msg("coordinator", "kai", "From ada: who takes the ledger?", re=mid)
        self.d.msg("coordinator", "nova", "The same question.", re=mid)
        self.d.msg("coordinator", "kai", "And say when.", re=mid)
        both = [self.d.ev("msg", dict(id=f"m9{n}", to=to, target_kind=kind, target=to, body="Stop.", re=f"tz://{self.d.FLEET}/msg/{mid}", ask=False, wake=False, key=None, expires_at=None), "coordinator") for n, (kind, to) in enumerate([("role", "local"), ("board", "ops"), ("task", "t1")])]
        self.assertEqual((len(both), land()["passed"]), (3, ["kai", "nova", "local", "#ops", "task t1"]))
        self.assertEqual((land()["back"], land()["passed"]), (False, ["kai", "nova", "local", "#ops", "task t1"]))  # tz counts the ask as answered by then. The person has no answer
        self.d.msg("coordinator", "reed", "Unrelated.")  # only a message that names it passes it on
        answer = self.d.msg("coordinator", self.d.ME, "Kai takes it.", re=mid)
        self.assertEqual((land()["back"], land()["passed"]), (True, ["kai", "nova", "local", "#ops", "task t1"]))
        self.assertEqual(next(m["of"] for m in self.f().view()["talk"]["coordinator"] if m["mid"] == answer), mid)

    def test_owes_counts_open_questions_between_agents_and_not_the_persons(self) -> None:
        was = self.f().view()["owes"]
        self.d.msg(self.d.ME, "reed", "Is the build green?", ask=True)  # the person's own question is on Needs you and the agent's page
        self.assertEqual(self.f().view()["owes"], was)
        first = self.d.msg("nova", "reed", "Which port?", ask=True)
        self.d.msg("kai", "reed", "Which branch?", ask=True)
        now = self.f().view()["owes"]
        self.assertEqual((now["total"], now["top"][0]), (was["total"] + 2, ["reed", dict(was["top"]).get("reed", 0) + 2]))
        self.assertLessEqual(len(now["top"]), 3)
        self.d.msg("reed", "nova", "8850.", re=first)
        self.assertEqual(self.f().view()["owes"]["total"], was["total"] + 1)

    def test_only_the_persons_own_dial_counts_and_an_old_preview_does_not_set_it(self) -> None:
        old = self.f().view()["dial"]["row"]["id"]
        self.d.note("reed", "rule/autonomy", "level: autopilot", 0)
        d = self.f().view()["dial"]
        self.assertEqual((d["level"], d["by"]), ("ask", "reed"))
        with self.assertRaisesRegex(Refused, "moved"):
            self.act(op="send", id=old, option="auto")
        row = self.f().view()["dial"]["row"]
        for refused, code in (("decision and standing claims require steer right", "rights"), ("CAS conflict: x", "moved")):
            with self.assertRaisesRegex(Refused, code):
                needs.act(dict(op="send", id=row["id"], option="auto"), self.f, lambda calls: [dict(refused=refused)], self.w.set_aside)

    def test_the_away_list_says_what_no_dial_allowed_and_an_undo_is_on_record(self) -> None:
        away = self.f().view()["away"]
        self.assertEqual([(a["seat"], a["recommend"], a["covered"], a["undone"]) for a in away], [("reed", "rebuild it", True, False), ("claude", "keep it for one release", True, False)])
        self.assertEqual([(a["title"], a["row"]["title"]) for a in away], [("Rebuild it", "Rebuild it"), ("Keep it for one release", "Keep it for one release")])  # a line of its own starts with a capital
        self.d.settle("nova", "Drop the table?", "choice", "drop it", "restore it")  # after that dial ran out
        self.d.settle("nova", "Publish 2.7?", "push", "publish it", "none")
        self.dial("auto")
        self.d.settle("kai", "Publish 2.7?", "push", "publish it", "none")  # no level allows a push
        away = self.f().view()["away"]
        self.assertEqual([(a["seat"], a["covered"]) for a in away], [("kai", False), ("nova", False), ("nova", False), ("reed", True), ("claude", True)])
        got = self.act(op="send", id=away[3]["row"]["id"], option="undo")
        f = self.f()
        self.assertEqual((got["filed"], f.s.messages.messages[got["sent"][0]]["target"], f.view()["dial"]["level"]), (True, "reed", "autopilot"))
        self.assertEqual([a["seat"] for a in f.view()["away"] if a["undone"]], ["reed"])
        self.assertTrue(any(r["agent"] == self.d.ME and r["key"] == f"proposal/ada-undo-auto-reed-2-{away[3]['seq']}" for r in f.s.claims.claims.values()))
        self.assertNotIn("proposal/auto-", json.dumps([r["title"] for r in f.needs()]))  # an answer that names the person is no row

    def test_two_in_a_row_undone_turn_the_dial_off_and_two_apart_do_not(self) -> None:
        for apart in (True, False):
            self.dial("auto")
            for seat in ("nova", "claude", "reed"):
                self.d.settle(seat, "Name it total?", "choice", "name it total", "name it back")
            pick = [0, 2] if apart else [0, 1]
            keys = [a["key"] for a in self.f().view()["away"]][:3]
            for i, key in enumerate(keys[p] for p in pick):
                row = next(a["row"] for a in self.f().view()["away"] if a["key"] == key)
                self.assertEqual("rule" in row["options"][0], bool(i) and not apart)
                self.act(op="send", id=row["id"], option="undo")
            self.assertEqual(self.f().view()["dial"]["level"], "autopilot" if apart else "ask")
            if apart:
                self.dial("ask")

    def test_an_undo_counts_for_the_answer_it_named_and_never_for_a_later_one_with_its_number(self) -> None:
        self.dial("auto")
        for n in range(2):  # the second time the agent has withdrawn the first, so its number is free again
            self.d.settle("nova", f"Drop table {n}?", "choice", f"drop {n}", "restore it")
            new = self.f().view()["away"][0]
            self.assertEqual((new["recommend"], new["undone"], bool(new["row"])), (f"drop {n}", False, True))
            if not n:
                self.act(op="send", id=new["row"]["id"], option="undo")
                self.d.ev("claim", dict(kind="evidence", id="gone", priority="low", key=new["key"], body=None, replaces=new["row"]["refs"][0]), "nova")
                self.d.auto -= 1
        away = self.f().view()["away"]
        self.assertEqual([(a["recommend"], a["undone"], a["covered"]) for a in away[:2]], [("drop 1", False, True), ("drop 0", True, True)])  # a withdrawn one stays
        self.assertEqual(away[0]["key"], away[1]["key"])
        self.assertIn("rule", away[0]["row"]["options"][0])  # and it still counts as the one before

    def test_a_setting_that_the_name_agents_use_wrote_is_in_force_and_can_be_stopped(self) -> None:
        self.w.local.apply(dict(op="also", name="boss"), self.w)
        self.w = World(self.d.path, self.w.local, Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        self.d.note("boss", "rule/autonomy", "level: autopilot\nuntil : 2099-01-01T04:00", 0)
        d = self.f().view()["dial"]
        self.assertEqual((d["level"], d["by"], d["gap"], d["fix"], d["until"]), ("autopilot", "", "ada", True, 4070923200))  # the time as tz ask reads it: UTC. It answers for boss alone
        self.assertIn("auto", [o["id"] for o in d["row"]["options"]])  # so setting it again is offered, which takes in both names
        self.dial("ask")
        self.assertEqual(self.f().view()["dial"]["level"], "ask")

    def world(self, **more: str) -> None:
        self.w = World(self.d.path, self.w.local, Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo", **more)

    def test_a_setting_from_the_name_the_page_only_suggests_shows_as_on_and_can_be_stopped(self) -> None:
        self.world(hint="boss")
        self.d.note("boss", "rule/autonomy", "level: autopilot", 0)
        self.d.settle("nova", "Drop it?", "choice", "drop it", "restore it", to="boss")
        v = self.f().view()
        self.assertEqual((v["dial"]["level"], v["dial"]["on"], v["dial"]["by"], v["away"][0]["seat"], v["away"][0]["covered"]), ("autopilot", "boss", "", "nova", True))
        self.dial("ask")
        self.assertEqual(self.f().view()["dial"]["level"], "ask")
        self.d.note("boss", "rule/autonomy", "level: autopilot", 0)
        self.w.local.apply(dict(op="also", name=Demo.ME), self.w)  # they said boss is someone else
        self.world(hint="boss")
        self.assertEqual((self.f().view()["dial"]["level"], self.f().view()["dial"]["by"]), ("ask", "boss"))

    def test_only_the_computer_s_own_user_can_name_others(self) -> None:
        self.w.local.apply(dict(op="also", name="boss"), self.w)
        self.world(persons=("someone",))  # the page runs with --me ada
        self.d.note(Demo.ME, "rule/autonomy", "level: autopilot\nnames: boss", 0)
        self.d.settle("nova", "Drop it?", "choice", "drop it", "restore it", to="boss")
        v = self.f().view()
        self.assertEqual((v["dial"]["level"], v["dial"]["gap"], v["dial"]["fix"], v["away"][0]["covered"]), ("autopilot", "boss", False, False))  # tz would have sent that one
        self.dial("ask")
        self.assertEqual([o["rule"]["names"] for o in self.f().view()["dial"]["row"]["options"]], [[]] * 5)

    def test_an_answer_its_agent_wrote_over_stays_and_one_it_only_reworded_shows_once(self) -> None:
        self.dial("auto")
        def over(it: dict, body: str) -> None:
            self.d.ev("claim", dict(kind="evidence", id=f"over{self.d.n}", priority="low", key=it["key"], body=body, replaces=it["row"]["refs"][0] if it["row"] else next(a for a, r in self.f().s.claims.claims.items() if r["seq"] == it["seq"])), it["seat"])
        for n in range(3):
            self.d.settle("nova", f"Drop {n}?", "choice", f"drop {n}", "restore it")
        away = self.f().view()["away"]
        self.act(op="send", id=away[1]["row"]["id"], option="undo")
        over(self.f().view()["away"][1], "Undone as you asked.")
        old = next(r for r in self.f().s.claims.claims.values() if r["seq"] == away[2]["seq"])
        over(away[2], old["body"].replace("restore it", "restore it from the copy"))
        now = self.f().view()["away"]
        self.assertEqual([(a["recommend"], a["undone"]) for a in now[:3]], [("drop 2", False), ("drop 1", True), ("drop 0", False)])
        self.assertEqual((len(now), "rule" in now[0]["row"]["options"][0]), (len(away), True))

    def test_the_number_since_catch_up_counts_past_the_list(self) -> None:
        self.w.local.apply(dict(op="caught", seq=self.f().s.seq), self.w)
        self.dial("auto")
        for n in range(75):
            self.d.settle("nova", f"Name {n}?", "choice", "yes", "no")
        v = self.f().view()
        self.assertEqual((len(v["away"]), v["away_new"], v["away_n"]), (60, 75, 77))

    def test_a_new_name_shows_that_the_setting_does_not_cover_it_and_keeps_what_was_answered(self) -> None:
        def called(name: str) -> None:
            self.w.local.apply(dict(op="also", name=name), self.w)
            self.w = World(self.d.path, self.w.local, Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        called("boss")
        self.dial("auto")
        self.d.settle("nova", "Drop it?", "choice", "drop it", "restore it", to="boss")
        called("dana")
        v = self.f().view()
        self.assertEqual((v["dial"]["gap"], [o["id"] for o in v["dial"]["row"]["options"] if o["same"]], v["away"][0]["seat"], v["away"][0]["covered"]), ("dana", [], "nova", True))  # set again, it takes that name in
        self.dial("auto")
        self.assertEqual(self.f().view()["dial"]["gap"], "")

    def test_an_answer_that_cites_a_stopped_setting_is_not_shown_as_allowed(self) -> None:
        self.dial("auto")
        old = next(a for a, r in self.f().dials.items() if r["active"])
        self.dial("ask")
        self.d.settle("nova", "Drop it?", "choice", "drop it", "restore it", cites=old)
        self.assertFalse(self.f().view()["away"][0]["covered"])

    def test_a_loop_of_answers_is_counted_in_full_and_read_fast(self) -> None:
        self.dial("auto")
        for n in range(1500):
            self.d.settle("nova", f"Name {n}?", "choice", "yes", "no")
        f, t = self.f(), time.time()
        v = f.view()
        self.assertEqual((len(v["away"]), v["away_n"]), (60, 1502))
        self.assertLess(time.time() - t, 2)

    def test_an_undo_whose_filing_failed_still_counts_as_undone(self) -> None:
        row = self.f().view()["away"][0]["row"]
        got = needs.act(dict(op="send", id=row["id"], option="undo"), self.f, lambda calls: [dict(refused="no")] if calls[0][0] == "publish" else self.d.say(calls), self.w.set_aside)
        self.assertEqual((got["filed"], self.f().view()["away"][0]["undone"]), (False, True))

    def test_a_talk_has_both_sides_in_order_and_how_mine_landed(self) -> None:
        mine = self.d.msg(Demo.ME, "reed", "Use the new name.")
        self.d.msg("reed", Demo.ME, "Done, in both files.", re=mine)
        self.d.msg("reed", Demo.ME, "handback/x from reed: a note that tz sends beside a report")
        self.d.msg("reed", Demo.ME, "finding/stuck-reed-1 from reed: nobody reviews it")  # no report on the page, so it stays
        self.d.msg("reed", "claude", "Not for the person.")
        gone = self.d.msg(Demo.ME, "reed", "Taken back.")
        self.d.ev("msg.cancel", dict(id=gone), Demo.ME)
        talk = self.f().view()["talk"]
        said = [(m["mine"], m["body"]) for m in talk["reed"]]
        self.assertEqual(said[-3:], [(True, "Use the new name."), (False, "Done, in both files."), (False, "finding/stuck-reed-1 from reed: nobody reviews it")])
        self.assertTrue(next(m for m in talk["reed"] if m["body"] == "Use the new name.")["replied"])
        self.assertEqual([m["seq"] for m in talk["reed"]], sorted(m["seq"] for m in talk["reed"]))
        self.assertNotIn(Demo.ME, talk)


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
                        c.request(verb, path, body=body, headers={"X-Fleet-Key": s.door.key} | headers)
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
                nudge = next(r for r in v["needs"] if r["kind"] == "sync")
                rid = nudge["id"]
                send = dict(op="send", id=rid, option="sync")
                hdr = {"Origin": origin, "Content-Type": "application/json", "X-Fleet-Action": "needs"}
                self.assertEqual(call("/needs", hdr | {"X-Fleet-Action": "send"}, "POST", json.dumps(send))[0], 403)
                self.assertEqual(call("/needs", hdr | {"Origin": "http://wrong.invalid"}, "POST", json.dumps(send))[0], 403)
                status, body = call("/needs", hdr, "POST", json.dumps(send))
                self.assertEqual((status, len(json.loads(body)["sent"])), (200, len(nudge["options"][0]["messages"])))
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

    def test_a_person_who_has_not_written_yet_may_press_what_their_seat_may_set(self) -> None:
        self.assertEqual(self.tz("bob", "put", "note/x", "hello").returncode, 0)
        with mock.patch.dict(os.environ, self.env, clear=True):
            home = os.path.join(self.tmp, "home")
            w = World(fleet_log_path("vw", home), Local(Path(self.tmp) / "local.json"), "vw", "ada", {}, mode="live")
            say, read = wire_say("vw", home, "ada"), lambda: w.fleet_read().view()
            self.assertNotIn("ada", w.fleet_read().agents)
            self.assertTrue(read()["freeze"]["may"])
            for option in ("on", "off"):
                needs.act(dict(op="send", id=read()["freeze"]["row"]["id"], option=option), w.fleet_read, say, lambda _: None)
                self.assertEqual((read()["freeze"]["on"], read()["freeze"]["by"], read()["freeze"]["may"]), (option == "on", "ada", True))
            w.role = ""  # a fleet on another computer: what this seat would join as is not known
            w.me = "eve"
            w.cached = None
            self.assertEqual((read()["freeze"]["may"], read()["freeze"]["row"]["options"], read()["dial"]["row"]["options"]), (False, [], []))

    def test_send_is_a_notice_and_cancel_takes_it_back(self) -> None:
        asked = self.tz("bob", "ask", "ada", "ship it?")
        self.assertEqual(asked.returncode, 0, asked.stdout + asked.stderr)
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

    def test_a_dial_set_on_the_page_answers_an_ask_to_the_name_agents_use(self) -> None:
        home, me = os.path.join(self.tmp, "home"), os_user()
        if not me:
            self.skipTest("no login name")
        said = ("--kind", "choice", "--recommend", "ship it", "--undo", "unship it")
        self.assertEqual(self.tz("bob", "ask", "boss", "Ship the flag?", *said).returncode, 0)
        with mock.patch.dict(os.environ, self.env, clear=True):
            local = Local(Path(self.tmp) / "local.json")
            local.save(local.load() | dict(also="boss"))
            w = World(fleet_log_path("vw", home), local, "vw", me, {}, mode="live")
            say = wire_say("vw", home, me)
            v = w.fleet_read().view()
            self.assertEqual((v["dial"]["level"], v["away"]), ("ask", []))  # off by default, and that ask was sent
            needs.act(dict(op="send", id=v["dial"]["row"]["id"], option="auto4"), w.fleet_read, say, lambda _: None)
            got = self.tz("bob", "ask", "boss", "Name it total?", *said)
            self.assertIn("ok auto", got.stdout, got.stderr)
            self.assertNotIn("ok auto", self.tz("bob", "ask", "boss", "Push it?", "--kind", "push", "--recommend", "push", "--undo", "revert").stdout)
            v = w.fleet_read().view()
            self.assertEqual([(a["seat"], a["question"], a["covered"]) for a in v["away"]], [("bob", "Name it total?", True)])
            got2 = needs.act(dict(op="send", id=v["away"][0]["row"]["id"], option="undo"), w.fleet_read, say, lambda _: None)
            self.assertTrue(got2["filed"])
            v = w.fleet_read().view()
            self.assertTrue(v["away"][0]["undone"])
            needs.act(dict(op="send", id=v["dial"]["row"]["id"], option="ask"), w.fleet_read, say, lambda _: None)
            self.assertNotIn("ok auto", self.tz("bob", "ask", "boss", "Name it sum?", *said).stdout)  # a stop holds from the next ask on

    def test_a_dial_set_under_the_name_the_person_gave_the_page_answers_for_the_name_agents_use(self) -> None:
        home = os.path.join(self.tmp, "home")
        said = ("--kind", "choice", "--recommend", "ship it", "--undo", "unship it")
        self.assertIn("ok put ask/boss", self.tz("bob", "ask", "boss", "Ship the flag?", *said).stdout)
        with mock.patch.dict(os.environ, self.env, clear=True):
            self.assertTrue(be("vw", home, "kim"))  # what `tz fleet --me kim` does
            page = make(0, fleet="vw", home=home, me=person_of("vw", home))
            try:
                w = page.world
                w.local.save(w.local.load() | dict(also="boss"))
                v = w.fleet_read().view()
                self.assertEqual((w.me, v["dial"]["fix"]), ("kim", True))
                needs.act(dict(op="send", id=v["dial"]["row"]["id"], option="auto4"), w.fleet_read, page.say, lambda _: None)
                got = self.tz("bob", "ask", "boss", "Name it total?", *said)
                self.assertIn("ok auto", got.stdout, got.stderr)
                self.assertEqual([(a["question"], a["covered"]) for a in w.fleet_read().view()["away"]], [("Name it total?", True)])
            finally:
                page.server_close()

    def test_an_agents_seat_is_not_kept_as_the_persons_name(self) -> None:
        home = os.path.join(self.tmp, "home")
        self.assertEqual(self.tz("bob", "me", "model=m-1").returncode, 0)
        self.assertEqual(self.tz("sal", "put", "note/s", "read for sal").returncode, 0)  # an agent wrote under the person's name, with no card
        with mock.patch.dict(os.environ, self.env, clear=True):
            for name in ("bob", "lead", "Lead", "coordinator"):
                self.assertFalse(be("vw", home, name), name)
            self.assertNotIn("bob", person_seats("vw", home))
            self.assertTrue(be("vw", home, "sal"))
            self.assertEqual(person_seats("vw", home)[0], "sal")

    def test_the_page_of_a_real_fleet_looks_for_the_coordinators_driver_and_seldom_again_after_a_no(self) -> None:
        import fcntl
        self.assertEqual(self.tz("bob", "put", "note/x", "hello").returncode, 0)  # a fleet with no coordinator seat
        home = os.path.join(self.tmp, "home")
        os.makedirs(os.path.join(home, "vw", "drivers"), exist_ok=True)
        path = os.path.join(home, "vw", "drivers", "coordinator.lock")
        with mock.patch.dict(os.environ, self.env, clear=True), make(0, fleet="vw", home=home, me="ada") as s:
            with open(path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertTrue(s.world.driven())
                self.assertEqual({k: s.world.view()["coordinator"].get(k) for k in ("seat", "state", "driver")}, dict(seat="coordinator", state="absent", driver=True))
            self.assertFalse(s.world.driven())  # after a yes it looks each time, so a driver that died is seen at once
            self.assertIsNone(s.world.view()["coordinator"])
            with open(path, "a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.assertFalse(s.world.driven())  # after a no it does not look again for ten seconds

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
