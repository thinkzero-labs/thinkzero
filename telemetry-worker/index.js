// Receives opt-in tz CLI usage counts and writes them to Workers Analytics Engine.
// Keeps only events of the exact shape tz sends. Drops anything else. Never reads or stores the IP.

const FIELDS = ["v", "cmd", "exit", "err", "id", "hour", "n"];
const MAX_BODY = 64 * 1024;
const MAX_ROWS = 200;
const VERSION = /^\d{1,3}\.\d{1,3}\.\d{1,3}[a-z0-9.+-]{0,16}$/;
const CMD = /^[a-z][a-z-]{0,23}$/;
const ERR = /^([A-Za-z_][A-Za-z0-9_]{0,63})?$/;
const ID = /^[0-9a-f]{32}$/;

function int(x, lo, hi) {
  return Number.isInteger(x) && x >= lo && x <= hi;
}

export function clean(ev, nowS) {
  if (!ev || typeof ev !== "object" || Array.isArray(ev)) return null;
  const keys = Object.keys(ev);
  if (keys.length !== FIELDS.length || !FIELDS.every((f) => keys.includes(f))) return null;
  const { v, cmd, exit, err, id, hour, n } = ev;
  if (typeof v !== "string" || !VERSION.test(v)) return null;
  if (typeof cmd !== "string" || !CMD.test(cmd)) return null;
  if (typeof err !== "string" || !ERR.test(err)) return null;
  if (typeof id !== "string" || !ID.test(id)) return null;
  if (!int(exit, 0, 255) || !int(n, 1, 100000)) return null;
  if (!int(hour, nowS - 30 * 86400, nowS + 3600) || hour % 3600 !== 0) return null;
  return { v, cmd, exit, err, id, hour, n };
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/v1/events") return new Response(null, { status: 404 });
    if (request.method !== "POST") return new Response(null, { status: 405 });
    if (Number(request.headers.get("content-length") || 0) > MAX_BODY) return new Response(null, { status: 413 });
    const text = await request.text();
    if (text.length > MAX_BODY) return new Response(null, { status: 413 });
    let body;
    try {
      body = JSON.parse(text);
    } catch {
      return new Response(null, { status: 400 });
    }
    const rows = body && Array.isArray(body.events) ? body.events.slice(0, MAX_ROWS) : [];
    const nowS = Math.floor(Date.now() / 1000);
    for (const raw of rows) {
      const ev = clean(raw, nowS);
      if (!ev) continue;
      env.EVENTS.writeDataPoint({
        indexes: [ev.id],
        blobs: [ev.v, ev.cmd, ev.err],
        doubles: [ev.exit, ev.hour, ev.n],
      });
    }
    return new Response(null, { status: 204 });
  },
};
