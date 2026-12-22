// Runs the page's own board.js and fleet.js on a small stand-in for the browser, against a real demo server, and presses keys.
// Three rules hold after every key and click. A send says what the open copy showed at that press, to the people it showed.
// It is for a line the person chose, not one that took its place. And typed words stay until the server took those exact words.
// usage: node keys.mjs <http://host:port> <static folder> <seed...>. It asks its parent for a fleet change with a line on stdout.
import fs from 'node:fs';
import path from 'node:path';
import readline from 'node:readline';
import vm from 'node:vm';

const [base, folder, ...seeds] = process.argv.slice(2);
const lines = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]();
const change = async what => { console.log('change ' + what); await lines.next(); };

// ---------- the stand-in: only what the two scripts use
const one = s => {   // div.line.on#x[data-fid="y"]
  const m = /^([\w-]*)((?:[.#][\w-]+|\[[\w-]+="[^\]]*"\])*)$/.exec(s), parts = m[2].match(/[.#][\w-]+|\[[\w-]+="[^\]]*"\]/g) || [];
  return e => (!m[1] || e.tagName === m[1].toUpperCase()) && parts.every(p => p[0] === '.' ? e.classList.contains(p.slice(1)) : p[0] === '#' ? e.id === p.slice(1) :
    (([, k, v]) => e.getAttribute(k) === v.replace(/\\(.)/g, '$1'))(/^\[([\w-]+)="(.*)"\]$/.exec(p)));
};
const test = (e, sel) => sel.split(/\s*,\s*/).some(s => {
  const chain = s.match(/(?:\[[^\]]*\]|\S)+/g).map(one);
  if (!chain.pop()(e)) return false;
  for (let p = e.parentNode; chain.length && p instanceof El; p = p.parentNode) if (chain.at(-1)(p)) chain.pop();
  return !chain.length;
});
const broke = [];   // a handler that throws does not stop a browser page, and it is a bug
process.on('unhandledRejection', x => broke.push(String(x)));
class Events {
  on = {};
  addEventListener(k, f, capture) { (this.on[(capture ? 'first ' : '') + k] ||= []).push(f); }
  fire(type, extra) {
    const e = { type, target: this, defaultPrevented: false, stopped: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; }, ...extra };
    const up = []; for (let n = this; n; n = n.parentNode) up.push(n);
    const run = (n, fs) => { e.currentTarget = n; for (const f of fs) try { f.call(n, e); } catch (x) { broke.push(String(x)); } };
    for (const n of [...up].reverse()) if (!e.stopped) run(n, n.on['first ' + type] || []);
    for (const n of up) if (!e.stopped) run(n, [...n.on[type] || [], ...n['on' + type] ? [n['on' + type]] : []]);
    return e;
  }
}
class Text { nodeType = 3; parentNode = null; constructor(t) { this.data = String(t); } get textContent() { return this.data; } }
class El extends Events {
  nodeType = 1; parentNode = null; childNodes = []; attrs = {}; className = ''; value = ''; hidden = false; disabled = false; open = false; offsetWidth = 0;
  selectionStart = 0; selectionEnd = 0; style = { setProperty() { } };
  constructor(doc, tag) { super(); this.doc = doc; this.tagName = tag.toUpperCase(); if (tag !== 'textarea' && tag !== 'input') { delete this.selectionStart; delete this.selectionEnd; } }
  get id() { return this.attrs.id || ''; }
  get dataset() { return Object.fromEntries(Object.entries(this.attrs).filter(([k]) => k.startsWith('data-')).map(([k, v]) => [k.slice(5), v])); }
  get classList() {
    const has = c => this.className.split(/\s+/).includes(c), rm = c => { this.className = this.className.split(/\s+/).filter(x => x !== c).join(' '); };
    return { contains: has, remove: rm, add: c => has(c) || (this.className += ' ' + c), toggle: (c, on) => { rm(c); if (on) this.className += ' ' + c; } };
  }
  setAttribute(k, v) { this.attrs[k] = String(v); if (k === 'readonly') this.readOnly = true; }
  getAttribute(k) { return this.attrs[k] ?? null; }
  removeAttribute(k) { delete this.attrs[k]; }
  getBoundingClientRect() { const y = this.id === 'bar' ? this.doc.bar || 0 : this.doc.far || 0; return { top: y, bottom: y }; }
  get shut() { for (let n = this; n instanceof El; n = n.parentNode) if (n.inert || n.hidden) return true; return false; }   // behind a sheet, or hidden: no focus and no click
  get textContent() { return this.childNodes.map(n => n.textContent).join(''); }
  set textContent(t) { this.replaceChildren(String(t)); }
  append(...kids) { for (const k of kids) { const n = k?.nodeType ? k : new Text(k); if (n.parentNode) n.parentNode.childNodes = n.parentNode.childNodes.filter(x => x !== n); n.parentNode = this; this.childNodes.push(n); } }
  replaceChildren(...kids) { for (const n of this.childNodes) n.parentNode = null; this.childNodes = []; this.append(...kids); this.doc.left(); }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  matches(s) { return test(this, s); }
  closest(s) { for (let n = this; n instanceof El; n = n.parentNode) if (test(n, s)) return n; return null; }
  querySelectorAll(s) { const out = [], walk = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (test(c, s)) out.push(c); walk(c); } }; walk(this); return out; }
  querySelector(s) { return this.querySelectorAll(s)[0] || null; }
  focus() { if (this.doc.contains(this) && !this.disabled && !this.shut) this.doc.at = this; }
  blur() { if (this.doc.at === this) this.doc.at = null; }
  click(detail = 0) { if (!this.disabled) this.fire('click', { detail }); }
  setSelectionRange() { }
  scrollIntoView() { this.doc.seen = this; }
  showModal() { this.open = true; }
  close() { this.open = false; this.fire('close'); }
}
class Doc extends Events {
  at = null; picked = null; hidden = false; title = '';
  constructor() { super(); this.documentElement = new El(this, 'html'); this.documentElement.parentNode = this; this.body = new El(this, 'body'); this.documentElement.append(this.body); }
  left() { if (this.at && !this.contains(this.at)) this.at = null; if (this.picked && !this.contains(this.picked)) this.picked = null; }   // what leaves the page loses the focus and the selection
  contains(n) { return this.documentElement.contains(n); }
  get activeElement() { return this.at || this.body; }
  createElement(t) { return new El(this, t); }
  createElementNS(_, t) { return new El(this, t); }
  getElementById(id) { return this.body.querySelector('[id="' + id + '"]'); }
  querySelector(s) { return this.documentElement.querySelector(s); }
}

const wait = async f => { for (const end = Date.now() + 30000; Date.now() < end; await new Promise(r => setTimeout(r, 2))) if (!f()) return; throw Error('the page did not settle'); };
const tick = () => new Promise(r => setImmediate(r));

