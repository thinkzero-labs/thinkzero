"""tz fleet on a made-up fleet in a temp folder. Nothing here reaches a real fleet or a browser."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from tz.web import page as fleet
from tz.web.page import Demo, Local, Refused, World, dispatch


class Base(unittest.TestCase):
    def setUp(self):
        self.d = Demo(tempfile.mkdtemp(prefix="tz-fleet-test-"))
        self.w = World(self.d.path, Local(self.d.folder / "local.json"), Demo.FLEET, Demo.ME, Demo.NAMES, mode="demo")
        self.sends = []

    def thread(self, tid):
        return next(t for t in self.w.view()["threads"] if t["id"] == tid)

    def send(self, sender, target, body, key):
        self.sends.append((sender, target, key))
        return self.d.send(sender, target, body, key)

    def data(self, **kw):
        base = dict(sender="nova", seat="claude", project="Ledger", title="Example", body="Check r2",
                    rid="a" * 16, thread="a" * 16, after="")
        return base | kw

    def submit(self, **kw):
        return dispatch(self.data(**kw), self.w, self.send)

    def refused(self, code, **kw):
        with self.assertRaises(Refused) as e:
            self.submit(**kw)
        self.assertEqual(e.exception.code, code)


class States(Base):
    def test_fixture(self):
        native, review = self.thread(Demo.T1), self.thread(Demo.T2)
        self.assertEqual((native["state"], native["stale"], native["latest"]), ("queued", True, "m7"))
        self.assertEqual([i["kind"] for i in review["items"]], ["request", "reply", "request", "system"])
        # A program bounce is not a reply. The earlier answer stays as evidence.
        self.assertEqual((review["state"], review["items"][0]["state"], review["items"][1]["re"]), ("undelivered", "replied", "m3"))
        self.assertTrue(review["closed"])
        self.assertFalse(review["items"][2]["read"])  # unread when the seat closed: it waits for the seat

    def test_failed_wake_is_not_a_reply_and_a_new_offer_replaces_it(self):
        act = lambda op: self.d.act(dict(op=op, thread=Demo.T1), self.w)
        act("offer")
        act("release")
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["items"][-1]["wake"]["kind"]), ("queued", "released"))
        act("offer")
        self.assertEqual(self.thread(Demo.T1)["items"][-1]["wake"]["kind"], "offered")

    def test_three_failed_wakes_stop_and_a_follow_up_starts_clean(self):
        act = lambda op: self.d.act(dict(op=op, thread=Demo.T1), self.w)
        for _ in range(3):
            act("offer")
            act("release")
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["wake"], t["items"][-1]["wake"]["tries"]), ("queued", "failed", 3))
        self.submit(thread=Demo.T1, title="native", rid="b" * 16, after=str(t["seq"]))
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["wake"]), ("queued", ""))

    def test_an_answer_inside_an_open_wake_is_working_until_the_turn_lands(self):
        act = lambda op: self.d.act(dict(op=op, thread=Demo.T1), self.w)
        act("reply")
        self.assertEqual(self.thread(Demo.T1)["wake"], "")  # an answer with no wake says nothing about a turn
        self.d.build()
        act("offer")
        act("reply")
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["wake"]), ("replied", "working"))
        act("landed")
        self.assertEqual(self.thread(Demo.T1)["wake"], "finished")

    def test_a_lost_driver_is_not_an_end(self):
        act = lambda op: self.d.act(dict(op=op, thread=Demo.T1), self.w)
        act("lost")
        self.assertEqual((self.thread(Demo.T1)["state"], self.thread(Demo.T1)["wake"]), ("queued", "lost"))
        act("reply")
        self.assertEqual((self.thread(Demo.T1)["state"], self.thread(Demo.T1)["wake"]), ("replied", "lost"))
        act("landed")  # a stalled driver that comes back still ends the turn
        self.assertEqual(self.thread(Demo.T1)["wake"], "finished")

    def test_ladder(self):
        act = lambda op: self.d.act(dict(op=op, thread=Demo.T1), self.w)
        act("offer")
        self.assertEqual(self.thread(Demo.T1)["items"][-1]["wake"]["kind"], "offered")
        act("landed")
        t = self.thread(Demo.T1)
        # The driver's command exiting proves nothing about the worker.
        self.assertEqual((t["state"], t["items"][-1]["wake"]["kind"]), ("queued", "landed"))
        act("read")
        self.assertEqual(self.thread(Demo.T1)["state"], "read")
        act("unrelated")
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], len(t["items"])), ("unmatched", 3))
        act("reply")
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["items"][-1]["kind"], t["items"][-1]["re"]), ("replied", "reply", "m7"))
        reply = t["items"][-1]["mid"]
        self.w.local.apply(dict(op="verify", mid=reply, note="Ran the replay"), self.w)
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["items"][-1]["verified"]["note"]), ("verified", "Ran the replay"))
        # A reply followed by an outstanding ask: the thread waits again, the proof stays.
        self.submit(thread=Demo.T1, title="native", rid="b" * 16, after=str(t["seq"]), body="One more check")
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["items"][-2]["verified"]["note"], t["items"][-3]["state"]), ("queued", "Ran the replay", "verified"))

    def test_the_latest_reply_is_the_one_to_verify(self):
        act = lambda op: self.d.act(dict(op=op, thread=Demo.T1), self.w)
        act("reply")
        ack = self.thread(Demo.T1)["items"][-1]["mid"]
        self.w.local.apply(dict(op="verify", mid=ack), self.w)
        self.assertEqual(self.thread(Demo.T1)["state"], "verified")
        act("reply")  # the result lands after the checked acknowledgement
        self.assertEqual(self.thread(Demo.T1)["state"], "replied")

    def test_only_the_asked_seat_answering_the_sender_counts(self):
        self.d.msg("claude", "reed", "to someone else", re="m7")
        self.d.msg("reed", "nova", "from someone else", re="m7")
        t = self.thread(Demo.T1)
        # tz counts any --re as the answer, so the page says to check. Neither message shows as a reply.
        self.assertEqual((t["state"], [i["kind"] for i in t["items"]]), ("unmatched", ["request", "reply", "request"]))
        self.d.ev("msg", dict(id="m901", to="#room", target_kind="board", target="room", body="[Fleet/Ledger/board] x", re=None, ask=True, wake=False,
                              key="brief:Ledger:" + "9" * 16 + ":" + "9" * 16, expires_at=None), "nova")
        self.assertNotIn("9" * 16, [t["id"] for t in self.w.view()["threads"]])
        self.d.ev("msg.cancel", dict(id="m7"), "nova")
        self.assertEqual(self.thread(Demo.T1)["state"], "cancelled")

    def test_close_after_read(self):
        self.d.act(dict(op="read", thread=Demo.T1), self.w)
        self.d.act(dict(op="close", thread=Demo.T1), self.w)
        t = self.thread(Demo.T1)
        self.assertEqual((t["state"], t["items"][-1]["kind"]), ("undelivered", "system"))
        self.assertTrue(t["items"][0]["read"])  # read, then closed: the page must not say it waits
        self.refused("closed", thread=Demo.T1, title="native", rid="b" * 16, after=str(t["seq"]))
        self.d.act(dict(op="rejoin", thread=Demo.T1), self.w)
        self.assertFalse(self.thread(Demo.T1)["closed"])

    def test_private_and_other_messages_stay_out(self):
        self.d.ev("claim", dict(kind="question", id="x1", priority="low", body="hidden-board-value", key="finding/secret", board="internal"), "reed")
        self.d.ev("msg", dict(id="m900", to="#internal", target_kind="board", target="internal", body="hidden-board-msg", re=None, ask=False, wake=False, key=None, expires_at=None), "reed")
        self.d.msg("reed", "nova", "hidden-direct-msg")
        self.d.msg("reed", "nova", "hidden-wrong-author", re="m7")
        self.d.note("reed", "finding/demo-leak", "token: API_KEY=dummy-value-123", 0)
        text = json.dumps(self.w.view())
        for secret in ("hidden-board-value", "hidden-board-msg", "hidden-direct-msg", "hidden-wrong-author", "dummy-value-123"):
            self.assertNotIn(secret, text)

    def test_newlines_kept_unless_redacted(self):
        self.assertEqual(fleet.clean("one\n\ntwo  three", 100), "one\ntwo three")
        self.assertNotIn("\n", fleet.clean("API_KEY=\nabc123 next", 100))
        self.assertNotIn("abc123", fleet.clean("API_KEY=\nabc123 next", 100))

    def test_a_plain_word_is_not_taken_for_a_key(self):
        for text in ["run the task-runner", "risk-free and desk-bound", "see ask/ada/task-7"]:
            self.assertEqual(fleet.safe(text), text)
        for text in ["use sk-ant-abc123", "(sk-abc123)", "x=ghp_abc123", "hf_abc123", "npm_abc123", "a/xoxb-abc123"]:
            self.assertNotIn("abc123", fleet.safe(text))

    def test_a_record_or_seat_with_a_plain_name_shows_and_one_shaped_like_a_key_does_not(self):
        self.d.join("task-runner", "claude")
        self.d.note("task-runner", "finding/desk-check-1", "Open: the desk check failed twice. Demo record.", 0)
        self.d.note("reed", "finding/password-reset-2", "Open: the reset mail is late. Demo record.", 0)
        self.d.note("reed", "finding/" + "a1B2" * 9, "Open: this key is shaped like a token. Demo record.", 0)
        text = json.dumps(self.w.view())
        self.assertIn("task-runner", [a["seat"] for a in self.w.view()["seats"]])
        self.assertIn("finding/desk-check-1", text)
        self.assertIn("finding/password-reset-2", text)
        self.assertNotIn("a1B2a1B2", text)


class Wake(unittest.TestCase):
    """wake_of on plain driver records. Each row is kind, through, seq. The request is at seq 10."""
    def ev(self, *rows):
        return [dict(kind=k, through=through, seq=seq, at=seq) for k, through, seq in rows]

    def test_a_command_that_ran_ends_the_story_and_later_mail_does_not_change_it(self):
        e = self.ev(("offer", 10, 11), ("landed", 10, 12), *((k, 30, 31 + i) for i, k in enumerate(["offer", "release"] * 3)))
        self.assertEqual(fleet.wake_of(e, 10, 0), dict(kind="landed", at=12))
        self.assertEqual(fleet.wake_of(e, 30, 0), dict(kind="failed", at=36, tries=3))

    def test_records_for_older_mail_say_nothing(self):
        self.assertIsNone(fleet.wake_of(self.ev(("offer", 5, 6), ("landed", 5, 7), ("offer", 9, 11), ("release", 9, 12)), 10, 0))

    def test_an_open_offer_is_only_an_offer_however_old(self):
        self.assertEqual(fleet.wake_of(self.ev(("offer", 10, 11)), 10, 0), dict(kind="offered", at=11))

    def test_an_answer_belongs_to_the_turn_it_came_from(self):
        e = self.ev(("offer", 10, 11))
        self.assertEqual(fleet.wake_of(e, 10, 15)["kind"], "working")
        self.assertEqual(fleet.wake_of(e + self.ev(("landed", 10, 16)), 10, 15)["kind"], "finished")
        self.assertEqual(fleet.wake_of(e + self.ev(("release", 10, 16)), 10, 15)["kind"], "released")
        # The turn had ended before the answer came, so the answer was not written inside it.
        self.assertIsNone(fleet.wake_of(self.ev(("offer", 10, 11), ("landed", 10, 12)), 10, 15))


class Roles(Base):
    """Who speaks comes from the fleet, not from a list in the code."""
    def test_a_seat_coordinates_only_by_its_own_record(self):
        self.d.note("iris", "page/coordinator/reed", "yes", 0)  # written for another seat
        self.assertEqual(list(self.w.view()["senders"]), ["nova", "claude"])
        self.d.note("claude", "page/coordinator/claude", "no, withdrawn", 0)
        self.assertEqual(list(self.w.view()["senders"]), ["nova"])
        self.refused("invalid", sender="claude", seat="iris")

    def test_a_closed_seat_does_not_coordinate_and_its_threads_stay(self):
        self.d.close("nova")
        v = self.w.view()
        self.assertEqual(list(v["senders"]), ["claude"])
        self.assertEqual(self.thread(Demo.T1)["sender"], "nova")
        self.refused("invalid", sender="nova", seat="reed")
        with self.assertRaises(Refused):
            self.w.local.apply(dict(op="coordinator", project="Ledger", seat="nova"), self.w)
        self.assertEqual(self.sends, [])
        self.d.close("claude")
        self.assertEqual(list(self.w.view()["senders"]), [])
        self.submit(sender="ada", seat="reed", title="Direct")  # with no open coordinator the person asks agents directly
        self.assertEqual(self.thread("a" * 16)["seat"], "reed")

    def test_with_no_coordinator_the_person_asks_agents_directly(self):
        for seat in ("nova", "claude"):
            self.d.note(seat, f"page/coordinator/{seat}", "no", 0)
        self.submit(sender="ada", seat="claude", title="Direct")
        t = self.thread("a" * 16)
        self.assertEqual((t["sender"], t["seat"], t["line"]), ("ada", "claude", False))
        p = next(p for p in self.w.view()["projects"] if p["name"] == "Ledger")
        self.assertEqual((p["coordinator"], p["threads"]), ("ada", 3))  # the two they sent stay readable
        self.assertEqual(self.thread(Demo.T1)["sender"], "nova")
        self.refused("invalid", sender="nova", seat="claude", title="native", thread=Demo.T1, rid="b" * 16, after=str(self.thread(Demo.T1)["seq"]))

    def test_the_persons_thread_to_a_past_coordinator_is_no_longer_their_line(self):
        self.submit(sender="ada", seat="nova", title="Direction")
        self.assertTrue(self.thread("a" * 16)["line"])
        self.d.note("nova", "page/coordinator/nova", "no", 0)
        self.assertFalse(self.thread("a" * 16)["line"])

    def test_a_seat_that_offers_later_cannot_take_a_project_by_sending(self):
        self.d.note("reed", "page/coordinator/reed", "yes", 0)
        self.d.ask("reed", "claude", "Ledger", "7" * 16, "mine now", "Do this instead.", 0)
        p = next(p for p in self.w.view()["projects"] if p["name"] == "Ledger")
        self.assertEqual(p["coordinator"], "nova")
        self.submit(sender="ada", seat="nova", title="Direction")
        self.refused("invalid", sender="ada", seat="reed", title="Direction", rid="b" * 16, thread="b" * 16)

    def test_a_project_the_person_started_stays_theirs_when_agents_offer(self):
        for seat in ("nova", "claude"):
            self.d.note(seat, f"page/coordinator/{seat}", "no", 0)
        self.d.act(dict(op="reset"), self.w)
        for seat in ("nova", "claude"):
            self.d.note(seat, f"page/coordinator/{seat}", "no", 0)
        self.submit(sender="ada", seat="claude", project="Docs", title="One")
        self.submit(sender="ada", seat="nova", project="Docs", title="Two", rid="b" * 16, thread="b" * 16)
        self.d.act(dict(op="offers"), self.w)
        v = self.w.view()
        mine = {t["seat"]: t["line"] for t in v["threads"] if t["project"] == "Docs"}
        p = {p["name"]: p["coordinator"] for p in v["projects"]}
        self.assertEqual((mine, p["Docs"]), ({"claude": False, "nova": False}, "ada"))
        self.submit(sender="ada", seat="reed", project="Docs", title="Three", rid="c" * 16, thread="c" * 16)  # still asks anyone
        self.refused("invalid", sender="nova", seat="reed", project="Docs", rid="d" * 16, thread="d" * 16)
        # A project nobody has written to yet is the person's too, until they hand it off.
        self.w.local.apply(dict(op="goal", project="Site", text="Demo goal"), self.w)
        self.assertEqual(next(p for p in self.w.view()["projects"] if p["name"] == "Site")["coordinator"], "ada")
        self.w.local.apply(dict(op="coordinator", project="Docs", seat="nova"), self.w)
        self.assertEqual(next(p for p in self.w.view()["projects"] if p["name"] == "Docs")["coordinator"], "nova")
        self.refused("invalid", sender="ada", seat="reed", project="Docs", title="Three", rid="e" * 16, thread="c" * 16, after=str(self.thread("c" * 16)["seq"]))

    def test_only_narrows_who_can_be_asked(self):
        w = World(self.d.path, Local(self.d.folder / "local.json"), Demo.FLEET, Demo.ME, Demo.NAMES, only={"claude"}, mode="demo")
        with self.assertRaises(Refused):
            dispatch(self.data(seat="reed"), w, self.send)
        dispatch(self.data(), w, self.send)
        self.assertEqual(set(w.view()["targets"]), {"claude"})

    def test_nothing_in_the_view_names_a_seat_the_fleet_does_not_have(self):
        v = self.w.view()
        self.assertEqual((v["fleet"], v["human"], list(v["senders"])), ("demo", "ada", ["nova", "claude"]))
        self.assertEqual(set(v["targets"]), {"nova", "claude", "iris", "reed", "kai", "coordinator"})
        self.assertEqual({s["seat"] for s in v["seats"]}, {"nova", "claude", "iris", "reed", "kai", "coordinator", "ada"})


class Owner(Base):
    """Only a key's author can replace it, so the coordinator writes summary/<project>/<its seat>."""
    def test_the_coordinators_own_key_wins_and_a_borrowed_seat_name_is_ignored(self):
        say = lambda text: json.dumps(dict(headline=text))
        self.d.note("nova", "summary/ledger/nova", say("Nova says"), 0)
        self.d.note("iris", "summary/ledger/claude", say("Not Claude"), 0)
        self.d.note("iris", "summary/ledger/iris", say("Iris says, newer"), 0)
        got = self.w.view()["summaries"]["Ledger"]
        self.assertEqual((got["headline"], got["seat"], got["key"]), ("Nova says", "nova", "summary/ledger/nova"))
        self.w.local.apply(dict(op="coordinator", project="Ledger", seat="claude"), self.w)
        self.assertEqual(self.w.view()["summaries"]["Ledger"]["headline"], "Iris says, newer")  # no coordinator summary yet: newest


