"""One operator loop. Reading a snapshot never joins a seat or marks mail read."""
from __future__ import annotations

import os
import re
import sys
import time
from collections import defaultdict

from ..core.fleet import State
from ..core.log import read_log
from ..core.resources import _hits
from ..core.types import head_line, valid_name
from ..core.values import is_ref
from ..daemon.autostart import resolve_repo_fleet
from ..daemon.leases import lease_rows
from ..daemon.paths import fleet_dir
from ..ui.top import _ts, age, build
from .agents import STALE_S
from .cards import cards_from
from .verbs import _ok, _rpc


def clean(value: object) -> str:
    from ..ui.text import clean_controls

    return clean_controls(value)


def _holds(grants, now):
    """Use grant scopes for collisions, not checkout-specific display labels or old claim notes."""
    live = {}
    public = (g for g in grants.values() if g['board'] is None)
    for gid, row in lease_rows(public, now).items():
        if row['status'] == 'live':
            g = grants[gid]
            # lease_rows is in fence order: keep the latest intent for this path.
            live[g['holder'], g['space'], row.get('root'), g['scope']] = g
    holds = defaultdict(list)
    for (who, space, root, path), g in live.items():
        peers = sorted({other for other, repo, _, scope in live if other != who
                        and (not space or not repo or repo == space) and _hits(path, scope)})
        meta = g.get('meta') or {}
        repo = meta.get('repo') or root or ''
        label = os.path.basename(repo.removesuffix('/.git')) if isinstance(repo, str) else ''
        if root and label and os.path.basename(root) != label:
            label += '/' + os.path.basename(root)
        where = f'{label}:' if label and '://' not in path else ''
        overlap = f" · check with {', '.join(peers)}" if peers else ''
        intent = head_line(g['note'], 120) if g.get('note') else ''
        holds[who].append((bool(peers), f'HOLD   {who}  {where}{path}  {intent}{overlap}'.rstrip()))
    return holds


def _hold_rows(who, claims, every, matches):
    """Never hide collisions. Give a matching path priority within the preview."""
    ordinary = []
    for collision, line in claims:
        if collision:
            yield line
        else:
            ordinary.append(line)
    ordinary.sort(key=lambda line: not matches([line], (who,)))
    yield from ordinary if every else ordinary[:2]
    if not every and len(ordinary) > 2:
        yield f'       +{len(ordinary) - 2} holds · --all --filter seat={who}'


def _stage(t, state, now):
    """Decision priority, label and safe next step for an open task."""
    if t['status'] == 'ready':
        return 3, 'OFFER', f"recipient: take {t['id']} if ready"
    if t['status'] != 'running':
        return 1, t['status'].upper(), 'check upstream'
    seat = state.seats.seats.get(t['seat'])
    if seat and seat['phase'] == 'gone':
        t['gone_seq'] = state.tasks.gone_seq(t)
        if t['gone_seq']:
            return 0, 'LOST', 'session ended · verify work stopped and check claims before recovery'
        return 0, 'LOST', 'another session is open · check with holder'
    if seat and seat.get('reopened_seq', 0) > t['updated_seq']:
        t['reopened_seq'] = seat['reopened_seq']
        return 2, 'TAKEN', 'seat reopened since last task update · check with holder'
    if seat and (quiet := now - _ts(seat['last_t'], now)) > STALE_S:
        return 2, 'TAKEN', f'idle in tz for {age(quiet)} · check with holder'
    return 4, 'TAKEN', 'check with holder before passing'


