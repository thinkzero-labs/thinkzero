// ThinkZero Fleet view. One read (V) from /view.json. Every send is previewed first and goes from the person's seat with no wake.
'use strict';
const $ = id => document.getElementById(id);
function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'value') e.value = v;
    else if (k === 'disabled') e.disabled = !!v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const c of kids.flat(Infinity)) if (c != null && c !== false) e.append(c.nodeType ? c : document.createTextNode(String(c)));
  return e;
}
const KIND = { clash: 'Same file', handoff: 'Quiet', answer: 'Asked you', sync: 'Missed', agent: 'Agent' };
const STATE = { active: 'Active', quiet: 'Quiet · unknown', closed: 'Closed', absent: 'Not here' };
const RANK = { active: 0, quiet: 1, closed: 2, absent: 3 };
// Agents have colors by harness, as the design system's agent tokens. Unknown harness: plain ink.
const tint = a => { const m = /claude|codex|cursor|\bpi\b|shell/i.exec(a.harness || ''); return m ? 'var(--agent-' + m[0].toLowerCase() + ')' : null; };
const TABS = ['now', 'agents', 'activity'];
let V = null, sel = null, picks = {}, drafts = {}, busy = false, lastSent = null, failed = 0, all = false, tab = 'now';
try { all = localStorage.getItem('tz-view-all') === '1'; } catch { }
const ago = t => { const s = Math.max(0, Math.round(V.time - t)); return s < 60 ? s + 's ago' : s < 3600 ? Math.round(s / 60) + ' min ago' : s < 86400 ? Math.round(s / 3600) + 'h ago' : Math.round(s / 86400) + 'd ago'; };
const dur = s => s < 3600 ? Math.round(s / 60) + ' min' : Math.round(s / 360) / 10 + 'h';
const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
function toast(text) { const t = $('toast'); t.textContent = text; t.hidden = false; clearTimeout(toast.t); toast.t = setTimeout(() => { t.hidden = true; }, 3600); }

