"""`tz leave` and `tz close`: a seat closed on purpose, the asks it owed, and its return."""

from __future__ import annotations

import contextlib
import os
import tempfile
import unittest

from tz.cli.agents import pick, render, render_tree, seat_rows
from tz.core.fleet import Fleet, State
from tz.core.types import Refused
from tz.daemon.auth import make_invite
from tz.daemon.server import serve
from tz.mcp.stdio import run_join_relay
from tz.ui.top import Snap

from .test_face import RelayHarness


class SeatClose(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def test_leaving_returns_owed_asks_and_new_mail_waits_until_the_seat_is_back(self) -> None:
        with Fleet("close", home=self.tmp.name) as f:
            alice, bob = f.join("alice"), f.join("bob")
            ask = alice.call("send", {"to": "bob", "body": "which port?", "ask": True})["ok"]
            record = alice.call("publish", {"claim": {"kind": "question", "body": "which port?"}, "key": "ask/bob/alice-1"})["ok"]
            self.assertEqual(bob.call("leave", {"why": "task done"})["ok"], {"agent": "bob", "closed": "left: task done", "asks_returned": 1, "asks_cancelled": 0})
            mail = alice.call("recv", {})["ok"]
            self.assertEqual((mail["from"], mail["re"]), ("_tz", ask))
            self.assertIn("bob is closed (left: task done)", mail["body"])
            self.assertFalse(f.state.messages.open_asks.get("bob"))
            self.assertFalse(f.state.claims.claims[record.rsplit("/", 1)[1]]["active"])
            self.assertIn("agent bob is closed", alice.call("send", {"to": "bob", "body": "hello?", "wake": True})["refused"])  # a wake would restart a seat closed on purpose
            self.assertIn("ok", alice.call("send", {"to": "bob", "body": "hello?"}))  # plain mail waits
            late = alice.call("send", {"to": "bob", "body": "which port, still?", "ask": True})["ok"]
            self.assertEqual([m["address"] for m in f.state.messages.owed("bob")], [late])
            self.assertIn("ok", bob.call("agents", {}))  # its next call on the same connection opens it again
            self.assertEqual([m["body"] for m in bob.call("recv", {"all": True})["ok"]][-2:], ["hello?", "which port, still?"])
            self.assertEqual((f.state.seats.agents["bob"]["phase"], f.state.seats.agents["bob"]["closed"]), ("idle", None))
            self.assertIn("ok", alice.call("send", {"to": "bob", "body": "welcome back"}))
            f.gone(bob, "the daemon gave up on it")
            with self.assertRaisesRegex(Refused, "is gone"):  # not closed on purpose: stays gone
                bob.call("agents", {})
            f.leave("bob", "tidy")  # closing a connection that was already gone does not open it again
            with self.assertRaisesRegex(Refused, "is gone"):
                bob.call("agents", {})

    def test_leaving_cancels_the_asks_it_sent_and_returns_asks_on_tasks_it_holds(self) -> None:
        with Fleet("close", home=self.tmp.name, captains=("lead",)) as f:
            lead, alice, bob = f.join("lead"), f.join("alice"), f.join("bob")
            bob.call("send", {"to": "alice", "body": "which db?", "ask": True})
            mine = bob.call("publish", {"claim": {"kind": "question", "body": "which db?"}, "key": "ask/alice/bob-1"})["ok"]
            task = lead.call("spawn", {"objective": "ship it", "agent": "bob"})["ok"]
            bob.call("take", {})
            on_task = lead.call("send", {"to": task, "body": "status?", "ask": True})["ok"]
            self.assertEqual(len(f.state.messages.owed("alice")), 1)
            left = bob.call("leave", {})["ok"]
            self.assertEqual((left["asks_returned"], left["asks_cancelled"]), (1, 1))
            self.assertEqual((f.state.messages.owed("alice"), f.state.messages.owed("bob")), ([], []))
            self.assertFalse(f.state.claims.claims[mine.rsplit("/", 1)[1]]["active"])
            self.assertEqual(lead.call("recv", {})["ok"]["re"], on_task)

    def test_only_the_seat_itself_or_a_captain_closes_it(self) -> None:
        with Fleet("close", home=self.tmp.name, captains=("lead",)) as f:
            lead, alice = f.join("lead"), f.join("alice")
            f.join("bob")
            self.assertIn("steer right", alice.call("leave", {"agent": "bob"})["refused"])
            self.assertEqual(lead.call("leave", {"agent": "bob", "why": "session archived"})["ok"]["closed"], "closed by lead: session archived")
            self.assertIn("no agent named ghost", lead.call("leave", {"agent": "ghost"})["refused"])
            self.assertIn("no agent named (empty)", lead.call("leave", {"agent": ""})["refused"])  # an empty name is not "me"
            row = next(r for r in lead.call("agents", {"all": True})["ok"] if r["name"] == "bob")
            self.assertEqual((row["phase"], row["closed"]), ("gone", "closed by lead: session archived"))

    def test_a_reply_over_mcp_closes_only_the_ask_it_answers_and_close_clears_records_with_no_mail(self) -> None:
        with Fleet("close", home=self.tmp.name, captains=("lead",)) as f, serve(f, home=self.tmp.name):
            lead, alice, carol = f.join("lead"), f.join("alice"), f.join("carol")
            live = lambda addr: f.state.claims.claims[addr.rsplit("/", 1)[1]]["active"]

            def ask(body: str, n: int) -> tuple[str, str]:  # as tz ask does it: the mail, then a record that cites it
                mail = alice.call("send", {"to": "bob", "body": body, "ask": True})["ok"]
                return mail, alice.call("publish", {"claim": {"kind": "question", "body": body, "cites": [mail]}, "key": f"ask/bob/alice-{n}"})["ok"]

            (m1, r1), (m2, r2) = ask("which port?", 1), ask("which db?", 2)
            h = RelayHarness(run_join_relay, "close", home=self.tmp.name, profile="full")
            try:
                self.assertFalse(h.tool(1, "join", {"code": make_invite(os.path.join(self.tmp.name, "close"), "close", "bob")["code"]})[1])
                self.assertFalse(h.tool(2, "send", {"to": "alice", "body": "brb, lunch"})[1])  # the message layer counts it as the answer to the oldest ask
                self.assertEqual((live(r1), live(r2), [m["address"] for m in f.state.messages.owed("bob")]), (False, True, [m2]))
                self.assertFalse(h.tool(3, "send", {"to": "alice", "body": "postgres", "re": m2})[1])
                self.assertFalse(live(r2))
            finally:
                h.close()
            stale = carol.call("publish", {"claim": {"kind": "question", "body": "old"}, "key": "ask/bob/carol-1"})["ok"]  # a record with no mail behind it
            self.assertEqual(f.state.messages.owed("bob"), [])
            lead.call("leave", {"agent": "bob"})
            self.assertFalse(live(stale))  # nobody is left to answer it
        self.assertEqual(State.from_log("close", f.path), f.state)  # the closes are log events: replay gives the same state

    def test_withdrawing_own_direct_ask_recalls_only_its_unanswered_mail(self) -> None:
        with Fleet('recall', home=self.tmp.name) as f:
            alice, bob = f.join('alice'), f.join('bob')

            def ask(key: str, mail: str) -> None:
                alice.call('publish', {'key': key, 'claim': {'kind': 'question', 'body': 'review?', 'cites': [mail]}})['ok']

            def withdraw(key: str) -> None:
                alice.call('publish', {'key': key, 'claim': {'kind': 'question', 'body': None}})['ok']

            def owed() -> list[str]:
                return [m['address'] for m in f.state.messages.owed('bob')]

            key = 'ask/bob/alice-1'
            first, second = [alice.call('send', {'to': 'bob', 'body': 'review?', 'ask': True})['ok'] for _ in range(2)]
            ask(key, first)
            ask('ask/bob/alice-2', second)
            for other in ('ask/carol/alice-3', 'ask/bob/other-1', 'notes/bob/alice-1'):
                ask(other, second)
                withdraw(other)
            self.assertEqual(owed(), [first, second])
            withdraw(key)
            self.assertEqual(owed(), [second])
            self.assertEqual([m['address'] for m in bob.call('recv', {'all': True})['ok']], [second])
            third = alice.call('send', {'to': 'bob', 'body': 'review?', 'ask': True})['ok']
            ask(key, third)  # same key, new message
            bob.call('send', {'to': 'alice', 'body': 'yes'})['ok']
            self.assertEqual(owed(), [third])
            withdraw(key)
            self.assertEqual(owed(), [])
            self.assertFalse(f.state.messages.messages[second.rsplit('/', 1)[1]]['cancelled'])
        self.assertEqual(State.from_log('recall', f.path), f.state)

    def test_recall_skips_ambiguous_and_mismatched_citations(self) -> None:
        with Fleet('ambiguous', home=self.tmp.name) as f:
            a = f.join('alice')
            mail = a.call('send', {'to': 'bob', 'ask': True, 'body': 'A'})['ok']
            for n, body in enumerate(('A', 'A', 'B'), 1):
                a.call('publish', {'key': f'ask/bob/alice-{n}', 'claim': {'kind': 'question', 'body': body, 'cites': [mail]}})['ok']
            for n in (2, 1, 3):
                a.call('publish', {'key': f'ask/bob/alice-{n}', 'claim': {'kind': 'question', 'body': None}})['ok']
                self.assertEqual([q['address'] for q in f.state.messages.owed('bob')], [mail])

    def test_done_cannot_recall_a_replacement_after_find(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        with Fleet('stale', home=self.tmp.name) as f:
            a, b = f.join('alice'), f.join('bob')
            key = 'ask/bob/alice-1'

            def ask(body):
                mail = a.call('send', {'to': 'bob', 'ask': True, 'body': body})['ok']
                claim = {'kind': 'question', 'body': body, 'cites': [mail]}
                return mail, a.call('publish', {'key': key, 'claim': claim})['ok']

            _, old = ask('A')
            b.call('send', {'to': 'alice', 'body': 'answer'})['ok']
            new, _ = ask('B')
            row = {'key': key, 'address': old, 'agent': 'alice'}
            with (patch.object(verbs, 'auto_join', return_value='stale'), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_find', return_value=[row]),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls])):
                self.assertNotEqual(verbs.close_one('stale', None, key, out=io.StringIO()), 0)
            self.assertEqual([q['address'] for q in f.state.messages.owed('bob')], [new])

    def test_public_question_is_not_hidden_by_same_key_board_records(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        boards = {f'x{i}': ['alice', 'eve'] for i in range(23)}
        with Fleet('publicask', home=self.tmp.name, boards=boards) as f:
            a, eve = f.join('alice'), f.join('eve')
            f.join('bob')
            key = a.call('send', {'to': 'bob', 'ask': True, 'record_ask': True, 'body': 'A?'})['ok']['key']
            for board in boards:
                eve.call('publish', {'key': key, 'board': board, 'claim': {'kind': 'question', 'body': 'B?'}})['ok']
            with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls])):
                self.assertEqual(verbs.close_one(f.name, None, key, out=io.StringIO()), 0)
            self.assertFalse(f.state.messages.owed('bob'))
            self.assertEqual({r['board'] for r in f._asks()}, set(boards))

    def test_answered_ask_never_becomes_a_whole_task_summary(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        with Fleet('fallback', home=self.tmp.name) as f:
            a, b = f.join('alice'), f.join('bob')
            f.spawn('feature', agent='alice', key='feature/abc')
            a.call('take', {})['ok']
            key = a.call('send', {'to': 'bob', 'ask': True, 'record_ask': True, 'body': 'A?'})['ok']['key']
            f.spawn('other', agent='alice', key=key)
            b.call('send', {'to': 'alice', 'body': 'done'})['ok']
            with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls])):
                with patch.object(verbs, 'LeaseStore') as leases:
                    leases.return_value.reap.return_value = {}
                    leases.return_value.release.return_value = {'released': [key]}
                    out = io.StringIO()
                    result = verbs.close_one(f.name, self.tmp.name, key, strict_slash=False, out=out)
                    self.assertEqual(result, 2)  # None would fall through to whole-task completion.
                    self.assertIn('no open key or claim', out.getvalue())
                    leases.return_value.release.assert_not_called()
            self.assertEqual(f.state.tasks.tasks['t1']['status'], 'running')

    def test_quoted_question_never_dispatches_to_whole_done(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        with Fleet('quoted', home=self.tmp.name) as f:
            a = f.join('alice')
            f.spawn('feature', agent='alice', key='feature/abc')
            a.call('take', {})['ok']
            with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls]),
                  patch.object(verbs, 'LeaseStore', side_effect=AssertionError('unexpected lease access'))):
                for odd in ('\t', '\n', '\x1b', '\u2028', '\u202e'):  # a key is printed on its own line, left to right
                    self.assertFalse(a.call('publish', {'key': f'ask/lib{odd}gap.py/alice-9', 'claim': {'kind': 'question', 'body': 'check?'}}).get('ok'))
                for i, gap in enumerate((' ', '\u00a0')):
                    key = f'ask/lib-two{gap}words.py/alice-{i+1}'
                    a.call('publish', {'key': key, 'claim': {'kind': 'question', 'body': 'check?'}})['ok']
                    for tail, code in ((['other'], 0), ([], 2), (['withdraw request'], 2)):
                        words = [key, *tail]
                        self.assertEqual(verbs.run_done(f.name, self.tmp.name, ' '.join(words), words=words, out=io.StringIO()), code)
                    self.assertEqual(verbs.run_done(f.name, self.tmp.name, key, out=io.StringIO()), 2)
            self.assertFalse(f._asks())
            self.assertEqual(f.state.tasks.tasks['t1']['status'], 'running')

    def test_relay_question_summary_never_withdraws_a_shorter_key(self) -> None:
        from unittest.mock import patch
        from tz.cli import verbs
        from tz.mcp.stdio import day0_call

        with Fleet('relayquoted', home=self.tmp.name) as f:
            a = f.join('alice')
            short, full = 'ask/lib-two', 'ask/lib-two words.py/alice-1'
            for key in (short, full):
                a.call('publish', {'key': key, 'claim': {'kind': 'question', 'body': 'check?'}})['ok']
            # from the temp folder: done in the checkout running the suite would record its branch, an extra active key
            with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls]), contextlib.chdir(self.tmp.name)):
                for expected_error in (False, True):
                    reply = day0_call('done', {'summary': full}, f.name, self.tmp.name)
                    self.assertEqual(reply['isError'], expected_error)
                    active = [q['key'] for q in f.state.claims.claims.values() if q['active']]
                    self.assertEqual(active, [short])

    def test_explicit_ask_file_skips_literal_fact_on_both_doors(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs
        from tz.mcp.stdio import day0_call

        with Fleet('fileonly', home=self.tmp.name) as f:
            a = f.join('alice')
            with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls]),
                  patch.object(verbs, 'LeaseStore') as store):
                leases = store.return_value
                root = os.path.realpath(self.tmp.name)
                for key in ('./ask/a b', './ask/plain'):
                    record = {'root': root, 'seat': 'alice', 'paths': [key[2:]]}
                    leases.reap.return_value = {'leases': {'exact': record}}
                    a.call('publish', {'key': key, 'claim': {'kind': 'evidence', 'body': 'unrelated'}})['ok']
                    for mcp in (False, True):
                        leases.release.reset_mock()
                        leases.release.return_value = {'released': [key[2:]]}
                        if mcp:
                            with patch('os.getcwd', return_value=root):
                                reply = day0_call('done', {'summary': key, 'etag': 'v1'}, f.name, self.tmp.name)
                            self.assertFalse(reply['isError'], reply)
                        else:
                            self.assertEqual(verbs.run_done(f.name, self.tmp.name, key, words=[key], cwd=root, etag='v1', out=io.StringIO()), 0)
                        leases.release.assert_called_once()
                        self.assertEqual(leases.release.call_args.kwargs['etag'], 'v1')
                        self.assertTrue(a.call('find', {'key': key, 'active_public': True})['ok'])

    def test_mcp_done_keeps_a_summary_sent_with_an_etag(self) -> None:
        import subprocess
        from tz.daemon.lifecycle import stand_stop
        from tz.mcp.stdio import day0_call

        repo, home = os.path.join(self.tmp.name, 'repo'), os.path.join(self.tmp.name, 'st')
        subprocess.run(['git', 'init', '-q', repo], check=True)
        self.addCleanup(stand_stop, 'etagnote', home)
        with contextlib.chdir(repo):
            self.assertFalse(day0_call('claim', {'target': 'a.txt'}, 'etagnote', home)['isError'])
            reply = day0_call('done', {'summary': 'docs are written', 'etag': 'v1', 'produces': ['a.txt']}, 'etagnote', home)
        text = reply['content'][0]['text']
        self.assertFalse(reply['isError'], reply)
        self.assertTrue(text.startswith('note: left out etag and produces'), text)
        self.assertIn('ok put done/', text)

    def test_subdirectory_ask_file_never_matches_root_or_a_logged_alias(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        root = os.path.realpath(self.tmp.name)
        cwd = os.path.join(root, 'sub')
        os.mkdir(cwd)
        item = './ask/a b'
        paths = ['ask/a b', 'sub/ask/a b']
        with Fleet('exactfile', home=root) as f:
            a = f.join('alice')
            for path in paths:
                a.call('publish', {'key': 'claim/alice/' + path, 'claim': {'kind': 'evidence', 'body': 'working'}})['ok']
            with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls]),
                  patch.object(verbs, 'git_top', return_value=root), patch.object(verbs, 'LeaseStore') as store):
                leases = store.return_value
                leases.release.return_value = {'released': ['nested']}
                for count, expected in ((1, 2), (2, 0)):
                    leases.reap.return_value = {'leases': {p: {'seat': 'alice', 'root': root, 'paths': [p]} for p in paths[:count]}}
                    code = verbs.run_done(f.name, root, item, words=[item], cwd=cwd, etag='v1', out=io.StringIO())
                    self.assertEqual(code, expected)
                    if count == 1:
                        leases.release.assert_not_called()
                    self.assertEqual([q['key'] for q in f.state.claims.claims.values() if q['active']],
                                     ['claim/alice/' + p for p in (paths if count == 1 else paths[:1])])
                leases.release.assert_called_once_with('alice', [paths[1]], root=root, etag='v1', produces=None)

    def test_path_ask_requires_create_only_at_rpc_boundary(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        # Legacy daemons reject unknown RPC arguments but ignore unknown claim fields.
        with patch.object(verbs, '_rpc', return_value=[{'refused': 'unknown argument'}]) as rpc:
            code = verbs.run_put('demo', self.tmp.name, 'ask/topic', 'A?', create_only=True,
                                 kind='question', about=[], out=io.StringIO())
            self.assertEqual(code, 2)
            self.assertIs(rpc.call_args.args[2][0][1].get('create_only'), True)

    def test_task_key_cannot_mask_sender_recall(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        for task_first in (True, False):
            with self.subTest(task_first=task_first), Fleet(f'key{int(task_first)}', home=self.tmp.name) as f:
                a = f.join('alice')
                f.join('bob')
                key = 'ask/bob/alice-1'
                if task_first:
                    f.spawn('unrelated', agent='alice', key=key)
                record = a.call('send', {'to': 'bob', 'body': 'A?', 'ask': True, 'record_ask': True})['ok']
                if not task_first:
                    f.spawn('unrelated', agent='alice', key=key)
                self.assertEqual(record['key'], 'ask/bob/alice-2' if task_first else key)
                with (patch.object(verbs, 'auto_join', return_value=f.name), patch.object(verbs, '_held_agent', return_value='alice'),
                      patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls])):
                    self.assertEqual(verbs.close_one(f.name, None, record['key'], out=io.StringIO()), 0)
                self.assertFalse(f.state.messages.owed('bob'))
                self.assertFalse(f._asks())
                self.assertEqual([(t['key'], t['status']) for t in a.call('tasks', {})['ok']], [(key, 'ready')])
            self.assertEqual(State.from_log(f.name, f.path), f.state)

    def test_recorded_questions_do_not_answer_each_other_or_target_roles(self) -> None:
        with Fleet('reciprocal', home=self.tmp.name) as f:
            a, b = f.join('alice'), f.join('bob', role='ops')
            args = {'ask': True, 'record_ask': True, 'body': 'review?'}
            self.assertIn('refused', a.call('send', dict(args, to='ops')))
            self.assertFalse(f.state.messages.messages)
            a.call('send', dict(args, to='bob'))['ok']
            b.call('send', dict(args, to='alice'))['ok']
            self.assertEqual(len(f._asks()), 2)
            for seat in ('alice', 'bob'):
                self.assertEqual(len(f.state.messages.owed(seat)), 1)
        self.assertEqual(State.from_log('reciprocal', f.path), f.state)

    def test_path_ask_cannot_clobber_direct_record_and_notice_cannot_mask_it(self) -> None:
        import io
        from unittest.mock import patch
        from tz.cli import verbs

        with Fleet('collision', home=self.tmp.name) as f:
            a, b = f.join('alice'), f.join('ops-db')
            record = a.call('send', {'to': 'ops-db', 'body': 'direct?', 'ask': True, 'record_ask': True})['ok']
            key = record['key']
            b.call('send', {'to': 'alice', 'notice': True, 'key': key, 'body': 'status'})['ok']
            with (patch.object(verbs, 'auto_join', return_value='collision'), patch.object(verbs, '_held_agent', return_value='alice'),
                  patch.object(verbs, '_rpc', side_effect=lambda n, h, calls: [a.call(*c) for c in calls])):
                with patch.object(verbs, '_find', return_value=[]):  # stale allocation snapshot
                    self.assertNotEqual(verbs.run_ask('collision', self.tmp.name, 'ops/db', 'path?'), 0)
                self.assertEqual(f._asks()[0]['address'], record['claim'])
                self.assertEqual(verbs.close_one('collision', None, key, out=io.StringIO()), 0)
            self.assertFalse(f.state.messages.owed('ops-db'))
            self.assertFalse(f._asks())
        self.assertEqual(State.from_log('collision', f.path), f.state)

    def test_overlapping_asks_allocate_distinct_keys_even_after_reply(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        with Fleet('overlap', home=self.tmp.name) as f:
            a, b = f.join('alice'), f.join('bob')

            def ask(body):
                return a.call('send', {'to': 'bob', 'ask': True, 'record_ask': True, 'body': body})['ok']

            with ThreadPoolExecutor(2) as pool:
                first, second = pool.map(ask, ('A', 'B'))
            self.assertEqual({first['key'], second['key']}, {'ask/bob/alice-1', 'ask/bob/alice-2'})
            b.call('send', {'to': 'alice', 'body': 'answer'})['ok']
            self.assertEqual(ask('C')['key'], 'ask/bob/alice-3')
            self.assertEqual({m['address'] for m in f.state.messages.owed('bob')}, {q['cites'][0] for q in f._asks()})
        self.assertEqual(State.from_log('overlap', f.path), f.state)

    def test_cancelling_an_ask_over_mcp_closes_its_record(self) -> None:
        with Fleet("cancel", home=self.tmp.name) as f, serve(f, home=self.tmp.name):
            bob = f.join("bob")
            h = RelayHarness(run_join_relay, "cancel", home=self.tmp.name, profile="full")
            try:
                self.assertFalse(h.tool(1, "join", {"code": make_invite(os.path.join(self.tmp.name, "cancel"), "cancel", "alice")["code"]})[1])
                mail = h.tool(2, "send", {"to": "bob", "body": "which port?", "ask": True})[0]["ok"]
                rec = h.tool(3, "publish", {"claim": {"kind": "question", "body": "which port?", "cites": [mail]}, "key": "ask/bob/alice-1"})[0]["ok"]
                other = h.tool(4, "send", {"to": "bob", "body": "which db?", "ask": True})[0]["ok"]
                kept = h.tool(5, "publish", {"claim": {"kind": "question", "body": "which db?", "cites": [other]}, "key": "ask/bob/alice-2"})[0]["ok"]
                self.assertFalse(h.tool(6, "cancel", {"item": mail})[1])
            finally:
                h.close()
            live = lambda addr: f.state.claims.claims[addr.rsplit("/", 1)[1]]["active"]
            self.assertEqual((live(rec), live(kept), [m["address"] for m in f.state.messages.owed("bob")]), (False, True, [other]))  # no reply can come, so only its record closes
            bob.call("send", {"to": "alice", "body": "postgres"})
            self.assertEqual((live(rec), live(kept)), (False, False))
        self.assertEqual(State.from_log("cancel", f.path), f.state)

    def test_a_closed_seat_is_off_the_list_unless_it_holds_and_is_never_stale(self) -> None:
        snap = Snap(fleet="close", now=1000.0)
        snap.heard = {"bob": 100.0, "alice": 990.0, "carol": 100.0}
        core = [{"name": "bob", "inbox_unread": 3, "closed": "left"}, {"name": "alice", "inbox_unread": 0}, {"name": "carol", "holds": 1, "closed": "left"}]
        rows = seat_rows(snap, core, 1000.0)
        bob = next(r for r in rows if r["seat"] == "bob")
        self.assertEqual((bob["closed"], bob["stale"]), ("left", False))
        self.assertEqual([r["seat"] for r in pick(rows)], ["alice", "carol"])
        self.assertIn("+1 closed: tz agents --all", render(pick(rows), "close", 9, [bob]))
        self.assertIn("+1 closed: tz agents --tree --all", render_tree(pick(rows), "close", 9, 1, 1))
        self.assertIn("closed (left)", render(rows, "close", 9, []))

    def test_a_name_that_never_joined_is_marked_as_no_seat(self) -> None:
        snap = Snap(fleet="close", now=1000.0)
        snap.heard = {"alice": 990.0, "ghost": 100.0}  # ghost took a resource lock and never joined
        rows = seat_rows(snap, [{"name": "alice", "inbox_unread": 0}], 1000.0)
        self.assertEqual({r["seat"]: r["joined"] for r in rows}, {"alice": True, "ghost": False})
        out = render(rows, "close", 9, [])
        self.assertEqual([ln.endswith("no seat") for ln in out.splitlines() if ln.startswith(("alice", "ghost"))], [False, True])
        self.assertIn("nothing to close", out)
        self.assertIn("no seat", next(ln for ln in render_tree(rows, "close", 9, 0, 0).splitlines() if ln.lstrip().startswith("ghost")))


if __name__ == "__main__":
    unittest.main()