async function open(small = false) {   // small: a window where the panel is a sheet
  const doc = new Doc(), win = new Events(), html = fs.readFileSync(path.join(folder, 'fleet.html'), 'utf8'), p = { doc, sends: 0, landed: 0, wrong: [], before: null, inFlight: 0, held: 0, rows: new Map(), typed: new Map(), lost: [], jumped: false, titles: new Map(), small };
  for (const [, tag, attrs] of html.matchAll(/<(\w+)([^>]*\bid="[^>]*)>/g)) {
    const e = doc.createElement(tag); e.setAttribute('id', /\bid="([^"]+)"/.exec(attrs)[1]); e.hidden = /\shidden\b/.test(attrs); doc.body.append(e);
  }
  for (const [box, ids] of [['col', ['bar', 'notice', 'main']], ['side', ['find', 'nav', 'foot', 'keysBtn', 'keys', 'conn']]]) for (const id of ids) doc.getElementById(box).append(doc.getElementById(id));
  let hash = '';
  const selection = { toString: () => doc.picked ? doc.picked.textContent : '', get anchorNode() { return doc.picked; }, removeAllRanges() { doc.picked = null; doc.fire('selectionchange'); } };
  const store = { getItem: () => null, setItem() { }, removeItem() { } };
  const ctx = vm.createContext({ document: doc, window: win, console, navigator: {}, localStorage: store, sessionStorage: store, CSS: { escape: s => s.replace(/["\\]/g, '\\$&') }, AbortSignal, URL,
    location: { get hash() { return hash; }, set hash(h) { hash = h; win.fire('hashchange'); } }, matchMedia: q => ({ get matches() { return /max-width/.test(q) && p.small; }, addEventListener(k, f) { p.resized = f; } }), innerHeight: 800, getSelection: () => selection,
    scrollY: 0, scrollTo(x, y) { ctx.scrollY = y; }, setInterval(f) { p.second = f; }, setTimeout: () => 0, clearTimeout() { },
    fetch: async (url, o = {}) => {
      p.inFlight++;
      try {
        if (url === '/live.json') p.reads = (p.reads || 0) + 1;
        const data = url === '/needs' ? JSON.parse(o.body) : {};
        if (data.op) p.check(data);
        if (o.method && p.slow) { p.held++; try { await p.slow; } finally { p.held--; } }
        if (p.cut || data.op && p.down) throw Error('no answer');
        const r = await fetch(base + url, { ...o, headers: { ...o.headers, ...(o.method ? { Origin: base } : {}) } }), text = await r.text();   // all of it, so that idle() does not find the page between two steps
        if (data.op === 'send' && r.ok) p.landed++;
        if (data.text && r.ok) for (const [k, v] of p.typed) if (v.replace(/\s+/g, ' ').trim() === data.text || p.rows.get(data.id).refs.includes(k) && data.text.includes(v.replace(/\s+/g, ' ').trim())) p.typed.delete(k);   // two drafts may go as one
        if (data.op && p.dark) p.cut = true;   // and nothing after it gets through either
        if (data.op && (p.deaf || p.dark)) throw Error('the answer got lost');
        return { ok: r.ok, status: r.status, json: async () => JSON.parse(data.op && p.torn ? '' : text) };
      } finally { p.inFlight--; }
    } });
  p.run = code => vm.runInContext(code, ctx);
  const words = () => p.box().value.trim().replace(/\s+/g, ' ');
  p.shown = () => doc.getElementById('peek').hidden ? [] : doc.getElementById('peek').querySelector('.goes') ? doc.getElementById('peek').querySelectorAll('.goes b').map(b => [b.textContent, words()]) :   // only the person's words go: the box shows them
    doc.getElementById('peek').querySelectorAll('.card').map(c => [c.querySelector('.whom')?.textContent.replace(/^To | · as a question$/g, ''), c.querySelector('p')?.textContent]);
  p.check = data => {   // what this send says, from the server's own row as the page had it, against the panel as it stood before the press
    const bad = goes => p.wrong.push({ after: p.last, op: data.op, goes, shown: p.before, title: p.title, jumped: p.jumped });
    if (data.op === 'undo') { p.undos = (p.undos || 0) + 1; if (p.target ? p.target !== data.id : p.titles.get(data.id) !== p.title) bad(data.id); return; }
    const row = p.rows.get(data.id), o = row.options.find(x => x.id === data.option);
    const says = m => o.write ? (m.text || '') + data.text.trim().replace(/\s+/g, ' ') : m.text;
    const goes = o.messages.map(m => [m.to.seat, says(m)]);
    if (goes.length) { p.sends++; p.sent = goes.map(g => g[0]); }
    if (o.record) goes.push(['Filed as ' + o.record.key, says(o.record)]);
    if (p.jumped || p.changed || JSON.stringify(goes) !== JSON.stringify(p.before) || row.kind !== 'agent' && p.title !== row.title) bad(goes);
  };
  p.kept = () => {   // every answer that was typed is still there, also when its line is not
    for (const [m, text] of p.typed) if (!p.run('drafts')[m]?.includes(text)) { p.lost.push({ after: p.last, text }); p.typed.delete(m); }
  };
  const chosen = () => p.run('sel && { list: sel.list, id: sel.id, refs: rowOf(sel)?.refs || [] }');
  p.jump = (name, was) => {   // a line that came up by itself is not one the person chose. Moving, clicking or going on past the note is choosing
    const now = chosen(), other = now && was && !(now.list === was.list && (now.id === was.id || now.refs.some(m => was.refs.includes(m))));
    if (/^(poll|land)$/.test(name)) { if (other && now.list !== 'sent') p.jumped = true; }
    else if (other || !now || /^(j|k|Arrow|click|go)/.test(name) || name === 'Enter' && p.changed) p.jumped = false;
  };
  p.hold = () => { let go; p.slow = new Promise(r => { go = r; }); p.land = async () => { p.slow = null; go(); await p.does('land', () => { }); }; };   // sends take a while
  p.idle = () => wait(() => p.inFlight > p.held || p.run('busy'));
  p.does = async (name, f) => { const was = p.run('W') && chosen(); p.before = p.shown(); p.title = doc.getElementById('peek').hidden ? doc.querySelector('li.on .title')?.textContent : doc.getElementById('peek').querySelector('h3')?.textContent; p.last = name; p.changed = !!p.note(); for (const r of p.run('W ? [...W.needs, ...W.agents.map(a => a.row)] : []')) p.rows.set(r.id, r); for (const t of p.run('W?.tracker') || []) p.titles.set(t.id, t.title); f(); await tick(); await p.idle(); await tick(); p.kept(); p.jump(name, was); };
  p.note = () => doc.getElementById('peek').querySelectorAll('.note').find(e => e.id === 'refused')?.textContent;
  p.toast = () => doc.getElementById('toast').textContent;
  p.key = (key, more) => p.does(key, () => {
    const e = doc.activeElement.fire('keydown', { key, ...more });
    if (!e.defaultPrevented && (key === 'Enter' || key === ' ') && doc.activeElement.tagName === 'BUTTON') doc.activeElement.click();   // what a browser does with Enter or Space on a button
  });
  p.click = (e, detail = 1) => p.does('click ' + (e.className || e.tagName), () => { p.target = e.closest('#main div.line')?.s?.id; if (doc.picked) p.run('getSelection().removeAllRanges()'); e.focus(); if (doc.contains(e)) e.click(detail); }).finally(() => { p.target = null; });
  // Typing over words the box did not show loses them.
  p.type = text => p.does('type', () => { const t = doc.activeElement; if (t !== p.box() || t.readOnly) return; const was = t.value; t.value = text; for (const m of p.run('held.row.refs')) { if (p.typed.has(m) && !was.includes(p.typed.get(m))) p.lost.push({ after: 'type', text: p.typed.get(m) }); p.typed.set(m, text); } t.fire('input'); });
  p.go = hash => p.does('go', () => p.run(`go('${hash}')`));
  p.poll = () => p.does('poll', () => p.run('refresh()'));
  p.select = e => { doc.picked = e; };
  p.line = re => doc.getElementById('main').querySelectorAll('div.line').find(e => re.test(e.textContent));
  p.box = () => doc.getElementById('peek').querySelector('textarea');
  for (const f of ['board.js', 'fleet.js']) vm.runInContext(fs.readFileSync(path.join(folder, f), 'utf8'), ctx, { filename: f });
  await p.idle();
  p.run('if (W) { ui.open.nudges = true; render(); }');   // most scenes use the lines under Can wait too
  return p;
}

const say = {};
async function scene(name, f, small) {
  await change('reset');
  const p = await open(small), note = await f(p).catch(x => ({ failed: String(x?.stack || x) }));
  say[name] = { sends: p.sends, landed: p.landed, wrong: p.wrong, lost: p.lost, broke: broke.splice(0), ...note };
}
const RENAME = /Rename the column/, NOVA = /nova asks you/;
const answer = async (p, line, text) => { await p.click(p.line(line)); await p.key('1'); if (text) await p.type(text); };
const asked = async (p, ...seats) => { for (const s of seats) await change('ask ' + s); await p.poll(); };
const button = p => p.doc.getElementById('sendBtn'), kind = p => p.run('rowOf(sel)?.kind || sel?.list');

// ---------- one frozen send: only what the panel shows goes out
await scene('on load, Enter opens the answer box of a question', async p => { await change('hand over'); await p.poll(); const q = await open(); await q.key('Enter'); return { focus: q.doc.activeElement === q.box() }; });
await scene('a digit and Enter with page text selected', async p => {
  p.select(p.doc.getElementById('statusSub'));
  await p.key('1'); const shown = p.shown(); await p.key('Enter');
  return { shown: shown.length };
});
await scene('J, a digit and Enter with page text selected', async p => {
  p.select(p.doc.getElementById('statusSub'));
  for (const k of ['j', '1']) await p.key(k);
  if (p.doc.activeElement.tagName !== 'TEXTAREA') await p.key('Enter');
});
await scene('Enter on a focused line that is not the chosen one', async p => { await p.key('1'); p.line(/asks you/).focus(); await p.key('Enter'); return { chosen: kind(p) }; });
await scene('a click that leaves the focus in an answer box', async p => {   // as a screen reader may click
  await answer(p, NOVA, 'Keep both.');
  await p.does('click', () => p.doc.getElementById('main').querySelectorAll('button.opt').find(b => b.textContent.includes('claude first')).click());
  const shown = p.shown().map(c => c[0]); await p.key('Enter');
  return { shown };
});
await scene('an old pick on another line', async p => { await p.key('1'); await p.click(p.line(NOVA)); await p.click(p.line(/^claude and reed/)); return { cards: p.shown().length }; });
await scene('the row of an open copy leaves, then Enter', async p => {
  await p.click(p.line(/kai is quiet/)); await p.key('1'); const cards = p.shown().length;
  await change('kai'); await p.poll(); const still = p.shown().length === cards; await p.key('Enter');
  const note = p.note(); await p.key('Enter');
  return { still, note, go: !!button(p) };
});
await scene('the chosen row leaves, then a digit and Enter', async p => {
  await p.click(p.line(/kai is quiet/)); await change('kai'); await p.poll(); const now = kind(p);
  for (const k of ['2', 'Enter', '1', 'Enter', 's', 'Enter', 'u']) await p.key(k);
  return { now };
});
await scene('a question changes while its answer is typed, then Enter', async p => {
  await asked(p, 'reed'); await answer(p, RENAME, 'Yes, call it total_minor.');
  await asked(p, 'iris'); const before = p.shown().map(c => c[0]);
  await p.key('Enter'); const refused = p.note(), text = p.box()?.value, cards = p.shown().map(c => c[0]);
  await p.type('Yes, call it total.'); await p.key('Enter'); const first = p.landed, now = p.box().value;
  await p.key('Enter');
  return { before, refused, text, now, cards, first, toast: p.toast() };
});
await scene('a question changes while its answer is typed, then a click on Send', async p => {
  await asked(p, 'reed'); await answer(p, RENAME, 'Yes.'); await asked(p, 'iris');
  await p.click(button(p)); const go = button(p).textContent; await p.click(button(p)); const first = p.landed; await p.click(button(p));
  return { go, first };
});
await scene('yes to a release that an agent suggests', async p => {
  await change('wants release'); await p.poll(); await p.click(p.line(/^nova.*Publish 2\.7/)); const says = p.doc.getElementById('peek').textContent.replace(/\s+/g, ' ');
  await p.key('y'); const first = p.landed, cards = p.shown(); for (let n = 0; n < 3; n++) await p.key('y', { repeat: true }); await p.key('Enter');
  return { kind: /Asked you · release/.test(says), says: /Suggests ?publish it now ?To undo ?It did not say how/.test(says), once: !/recommend:/.test(says), first, cards, toast: p.toast(), row: !!p.line(/Publish 2\.7/) };
});
await scene('your own words on a push that an agent suggests', async p => {
  await change('wants push'); await p.poll(); await answer(p, /Publish 2\.7/, 'Not yet.'); const cards = p.shown(), undo = /To undo ?revert it/.test(p.doc.getElementById('peek').textContent); await p.key('Enter'); return { cards, undo };
});
await scene('Y on a focused line that is not the chosen one', async p => { await change('wants release'); await p.poll(); await p.key('1'); await p.key('Escape'); p.line(/Publish 2\.7/).focus(); await p.key('y'); const cards = p.shown().length; await p.key('y'); return { cards, then: p.shown() }; });
const PRICE = /picks price/;
await scene('an answer to a handback', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); const cards = p.shown().map(([to, text]) => [to.replace(/-\d+$/, ''), text]); await p.key('Enter');
  return { cards, toast: p.toast(), now: kind(p), row: !!p.line(/^reed.*picks price/), left: Object.values(p.run('drafts')).filter(Boolean) };
});
await scene('an answer to an agent that has closed', async p => {
  await answer(p, /picks the flag name/, 'Ledger.'); const cards = p.shown(); await p.key('Enter');
  return { cards: cards.map(c => c[1]), to: cards[0][0], toast: p.toast() };
});
await scene('a handback is replaced while its answer is typed', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); await change('next reed 2'); await p.poll(); const still = p.doc.getElementById('peek').querySelector('h3').textContent;
  await p.key('Enter'); const note = p.note(), text = p.box().value, first = p.landed;
  await p.key('Enter'); const now = p.doc.getElementById('peek').querySelector('h3').textContent; await p.key('Enter');
  return { still, note, text, first, now, toast: p.toast() };
});
await scene('a handback is replaced while its draft waits', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); await p.key('Escape'); await change('next reed 2'); await p.poll();
  await p.click(p.line(PRICE)); await p.key('1'); const note = p.note(), text = p.box().value; await p.key('Enter'); const first = p.sends; await p.key('Escape'); await p.key('1');
  return { note, text, first, again: !!p.note() };
});
await scene('a question asked again is lost, and the first is in the log', async p => {
  await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('h'); await p.key('Enter'); await change('settle'); await p.poll();
  await p.click(p.line(/^kai/)); await p.key('h'); p.down = true; await p.key('Enter'); p.down = false; return { toast: p.toast(), held: p.run('held?.state') };
});
await scene('one of two askers gets the answer', async p => { await asked(p, 'reed', 'iris'); await answer(p, RENAME, 'Yes.'); await change('half'); await p.key('Enter'); return { toast: p.toast() }; });
await scene('an answer goes out and cannot be filed', async p => { await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); await change('unfiled'); await p.key('Enter'); return { toast: p.toast() }; });
await scene('its author closes while the answer is typed', async p => {
  await change('next kai 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); await change('shut kai'); await p.poll();
  await p.key('Enter'); const first = p.landed, note = p.note(), to = p.shown()[0][0]; await p.key('Enter'); await p.key('Enter');
  return { first, note, to, toast: p.toast() };
});
await scene('an answer that looks like a key', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Use AKIA' + 'ABCDEFGHIJKLMNOP.'); await p.key('Enter');
  return { note: p.note(), kept: !!p.box().value };
});
await scene('the first asker leaves while the answer is typed', async p => {
  await asked(p, 'reed', 'iris'); await answer(p, RENAME, 'Yes.');
  await change('withdraw reed'); await p.poll(); await p.key('Enter');
  const first = p.landed, text = p.box()?.value;
  for (const k of ['Enter', 'Enter']) await p.key(k);
  return { first, text };
});
await scene('the question is withdrawn while its answer is typed', async p => {
  await asked(p, 'reed'); await answer(p, RENAME, 'Yes.'); await change('withdraw reed'); await p.poll(); await p.key('Enter');
  return { note: p.note(), text: p.box()?.value, fixed: p.box()?.readOnly };
});
await scene('a poll does not put another question under the Send button', async p => {
  await p.click(p.line(/reed has not seen/)); await p.key('1'); const cards = p.shown().length;
  await change('hand over'); await p.poll(); const still = p.shown().length === cards;
  await p.click(button(p));
  return { still, note: p.note() };
});
await scene('a double-click on Send', async p => {
  await p.key('1'); await p.click(button(p));
  const b = p.doc.getElementById('peek').querySelectorAll('button').find(e => /^Undo/.test(e.textContent));
  await p.does('second click', () => b.click(2));
  return { undone: p.run('W.tracker').length === 0 };
});
await scene('an answer of two lines shows as it goes out', async p => { await answer(p, NOVA, 'one\n- two'); await p.key('Enter'); });

