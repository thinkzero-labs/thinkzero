"""The fold the narrator reads: a log into agents and work, the log in plain words, and the board wall."""

from __future__ import annotations

import sys
import unittest

from tz.ui.fold import fold, log_rows

NOW = 1_800_000_000.0


def ev(seq: int, agent: str, kind: str, ago: float, **body: object) -> dict:
    return {"seq": seq, "t": NOW - ago, "agent": agent, "kind": kind, "body": body}


def put(seq: int, agent: str, key: str, value: object, ago: float) -> dict:
    return ev(seq, agent, "claim", ago, key=key, body=value)


EVENTS = [
    ev(1, "coach", "fleet.open", 9000),
    ev(2, "ada", "seat.join", 900, seat="s1", role="local", token_hash="SECRET"),
    ev(3, "bob", "seat.join", 800, seat="s2", role="local"),
    put(4, "ada", "contract/parser", "Brief: parser\nline two", 700),
    put(5, "bob", "finding/slow", "first take", 600),
    put(6, "bob", "finding/slow", "second take", 500),
    put(7, "ada", "rule/one-writer", "One writer per file", 400),
    put(8, "ada", "rule/one-writer", None, 300),
    put(9, "bob", "ask/ada/bob-1", "is the parser ready?", 200),
    put(10, "bob", "handback/parser", "HANDBACK parser abc123 suite 9 OK", 100),
    put(11, "cy", "status/digest", "old digest", 90),
    put(12, "cy", "status/digest", "All quiet.\nNothing needs Sam.", 60),
    ev(13, "bob", "seat.gone", 5, seat="s2", why="exit"),
    ev(14, "ada", "call", 2, tool="find"),
]
LEASES = {"l1": {"seat": "ada", "paths": ["src/a.py"], "status": "live", "updated_t": NOW - 10, "ttl": 120.0, "pid": None, "intent": "fix"}}


