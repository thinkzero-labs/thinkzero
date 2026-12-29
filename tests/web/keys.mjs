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
process.on('unhandledRejection', x => broke.push(String(x?.stack || x)));
class Events {
  on = {};
  addEventListener(k, f, capture) { (this.on[(capture ? 'first ' : '') + k] ||= []).push(f); }
  fire(type, extra) {
    const e = { type, target: this, defaultPrevented: false, stopped: false, preventDefault() { this.defaultPrevented = true; }, stopPropagation() { this.stopped = true; }, ...extra };
    const up = []; for (let n = this; n; n = n.parentNode) up.push(n);
    const run = (n, fs) => { e.currentTarget = n; for (const f of fs) try { f.call(n, e); } catch (x) { broke.push(String(x?.stack || x)); } };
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
  remove() { if (this.parentNode) { this.parentNode.childNodes = this.parentNode.childNodes.filter(x => x !== this); this.parentNode = null; this.doc.left(); } }
  contains(n) { for (; n; n = n.parentNode) if (n === this) return true; return false; }
  matches(s) { return test(this, s); }
  closest(s) { for (let n = this; n instanceof El; n = n.parentNode) if (test(n, s)) return n; return null; }
  querySelectorAll(s) { const out = [], walk = n => { for (const c of n.childNodes) if (c.nodeType === 1) { if (test(c, s)) out.push(c); walk(c); } }; walk(this); return out; }
  querySelector(s) { return this.querySelectorAll(s)[0] || null; }
  focus() { if (this.doc.contains(this) && !this.disabled && !this.shut && this.doc.at !== this) { this.doc.at = this; this.fire('focus'); } }
  blur() { if (this.doc.at === this) this.doc.at = null; }
  click(detail = 0) { if (!this.disabled) this.fire('click', { detail }); }
  dispatchEvent(e) { this.fire(e.type); }
  setSelectionRange(a, b) { this.selectionStart = a; this.selectionEnd = b; }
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

let disk = null;   // what two windows of one browser share, when a scene opens two
async function open(small = false, at = '#/needs') {   // small: a window where the panel is a sheet
  const doc = new Doc(), win = new Events(), html = fs.readFileSync(path.join(folder, 'fleet.html'), 'utf8'), p = { doc, sends: 0, landed: 0, wrong: [], before: null, inFlight: 0, held: 0, rows: new Map(), typed: new Map(), took: new Set(), groups: new Set(), failed: [], lost: [], jumped: false, titles: new Map(), small, win, clock: [], still: false };   // still: the five seconds do not pass by themselves
  for (const [, tag, attrs] of html.matchAll(/<(\w+)([^>]*\bid="[^>]*)>/g)) {
    const e = doc.createElement(tag); e.setAttribute('id', /\bid="([^"]+)"/.exec(attrs)[1]); e.hidden = /\shidden\b/.test(attrs); doc.body.append(e);
  }
  for (const [box, ids] of [['col', ['bar', 'notice', 'main']], ['side', ['find', 'nav', 'keysBtn', 'keys', 'conn']]]) for (const id of ids) doc.getElementById(box).append(doc.getElementById(id));
  let hash = at;
  const selection = { toString: () => doc.picked ? doc.picked.textContent : '', get anchorNode() { return doc.picked; }, removeAllRanges() { doc.picked = null; doc.fire('selectionchange'); } };
  const store = { getItem: k => disk?.[k] ?? null, setItem(k, v) { if (disk) disk[k] = v; }, removeItem() { } };
  const ctx = vm.createContext({ document: doc, window: win, console, navigator: {}, Event, localStorage: store, sessionStorage: store, CSS: { escape: s => s.replace(/["\\]/g, '\\$&') }, AbortSignal, URL,
    location: { get hash() { return hash; }, set hash(h) { hash = h; win.fire('hashchange'); } }, matchMedia: q => ({ get matches() { return /max-width/.test(q) && p.small; }, addEventListener(k, f) { p.resized = f; } }), innerHeight: 800, getSelection: () => selection,
    scrollY: 0, scrollTo(x, y) { ctx.scrollY = y; }, setInterval(f) { p.second = f; }, setTimeout(f, ms) { if (ms !== 5000) return 0; p.clock.push(f); return f; }, clearTimeout(f) { p.clock = p.clock.filter(x => x !== f); },   // the five seconds an answer waits. No other timer runs

    fetch: async (url, o = {}) => {
      p.inFlight++;
      try {
        if (url === '/live.json') p.reads = (p.reads || 0) + 1;
        const data = url === '/needs' ? JSON.parse(o.body) : {};
        if (data.op) p.check(data);
        if (o.method && p.slow) { p.held++; try { await p.slow; } finally { p.held--; } }
        if (url === '/live.json' && p.late) await p.late;
        if (p.cut || data.op && (typeof p.down === 'function' ? p.down(data) : p.down)) throw Error('no answer');
        const r = await fetch(base + url, { ...o, headers: { ...o.headers, 'X-Fleet-Key': process.env.FLEET_KEY, ...(o.method ? { Origin: base } : {}) } }), text = await r.text();   // all of it, so that idle() does not find the page between two steps
        if (data.op === 'send' && r.ok) { p.landed++; p.took.add(data.text); }
        else if (data.op === 'send' && JSON.parse(text).error === 'moved') p.unsent?.();   // refused before anything went, so the page may send it once more
        if (data.text && r.ok) for (const [k, v] of p.typed) if (v.replace(/\s+/g, ' ').trim() === data.text || p.rows.get(data.id).refs.includes(k) && data.text.includes(v.replace(/\s+/g, ' ').trim())) p.typed.delete(k);   // two drafts may go as one
        if (data.op && p.dark) p.cut = true;   // and nothing after it gets through either
        if (data.op && ((typeof p.deaf === 'function' ? p.deaf(data) : p.deaf) || p.dark)) throw Error('the answer got lost');
        return { ok: r.ok, status: r.status, json: async () => JSON.parse(data.op && p.torn ? '' : text) };
      } finally { p.inFlight--; }
    } });
  p.run = code => vm.runInContext(code, ctx);
  const words = () => p.box().value.trim().replace(/\s+/g, ' ');
  p.shown = () => doc.getElementById('peek').hidden ? [] : doc.getElementById('peek').querySelector('.goes') ? doc.getElementById('peek').querySelectorAll('.goes b').map(b => [b.textContent, words()]) :   // only the person's words go: the box shows them
    doc.getElementById('peek').querySelectorAll('.card').map(c => [c.querySelector('.whom')?.textContent.replace(/^To | · as a question$/g, ''), c.querySelector('p')?.textContent]);
  p.check = data => {   // what this send says, from the server's own row as the page had it, against the panel as it stood before the press
    const bad = goes => p.wrong.push({ after: p.last, op: data.op, goes, shown: p.before, title: p.title, jumped: p.jumped });
    if (data.op === 'undo') { p.undos = (p.undos || 0) + 1; if (p.target ? p.target !== data.id : p.on ? p.on !== data.id : p.titles.get(data.id) !== p.title) bad(data.id); return; }
    for (const r of p.run('W.agents.map(a => a.row)')) if (!p.rows.has(r.id)) p.rows.set(r.id, r);   // a message that waited its turn goes to its agent's row as that is by then
    const copy = p.run('flying').find(c => c.state === 'sending' && c.text === data.text && c.pressed && (c.row.kind === 'agent' && !c.group || c.row.id === data.id)), at = copy?.pressed || p;   // one that waited its turn is held to what the panel showed at its own press
    const row = p.rows.get(data.id), o = row.options.find(x => x.id === data.option);
    const says = m => o.write ? (m.text || '') + data.text.trim().replace(/\s+/g, ' ') : m.text;
    const goes = o.messages.map(m => [m.to.seat, says(m)]);
    if (goes.length) { p.sends++; p.sent = goes.map(g => g[0]); }
    if (o.record) goes.push(['Filed as ' + o.record.key, says(o.record)]);
    if (o.rule) goes.push(['Filed as rule/autonomy', o.rule.text]);
    if (o.set) goes.push(['Filed as ' + o.set.key, o.set.text]);
    const lines = (p.run('flying').find(c => c.state === 'sending' && c.text === data.text)?.words || data.text).split('\n').map(l => l.trim());   // the page knows that one went, and sends its words again: as whole lines or as a run of whole words,
    for (const x of p.failed) if (x.state === 'sent' && p.took.has(x.text) && !x.clean && !x.told && (x.words.split('\n').every(l => lines.includes(l.trim())) || (' ' + data.text + ' ').includes(' ' + x.text + ' '))   // and no Enter said so first
      && !p.failed.some(y => y !== x && y.state === 'failed' && y.words === x.words) && row.seats.some(s => x.o.messages.some(m => m.to.seat === s))) p.wrong.push({ after: p.last, twice: x.text, in: data.text });   // not when a second message of the same words did not go: that one is owed
    const named = at.named; if (named && JSON.stringify(named) !== JSON.stringify(o.messages.map(m => m.to.seat))) bad([['the line under the title', named.join()]]);
    const set = o.rule && row.kind === 'dial' && (o.rule.level === 'autopilot' ? 'How long? ' + (o.rule.hours ? o.rule.hours + ' hours' : 'No end') : o.label);   // the dial's panel is headed by the setting that goes out, and for autopilot by the length that is picked
    for (const g of p.groups) if (copy?.group && g !== copy.group && (!g.done || data.text === g[0].text) && !at.told && g.some(c => c.state === 'failed') && g.some(c => c.state === 'sent' && goes[0][0] === c.to && data.text.startsWith(c.text.slice(0, 12)) && (!p.undos || (p.run('W').talk[c.to] || []).some(m => m.mine && m.body === c.text)))) p.wrong.push({ after: p.last, second: data.text, to: goes[0][0] });   // it has these words, and no line said so
    const part = copy?.group && goes.length === 1 && at.before.some(b => JSON.stringify(b) === JSON.stringify(goes[0])) && !(copy.group.went ||= []).includes(goes[0][0]);   // one of the agents the line over the box named, and not a second time
    p.unsent = null; if (part) { const w = copy.group.went, to = goes[0][0]; w.push(to); p.unsent = () => w.splice(w.indexOf(to), 1); }
    if (at.jumped || at.changed || (copy?.group ? !part : JSON.stringify(goes) !== JSON.stringify(at.before)) || (row.kind === 'switch' ? at.title !== o.label : row.kind === 'dial' ? at.title + at.picked !== set : row.kind !== 'agent' && at.title !== row.title)) bad(goes);
  };
  const going = (m, text) => p.run('flying').some(c => ['waiting', 'sending'].includes(c.state) && (c.from || c.row).refs.includes(m) && c.words.includes(text));   // the words are on a line that is on its way
  p.kept = () => {
    for (const c of p.run('flying')) if (c.state === 'failed' && !c.seen) {   // what did not go is back under what it answers, with what was typed since
      c.seen = true; p.failed.push(c);
      for (const m of (c.from || c.row).refs) { const now = p.run('drafts')[m] || ''; if (!now.includes(c.words)) p.lost.push({ after: p.last, text: c.words, back: now }); else if (!p.took.has(c.text) && (!p.typed.has(m) || now.includes(p.typed.get(m)))) p.typed.set(m, now); }   // unless the server took them and only its answer was lost
    }   // every answer that was typed is still there, also when its line is not: in its box, or on a line that is on its way
    for (const x of p.failed) if (x.state === 'sent' && !x.went) { x.went = true; x.clean = !(x.back || (x.from || x.row).refs).some(m => { const d = p.run('drafts')[m] || ''; return x.words.split('\n').some(l => d.split('\n').some(k => k.trim() === l.trim())) || (' ' + d.trim().replace(/\s+/g, ' ') + ' ').includes(' ' + x.text + ' '); }); for (const [m, v] of p.typed) if (('\n' + v + '\n').includes('\n' + x.words + '\n')) { const rest = ('\n' + v + '\n').replace('\n' + x.words + '\n', '\n').trim(); if (rest) p.typed.set(m, rest); else p.typed.delete(m); } }   // it went after all, so its words are not owed to the box
    for (const [m, text] of p.typed) if (!p.run('drafts')[m]?.includes(text) && !going(m, text)) { p.lost.push({ after: p.last, text }); p.typed.delete(m); }
  };
  p.whole = () => {   // a tagged message is a copy for every agent the line over the box named, no more and no fewer, and none counts as sent that was not posted
    for (const g of new Set(p.run('flying').map(c => c.group).filter(Boolean))) {
      p.groups.add(g);
      const to = g.map(c => c.to).sort(), line = g[0].pressed.before.map(b => b[0]).sort();
      if (!g.seen && JSON.stringify(to) !== JSON.stringify(line)) p.wrong.push({ after: p.last, copies: to, line });
      g.seen = true;
      for (const c of g) if (c.state === 'sent' && !g.went?.includes(c.to)) p.wrong.push({ after: p.last, unsent: c.to });
    }
  };
  const chosen = () => p.run('here() ? held.row && { list: held.row.kind, id: held.row.id, refs: held.row.refs } : sel && { list: sel.list, id: sel.id, refs: rowOf(sel)?.refs || [] }');
  // On an agent's page that is what its box is for, and words typed into an empty box are for what the box says.
  p.jump = (name, was) => {   // a line that came up by itself is not one the person chose. Moving, clicking or going on past the note is choosing
    const now = chosen(), other = now && was && !(now.list === was.list && (now.id === was.id || now.refs.some(m => was.refs.includes(m))));
    if (/^(poll|land)$/.test(name)) { if (other && now.list !== 'sent') p.jumped = true; }
    else if (other || !now || /^(j|k|Arrow|click|go)/.test(name) || name === 'Enter' && p.changed) p.jumped = false;
  };
  p.hold = () => { let go; p.slow = new Promise(r => { go = r; }); p.free = () => { p.slow = null; go(); }; p.land = async () => { p.free(); await p.does('land', () => { }); }; };   // sends take a while
  p.stall = () => { let go; p.late = new Promise(r => { go = r; }); return () => { p.late = null; go(); }; };   // and so does a read of the log
  p.idle = () => wait(() => p.inFlight > p.held || p.run('busy'));
  p.pass = async () => { if (!p.clock.length) return; for (const f of p.clock.splice(0)) f(); await tick(); await p.idle(); await tick(); };   // five seconds later
  p.does = async (name, f) => { const was = p.run('W') && chosen(), from = doc.activeElement; for (const x of p.failed) if (x.state === 'sent' && (/already went out/.test(p.toast()) || /already ha/.test(p.toast()) && p.toast().split(' already ha')[0].split(/, | and /).includes(x.to))) x.told = true; p.before = p.shown(); p.named = doc.getElementById('peek').hidden || !doc.getElementById('peek').querySelector('.sends') ? null : doc.getElementById('peek').querySelectorAll('.sends b').map(b => b.textContent); p.on = p.run('W && here()') && doc.querySelector('li.on .line')?.s.id; p.title = doc.getElementById('peek').hidden ? doc.querySelector('li.on .title')?.textContent : doc.getElementById('peek').querySelector('h3')?.textContent; p.picked = doc.getElementById('peek').querySelectorAll('button.opt').filter(b => b.className.includes('pick')).map(b => ' ' + b.textContent).join(''); p.last = name; p.changed = !!p.note(); p.told = /already ha/.test(p.toast() + (doc.getElementById('peek').querySelector('.goes')?.textContent || '')); for (const g of p.groups) if (!(p.run('drafts')['seat/' + g[0].seat] || '').trim()) g.done = true; for (const r of p.run('W ? [...W.needs, ...W.agents.map(a => a.row), W.dial.row, W.freeze.row, ...W.away.map(a => a.row).filter(Boolean)] : []')) p.rows.set(r.id, r); for (const t of p.run('W?.tracker') || []) p.titles.set(t.id, t.title); f(); for (const c of p.run('flying')) c.pressed ||= { before: p.before, named: p.named, title: p.title, picked: p.picked, jumped: p.jumped, changed: p.changed, told: p.told }; p.whole(); await tick(); await p.idle(); await tick(); if (!p.still) await p.pass(); p.whole(); p.kept(); p.jump(name, was); if (/^(w|Enter)$/.test(name) && doc.activeElement === p.box() && from !== p.box() && from.tagName !== 'INPUT' || name === 'Enter' && from.tagName === 'BUTTON') p.jumped = false; };
  p.note = () => doc.getElementById('peek').querySelectorAll('.note').find(e => e.id === 'refused')?.textContent;
  p.toast = () => doc.getElementById('toast').textContent;
  p.key = (key, more) => p.does(key, () => {
    const pick = (key === 'Enter' || key === 'Tab') && doc.activeElement === p.box() && p.run('!!offer');   // a tag picked from the list finishes the name that was typed: the box holds the person's words, as they now stand
    const e = doc.activeElement.fire('keydown', { key, ...more });
    if (pick) for (const m of p.run('held.row.refs')) if (p.typed.has(m)) p.typed.set(m, p.box().value);
    if (!e.defaultPrevented && (key === 'Enter' || key === ' ') && doc.activeElement.tagName === 'BUTTON') doc.activeElement.click();   // what a browser does with Enter or Space on a button
  });
  p.press = async () => { await p.key('Enter'); if (p.run('held?.armed')) await p.key('Enter'); };   // sends what shows. A choice with no box takes a second Enter
  p.click = (e, detail = 1) => p.does('click ' + (e.className || e.tagName), () => { p.target = e.closest('#main div.line')?.s?.id; if (doc.picked) p.run('getSelection().removeAllRanges()'); e.focus(); if (doc.contains(e)) e.click(detail); }).finally(() => { p.target = null; });
  // Typing over words the box did not show loses them.
  p.type = text => p.does('type', () => { const t = doc.activeElement; if (t !== p.box() || t.readOnly) return; const was = t.value; if (p.run('here() && !held.row?.seats.includes(route.seat)')) p.wrong.push({ after: p.last, typed: text, box: 'is not for the agent of this page' }); t.value = text; t.selectionStart = t.selectionEnd = text.length; if (!was && p.run('here()')) p.jumped = false; for (const m of p.run('held.row.refs')) { if (p.typed.has(m) && !was.includes(p.typed.get(m)) && !going(m, p.typed.get(m))) p.lost.push({ after: 'type', text: p.typed.get(m) }); p.typed.set(m, text); } t.fire('input'); });
  p.write = async text => { for (const c of text) { const on = doc.activeElement === p.box(); await p.key(c); if (on && doc.activeElement === p.box()) await p.type(p.box().value + c); } };   // a person's own typing: each letter is a key first, and the box gets it only if it has the focus
  p.go = hash => p.does('go', () => p.run(`go('${hash}')`));
  p.poll = () => p.does('poll', () => p.run('refresh()'));
  p.select = e => { doc.picked = e; doc.fire('selectionchange'); };
  p.line = re => doc.getElementById('main').querySelectorAll('div.line').find(e => re.test(e.textContent) || re.test(e.textContent.slice(Math.max(0, e.textContent.indexOf(e.querySelector('.seat')?.textContent)))));   // an agent's line starts with its tool and model, then its name
  p.box = () => doc.getElementById('peek').querySelector('textarea');
  for (const f of ['board.js', 'fleet.js']) vm.runInContext(fs.readFileSync(path.join(folder, f), 'utf8'), ctx, { filename: f });
  await p.idle();
  p.run('if (W) { ui.open.nudges = ui.open.unclear = true; render(); }');   // most scenes use the lines under Can wait too
  return p;
}

const say = {};
async function scene(name, f, small, at) {
  await change('reset');
  const p = await open(small, at), note = await f(p).catch(x => ({ failed: String(x?.stack || x) }));
  say[name] = { sends: p.sends, landed: p.landed, wrong: p.wrong, lost: p.lost, broke: broke.splice(0), ...note };
}
const RENAME = /Rename the column/, NOVA = /nova asks you|Keep both for one release/;
const answer = async (p, line, text) => { await p.click(p.line(line)); await p.key('1'); if (text) await p.type(text); };
const nudge = async (p, line = /kai is quiet/) => { await p.click(p.line(line)); await p.key('1'); };   // a choice with no box
const asked = async (p, ...seats) => { for (const s of seats) await change('ask ' + s); await p.poll(); };
const button = p => p.doc.getElementById('sendBtn'), kind = p => p.run('rowOf(sel)?.kind || sel?.list');

// ---------- one frozen send: only what the panel shows goes out
await scene('on load, Enter opens the answer box of a question', async p => { await change('hand over'); await p.poll(); const q = await open(); await q.key('Enter'); return { focus: q.doc.activeElement === q.box() }; });
await scene('a digit and Enter with page text selected', async p => {
  p.select(p.doc.getElementById('statusSub'));
  await nudge(p); const shown = p.shown(); await p.press();
  return { shown: shown.length };
});
await scene('J, a digit and Enter with page text selected', async p => {
  p.select(p.doc.getElementById('statusSub'));
  for (const k of ['j', '1']) await p.key(k);
  if (p.doc.activeElement.tagName !== 'TEXTAREA') await p.key('Enter');
});
await scene('Enter on a focused line that is not the chosen one', async p => { await p.key('1'); p.line(/asks you/).focus(); await p.press(); return { chosen: kind(p) }; });
await scene('a click that leaves the focus in an answer box', async p => {   // as a screen reader may click
  await answer(p, NOVA, 'Keep both.');
  await p.does('click', () => p.doc.getElementById('main').querySelectorAll('button.opt').find(b => /^1Ask/.test(b.textContent)).click());
  const shown = p.shown().map(c => c[0]); await p.press();
  return { shown };
});
await scene('an old pick on another line', async p => { await nudge(p); await p.click(p.line(NOVA)); await p.click(p.line(/kai is quiet/)); return { cards: p.shown().length }; });
await scene('the row of an open copy leaves, then Enter', async p => {
  await p.click(p.line(/kai is quiet/)); await p.key('1'); const cards = p.shown().length;
  await change('kai'); await p.poll(); const still = p.shown().length === cards; await p.press();
  const note = p.note(); await p.press();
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
  await change('wants release'); await p.poll(); await p.click(p.line(/Publish 2\.7/)); const says = p.doc.getElementById('peek').textContent.replace(/\s+/g, ' ');
  await p.key('y'); const first = p.landed, cards = p.shown(); for (let n = 0; n < 3; n++) await p.key('y', { repeat: true }); await p.press();
  return { kind: /Say go/.test(says), says: /Suggests ?publish it now ?To undo ?It did not say how/.test(says), once: !/recommend:/.test(says), first, cards, toast: p.toast(), row: !!p.line(/Publish 2\.7/) };
});
await scene('your own words on a push that an agent suggests', async p => {
  await change('wants push'); await p.poll(); await answer(p, /Publish 2\.7/, 'Not yet.'); const cards = p.shown(), undo = /To undo ?revert it/.test(p.doc.getElementById('peek').textContent); await p.key('Enter'); return { cards, undo };
});
await scene('Y on a focused line that is not the chosen one', async p => { await change('wants release'); await p.poll(); await p.key('1'); await p.key('Escape'); p.line(/Publish 2\.7/).focus(); await p.key('y'); const cards = p.shown().length; await p.key('y'); return { cards, then: p.shown() }; });
const goesTo = p => p.shown().map(c => c[0].replace(/-\d+$/, ''));
const PRICE = /picks? price/i;
await scene('an answer to a handback', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); const cards = p.shown().map(([to, text]) => [to.replace(/-\d+$/, ''), text]); await p.key('Enter');
  return { cards, toast: p.toast(), row: !!p.line(PRICE), left: Object.values(p.run('drafts')).filter(Boolean) };
});
const more = p => p.doc.getElementById('peek').querySelectorAll('button.fold').find(b => /Details/.test(b.textContent)), opened = p => !more(p).parentNode.childNodes.at(-1).hidden;
await scene('Details opens beside an answer, and the words stay', async p => {
  await change('next reed 1'); await p.poll(); await answer(p, PRICE, 'Forty.'); const line = p.doc.getElementById('peek').querySelector('.sends').textContent, before = opened(p); await p.click(more(p)); const after = opened(p), text = p.box().value; await p.poll(); const still = opened(p);
  await p.click(button(p)); return { line, before, after, still, text, toast: p.toast() };
});
await scene('a note that is not plain folds away, is not counted, and goes back', async p => {
  const n = p.run('decisions().length'); await change('says reed Done. Next: Ada reads it.'); await p.poll(); const same = p.run('decisions().length') === n, l = () => p.line(/Next: Ada reads it/); await p.click(l()); await p.click(l().querySelectorAll('button').find(b => /plain question/.test(b.textContent)));
  const to = goesTo(p); await p.press(); return { same, fold: /Not clear yet/.test(p.doc.getElementById('main').textContent), to, toast: p.toast() };
});
await scene('two reports that wait on the same go are answered once', async p => {
  await change('says reed Done. Next: Ada lifts the freeze.'); await change('says nova Done. Next: Ada lifts the freeze.'); await p.poll(); const lines = p.doc.getElementById('main').querySelectorAll('div.line').filter(e => /Lift the freeze/.test(e.textContent)).length;
  await answer(p, /Lift the freeze/, 'Go.'); const to = goesTo(p); await p.key('Enter'); return { lines, to, toast: p.toast(), left: !!p.line(/Lift the freeze/) };
});
await scene('Y takes what a handback suggests, and 1 still answers', async p => {
  await change('says reed Done. Next: Ada picks the price.||kind: choice|recommend: 40 dollars'); await p.poll(); await p.click(p.line(/Pick the price/)); await p.key('Escape'); await p.key('1'); const one = !!p.box(); await p.key('Escape'); await p.key('y'); const said = p.shown().map(c => c[1]); await p.press(); return { one, said, toast: p.toast() };
});
await scene('words typed before the box has the keys send no yes', async p => {
  await change('says reed Done. Next: Ada picks the price (after the audit).||kind: choice|recommend: 40 dollars|undo: set it back'); await p.poll(); await p.click(p.line(/Pick the price/)); const says = p.doc.getElementById('peek').textContent.replace(/\s+/g, ' ');
  await p.write('not yet'); await p.key('Enter'); const once = p.sends, toast = p.toast(); await p.write(' ok'); await p.key('Enter'); const again = p.sends; await p.key('Enter');
  return { all: /after the audit/.test(says), suggests: /Suggests ?40 dollars ?To undo ?set it back/.test(says), once, toast, again };
});
await scene('the first Enter on a choice with no box does not wait for long', async p => {
  await nudge(p); await p.key('Enter'); const on = !!p.run('held.armed'); await p.does('click', () => p.doc.getElementById('main').click()); await p.key('Enter'); const click = p.sends;
  p.run('held.armed -= 5000'); await p.key('Enter'); const late = p.sends; await p.key('c', { metaKey: true }); await p.key('Enter'); const copy = p.sends; await p.key('Enter'); return { on, click, late, copy };
});
await scene('a condition in brackets shows beside what waits', async p => {
  await change('says reed Done. Next: Ada merges the docs (only after the backup).||waits: The release.'); await p.poll(); await p.click(p.line(/Merge the docs/)); const says = p.doc.getElementById('peek').querySelector('.about').textContent; return { says };
});
await scene('an answer to an agent that has closed', async p => {
  await answer(p, /[Pp]icks? the flag name/, 'Ledger.'); const cards = p.shown(); await p.key('Enter');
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
  await p.click(p.line(PRICE)); await p.key('1'); const note = p.note(), text = p.box().value; await p.press(); const first = p.sends; await p.key('Escape'); await p.key('1');
  return { note, text, first, again: !!p.note() };
});
await scene('a question asked again is lost, and the first is in the log', async p => {
  await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('h'); await p.press(); await change('settle'); await p.poll();
  await p.click(p.line(/^kai/)); await p.key('h'); p.down = true; await p.press(); p.down = false; return { toast: p.toast(), held: p.run('held?.state') };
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
  await nudge(p); await p.click(button(p));
  const b = p.doc.getElementById('peek').querySelectorAll('button').find(e => /^Undo/.test(e.textContent));
  await p.does('second click', () => b.click(2));
  return { undone: p.run('W.tracker').length === 0 };
});
await scene('an answer of two lines shows as it goes out', async p => { await answer(p, NOVA, 'one\n- two'); await p.key('Enter'); });

// ---------- one draft per question: only a send of those words clears it
await scene('an answer from its box', async p => { await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); return { left: Object.values(p.run('drafts')).filter(Boolean), focus: p.doc.activeElement.tagName, toast: p.toast() }; });
await scene('a send fails', async p => {
  await answer(p, NOVA, 'Keep both.'); p.down = true; await p.key('Enter'); p.down = false;
  return { toast: p.toast(), text: p.box()?.value, focus: p.doc.activeElement === p.box() };
});
await scene('one answer goes while another waits', async p => { await asked(p, 'reed'); await answer(p, RENAME, 'Later.'); await p.key('Escape'); await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); await answer(p, RENAME); return { text: p.box()?.value }; });
await scene('set aside after typing, then restored', async p => {
  await answer(p, NOVA, 'Keep both.'); await p.key('Escape'); await p.key('2'); await p.press();
  const gone = !p.line(NOVA); await p.does('restore', () => p.run("save({ op: 'aside', id: W.aside[0], on: false })")); await answer(p, NOVA);
  return { gone, text: p.box()?.value };
});

// ---------- one send at a time, and the status line names it
await scene('typing on after a click on Send', async p => {
  await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type('No.'); p.hold(); await p.click(button(p)); await p.click(p.box()); await p.type('No, wait.'); const text = p.box().value;
  await p.land();
  return { text, left: Object.values(p.run('drafts')).filter(Boolean) };
});
await scene('another line is clicked while a message is going out', async p => {
  await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type('Yes.'); p.hold(); await p.key('Enter');
  await p.click(p.line(/^nova/)); const busy = p.toast(), text = p.box().value; await p.poll(); await p.key('Enter');
  await p.land();
  return { busy, text, now: kind(p), toast: p.toast() };
});
await scene('the row leaves while its send is going out', async p => {
  await p.click(p.line(/kai is quiet/)); await p.key('1'); p.hold(); await p.press(); await change('kai'); await p.poll(); await p.land();
  await p.key('Escape'); await p.key('j');
  return { now: kind(p) };
});
await scene('the page changes while a send is going out, and it fails', async p => {
  await answer(p, NOVA, 'Keep both.'); p.hold(); await p.key('Enter'); await p.go('#/activity'); p.down = true; await p.land(); p.down = false;
  const toast = p.toast(); await p.go('#/needs'); await answer(p, NOVA); const text = p.box()?.value; await p.key('Enter');
  return { toast, text };
});
await scene('an open copy when the page changes, and a poll while typing', async p => {
  await answer(p, NOVA, 'Keep both.'); const b = p.box(); await change('any 1'); await p.poll(); const kept = p.box() === b && p.doc.activeElement === b;
  await p.go('#/activity'); return { kept, open: !!p.run('held') };
});
await scene('Enter on Close', async p => { await p.key('1'); p.doc.getElementById('peek').querySelectorAll('button').find(b => /^Close/.test(b.textContent)).focus(); await p.press(); return { open: !!p.run('held') }; });
await scene('a choice or an Undo on another line is clicked while a send is going out', async p => {
  await nudge(p); await p.press(); await p.click(p.line(/reed has not seen/)); await p.key('1'); p.hold(); await p.press();
  const off = p.doc.getElementById('peek').querySelectorAll('button').every(b => b.disabled), at = () => p.run('held.row.title');
  await p.click(p.doc.getElementById('main').querySelectorAll('button.opt').find(b => /^1Answer/.test(b.textContent))); const one = at();
  await p.click(p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent))); const two = at();
  await p.land();
  return { off, same: one === two && /^reed has not seen/.test(one), left: p.run('W.tracker').length, now: kind(p) };
});
await scene('Undo clicked twice while the first is going out', async p => {
  await nudge(p); await p.press(); p.hold();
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
await scene('half of an answer goes, then the press again', async p => {
  await asked(p, 'reed', 'iris'); await answer(p, RENAME, 'Yes.'); await change('half'); await p.press(); const note = p.toast(), row = !!p.line(RENAME); await p.press(); await p.press();
  return { note, row, toast: p.toast(), left: !!p.line(RENAME), went: logged(p, /Yes/) };
});
await scene('half of an answer goes, then the rest and its reply gets lost', async p => { await asked(p, 'reed', 'iris'); await answer(p, RENAME, 'Yes.'); await change('half'); await p.press(); await p.press(); p.deaf = true; await p.press(); return { toast: p.toast() }; });
await scene('another window writes other words to the agent while a message is not confirmed', async p => {
  const say = async (p, text) => { await p.go('#/agents'); await p.click(p.line(/^claude/)); await p.key('w'); await p.type(text); await p.key('Enter'); };
  p.down = true; await say(p, 'One.'); p.down = false; const q = await open(); await say(q, 'Two.'); await p.poll();
  return { toast: p.toast(), other: q.toast(), text: p.box().value };
});
await scene('another window asks the same question from another line while it is not confirmed', async p => {
  await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('h'); p.down = true; await p.press(); p.down = false;
  const q = await open(); await q.click(q.line(/kai is quiet/)); await q.key('h'); await q.press(); await p.poll(); const toast = p.toast();
  await p.press(); await p.press(); return { toast, then: p.toast(), once: logged(p, /^kai is quiet/) };
});
await scene('another window answers first, in the same words', async p => { await answer(p, NOVA, 'Keep both.'); const q = await open(); await answer(q, NOVA, 'Keep both.'); await q.key('Enter'); p.typed.clear(); /* the other window sent them */ await p.key('Enter'); return { toast: p.toast(), left: Object.values(p.run('drafts')).filter(Boolean) }; });
await scene('a draft for an agent and one for a question', async p => {
  await answer(p, NOVA, 'Keep both.'); await p.key('Escape'); await agents(p, 'nova'); const box = p.box().value; await p.type('Hello.'); await p.key('Escape'); await p.go('#/needs'); await answer(p, NOVA); return { box, text: p.box().value };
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
  await change('plan'); await p.poll(); const still = JSON.stringify(p.shown()) === before; await p.press();
  return { still, note: p.note(), new: /import tests/.test(p.shown()[0][1]) };
});
await scene('S and Enter on Agents, then U', async p => { await p.go('#/agents'); await p.key('s'); await p.press(); const now = kind(p); await p.key('u'); return { now, left: p.run('W.tracker').length }; });
await scene('a double-click on Undo in the list', async p => {
  await nudge(p); await p.press(); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.press();
  const undo = () => p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent));
  await p.click(undo()); await p.click(undo(), 2); return { left: p.run('W.tracker').length };
});
await scene('typing on in a request while its answer is going out', async p => {
  await p.go('#/r/t1'); const main = p.doc.getElementById('main'), t = () => main.querySelector('textarea'), type = text => p.does('type there', () => { if (!t().readOnly) { t().value = text; t().fire('input'); } });
  await type('Yes.'); p.hold(); await p.click(main.querySelectorAll('button').find(b => /^Send answer/.test(b.textContent)));
  const fixed = t().readOnly; await type('Yes, but wait.'); await p.land(); return { fixed: !!fixed, left: t()?.value || '' };
});
await scene('Undo in the list on a line that is not the chosen one', async p => {
  await nudge(p); await p.press(); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.press();
  const other = p.run('W.tracker').map(t => t.id).find(id => id !== p.run('sel').id);
  await p.click(p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.id === other).querySelectorAll('button').find(b => /^Undo/.test(b.textContent)));
  return { left: p.run('W.tracker').length, other: !p.run('W.tracker').some(t => t.id === other) };
});
await scene('Enter in an empty box', async p => { await answer(p, NOVA); await p.key('Enter'); return { held: p.run('held.state'), toast: p.toast() }; });
await scene('a reply nobody can read', async p => { await nudge(p); p.torn = true; await p.press(); p.torn = false; return { toast: p.toast(), held: p.run('held?.state') }; });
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
await scene('only one of two messages goes', async p => { await asked(p, 'reed', 'iris'); await answer(p, RENAME, 'Yes.'); await change('half'); await p.press(); return { toast: p.toast(), held: p.run('held?.state') }; });
await scene('keys while a send is going out', async p => {
  await nudge(p); p.hold(); await p.press();
  for (const k of ['Enter', '2', 'u', 's', 'j']) await p.key(k);
  const busy = p.toast(); await p.click(button(p)); await p.land();
  return { busy, now: kind(p), undone: p.run('W.tracker').length === 0 };
});