// ---------- one draft per question: only a send of those words clears it
await scene('an answer from its box', async p => { await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); return { left: Object.values(p.run('drafts')).filter(Boolean), now: kind(p), focus: p.doc.activeElement.tagName, toast: p.toast() }; });
await scene('a send fails', async p => {
  await answer(p, NOVA, 'Keep both.'); p.down = true; await p.key('Enter'); p.down = false;
  return { toast: p.toast(), text: p.box()?.value, focus: p.doc.activeElement === p.box() };
});
await scene('one answer goes while another waits', async p => { await asked(p, 'reed'); await answer(p, RENAME, 'Later.'); await p.key('Escape'); await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); await answer(p, RENAME); return { text: p.box()?.value }; });
await scene('set aside after typing, then restored', async p => {
  await answer(p, NOVA, 'Keep both.'); await p.key('Escape'); await p.key('2'); await p.key('Enter');
  const gone = !p.line(NOVA); await p.does('restore', () => p.run("save({ op: 'aside', id: W.aside[0], on: false })")); await answer(p, NOVA);
  return { gone, text: p.box()?.value };
});

// ---------- one send at a time, and the status line names it
await scene('typing on after a click on Send', async p => {
  await answer(p, NOVA, 'No.'); p.hold(); await p.click(button(p)); await p.click(p.box()); await p.type('No, wait.'); const text = p.box().value;
  await p.land();
  return { text, left: Object.values(p.run('drafts')).filter(Boolean) };
});
await scene('another line is clicked while an answer is going out', async p => {
  await asked(p, 'reed'); await answer(p, RENAME, 'Yes.'); p.hold(); await p.key('Enter');
  await p.click(p.line(NOVA)); const busy = p.toast(), text = p.box().value; await p.poll(); await p.key('Enter');
  await p.land();
  return { busy, text, now: kind(p), toast: p.toast() };
});
await scene('the row leaves while its send is going out', async p => {
  await p.click(p.line(/kai is quiet/)); await p.key('1'); p.hold(); await p.key('Enter'); await change('kai'); await p.poll(); await p.land();
  await p.key('Escape'); await p.key('j');
  return { now: kind(p) };
});
await scene('the page changes while a send is going out, and it fails', async p => {
  await answer(p, NOVA, 'Keep both.'); p.hold(); await p.key('Enter'); await p.go('#/activity'); const still = p.run('held?.state'); p.down = true; await p.land(); p.down = false;
  const toast = p.toast(); await p.go('#/'); await answer(p, NOVA); const text = p.box()?.value; await p.key('Enter');
  return { still, toast, text };
});
await scene('an open copy when the page changes, and a poll while typing', async p => {
  await answer(p, NOVA, 'Keep both.'); const b = p.box(); await change('any 1'); await p.poll(); const kept = p.box() === b && p.doc.activeElement === b;
  await p.go('#/activity'); return { kept, open: !!p.run('held') };
});
await scene('Enter on Close', async p => { await p.key('1'); p.doc.getElementById('peek').querySelectorAll('button').find(b => /^Close/.test(b.textContent)).focus(); await p.key('Enter'); return { open: !!p.run('held') }; });
await scene('a choice or an Undo on another line is clicked while a send is going out', async p => {
  await p.key('1'); await p.key('Enter'); await p.click(p.line(/reed has not seen/)); await p.key('1'); p.hold(); await p.key('Enter');
  const off = p.doc.getElementById('peek').querySelectorAll('button').every(b => b.disabled), at = () => p.run('held.row.title');
  await p.click(p.doc.getElementById('main').querySelectorAll('button.opt').find(b => /^1Answer/.test(b.textContent))); const one = at();
  await p.click(p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent))); const two = at();
  await p.land();
  return { off, same: one === two && /^reed has not seen/.test(one), left: p.run('W.tracker').length, now: kind(p) };
});
await scene('Undo clicked twice while the first is going out', async p => {
  await p.key('1'); await p.key('Enter'); p.hold();
  for (let n = 0; n < 2; n++) await p.click(p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent)));
  await p.land(); return { undos: p.undos, toast: p.toast(), left: p.run('W.tracker').length };
});
await scene('a digit and Space', async p => { await p.key('1'); await p.key(' '); await p.key(' '); });
await scene('page text is selected while a request answer goes out', async p => {
  await p.go('#/r/t1'); const main = p.doc.getElementById('main'), t = main.querySelector('textarea'), go = main.querySelectorAll('button').find(b => /^Send answer/.test(b.textContent));
  await p.does('type there', () => { t.value = 'Yes.'; t.fire('input'); }); p.select(main.querySelector('h1')); go.focus(); p.hold();
  await p.key('Enter'); const off = go.disabled && t.readOnly; go.disabled = false; await p.key('Enter'); const posts = p.held; await p.land(); return { off, posts };
});
await scene('Send is in view after each pick and refusal', async p => {
  const at = () => p.doc.contains(p.doc.seen) && p.doc.seen.id, seen = [];
  await p.key('1'); seen.push(at()); await p.key('Escape'); await asked(p, 'reed'); await answer(p, RENAME, 'Yes.'); seen.push(at()); await asked(p, 'iris'); await p.key('Enter'); seen.push(at());
  await p.key('Enter'); seen.push(at()); await change('withdraw reed'); await change('withdraw iris'); await p.poll(); await p.key('Enter'); seen.push(at()); return { seen };
});
await scene('an asker leaves from under two joined drafts', async p => {
  await asked(p, 'reed', 'iris'); await p.click(p.line(RENAME)); p.run("rowOf(sel).refs.forEach((m, i) => { drafts[m] = ['First.', 'Second.'][i]; })"); await answer(p, RENAME); const open = p.box().value;
  await change('withdraw reed'); await p.poll(); await p.key('Enter'); return { open, now: p.box().value };
});
await scene('an answer over the limit', async p => { await answer(p, NOVA, 'x'.repeat(2001)); await p.key('Enter'); return { note: p.note(), kept: p.box().value.length }; });
const agents = async (p, who) => { await p.go('#/agents'); await p.click(p.line(new RegExp('^' + who))); await p.key('Enter'); };
await scene('a message to an agent, then U', async p => {
  await agents(p, 'claude'); const name = p.box().getAttribute('aria-label'); await p.type('Use the new\nname.'); const cards = p.shown(); await p.key('Enter');
  const toast = p.toast(), now = kind(p), left = Object.values(p.run('drafts')).filter(Boolean); await p.key('u'); return { name, cards, toast, now, left, after: p.run('W.tracker').length };
});
await scene('W on a focused line that is not the chosen one', async p => { await p.go('#/agents'); await p.click(p.line(/^claude/)); p.line(/^nova/).focus(); await p.key('w'); const open = !!p.run('held'); await p.key('w'); return { open, to: p.shown()[0][0] }; });
await scene('an Enter that ends a composition in the name box', async p => {
  p.run("ui.also = 'Ad'; render()"); const t = () => p.doc.getElementById('main').querySelector('input'); t().focus(); await p.key('Enter', { isComposing: true }); await p.key('Enter', { keyCode: 229 }); return { still: !!t() };
});
await scene('an agent acts while a message to it is typed', async p => { await agents(p, 'claude'); await p.type('Use the new name.'); await change('next claude 1'); await p.poll(); await p.key('Enter'); return { toast: p.toast() }; });
await scene('an agent closes while a message to it is typed', async p => {
  await agents(p, 'kai'); await p.type('Use the new name.'); await change('shut kai'); await p.poll(); await p.key('Enter');
  return { note: p.note(), text: p.box().value, fixed: p.box().readOnly };
});
await scene('two messages to one agent, the reply to the first lost', async p => {
  await agents(p, 'claude'); await p.type('One.'); p.deaf = true; await p.key('Enter'); p.deaf = false; const toast = p.toast();
  await agents(p, 'claude'); const box = p.box().value; await p.type('Two.'); await p.key('Enter'); return { toast, box, went: p.run('W.tracker.map(t => t.people[0].body)').sort() };
});
const dark = async (p, f) => { p.dark = true; await f(); p.dark = p.cut = false; await p.poll(); };   // sent, and the page is offline until the next read
const logged = (p, re) => p.run('W.tracker').flatMap(t => t.people.map(x => x.body)).filter(b => re.test(b)).length;
await scene('a message goes out as the page goes offline', async p => {
  await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type('One.'); let off;
  await dark(p, async () => { await p.key('Enter'); off = p.toast(); }); const toast = p.toast(), now = kind(p); for (let n = 0; n < 3; n++) await p.key('Enter');
  return { off, toast, now, once: logged(p, /^One\.$/), left: Object.values(p.run('drafts')) };
});
await scene('an answer to a handback goes out as the page goes offline', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); await dark(p, () => p.key('Enter'));
  return { toast: p.toast(), once: logged(p, /Forty/), open: !!p.run('held') };
});
await scene('a message goes out as the page goes offline, and other words are open by then', async p => {
  await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type('One.');
  await dark(p, async () => { await p.key('Enter'); await p.click(p.line(/^nova/)); await p.key('w'); await p.type('Two.'); });
  const toast = p.toast(), text = p.box().value; await p.key('Escape'); await p.click(p.line(/^claude/)); await p.key('w');
  return { toast, text, box: p.box().value };
});
await scene('an answer cannot be filed, and the reply got lost too', async p => { await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); await change('unfiled'); p.deaf = true; await p.key('Enter'); return { toast: p.toast() }; });
await scene('the same words to an agent again, and they do not go out', async p => {
  const say = async () => { await p.click(p.line(/^claude/)); await p.key('w'); await p.type('Go on.'); await p.key('Enter'); };
  await p.go('#/agents'); await say(); p.down = true; await say(); const toast = p.toast(); p.down = false; await p.poll();
  return { toast, after: p.toast(), once: logged(p, /^Go on\.$/) };
});
await scene('half of a choice goes, then the press again', async p => {
  await p.key('1'); await change('half'); await p.key('Enter'); const note = p.toast(), row = !!p.line(/^claude and reed/); await p.key('Enter'); await p.key('Enter');
  return { note, row, toast: p.toast(), left: !!p.line(/^claude and reed/), went: logged(p, /export|go first|Pause/) };
});
await scene('half of a choice goes, then the rest and its reply gets lost', async p => { await p.key('1'); await change('half'); await p.key('Enter'); await p.key('Enter'); p.deaf = true; await p.key('Enter'); return { toast: p.toast() }; });
await scene('another window writes other words to the agent while a message is not confirmed', async p => {
  const say = async (p, text) => { await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type(text); await p.key('Enter'); };
  p.down = true; await say(p, 'One.'); p.down = false; const q = await open(); await say(q, 'Two.'); await p.poll();
  return { toast: p.toast(), other: q.toast(), text: p.box().value };
});
await scene('another window asks the same question from another line while it is not confirmed', async p => {
  await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('h'); p.down = true; await p.key('Enter'); p.down = false;
  const q = await open(); await q.click(q.line(/kai is quiet/)); await q.key('h'); await q.key('Enter'); await p.poll(); const toast = p.toast();
  await p.key('Enter'); await p.key('Enter'); return { toast, then: p.toast(), once: logged(p, /^kai is quiet/) };
});
await scene('another window answers first, in the same words', async p => { await answer(p, NOVA, 'Keep both.'); const q = await open(); await answer(q, NOVA, 'Keep both.'); await q.key('Enter'); p.typed.clear(); /* the other window sent them */ await p.key('Enter'); return { toast: p.toast(), left: Object.values(p.run('drafts')).filter(Boolean) }; });
await scene('a draft for an agent and one for a question', async p => {
  await answer(p, NOVA, 'Keep both.'); await p.key('Escape'); await agents(p, 'nova'); const box = p.box().value; await p.type('Hello.'); await p.key('Escape'); await p.go('#/'); await answer(p, NOVA); return { box, text: p.box().value };
});
await scene('two questions become one while both have a draft', async p => {
  await asked(p, 'reed', 'iris', 'reed'); const [a, b] = [0, 1].map(n => p.doc.getElementById('main').querySelectorAll('div.line').filter(e => RENAME.test(e.textContent))[n].s);
  for (const [s, t] of [[a, 'First.'], [b, 'Second.']]) { await p.click(p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s.id === s.id)); await p.key('1'); await p.type(t); }
  await change('withdraw reed'); await p.poll(); await p.key('Enter'); const text = p.box().value;
  await p.key('Enter'); await p.key('Enter');
  return { text, left: Object.values(p.run('drafts')).filter(Boolean) };
});
await scene('nudges stay folded and are not counted', async p => {
  const main = p.doc.getElementById('main'), seen = () => main.querySelectorAll('div.line').filter(e => /is quiet|has not seen/.test(e.textContent)).length, fold = () => main.querySelectorAll('button.fold').find(b => /Can wait/.test(b.textContent));
  const open = seen(); await p.click(p.line(/kai is quiet/)); await p.click(fold()); const left = p.run('sel'), says = fold().textContent;
  const lines = p.run('order().filter(x => isNudge(rowOf(x) || {})).length'), count = p.run('decisions().length'), h1 = main.querySelector('h1').textContent, nav = p.doc.getElementById('nav').querySelector('span.count').textContent;
  return { open, folded: seen(), left, says, lines, same: h1 === count + ' things need you' && nav === String(count) && p.doc.title.startsWith(`(${count})`), all: p.run('W.needs.length') - count };
});
await scene('the latest report beside a question opens over an answer being typed', async p => {
  await answer(p, NOVA, 'Keep both.'); const fact = p.doc.getElementById('peek').querySelectorAll('button.fact'), says = fact.map(b => b.textContent.replace(/ · .*/, ''));
  await p.click(fact[0]); const open = p.run('drawer.open'); await p.key('Enter'); const sends = p.sends; p.run('drawer.close()'); return { says, open, first: sends, text: p.box().value };
});
await scene('an agent you owe an answer is marked', async p => { await p.go('#/agents'); return { nova: /Waits on you/.test(p.line(/^nova/).textContent), kai: /Waits on you/.test(p.line(/^kai/).textContent) }; });
await scene('what a quiet agent is asked changes under an open copy', async p => {
  await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('h'); const before = JSON.stringify(p.shown());
  await change('plan'); await p.poll(); const still = JSON.stringify(p.shown()) === before; await p.key('Enter');
  return { still, note: p.note(), new: /import tests/.test(p.shown()[0][1]) };
});
await scene('S and Enter on Agents, then U', async p => { await p.go('#/agents'); await p.key('s'); await p.key('Enter'); const now = kind(p); await p.key('u'); return { now, left: p.run('W.tracker').length }; });
await scene('a double-click on Undo in the list', async p => {
  await p.key('1'); await p.key('Enter'); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.key('Enter');
  const undo = () => p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent));
  await p.click(undo()); await p.click(undo(), 2); return { left: p.run('W.tracker').length };
});
await scene('typing on in a request while its answer is going out', async p => {
  await p.go('#/r/t1'); const main = p.doc.getElementById('main'), t = () => main.querySelector('textarea'), type = text => p.does('type there', () => { if (!t().readOnly) { t().value = text; t().fire('input'); } });
  await type('Yes.'); p.hold(); await p.click(main.querySelectorAll('button').find(b => /^Send answer/.test(b.textContent)));
  const fixed = t().readOnly; await type('Yes, but wait.'); await p.land(); return { fixed: !!fixed, left: t()?.value || '' };
});
await scene('Undo in the list on a line that is not the chosen one', async p => {
  await p.key('1'); await p.key('Enter'); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.key('Enter');
  const other = p.run('W.tracker').map(t => t.id).find(id => id !== p.run('sel').id);
  await p.click(p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.id === other).querySelectorAll('button').find(b => /^Undo/.test(b.textContent)));
  return { left: p.run('W.tracker').length, other: !p.run('W.tracker').some(t => t.id === other) };
});
await scene('Enter in an empty box', async p => { await answer(p, NOVA); await p.key('Enter'); return { held: p.run('held.state'), toast: p.toast() }; });
await scene('a reply nobody can read', async p => { await p.key('1'); p.torn = true; await p.key('Enter'); p.torn = false; return { toast: p.toast(), held: p.run('held?.state') }; });
await scene('offline, then back', async p => {
  await answer(p, NOVA, 'Keep both.'); p.cut = true; await p.poll(); await p.key('Enter'); const toast = p.toast(), first = p.sends;
  p.cut = false; await p.poll(); await p.click(button(p));
  return { toast, first };
});
await scene('the server took it and its reply got lost', async p => {
  await answer(p, NOVA, 'Keep both.'); p.deaf = true; await p.key('Enter'); p.deaf = false; const toast = p.toast(); await p.key('Enter');
  return { toast, left: Object.values(p.run('drafts')).filter(Boolean) };
});
await scene('another window answers first, in other words', async p => {
  await answer(p, NOVA, 'Keep both.'); const q = await open(); await answer(q, NOVA, 'Drop one.'); await q.key('Enter'); await p.key('Enter');
  return { note: p.note(), text: p.box()?.value, other: q.toast() };
});
await scene('only one of two messages goes', async p => { await p.key('1'); await change('half'); await p.key('Enter'); return { toast: p.toast(), held: p.run('held?.state') }; });
await scene('keys while a send is going out', async p => {
  await p.key('1'); p.hold(); await p.key('Enter');
  for (const k of ['Enter', '2', 'u', 's', 'j']) await p.key(k);
  const busy = p.toast(); await p.click(button(p)); await p.land();
  return { busy, now: kind(p), undone: p.run('W.tracker').length === 0 };
});

