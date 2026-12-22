'use strict';
// Now, Agents and Activity, and the panel that shows what a choice sends. fleet.js reads the log (W), routes and renders.
// What needs you is decided in needs.py. A send goes from the person's seat, with no wake.
const BOARD = ['now', 'agents', 'activity', 'agent'], PAGES = BOARD.slice(0, 3);   // PAGES: what the arrow keys go through
const KIND = { clash: 'Same file', answer: 'Asked you', record: 'Asked you', thread: 'Stopped', turn: 'Your turn', handoff: 'Quiet', sync: 'Missed', mention: 'Names you', reply: 'Replied' };
const LIFE = { active: 'Active', quiet: 'Quiet · unknown', closed: 'Closed', absent: 'Not here' };
const RANK = { active: 0, quiet: 1, closed: 2, absent: 3 };
// Agents have colors by harness, as the design system's agent tokens. Unknown harness: plain ink.
const tint = a => { const m = /claude|codex|cursor|\bpi\b|shell/i.exec(a.harness || ''); return m ? 'var(--agent-' + m[0].toLowerCase() + ')' : null; };
const dur = s => s < 3600 ? Math.round(s / 60) + ' min' : Math.round(s / 360) / 10 + 'h';
const store = (k, v) => { try { return v === undefined ? localStorage.getItem(k) : localStorage.setItem(k, v); } catch { return null; } };
let sel = null, held = null, lost = null, drawn = null, drafts = {}, all = store('tz-view-all') === '1', shown = false, back = null;   // shown: a sheet was opened on the chosen line. back: where the page was before it
// Beside the list there is room for the panel. Under this width it is a sheet over the page, and only what the person did opens it.
const small = matchMedia('(max-width:1199px)'), phone = matchMedia('(max-width:860px)');   // phone: the sidebar is a menu
small.addEventListener('change', () => { if (W && BOARD.includes(route.view)) draw(); });

// The Loom shows who is in play: active, quiet within the window, holding files, or on the same file. The rest folds behind A.
const inPlay = a => a.state === 'active' || a.clash || a.files.length > 0 || (a.state === 'quiet' && W.time - a.acted < W.span_s);
const sorted = () => W.agents.map((a, i) => [a, i]).sort((p, q) => (q[0].clash - p[0].clash) || (RANK[p[0].state] ?? 9) - (RANK[q[0].state] ?? 9) || p[1] - q[1]).map(x => x[0]);
const lanes = () => all ? sorted() : sorted().filter(inPlay);
const working = () => sorted().filter(a => a.state === 'active');
// A nudge to an agent is not a decision. It folds away, and only decisions are counted as needing the person.
const isNudge = r => r.kind === 'handoff' || r.kind === 'sync';
const decisions = () => W.needs.filter(r => !isNudge(r));
const waits = a => a.clash ? 'Same file' : decisions().some(r => r.seats.includes(a.seat)) ? 'Waits on you' : a.drive ? 'Waiting for you to drive' : a.apart.length ? 'Same file, other checkout' : '';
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
const askedBy = seat => [...decisions(), ...W.needs.filter(isNudge)].filter(r => r.seats.includes(seat));
const sentTo = seat => W.tracker.filter(t => t.people.some(p => p.seat === seat));
// ---------- one selected line, moved with J and K. When it leaves, nothing is selected until the person chooses again
const order = () => route.view === 'agent' ? [...askedBy(route.seat).map(keyOf), ...W.agents.filter(a => a.seat === route.seat).map(a => ({ list: 'agent', id: a.seat })), ...sentTo(route.seat).map(t => ({ list: 'sent', id: t.id }))] :
  route.view === 'agents' ? lanes().map(a => ({ list: 'agent', id: a.seat })) :
  route.view === 'activity' ? [...W.tracker.map(t => ({ list: 'sent', id: t.id })), ...(W.handled.length ? [{ list: 'handled', id: 'all' }] : [])] :
  [...W.needs.filter(r => ui.open.nudges || !isNudge(r)).map(keyOf), ...inFlight().map(t => ({ list: 'sent', id: t.id })),
    ...working().map(a => ({ list: 'agent', id: a.seat })), ...(W.handled.length ? [{ list: 'handled', id: 'all' }] : [])];
