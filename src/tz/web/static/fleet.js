'use strict';
// ThinkZero fleet UI. One snapshot (W) from /live.json, one route, one draft. board.js draws Now, Agents and Activity.
const $ = id => document.getElementById(id);
const main = $('main'), drawer = $('drawer');

function h(tag, props, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(props || {})) {
    if (v == null || v === false) continue;
    if (k === 'class') e.className = v;
    else if (k === 'text') e.textContent = v;
    else if (k.startsWith('on')) e.addEventListener(k.slice(2), v);
    else if (k === 'value') e.value = v;
    else if (k === 'checked' || k === 'disabled' || k === 'hidden') e[k] = !!v;
    else e.setAttribute(k, v === true ? '' : v);
  }
  for (const kid of kids.flat(Infinity)) if (kid != null && kid !== false) e.append(kid.nodeType ? kid : String(kid));
  return e;
}
const btn = (text, cls, onclick, props) => h('button', { type: 'button', class: cls, text, onclick, ...props });

let W = null, RX = {}, IX = new Map(), KEYS = new Map(), BYSEQ = new Map();
let stale = true, busy = null, again = false, asking = false, lastOk = 0, lastTry = 0, took = 0, lastRender = 0, pending = false, picked = 0, toastTimer;
let route = parse();
// Looked up by project, seat and record names, so no inherited names like constructor.
const bare = o => Object.assign(Object.create(null), o);
const ui = { open: bare(), earlier: false, goal: null, verify: null, handoff: bare(), switching: null, sending: false, shown: null };
let draft = null;
try { draft = JSON.parse(sessionStorage.getItem('tz.fleet.draft')); } catch { draft = null; }

const STATE = { queued: 'Queued', read: 'Read', replied: 'Replied', verified: 'Verified', undelivered: 'Seat closed', unmatched: 'Unmatched reply', cancelled: 'Cancelled' };
const TONE = { queued: 'wait', read: 'wait', replied: 'ok', verified: 'done', undelivered: 'bad', unmatched: 'bad', cancelled: '' };
const SEAT = { running: 'Wrote in the last 5 minutes', quiet: 'Quiet', waiting: 'Waiting on you', assigned: 'Has an assignment', blocked: 'Waiting on another agent', finished: 'Finished', closed: 'Seat closed', 'has mail': 'Quiet, has mail' };

// ---------- time and names
const fmt = (sec, o) => new Date(sec * 1000).toLocaleString('en-US', o);
const clock = sec => fmt(sec, { hour: 'numeric', minute: '2-digit' });
const day = sec => fmt(sec, { month: 'short', day: 'numeric' });
const when = sec => new Date(sec * 1000).toDateString() === new Date(W.time * 1000).toDateString() ? clock(sec) : day(sec) + ', ' + clock(sec);
function ago(t) {
  if (!t) return '';
  const a = Math.max(0, Math.floor(W.time - t));
  return a < 60 ? 'now' : a < 3600 ? Math.floor(a / 60) + 'm' : a < 86400 ? Math.floor(a / 3600) + 'h' : day(t);
}
const since = t => { const a = ago(t); return a === 'now' ? 'just now' : /\d[mh]$/.test(a) ? a + ' ago' : 'on ' + a; };
const plural = (n, w) => n + ' ' + w + (n === 1 ? '' : 's');
const seatOf = id => W.seats.find(s => s.seat === id) || { seat: id, name: id === 'tz' ? 'tz' : id, harness: '', state: 'quiet', closed: '', at: 0 };
const nameOf = id => seatOf(id).name;
const harnessOf = id => seatOf(id).harness || 'Harness unknown';
const projectOf = name => W.projects.find(p => p.name === name) || { name, threads: 0, goal: null, coordinator: '', since: 0 };
const coordinatorOf = name => projectOf(name).coordinator || W.me;
// No agent has offered to coordinate, so the person does and asks agents directly.
const solo = name => coordinatorOf(name) === W.me;
const esc = s => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
const addr = mid => 'tz://' + W.fleet + '/msg/' + mid;
function avatar(id, size) {
  const n = nameOf(id);
  let x = 0;
  for (const c of id) x = (x * 31 + c.charCodeAt(0)) % 6;
  return h('span', { class: 'avatar c' + x + (size ? ' ' + size : ''), 'aria-hidden': 'true', text: n[0].toUpperCase() });
}
const chip = (state, extra) => h('span', { class: 'chip ' + TONE[state], text: STATE[state] + (extra ? ' · ' + extra : '') });
const strip = body => body.replace(RX.regarding, '').replace(RX.forked, '');

// ---------- summaries, written by agents and shown with their sources
const NS = 'http://www.w3.org/2000/svg';
function sv(tag, attrs, ...kids) {
  const e = document.createElementNS(NS, tag);
  for (const [k, v] of Object.entries(attrs || {})) if (v != null && v !== false) { if (k === 'text') e.textContent = v; else e.setAttribute(k, v); }
  e.append(...kids.flat(Infinity).filter(Boolean));
  return e;
}
const entered = e => e.key === 'Enter' && !e.isComposing && e.keyCode !== 229;   // 229: Safari ends a composition with an Enter that means only that
const cut = (t, n) => t.length > n ? t.slice(0, n - 1).trimEnd() + '…' : t;
// Rows of the one needs list, without plain replies: a reply waits for a check, it does not block anyone.
const pressing = f => W.needs.filter(r => r.kind !== 'reply' && !r.unclear && f(r));
const sumOf = name => W.summaries[name || ''] || null;
function openKey(key) {
  const r = KEYS.get(key);
  if (r) return openRecord(r);
  const cmd = 'tz get ' + key + ' --full', b = btn('Copy command', 'btn', () => copy(cmd, b));
  ui.shown = null;
  sheet(h('div', { class: 'label', text: 'Record' }), h('h2', { text: key }),
    h('p', { class: 'note', text: 'This record is older than the page keeps. The command prints it.' }), h('code', { text: cmd }), h('div', { class: 'actions' }, b));
}
// The coordinator keeps summaries fresh. The fleet summary goes to the first project's coordinator.
// The person's own line to a project's coordinator. It is a thread like any other, sent in their name.
const lineOf = name => W.threads.find(t => t.line && t.project === name);
const lineHref = name => { const t = lineOf(name); return t ? '#/t/' + t.id : '#/p/' + name + '/tell'; };
const workOf = name => W.threads.filter(t => t.project === name && !t.line);
const WAKE = { failed: 'resume failed', working: 'still working', lost: 'driver lost' };
const tagOf = t => WAKE[t.wake] || (t.stale ? ago(t.items.findLast(i => i.kind === 'request').at) : '');
const keeperOf = name => coordinatorOf(name || (W.projects.find(p => p.threads) || {}).name || '');
function summaryAsk(name) {
  const s = sumOf(name), k = keeperOf(name), mine = k === W.me;
  return (mine ? '' : nameOf(k) + ' (' + k + '), you coordinate ' + (name || 'the fleet') + ', so the summary is yours to keep fresh. Replace it when a handback lands.\n')
    + 'Write a fresh summary of ' + (name || 'the whole fleet') + ' on fleet ' + W.fleet + (s ? ', covering what changed since log #' + s.seq : '') + '.\n'
    + 'Store it as JSON under your own key, since only a key’s author can replace it: tz put summary/' + (name ? name.toLowerCase() : 'fleet') + '/' + (mine ? '<your seat>' : k) + ' --file <file> --notify none\n'
    + 'Shape: {"headline": "one or two short sentences", "done": [{"text": "...", "cite": "<record key>"}], "next": [{"text": "...", "who": "<seat>", "cite": "<record key>"}]}\n'
    + 'At most 6 done and 3 next, oldest first. Cite a record for every line you can. A line with no cite shows as "no source".';
}
function provenance(name) {
  const s = sumOf(name), k = keeperOf(name), me = k === W.me, mine = s && s.seat === k;
  const b = btn((s ? 'Copy refresh request' : 'Copy summary request') + (me ? '' : ' for ' + nameOf(k)), 'link', () => copy(summaryAsk(name), b), { 'data-fid': 'sum' + name,
    title: (me ? 'An agent writes the summary.' : 'The coordinator keeps summaries fresh.') + ' This page cannot write or send one. Paste the request into ' + (me ? 'an agent' : nameOf(k)) + '’s session.' });
  return h('p', { class: 'prov' + (s && s.newer ? ' old' : '') },
    s ? [h('span', { class: 'tag', text: 'AI summary' }), h('span', { text: nameOf(s.seat) + (me ? '' : mine ? ', coordinator' : ', not the coordinator') + ' · ' + since(s.at) }), h('span', { class: 'fresh', text: s.newer ? plural(s.newer, 'newer report') : 'up to date' })]
      : h('span', { class: 'tag', text: 'No AI summary yet' }), b);
}
// Done, then what needs the person, then next. A done line opens the record it cites.
function timeline(name, needs) {
  const s = sumOf(name);
  const done = s ? s.done : W.changes.filter(c => !name || c.channel === name).slice(0, 4).reverse().map(c => ({ text: c.title, cite: c.key, at: c.at, by: c.name }));
  let last = 0;
  const sorted = done.map((x, i) => ({ x, i, k: last = x.at || last })).sort((a, b) => a.k - b.k || a.i - b.i).map(o => o.x);
  const li = (cls, body, meta, act) => {
    const e = typeof act === 'string' ? h('a', { class: 'step', href: act }) : act ? btn('', 'step', act) : h('div', { class: 'step' });
    e.append(h('b', { text: body }), h('small', {}, meta));
    return h('li', { class: cls }, e);
  };
  if (!done.length && !needs.length && !(s && s.next.length)) return h('p', { class: 'empty', text: 'Nothing recorded yet.' });
  return h('ol', { class: 'tl' },
    sorted.map(x => li('done', x.text, x.cite ? [when(x.at), x.by].filter(Boolean).join(' · ') : h('span', { class: 'tag', text: 'no source' }), x.cite ? () => openKey(x.cite) : null)),
    needs.map(a => li('need', a.title, 'Needs you · ' + a.sub, () => openRow(a))),
    (s ? s.next : []).map(x => li('next', x.text, ['Next', x.who].filter(Boolean).join(' · '), x.cite ? () => openKey(x.cite) : null)));
}
// The coordinator in the middle, one square per thread. Ember means it needs the person.
const sq = (x, y, r, name) => sv('rect', { x: x - r, y: y - r, width: 2 * r, height: 2 * r, rx: 2, class: name });
function fleetMap(project) {
  const c = coordinatorOf(project.name), mine = workOf(project.name);
  const tone = t => pressing(q => q.href === '#/t/' + t.id).length ? 'need' : { verified: 'done', replied: 'ok', undelivered: 'off', unmatched: 'off', cancelled: 'off' }[t.state] || 'wait';
  const me = c === W.me, line = lineOf(project.name), you = line ? 'You and ' + nameOf(c) + ', ' + STATE[line.state] : 'Message ' + nameOf(c);
  const shown = mine.slice(0, 6), n = shown.length, cx = 180, cy = 104, lines = [], nodes = [];
  shown.forEach((t, i) => {
    const a = (25 + (i + .5) * 130 / n) * Math.PI / 180, x = Math.round(cx + 122 * Math.cos(a)), y = Math.round(cy + 86 * Math.sin(a));
    const k = tone(t);
    const say = nameOf(t.seat) + ', ' + t.title + ', ' + (k === 'need' ? 'needs you, ' : '') + STATE[t.state];
    lines.push(sv('line', { x1: cx, y1: cy, x2: x, y2: y, class: 'ln ' + k }));
    if (k === 'need') lines.push(sq(x, y, 9, 'halo'));
    nodes.push(sv('a', { href: '#/t/' + t.id, class: 'nd ' + k, 'aria-label': say }, sv('title', { text: say }), sq(x, y, 8, 'pt'),
      sv('text', { x, y: y + 26, 'text-anchor': 'middle', class: 'lb', text: cut(nameOf(t.seat), 16) }),
      n <= 3 ? sv('text', { x, y: y + 41, 'text-anchor': 'middle', class: 'sub', text: cut(t.title, 20) }) : null));
  });
  const hub = [sq(cx, cy, 17), sv('text', { x: cx, y: cy + 4.5, 'text-anchor': 'middle', class: 'in', text: nameOf(c)[0].toUpperCase() }),
    sv('text', { x: cx + 27, y: cy - 1, class: 'lb', text: cut(nameOf(c), 16) }), sv('text', { x: cx + 27, y: cy + 14, class: 'sub', text: 'Coordinator' })];
  return sv('svg', { class: 'map', viewBox: (me ? '0 64 360 ' : '0 0 360 ') + ((n ? 240 : 140) - (me ? 64 : 0)), role: 'group', 'aria-label': project.name + ': ' + (me ? 'you coordinate ' : nameOf(c) + ' coordinates ') + plural(mine.length, 'thread') },
    me ? null : sv('line', { x1: cx, y1: 30, x2: cx, y2: cy, class: 'ln' + (line ? ' ' + tone(line) : '') }), lines,
    me ? null : sv('a', { href: lineHref(project.name), class: 'me' + (line ? ' ' + tone(line) : ''), 'aria-label': you }, sv('title', { text: you }), sq(cx, 24, 12, 'hit'), sq(cx, 24, 6, 'you'), sv('text', { x: cx + 14, y: 28, class: 'sub', text: 'You' })),
    me ? sv('g', { class: 'hub' }, hub) : sv('a', { href: '#/a/' + c, class: 'hub', 'aria-label': nameOf(c) + ', coordinator' }, hub),
    nodes, mine.length > 6 ? sv('text', { x: cx, y: 236, 'text-anchor': 'middle', class: 'sub', text: '+' + (mine.length - 6) + ' more' }) : null);
}
const legend = () => h('p', { class: 'legend' }, [['ask', 'needs you'], ['ok', 'answered'], ['ring', 'waiting on the agent']].map(([c, t]) => h('span', {}, h('span', { class: 'dot ' + c }), t)));
function fold(key, label, note, body) {
  const on = !!ui.open[key], b = btn('', 'fold', () => { ui.open[key] = !on; render(); }, { 'aria-expanded': String(on), 'data-fid': key });
  b.append(h('span', { class: 'label', text: label }), h('small', { text: note }));
  return h('section', { class: 'folded' }, b, on ? body() : null);
}