// ---------- held keys, composed text and Shift
await scene('Enter held down on another line', async p => {
  await p.click(p.line(NOVA)); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.click(p.line(NOVA)); p.line(/kai is quiet/).focus();
  await p.press(); await p.key('1'); for (let n = 0; n < 5; n++) await p.key('Enter', { repeat: true });
  const held = p.landed; await p.press();
  return { held };
});
await scene('Enter held down in an answer box, or that ends a composition, or with Shift', async p => {
  await answer(p, NOVA, 'Keep');
  for (const more of [{ repeat: true }, { isComposing: true }, { keyCode: 229 }, { shiftKey: true }]) await p.key('Enter', more);
});
await scene('U held down, and on a focused line', async p => {
  await nudge(p); await p.press(); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.press();
  const all = p.run('W.tracker').map(t => t.id); const other = all.find(id => id !== p.run('sel').id); p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s.id === other).focus();
  await p.key('u', { repeat: true }); const held = p.run('W.tracker').length;
  await p.key('u'); const first = p.run('W.tracker').length; await p.key('u');
  return { sent: all.length, held, first, other: !p.run('W.tracker').some(t => t.id === other), left: p.run('W.tracker').length };
});
await scene('U after the chosen message was taken back in another window', async p => {
  await nudge(p); await p.press(); await p.click(p.line(/reed has not seen/)); await p.key('1'); await p.press();
  await p.go('#/activity'); const [a] = p.run('W.tracker'); await p.click(p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.id === a.id));
  const q = await open(); await q.go('#/activity'); await q.click(q.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.id === a.id)); await q.key('u');
  await p.poll(); await p.key('u');
  return { left: p.run('W.tracker').length, wrong2: q.wrong };
});
await scene('K, S and Enter from a panel with no Send button', async p => {
  p.run("sel = { list: 'handled', id: 'all' }; render()"); p.select(p.doc.getElementById('statusSub'));
  for (const k of ['k', 's']) await p.key(k); await p.press();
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
  p.run('scrollY = 600'); await answer(p, NOVA, 'Keep both.'); p.run('scrollY = 0'); await p.key('Enter'); return { toast: p.toast(), after: at(p), free: !p.doc.getElementById('main').shut };
}, true);
await scene('a sheet leaves on a tap beside it, on its cross and on Close, and not during a send', async p => {
  const said = [], shut = { beside: () => p.doc.getElementById('veil'), cross: () => peek(p).querySelector('.x'), close: () => peek(p).querySelectorAll('button').find(b => /^Close/.test(b.textContent)) };
  for (const f of Object.values(shut)) { p.run('scrollY = 600'); await p.click(p.line(NOVA)); await p.key('1'); if (!said.length) await p.type('Keep both.'); p.run('scrollY = 0'); await p.click(f()); said.push(at(p)); }
  await nudge(p); p.hold(); await p.press(); await p.click(shut.beside()); const busy = at(p).sheet, toast = p.toast(); await p.land(); return { said, busy, toast, after: at(p).sheet };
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
  await nudge(p); await p.press(); p.doc.far = 5000; await p.key('u'); const left = p.run('W.tracker').length, sheet = at(p).sheet; await p.key('u'); return { left, sheet, gone: p.run('W.tracker').length };
}, true);
await scene('U on a sent line under the top bar shows it first', async p => {
  await nudge(p); await p.press(); p.doc.bar = 85; p.doc.far = 40; await p.key('u'); return { left: p.run('W.tracker').length, sheet: at(p).sheet };
}, true);
await scene('an undo that lands on another page leaves the focus there', async p => {
  await nudge(p); await p.press(); p.hold(); p.does('u', () => p.doc.activeElement.fire('keydown', { key: 'u' })); await wait(() => !p.held);
  await p.does('go', () => { p.run("go('#/new')"); p.doc.getElementById('main').querySelector('input').focus(); }); const typing = p.doc.activeElement.tagName; await p.land(); return { typing, then: p.doc.activeElement.tagName, left: p.run('W.tracker').length };
}, true);
await scene('a send that fails keeps the sheet and the words', async p => { await answer(p, NOVA, 'Keep both.'); p.down = true; await p.key('Enter'); p.down = false; return { sheet: at(p).sheet, text: p.box().value, note: p.note() }; }, true);
await scene('Undo in the list opens no sheet', async p => {
  await nudge(p); await p.press(); await p.click(p.doc.getElementById('main').querySelectorAll('button').find(b => /^Undo/.test(b.textContent))); return { sheet: at(p).sheet, left: p.run('W.tracker').length };
}, true);
await scene('Enter opens a sheet on a line with nothing to send, and the window grows', async p => {
  await nudge(p); await p.press(); const sent = at(p).sheet; await p.key('Enter'); const open = at(p).sheet; p.small = false; await p.does('grow', () => p.resized());
  return { sent, open, panel: !peek(p).hidden, free: !p.doc.getElementById('main').shut, veil: !p.doc.getElementById('veil').hidden };
}, true);