async function post(data) {
  try {
    const r = await fetch('/view', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Fleet-Action': 'view' }, body: JSON.stringify(data), signal: AbortSignal.timeout(20000) });
    let body = {};
    try { body = await r.json(); } catch { }
    return { ok: r.ok, status: r.status, ...body };
  } catch { return { ok: false, status: 0, error: 'unconfirmed' }; }
}
async function load() {
  try {
    const r = await fetch('/view.json', { cache: 'no-store', signal: AbortSignal.timeout(15000) });
    if (!r.ok) throw new Error();
    V = await r.json(); failed = 0;
    $('connDot').className = 'dot on'; $('connText').textContent = 'Live · ' + V.fleet;
  } catch {
    failed++; $('connDot').className = 'dot'; $('connText').textContent = failed > 1 ? 'Fleet unreadable' : 'Reconnecting';
  }
  if (V) render();
}

// The Loom shows who is in play: active, quiet within the window, holding files, or on the same file. The rest folds behind A.
const inPlay = a => a.state === 'active' || a.clash || a.files.length > 0 || (a.state === 'quiet' && V.time - a.acted < V.span_s);
const sorted = () => V.agents.map((a, i) => [a, i]).sort((p, q) => (q[0].clash - p[0].clash) || (RANK[p[0].state] ?? 9) - (RANK[q[0].state] ?? 9) || p[1] - q[1]).map(x => x[0]);
const shown = () => all ? sorted() : sorted().filter(inPlay);

// Handled rows the daemon wrote one per seat ("Closed gepun: closed by _tz: quiet 1h ...") read as one line per reason.
function groups() {
  const m = new Map();
  for (const x of V.handled) {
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

// Three pages, one level of detail each. Now: what needs you, what is in flight, who is working. Agents: the Loom. Activity: what you sent and what tz did.
const working = () => sorted().filter(a => a.state === 'active' || a.clash);
const inFlight = () => V.tracker.filter(t => t.people.some(p => !p.acted));
// What J and K move through on the current page.
const order = () => !V ? [] : tab === 'agents' ? shown().map(a => ({ list: 'agent', id: a.seat })) :
  tab === 'activity' ? [...V.tracker.map(t => ({ list: 'sent', id: t.id })), ...(V.handled.length ? [{ list: 'handled', id: 'all' }] : [])] :
  [...V.needs.map(r => ({ list: 'need', id: r.id })), ...inFlight().map(t => ({ list: 'sent', id: t.id })),
    ...working().map(a => ({ list: 'agent', id: a.seat })), ...(V.handled.length ? [{ list: 'handled', id: 'all' }] : [])];
function go(t) {
  if (!TABS.includes(t)) t = 'now';
  if (t === tab) return;
  tab = t; sel = null;
  if (location.hash.slice(1) !== t) history.replaceState(null, '', '#' + t);
  if (V) render();
  $('main').scrollTop = 0; window.scrollTo(0, 0);
}
const rowOf = s => !s ? null : s.list === 'need' ? V.needs.find(r => r.id === s.id) : s.list === 'agent' ? V.agents.find(a => a.seat === s.id)?.row : null;
const same = (a, b) => a && b && a.list === b.list && a.id === b.id;
function choose(s) { sel = s; render(); }
function move(d) {
  const o = order(); if (!o.length) return;
  const i = o.findIndex(x => same(x, sel));
  choose(o[i < 0 ? 0 : Math.max(0, Math.min(o.length - 1, i + d))]);
  document.querySelector('li.on')?.scrollIntoView({ block: 'nearest' });
}
function pick(row, oid) { picks[row.id] = oid; render(); }
function fold() {
  all = !all;
  try { localStorage.setItem('tz-view-all', all ? '1' : '0'); } catch { }
  render();
}

function render() {
  if (V.mode === 'demo') $('demo').hidden = false;
  if (sel && !order().some(x => same(x, sel))) sel = null;   // handled, sent, changed, folded away or on another page
  if (!sel) sel = order()[0] || null;
  for (const t of TABS) $(t).hidden = t !== tab;
  document.querySelectorAll('#nav [data-tab]').forEach(a => a.classList.toggle('here', a.dataset.tab === tab));
  const vis = shown(), work = working(), fly = inFlight(), c = V.coordinator;
  const holding = V.agents.filter(a => a.state === 'quiet' && a.files.length).length;
  $('navNeeds').textContent = V.needs.length || ''; $('navAgents').textContent = vis.length || '';
  $('navActivity').textContent = (V.tracker.length + V.handled.length) || '';
  // Now: one sentence, then only what moves.
  $('status').textContent = V.needs.length ? plural(V.needs.length, 'thing') + ' need' + (V.needs.length === 1 ? 's' : '') + ' you' : 'Nothing needs you';
  $('statusSub').replaceChildren(...[plural(work.length, 'agent') + ' working', holding ? holding + ' quiet holding work' : '', fly.length ? fly.length + ' sent, waiting to land' : '',
    V.handled.length ? plural(V.handled.length, 'thing') + ' handled without you' : '', 'coordinator ' + (c.state === 'active' ? 'active' : c.why)].filter(Boolean)
    .flatMap((x, i) => i ? [h('span', { class: 'sep', text: ' · ' }), x] : [x]));
  $('needsN').textContent = V.needs.length || '';
  $('needs').hidden = !V.needs.length;
  $('needList').replaceChildren(...V.needs.map(needRow));
  $('flight').hidden = !fly.length; $('flightN').textContent = fly.length || '';
  $('flightList').replaceChildren(...fly.map(sentRow));
  $('workingN').textContent = work.length || '';
  $('workList').replaceChildren(...(work.length ? work.map(workRow) : [h('li', { class: 'empty', text: 'Nobody is working right now.' })]));
  $('handledList').replaceChildren(...(V.handled.length ? [handledRow()] : []));
  // Agents: the Loom.
  $('agentsN').textContent = vis.length === V.agents.length ? V.agents.length : vis.length + ' of ' + V.agents.length;
  $('axis').replaceChildren(...axis());
  $('agentList').replaceChildren(...vis.map(agentRow), ...(vis.length ? [] : [h('li', { class: 'empty', text: 'Nobody acted in the last ' + dur(V.span_s) + '.' })]), ...[foldRow(vis.length)].filter(Boolean));
  // Activity: what you sent, then what tz did.
  $('sentN').textContent = V.tracker.length || '';
  $('sentList').replaceChildren(...(V.tracker.length ? V.tracker.map(sentRow) : [h('li', { class: 'empty', text: 'Nothing sent from here today.' })]));
  const gs = groups();
  $('doneN').textContent = V.handled.length || '';
  $('doneList').replaceChildren(...(gs.length ? gs.map(g => h('li', {}, h('div', { class: 'row done' }, icon('done'),
    h('div', { class: 'txt' }, h('div', { class: 'title', text: g.title }), g.sub ? h('div', { class: 'sub', text: g.sub }) : null), h('span', { class: 'when', text: ago(g.at) })))) :
    [h('li', { class: 'empty', text: 'Nothing today.' })]));
  renderPeek();
}
function workRow(a) {
  return pickable({ list: 'agent', id: a.seat }, 'work ' + (a.clash ? 'clash' : ''), icon(a.clash ? 'hot' : a.state),
    h('div', { class: 'txt' }, h('div', { class: 'title' }, a.seat, a.clash ? h('span', { class: 'kind clash', text: ' Same file' }) : null), h('div', { class: 'sub', text: a.plan || 'No plan said' })),
    h('span', { class: 'when', text: ago(a.acted) }));
}
function opts(row) {
  return h('div', { class: 'opts' }, row.options.map((o, i) => h('button', {
    type: 'button', class: 'opt' + (picks[row.id] === o.id ? ' pick' : ''), onclick: e => { e.stopPropagation(); sel = { list: row.kind === 'agent' ? 'agent' : 'need', id: row.kind === 'agent' ? row.seats[0] : row.id }; pick(row, o.id); },
  }, h('kbd', { text: o.key ? o.key.toUpperCase() : String(i + 1) }), o.label)));
}
function icon(kind) { return h('span', { class: 'ic ' + kind, 'aria-hidden': 'true' }); }
function pickable(s, cls, ...kids) {
  const tone = s.list === 'agent' ? tint(V.agents.find(a => a.seat === s.id) || {}) : null;
  const row = h('div', { class: 'row ' + cls, role: 'button', tabindex: '0', onclick: () => choose(s), onkeydown: e => { if (e.key === ' ') { e.preventDefault(); choose(s); } } }, ...kids);
  if (tone) row.style.setProperty('--a', tone);   // CSSOM, which the page's CSP allows; a style attribute it drops
  return h('li', { class: same(s, sel) ? 'on' : '' }, row);
}
function needRow(r) {
  return pickable({ list: 'need', id: r.id }, 'need' + (r.kind === 'clash' ? ' clash' : ''), icon(r.kind === 'clash' ? 'hot' : 'ring'),
    h('div', { class: 'txt' }, h('div', { class: 'title', text: r.title }), h('div', { class: 'sub' }, h('span', { class: 'kind ' + r.kind, text: KIND[r.kind] || r.kind }), r.sub)), opts(r));
}
function handledRow() {
  const g = groups();
  return pickable({ list: 'handled', id: 'all' }, 'handled', icon('done'),
    h('div', { class: 'txt one' }, h('span', { class: 'grow', text: 'Handled without you' }), h('span', { class: 'n', text: V.handled.length }), h('span', { class: 'last', text: g[0].title })),
    h('span', { class: 'when', text: ago(g[0].at) }));
}
function dot(state) { return state === 'active' ? 'on' : state === 'quiet' ? 'idle' : ''; }
function steps(p) {
  return [h('span', { class: 'step done', text: p.queued ? 'Queued' : 'Sent' }), h('span', { class: 'step' + (p.seen ? ' done' : ''), text: 'Seen' }),
    p.answer ? null : h('span', { class: 'step' + (p.replied ? ' done' : ''), text: 'Replied' }), h('span', { class: 'step' + (p.acted ? ' ok' : ''), text: 'Acted' })].filter(Boolean);
}
function sentRow(t) {
  const s = { list: 'sent', id: t.id };
  return h('li', { class: same(s, sel) ? 'on' : '' }, h('div', { class: 'row sent', role: 'button', tabindex: '0', onclick: () => choose(s) },
    icon('sent'), h('div', { class: 'txt' }, h('div', { class: 'title', text: t.title }),
      h('div', { class: 'tracks' }, t.people.map(p => h('div', { class: 'steps' }, h('span', { class: 'who', text: p.seat }), steps(p))))),
    h('div', { class: 'end' }, h('span', { class: 'when', text: ago(t.at) }),
      t.undo ? h('button', { type: 'button', class: 'undo', onclick: e => { e.stopPropagation(); undo(t.id); }, text: 'Undo' }) : null)));
}

// The Loom: one lane per agent on a shared window that ends at now. Thick runs are acts close together, the thin line spans its first to last act.
function axis() {
  const span = V.span_s, half = span / 2;
  return [h('span', { text: dur(span) + ' ago' }), h('span', { text: dur(half) + ' ago' }), h('span', { text: 'now' })];
}
function lane(a) {
  const span = V.span_s, t0 = V.time - span, x = t => Math.max(0, Math.min(100, (t - t0) / span * 100));
  const ts = a.ticks.filter(t => t.at >= t0), at = ts.map(t => t.at).sort((p, q) => p - q), gap = span / 40, bits = [];
  const seg = (kind, l, r) => { const i = h('i', { class: kind }); i.style.left = l + '%'; i.style.width = Math.max(0, r - l) + '%'; bits.push(i); };
  if (at.length) seg('idle', x(at[0]), x(a.state === 'closed' ? at[at.length - 1] : V.time));
  let s = null, e = null;
  for (const t of at) { if (s !== null && t - e <= gap) e = t; else { if (s !== null) seg('work', x(s), x(e)); s = e = t; } }
  if (s !== null) seg('work', x(s), x(e));
  for (const t of ts) if (t.mark === 'check') { const i = h('b'); i.style.left = x(t.at) + '%'; bits.push(i); }
  return h('div', { class: 'lane', 'aria-hidden': 'true' }, bits);
}
function agentRow(a) {
  const say = a.plan || (a.files.length ? 'Holds ' + plural(a.files.length, 'file') : 'No plan said');
  return pickable({ list: 'agent', id: a.seat }, 'agent ' + a.state + (a.clash ? ' clash' : ''), icon(a.clash ? 'hot' : a.state),
    h('div', { class: 'txt' }, h('div', { class: 'title', text: a.seat }), h('div', { class: 'sub', title: a.plan || '', text: say })),
    lane(a), h('span', { class: 'when', text: ago(a.acted) }));
}
function foldRow(n) {
  const rest = V.agents.length - n;
  if (!all && !rest) return null;
  const off = V.agents.filter(a => !inPlay(a)), closed = off.filter(a => a.state === 'closed').length;
  const text = all ? 'Show only agents in play' : 'Show ' + rest + ' more: ' + [closed ? closed + ' closed' : '', rest - closed ? (rest - closed) + ' quiet over ' + dur(V.span_s) : ''].filter(Boolean).join(', ');
  return h('li', { class: 'fold' }, h('button', { type: 'button', onclick: fold }, h('kbd', { text: 'A' }), text));
}

function cards(row, o) {
  if (!o) return [h('p', { class: 'note', text: 'Pick an option to see what tz will send.' })];
  if (!o.messages.length) return [h('p', { class: 'note', text: 'Nothing is sent. The row goes aside on this machine.' })];
  const text = drafts[row.id] || '';
  return o.messages.map(m => h('div', { class: 'card' }, h('div', { class: 'to', text: 'To ' + m.to.seat + (m.ask ? ' · as a question' : '') }),
    h('p', { text: row.answer ? (text.trim() || 'Your answer goes here.') : m.text })));
}
function facts(o) {
  const ms = o ? o.messages : [], asked = ms.some(m => m.ask);
  return h('dl', { class: 'facts' },
    ms.map(m => [h('dt', { text: m.to.seat }), h('dd', { text: m.to.why })]),
    h('dt', { text: 'If not running' }), h('dd', { text: asked ? 'The question stays open until answered. A configured driver may start a closed seat for it' : 'It reads this on its next tz call' }),
    h('dt', { text: 'Also hears it' }), h('dd', { text: 'Nobody else' }),
    h('dt', { text: 'Cost' }), h('dd', { text: 'No wake · $0' }));
}
function rowPeek(row, head) {
  const o = row.options.find(x => x.id === picks[row.id]);
  const ready = o && (!row.answer || (drafts[row.id] || '').trim()) && !busy;
  const box = row.answer ? h('textarea', { 'aria-label': 'Your answer', placeholder: 'Your answer', value: drafts[row.id] || '', oninput: e => { drafts[row.id] = e.target.value; const c = document.querySelectorAll('#peek .card p'); c.forEach(p => { p.textContent = e.target.value.trim() || 'Your answer goes here.'; }); $('sendBtn').disabled = !(o && e.target.value.trim()); } }) : null;
  return [head, opts(row), box,
    h('div', { class: 'label', text: 'What tz will send' }), cards(row, o), o && o.messages.length ? facts(o) : null,
    h('button', { id: 'sendBtn', type: 'button', class: 'send', disabled: !ready, onclick: send }, h('span', { text: o && !o.messages.length ? 'Set aside' : 'Send' }), h('kbd', { text: '↵' }))];
}
function renderPeek() {
  const p = $('peek'), keep = document.activeElement?.tagName === 'TEXTAREA';
  if (keep) return;   // do not wipe an answer while it is typed
  if (!sel) { p.replaceChildren(h('p', { class: 'note', text: 'Nothing to look at. tz handles the rest.' })); return; }
  if (sel.list === 'handled') {
    p.replaceChildren(h('div', { class: 'label', text: 'Handled without you' }), h('h3', { text: plural(V.handled.length, 'thing') + ' tz did on its own' }),
      h('ul', { class: 'handled' }, groups().map(g => h('li', {}, h('div', { class: 'title', text: g.title }), g.sub ? h('div', { class: 'sub', text: g.sub }) : null,
        h('div', { class: 'when', text: ago(g.at) + ' · ' + g.who })))));
    return;
  }
  if (sel.list === 'sent') {
    const t = V.tracker.find(x => x.id === sel.id);
    p.replaceChildren(h('div', { class: 'label', text: 'Sent · how it landed' }), h('h3', { text: t.title }),
      ...t.people.map(q => h('div', { class: 'card' }, h('div', { class: 'to', text: q.seat }), h('div', { class: 'steps' }, steps(q)))),
      h('p', { class: 'note', text: 'Queued: a question still open. Seen: its tz call read it. Replied: it answered this message. Acted: a later record of its cites this message. Other work does not count.' }),
      t.undo ? h('button', { type: 'button', class: 'send', onclick: () => undo(t.id) }, h('span', { text: 'Undo' }), h('kbd', { text: 'U' })) : h('p', { class: 'note', text: 'Seen, so it cannot be taken back. Send a correction instead.' }));
    return;
  }
  const row = rowOf(sel);
  if (sel.list === 'agent') {
    const a = V.agents.find(x => x.seat === sel.id), t0 = V.time - V.span_s, ts = a.ticks.filter(t => t.at >= t0), checks = ts.filter(t => t.mark === 'check').length;
    const head = [h('div', { class: 'label', text: (a.harness ? a.harness + ' · ' : '') + (STATE[a.state] || a.state) }), h('h3', { text: a.seat }),
      h('p', { class: 'sub says', text: a.plan || 'No plan said.' }),
      h('dl', { class: 'facts' }, h('dt', { text: 'Last acted' }), h('dd', { text: ago(a.acted) }),
        h('dt', { text: 'Last ' + dur(V.span_s) }), h('dd', { text: ts.length ? plural(ts.length, 'act') + (checks ? ', ' + plural(checks, 'test') + ' passed' : '') : 'No acts' }),
        h('dt', { text: 'Holds' }), h('dd', { class: a.clash ? 'files clash' : 'files', text: a.files.length ? a.files.join('\n') : 'No files' })),
      a.state === 'quiet' ? h('p', { class: 'note', text: 'Quiet means unknown: it may sit in tz wait. It keeps its work until it answers or closes.' }) : null,
      h('p', { class: 'note', text: 'The plan is what the agent last said. tz does not check it.' })];
    p.replaceChildren(...rowPeek(row, head).flat().filter(Boolean));
    return;
  }
  const head = [h('div', { class: 'label', text: KIND[row.kind] || row.kind }), h('h3', { text: row.title }), h('p', { class: 'sub', text: row.sub })];
  p.replaceChildren(...rowPeek(row, head).flat().filter(Boolean));
}

const ERR = { moved: 'That changed. Look again.', read: 'Already seen. Send a correction instead.', empty: 'Write an answer first.', invalid: 'Not sent.', unconfirmed: 'Not confirmed. Check Sent before trying again.' };
async function send() {
  const row = sel && (sel.list === 'need' || sel.list === 'agent') && rowOf(sel), oid = row && picks[row.id];
  if (!row || !oid || busy) return;
  busy = true; $('sendBtn') && ($('sendBtn').disabled = true);
  const r = await post({ op: 'send', id: row.id, option: oid, text: drafts[row.id] || '' });
  busy = false;
  if (!r.ok) { toast(ERR[r.error] || ERR.unconfirmed); return load(); }
  delete drafts[row.id]; delete picks[row.id];
  if (r.sent.length) { lastSent = row.id; toast('Sent. U takes it back until they see it.'); sel = { list: 'sent', id: row.id }; } else toast('Set aside.');
  document.activeElement?.blur();
  load();
}
async function undo(id) {
  id = id || (sel && sel.list === 'sent' ? sel.id : lastSent);
  if (!id) return;
  const r = await post({ op: 'undo', id });
  toast(r.ok ? 'Taken back. Nobody had seen it.' : ERR[r.error] || ERR.unconfirmed);
  if (r.ok && lastSent === id) lastSent = null;
  load();
}
function agentKey(oid) {
  if (!sel || sel.list !== 'agent') return;
  const row = rowOf(sel), o = row && row.options.find(x => x.id === oid);
  if (o) pick(row, o.id); else toast(oid === 'handoff' ? 'It is active. Ask it, or wait.' : 'Not offered here.');
}
function theme() {
  const root = document.documentElement, dark = matchMedia('(prefers-color-scheme: dark)').matches;
  const now = root.dataset.theme || (dark ? 'dark' : 'light'), next = now === 'dark' ? 'light' : 'dark';
  root.dataset.theme = next;
  try { localStorage.setItem('tz-theme', next); } catch { }
}
try { const t = localStorage.getItem('tz-theme'); if (t === 'dark' || t === 'light') document.documentElement.dataset.theme = t; } catch { }

document.addEventListener('keydown', e => {
  if (e.metaKey || e.ctrlKey || e.altKey || !V) return;
  const typing = /^(TEXTAREA|INPUT)$/.test(document.activeElement?.tagName || '');
  if (typing) { if (e.key === 'Enter' && (e.metaKey || !e.shiftKey)) { e.preventDefault(); send(); } else if (e.key === 'Escape') document.activeElement.blur(); return; }
  const k = e.key.toLowerCase(), row = sel && (sel.list === 'need' || sel.list === 'agent') ? rowOf(sel) : null;
  if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') go(TABS[(TABS.indexOf(tab) + (e.key === 'ArrowRight' ? 1 : TABS.length - 1)) % TABS.length]);
  else if (k === '?') keys();
  else if (k === 'j') move(1);
  else if (k === 'k') move(-1);
  else if (/^[1-9]$/.test(k) && row) { const o = row.options[+k - 1]; if (o) { pick(row, o.id); if (row.answer) document.querySelector('#peek textarea')?.focus(); } }
  else if (k === 'enter' && row) { e.preventDefault(); send(); }
  else if (k === 'u') undo();
  else if (k === 's') agentKey('sync');
  else if (k === 'h') agentKey('handoff');
  else if (k === 'a') { if (tab === 'agents') fold(); else go('agents'); }
  else if (k === 't') theme();
  else return;
  e.preventDefault();
});
function keys() { const k = $('keys'), b = $('keysBtn'); k.hidden = !k.hidden; b.setAttribute('aria-expanded', String(!k.hidden)); }
$('keysBtn').addEventListener('click', keys);
window.addEventListener('hashchange', () => go(location.hash.slice(1)));
tab = TABS.includes(location.hash.slice(1)) ? location.hash.slice(1) : 'now';
load();
setInterval(() => { if (!busy && document.visibilityState === 'visible') load(); }, 4000);