def _task_rows(t, owner, stage, step, authors, context, detailed):
    tid = t['id']
    limit = 512 if detailed else 120
    full = []

    def preview(value):
        line = head_line(clean(value) if isinstance(value, str) else value, limit)
        if is_ref(value):
            full.append(value['$value'])
        elif line.endswith('...'):
            full.append(t['address'])
        return line

    def evidence(key):
        by = authors.get((tid, key))
        label = f'{key} by {by}' if by else key
        return f'{label}: {preview(t[key])}'

    receipt = {'completed': 'result', 'cancelled': 'why', 'failed': 'note'}.get(t['status'])
    header = f"{stage:7}  {tid}  {owner}  {preview(t['objective'])}"
    if receipt:
        header += f' · {evidence(receipt)}'
    rows = [f'{header} · {step}']
    if detailed and context:
        rows.append(f'       seat: {context}')
    for key in ('why', 'note'):
        if t[key] is not None and key != receipt and (detailed or not receipt):
            rows.append(f'       {evidence(key)}')
    if t['sha']:
        rows[0 if receipt else -1] += f" · last SHA {preview(t['sha'])}"
    if detailed:
        for key in ('reads', 'writes', 'artifacts'):
            if t[key]:
                rows.append(f"       {key}: {preview(', '.join(map(str, t[key])))}")
    for address in dict.fromkeys(full):
        rows.append(f'       full: tz read {address}')
    return rows


def snapshot(name, home, every=False, text=''):
    events, torn = read_log(os.path.join(fleet_dir(name, home), 'log.jsonl'))
    if not events or torn:
        raise ValueError('missing or incomplete log; check tz doctor and refresh')
    state = State.from_events(name, events)
    now = time.time()
    snap = build(name, events, {}, now)
    holds = _holds(state.resources.grants, now)
    cards = cards_from(events)
    authors = {}
    for ev in events:
        if ev['kind'] in ('task.note', 'task.end', 'task.cancel') and not ev['body'].get('footprint_only'):
            for field in ('text', 'note', 'result', 'reason'):
                if field in ev['body']:
                    key = {'text': 'note', 'reason': 'why'}.get(field, field)
                    authors[ev['task'], key] = ev['agent']

    query = text.casefold().strip()
    task_filter = query.startswith('task=') or re.fullmatch(r't[0-9]+', query)
    seat_filter = query.startswith('seat=')
    detailed = every or bool(query)

    def matches(lines, seats, tid=None):
        if task_filter:
            return tid == query.removeprefix('task=')
        if seat_filter:
            return any(query.removeprefix('seat=') == seat.casefold() for seat in seats)
        return not query or any(query in clean(line).casefold() for line in lines)

    rows, tasks = [], {}
    for a, b, question, ts in snap.asks:
        line = f'ASK    {a} → {b}  {age(now - ts)}  {question} · check with {b}'
        if matches([line], (a, b)):
            rows.append(line)

    # Filter complete decisions before limiting receipts or sharing seat context.
    decisions = []
    for tid in state.tasks.open_ids:
        t = state.tasks.tasks[tid].copy()
        decisions.append((*_stage(t, state, now), t))
    shown = set()
    for _, stage, step, t in sorted(decisions, key=lambda d: d[0]):
        owner = t['holder'] or t['agent'] or 'pool'
        card = cards.get(owner, {})
        context = ' · '.join(card[k] for k in ('harness', 'worktree', 'branch') if card.get(k))
        lines = _task_rows(t, owner, stage, step, authors, context, detailed)
        claims = holds.get(owner, []) if t['holder'] else []
        if not matches(lines + [line for _, line in claims], (owner,), t['id']):
            continue
        rows.extend(lines)
        tasks[t['id']] = t
        if claims and owner not in shown:
            shown.add(owner)
            rows.extend(_hold_rows(owner, claims, every, matches))
    for who, claims in holds.items():
        if who not in shown:
            visible = [(hit, line) for hit, line in claims if (detailed or hit) and matches([line], (who,))]
            rows.extend(_hold_rows(who, visible, every, matches))

    # A direct finish writes task.end, not done/. Filter *before* the recent-five cap.
    closed = (t for tid, t in state.tasks.tasks.items() if tid not in state.tasks.open_ids)
    receipts = 0
    for t in sorted(closed, key=lambda t: -t['updated_seq']):
        owner = t['holder'] or t['agent'] or 'pool'
        if (task_filter or seat_filter) and not matches([], (owner,), t['id']):
            continue
        step = 'review result' if t['status'] == 'completed' else 'review before retrying'
        lines = _task_rows(t, owner, t['status'].upper(), step, authors, '', detailed)
        if matches(lines, (owner,), t['id']):
            rows.extend(lines)
            receipts += 1
            if receipts == 5:
                break
    landed = [f'LANDED {who}  {value}' for who, value, _ in snap.done if matches([who, value], (who,))]
    rows.extend(landed[:5])
    if every:
        for who, ts in sorted(snap.heard.items(), key=lambda entry: -entry[1]):
            line = f"SEEN   {who}  {age(now - ts)} ago  {cards.get(who, {}).get('plan', '')}"
            if matches([line], (who,)):
                rows.append(line)
    return [clean(row) for row in rows], tasks


