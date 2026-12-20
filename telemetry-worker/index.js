// Receives tz CLI usage counts and writes them to Workers Analytics Engine.
// POST /v1/daily: the daily rollup tz sends from 2.5 on (src/tz/telemetry.py `payload`), into dataset tz_daily.
// POST /v1/events: the opt-in per-hour counts of tz 2.4 and before, into dataset tz_cli_events.
// Keeps only events of the exact shape tz sends. Drops anything else. Never reads or stores the IP; a daily
// point keeps the two-letter country Cloudflare gives the request.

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

const DAILY = ["id", "day", "tz_version", "python", "os", "arch", "ci", "harness", "harnesses", "calls", "verbs", "agents", "fleets", "wake", "mcp"];
const HARNESSES = ["claude-code", "codex", "pi", "cursor", "none"];
const ARCHES = ["arm64", "aarch64", "x86_64", "amd64", "i686", "armv7l", "other"];
const BUCKETS = ["0", "1", "2-3", "4-9", "10+"];
const DAY = /^\d{4}-\d{2}-\d{2}$/;
const TZV = /^[0-9A-Za-z.+-]{1,32}$/;
const PY = /^\d\.\d{1,2}$/;
const MAX_VERBS = 128;
const MAX_CALLS = 10000000;

// One finished day from one install, or null. Same fields and shapes as tz's `payload`, nothing more.
export function cleanDaily(ev, nowS) {
  if (!ev || typeof ev !== "object" || Array.isArray(ev)) return null;
  const keys = Object.keys(ev);
  if (keys.length !== DAILY.length || !DAILY.every((f) => keys.includes(f))) return null;
  const d = ev;
  if (typeof d.id !== "string" || !ID.test(d.id)) return null;
  if (typeof d.day !== "string" || !DAY.test(d.day)) return null;
  const dayS = Date.parse(d.day + "T00:00:00Z") / 1000;
  if (!Number.isFinite(dayS) || dayS < nowS - 30 * 86400 || dayS > nowS + 86400) return null;
  if (typeof d.tz_version !== "string" || !TZV.test(d.tz_version)) return null;
  if (typeof d.python !== "string" || !PY.test(d.python)) return null;
  if (!["darwin", "linux", "other"].includes(d.os) || !ARCHES.includes(d.arch)) return null;
  if (![d.ci, d.wake, d.mcp].every((b) => typeof b === "boolean")) return null;
  if (!HARNESSES.includes(d.harness) || !BUCKETS.includes(d.agents) || !BUCKETS.includes(d.fleets)) return null;
  const hs = d.harnesses;
  if (!Array.isArray(hs) || hs.length > HARNESSES.length || !hs.every((h, i) => HARNESSES.includes(h) && (i === 0 || hs[i - 1] < h))) return null;
  const vs = d.verbs;
  if (!vs || typeof vs !== "object" || Array.isArray(vs)) return null;
  const verbs = Object.entries(vs);
  if (verbs.length > MAX_VERBS || !verbs.every(([k, n]) => CMD.test(k) && int(n, 1, MAX_CALLS))) return null;
  if (!int(d.calls, 0, MAX_CALLS) || d.calls !== verbs.reduce((a, [, n]) => a + n, 0)) return null;
  return { ...d, harnesses: [...hs], verbs: Object.fromEntries(verbs) };
}

// Cloudflare's two-letter country for the request, or "XX". The IP itself is never read.
export function country(request) {
  const c = request && request.cf && request.cf.country;
  return typeof c === "string" && /^[A-Z0-9]{2}$/.test(c) ? c : "XX";
}

// One data point for the day, then one per verb, all indexed by the install ID.
export function dailyPoints(d, where = "XX") {
  const day = {
    indexes: [d.id],
    blobs: ["day", d.day, d.tz_version, d.python, d.os, d.arch, d.harness, d.harnesses.join(","), d.agents, d.fleets, where],
    doubles: [d.calls, +d.ci, +d.wake, +d.mcp],
  };
  const verbs = Object.entries(d.verbs).map(([verb, n]) => ({
    indexes: [d.id],
    blobs: ["verb", d.day, d.tz_version, verb, d.harness, d.os, where],
    doubles: [n, +d.ci],
  }));
  return [day, ...verbs];
}

async function readJson(request) {
  if (Number(request.headers.get("content-length") || 0) > MAX_BODY) return { status: 413 };
  const text = await request.text();
  if (text.length > MAX_BODY) return { status: 413 };
  try {
    return { body: JSON.parse(text) };
  } catch {
    return { status: 400 };
  }
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    if (url.pathname !== "/v1/events" && url.pathname !== "/v1/daily") return new Response(null, { status: 404 });
    if (request.method !== "POST") return new Response(null, { status: 405 });
    const { status, body } = await readJson(request);
    if (status) return new Response(null, { status });
    const nowS = Math.floor(Date.now() / 1000);
    if (url.pathname === "/v1/daily") {
      const d = cleanDaily(body, nowS);
      if (!d) return new Response(null, { status: 422 });
      for (const point of dailyPoints(d, country(request))) env.DAILY.writeDataPoint(point);
      return new Response(null, { status: 204 });
    }
    const rows = body && Array.isArray(body.events) ? body.events.slice(0, MAX_ROWS) : [];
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
