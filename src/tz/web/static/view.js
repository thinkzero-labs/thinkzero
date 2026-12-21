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
let V = null, sel = null, picks = {}, drafts = {}, busy = false, lastSent = null, failed = 0;
const ago = t => { const s = Math.max(0, Math.round(V.time - t)); return s < 60 ? s + 's ago' : s < 3600 ? Math.round(s / 60) + ' min ago' : s < 86400 ? Math.round(s / 3600) + 'h ago' : Math.round(s / 86400) + 'd ago'; };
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

// What J and K move through: the needs, then the agents. Sent items are picked by click.
const order = () => V ? [...V.needs.map(r => ({ list: 'need', id: r.id })), ...V.agents.map(a => ({ list: 'agent', id: a.seat }))] : [];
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

function render() {
  if (V.mode === 'demo') $('demo').hidden = false;
  if (sel && sel.list !== 'sent' && !rowOf(sel)) sel = null;   // the row went: it was handled, sent or changed
  if (sel && sel.list === 'sent' && !V.tracker.find(t => t.id === sel.id)) sel = null;
  if (!sel) sel = order()[0] || null;
  $('navNeeds').textContent = V.needs.length || ''; $('needsN').textContent = V.needs.length;
  $('navSent').textContent = V.tracker.length || ''; $('navHandled').textContent = V.handled.length || '';
  $('handledN').textContent = V.handled.length; $('navAgents').textContent = V.agents.length || '';
  $('roles').replaceChildren(...(V.roles.length ? V.roles.map(r => h('li', {},
    h('span', { class: 'dot ' + (r.why === 'active now' ? 'on' : r.why === 'idle, seat open' ? 'idle' : '') }),
    h('span', { text: r.name }), h('span', { class: 'holder', text: r.live ? r.live + ' · ' + r.why : 'no holder' }))) :
    [h('li', { class: 'holder', text: 'None yet. tz put role/<name> <seats>' })]));
  $('needList').replaceChildren(...(V.needs.length ? V.needs.map(needRow) : [h('li', { class: 'empty', text: 'Nothing needs you.' })]));
  $('sentList').replaceChildren(...(V.tracker.length ? V.tracker.map(sentRow) : [h('li', { class: 'empty', text: 'Nothing sent from here today.' })]));
  $('handledList').replaceChildren(...(V.handled.length ? V.handled.map(x => h('li', {}, h('div', { class: 'row' },
    h('span', { class: 'when', text: ago(x.at) }), h('span', { class: 'title', text: x.what }), h('span', { class: 'when', text: x.who })))) :
    [h('li', { class: 'empty', text: 'Nothing today.' })]));
  $('agentList').replaceChildren(...V.agents.map(agentRow));
  renderPeek();
}
function opts(row) {
  return h('div', { class: 'opts' }, row.options.map((o, i) => h('button', {
    type: 'button', class: 'opt' + (picks[row.id] === o.id ? ' pick' : ''), onclick: e => { e.stopPropagation(); sel = { list: row.kind === 'agent' ? 'agent' : 'need', id: row.kind === 'agent' ? row.seats[0] : row.id }; pick(row, o.id); },
  }, h('kbd', { text: o.key ? o.key.toUpperCase() : String(i + 1) }), o.label)));
}
function needRow(r) {
  const s = { list: 'need', id: r.id };
  return h('li', { class: same(s, sel) ? 'on' : '' }, h('div', { class: 'row', role: 'button', tabindex: '0', onclick: () => choose(s), onkeydown: e => { if (e.key === ' ') { e.preventDefault(); choose(s); } } },
    h('span', { class: 'kind ' + r.kind, text: KIND[r.kind] || r.kind }), h('span', { class: 'title', text: r.title }), opts(r), h('span', { class: 'sub', text: r.sub })));
}
function steps(p) {
  return [h('span', { class: 'step done', text: 'Sent' }), h('span', { class: 'step' + (p.read ? ' done' : ''), text: 'Read' }),
    h('span', { class: 'step guess' + (p.changed ? ' done' : ''), text: 'Changed' }), h('span', { class: 'step' + (p.checked ? ' ok' : ''), text: 'Checked' })];
}
function sentRow(t) {
  const s = { list: 'sent', id: t.id };
  return h('li', { class: same(s, sel) ? 'on' : '' }, h('div', { class: 'row', role: 'button', tabindex: '0', onclick: () => choose(s) },
    h('span', { class: 'when', text: ago(t.at) }), h('span', { class: 'title', text: t.title }),
    t.undo ? h('button', { type: 'button', class: 'undo', onclick: e => { e.stopPropagation(); undo(t.id); }, text: 'Undo' }) : h('span'),
    h('div', { class: 'steps' }, t.people.map(p => h('div', { class: 'steps' }, h('span', { class: 'who', text: (p.role ? p.role + ' · ' : '') + p.seat }), steps(p))))));
}
function agentRow(a) {
  const s = { list: 'agent', id: a.seat }, span = V.span_s;
  return h('li', { class: same(s, sel) ? 'on' : '' }, h('div', { class: 'row agent' + (a.clash ? ' clash' : ''), role: 'button', tabindex: '0', onclick: () => choose(s) },
    h('div', {}, h('div', { class: 'name' }, h('span', { class: 'dot ' + (a.state === 'working' ? 'on' : a.state === 'idle' ? 'idle' : '') }), a.seat),
      h('div', { class: 'role', text: a.role ? a.role + ' role' : a.state })),
    h('div', {}, h('div', { class: 'title', text: a.plan || 'No plan said' }),
      h('div', { class: 'line', 'aria-hidden': 'true' }, a.ticks.map(t => { const i = h('i', { class: t.mark === 'check' ? 'check' : '' }); i.style.left = Math.max(0, 100 - (V.time - t.at) / span * 100) + '%'; return i; })),
      a.files.length ? h('div', { class: 'files', text: a.files.join('  ') }) : null),
    h('span', { class: 'when', text: ago(a.acted) })));
}

