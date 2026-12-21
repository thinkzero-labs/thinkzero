"""The Fleet view: what needs the person, a preview before each send, a tracker after it, and what tz handled alone."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path
from unittest import mock

from tz.core.fleet import State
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
        return needs.act(data, self.f(), self.d.say, self.w.set_aside)

    def test_each_kind_of_need_shows_with_buttons_that_name_seats(self) -> None:
        f = self.f()
        self.assertEqual({r["kind"] for r in f.needs()}, {"clash", "handoff", "answer", "sync"})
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
                needs.act(bad, self.f(), self.d.say, self.w.set_aside)

    def test_an_active_agent_offers_sync_and_a_quiet_one_also_resume(self) -> None:
        agents = {a["seat"]: a for a in self.f().seats()}
        self.assertEqual([o["id"] for o in agents["claude"]["row"]["options"]], ["sync"])
        self.assertEqual([o["id"] for o in agents["kai"]["row"]["options"]], ["sync", "handoff"])
        self.assertTrue(agents["claude"]["clash"] and agents["reed"]["clash"])
        self.assertTrue(any(t["mark"] == "check" for t in agents["claude"]["ticks"]))

    def test_it_does_not_matter_sets_the_row_aside_here_only(self) -> None:
        sync = self.row("sync")
        n = self.d.n
        self.assertEqual(self.act(op="send", id=sync["id"], option="skip")["sent"], [])
        self.assertEqual(self.d.n, n)  # nothing written to the fleet
        self.assertNotIn(sync["id"], [r["id"] for r in self.f().needs()])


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
                for path in ("/view", "/view.js", "/view.css"):
                    self.assertEqual(call(path)[0], 200)
                self.assertEqual(call("/view", {"Sec-Fetch-Site": "cross-site", "Sec-Fetch-Mode": "navigate"})[0], 200)
                self.assertEqual(call("/view.json", {"Sec-Fetch-Site": "cross-site"})[0], 403)
                status, body = call("/view.json")
                v = json.loads(body)
                self.assertEqual((status, v["mode"], v["me"]), (200, "demo", "ada"))
                harness = {a["seat"]: a["harness"] for a in v["agents"]}
                self.assertEqual((harness["nova"], harness["reed"]), ("codex", "claude"))  # the seat record's harness, which colors each agent
                rid = v["needs"][0]["id"]
                send = dict(op="send", id=rid, option=v["needs"][0]["options"][0]["id"])
                hdr = {"Origin": origin, "Content-Type": "application/json", "X-Fleet-Action": "view"}
                self.assertEqual(call("/view", hdr | {"X-Fleet-Action": "send"}, "POST", json.dumps(send))[0], 403)
                self.assertEqual(call("/view", hdr | {"Origin": "http://wrong.invalid"}, "POST", json.dumps(send))[0], 403)
                status, body = call("/view", hdr, "POST", json.dumps(send))
                self.assertEqual((status, len(json.loads(body)["sent"])), (200, len(v["needs"][0]["options"][0]["messages"])))
                status, body = call("/view", hdr, "POST", json.dumps(send))
                self.assertEqual((status, json.loads(body)), (409, {"error": "moved"}))
                self.assertEqual(call("/view", hdr, "POST", json.dumps(dict(op="undo", id=rid)))[0], 200)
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