// ---------- held keys, composed text and Shift
await scene('Enter held down on another line', async p => {
  await p.click(p.line(NOVA)); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.click(p.line(NOVA)); p.line(/^claude and reed/).focus();
  await p.key('Enter'); await p.key('1'); for (let n = 0; n < 5; n++) await p.key('Enter', { repeat: true });
  const held = p.landed; await p.key('Enter');
  return { held };
});
await scene('Enter held down in an answer box, or that ends a composition, or with Shift', async p => {
  await answer(p, NOVA, 'Keep');
  for (const more of [{ repeat: true }, { isComposing: true }, { keyCode: 229 }, { shiftKey: true }]) await p.key('Enter', more);
});
await scene('U held down, and on a focused line', async p => {
  await p.key('1'); await p.key('Enter'); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.key('Enter');
  const all = p.run('W.tracker').map(t => t.id); const other = all.find(id => id !== p.run('sel').id); p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s.id === other).focus();
  await p.key('u', { repeat: true }); const held = p.run('W.tracker').length;
  await p.key('u'); const first = p.run('W.tracker').length; await p.key('u');
  return { sent: all.length, held, first, other: !p.run('W.tracker').some(t => t.id === other), left: p.run('W.tracker').length };
});
await scene('U after the chosen message was taken back in another window', async p => {
  await p.key('1'); await p.key('Enter'); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.key('Enter');
  await p.go('#/activity'); const [a] = p.run('W.tracker'); await p.click(p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.id === a.id));
  const q = await open(); await q.go('#/activity'); await q.click(q.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.id === a.id)); await q.key('u');
  await p.poll(); await p.key('u');
  return { left: p.run('W.tracker').length, wrong2: q.wrong };
});
await scene('K, S and Enter from a panel with no Send button', async p => {
  p.run("sel = { list: 'handled', id: 'all' }; render()"); p.select(p.doc.getElementById('statusSub'));
  for (const k of ['k', 's', 'Enter']) await p.key(k);
  return { stuck: !!p.run('held') };
});