class Voice(Base):
    """With a coordinator on the fleet, the person's own messages go to it and nowhere else."""
    def test_the_person_asks_the_coordinator_and_does_not_become_it(self):
        r = self.submit(sender="ada", seat="nova", title="Direction")
        t = self.thread("a" * 16)
        self.assertEqual((t["sender"], t["seat"], t["state"], t["items"][0]["mid"]), ("ada", "nova", "queued", r["mid"]))
        p = next(p for p in self.w.view()["projects"] if p["name"] == "Ledger")
        self.assertEqual((p["coordinator"], p["threads"]), ("nova", 2))
        self.d.act(dict(op="reply", thread="a" * 16), self.w)
        self.assertEqual(self.thread("a" * 16)["state"], "replied")

    def test_the_person_cannot_ask_anyone_else_or_be_picked_as_coordinator(self):
        for seat in ("iris", "claude", "ada"):
            self.refused("invalid", sender="ada", seat=seat)
        self.assertEqual(self.sends, [])
        with self.assertRaises(Refused):
            self.w.local.apply(dict(op="coordinator", project="Ledger", seat="ada"), self.w)

    def test_after_a_switch_the_person_asks_the_new_coordinator(self):
        self.submit(sender="ada", seat="nova", title="Direction")
        t = self.thread("a" * 16)
        self.w.local.apply(dict(op="coordinator", project="Ledger", seat="claude"), self.w)
        self.refused("invalid", sender="ada", seat="nova", title="Direction", rid="b" * 16, after=str(t["seq"]))
        self.submit(sender="ada", seat="claude", title="Direction", rid="c" * 16, thread="c" * 16)
        self.assertEqual(len(self.sends), 2)


