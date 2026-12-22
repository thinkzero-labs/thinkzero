"""One explicit remote observation, joined locally. Never a review or release gate."""
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime

from ..core.fleet import State
from ..core.log import read_log
from ..daemon.autostart import resolve_repo_fleet
from ..daemon.paths import fleet_log_path
from .focus import _stage
from .inbox import _head

_URL = re.compile(r'https://github\.com/[\w-]+/[\w.-]+/pull/[1-9][0-9]*', re.ASCII)
_FIELDS = 'url,state,isDraft,headRefOid,mergeCommit,mergedAt,statusCheckRollup'


class Unavailable(Exception):
    """Safe, actionable errors; never forward gh diagnostics or response bodies."""


def observe(url):
    if not _URL.fullmatch(url) or '/./' in url or '/../' in url:
        raise Unavailable('expected https://github.com/OWNER/REPO/pull/NUMBER')
    try:
        result = subprocess.run(['gh', 'pr', 'view', url, '--json', _FIELDS],
                                stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=12,
                                env={**os.environ, 'GH_PROMPT_DISABLED': '1', 'GH_HOST': 'github.com'})
    except (OSError, subprocess.SubprocessError) as exc:
        raise Unavailable('GitHub unavailable. Check gh access and the PR URL; do not infer PR state.') from exc
    pr = json.loads(result.stdout)
    if pr['url'].lower() != url.lower() or pr['state'] not in ('OPEN', 'CLOSED', 'MERGED') or type(pr['isDraft']) is not bool:
        raise Unavailable('unexpected GitHub response')
    return pr


def _receipt(event, head, revision):
    # The folded task SHA may be from an earlier checkpoint, even another holder.
    body = event['body']
    status = 'cancelled' if event['kind'] == 'task.cancel' else body['status']
    sha = body.get('sha') if status == 'completed' else None
    pin = 'missing' if not sha else 'head' if sha == head else 'merge' if sha == revision else 'different'
    return dict(id=event['task'], status=status, by=event['agent'], seq=event['seq'],
                finish_sha=sha, pin=pin if status == 'completed' else None)


def describe(pr, state, events=()):
    merged = pr['state'] == 'MERGED'
    head = pr['headRefOid']
    pin = pr['mergeCommit']['oid'] if merged else head
    if not all(re.fullmatch('[0-9a-f]{40}', oid) for oid in (pin, head)):
        raise Unavailable('missing GitHub revision')
    checks = pr['statusCheckRollup'] or []
    passed = sum((c.get('conclusion') or c.get('state')) == 'SUCCESS' for c in checks)
    after = unknown = 0
    if merged:
        when = datetime.fromisoformat(pr['mergedAt'])
        for check in checks:
            # Status contexts and running checks need not have a completion timestamp.
            stamp = check.get('completedAt')
            if not stamp or stamp.startswith('0001-'):
                unknown += 1
            elif datetime.fromisoformat(stamp) > when:
                after += 1

    # An account isn't a person. Keep attributed reports separate from remote facts.
    reports = []
    tasks = []
    closed = []
    if state is not None:
        for c in state.claims.claims.values():
            if not c['active'] or c['board'] is not None:
                continue
            cited = pr['url'] in c['cites'] and pin in c['cites']
            if cited or c['key'] == 'review/' + head:
                text = _head(c['body'], 180)
                reports.append(dict(by=c['agent'], address=c['address'], key=c['key'], text=text,
                                    clipped=text.endswith('…') or isinstance(c['body'], dict)))
        mentions = re.compile(r'(?<![0-9a-f])(?:' + head + '|' + pin + r')(?![0-9a-f])', re.I)
        now = time.time()
        for tid in state.tasks.open_ids:
            t = state.tasks.tasks[tid]
            if isinstance(t['objective'], str) and mentions.search(t['objective']):
                # Focus annotates its working copy. This view never steers.
                item = t.copy()
                _, stage, hint = _stage(item, state, now)
                tasks.append(dict(id=tid, status=t['status'], target=t['agent'], holder=t['holder'],
                                  updated_seq=t['updated_seq'], stage=stage, hint=hint,
                                  reopened_seq=item.get('reopened_seq'),
                                  objective=_head(mentions.sub(lambda m: m[0][:8], t['objective']), 74)))
        for event in reversed(events):
            if event['kind'] not in ('task.end', 'task.cancel'):
                continue
            task = state.tasks.tasks[event['task']]
            if isinstance(task['objective'], str) and mentions.search(task['objective']):
                closed.append(_receipt(event, head, pin))

    if merged:
        step = 'Skip the merge. Check review and release separately.'
    elif pr['state'] == 'CLOSED':
        step = 'Closed without merge. Confirm intent before reopening.'
    elif pr['isDraft']:
        step = 'Draft. Confirm who will mark it ready.'
    else:
        step = 'Open. Check ownership and independent review before acting.'
    return dict(url=pr['url'], state=pr['state'], draft=pr['isDraft'], head=head, revision=pin,
                merged_at=pr['mergedAt'], checks=dict(success=passed, observed=len(checks), finished_after_merge=after, timing_unknown=unknown),
                fleet_seq=state.seq if state else None, reports=reports[::-1], open_tasks=tasks, closed_tasks=closed, next=step)