// ---------- on a small window the panel is a sheet: only the person opens it, and it leaves the page where it was
const peek = p => p.doc.getElementById('peek'), at = p => ({ sheet: !peek(p).hidden, y: p.run('scrollY'), line: p.doc.activeElement.s?.id === p.run('sel?.id') });
await scene('a sheet opens on a tap and leaves on Escape', async p => {
  p.run('scrollY = 600'); const load = at(p).sheet; await p.key('j'); await p.key('j'); const moved = at(p).sheet; await p.click(p.line(NOVA));
  const open = at(p).sheet, modal = peek(p).getAttribute('aria-modal'), behind = p.line(NOVA).shut; p.run('scrollY = 0');   // as a phone keyboard may move the page
  await p.key('1'); await p.type('Keep both.'); await p.key('Escape'); const after = at(p); await p.key('1');
  return { load, moved, open, modal, behind, after, free: !p.doc.getElementById('main').shut || peek(p).hidden, text: p.box().value };
}, true);
await scene('a sheet leaves after a send', async p => {
  p.run('scrollY = 600'); await answer(p, NOVA, 'Keep both.'); p.run('scrollY = 0'); await p.key('Enter'); return { toast: p.toast(), after: at(p), now: kind(p), free: !p.doc.getElementById('main').shut };
}, true);
await scene('a sheet leaves on a tap beside it, on its cross and on Close, and not during a send', async p => {
  const said = [], shut = { beside: () => p.doc.getElementById('veil'), cross: () => peek(p).querySelector('.x'), close: () => peek(p).querySelectorAll('button').find(b => /^Close/.test(b.textContent)) };
  for (const f of Object.values(shut)) { p.run('scrollY = 600'); await p.click(p.line(NOVA)); await p.key('1'); if (!said.length) await p.type('Keep both.'); p.run('scrollY = 0'); await p.click(f()); said.push(at(p)); }
  await p.key('1'); p.hold(); await p.key('Enter'); await p.click(shut.beside()); const busy = at(p).sheet, toast = p.toast(); await p.land(); return { said, busy, toast, after: at(p).sheet };
}, true);
await scene('the row under a sheet leaves', async p => {
  p.run('scrollY = 600'); await p.click(p.line(/kai is quiet/)); const open = at(p).sheet; p.run('scrollY = 0'); await change('kai'); await p.poll(); const y = p.run('scrollY'); await p.key('j'); return { open, y, after: at(p).sheet };
}, true);
await scene('U on Agents, where no line shows the message, shows it first', async p => {
  await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type('One.'); await p.key('Enter');
  const after = at(p).sheet; await p.key('u'); const left = p.run('W.tracker').length, sheet = at(p).sheet, says = p.doc.getElementById('peek').textContent.includes('One.');
  await p.key('u'); return { after, left, sheet, says, gone: p.run('W.tracker').length, end: at(p).sheet };
}, true);
await scene('U on a sent line that is off screen shows it first', async p => {
  await p.key('1'); await p.key('Enter'); p.doc.far = 5000; await p.key('u'); const left = p.run('W.tracker').length, sheet = at(p).sheet; await p.key('u'); return { left, sheet, gone: p.run('W.tracker').length };
}, true);
await scene('U on a sent line under the top bar shows it first', async p => {
  await p.key('1'); await p.key('Enter'); p.doc.bar = 85; p.doc.far = 40; await p.key('u'); return { left: p.run('W.tracker').length, sheet: at(p).sheet };
}, true);
await scene('an undo that lands on another page leaves the focus there', async p => {
  await p.key('1'); await p.key('Enter'); p.hold(); p.does('u', () => p.doc.activeElement.fire('keydown', { key: 'u' })); await wait(() => !p.held);
  await p.does('go', () => { p.run("go('#/new')"); p.doc.getElementById('main').querySelector('input').focus(); }); const typing = p.doc.activeElement.tagName; await p.land(); return { typing, then: p.doc.activeElement.tagName, left: p.run('W.tracker').length };
}, true);
await scene('a send that fails keeps the sheet and the words', async p => { await answer(p, NOVA, 'Keep both.'); p.down = true; await p.key('Enter'); p.down = false; return { sheet: at(p).sheet, text: p.box().value, note: p.note() }; }, true);
await scene('Undo in the list opens no sheet', async p => {
  await p.key('1'); await p.key('Enter'); await p.click(p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent))); return { sheet: at(p).sheet, left: p.run('W.tracker').length };
}, true);
await scene('Enter opens a sheet on a line with nothing to send, and the window grows', async p => {
  await p.key('1'); await p.key('Enter'); const sent = at(p).sheet; await p.key('Enter'); const open = at(p).sheet; p.small = false; await p.does('grow', () => p.resized());
  return { sent, open, panel: !peek(p).hidden, free: !p.doc.getElementById('main').shut, veil: !p.doc.getElementById('veil').hidden };
}, true);