class Wire(unittest.TestCase):
    """The one place the page writes to a fleet: a real tz send to a real daemon in a temp home."""
    def test_the_child_sees_where_tz_lives_and_nothing_else(self):
        env = fleet.child_env({"HOME": "/h", "PATH": "/p", "TZ_TELEMETRY": "0", "OPENAI_API_KEY": "x", "TZ_SEAT_FILE": "/s", "TZ_AGENT": "other"}, "f", "ada")
        self.assertEqual(env, {"HOME": "/h", "PATH": "/p", "TZ_TELEMETRY": "0", "TZ_FLEET": "f", "TZ_AGENT": "ada"})

    def test_a_reviewed_request_lands_as_a_keyed_ask_from_the_person_and_then_from_a_coordinator(self):
        from tz import Fleet
        from tz.daemon.paths import fleet_log_path
        from tz.daemon.server import serve

        with tempfile.TemporaryDirectory() as tmp, mock.patch.dict(os.environ, {"TMPDIR": tmp + "/", "HOME": tmp, "TZ_TELEMETRY": "0"}):
            for k in ("TZ_AGENT", "TZ_FLEET", "TZ_SEAT_FILE"):
                os.environ.pop(k, None)
            with Fleet("pagefleet", home=tmp) as f, serve(f, home=tmp):
                env = {k: os.environ[k] for k in ("HOME", "PATH", "PYTHONPATH", "TMPDIR") if k in os.environ} | {"TZ_AGENT": "claude"}
                subprocess.run([sys.executable, "-m", "tz", "me", "harness=claude", "--fleet", "pagefleet", "--home", tmp], env=env, capture_output=True, timeout=30, check=True)
                w = World(fleet_log_path("pagefleet", tmp), Local(Path(tmp) / "page.json"), "pagefleet", "ada")
                data = dict(sender="ada", seat="claude", title="Hello", project="Demo", body="Say hi", rid="a" * 16, thread="a" * 16, after="")
                sent = dispatch(data, w, fleet.wire("pagefleet", tmp))
                again = dispatch(data, w, fleet.wire("pagefleet", tmp))
                t = w.view()["threads"]
                # Claude offers to coordinate and Ada hands it the project. The page then sends in its name, to another agent.
                tz = [sys.executable, "-m", "tz"]
                where = ["--fleet", "pagefleet", "--home", tmp]
                subprocess.run([*tz, "me", "harness=codex", *where], env=env | {"TZ_AGENT": "reed"}, capture_output=True, timeout=30, check=True)
                subprocess.run([*tz, "put", "page/coordinator/claude", "yes", "--notify", "none", *where], env=env, capture_output=True, timeout=30, check=True)
                w.local.apply(dict(op="coordinator", project="Demo", seat="claude"), w)  # Ada started Demo, so she hands it off
                as_claude = dispatch(data | dict(sender="claude", seat="reed", rid="b" * 16, thread="b" * 16), w, fleet.wire("pagefleet", tmp))
                t2 = w.view()["threads"]
        self.assertEqual((again["mid"], again["duplicate"]), (sent["mid"], True))
        self.assertEqual([(x["sender"], x["seat"], x["state"], x["latest"]) for x in t], [("ada", "claude", "queued", sent["mid"])])
        self.assertEqual([(x["sender"], x["seat"], x["state"], x["latest"]) for x in t2][0], ("claude", "reed", "queued", as_claude["mid"]))


