"""Work whose seat has left reaches a seat that is ready: a task offered by name to a seat tz named for a session is
handed to any seat once that seat has been closed for a while, and so is one offered with `--or-any`. A seat that may be
a person's keeps its tasks. `tz take --wait` stands ready for work. Real daemon, real CLI."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from tz.cli import standby
from tz.core import Fleet
from tz.core.fleet import State
from tz.daemon.server import FaceServer

SRC = str(Path(__file__).resolve().parents[2] / "src")
LEFT_S = 1.0  # the fleet's own limit is 900
BOB = "sh7"  # a name tz makes for a session, so no person chose it


class Pickup(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(dir=tempfile.gettempdir())
        self.addCleanup(self.tmp.cleanup)
        self.home = self.tmp.name
        self.fleet = Fleet("pick", home=self.home, limits={"left_s": LEFT_S})
        self.server = FaceServer(self.fleet, home=self.home)
        self.server.start()
        self.addCleanup(lambda: (self.server.close(), self.fleet.close()))
        self.env = {**os.environ, "PYTHONPATH": SRC, "TZ_HOME": self.home, "TZ_FLEET": "pick", "TZ_TELEMETRY": "0", "PYTHONDONTWRITEBYTECODE": "1", "TMPDIR": self.home, "TZ_HARNESS": "claude"}
        for name in ("TZ_JOIN_CODE", "TZ_TICKET_FILE", "TZ_SEAT_FILE", "TZ_SESSION", "TZ_FLEET_HOME"):
            self.env.pop(name, None)
        self.repo = Path(self.home) / "repo"
        self.repo.mkdir()
        for seat in ("ann", BOB, "cal", "dee"):
            self.assertEqual(self.tz(seat, "me", "plan=here").returncode, 0)

    def tz(self, seat: str, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run([sys.executable, "-m", "tz", *args], cwd=self.repo, env=dict(self.env, TZ_AGENT=seat), capture_output=True, text=True, encoding="utf-8", timeout=60)

    def test_a_task_offered_by_name_is_handed_to_any_seat_once_its_seat_has_been_closed_a_while(self) -> None:
        self.assertIn(f"ok offer tz://pick/task/t1. {BOB} sees it", self.tz("ann", "offer", "summarise the README", "--to", BOB).stdout)
        self.assertIn("nothing to take", self.tz("cal", "take").stdout)  # bob is here, so it is bob's alone
        self.assertEqual(self.tz(BOB, "leave").returncode, 0)
        self.assertNotIn("offer t1", self.tz("cal", "brief").stdout)  # just closed: it may be right back
        self.assertIn("nothing to take", self.tz("cal", "take").stdout)
        self.handed(1, "brief")  # a free seat that only reads its brief is enough to hand it on
        brief = self.tz("cal", "brief")
        self.assertEqual(brief.returncode, 0, brief.stderr)
        self.assertIn("offer t1  summarise the README", brief.stdout)
        hand = [ev for ev in self.events() if ev["kind"] == "task.hand"][-1]
        self.assertEqual((hand["agent"], hand["body"]), ("_tz", {"task": "t1", "from": BOB, "to": None, "why": "closed"}))
        note = [ev["body"] for ev in self.events() if ev["kind"] == "msg"][-1]  # the seat that offered it learns of it, and how to stop that
        self.assertEqual((note["to"], note["body"], note.get("notice")), ("ann", f"Your task t1, offered to {BOB}, is open to any seat now: {BOB} has been closed for 0m. To stop it: tz cancel tz://pick/task/t1", True))
        took = self.tz("cal", "take")
        self.assertIn("ok take tz://pick/task/t1 attempt", took.stdout)
        self.assertIn("summarise the README", took.stdout)
        self.assertIn("nothing to take", self.tz(BOB, "take").stdout)  # bob is back, and the task has a holder
        self.assertEqual(State.from_log("pick", self.fleet.log.path), self.fleet.state)

    def events(self) -> list[dict]:
        return [json.loads(line) for line in Path(self.fleet.log.path).read_text(encoding="utf-8").splitlines()]

    def handed(self, count: int, verb: str = "tasks") -> None:
        """Wait out `left_s`, then call tz as cal until the fleet has handed `count` tasks on. A call's seat renewal is what writes the hand, and it gives up after a quarter second on a busy machine, so one call is not always enough."""
        time.sleep(LEFT_S + 0.2)
        end = time.monotonic() + 20
        while self.tz("cal", verb) and sum(ev["kind"] == "task.hand" and ev["agent"] == "_tz" for ev in self.events()) < count and time.monotonic() < end:
            time.sleep(0.2)

    def test_a_seat_that_is_back_within_the_wait_keeps_its_task_and_nobody_is_mailed(self) -> None:
        self.tz("ann", "offer", "for bob", "--to", BOB)
        self.tz(BOB, "leave")
        self.assertEqual(self.tz(BOB, "me", "plan=back").returncode, 0)  # its own call opened its seat again
        time.sleep(LEFT_S + 0.2)
        self.assertIn("nothing to take", self.tz("cal", "take").stdout)
        self.assertNotIn("open to any seat", self.tz("ann", "recv", "--all").stdout)
        self.assertIn("for bob", self.tz(BOB, "take").stdout)

    def test_a_task_its_seat_had_taken_goes_the_same_way_and_an_offer_to_a_closed_seat_waits_too(self) -> None:
        self.tz("ann", "offer", "started by bob", "--to", BOB)
        self.assertIn("started by bob", self.tz(BOB, "take").stdout)
        left = time.monotonic()
        self.assertIn("Back to ready: tz://pick/task/t1", self.tz(BOB, "leave").stdout)
        late = self.tz("ann", "offer", "offered after bob left", "--to", BOB)
        self.assertIn(f"{BOB} is closed (left). It is stored and waits", late.stdout + late.stderr)
        got = self.tz("cal", "take").stdout
        if "nothing to take" not in got:
            self.assertGreater(time.monotonic() - left, LEFT_S)  # a slow machine: the tasks were due by then
        self.handed(2)
        got += self.tz("cal", "take").stdout + self.tz("cal", "take").stdout
        self.assertIn("started by bob", got)
        self.assertIn("offered after bob left", got)

    def test_a_name_somebody_chose_keeps_its_task_unless_the_offer_says_any_seat_may_take_it(self) -> None:
        self.tz("ann", "offer", "only dee can", "--to", "dee")
        self.assertIn("ok offer tz://pick/task/t2", self.tz("ann", "offer", "dee or anyone", "--to", "dee", "--or-any").stdout)
        bad = self.tz("ann", "offer", "nobody named", "--or-any")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("tz offer: --or-any goes with --to and no --key", bad.stderr)
        self.tz("dee", "leave")
        self.handed(1)
        brief = self.tz("cal", "brief").stdout
        self.assertIn("offer t2  dee or anyone", brief)
        self.assertNotIn("only dee can", brief)
        self.assertIn("dee or anyone", self.tz("cal", "take").stdout)
        self.assertIn("nothing to take", self.tz("cal", "take").stdout)  # dee may be a person, however it joined
        self.assertIn("only dee can", self.tz("dee", "take").stdout)
        self.assertEqual(State.from_log("pick", self.fleet.log.path), self.fleet.state)

    def test_a_session_name_that_may_still_be_a_person_keeps_its_task(self) -> None:
        home = tempfile.mkdtemp(prefix="tzc", dir=self.home)
        with Fleet("cap", home=home, limits={"left_s": LEFT_S}, captains=["sh1"], rights={"sh2": ["steer"]}) as fleet:
            seats = {n: fleet.join(n, harness=h) for n, h in (("ann", "claude"), ("sh1", "claude"), ("sh2", "claude"), ("sh3", None), ("sh4", "unknown"), ("sh5", "codex"), ("dana", "claude"))}
            for name in ("sh1", "sh2", "sh3", "sh4", "sh5", "dana"):
                fleet.call(seats["ann"].token, "spawn", {"objective": f"for {name}", "agent": name, "named": True})
                fleet.leave(name)
            time.sleep(LEFT_S + 0.6)
            fleet.state.tasks.free(fleet, lambda name: name.startswith("sh"))
            kept = {t["objective"]: t["agent"] for t in fleet.state.tasks.tasks.values()}
            self.assertEqual(kept, {"for sh1": "sh1", "for sh2": "sh2", "for sh3": "sh3", "for sh4": "sh4", "for sh5": None, "for dana": "dana"})  # a captain, own rights, no harness, an unknown one, a session, a chosen name
            self.assertEqual(State.from_log("cap", fleet.log.path), fleet.state)

    def test_take_wait_stands_ready_until_a_task_comes_or_the_time_is_up(self) -> None:
        none = self.tz("cal", "take", "--wait", "1")
        self.assertEqual((none.returncode, none.stdout), (1, ""))
        self.assertIn("tz take: nothing to take in 1s. Try: tz take --wait 1", none.stderr)
        bad = self.tz("cal", "take", "--wait", "0")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("--wait takes up to 43200 seconds", bad.stderr)
        self.tz("ann", "offer", "for bob", "--to", BOB)
        waiting = subprocess.Popen([sys.executable, "-m", "tz", "take", "--wait", "40"], cwd=self.repo, env=dict(self.env, TZ_AGENT="cal"), stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        try:
            time.sleep(1.5)
            self.assertIsNone(waiting.poll())  # a task for a seat that is here does not end the wait
            self.assertEqual(self.tz("ann", "offer", "for whoever is free").returncode, 0)
            out, err = waiting.communicate(timeout=40)
        finally:
            if waiting.poll() is None:
                waiting.kill()
                waiting.communicate()
        self.assertEqual(waiting.returncode, 0, err)
        self.assertIn("ok take tz://pick/task/t2 attempt", out)
        self.assertIn("for whoever is free", out)


class WaitTake(unittest.TestCase):
    def test_a_fleet_with_no_log_here_is_asked_again_and_a_refusal_ends_the_wait(self) -> None:
        replies = [{"ok": None}, {"ok": None}, {"ok": {"address": "tz://x/task/t1"}}]
        calls: list[float] = []

        def take() -> dict:
            calls.append(time.monotonic())
            return replies[len(calls) - 1]

        self.assertEqual(standby.wait_take(take, None, 5, poll=0.01, remote=0.05), replies[2])
        self.assertEqual(len(calls), 3)
        self.assertGreaterEqual(calls[2] - calls[1], 0.05)
        self.assertEqual(standby.wait_take(lambda: {"refused": "running task limit (1) reached"}, None, 5), {"refused": "running task limit (1) reached"})
        self.assertEqual(standby.wait_take(lambda: {"ok": None}, None, 0.05, poll=0.01, remote=0.02), {"ok": None})

    def test_a_task_line_in_the_log_asks_again_and_so_does_a_minute_with_none(self) -> None:
        tmp = tempfile.mkdtemp(prefix="tzs")
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        log = os.path.join(tmp, "log.jsonl")
        with open(log, "w", encoding="utf-8") as fh:
            fh.write('{"kind":"task.add","body":{}}\n')  # before the wait began: not news
        calls: list[str] = []

        def take(line: str) -> dict:
            calls.append(line)
            with open(log, "a", encoding="utf-8") as fh:
                fh.write(line)  # what the fleet wrote while this seat waited
            return {"ok": {"address": "tz://x/task/t1"}} if len(calls) > 1 else {"ok": None}

        quiet = '{"kind":"call","body":{}}\n{"kind":"task.note","body":{}}\n'
        self.assertEqual(standby.wait_take(lambda: take(quiet), log, 0.3, poll=0.01), {"ok": None})
        self.assertEqual(len(calls), 1)  # calls and notes went by, and the fleet was not asked again
        calls.clear()
        self.assertEqual(standby.wait_take(lambda: take('{"kind":"task.hand","body":{}}\n'), log, 5, poll=0.01), {"ok": {"address": "tz://x/task/t1"}})
        self.assertEqual(len(calls), 2)
        calls.clear()
        self.assertEqual(standby.wait_take(lambda: take(quiet), log, 5, poll=0.01, again=0.1), {"ok": {"address": "tz://x/task/t1"}})  # no task line, so the clock asked
        self.assertEqual(len(calls), 2)


if __name__ == "__main__":
    unittest.main()