// ---------- what a row offers
await scene('Send sits under the box, and one line says who gets the words', async p => {
  const order = () => peek(p).childNodes.map(e => e.id === 'sendBtn' ? 'send' : e.tagName === 'TEXTAREA' ? 'box' : e.className).filter(x => /^(send|sends|box|card|goes|pairs)$/.test(x));
  await asked(p, 'reed', 'iris'); await answer(p, RENAME); const goes = peek(p).querySelector('.goes'), one = goes.textContent; await p.type('Yes.\nAnd soon.'); const two = goes.querySelectorAll('span')[0].hidden, plain = order(); await p.key('Escape');
  await answer(p, /[Pp]icks? the flag name/); const filed = order(); await p.key('Escape'); await nudge(p); return { one: one.replace(', as one line', ''), two, plain, filed, nudge: order() };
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
  await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); const seen = p.run('W.tracker[0].people[0].seen'); await p.click(p.line(/Keep both\./)); const says = peek(p).textContent; await p.key('u'); return { seen, toast: p.toast(), panel: /An answer can’t be taken back/.test(says), left: p.run('W.tracker').length };
});
await scene('another window sends half of another answer', async p => {
  await asked(p, 'reed', 'iris'); await answer(p, RENAME, 'Yes.'); const q = await open(); await answer(q, RENAME, 'No.'); await change('half'); await q.press(); await p.press(); const note = p.note(), text = p.box()?.value;
  await p.press(); await p.press(); return { note, text, toast: p.toast(), other: q.wrong };
});
await scene('who goes first on a file is shown on the agents, and asks nothing', async p => {
  const main = () => p.doc.getElementById('main').textContent, work = p.doc.getElementById('main').querySelectorAll('section').find(s => s.getAttribute('aria-label') === 'Working now').querySelectorAll('div.line').map(e => e.s.id), asks = /goes? first/i.test(main());
  await p.go('#/agents'); const tag = p.run("[waits(W.agents.find(a => a.seat === 'claude')), waits({ ...W.agents.find(a => a.seat === 'claude'), seat: 'bob' }), waits(W.agents.find(a => a.seat === 'reed'))]"), says = async re => { await p.click(p.line(re)); return peek(p).querySelectorAll('dl')[0].querySelectorAll('dd').map(e => e.textContent).filter(t => / on |^on /.test(t)); };
  return { work, asks, tag, claude: await says(/^claude/), reed: await says(/^reed/) };
});
// What tz host says of a session is not in the log. The page asks for it with the log's size, once a second.
const page = async (p, seat) => {
  await p.go('#/a/' + seat); const main = p.doc.getElementById('main'), line = main.querySelector('.whois').querySelector('.quiet').textContent.split(' · ').at(-2), notes = main.querySelectorAll('p.note').map(e => e.textContent).filter(t => /^(Waiting|Needs a look)/.test(t)).map(t => t.replace(/(to drive\.) .*/, '$1'));
  p.run(`ui.open['seat${seat}'] = true; render()`); const dts = main.querySelectorAll('dt').map(e => e.textContent), dd = main.querySelectorAll('dd')[dts.indexOf('Session')];
  return [line, notes, dts.includes('Session') ? dd.querySelector('b').textContent + ' | ' + dd.querySelector('code').textContent : ''];
};
const square = (p, seat) => { const e = p.doc.getElementById('main').querySelectorAll('a.cell').find(e => e.getAttribute('href') === '#/a/' + seat); return e ? e.getAttribute('aria-label') + (/wait/.test(e.className) ? ' | orange' : '') : 'folded'; };
const key$ = p => p.doc.getElementById('main').querySelectorAll('.key').map(e => e.textContent).join();
const side = async (p, seat) => { const find = p.doc.getElementById('find'); await p.does('find', () => { find.value = seat; find.fire('input'); }); return p.doc.getElementById('nav').querySelectorAll('a.agent').find(e => e.getAttribute('href') === '#/a/' + seat).querySelectorAll('small')[0].textContent; };
await scene('what tz host says of each session', async p => {
  await p.go('#/'); const out = { squares: ['nova', 'reed'].map(s => square(p, s)), key: key$(p), side: await side(p, 'reed'), needs: p.run('decisions().filter(r => r.seats.includes("reed")).length') };
  for (const s of ['nova', 'claude', 'reed', 'kai', 'iris', 'coordinator']) out[s] = await page(p, s);
  await page(p, 'reed'); p.run('navigator.clipboard = { writeText: async t => { globalThis.copied = t; } }'); await p.click(p.doc.getElementById('main').querySelectorAll('button').find(b => b.getAttribute('data-fid') === 'attachreed')); out.copy = p.run('copied');
  return out;
});
await scene('the page says one thing of an agent whose session works', async p => {   // the log has iris as closed, and kai as waiting for the person to drive it
  const drive = () => p.run("driven(W.agents.find(a => a.seat === 'kai')) && 'Waiting for you to drive'"), play = [], out = { drive: [] };
  await change('host 0 iris working'); await p.poll(); out.drive.push(drive()); out.page = await page(p, 'iris'); await p.go('#/'); out.square = square(p, 'iris');
  for (const s of ['working', 'prompt', 'closed']) { await change('host 0 iris ' + s); await p.poll(); play.push(p.run("inPlay(W.agents.find(a => a.seat === 'iris'))")); }
  for (const s of ['working', 'prompt']) { await change('host 0 kai ' + s); await p.poll(); out.drive.push(drive()); }
  return { ...out, play };
});
await scene('a note of tz host is shown as text', async p => {
  await change('host 0 kai unknown <img src=x onerror=alert(1)><b>look</b>'); await p.poll(); const [, notes] = await page(p, 'kai'), main = p.doc.getElementById('main');
  return { notes, made: main.querySelectorAll('img').length, bold: main.querySelectorAll('b').filter(e => e.textContent === 'look').length };
});
await scene('a prompt is orange after two minutes, and the page sees it with no change in the log', async p => {
  const tick = () => { p.run('lastTry -= 13000'); return p.does('tick', () => p.second()); }, look = async () => { await p.go('#/'); return [square(p, 'reed'), key$(p)]; }, size = p.run('W.size'), out = {};
  for (const [name, what] of [['new', '30 reed prompt'], ['long', '180 reed prompt'], ['unseen', '0 reed prompt'], ['answered', '0 reed working'], ['closed', '0 reed closed'], ['unsure', '0 reed unknown'], ['gone', '0']]) { await change('host ' + what); await tick(); out[name] = await look(); }
  return { ...out, same: p.run('W.size') === size };
});
await scene('an agent behind a file you hold is a row that opens the agent, and sends nothing', async p => {
  const before = p.run('decisions().length'); await change('mine'); await p.poll();
  const rows = p.run("W.needs.filter(r => r.kind === 'yours').map(r => [r.title, r.sub, r.href, r.options.map(o => o.id).join()])"), count = p.run('decisions().length') - before, tag = p.run("waits(W.agents.find(a => a.seat === 'kai'))"), me = p.run('W.agents.filter(a => a.seat === W.human).length');
  const line = p.line(/kai waits for a file you hold/), label = line.querySelector('.kind')?.textContent ?? line.textContent.slice(0, 11), btns = line.querySelectorAll('button').map(b => b.textContent);
  await p.click(line.querySelectorAll('button').find(b => /Set aside/.test(b.textContent))); await p.press();
  return { rows, count, tag, me, label, btns, left: p.run("W.needs.filter(r => r.kind === 'yours').length"), after: p.run('decisions().length') - before };
});
await scene('a coordinator that a driver starts is not called gone', async p => {
  const head = () => p.doc.getElementById('statusSub').textContent.split(' · ').at(-1), note = async () => { await p.go('#/a/coordinator'); const n = p.note() || p.doc.getElementById('peek').querySelector('.goes').textContent; await p.go('#/now'); return n; };
  await change('shut coordinator'); await p.poll(); const gone = [await note(), head()];
  await change('driver'); await p.poll(); const there = [await note(), head(), p.run('W.coordinator.state')];
  return { gone, there };
});
await scene('a quiet agent is not counted as working', async p => {
  const work = p.doc.getElementById('main').querySelectorAll('section').find(s => s.getAttribute('aria-label') === 'Working now'), rows = work.querySelectorAll('div.line').map(e => e.s.id), quiet = p.run("W.agents.filter(a => a.state !== 'active' && a.files.length).length > 0");
  return { quiet, idle: rows.filter(s => !p.run(`atWork(W.agents.find(a => a.seat === '${s}'))`)), same: p.doc.getElementById('statusSub').textContent.startsWith(rows.length + ' agent') };
});
await scene('the home shows every agent once, and with text in the finder the sidebar only those that match', async p => {
  await p.go('#/'); const main = p.doc.getElementById('main'), cells = () => main.querySelectorAll('a.cell').map(e => e.getAttribute('href').slice(4)), nav = p.doc.getElementById('nav'), links = () => nav.querySelectorAll('a').map(a => a.getAttribute('href') + ' ' + a.textContent);
  const idle = main.querySelectorAll('button.pl')[0]; if (idle) await p.click(idle); const all = cells(), every = p.run('W.agents.map(a => a.seat)'), side = links(), find = p.doc.getElementById('find');
  find.value = 'nov'; find.fire('input'); return { once: [...all].sort().join() === [...every].sort().join(), side: side.map(x => x.split(' ')[0]), found: links().slice(2).map(x => x.split(' ')[0]) };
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
  await nudge(p); const was = p.run('held?.state'); p.doc.getElementById('find').focus(); await p.key('Escape'); const on = p.doc.activeElement.textContent; await p.key('Enter'); return { was, on };
});
// ---------- an agent's own page: a conversation, and one box that is always for that agent
const goes = p => p.shown().map(c => c[0]), label = p => peek(p).querySelector('.label')?.textContent, about = p => label(p) ? label(p) + ': ' + peek(p).querySelector('h3').textContent : 'message', place = p => p.run('route.view + " " + route.seat');
await scene('an agent has its own page, and it can be answered and written to there', async p => {
  await p.go('#/a/nova'); const main = p.doc.getElementById('main'), first = [goes(p), about(p), p.doc.activeElement === p.box()], lines = main.querySelectorAll('div.line').map(e => e.s?.list);
  await p.click(p.line(NOVA)); const ask = [about(p), p.doc.activeElement === p.box()]; await p.type('Keep both.'); await p.key('Enter'); const toast = p.toast(), now = [about(p), p.doc.activeElement === p.box(), p.box().value];
  await p.write('Thanks.'); await p.key('Enter'); const wrote = p.toast(), mine = main.querySelectorAll('.mine .title').map(e => e.textContent), asks = !!main.querySelectorAll('.need').find(e => NOVA.test(e.textContent));
  await p.key('Escape'); await p.key('ArrowRight'); return { first, lines, ask, toast, now, wrote, mine, asks, right: p.run('route.view') };
});
await scene('W, words and Enter on the page of a quiet agent go to that agent', async p => {
  await p.go('#/a/kai'); await p.click(p.line(/kai is quiet/)); await p.key('Escape'); p.line(/kai is quiet/).focus(); await p.key('Enter'); const on = kind(p); await p.key('w'); const to = goes(p); await p.write('What is a good next step?'); const at = place(p), text = p.box().value; await p.key('Enter');
  return { on, to, at, text, went: p.sent, toast: p.toast(), after: place(p), next: goes(p), all: p.run('W.tracker.flatMap(t => t.people.map(q => q.seat))') };
});
await scene('words typed on an agent’s page before the box has the keys', async p => {
  await p.go('#/a/kai'); await p.click(p.line(/kai is quiet/)); await p.key('Escape'); p.doc.getElementById('main').focus(); const at = p.doc.activeElement !== p.box();
  await p.write('as hasty 9 lads say it, a hat'); await p.key('Enter'); await p.key('Enter');
  return { at, place: place(p), to: goes(p), about: about(p), empty: !Object.values(p.run('drafts')).some(Boolean) };
});
await scene('W from any line of an agent’s page, and after a choice', async p => {
  await p.go('#/a/kai'); const to = []; p.line(/kai is quiet/).focus(); await p.key('w'); to.push(...goes(p), p.doc.activeElement === p.box());
  await p.key('Escape'); await p.click(p.line(/kai is quiet/)); await p.key('1'); const choice = [about(p), p.shown().length]; await p.key('w'); to.push(...goes(p), about(p), p.doc.activeElement === p.box()); await p.key('Enter');
  await p.go('#/a/iris'); await p.key('w'); return { to, choice, shut: p.toast(), note: p.note(), box: !!p.box() };
});
await scene('words are kept for each agent and for each question', async p => {
  await p.go('#/a/nova'); await p.write('For nova.'); await p.click(p.line(NOVA)); const empty = p.box().value; await p.write('An answer.');
  await p.go('#/a/claude'); const other = p.box().value; await p.write('For claude.'); await p.go('#/a/nova'); const back = [about(p), p.box().value]; await p.click(p.line(NOVA)); const ask = p.box().value; await p.key('Escape'); const esc = [about(p), p.box().value];
  await p.key('Enter'); await p.key('Enter'); const went = p.sent, left = Object.values(p.run('drafts')).filter(Boolean).sort(); return { empty, other, back, ask, esc, went, left: [...new Set(left)] };
});
await scene('Enter twice on an answer sends no draft for the same agent', async p => {
  await p.go('#/a/nova'); await p.write('Half a thought'); await p.click(p.line(NOVA)); await p.write('Keep both.'); await p.key('Enter'); await p.key('Enter'); const first = p.landed, on = p.doc.activeElement === p.box(); await p.go('#/a/kai'); await p.go('#/a/nova'); await p.key('Enter');
  return { first, on, text: p.box().value };
});
await scene('a second click on Send sends no draft that took its place', async p => {
  await p.go('#/a/nova'); await p.write('Half a thought'); await p.click(p.line(NOVA)); await p.write('Keep both.'); await p.click(button(p)); await p.click(button(p)); const first = p.landed, says = p.toast(), text = p.box().value; await p.click(button(p));
  return { first, says, text, went: p.sent, left: p.box().value };
});
await scene('an agent acts while a message is typed on its page', async p => {
  await p.go('#/a/kai'); await p.write('Hello '); const was = p.run('held.row.id'); await change('plan'); await p.poll(); const moved = p.run('held.row.id') !== was, focus = p.doc.activeElement === p.box(); await p.write('kai.'); await p.key('Enter');
  return { moved, focus, note: p.note(), toast: p.toast(), went: p.sent };
});
await scene('an agent closes while a message is typed on its page', async p => {
  await p.go('#/a/kai'); await p.write('Hello kai.'); await change('kai'); await p.poll(); const text = p.box().value; await p.key('Enter'); const note = p.note(), box = p.box().value; await p.key('Enter');
  await p.go('#/a/nova'); await p.go('#/a/kai'); return { text, note, box, again: p.box()?.value, to: goes(p) };
});
await scene('a question leaves while it is answered on its agent’s page', async p => {
  await asked(p, 'nova'); await p.go('#/a/nova'); await p.click(p.line(RENAME)); await p.write('Yes.'); await change('withdraw nova'); await p.poll(); const still = [about(p), p.box().value]; await p.key('Enter'); const note = p.note(); await p.key('Enter'); await p.key('Escape');
  return { still, note, then: about(p), text: p.box().value, to: goes(p) };
});
await scene('a message fails after its person went to another agent’s page', async p => {
  await p.go('#/a/kai'); await p.write('Hello kai.'); p.hold(); p.does('Enter', () => p.doc.activeElement.fire('keydown', { key: 'Enter' })); await wait(() => !p.held);
  await p.go('#/a/nova'); await p.key('w'); const busy = p.toast(); p.down = true; await p.land(); p.down = false; const now = [place(p), ...goes(p), p.box().value], toast = p.toast(); await p.key('w'); await p.key('Enter');
  await p.go('#/a/kai'); return { busy, now, toast, back: p.box().value };
});
await scene('an agent’s page on a small window has the box in view and no sheet', async p => {
  await p.go('#/a/kai'); const see = [!peek(p).hidden, at(p).sheet, !!p.doc.getElementById('main').shut, p.doc.getElementById('veil').hidden]; await p.click(p.line(/kai is quiet/)); await p.key('w'); await p.write('Hi, a word.'); await p.key('Enter');
  return { see, sheet: at(p).sheet, went: p.sent, to: goes(p), place: place(p) };
}, true);
await scene('Projects is one link, and its pages are all there', async p => {
  await p.go('#/activity'); await p.click(p.doc.getElementById('main').querySelectorAll('a.link').find(a => a.textContent === 'Projects')); await p.go('#/projects'); const main = p.doc.getElementById('main'), hrefs = () => main.querySelectorAll('a').map(a => a.getAttribute('href'));
  const real = hrefs(), out = [];
  for (const h of hrefs()) { await p.go(h); out.push(p.run('route.view') + ' ' + main.querySelector('h1').textContent); } return { real, out };
});