class Summaries(Base):
    def test_cited_lines_carry_their_source_and_uncited_lines_do_not(self):
        s = self.w.view()["summaries"]["Ledger"]
        self.assertEqual(s["seat"], "reed")
        cited, bare = s["done"][0], s["done"][2]
        self.assertEqual((cited["cite"], cited["by"]), ("handback/demo-iris-check", "Iris"))
        self.assertTrue(cited["at"] and cited["seq"])
        self.assertEqual((bare["cite"], bare["at"], bare["by"]), ("", 0, ""))
        self.assertEqual(s["next"][1]["who"], "You")

    def test_newer_reports_are_counted_and_a_bad_summary_is_ignored(self):
        self.assertEqual(self.w.view()["summaries"]["Ledger"]["newer"], 0)
        self.d.note("nova", "handback/demo-later", "Ledger Stage 2 dry run passed. Demo record.", 0)
        for name in ("CLI", "Handoffs"):  # a goal is enough to make a project
            self.w.local.apply(dict(op="goal", project=name, text="Demo goal"), self.w)
        self.d.note("nova", "summary/cli", "not json", 0)
        self.d.note("nova", "summary/handoffs", json.dumps(dict(headline="x", done=[dict(text="y", cite="missing/key")])), 0)
        v = self.w.view()["summaries"]
        self.assertEqual((v["Ledger"]["newer"], v[""]["newer"]), (1, 1))
        self.assertNotIn("CLI", v)
        self.assertEqual(v["Handoffs"]["done"][0]["cite"], "")


