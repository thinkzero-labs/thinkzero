"""One operator loop. Reading a snapshot never joins a seat or marks mail read."""
from __future__ import annotations

import os
import sys
import time

from ..core.fleet import State
from ..core.log import read_log
from ..core.types import head_line, valid_name
from ..daemon.autostart import resolve_repo_fleet
from ..daemon.leases import rows_from_events
from ..daemon.paths import fleet_dir
from ..ui.top import _ts, age, build
from .agents import STALE_S
from .cards import cards_from
from .verbs import _ok, _rpc


def clean(value: object) -> str:
    return ''.join(c if c.isprintable() else ' ' for c in str(value))


def snapshot(name, home, every=False):
    events, torn = read_log(os.path.join(fleet_dir(name, home), 'log.jsonl'))
    if not events or torn:
        raise ValueError('missing or incomplete log; check tz doctor and refresh')
    state = State.from_events(name, events)
    now = time.time()
    snap = build(name, events, rows_from_events(name, events, now), now)
    tasks = {i: state.tasks.tasks[i].copy() for i in state.tasks.open_ids}
    rows = [f'ASK    {a} → {b}  {age(now - ts)}  {question}' for a, b, question, ts in snap.asks]
    for w in snap.work:
        if w.live and (every or w.overlaps):
            peers = ' + ' + ', '.join(w.overlaps) if w.overlaps else ''
            rows.append(f'HOLD   {w.seat}{peers}  {w.target}  {w.intent}')
    cards = cards_from(events)
    for t in sorted(tasks.values(), key=lambda t: t['status'] == 'running'):
        stage = {'ready': 'OFFER', 'running': 'TAKEN'}.get(t['status'], t['status'].upper())
        owner = t['holder'] or t['agent'] or 'pool'
        detail = ''
        if t['status'] == 'running' and (seat := state.seats.seats.get(t['seat'])):
            if seat['phase'] == 'gone':
                stage = 'LOST'
                t['gone_seq'] = state.tasks.gone_seq(t)
                detail = ('accepting session ended · verify work stopped before recovery' if t['gone_seq']
                          else 'accepting session ended · another session is open')
            elif (quiet := now - _ts(seat['last_t'], now)) > STALE_S:
                detail = f'idle in tz for {age(quiet)} · check with holder'
        card = cards.get(owner, {})
        context = ' · '.join(card[k] for k in ('harness', 'worktree', 'branch') if card.get(k))
        suffix = f' · {detail}' if detail else ''
        rows.append(f"{stage:7}{t['id']}  {owner}  {head_line(t['objective'])}{suffix}")
        if context:
            rows.append(f"       {t['id']}  {context}")
        if t['note'] or t['why'] or t['sha']:
            rows.append(f"       {t['id']}  {t['sha'] or ''} {head_line(t['note'] or t['why'] or '')}")
    if every:
        for who, ts in sorted(snap.heard.items(), key=lambda entry: -entry[1]):
            rows.append(f"SEEN   {who}  {age(now - ts)} ago  {cards.get(who, {}).get('plan', '')}")
    # A direct `tz finish` writes task.end, not a done/ claim. Keep the receipt
    # visible so a disappearing offer cannot be mistaken for success.
    for t in sorted((t for t in state.tasks.tasks.values() if t['id'] not in tasks),
                    key=lambda t: -t['updated_seq'])[:5]:
        receipt = t['result'] if t['status'] == 'completed' else t['why'] or t['note']
        rows.append(f"{t['status'].upper()}  {t['id']}  {head_line(t['objective'])} · {head_line(receipt)}")
    for who, text, _ in snap.done[:5]:
        rows.append(f'LANDED {who}  {text}')
    return [clean(row) for row in rows], tasks


def action(command, tasks):
    parts = command.split(maxsplit=2)
    if len(parts) == 3 and parts[0] == 'offer' and valid_name(parts[1]):
        return 'spawn', {'agent': parts[1], 'objective': parts[2]}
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
        print('An offer is not acceptance. Check the recipient name in tz agents --tree.')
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
            rows, tasks = snapshot(name, args.home, args.every)
        except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
            print('tz live --focus: snapshot unavailable:', clean(exc), file=sys.stderr)
            return 1
        print(clean(f'{name} / focus · {time.strftime("%H:%M:%S")} · {text or "all"}'))
        print('\n'.join(row for row in rows if text.casefold() in row.casefold()) or 'No matching items.')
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