class FoldTests(unittest.TestCase):
    def setUp(self) -> None:
        self.state = fold("f", EVENTS, LEASES, NOW, daemon=True)

    def test_work_is_newest_first_and_drops_withdrawn(self) -> None:
        self.assertEqual([w["key"] for w in self.state["work"]], ["handback/parser", "finding/slow", "contract/parser"])
        self.assertEqual(self.state["work"][1]["head"], "second take")
        self.assertEqual(self.state["work"][2]["kind"], "contract")

    def test_seats_last_seen_and_online(self) -> None:
        seats = {s["name"]: s for s in self.state["seats"]}
        self.assertNotIn("coach", seats)
        self.assertTrue(seats["ada"]["online"] and seats["ada"]["active"])
        self.assertEqual(seats["ada"]["seen"], NOW - 2)  # a quiet call still counts as seen
        self.assertFalse(seats["bob"]["online"])
        self.assertEqual(seats["bob"]["seen"], NOW - 100)  # the daemon's seat.gone is not bob's act
        self.assertEqual(seats["bob"]["did"], "bob put handback/parser: HANDBACK parser abc123 suite 9 OK")
        self.assertEqual(seats["ada"]["files"], ["src/a.py"])

    def test_nobody_is_online_when_the_daemon_is_down(self) -> None:
        self.assertFalse(any(s["online"] for s in fold("f", EVENTS, LEASES, NOW, daemon=False)["seats"]))

    def test_leases_asks_and_no_token(self) -> None:
        self.assertEqual([(l["seat"], l["target"]) for l in self.state["leases"]], [("ada", "src/a.py")])
        self.assertEqual([(a["asker"], a["target"]) for a in self.state["asks"]], [("bob", "ada")])
        self.assertNotIn("SECRET", repr(self.state))

    def test_thread_follows_slug_and_cites(self) -> None:
        events = [
            {**put(1, "lead", "contract/parser", "Brief", 90), "body": {"id": "c1", "key": "contract/parser", "body": "Brief"}},
            {**put(2, "bob", "finding/x", "slow", 60), "body": {"id": "c2", "key": "finding/note", "body": "slow", "cites": ["tz://f/claim/c1"]}},
            put(3, "bob", "claim/bob/src/p.py", "parser: grammar", 50),
        ]
        seats = {s["name"]: s for s in fold("f", events, {}, NOW)["seats"]}
        self.assertEqual((seats["lead"]["thread"], seats["bob"]["thread"]), ("parser", "note"))

    def test_a_seat_cut_by_a_restart_is_online_while_it_still_writes(self) -> None:
        events = [ev(1, "ada", "seat.join", 900, seat="s1", role="local"), ev(2, "bob", "seat.join", 900, seat="s2", role="local"), ev(3, "coach", "fleet.close", 600), ev(4, "coach", "fleet.open", 590), put(5, "ada", "status/ada", "still here", 30)]
        seats = {s["name"]: s["online"] for s in fold("f", events, {}, NOW, daemon=True)["seats"]}
        self.assertEqual(seats, {"ada": True, "bob": False})  # an MCP session does not join again after a restart; bob wrote nothing since
        gone = {s["name"]: s["online"] for s in fold("f", [*events, ev(6, "ada", "seat.gone", 20, seat="s1")], {}, NOW, daemon=True)["seats"]}
        self.assertFalse(gone["ada"])
        twice = [ev(1, "ada", "seat.join", 900, seat="s1", role="local"), ev(2, "coach", "fleet.open", 600), put(3, "ada", "status/ada", "between", 100), ev(4, "coach", "fleet.open", 60)]
        self.assertFalse(fold("f", twice, {}, NOW, daemon=True)["seats"][0]["online"])  # was online: the cut stayed at the first restart

    def test_a_seat_that_is_not_a_string_does_not_break_the_fold(self) -> None:
        events = [ev(1, "ada", "seat.join", 50, seat=["s1"], role="local"), ev(2, "ada", "seat.gone", 40, seat={"x": 1})]
        self.assertFalse(fold("f", events, {}, NOW, daemon=True)["seats"][0]["online"])

    def test_other_boards_stay_hidden_and_replaces_retires(self) -> None:
        events = [
            {**put(1, "ada", "finding/x", "public", 50), "body": {"id": "c1", "key": "finding/x", "body": "public", "board": None}},
            {**put(2, "bob", "finding/x", "secret", 40), "body": {"id": "c2", "key": "finding/x", "body": "secret", "board": "inner"}},
            {**put(3, "bob", "finding/x", None, 30), "body": {"id": "c3", "key": "finding/x", "body": None, "board": "inner"}},
            {**put(4, "ada", "finding/y", "first", 20), "body": {"id": "c4", "key": "finding/y", "body": "first", "board": None}},
            {**put(5, "ada", "finding/z", "moved", 10), "body": {"id": "c5", "key": "finding/z", "body": "moved", "board": None, "replaces": "tz://f/claim/c4"}},
        ]
        state = fold("f", events, {}, NOW)
        self.assertEqual([w["key"] for w in state["work"]], ["finding/z", "finding/x"])
        self.assertNotIn("secret", repr(state))