// ---------- what a row offers
await scene('Send sits under the box, and one line says who gets the words', async p => {
  const order = () => peek(p).childNodes.map(e => e.id === 'sendBtn' ? 'send' : e.tagName === 'TEXTAREA' ? 'box' : e.className).filter(x => /^(send|box|card|goes|pairs)$/.test(x));
  await asked(p, 'reed', 'iris'); await answer(p, RENAME); const goes = peek(p).querySelector('.goes'), one = goes.textContent; await p.type('Yes.\nAnd soon.'); const two = goes.querySelectorAll('span')[0].hidden, plain = order(); await p.key('Escape');
  await answer(p, /picks the flag name/); const filed = order(); await p.key('Escape'); await p.click(p.line(/^claude and reed/)); await p.key('1'); return { one: one.replace(', as one line', ''), two, plain, filed, clash: order() };
});
await scene('a question that is only a record is answered from its row', async p => {
  await answer(p, /Approve Stage 2/, 'Approved.'); const cards = p.shown().map(([to, text]) => [to.replace(/-\d+$/, ''), text]); await p.key('Enter'); return { cards, toast: p.toast(), row: !!p.line(/Approve Stage 2/) };
});
await scene('a recorded question is replaced while its draft waits', async p => {
  await answer(p, /Approve Stage 2/, 'Approved.'); await p.key('Escape'); await change('stage 3'); await p.poll(); await p.click(p.line(/Approve Stage 3/)); await p.key('1'); return { note: p.note(), text: p.box().value };
});
await scene('a row with nothing to send opens', async p => {
  const line = p.line(/closed before answering/), says = line.querySelectorAll('button').map(b => b.textContent); await p.click(line.querySelectorAll('button')[0]); return { says, at: p.run('route.view') };
});
await scene('U on an answer that nobody has seen', async p => {
  await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); const seen = p.run('W.tracker[0].people[0].seen'), says = peek(p).textContent; await p.key('u'); return { seen, toast: p.toast(), panel: /An answer can’t be taken back/.test(says), left: p.run('W.tracker').length };
});
await scene('another window sends half of the other choice', async p => {
  await p.key('1'); const q = await open(); await q.key('2'); await change('half'); await q.key('Enter'); await p.key('Enter'); const note = p.note(); await p.key('Escape'); const left = p.line(/^claude and reed/).querySelectorAll('button').length;
  await p.key('1'); const cards = p.shown().length; await p.key('Enter'); return { note, left, cards, toast: p.toast(), other: q.wrong };
});
await scene('a quiet agent in a clash is not counted as working', async p => {
  const work = p.doc.getElementById('main').querySelectorAll('section').find(s => s.getAttribute('aria-label') === 'Working now'), rows = work.querySelectorAll('div.line').map(e => e.s.id), clash = p.run("W.agents.filter(a => a.clash).map(a => a.state)");
  return { clash, idle: rows.filter(s => p.run(`W.agents.find(a => a.seat === '${s}').state`) !== 'active'), same: p.doc.getElementById('statusSub').textContent.startsWith(rows.length + ' agent') && p.doc.getElementById('nav').textContent.includes('Working' + rows.length) };
});
await scene('the sidebar lists every agent once, by what it waits for', async p => {
  const nav = p.doc.getElementById('nav'), names = () => nav.querySelectorAll('a.agent').map(e => e.getAttribute('href').slice(4)), kids = () => nav.childNodes.map(e => e.className === 'label' ? e.textContent : e.tagName === 'BUTTON' ? '+' + e.textContent : e.getAttribute('href')?.slice(4)).filter(Boolean);
  const says = kids(); for (const b of nav.querySelectorAll('button').map(b => b.getAttribute('data-fid'))) await p.click(nav.querySelectorAll('button').find(e => e.getAttribute('data-fid') === b));
  const all = names(), every = p.run('W.agents.map(a => a.seat)');
  return { says, once: new Set(all).size === all.length && [...all].sort().join() === [...every].sort().join(), foot: p.doc.getElementById('foot').querySelectorAll('a').map(a => a.getAttribute('href')) };
});
await scene('a long agent list folds, and its number is the one on the page', async p => {
  p.run("{ const a = W.agents.find(x => x.seat === 'coordinator'), as = (n, name, x) => Array.from({ length: n }, (_, i) => ({ ...a, seat: name + i, plan: '', ...x })); W.agents = [...W.agents.map(x => x.seat === 'nova' ? { ...x, state: 'active' } : x), ...as(8, 'w', {}), ...as(2, 'q', { state: 'quiet', files: ['a.py'] }), ...as(3, 'i', { state: 'quiet', files: [] })]; render(); }");
  const nav = p.doc.getElementById('nav'), label = nav.querySelectorAll('div.label').at(-1).textContent, sub = p.doc.getElementById('statusSub').textContent.split(' · ')[0], more = () => nav.querySelectorAll('button').map(b => b.textContent), count = () => nav.querySelectorAll('a.agent').length;
  const folds = more(), a = count(); await p.click(nav.querySelector('button')); const b = count(); await p.click(nav.querySelector('button')); return { label, sub, folds, a, b, c: count(), left: more() };
});
await scene('the finder narrows the list, and a message still goes where it was going', async p => {
  await p.key('/'); const find = p.doc.getElementById('find'), at = p.doc.activeElement === find, nav = p.doc.getElementById('nav');
  await answer(p, NOVA, 'Keep both.'); const before = JSON.stringify(p.shown());
  await p.does('find', () => { find.focus(); find.value = 'kai'; find.fire('input'); }); const hits = nav.querySelectorAll('a.agent').length, same = JSON.stringify(p.shown()) === before;
  await p.poll(); const kept = nav.querySelectorAll('a.agent').length; await p.key('Enter'); const view = p.run('route.view + route.seat'), text = Object.values(p.run('drafts'));
  await p.does('find', () => { find.value = 'zzz'; find.fire('input'); }); return { at, hits, same, kept, view, text, none: /No agent matches/.test(nav.textContent) };
});
await scene('the finder opens the agent of that name before one whose plan says it', async p => {
  const find = p.doc.getElementById('find'), out = [];
  for (const words of ['nova', 'nov', 'ask']) {
    p.run("W.agents.find(a => a.seat === 'claude').plan = 'ask nova'");
    await p.does('find', () => { find.focus(); find.value = words; find.fire('input'); });
    const top = p.doc.getElementById('nav').querySelector('a.agent').getAttribute('href').slice(4); await p.key('Enter'); out.push(top + ' ' + p.run('route.seat'));
  } return { out };
});
await scene('the finder moves nothing on a wide window, and Escape there keeps an open answer', async p => {
  await answer(p, NOVA, 'Keep both.'); p.doc.getElementById('main').focus(); await p.key('Escape'); await p.key('/'); const scrim = p.doc.getElementById('scrim').hidden; await p.click(p.line(NOVA)); await p.key('1');
  p.doc.getElementById('find').focus(); await p.key('Escape'); return { scrim, open: p.run('held?.state'), text: p.box()?.value };
});
await scene('Enter after Escape in the finder sends no choice', async p => {
  await p.key('1'); const was = p.run('held?.state'); p.doc.getElementById('find').focus(); await p.key('Escape'); const on = p.doc.activeElement.textContent; await p.key('Enter'); return { was, on };
});
await scene('an agent has its own page, and it can be answered and written to there', async p => {
  await p.go('#/a/nova'); const main = p.doc.getElementById('main'), first = kind(p), lines = main.querySelectorAll('div.line').map(e => e.s.list);
  await p.key('1'); await p.type('Keep both.'); await p.key('Enter'); const toast = p.toast(), now = kind(p), view = p.run('route.view');
  await p.click(main.querySelectorAll('div.line').find(e => e.s.list === 'agent')); await p.key('w'); await p.type('Thanks.'); await p.key('Enter'); const wrote = p.toast(), sent = main.querySelectorAll('div.line').filter(e => e.s.list === 'sent').length;
  await p.key('ArrowRight'); return { first, lines, toast, now, view, wrote, sent, right: p.run('route.view') };
});
await scene('W on the page of a quiet agent writes to that agent, from any line', async p => {
  await p.go('#/a/kai'); const row = kind(p), to = []; await p.key('w'); to.push(p.shown()[0]?.[0]); await p.key('Escape');
  for (const k of ['a', 'Enter']) await p.key(k); const view = p.run('route.view + route.seat'), enter = p.shown()[0]?.[0]; await p.key('Escape');   // letters of a message that has no box yet
  p.line(/kai is quiet/).focus(); await p.key('w'); to.push(p.shown()[0]?.[0]); await p.type('a plan, please'); await p.key('Enter');
  const toast = p.toast(); await p.go('#/a/iris'); await p.key('w'); return { row, to, view, enter, toast, went: p.sent, shut: p.toast(), none: !p.run('held') };
});
await scene('Projects is one link, and its pages are all there', async p => {
  await p.click(p.doc.getElementById('foot').querySelectorAll('a').at(-1)); await p.go('#/projects'); const main = p.doc.getElementById('main'), hrefs = () => main.querySelectorAll('a').map(a => a.getAttribute('href'));
  const real = hrefs(), out = [];
  for (const h of hrefs()) { await p.go(h); out.push(p.run('route.view') + ' ' + main.querySelector('h1').textContent); } return { real, out };
});