class Hostile(Base):
    """A record another agent wrote must not take the page down."""
    def test_a_deep_or_endless_record_does_not_stall_or_break_the_view(self):
        self.d.note("reed", "summary/ledger", "[" * 20000, 0)
        self.d.note("reed", "done/reed-1", "[" * 20000, 0)
        self.d.note("reed", "finding/demo-long", "password" + "x" * 12000, 0)
        self.d.note("reed", "finding/demo-links", "http://" * 1700, 0)
        start = time.monotonic()
        v = self.w.view()
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(("Ledger" in v["summaries"], "" in v["summaries"]), (False, True))  # the broken one is dropped, the rest shows


class Dispatch(Base):
    def test_invalid(self):
        for bad in [dict(seat="unknown"), dict(sender="reed"), dict(sender="claude", seat="reed"), dict(project="../../bad"), dict(after="22"),
                    dict(body=""), dict(body="x" * 951), dict(title="bad/title"), dict(rid="zz"),
                    dict(rid="b" * 16), dict(body="Forked from tz://demo/msg/m999 x"), dict(body="bell\x07")]:
            self.refused("invalid", **bad)
        with self.assertRaises(Refused):
            dispatch(self.data() | {"extra": "1"}, self.w, self.send)
        self.assertEqual(self.sends, [])

    def test_what_the_page_would_hide_is_not_sent(self):
        plain = ["Fix the sign-in reset flow", "Base is 575d992", str(Path.home() / "work/notes.md"), "The key: we ship today", "sorted(xs, key=lambda r: r.seq)"]
        for i, body in enumerate(plain):
            rid = f"{i:016x}"
            self.assertIn("mid", self.submit(body=body, rid=rid, thread=rid))
        for body in ["API_KEY=dummy-value", "the password hunter2 works", "use postgres://admin:hunter2@db/x", "token ghp_abcdefghij1234567890",
                     "curl -u admin:hunter2 http://x", "https://x.example/f?X-Amz-Signature=abcd", "Base is 575d992e0a1b2c3d4e5f60718293a4b5c6d7e8f9",
                     "token: abc123hunter2", "pwd=hunter2", "key=0123456789abcdef", "use glpat-AbCdEf123456"]:
            self.refused("secret", body=body, rid="c" * 16, thread="c" * 16)
            self.assertNotIn(body, fleet.safe(body))
        self.assertEqual(len(self.sends), len(plain))

    def test_a_title_or_project_the_page_would_hide_is_not_sent(self):
        # The page reads the title back out of the sent text. Hidden there, the thread would be sent and never shown.
        for kw in [dict(title="Reset password"), dict(title="Rotate the secret"), dict(project="Secrets"), dict(project="Password"),
                   dict(title="Bearer", body="tokens expire")]:
            self.refused("secret", rid="c" * 16, thread="c" * 16, **kw)
        self.assertEqual(self.sends, [])
        self.submit(sender="ada", title="Reset the sign-in", project="Secure", rid="d" * 16, thread="d" * 16)
        t = self.thread("d" * 16)
        self.assertEqual((t["title"], t["project"], t["items"][0]["body"]), ("Reset the sign-in", "Secure", "Check r2"))

    def test_duplicate_conflict_stale(self):
        first = self.submit()
        self.assertTrue(first["no_driver"])
        again = self.submit()
        self.assertEqual((again["mid"], again.get("duplicate")), (first["mid"], True))
        self.refused("conflict", body="different text")
        self.assertEqual(len(self.sends), 1)
        t = self.thread(Demo.T1)
        self.refused("stale", thread=Demo.T1, title="native", rid="b" * 16, after=str(t["seq"] - 1))
        self.refused("conflict", thread=Demo.T1, title="renamed", rid="b" * 16, after=str(t["seq"]))
        self.assertEqual(len(self.sends), 1)

    def test_fork_and_failures(self):
        self.refused("closed", seat="iris")
        r = self.submit(body="Forked from tz://demo/msg/m4 (Iris's reply in review).\nCheck it.")
        t = self.thread("a" * 16)
        self.assertEqual((t["source"], t["items"][0]["mid"]), ("m4", r["mid"]))
        self.d.fail = "limit"
        self.refused("limit", rid="c" * 16, thread="c" * 16)
        self.d.fail = "fail"
        with self.assertRaises(RuntimeError):
            self.submit(rid="c" * 16, thread="c" * 16)
        # The retry reuses the request id and sends once.
        self.assertFalse(self.submit(rid="c" * 16, thread="c" * 16).get("duplicate"))
        self.assertTrue(self.submit(rid="c" * 16, thread="c" * 16)["duplicate"])

    def test_coordinator_switch(self):
        self.w.local.apply(dict(op="coordinator", project="Ledger", seat="claude"), self.w)
        p = next(p for p in self.w.view()["projects"] if p["name"] == "Ledger")
        self.assertEqual(p["coordinator"], "claude")
        r = self.submit(sender="claude", seat="nova")
        t = self.thread("a" * 16)
        self.assertEqual((t["sender"], t["seat"], t["items"][0]["mid"]), ("claude", "nova", r["mid"]))
        self.assertIn("tz send claude --re", json.dumps(self.d.path.read_text()))
        # The old coordinator's thread cannot be continued as the new one, and the old one no longer sends here.
        self.d.act(dict(op="rejoin", thread=Demo.T2), self.w)
        old = self.thread(Demo.T2)
        self.refused("conflict", sender="claude", seat="iris", thread=Demo.T2, title="review", rid="b" * 16, after=str(old["seq"]))
        self.refused("invalid", sender="nova", seat="reed", rid="e" * 16, thread="e" * 16)
        self.assertEqual(len(self.sends), 1)
        with self.assertRaises(Refused):
            self.w.local.apply(dict(op="coordinator", project="Ledger", seat="iris"), self.w)


