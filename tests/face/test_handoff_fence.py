"""The default local role has steer. Worker commands must still respect handoff."""
import tempfile
import unittest

from tz import Fleet
from tz.cli import focus
from tz.daemon.autostart import _AUTO_OPTIONS


class WorkerFence(unittest.TestCase):
    def setUp(self):
        self.home = self.enterContext(tempfile.TemporaryDirectory())
        self.f = self.enterContext(Fleet('demo', home=self.home, **_AUTO_OPTIONS))
        self.op, self.ben, self.ada = [self.f.join(n, role='local') for n in ('op', 'ben', 'ada')]
        self.addr = self.f.spawn('client', agent='ben')
        self.t = self.f.state.tasks.tasks['t1']
        self.ben.call('take')
        self.ben.call('note', {'text': 'checkpoint', 'sha': 'abc'})

    def move(self, recover=False, recipient='ada'):
        if recover:
            self.f.gone(self.ben)  # ended without tz leave, which would put the task back
        _, tasks = focus.snapshot('demo', self.home)
        cmd = ('recover' if recover else 'hand') + ' t1 ' + recipient
        result = (self.op if recover else self.ben).call(*focus.action(cmd, tasks))
        self.assertEqual(result.get('ok'), self.addr, result)

    def late(self, recover):
        self.move(recover)
        if recover:
            self.ben = self.f.join('ben', role='local')  # a restart after recovery
        for accepted in (False, True):
            if accepted:
                self.assertEqual(self.ada.call('take')['ok']['note'], 'checkpoint')
            seq = self.t['updated_seq']
            for verb, field in [('note', 'text'), ('finish', 'result'), ('fail', 'note')]:
                self.assertIn('refused', self.ben.call(verb, {'task': self.addr, field: 'late'}))
            self.assertEqual(self.t['updated_seq'], seq)
        self.assertIn('ok', self.ada.call('finish', {'task': self.addr, 'result': 'tested'}))

    def test_recovery_fences_reopening_local_worker(self):
        self.late(True)

    def test_handoff_fences_local_worker(self):
        self.late(False)

    def test_steer_override_is_deliberate_and_revision_checked(self):
        self.assertIn('refused', self.op.call('finish', {'task': self.addr, 'result': 'accidental'}))
        params = dict(task=self.addr, if_seq=self.t['updated_seq'], text='verified')
        self.assertIn('ok', self.op.call('note', params))
        self.assertIn('refused', self.op.call('note', params))
        self.assertIn('refused', self.f.join('reader').call('note', dict(params, if_seq=self.t['updated_seq'])))

    def test_no_implicit_fallback_to_unrelated_task(self):
        addr = self.f.spawn('other', agent='ben')
        self.ben.call('take')
        self.assertIn('ok', self.ben.call('handoff', dict(task=addr, agent='ada', if_seq=self.f.state.tasks.tasks['t2']['updated_seq'])))
        self.assertIn('refused', self.ben.call('finish', {'result': 'late'}))
        self.assertEqual(self.t['status'], 'running')
        self.assertIn('ok', self.ben.call('finish', {'result': 'tested', 'task': self.addr}))

    def test_named_recovery_is_not_a_role_pool_even_after_replay(self):
        self.f.join('local', role='local')
        self.move(True, 'local')
        self.f.close()
        with Fleet('demo', home=self.home) as f:
            ben = f.join('ben', role='local')
            self.assertIsNone(ben.call('take')['ok'])
            self.assertIn('refused', ben.call('take', dict(task=self.addr, if_seq=self.t['updated_seq'])))
            self.assertEqual(f.join('local', role='local').call('take')['ok']['address'], self.addr)

    def test_named_offer_excludes_future_roles_but_regular_pools_still_work(self):
        self.assertIn('ok', self.op.call(*focus.action('offer qa Check API', {})))
        other = self.f.join('cal', role='qa')
        self.assertIsNone(other.call('take')['ok'])
        pool = self.f.spawn('pool', agent='qa')
        self.assertEqual(other.call('take')['ok']['address'], pool)
        self.assertEqual(self.f.join('qa').call('take')['ok']['objective'], 'Check API')

    def test_done_guard_refuses_selection_change(self):
        other = self.f.spawn('parallel', agent='ben')
        self.ben.call('take')
        for target in (self.addr, other):
            self.assertIn('refused', self.ben.call('finish', {'result': 'wrong', 'if_current': target}))
        self.ben.call('finish', {'result': 'tested', 'task': self.addr})
        self.assertIn('refused', self.ben.call('finish', {'result': 'late', 'if_current': self.addr}))
        self.assertIn('ok', self.ben.call('finish', {'result': 'correct', 'if_current': other}))

    def test_same_name_is_not_the_accepting_connection(self):
        self.move()
        self.ada.call('take')
        second = self.f.join('ada', role='local')
        self.assertIn('refused', second.call('finish', {'task': self.addr, 'result': 'stale'}))
        self.assertIn('ok', self.ada.call('finish', {'task': self.addr, 'result': 'tested'}))

    def test_footprint_keeps_evidence_and_author(self):
        self.move()
        self.ada.call('take')
        self.assertIn('ok', self.ada.call('note', dict(text='inspect', task=self.addr, writes=['client.py'], footprint_only=True)))
        self.assertEqual((self.t['note'], self.t['sha'], self.t['writes']), ('checkpoint', 'abc', ['client.py']))
        rows, _ = focus.snapshot('demo', self.home)
        self.assertIn('note by ben: checkpoint', '\n'.join(rows))
