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