class LogTests(unittest.TestCase):
    def test_a_broadcast_folds_to_one_row(self) -> None:
        events = [ev(1, "lead", "msg", 50, to="ada", body="handback/x from lead: merged"), ev(2, "lead", "msg", 49, to="bob", body="handback/x from lead: merged"),
                  ev(3, "lead", "msg", -30, to="cy", body="handback/x from lead: merged")]  # more than a minute later: its own row
        rows = log_rows(events, NOW - 3600, NOW)
        self.assertEqual([(r["to"], r["broadcast"]) for r in rows], [(["ada", "bob"], True), (["cy"], False)])
        self.assertEqual(rows[0]["text"], "handback/x  merged")

    def test_calls_window_and_kinds(self) -> None:
        rows = log_rows(EVENTS, NOW - 650, NOW)
        self.assertEqual([r["seq"] for r in rows], [5, 6, 7, 8, 9, 10, 11, 12, 13])  # the call is left out, older events too
        self.assertEqual({r["seq"]: r["kind"] for r in rows}[9], "ask")
        self.assertEqual(log_rows(EVENTS, NOW - 650, NOW, calls=True)[-1]["text"], "called find")

    def test_grants_show_once_and_a_claim_that_ran_out_gets_a_row(self) -> None:
        def tx(seq: int, agent: str, ago: float, **body: object) -> dict:
            return ev(seq, agent, "resource.tx", ago, **body)

        ends = int((NOW - 40) * 1000)
        events = [
            tx(1, "ada", 100, id="g1", op="acquire", scope="a.py", holder="ada", expires_ms=ends - 30_000, note="over MCP"),
            tx(2, "ada", 80, id="g1", op="renew", expires_ms=ends),  # never released: runs out 40 s ago
            tx(3, "bob", 60, id="g2", op="acquire", scope="b.py", holder="bob", expires_ms=ends, note="tz claim"),
            put(4, "bob", "claim/bob/b.py", "tz claim", 60),  # `tz claim` posts too: that post is the row
            tx(5, "bob", 50, id="g2", op="release"),
            tx(6, "cy", 30, id="g3", op="acquire", scope="a.py", holder="cy", expires_ms=int((NOW + 60) * 1000), note=""),  # still live
        ]
        rows = log_rows(events, NOW - 3600, NOW)
        self.assertEqual([(r["seq"], r["who"], r["kind"], r["text"]) for r in rows], [
            (1, "ada", "edit", "claimed a.py: over MCP"),
            (4, "bob", "edit", "claimed b.py: tz claim"),
            (None, "ada", "blocked", "claim on a.py ran out: not renewed, not released"),
            (6, "cy", "edit", "claimed a.py"),
        ])

    def test_reader_caps_rows_and_counts_all(self) -> None:
        import tempfile
        from tz import Fleet
        from tz.ui.fold import Reader

        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("cap", home=tmp) as f:
                ada = f.join("ada")
                for i in range(5):
                    ada.call("publish", {"claim": {"kind": "evidence", "body": f"note {i}"}, "key": f"status/n{i}"})
            out = Reader("cap", tmp).log(limit=3)
            self.assertEqual((len(out["rows"]), out["total"]), (3, 8))  # 5 posts, the join, the fleet opened and closed
            self.assertIn("note 4", out["rows"][1]["text"])  # newest first, after the close


class BadAbout(unittest.TestCase):
    def test_a_claim_with_a_bad_about_still_folds(self) -> None:
        out = fold("demo", [ev(1, "ada", "claim", 10, key="status/x", body="hello", about=7, cites=3, id="c1")], {}, NOW)
        self.assertEqual(out["seats"][0]["thread"], "x")



class BoardWall(unittest.TestCase):
    def test_the_narrator_prompt_leaves_out_a_board_post(self) -> None:
        import tempfile

        from tz import Fleet
        from tz.runner import narrate

        with tempfile.TemporaryDirectory() as tmp:
            with Fleet("walled", home=tmp, boards={"sec": ["alice"]}) as f:
                alice, bob = f.join("alice"), f.join("bob")
                for i in range(3):
                    bob.call("publish", {"claim": {"kind": "evidence", "body": f"public note {i}"}, "key": f"status/n{i}"})
                self.assertIn("ok", alice.call("publish", {"claim": {"kind": "evidence", "body": "WALLED-SECRET payload"}, "key": "finding/secret", "board": "sec"}))
            text = "\n".join(narrate.once("walled", model="none", hours=24, least=1, dry=True, home=tmp))
        self.assertIn("public note 2", text)
        self.assertNotIn("WALLED-SECRET", text)


if __name__ == '__main__':
    unittest.main()
