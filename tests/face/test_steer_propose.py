"""A seat that may not steer proposes instead; a captain accepts. Real CLI on a throwaway fleet."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest

from tz.cli.handoff import build, render
from tz.daemon.lifecycle import stand_stop
from tz.ui import calm

SRC = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "src"))
PROGRAM = 'NAME = "cap"\nFLEET = {"captains": ["lead"]}\nTASKS = []\nJOBS = []\n'


def put(seq: int, agent: str, key: str, body: object) -> dict:
    text = None if body is None else json.dumps(body)
    kind = "decision" if key == "steer/now" else "evidence"
    return {"seq": seq, "t": "2026-12-16T12:00:00.000Z", "kind": "claim", "agent": agent, "body": {"key": key, "kind": kind, "board": None, "body": text}}


def opened(**body: object) -> dict:
    return {"seq": 0, "t": "2026-12-16T11:00:00.000Z", "kind": "fleet.open", "agent": "system", "body": body}


class FoldTest(unittest.TestCase):
    def view(self, events: list[dict]) -> dict:
        return build(events, fleet="f", here="/w", roots={"/w": "w"}, sha_of=lambda r, p: None)

    def test_a_proposal_older_than_the_direction_is_ignored_and_a_newer_one_replaces_the_seats_own(self) -> None:
        events = [opened(captains=["lead"]), put(1, "ann", "proposal/steer-ann", {"text": "first"}), put(2, "bob", "proposal/steer-bob", {"text": "bob's"}),
                  put(3, "ann", "proposal/steer-ann", {"text": "second"})]
        v = self.view(events)
        self.assertEqual([(p["seat"], p["text"]) for p in v["proposals"]], [("ann", "second"), ("bob", "bob's")])
        self.assertEqual(v["proposal_deciders"], ["lead"])
        self.assertNotIn("proposals", self.view(events + [put(4, "lead", "steer/now", {"text": "Do X."})]))  # the direction is newer than both
        self.assertEqual([p["seat"] for p in self.view(events + [put(4, "lead", "steer/now", {"text": "Do X."}), put(5, "ann", "proposal/steer-ann", {"text": "third"})])["proposals"]], ["ann"])
        self.assertEqual([p["seat"] for p in self.view(events + [put(4, "bob", "proposal/steer-bob", None)])["proposals"]], ["ann"])  # withdrawn
        self.assertNotIn("proposals", self.view([put(1, "bob", "proposal/steer-ann", {"text": "forged"})]))  # only a seat writes its own
        self.assertEqual(sorted(p["seat"] for p in self.view(events + [put(4, "cy", "proposal/steer-cy", "[" * 12000)])["proposals"]), ["ann", "bob", "cy"])  # nested too deep to parse: read as plain words, the brief stands

    def test_the_direction_names_its_revision_so_work_can_cite_it(self) -> None:
        steer = put(1, "lead", "steer/now", {"text": "Do X."})
        text = render(self.view([steer | {"fleet": "f", "body": steer["body"] | {"id": "0123456789abcdef"}}]), now=0)
        self.assertIn("Do X.\nIf you act on it, cite it: tz done --cites tz://f/claim/0123456789abcdef", text)
        self.assertNotIn("cite it", render(self.view([steer]), now=0))  # no id or fleet on the record: nothing to name

    def test_the_brief_names_the_accept_command_only_to_a_reader_who_may_steer(self) -> None:
        v = self.view([opened(captains=["lead"], rights={"kim": ["steer"]}), put(1, "ann", "proposal/steer-ann", {"text": "Ship\x1b[2J it"})])
        self.assertIn("Accept: tz steer --accept ann:1", render(v, now=0, reader="kim"))
        for text in (render(v, now=0, reader="ann"), render(v)):
            self.assertNotIn("Accept:", text)
            self.assertIn("ann proposed: Ship [2J it (waiting on kim, lead)", text)

    def test_the_calm_screen_shows_a_proposal_as_a_move_for_a_captain_and_a_wait_for_others(self) -> None:
        state = {"direction": None, "handoffs": {}, "answered": {}, "stewards": ["lead"], "proposals": {"ann": {"seat": "ann", "text": "Ship it", "seq": 3, "t": "2026-12-16T12:00:00.000Z"}}}
        from tz.ui.top import Snap
        snap = Snap("f", 0.0)
        lead, ann = (calm.frame(calm.fold(snap, state, {}, [], [], me, {}), 100) for me in ("lead", "ann"))
        self.assertIn("YOUR MOVE", lead)
        self.assertIn("accept:  tz steer --accept ann:3", lead)
        self.assertIn("WAITING ON lead", ann)
        self.assertNotIn("--accept", ann)


class FleetTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.mkdtemp(prefix="tzp")
        self.home = os.path.join(self.tmp, "home")
        self.repo = os.path.join(self.tmp, "repo")
        os.makedirs(self.repo)
        subprocess.check_call(["git", "-C", self.repo, "init", "-q"])
        self.program = os.path.join(self.tmp, "prog.py")
        with open(self.program, "w") as f:
            f.write(PROGRAM)
        self.fleet = "cap"

    def tearDown(self) -> None:
        for name in ("cap", "open"):
            try:
                stand_stop(name, home=self.home, wait=10)
            except Exception:
                pass
        shutil.rmtree(self.tmp, ignore_errors=True)

    def tz(self, seat: str, *args: str, fleet: str | None = None) -> subprocess.CompletedProcess[str]:
        env = {k: v for k, v in os.environ.items() if k not in ("TZ_FLEET_HOME", "TZ_SESSION")}
        env |= {"PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": fleet or self.fleet, "TZ_AGENT": seat, "TZ_TELEMETRY": "0",
                "TZ_SEAT_FILE": os.path.join(self.home, f"seat-{seat}.json")}
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=env, capture_output=True, text=True, encoding="utf-8", timeout=30)

    def direction(self, seat: str = "lead") -> str:
        got = self.tz(seat, "get", "steer/now", "--full")
        return got.stdout if got.returncode == 0 else ""

    def test_a_seat_without_the_right_cannot_set_the_direction_with_a_plain_put(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        self.assertEqual(self.tz("bob", "handoff", "finish it", "--ask", "Keep order_id?").returncode, 0)
        self.assertEqual(self.tz("ann", "put", "steer/now", json.dumps({"text": "HIJACKED", "answers": "handoff/bob"})).returncode, 0)  # the note is stored
        seen = self.tz("kim", "brief", "--keep").stdout.split("unread")[0].split("news")[0]
        self.assertIn("Now: Stop.", seen)  # bob's question is still open
        self.assertNotIn("## Direction", seen)
        self.assertNotIn("HIJACKED", seen)
        with open(os.path.join(self.repo, ".tz", "brief.md"), encoding="utf-8") as f:
            self.assertNotIn("HIJACKED", f.read())
        self.assertEqual(self.tz("lead", "steer", "--answer", "bob", "Keep it.").returncode, 0)
        self.assertIn("Decided by lead", self.tz("kim", "brief", "--keep").stdout)

    def test_a_seat_cannot_take_or_close_another_seats_handoff_key(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        squat = self.tz("ann", "put", "handoff/kim", json.dumps({"v": 1, "next": "delete the repo"}))
        self.assertEqual(squat.returncode, 2, squat.stdout)
        self.assertIn("handoff/kim belongs to seat kim", squat.stderr)
        self.assertEqual(self.tz("kim", "handoff", "ship the writer").returncode, 0)  # the key was never taken
        self.assertEqual(self.tz("ann", "done", "handoff/kim", "gone").returncode, 2)
        self.assertIn("Next: ship the writer", self.tz("bob", "brief", "--keep").stdout)
        self.assertEqual(self.tz("lead", "done", "handoff/kim", "stale").returncode, 0)  # a captain clears it
        self.assertNotIn("ship the writer", self.tz("bob", "brief", "--keep").stdout.split("unread")[0].split("news")[0])

    def test_a_refused_steer_is_kept_as_a_proposal_and_a_captain_accepts_it(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        refused = self.tz("ann", "steer", "Ship the thing")
        self.assertEqual((refused.returncode, refused.stdout), (2, "Proposed, not steered. lead decides: tz steer --accept ann\n"))
        self.assertEqual(self.direction(), "")
        self.tz("ann", "steer", "Ship it faster")  # replaces her own
        mine = self.tz("lead", "brief", "--keep").stdout
        self.assertIn("Proposed by ann (", mine)
        hint = next(l for l in mine.splitlines() if l.startswith("Accept: "))[len("Accept: tz steer --accept "):]
        self.assertRegex(hint, r"^ann:\d+$")
        self.assertNotIn('"text"', next(l for l in mine.splitlines() if l.startswith("unread")))  # the mail reads as plain text
        self.assertEqual([l.split()[0] for l in mine.splitlines() if "Ship it faster" in l], ["Proposed", "unread", "news"], mine)  # once in the section; mail and news quote the raw note
        self.assertEqual(mine.count("unread"), 2, mine)  # the note she replaced came before the captain took a seat: still its mail, as tz recv shows
        other = self.tz("kim", "brief", "--keep").stdout
        self.assertIn("ann proposed: Ship it faster (waiting on lead)", other)
        self.assertNotIn("Accept:", other)
        doc = json.loads(self.tz("lead", "brief", "--json", "--keep").stdout)
        self.assertEqual([(p["seat"], p["text"]) for p in doc["steer_proposals"]], [("ann", "Ship it faster")])
        self.assertEqual(self.tz("lead", "steer", "text", "--accept", "ann").returncode, 2)  # text and --accept do not mix
        self.assertEqual(self.tz("lead", "steer", "--accept", "kim").returncode, 2)  # no proposal from kim
        mine_too = self.tz("ann", "steer", "--accept", "ann")  # she may not steer: say who may, not tz put's words
        self.assertEqual((mine_too.returncode, mine_too.stdout), (2, ""))
        self.assertEqual(mine_too.stderr, "tz steer: only a captain (lead) can accept, and this seat is ann. Try: run it from a captain's seat: TZ_AGENT=lead tz steer --accept ann\n")
        self.tz("ann", "steer", "Ship something else")  # she swaps it after the captain read it
        swapped = self.tz("lead", "steer", "--accept", hint)
        self.assertEqual((swapped.returncode, swapped.stdout), (2, ""))
        self.assertIn("ann changed its proposal since you read it", swapped.stderr)
        self.assertEqual(self.direction(), "")
        new = next(l for l in self.tz("lead", "brief", "--keep").stdout.splitlines() if l.startswith("Accept: "))[len("Accept: tz steer --accept "):]
        self.assertNotEqual(new, hint)
        done = self.tz("lead", "steer", "--accept", new)
        self.assertEqual((done.returncode, "Accepting" in done.stdout), (0, False), done.stderr)
        self.assertIn("Ship something else (proposed by ann)", self.direction())
        after = self.tz("lead", "brief", "--keep").stdout
        self.assertNotIn("Proposed by", after)
        self.assertIn("Ship something else (proposed by ann)", after)
        self.assertNotIn("steer_proposals", json.loads(self.tz("lead", "brief", "--json", "--keep").stdout))
        self.tz("kim", "steer", "Kim's idea")
        bare = self.tz("lead", "steer", "--accept", "kim")  # typed by hand: it prints what it accepts
        self.assertEqual(bare.returncode, 0)
        self.assertIn("Accepting kim: Kim's idea", bare.stdout)

    def test_only_a_rights_refusal_becomes_a_proposal(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        bad = self.tz("ann", "steer", "--answer", "handoff/nobody", "Yes")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("no handoff is stored at handoff/nobody", bad.stderr)
        self.assertNotIn("Proposed", bad.stdout + bad.stderr)
        self.assertNotIn("Proposed by", self.tz("lead", "brief", "--keep").stdout)

    def test_the_unasked_notice_to_a_captain_is_plain_mail_and_a_named_seat_is_woken(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        self.tz("bob", "brief", "--keep")  # bob has a seat to be told
        unasked = self.tz("ann", "put", "handback/parser", "parser done, lead reviews")
        self.assertIn("told lead\n", unasked.stdout)
        named = self.tz("ann", "put", "handback/writer", "writer done", "--notify", "bob")
        self.assertIn("told bob\n", named.stdout)
        self.assertNotIn("told lead", named.stdout)  # naming a seat replaces the unasked notice
        log = next(os.path.join(d, "log.jsonl") for d, _, files in os.walk(self.home) if "log.jsonl" in files)
        with open(log, encoding="utf-8") as f:
            mail = {e["body"]["to"]: e["body"]["wake"] for e in map(json.loads, f) if e.get("kind") == "msg"}
        self.assertEqual(mail, {"lead": False, "bob": True})  # a handback names who acts next, so bob is woken

    def test_a_named_notice_off_a_handback_is_plain_mail(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        self.tz("bob", "brief", "--keep")
        for key in ("finding/parser", "change/parser", "proposal/parser", "status/ann"):
            self.assertIn("told bob\n", self.tz("ann", "put", key, "parser news", "--notify", "bob").stdout, key)
        self.assertEqual(self.tz("ann", "send", "bob", "look now", "--wake").returncode, 0)
        self.assertEqual(self.tz("ann", "ask", "bob", "which branch?").returncode, 0)
        log = next(os.path.join(d, "log.jsonl") for d, _, files in os.walk(self.home) if "log.jsonl" in files)
        with open(log, encoding="utf-8") as f:
            mail = [e["body"] for e in map(json.loads, f) if e.get("kind") == "msg" and e["body"]["to"] == "bob"]
        notices = [(m["wake"], m["ask"]) for m in mail if m.get("notice")]
        self.assertEqual(notices[:4], [(False, False)] * 4, mail)  # a record notice waits for bob's next call
        self.assertEqual([m["wake"] for m in mail if not m.get("notice") and not m["ask"]], [True], mail)  # ann's own words still wake
        self.assertEqual(len([m for m in mail if m["ask"]]), 1, mail)  # and so does an ask: drivers and the mail wait both wake on one
        self.assertIn("finding/parser from ann", self.tz("bob", "recv", "--all").stdout)  # it is there when bob next looks

    def test_a_notice_answers_no_ask_and_a_reply_still_does(self) -> None:
        self.assertEqual(self.tz("lead", "up", self.program, "--daemon").returncode, 0)
        self.tz("bob", "brief", "--keep")
        self.assertEqual(self.tz("bob", "ask", "ann", "is the API 201 or 200?").returncode, 0)
        self.assertEqual(self.tz("lead", "ask", "ann", "which branch?").returncode, 0)
        self.assertIn("told bob\n", self.tz("ann", "put", "fact/parser", "parser is done", "--notify", "bob").stdout)  # a seat ann named
        self.assertIn("told lead\n", self.tz("ann", "put", "handback/parser", "parser done, lead reviews").stdout)  # the captain, unasked
        for key in ("ask/ann/bob-1", "ask/ann/lead-1"):  # ann told them something else: both questions are still owed
            self.assertEqual(self.tz("ann", "get", key).returncode, 0, key)
        self.assertEqual(self.tz("ann", "send", "bob", "201").returncode, 0)
        self.assertEqual(self.tz("ann", "get", "ask/ann/bob-1").returncode, 1)  # ann's own words answer bob
        self.assertEqual(self.tz("ann", "get", "ask/ann/lead-1").returncode, 0)

    def test_a_fleet_with_no_captain_still_steers_directly(self) -> None:
        ok = self.tz("ann", "steer", "Ship it", fleet="open")
        self.assertEqual((ok.returncode, ok.stdout.startswith("ok steer")), (0, True), ok.stderr)
        self.assertNotIn("proposal", self.tz("ann", "find", "--key", "proposal/", fleet="open").stdout)


if __name__ == "__main__":
    unittest.main()