const keyOf = row => row.kind === 'agent' ? { list: 'agent', id: row.seats[0] } : { list: 'need', id: row.id };
const rowOf = s => !s ? null : s.list === 'need' ? W.needs.find(r => r.id === s.id) : s.list === 'agent' ? W.agents.find(a => a.seat === s.id)?.row : null;
const same = (a, b) => a && b && a.list === b.list && a.id === b.id;
const openable = r => r && (r.href || r.record);
const openRow = r => r.href ? go(r.href) : openRecord(r.record);
function settle(nav) {   // before each draw. A page opens on its first line
  if (nav && held?.state !== 'sending') { held = null; shown = false; sel = order()[0] || null; }
  else if (!order().some(x => same(x, sel)) && !(sel?.list === 'sent' && W.tracker.some(t => t.id === sel.id))) { sel = null; shown = false; }   // Agents has no sent lines, and U still works there
}
function draw() {   // now, also over a text selection that render() would wait for
  if (String(getSelection()) && main.contains(getSelection().anchorNode)) getSelection().removeAllRanges();
  render();
}
function choose(s, open = true) {
  if (held?.state === 'sending') return wait();
  held = null; sel = s; shown ||= open && small.matches; draw();
  $('peek').scrollTop = 0;
  if (small.matches && shown) $('peek').focus({ preventScroll: true });
}
function move(d) {
  const o = order(); if (!o.length) return;
  const i = o.findIndex(x => same(x, sel)), at = document.activeElement;
  choose(o[i < 0 ? 0 : Math.max(0, Math.min(o.length - 1, i + d))], false);
  const on = document.querySelector('li.on .line');
  on?.scrollIntoView({ block: 'nearest' });
  if (at && at !== document.body && at !== main && !(small.matches && shown)) on?.focus({ preventScroll: true });   // keep the focus and the selection on one line
}
function foldAgents() { all = !all; store('tz-view-all', all ? '1' : '0'); draw(); }

