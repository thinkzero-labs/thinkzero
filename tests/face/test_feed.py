import io
import json
import unittest
from unittest.mock import patch

from tz.cli.inbox import captains, news, unread
from tz.cli.verbs import format_snapshot, run_world, token_count

from . import test_world_cli as base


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

    def test_custom_topics_are_opt_in_and_keep_mandatory_news(self) -> None:
        events = [claim(1, 'sam', 'intent/api/goal', body='old'),
                  claim(2, 'sam', 'intent/api/goal', body='pause rollout'),
                  claim(3, 'sam', 'intent/api2/goal'),
                  claim(4, 'sam', 'rule/review'),
                  claim(5, 'sam', 'contract/direction'),
                  claim(6, 'sam', 'ask/api/check')]
        sub = {'key': ['intent/api/']}
        rows = news(events, 'api', 0, sub)
        self.assertEqual([r['key'] for r in rows], ['ask/api/check', 'contract/direction', 'rule/review', 'intent/api/goal'])
        self.assertEqual((rows[-1]['head'], rows[-1]['seq']), ('pause rollout', 2))
        self.assertEqual(news(events, 'api', 0), rows[:-1])
        self.assertEqual(news(events, 'api', 2, sub), rows[:-1])
        self.assertEqual(news(events, 'web', 0, {'key': ['intent/web/']}), rows[1:3])

    def test_board_namesakes_neither_surface_nor_erase_public_news(self) -> None:
        events = [claim(1, 'sam', 'contract/shared'),
                  ev(2, 'claim', 'sam', key='contract/shared', board='private', body=None),
                  ev(3, 'claim', 'sam', key='contract/other', board='private', body='private'),
                  ev(4, 'claim', 'sam', key='intent/api/goal', board='private', body='private')]
        for sub in (None, {'key': ['contract/', 'intent/']}):
            self.assertEqual([n['key'] for n in news(events, 'api', 0, sub)], ['contract/shared'])

    def test_replacement_is_applied_before_interest_or_author_filter(self) -> None:
        events = [claim(1, 'sam', 'contract/a', ['api']),
                  claim(2, 'sam', 'contract/b', ['api']),
                  claim(3, 'sam', 'contract/a', ['web']),
                  claim(4, 'api', 'contract/b', ['api']),
                  ev(5, 'claim', 'sam', id='renamed', key='contract/before', about=['api'], body='old'),
                  ev(6, 'claim', 'sam', replaces='tz://f/claim/renamed', key='contract/after', about=['web'], body='new')]
        self.assertEqual(news(events, 'api', 0, {'about': ['api']}), [])

    def test_explicit_path_gets_custom_facts_but_not_operational_chatter(self) -> None:
        events = [claim(i, 'sam', key, ['api/a.py']) for i, key in enumerate(
            ('intent/x', 'claim/sam/api', 'ask/other/x', 'done/sam', 'seat/sam', 'head/api'), 1)]
        self.assertEqual([n['key'] for n in news(events, 'api', 0, {'about': ['api']})], ['intent/x'])
        self.assertEqual(news(events, 'api', 0, {'key': ['']}), [])

    def test_withdrawal_reaches_explicit_key_subscribers_only(self) -> None:
        events = [claim(1, 'sam', 'intent/api/goal'), claim(2, 'sam', 'intent/api/goal', body=None)]
        sub = {'key': ['intent/api/']}
        self.assertEqual(news(events, 'web', 1), [])
        self.assertTrue(news(events, 'api', 1, sub)[0]['withdrawn'])
        self.assertEqual(news(events, 'api', 2, sub), [])
        events.append(claim(3, 'sam', 'intent/api/goal', body='replacement'))
        self.assertEqual([n['head'] for n in news(events, 'api', 1, sub)], ['replacement'])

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
        text = format_snapshot(snap)
        out = json.loads(text)
        self.assertLess(token_count(text), 150)
        self.assertEqual(out["unread"], snap["unread"])
        self.assertEqual(out["news"], snap["news"])
        self.assertTrue(out["contracts"][0].startswith("contract/api"))
        self.assertGreater(out["more"]["rules"], 0)


    def test_snapshot_news_is_an_ordered_prefix_even_when_a_later_row_fits(self) -> None:
        for first in ('ask/api/' + 'a-' * 45, 'intent/api/' + 'a-' * 45 + ' sam 1m withdrawn'):
            news = [first, 'intent/api/a sam 1m', 'intent/api/b sam 1m']
            for budget in range(15, 151):
                snap = json.loads(format_snapshot({'news': news}, budget=budget))
                shown = snap['news']
                self.assertEqual(shown, news[:len(shown)])
                self.assertEqual(snap.get('more', {}).get('news', 0), len(news) - len(shown))

    def test_tight_snapshot_never_drops_the_withdrawn_marker(self) -> None:
        row = 'intent/x sam 1m withdrawn'
        for budget in range(12, 64):
            snap = json.loads(format_snapshot({'news': [row]}, budget=budget))
            if snap['news']:
                self.assertEqual(snap['news'], [row])
            else:
                self.assertEqual(snap['more']['news'], 1)

    def test_terminal_only_acknowledges_complete_news_at_rendered_revision(self) -> None:
        snap = dict(seq=42, rules=[], contracts=[], frontiers=[], dead_ends=[], stale_handovers=[])
        with (patch('tz.cli.verbs._held_agent', return_value='api'), patch('tz.cli.verbs.renew_seat'),
              patch('tz.cli.verbs.perception', return_value=snap), patch('tz.ui.top.load'),
              patch('tz.ui.top.frame', return_value=''), patch('tz.cli.inbox.save_seen') as save,
              patch('sys.stdout', new_callable=io.StringIO) as out):
            out.isatty = lambda: True
            snap['news'] = [f'intent/{i}' for i in range(9)]
            run_world('drill', None, every=True)
            self.assertIn('tz brief', out.getvalue())
            save.assert_not_called()
            snap['news'] = ['intent/goal']
            run_world('drill', None, every=True)
            save.assert_called_once_with('drill', None, 'api', seq=42)


