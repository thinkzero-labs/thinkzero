import io
import tempfile
import time
import unittest
from argparse import Namespace
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stdout
from unittest.mock import patch

from tz import Fleet
from tz.cli import focus
from tz.core.types import Caller
from tz.daemon.leases import apply


class FocusTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.f = self.enterContext(Fleet('demo', home=self.home, captains=('lead',)))
        self.a, self.b, self.lead = [self.f.join(s) for s in ('a', 'b', 'lead')]
        self.f.spawn('other', agent='a')
        self.addr = self.f.spawn('check client', agent='a')
        self.offer = {'task': self.addr, 'if_seq': self.f.seq}

    def test_brief_shows_only_ready_offers_and_open_offers_until_taken(self):
        import json
        from tz.cli.verbs import run_brief

        def brief(agent, machine=False):
            out = io.StringIO()
            with patch.dict('os.environ', TZ_AGENT=agent), patch('tz.cli.cards.touch'):
                rc = run_brief('demo', self.home, json_out=machine, out=out)
            return rc, json.loads(out.getvalue()) if machine else out.getvalue()

        self.f.spawn('wait for review', needs=[self.addr], agent='b')
        self.f.spawn('pooled task')
        rc, data = brief('b', True)  # the pooled task has no seat: every seat is offered it. The blocked one is not ready
        self.assertEqual((rc, [t['id'] for t in data['offers']]), (0, ['t4']))
        rc, data = brief('a', True)
        self.assertEqual(rc, 0)
        self.assertEqual([t['id'] for t in data['offers']], ['t1', 't2', 't4'])
        self.a.call('take', self.offer)
        self.a.call('note', {'text': 'check new input'})
        t = self.f.state.tasks.tasks['t2']
        self.assertIn('ok', self.a.call('handoff', dict(self.offer, if_seq=t['updated_seq'], agent='b')))
        self.assertNotIn('t2', brief('a')[1])
        for _ in range(2):
            rc, text = brief('b')
            self.assertEqual(rc, 0)
            self.assertIn('offer t2', text)
            self.assertIn('check client', text)
            self.assertIn('tz live --focus', text)
            self.assertNotIn('t3', text)
        self.assertEqual(self.b.call('take')['ok']['address'], self.addr)
        self.assertNotIn('offer t2', brief('b')[1])  # taken: only the open pooled offer is left
        self.assertIn('ok', self.b.call('finish', {'task': self.addr, 'result': 'ok'}))
        self.assertIn('offer t3', brief('b')[1])

    def test_repeated_offers_leave_room_for_mail_and_new_evidence(self):
        import json
        from tz.cli.verbs import run_brief

        for _ in range(23):
            self.f.spawn('x' * 100, agent='b', named=True)
        self.f.publish(dict(kind='evidence', body='changed'), key='handback/profile')
        self.assertIn('ok', self.a.call('send', dict(to='b', body='check', ask=True)))
        with patch.dict('os.environ', TZ_AGENT='b'), patch('tz.cli.cards.touch'):
            out = io.StringIO()
            run_brief('demo', self.home, out=out)
            visible = out.getvalue()[:2000]  # Pi's default injection budget
            for text in ('unread ', 'handback/profile', 'offer t3', '20 more', 'tz take', 'tz live --focus'):
                self.assertIn(text, visible)
            data = io.StringIO()
            run_brief('demo', self.home, out=data, json_out=True)
            self.assertEqual(len(json.loads(data.getvalue())['offers']), 23)

    def screen(self, text='', every=False):
        args = Namespace(fleet='demo', home=self.home, once=True, filter=text, every=every)
        with redirect_stdout(io.StringIO()) as out, patch('tz.cli.focus._rpc') as call:
            self.assertEqual(focus.run(args), 0)
            call.assert_not_called()
        return out.getvalue().split('\n', 1)[1]

    def test_filter_keeps_lost_decision_and_latest_evidence_together(self):
        dev = self.f.join('night-dev')
        addr = self.f.spawn('check field', agent='night-dev')
        dev.call('take')
        dev.call('publish', {'key': 'seat/night-dev', 'claim': {'kind': 'evidence', 'body': 'branch: field-fix'}})
        dev.call('note', {'text': 'obsolete'})
        self.f.gone(dev)
        self.lead.call('note', {'task': addr, 'if_seq': self.f.state.tasks.tasks[addr.split('/')[-1]]['updated_seq'], 'text': 'new evidence\ndo not repeat', 'sha': 'abc123'})
        apply(self.f, {'op': 'acquire', 'seat': 'night-dev', 'paths': ['client.py'], 'intent': 'repair field'})
        for text in ('night-', 'seat=night-dev', 't3', 'task=t3', 'NEW EVIDENCE', 'field-fix'):
            with self.subTest(text=text):
                out = self.screen(text)
                for word in ('LOST', 't3', 'night-dev', 'check field', 'verify', 'abc123', 'do not repeat',
                             'field-fix', 'client.py', 'repair field'):
                    self.assertIn(word, out)
                self.assertNotIn('obsolete', out)
                self.assertNotIn('OFFER', out)
        self.assertTrue(self.screen().startswith('LOST'))
        self.f.join('night-dev')
        self.assertNotIn('recover', self.screen('t3'))

    def test_exact_task_and_seat_and_filtered_receipt_window(self):
        self.a.call('take')
        self.a.call('finish', {'result': 'tested', 'sha': 'def456'})
        for _ in range(9):
            self.f.spawn('unrelated', agent='b')
            self.b.call('take')
            self.b.call('finish', {'result': 'noise'})
        self.assertEqual(self.screen().count('COMPLETED'), 5)
        for text in ('t1', 'seat=a'):
            out = self.screen(text)
            self.assertIn('COMPLETED  t1', out)
            self.assertIn('result by a: tested', out)
            self.assertIn('def456', out)
            self.assertNotIn('noise', out)

    def test_grants_are_seat_context_not_task_or_claim_history(self):
        self.a.call('take')
        self.a.call('take')
        who = Caller('a')
        self.f.acquire_resource('expired.py', _caller=who, ttl_ms=1000, now_ms=int(time.time() * 1000) - 5000)
        old = self.f.acquire_resource('closed.py', _caller=who)['grant']
        self.f.release_resource(old['id'], _caller=who)
        for intent in ('superseded', 'new work'):
            self.f.acquire_resource('one.py', _caller=who, note=intent)
        for text, every in (('', False), ('t2', False), ('seat=a', True)):
            out = self.screen(text, every)
            self.assertEqual(out.count('one.py'), 1, out)
            self.assertIn('new work', out)
            for stale in ('expired.py', 'closed.py', 'superseded'):
                self.assertNotIn(stale, out)

    def test_overlaps_use_repo_not_display_label(self):
        def claim(seat, repo, root):
            apply(self.f, {'op': 'acquire', 'seat': seat, 'paths': ['a.py'], 'intent': 'fix',
                           'root': '/tmp/' + root, 'repo': '/tmp/' + repo + '/.git', 'labels': {'a.py': root + '/a.py'}})
        claim('a', 'red', 'wt1')
        claim('b', 'blue', 'wt2')
        self.assertNotIn('HOLD', self.screen())
        claim('lead', 'red', 'wt3')
        out = self.screen()
        self.assertEqual(out.count('a.py'), 2, out)
        self.assertIn('red', out)
        self.assertNotIn('blue', out)
        self.assertEqual(self.screen(every=True).count('a.py'), 3)

    def test_quiet_holder_with_new_note_is_not_recoverable(self):
        self.a.call('take', self.offer)
        self.a.call('note', {'text': 'old', 'sha': 'oldsha'})
        self.lead.call('note', {'task': self.addr, 'if_seq': self.f.state.tasks.tasks['t2']['updated_seq'], 'text': 'verify\x1b[2J\nfield', 'writes': ['client.py']})
        with patch('tz.cli.focus.time.time', return_value=4102444800):
            out = self.screen('t2')
            _, tasks = focus.snapshot('demo', self.home, text='t2')
        for word in ('idle in tz', 'check with holder', 'note by lead: verify', 'last SHA oldsha', 'writes: client.py'):
            self.assertIn(word, out)
        self.assertNotIn('\x1b', out)
        self.assertNotIn('recover', out)
        for command in ('recover t2 b', 'take t1'):
            with self.assertRaises(ValueError):
                focus.action(command, tasks)

    def test_bounded_holds_prioritize_matching_path_and_keep_conflict(self):
        self.a.call('take')
        paths = [f'file{i}.py' for i in range(8)]
        apply(self.f, {'op': 'acquire', 'seat': 'a', 'paths': paths, 'intent': 'rename'})
        apply(self.f, {'op': 'acquire', 'seat': 'b', 'paths': [paths[-1]], 'intent': 'lint'})
        out = self.screen('file6.py')
        self.assertIn('TAKEN', out)
        self.assertIn('file6.py', out)
        self.assertIn('file7.py', out)
        self.assertIn('check with b', out)
        self.assertEqual(out.count('HOLD'), 3)
        self.assertIn('+5 holds', out)
        self.assertEqual(self.screen('t1', every=True).count('HOLD'), 8)

    def test_block_reason_and_clipped_evidence_have_a_read_path(self):
        addr = self.f.spawn('dependent', agent='b', needs=[self.addr])
        self.lead.call('note', {'task': addr, 'if_seq': self.f.state.tasks.tasks[addr.split('/')[-1]]['updated_seq'], 'text': 'observe ' + 'x' * 1200})
        out = self.screen('seat=b')
        for word in ('BLOCKED', 'check upstream', 'waiting on upstream', 'observe', 'tz read ' + addr):
            self.assertIn(word, out)
        self.assertLess(len(out), 800)

    def test_text_search_does_not_change_when_a_seat_joins_and_leaves(self):
        self.a.call('take', self.offer)
        before = self.screen('client')
        self.assertIn('TAKEN', before)
        client = self.f.join('client')
        self.f.gone(client)
        self.assertEqual(self.screen('client'), before)
        self.assertIn('No matching items', self.screen('seat=client'))

    def test_stashed_evidence_links_directly_to_full_value(self):
        self.a.call('take', self.offer)
        self.a.call('note', {'text': 'large ' + 'x' * 36000})
        ref = self.f.state.tasks.tasks['t2']['note']['$value']
        out = self.screen('t2')
        self.assertIn('tz read ' + ref, out)
        self.assertLess(len(out), 800)

    def test_result_author_can_differ_from_holder(self):
        self.a.call('take', self.offer)
        self.lead.call('finish', {'task': self.addr, 'if_seq': self.f.state.tasks.tasks['t2']['updated_seq'], 'result': 'late'})
        out = self.screen('seat=a')
        self.assertIn('COMPLETED  t2  a', out)
        self.assertIn('result by lead: late', out)

    def test_take_against_redirect(self):
        with ThreadPoolExecutor(2) as pool:
            take = pool.submit(self.a.call, 'take', self.offer)
            hand = pool.submit(self.lead.call, 'handoff', dict(self.offer, agent='b'))
        self.assertEqual(sum('ok' in r.result() for r in (hand, take)), 1)
        self.assertIn('refused', self.lead.call('handoff', dict(self.offer, agent='b')))
        self.assertIsNone(self.f.tasks()[0]['holder'])

    def test_handoff_after_note_and_restart(self):
        self.assertIn('refused', self.b.call('take', self.offer))
        self.assertIn('refused', self.b.call('handoff', dict(self.offer, agent='b')))
        self.assertEqual(self.a.call('take', self.offer)['ok']['address'], self.addr)
        self.a.call('note', {'text': 'test failed', 'sha': 'abc'})
        t = self.f.state.tasks.tasks['t2']
        hand = dict(self.offer, if_seq=t['updated_seq'], agent='b')
        self.assertIn('refused', self.lead.call('handoff', hand))
        self.assertIn('ok', self.a.call('handoff', hand))
        self.assertIn('refused', self.a.call('finish', {'task': self.addr, 'result': 'late'}))
        self.f.close()
        with Fleet('demo', home=self.home) as reopened:
            self.assertIn('refused', reopened.join('lead').call('handoff', hand))
            task = reopened.join('b').call('take')['ok']
            self.assertEqual((task['address'], task['note'], task['sha']), (self.addr, 'test failed', 'abc'))

    def test_former_holder_cannot_finish_implicitly_with_steer(self):
        self.f.spawn('audit', agent='lead')
        self.lead.call('take')
        t = self.f.state.tasks.tasks['t3']
        hand = dict(task=t['address'], agent='b', if_seq=t['updated_seq'])
        self.assertIn('ok', self.lead.call('handoff', hand))
        self.assertIn('refused', self.lead.call('finish', {'result': 'late'}))
        self.assertEqual(t['status'], 'ready')

    def test_cancel_and_finish_invalidate_preview(self):
        self.f.cancel(self.addr)
        self.assertIn('refused', self.a.call('take', self.offer))
        self.assertIn('refused', self.lead.call('handoff', dict(self.offer, agent='b')))
        self.a.call('take')
        t = self.f.state.tasks.tasks['t1']
        request = dict(task=t['address'], agent='b', if_seq=t['updated_seq'])
        self.a.call('finish', {'result':'done'})
        self.assertIn('refused', self.a.call('handoff', request))
        rows, tasks = focus.snapshot('demo', self.home)
        self.assertEqual(tasks, {})
        self.assertTrue(any('COMPLETED  t1' in row and 'done' in row for row in rows))
        self.assertTrue(any('CANCELLED  t2' in row for row in rows))

    def lost(self):
        self.a.call('take', self.offer)
        self.a.call('note', {'text': 'verify branch', 'sha': 'abc'})
        self.f.gone(self.a)
        rows, tasks = focus.snapshot('demo', self.home)
        self.assertTrue(any('LOST' in r and 't2' in r for r in rows), rows)
        with self.assertRaises(ValueError):
            focus.action('hand t2 b', tasks)
        return focus.action('recover t2 b', tasks)

    def test_only_steer_recovers_and_recipient_must_take_after_restart(self):
        action = self.lost()
        self.assertIn('refused', self.b.call(*action))
        self.f.close()
        with Fleet('demo', home=self.home) as f:
            lead = f.join('lead')
            self.assertEqual(lead.call(*action)['ok'], self.addr)
            self.assertIn('refused', lead.call(*action))
            self.assertEqual(f.state.tasks.tasks['t2']['status'], 'ready')
            task = f.join('b').call('take')['ok']
            self.assertEqual((task['address'], task['note'], task['sha']), (self.addr, 'verify branch', 'abc'))

    def test_rejoin_then_exit_invalidates_old_recovery_even_with_same_name(self):
        action = self.lost()
        newer = self.f.join('a')
        self.assertIn('refused', self.lead.call(*action))
        rows, tasks = focus.snapshot('demo', self.home)
        self.assertTrue(any('LOST' in r and 'session' in r for r in rows), rows)
        with self.assertRaises(ValueError):
            focus.action('recover t2 b', tasks)
        self.f.gone(newer)
        self.assertIn('refused', self.lead.call(*action))
        _, tasks = focus.snapshot('demo', self.home)
        self.assertIn('ok', self.lead.call(*focus.action('recover t2 b', tasks)))

    def test_recovery_cannot_bypass_new_evidence_or_recipient_exit(self):
        action = self.lost()
        self.f.gone(self.b)
        self.assertIn('refused', self.lead.call(*action))
        self.f.join('b')
        self.lead.call('note', {'task': self.addr, 'if_seq': self.f.state.tasks.tasks['t2']['updated_seq'], 'text': 'do not repeat'})
        self.assertIn('refused', self.lead.call(*action))

    def test_leave_reopen_and_cancel_recovery(self):
        self.a.call('take', self.offer)
        self.assertIn('ok', self.a.call('leave'))
        _, tasks = focus.snapshot('demo', self.home)
        command = 'recover t2 b'
        with patch('builtins.print'), patch('builtins.input', return_value=''), patch('tz.cli.focus._rpc') as call:
            focus.confirm('demo', self.home, command, tasks)
            call.assert_not_called()
        self.assertIn('ok', self.a.call('tasks'))  # the original connection reopens
        self.assertIn('refused', self.lead.call(*focus.action(command, tasks)))
        rows, _ = focus.snapshot('demo', self.home)
        self.assertTrue(any('TAKEN' in r and 't2' in r and 'reopened' in r for r in rows), rows)
        self.assertIn('ok', self.a.call('note', {'task': self.addr, 'text': 'resumed the review'}))
        rows, _ = focus.snapshot('demo', self.home)
        self.assertFalse(any('reopened' in r for r in rows), rows)

    def test_concurrent_recoveries_produce_only_one_offer(self):
        verb, params = self.lost()
        self.f.join('c')
        with ThreadPoolExecutor(2) as pool:
            results = [pool.submit(self.lead.call, verb, dict(params, agent=name)) for name in ('b', 'c')]
        self.assertEqual(sum('ok' in r.result() for r in results), 1)
        self.assertIsNone(self.f.state.tasks.tasks['t2']['holder'])

    def test_idle_is_not_an_exit(self):
        self.a.call('take', self.offer)
        with patch('tz.cli.focus.time.time', return_value=4102444800):
            rows, tasks = focus.snapshot('demo', self.home)
        self.assertTrue(any('TAKEN' in r and 'idle' in r for r in rows), rows)
        with self.assertRaises(ValueError):
            focus.action('recover t2 b', tasks)
        params = dict(task=self.addr, agent='b', if_seq=tasks['t2']['updated_seq'], if_gone_seq=self.f.seq)
        self.assertIn('refused', self.lead.call('handoff', params))

    def test_snapshot_and_confirm(self):
        rows, tasks = focus.snapshot('demo', self.home)
        self.assertIn('check client', '\n'.join(rows))
        self.assertNotIn('\x1b', focus.clean('a\x1b[2J\nb'))
        self.assertEqual(focus.action('take t2', tasks)[1], self.offer)
        with patch('builtins.print'), patch('builtins.input', return_value='no'), patch('tz.cli.focus._rpc') as call:
            focus.confirm('demo', self.home, 'hand t2 b', tasks)
            call.assert_not_called()
        for bad in ('hand t2', 'take t3', 'offer', 'offer b', 'hand t2 #board', 'take t2 extra'):
            with self.assertRaises(ValueError):
                focus.action(bad, tasks)


class PublicFocusTests(unittest.TestCase):
    def test_restricted_claim_is_absent_even_from_collisions_and_filters(self):
        with tempfile.TemporaryDirectory() as home:
            with Fleet('demo', home=home, boards={'private': ['ada']}) as fl:
                fl.join('ada')
                fl.join('ben')
                fl.acquire_resource('docs/private', board='private', note='restricted intent', _caller=Caller('ada'))
                fl.acquire_resource('docs', note='public intent', _caller=Caller('ben'))
            for query in ('', 'restricted', 'seat=ada'):
                rows, _ = focus.snapshot('demo', home, every=True, text=query)
                screen = str(rows)
                if not query:
                    self.assertIn('public intent', screen)
                self.assertNotIn('check with ada', screen)
                self.assertNotIn('docs/private', screen)
                self.assertNotIn('restricted intent', screen)