// What a reviewer found with the page already in use: focus that moved by itself, a draft that came back, and Undo in the conversation.
const undoBtns = p => p.doc.getElementById('main').querySelectorAll('button').filter(b => /^Undo/.test(b.textContent)), finder = p => p.doc.getElementById('find');
const tell = async (p, text) => { await p.key('w'); await p.write(text); await p.key('Enter'); }, st = p => [place(p), goes(p).join(), p.box().value, p.doc.activeElement === p.box() ? 'box' : p.doc.activeElement.id];
const under = async (p, key) => { p.hold(); p.does(key, () => p.doc.activeElement.fire('keydown', { key })); await wait(() => !p.held); };   // pressed, and still on its way
for (const [how, down] of [['lands', false], ['fails', true]]) {
  await scene('a send ' + how + ' while its person types in the finder', async p => { await p.go('#/a/kai'); await p.write('Hello kai.'); await under(p, 'Enter'); await p.click(finder(p)); p.down = down; await p.land(); p.down = false; return { now: st(p) }; });
  await scene('a send ' + how + ' while the next agent’s box has a draft', async p => { await p.go('#/a/nova'); await p.write('Half a thought'); await p.go('#/a/kai'); await p.write('Hello kai.'); await under(p, 'Enter'); await p.go('#/a/nova'); await p.click(p.box()); p.down = down; await p.land(); p.down = false; await p.key('Enter'); return { now: st(p) }; });
}
await scene('the finder opens the agent that is already open', async p => { await p.go('#/a/kai'); await p.write('Half'); await p.does('find', () => { finder(p).focus(); finder(p).value = 'kai'; finder(p).fire('input'); }); await p.key('Enter'); await p.key('Enter'); return { now: st(p) }; });
await scene('Escape in the finder leaves a draft alone', async p => { await p.go('#/a/kai'); await p.write('Half'); await p.click(finder(p)); await p.key('Escape'); const on = p.doc.activeElement.id; await p.key('Enter'); return { on, now: st(p) }; });
await scene('a question is withdrawn, then Escape and W outside the box', async p => {
  await asked(p, 'nova'); await p.go('#/a/nova'); await p.click(p.line(RENAME)); await p.write('Yes.'); await change('withdraw nova'); await p.poll(); await p.key('Enter'); p.doc.getElementById('main').focus(); await p.key('Escape'); const esc = about(p); p.doc.getElementById('main').focus(); await p.key('w'); return { esc, now: st(p) };
});
await scene('words typed on a page that opens with a draft', async p => { await p.go('#/a/nova'); await p.write('Half'); await p.go('#/a/kai'); await p.go('#/a/nova'); const on = p.doc.activeElement.id; await p.write('ask what is next'); await p.key('Enter'); return { on, said: p.run('W.tracker.map(t => t.title)'), undo: undoBtns(p).length }; });
await scene('a path typed on an agent’s page opens no finder', async p => { await p.go('#/a/kai'); p.doc.getElementById('main').focus(); await p.write('see a/nova'); await p.key('Enter'); return { now: st(p) }; });
await scene('a held Enter on a choice sends nothing', async p => { await p.go('#/a/kai'); await p.click(p.line(/kai is quiet/)); p.doc.getElementById('main').focus(); await p.key('1'); await p.key('Enter', { repeat: true }); return { shows: p.shown().length }; });
await scene('a digit on a line that has the focus but is not chosen', async p => { await p.go('#/a/reed'); await p.key('Escape'); p.line(/reed has not seen/).focus(); await p.key('1'); const first = [p.run('sel.list'), p.shown().map(c => c[0]).join()]; await p.key('1'); return { first, then: p.shown().map(c => c[0]) }; });
await scene('the page changes while an undo is on its way', async p => { await p.go('#/a/kai'); await tell(p, 'One.'); await p.key('Escape'); p.hold(); await p.click(undoBtns(p).at(-1)); await p.go('#/a/nova'); await p.click(p.box()); const locked = p.box().readOnly; await p.type('For nova'); await p.land(); return { locked, now: st(p), drafts: Object.keys(p.run('drafts')).length }; });
await scene('a double-click on Undo takes back one message', async p => { await p.go('#/a/kai'); await tell(p, 'One.'); await tell(p, 'Two.'); await p.click(undoBtns(p).at(-1)); await p.click(undoBtns(p).at(-1), 2); return { left: p.run('W.tracker').length }; });
await scene('a sent message taller than the window is taken back', async p => {
  await p.go('#/a/kai'); await tell(p, 'xy '.repeat(100)); const proto = Object.getPrototypeOf(p.doc.getElementById('peek')), old = proto.getBoundingClientRect;
  proto.getBoundingClientRect = function () { return this.className === 'title' ? { top: -100, bottom: 640 } : this.id === 'peek' ? { top: 650, bottom: 800 } : { top: 0, bottom: 0 }; };
  try { await p.click(undoBtns(p).at(-1)); } finally { proto.getBoundingClientRect = old; } return { left: p.run('W.tracker').length };
});
await scene('a question that went to the coordinator from another page', async p => { await p.go('#/a/kai'); await p.click(p.doc.getElementById('main').querySelector('.whois').querySelectorAll('button').find(b => /coordinator/.test(b.textContent))); await p.press(); return { toast: p.toast(), undo: undoBtns(p).length }; });
const typeAll = async (p, text) => { p.doc.getElementById('main').focus(); for (const c of text) await (c === '\n' ? p.press() : p.write(c)); };
for (const [what, seat, text] of [['a digit', 'nova', 'ask 1 thing first\n'], ['a k and a digit', 'nova', 'ask kim for 3 reasons\n'], ['a digit on a nudge', 'reed', 'take 1 of them\n'], ['a k, then a sentence', 'nova', 'ok\nThanks, that is all.']])
  await scene('words typed outside the box, with ' + what, async p => { await change('wants push'); await p.poll(); await p.go('#/a/' + seat); await p.key('Escape'); await typeAll(p, text); return { now: st(p), shows: about(p) }; });
await scene('an undo lands on a page whose draft has the keys', async p => { await p.go('#/a/nova'); await p.write('Half a thought'); await p.go('#/a/kai'); await tell(p, 'One.'); p.hold(); await p.click(undoBtns(p).at(-1)); await p.go('#/a/nova'); await p.click(p.box()); await p.land(); await p.key('Enter'); return { now: st(p) }; });
for (const down of [false, true]) await scene('a send ' + (down ? 'fails' : 'lands') + ' on a page whose draft has the keys, then Send is clicked', async p => {
  await p.go('#/a/nova'); await p.write('Half a thought'); await p.go('#/a/kai'); await p.write('Hello kai.'); await under(p, 'Enter'); await p.go('#/a/nova'); await p.click(p.box()); p.down = down; await p.land(); p.down = false; await p.click(button(p)); return { now: st(p) };
});
await scene('another agent takes over the record while an answer is typed', async p => {
  await change('next nova 1'); await p.poll(); await p.go('#/a/nova'); await p.click(p.line(PRICE)); await p.write('Pick the low one.'); await change('next reed 2'); await p.key('Enter'); await p.key('Enter'); await p.key('Enter'); return { to: goes(p), note: p.note(), kept: Object.values(p.run('drafts')).includes('Pick the low one.') };
});
await scene('a send lands while a line has the keys', async p => { await p.go('#/a/kai'); await p.write('Hello kai.'); await under(p, 'Enter'); await p.go('#/a/nova'); p.doc.getElementById('main').querySelectorAll('div.line')[0].focus(); await p.land(); return { line: !!p.doc.activeElement.s }; });
await scene('Undo while the page is offline', async p => { await p.go('#/a/kai'); await tell(p, 'One.'); p.cut = true; await p.poll(); p.cut = false; await p.click(undoBtns(p).at(-1)); return { undos: p.undos || 0, toast: p.toast() }; });

