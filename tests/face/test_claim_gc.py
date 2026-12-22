"""Claim GC: lapsed claims are released, idle session seats are closed, and a dead claim never blocks."""
from __future__ import annotations

import os
import tempfile
import time
import unittest

from tz.cli.output import overlap_line
from tz.core import Caller, Fleet
from tz.daemon.leases import apply, sweep

HOUR_MS = 3_600_000


def _now() -> int:
    return int(time.time() * 1000)


class ClaimGC(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_a_claim_lapsed_ten_minutes_is_released(self) -> None:
        with Fleet("gc1", home=self.tmp.name) as fl:
            t = _now()
            gid = fl.acquire_resource("a.py", ttl_ms=1_000, now_ms=t, _caller=Caller("ada"))["grant"]["id"]
            self.assertEqual(sweep(fl, t + 1_000 + 599_000)["released"], [])  # lapsed, but not for 10 min yet
            self.assertEqual(sweep(fl, t + 1_000 + 600_000)["released"], [gid])
            g = fl.state.resources.grants[gid]
            self.assertIsNotNone(g["released_seq"])
            self.assertEqual(g["note"], "lapsed")

    def test_an_idle_session_seat_is_closed_and_its_asks_go_back(self) -> None:
        with Fleet("gc2", home=self.tmp.name, captains=["sh1"]) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "kigin"), "w").close()  # tz gave this 5 letter name to a session
            for who in ("sh42", "kigin", "alice", "sh1", "sh7"):
                fl.join(who)
            fl.acquire_resource("busy.py", ttl_ms=2 * HOUR_MS, _caller=Caller("sh7"))  # still holds a live claim
            fl.send("sh42", "which port?", ask=True, _caller=Caller("alice"))
            out = sweep(fl, _now() + HOUR_MS + 1_000)
            self.assertEqual(sorted(out["closed"]), ["kigin", "sh42"])  # alice is named, sh1 is a captain, sh7 holds a claim
            agents = fl.state.seats.agents
            self.assertTrue(agents["sh42"]["closed"] and agents["kigin"]["closed"])
            self.assertFalse(agents["alice"]["closed"] or agents["sh1"]["closed"] or agents["sh7"]["closed"])
            back = fl.recv(_caller=Caller("alice"))
            self.assertIn("sh42 is closed", back["body"])

    def test_a_seat_that_acted_this_hour_is_kept(self) -> None:
        with Fleet("gc3", home=self.tmp.name) as fl:
            fl.join("sh42")
            self.assertEqual(sweep(fl, _now() + HOUR_MS - 60_000)["closed"], [])

    def test_a_closed_seats_claim_never_blocks(self) -> None:
        with Fleet("gc4", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.join("bob")
            fl.acquire_resource("a.py", mode="exclusive", ttl_ms=HOUR_MS, _caller=Caller("ada"))
            fl.leave("ada", "done")
            self.assertEqual(fl.acquire_resource("a.py", mode="exclusive", _caller=Caller("bob"))["status"], "granted")
            got = apply(fl, {"op": "acquire", "seat": "bob", "paths": ["a.py"], "intent": "fix"})
            self.assertEqual(got["overlaps"], [])

    def test_a_claim_made_after_the_close_still_blocks(self) -> None:
        with Fleet("gc6", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.leave("ada", "idle")
            fl.acquire_resource("a.py", mode="exclusive", ttl_ms=HOUR_MS, _caller=Caller("ada"))  # the hook claims for a closed seat that kept editing
            self.assertEqual(fl.acquire_resource("a.py", mode="exclusive", _caller=Caller("bob"))["status"], "busy")
            self.assertEqual(apply(fl, {"op": "acquire", "seat": "bob", "paths": ["a.py"], "intent": "fix"})["holder"], "ada")

    def test_a_chosen_hex_name_is_not_a_session_name(self) -> None:
        with Fleet("gc7", home=self.tmp.name) as fl:
            fl.join("facade12")
            self.assertEqual(sweep(fl, _now() + HOUR_MS + 1_000)["closed"], [])

    def test_duration_uses_the_grant_clock_even_if_the_log_is_late(self) -> None:
        with Fleet("gc8", home=self.tmp.name) as fl:
            start = _now() - 25
            g = fl.acquire_resource("a.py", ttl_ms=600_000, now_ms=start, _caller=Caller("ada"))["grant"]
            self.assertEqual(g["acquired_ms"], start)
            row = apply(fl, {"op": "acquire", "seat": "bob", "paths": ["a.py"]})["overlaps"][0]
            self.assertIn("lapses in 8m", overlap_line(row, now=start / 1000 + 120))
            fl.renew_resource(g["id"], ttl_ms=600_000, now_ms=start + 120_000, _caller=Caller("ada"))
            self.assertEqual(fl.state.resources.grants[g["id"]]["acquired_ms"], start)

    def test_overlap_and_busy_say_since_when_and_until(self) -> None:
        with Fleet("gc5", home=self.tmp.name) as fl:
            apply(fl, {"op": "acquire", "seat": "ada", "paths": ["a.py"], "intent": "refactor", "ttl": 600})
            row = apply(fl, {"op": "acquire", "seat": "bob", "paths": ["a.py"], "intent": "fix"})["overlaps"][0]
            self.assertLessEqual(abs(row["since_t"] - time.time()), 5)
            self.assertLessEqual(abs(row["until_t"] - time.time() - 600), 5)
            line = overlap_line(row, now=row["since_t"] + 120)
            self.assertIn("held 2m", line)
            self.assertIn("lapses in 8m", line)
            apply(fl, {"op": "acquire", "seat": "ada", "paths": ["b.py"], "intent": "own it", "mode": "exclusive", "ttl": 600})
            busy = apply(fl, {"op": "acquire", "seat": "bob", "paths": ["b.py"], "intent": "fix"})
            self.assertEqual((busy["ok"], busy["holder"], busy["intent"]), (False, "ada", "own it"))
            self.assertLessEqual(abs(busy["until_t"] - busy["since_t"] - 600), 1)

    def test_a_quiet_auto_seat_with_an_owed_ask_and_no_waiter_is_closed(self) -> None:
        with Fleet("gc9", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "kigin"), "w").close()
            fl.join("ada")
            fl.join("kigin", harness="cursor")
            fl.send("kigin", "which port?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 14 * 60_000)["closed"], [])  # not yet 15 min
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], ["kigin"])
            self.assertTrue(fl.state.seats.agents["kigin"]["closed"])
            back = fl.recv(_caller=Caller("ada"))
            self.assertIn("kigin is closed", back["body"])

    def test_a_quiet_seat_with_a_mail_waiter_is_kept(self) -> None:
        from tz.cli.wake import _marked

        with Fleet("gc10", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "kigin"), "w").close()
            fl.join("ada")
            fl.join("kigin", harness="cursor")
            fl.send("kigin", "which port?", ask=True, _caller=Caller("ada"))
            with _marked("gc10", self.tmp.name, "kigin"):
                self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["kigin"].get("closed"))

    def test_unread_notes_do_not_close_a_quiet_agent_seat(self) -> None:
        with Fleet("gc11", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "hidaj"), "w").close()
            fl.join("ada")
            fl.join("hidaj", harness="cursor")
            fl.send("hidaj", "review this", _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["hidaj"].get("closed"))

    def test_a_broadcast_only_seat_stays_open(self) -> None:
        with Fleet("gc14", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "famug"), "w").close()
            fl.join("ada")
            fl.join("famug", harness="cursor")
            fl.send("famug", "(to every seat) pickup duty", _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["famug"].get("closed"))

    def test_an_unmarked_chosen_name_with_an_unread_ask_stays_open(self) -> None:
        with Fleet("gc12", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.join("copper", harness="cursor")  # chosen name, agent harness, no mark
            fl.join("dana", harness="claude")
            fl.send("copper", "which port?", ask=True, _caller=Caller("ada"))
            fl.send("dana", "which host?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["copper"].get("closed") or fl.state.seats.agents["dana"].get("closed"))

    def test_a_self_marked_chosen_name_with_an_unread_ask_is_closed(self) -> None:
        with Fleet("gc19", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.join("copper", harness="cursor")
            fl.publish({"kind": "evidence", "priority": "low", "body": "harness: cursor\nagent: yes"}, key="seat/copper", _caller=Caller("copper"))
            fl.send("copper", "which port?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], ["copper"])
            self.assertTrue(fl.state.seats.agents["copper"]["closed"])
            back = fl.recv(_caller=Caller("ada"))
            self.assertIn("copper is closed", back["body"])

    def test_a_mark_written_by_another_seat_does_not_count(self) -> None:
        with Fleet("gc20", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.join("copper", harness="cursor")
            fl.publish({"kind": "evidence", "priority": "low", "body": "agent: yes"}, key="seat/copper", _caller=Caller("ada"))
            fl.send("copper", "which port?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["copper"].get("closed"))

    def test_a_read_ask_does_not_close_a_quiet_auto_seat(self) -> None:
        with Fleet("gc21", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "kigin"), "w").close()
            fl.join("ada")
            fl.join("kigin", harness="cursor")
            fl.send("kigin", "which port?", ask=True, _caller=Caller("ada"))
            got = fl.recv(_caller=Caller("kigin"))
            fl.state.seats.agents["kigin"]["inbox_ahead"][got["address"]] = got["seq"]  # Fleet.recv marks read only for the program caller
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["kigin"].get("closed"))

    def test_a_quiet_person_seat_with_an_owed_ask_is_kept(self) -> None:
        with Fleet("gc13", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.join("dana", harness="unknown")  # a person at a shell
            fl.join("pat")  # no harness
            fl.send("dana", "which port?", ask=True, _caller=Caller("ada"))
            fl.send("pat", "which host?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["dana"].get("closed") or fl.state.seats.agents["pat"].get("closed"))

    def test_a_shell_pid_with_unknown_harness_stays_open(self) -> None:
        with Fleet("gc22", home=self.tmp.name) as fl:
            fl.join("ada")
            fl.join("sh4242", harness="unknown")  # a person at a plain shell, no TZ_AGENT
            fl.join("sh7")  # joined with no harness
            fl.send("sh4242", "which port?", ask=True, _caller=Caller("ada"))
            fl.send("sh7", "which host?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["sh4242"].get("closed") or fl.state.seats.agents["sh7"].get("closed"))

    def test_a_quiet_seat_with_a_held_task_is_kept(self) -> None:
        with Fleet("gc23", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "kigin"), "w").close()
            fl.join("ada")
            fl.join("kigin", harness="cursor")
            fl.spawn("hold this", agent="kigin", _caller=Caller("ada"))
            held = fl.state.tasks.take(fl, Caller("kigin"))
            self.assertIsNotNone(held)
            self.assertTrue(fl.state.tasks.open_held.get("kigin"))
            fl.send("kigin", "which port?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["kigin"].get("closed"))
            self.assertTrue(fl.state.tasks.open_held.get("kigin"))

    def test_a_quiet_seat_with_a_live_claim_is_kept(self) -> None:
        with Fleet("gc16", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "hidaj"), "w").close()
            fl.join("ada")
            fl.join("hidaj", harness="cursor")
            fl.send("hidaj", "which port?", ask=True, _caller=Caller("ada"))
            fl.acquire_resource("held.py", ttl_ms=HOUR_MS, _caller=Caller("hidaj"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["hidaj"].get("closed"))

    def test_a_fresh_ask_does_not_close_a_quiet_seat(self) -> None:
        with Fleet("gc17", home=self.tmp.name) as fl:
            names = os.path.join(self.tmp.name, ".names")
            os.makedirs(names)
            open(os.path.join(names, "kigin"), "w").close()
            fl.join("ada")
            fl.join("kigin", harness="cursor")
            fl.state.heard["kigin"] = time.strftime("%Y-%m-%dT%H:%M:%S.000Z", time.gmtime(time.time() - 16 * 60))  # quiet 15m, not 1h
            fl.send("kigin", "which port?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now())["closed"], [])
            self.assertFalse(fl.state.seats.agents["kigin"].get("closed"))

    def test_a_quiet_captain_with_an_owed_ask_is_kept(self) -> None:
        with Fleet("gc15", home=self.tmp.name, captains=["lead"]) as fl:
            fl.join("ada")
            fl.join("lead", harness="claude")
            fl.send("lead", "which port?", ask=True, _caller=Caller("ada"))
            self.assertEqual(sweep(fl, _now() + 15 * 60_000 + 1_000)["closed"], [])
            self.assertFalse(fl.state.seats.agents["lead"].get("closed"))


if __name__ == "__main__":
    unittest.main()