def action(command, tasks):
    parts = command.split(maxsplit=2)
    if len(parts) == 3 and parts[0] == 'offer' and valid_name(parts[1]):
        return 'spawn', {'agent': parts[1], 'objective': parts[2], 'named': True}
    if len(parts) >= 2 and (t := tasks.get(parts[1])):
        target = {'task': t['address'], 'if_seq': t['updated_seq']}
        if len(parts) == 2 and parts[0] == 'take' and t['status'] == 'ready':
            return 'take', target
        if len(parts) == 3 and valid_name(parts[2]):
            if parts[0] == 'recover' and t.get('gone_seq'):
                return 'handoff', dict(target, agent=parts[2], if_gone_seq=t['gone_seq'])
            if parts[0] == 'hand' and 'gone_seq' not in t and t['status'] in ('ready', 'running'):
                return 'handoff', dict(target, agent=parts[2])
    raise ValueError('Use offer NAME GOAL, take ID, hand ID NAME or recover ID NAME with an eligible task')


def confirm(name, home, command, tasks):
    verb, params = action(command, tasks)
    if verb != 'spawn':
        t = tasks[command.split()[1]]
        print(clean(f"{t['address']} @{t['updated_seq']} · {t['holder'] or t['agent'] or 'pool'} · {t['objective']}"))
        if 'if_gone_seq' in params:
            print(clean(f"Exit @{t['gone_seq']} · {t['sha'] or ''} {head_line(t['note'] or '')}"))
            print('Verify the old worker stopped. Check claims and side effects. Recovery only reoffers this task.')
        elif verb == 'handoff' and t['holder']:
            print('Stop editing first. Passing work does not transfer claims or stop a process.')
    if 'agent' in params:
        print('An offer is not acceptance. Check tz agents --tree. Only the named agent can accept.')
    print(clean(f'{name} · {command}'))
    if input('Confirm (yes / Enter cancels): ').strip() != 'yes':
        return
    result = _ok(_rpc(name, home, [(verb, params)])[0])
    if verb == 'take':
        print(clean(f"Accepted {result['address']} as {result['holder']}"))
    else:
        print(clean(f"Offered {result} to {params['agent']}. No process started. Check for TAKEN."))


def run(args):
    name = args.fleet or resolve_repo_fleet()[0]
    once = args.once or not (sys.stdin.isatty() and sys.stdout.isatty()) or os.getenv('TERM', '') in ('', 'dumb')
    text = args.filter
    while True:
        try:
            rows, tasks = snapshot(name, args.home, args.every, text)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print('tz live --focus: snapshot unavailable:', clean(exc), file=sys.stderr)
            return 1
        print(clean(f'{name} / focus · {time.strftime("%H:%M:%S")} · {text or "all"}'))
        print('\n'.join(rows) or 'No matching items.')
        if once:
            return 0
        try:
            print('offer NAME GOAL · take ID · hand ID NAME · recover ID NAME · /filter · / clear · Enter refresh · q quit')
            command = input('> ').strip()
            if command == 'q':
                return 0
            if command.startswith('/'):
                text = command[1:].strip()
            elif command:
                confirm(name, args.home, command, tasks)
        except (KeyboardInterrupt, EOFError):
            return 0
        except (OSError, RuntimeError, ValueError) as exc:
            print('Check the refreshed task before retrying:', clean(exc), file=sys.stderr)
