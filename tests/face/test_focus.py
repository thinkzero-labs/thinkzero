import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from tz import Fleet
from tz.cli import focus


class FocusTests(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.f = self.enterContext(Fleet('demo', home=self.home, captains=('lead',)))
        self.a, self.b, self.lead = [self.f.join(s) for s in ('a', 'b', 'lead')]
        self.f.spawn('other', agent='a')
        self.addr = self.f.spawn('check client', agent='a')
        self.offer = {'task': self.addr, 'if_seq': self.f.seq}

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
        self.lead.call('note', {'task': self.addr, 'text': 'do not repeat'})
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
        self.assertTrue(any('TAKEN' in r and 't2' in r for r in rows), rows)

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