// ---------- the one way to send
// Picking a choice takes a copy of its row into `held`: who it goes to, its text and the person's words. The panel shows that copy
// and no refresh changes it. Only sendHeld() and undo() post, so what goes out is what the panel shows. The server refuses a row that changed.
//
//   state      Enter                         Escape              1-9 H S W Y      J K U              click
//   closed     write to the line, or open it close a sheet       hold a copy      move, take back    choose, or hold a copy
//   open       send                          close, words kept   -                -                  close, then as above
//   sending    -                             -                   -                -                  -
//   refused    go on to open, if it can      close, words kept   -                -                  close, then as above
//
// Refused: nothing is known to have gone out. The panel already shows the row as it is now, and that Enter sends nothing.
// Enter on a focused line, button or link does what that says instead. The Close button closes, and so does another page.
const flat = s => s.trim().replace(/\s+/g, ' ');   // it goes out as one line, so it shows as one
// Kept under each message it answers, so it is there when an asker joins or leaves. When two questions become one, both drafts show.
const typed = row => [...new Set(row.refs.map(r => drafts[r]).filter(Boolean))].join('\n');
const box = () => $('peek').querySelector('textarea');
const wait = () => toast('Still sending' + (held.who ? ' to ' + held.who : '') + '. That press did nothing.');
const ERR = { moved: 'It changed, so look again.', read: 'Already seen. Send a correction instead.', stands: 'An answer can’t be taken back. Send a correction instead.', empty: 'Write an answer first.', long: 'It is over 2,000 characters.', secret: 'It looks like a password or a key.', invalid: 'The server refused it.' };
const UNSURE = 'Not confirmed. Check Activity before trying again.';
function hold(row, o, note, why) {
  held = { state: note ? 'refused' : 'open', row, o, note, why: why || ' Nobody is waiting for this now.', text: o?.write ? flat(typed(row)) : '', who: o ? o.messages.map(m => m.to.seat).join(' and ') : '' };
  if (o) sel = keyOf(row);
  draw(); $('peek').scrollTop = 0;
  (box() || $('peek')).focus({ preventScroll: true });   // not on Send: Space would press it
  ($('sendBtn') || $('refused'))?.scrollIntoView({ block: 'nearest' });   // a long question can push it out of the panel
}
function pick(row, o) {
  if (held?.state === 'sending') return wait();
  const old = o.record && !(row.refs[0] in drafts) && typed(row);   // typed for a handback or a question that was replaced since
  if (old) drafts[row.refs[0]] = old;
  hold(row, o, old ? 'You wrote this before the ' + (row.kind === 'turn' ? 'handback' : 'question') + ' changed. Check that it still fits.' : '');
}
function write(seat) {
  const row = W.agents.find(a => a.seat === seat)?.row, o = row?.options.find(x => x.write);
  if (o) pick(row, o); else toast(seat + ' has closed, so nothing can be written to it.');
}
function close() {   // a sheet leaves, and the page is where it was, on the same line
  if (held?.state === 'sending') return wait();
  held = null; shown = false; draw(); home();
}
const inView = e => { const r = e?.getBoundingClientRect(); return !!r && r.top >= $('bar').getBoundingClientRect().bottom && r.bottom <= innerHeight; };   // the bar at the top of a phone covers what is under it
function home(near = true) {   // the keys go to the chosen line. After a send that is the sent line, which may be far from here
  const at = document.activeElement, on = document.querySelector('li.on .line');
  if (!BOARD.includes(route.view) || at !== box() && /^(TEXTAREA|INPUT|SELECT)$/.test(at?.tagName)) return;   // the person went on to another page, or types elsewhere
  if (near && small.matches && on && !inView(on.querySelector('.title') || on)) on.scrollIntoView({ block: 'center' });   // the list grew above it meanwhile
  (on || main).focus({ preventScroll: true });
}
async function sendHeld() {
  const c = held, { row, o, text } = c;
  if (c.state === 'sending') return wait();
  if (c.state === 'refused') return o && hold(row, o);
  if (o.write && !text) return box().focus();
  if (stale) return toast('Offline. Nothing was sent.');
  const again = lost && lost.row.id === row.id && lost.o.id === o.id && lost.text === text;   // the same send, pressed once more
  c.since = again ? lost.since : W.seq; if (again) lost = null;
  c.state = 'sending';
  for (const b of $('peek').querySelectorAll('button')) b.disabled = true;
  if (box()) box().readOnly = true;
  const r = await post('/needs', 'needs', { op: 'send', id: row.id, option: o.id, text });
  if (!r.ok && o.messages.length) lost = c;
  await refresh(true);
  if (r.ok) return sent(c, r);
  if (c.state === 'sent') return;   // found() saw it in the log
  const next = row.kind === 'agent' ? rowOf(keyOf(row)) : W.needs.find(x => x.id === row.id) || W.needs.find(x => x.refs.some(m => row.refs.includes(m)));
  const now = next?.options.find(x => x.id === o.id), note = r.error in ERR ? 'Not sent' + (c.who ? ' to ' + c.who : '') + '. ' + ERR[r.error] : UNSURE;
  if (now && o.write) { const words = typed({ refs: [...row.refs, ...next.refs] }); for (const m of next.refs) drafts[m] = words; }   // one asker may have left with its part
  toast(note);
  hold(now ? next : row, now, note, next?.kind === 'clash' && ' Part of the other choice went out. Close this to send the rest of it.');
}
// A send with no reply may still have gone. `lost` keeps it, and every read looks for it in the log: this row's messages, these words, later than the press.
function found() {
  const c = lost, t = c && W.tracker.find(t => t.id === c.row.id && c.o.messages.every(m => t.people.some(p => p.seat === m.to.seat && p.seq > c.since && p.body === m.text + (c.o.write ? c.text : ''))));
  if (t) { lost = null; sent(c, { sent: [1], filed: c.o.record && t.filed }); }
}
function sent(c, r) {
  const { row, o, text } = c, on = held && held.row?.id === row.id && (!held.o || held.o.id === o.id && held.text === text);   // still in the panel
  c.state = 'sent';
  if (flat(typed(row)) === text) for (const m of row.refs) delete drafts[m];
  if (on) { held = null; shown = false; sel = r.sent.length ? { list: 'sent', id: row.id } : null; draw(); if (small.matches) home(false); } else render();
  toast(!r.sent.length ? 'Set aside here. The fleet is unchanged.' : o.record || o.messages[0].re ? 'Answered ' + c.who + (r.filed ? ' and filed it.' : r.filed === false ? ', but it could not be filed. Other agents may ask again.' : '.') :
    on ? 'Sent to ' + c.who + '. U takes it back until they see it.' : 'Your message to ' + c.who + ' did go out.');
}
async function undo() {   // only the chosen line
  if (held || sel?.list !== 'sent') return;
  if (small.matches && !shown && !inView(document.querySelector('li.on .title'))) return choose(sel);   // off screen, or a page that lists no sent lines: show which one it is first
  held = { state: 'sending', who: W.tracker.find(t => t.id === sel.id)?.people.map(p => p.seat).join(' and ') };
  const r = await post('/needs', 'needs', { op: 'undo', id: sel.id });
  await refresh(true);
  toast(r.ok ? 'Taken back' + (held.who ? ' from ' + held.who : '') + '. Nobody had seen it.' : ERR[r.error] || UNSURE);
  held = null; draw(); if (small.matches && !shown) home();
}
// The second click of a double-click lands on whatever the first one put there, so it does nothing.
document.addEventListener('click', e => { if (e.detail > 1 && e.target.closest('#peek, .end')) { e.stopPropagation(); e.preventDefault(); } }, true);

