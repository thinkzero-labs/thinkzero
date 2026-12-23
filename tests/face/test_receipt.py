"""A sender can ask whether its mail was opened, and tz agents says how many agents at work have the direction."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import unittest

from tz.cli.receipt import NO_READER, in_sync, receipt, sync_line, waiting
from tz.cli.verbs import reach_note
from tz.daemon.autostart import resolve_repo_fleet

from . import test_world_cli as base  # a class imported by name would run its tests twice

T0 = 1_797_000_000.0  # any fixed moment


def ev(seq: int, at: float, kind: str, who: str, **body: object) -> dict:
    from datetime import datetime, timezone

    return {"seq": seq, "t": datetime.fromtimestamp(T0 + at, timezone.utc).isoformat().replace("+00:00", "Z"), "kind": kind, "agent": who, "body": body}


def msg(seq: int, at: float, sender: str, mid: str, to: str, **more: object) -> dict:
    return ev(seq, at, "msg", sender, id=mid, target_kind="agent", target=to, body="words", **more)


class Receipt(unittest.TestCase):
    def test_mail_is_read_once_its_seat_is_handed_it_or_answers_it(self) -> None:
        log = [ev(1, 0, "seat.join", "ben", agent="ben"), msg(2, 10, "ann", "m1", "ben"), msg(3, 20, "ann", "m2", "ben"), msg(4, 30, "ann", "m3", "ben"),
               ev(5, 70, "call", "ann", told_inbox=[["tz://f/msg/m1", 2]]),  # another seat's call opens nothing
               ev(6, 130, "call", "ben", told_inbox=[["tz://f/msg/m1", 2]]), msg(7, 200, "ben", "m4", "ann", re="tz://f/msg/m2"), ev(8, 210, "msg.cancel", "ann", id="m3")]
        self.assertEqual(receipt(log, "m1", T0 + 300)["line"], "read: ben opened it 2m after it was sent")
        self.assertEqual(receipt(log, "m2", T0 + 300)["line"], "read: ben answered it 3m after it was sent")
        self.assertEqual(receipt(log, "m3", T0 + 300)["state"], "cancelled")
        self.assertEqual(receipt(log, "m4", T0 + 300)["state"], "unread")
        self.assertIsNone(receipt(log, "m9", T0 + 300))

    def test_unread_mail_says_why_from_what_the_log_knows_of_its_seat(self) -> None:
        log = [ev(1, 0, "seat.join", "ben", agent="ben"), ev(2, 0, "seat.join", "cy", agent="cy"), ev(3, 0, "seat.join", "dee", agent="dee"),
               ev(4, 5, "seat.gone", "cy", why="closed by lead: idle 3d", closed="True"),
               msg(5, 10, "ann", "m1", "ben"), msg(6, 10, "ann", "m2", "cy"), msg(7, 10, "ann", "m3", "dee"), msg(8, 10, "ann", "m4", "eve"),
               ev(9, 400, "call", "dee", told_inbox=[]), ev(10, 500, "call", "dee", told_inbox=[])]
        now = T0 + 3610
        self.assertEqual(receipt(log, "m1", now)["line"], "unread: sent 1h ago, not opened by ben. ben has made no tz call since (last tz call 1h ago). Nothing wakes it")
        self.assertIn("ben is between turns (last tz call 1h ago). Its hook wakes it for an ask or a message", receipt(log, "m1", now, {"ben"})["why"])
        self.assertIn("cy is closed (closed by lead: idle 3d). It reads it when it is back", receipt(log, "m2", now)["why"])
        self.assertIn("dee made 2 tz calls since (last tz call 51m ago) and has not opened its mail", receipt(log, "m3", now)["why"])
        self.assertIn("no agent named eve has joined this fleet", receipt(log, "m4", now)["why"])
        pile = log + [msg(20 + i, 600 + i, "ann", f"p{i}", "dee") for i in range(NO_READER)] + [ev(90, 700, "call", "dee", told_inbox=[])]
        self.assertIn(f"dee keeps working and has {NO_READER + 1} unopened, the oldest from 1h ago. Nothing reads that mailbox", receipt(pile, "m3", now)["why"])

    def test_the_brief_names_own_words_unopened_after_15_minutes_once(self) -> None:
        log = [ev(1, 0, "seat.join", "ben", agent="ben"), msg(2, 10, "ann", "m1", "ben"), msg(3, 20, "ann", "m2", "ben", notice=True), msg(4, 30, "cy", "m3", "ben"),
               msg(5, 40, "ann", "m4", "ben", ask=True)]
        self.assertEqual(waiting(log, "ann", T0 + 600), [])  # ten minutes: not yet
        rows = waiting(log, "ann", T0 + 1210)
        self.assertEqual([(r["to"], r["ids"]) for r in rows], [("ben", ["m1", "m4"])])  # not the notice tz wrote, not cy's mail
        self.assertEqual(rows[0]["line"], "sent m1 m4 ben 20m unread: ben has made no tz call since (last tz call 20m ago). Nothing wakes it")
        self.assertEqual(waiting(log, "ann", T0 + 1210, said=["m1", "m4"]), [])
        self.assertEqual(waiting(log + [ev(6, 900, "call", "ben", told_inbox=[["tz://f/msg/m1", 2], ["tz://f/msg/m4", 5]])], "ann", T0 + 1210), [])
        self.assertEqual(waiting(log, "ann", T0 + 90_000), [])  # a day on it is old news

    def test_in_sync_counts_the_agents_at_work_that_were_shown_the_direction(self) -> None:
        d = {"address": "tz://f/claim/abc", "seq": 5, "by": "lead"}
        log = [ev(4, 0, "call", "old", told_state=[["tz://f/claim/abc", 5]]),  # before this revision was written
               ev(6, 10, "call", "ann", told_state=[["tz://f/claim/abc", 5]]), ev(7, 20, "call", "ben", told_state=[["tz://f/claim/zzz", 3]]),
               ev(8, 30, "call", "cy", told_state=[["tz://f/claim/abc", 5]]), ev(9, 40, "claim", "cy", key="done/cy", cites=["tz://f/claim/abc"])]
        rows = [{"seat": s, "acted_s": a, "closed": c} for s, a, c in (("ann", 60, None), ("ben", 60, None), ("cy", 60, None), ("lead", 60, None), ("old", 60, None), ("dee", 7200, None), ("gone", 60, "closed"))]
        sync = in_sync(log, d, rows)
        self.assertEqual(sync, {"direction": "tz://f/claim/abc", "live": 5, "shown": 3, "cited": 1, "unseen": ["ben", "old"]})
        self.assertEqual({r["seat"]: r["direction"] for r in rows}["cy"], "cited")
        self.assertEqual(sync_line(sync), "in sync: 3 of 5 agents active in the last 30m were shown the current direction, 1 cited it. Not shown: ben, old")
        self.assertEqual(in_sync(log, d, rows, {"ben": 9, "old": 4})["unseen"], ["old"])  # ben's brief read past the direction, old's did not
        self.assertIsNone(in_sync(log, None, rows))
        self.assertEqual(sync_line(None), "")
        rows[1]["state"] = "gone"  # its window's process has ended: it is not at work, so it is not counted as behind
        self.assertEqual((in_sync(log, d, rows)["live"], in_sync(log, d, rows)["unseen"]), (4, ["old"]))

    def test_a_send_to_a_mailbox_nothing_reads_is_warned(self) -> None:
        rows = [{"name": "lead", "idle": 5.0, "inbox_unread": 602}, {"name": "ben", "idle": 5.0, "inbox_unread": 2}]
        self.assertIn("lead has 602 unopened messages and has not been reading its mail", reach_note("lead", "ann", rows, {}, T0) or "")
        self.assertIsNone(reach_note("ben", "ann", rows, {}, T0))
        self.assertIsNone(reach_note("lead", "ann", rows, {}, T0, waiting={"lead"}))  # a hook waits on its mail: it has a reader


class ReceiptCli(base.WorldTest):
    def test_the_sender_asks_whether_its_mail_was_opened_and_agents_says_who_has_the_direction(self) -> None:
        main, home = os.path.join(self.tmp, "main"), os.path.join(self.tmp, "home")
        os.makedirs(home)
        base.TestRepoFleet._commit_repo(self, main)  # type: ignore[arg-type]

        def tz(seat: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=main, env={**self._env(home, seat), "TZ_HOME": home},
                                  capture_output=True, text=True, encoding="utf-8", timeout=30)

        self.assertEqual(tz("ben", "me", "plan=wait").returncode, 0)
        self._track(resolve_repo_fleet(main)[0], home)
        sent = tz("ann", "send", "ben", "the key is integer cents")
        address = next(w for w in sent.stdout.split() if w.startswith("tz://")).rstrip(".")
        before = tz("ann", "get", address)
        self.assertIn("unread: sent ", before.stdout)
        self.assertIn("not opened by ben. ben ", before.stdout)
        self.assertEqual(json.loads(tz("ann", "get", address, "--jsonl").stdout.splitlines()[0])["delivery"]["state"], "unread")
        self.assertIn("integer cents", tz("ben", "recv").stdout)
        after = tz("ann", "get", address)
        self.assertRegex(after.stdout, r"read: ben opened it \d+s after it was sent")
        self.assertEqual(json.loads(tz("ann", "get", address, "--jsonl").stdout.splitlines()[0])["delivery"]["state"], "read")

        # a notice to a name nobody has says so, and the record is written all the same
        put = tz("ann", "put", "note/cents", "amounts are integer cents", "--notify", "ben,zed")
        self.assertEqual(put.returncode, 0, put.stderr)
        self.assertIn("told ben", put.stdout)
        self.assertIn("no agent is named zed", put.stderr)

        # the direction: ann wrote it, ben has not been shown it until his brief
        self.assertEqual(tz("ann", "steer", "Ship the cents change first.").returncode, 0)
        self.assertRegex(tz("ann", "agents").stdout, r"in sync: 1 of 2 agents active in the last 30m were shown the current direction, 0 cited it\. Not shown: ben")
        tz("ben", "brief")
        said = tz("ann", "agents")
        self.assertRegex(said.stdout, r"in sync: 2 of 2 agents active in the last 30m were shown the current direction, 0 cited it\n")
        doc = json.loads(tz("ann", "agents", "--json").stdout)
        self.assertEqual((doc["sync"]["live"], doc["sync"]["shown"], doc["sync"]["unseen"]), (2, 2, []))
        self.assertEqual({a["seat"]: a["direction"] for a in doc["agents"]}, {"ann": "shown", "ben": "shown"})


if __name__ == "__main__":
    unittest.main()