function cards(row, o) {
  if (!o) return [h('p', { class: 'note', text: 'Pick an option to see what tz will send.' })];
  if (!o.messages.length) return [h('p', { class: 'note', text: 'Nothing is sent. The row goes aside on this machine.' })];
  const text = drafts[row.id] || '';
  return o.messages.map(m => h('div', { class: 'card' }, h('div', { class: 'to', text: 'To ' + m.to.label + (m.to.role ? ' · ' + m.to.seat : '') }),
    h('p', { text: row.answer ? (text.trim() || 'Your answer goes here.') : m.text })));
}
function facts(o) {
  const out = [];
  for (const m of o ? o.messages : []) if (m.to.role && !out.some(x => x[0] === m.to.role)) out.push([m.to.role, m.to.seat, m.to.why]);
  return h('dl', { class: 'facts' },
    out.map(([r, seat, why]) => [h('dt', { text: 'Role' }), h('dd', { text: `${r} · held by ${seat}` + (why ? ` (${why})` : '') })]),
    h('dt', { text: 'If none awake' }), h('dd', { text: 'It reads this on its next tz call' }),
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
  if (sel.list === 'sent') {
    const t = V.tracker.find(x => x.id === sel.id);
    p.replaceChildren(h('div', { class: 'label', text: 'Sent · did their next step change?' }), h('h3', { text: t.title }),
      t.people.map(q => h('div', { class: 'card' }, h('div', { class: 'to', text: (q.role ? q.role + ' role · ' : '') + q.seat }), h('div', { class: 'steps' }, steps(q)))),
      h('p', { class: 'note', text: 'Read: its next tz call saw it. Changed: it acted after that, inferred. Checked: a check passed after.' }),
      t.undo ? h('button', { type: 'button', class: 'send', onclick: () => undo(t.id) }, h('span', { text: 'Undo' }), h('kbd', { text: 'U' })) : h('p', { class: 'note', text: 'Read, so it cannot be taken back. Send a correction instead.' }));
    return;
  }
  const row = rowOf(sel);
  if (sel.list === 'agent') {
    const a = V.agents.find(x => x.seat === sel.id);
    const head = [h('div', { class: 'label', text: (a.role ? a.role + ' role · ' : '') + a.state }), h('h3', { text: a.seat }),
      h('ul', { class: 'proof' }, h('li', { class: 'guess', text: 'It says: ' + (a.plan || 'nothing yet') }),
        h('li', { text: 'Last acted ' + ago(a.acted) }), a.files.length ? h('li', { text: 'Holds ' + a.files.join(', ') }) : null,
        a.state === 'working' ? h('li', { text: 'Working, so no hand off. tz alive ' + a.seat + ' says the same.' }) : null),
      h('p', { class: 'note', text: 'Solid line: recorded. Dashed: inferred.' })];
    p.replaceChildren(...rowPeek(row, head).flat().filter(Boolean));
    return;
  }
  const head = [h('div', { class: 'label', text: KIND[row.kind] || row.kind }), h('h3', { text: row.title }), h('p', { class: 'sub', text: row.sub })];
  p.replaceChildren(...rowPeek(row, head).flat().filter(Boolean));
}

const ERR = { moved: 'That changed. Look again.', read: 'Already read. Send a correction instead.', empty: 'Write an answer first.', invalid: 'Not sent.', unconfirmed: 'Not confirmed. Check Sent before trying again.' };
async function send() {
  const row = sel && sel.list !== 'sent' && rowOf(sel), oid = row && picks[row.id];
  if (!row || !oid || busy) return;
  busy = true; $('sendBtn') && ($('sendBtn').disabled = true);
  const r = await post({ op: 'send', id: row.id, option: oid, text: drafts[row.id] || '' });
  busy = false;
  if (!r.ok) { toast(ERR[r.error] || ERR.unconfirmed); return load(); }
  delete drafts[row.id]; delete picks[row.id];
  if (r.sent.length) { lastSent = row.id; toast('Sent. U takes it back until they read it.'); sel = { list: 'sent', id: row.id }; } else toast('Set aside.');
  document.activeElement?.blur();
  load();
}
async function undo(id) {
  id = id || (sel && sel.list === 'sent' ? sel.id : lastSent);
  if (!id) return;
  const r = await post({ op: 'undo', id });
  toast(r.ok ? 'Taken back. Nobody had read it.' : ERR[r.error] || ERR.unconfirmed);
  if (r.ok && lastSent === id) lastSent = null;
  load();
}
function agentKey(oid) {
  if (!sel || sel.list !== 'agent') return;
  const row = rowOf(sel), o = row && row.options.find(x => x.id === oid);
  if (o) pick(row, o.id); else toast(oid === 'handoff' ? 'It is working. No hand off.' : 'Not offered here.');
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
  const k = e.key.toLowerCase(), row = sel && sel.list !== 'sent' ? rowOf(sel) : null;
  if (k === 'j') move(1);
  else if (k === 'k') move(-1);
  else if (/^[1-9]$/.test(k) && row) { const o = row.options[+k - 1]; if (o) { pick(row, o.id); if (row.answer) document.querySelector('#peek textarea')?.focus(); } }
  else if (k === 'enter' && row) { e.preventDefault(); send(); }
  else if (k === 'u') undo();
  else if (k === 's') agentKey('sync');
  else if (k === 'h') agentKey('handoff');
  else if (k === 't') theme();
  else return;
  e.preventDefault();
});
load();
setInterval(() => { if (!busy && document.visibilityState === 'visible') load(); }, 4000);