function toast(text, c) {   // c: an answer that can still be taken back. That stays until it goes
  const t = $('toast');
  t.replaceChildren(...c ? [text, btn('Undo', 'link', () => unsend(c)), h('kbd', { text: 'U' })] : [text]); t.c = c; t.hidden = false;
  t.style.bottom = W && here() && !$('peek').hidden ? Math.round(innerHeight - $('peek').getBoundingClientRect().top) + 10 + 'px' : '';   // over the box, not on it
  clearTimeout(toastTimer); if (!c) toastTimer = setTimeout(() => t.hidden = true, 4200);
}
const untoast = c => { const t = $('toast'); if (t.c === c) t.hidden = true; };
async function copy(text, button) {
  try { await navigator.clipboard.writeText(text); if (button) { const old = button.textContent; button.textContent = 'Copied'; setTimeout(() => button.textContent = old, 1600); } else toast('Copied'); }
  catch {
    const area = h('textarea', { class: 'doc', readonly: true, 'aria-label': 'Text to copy', value: text });
    sheet(h('div', { class: 'label', text: 'Copy' }), h('h2', { text: 'Select and copy' }), h('p', { class: 'note', text: 'This browser blocked the clipboard.' }), area);
    area.focus(); area.select();
  }
}
async function post(path, action, data) {
  try {
    const r = await reach(path, { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Fleet-Action': action }, body: JSON.stringify(data), keepalive: true, signal: AbortSignal.timeout(20000) });   // keepalive: it arrives also when the tab closes now
    const body = await r.json().catch(() => { if (r.ok) throw 0; });   // taken, but by whom and how is not known
    return { ok: r.ok, status: r.status, ...body };
  } catch { return { ok: false, status: 0, error: 'unconfirmed' }; }
}
async function save(data, done) {
  const r = await post('/local', 'local', data);
  if (!r.ok) { toast('Could not save. Nothing changed.'); return false; }
  await refresh(true);
  if (done) toast(done);
  return true;
}

// ---------- routing
function parse() {
  let p = [];
  try { p = location.hash.replace(/^#\/?/, '').split('/').map(decodeURIComponent); } catch { }   // a broken link opens the home
  if (p[0] === 'p' && p[1]) return { view: p[2] === 'new' || p[2] === 'tell' ? 'compose' : p[2] === 'handoff' ? 'handoff' : 'project', project: p[1], tell: p[2] === 'tell' };
  if (p[0] === 't' && p[1]) return { view: 'thread', thread: p[1], mid: p[2] || '' };
  if (p[0] === 'r' && p[1]) return { view: 'request', thread: p[1] };
  if (p[0] === 'a' && p[1]) return { view: 'agent', seat: p[1], dial: p[1] === 'coordinator' && p[2] === 'autopilot' };
  if (p[0] === 'agents') return { view: 'agents' };
  if (p[0] === 'new') return { view: 'fresh' };
  if (p[0] === 'projects') return { view: 'projects' };
  if (p[0] === 'needs' || p[0] === 'now') return { view: 'now' };
  return p[0] === 'activity' ? { view: 'activity' } : { view: 'home', seat: 'coordinator' };
}
const go = hash => { if (location.hash === hash) { route = parse(); render(true); } else location.hash = hash; };
window.addEventListener('hashchange', () => { route = parse(); menu(false); ui.verify = ui.goal = ui.switching = null; render(true); });
function menu(open) {
  document.body.classList.toggle('menu', open);
  $('scrim').hidden = !open;
  $('menu').setAttribute('aria-expanded', String(open));
}
$('menu').onclick = () => menu(!document.body.classList.contains('menu'));
$('scrim').onclick = () => menu(false);
document.addEventListener('keydown', e => { if (e.key === 'Escape') menu(false); });

function reportRows(list, key, size, note) {
  const open = ui.open[key], shown = open ? list : list.slice(0, size);
  return [h('ul', { class: 'rows' }, shown.map(x => {
    const b = btn('', 'row', () => openRecord(x), { 'data-fid': key + x.seq });
    b.append(h('span', { class: 'grow' }, h('b', { text: x.title }), h('small', { text: [x.name, x.kind, ago(x.at), note].filter(Boolean).join(' · ') })));
    return h('li', {}, b);
  })), list.length > size ? btn(open ? 'Show fewer' : (list.length - size) + ' more', 'link more', () => { ui.open[key] = !open; render(); }) : null];
}

// ---------- evidence drawer
function sheet(...kids) {
  drawer.replaceChildren(h('div', { class: 'top' }, kids[0], btn('×', 'x', () => drawer.close(), { 'aria-label': 'Close' })), ...kids.slice(1).flat(Infinity).filter(Boolean));
  if (!drawer.open) drawer.showModal();
  drawer.scrollTop = 0;
}
drawer.addEventListener('click', e => { if (e.target === drawer) drawer.close(); });
drawer.addEventListener('close', () => { ui.shown = null; });
function openRecord(x, back) {
  ui.shown = x.seq;
  const need = W.needs.find(n => [n.record, ...n.also || []].some(r => r?.seq === x.seq));
  const links = (x.links || []).map(l => [BYSEQ.get(l.seq), l.reason]).filter(([a]) => a);
  const cmd = 'tz get ' + x.key + ' --full';
  const copyCmd = btn('Copy command', 'btn', () => copy(cmd, copyCmd));
  sheet(h('div', { class: 'label', text: need ? KIND[need.kind] + (['record', 'answer'].includes(need.kind) ? '' : ' · read from its words') : x.kind }),
    back ? btn('‹ Back', 'link', back) : null,
    h('h2', { text: x.title }),
    h('p', { class: 'quiet', text: [x.name, when(x.at), 'log #' + x.seq].join(' · ') }),
    h('div', { class: 'body' }, rich(x.body)),
    (x.references || []).map(r => [h('div', { class: 'body' }, rich(r.body)), h('code', { text: r.key })]),
    h('div', { class: 'label', text: 'Check it yourself' }),
    h('code', { text: cmd }),
    h('p', { class: 'note', text: 'This is the latest revision in the fleet log, with secrets redacted. The command prints the full record.' }),
    h('div', { class: 'actions' }, copyCmd,
      x.channel ? btn('Ask an agent', 'btn', () => { drawer.close(); startDraft({ kind: 'new', project: x.channel, title: '', body: 'Start with ' + x.key + ' (log #' + x.seq + ', ' + x.seat + ').\nCheck what still holds and what changed. Reply with evidence.' }); }) : null,
      need ? btn('Set aside', 'btn', async () => { await save({ op: 'aside', id: need.options.some(o => o.record) ? need.was.split(' ').find(w => w.endsWith(':' + x.seq)) || need.was : 'fleet:' + need.id, on: true }, 'Set aside here. The fleet is unchanged.'); drawer.close(); }) : null),
    x.channel ? h('p', { class: 'note' }, 'Filed under ', h('a', { class: 'ref', href: '#/p/' + x.channel, onclick: () => drawer.close(), text: x.channel }), ' by keyword. That is a guess, not ownership.') : null,
    links.length ? [h('div', { class: 'label', text: 'Linked in the log' }), h('ul', { class: 'rows' }, links.map(([a, reason]) => {
      const b = btn('', 'row', () => openRecord(a, () => openRecord(x, back)));
      b.append(h('span', { class: 'grow' }, h('b', { text: a.title }), h('small', { text: [a.name, reason, ago(a.at)].join(' · ') })));
      return h('li', {}, b);
    }))] : null);
}
// Turn record keys and message ids inside text into links to their evidence.
function rich(text) {
  const out = [], re = RX.token;
  let last = 0;
  for (const m of text.matchAll(re)) {
    const tok = m[0], mid = /m\d+$/.exec(tok)?.[0];
    let node = null;
    if (!tok.startsWith('tz://') && tok.includes('/')) { const r = KEYS.get(tok); if (r) node = btn(tok, 'ref', () => openRecord(r)); }
    else if (mid && IX.has(mid)) node = h('a', { class: 'ref', href: '#/t/' + IX.get(mid).t.id + '/' + mid, text: tok, onclick: () => drawer.open && drawer.close() });
    if (!node) continue;
    out.push(text.slice(last, m.index), node); last = m.index + tok.length;
  }
  out.push(text.slice(last));
  return out;
}

// What an agent wrote, with the marks agents write shown as what they mean: bold, code, headings and lists. Only text and elements made here, never HTML from the log.
// A heading needs a line after it: a report, and a message with a secret taken out, come as one line, and all of it would be the heading.
function prose(text) {
  const out = [], put = to => out.push(rich(text.slice(last, to).replace(/^([ \t]*)[-*] /gm, (all, by, i) => last + i && text[last + i - 1] !== '\n' ? all : by + '• ')));
  let last = 0;
  for (const m of text.matchAll(/^```[\w+.-]*[ \t]*\n([\s\S]*?)\n```[ \t]*$|(`{1,3})([^`\n]+)\2|(^|[^\w/*])\*\*(?=[^\s*/])([^\n]*?[^\s*])\*\*(?![\w/*])|^#{1,6} +(\S[^\n]*)(?=\n)/gm)) {
    put(m.index + (m[4] || '').length); last = m.index + m[0].length;
    const strong = m[5] || m[6], code = m[1] ?? m[3];
    out.push(strong ? h('b', {}, prose(strong)) : h('code', {}, rich(code)));
  }
  put(text.length);
  return out;
}

// ---------- sidebar: the home, Activity, and every agent once, by who must act: the person, the agent, nobody. While the finder has text, the agents that match it
// Needs you is oldest first and Working is in the order they started, so an agent keeps its place while it works. Done folds to a count, and an agent that acts again leaves it by itself.
const SHELVES = [['need', 'Needs you'], ['work', 'Working'], ['quiet', 'Quiet'], ['done', 'Done']];
const reportOf = a => W.changes.find(c => c.seat === a.seat), asksOf = a => decisions().filter(r => r.seats.includes(a.seat)).sort((x, y) => x.at - y.at);
const unclearOf = a => W.needs.some(r => r.unclear && r.seats.includes(a.seat));
// Done says only what the log shows: its seat closed, or its last report is a handback and it holds nothing. A report that may still ask the person something is not done.
const shelfOf = a => asksOf(a).length || stuck(a) ? 'need' : atWork(a) ? 'work' : !unclearOf(a) && !driven(a) && (a.state === 'closed' || !busyWith(a) && /^handback\//.test(reportOf(a)?.key || '')) ? 'done' : 'quiet';
const waitSince = a => asksOf(a)[0]?.at ?? a.host?.since ?? 0;
let laid = [], aim = false, down = false;   // laid: who stands on which shelf. aim: the pointer is in the list, so it stays as laid. down: a press is under way
function shelve() {
  if (aim) return laid.filter(x => W.agents.some(a => a.seat === x.seat));
  const on = s => W.agents.filter(a => !program(a.seat) && a.state !== 'absent' && shelfOf(a) === s);
  const by = { need: (a, b) => waitSince(a) - waitSince(b) || began(a, b), work: began, quiet: began, done: (a, b) => b.acted - a.acted || began(a, b) };
  return laid = SHELVES.flatMap(([s]) => on(s).sort(by[s]).map(a => ({ seat: a.seat, shelf: s })));
}
function renderSide() {
  if (down) return;   // a list drawn anew between press and release would lose the click
  const n = decisions().length, q = find.value.trim().toLowerCase(), fid = $('nav').contains(document.activeElement) && document.activeElement.dataset?.fid;
  const link = (href, label, on, trail) => h('a', { class: 'nav', href, 'aria-current': on ? 'page' : null, 'data-fid': 'nav' + href }, h('span', { class: 'grow', text: label }), trail);
  const face = (a, cls, asks, ...kids) => {
    const e = h('a', { class: 'nav agent ' + cls, href: '#/a/' + a.seat, 'aria-current': route.view === 'agent' && route.seat === a.seat ? 'page' : null, 'data-fid': 'side' + a.seat, title: [a.seat, a.kind, a.plan].filter(Boolean).join(': '),
      onclick: e => { if (!asks.length || e.metaKey || e.ctrlKey || e.shiftKey) return; e.preventDefault(); ui.want = keyOf(asks[0]); go('#/a/' + a.seat); } }, ...kids);   // its page opens with the box on that question
    if (tint(a)) e.style.setProperty('--a', tint(a));
    return e;
  };
  const row = (a, shelf) => {
    const asks = asksOf(a), last = reportOf(a)?.title, turned = shelf && shelf !== 'need' && shelfOf(a) === 'need';
    const doing = turned ? 'Needs you' : a.seat === HUB && dialOn() ? 'Autopilot: ' + dialSays().toLowerCase() : prompted(a) ? 'Waiting at a prompt' + satFor(a) : driven(a) ? 'Waiting for you to drive' : unclearOf(a) && shelf ? 'May need you: ' + last : shelf === 'done' ? last || LIFE[a.state] : a.plan || last || (a.files.length ? 'Holds ' + a.files[0] : LIFE[a.state]);
    return face(a, turned ? 'turned' : '', asks, icon(a.state), h('span', { class: 'grow' }, h('span', { class: 'what', text: a.seat }), h('small', { text: doing })),
      asks.length ? h('span', { class: 'count', text: asks.length, title: asks.length + ' waiting on you' }) : h('small', { text: ago(a.acted) }));
  };
  const card = a => {   // one agent that waits on the person, with what it asked first
    const asks = asksOf(a), first = asks[0];
    return face(a, 'ask', asks, h('span', { class: 'top' }, h('span', { class: 'what grow', text: a.seat }), asks.length > 1 ? h('small', { text: '+' + (asks.length - 1) + ' more' }) : null, first ? h('small', { text: ago(first.at) }) : null),
      h('span', { class: 'why', text: first ? first.title : prompted(a) ? 'Waiting at a prompt in its terminal' + satFor(a) : 'Nothing more for you here.' }));
  };
  const shelf = ([s, name], all) => {
    const list = all.filter(x => x.shelf === s).map(x => W.agents.find(a => a.seat === x.seat)), on = s !== 'done' || !!ui.open.done, unclear = s === 'need' ? W.needs.filter(r => r.unclear).length : 0;
    if (!list.length && !unclear) return null;
    const count = h('span', { text: list.length || '' });
    return [s === 'done' ? h('button', { type: 'button', class: 'label', 'aria-expanded': String(on), 'data-fid': 'done', onclick: () => { ui.open.done = !on; renderSide(); } }, h('span', { text: name }), count) : h('div', { class: 'label' }, h('span', { text: name }), s === 'need' ? null : count),
      on ? list.map(a => s === 'need' ? card(a) : row(a, s)) : null, unclear ? h('a', { class: 'nav notes', href: '#/needs', 'data-fid': 'unclearside', onclick: () => { ui.open.unclear = true; }, text: plural(unclear, 'note') + ' may need you' }) : null];
  };
  const hit = q ? sorted().filter(a => [a.seat, a.kind, a.plan, reportOf(a)?.title].join(' ').toLowerCase().includes(q)) : [], all = shelve();
  $('nav').replaceChildren(...[
    link('#/', 'Home', route.view === 'home', n ? h('span', { class: 'count', text: n, title: plural(n, 'thing') + (n === 1 ? ' needs your call' : ' need your call') }) : null),
    link('#/activity', 'Activity', route.view === 'activity'),
    q ? [h('div', { class: 'label' }, h('span', { text: 'Agents' }), h('span', { text: hit.length })), hit.length ? hit.map(a => row(a)) : h('p', { class: 'empty', text: 'No agent matches.' })] : SHELVES.map(s => shelf(s, all))].flat(Infinity).filter(Boolean));
  if (fid) document.querySelector('[data-fid="' + CSS.escape(fid) + '"]')?.focus({ preventScroll: true });
}
$('nav').addEventListener('pointerenter', () => { aim = true; });
$('nav').addEventListener('pointerleave', () => { aim = false; if (W) renderSide(); });
$('nav').addEventListener('pointerdown', () => { down = true; });
for (const k of ['pointerup', 'pointercancel', 'blur']) window.addEventListener(k, () => { if (down) setTimeout(() => { down = false; if (W) renderSide(); }, 0); });   // after the click
// The finder lists the agents that match and does nothing else. Enter opens the agent of that name, else the first whose name starts so, else the first match. Who a message goes to does not change.
const find = $('find');
find.oninput = () => { if (W) renderSide(); };
find.onkeydown = e => {
  const q = '#/a/' + find.value.trim().toLowerCase(), all = [...$('nav').querySelectorAll('a.agent')].map(a => a.getAttribute('href'));
  const first = all.find(x => x.toLowerCase() === q) ?? all.find(x => x.toLowerCase().startsWith(q)) ?? all[0];
  if (entered(e) && find.value.trim() && first) { e.preventDefault(); e.stopPropagation(); find.value = ''; go(first); }
  else if (e.key === 'Escape') { e.stopPropagation(); find.value = ''; if (W) renderSide(); find.blur(); menu(false); if (here()) toEmpty(); else if (held && BOARD.includes(route.view)) (box() || $('peek').querySelector('.rest'))?.focus(); }   // an open answer stays open. The keys go to its box, or to Close, so a stray Enter sends no choice
};

// ---------- new reports, for Activity
function newReports() {
  const since = W.local.caught && !ui.earlier;
  const changes = W.changes.filter(c => since ? c.seq > W.local.caught : c.at >= W.time - 12 * 3600);
  const groups = new Map();
  for (const c of changes) { const k = c.channel || ''; if (!groups.has(k)) groups.set(k, []); groups.get(k).push(c); }
  const order = [...W.projects.map(p => p.name).filter(n => groups.has(n)), ...(groups.has('') ? [''] : [])];
  const sinceText = since ? 'since ' + when(W.local.caught_at) : 'in the last 12 hours';
  return h('section', { 'aria-label': 'New reports' },
      h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'New reports' }),
        h('span', { class: 'actions' }, h('small', { text: sinceText }),
          W.local.caught ? btn(ui.earlier ? 'Only new' : 'Last 12 hours', 'link', () => { ui.earlier = !ui.earlier; render(); }) : null,
          btn('Catch up', 'btn', async () => { ui.earlier = false; const n = W.needs.length; if (await save({ op: 'caught', seq: W.seq })) toast('Caught up.' + (n > W.needs.length ? ' ' + plural(n - W.needs.length, 'row') + ' read from replies and handbacks left Needs you.' : '')); }, { title: 'Marks reports, replies and handbacks up to now as read. A question sent to you stays until you answer it', disabled: stale || !(changes.length || W.needs.some(r => r.kind === 'turn' || r.kind === 'reply')) || (W.local.caught && ui.earlier), 'data-fid': 'catch' }))),
      changes.length ? h('ul', { class: 'rows' }, order.map(k => {
        const list = groups.get(k), on = !!ui.open['g' + k];
        const b = btn('', 'row', () => { ui.open['g' + k] = !on; render(); }, { 'aria-expanded': String(on), 'data-fid': 'g' + k });
        b.append(h('span', { class: 'grow' }, h('b', { text: k || 'Everything else' }), h('small', { text: (k ? 'by keyword · ' : '') + cut(list[0].title, 90) })), h('span', { class: 'num', text: list.length }));
        return h('li', { class: 'grp' }, b, on ? h('div', { class: 'sub' }, reportRows(list, 'today' + k, 5), k ? h('a', { class: 'link more', href: '#/p/' + k, text: 'Open ' + k }) : null) : null);
      })) : h('p', { class: 'empty', text: since ? 'You are caught up. New reports show here.' : 'No reports in the last 12 hours.' }));
}

// ---------- project
function viewProjects() {
  const real = W.projects.filter(p => p.threads || lineOf(p.name)), topics = W.projects.filter(p => !real.includes(p));
  const row = p => { const n = pressing(r => r.project === p.name).length; return h('li', {}, h('a', { class: 'row', href: '#/p/' + p.name, 'data-fid': 'p' + p.name }, h('span', { class: 'grow' }, h('b', { text: p.name }),
    h('small', { text: [p.threads ? plural(p.threads, 'thread') : 'no threads yet', p.goal?.text].filter(Boolean).join(' · ') })), n ? h('span', { class: 'count', text: n, title: n + ' waiting on you' }) : null)); };
  return [h('div', { class: 'head' }, h('h1', { text: 'Projects' }), h('div', { class: 'actions' }, h('a', { class: 'btn primary', href: '#/new', text: 'New project' }))),
    real.length ? h('ul', { class: 'rows' }, real.map(row)) : h('p', { class: 'empty', text: 'No projects yet. A project is a goal and the threads you start under it.' }),
    topics.length ? fold('topics', 'Topics', topics.length + ' · reports matched by keyword', () => h('ul', { class: 'rows' }, topics.map(row))) : null];
}
function viewFresh() {
  const d = ui.fresh ||= { name: '', goal: '', error: '' };
  const make = async () => {
    const name = d.name.trim(), goal = d.goal.trim();
    d.error = !/^[A-Za-z][A-Za-z0-9_-]{0,23}$/.test(name) ? 'Name it in one word. Letters, numbers, dash or underscore, up to 24.'
      : W.projects.some(p => p.name.toLowerCase() === name.toLowerCase()) ? name + ' already exists.' : !goal ? 'Say what the project is for.' : '';
    if (!d.error && await save({ op: 'goal', project: name, text: goal })) { ui.fresh = null; go('#/p/' + name); return; }
    render();
  };
  const field = (label, key, max, hint) => h('label', { class: 'field' }, h('span', { text: label }),
    h('input', { type: 'text', maxlength: max, value: d[key], placeholder: hint, 'data-fid': 'fresh' + key, oninput: e => { d[key] = e.target.value; if (d.error) { d.error = ''; render(); } }, onkeydown: e => { if (entered(e)) make(); } }));
  return [h('div', { class: 'eyebrow' }, h('a', { href: '#/projects', text: '‹ Projects' })), h('h1', { text: 'New project' }),
    h('p', { class: 'lede', text: 'A name, a goal and the threads you start under it. The name and goal stay on this computer. Only a thread you review and send reaches the fleet.' }),
    field('Name', 'name', 24, 'One word'), field('Goal', 'goal', 300, 'What is this project for?'),
    h('p', { class: 'warn', role: 'alert', text: d.error }),
    h('div', { class: 'actions' }, btn('Create', 'btn primary', make, { disabled: stale, 'data-fid': 'freshgo' }), btn('Cancel', 'btn', () => { ui.fresh = null; go('#/projects'); }))];
}
function threadTree(project) {
  const mine = workOf(project.name), line = lineOf(project.name);
  const parent = t => { const hit = t.source && IX.get(t.source); return hit && hit.t.project === project.name && hit.t.id !== t.id ? hit.t.id : ''; };
  const kids = id => mine.filter(t => parent(t) === id);
  const node = t => {
    const last = t.items.at(-1), replies = t.items.filter(i => i.kind === 'reply').length, src = t.source && IX.get(t.source);
    return h('li', {},
      src ? h('div', { class: 'from' }, 'Forked from ', h('a', { class: 'ref', href: '#/t/' + src.t.id + '/' + t.source, text: nameOf(src.i.by) + '’s ' + (src.i.kind === 'reply' ? 'reply ' : 'request ') + t.source })) : null,
      h('a', { class: 'node', href: '#/t/' + t.id, 'data-fid': 'node' + t.id, title: (last.kind === 'system' ? 'tz' : nameOf(last.by)) + ': ' + strip(last.body).slice(0, 180) },
        h('b', { text: t.title }), h('span', { class: 'who', text: [nameOf(t.seat), harnessOf(t.seat), replies ? plural(replies, 'reply').replace('replys', 'replies') : '', t.sender === coordinatorOf(project.name) ? '' : t.sender === W.me ? 'sent by you' : 'sent as ' + nameOf(t.sender)].filter(Boolean).join(' · ') }),
        chip(t.state, tagOf(t))),
      kids(t.id).length ? h('ul', { class: 'kids' }, kids(t.id).map(node)) : null);
  };
  const c = coordinatorOf(project.name), me = c === W.me;
  return [h('div', { class: 'coord' }, h('span', { class: 'grow' }, h('b', { text: nameOf(c) }), h('small', { text: me ? 'You coordinate · asks go out in your name' : 'Coordinator · ' + harnessOf(c) + (project.since ? ' · since ' + when(project.since) : '') })),
    me ? null : h('a', { class: 'link', href: lineHref(project.name), 'data-fid': 'line' + project.name }, line ? ['Your thread ', chip(line.state, tagOf(line))] : 'Message ' + nameOf(c)),
    h('a', { class: 'link', href: '#/p/' + project.name + '/handoff', text: 'Hand off' })),
  mine.length ? h('ul', { class: 'kids' }, kids('').map(node)) : h('p', { class: 'empty', text: 'No threads yet. Ask an agent to start one.' })];
}
function viewProject() {
  const p = projectOf(route.project), name = p.name;
  const reports = W.changes.filter(c => c.channel === name);
  const decisions = W.decisions.filter(d => d.channel === name);
  const fact = (x, small) => { const b = btn('', 'fact', () => openRecord(x)); b.append(h('b', { text: x.title }), h('small', { text: small })); return b; };
  let goal;
  if (ui.goal != null) {
    const input = h('input', { type: 'text', maxlength: 300, value: ui.goal, 'aria-label': 'Project goal', 'data-fid': 'goal', placeholder: 'What is this project for?', oninput: e => ui.goal = e.target.value,
      onkeydown: e => { if (entered(e)) saveGoal(); if (e.key === 'Escape') { ui.goal = null; render(); } } });
    const saveGoal = async () => { if (await save({ op: 'goal', project: name, text: ui.goal.trim() })) { ui.goal = null; render(); } };
    goal = h('div', { class: 'inline' }, input, btn('Save', 'btn primary', saveGoal), btn('Cancel', 'btn', () => { ui.goal = null; render(); }));
  } else goal = p.goal ? h('div', { class: 'fact' }, h('b', { text: p.goal.text }), h('small', {}, 'Written by you, ' + day(p.goal.at) + '. ', btn('Edit', 'link', () => { ui.goal = p.goal.text; render(); }, { 'data-fid': 'goaledit' })))
    : h('div', { class: 'fact' }, h('span', { class: 'quiet', text: 'Not written. ' }), btn('Add a goal', 'link', () => { ui.goal = ''; render(); }, { 'data-fid': 'goaledit' }));
  const s = sumOf(name), mine = pressing(r => r.project === name);
  const say = s ? s.headline : reports.length ? reports[0].title : '';
  return [
    h('div', { class: 'eyebrow' }, h('a', { href: '#/projects', text: '‹ Projects' }), p.threads ? null : h('span', { class: 'tag', text: 'no threads yet' })),
    h('div', { class: 'head' }, h('h1', { text: name }),
      h('div', { class: 'actions' }, btn('New thread', 'btn primary', () => startDraft({ kind: 'new', project: name }), { disabled: stale, 'data-fid': 'new' }))),
    say ? h('p', { class: 'say', text: say }) : null,
    provenance(name),
    h('dl', { class: 'brief' },
      h('dt', { text: 'Goal' }), h('dd', {}, goal),
      h('dt', { text: 'Direction' }), h('dd', {}, decisions.length ? fact(decisions[0], 'Your words, recorded by ' + decisions[0].name + ' · ' + when(decisions[0].at)) : h('span', { class: 'quiet', text: 'No decision recorded.' }))),
    h('section', { 'aria-label': 'Threads' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Threads' })),
      p.threads ? [h('div', { class: 'clusters' }, h('figure', { class: 'cluster' }, fleetMap(p))), legend()] : null, threadTree(p)),
    h('section', { 'aria-label': 'Timeline' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Timeline' }), h('small', { text: s ? 'from the summary' : 'latest reports, by keyword' })), timeline(name, mine)),
    reports.length ? fold('r' + name, 'Reports', reports.length + ' · by keyword', () => reportRows(reports, 'p' + name, 8)) : null,
    decisions.length ? fold('d' + name, 'Decisions', decisions.length + ' · your words, as recorded', () => reportRows(decisions, 'd' + name, 5)) : null];
}

// ---------- thread
function explain(t, it) {
  const n = nameOf(t.seat), s = it.state;
  const k = it.wake ? it.wake.kind : '', at = it.wake ? clock(it.wake.at) : '';
  const wake = k === 'landed' ? ' A wake driver ran its command at ' + at + '. That shows the command exited. It does not show ' + n + ' resumed.'
    : k === 'released' ? ' A wake driver tried at ' + at + ' and its command failed. ' + n + ' did not resume.' + (it.wake.tries > 1 ? ' That was try ' + it.wake.tries + ' of 3.' : '')
    : k === 'lost' ? ' Its wake driver stopped calling at ' + at + '. The driver is lost and the wake is still open. On that seat: tz wake-driver --release'
    : k === 'offered' ? ' A wake driver took it at ' + at + ' and has not finished. That does not show ' + n + ' resumed.'
    : ' No wake driver has acted on it. ' + n + ' sees it the next time its session runs.';
  if (k === 'failed') return ['Resume failed ' + it.wake.tries + ' times.', ' Not tried again until you follow up. The request is still in the fleet log' + (s === 'read' ? ' and was read' : '') + '. ' + n + ' did not answer it.'];
  if (s === 'queued') return ['Queued ' + since(it.at) + '.', ' It is in the fleet log. ' + n + ' has not read it.' + wake];
  if (s === 'read') return ['Read, not answered.', ' ' + n + '’s session fetched this request, sent ' + since(it.at) + '. A read is not a resume.' + (it.wake ? wake : '') + (t.closed ? ' The seat has since closed.' : '')];
  if (s === 'replied' && k === 'working') return ['Acknowledged, still working.', ' ' + n + ' answered this request by name and its wake turn has not ended. A second reply may follow with the result.'];
  if (s === 'replied' && k === 'lost') return ['Acknowledged, driver lost.', ' ' + n + ' answered this request by name. Its wake driver stopped calling at ' + at + ', so the turn’s end is unknown. On that seat: tz wake-driver --release'];
  if (s === 'replied') return ['Replied.', ' ' + n + ' answered this request by name.' + (k === 'finished' ? ' Turn finished at ' + at + '.' : k === 'released' ? ' Its wake command then failed at ' + at + '.' : '') + ' Check the evidence, then mark it verified.'];
  if (s === 'verified') return ['Verified by you.', ' You checked ' + n + '’s answer.'];
  if (s === 'undelivered') return ['Seat closed.', ' ' + n + '’s seat is closed' + (t.closed ? ' (' + t.closed + ')' : '') + (it.read ? '. It read this first and did not answer. Nothing is retried.' : '. This waits unread. ' + n + ' reads it if the seat comes back. Nothing wakes a closed seat.')];
  if (s === 'unmatched') return ['Unmatched reply.', ' tz counted a message that names no request as the answer. Nothing shows here until ' + n + ' answers this request by name.'];
  return ['Cancelled.', ' This request was withdrawn.'];
}
const checkin = (t, mid) => 'Please resume your tz seat ' + t.seat + ' on fleet ' + W.fleet + '. Run tz brief and tz recv. Find ' + addr(mid) + ' from ' + t.sender + ' and answer it with tz send ' + t.sender + ' --re ' + addr(mid) + ' followed by your report.';
// Who can be asked, latest fleet write first. A closed seat cannot receive anything, so it is not offered.
const askOrder = list => list.filter(s => !seatOf(s).closed).sort((a, b) => (seatOf(b).at || 0) - (seatOf(a).at || 0) || a.localeCompare(b));
function others(t) { return askOrder(Object.keys(W.targets).filter(s => s !== t.seat && s !== coordinatorOf(t.project))); }
function forkFrom(t, it) {
  const n = nameOf(it.by), to = others(t)[0] || '';
  const reply = it.kind === 'reply';
  const head = 'Forked from ' + addr(it.mid) + ' (' + (reply ? n + '’s reply in ' : 'unanswered by ' + nameOf(t.seat) + ', seat closed, ') + t.title + ').\n';
  const ask = reply ? 'Check this independently and reply with evidence:\n' : '';
  const room = 940 - head.length - ask.length, text = strip(it.body);
  startDraft({ kind: 'fork', project: t.project, source: it.mid, seat: to, title: reply ? 'Check ' + n + '\'s reply ' + it.mid : 'Take over ' + it.mid,
    body: head + ask + (text.length > room ? text.slice(0, room - 1) + '…' : text) });
}
function viewThread() {
  const t = W.threads.find(x => x.id === route.thread);
  if (!t && ui.sought !== route.thread) { ui.sought = route.thread; refresh(true); }   // a link can be newer than the last read
  if (!t) return [h('div', { class: 'eyebrow' }, h('a', { href: '#/', text: '‹ Home' })), h('h1', { text: 'Thread not found' }), h('p', { class: 'lede', text: 'It is not in the fleet log this page can read.' })];
  const last = t.items.findLast(i => i.kind === 'request'), [lead, rest] = explain(t, last);
  const bad = ['undelivered', 'unmatched', 'cancelled'].includes(t.state), step = { queued: 0, read: 1, replied: 2, verified: 3 }[t.state] ?? 0;
  const own = t.sender === W.me, src = t.source && IX.get(t.source), current = currentOf(t);
  const forks = mid => W.threads.filter(x => x.source === mid);
  const waiting = ['queued', 'read', 'unmatched', 'undelivered'].includes(t.state);
  const check = btn('Copy check-in', 'btn', () => copy(checkin(t, t.latest), check));
  const msg = it => {
    const fid = 'm' + it.mid, long = it.body.length > 1400 && !ui.open[fid] && it !== t.items.findLast(i => i.kind === 'reply');
    const body = strip(it.body), re = RX.follows.exec(it.body)?.[1];
    const head = it.kind === 'request' ? [h('b', { text: nameOf(it.by) }), 'to ' + nameOf(t.seat)] : it.kind === 'reply' ? [h('b', { text: nameOf(it.by) }), 'answers ' + it.re] : [h('b', { text: 'tz' }), 'fleet program, not a reply'];
    let foot = null;
    if (it.kind === 'reply') {
      if (ui.verify === it.mid) {
        const note = h('input', { type: 'text', maxlength: 200, placeholder: 'What did you check? Optional.', 'aria-label': 'What you checked', 'data-fid': 'vnote', onkeydown: e => { if (entered(e)) ok.click(); } });
        const ok = btn('Mark verified', 'btn primary', async () => { if (await save({ op: 'verify', mid: it.mid, note: note.value.trim() }, 'Marked verified. Stored on this computer only.')) { ui.verify = null; render(); } });
        foot = h('div', { class: 'inline actions' }, note, ok, btn('Cancel', 'btn', () => { ui.verify = null; render(); }));
      } else foot = [it.verified ? h('div', { class: 'verified' }, '✓ Verified by you, ' + when(it.verified.at), it.verified.note ? h('span', { text: '“' + it.verified.note + '”' }) : null, btn('Undo', 'link', () => save({ op: 'unverify', mid: it.mid }))) : null,
        h('div', { class: 'actions' }, it.verified ? null : btn('Mark verified', 'btn', () => { ui.verify = it.mid; render(); }, { 'data-fid': 'v' + it.mid, disabled: stale }),
          btn('Ask another agent', 'btn', () => forkFrom(t, it), { 'data-fid': 'f' + it.mid, disabled: stale || !others(t).length, title: others(t).length ? null : 'No other open seat can be asked' }))];
    }
    return h('article', { class: 'msg ' + it.kind + (route.mid === it.mid ? ' flash' : ''), id: 'msg-' + it.mid },
      h('header', {}, head[0], h('span', { text: head[1] + ' · ' + when(it.at) }), h('span', { class: 'mid', text: it.mid }),
        re && IX.has(re) ? h('a', { class: 'ref', href: '#/t/' + t.id + '/' + re, text: 'follows ' + re }) : null,
        it.kind === 'request' && it !== last ? chip(it.state) : null),
      h('div', { class: 'body' }, rich(long ? body.slice(0, 900) + '…' : body)),
      long ? btn('Show all', 'link more', () => { ui.open[fid] = true; render(); }) : null,
      foot,
      forks(it.mid).length ? h('div', { class: 'forks' }, forks(it.mid).map(f => h('a', { href: '#/t/' + f.id }, '↳ Asked ' + nameOf(f.seat) + ':', h('b', { text: f.title }), chip(f.state)))) : null);
  };
  return [
    h('div', { class: 'eyebrow' }, h('a', { href: '#/p/' + t.project, text: '‹ ' + t.project }), src ? ['·', 'forked from', h('a', { class: 'ref', href: '#/t/' + src.t.id + '/' + t.source, text: nameOf(src.i.by) + '’s ' + (src.i.kind === 'reply' ? 'reply ' : 'request ') + t.source + ' in ' + src.t.title })] : null),
    h('h1', { text: t.title }),
    h('p', { class: 'lede' }, h('a', { class: 'ref', href: '#/a/' + t.seat, text: nameOf(t.seat) }), ' · ' + harnessOf(t.seat) + (own ? ' · sent in your name' : ' · sent as ' + nameOf(t.sender))),
    h('ol', { class: 'ladder' + (bad ? ' bad' : ''), 'aria-label': 'Delivery: ' + STATE[t.state] },
      ['Queued', 'Read', 'Replied', 'Verified'].map((label, i) => h('li', { class: (i === step ? 'on' : '') + (i < step && !bad ? ' on past' : ''), text: bad && i === 0 ? STATE[t.state] : label }))),
    h('p', { class: 'status' + (bad ? ' bad' : '') }, h('b', { text: lead }), rest),
    waiting ? h('div', { class: 'actions' }, t.state === 'undelivered' ? btn('Ask another agent', 'btn primary', () => forkFrom(t, last), { disabled: stale || !others(t).length, 'data-fid': 'reassign' }) : null, check,
      h('span', { class: 'note', text: t.state === 'undelivered' ? 'The check-in is for the seat’s own session, if you reopen it.' : 'Paste it into ' + nameOf(t.seat) + '’s session. This page cannot open it.' })) : null,
    W.mode === 'demo' ? simulate(t) : null,
    h('div', { class: 'msgs' }, t.items.map(msg)),
    composer(t, current)];
}
// ---------- requests: one row per task, its linked messages and its result
const SECTION = { review: 'Ready to review', progress: 'In progress', available: 'Available' };   // a question in a request is in Needs you
const TASKSTATE = { ready: 'Available', running: 'In progress', waiting: 'Waiting', blocked: 'Blocked', completed: 'Done', failed: 'Failed', cancelled: 'Cancelled' };
const reqOf = id => (W.requests || []).find(r => r.id === id);
function requestLines() {
  const at = r => r.section !== 'needs' ? r.section : W.needs.some(n => n.href === '#/r/' + r.id) ? '' : 'progress';   // its question is in Needs you, until that is set aside
  const live = W.requests.filter(r => SECTION[at(r)]);
  const line = r => h('li', {}, h('a', { class: 'line', href: '#/r/' + r.id, 'data-fid': 'r' + r.id }, icon(at(r) === 'review' ? 'done' : at(r) === 'progress' ? 'active' : 'ring'),
    txt(r.goal, [r.line, r.holder ? nameOf(r.holder) : '', '#' + r.id].filter(Boolean).join(' · ')), h('span', { class: 'chip ' + (r.section === 'review' ? 'ok' : ''), text: r.action })));
  return h('section', { 'aria-label': 'Requests' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Requests' }), h('span', { class: 'n', text: live.length || '' }), h('a', { class: 'link', href: '#/r/new', text: 'New request', 'data-fid': 'newreq' })),
    live.length ? null : h('p', { class: 'none', text: 'No open requests. A new request offers work to any seat, or to one you name.' }),
    Object.keys(SECTION).map(k => {
      const group = live.filter(r => at(r) === k), key = 'req' + k, open = ui.open[key];
      return group.length ? [h('h3', { class: 'group', text: SECTION[k] + ' · ' + group.length }), h('ul', { class: 'lines' }, (open ? group : group.slice(0, 3)).map(line)),
        group.length > 3 ? btn(open ? 'Show fewer' : group.length - 3 + ' more', 'link rest', () => { ui.open[key] = !open; render(); }, { 'data-fid': key + 'more' }) : null] : null;
    }));
}
function answerBox(r, it) {
  const st = (ui.answer ||= bare())[it.mid] ||= { body: '', sending: false, error: '' };
  const send = async () => {
    if (st.sending) return;
    st.sending = area.readOnly = go.disabled = true; st.error = ''; render();   // render waits while page text is selected
    const res = await post('/tasks', 'task', { op: 'answer', task: r.id, mid: it.mid, body: st.body.trim() });
    st.sending = false;
    if (!res.ok) { st.error = { stale: 'Someone already answered this. Refresh to read it.', secret: 'That looks like a secret. Nothing was sent.' }[res.error] || 'Not confirmed. Check the thread before sending again.'; render(); return; }
    delete ui.answer[it.mid]; toast('Answer sent to ' + nameOf(it.by) + ', linked to this request.'); await refresh(true);
  };
  const area = h('textarea', { maxlength: 950, placeholder: 'Your answer. It goes to ' + nameOf(it.by) + ' only and stays in this thread.', 'data-fid': 'ans' + it.mid, value: st.body, readonly: st.sending, oninput: e => { st.body = e.target.value; } });
  const go = btn(st.sending ? 'Sending…' : 'Send answer', 'btn primary', send, { disabled: st.sending || stale, 'data-fid': 'send' + it.mid });
  return h('div', { class: 'composer' }, h('label', { class: 'field' }, h('span', { text: 'Answer ' + nameOf(it.by) }), area),
    st.error ? h('p', { class: 'warn', role: 'alert', text: st.error }) : null,
    h('div', { class: 'actions' }, go));
}
function viewRequest() {
  if (route.thread === 'new') return viewNewRequest();
  const r = reqOf(route.thread);
  const back = h('div', { class: 'eyebrow' }, h('a', { href: '#/', text: '‹ Home' }));
  if (!r) return [back, h('h1', { text: 'Request not found' }), h('p', { class: 'lede', text: 'It is not in the fleet log this page can read, or it finished more than a week ago.' })];
  const DID = { add: 'offered it', take: 'took it', note: 'checkpoint', hand: 'handed it off', cancel: 'cancelled it' };
  const item = (it, top) => {
    if (it.kind === 'ask' || it.kind === 'msg') return h('article', { class: 'msg' + (it.by === W.me ? '' : ' reply'), id: 'msg-' + it.mid },
      h('header', {}, h('b', { text: nameOf(it.by) }), h('span', { text: (it.kind === 'ask' ? 'asks ' : 'to ') + nameOf(it.to) + ' · ' + when(it.at) }), h('span', { class: 'mid', text: it.mid }),
        it.open ? h('span', { class: 'chip wait', text: 'Needs your answer' }) : null),
      h('div', { class: 'body' }, rich(it.body)), it.open && top ? answerBox(r, it) : null);
    const what = it.kind === 'end' ? (it.status === 'completed' ? 'finished, result #' + it.seq : 'failed') : (DID[it.kind] || it.kind) + (it.kind === 'take' ? ', attempt ' + it.seq : '');
    return h('article', { class: 'msg system' }, h('header', {}, h('b', { text: nameOf(it.by) }), h('span', { text: what + ' · ' + when(it.at) })),
      it.body && it.kind !== 'add' ? h('div', { class: 'body' }, rich(it.body)) : null);
  };
  const keys = Object.keys(r.inputs), moved = new Map(r.drift.map(d => [d.input, d]));
  const inputs = keys.length ? h('ul', { class: 'rows inputs' }, keys.map(k => {
    const d = moved.get(k), b = btn('', 'row', () => openKey(k), { 'data-fid': 'in' + k });
    b.textContent = '';
    b.append(h('span', { class: 'dot ' + (d ? 'ask' : 'ok') }), h('span', { class: 'grow' }, h('b', { text: k }), h('small', { text: d ? 'Checked at #' + d.checked + ', now ' + (d.now ? '#' + d.now : 'withdrawn or hidden') : 'Checked at #' + r.inputs[k] + ', unchanged' })));
    return h('li', {}, b);
  })) : h('p', { class: 'note', text: r.status === 'completed' ? 'No inputs recorded.' : 'No inputs pinned yet.' });
  const result = r.status === 'completed' ? h('section', { 'aria-label': 'Result' },
    h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Result #' + r.rev }), h('small', { text: r.reviewed ? '✓ Reviewed by you' : 'Not reviewed' })),
    h('div', { class: 'msg reply' }, h('div', { class: 'body' }, rich(r.result))),
    r.drift.length ? h('p', { class: 'warn', role: 'alert', text: 'Inputs changed since this was checked. The result may still be right. Compare the inputs below, then ask for another check if needed.' }) : null,
    h('div', { class: 'actions' }, r.reviewed ? null : btn('Mark #' + r.rev + ' reviewed', 'btn primary', () => save({ op: 'review', task: r.id, rev: r.rev }, 'Reviewed #' + r.rev + '. Stored on this computer only.'), { disabled: stale, 'data-fid': 'review' }),
      btn('Copy link', 'btn', e => copy(r.address + '@' + r.rev, e.currentTarget)))) : null;
  return [
    h('div', { class: 'eyebrow' }, h('a', { href: '#/', text: '‹ Home' }), '·', 'Request ' + r.id),
    h('h1', { text: r.goal }),
    h('p', { class: 'lede', text: [TASKSTATE[r.status] || r.status, r.holder ? (r.status === 'running' ? 'held by ' : 'by ') + nameOf(r.holder) + (r.attempt ? ', attempt ' + r.attempt : '') : r.to ? 'for ' + nameOf(r.to) : 'for anyone', r.protected ? 'protected' : ''].filter(Boolean).join(' · ') }),
    r.objective !== r.goal ? h('div', { class: 'msg' }, h('div', { class: 'body' }, rich(r.objective))) : null,
    r.items.filter(i => i.open).map(i => item(i, true)),
    r.status !== 'completed' && r.drift.length ? h('p', { class: 'warn', role: 'alert', text: 'A pinned input moved. The finish will be refused until the worker checks it again.' }) : null,
    result,
    h('section', { 'aria-label': 'Inputs' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Inputs' })), inputs),
    r.status !== 'completed' ? h('div', { class: 'actions' }, btn('Copy link', 'btn', e => copy(r.address, e.currentTarget))) : null,
    h('section', { 'aria-label': 'History' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'History' })),
      h('div', { class: 'msgs hist' }, r.items.map(i => item(i, false))))];
}
function viewNewRequest() {
  const d = ui.newreq ||= { body: '', to: '', sending: false, error: '' };
  const send = async () => {
    d.sending = true; d.error = ''; render();
    const res = await post('/tasks', 'task', { op: 'offer', body: d.body.trim(), to: d.to });
    d.sending = false;
    if (!res.ok) { d.error = res.error === 'secret' ? 'That looks like a secret. Nothing was sent.' : 'Not confirmed. Check the requests on Now before sending again.'; render(); return; }
    ui.newreq = null; toast('Offered as ' + res.address.split('/').pop() + '.'); await refresh(true); go('#/r/' + res.address.split('/').pop());
  };
  const pick = h('select', { 'aria-label': 'Who takes it', 'data-fid': 'to', onchange: e => { d.to = e.target.value; render(); } },
    h('option', { value: '', text: 'Anyone', selected: !d.to }), Object.keys(W.targets).map(s => h('option', { value: s, text: W.targets[s] + (seatOf(s).closed ? ' (closed, it waits)' : ''), selected: d.to === s })));
  return [
    h('div', { class: 'eyebrow' }, h('a', { href: '#/', text: '‹ Home' })),
    h('h1', { text: 'New request' }),
    h('p', { class: 'lede', text: 'One address from the first question to the result. Any seat on any harness can take it and hand it on.' }),
    h('label', { class: 'field' }, h('span', { text: 'What should be done' }),
      h('textarea', { maxlength: 950, placeholder: 'Show the customer ID on the profile page', 'data-fid': 'goal', value: d.body, oninput: e => { d.body = e.target.value; } })),
    h('label', { class: 'field' }, h('span', { text: 'Who takes it' }), pick),
    d.error ? h('p', { class: 'warn', role: 'alert', text: d.error }) : null,
    h('div', { class: 'actions' }, btn(d.sending ? 'Offering…' : d.to ? 'Offer to ' + W.targets[d.to] : 'Offer to anyone', 'btn primary', send, { disabled: d.sending || stale, 'data-fid': 'offer' }),
      h('span', { class: 'note', text: 'Same as tz offer' + (d.to ? ' --to ' + d.to : '') + '. It shows in tz brief.' }))];
}

function simulate(t) {
  const act = (label, op) => btn(label, 'link', async () => { const r = await post('/demo', 'demo', op === 'fail' || op === 'limit' || op === 'reset' ? { op } : { op, thread: t.id }); if (!r.ok) toast('The demo refused that.'); else if (op === 'fail' || op === 'limit') toast('The next send will fail.'); await refresh(true); });
  return h('div', { class: 'sim', 'aria-label': 'Demo controls' }, 'Simulate:', act('seat reads', 'read'), act('seat replies', 'reply'), act('unrelated message', 'unrelated'), act('wake offered', 'offer'), act('driver exits', 'landed'), act('wake fails', 'release'), act('driver lost', 'lost'), act('seat closes', 'close'), act('seat rejoins', 'rejoin'), act('next send fails', 'fail'), act('wake limit', 'limit'), act('reset demo', 'reset'));
}

// ---------- compose, review, send
function startDraft(d) {
  const sender = d.sender || coordinatorOf(d.project);
  const open = askOrder(Object.keys(W.targets).filter(s => s !== sender));
  ui.pick = false;
  draft ={ kind: 'new', thread: '', seat: open[0] || '', title: '', body: '', source: '', after: '', step: 'edit', rid: '', error: '', ...d, sender };
  keep();
  if (draft.kind === 'follow') render(); else go('#/p/' + draft.project + (draft.kind === 'tell' ? '/tell' : '/new'));
}
function keep() { try { draft ? sessionStorage.setItem('tz.fleet.draft', JSON.stringify(draft)) : sessionStorage.removeItem('tz.fleet.draft'); } catch { } }
function dropDraft() { draft = null; ui.sending = false; keep(); }
const newId = () => crypto.randomUUID().replaceAll('-', '').slice(0, 16);
function payload() {
  const t = draft.thread && W.threads.find(x => x.id === draft.thread);
  const body = (t ? 'Regarding ' + addr(t.latest) + '. ' : '') + draft.body.trim();
  const id = draft.thread || draft.rid;
  return { sender: draft.sender, seat: draft.seat, title: (t ? t.title : draft.title).trim(), project: draft.project, body, rid: draft.rid, thread: id, after: t ? draft.after : '' };
}
// A thread can be followed up by whoever sent it, while that is still who speaks for the project.
const currentOf = t => t.sender !== W.me ? coordinatorOf(t.project) === t.sender : t.line || solo(t.project);
function sendable(d) {
  const t = d.thread && W.threads.find(x => x.id === d.thread);
  if (d.kind === 'follow') return !!t && currentOf(t);
  if (d.kind === 'tell') return !solo(d.project) && d.sender === W.me && d.seat === coordinatorOf(d.project);
  return d.sender === coordinatorOf(d.project);
}
function review() {
  const t = draft.thread && W.threads.find(x => x.id === draft.thread);
  draft.error = '';
  if (!sendable(draft)) { draft.error = 'Who coordinates ' + draft.project + ' changed while you wrote. Nothing was sent. Copy your text, discard this and start again.'; keep(); render(); return; }
  if (!draft.seat || !(draft.kind === 'tell' || t && t.line ? W.senders : W.targets)[draft.seat]) draft.error = 'Pick who to ask.';
  else if (seatOf(draft.seat).closed) draft.error = nameOf(draft.seat) + '’s seat is closed. It cannot receive this.';
  else if (!t && !/^[\w .,?!()&+'-]{1,68}$/.test(draft.title.trim())) draft.error = 'Give the thread a short plain title. Letters, numbers and simple punctuation.';
  else if (!draft.body.trim()) draft.error = 'Write the request.';
  else {
    if (!draft.rid) draft.rid = newId();   // one id per reviewed request, so a retry cannot send twice
    if (payload().body.length > 950) draft.error = 'Too long by ' + (payload().body.length - 950) + ' characters.';
    else draft.step = 'review';
  }
  keep(); render();
}
const REFUSED = {
  shut: 'Nothing was sent. ' + SHUT,
  stale: 'This thread changed while you wrote. Nothing was sent. Read the new message, then review again.',
  closed: 'The seat closed. Nothing was sent.',
  limit: 'The fleet’s wake limit is reached for this hour. Nothing was sent. Try later.',
  conflict: 'This does not match the thread in the fleet log. Nothing was sent. Reopen the thread and write it again.',
  invalid: 'The fleet refused this request. Nothing was sent. Check the title and who it goes to.',
  secret: 'The page hides text like this as a possible secret: a long code, a link with ? or @, the words after password, secret or cookie, or a value set with token: or key=. Nothing was sent. Reword it, then review again.',
};
async function send() {
  if (ui.sending) return;
  const t = draft.thread && W.threads.find(x => x.id === draft.thread);
  if (stale || W.time < Date.now() / 1000 - 60) { draft.error = 'The fleet view is out of date. Refresh, then send.'; render(); return; }
  if (t && String(t.seq) !== draft.after) { draft.error = REFUSED.stale; draft.step = 'edit'; draft.after = String(t.seq); draft.rid = ''; keep(); render(); return; }
  ui.sending = true; draft.error = ''; render();
  const from = location.hash, data = payload(), r = await post('/threads', 'send', data);
  ui.sending = false;
  if (r.ok && r.mid) {
    const who = nameOf(data.seat);
    dropDraft();
    await refresh(true);
    toast((r.duplicate ? 'Already sent as ' : 'Queued as ') + r.mid + '. ' + who + (r.no_driver ? ' runs no wake driver, so it waits for that session’s next turn.' : ' has not read it.'));
    if (location.hash === from) go('#/t/' + data.thread + '/' + r.mid);   // do not pull the person back if they moved on
    return;
  }
  if (r.status === 409) {
    draft.error = REFUSED[r.error] || REFUSED.invalid; draft.step = 'edit'; draft.rid = '';
    if (r.error === 'stale') { await refresh(true); const now = W.threads.find(x => x.id === draft.thread); if (now) draft.after = String(now.seq); }
  } else draft.error = 'Could not confirm delivery. Sending again is safe. It reuses the same request ID, so it cannot send twice.';
  keep(); render();
}
function reviewBlock() {
  const data = payload(), who = nameOf(data.seat), from = nameOf(data.sender);
  return [
    h('h2', { class: 'label', text: 'Review' }),
    h('div', { class: 'preview', 'aria-label': 'Exact message' }, h('i', { text: '[Fleet/' + data.project + '/' + data.title + '] ' }), data.body, '\n', h('i', { text: W.suffix.replace('{sender}', data.sender) })),
    h('ul', { class: 'facts' },
      h('li', { text: 'Goes to ' + who + ' (' + data.seat + ', ' + harnessOf(data.seat) + ')' + (data.sender === W.me ? ' in your name (' : ' as ' + from + ' (') + data.sender + ').' }),
      h('li', { text: W.mode === 'demo' ? 'Demo. It is written to a scratch log and reaches no agent.' : 'It is a real request, recorded in the fleet log.' }),
      h('li', { text: 'It will show as Queued. If ' + who + ' runs a wake driver, the driver is offered it. That is not a resume. Only a reply that names this request counts as an answer.' })),
    h('p', { class: 'warn', role: 'alert', text: draft.error }),
    h('div', { class: 'actions' },
      btn(ui.sending ? 'Sending…' : draft.error ? 'Send again to ' + who : 'Send to ' + who, 'btn primary', send, { disabled: ui.sending || stale, 'data-fid': 'send' }),
      btn('Edit', 'btn', () => { draft.step = 'edit'; draft.error = ''; keep(); render(); }, { disabled: ui.sending }))];
}
function bodyField(label, placeholder) {
  const used = () => payload().body.length;
  const count = h('div', { class: 'counter', text: used() + ' / 950' });
  return h('label', { class: 'field' }, h('span', { text: label }),
    h('textarea', { maxlength: 950, placeholder, 'data-fid': 'body', value: draft.body, oninput: e => { draft.body = e.target.value; count.textContent = used() + ' / 950'; keep(); } }), count);
}
function composer(t, current) {
  const n = nameOf(t.seat), mine = draft && draft.kind === 'follow' && draft.thread === t.id;
  let inner;
  const c = coordinatorOf(t.project), now = (c === W.me ? 'You coordinate ' : nameOf(c) + ' coordinates ') + t.project + ' now. It stays readable. ';
  if (!current) inner = t.sender === W.me
    ? h('p', { class: 'note' }, 'You sent this to ' + n + '. ' + now, h('a', { class: 'ref', href: lineHref(t.project), text: 'Message ' + nameOf(c) }))
    : h('p', { class: 'note', text: 'This thread was sent as ' + nameOf(t.sender) + '. ' + now + 'To continue the work, use Ask another agent on a reply.' });
  else if (t.closed) inner = h('p', { class: 'note', text: n + '’s seat is closed. This page will not wake it, since it closed on purpose. Ask another agent, or reopen the seat and paste the check-in.' });
  else if (!mine) inner = h('div', { class: 'actions' }, btn('Follow up with ' + n, 'btn primary', () => startDraft({ kind: 'follow', project: t.project, thread: t.id, seat: t.seat, sender: t.sender, after: String(t.seq) }), { disabled: stale, 'data-fid': 'follow' }));
  else if (draft.step === 'review') inner = reviewBlock();
  else {
    const moved = String(t.seq) !== draft.after;
    inner = [bodyField('Follow up with ' + n, 'Say what you want and what to report back.'),
      moved ? h('p', { class: 'warn', role: 'alert' }, 'New activity arrived in this thread. Read it first. ', btn('I have read it', 'link', () => { draft.after = String(t.seq); draft.error = ''; keep(); render(); })) : h('p', { class: 'warn', role: 'alert', text: draft.error }),
      h('div', { class: 'actions' }, btn('Review', 'btn primary', review, { disabled: moved || stale, 'data-fid': 'review' }), btn('Discard', 'btn', () => { dropDraft(); render(); }))];
  }
  return h('div', { class: 'composer' }, inner);
}
function viewCompose() {
  const name = route.project, c = coordinatorOf(name);
  if (route.tell && !solo(name)) {
    const line = lineOf(name);
    if (line) return [h('div', { class: 'eyebrow' }, h('a', { href: '#/p/' + name, text: '‹ ' + name })), h('h1', { text: 'Message ' + nameOf(c) }),
      h('p', { class: 'lede' }, 'You already have a thread with ' + nameOf(c) + ' in ' + name + '. ', h('a', { class: 'ref', href: '#/t/' + line.id, text: 'Open it' }), ' and follow up there.')];
    if (!draft || draft.project !== name || draft.kind !== 'tell') { draft = { kind: 'tell', thread: '', seat: c, title: 'Direction', body: '', source: '', after: '', step: 'edit', rid: '', error: '', project: name, sender: W.me }; keep(); }
    const top = [h('div', { class: 'eyebrow' }, h('a', { href: '#/p/' + name, text: '‹ ' + name })), h('h1', { text: 'Message ' + nameOf(c) }),
      h('p', { class: 'lede', text: 'Sent in your name to ' + nameOf(c) + ', who coordinates ' + name + '. Use it to redirect the project or ask what happened.' })];
    if (draft.step === 'review') return [...top, h('section', {}, reviewBlock())];
    return [...top, bodyField('Message', 'Say what you want and what to report back. Keep keys and tokens out.'),
      h('p', { class: 'warn', role: 'alert', text: draft.error }),
      h('div', { class: 'actions' }, btn('Review', 'btn primary', review, { disabled: stale, 'data-fid': 'review' }), btn('Discard', 'btn', () => { dropDraft(); go('#/p/' + name); }))];
  }
  if (!draft || draft.project !== name || draft.kind === 'follow' || draft.kind === 'tell') return [h('div', { class: 'eyebrow' }, h('a', { href: '#/p/' + name, text: '‹ ' + name })), h('h1', { text: 'New thread' }),
    h('p', { class: 'lede', text: 'Start one from the project page.' }), h('div', { class: 'actions' }, btn('New thread', 'btn primary', () => startDraft({ kind: 'new', project: name }), { disabled: stale }))];
  const src = draft.source && IX.get(draft.source), sender = draft.sender;
  const top = [h('div', { class: 'eyebrow' }, h('a', { href: src ? '#/t/' + src.t.id + '/' + draft.source : '#/p/' + name, text: '‹ ' + (src ? src.t.title : name) })),
    h('h1', { text: src ? 'Ask another agent' : 'New thread' }),
    h('p', { class: 'lede' }, src ? ['A new thread in ' + name + ', linked to ', h('a', { class: 'ref', href: '#/t/' + src.t.id + '/' + draft.source, text: nameOf(src.i.by) + '’s ' + (src.i.kind === 'reply' ? 'reply ' : 'request ') + draft.source }), '. The link is written into the request, so it survives reloads.']
      : 'A request in ' + name + (sender === W.me ? ', sent in your name.' : ', sent as ' + nameOf(sender) + ', the coordinator.'))];
  if (draft.step === 'review') return [...top, h('section', {}, reviewBlock())];
  // One suggested agent, shown as a line. The full list opens only when you ask for it.
  const pool = Object.keys(W.targets).filter(s => s !== sender && !(src && s === src.t.seat));
  const seats = askOrder(pool), shut = pool.length - seats.length;
  if (!seats.includes(draft.seat)) { draft.seat = seats[0] || ''; keep(); }
  const about = s => { const x = seatOf(s); return [x.harness || 'Harness unknown', SEAT[x.state] || x.state, x.at && x.state !== 'running' ? 'wrote ' + since(x.at) : ''].filter(Boolean).join(' · '); };
  const who = s => [avatar(s), h('span', { class: 'grow' }, h('b', { text: nameOf(s) }), h('small', { text: about(s) }))];
  const to = !seats.length ? h('p', { class: 'note', text: 'No open agent can be asked. Reopen a seat first.' })
    : ui.pick ? h('div', { class: 'choices', role: 'radiogroup', 'aria-label': 'Who to ask' },
      seats.map(s => h('label', { class: 'choice' }, h('input', { type: 'radio', name: 'seat', value: s, checked: draft.seat === s, 'data-fid': 'seat' + s, onchange: () => { draft.seat = s; keep(); } }), ...who(s))),
      shut ? h('small', { class: 'hint', text: plural(shut, 'closed seat') + ' not shown.' }) : null)
    : h('div', { class: 'to', 'data-fid': 'to' }, ...who(draft.seat), seats.length > 1 ? btn('Change', 'link', () => { ui.pick = true; render(); }, { 'data-fid': 'pick' }) : null);
  return [...top,
    h('div', { class: 'field' }, h('span', { class: 'fieldlabel', text: 'To' }), to),
    h('label', { class: 'field' }, h('span', { text: 'Title' }), h('input', { type: 'text', maxlength: 68, value: draft.title, placeholder: 'A few words', 'data-fid': 'title', oninput: e => { draft.title = e.target.value; keep(); } })),
    bodyField('Request', 'Say what you want and what to report back. Keep keys and tokens out.'),
    h('p', { class: 'warn', role: 'alert', text: draft.error }),
    h('div', { class: 'actions' }, btn('Review', 'btn primary', review, { disabled: stale, 'data-fid': 'review' }), btn('Discard', 'btn', () => { const back = src ? '#/t/' + src.t.id : '#/p/' + name; dropDraft(); go(back); }))];
}

// ---------- handoff and coordinator
function handoffParts(p) {
  const name = p.name, c = coordinatorOf(name), ref = x => ' [' + x.key + ' #' + x.seq + ']';
  const threads = W.threads.filter(t => t.project === name);
  return [
    { id: 'goal', label: 'Goal', items: [p.goal ? p.goal.text : '(not written)'] },
    { id: 'coord', label: 'Coordinator so far', items: [c === W.me ? 'The person, ' + c + '. No agent coordinates yet' : nameOf(c) + ' (' + c + ', ' + harnessOf(c) + ')'] },
    { id: 'dec', label: 'Decisions, as recorded', items: W.decisions.filter(d => d.channel === name).slice(0, 5).map(d => d.title + ref(d)) },
    { id: 'own', label: 'Owners and threads', items: threads.map(t => t.title + ': ' + nameOf(t.seat) + ' (' + t.seat + ', ' + harnessOf(t.seat) + '). ' + STATE[t.state] + (t.stale ? ', no answer yet' : '') + ' [' + t.latest + ']') },
    { id: 'open', label: 'Open questions', items: pressing(r => r.project === name).map(r => r.title + (r.record ? ref(r.record) : '. ' + r.sub + '.')) },
    { id: 'ev', label: 'Evidence', items: W.changes.filter(x => x.channel === name).slice(0, 6).map(x => x.title + ref(x)) },
  ];
}
function handoffText(p, off) {
  const lines = ['Handoff: ' + p.name, 'Fleet ' + W.fleet + ', log #' + W.seq + ', ' + fmt(W.time, { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' }), ''];
  for (const part of handoffParts(p)) {
    const items = part.items.filter((_, i) => !off.has(part.id + i));
    if (!items.length) continue;
    lines.push(part.label, ...items.map(x => '- ' + x), '');
  }
  lines.push('Before you act: run tz brief and tz recv, then tz get <key> --full on each key above.', 'Check for newer records and existing owners before you change anything.');
  return lines.join('\n');
}
function viewHandoff() {
  const p = projectOf(route.project), name = p.name, current = coordinatorOf(name);
  const st = ui.handoff[name] ||= { off: new Set(), text: null };
  const text = st.text ?? handoffText(p, st.off);
  const area = h('textarea', { class: 'doc', 'aria-label': 'Handoff note', 'data-fid': 'doc', value: text, oninput: e => { const first = st.text == null; st.text = e.target.value; if (first) render(); } });
  const copyBtn = btn('Copy note', 'btn primary', () => copy(area.value, copyBtn));
  const seats = W.crew.filter(s => s.sends || s.asks), none = !Object.keys(W.senders).length;
  return [
    h('div', { class: 'eyebrow' }, h('a', { href: '#/p/' + name, text: '‹ ' + name })),
    h('h1', { text: 'Hand off ' + name }),
    h('p', { class: 'lede', text: 'One note a new coordinator can start from, on any harness. Check what goes in, edit it, then paste it into their session. Nothing is sent from here.' }),
    h('section', { 'aria-label': 'What goes in' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'What goes in' }), h('small', { text: 'this project only, no message bodies' })),
      handoffParts(p).map(part => part.items.length ? h('div', { class: 'group' }, h('div', { class: 'fieldlabel', text: part.label }), part.items.map((x, i) =>
        h('label', { class: 'check' }, h('input', { type: 'checkbox', checked: !st.off.has(part.id + i), 'data-fid': 'c' + part.id + i, onchange: e => { e.target.checked ? st.off.delete(part.id + i) : st.off.add(part.id + i); if (st.text == null) render(); else toast('You edited the note. Rebuild it to apply this.'); } }), h('span', { text: x })))) : null)),
    h('section', { 'aria-label': 'The note' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'The note' }), st.text != null ? btn('Rebuild from the list', 'link', () => { st.text = null; render(); }) : h('small', { text: 'editable' })),
      h('div', { class: 'field' }, area), h('div', { class: 'actions' }, copyBtn, h('span', { class: 'note', text: 'Copying tells no agent. Paste it yourself.' }))),
    h('section', { 'aria-label': 'Coordinator' }, h('div', { class: 'sec' }, h('h2', { class: 'label', text: 'Coordinator' }), h('small', { text: 'who this page sends as' })),
      h('p', { class: 'note', text: none ? 'No agent has offered to coordinate, so you do. Your asks go out in your name and replies come to your inbox. An agent offers from its own session with the command below. It then shows here.'
        : 'Switch after the new coordinator has the note. New requests in ' + name + ' then go out as that seat, and replies go to its inbox. Old threads stay readable.' }),
      none ? h('code', { text: 'tz put page/coordinator/<its seat> yes --notify none' }) : null,
      W.mode === 'demo' ? h('div', { class: 'sim', 'aria-label': 'Demo controls' }, 'Simulate:', btn(none ? 'agents offer to coordinate' : 'no agent coordinates', 'link', async () => { const r = await post('/demo', 'demo', { op: none ? 'offers' : 'solo' }); if (!r.ok) toast('The demo refused that.'); ui.switching = null; await refresh(true); }, { 'data-fid': 'simsolo' })) : null,
      h('div', { class: 'choices field', role: 'radiogroup', 'aria-label': 'Coordinator' }, seats.map(s => {
        const can = s.sends && !s.closed, is = s.seat === current;
        return h('label', { class: 'choice' }, h('input', { type: 'radio', name: 'coord', value: s.seat, checked: (ui.switching || current) === s.seat, disabled: !can, 'data-fid': 'co' + s.seat, onchange: () => { ui.switching = s.seat === current ? null : s.seat; render(); } }),
          avatar(s.seat), h('span', { class: 'grow' }, h('b', { text: s.name + (is ? ' · coordinator now' : '') }),
            h('small', { text: s.closed ? 'Seat closed.' : s.sends ? (s.harness || 'Harness unknown') + ' · ' + (SEAT[s.state] || s.state) : (s.harness || 'Harness unknown') + ' · Has not offered. From its session: tz put page/coordinator/' + s.seat + ' yes --notify none' })));
      })),
      ui.switching ? [h('p', { class: 'note', text: 'Switching tells no agent and moves no work. It only changes who this page sends as for ' + name + '.' }),
        h('div', { class: 'actions' }, btn('Make ' + nameOf(ui.switching) + ' the coordinator', 'btn primary', async () => { const to = ui.switching; if (await save({ op: 'coordinator', project: name, seat: to }, nameOf(to) + ' now coordinates ' + name + ' on this page.')) { ui.switching = null; go('#/p/' + name); } }, { disabled: stale, 'data-fid': 'switch' }),
          btn('Cancel', 'btn', () => { ui.switching = null; render(); }))] : null)];
}

// ---------- agents
const SESSION = { idle: 'Idle', working: 'Working', prompt: 'Waiting at a prompt', closed: 'Closed', unknown: 'Can’t tell' };
const factOf = r => { const b = btn('', 'fact', () => openRecord(r)); b.append(h('b', { text: r.title }), h('small', { text: r.key + ' · ' + ago(r.at) })); return b; };
function viewAgent() {
  const s = seatOf(route.seat), a = W.agents.find(x => x.seat === s.seat), threads = W.threads.filter(t => t.seat === s.seat || t.sender === s.seat);
  const rows = waitingOn(s.seat), asks = rows.filter(decides), later = rows.filter(r => !decides(r)), first = W.projects.find(p => p.threads) || W.projects[0], talk = talked(s.seat), key = 'talk' + s.seat, going = flyingTo(s.seat);
  const more = a ? a.row.options.filter(o => !o.write) : [];
  return [
    h('div', { class: 'whois' }, avatar(s.seat, 'lg'), h('div', { class: 'grow' }, h('h1', { text: s.name }),
      h('p', { class: 'quiet', text: [s.harness || 'Coding tool unknown', a && atWork(a) ? 'working' : s.closed ? 'closed' : 'quiet', s.at || a ? 'last seen ' + since(a?.acted || s.at) : ''].filter(Boolean).join(' · ') })),
      more.length ? h('div', { class: 'opts' }, more.map(o => h('button', { type: 'button', class: 'opt', 'data-fid': 'more' + o.id, onclick: () => pick(a.row, o), text: o.label }))) : null),
    h('p', { class: 'doing', text: a?.plan || s.report?.title || 'It has not said what it is doing.' }),
    a && driven(a) ? h('p', { class: 'note', text: 'Waiting for you to drive. ' + a.drive }) : null, a ? hostSays(a) : null,
    hub() ? dialPart() : null,
    fold('seat' + s.seat, 'Details', [a?.files.length ? 'holds ' + plural(a.files.length, 'file') : 'no files held', threads.length ? plural(threads.length, 'thread') : ''].filter(Boolean).join(', '), () => [
      a ? [h('p', { class: 'note', text: 'The last ' + dur(W.span_s) + '. A thick line is work.' }), h('div', { class: 'agent ' + a.state }, lane(a))] : null,
      h('dl', { class: 'brief' },
        h('dt', { text: 'Holds' }), h('dd', { text: a?.files.join(', ') || 'No files' }),
        h('dt', { text: 'Seat' }), h('dd', {}, h('b', { text: s.seat }), h('small', { text: (s.closed ? s.closed + '. ' : '') + 'All of this comes from what it wrote to the fleet. A quiet agent may still be working.' })),
        a?.host ? [h('dt', { text: 'Session' }), h('dd', {}, h('b', { text: SESSION[a.host.state] }), h('small', { text: 'From tz host. The page only looks. To open it, run this in a terminal:' }), h('code', { class: 'cmd', text: a.host.attach }),
          btn('Copy', 'link', e => copy(a.host.attach, e.currentTarget), { 'data-fid': 'attach' + s.seat, 'aria-label': 'Copy the command that opens ' + s.seat }))] : null,
        h('dt', { text: 'Says' }), h('dd', {}, s.report ? factOf(s.report) : h('span', { class: 'quiet', text: 'No status posted this week.' })),
        h('dt', { text: 'Threads' }), h('dd', {}, threads.length ? h('ul', { class: 'rows' }, threads.map(t => h('li', {}, h('a', { class: 'row', href: '#/t/' + t.id }, h('span', { class: 'grow' }, h('b', { text: t.title }), h('small', { text: [t.project, t.sender === s.seat ? 'asked ' + nameOf(t.seat) : 'asked by ' + nameOf(t.sender), ago(t.items.at(-1).at)].join(' · ') })), chip(t.state))))) : h('span', { class: 'quiet', text: 'None. ' }),
          s.asks && !s.closed && first ? btn('New thread', 'link', () => startDraft({ kind: 'new', project: first.name, seat: s.seat }), { disabled: stale }) : null))]),
    h('section', { class: 'talked', 'aria-label': 'Conversation' },
      talk.older ? btn('Show ' + talk.older + ' earlier', 'link more', () => { ui.open[key] = true; render(); }, { 'data-fid': key }) : null,
      talk.shown.length + going.length ? h('ol', { class: 'lines' }, talk.shown.map(x => x.mine ? mineLine(x) : theirLine(x)), going.map(flyLine)) : h('p', { class: 'empty', text: 'Nothing between you and ' + s.name + ' this week.' })),
    later.length ? part('Can wait', 0, later.map(needLine)) : null,
    asks.length ? part('Waiting on you', asks.length, asks.map(askLine)) : null];
}
// What this agent and the person said to each other this week, oldest first, with its reports among it. What still waits on the person sits by the box instead.
const LATEST = 20;
function talked(seat) {
  const open = new Set(W.needs.filter(r => r.seats.includes(seat)).flatMap(r => [...r.refs, r.record?.key]));
  const all = [...(W.talk[seat] || []).filter(m => !open.has(addr(m.mid))).map(m => ({ ...m, sent: m.mine && W.tracker.find(t => t.people.some(p => p.mid === m.mid)) })),
    ...W.changes.filter(c => c.seat === seat && !open.has(c.key)).map(c => ({ ...c, report: c }))].sort((x, y) => x.seq - y.seq);
  const shown = ui.open['talk' + seat] ? all : all.slice(-LATEST);
  return { shown, older: all.length - shown.length };
}
function mineLine(x) {
  const inside = [h('div', { class: 'title', text: strip(x.body) }), h('div', { class: 'pips' }, pips(x), h('span', { class: 'when', text: when(x.at) }), x.sent?.undo ? btn('Undo', 'link', e => { e.stopPropagation(); choose({ list: 'sent', id: x.sent.id }, false); undo(); }, { 'data-fid': 'undo' + x.sent.id }) : null)];
  return x.sent ? pickable({ list: 'sent', id: x.sent.id }, 'mine', ...inside) : h('li', {}, h('div', { class: 'line mine' }, inside));
}
function theirLine(x) {
  const r = x.report, long = x.body.length > 700 && !ui.open['m' + x.seq];
  return h('li', {}, h('div', { class: 'theirs' }, h('div', { class: 'whom', text: [r ? r.kind : x.ask ? 'Question' : x.re ? 'Reply' : 'Message', when(x.at)].join(' · ') }),
    h('div', { class: 'body' }, prose(long ? strip(x.body).slice(0, 500) + '…' : strip(x.body))),
    long ? btn('Show all', 'link more', () => { ui.open['m' + x.seq] = true; render(); }, { 'data-fid': 'm' + x.seq }) : null, r ? btn(r.key, 'ref', () => openRecord(r), { 'data-fid': 'rec' + r.seq }) : null));
}
// A row that waits on the person: short when it is plain, and all it says when it is not, since the box under it answers it.
function askLine(r) {
  const key = 'all' + r.id, all = !r.what || ui.open[key], says = full(r);
  return pickable(keyOf(r), 'need full', icon(r.kind === 'reply' ? 'done' : 'ring'),
    h('div', { class: 'txt' }, h('div', { class: 'title' }, r.title, ' ', h('span', { class: 'kind ' + r.kind, text: kindOf(r) })), h('div', { class: 'body', text: all && says && says !== r.title ? cut(says, 1200) : short(r) }),
      all || !says || says === short(r) ? null : btn('Show all it says', 'link more', e => { e.stopPropagation(); ui.open[key] = true; render(); }, { 'data-fid': key }),
      r.asks?.recommend ? h('div', { class: 'sub', text: 'Suggests: ' + r.asks.recommend + (r.asks.undo ? '. To undo: ' + r.asks.undo : '') }) : null, h('div', { class: 'sub', text: [r.mins, ago(r.at)].filter(Boolean).join(' · ') }), opts(r, 'l')));
}
const bottom = () => document.documentElement.scrollHeight || 0;
// ---------- render loop
function render(nav) {
  if (!W) return;
  if (!nav && Date.now() - picked < HOLD && String(getSelection()) && main.contains(getSelection().anchorNode)) { pending = true; return; }   // drawing takes the selection away, so it waits, but not for ever: selected text that nobody copies would keep the page from showing what is new
  pending = false; lastRender = Date.now();
  const active = document.activeElement, fid = active?.dataset?.fid, sel = fid && 'selectionStart' in active ? [active.selectionStart, active.selectionEnd] : null;
  const y = scrollY, low = here() && (atHome() ? y > 0 && y + innerHeight > bottom() - 4 : y + innerHeight > bottom() - 120);   // at the end of a conversation: stay there as it grows. The home opens at its top, so there only when the person went all the way to the end
  $('demo').hidden = W.mode !== 'demo';
  renderSide();
  if (BOARD.includes(route.view)) settle(nav);
  const view = { home: viewHome, now: viewNow, activity: viewActivity, project: viewProject, thread: viewThread, request: viewRequest, compose: viewCompose, handoff: viewHandoff, agent: viewAgent, agents: viewAgents, fresh: viewFresh, projects: viewProjects }[route.view];
  document.body.classList.toggle('board', BOARD.includes(route.view)); document.body.classList.toggle('talk', here()); document.body.classList.toggle('home', atHome());
  main.replaceChildren(...view().flat(Infinity).filter(Boolean));
  const to = renderPeek(y);
  const title = main.querySelector('h1')?.textContent || 'ThinkZero';
  document.title = (route.view === 'now' || route.view === 'home' ? decisions().length ? '(' + decisions().length + ') ' : '' : title + ' · ') + 'ThinkZero';
  $('barTitle').textContent = route.view === 'home' ? 'Home' : route.view === 'now' ? 'Needs you' : title;
  if (nav) {
    main.classList.remove('enter'); void main.offsetWidth; main.classList.add('enter');
    const target = route.dial ? $('autopilot') : route.mid && $('msg-' + route.mid);
    if (target) target.scrollIntoView({ block: route.dial ? 'start' : 'center' }); else scrollTo(0, here() && !atHome() ? bottom() : 0);   // a conversation opens at its end, and the home at its top
    if (here() && !route.dial && !phone.matches) toEmpty(); else main.focus({ preventScroll: true });   // who opens an agent's page can type to it at once. On a phone that would lift the keyboard
  } else {
    scrollTo(0, low ? bottom() : to);
    const again = fid && document.querySelector('[data-fid="' + CSS.escape(fid) + '"]');
    if (again) { again.focus({ preventScroll: true }); if (sel && again.setSelectionRange) try { again.setSelectionRange(...sel); } catch { } }
  }
  if (drawer.open && ui.shown && !BYSEQ.has(ui.shown)) drawer.close();
}
const HOLD = 20000;
document.addEventListener('selectionchange', () => { picked = Date.now(); if (pending && !String(getSelection())) render(); });
function conn() {
  $('connDot').className = 'dot ' + (stale ? 'bad' : 'ok');
  $('connText').textContent = stale ? 'Offline' : (W.mode === 'demo' ? 'Demo' : 'Live') + ' · ' + clock(W.time);
  $('connText').title = W ? 'Fleet ' + W.fleet + ', world log #' + W.seq.toLocaleString() : '';
  const n = $('notice');
  if (shutOut && !W) $('main').replaceChildren(h('p', { class: 'quiet', text: SHUT }));
  n.hidden = !stale || shutOut && !W;
  if (stale) n.textContent = shutOut ? SHUT + ' Showing the ' + clock(W?.time) + ' snapshot.' : W ? 'Cannot reach the page on this computer. If it stopped, run tz fleet in a terminal. Showing the ' + clock(W.time) + ' snapshot.' : 'Cannot read the fleet. Run tz fleet in a terminal to open it again.';
}
function offline() { const was = stale; stale = true; conn(); if (!was) render(); }
function refresh(force) {   // one read at a time. Who asks during one waits for the next
  if (busy) { again ||= !!force; return busy; }
  lastTry = Date.now();
  return busy = read(force);
}
async function read(force) {
  try {
    const r = await reach('/live.json', { cache: 'no-store', signal: AbortSignal.timeout(W ? 10000 : 60000) });   // the first read of a long log is slow
    shutOut = r.status === 401;
    if (!r.ok) throw 0;
    const next = await r.json();
    took = Date.now() - lastTry;
    if (!next.seq || !next.projects || Math.abs(Date.now() / 1000 - next.time) > 60) throw 0;
    const changed = force || !W || stale || next.seq !== W.seq || next.hosts !== W.hosts || Date.now() - lastRender > 60000;
    W = next; W.asked = lastTry; stale = false; lastOk = Date.now();   // asked: when this read set out. What landed before that is in it
    for (const k of ['summaries', 'senders', 'targets', 'talk']) W[k] = bare(W[k]);
    if (W.local.theme && !store('tz-theme')) { document.documentElement.dataset.theme = W.local.theme; store('tz-theme', W.local.theme); }
    W.me = W.human; W.crew = W.seats.filter(s => s.seat !== W.me);
    const at = 'tz:\\/\\/' + esc(W.fleet) + '\\/msg\\/';
    RX = { regarding: new RegExp('^Regarding ' + at + 'm\\d+(?: —|\\.) '), forked: new RegExp('^Forked from ' + at + 'm\\d+[^\\n]*\\n?'), follows: new RegExp('^Regarding ' + at + '(m\\d+)'),
      token: new RegExp('(?:handback|finding|run|change|proposal|status|handoff|ask)\\/[\\w./-]*\\w|' + at + 'm\\d+|\\bm\\d{1,7}\\b', 'g') };
    IX = new Map(); KEYS = new Map(); BYSEQ = new Map();
    for (const t of W.threads) for (const i of t.items) IX.set(i.mid, { t, i });
    for (const x of [...W.needs.flatMap(r => [r.record, ...r.also || []]).filter(Boolean), ...W.changes, ...W.decisions, ...W.seats.map(s => s.report).filter(Boolean)]) { if (!BYSEQ.has(x.seq)) BYSEQ.set(x.seq, x); if (!KEYS.has(x.key)) KEYS.set(x.key, x); }
    conn();
    if (changed) render(!lastRender);
    found();
  } catch { offline(); } finally { busy = null; }
  if (again) { again = false; await refresh(true); }
}
$('keysBtn').onclick = keys;
$('veil').onclick = close;
// A phone keyboard covers the bottom of the page, so a sheet sits above it. Not while zoomed in.
const eye = window.visualViewport, lift = () => $('peek').style.setProperty('--kb', (eye.scale > 1.01 ? 0 : Math.max(0, innerHeight - eye.height - eye.offsetTop)) + 'px');
for (const k of ['resize', 'scroll']) eye?.addEventListener(k, lift);
$('reload').onclick = () => refresh(true);
document.addEventListener('visibilitychange', () => { if (!document.hidden) { if (Date.now() - lastOk > 45000) offline(); refresh(); } });
window.addEventListener('pageshow', () => refresh());
// Ask every second whether the log grew, and read the fleet again when it did. After a read it waits ten times what that read took:
// a new fleet shows an agent within about a second, and a long log does not keep this computer busy.
// With nothing new it still reads each minute, since an agent turns quiet by the clock.
async function tick() {
  if (pending && Date.now() - picked >= HOLD) render();
  const rest = Date.now() - lastTry;
  if (document.hidden || busy || asking || rest < (stale ? 5000 : Math.min(12000, 10 * took))) return;
  asking = true;
  try {
    if (!stale && rest < 60000) {
      const r = await reach('/size', { cache: 'no-store', signal: AbortSignal.timeout(5000) });
      if (r.ok) { const is = await r.json(); if (is.size === W.size && is.hosts === W.hosts) { lastOk = Date.now(); return; } }
    }
    await refresh();   // the log grew, a hosted session moved, or the server did not answer, which refresh() says
  } catch { await refresh(); } finally { asking = false; }
}
setInterval(tick, 1000);
refresh();