def render(view):
    status = 'DRAFT' if view['state'] == 'OPEN' and view['draft'] else view['state']
    lines = [f"{status} {view['url']} @ {view['revision']}"]
    checks = view['checks']
    if view['merged_at']:
        lines.append(f"Merge: {view['merged_at']}. GitHub account does not identify a person.")
        if checks['finished_after_merge']:
            # A rerun can finish later without ever having blocked this merge.
            lines.append(f"Current checks completed after merge: {checks['finished_after_merge']}.")
        elif checks['observed'] and not checks['timing_unknown']:
            lines.append('At merge: no later finishes observed.')
        if checks['timing_unknown']:
            lines.append(f"Completion timing unknown: {checks['timing_unknown']}.")
    else:
        lines.append('No merge has occurred.')
    lines.append(f"Now: {checks['success']}/{checks['observed']} observed checks successful." if checks['observed'] else 'checks: none observed')
    if view['fleet_seq'] is None:
        lines.append('fleet context unavailable; do not assume there is no outstanding work')
    elif not view['reports']:
        lines.append('No current report for this revision.')
    for r in view['reports']:
        source = 'Head review' if r['key'] == 'review/' + view['head'] else 'Current URL + revision'
        lines.append(f"{source} · reported by {r['by']}: {r['text']}")
        if r['clipped']:
            lines.append(f"  Full report: tz read {r['address']}")
    if view['open_tasks']:
        lines.append('PR actions do not transfer task responsibility.')
    for t in view['open_tasks']:
        if t['stage'] == 'LOST':
            status = f"LOST · {t['holder']} · {t['hint']}"
        elif t['reopened_seq']:
            status = f"held by {t['holder']} · {t['hint']}"
        elif t['holder']:
            status = f"accepted; held by {t['holder']}"
        elif t['status'] == 'ready':
            status = f"offered to {t['target'] or 'pool'}; no holder"
        else:
            status = t['status']
        lines.append(f"{t['id']} {t['objective']}: {status}")
    if view['closed_tasks']:
        lines.append('Task receipts, not approval:')
        for t in view['closed_tasks']:
            pin = f" · finish SHA: {t['pin']}" if t['pin'] else ''
            lines.append(f"{t['id']} {t['status']} by {t['by']}{pin}")
    if view['state'] == 'CLOSED':
        lines.append(view['next'])
    from ..ui.text import clean_controls

    return '\n'.join(clean_controls(line) for line in lines)


def run_pr(fleet, home, url, *, json_out=False):
    try:
        pr = observe(url)
        name, _ = resolve_repo_fleet(fleet=fleet)
        events, torn = read_log(fleet_log_path(name, home))
        intact = events and not torn and all(event['fleet'] == name for event in events)
        state = State.from_events(name, events) if intact else None
        view = describe(pr, state if state and not state.bad else None, events)
    except (Unavailable, OSError, ValueError, KeyError, AttributeError, TypeError) as exc:
        reason = str(exc) if isinstance(exc, Unavailable) else 'could not read PR or fleet evidence'
        print(f'tz world: {reason}', file=sys.stderr)
        return 2
    print(json.dumps(view, separators=(',', ':')) if json_out else render(view))
    return 0 if view['fleet_seq'] is not None else 1
