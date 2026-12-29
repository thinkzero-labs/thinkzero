'use strict';
// The home, Needs you, Agents and Activity, and the panel that shows what a choice sends. fleet.js reads the log (W), routes and renders.
// What needs you is decided in needs.py. A send goes from the person's seat, with no wake.
const BOARD = ['now', 'agents', 'activity', 'agent', 'home'], PAGES = ['home', 'now', 'agents', 'activity'], PATH = { home: '', now: 'needs' };   // PAGES: what the arrow keys go through
const KIND = { answer: 'Asked you', record: 'Asked you', thread: 'Stopped', turn: 'Your turn', handoff: 'Quiet', sync: 'Missed', yours: 'You hold it', mention: 'Names you', maybe: 'May need you', reply: 'Replied', dial: 'Autopilot', switch: 'Code freeze', auto: 'Answered without you' };
const LIFE = { active: 'Active', quiet: 'Quiet · unknown', closed: 'Closed', absent: 'Not here' };
const RANK = { active: 0, quiet: 1, closed: 2, absent: 3 };
// Agents have colors by harness, as the design system's agent tokens. Unknown harness: plain ink.
const tint = a => { const m = /claude|codex|cursor|grok|\bpi\b|shell/i.exec(a.harness || ''); return m ? 'var(--agent-' + m[0].toLowerCase() + ')' : null; };
const dur = s => s < 3600 ? Math.round(s / 60) + ' min' : Math.round(s / 360) / 10 + 'h';
const store = (k, v) => { try { return v === undefined ? localStorage.getItem(k) : localStorage.setItem(k, v); } catch { return null; } };
// The page reads and sends only with its key. The link that tz opens or prints has a code, which gets the key once. Both end with the page.
const CODE = /^#code=([\w-]+)$/.exec(location.hash)?.[1], SHUT = 'This page needs a new link. Run tz fleet in a terminal to get one. If it runs there already, stop it and start it again.';
if (CODE) history.replaceState(null, '', location.pathname);
window.addEventListener('hashchange', () => { if (location.hash.startsWith('#code=')) location.reload(); });
let ownKey = '', shutOut = false;   // ownKey is for a browser that keeps nothing. The kept one wins, since another tab may have a newer one
const entering = CODE ? fetch('/key', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Fleet-Action': 'key' }, body: JSON.stringify({ code: CODE }) })
  .then(r => r.ok ? r.json() : null).then(got => { if (got) store('tz.fleet.key', ownKey = got.key); }).catch(() => {}) : null;
const reach = async (path, o) => { await entering; return fetch(path, { ...o, headers: { ...o.headers, 'X-Fleet-Key': store('tz.fleet.key') || ownKey } }); };
let sel = null, held = null, lost = [], drawn = null, flying = [], queue = Promise.resolve(), offer = null, byHand = true, drafts = {}, got = [], undone = new Set(), seen = {}, mayHold = {}, all = store('tz-view-all') === '1', shown = false, back = null;   // shown: a sheet was opened on the chosen line. back: where the page was before it
// Beside the list there is room for the panel. Under this width it is a sheet over the page, and only what the person did opens it.
const small = matchMedia('(max-width:1199px)'), phone = matchMedia('(max-width:860px)');   // phone: the sidebar is a menu
small.addEventListener('change', () => { if (W && BOARD.includes(route.view)) draw(); });

// The Loom shows who is in play: active, quiet within the window, or holding files. The rest folds behind A.
const inPlay = a => atWork(a) || prompted(a) || a.files.length > 0 || (a.state === 'quiet' && W.time - a.acted < W.span_s);
const sorted = () => W.agents.map((a, i) => [a, i]).sort((p, q) => (RANK[p[0].state] ?? 9) - (RANK[q[0].state] ?? 9) || p[1] - q[1]).map(x => x[0]);
const lanes = () => all ? sorted() : sorted().filter(inPlay);
const atWork = a => a.state === 'active' || a.host?.state === 'working';   // tz host sees a long turn in which the agent writes nothing to the log
const began = (a, b) => a.began - b.began || a.seat.localeCompare(b.seat);   // in the order they started, so a line stays where it is while its agent works
const working = () => W.agents.filter(atWork).sort(began);
// A nudge to an agent is not a decision. It folds away, and only decisions are counted as needing the person.
const isNudge = r => r.kind === 'handoff' || r.kind === 'sync';
const decides = r => !isNudge(r) && !r.unclear;   // what an agent wrote without saying plainly what it needs is folded away, and not counted either
const gone = r => flying.some(c => c.state !== 'failed' && c.row.id === r.id);   // its answer is pressed, and waits or is on its way
const decisions = () => W.needs.filter(r => decides(r) && !gone(r));
// What tz host says of a session it keeps: only what adds to the log's own word. Nobody but the person can answer a prompt. Idle, closed and can't tell are in Details.
const prompted = a => a.host?.state === 'prompt', stuck = a => !!a.host?.stuck;
const satFor = a => a.host.sure && W.time - a.host.since >= 60 ? ' for ' + dur(W.time - a.host.since) : '';   // no time when nobody saw it begin
const hostSays = a => [prompted(a) ? h('p', { class: 'note', text: 'Waiting at a prompt in its terminal' + satFor(a) + '. Open it to answer.' }) : null, a.host?.note ? h('p', { class: 'note', text: 'Needs a look: ' + a.host.note }) : null];
const driven = a => a.drive && !prompted(a) && a.host?.state !== 'working' ? a.drive : '';   // tz host knows more than the log's guess
const waits = a => prompted(a) ? 'Waiting at a prompt' : decisions().some(r => r.seats.includes(a.seat)) ? 'Waits on you' : driven(a) ? 'Waiting for you to drive' : a.after?.length ? 'After ' + a.after[0][1] : a.apart.length ? 'Same file, other checkout' : a.state !== 'active' && atWork(a) ? 'Working' : '';   // one file, and tz settled who goes first. A page server from before this sends no after
const inFlight = () => W.tracker.filter(t => t.people.some(p => !p.acted));

// Handled rows the daemon wrote one per seat ("Closed ada: closed by _tz: quiet 1h ...") read as one line per reason.
function groups() {
  const m = new Map();
  for (const x of W.handled) {
    const g = /^(\w+) ([^\s:]+): (.+)$/.exec(x.what), why = g ? g[3].replace(/^closed by _?tz:\s*/i, '') : '';
    const key = g ? g[1] + '\n' + why + '\n' + x.who : '\n' + x.what + '\n' + x.who;
    let e = m.get(key);
    if (!e) m.set(key, e = { verb: g ? g[1] : '', why, what: x.what.replace(/: closed by _?tz:/i, ':'), who: x.who, at: x.at, names: [] });
    e.at = Math.max(e.at, x.at);
    if (g) e.names.push(g[2]);
  }
  return [...m.values()].sort((a, b) => b.at - a.at).map(e => e.names.length > 1 ?
    { ...e, title: e.verb + ' ' + e.names.length + ' seats: ' + e.why, sub: e.names.join(', ') } : { ...e, title: e.what, sub: '' });
}

const busyWith = a => a.files.length > 0 || a.task;
// The home is the coordinator's conversation with the state of the fleet over it, so its box is the coordinator's box and sends the same one way.
// Until the first agent joins it shows how to open one, and has no box.
const atHome = () => !!W && route.view === 'home' && !(W.start && !W.needs.length);
const here = () => route.view === 'agent' || atHome();   // one agent's own page: a conversation, with a box for that agent always open under it
const sheety = () => small.matches && !here();
const waitingOn = seat => [...W.needs.filter(r => !decides(r)), ...decisions()].filter(r => r.seats.includes(seat) && !gone(r));   // what matters most sits next to the box
// The dial says what agents may settle without the person. It sits on the coordinator's page, with what was settled under it.
const DIAL = { list: 'dial', id: 'dial' }, SWITCH = { list: 'switch', id: 'freeze' }, HUB = 'coordinator', LEVEL = { ask: 'Off', review: 'Review', autopilot: 'On' };
const hub = () => route.view === 'agent' && route.seat === HUB;
const dialOn = () => W.dial.level !== 'ask';
const dialSays = () => LEVEL[W.dial.level] + (W.dial.until ? ' until ' + when(W.dial.until) : '');
const awayShown = () => ui.open.away ? W.away : W.away.slice(0, 5);
// Its three levels always show, in the same places with the same keys, so 1 never means Review one minute and Ask me the next. How long autopilot runs is the step after, in the panel.
const STEPS = [['ask', 'Ask me'], ['review', 'Review'], ['autopilot', 'Autopilot']];
const levels = row => STEPS.map(([l]) => row.options.find(o => o.rule.level === l && !o.same) || row.options.find(o => o.rule.level === l)).filter(Boolean);   // none where this seat may not set it
const lasts = o => o.rule.hours ? o.rule.hours + ' hours' : 'No end';
// ---------- one selected line, moved with J and K. When it leaves, nothing is selected until the person chooses again
const order = () => atHome() ? [...W.freeze.may ? [SWITCH] : [], ...chat().shown.flatMap(e => e.need ? [keyOf(e.need)] : (e.to || []).filter(t => t.sent).map(t => ({ list: 'sent', id: t.sent.id }))), { list: 'agent', id: HUB }] : here() ? [...hub() ? [DIAL, ...awayShown().filter(a => a.row).map(a => keyOf(a.row))] : [], ...talked(route.seat).shown.filter(x => x.sent).map(x => ({ list: 'sent', id: x.sent.id })), ...waitingOn(route.seat).map(keyOf), { list: 'agent', id: route.seat }] :   // top to bottom, and the box is last
  route.view === 'agents' ? lanes().map(a => ({ list: 'agent', id: a.seat })) :
  route.view === 'activity' ? [...W.tracker.map(t => ({ list: 'sent', id: t.id })), ...(W.handled.length ? [{ list: 'handled', id: 'all' }] : [])] :
  [...[...decisions(), ...ui.open.nudges ? W.needs.filter(isNudge) : [], ...ui.open.unclear ? W.needs.filter(r => r.unclear) : []].map(keyOf), ...inFlight().map(t => ({ list: 'sent', id: t.id })),
    ...working().map(a => ({ list: 'agent', id: a.seat })), ...(W.handled.length ? [{ list: 'handled', id: 'all' }] : [])];
const keyOf = row => row.kind === 'agent' ? { list: 'agent', id: row.seats[0] } : row.kind === 'dial' ? DIAL : row.kind === 'switch' ? SWITCH : { list: row.kind === 'auto' ? 'auto' : 'need', id: row.kind === 'auto' ? row.refs[0] : row.id };
const rowOf = s => !s ? null : s.list === 'dial' ? W.dial.row : s.list === 'switch' ? W.freeze.row : s.list === 'auto' ? W.away.find(a => a.row?.refs[0] === s.id)?.row : s.list === 'need' ? W.needs.find(r => r.id === s.id) : s.list === 'agent' ? W.agents.find(a => a.seat === s.id)?.row : null;
const same = (a, b) => a && b && a.list === b.list && a.id === b.id;
const openable = r => r && (r.href || r.record);
const openRow = r => r.href ? go(r.href) : openRecord(r.record);
function settle(nav) {   // before each draw. A page opens on its first line
  if (nav && held?.state !== 'sending') { held = null; shown = false; sel = (order().some(x => same(x, ui.want)) ? ui.want : hub() && route.dial ? DIAL : here() ? order().at(-1) : order()[0]) || null; }
  else if (!order().some(x => same(x, sel)) && !(!here() && sel?.list === 'sent' && W.tracker.some(t => t.id === sel.id))) { sel = null; shown = false; }   // Agents has no sent lines, and U still works there
  if (nav) ui.want = null;   // the question a card in the sidebar was pressed for
  flying = flying.filter(c => !(c.state === 'sent' && (c.home ? !atHome() || landed(c) : c.to === c.seat ? real(c) || W.asked > c.landed : nav && c.seat !== (here() && route.seat))) && !(nav && c.kept && c.seat !== (here() && route.seat)));   // the log has it now, so its own line shows it
  if (here()) ready();
}
// An agent's page always has a box: a message to that agent, or an answer to the chosen question. A copy with words in it stays as it was locked.
// An agent's own row changes as it works, and its message box does not: same agent, same words. So that copy moves on to the new row.
const writeOf = row => row?.options.find(o => o.write);
// Nobody runs the coordinator now, and a driver on this computer starts one when a question waits for it. The server says so only when it saw that driver running,
// and then a message to the coordinator goes as a question, so its box is open.
// On the home nobody may be there to read a message without a tag. The box still opens, since a tag can send it to someone, and this row stands in for the coordinator's. It is never sent.
const NOBODY = { id: 'nobody', kind: 'agent', title: HUB, sub: '', seats: [HUB], refs: ['seat/' + HUB], files: [], options: [{ id: 'write', write: true, label: 'Write', messages: [{ to: { seat: HUB }, text: '' }] }] };
const unread = () => atHome() && !writeOf(W.agents.find(a => a.seat === HUB)?.row);
const asleep = seat => !!W.coordinator?.driver && seat === W.coordinator.seat;
function ready() {
  const mine = unread() ? NOBODY : W.agents.find(a => a.seat === route.seat)?.row, c = held, to = writeOf(mine);
  if (c && (c.state === 'sending' || c.row.kind !== 'agent' || c.row.seats[0] !== route.seat || c.o && !(c.state === 'open' && c.o.write))) return;
  if (c && to && c.o && (c.text || document.activeElement === box())) { c.row = mine; c.o = to; return; }
  if (c && !to && (c.text || !c.o)) return;
  const row = !c && sel?.list === 'need' && writeOf(rowOf(sel)) ? rowOf(sel) : mine, o = writeOf(row);
  held = o ? take(row, o) : { ...lock(row || { kind: 'agent', title: route.seat, seats: [route.seat], refs: ['seat/' + route.seat], options: [] }, null, route.seat + (mine ? ' has closed' : ' has not been here in the last day') + ', so it reads nothing sent from here.'), why: '' };
  held.unread = !!held.text;
}
function draw() {   // now, also over a text selection that render() would wait for
  if (String(getSelection()) && main.contains(getSelection().anchorNode)) getSelection().removeAllRanges();
  render();
}
function choose(s, open = true) {
  if (held?.state === 'sending') return wait();
  held = null; sel = s; shown ||= open && sheety(); draw();
  $('peek').scrollTop = 0;
  if (sheety() && shown) $('peek').focus({ preventScroll: true });
  if (here() && open && s.list === 'need' && held.row.id === s.id && !phone.matches) box().focus({ preventScroll: true });   // on a phone a tap may only be reading
}
function move(d) {
  const o = order(); if (!o.length) return;
  const i = o.findIndex(x => same(x, sel)), at = document.activeElement;
  choose(o[i < 0 ? 0 : Math.max(0, Math.min(o.length - 1, i + d))], false);
  const on = document.querySelector('li.on .line');
  on?.scrollIntoView({ block: 'nearest' });
  if (at && at !== document.body && at !== main && !(sheety() && shown)) on?.focus({ preventScroll: true });   // keep the focus and the selection on one line
}
function foldAgents() { all = !all; store('tz-view-all', all ? '1' : '0'); draw(); }

// ---------- the one way to send
// Picking a choice takes a copy of its row into `held`: who it goes to, its text and the person's words. The panel shows that copy
// and no refresh changes it. Only sendHeld() and undo() post, so what goes out is what the panel shows. The server refuses a row that changed.
//
//   state      Enter                         Escape              1-9 H S W Y      J K U              click
//   closed     write to the line, or open it close a sheet       hold a copy      move, take back    choose, or hold a copy
//   open       send. With no box, twice      close, words kept   -                -                  close, then as above
//   sending    -                             -                   -                -                  -
//   refused    go on to open, if it can      close, words kept   -                -                  close, then as above
//
// On an agent's own page a copy is always open. Closing one, or sending it, puts the message box for that agent back. See pageKey().
//
// An answer closes its question, so the server cannot take it back. Pressed, it waits WAIT seconds in this page as a copy that is `waiting`, with Undo, and
// then goes the one way every copy goes: release() hands it to carry(). Undo before that posts nothing: the words are back in their box.
//
// Refused: nothing is known to have gone out. The panel already shows the row as it is now, and that Enter sends nothing.
// Enter on a focused line, button or link does what that says instead. The Close button closes, and so does another page.
const flat = s => s.trim().replace(/\s+/g, ' ');   // it goes out as one line, so it shows as one
// Kept under each message it answers, so it is there when an asker joins or leaves. When two questions become one, both drafts show.
const typed = row => [...new Set(row.refs.map(r => drafts[r]).filter(Boolean))].join('\n');
const box = () => $('peek').querySelector('textarea');
const wait = () => toast('Still sending' + (held.who ? ' to ' + held.who : '') + '. That press did nothing.');
const ERR = { shut: SHUT, moved: 'It changed, so look again.', read: 'Already seen. Send a correction instead.', stands: 'An answer can’t be taken back. Send a correction instead.', empty: 'Write an answer first.', long: 'It is over 2,000 characters.', secret: 'It looks like a password or a key.', rights: 'Your seat may not set this on this fleet.', invalid: 'The server refused it.' };
const UNSURE = 'Not confirmed. Check Activity before trying again.';
const lock = (row, o, note) => ({ state: note ? 'refused' : 'open', row, o, note, why: ' Nobody is waiting for this now.', text: o?.write ? flat(typed(row)) : '', who: o ? o.messages.map(m => m.to.seat).join(' and ') : '' });
function take(row, o) {
  const old = o.record && !(row.refs[0] in drafts) && typed(row);   // typed for a handback or a question that was replaced since
  if (old) drafts[row.refs[0]] = old;
  return lock(row, o, old ? 'You wrote this before the ' + (row.kind === 'turn' ? 'handback' : 'question') + ' changed. Check that it still fits.' : '');
}
function hold(c) {
  held = c;
  if (c.o) sel = keyOf(c.row);
  draw(); $('peek').scrollTop = 0;
  if (!finding()) (box() || $('peek')).focus({ preventScroll: true });   // not on Send: Space would press it
  ($('sendBtn') || $('refused'))?.scrollIntoView({ block: 'nearest' });   // a long question can push it out of the panel
}
function pick(row, o) {
  if (held?.state === 'sending') return wait();
  if (o.same) return toast('It is set to that now. Nothing changed.');
  hold(take(row, o));
}
function close() {   // a sheet leaves, and the page is where it was, on the same line
  if (held?.state === 'sending') return wait();
  held = null; shown = false; if (here()) sel = order().at(-1); draw(); home();
}
const inView = e => { const r = e?.getBoundingClientRect(); return !!r && r.top >= $('bar').getBoundingClientRect().bottom && r.bottom <= (here() ? $('peek').getBoundingClientRect().top : innerHeight); };   // the bar at the top of a phone covers what is under it
function home(near = true) {   // the keys go to the chosen line. After a send that is the sent line, which may be far from here
  const at = document.activeElement, on = document.querySelector('li.on .line');
  if (!BOARD.includes(route.view) || at !== box() && /^(TEXTAREA|INPUT|SELECT)$/.test(at?.tagName)) return;   // the person went on to another page, or types elsewhere
  if (near && sheety() && on && !inView(on.querySelector('.title') || on)) on.scrollIntoView({ block: 'center' });   // the list grew above it meanwhile
  (on || main).focus({ preventScroll: true });
}
async function sendHeld() {
  if (offer) { offer = null; drawOffer(); }   // a press on Send that left the keys in the box: the line says who gets it before anything is said about the send
  const c = held, { row, o, text } = c;
  if (c.state === 'sending') return wait();
  if (c.state === 'refused') return o && hold(lock(row, o));
  if (o.write && !text) return box().focus();
  const went = o.write && row.refs.find(m => mayHold[m]);   // asked here, at the one place a send starts, so it holds for every way a box is opened and however often the page was left meanwhile
  if (went) { const who = mayHold[went]; for (const m of row.refs) delete mayHold[m]; c.unread = c.joined = false; box().focus(); return toast('The box may still hold what already went out to ' + who + '. Take those words out. Nothing was sent. Send it again if you mean it.'); }
  if (c.unread) { const says = c.unread === true ? 'This is a draft from before.' : c.unread; c.unread = c.joined = false; box().focus(); return toast(says + ' Nothing was sent. Send it again if you mean it.'); }   // it took the place of what was just sent, and that press may have been for that
  if (stale) return toast('Offline. Nothing was sent.');
  const page = row.seats[0], own = o.write && row.kind === 'agent' && o.messages.length, all = own ? whoGets(row, text) : null, w = here() ? all : null;
  const old = all?.part.length && all.kept.told !== text ? listed(all.part).flat().join('') + (all.part.length > 1 ? ' already have' : ' already has') + ' the words that came back. ' : '', had = all?.has.length ? listed(all.has).flat().join('') + (all.has.length > 1 ? ' already have' : ' already has') : '';
  const no = says => { box().focus(); toast(says); }, once = says => { if (old) all.kept.told = text; no(old + says); };   // once: said once for these words, with whatever else this Enter says
  if (all?.kept && !w && all.to.join() !== page) return no((had && had + ' this message. ') + (all.to.length ? 'It is for ' + listed(all.to).flat().join('') + '. Send it from ' + page + '’s own page. ' : '') + 'Nothing was sent.');   // a box on another page writes to its one agent, whatever tags came back into it
  if (w && stops(w)) return no('Nothing was sent. ' + stops(w));
  if (w && !w.to.length) { got = got.filter(g => g !== w.kept); c.line = seen[page] = whoGets(row, text).to.join(); sayWho(); return no(had + ' it. Nothing was sent. Send it again if you mean it.'); }   // said once. After that the same words are a new message
  if (w && w.to.join() !== c.line) { c.line = seen[page] = w.to.join(); if (w.none.length) c.plain = text; sayWho(); return once('Who gets this has changed: ' + (w.none.length ? noAgent(w.none) + ', and ' : '') + 'it now goes to ' + w.to.join(' and ') + '. Nothing was sent. Send it again if you mean it.'); }   // an agent came, left or already has it since the person typed. The line may have moved under them, so this Enter only says so
  if (w?.none.length && c.plain !== text) { c.plain = text; return once(noAgent(w.none) + '. Nothing was sent. Send it again to send those words to ' + w.to.join(' and ') + '.'); }
  if (old && (w || all.part.includes(page))) return once('Nothing was sent. Send it again if you mean it.');
  $('toast').hidden = true;   // it may still say that nothing was sent
  // From here on it goes. What was not confirmed and is pressed once more is looked for from where that one started, and only once.
  const to = own ? w ? w.to : [page] : [], same = x => x.text === text && (own ? x.row.kind === 'agent' && to.includes(whose(x)) : x.row.id === row.id && x.o.id === o.id), before = lost.filter(same);
  const from = s => { const l = before.filter(x => !own || whose(x) === s); return { since: Math.min(W.seq, ...l.map(x => x.since)), loose: l.length > 0 }; };
  lost = lost.filter(x => !same(x));
  Object.assign(c, from(page), { words: typed(row) });
  if (w && (w.to.length > 1 || w.to[0] !== page || w.kept)) {   // one locked copy for each agent the line over the box named
    const group = w.to.map(s => { const r = W.agents.find(a => a.seat === s)?.row, to = writeOf(r); return { ...(to ? lock(r, to) : lock(row, o)), text, ...from(s), from: row, to: s }; });
    for (const x of group) x.group = group;
    group.had = w.had; group.old = w.old; group.line = w.to; group.gid = w.has.length ? w.kept.gid : '';
    return fly(group[0], group);
  }
  if (closes(row, o) || here() && o.write && o.messages.length) return fly(c);
  c.state = 'sending';
  for (const b of $('peek').querySelectorAll('button')) b.disabled = true;
  if (box()) box().readOnly = true;
  if (letOut(o.messages.map(m => m.to.seat))) await queue;
  const r = await post('/needs', 'needs', { op: 'send', id: row.id, option: o.id, text });
  if (!r.ok && o.messages.length) lost.push(c);   // also when it was refused: another window may have sent the very same
  await refresh(true);
  if (r.ok) return sent(c, r);
  if (c.state === 'sent') return;   // found() saw it in the log
  const next = ['agent', 'dial', 'auto', 'switch'].includes(row.kind) ? rowOf(keyOf(row)) : W.needs.find(x => x.id === row.id) || W.needs.find(x => x.refs.some(m => row.refs.includes(m)) && (!here() || x.seats.includes(route.seat)));   // on an agent's page the words never move on to another agent's question
  const now = next?.options.find(x => x.id === o.id), note = r.error in ERR ? ((o.rule || o.set) && !c.who ? 'Not set' : 'Not sent') + (c.who ? ' to ' + c.who : '') + '. ' + ERR[r.error] : UNSURE;
  if (now && o.write) { const words = typed({ refs: [...row.refs, ...next.refs] }); for (const m of next.refs) drafts[m] = words; }   // one asker may have left with its part
  if (now?.same || row.kind === 'switch' && W.freeze.on === (o.id === 'on')) { held = null; draw(); return toast('It is set to that now.'); }   // somebody set the dial to this very thing meanwhile. Asking again would be refused again
  toast(note);
  if (here() && !row.seats.includes(route.seat)) { held = null; draw(); if (document.activeElement === box()) toEmpty(); return; }   // another agent's page is open by now. The words stay with their own line
  hold(lock(now ? next : row, now, note));
}
// A send with no reply may still have gone. `lost` keeps those until they are found or pressed again, and every read looks for them in the log: this row's messages, these words, later than the press.
// loose: an earlier press of the same words is one of those, so when this press does not go either, that one may still turn up.
const maybe = r => !(r.error in ERR) && r.error !== 'offline', whose = c => c.to || c.row.seats[0];
const ours = (c, m, p) => p.seat === m.to.seat && p.seq > c.since && p.body === m.text + (c.o.write ? c.text : '');
const there = c => W.tracker.find(t => t.id === c.row.id && c.o.messages.every(m => t.people.some(p => ours(c, m, p))));
function found() {
  for (const c of [...lost]) { const t = there(c); if (t) { lost = lost.filter(x => x !== c); sent(c, { sent: c.o.messages.map(m => t.people.find(p => ours(c, m, p)).mid), filed: c.o.record && t.filed }); } }
}
// Takes words that went out of a draft: only as whole lines, the way they were put back, never letters out of other words. at: where they stood, or -1.
function pull(refs, words) {
  const was = typed({ refs }), at = ('\n' + was + '\n').indexOf('\n' + words + '\n'), now = at < 0 ? was : (was.slice(0, at) + was.slice(at + words.length + 1)).replace(/\n$/, '');
  for (const m of refs) if (now) drafts[m] = now; else delete drafts[m];
  return { was, at };
}
function sent(c, r) {
  if (c.fly) return flown(c, r);
  const { row, o, text } = c, on = held && (held.row?.id === row.id || row.kind === 'agent' && o.write && held.row?.refs[0] === row.refs[0]) && (!held.o || held.o.id === o.id && held.text === text);   // still in the panel
  c.state = 'sent';
  if (flat(typed(row)) === text) { for (const m of row.refs) delete drafts[m]; if (row.kind === 'agent') letGo(row.seats[0], text); }
  else if (o.write && pull(row.refs, c.words).at >= 0 && !on && held?.state === 'open' && held.o?.write && held.row.refs.some(m => row.refs.includes(m)) && box()) { put(typed(held.row)); held.unread = 'The box changed. What went out was taken from it.'; held.joined = true; }   // other words had come back in front of these
  if (row.kind === 'agent' && o.write) gotToo(text, row.seats[0], r.sent[0]);
  if (on) { held = null; shown = false; sel = r.sent.length ? { list: 'sent', id: row.id } : row.kind === 'dial' || row.kind === 'switch' ? keyOf(row) : null; draw(); if (sheety()) home(false); if (here() && !finding() && !document.activeElement?.closest?.('div.line')) toEmpty(); if (here() && row.seats.includes(route.seat) && row.kind !== 'switch') { held.unread = !!held.text; scrollTo(0, bottom()); } } else render();
  toast(o.done || o.record || o.messages[0]?.re ? went(c, r) : !r.sent.length ? 'Set aside here. The fleet is unchanged.' :
    on ? 'Sent to ' + c.who + (here() ? W.tracker.some(t => t.id === row.id && t.people.some(p => p.seat === route.seat)) ? '. Undo takes it back until they see it.' : '. On Activity, U takes it back until they see it.' : '. U takes it back until they see it.') : 'Your message to ' + c.who + ' did go out.');
}
const went = ({ o, who }, r) => o.done ? o.done + (r.filed === false ? '. It could not be filed.' : o.record ? '.' : '') : 'Answered ' + who + (r.filed ? ' and filed it.' : r.filed === false ? ', but it could not be filed. Other agents may ask again.' : '.');
// ---------- @ tags in an agent's own box
// A tag is @name at the start of a word: not inside an address or a path. The open agents it names get the message, each the same words as its own locked copy, and the page's
// own agent gets it only when it is named too. A name of no agent is never a recipient: the line over the box says so before the press, and the
// first press only says so again. The name of an agent that has closed, or of a program that starts agents, stops the send: that seat was meant, and it
// reads nothing sent from here. So do more than eight names, since one slip should not write to the whole fleet.
const TAGMOST = 8, program = seat => /^watch$|-driver$/.test(seat);   // watch is the seat of the relay behind tz watch: it sends alerts and reads nothing
const taggable = () => W.agents.filter(a => !program(a.seat) && a.seat !== W.human);   // not the seat of a program, and not the person
const TAG = '(?:^|[^\\p{L}\\p{N}_@./\\\\\\-=])@', TAGS = new RegExp(TAG + '([\\w.\\-]*\\w)(?![\\p{L}\\p{N}_@/\\\\]|[.\\-]+[\\p{L}\\p{N}_])', 'gu'), TAGGING = new RegExp(TAG + '([\\w.\\-]*)$', 'u');
const tagsIn = text => [...new Set([...text.matchAll(TAGS)].map(m => m[1].toLowerCase()))];
function whoGets(row, text) {
  const page = row.seats[0], by = n => taggable().find(a => a.seat.toLowerCase() === n), names = tagsIn(text);
  const named = names.filter(n => writeOf(by(n)?.row)).map(n => by(n).seat), shut = names.filter(n => by(n) && !writeOf(by(n).row)).map(n => by(n).seat), prog = W.agents.map(a => a.seat).filter(x => program(x) && (names.includes(x.toLowerCase()) || !named.length && x === page));
  // What came back after part of it went. got keeps each such message with who has it: had for these very words, wherever they stand now, and old for the ones that this page's box held before the person changed them.
  const same = got.find(g => g.text === flat(text)), g = same || got.findLast(g => g.page === page && !g.left); if (same) Object.assign(same, { page, left: false });
  const had = same ? same.had : {}, has = Object.keys(had), old = !g ? {} : same ? g.old : { ...g.old, ...g.had };
  const nobody = !named.length && unread(), all = named.length ? named : nobody ? [] : [page], part = Object.keys(old).filter(s => all.includes(s) && !has.includes(s));   // the words were changed since, so it is a new message to all it names, and the line says who had the ones before
  return { kept: g, had, to: all.filter(s => !has.includes(s)), part, old, nobody, only: named.length && !named.includes(page) && !unread() ? page : '', shut, prog, own: prog.includes(page) && !names.includes(page.toLowerCase()), many: named.length > TAGMOST, none: names.filter(n => !by(n) && !prog.some(x => x.toLowerCase() === n)), has };
}
const noAgent = names => names.map(n => '@' + n).join(' and ') + (names.length > 1 ? ' are no agents here' : ' is no agent here');
const stops = w => w.shut.length ? w.shut.join(' and ') + (w.shut.length > 1 ? ' have closed and read' : ' has closed and reads') + ' nothing sent from here. Take the tag out to send.' :   // why nothing can go as the tags stand
  w.prog.length ? w.prog.join(' and ') + (w.prog.length > 1 ? ' are programs and read' : ' is a program and reads') + ' no messages.' + (w.own ? '' : ' Take the tag out to send.') : w.many ? 'A message goes to ' + TAGMOST + ' agents at most. Take some tags out to send.' : w.nobody ? 'No coordinator is running. Type @ and an agent’s name to send.' : '';
const listed = (l, f = x => x) => l.map((x, i) => [i ? i === l.length - 1 ? ' and ' : ', ' : '', f(x)]);
function goesTo(row, text) {   // what the line over the box says. Only who gets it is in bold
  const w = whoGets(row, text), s = l => l.length > 1, at = l => l.map(n => '@' + n);
  if (offer) { const rest = tagsIn(text.slice(0, offer.from) + text.slice(offer.end)); w.none = w.none.filter(n => rest.includes(n)); }   // the name being typed, while the list under the line offers agents for it
  if (stops(w)) return [stops(w)];
  return [w.to.length ? ['Goes to ', listed(w.to, x => h('b', { text: x })), w.only ? ' only, not to ' + w.only : '', h('span', { text: ', as one line', hidden: !/\n/.test(text.trim()) }), '. '] : null,
    w.has.length ? [listed(w.has), s(w.has) ? ' already have it. ' : ' already has it. '] : null,
    w.part.length ? [listed(w.part), s(w.part) ? ' already have' : ' already has', ' the words that came back. '] : null,
    w.none.length ? [listed(at(w.none)), s(w.none) ? ' are no agents here, so they go' : ' is no agent here, so it goes', ' as plain words. '] : null,
    w.to.length === 1 ? reads(w.to[0]) : w.to.filter(asleep).map(x => x + ' is not running, and this message starts it.')];
}
// Draws that line as the tags stand now: as the person types, and on each read, since agents come and go. held.line is who it named when the
// person last typed or was told, and sendHeld() sends to nobody else.
const lineFor = (row, text) => { const page = row.seats[0], now = whoGets(row, text).to.join(); return text ? seen[page] ??= now : now; };   // seen[page] stays with the words when the box is closed and opened again
// The box of that page was sent or emptied. Who has a message that came back is kept for the case that the same words come back, as after a cut and a paste, until that very message went and no other box holds its words. Other words are a new message.
const letGo = (page, text) => { if (!Object.values(drafts).some(d => flat(d) === text)) got = got.filter(g => g.text !== text); for (const g of got) if (g.page === page) g.left = true; delete seen[page]; };
// The same words may still stand in another agent's box. Who got them since is on that record too, wherever the rest was sent from.
const gotToo = (text, seat, mid) => { const g = got.find(g => g.text === text); if (g && mid && !(seat in g.had)) { g.had[seat] = mid; delete g.told; } };
function sayWho() {
  const g = $('peek').querySelector('.goes'), b = box(), { row, o } = held || {};
  if (!g || !b || row?.kind !== 'agent' || !o?.write || !here()) return;
  const now = kids(goesTo(row, b.value)), sig = now.map(n => n.textContent ?? n).join('') + /\n/.test(b.value.trim());
  if (g.sig !== sig) { g.sig = sig; g.replaceChildren(...now); }
}
const kids = x => [x].flat(Infinity).filter(y => y != null && y !== false && y !== '');
// The agents offered while a tag is typed: those whose name, tool or model holds what is typed so far. A name that starts with it comes first, then who is at work, then who acted last. An agent whose connection ended comes last.
function offerFor(b, typing) {   // a name that stands there in full is offered only while it is typed at the end, and no other name for an agent that has closed
  const end = b.selectionStart ?? b.value.length, upto = b.value.slice(0, end), behind = /^[\w.\-]*/.exec(b.value.slice(end))[0], m = held?.row?.kind === 'agent' && held.o?.write && here() ? TAGGING.exec(upto) : null, part = m?.[1].toLowerCase();
  const by = m && taggable().find(a => a.seat.toLowerCase() === (part + behind).replace(/[.\-]+$/, '').toLowerCase()), whole = by && !(typing && end === b.value.length && writeOf(by.row));
  const list = m && !whole ? taggable().filter(a => writeOf(a.row) && (a.seat + ' ' + a.kind).toLowerCase().includes(part)).sort((x, y) => (part && begins(y, part) - begins(x, part)) || x.ended - y.ended || atWork(y) - atWork(x) || y.acted - x.acted || x.seat.localeCompare(y.seat)).slice(0, 6).map(a => a.seat) : [];
  offer = list.length ? { from: upto.length - part.length, end, list, at: 0, box: held.row.refs[0] } : null;
  drawOffer();
}
const begins = (a, part) => a.seat.toLowerCase().startsWith(part);
const offered = () => offer ? offer.list.map((s, i) => h('li', { id: 'tag' + i, role: 'option', 'aria-selected': String(i === offer.at), class: i === offer.at ? 'at' : null, onmousedown: e => e.preventDefault(), onclick: () => pickTag(i) }, offeredAs(s))) : [];
const offeredAs = s => { const a = W.agents.find(x => x.seat === s) || {}; return [a.kind ? h('b', { text: a.kind }) : null, ' ', h('span', { text: '@' + s }), ' ', h('small', { text: a.ended ? 'disconnected' : atWork(a) ? 'working' : a.acted ? ago(a.acted) : '' })]; };
function drawOffer() {
  const ul = $('tags'), b = box();
  if (!ul || !b) return;
  sayWho();
  ul.hidden = !offer; ul.replaceChildren(...offered());
  if (offer) b.setAttribute('aria-activedescendant', 'tag' + offer.at); else b.removeAttribute('aria-activedescendant');
}
function pickTag(i) {   // the name takes the place of what stands after the @, also behind the caret when that is the rest of this name. The word after it stays
  const b = box(), end = offer.end, name = offer.list[i], part = b.value.slice(offer.from, end), tail = /^(?:[\w.\-]*\w)?/.exec(b.value.slice(end))[0], low = name.toLowerCase(), more = (part + tail).toLowerCase();
  const rest = b.value.slice(end + ((part ? low.includes(more) : tail.length > 2 && low.startsWith(more)) ? tail.length : 0)), head = b.value.slice(0, offer.from) + name + ' ';
  b.value = head + rest.replace(/^[^\S\n]/, ''); b.setSelectionRange(head.length, head.length);   // behind the space, so the list stays closed and the next Enter sends
  changed(b, true); b.focus({ preventScroll: true });
}
// ---------- a message from an agent's page shows at once
// What is written on an agent's page goes into its conversation at the press, marked as on its way, and the box is empty for the next one.
// Each is still one locked copy, posted by carry() and by nothing else, one after the other in the order they were pressed. Only its own line
// changes when tz answers. When one does not go, what was pressed after it for the same agent is not sent either, and the words of all of
// them are back in the box, before anything typed since.
const real = c => !!there(c) || [...W.tracker.flatMap(t => t.people), ...W.talk[c.to] || []].some(p => c.mids?.includes(p.mid));   // the log, as read, shows it
const said = c => c.state === 'failed' ? c.note : c.state === 'waiting' ? 'Goes to ' + c.who + ' in ' + WAIT + ' seconds' : c.state === 'sending' ? 'Sending to ' + c.who + '…' : 'Sent to ' + c.who + (c.filed ? ', and filed' : c.filed === false ? ', but it could not be filed. Other agents may ask again.' : '');
// c.seat is the page it was pressed on and c.to who gets it. A message with @ tags is one copy for each agent it names, and they share one line.
const shows = c => flying.includes(c) && (c.state === 'failed' || c.to !== c.seat || c.home && atHome() || !real(c));
// On the home a message for several stays one line until the log shows it at each of them, so it never splits in two.
const landed = c => (c.group || [c]).filter(x => flying.includes(x)).every(x => x.state === 'sent' && (real(x) || W.asked > x.landed));
const flyingTo = seat => [...new Set(flying.filter(c => c.seat === seat).map(c => (c.group || [c]).find(shows)))].filter(Boolean);
const lineState = g => g.some(x => x.state === 'failed') ? 'failed' : g.some(x => x.state === 'sending') ? 'sending' : g.some(x => x.state === 'waiting') ? 'waiting' : 'sent';
function flyLine(c) {
  const g = (c.group || [c]).filter(shows), m = c.o.messages.find(m => m.to.seat === c.to) || c.o.messages[0];
  const li = h('li', { class: 'fly ' + lineState(g) }, h('div', { class: 'line mine' }, h('div', { class: 'title', text: strip((m.text || '') + c.text) }),
    h('div', { class: 'pips' }, g.map(x => x.sp = h('span', { class: 'state' + (x.state === 'failed' ? ' no' : ''), role: x.state === 'failed' ? 'alert' : 'status', text: said(x) })), c.un = c.state === 'waiting' ? btn('Undo', 'link', e => { e.stopPropagation(); unsend(c); }, { 'data-fid': 'unsend' + c.gid }) : null)));
  for (const x of c.group || [c]) x.el = g.includes(x) ? li : null;
  return li;
}
const tell = c => { if (c.state !== 'waiting') c.un?.remove(); if (c.el && main.contains(c.el)) { c.el.className = 'fly ' + lineState((c.group || [c]).filter(x => x.el === c.el)); c.sp.className = 'state' + (c.state === 'failed' ? ' no' : ''); c.sp.textContent = said(c); c.sp.setAttribute('role', c.state === 'failed' ? 'alert' : 'status'); } };
// The page itself changes what the box holds. The copy and the line over it follow, no list of agents opens, and who the person last saw as its recipients stays, unless they picked a tag.
function changed(b, own) { byHand = !!own; offer = null; try { b.dispatchEvent(new Event('input')); } finally { byHand = true; } offer = null; drawOffer(); }
const put = words => { const b = box(); b.value = words; changed(b); };
function fly(c, all = [c]) {   // off: an answer from a page that is no conversation. It shows on Needs you, and in its agent's conversation
  const row = c.from || c.row, off = !here(), seat = off ? row.seats[0] : route.seat, read = x => x.state === 'failed' && !x.kept && (off ? x.row.refs.some(m => row.refs.includes(m)) : x.seat === seat), old = flying.some(read), state = closes(row, c.o) ? 'waiting' : 'sending', ol = main.querySelector('section.talked ol.lines');
  const gid = c.group?.gid || 'g' + Date.now() + '-' + flying.length;   // one for all its copies, so they stay one line
  for (const x of all) Object.assign(x, { fly: true, state, off, seat, to: x.to || seat, words: c.o.write ? typed(row) : '', home: atHome(), gid });
  if (state === 'sending') letOut(all.map(x => x.to));
  flying = [...flying.filter(x => !read(x)), ...all];   // what did not go has been read by now, and its words are in a box
  if (c.o.write) for (const m of row.refs) delete drafts[m];
  if (row.kind === 'agent') letGo(route.seat, c.text);   // an answer to a question leaves the message in the agent's own box as it is
  if (row.kind === 'agent' && !c.note && !old && ol) {   // the box stays as it is, empty: nothing but the new line is drawn
    held = take(row, c.from ? writeOf(row) : c.o); drawn = held; put('');
    ol.append(flyLine(c)); box().focus({ preventScroll: true });   // also after a click on Send: the next message can be typed at once
  } else if (off) {
    held = null; shown = false; sel = null; draw(); if (sheety()) home(false);
  } else {   // an answered question leaves the page, and the box for the agent comes back
    held = null; sel = { list: 'agent', id: route.seat }; draw();
    if (!finding() && !document.activeElement?.closest?.('div.line')) toEmpty();
  }
  if (!off) scrollTo(0, bottom());
  if (state === 'sending') return all.forEach(line);
  c.timer = setTimeout(() => release(c), WAIT * 1000);
  if (off) toast('Your answer goes to ' + c.who + ' in ' + WAIT + ' seconds.', c);
}
const line = x => { const turn = queue.then(() => carry(x)); queue = turn.catch(() => { if (x.state === 'sending') fail(x, {}); }); };   // a fault here must not hold up the next one, and it still shows as a fault
// ---------- the seconds in which an answer can still be taken back
const WAIT = 5, closes = (row, o) => !['agent', 'dial', 'auto', 'switch'].includes(row.kind) && o.messages.length > 0 && (!!o.record || o.messages.some(m => m.re));
function release(c, now) {   // now: the page is leaving, so it goes at once and waits for no other
  if (c.state !== 'waiting') return;
  clearTimeout(c.timer); c.state = 'sending'; tell(c); untoast(c);
  if (now) carry(c).catch(() => { if (c.state === 'sending') fail(c, {}); }); else line(c);
}
const letOut = seats => flying.filter(x => x.state === 'waiting' && x.o.messages.some(m => seats.includes(m.to.seat))).map(x => release(x)).length;   // a message to the same agent goes after the answer that was pressed before it
const leaving = () => { for (const c of [...flying]) release(c, true); };   // the person pressed Send, so a closed tab must not lose it
window.addEventListener('pagehide', leaving);
document.addEventListener('visibilitychange', () => { if (document.hidden) leaving(); });
const nextOf = c => W.needs.find(n => n.id === c.row.id) || W.needs.find(n => n.refs.some(m => c.row.refs.includes(m)) && (c.off || n.seats.includes(c.seat)));   // the question as it is now
function unsend(c) {
  if (c?.state !== 'waiting') return;
  clearTimeout(c.timer); c.state = 'back'; flying = flying.filter(x => x !== c); untoast(c);
  const next = nextOf(c), o = next?.options.find(x => x.id === c.o.id), refs = [...new Set([...c.row.refs, ...next?.refs || []])], words = [c.words, typed({ refs })].filter(Boolean).join('\n'), busy = held && (held.state === 'sending' || held.o && !held.o.write || held.text);
  if (c.o.write) for (const m of refs) drafts[m] = words;
  if (!busy && (here() ? c.row.seats.includes(route.seat) : route.view === 'now')) hold(o ? lock(next, o) : lock(c.row, undefined, 'Not sent to ' + c.who + '.')); else render();   // what the person writes or reads in the panel now stays there
  toast('Not sent to ' + c.who + '.' + (c.o.write ? ' Your answer is back under its question.' : ''));
}
async function carry(c) {
  if (c.state !== 'sending') return;   // the one before it did not go
  if (stale) return fail(c, { error: 'offline' });
  const own = c.row.kind === 'agent', goes = o => JSON.stringify(o.messages.map(m => [m.to.seat, m.text])), asks = o => o.messages.some(m => m.ask);
  const move = () => { const mine = own ? W.agents.find(a => a.seat === c.to)?.row : null, to = writeOf(mine); if (to && goes(to) === goes(c.o) && (asks(c.o) || !asks(to))) { c.row = mine; c.o = to; } };   // an agent's row changes as it works and with each message to it: same agent, same words. A note that would now start the coordinator goes back to the person, who was not told that it starts one
  const send = () => post('/needs', 'needs', { op: 'send', id: c.row.id, option: c.o.id, text: c.text });
  if (own && flying.some(x => x.to === c.to && x.landed > W.asked)) await refresh(true);   // the one before it moved that row, so read where it is now
  move();
  let r = await send();
  if (!r.ok && r.error === 'moved' && own) { await refresh(true); const was = c.row.id; move(); if (c.row.id !== was) r = await send(); }   // the agent acted since the last read. Nothing went, so once more to where it is now
  if (r.ok) { flown(c, r); if (!flying.some(x => x.state === 'sending')) refresh(); return; }   // the read brings Undo to the line. It is the page's own read, and waits for nothing
  if (c.loose || maybe(r) || closes(c.row, c.o)) lost.push(c);   // an answer also when it was refused: another window may have sent the very same
  await refresh(true);
  if (c.state === 'sending') fail(c, r);   // else found() saw it in the log
}
// mayHold: a box that may still hold words that went, and who got them. Its next Enter says so and sends nothing, until that Enter or until the box is emptied.
function flown(c, r) {
  const failed = c.state === 'failed';
  Object.assign(c, { state: 'sent', mids: r.sent, filed: r.filed, landed: Date.now() });
  if (c.home) keepSent(c);
  if (!failed) { gotToo(c.text, c.to, c.mids[0]); if (c.off) toast(went(c, r)); return tell(c); }
  const g = c.group && (got.find(g => g.group === c.group) || got.find(g => g.text === c.text)), under = c.back || (c.from || c.row).refs, may = () => { if (!g || g.left) for (const m of under) if (drafts[m]?.trim()) mayHold[m] = c.who; };
  if (g && !(c.to in g.had)) { g.had[c.to] = c.mids[0]; delete g.told; }
  // It went after all, so its words leave the box, also from in front of what was pressed after it and typed since. Left there, the next send would take them along a second time.
  if (c.group?.some(x => x.state !== 'sent')) { may(); toast('Your message to ' + c.who + ' did go out.'); return render(); }   // the others it names still wait in the box, and the line over it says who has it
  const { was, at } = c.o.write ? pull(under, c.words) : { was: '', at: -1 };
  for (const x of flying) if (x.cut === c) x.note = 'Not sent to ' + x.who + '. It is back in the box.';
  const mine = held?.state === 'open' && held.o?.write && held.row.refs.some(m => under.includes(m)) && box();
  // Changed or moved since they came back, they are not found, and the box is left as it is. Then the next Enter says they may still be there, and sends nothing.
  if (at >= 0 && !Object.values(drafts).some(d => flat(d) === c.text)) got = got.filter(x => x !== g);   // the same words may stand in another agent's box too
  if (at >= 0 || !was.trim()) { if ((c.from || c.row).kind === 'agent') delete seen[c.seat]; }
  else may();   // kept under the box and not on the open panel: the person may be on another page by now. For a message with tags got says it
  if (c.off && !here() && held?.row && held.state !== 'sending' && held.row.refs.some(m => c.row.refs.includes(m)) && (c.o.write ? !typed(held.row) : held.o?.id === c.o.id)) { held = null; shown = false; }   // its question is answered
  else if (mine) { put(typed(held.row)); if (held.text && at >= 0) { held.unread = 'The box changed. What went out was taken from it.'; held.joined = true; } }
  toast('Your ' + (c.o.record || c.o.messages[0].re ? 'answer' : 'message') + ' to ' + c.who + ' did go out.' + (at < 0 && was.trim() ? ' Its words may still be in the box. Take them out before you send.' : '')); render();
}
function fail(c, r) {
  const cut = flying.filter(x => x === c || !c.off && !x.off && ['sending', 'waiting'].includes(x.state) && x.seat === c.seat), back = new Set();
  let ask = null, gone = null, joined = false;   // joined: the box now holds more than the one message that did not go
  for (const x of cut) { x.state = 'failed'; if (x !== c) x.cut = c; x.note = x !== c ? 'Not sent to ' + x.who + (x.group && x.group === c.group ? ' either.' : '. The message before it did not go.') : r.error === 'offline' ? 'Offline. Nothing was sent.' : r.error in ERR ? 'Not sent to ' + x.who + '. ' + ERR[r.error] : UNSURE; }
  const once = new Set();
  for (const x of cut.reverse()) {   // the words go back in front of what the box holds now, the last one first, so they stand in the order they were pressed
    const src = x.from || x.row;
    if (x.group) { if (once.has(x.group)) continue; once.add(x.group); const on = o => Object.fromEntries(Object.entries(o).filter(([, m]) => !undone.has(m))), was = got.findLast(g => g.page === x.seat && !g.left), had = on({ ...x.group.had, ...Object.fromEntries(x.group.filter(y => y.state === 'sent').map(y => [y.to, y.mids[0]])) }); for (const g of got) if (g.page === x.seat) g.left = true; got = [...got.filter(g => g.text !== x.text), { page: x.seat, group: x.group, gid: x.gid, text: x.text, had, old: on({ ...x.group.old, ...was?.old, ...was?.had }) }]; }   // one message, however many it names: who has it is said over the box
    const next = src.kind === 'agent' ? W.agents.find(a => a.seat === x.seat)?.row : nextOf(x), again = x.o.write ? writeOf(next) : next?.options.find(y => y.id === x.o.id);
    const to = [...new Set([...src.refs, ...next?.refs || []])], now = typed({ refs: to }), words = [x.words, now].filter(Boolean).join('\n');
    joined ||= !!now;
    if (src.kind === 'agent') seen[x.seat] = [...new Set([...(x.group ? x.group.line.filter(s => !(s in got.find(g => g.group === x.group).had)) : [x.to]), ...now && seen[x.seat] ? seen[x.seat].split(',') : []])].join();   // who the line named at the press, so an agent that came or left meanwhile is told of first
    if (x.o.write) for (const m of to) { drafts[m] = words; back.add(m); }
    x.back = to;
    if (src.kind !== 'agent') { if (again) ask = { row: next, o: again, note: x.note }; else { gone = x; x.kept = true; } }   // kept: nobody waits for that answer now, so no box is left for it. Its line stays while this page does
  }
  for (const x of cut) if (x.loose && !lost.includes(x)) lost.push(x);
  for (const x of cut) if (x.group) x.back = x.group.find(y => y.back).back;
  const writes = held?.state === 'open' && held.o?.write && box();
  if (c.off && route.view === 'now' && !held && (ask || gone)) { toast(c.note); return hold(ask ? lock(ask.row, ask.o, ask.note) : lock(gone.row, undefined, gone.note)); }
  if (!here() || route.seat !== c.seat) {   // another page is open by now. The words wait under their own line, and in the box of that agent when it is open here too
    if (writes && held.row.refs.some(m => back.has(m))) { put(typed(held.row)); held.unread = 'What did not go is back in the box' + (joined ? ', in front of what you wrote since.' : '.'); held.joined = joined; }
    render(); return toast(c.note);
  }
  const idle = writes && held.row.kind === 'agent' && !held.text;   // idle: the agent's own box, with nothing in it
  if (writes && held.row.refs.some(m => back.has(m))) put(typed(held.row));
  else if (idle && ask) return hold(lock(ask.row, ask.o, ask.note));   // an answer goes back to its question with the reason, as a send that was refused: Enter goes on to its box. Not while a message is being written
  else if (idle && gone) return hold(lock(gone.row, undefined, gone.note));   // the question is gone: the words show to be copied, and no Enter sends them
  else if (held && !held.o && held.state !== 'sending') held = null;   // its agent has closed: the note about that shows the words to copy
  const on = document.activeElement === box();
  draw();
  if (held?.o?.write && held.text && (joined || !on)) { held.unread = 'What did not go is back in the box' + (joined ? ', in front of what you wrote since.' : '.'); held.joined = joined; }   // nobody has read that as one message. The next Enter says so, and the one after sends
}
async function undo() {   // only the chosen line. With none, the answer that still waits
  if (sel?.list !== 'sent' && !(held && !here())) { const c = flying.findLast(x => x.state === 'waiting'); if (c) return unsend(c); }
  if (held && !(here() && held.state !== 'sending') || sel?.list !== 'sent') return;
  if (stale) return toast('Offline. Nothing was taken back.');
  if (here() && !inView(document.querySelector('li.on .pips'))) return document.querySelector('li.on .line')?.scrollIntoView({ block: 'center' });
  if (sheety() && !shown && !inView(document.querySelector('li.on .title'))) return choose(sel);   // off screen, or a page that lists no sent lines: show which one it is first
  if (box()) box().readOnly = true;
  const people = W.tracker.find(t => t.id === sel.id)?.people || [];
  held = { state: 'sending', who: people.map(p => p.seat).join(' and ') };
  const r = await post('/needs', 'needs', { op: 'undo', id: sel.id });
  if (r.ok) for (const { mid } of people) { undone.add(mid); for (const g of got) for (const o of [g.had, g.old]) for (const s in o) if (o[s] === mid) { delete o[s]; delete g.told; } }   // who had it does not have it now
  await refresh(true);
  toast(r.ok ? 'Taken back' + (held.who ? ' from ' + held.who : '') + '. Nobody had seen it.' : ERR[r.error] || UNSURE);
  held = null; draw(); if (sheety() && !shown) home(); if (here() && document.activeElement === box()) toEmpty();
}
// The second click of a double-click lands on whatever the first one put there, so it does nothing.
document.addEventListener('click', e => { if (e.detail > 1 && e.target.closest('#peek, .end, .mine')) { e.stopPropagation(); e.preventDefault(); } }, true);

// ---------- the three pages
function part(label, n, lines, more, head) {
  return h('section', { 'aria-label': label }, head || h('div', { class: 'sec' }, h('h2', { class: 'label', text: label }), n ? h('span', { class: 'n', text: n }) : null), h('ol', { class: 'lines' }, lines), more);
}
// The page reads the log, so it never says that nothing needs the person: only that no question is there, or how many notes may hold one.
const mayNeed = n => plural(n, 'note') + ' may need you';
const blank = text => h('li', { class: 'none', text });
function viewNow() {
  const asks = decisions(), n = asks.length, maybe = W.needs.filter(r => r.unclear), work = working(), fly = inFlight(), going = flying.filter(c => c.state === 'waiting' || c.off && c.state === 'sending'), c = W.coordinator, off = W.aside;
  const sub = [plural(work.length, 'agent') + ' working', fly.length ? fly.length + ' sent, waiting to land' : '',
    W.handled.length ? plural(W.handled.length, 'thing') + ' handled without you' : '', c ? { active: 'the coordinator is working', quiet: 'the coordinator is quiet' }[c.state] || (c.driver ? 'the coordinator starts when it is asked' : 'no coordinator is running') : ''].filter(Boolean);
  if (W.start && !n) return firstAgent(W.start);
  const restore = off.length ? btn('Restore ' + off.length + ' set aside', 'link rest', async () => { for (const id of off) await save({ op: 'aside', id, on: false }); }, { 'data-fid': 'restore' }) : null;
  return [h('h1', { id: 'status', text: n ? plural(n, 'thing') + (n === 1 ? ' needs you' : ' need you') : maybe.length ? mayNeed(maybe.length) : 'No questions for you' }), h('p', { id: 'statusSub', text: sub.join(' · ') }), dialNote(), readsFor(),
    n || restore ? part('Needs you', n, asks.map(needLine), restore) : null,
    !n && !maybe.length ? h('p', { class: 'names' }, 'A report can still wait on you in words this page does not know. ', h('a', { class: 'link', href: '#/activity', 'data-fid': 'latest', text: 'Read the latest reports' })) : null,
    nudgeLines(W.needs.filter(isNudge)), unclearLines(maybe),
    fly.length + going.length ? part('Sent, waiting to land', fly.length + going.length, [...going.map(flyLine), ...fly.map(sentLine)]) : null,
    part('Working now', work.length, work.length ? work.map(workLine) : blank('Nobody is working right now.')),
    requestLines(),
    W.handled.length ? h('ol', { class: 'lines' }, handledLine()) : null];
}
// ---------- the home: what needs the person as one link, two switches, the fleet at a glance, and one conversation with the coordinator
function viewHome() {
  if (!atHome()) return firstAgent(W.start);
  const n = decisions().length, maybe = W.needs.filter(r => r.unclear).length, more = h('span', { class: 'arrow', 'aria-hidden': 'true', text: '\u00a0›' });
  return [h('h1', { id: 'status', class: n || maybe ? 'waits' : null }, h('a', { href: '#/needs', 'data-fid': 'calls', onclick: () => { if (!n && maybe) ui.open.unclear = true; } }, n ? [plural(n, 'thing') + (n === 1 ? ' needs your call' : ' need your call'), more] : maybe ? [mayNeed(maybe), more] : 'No questions for you')), switches(), fleetTile(), chatPart()];
}
const setBy = (by, at) => at ? 'Set by ' + (by === W.me ? 'you' : by) + ' ' + since(at) + '.' : 'Nobody has set it yet.';
// A tile says its name, on or off, and what that means now. Who set it shows on hover, and in the panel. Both switches are rule/ records, so a seat that may not steer is offered nothing to press.
function switches() {
  const z = W.freeze, d = W.dial, no = ' Your seat can’t change it on this fleet.';
  const face = (name, on, state, says, tip) => [{ class: 'sw' + (on ? ' on' : ''), title: tip, 'data-fid': 'sw' + name }, h('span', { class: 'nm', text: name }), h('span', { class: 'is', text: state }), h('span', { class: 'does', text: says })];
  const [zp, ...zk] = face('Code freeze', z.on, z.on ? 'On' : 'Off', (z.on ? cut(z.text || 'Agents are told to stop shipping.', 140) : 'Nothing is frozen by rule.') + (z.may ? '' : no), setBy(z.by, z.at));
  const [dp, ...dk] = face('Autonomous', dialOn(), dialSays(), { ask: 'Every question comes to you.', review: 'Agents settle steps on this computer that they can undo.', autopilot: 'Agents take the option they recommend when they can undo it.' }[d.level] + (z.may ? '' : no), d.at ? 'Set ' + since(d.at) + '.' : 'Nobody has set it yet.');
  return h('div', { class: 'switches', role: 'group', 'aria-label': 'Switches' }, z.may ? h('button', { type: 'button', ...zp, onclick: () => pick(z.row, z.row.options[0]) }, ...zk) : h('div', zp, ...zk),
    z.may ? h('a', { ...dp, href: '#/a/' + HUB + '/autopilot' }, ...dk) : h('div', dp, ...dk));
}
// One square for each agent. Orange waits on the person, with a question or for two minutes at a prompt, and is shown also when its group is folded.
function fleetTile() {
  const as = sorted(), asks = a => decisions().filter(r => r.seats.includes(a.seat)).length, hot = a => asks(a) || stuck(a), work = as.filter(a => atWork(a) && !program(a.seat)), quiet = as.filter(a => a.state === 'quiet' && !atWork(a) && !program(a.seat)), idle = as.filter(a => !work.includes(a) && !quiet.includes(a));
  const cell = word => a => { const n = asks(a), says = a.seat + ', ' + word + (n ? ', ' + n + ' waiting on you' : '') + (prompted(a) ? ', waiting at a prompt' + satFor(a) : ''); return h('a', { class: 'cell ' + word + (hot(a) ? ' wait' : ''), href: '#/a/' + encodeURIComponent(a.seat), 'aria-label': says, title: says + (a.plan ? '\n' + a.plan : ''), 'data-fid': 'cell' + a.seat }); };
  const group = (word, list, head, show = list) => h('div', { class: 'pg' }, head || h('div', { class: 'pl' }, h('b', { text: list.length }), ' ' + word), show.length ? h('div', { class: 'cells' }, show.map(cell(word))) : null);
  const on = !!ui.open.idlers, waiting = as.filter(asks).length, at = as.filter(a => stuck(a) && !asks(a)).length, { top, total } = W.owes;
  const bar = ([seat, n]) => { const i = h('i'); i.style.width = Math.round(100 * n / top[0][1]) + '%'; return h('a', { class: 'owe', href: '#/a/' + encodeURIComponent(seat), title: seat + ' owes other agents ' + plural(n, 'answer'), 'data-fid': 'owe' + seat }, h('span', { class: 'nm', text: seat }), h('span', { class: 'meter', 'aria-hidden': 'true' }, i), h('span', { text: 'owes ' + n })); };
  return h('section', { class: 'pulse', 'aria-label': 'The fleet' }, h('div', { class: 'pgroups' }, group('working', work), group('quiet', quiet),
    idle.length ? group('idle', idle, idle.every(hot) ? null : h('button', { type: 'button', class: 'pl', 'aria-expanded': String(on), 'data-fid': 'idlers', onclick: () => { ui.open.idlers = !on; render(); } }, h('b', { text: idle.length }), ' idle'), on ? idle : idle.filter(hot)) : null,
    waiting + at ? h('div', { class: 'pl key' }, h('span', { class: 'cell wait', 'aria-hidden': 'true' }), [waiting ? plural(waiting, 'agent') + (waiting === 1 ? ' waits on you' : ' wait on you') : '',
      at ? (waiting ? at : plural(at, 'agent')) + (at === 1 ? ' waits at a prompt' : ' wait at a prompt') : ''].filter(Boolean).join(', ')) : null),
    top.length ? h('div', { class: 'owes' }, h('div', { class: 'pl' }, h('b', { text: total }), total === 1 ? ' ask with no answer' : ' asks with no answer'), top.map(bar)) : null);
}
// Which messages went out from the home: every one to the coordinator, and those with tags that this browser sent from there. What went to several agents at one press shares an id, so it is one line.
let wentOut = null;
const sentHome = () => { if (wentOut?.fleet !== W.fleet) { let ids = {}; try { ids = JSON.parse(store('tz-home-' + W.fleet)) || {}; } catch { } wentOut = { fleet: W.fleet, ids: bare({ ...W.local.home, ...ids }) }; } return wentOut.ids; };
function keepSent(c) {   // read again first: another tab may have sent since
  const had = sentHome(); wentOut = null; const ids = Object.assign(sentHome(), { ...had, ...sentHome() }); for (const m of c.mids) ids[m] = c.gid;
  store('tz-home-' + W.fleet, JSON.stringify(Object.fromEntries(Object.entries(ids).slice(-300))));
  post('/local', 'local', { op: 'home', mids: c.mids, id: c.gid });   // the browser forgets it when the page stops, since the next one has a new address
}
const RECENT = 6;
function chat() {   // what the person sent from here, the answers to it and all that the coordinator wrote to them, oldest first
  const ids = sentHome(), going = flyingTo(HUB).filter(c => c.home || c.to === HUB || lineState(c.group || [c]) !== 'sent'), air = new Set(going.flatMap(c => (c.group || [c]).filter(shows).flatMap(x => x.mids || []))), sent = new Map(), mine = new Map(), all = [];
  for (const [seat, ms] of Object.entries(W.talk)) for (const m of ms) if (m.mine && !air.has(m.mid) && (seat === HUB || ids[m.mid])) {
    const id = ids[m.mid] || m.mid; let e = sent.get(id);
    if (!e) { sent.set(id, e = { ...m, to: [] }); all.push(e); }
    e.seq = Math.min(e.seq, m.seq); e.to.push({ ...m, seat, sent: W.tracker.find(t => t.people.some(p => p.mid === m.mid)) }); mine.set(m.mid, e);
  }
  for (const [seat, ms] of Object.entries(W.talk)) for (const m of ms) if (!m.mine && (seat === HUB || mine.has(m.of))) all.push({ ...m, seat, answers: mine.get(m.of) });
  all.sort((x, y) => x.seq - y.seq);
  const shown = ui.open.chat ? all : all.slice(-RECENT), open = waitingOn(HUB).filter(writeOf);
  for (const e of [...shown].reverse()) if (e.ask && !e.to) { const i = open.findIndex(r => r.refs.includes(addr(e.mid))); if (i >= 0) e.need = open.splice(i, 1)[0]; }   // a question still open can be answered here. One asked twice is one row, so only its last line offers it
  return { shown, going, older: all.length - shown.length };
}
function chatPart() {
  const { shown, going, older } = chat();
  return h('section', { class: 'talked', 'aria-label': 'You and the coordinator' }, older ? btn('Show ' + older + ' earlier', 'link more', () => { ui.open.chat = true; render(); }, { 'data-fid': 'chat' }) : null,
    shown.length + going.length ? h('ol', { class: 'lines' }, shown.map((x, i) => x.to ? askedLine(x) : answerLine(x, shown[i - 1])), going.map(flyLine)) : h('p', { class: 'empty', text: 'What you send from here shows here, with the answers.' }));
}
// How one message fared, only as far as the log says. A coordinator that read it, sent it to nobody in a message that names it and did not answer is said too.
const some = list => list.slice(0, 3).join(', ') + (list.length > 3 ? ' and ' + (list.length - 3) + ' more' : '');
const fared = t => t.re ? ['Answered ' + t.seat, t.passed.length ? 'passed on to ' + some(t.passed) : '', t.back ? 'answered' : t.seen && !t.passed.length ? 'seen' : ''].filter(Boolean).join(' · ') : ['Sent to ' + t.seat, t.passed.length ? 'passed on to ' + some(t.passed) : t.seat === HUB && t.seen && !t.back ? 'seen, not passed on' : '', t.back ? 'answered' : 'no answer yet'].filter(Boolean).join(' · ');
function askedLine(e) {
  const ids = e.to.map(t => t.sent?.id).filter(Boolean), id = sel?.list === 'sent' && ids.includes(sel.id) ? sel.id : ids.at(-1);
  const inside = [h('div', { class: 'title', text: strip(e.body) }), h('div', { class: 'pips' }, e.to.map(t => h('span', { class: 'state', title: t.passed.length > 3 ? t.passed.join(', ') : null }, fared(t),
    t.sent?.undo ? btn('Undo', 'link', x => { x.stopPropagation(); choose({ list: 'sent', id: t.sent.id }, false); undo(); }, { 'data-fid': 'undo' + t.sent.id }) : null)))];
  return id ? pickable({ list: 'sent', id }, 'mine', ...inside) : h('li', {}, h('div', { class: 'line mine' }, inside));
}
function answerLine(x, before) {
  const key = 'said' + x.seq, text = strip(x.body), long = text.length > 180 || text.split('\n').length > 3, on = !!ui.open[key];
  return h('li', {}, h('div', { class: 'theirs' }, h('div', { class: 'whom', text: x.seat + (x.answers ? ' answered' : x.ask ? ' asked' : ' wrote') + (!x.answers || before === x.answers || before?.answers === x.answers ? '' : ' “' + cut(strip(x.answers.body), 48) + '”') + ' · ' + when(x.at) }), h('div', { class: 'body' + (long && !on ? ' clamp' : '') }, prose(text)),
    long ? btn(on ? 'Show less' : 'Show all of it', 'link more', () => { ui.open[key] = !on; render(); }, { 'data-fid': key }) : null, x.need ? btn('Answer', 'link', () => choose(keyOf(x.need)), { 'aria-label': 'Answer: ' + cut(flat(x.need.title), 80), 'data-fid': 'answer' + x.seq }) : null));
}
function dialNote() {   // on Needs you: that it is on, with the way to stop it, and what was answered without the person since they caught up
  const n = W.away_new, stop = W.dial.row.options.find(o => o.id === 'ask');
  return dialOn() || n ? h('p', { class: 'names auto' }, dialOn() ? [h('b', { text: W.dial.level === 'review' ? 'Review is on' : 'Autopilot is on' }), W.dial.until ? ' until ' + when(W.dial.until) : '', '. ', stop ? [btn('Turn it off', 'link', () => pick(W.dial.row, stop), { 'data-fid': 'dialoff' }), ' '] : null] : null,
    n ? h('a', { class: 'link', href: '#/a/' + HUB + '/autopilot', 'data-fid': 'awaynew', text: plural(n, 'question') + ' answered without you' }) : null) : null;
}
// The dial and the away list, at the top of the coordinator's page.
function dialPart() {
  const d = W.dial, shown = awayShown(), more = W.away.length - shown.length, cut = W.away_n - W.away.length, called = W.local.also, row = d.row;
  const line = a => { const inside = [icon(a.undone ? 'closed' : 'done'), h('div', { class: 'txt' }, h('div', { class: 'title' }, a.title, ' ', h('span', { class: 'kind', text: a.undone ? 'You undid it' : a.kind })), h('div', { class: 'sub', text: a.seat + ' asked: ' + a.question }), h('div', { class: 'sub', text: 'To undo: ' + a.undo }), h('div', { class: 'sub', text: since(a.at) }),
    a.covered ? null : h('div', { class: 'sub heed', text: 'No setting of yours allowed this one.' }), a.row ? opts(a.row, 'l') : null)]; return a.row ? pickable(keyOf(a.row), 'need full auto', ...inside) : h('li', {}, h('div', { class: 'line full auto' }, inside)); };
  return h('section', { id: 'autopilot', 'aria-label': 'Autopilot' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Autopilot' })),
    h('ol', { class: 'lines' }, pickable(DIAL, 'need full dial', icon(dialOn() ? 'active' : 'quiet'), h('div', { class: 'txt' }, h('div', { class: 'title', text: dialSays() }),
      h('div', { class: 'sub', text: { ask: 'Every question comes to you.', review: 'Agents settle steps on this computer that they can undo.', autopilot: 'Agents take the option they recommend when they can undo it.' }[d.level] + ' Push, merge, deploy, release and spending always wait for you.' + (W.freeze.may ? '' : ' Your seat can’t change it on this fleet.') }),
      d.gap ? h('div', { class: 'sub heed', text: 'It does not cover questions sent to ' + d.gap + '. ' + (d.fix ? 'Set it again to cover them.' : 'They still come to you.') }) : null,
      d.by ? h('div', { class: 'sub heed', text: d.by + ' wrote the setting, so it does not count for you. Only your own does.' }) : null,
      d.on ? h('div', { class: 'sub heed', text: 'It answers questions sent to ' + d.on + '. Say on Needs you whether that is you, or turn it off here.' }) :
      !called && W.local.hint ? h('div', { class: 'sub heed', text: 'Agents may ask you as ' + W.local.hint + '. Say on Needs you whether that is you, or those questions still come to you.' }) : null, opts(row, 'l')))),
    W.away.length ? [h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Answered without you' }), h('span', { class: 'n', text: W.away_n })), h('ol', { class: 'lines' }, shown.map(line)),
      more ? btn('Show ' + more + ' earlier', 'link more', () => { ui.open.away = true; render(); }, { 'data-fid': 'away' }) : cut ? h('p', { class: 'note', text: plural(cut, 'older answer') + ' from this week ' + (cut === 1 ? 'is' : 'are') + ' not listed. tz find proposal/auto- shows them.' }) : null] : null);
}
function nudgeLines(rows) {
  const q = rows.filter(r => r.kind === 'handoff').length, m = rows.length - q;
  return rows.length ? fold('nudges', 'Can wait', [q ? plural(q, 'quiet agent') + ' holding work' : '', m ? plural(m, 'missed change') : ''].filter(Boolean).join(', '), () => h('ol', { class: 'lines' }, rows.map(needLine))) : null;
}
const unclearLines = rows => rows.length ? fold('unclear', 'Not clear yet', mayNeed(rows.length) + ' but ' + (rows.length === 1 ? 'does' : 'do') + ' not say plainly what you should do', () => h('ol', { class: 'lines' }, rows.map(needLine))) : null;
function readsFor() {   // the names a record can use for the person. A name counts only once they said it is theirs
  const l = W.local, set = async name => { if (await save({ op: 'also', name })) { ui.also = null; render(); } }, ask = text => btn(text, 'link', () => { ui.also = l.also || ''; render(); }, { 'data-fid': 'also' });
  if (ui.also != null) return h('div', { class: 'inline names' }, h('input', { type: 'text', maxlength: 32, value: ui.also, 'aria-label': 'What agents call you', placeholder: 'What agents call you', 'data-fid': 'alsoname', oninput: e => { ui.also = e.target.value; },
    onkeydown: e => { if (entered(e)) set(ui.also.trim()); if (e.key === 'Escape') { ui.also = null; render(); } } }), btn('Save', 'btn primary', () => set(ui.also.trim())), btn('Cancel', 'btn', () => { ui.also = null; render(); }));
  if (!l.also && l.hint) return h('p', { class: 'names' }, 'Do agents call you ' + l.hint + '? ', btn('Yes', 'link', () => set(l.hint), { 'data-fid': 'alsoyes' }), ' ', ask('Another name'), ' ', btn('No, only ' + W.me, 'link', () => set(W.me), { 'data-fid': 'alsono' }));
  return h('p', { class: 'names' }, 'Reading for ' + (l.also && l.also !== W.me ? W.me + ' and ' + l.also : W.me) + '. ', ask('Change'));
}
function firstAgent(s) {   // nobody has joined yet: how to bring the first one in
  const line = t => h('li', { class: 'line open' }, h('div', { class: 'txt' }, h('div', { class: 'title', text: t.label }), t.command ? h('code', { text: t.command }) : h('div', { class: 'sub', text: 'Open this folder in ' + t.label })),
    t.command ? btn('Copy', 'btn', e => copy(t.command, e.currentTarget), { 'data-fid': 'open' + t.name, 'aria-label': 'Copy the command for ' + t.label }) : null);
  return [h('h1', { id: 'status', text: 'Open your first agent' + (s.repo ? ' in ' + s.repo : '') }), h('p', { id: 'statusSub', text: 'It shows here a moment after it starts.' }),
    s.tools.length ? h('ol', { class: 'lines' }, s.tools.map(line)) : h('p', { class: 'none', text: 'No coding tool was found on this computer. Install Claude Code, Codex, Cursor or Pi, then open it in this folder.' }),
    s.tools.some(t => t.name === 'codex' || t.name === 'pi') ? h('p', { class: 'note', text: 'Codex and Pi need one setup line each. tz init prints it.' }) : null];
}
function viewAgents() {
  const vis = lanes(), n = W.agents.length, half = W.span_s / 2;
  return [part('Agents', 0, [...vis.map(agentLine), vis.length ? null : blank('Nobody acted in the last ' + dur(W.span_s) + '.'), foldLine(n - vis.length)],
    h('div', { id: 'legend', 'aria-hidden': 'true' }, [['work', 'working'], ['idle', 'between acts'], ['pass', 'test passed'], ['now', 'now']].map(([k, t]) => h('span', { class: 'mk ' + k, text: t }))),
    h('div', { class: 'sec loomhead' }, h('h1', { class: 'label' }, 'Agents ', h('span', { class: 'n', text: vis.length === n ? n : vis.length + ' of ' + n })),
      h('span', { id: 'axis', 'aria-hidden': 'true' }, [dur(W.span_s) + ' ago', dur(half) + ' ago', 'now'].map(text => h('span', { text })))))];
}
function viewActivity() {
  const s = sumOf(''), gs = groups();
  return [h('h1', { class: 'say', text: s ? s.headline : 'Activity' }), provenance(''),
    h('p', { class: 'names' }, h('a', { class: 'link', href: '#/agents', text: 'Timeline' }), ' ', h('a', { class: 'link', href: '#/projects', text: 'Projects' })),
    part('You sent', W.tracker.length, W.tracker.length ? W.tracker.map(sentLine) : blank('Nothing sent from here today.')),
    s ? h('section', { 'aria-label': 'Progress' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Progress' }), h('small', { text: 'from the summary' })), timeline('', [])) : null,
    newReports(),
    part('tz handled without you', W.handled.length, gs.length ? gs.map(g => h('li', {}, h('div', { class: 'line done' }, icon('done'), txt(g.title, g.sub), h('span', { class: 'when', text: ago(g.at) })))) : blank('Nothing today.'))];
}

// ---------- lines
const icon = kind => h('span', { class: 'ic ' + kind, 'aria-hidden': 'true' });
const txt = (title, ...sub) => h('div', { class: 'txt' }, h('div', { class: 'title' }, title), sub.flat().some(Boolean) ? h('div', { class: 'sub' }, sub) : null);
function pickable(s, cls, ...kids) {
  const tone = s.list === 'agent' ? tint(W.agents.find(a => a.seat === s.id) || {}) : null;
  const line = h('div', { class: 'line ' + cls, role: 'button', tabindex: '0', 'data-fid': s.list + s.id, onclick: () => choose(s), onkeydown: e => { if (e.key === ' ' && e.target === e.currentTarget) { e.preventDefault(); choose(s); } } }, ...kids);
  line.s = s;
  if (tone) line.style.setProperty('--a', tone);   // CSSOM, which the page's CSP allows; a style attribute it drops
  return h('li', { class: same(s, sel) ? 'on' : '' }, line);
}
const numbered = row => row.kind === 'dial' ? levels(row) : [...row.options.filter(o => !o.key), ...here() ? row.options.filter(o => o.key) : []];   // a choice with its own letter takes no number, so 1 means Answer with or without a Yes. An agent's page has no such letters, so there it takes the last number
const mute = row => row.options.every(o => o.id === 'skip');   // nothing to send: what helps is to open it
const mark = on => on ? h('small', { text: 'now' }) : null;
function dialOpts(row, where) {
  const picked = held?.row?.id === row.id && held.o?.rule?.level;   // an undo on its way holds no row
  return h('div', { class: 'opts' }, levels(row).map((o, i) => h('button', { type: 'button', class: 'opt' + (picked === o.rule.level ? ' pick' : '') + (o.rule.level === W.dial.level ? ' now' : ''), 'aria-pressed': String(o.rule.level === W.dial.level), 'data-fid': where + row.id + o.rule.level,
    onclick: e => { e.stopPropagation(); pick(row, o); } }, h('kbd', { text: String(i + 1) }), STEPS[i][1], mark(o.rule.level === W.dial.level))));
}
// The step after Autopilot: how long. No key picks one, so a number on this page always means a level.
const lengths = (row, o) => h('div', { class: 'opts' }, row.options.filter(x => x.rule.level === 'autopilot').map(x => h('button', { type: 'button', class: 'opt' + (x.id === o.id ? ' pick' : '') + (x.same ? ' now' : ''), 'aria-pressed': String(x.id === o.id), 'data-fid': 'len' + x.id,
  onclick: e => { e.stopPropagation(); pick(row, x); } }, lasts(x), mark(x.same))));
function opts(row, where) {   // the main action always shows. Set aside comes with the chosen or pointed-at line
  if (row.kind === 'dial') return dialOpts(row, where);
  return h('div', { class: 'opts' }, mute(row) && openable(row) ? h('button', { type: 'button', class: 'opt', 'data-fid': where + row.id + 'open', onclick: e => { e.stopPropagation(); openRow(row); } }, h('kbd', { text: '↵' }), 'Open') : null,
    row.options.map(o => h('button', { type: 'button', class: 'opt' + (o.id === 'skip' ? ' skip' : '') + (held?.o?.id === o.id && held.row.id === row.id ? ' pick' : ''), 'data-fid': where + row.id + o.id,
      onclick: e => { e.stopPropagation(); pick(row, o); } }, h('kbd', { text: o.key && !here() ? o.key.toUpperCase() : String(numbered(row).indexOf(o) + 1) }), o.label)));
}
const needLine = r => pickable(keyOf(r), 'need', icon(r.kind === 'reply' ? 'done' : 'ring'),
  txt(r.title, h('span', { class: 'kind ' + r.kind, text: kindOf(r) }), ' ', [r.project, r.mins, r.what ? r.waits || r.sub.split('. ')[0] : r.sub, ago(r.at)].filter(Boolean).join(' · ')), opts(r, 'l'));
const doing = a => a.plan || (a.files.length ? 'Holds ' + a.files[0] + (a.files.length > 1 ? ' and ' + (a.files.length - 1) + ' more' : '') : 'No plan said');
const who = a => txt([a.kind ? [a.kind, ' '] : null, h('span', { class: a.kind ? 'seat' : null, text: a.seat })], waits(a) ? h('span', { class: 'kind stands', text: waits(a) }) : null, doing(a));
const workLine = a => pickable({ list: 'agent', id: a.seat }, 'work', icon(a.state),
  who(a), h('span', { class: 'when', text: ago(a.acted) }));
function handledLine() {
  const g = groups();
  return pickable({ list: 'handled', id: 'all' }, 'handled', icon('done'), h('div', { class: 'txt one' }, h('span', { text: 'Handled without you' }), h('span', { class: 'n', text: W.handled.length }), h('span', { class: 'last', text: g[0].title })), h('span', { class: 'when', text: ago(g[0].at) }));
}
function pips(p) {
  return [h('span', { class: 'pip done', text: p.queued ? 'Queued' : 'Sent' }), h('span', { class: 'pip' + (p.seen ? ' done' : ''), text: 'Seen' }),
    p.answer ? null : h('span', { class: 'pip' + (p.replied ? ' done' : ''), text: 'Replied' }), h('span', { class: 'pip' + (p.acted ? ' ok' : ''), text: 'Acted' })];
}
const sentLine = t => pickable({ list: 'sent', id: t.id }, 'sent', icon('sent'),
  h('div', { class: 'txt' }, h('div', { class: 'title', text: t.title }), t.people.map(p => h('div', { class: 'pips' }, h('span', { class: 'to', text: p.seat }), pips(p)))),
  h('div', { class: 'end' }, h('span', { class: 'when', text: ago(t.at) }), t.undo ? btn('Undo', 'link', e => { e.stopPropagation(); choose({ list: 'sent', id: t.id }, false); undo(); }, { 'data-fid': 'undo' + t.id }) : null));
// The Loom: every lane shares one window that ends at now. Thick runs are acts close together, the thin line spans its first to last act.
function lane(a) {
  const span = W.span_s, t0 = W.time - span, x = t => Math.max(0, Math.min(100, (t - t0) / span * 100));
  const ts = a.ticks.filter(t => t.at >= t0), at = ts.map(t => t.at).sort((p, q) => p - q), gap = span / 40, bits = [];
  const seg = (kind, l, r) => { const i = h('i', { class: kind }); i.style.left = l + '%'; i.style.width = Math.max(0, r - l) + '%'; bits.push(i); };
  if (at.length) seg('idle', x(at[0]), x(a.state === 'closed' ? at.at(-1) : W.time));
  let s = null, e = null;
  for (const t of at) { if (s !== null && t - e <= gap) e = t; else { if (s !== null) seg('work', x(s), x(e)); s = e = t; } }
  if (s !== null) seg('work', x(s), x(e));
  for (const t of ts) if (t.mark === 'check') { const i = h('b'); i.style.left = x(t.at) + '%'; bits.push(i); }
  return h('div', { class: 'lane', 'aria-hidden': 'true' }, bits);
}
const agentLine = a => pickable({ list: 'agent', id: a.seat }, 'agent ' + a.state, icon(a.state),
  who(a), lane(a), h('span', { class: 'when', text: ago(a.acted) }));
function foldLine(rest) {
  if (!all && !rest) return null;
  const closed = W.agents.filter(a => !inPlay(a) && a.state === 'closed').length;
  const text = all ? 'Show only agents in play' : 'Show ' + rest + ' more: ' + [closed ? closed + ' closed' : '', rest - closed ? (rest - closed) + ' quiet over ' + dur(W.span_s) : ''].filter(Boolean).join(', ');
  return h('li', { class: 'rest' }, h('button', { type: 'button', onclick: foldAgents, 'data-fid': 'fold' }, h('kbd', { text: 'A' }), text));
}

// ---------- the panel: the held copy, or what the selected line says
const NO_WORDS = 'Your words go here.';
const label = text => h('div', { class: 'label', text });
const pairs = list => h('dl', { class: 'pairs' }, list.map(([k, v, cls]) => [h('dt', { text: k }), h('dd', { text: v, class: cls })]));
const leave = () => btn('×', 'x', close, { 'aria-label': 'Close' });   // shows on a sheet only
const kindOf = row => row.what || (KIND[row.kind] || row.kind) + (row.asks?.kind ? ' · ' + row.asks.kind : '');
function latest(row) {   // what its agent last reported, to answer or write from
  const said = !['answer', 'turn', 'agent'].includes(row.kind) ? [] : row.seats.map(s => W.changes.find(c => c.seat === s)).filter(c => c && (row.kind !== 'turn' || c.at >= row.at));
  return said.map(r => [label('Latest from ' + r.seat), factOf(r)]);
}
// What an agent wrote is shown short: its title, why it matters, what it suggests. All of it is one press away, under Details.
const full = row => row.asks?.text || [row.record, ...row.also || []].filter(Boolean).map(r => r.body).join('\n\n');
function short(row) {
  if (row.unclear) return row.unclear + ' ' + row.sub + '.';
  if (!row.what) return row.asks?.text || row.sub;
  const turn = row.record?.turn;
  if (row.waits) return row.waits + (/\(/.test(turn) ? ' ' + turn : '');
  if (turn) return turn;   // the agent's own words, with what the title leaves out
  const rest = row.asks ? row.asks.text.replace(row.title, '').trim() : '';
  return rest && rest.length <= 240 ? rest : row.sub;
}
const suggests = a => a && (a.kind || a.recommend || a.undo) ? pairs([['Suggests', a.recommend || 'Nothing. It leaves the choice to you'], ['To undo', a.undo || 'It did not say how']]) : null;
function headOf(row) {
  return [row.kind === 'turn' && !row.what ? null : label((row.kind === 'agent' ? 'Agent' : kindOf(row)) + (row.mins ? ' · ' + row.mins : '')), h('h3', { text: row.title }), h('p', { class: 'about', text: short(row) }), suggests(row.asks || row.suggest)];
}
function details(row, ...more) {   // drawn even when closed, so what a press sends is always on the page to be checked
  const key = 'more' + row.id, on = !!ui.open[key], recs = [row.record, ...row.also || []].filter(Boolean), says = full(row), shut = row.kind !== 'agent' && short(row) !== says && says;
  const b = btn('', 'fold', () => { const now = ui.open[key] = !ui.open[key]; b.setAttribute('aria-expanded', String(now)); body.hidden = !now; }, { 'aria-expanded': String(on), 'data-fid': key });   // in place: an open answer stays as it was drawn
  b.append(h('span', { class: 'label', text: 'Details' }));
  const turns = recs.map(r => r.turn).filter(t => t && t !== short(row) && !recs.some(r => r.body.slice(0, 600).includes(t)));   // a long report is cut before its last line, which is the one that asks
  const inside = [turns.map(t => h('p', { class: 'about', text: t })), shut && row.sub !== short(row) ? h('p', { class: 'about', text: row.sub }) : null, recs.length > 1 ? recs.map(r => [factOf(r), h('div', { class: 'says' }, rich(cut(r.body, 600)))]) : shut ? h('div', { class: 'says' }, rich(says)) : null, recs.length === 1 ? h('p', { class: 'about', text: recs[0].key }) : null, more].flat(3).filter(Boolean);
  const body = h('div', { hidden: !on }, inside);
  return inside.length ? h('section', { class: 'folded' }, b, body) : null;
}
const openBtn = row => openable(row) ? btn('Open it', 'link rest', () => openRow(row)) : null;
function heldPanel({ state, row, o, note, why }) {
  const dock = here(), own = dock && row.kind === 'agent';   // own: the box an agent's page opens with
  if (offer && !(own && o?.write && offer.box === row.refs[0])) offer = null;
  if (own && o?.write) held.line = lineFor(row, flat(typed(row)));
  const to = o?.messages || [], write = o ? o.write : !!typed(row), all = [...to, ...o?.record ? [o.record] : [], ...o?.rule ? [{ key: 'rule/autonomy', text: o.rule.text }] : [], ...o?.set ? [o.set] : []], says = m => write ? (m.text || '') + (held.text || NO_WORDS) : m.text, name = row.kind === 'agent' ? 'Your message' : 'Your answer';
  const plain = write && all.every(m => m.to && !m.text && (own || !m.ask));   // only the person's own words go out, and the box shows them. In an agent's own box the line over it says what a question starts
  const cards = all.length > 0 && !plain && [label(to.length ? 'What tz will send' : 'What tz will write'), all.map(m => h('div', { class: 'card' }, h('div', { class: 'whom', text: m.to ? 'To ' + m.to.seat + (m.ask ? ' · as a question' : '') : 'Filed as ' + m.key }), h('p', { text: says(m) })))];
  const send = o && h('button', { type: 'button', class: 'send', id: 'sendBtn', onclick: sendHeld }, state === 'refused' ? 'Go on' : to.length ? 'Send' : o.rule || o.set ? 'Set it' : 'Set aside', raises(o) ? null : h('kbd', { text: '↵' }));   // Enter from the page does not turn the dial up, so it is not offered there
  const dial = row.kind === 'dial' || row.kind === 'switch', up = o?.rule?.level === 'autopilot' && row.kind === 'dial';   // the dial's name is said once: over the level, or over how long
  const out = h('div', { class: 'out' }, h('button', { type: 'button', class: 'link rest', onclick: close }, 'Close', h('kbd', { text: 'Esc' })), openBtn(row));
  return [dial ? [dock ? null : leave(), label(kindOf(row)), up ? [h('h3', { text: 'How long?' }), lengths(row, o)] : null] : dock ? own ? o && !o.write ? h('h3', { text: o.label }) : null : [label(write ? 'Answering' : kindOf(row)), h('h3', { text: row.title }), h('p', { class: 'says', text: short(row) })] : [leave(), headOf(row)], o?.about ? [up ? null : h('h3', { text: o.label }), h('p', { class: 'about', text: o.about })] : null, note ? h('p', { class: 'note', id: 'refused', role: 'alert', text: note + (o ? '' : why + (write ? ' Copy your words if you need them.' : '')) }) : null,
    o && plain && own ? h('p', { class: 'goes', 'aria-live': 'polite' }, goesTo(row, typed(row))) : o && plain ? h('p', { class: 'goes' }, 'Goes to ', to.map((m, i) => [i ? ' and ' : '', h('b', { text: m.to.seat })]), h('span', { text: ', as one line', hidden: !/\n/.test(typed(row).trim()) })) : write && to.length ? h('p', { class: 'sends' }, 'Goes to ', to.map((m, i) => [i ? ' and ' : '', h('b', { text: m.to.seat }), m.ask ? ', as a question' : '']), o.record ? ', and is filed as your answer' : '', '. Details shows the exact text.') : null,
    own && o?.write ? h('ul', { id: 'tags', role: 'listbox', 'aria-label': 'Agents to tag', hidden: !offer }, offered()) : null,
    write ? h('textarea', { 'aria-label': name, placeholder: name, maxlength: 2000, value: typed(row), readonly: !o, 'data-fid': 'box', 'aria-controls': own && o?.write ? 'tags' : null, 'aria-autocomplete': own && o?.write ? 'list' : null, 'aria-activedescendant': own && offer ? 'tag' + offer.at : null,
      onclick: e => { if (own) offerFor(e.target); }, onkeyup: e => { if (own && offer && offer.end !== e.target.selectionStart) offerFor(e.target); }, onblur: () => { if (offer) { offer = null; drawOffer(); } }, onfocus: () => { if (!held.joined) held.unread = false; }, oninput: e => {
      if (!e.target.value.trim()) for (const m of held.row?.refs || []) delete mayHold[m];   // an emptied box holds nothing that went
      if (!held.joined || !e.target.value.trim()) held.unread = held.joined = false;   // who types in it has read it. Not when words that did not go joined what was being typed: only an Enter that says so reads those
      for (const m of row.refs) drafts[m] = e.target.value;
      held.text = flat(e.target.value); const line = $('peek').querySelector('.goes span'); if (line) line.hidden = !/\n/.test(e.target.value.trim());
      if (row.kind === 'agent' && (byHand || !held.text)) { if (held.text) delete seen[row.seats[0]]; else letGo(row.seats[0]); }
      if (own && o?.write) { held.line = lineFor(row, held.text); if (byHand) offerFor(e.target, true); else sayWho(); }
      $('peek').querySelectorAll('.card p').forEach((p, i) => { p.textContent = says(all[i]); }); } }) : null,
    o && !to.length && !o.rule && !o.set ? h('p', { class: 'note', text: 'Nothing is sent. The row goes aside on this computer.' }) : null,
    dock ? [write ? null : cards, h('div', { class: 'row2' }, own && (!o || o.write) ? null : [h('button', { type: 'button', class: 'link rest', onclick: close }, atHome() ? 'Back to your message' : 'Write to ' + route.seat + ' instead', h('kbd', { text: 'Esc' })), openBtn(row)], send), row.kind === 'switch' ? h('p', { class: 'note', text: setBy(W.freeze.by, W.freeze.at) }) : own || dial ? write ? cards : null : details(row, write ? cards : null)] :
      write ? [send, out] : [cards, send, out],   // under the box, where a phone keyboard leaves it in view. Text that tz wrote is read first
    dock ? null : details(row, write ? cards : null, to.length ? pairs([...to.map(m => [m.to.seat, m.to.why]),
      ['If not running', to.some(m => m.ask) ? 'The question stays open until answered. A configured driver may start a closed seat for it' : 'It reads this on its next tz call'],
      ['Also hears it', 'Nobody else'], ['Cost', 'No wake · $0']]) : null, latest(row))];
}
const reads = seat => { const a = W.agents.find(x => x.seat === seat); return !a ? '' : asleep(seat) ? 'It is not running, and this message starts it.' : driven(a) ? 'It is quiet and may need you to open its window.' : atWork(a) ? 'It reads this on its next tz call.' : 'It is quiet, and reads this when it next runs.'; };
const chooseFrom = row => [opts(row, 'p'), h('p', { class: 'note', text: row.options.some(o => o.messages.length) ? 'Pick one to see what tz will send. Nothing goes out before that.' : 'Nothing to send from here. Open it, or set it aside.' }), mute(row) ? null : openBtn(row), details(row, latest(row))];
function linePanel() {
  if (!sel) return h('p', { class: 'note', text: order().length ? 'Choose a line, or press J.' : 'Nothing to look at. tz handles the rest.' });
  if (sel.list === 'handled') return [label('Handled without you'), h('h3', { text: plural(W.handled.length, 'thing') + ' tz did on its own' }),
    h('ul', { class: 'log' }, groups().map(g => h('li', {}, g.title, h('small', { text: [g.sub, ago(g.at) + ' · ' + g.who].filter(Boolean).join('\n') }))))];
  if (sel.list === 'sent') {
    const t = W.tracker.find(x => x.id === sel.id);
    return [label('Sent · how it landed'), h('h3', { text: t.title }), t.people.map(q => h('div', { class: 'card' }, h('div', { class: 'whom', text: q.seat }), h('div', { class: 'pips' }, pips(q)))),
      h('p', { class: 'note', text: 'Queued: a question still open. Seen: its tz call read it. Replied: it answered this message. Acted: a later record of its cites this message. Other work does not count.' }),
      t.undo ? h('button', { type: 'button', class: 'send', onclick: undo }, 'Undo', h('kbd', { text: 'U' })) :
        h('p', { class: 'note', text: t.filed || t.people.some(q => q.answer) ? ERR.stands : ERR.read })];
  }
  const row = rowOf(sel);
  if (sel.list === 'need') return [headOf(row), chooseFrom(row)];
  const a = W.agents.find(x => x.seat === sel.id), ts = a.ticks.filter(t => t.at >= W.time - W.span_s), checks = ts.filter(t => t.mark === 'check').length;
  return [label((a.kind ? a.kind + ' · ' : '') + (atWork(a) ? LIFE.active : LIFE[a.state] || a.state)), h('h3', {}, h('a', { href: '#/a/' + a.seat, title: 'Its threads and reports', text: a.seat })), h('p', { class: 'about', text: a.plan || 'No plan said.' }),
    pairs([['Last acted', since(a.acted)], ['Last ' + dur(W.span_s), ts.length ? plural(ts.length, 'act') + (checks ? ', ' + plural(checks, 'test') + ' passed' : '') : 'No acts'],
      ['Holds', a.files.length ? a.files.join('\n') : 'No files', 'files'], ...(a.after || []).map(([f, s]) => ['Goes after', s + ' on ' + f]), ...(a.before || []).map(([f, s]) => ['Goes first', 'on ' + f + ', then ' + s]), a.apart.length ? ['Also edited by', a.apart.join(', ') + ', in another checkout. It meets at the merge.'] : null].filter(Boolean)),
    driven(a) ? h('p', { class: 'note', text: 'Waiting for you to drive. ' + a.drive }) : null, hostSays(a),
    h('p', { class: 'note', text: (a.state === 'quiet' && !atWork(a) ? 'Quiet means unknown: it may sit in tz wait. It keeps its work until it answers or closes. ' : '') + 'The plan is what the agent last said. tz does not check it.' }), chooseFrom(row)];
}
function renderPeek(y) {   // y: where the page is. Returns where it belongs, which is not there once a sheet has closed
  const p = $('peek'), on = BOARD.includes(route.view) && !(W.start && !W.needs.length), over = on && sheety() && !!(held?.row || shown && sel);
  p.hidden = !on || sheety() && !over;
  document.body.classList.toggle('sheet', over); $('veil').hidden = !over; $('col').inert = $('side').inert = over;   // the page behind it takes no focus
  if (over) { p.setAttribute('role', 'dialog'); p.setAttribute('aria-modal', 'true'); back ??= y; } else { p.removeAttribute('role'); p.removeAttribute('aria-modal'); if (back !== null) { y = back; back = null; } }
  fill(p);
  return y;
}
function fill(p) {
  if (held && (held === drawn || !held.row)) return sayWho();   // the copy stays as it was drawn. An undo has none
  drawn = held;
  p.replaceChildren(...[p.hidden ? null : held ? heldPanel(held) : [leave(), linePanel()]].flat(Infinity).filter(Boolean));
}

// ---------- keys
function theme() {
  const root = document.documentElement, now = root.dataset.theme || (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  root.dataset.theme = now === 'dark' ? 'light' : 'dark'; store('tz-theme', root.dataset.theme); post('/local', 'local', { op: 'theme', name: root.dataset.theme });
}
if (['dark', 'light'].includes(store('tz-theme'))) document.documentElement.dataset.theme = store('tz-theme');
function keys() { const k = $('keys'); k.hidden = !k.hidden; $('keysBtn').setAttribute('aria-expanded', String(!k.hidden)); }
const turn = k => { const to = PAGES[(PAGES.indexOf(route.view === 'agent' ? 'agents' : route.view) + (k === 'arrowright' ? 1 : PAGES.length - 1)) % PAGES.length]; go('#/' + (PATH[to] ?? to)); };
// An agent's own page. Someone who types before the box has the keys must not end up on another page or in another agent's box,
// so no letter picks, moves, sends or leaves here: W and Enter go to the box, U takes back, and a digit picks what a line offers once a click or Tab chose it.
// Enter sends from the box and from Send, or a choice that has no box once it shows. Returns whether the key was used.
function pageKey(e, k, at, line, free) {
  const enter = k === 'enter', on = at === box(), go = at?.id === 'sendBtn', row = ['need', 'dial', 'auto'].includes(sel?.list) ? rowOf(sel) : null, choice = held.o && !held.o.write, once = f => { if (!e.repeat) f(); return true; };
  if (held.state === 'sending') return enter ? on || go || free || !!line ? once(wait) : false : k.length === 1 ? once(wait) : false;
  if (on && offer && at.selectionStart != null && offer.end !== at.selectionStart) { offer = null; drawOffer(); }   // the caret has left the name
  if (on && offer) {   // the list of agents is open: the keys are for it
    if (k === 'arrowdown' || k === 'arrowup') { offer.at = (offer.at + (k === 'arrowdown' ? 1 : offer.list.length - 1)) % offer.list.length; drawOffer(); return true; }
    if (enter && !e.shiftKey || k === 'tab' && !e.shiftKey) return once(() => pickTag(offer.at));
    if (k === 'escape') return once(() => { offer = null; drawOffer(); });
  }
  if (on || go) return k === 'escape' ? once(close) : enter && !e.shiftKey ? once(sendHeld) : false;
  if (enter && !free && !at.matches('div.line')) return false;   // on a link or a button it does what that says
  if (enter && line && !same(line, sel)) return once(() => choose(line));
  if (enter) return once(() => choice && free ? press() : row && mute(row) && openable(row) ? openRow(row) : toBox());
  if (k === 'w') return once(() => toBox(true));
  if (k === 'escape') return choice || row || held.row.kind !== 'agent' ? once(close) : false;
  if (k === 'arrowright' || k === 'arrowleft') return once(() => turn(k));   // an agent's page counts as Agents
  if (k === 'u') return once(undo);
  if (k === '?') return once(keys);
  if (/^[1-9]$/.test(k) && line && !same(line, sel)) return once(() => choose(line, false));
  if (/^[1-9]$/.test(k) && row && numbered(row)[k - 1]) return once(() => pick(row, numbered(row)[k - 1]));
  return false;
}
// Someone who types before the box has the keys can press a digit, Enter and Space. No such run of keys may turn autopilot on, so for that
// Enter only says how, and the focus never goes to the button by itself: it takes a click, or Tab to the button.
const raises = o => !!o?.set || !!o?.rule && o.rule.level !== 'ask';
// The same goes for a choice with no box to read back: "not yet" and Enter picks Yes on its Y. So Enter from the page says what the next Enter does, and any other key, a click or four seconds takes that back. Turning autopilot off takes one.
function press() {
  const { o, state } = held;
  if (raises(o)) return toast('Click Set it, or press Tab to get to it. Enter here does not ' + (o.set ? 'change this.' : 'turn this on.'));
  if (state === 'refused' || !o || o.write || o.rule && !o.messages.length || Date.now() - held.armed < 4000) return sendHeld();
  held.armed = Date.now(); toast('Press Enter again to ' + (held.who ? 'send it to ' + held.who : 'set it aside') + '.');
}
// Where the keys go when a box comes up by itself: into it when it is empty. With a draft in it the next Enter would send words that nobody just read, so there Enter only goes to the box.
const finding = () => /^(INPUT|SELECT)$/.test(document.activeElement?.tagName);   // someone types in the finder: a send that lands or fails leaves the keys there
const toEmpty = () => { (held?.o?.write && !held.text ? box() : main).focus({ preventScroll: true }); if (held?.o) held.unread = !!held.text; };   // last: the redraw may have put the keys back in the box, which counts as read
// A choice that shows gives way to the message box. W goes to it from a question too: the rest of a sentence may be on its way, and an answer can't be taken back for long.
function toBox(own) {
  if (held.o && !held.o.write || own && held.row.kind !== 'agent') { held = null; sel = order().at(-1); draw(); }
  if (held.o && box()) box().focus({ preventScroll: true }); else toast(held.note || '');
}
document.addEventListener('click', () => { if (held) held.armed = 0; }, true);
document.addEventListener('keydown', e => {
  if (held && e.key !== 'Enter') held.armed = 0;
  if (!W || drawer.open || e.metaKey || e.ctrlKey || e.altKey || e.isComposing || e.keyCode === 229) return;   // 229: Safari ends a composition with an Enter that means only that
  const at = document.activeElement, i = BOARD.indexOf(route.view), k = e.key.toLowerCase(), enter = k === 'enter';
  const line = at?.closest?.('div.line')?.s, free = !at || [document.body, main, $('peek')].includes(at);   // free: a key means the page, not a control
  if (/^(TEXTAREA|INPUT|SELECT)$/.test(at?.tagName || '') && at !== box()) return;
  if (here()) { if (pageKey(e, k, at, line, free)) e.preventDefault(); return; }
  if (i >= 0 && held) {
    const mine = free || at === box() || at.id === 'sendBtn';
    if (held.state === 'sending') { if (!enter && k.length > 1 || enter && !mine && !line) return; if (!e.repeat) wait(); }
    else if (k === 'escape') close();
    else if (enter && line) choose(line);
    else if (enter && mine && !(e.shiftKey && at === box())) { if (!e.repeat) at?.id === 'sendBtn' ? sendHeld() : press(); }
    else return;
    e.preventDefault(); return;
  }
  if (i >= 0 && e.repeat && /^(enter|[^jk ])$/.test(k)) { e.preventDefault(); return; }   // held down: what the first press showed has not been read yet
  if (i >= 0 && line && !same(line, sel) && /^([1-9]|enter|[hsuwy])$/.test(k)) { choose(line); e.preventDefault(); return; }   // the focused line comes first: show it before anything is picked
  const row = i < 0 ? null : rowOf(sel), o = /^[1-9]$/.test(k) ? row && numbered(row)[k - 1] : enter ? row?.options.find(x => x.write) : row?.options.find(x => x.key === k);
  if (enter && !free && !at.matches('div.line')) return;   // on a link or a button it does what that says
  if (k === 'escape' && !(i >= 0 && small.matches && shown)) return;
  if (k === '/' && !$('side').inert) { if (phone.matches) menu(true); $('find').focus(); }
  else if (k === '?') keys();
  else if (k === 't') theme();
  else if (k === 'a') { if (route.view === 'agents') foldAgents(); else go('#/agents'); }
  else if (i < 0) return;
  else if (k === 'escape') close();
  else if (k === 'arrowright' || k === 'arrowleft') turn(k);
  else if (k === 'j') move(1);
  else if (k === 'k') move(-1);
  else if (k === 'u') undo();
  else if (o) pick(row, o);
  else if (enter && openable(row)) openRow(row);
  else if (enter && small.matches && sel && !shown) choose(sel);
  else return;
  e.preventDefault();
});