// ---------- the page asks each second whether the log grew
await scene('a second passes', async p => {
  const later = async ms => { p.run('lastTry -= ' + ms); const n = p.reads; await p.does('second', () => p.second()); return p.reads - n; };
  const still = await later(20000); await change('ask iris');
  return { still, grew: await later(20000), seen: p.run("W.needs.some(r => r.seats.includes('iris') && r.kind === 'answer')"), rests: (p.run('took = 1e6'), await later(5000)), minute: await later(61000) };
});

await scene('before the first agent', async p => {
  p.run("W = { ...W, needs: [], agents: [], start: { repo: 'shop', tools: [{ name: 'claude', label: 'Claude Code', command: 'cd /w/shop && claude' }, { name: 'cursor', label: 'Cursor', command: '' }] } }; render()");
  const main = p.doc.getElementById('main'); await p.key('j'); await p.key('Enter');
  return { says: main.querySelector('h1').textContent, copy: main.querySelectorAll('button').length, panel: !p.doc.getElementById('peek').hidden };
});

for (const small of [false, true]) for (const seed of seeds) await scene('random keys, seed ' + seed + (small ? ', small window' : ''), async p => {
  let x = Number(seed) * 2654435761 >>> 0, slow = 0, off = 0;
  const r = n => { x ^= x << 13; x ^= x >>> 17; x ^= x << 5; x >>>= 0; return x % n; }, any = a => a[r(a.length)];
  for (let i = 0; i < 400; i++) {
    if (slow && !--slow) { p[any(['down', 'deaf', 'dark', '', '', ''])] = true; await p.land(); if (p.dark) { p.cut = false; await p.poll(); } p.down = p.deaf = p.dark = false; } else if (!slow && !r(12)) { slow = 2 + r(6); p.hold(); }
    if (off && !--off) { p.cut = false; await p.poll(); } else if (!off && !r(40)) { off = 1 + r(4); p.cut = true; }
    if (p.run('drawer.open || !BOARD.includes(route.view)')) { p.run('if (drawer.open) drawer.close()'); await p.go('#/'); }
    const all = [...p.doc.getElementById('main').querySelectorAll('div.line, button.opt'), ...peek(p).querySelectorAll('button'), p.doc.getElementById('veil')].filter(e => !e.disabled && !e.shut && (small || e.className !== 'x')), n = r(24);
    if (small && peek(p).hidden === (p.run('!!(held?.row || shown && sel)'))) p.wrong.push({ after: p.last, sheet: !peek(p).hidden });
    if (slow && p.box() && !r(3)) await p.click(p.box());   // back into an answer that is going out
    if (p.box() && p.doc.activeElement === p.box() && r(3)) await p.type('Answer ' + i);
    else if (n < 11) await p.key(any(['/', 'j', 'j', 'k', '1', '2', 'y', 'Enter', 'Enter', 'Enter', 's', 'h', 'Escape', 'u', 'ArrowRight', ' ']), r(8) ? {} : { repeat: true });
    else if (n < 13 && all.length) any(all).focus();
    else if (n < 15 && all.length) { if (r(4)) await p.click(any(all)); else await p.does('click, no focus', () => any(all).click()); }
    else if (n === 15) p.select(any(p.doc.getElementById('main').querySelectorAll('div')) || null);
    else if (n === 16) p.select(p.doc.getElementById('peek').querySelector('h3'));
    else if (n === 17) { if (r(3)) await p.poll(); else await p.go(any(['#/a/nova', '#/a/claude', '#/a/kai', '#/'])); }
    else if (n === 18) { await change('any ' + r(1000)); if (r(2)) await p.poll(); }
    else if (n === 19) { await p.key(any(['1', '2', 's', 'y'])); await p.key('Enter'); }
    else if (n === 20) { await change(any(['reset', 'hand over', 'kai'])); await p.poll(); }
    else if (button(p)) await p.click(button(p));
    else if (p.box()) await p.click(p.box());
  }
  p.cut = false; if (slow) await p.land();
}, small);
console.log('done ' + JSON.stringify(say));
process.exit(0);