// ---------- the page asks each second whether the log grew
// ---------- a message is in the conversation at the press. Only its own line changes when tz answers, and what does not go comes back
const flies = p => p.doc.getElementById('main').querySelectorAll('li.fly').map(e => [e.className.slice(4), e.querySelector('.title').textContent, e.querySelector('.state').textContent]);
const drawnAs = p => [...p.doc.getElementById('main').childNodes, p.box()], asIs = (a, b) => a.length === b.length && a.every((x, i) => x === b[i]);   // the same nodes: nothing was drawn again
const mine = p => p.doc.getElementById('main').querySelectorAll('.mine .title').map(e => e.textContent);
await scene('a message is in the conversation at the press, and only its line changes when it lands', async p => {
  await p.go('#/a/kai'); await tell(p, 'First.'); await p.write('Hello kai.'); const was = drawnAs(p); await under(p, 'Enter');
  const press = [flies(p), p.box().value, p.doc.activeElement === p.box(), asIs(drawnAs(p), was), p.toast(), p.landed];
  await p.write('And'); const free = p.stall(), reads = p.reads; p.free(); await wait(() => flies(p)[0]?.[0] === 'sending');
  const lands = [flies(p), p.box().value, p.doc.activeElement === p.box(), asIs(drawnAs(p), was), p.toast(), p.landed];
  free(); await p.does('read', () => { });
  return { press, lands, reads: p.reads - reads, then: [flies(p), mine(p), undoBtns(p).length, p.box().value, p.doc.activeElement === p.box(), p.box() === was.at(-1), p.toast()] };
});
await scene('the first message to an agent shows at the press too', async p => {
  await p.go('#/a/kai'); const empty = !!p.doc.getElementById('main').querySelector('.talked .empty'); await p.write('Hello kai.'); await under(p, 'Enter'); const press = [flies(p), p.box().value, p.doc.activeElement === p.box()]; await p.land();
  return { empty, press, then: [flies(p), mine(p)] };
});
await scene('a click on Send leaves the keys in the empty box', async p => { await p.go('#/a/kai'); await tell(p, 'First.'); await p.write('Hello kai.'); p.hold(); await p.click(button(p)); const press = [flies(p).length, p.box().value, p.doc.activeElement === p.box()]; await p.land(); return { press, mine: mine(p) }; });
await scene('messages pressed one after the other go one at a time, in that order', async p => {
  await p.go('#/a/kai'); await p.write('One.'); await under(p, 'Enter'); await p.write('Two.'); await p.key('Enter'); await p.write('Three.'); await p.key('Enter');
  const press = [flies(p).map(f => f[1]), p.sends, p.box().value]; await p.land();
  return { press, mine: mine(p), log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)'), flies: flies(p) };
});
await scene('a message that does not go is back in the box, in front of what was typed since', async p => {
  await p.go('#/a/kai'); await p.write('One.'); await under(p, 'Enter'); await p.write('Two.'); await p.key('Enter'); await p.write('Thr'); p.down = true; await p.land(); p.down = false;
  const fails = [flies(p), p.box().value, p.doc.activeElement === p.box(), p.toast(), p.sends]; await p.key('Enter'); const warns = [p.toast(), p.sends]; await p.key('Enter');
  return { fails, warns, flies: flies(p), log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)') };
});
await scene('a message that went after all leaves the box, and is not sent a second time', async p => {
  await p.go('#/a/kai'); await p.write('One.'); await under(p, 'Enter'); await p.write('Two.'); await p.key('Enter'); await p.write('Thr'); p.dark = true; await p.land(); p.dark = false;
  const fails = [flies(p), p.box().value]; p.cut = false; await p.poll(); const found = [flies(p), p.box().value, p.toast()]; await p.key('Enter'); const warns = [p.toast(), p.sends]; await p.key('Enter');
  return { fails, found, warns, log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)') };
});
await scene('a message that went after all takes no letters out of other words', async p => {
  await p.go('#/a/kai'); await p.write('ok'); await under(p, 'Enter'); p.dark = true; await p.land(); p.dark = false; const back = p.box().value;
  await p.type('look, Two. Thr'); p.cut = false; await p.poll(); return { back, found: [p.box().value, p.toast()] };
});
await scene('a message that went after all and was changed in the box is not sent again unread', async p => {
  await p.go('#/a/kai'); await p.write('Alpha\nBeta'); await under(p, 'Enter'); p.dark = true; await p.land(); p.dark = false; const back = p.box().value;
  await p.type('Alpha\nNote\nBeta'); p.cut = false; await p.poll(); const found = [p.box().value, p.toast()]; await p.key('Enter'); const warns = [p.toast(), p.sends]; await p.key('Enter');   // the second Enter is the person's own choice, made after the page said so
  return { back, found, warns, log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)') };
});
await scene('a message found to have gone while another page was open is not sent again unread', async p => {
  await p.go('#/a/kai'); await p.write('ok then'); await under(p, 'Enter'); p.dark = true; await p.land(); p.dark = false; await p.type('ok then more'); await p.go('#/a/nova'); p.cut = false; await p.poll(); const found = p.toast();
  await p.go('#/a/kai'); const box = p.box().value; await p.key('Enter'); await p.go('#/a/nova'); await p.go('#/a/kai'); await p.key('Enter'); await p.key('Enter'); const warns = [p.toast(), p.sends]; await p.key('Enter');   // the first Enter on the page only goes to the box, and leaving and coming back loses nothing
  return { found, box, warns, log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)') };
});
await scene('a message found to have gone is not sent again unread from the Write box of another view', async p => {
  await p.go('#/a/kai'); await p.write('ok then'); await under(p, 'Enter'); p.dark = true; await p.land(); p.dark = false; await p.type('ok then more'); await p.go('#/agents'); p.cut = false; await p.poll();
  await p.click(p.line(/^kai/)); await p.key('w'); const box = p.box()?.value; await p.key('Enter'); const warns = [p.toast(), p.sends]; await p.key('Enter');
  return { box, warns, log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)') };
});
await scene('typing on after a message came back does not send it unread', async p => {
  await p.go('#/a/kai'); await p.write('One.'); await under(p, 'Enter'); await p.write('Thr'); p.down = true; await p.land(); p.down = false;
  const back = p.box().value; await p.write('ee.'); await p.key('Enter'); const warns = [p.toast(), p.sends]; await p.key('Enter');
  return { back, warns, log: p.run('W.talk.kai.filter(m => m.mine).map(m => m.body)') };
});
await scene('a message that is refused comes back with the reason, and Enter sends it again', async p => {
  await p.go('#/a/kai'); await tell(p, 'First.'); await p.write('Use AKIA' + 'ABCDEFGHIJKLMNOP.'); await p.key('Enter'); const fails = [flies(p).map(f => [f[0], f[2]]), !!p.box().value, p.doc.activeElement === p.box(), p.toast()];
  await p.type('Use the other key.'); await p.key('Enter'); return { fails, flies: flies(p), mine: mine(p) };
});
await scene('an answer that does not go is back under its question', async p => {
  await p.go('#/a/nova'); await p.click(p.line(NOVA)); await p.type('Keep both.'); p.down = true; await under(p, 'Enter'); const press = [flies(p).map(f => f[2]), about(p), !!p.line(NOVA)]; await p.land(); p.down = false;
  const fails = [flies(p).map(f => f[2]), about(p), p.note(), p.box().value, !!p.line(NOVA), p.toast()]; await p.key('Enter'); const on = [p.landed, p.run('held.state'), p.box().value]; await p.key('Enter');
  return { press, fails, on, then: [flies(p), mine(p), !!p.line(NOVA), about(p)] };
});
await scene('an answer that does not go waits under its question while a message is written', async p => {
  await p.go('#/a/nova'); await p.click(p.line(NOVA)); await p.type('Keep both.'); p.down = true; await under(p, 'Enter'); await p.write('Also'); await p.land(); p.down = false;
  const fails = [flies(p).map(f => f[2]), about(p), p.box().value, p.toast()]; await p.click(p.line(NOVA)); return { fails, under: [about(p), p.box().value] };
});
await scene('a message lands after its person left the page, and is there on the way back', async p => {
  await p.go('#/a/kai'); await p.write('Hello kai.'); await under(p, 'Enter'); await p.go('#/needs'); const free = p.stall(); p.free(); await wait(() => p.run('flying[0].state') === 'sending'); p.run("go('#/a/kai')"); await tick(); const back = flies(p); free(); await p.does('read', () => { });
  return { back, then: [flies(p), mine(p)], toast: p.toast() };
});
// @ tags in an agent's own box: who the line over the box names is who gets it, and a name of no agent never is.
const tags = p => { const ul = p.doc.getElementById('tags'); return ul && !ul.hidden ? ul.querySelectorAll('li').map(e => e.querySelector('span').textContent + (e.className === 'at' ? '*' : '')) : null; };
const over = p => p.doc.getElementById('peek').querySelector('.goes').childNodes.filter(n => !n.hidden).map(n => n.textContent).join(''), got = (p, ...seats) => seats.map(s => p.run(`(W.talk[${JSON.stringify(s)}] || []).filter(m => m.mine).map(m => m.body)`));
const states = p => p.doc.getElementById('main').querySelectorAll('li.fly').map(e => [e.className.slice(4), e.querySelector('.title').textContent, ...e.querySelectorAll('.state').map(x => x.textContent)]);
await scene('typing @ offers agents by name, and Enter picks one without sending', async p => {
  await p.go('#/a/kai'); await p.write('@'); const all = tags(p); await p.write('no'); const one = tags(p); await p.type('@codex'); const tool = tags(p).map(t => t.replace(/\*$/, '')), said = p.doc.getElementById('tags').querySelectorAll('li').map(e => e.textContent); p.run("W.agents.find(a => a.seat === 'nova').ended = true"); await p.type('@'); const last = tags(p).at(-1); await p.type('@no'); await p.key('Enter'); const picked = [p.box().value, tags(p), over(p), p.sends];
  await p.write('look at this'); await under(p, 'Enter'); const flies = states(p); await p.land(); return { all, one, tool, said, last, picked, flies, sent: p.sent, got: got(p, 'kai', 'nova') };
});
await scene('the arrows move in the list of agents, Escape closes only the list, and a program’s seat is not offered', async p => {
  await p.go('#/a/kai'); p.run("W.agents.push({ ...W.agents.find(a => a.seat === 'nova'), seat: 'coordinator-driver' }, { ...W.agents.find(a => a.seat === 'nova'), seat: W.human })");
  await p.write('see @'); const all = tags(p); await p.key('ArrowDown'); const down = tags(p); await p.key('ArrowUp'); await p.key('ArrowUp'); const up = tags(p); await p.key('Escape');
  const shut = [tags(p), p.box().value, p.doc.activeElement === p.box(), place(p)]; await p.write('r'); await p.key('Tab'); return { all, down, up, shut, tab: [p.box().value, over(p)], sends: p.sends };
});
await scene('several tags are all named over the box, and each agent gets the same words', async p => {
  await p.go('#/a/kai'); await p.write('@nova and @reed: sync up'); const line = over(p), shown = p.shown().map(s => s[0]); await under(p, 'Enter'); const flies = states(p); await p.land();
  return { line, shown, flies, landed: states(p), got: got(p, 'kai', 'nova', 'reed'), box: p.box().value };
});
await scene('the page’s own agent gets a tagged message only when it is tagged too', async p => {
  await p.go('#/a/kai'); await p.write('@nova fyi'); const only = over(p); await p.type('@kai @nova fyi'); const both = over(p); await p.key('Enter'); return { only, both, got: got(p, 'kai', 'nova') };
});
await scene('a name that matches nobody is never sent as a tag', async p => {
  await p.go('#/a/kai'); await p.write('use @dataclass and mail a@example.com'); const line = over(p), list = tags(p); await p.key('Enter'); const first = [p.toast(), p.sends, p.box().value]; await p.key('Enter');
  return { line, list, first, sent: p.sent, got: got(p, 'kai') };
});
await scene('a name inside an address or after a second @ is not a tag', async p => {
  await p.go('#/a/kai'); await p.write('mail pat@nova and @@reed'); const plain = [over(p), tags(p)]; await p.type('mail pat@nova, then see:@reed'); const tagged = over(p); await p.type('ask pat@no'); const none = tags(p); await p.type('ask (@no'); const list = tags(p);
  await p.type('mail pat@nova, then see:@reed'); await p.key('Enter'); await p.key('Enter');
  return { plain, tagged, none, list, sent: p.sent, got: got(p, 'kai', 'reed', 'nova') };
});
await scene('a tag for an agent that has closed, for a program, or for more than eight stops the send', async p => {
  await change('shut nova'); await p.poll(); await p.go('#/a/kai'); await p.write('@nova and @reed look'); const line = over(p), shown = p.shown(); await p.key('Enter'); const toast = p.toast(); await p.key('Enter');
  p.run("W.agents.push({ ...W.agents.find(a => a.seat === 'reed'), seat: 'coordinator-driver' }, ...Array.from({ length: 9 }, (_, i) => ({ ...W.agents.find(a => a.seat === 'reed'), seat: 'extra' + i })))");
  await p.type('@coordinator-driver wake up'); const prog = over(p); await p.key('Enter'); await p.key('Enter'); await p.type(Array.from({ length: 9 }, (_, i) => '@extra' + i).join(' ') + ' hello'); const many = [over(p), p.shown()]; await p.key('Enter'); await p.key('Enter');
  return { line, shown, toast, prog, many, last: p.toast(), sends: p.sends, box: p.box().value.slice(0, 14) };
});
await scene('when one of several does not go, the others are not sent it a second time', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed go'); p.down = d => p.rows.get(d.id).seats[0] === 'reed'; await p.key('Enter'); p.down = false;
  const fails = [states(p), p.box().value, over(p), p.sends]; await p.key('Enter');
  return { fails, toast: p.toast(), sent: p.sent, got: got(p, 'kai', 'nova', 'reed'), box: p.box().value, lines: states(p) };
});
await scene('an agent joins under a name that was tagged as plain words', async p => {
  await p.go('#/a/kai'); await p.write('@foo hi there'); const was = over(p); await change('join foo'); await p.poll(); const now = over(p); await p.key('Enter'); const first = [p.toast(), p.sends, p.box().value]; await p.key('Enter');
  return { was, now, first, got: got(p, 'kai', 'foo') };
});
await scene('it joins after the first Enter said that the name is no agent', async p => {
  await p.go('#/a/kai'); await p.write('@foo hi there'); await p.key('Enter'); const said = p.toast(); await change('join foo'); await p.poll(); await p.key('Enter'); const first = [p.toast(), p.sends]; await p.key('Enter'); return { said, first, got: got(p, 'kai', 'foo') };
});
await scene('an agent joins while the page cannot redraw, and the line catches up at the Enter', async p => {
  await p.go('#/a/kai'); await p.write('@foo hi there'); await change('join foo'); p.select(p.doc.getElementById('main').querySelector('h1')); await p.poll(); const stale = over(p); await p.key('Enter'); const first = [p.toast(), over(p), p.sends]; await p.key('Enter'); return { stale, first, got: got(p, 'kai', 'foo') };
});
await scene('a tagged agent closes while the message is typed', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed hi'); await change('shut nova'); await p.poll(); const now = over(p); await p.key('Enter'); await p.key('Enter'); const shut = [p.toast(), p.sends]; await p.type('@reed hi'); await p.key('Enter'); return { now, shut, got: got(p, 'kai', 'nova', 'reed') };
});
await scene('a tagged agent leaves the list while the message is typed', async p => {   // closed more than a day ago: the page no longer knows the name
  await p.go('#/a/kai'); await p.write('@nova hi'); await p.does('poll', () => p.run("W.agents = W.agents.filter(a => a.seat !== 'nova'); render()")); const now = over(p); await p.key('Enter'); const first = [p.toast(), p.sends]; await p.key('Enter'); return { now, first, sent: p.sent };
});
await scene('a tagged agent comes back under another name while the message is typed', async p => {
  await p.go('#/a/kai'); await p.write('@nova and @nova2 hi'); const was = over(p); await change('shut nova'); await change('join nova2'); await p.poll(); const now = over(p); await p.key('Enter'); await p.key('Enter'); const shut = p.sends; await p.type('@nova2 hi'); await p.key('Enter'); return { was, now, shut, got: got(p, 'kai', 'nova', 'nova2') };
});
await scene('a read that changes nobody holds up no Enter, and the caret stays', async p => {
  await p.go('#/a/kai'); await p.write('@nova hi'); const b = p.box(); b.setSelectionRange(3, 3); await change('join foo'); await p.poll(); const same = [p.box() === b, b.selectionStart, p.doc.activeElement === b]; await p.key('Enter'); return { same, got: got(p, 'kai', 'nova') };
});
await scene('one of several was not confirmed and then turns up in the log', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed go'); p.down = d => p.rows.get(d.id).seats[0] === 'nova'; await p.key('Enter'); p.down = false; const was = [states(p), over(p)];
  await p.does('poll', () => p.run("flown(flying.find(c => c.to === 'nova'), { sent: [1] })")); const now = [over(p), p.toast()]; await p.key('Enter'); const first = [p.toast(), p.sends]; await p.key('Enter'); return { was, now, first, got: got(p, 'nova', 'reed') };
});
await scene('more is typed after one of several did not go', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed go'); p.down = d => p.rows.get(d.id).seats[0] === 'reed'; await p.key('Enter'); p.down = false;
  await p.type('@nova @reed go\nalso this'); const line = over(p); await p.key('Enter'); const first = [p.toast(), p.sends]; await p.key('Enter'); return { line, first, got: got(p, 'nova', 'reed') };
});
await scene('a tag is picked with the caret inside a name', async p => {
  await p.go('#/a/kai'); const r = []; for (const [text, at] of [['@nov hi', 3], ['@no.', 2], ['see @re-x, ok', 7], ['@nofix this bug', 3], ['@fix this bug', 1]]) { await p.type(text); const b = p.box(); b.setSelectionRange(at, at); await p.click(b); await p.key('Enter'); r.push([b.value, b.selectionStart]); } return { r, sends: p.sends };
});
await scene('a name inside a path or a word is not a tag', async p => {
  await p.go('#/a/kai'); const r = {}; for (const t of ['see lib/@nova', 'x_@nova', 'a.@nova', 'a-@nova', '\u00e9@nova', '(@nova)', '"@nova"', 'ok,@nova', "@nova's", '@nova.', '@nova/ui', '@nova@host', '@nova\u00e9', 'x?u=@nova', '@nova-x/y']) { await p.type(t); r[t] = p.shown().map(s => s[0]).join(); } await p.type(''); return { r };
});
const half = async (p, text, who) => { p.down = d => p.rows.get(d.id).seats[0] === who; await p.write(text); await p.key('Enter'); p.down = false; };   // the copy for one agent does not go
const twice = async p => { const says = over(p); await p.key('Enter'); const first = [p.toast(), p.sends]; if (p.box().value) await p.key('Enter'); return { says, first }; };
await scene('who already has a message is known after other sends, on this page and on another', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.go('#/a/claude'); await p.write('Hi claude.'); await p.key('Enter'); await p.go('#/a/kai'); const back = over(p);
  await p.click(p.line(/kai is quiet/)); await p.key('1'); await p.press(); const still = over(p); if (p.doc.activeElement !== p.box()) await p.key('w'); await p.key('Enter'); await p.key('Enter'); await p.key('Enter'); return { back, still, got: got(p, 'nova', 'reed'), box: p.box().value };
});
await scene('an answer to a question on the same page does not forget who already has a message', async p => {
  await p.go('#/a/nova'); await half(p, '@reed @claude go', 'claude'); await p.click(p.line(NOVA)); await p.type('Keep both.'); await p.key('Enter'); await p.poll(); if (p.doc.activeElement !== p.box()) await p.key('w'); const says = over(p); await p.key('Enter'); await p.key('Enter'); return { says, got: got(p, 'reed', 'claude') };
});
await scene('the page’s own agent is the one that does not go, twice', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @kai go', 'kai'); const one = over(p); p.down = d => p.rows.get(d.id).seats[0] === 'kai'; await p.key('Enter'); p.down = false; const two = over(p); await p.key('Enter'); return { one, two, got: got(p, 'nova', 'kai') };
});
await scene('a word is typed on the same line after one of several did not go', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.write(' now'); const r = await twice(p); return { ...r, got: got(p, 'nova', 'reed') };
});
await scene('a copy turns up in the log after a word was added to what came back', async p => {
  await p.go('#/a/kai'); p.deaf = p.dark = true; await p.write('@nova @reed go'); await p.key('Enter'); p.deaf = p.dark = false; await p.write(' now'); p.cut = false; await p.poll(); await p.poll(); const toast = p.toast(), r = await twice(p); return { toast, ...r, got: got(p, 'nova', 'reed') };
});
await scene('a box that was emptied forgets who had what', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.type(''); await p.type('@nova hello'); return twice(p);
});
await scene('words that are cut and pasted back still know who has them', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.type(''); await p.poll(); await p.type('@nova @reed go'); return { ...await twice(p), got: got(p, 'nova', 'reed') };
});
await scene('part of a message is back, and the box of its agent is opened on Agents', async p => {
  await p.go('#/a/kai'); await half(p, '@kai @nova go', 'nova'); await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('w'); const box = p.box().value; await p.key('Enter'); await p.key('Enter'); const says = p.toast(), sends = p.sends;
  await p.go('#/a/kai'); const back = over(p); await p.key('w'); await p.key('Enter'); await p.key('Enter'); return { box, says, sends, back, got: got(p, 'kai', 'nova') };
});
await scene('a message fails while the box of its agent is open on Agents', async p => {
  await p.go('#/a/kai'); p.hold(); await p.write('Hello.'); await under(p, 'Enter'); await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('w'); await p.type('als'); p.down = true; await p.land(); p.down = false; const box = p.box().value, unread = p.run('held.unread'); await p.type(box + 'o'); return { box, unread, sends: p.sends };
});
await scene('Undo of the part that went puts that agent back on the line', async p => {
  await p.go('#/a/kai'); await half(p, '@kai @reed go', 'reed'); const was = over(p); await p.poll(); await p.click(p.line(/@kai @reed go/)); await p.key('u'); const toast = p.toast(), now = over(p); await p.key('w'); await p.key('Enter'); await p.key('Enter'); await p.key('Enter'); return { was, toast, now, got: got(p, 'kai', 'reed') };
});
const late = async (p, seat, c = p.run(`flying.find(x => x.state === 'failed' && x.to === ${JSON.stringify(seat)})`)) => { const r = await fetch(base + '/needs', { method: 'POST', headers: { 'Content-Type': 'application/json', 'X-Fleet-Action': 'needs', 'X-Fleet-Key': process.env.FLEET_KEY, Origin: base }, body: JSON.stringify({ op: 'send', id: c.row.id, option: c.o.id, text: c.text }) }); if (!r.ok) throw Error(await r.text()); await p.poll(); };   // the copy the page called unconfirmed lands after all
await scene('an unconfirmed copy lands late, although another send failed since', async p => {
  await p.go('#/a/kai'); await half(p, '@nova go', 'nova'); await p.go('#/a/claude'); await half(p, 'Hi.', 'claude'); await late(p, 'nova'); const toast = p.toast(); await p.go('#/a/kai'); return { toast, box: p.box().value, sends: p.sends, got: got(p, 'nova', 'claude') };
});
await scene('a copy lands late after the page said who has the words', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.type('@nova @reed go now'); await p.key('Enter'); const one = [p.toast(), p.sends]; await late(p, 'reed'); await p.key('Enter'); const two = [p.toast(), p.sends]; await p.key('Enter'); return { one, two, sent: p.sends, got: got(p, 'nova', 'reed') };
});
await scene('a copy lands late after an Enter that was held', async p => {
  await p.go('#/a/kai'); await p.write('@foo hi'); await p.key('Enter'); p.down = true; await p.key('Enter'); p.down = false; await p.key('Enter'); const held = [p.toast(), p.sends]; await late(p, 'kai'); return { held, toast: p.toast(), box: p.box().value, got: got(p, 'kai') };
});
await scene('the name of a closed agent offers no other', async p => {
  await p.go('#/a/kai'); await change('shut nova'); await change('join nova2'); await p.poll(); await p.write('ask @nova'); const list = tags(p); await p.key('Enter'); await p.key('Enter'); return { list, box: p.box().value, toast: p.toast() };
});
await scene('a picked tag leaves the caret where the next Enter sends', async p => {
  await p.go('#/a/kai'); await p.type('@no look at this'); const b = p.box(); b.setSelectionRange(3, 3); await p.click(b); await p.key('Enter'); const r = [b.value, b.selectionStart, tags(p), p.sends]; await p.key('Enter');
  await p.type('@nova look again'); b.setSelectionRange(3, 3); await p.click(b); const list = tags(p); await p.key('Enter'); return { r, list, got: got(p, 'nova') };
});
await scene('the caret leaves a name, and the list goes with it', async p => {
  await p.go('#/a/kai'); await p.write('hi @no'); const was = tags(p); p.box().setSelectionRange(1, 1); await p.key('Enter'); return { was, now: tags(p), box: p.box().value, sends: p.sends, toast: p.toast() };
});
for (const [how, f] of [['the box is closed and opened', async p => { await p.key('Escape'); await p.key('w'); }], ['another page is opened', async p => { await p.go('#/activity'); await p.go('#/a/kai'); await p.click(p.box()); }],
  ['a question is opened', async p => { await p.click(p.line(/kai is quiet/)); await p.key('w'); }]]) await scene('an agent joins under a tagged name while ' + how, async p => {
  await p.go('#/a/kai'); await p.write('@foo hi there'); await change('join foo'); await f(p); await p.poll(); const r = await twice(p); return { ...r, got: got(p, 'kai', 'foo') };
});
await scene('an agent joins under a tagged name while the message fails', async p => {
  await p.go('#/a/kai'); await p.write('@foo hi'); await p.key('Enter'); p.hold(); await p.key('Enter'); await change('join foo'); p.down = true; await p.land(); p.down = false; const r = await twice(p); return { ...r, got: got(p, 'kai', 'foo') };
});
await scene('what comes back and ends in a tag opens no list', async p => { await p.go('#/a/kai'); await half(p, 'ping @nova ', 'nova'); const list = tags(p); await p.key('Enter'); return { list, got: got(p, 'nova') }; });
await scene('eight tags are the most', async p => {
  await p.go('#/a/kai'); p.run("W.agents.push(...Array.from({ length: 9 }, (_, i) => ({ ...W.agents.find(a => a.seat === 'reed'), seat: 'extra' + i })))"); const n = async k => { await p.type(Array.from({ length: k }, (_, i) => '@extra' + i).join(' ') + ' hello'); return p.shown().length; };
  return { eight: await n(8), nine: await n(9) };
});
// More of who has what came back: two messages, two pages, an Undo and a landing that comes late.
const onAgents = async p => { await p.go('#/agents'); await p.click(p.line(/^kai/)); await p.key('w'); }, not = (p, seat) => d => d.op === 'send' && p.rows.get(d.id).seats[0] === seat;
await scene('words with tags that came back into the box on Agents do not go to its agent, also when more is typed', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed go'); p.hold(); p.down = not(p, 'reed'); await p.key('Enter'); await onAgents(p); await p.write('als'); await p.land(); p.down = null; await p.write('o'); await p.key('Enter'); await p.key('Enter');
  const first = [p.toast(), p.sends]; await p.go('#/a/kai'); return { first, box: p.box().value, over: over(p), got: got(p, 'kai', 'nova', 'reed') };
});
await scene('a message that all have by now can be sent once more', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed status', 'reed'); await p.type('@nova @reed status now'); await late(p, 'reed'); await p.key('Enter'); await p.key('Enter'); await p.poll(); await p.type('@nova @reed status'); const was = over(p); await p.key('Enter'); const first = [p.toast(), p.sends, over(p)]; await p.key('Enter'); await p.poll(); return { was, first, got: got(p, 'nova', 'reed') };
});
await scene('two messages that went in part are both known', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed one', 'reed'); await p.type(''); await half(p, '@claude @reed two', 'reed'); await p.type(''); await p.type('@nova @reed one'); const says = over(p); await p.key('Enter'); await p.type('@claude @reed two'); const then = over(p); await p.key('Enter'); await p.poll(); return { says, then, got: got(p, 'nova', 'claude', 'reed') };
});
await scene('cut, pasted with more, and the rest lands late', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.type(''); await p.type('@nova @reed go now'); await late(p, 'reed'); return twice(p);
});
await scene('Undo while the rest is on its way', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed go'); let open, cur; const gate = new Promise(r => { open = r; }), check = p.check, no = not(p, 'reed'); p.check = d => { cur = d; check(d); }; Object.defineProperty(p, 'slow', { get: () => cur && no(cur) ? gate : null, configurable: true }); p.down = no;
  await p.key('Enter'); await p.go('#/activity'); await p.poll(); await p.click(p.line(/@nova @reed go/)); await p.key('u'); const toast = p.toast(); open(); await p.does('land', () => { }); p.down = null; await p.go('#/a/kai'); const says = over(p); await p.key('Enter'); await p.key('Enter'); await p.poll(); return { toast, says, got: got(p, 'nova', 'reed') };
});
await scene('Undo of an older message with the same words', async p => {
  await p.go('#/a/kai'); await p.write('@nova @reed go'); await p.key('Enter'); await p.poll(); await half(p, '@nova @reed go', 'reed'); await p.poll(); await p.go('#/a/nova'); await p.click(p.doc.getElementById('main').querySelectorAll('div.line').find(e => /@nova @reed go/.test(e.textContent))); await p.key('u'); const left = got(p, 'nova'); await p.go('#/a/kai'); return { toast: p.toast(), left, says: over(p) };
});
await scene('what the box on Agents did not say is still said on the agent’s page', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await onAgents(p); await p.write('!'); await p.key('Enter'); const there = p.toast(); await p.go('#/a/kai'); await p.key('Enter'); return { there, draft: p.toast(), ...await twice(p) };
});
await scene('two sends are unconfirmed, and the older one lands', async p => {
  await p.go('#/a/kai'); await half(p, '@nova go', 'nova'); const c = p.run("flying.find(x => x.to === 'nova')"); await p.type(''); await p.type('Hi kai.'); await p.key('Enter'); await p.go('#/a/claude'); await half(p, 'Hi.', 'claude'); await late(p, 'nova', c); const toast = p.toast(); await p.go('#/a/kai'); if (p.doc.activeElement !== p.box()) await p.key('w'); await p.type('@nova go'); const says = over(p); await p.key('Enter'); return { toast, says, first: [p.toast(), p.sends] };
});
await scene('a send from Agents lands while words come back in front of it', async p => {
  await p.go('#/a/kai'); await p.write('One.'); p.hold(); p.down = d => d.text === 'One.'; await p.key('Enter'); await onAgents(p); await p.write('Two.'); await p.key('Enter'); await p.land(); p.down = null; await p.go('#/a/kai'); return { box: p.box().value, got: got(p, 'kai') };
});
await scene('words cut on one page and pasted on another go only to who lacks them', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.type(''); await p.go('#/a/claude'); await p.type('@nova @reed go'); const says = over(p); await p.key('Enter'); await p.poll(); return { says, got: got(p, 'nova', 'reed') };
});
await scene('the same words stand in two boxes, and one of them sends the rest', async p => {
  await p.go('#/a/kai'); await half(p, '@nova @reed go', 'reed'); await p.go('#/a/claude'); await p.type('@nova @reed go'); const there = over(p); await p.key('Enter'); await p.poll(); await p.go('#/a/kai'); const box = p.box().value, back = over(p); if (p.doc.activeElement !== p.box()) await p.key('w'); await p.key('Enter'); const first = [p.toast(), p.sends]; return { there, box, back, first, got: got(p, 'nova', 'reed') };
});
await scene('the rest is sent from the box on Agents, and the words still stand on the page', async p => {
  await p.go('#/a/claude'); await half(p, '@nova @kai go', 'kai'); await onAgents(p); await p.type('@nova @kai go'); await p.key('Enter'); await p.poll(); const there = p.toast(); await p.go('#/a/claude'); const back = over(p); if (p.doc.activeElement !== p.box()) await p.key('w'); await p.key('Enter'); return { there, back, first: [p.toast(), p.sends], got: got(p, 'nova', 'kai') };
});
await scene('a tag in an answer is plain words to who asked', async p => {
  await p.go('#/a/nova'); await p.click(p.line(NOVA)); await p.type('@kai knows this'); const list = tags(p); await p.key('Enter'); return { list, sent: p.sent, got: got(p, 'kai') };
});
await scene('a second passes', async p => {
  const later = async ms => { p.run('lastTry -= ' + ms); const n = p.reads; await p.does('second', () => p.second()); return p.reads - n; };
  const still = await later(20000); await change('ask iris');
  return { still, grew: await later(20000), seen: p.run("W.needs.some(r => r.seats.includes('iris') && r.kind === 'answer')"), rests: (p.run('took = 1e6'), await later(5000)), minute: await later(61000) };
});

