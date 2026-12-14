"""The human can change the world without making a fleet call."""
import io
import json
import subprocess
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tz import Fleet
from tz.__main__ import build_parser
from tz.cli import pr_context as ctx
from tz.core.log import Log
from tz.daemon.paths import fleet_log_path

URL = 'https://github.com/example/project/pull/19'
HEAD, MERGE = 'a' * 40, 'b' * 40


def merged():
    return dict(url=URL, state='MERGED', isDraft=False, headRefOid=HEAD, mergeCommit={'oid': MERGE},
                mergedAt='2026-12-12T08:13:12Z', statusCheckRollup=[
                    dict(conclusion='SUCCESS', completedAt='2026-12-12T08:13:00Z'),
                    dict(conclusion='SUCCESS', completedAt='2026-12-12T08:14:00Z')])


class WorldContext(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(fleet_log_path('demo', tmp.name))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.home = tmp.name
        self.pr = merged()
        self.log = Log(str(self.path))
        self.addCleanup(self.log.close)
        self.add('fleet.open', salt='salt', harness=None)

    def add(self, event, task=None, **body):
        self.log.append(self.log.make('demo', event, body, task=task, agent='helper'))

    def report(self, key, text, cites, **extra):
        self.add('claim', id=f'c{self.log.seq}', key=key, kind='evidence', body=text, cites=cites,
                 priority='low', **extra)

    def run_view(self, expected=0):
        args = build_parser().parse_args(['world', '--fleet', 'demo', '--home', self.home, '--pr', URL, '--json'])
        before = self.path.read_bytes()
        with patch('sys.stdout', new_callable=io.StringIO) as output, patch.object(ctx.subprocess, 'run') as gh:
            gh.return_value.stdout = json.dumps(self.pr)
            self.assertEqual(args.fn(args), expected)
            self.assertEqual(gh.call_args.args[0][:4], ['gh', 'pr', 'view', URL])
            self.assertNotIn('helper', str(gh.call_args.args))
        self.assertEqual(self.path.read_bytes(), before)
        self.assertFalse((self.path.parent / 'seen').exists())
        return json.loads(output.getvalue())

    def test_merge_and_acceptance_are_distinct_and_checks_can_finish_late(self):
        self.add('task.add', task='t1', id='t1', objective='Review ' + HEAD, agent='reader')
        self.add('task.add', task='t2', id='t2', objective='Review ' + HEAD + '1', agent='reader')
        self.add('task.add', task='t3', id='t3', objective='Review ' + HEAD[:8], agent='reader')
        view = self.run_view()
        self.assertEqual(view['checks'], dict(success=2, observed=2, finished_after_merge=1, timing_unknown=0))
        self.assertEqual([t['id'] for t in view['open_tasks']], ['t1'])
        self.assertIn('offered to reader; no holder', ctx.render(view))
        self.assertIn('PR actions do not transfer task responsibility.', ctx.render(view))
        self.assertIn('Current checks completed after merge: 1.', ctx.render(view))
        self.assertNotIn('required checks', ctx.render(view))
        self.assertIn(MERGE, ctx.render(view))
        self.assertNotIn('took over', ctx.render(view))
        self.add('task.take', task='t1', agent='reader')
        accepted = self.run_view()
        self.assertEqual(accepted['open_tasks'][0]['holder'], 'reader')
        self.assertIn('held by reader', ctx.render(accepted))
        self.add('task.end', task='t1', status='completed', result='done')
        self.assertEqual(self.run_view()['open_tasks'], [])

    def test_external_merge_does_not_transfer_work_or_revive_an_exited_reviewer(self):
        with Fleet('real', home=self.home) as fleet:
            reader = fleet.join('reader')
            address = fleet.spawn('Check ' + HEAD, agent='reader')
            reader.call('take')
            tip = fleet.seq
            self.assertEqual(ctx.describe(merged(), fleet.state)['open_tasks'][0]['stage'], 'TAKEN')
            self.assertEqual(fleet.seq, tip)
            fleet.gone(reader)
            exited = ctx.describe(merged(), fleet.state)
            self.assertEqual(exited['open_tasks'][0]['stage'], 'LOST')
            self.assertIn('verify work stopped', ctx.render(exited))
            fleet.join('reader')
            restarted = ctx.describe(merged(), fleet.state)
            self.assertIn('another session is open', ctx.render(restarted))
            self.assertNotIn('accepted; held by', ctx.render(restarted))
            task = fleet.state.tasks.tasks[address.split('/')[-1]]
            self.assertEqual(restarted['open_tasks'][0]['updated_seq'], task['updated_seq'])
            self.assertNotIn('gone_seq', task)

    def test_reopening_the_same_seat_is_not_a_new_progress_receipt(self):
        with Fleet('real', home=self.home) as fleet:
            reader = fleet.join('reader')
            fleet.spawn('Audit ' + HEAD, agent='reader')
            reader.call('take')
            reader.call('leave')
            reader.call('tasks')
            view = ctx.describe(merged(), fleet.state)
            task = view['open_tasks'][0]
            self.assertEqual(task['stage'], 'TAKEN')
            self.assertGreater(task['reopened_seq'], task['updated_seq'])
            self.assertIn('reopened', ctx.render(view))
            reader.call('note', {'text':'rechecked'})
            self.assertNotIn('reopened', ctx.render(ctx.describe(merged(), fleet.state)))

    def test_a_note_pin_is_not_a_finish_pin(self):
        for i, (pin, label) in enumerate(((None,'missing'), ('c'*40,'different'), (HEAD,'head'), (MERGE,'merge')), 1):
            tid = f't{i}'
            self.add('task.add', task=tid, id=tid, objective='Review ' + HEAD, agent='reader')
            self.add('task.take', task=tid, agent='reader')
            self.add('task.note', task=tid, text='checkpoint', sha=HEAD)
            self.add('task.end', task=tid, status='completed', result='done', sha=pin)
            view = self.run_view()
            receipt = view['closed_tasks'][0]
            self.assertEqual(receipt['id'], tid)
            self.assertEqual((receipt['by'], receipt['finish_sha'], receipt['pin']), ('helper', pin, label))
            self.assertIn('finish SHA: ' + label, ctx.render(view))
            self.assertIn('not approval', ctx.render(view))

    def test_report_requires_current_url_and_revision_and_remains_attributed(self):
        self.report('context/old', 'old tip', [URL, HEAD])
        self.report('context/other', 'other repo', [URL.replace('project', 'other'), MERGE])
        self.report('context/board', 'hidden', [URL, MERGE], board='private')
        self.report('context/current', 'superseded', [URL, MERGE])
        old = f'tz://demo/claim/c{self.log.seq - 1}'
        self.report('context/current', 'Human took over', [URL, MERGE], replaces=old)
        view = self.run_view()
        self.assertEqual([r['text'] for r in view['reports']], ['Human took over'])
        self.assertIn('reported by helper: Human took over', ctx.render(view))
        self.assertIn('release separately', view['next'])
        old = view['reports'][0]['address']
        self.report('context/current', None, [], replaces=old)
        self.assertEqual(self.run_view()['reports'], [])

    def test_an_exact_review_report_is_neither_authorization_nor_operator_identity(self):
        self.report('review/' + HEAD, 'BLOCK ' + HEAD + ' missed a rule', [])
        self.report('review/' + HEAD[:10], 'PASS wrong pin', [])
        self.report('review/' + MERGE, 'PASS wrong revision', [])
        view = self.run_view()
        self.assertEqual([r['key'] for r in view['reports']], ['review/' + HEAD])
        self.assertIn('reported by helper: BLOCK', ctx.render(view))
        self.assertIn('Head review', ctx.render(view))
        self.assertEqual(view['state'], 'MERGED')

    def test_check_timing_is_distinct_from_success_and_no_merge(self):
        self.pr['statusCheckRollup'] = [dict(conclusion='FAILURE', completedAt='2026-12-12T08:13:12Z')]
        text = ctx.render(self.run_view())
        self.assertIn('no later finishes observed', text)
        self.assertIn('0/1 observed checks successful', text)
        self.pr.update(state='OPEN', mergedAt=None, mergeCommit=None)
        text = ctx.render(self.run_view())
        self.assertNotIn('At merge:', text)
        self.assertIn('No merge has occurred', text)

    def test_no_finish_time_does_not_imply_the_check_finished_before_merge(self):
        self.pr['statusCheckRollup'] = [dict(state='SUCCESS'), dict(status='IN_PROGRESS'),
                                         dict(conclusion='SUCCESS', completedAt='0001-01-01T00:00:00Z')]
        view = self.run_view()
        self.assertEqual(view['checks']['timing_unknown'], 3)
        self.assertIn('timing unknown', ctx.render(view))
        self.pr['statusCheckRollup'] = []
        self.assertIn('none observed', ctx.render(self.run_view()))

    def test_clipped_report_points_to_the_original_before_acting(self):
        self.report('decision', 'do not infer ownership. ' * 20, [URL, MERGE])
        view = self.run_view()
        self.assertIn('tz read ' + view['reports'][0]['address'], ctx.render(view))

    def test_no_assumption_from_a_draft_or_closed_pr(self):
        self.pr.update(state='OPEN', mergedAt=None, mergeCommit=None, isDraft=True, statusCheckRollup=[])
        self.report('context/draft', 'still drafting', [URL, HEAD])
        draft = self.run_view()
        self.assertIn('DRAFT', ctx.render(draft))
        self.assertEqual(len(draft['reports']), 1)
        self.pr.update(headRefOid='c' * 40, state='CLOSED', isDraft=False)
        closed = self.run_view()
        self.assertEqual(closed['reports'], [])
        self.assertIn('without merge', closed['next'])

    def test_torn_log_still_shows_merge_but_never_partial_fleet_state(self):
        with self.path.open('ab') as out:
            out.write(b'{')
        view = self.run_view(1)
        self.assertIsNone(view['fleet_seq'])
        self.assertEqual(view['revision'], MERGE)
        self.assertIn('unavailable', ctx.render(view))

    def test_only_explicit_github_urls_and_no_fallback_on_failure(self):
        with patch.object(ctx.subprocess, 'run') as gh:
            for url in ['--help', '19', URL + '?x', URL.replace('github.com', 'github.com.invalid')]:
                with self.assertRaises(ctx.Unavailable):
                    ctx.observe(url)
            gh.assert_not_called()
            gh.return_value.stdout = json.dumps({**merged(), 'url': URL + '0'})
            with self.assertRaises(ctx.Unavailable):
                ctx.observe(URL)
            for failure in (FileNotFoundError(), subprocess.TimeoutExpired('gh', 12),
                            subprocess.CalledProcessError(1, 'gh', stderr=b'private diagnostic')):
                gh.side_effect = failure
                with patch('sys.stderr', new_callable=io.StringIO) as err:
                    self.assertEqual(ctx.run_pr('demo', self.home, URL), 2)
                    self.assertNotIn('private diagnostic', err.getvalue())
