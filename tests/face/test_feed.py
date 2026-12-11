import unittest

from tz.cli.inbox import captains, news, unread
from tz.cli.verbs import format_snapshot, token_count


def ev(seq: int, kind: str, agent: str, **body: object) -> dict:
    return {"seq": seq, "kind": kind, "agent": agent, "t": "2026-12-08T10:00:00.000Z", "body": body}


def msg(seq: int, mid: str, sender: str, to: str, ask: bool = False) -> dict:
    return ev(seq, "msg", sender, id=mid, target_kind="agent", target=to, body=f"text {mid}", ask=ask)


def claim(seq: int, agent: str, key: str, about: list[str] | None = None, body: object = "x") -> dict:
    return ev(seq, "claim", agent, key=key, about=about or [], body=body)


class Feed(unittest.TestCase):
    def test_unread_is_mail_no_call_of_mine_was_handed(self) -> None:
        events = [
            msg(1, "m1", "bob", "lead", ask=True),
            msg(2, "m2", "bob", "lead"),
            msg(3, "m3", "bob", "carol"),
            ev(4, "call", "lead", tool="recv", told_inbox=[["tz://f/msg/m1", 1]]),
            ev(5, "call", "bob", tool="recv", told_inbox=[["tz://f/msg/m2", 2]]),
        ]
        self.assertEqual([m["id"] for m in unread(events, "lead")], ["m2"])
        self.assertEqual([m["id"] for m in unread(events, "carol")], ["m3"])
        self.assertEqual(unread(events, "bob"), [])

    def test_news_is_after_the_cursor_from_others_newest_first_one_per_key(self) -> None:
        events = [
            claim(1, "bob", "contract/old"),
            claim(2, "bob", "contract/api"),
            claim(3, "lead", "contract/mine"),
            claim(4, "bob", "claim/bob/src/a.py"),
            claim(5, "bob", "contract/api"),
            claim(6, "bob", "contract/gone"),
            claim(7, "bob", "contract/gone", body=None),
            claim(8, "bob", "ask/lead/bob-1"),
            claim(9, "bob", "ask/carol/bob-1"),
        ]
        self.assertEqual([n["key"] for n in news(events, "lead", 1)], ["ask/lead/bob-1", "contract/api"])
        self.assertEqual(news(events, "lead", 9), [])

    def test_a_filter_keeps_matches_and_what_is_always_shown(self) -> None:
        events = [
            claim(1, "bob", "contract/api", ["src/api.py"]),
            claim(2, "bob", "contract/docs", ["docs/PROTOCOL.md"]),
            claim(3, "bob", "contract/direction"),
            claim(4, "bob", "rule/x"),
            claim(5, "bob", "proposal/p1"),
            claim(6, "bob", "ask/lead/bob-1"),
        ]
        got = {n["key"] for n in news(events, "lead", 0, {"about": ["docs"], "key": ["proposal/"]})}
        self.assertEqual(got, {"contract/docs", "contract/direction", "rule/x", "proposal/p1", "ask/lead/bob-1"})

    def test_captains_reads_the_last_open_line_and_the_old_name(self) -> None:
        self.assertEqual(captains([ev(1, "fleet.open", "coach", captains=["lead"])]), ["lead"])
        self.assertEqual(captains([ev(1, "fleet.open", "coach", captains=["a"]), ev(2, "fleet.open", "coach", admins=["b"])]), ["b"])
        self.assertEqual(captains([]), [])

    def test_snapshot_shows_unread_news_and_a_contract_before_many_rules(self) -> None:
        snap = {
            "fleet": "f", "seq": 9,
            "unread": ["m1 bob ask: are you done?"], "news": ["contract/api bob 1m"],
            "active_seats": ["a", "b"], "hot_files": ["a:src/x.py"],
            "rules": [f"rule/long-rule-name-number-{i}" for i in range(40)],
            "contracts": ["contract/api bob 1m", "contract/b bob 2m"], "frontiers": [], "dead_ends": [], "stale_handovers": [],
        }
        import json

        text = format_snapshot(snap)
        out = json.loads(text)
        self.assertLess(token_count(text), 150)
        self.assertEqual(out["unread"], snap["unread"])
        self.assertEqual(out["news"], snap["news"])
        self.assertTrue(out["contracts"][0].startswith("contract/api"))
        self.assertGreater(out["more"]["rules"], 0)


if __name__ == "__main__":
    unittest.main()