// What the panel says over a choice.
const heads = p => p.doc.getElementById('peek').querySelectorAll('.label, h3').map(e => e.textContent).filter(t => t !== 'What tz will write'), len = (p, re) => p.doc.getElementById('peek').querySelectorAll('button.opt').find(b => re.test(b.textContent));
// ---------- the home
const main$ = p => p.doc.getElementById('main'), whoLine = p => peek(p).querySelector('.goes')?.textContent, tile = (p, re) => main$(p).querySelectorAll('.sw').find(e => re.test(e.textContent)), FREEZE = /^Code freeze/;
const chatted = p => main$(p).querySelectorAll('ol.lines li').map(li => [li.className.split(' ').find(c => /sending|failed|sent/.test(c)) || '', ...li.querySelectorAll('.title, .state, .whom, .body').map(e => e.textContent.replace(/ · [^·]*\d:\d\d.*$/, ''))]);
const frozen = p => p.run('W.freeze.on');
const at0 = (name, f) => scene(name, f, false, '#/');
await at0('the home in one look', async p => {
  const m = main$(p), h = m.querySelector('h1 a'); return { head: [h.textContent, h.getAttribute('href')], tiles: m.querySelectorAll('.sw').map(e => e.tagName + ' ' + e.textContent), groups: m.querySelectorAll('.pl').map(e => e.textContent), wait: m.querySelectorAll('a.cell').filter(e => /wait/.test(e.className)).length, owes: m.querySelectorAll('a.owe').length <= 3,
    over: whoLine(p), focus: p.doc.activeElement === p.box(), title: p.doc.title, bar: p.doc.getElementById('barTitle').textContent, count: m.querySelectorAll('.owes .pl').map(e => e.textContent) };
});
await at0('code freeze goes on and off from its tile, and Enter alone sets nothing', async p => {
  const go = async () => { await p.click(tile(p, FREEZE)); const heads$ = heads(p), cards = p.shown(), text = button(p).textContent; await p.key('Enter'); await p.key('Enter'); await p.write(' go '); await p.key('1'); const alone = p.landed, says = p.toast(); await p.click(button(p)); return { heads: heads$, cards, text, alone, says, on: frozen(p), toast: p.toast(), tile: tile(p, FREEZE).textContent, back: whoLine(p) }; };
  return { on: await go(), off: await go() };
});
await at0('Escape leaves the freeze as it is, and the words in the box stay', async p => {
  await p.write('Hold on.'); await p.click(tile(p, FREEZE)); const cards = p.shown().length; await p.key('Escape'); return { cards, on: frozen(p), box: p.box()?.value };
});
await at0('code freeze is set in another window while its panel is open', async p => {
  await p.click(tile(p, FREEZE)); await change('freeze on'); await p.poll(); const still = p.shown().length; await p.click(button(p)); return { still, toast: p.toast(), on: frozen(p), tile: tile(p, FREEZE).textContent, over: whoLine(p) };
});
await at0('the answer to a freeze gets lost', async p => {
  await p.click(tile(p, FREEZE)); p.deaf = true; await p.click(button(p)); p.deaf = false; return { toast: p.toast(), on: frozen(p), tile: tile(p, FREEZE).textContent, send: button(p)?.textContent };
});
await at0('a seat that may not steer is told so, and has nothing to press', async p => {
  await change('nosteer'); await p.does('poll', () => p.run('refresh(true)')); const m = main$(p); return { tiles: m.querySelectorAll('.sw').map(e => e.tagName + ' ' + e.textContent), press: m.querySelector('.switches').querySelectorAll('button, a').length, sel: p.run('order().some(s => s.list === "switch")') };
});
await at0('text that stays selected holds the page only for a while', async p => {
  const n = chatted(p).length; p.select(main$(p).querySelector('h1')); await change('tell Hi.'); await p.poll(); const held = chatted(p).length - n; await p.does('second', () => p.second()); const soon = chatted(p).length - n; p.run('picked -= 20000'); await p.does('second', () => p.second()); return { held, soon, then: chatted(p).length - n };
});
await at0('the coordinator’s page of a seat that may not steer', async p => {
  await change('nosteer'); await p.does('poll', () => p.run('refresh(true)')); await p.go('#/a/coordinator/autopilot'); const part = p.doc.getElementById('autopilot'), text = part.textContent, press = part.querySelectorAll('button.opt').map(b => b.textContent); for (const k of ['1', 'Enter', '3', 'Enter', 'Escape']) await p.key(k);
  await p.click(part.querySelector('div.line') || part); await p.key('3'); await p.key('Enter'); await p.go('#/a/coordinator'); return { press, says: /can’t change it|can't change it/.test(text), at: place(p), over: whoLine(p) };
});
const drawn = e => e.childNodes.map(n => n.tagName ? n.tagName + ' ' + n.textContent : n.textContent).filter(Boolean);   // text, and the elements in it
await at0('what an agent wrote shows its formatting, and never as HTML', async p => {
  await change('tell ## Result|**Numbers** and `run/x`:|- **first**: 2**3|* second <b onclick="x">no</b>|- src/**/a.js and **/b.js|```sh|- **as is**|```|Done, **not closed'); await p.poll(); const last = q => drawn(main$(q).querySelectorAll('.theirs .body').at(-1)), home = last(p);
  await p.go('#/a/coordinator'); return { home, same: JSON.stringify(last(p)) === JSON.stringify(home) };
});
await at0('text that comes as one line is no heading, and a fence loses no words', async p => {
  const last = q => drawn(main$(q).querySelectorAll('.theirs .body').at(-1)), seen = [];
  for (const t of ['# Result|token: abc123def456 was used|It **all** passed.', 'Run|```npm run build|npm test|```', 'Run ```|make|``` then tell kai|and push|```sh|ls|```']) { await change('tell ' + t); await p.poll(); seen.push(last(p)); }
  await change('says nova # Export tests|Done: **three** files.|```sh|make test|```'); await p.poll(); await p.go('#/a/nova'); return { seen, report: last(p) };
});
await at0('Send pressed while agents are still offered says who gets it first', async p => {
  await p.write('ask @nov'); await p.click(button(p)); return { list: tags(p), says: whoLine(p), toast: p.toast() };
});
await at0('a name still being typed is not called no agent while agents are offered for it', async p => {
  await p.write('ask @nov'); const typing = [tags(p), whoLine(p)]; await p.key('Escape'); const shut = whoLine(p); await p.type('ask @novx'); const none = [tags(p), whoLine(p)]; await p.type('@zed ask @nov'); const other = whoLine(p); await p.key('Enter'); return { typing, shut, none, other, picked: whoLine(p) };
});
await at0('the notice that nothing was sent leaves when the words do go', async p => {
  const up = () => !p.doc.getElementById('toast').hidden; await p.write('@nobody hi'); await p.key('Enter'); const first = [p.toast(), up(), p.sends]; await p.key('Enter'); return { first, then: up(), left: p.box().value };
});
await at0('the Autonomous tile opens the dial', async p => { await p.go(tile(p, /^Autonomous/).getAttribute('href')); return { at: place(p), sel: p.run('sel.list') }; });
await at0('a message from the home shows at the press and settles in its place', async p => {
  const n = chatted(p).length; p.hold(); await p.write('Who has the ledger?'); await p.key('Enter'); const at = chatted(p).slice(n), box = p.box().value, on = p.doc.activeElement === p.box(); await p.land(); await p.poll(); const then = chatted(p).slice(n);
  await change('read'); await p.poll(); const seen = chatted(p).slice(n); await change('pass kai'); await p.poll(); const passed = chatted(p).slice(n); await change('settle'); await p.poll(); return { at, box, on, then, seen, passed, back: chatted(p).slice(n) };
});
await at0('tags from the home are one line, also when they land', async p => {
  const n = chatted(p).length; p.hold(); await p.write('@nova @reed sync up'); const says = whoLine(p); await p.key('Enter'); const at = chatted(p).slice(n); await p.land(); const land = chatted(p).slice(n); await p.poll(); const then = chatted(p).slice(n); await p.go('#/a/nova'); await p.go('#/');
  return { says, at, land, then, again: chatted(p).slice(n), hub: p.run("W.talk.coordinator?.filter(m => m.body.includes('sync up')).length || 0") };
});
await at0('one message to two stays one line while the clock ticks', async p => {
  p.run('{ let t = Date.now(); Date.now = () => ++t; }'); const n = chatted(p).length; await p.write('@nova @reed sync up'); await p.key('Enter'); await p.poll(); return { then: chatted(p).slice(n) };
});
await at0('one of several does not go from the home, and the rest joins its line', async p => {
  const n = chatted(p).length; let k = 0; p.down = () => ++k === 2; await p.write('@nova @reed go'); await p.key('Enter'); const at = chatted(p).slice(n), says = whoLine(p); p.down = null; for (let i = 0; i < 3 && p.box().value; i++) await p.key('Enter'); await p.poll(); return { at, says, then: chatted(p).slice(n), box: p.box().value };
});
await at0('Undo on the home takes back the message of its own line', async p => {
  const n = chatted(p).length; for (const t of ['One.', 'Two.']) { await p.write(t); await p.key('Enter'); } await p.poll(); const li = main$(p).querySelectorAll('ol.lines li').find(e => /One\./.test(e.textContent)); await p.click(li.querySelectorAll('button').find(b => b.textContent === 'Undo')); await p.poll(); return { toast: p.toast(), left: chatted(p).slice(n).map(l => l[1]) };
});
await at0('with no coordinator the home sends only to a tag', async p => {
  await change('shut coordinator'); await p.poll(); const says = whoLine(p); await p.write('Hello.'); await p.key('Enter'); const first = [p.toast(), p.landed, p.box().value]; await p.type('@reed Hello.'); const tag = whoLine(p); await p.key('Enter'); await p.poll(); return { says, first, tag, sent: p.sent, line: chatted(p).at(-1) };
});
await at0('a message from the home starts a coordinator that a driver starts, with a tag and without', async p => {
  await change('shut coordinator'); await change('driver'); await p.poll(); const says = whoLine(p); await p.write('Who has the ledger?'); await p.key('Enter'); await p.poll(); const line = chatted(p).at(-1); await p.type('@coordinator and now?'); const tag = whoLine(p); await p.key('Enter'); await p.poll(); return { says, line, tag, sent: p.sent, asks: p.run("W.talk.coordinator.filter(m => m.mine).slice(-2).map(m => m.ask)") };
});
await at0('a note does not turn into a question that starts the coordinator', async p => {
  await p.write('Just a note.'); const says = whoLine(p); await change('shut coordinator'); await change('driver'); await p.key('Enter'); await p.poll(); const first = p.landed, box = p.box().value, now = whoLine(p); await p.key('Enter'); await p.poll(); return { says, first, box, now, sent: p.sent, ask: p.run("W.talk.coordinator.filter(m => m.mine).at(-1).ask") };
});
await at0('a message to two says which of them it starts', async p => {
  await change('shut coordinator'); await change('driver'); await p.poll(); await p.write('@coordinator @reed look'); return { says: whoLine(p) };
});
await at0('the relay behind tz watch is a program, and a message to it is not sent', async p => {
  await change('join watch'); await p.poll(); await p.write('@watch who are you'); const says = whoLine(p); await p.key('Enter'); const toast = p.toast(); await p.go('#/a/watch'); await p.write('hello'); const own = over(p); await p.key('Enter'); return { says, toast, own };
});
await at0('the coordinator comes back while the home waits with words in its box', async p => {
  await change('shut coordinator'); await p.poll(); await p.write('Hello.'); await change('join coordinator'); await p.poll(); const says = whoLine(p); await p.key('Enter'); const first = [p.toast(), p.landed]; await p.key('Enter'); return { says, first, sent: p.sent };
});
await at0('an answer to the coordinator shows under its question, and does not wait for one', async p => {
  const n = chatted(p).length; await change('ask coordinator'); await p.poll(); const asked = chatted(p).slice(n); await p.go('#/needs'); await answer(p, RENAME, 'Yes, rename it.'); await p.key('Enter'); await p.poll(); await p.go('#/'); const then = chatted(p).slice(n); await change('read'); await p.poll(); return { asked, then, seen: chatted(p).slice(n) };
});
await at0('a question of the coordinator is answered from the home', async p => {
  const n = chatted(p).length, find = () => main$(p).querySelectorAll('ol.lines button').filter(b => b.textContent === 'Answer'); await change('ask coordinator'); await p.poll(); await p.write('Half a thought'); const label = find()[0].getAttribute('aria-label'); await p.click(find()[0]); const on = [label, p.doc.activeElement === p.box(), p.box().value, heads(p)]; await p.write('Yes, rename it.'); await p.key('Enter'); await p.poll();
  const then = chatted(p).slice(n), left = find().length, box = p.box().value; await change('read'); await change('pass kai'); await p.poll(); return { on, then, left, box, passed: chatted(p).slice(n).at(-1), open: p.run("W.needs.filter(r => r.kind === 'answer' && r.seats.includes('coordinator')).length") };
});
await at0('what the coordinator writes unasked shows on the home', async p => { const n = chatted(p).length; await change('tell The build is broken on main.'); await p.poll(); return { line: chatted(p).slice(n) }; });
await at0('two windows of one browser both keep what went out from the home', async p => {
  disk = {}; const n = chatted(p).length, q = await open(false, '#/'); await p.write('@nova first'); await p.key('Enter'); await p.poll(); await q.poll(); await q.write('@reed second'); await q.key('Enter'); await q.poll(); const r = await open(false, '#/'), later = chatted(r).slice(n).map(l => l[1]); disk = null; return { later };
});
await at0('a read leaves the home where it is, and follows the end only for who went there', async p => {
  const at = async (tall, y) => { p.doc.documentElement.scrollHeight = tall; p.run(`scrollTo(0, ${y})`); await change('tell Step.'); await p.poll(); return p.run('scrollY'); }; return { fits: await at(800, 0), nearly: await at(860, 0), bit: await at(900, 10), end: await at(1500, 700), up: await at(1500, 200) };
});
await at0('a long answer folds on the home and opens in place', async p => {
  await p.write('Report?'); await p.key('Enter'); await p.poll(); await change('settle'); await p.poll(); p.run("{ const m = W.talk.coordinator.at(-1); m.body = 'Long words. '.repeat(40); render(); }"); const body = () => main$(p).querySelectorAll('.body').at(-1).className, was = body(); await p.click(main$(p).querySelectorAll('button').find(b => /Show all of it/.test(b.textContent))); return { was, now: body() };
});
await at0('old links and the arrow keys find their pages', async p => {
  const out = {}; for (const h of ['#/', '', '#/now', '#/needs', '#/activity', '#/agents', '#/projects', '#/a/kai', '#/%', '#/nonsense']) { await p.go(h); out[h] = p.run('route.view'); }
  await p.go('#/'); main$(p).focus(); const turns = []; for (let i = 0; i < 4; i++) { await p.key('ArrowRight'); main$(p).focus(); turns.push(p.run('route.view')); } await p.key('ArrowLeft'); return { out, turns, left: p.run('route.view') };
});
await at0('the home of an empty fleet', async p => {
  p.run("W = { ...W, needs: [], agents: [], talk: {}, tracker: [], start: { repo: 'shop', tools: [] } }; go('#/')"); const h = main$(p).querySelector('h1').textContent; for (const k of ['j', 'Enter', 'w', 'u', '1', 'Escape', 'ArrowRight']) await p.key(k);
  p.run("W = { ...W, needs: [], agents: [], talk: {}, tracker: [], start: null, coordinator: null, owes: { total: 0, top: [] } }; go('#/')"); return { h, joined: main$(p).querySelector('h1').textContent, groups: main$(p).querySelectorAll('.pl').map(e => e.textContent), over: whoLine(p) };
});
await scene('before the first agent', async p => {
  p.run("W = { ...W, needs: [], agents: [], start: { repo: 'shop', tools: [{ name: 'claude', label: 'Claude Code', command: 'cd /w/shop && claude' }, { name: 'cursor', label: 'Cursor', command: '' }] } }; render()");
  const main = p.doc.getElementById('main'); await p.key('j'); await p.key('Enter');
  return { says: main.querySelector('h1').textContent, copy: main.querySelectorAll('button').length, panel: !p.doc.getElementById('peek').hidden };
});

const AUTO = '#/a/coordinator/autopilot', level = p => p.run('W.dial.level'), opt = (p, re) => p.doc.getElementById('main').querySelectorAll('button').find(b => re.test(b.textContent)), who1 = p => p.shown().map(c => c[0].replace(/(undo-auto-\w+-\d+)-\d+$/, '$1-#'));
const undoable = p => p.run('W.away.filter(a => a.row).map(a => a.seat)'), autoLine = (p, re) => p.doc.getElementById('main').querySelectorAll('div.line').find(e => e.s?.list === 'auto' && re.test(e.textContent)), undoIt = async (p, re) => { const l = autoLine(p, re); await p.click(l); await p.key('1'); };
// The dial's buttons as they read: key, name, and "now" on the one that is set.
const dial = p => p.doc.getElementById('autopilot').querySelector('.dial').querySelectorAll('button.opt').map(b => b.textContent);
await scene('autopilot is set from the coordinator’s page, and the panel shows what it files', async p => {
  await p.go(AUTO); const at = [place(p), p.doc.activeElement !== p.box(), kind(p)], was = p.line(/^Off/) ? 'Off' : ''; await p.key('3'); const cards = p.shown(), text = button(p).textContent, head = heads(p);
  await p.key('Enter'); await p.write(' go '); const first = p.landed, on = p.doc.activeElement.id; button(p).focus(); await p.key('Enter'); const toast = p.toast(), now = !!p.line(/^On until/), side = (await p.go('#/'), /^AutonomousOn until/.test(p.doc.getElementById('main').querySelector('a.sw').textContent));
  const has = p.run('W.dial.row.options.map(o => o.label)'); await p.go('#/needs'); return { at, was, cards, button: text, head, first, on, toast, now, side, note: /Autopilot is on until/.test(p.doc.getElementById('main').textContent), has };
});
await scene('the three levels keep their places and keys, and how long comes after', async p => {
  await p.go(AUTO); const off = dial(p); await p.key('1'); const same = [p.toast(), kind(p), p.run('held.o?.rule ? 1 : 0')]; await p.key('3'); const long = len(p, /./) && p.doc.getElementById('peek').querySelectorAll('button.opt').map(b => b.textContent);
  await p.key('1'); const digit = p.run('held.o?.id || ""'); await p.click(len(p, /^12 hours/)); const cards = p.shown(), head = heads(p); await p.click(button(p)); const on = dial(p), keys = p.doc.activeElement === p.box();
  await p.click(p.line(/^On until/)); await p.key('2'); const two = p.shown(); await p.key('1'); const one = p.shown(); await p.key('3'); await p.click(len(p, /^No end/)); await p.click(button(p)); await p.click(p.line(/^On/)); await p.key('3'); const now = p.doc.getElementById('peek').querySelectorAll('button.opt').map(b => b.textContent);
  await p.click(len(p, /^No end/)); return { off, same, long, digit, cards, head, on, keys, two, one, now, toast: p.toast(), level: level(p) };
});
await scene('the dial is set elsewhere to the open pick, and a digit past three picks nothing', async p => {
  await p.go(AUTO); await p.key('4'); await p.key('5'); const none = p.run('held?.o?.rule ? held.o.id : ""');
  await p.key('2'); const pick = p.run('held.o.id'); await change('dial review'); await p.click(button(p)); const toast = p.toast(), open = p.run('held?.o?.rule ? 1 : 0');
  return { none, pick, toast, open, now: dial(p) };
});
await scene('autopilot is turned off from Needs you', async p => {
  await change('dial autopilot'); await p.poll(); await p.click(opt(p, /^Turn it off/)); const cards = p.shown(), head = heads(p); await p.key('Enter');
  return { cards, head, toast: p.toast(), level: level(p), note: /Autopilot is on/.test(p.doc.getElementById('main').textContent) };
});
await scene('a sentence typed on the Autopilot line sets nothing', async p => { for (const [a, b] of [['at 4 ask nova for the 3 numbers', ''], ['fix 2', 'and run it'], ['do 3', 'thx']]) { await p.go('#/needs'); await p.go(AUTO); await p.write(a); await p.key('Enter'); await p.write(b); await p.key('Enter'); } return { level: level(p) }; });
await scene('Enter does not set Review either', async p => { await p.go(AUTO); await p.key('2'); const shows = p.shown().map(c => c[0]); await p.press(); await p.key('Enter'); return { shows, level: level(p) }; });
await scene('a digit and Enter on Needs you set nothing either', async p => { await change('dial autopilot'); await p.poll(); await p.click(opt(p, /^Turn it off/)); await p.key('Enter'); await p.key('4'); await p.key('Enter'); await p.key('Enter'); return { level: level(p) }; });
await scene('the coordinator’s page opens while an undo is on its way', async p => { await p.go('#/a/kai'); await tell(p, 'One.'); await p.key('Escape'); p.hold(); await p.click(undoBtns(p).at(-1)); await p.go('#/a/coordinator'); const drawn = dial(p).length; await p.land(); return { drawn, left: p.run('W.tracker').length }; });
await scene('the setting changes while a choice is open', async p => {
  await p.go(AUTO); await p.key('3'); await change('dial review'); await p.poll(); await p.click(button(p)); return { note: p.note(), level: level(p) };
});
await scene('an answer given without you is undone', async p => {
  await p.go(AUTO); await p.key('w'); await p.write('Half a thought'); await undoIt(p, /Rebuild it/); const cards = who1(p), says = p.shown()[0][1].replace(/number \d+/, 'number #'); await p.press();
  return { cards, says, toast: p.toast(), left: undoable(p), words: p.box().value };
});
await scene('the second undo in a row turns autopilot off', async p => {
  await change('dial autopilot'); await change('auto nova'); await change('auto claude'); await p.go(AUTO); await p.poll(); await undoIt(p, /nova asked/); const one = who1(p); await p.press(); const still = level(p);
  await undoIt(p, /claude asked: Name/); const two = who1(p), was = p.sends; await p.key('Enter'); const once = p.sends - was; await p.press(); return { one, still, two, once, toast: p.toast(), level: level(p) };
});
await scene('an undo whose agent has closed goes to the coordinator', async p => { await change('shut reed'); await p.go(AUTO); await p.poll(); await undoIt(p, /Rebuild it/); const cards = who1(p); await p.press(); return { cards, toast: p.toast() }; });
await scene('an undo fails, and the press again lands once', async p => {
  await p.go(AUTO); await undoIt(p, /Rebuild it/); p.down = true; await p.press(); p.down = false; const note = p.note(); await p.press(); await p.press(); return { note, toast: p.toast(), left: undoable(p) };
});
await scene('autopilot on a small window', async p => {
  await p.go(AUTO); await p.click(opt(p, /Autopilot$/)); await p.click(len(p, /^No end/)); const ends = p.run('held.o.id'); await p.click(button(p)); const on = level(p); await p.go('#/needs'); await p.click(opt(p, /^Turn it off/)); const sheet = p.doc.body.classList.contains('sheet'); await p.click(button(p));
  return { on, ends, sheet, off: level(p), after: p.doc.body.classList.contains('sheet') };
}, true);

// ---------- an answer waits five seconds, and Undo in that time sends nothing
const airs = p => p.run('flying').map(c => c.state + ' ' + c.who + ': ' + c.text), going5 = p => p.doc.getElementById('main').querySelectorAll('li.fly').map(e => e.className.slice(4) + ' ' + e.querySelector('.title').textContent + ' | ' + e.querySelector('.pips').textContent);
await scene('an answer waits five seconds, and U in that time puts it back', async p => {
  p.still = true; const n = p.run('decisions().length'); await answer(p, NOVA, 'Keep both.'); await p.key('Enter');
  const toast = p.toast(), line = going5(p), left = n - p.run('decisions().length'), sent = p.sends; await p.key('u');
  const back = [p.toast(), p.box()?.value, p.doc.activeElement === p.box(), n - p.run('decisions().length'), p.clock.length]; await p.key('Enter'); await p.pass(); return { toast, line, left, sent, back, last: p.toast(), hid: going5(p).length };
});
await scene('Undo on the notice takes back a Yes, which has no words', async p => {
  p.still = true; await change('wants release'); await p.poll(); await p.click(p.line(/Publish 2\.7/)); await p.key('y'); await p.press(); const toast = p.toast();
  await p.click(p.doc.getElementById('toast').querySelector('button')); return { toast, now: p.toast(), title: peek(p).querySelector('.card p')?.textContent, waits: p.clock.length, row: !!p.line(/Publish 2\.7/) };
});
await scene('two answers wait side by side, and U takes back the last one only', async p => {
  p.still = true; await asked(p, 'reed'); await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); await answer(p, RENAME, 'Later.'); await p.key('Enter'); const both = airs(p); await p.key('u'); const one = airs(p); await p.key('Escape'); await p.pass(); return { both, one, sent: p.sent, left: Object.values(p.run('drafts')).filter(Boolean) };
});
await scene('U while another answer is being written leaves that one in the panel', async p => {
  p.still = true; await asked(p, 'reed'); await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); await answer(p, RENAME, 'Lat'); await p.click(p.doc.getElementById('main').querySelector('li.fly').querySelector('button')); const box = p.box()?.value, toast = p.toast(); await p.key('Escape'); await answer(p, NOVA); return { box, toast, text: p.box().value };
});
await scene('a message to the same agent goes after the answer that waits', async p => {
  p.still = true; await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); await p.go('#/a/nova'); const line = going5(p); await p.key('w'); await p.type('And hurry.'); await p.key('Enter');
  return { line, waits: p.clock.length, order: p.run('W').talk.nova.filter(m => m.mine).map(m => m.body).slice(-2).map(t => t.replace(/^.*: /, '')) };
});
await scene('Undo on an agent’s page brings the box back to the question', async p => {
  p.still = true; await p.go('#/a/nova'); const n = p.run('waitingOn("nova").length'); await p.click(p.line(NOVA)); await p.type('Keep both.'); await p.key('Enter'); const line = going5(p), left = n - p.run('waitingOn("nova").length');
  await p.click(p.doc.getElementById('main').querySelector('li.fly').querySelector('button')); return { line, left, about: about(p), text: p.box().value, waits: p.clock.length };
});
await scene('a closed tab sends the answers that wait, at once', async p => {
  p.still = true; await asked(p, 'reed'); await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); await answer(p, RENAME, 'Later.'); await p.key('Enter'); await p.does('leave', () => p.win.fire('pagehide')); return { waits: p.clock.length, state: p.run('flying').filter(c => c.state === 'waiting').length };
});
await scene('the question is withdrawn while its answer waits, and Undo keeps the words', async p => {
  p.still = true; await asked(p, 'reed'); await answer(p, RENAME, 'Later.'); await p.key('Enter'); await change('withdraw reed'); await p.poll(); await p.key('u'); const note = p.note(), text = p.box()?.value; await p.key('Enter'); return { note, text };
});
await scene('an answer that waited does not go, and is back under its question', async p => {
  p.still = true; await answer(p, NOVA, 'Keep both.'); await p.key('Enter'); p.down = true; await p.does('land', () => { }); await p.pass(); p.down = false; const note = p.note(), text = p.box()?.value; await p.press(); await p.press(); await p.pass(); return { note, text, last: p.toast(), open: !!p.run('held') };
});
// ---------- the sidebar: every agent once, by who must act
const shelves = p => p.run('laid').map(x => x.shelf + ' ' + x.seat), rail = p => p.doc.getElementById('nav'), seatIn = (p, seat) => rail(p).querySelector('[data-fid="side' + seat + '"]');
await scene('the sidebar has who waits on you first, and Done as a count', async p => {
  await change('kai'); await p.poll(); const all = shelves(p), labels = rail(p).querySelectorAll('.label').map(e => e.textContent), folded = !seatIn(p, 'kai'); await p.click(rail(p).querySelector('button.label')); const open = !!seatIn(p, 'kai');
  await change('ask kai'); await p.poll(); return { all, labels, folded, open, back: shelves(p).filter(x => /kai/.test(x)) };
});
await scene('a card opens its agent with the box on that question', async p => {
  await asked(p, 'reed'); await p.click(seatIn(p, 'reed')); const at = place(p), box = about(p); await p.type('Later.'); await p.key('Enter'); return { at, box, card: /ask/.test(seatIn(p, 'reed')?.className) };
});
await scene('the list stays as it is while the pointer is in it', async p => {
  const was = shelves(p); rail(p).fire('pointerenter'); await asked(p, 'kai', 'coordinator'); const held = JSON.stringify(shelves(p)) === JSON.stringify(was), turned = ['kai', 'coordinator'].map(s => seatIn(p, s).className + ' | ' + seatIn(p, s).querySelector('.grow small')?.textContent); rail(p).fire('pointerleave');
  return { held, turned, then: shelves(p).slice(0, 4) };
});
await scene('a press in the list is not lost when the page draws again', async p => {
  const e = seatIn(p, 'nova'); rail(p).fire('pointerdown'); await change('any 1'); await p.poll(); return { same: seatIn(p, 'nova') === e };
});
await scene('a note that may need you is said in the sidebar', async p => {
  p.run('ui.open.unclear = false'); const e = rail(p).querySelector('a.notes'); await p.click(e); return { more: e.textContent, opens: p.run('ui.open.unclear') };
});
await scene('home says what it knows and no more', async p => {
  const head = () => p.doc.getElementById('status'), at = async f => { p.run('W.needs = W.needs.filter(r => ' + f + '); ui.open.unclear = false; render()'); return head().textContent; };
  await p.go('#/'); const some = await at('true'), notes = await at('r.unclear'); await p.click(head().querySelector('a')); const opens = p.run('ui.open.unclear');
  await p.go('#/needs'); const list = await at('r.unclear'), none = await at('false'), more = p.doc.getElementById('main').querySelector('[data-fid="latest"]')?.textContent; await p.go('#/');
  return { some, notes, opens, list, none, more, home: await at('false') };
});
for (const small of [false, true]) for (const seed of seeds) await scene('random keys, seed ' + seed + (small ? ', small window' : ''), async p => {
  let x = Number(seed) * 2654435761 >>> 0, slow = 0, off = 0;
  const r = n => { x ^= x << 13; x ^= x >>> 17; x ^= x << 5; x >>>= 0; return x % n; }, any = a => a[r(a.length)];
  for (let i = 0; i < 400; i++) {
    if (slow && !--slow) { p[any(['down', 'deaf', 'dark', '', '', ''])] = true; await p.land(); if (p.dark) { p.cut = false; await p.poll(); } p.down = p.deaf = p.dark = false; } else if (!slow && !r(12)) { slow = 2 + r(6); p.hold(); }
    if (off && !--off) { p.cut = false; await p.poll(); } else if (!off && !r(40)) { off = 1 + r(4); p.cut = true; }
    if (p.run('drawer.open || !BOARD.includes(route.view)')) { p.run('if (drawer.open) drawer.close()'); await p.go('#/needs'); }
    if (!r(5)) p.still = !p.still; else if (!r(6)) await p.does('pass', () => p.pass());
    const all = [...p.doc.getElementById('main').querySelectorAll('div.line, button.opt, li.fly button'), ...peek(p).querySelectorAll('button'), p.doc.getElementById('veil')].filter(e => !e.disabled && !e.shut && (small || e.className !== 'x')), n = r(24);
    if (small && peek(p).hidden === (p.run('!!(here() || held?.row || shown && sel)'))) p.wrong.push({ after: p.last, sheet: !peek(p).hidden });
    if (slow && p.box() && !r(3)) await p.click(p.box());   // back into an answer that is going out
    if (p.box() && p.doc.activeElement === p.box() && r(3)) await p.type(i % 7 === 3 ? '@nova @reed note ' + i : i % 7 === 5 ? '@nobody says ' + i : i % 11 === 4 ? 'see ' + i + ' @no' : 'Answer ' + i);   // some with tags: two agents, a name of nobody, and one half typed with the list open
    else if (n < 11) await p.key(any(['/', 'w', 'a', 'j', 'j', 'k', '1', '2', 'y', 'Enter', 'Enter', 'Enter', 's', 'h', 'Escape', 'u', 'ArrowRight', ' ']), r(8) ? {} : { repeat: true });
    else if (n < 13 && all.length) any(all).focus();
    else if (n < 15 && all.length) { if (r(4)) await p.click(any(all)); else await p.does('click, no focus', () => any(all).click()); }
    else if (n === 15) p.select(any(p.doc.getElementById('main').querySelectorAll('div')) || null);
    else if (n === 16) p.select(p.doc.getElementById('peek').querySelector('h3'));
    else if (n === 17) { if (r(2)) await p.poll(); else await p.go(any(['#/', '#/', '#/a/nova', '#/a/claude', '#/a/kai', '#/a/iris', '#/a/coordinator/autopilot', '#/a/coordinator', '#/'])); }
    else if (n === 18) { await change('any ' + r(1000)); if (r(2)) await p.poll(); }
    else if (n === 19) { await p.key(any(['1', '2', 's', 'y'])); await p.key('Enter'); }
    else if (n === 20) { await change(any(['reset', 'hand over', 'kai'])); await p.poll(); }
    else if (button(p)) await p.click(button(p));
    else if (p.box()) await p.click(p.box());
  }
  p.cut = false; p.still = false; if (slow) await p.land(); else await p.does('pass', () => { });
}, small);
process.stdout.write('done ' + JSON.stringify(say) + '\n', () => process.exit(0));   // a long line is not out yet when write returns