class Store(Base):
    def test_ops(self):
        apply = lambda **kw: self.w.local.apply(kw, self.w)
        for bad in [dict(op="verify", mid="m1"), dict(op="verify", mid="m999"), dict(op="verify", mid="m2", note="x" * 201),
                    dict(op="goal", project="../x", text="a"), dict(op="goal", project="Ledger", text="API_KEY=dummy-value"),
                    dict(op="goal", project="Secrets", text="a"), dict(op="goal", project="Password", text="a"),
                    dict(op="caught", seq=10 ** 9), dict(op="caught", seq="1"), dict(op="aside", id="n:1", on="yes"), dict(op="nope"),
                    dict(op="theme", name="red"), dict(op="theme", name=[]), dict(op="home", mids=["x"], id="g1"), dict(op="home", mids=[], id="g1"), dict(op="home", mids=["m1"], id="<b>")]:
            with self.assertRaises(Refused):
                apply(**bad)
        apply(op="goal", project="Ledger", text="  Show the pilot is fair  ")
        row = next(r["id"] for r in self.w.view()["needs"] if r["kind"] == "record")
        apply(op="aside", id="fleet:" + row, on=True)
        apply(op="caught", seq=self.w.state.seq)
        apply(op="theme", name="light")
        apply(op="home", mids=["m1", "m2"], id="g1-0")
        apply(op="home", mids=["m3"], id="g2-0")
        v = self.w.view()
        self.assertEqual((v["local"]["theme"], v["local"]["home"]), ("light", dict(m1="g1-0", m2="g1-0", m3="g2-0")))
        self.assertEqual(v["projects"][0]["goal"]["text"], "Show the pilot is fair")
        self.assertEqual((v["aside"], v["local"]["caught"]), (["fleet:" + row], self.w.state.seq))
        self.assertNotIn(row, [r["id"] for r in v["needs"]])
        apply(op="goal", project="Ledger", text="")
        apply(op="aside", id="fleet:" + row, on=False)
        v = self.w.view()
        self.assertEqual((v["projects"][0]["goal"], v["aside"]), (None, []))
        self.assertIn(row, [r["id"] for r in v["needs"]])
        self.assertEqual(oct(self.w.local.path.stat().st_mode & 0o777), "0o600")
        self.w.local.path.write_text("not json")
        self.assertEqual(self.w.local.load()["caught"], 0)