class IntentDrill(base.WorldTest):
    def test_retarget_a_running_session_without_replaying_old_work(self) -> None:
        self._track('drill', self.tmp)

        def tz(seat, verb, *args, code=0):
            result = self._tz(self.tmp, verb, *args, '--fleet', 'drill', '--home', self.tmp, agent=seat)
            self.assertEqual(result.returncode, code, result.stderr)
            return result.stdout

        tz('sam', 'tasks')
        tz('api', 'sub', '--key', 'intent/api/')
        tz('web', 'sub', '--key', 'intent/web/')
        tz('sam', 'put', 'intent/api/goal', 'keep v1')
        tz('sam', 'put', 'intent/web/goal', 'old web direction')
        preview = json.loads(tz('api', 'brief', '--keep', '--json'))['news']
        self.assertEqual([r['head'] for r in preview], ['keep v1'])
        self.assertEqual(json.loads(tz('api', 'brief', '--json'))['news'], preview)
        tz('api', 'brief', code=1)
        tz('sam', 'cancel', 'intent/api/goal')
        self.assertIn('withdrawn', tz('api', 'brief'))
        tz('api', 'sub', '--clear', '--key', 'intent/web/')
        tz('api', 'brief', code=1)
        tz('sam', 'put', 'intent/web/goal', 'ship web')
        tz('sam', 'put', 'intent/api/goal', 'hold API')
        for seat in ('api', 'web'):
            self.assertEqual([r['head'] for r in json.loads(tz(seat, 'brief', '--json'))['news']], ['ship web'])

        tz('sam', 'put', 'contract/direction', 'hold')
        tz('sam', 'put', 'rule/do-not-ship-without-review', 'pause')
        tz('sam', 'put', 'ask/web/now', 'ready?')
        for i in range(7):
            tz('sam', 'put', f'intent/web/{i}', 'update')
        preview = json.loads(tz('web', 'world', '--agent'))
        self.assertGreater(preview['more']['news'], 0)
        self.assertIn('rule/do-not-ship-without-review', preview['rules'])
        self.assertTrue(preview['contracts'][0].startswith('contract/direction'))
        self.assertTrue(preview['news'][0].startswith('ask/web/now '))
        pending = json.loads(tz('web', 'brief', '--json'))['news']
        self.assertEqual(len(pending), 10)
        self.assertEqual([r['head'] for r in pending[-3:]], ['ready?', 'pause', 'hold'])
        tz('web', 'brief', code=1)

        tz('sam', 'put', 'intent/web/a', 'continue')
        ask = 'ask/web/' + 'go-' * 80 + 'now'
        tz('sam', 'put', ask, 'pause')
        partial = json.loads(tz('web', 'world', '--agent'))
        self.assertEqual(partial['news'], [])
        self.assertEqual(partial['more']['news'], 2)
        pending = json.loads(tz('web', 'brief', '--json'))['news']
        self.assertEqual([r['key'] for r in pending], [ask, 'intent/web/a'])


if __name__ == "__main__":
    unittest.main()