// ---------- the three pages
function part(label, n, lines, more, head) {
  return h('section', { 'aria-label': label }, head || h('div', { class: 'sec' }, h('h2', { class: 'label', text: label }), n ? h('span', { class: 'n', text: n }) : null), h('ol', { class: 'lines' }, lines), more);
}
const blank = text => h('li', { class: 'none', text });
function viewNow() {
  const asks = decisions(), n = asks.length, work = working(), fly = inFlight(), c = W.coordinator, off = W.aside;
  const sub = [plural(work.length, 'agent') + ' working', fly.length ? fly.length + ' sent, waiting to land' : '',
    W.handled.length ? plural(W.handled.length, 'thing') + ' handled without you' : '', c ? 'coordinator ' + (c.state === 'active' ? 'active' : c.why) : ''].filter(Boolean);
  if (W.start && !n) return firstAgent(W.start);
  const restore = off.length ? btn('Restore ' + off.length + ' set aside', 'link rest', async () => { for (const id of off) await save({ op: 'aside', id, on: false }); }, { 'data-fid': 'restore' }) : null;
  return [h('h1', { id: 'status', text: n ? plural(n, 'thing') + (n === 1 ? ' needs you' : ' need you') : 'Nothing needs you' }), h('p', { id: 'statusSub', text: sub.join(' · ') }), readsFor(),
    n || restore ? part('Needs you', n, asks.map(needLine), restore) : null,
    nudgeLines(W.needs.filter(isNudge)),
    fly.length ? part('Sent, waiting to land', fly.length, fly.map(sentLine)) : null,
    part('Working now', work.length, work.length ? work.map(workLine) : blank('Nobody is working right now.')),
    requestLines(),
    W.handled.length ? h('ol', { class: 'lines' }, handledLine()) : null];
}
function nudgeLines(rows) {
  const q = rows.filter(r => r.kind === 'handoff').length, m = rows.length - q;
  return rows.length ? fold('nudges', 'Can wait', [q ? plural(q, 'quiet agent') + ' holding work' : '', m ? plural(m, 'missed change') : ''].filter(Boolean).join(', '), () => h('ol', { class: 'lines' }, rows.map(needLine))) : null;
}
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
    h('div', { id: 'legend', 'aria-hidden': 'true' }, [['work', 'working'], ['idle', 'between acts'], ['clash', 'same file'], ['pass', 'test passed'], ['now', 'now']].map(([k, t]) => h('span', { class: 'mk ' + k, text: t }))),
    h('div', { class: 'sec loomhead' }, h('h1', { class: 'label' }, 'Agents ', h('span', { class: 'n', text: vis.length === n ? n : vis.length + ' of ' + n })),
      h('span', { id: 'axis', 'aria-hidden': 'true' }, [dur(W.span_s) + ' ago', dur(half) + ' ago', 'now'].map(text => h('span', { text })))))];
}
function viewActivity() {
  const s = sumOf(''), gs = groups();
  return [h('h1', { class: 'say', text: s ? s.headline : 'Activity' }), provenance(''),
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
const numbered = row => row.options.filter(o => !o.key);   // a choice with its own letter takes no number, so 1 means Answer with or without a Yes
const mute = row => row.options.every(o => o.id === 'skip');   // nothing to send: what helps is to open it
function opts(row, where) {   // the main action always shows. Set aside comes with the chosen or pointed-at line
  return h('div', { class: 'opts' }, mute(row) && openable(row) ? h('button', { type: 'button', class: 'opt', 'data-fid': where + row.id + 'open', onclick: e => { e.stopPropagation(); openRow(row); } }, h('kbd', { text: '↵' }), 'Open') : null,
    row.options.map(o => h('button', { type: 'button', class: 'opt' + (o.id === 'skip' ? ' skip' : '') + (held?.o?.id === o.id && held.row.id === row.id ? ' pick' : ''), 'data-fid': where + row.id + o.id,
      onclick: e => { e.stopPropagation(); pick(row, o); } }, h('kbd', { text: o.key ? o.key.toUpperCase() : String(numbered(row).indexOf(o) + 1) }), o.label)));
}
const needLine = r => pickable(keyOf(r), 'need' + (r.kind === 'clash' ? ' clash' : ''), icon(r.kind === 'clash' ? 'hot' : r.kind === 'reply' ? 'done' : 'ring'),
  txt(r.title, h('span', { class: 'kind ' + r.kind, text: kindOf(r) }), [r.project, r.sub, ago(r.at)].filter(Boolean).join(' · ')), opts(r, 'l'));
const doing = a => a.plan || (a.files.length ? 'Holds ' + a.files[0] + (a.files.length > 1 ? ' and ' + (a.files.length - 1) + ' more' : '') : 'No plan said');
const who = a => txt([a.seat, waits(a) ? h('span', { class: 'kind' + (a.clash ? ' clash' : ''), text: waits(a) }) : null], doing(a));
const workLine = a => pickable({ list: 'agent', id: a.seat }, 'work' + (a.clash ? ' clash' : ''), icon(a.clash ? 'hot' : a.state),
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
const agentLine = a => pickable({ list: 'agent', id: a.seat }, 'agent ' + a.state + (a.clash ? ' clash' : ''), icon(a.clash ? 'hot' : a.state),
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
const kindOf = row => (KIND[row.kind] || row.kind) + (row.asks?.kind ? ' · ' + row.asks.kind : '');
function latest(row) {   // what its agent last reported, to answer or write from
  const said = !['answer', 'turn', 'agent'].includes(row.kind) ? [] : row.seats.map(s => W.changes.find(c => c.seat === s)).filter(Boolean);
  return said.map(r => [label('Latest from ' + r.seat), factOf(r)]);
}
function headOf(row) {
  const a = row.asks, says = a ? a.text : row.record && cut(row.record.body, 600);
  return [label(row.kind === 'agent' ? 'Agent' : kindOf(row)), h('h3', { text: row.title }), a ? null : h('p', { class: 'about', text: row.sub }), says ? h('div', { class: 'says' }, rich(says)) : null,
    a && (a.kind || a.recommend || a.undo) ? pairs([['Suggests', a.recommend || 'Nothing. It leaves the choice to you'], ['To undo', a.undo || 'It did not say how']]) : null];
}
const openBtn = row => openable(row) ? btn('Open it', 'link rest', () => openRow(row)) : null;
function heldPanel({ state, row, o, note, why }) {
  const to = o?.messages || [], write = o ? o.write : !!typed(row), all = [...to, ...o?.record ? [o.record] : []], says = m => write ? (m.text || '') + (held.text || NO_WORDS) : m.text, name = row.kind === 'agent' ? 'Your message' : 'Your answer';
  const plain = write && all.every(m => m.to && !m.text && !m.ask);   // only the person's own words go out, and the box shows them
  const cards = to.length > 0 && !plain && [label('What tz will send'), all.map(m => h('div', { class: 'card' }, h('div', { class: 'whom', text: m.to ? 'To ' + m.to.seat + (m.ask ? ' · as a question' : '') : 'Filed as ' + m.key }), h('p', { text: says(m) })))];
  const send = o && h('button', { type: 'button', class: 'send', id: 'sendBtn', onclick: sendHeld }, state === 'refused' ? 'Go on' : to.length ? 'Send' : 'Set aside', h('kbd', { text: '↵' }));
  const out = h('div', { class: 'out' }, h('button', { type: 'button', class: 'link rest', onclick: close }, 'Close', h('kbd', { text: 'Esc' })), openBtn(row));
  return [leave(), headOf(row), note ? h('p', { class: 'note', id: 'refused', role: 'alert', text: note + (o ? '' : why + (write ? ' Copy your words if you need them.' : '')) }) : null,
    o && plain ? h('p', { class: 'goes' }, 'Goes to ', to.map((m, i) => [i ? ' and ' : '', h('b', { text: m.to.seat })]), h('span', { text: ', as one line', hidden: !/\n/.test(typed(row).trim()) })) : null,
    write ? h('textarea', { 'aria-label': name, placeholder: name, maxlength: 2000, value: typed(row), readonly: !o, oninput: e => {
      for (const m of row.refs) drafts[m] = e.target.value;
      held.text = flat(e.target.value); const line = $('peek').querySelector('.goes span'); if (line) line.hidden = !/\n/.test(e.target.value.trim());
      $('peek').querySelectorAll('.card p').forEach((p, i) => { p.textContent = says(all[i]); }); } }) : null,
    o && !to.length ? h('p', { class: 'note', text: 'Nothing is sent. The row goes aside on this computer.' }) : null,
    write ? [send, out, cards] : [cards, send, out],   // under the box, where a phone keyboard leaves it in view. Text that tz wrote is read first
    to.length ? pairs([...to.map(m => [m.to.seat, m.to.why]),
      ['If not running', to.some(m => m.ask) ? 'The question stays open until answered. A configured driver may start a closed seat for it' : 'It reads this on its next tz call'],
      ['Also hears it', 'Nobody else'], ['Cost', 'No wake · $0']]) : null, latest(row)];
}
const chooseFrom = row => [opts(row, 'p'), h('p', { class: 'note', text: row.options.some(o => o.messages.length) ? 'Pick one to see what tz will send. Nothing goes out before that.' : 'Nothing to send from here. Open it, or set it aside.' }), mute(row) ? null : openBtn(row), latest(row)];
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
  return [label((a.harness ? a.harness + ' · ' : '') + (LIFE[a.state] || a.state)), h('h3', {}, h('a', { href: '#/a/' + a.seat, title: 'Its threads and reports', text: a.seat })), h('p', { class: 'about', text: a.plan || 'No plan said.' }),
    pairs([['Last acted', since(a.acted)], ['Last ' + dur(W.span_s), ts.length ? plural(ts.length, 'act') + (checks ? ', ' + plural(checks, 'test') + ' passed' : '') : 'No acts'],
      ['Holds', a.files.length ? a.files.join('\n') : 'No files', a.clash ? 'files clash' : 'files'], a.apart.length ? ['Also edited by', a.apart.join(', ') + ', in another checkout. It meets at the merge.'] : null].filter(Boolean)),
    a.drive ? h('p', { class: 'note', text: 'Waiting for you to drive. ' + a.drive }) : null,
    h('p', { class: 'note', text: (a.state === 'quiet' ? 'Quiet means unknown: it may sit in tz wait. It keeps its work until it answers or closes. ' : '') + 'The plan is what the agent last said. tz does not check it.' }), chooseFrom(row)];
}
function renderPeek(y) {   // y: where the page is. Returns where it belongs, which is not there once a sheet has closed
  const p = $('peek'), on = BOARD.includes(route.view) && !(W.start && !W.needs.length), over = on && small.matches && !!(held?.row || shown && sel);
  p.hidden = !on || small.matches && !over;
  document.body.classList.toggle('sheet', over); $('veil').hidden = !over; $('col').inert = $('side').inert = over;   // the page behind it takes no focus
  if (over) { p.setAttribute('role', 'dialog'); p.setAttribute('aria-modal', 'true'); back ??= y; } else { p.removeAttribute('role'); p.removeAttribute('aria-modal'); if (back !== null) { y = back; back = null; } }
  fill(p);
  return y;
}
function fill(p) {
  if (held && (held === drawn || !held.row)) return;   // the copy stays as it was drawn. An undo has none
  drawn = held;
  p.replaceChildren(...[p.hidden ? null : held ? heldPanel(held) : [leave(), linePanel()]].flat(Infinity).filter(Boolean));
}

// ---------- keys
function theme() {
  const root = document.documentElement, now = root.dataset.theme || (matchMedia('(prefers-color-scheme: light)').matches ? 'light' : 'dark');
  root.dataset.theme = now === 'dark' ? 'light' : 'dark'; store('tz-theme', root.dataset.theme);
}
if (['dark', 'light'].includes(store('tz-theme'))) document.documentElement.dataset.theme = store('tz-theme');
function keys() { const k = $('keys'); k.hidden = !k.hidden; $('keysBtn').setAttribute('aria-expanded', String(!k.hidden)); }
document.addEventListener('keydown', e => {
  if (!W || drawer.open || e.metaKey || e.ctrlKey || e.altKey || e.isComposing || e.keyCode === 229) return;   // 229: Safari ends a composition with an Enter that means only that
  const at = document.activeElement, i = BOARD.indexOf(route.view), k = e.key.toLowerCase(), enter = k === 'enter';
  const line = at?.closest?.('div.line')?.s, free = !at || [document.body, main, $('peek')].includes(at);   // free: a key means the page, not a control
  if (/^(TEXTAREA|INPUT|SELECT)$/.test(at?.tagName || '') && at !== box()) return;
  if (i >= 0 && held) {
    const mine = free || at === box() || at.id === 'sendBtn';
    if (held.state === 'sending') { if (!enter && k.length > 1 || enter && !mine && !line) return; if (!e.repeat) wait(); }
    else if (k === 'escape') close();
    else if (enter && line) choose(line);
    else if (enter && mine && !(e.shiftKey && at === box())) { if (!e.repeat) sendHeld(); }
    else return;
    e.preventDefault(); return;
  }
  if (i >= 0 && e.repeat && /^(enter|[^jk ])$/.test(k)) { e.preventDefault(); return; }   // held down: what the first press showed has not been read yet
  if (route.view === 'agent' && k === 'w') { write(route.seat); e.preventDefault(); return; }   // this page is one agent's, so W writes to it from any line
  if (i >= 0 && line && !same(line, sel) && /^([1-9]|enter|[hsuwy])$/.test(k)) { choose(line); e.preventDefault(); return; }   // the focused line comes first: show it before anything is picked
  const row = i < 0 ? null : rowOf(sel), o = /^[1-9]$/.test(k) ? row && numbered(row)[k - 1] : enter ? row?.options.find(x => x.write) : row?.options.find(x => x.key === k);
  if (enter && !free && !at.matches('div.line')) return;   // on a link or a button it does what that says
  if (k === 'escape' && !(i >= 0 && small.matches && shown)) return;
  if (k === '/' && !$('side').inert) { if (phone.matches) menu(true); $('find').focus(); }
  else if (k === '?') keys();
  else if (k === 't') theme();
  else if (k === 'a' && route.view !== 'agent') { if (route.view === 'agents') foldAgents(); else go('#/agents'); }   // off on an agent's page, where a letter is likely the start of a message
  else if (i < 0) return;
  else if (k === 'escape') close();
  else if (k === 'arrowright' || k === 'arrowleft') go('#/' + PAGES[((i === 3 ? 1 : i) + (k === 'arrowright' ? 1 : 2)) % 3].replace('now', ''));   // an agent's own page counts as Agents
  else if (k === 'j') move(1);
  else if (k === 'k') move(-1);
  else if (k === 'u') undo();
  else if (o) pick(row, o);
  else if (enter && openable(row)) openRow(row);
  else if (enter && small.matches && sel && !shown) choose(sel);
  else return;
  e.preventDefault();
});