class Http(unittest.TestCase):
    def test_a_page_with_no_port_picks_one_at_random(self):
        import socket

        with socket.socket() as other:  # another program
            other.bind(("127.0.0.1", 0))
            other.listen()
            taken = other.getsockname()[1]
            with fleet.bound(0) as free:
                want = free.server_port
            self.assertIn(want, fleet.PORTS)
            with mock.patch.object(fleet.secrets, "choice", side_effect=[taken] + [want] * 19), fleet.bound(0) as s:
                self.assertEqual(s.server_port, want)  # not over the other program
                self.assertEqual(s.allow_reuse_address, sys.platform == "linux")  # with it, macOS lets us bind over a program that is on every address
            with mock.patch.object(fleet.secrets, "choice", return_value=taken), fleet.bound(0) as s:
                self.assertNotIn(s.server_port, (0, taken))  # nothing picked was free: the system gives one

    def test_http(self):
        with fleet.make(0, demo=True) as s:
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            origin = "http://" + s.addr
            try:
                def call(path, headers={}, verb="GET", body=None):
                    c = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
                    try:
                        c.request(verb, path, body=body, headers={"X-Fleet-Key": s.door.key} | headers)
                        r = c.getresponse()
                        return r.status, r.read(), r.getheader("Content-Security-Policy", "")
                    finally:
                        c.close()
                post = lambda path, action, obj, **h: call(path, {"Origin": origin, "Content-Type": "application/json", "X-Fleet-Action": action} | h, "POST", json.dumps(obj))
                status, body, csp = call("/live.json")
                self.assertEqual(status, 200)
                self.assertEqual(json.loads(body)["mode"], "demo")
                self.assertIn("script-src 'self'", csp)
                self.assertNotIn("unsafe-inline", csp)
                for header in [{"Host": "wrong.invalid"}, {"Origin": "https://other.invalid"}, {"Sec-Fetch-Site": "cross-site"}]:
                    self.assertEqual(call("/live.json", header)[0], 403)
                    self.assertEqual(call("/size", header)[0], 403)
                self.assertEqual(call("/", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})[0], 200)
                for path in ("/fleet.py", "/state/fleet-ui.json", "/../live.py", "/live.html"):
                    self.assertEqual(call(path)[0], 404)
                for path in ("/fleet.js", "/board.js", "/fleet.css", "/favicon.svg"):
                    self.assertEqual(call(path)[0], 200)
                for path in ("/?x=1", "/?", "/live.json?x=1", "/board.js?v=2"):  # a link with a query is the same page
                    self.assertEqual(call(path)[0], 200)
                self.assertEqual(call("/?x=1", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})[0], 200)
                self.assertEqual(call("/live.json?x=1", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})[0], 403)
                self.assertEqual(call("/fleet.py?x=/board.js")[0], 404)
                good = dict(sender="nova", seat="claude", project="Ledger", title="Http", body="Check", rid="d" * 16, thread="d" * 16, after="")
                self.assertEqual(post("/threads?x=1", "send", good)[0], 403)  # a send still needs the exact path
                self.assertEqual(call("/threads", verb="POST")[0], 403)
                self.assertEqual(post("/threads", "send", good, Origin="http://wrong.invalid")[0], 403)
                self.assertEqual(post("/threads", "local", good)[0], 403)
                self.assertEqual(post("/threads", "send", good, **{"Sec-Fetch-Site": "cross-site"})[0], 403)
                self.assertEqual(post("/threads", "send", good, **{"Content-Type": "text/plain"})[0], 403)
                self.assertEqual(post("/threads", "send", good, Host="wrong.invalid")[0], 403)
                self.assertEqual(post("/threads", "send", good, **{"Transfer-Encoding": "chunked"})[0], 403)
                status, body, _ = post("/threads", "send", good | {"seat": "iris"})
                self.assertEqual((status, json.loads(body)), (409, {"error": "closed"}))
                status, body, _ = post("/threads", "send", good)
                self.assertEqual((status, json.loads(body)["no_driver"]), (200, True))
                self.assertTrue(json.loads(post("/threads", "send", good)[1])["duplicate"])
                s.demo.fail = "fail"
                status, body, _ = post("/threads", "send", good | {"rid": "e" * 16, "thread": "e" * 16})
                self.assertEqual((status, json.loads(body)), (503, {"error": "unconfirmed"}))
                self.assertEqual(post("/local", "local", {"op": "caught", "seq": 1})[0], 200)
                self.assertEqual(post("/local", "local", {"op": "caught", "seq": -1})[0], 409)
                self.assertEqual(post("/demo", "demo", {"op": "reset"})[0], 200)
                s.demo.path.write_bytes(s.demo.path.read_bytes() + b"oops")
                self.assertEqual(call("/live.json")[0], 503)
                self.assertEqual(post("/threads", "send", good | {"rid": "f" * 16, "thread": "f" * 16})[0], 503)
            finally:
                s.shutdown()
                t.join()

    def test_nothing_is_read_or_sent_without_the_key(self):
        with fleet.make(0, demo=True) as s:
            t = threading.Thread(target=s.serve_forever, daemon=True)
            t.start()
            try:
                def call(path, key=None, action=None, obj=None):
                    c = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
                    head = {"Origin": "http://" + s.addr, "Content-Type": "application/json"} | ({} if key is None else {"X-Fleet-Key": key}) | ({"X-Fleet-Action": action} if action else {})
                    try:
                        c.request("POST" if action else "GET", path, body=json.dumps(obj) if action else None, headers=head)
                        r = c.getresponse()
                        return r.status, r.read()
                    finally:
                        c.close()
                shut, before = (401, b'{"error": "shut"}'), s.demo.path.read_bytes()
                good = dict(sender="nova", seat="claude", project="Ledger", title="Http", body="Check", rid="d" * 16, thread="d" * 16, after="")
                for key in (None, "", "x", s.door.key[:-1], s.door.key + "x", "\xe9"):
                    for path in ("/live.json", "/live.json?x=1", "/size"):
                        self.assertEqual(call(path, key), shut, (path, key))
                    for path, action, obj in (("/threads", "send", good), ("/local", "local", {"op": "caught", "seq": 1}), ("/tasks", "task", {"op": "start"}),
                                              ("/needs", "needs", {"op": "send"}), ("/demo", "demo", {"op": "reset"}), ("/code", "code", {})):
                        self.assertEqual(call(path, key, action, obj), shut, (path, key))
                self.assertEqual(s.demo.path.read_bytes(), before)
                for path in fleet.FILES:  # anyone may read these: they have nothing of the fleet in them
                    status, body = call(path)
                    self.assertEqual((status, s.door.key.encode() in body), (200, False), path)
                code = json.loads(call("/code", s.door.key, "code", {})[1])["code"]
                for bad in ({"code": "x"}, {"code": None}, {"code": [code]}, {}, [code]):
                    self.assertEqual(call("/key", None, "key", bad), shut, bad)
                self.assertEqual(json.loads(call("/key", None, "key", {"code": code})[1]), {"key": s.door.key})
                self.assertEqual(call("/key", None, "key", {"code": code}), shut)  # a code works once
                self.assertEqual(call("/live.json", s.door.key)[0], 200)
                with mock.patch("tz.web.door.CODE_S", -1):
                    late = s.door.code()
                self.assertEqual(call("/key", None, "key", {"code": late}), shut)
                with fleet.make(0, demo=True) as other:
                    self.assertNotEqual(other.door.key, s.door.key)
            finally:
                s.shutdown()
                t.join()

    def test_live_server_has_no_demo_route(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Demo(tmp)
            with fleet.make(0, demo=True) as s:
                s.demo, s.world = None, World(d.path, Local(Path(tmp) / "l.json"), Demo.FLEET, Demo.ME, Demo.NAMES)
                t = threading.Thread(target=s.serve_forever, daemon=True)
                t.start()
                try:
                    c = HTTPConnection("127.0.0.1", s.server_port, timeout=5)
                    c.request("POST", "/demo", body='{"op":"reset"}', headers={"Origin": "http://" + s.addr, "Content-Type": "application/json", "X-Fleet-Action": "demo", "X-Fleet-Key": s.door.key})
                    self.assertEqual(c.getresponse().status, 403)
                    c.close()
                    # A seat that never offered cannot be picked as coordinator.
                    with self.assertRaises(Refused):
                        s.world.local.apply(dict(op="coordinator", project="Ledger", seat="iris"), s.world)
                finally:
                    s.shutdown()
                    t.join()


if __name__ == "__main__":
    unittest.main()
