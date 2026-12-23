import { createHash } from "node:crypto";
import { execFile, execFileSync, spawn } from "node:child_process";
import fs from "node:fs";
import path from "node:path";

const WRITE_TOOLS = new Set(["edit", "write", "edit_file", "write_file", "multiedit", "str_replace"]);
const READ_TOOLS = new Set(["read", "read_file", "view"]);
const PATH_KEYS = ["file_path", "path", "filePath", "target_file", "filename"];
const READ_SCOPE = "read:"; // read interest in a.py is a lease on the scope `read:a.py`, never on a.py itself

function findExecutable(name, env = process.env) {
  if (!name) return null;
  if (name.includes(path.sep) || name.includes("/")) {
    try {
      fs.accessSync(name, fs.constants.X_OK);
      return name;
    } catch {
      return null;
    }
  }
  const dirs = (env.PATH || "").split(path.delimiter).filter(Boolean);
  for (const dir of dirs) {
    const candidate = path.join(dir, name);
    try {
      fs.accessSync(candidate, fs.constants.X_OK);
      return candidate;
    } catch {
      // continue searching PATH
    }
  }
  return null;
}

/**
 * Resolve the `tz` command in priority order:
 *   1. explicit `opts.command` (+ optional `opts.args`)
 *   2. `opts.bin` or `TZ_BIN`
 *   3. `tz` or `thinkzero` on PATH
 *   4. `python3.12 -m tz` or `python3 -m tz`, only when that Python is 3.12 or newer
 *
 * macOS ships Python 3.9 as `python3`. When no usable Python is found, the result carries
 * `problem`: one line that names the version found and the fix.
 */
export function resolveTzCommand(opts = {}, env = process.env) {
  if (opts.command) {
    return { command: String(opts.command), baseArgs: Array.isArray(opts.args) ? opts.args.map(String) : [] };
  }
  const explicitBin = opts.bin || env.TZ_BIN;
  if (explicitBin) {
    return { command: String(explicitBin), baseArgs: [] };
  }
  for (const bin of ["tz", "thinkzero"]) {
    const found = findExecutable(bin, env);
    if (found) return { command: found, baseArgs: [] };
  }
  let old = "";
  for (const py of ["python3.12", "python3"]) {
    const found = findExecutable(py, env);
    if (!found) continue;
    const version = pythonVersion(found);
    const [major, minor] = version.split(".").map(Number);
    if (major === 3 && minor >= 12) {
      if (pythonRunsTz(found, env)) return { command: found, baseArgs: ["-P", "-m", "tz"] };
      old += `${old ? "; " : ""}Python ${version} at ${found} cannot import tz`; // a stock python with no tz in it would fail every call and the edits would go on unclaimed
      continue;
    }
    old += `${old ? "; " : ""}${version ? `found Python ${version} at ${found}` : `${found} did not answer`}`;
  }
  return {
    command: "python3",
    baseArgs: ["-P", "-m", "tz"],
    problem: `tz cannot run, so edits are not claimed (${old || "no python3 on PATH"}). Fix: uv tool install thinkzero, or set TZ_BIN to your tz`,
  };
}

/** True when `python -m tz --version` runs: this Python has tz in it. */
export function pythonRunsTz(bin, env = process.env) {
  try {
    execFileSync(bin, ["-P", "-m", "tz", "--version"], { timeout: 2000, stdio: "ignore", windowsHide: true, env });
    return true;
  } catch {
    return false;
  }
}

/** "3.9" style version of a Python binary, or "" when it cannot run. */
export function pythonVersion(bin) {
  try {
    const out = execFileSync(bin, ["-c", "import sys; print('%d.%d' % sys.version_info[:2])"], {
      timeout: 2000,
      encoding: "utf8",
      stdio: ["ignore", "pipe", "ignore"],
      windowsHide: true,
    });
    return (out || "").trim();
  } catch {
    return "";
  }
}

/** `tz brief` reads the whole log, so it takes longer than the calls before an edit: 0.34 s on a new fleet, on a busy Mac. */
const BRIEF_MS = 3000;

/**
 * Run one `tz` command with a hard deadline (default 300ms). Never throws and never waits past the
 * deadline: a slow, hung or missing `tz` gives `code: -1`, and the caller lets the agent go on.
 */
export function runTz(cmdSpec, args, opts = {}) {
  const timeoutMs = opts.timeoutMs ?? 300;
  return new Promise((resolve) => {
    let settled = false;
    let timer = null;
    const finish = (code, stdout, stderr) => {
      if (settled) return;
      settled = true;
      if (timer) clearTimeout(timer);
      resolve({ code, stdout: String(stdout || "").trim(), stderr: String(stderr || "").trim() });
    };
    try {
      const child = execFile(
        cmdSpec.command,
        [...cmdSpec.baseArgs, ...args.map(String)],
        { encoding: "utf8", cwd: opts.cwd || undefined, env: opts.env || process.env, windowsHide: true, maxBuffer: 1024 * 1024 },
        (err, stdout, stderr) => finish(!err ? 0 : typeof err.code === "number" ? err.code : -1, stdout, stderr),
      );
      child.on("error", () => finish(-1, "", ""));
      // Our own timer, not execFile's: that one waits for the pipes to close, and a daemon the call started can hold them open.
      timer = setTimeout(() => {
        try {
          child.kill("SIGKILL");
          child.stdout?.destroy();
          child.stderr?.destroy();
          child.unref();
        } catch {
          // already gone
        }
        finish(-1, "", "");
      }, timeoutMs);
    } catch {
      finish(-1, "", "");
    }
  });
}

/**
 * Read what `tz claim` said. Exit 3 is an overlap. tz prints a refusal (an exclusive holder, a full
 * quota) on stderr and grants nothing. A shared claim prints the overlap on stdout and is granted.
 *   { state: "held" | "shared" | "refused" | "unknown", text, ttl }
 * `text` is what the agent should read: who holds the file, their intent, and the next command.
 */
export function readClaim(result) {
  const { code, stdout, stderr } = result || {};
  // The lease line only: a peer's intent is printed too, and it can hold any text.
  const grant = (stdout || "").split("\n").filter((line) => /^(ok claim |not exclusive: )/.test(line)).pop() || "";
  const ttl = Number((/\bttl=(\d+(?:\.\d+)?)s/.exec(grant) || [])[1]) || 0;
  if (code === 3) {
    const refusal = (stderr || "").split("\n").filter((line) => line.startsWith("tz claim:")).join("\n");
    if (refusal) return { state: "refused", text: [stdout, refusal].filter(Boolean).join("\n"), ttl: 0 };
    return { state: "shared", text: stdout || "", ttl };
  }
  if (code === 0) {
    // Drift, stale inputs and standing rules about the file come with a clean claim. Pass them on.
    const notes = (stdout || "").split("\n").filter((line) => line.trim() && !line.startsWith("ok claim ")).join("\n");
    return { state: "held", text: notes, ttl };
  }
  return { state: "unknown", text: "", ttl: 0 };
}

function cut(text, max) {
  return text.length > max ? `${text.slice(0, max).trimEnd()}\n[cut at ${max} characters]` : text;
}

/**
 * Extract normalized target file path from Pi `tool_call` events on `edit`/`write` tools.
 */
export function extractWritePath(event, cwd = process.cwd()) {
  return toolPath(event, cwd, WRITE_TOOLS);
}

/**
 * The file a `read` tool call opens, relative to `cwd`. Null for a file outside `cwd`: read interest is
 * only for files of this repo.
 */
export function extractReadPath(event, cwd = process.cwd()) {
  const found = toolPath(event, cwd, READ_TOOLS);
  if (!found || path.isAbsolute(found)) return null;
  const clean = path.posix.normalize(found);
  return clean === "." || clean.startsWith("..") ? null : clean;
}

/**
 * What a reader is told, from what `tz claim read:<path>` printed. Facts only, one short line per other agent:
 * who, whether they read the file or edit it, their intent and how long ago. With `notes`, then the one command
 * that shows what agents put on record about the file. No advice: what to do with it is the agent's call. Empty
 * when nobody else is on the file.
 */
export function readInterestText(stdout, target, notes = false) {
  const mark = ` is editing ${READ_SCOPE}${target}`; // tz calls every holder of a scope "editing"
  const lines = String(stdout || "")
    .split("\n")
    .filter((line) => line.startsWith("overlap: "))
    .map((line) => {
      const [at, end] = [line.indexOf(mark), line.lastIndexOf(". Wait: ")];
      const rest = at < 0 ? "" : line.slice(at + mark.length, end < 0 ? undefined : end);
      const age = rest.lastIndexOf(", active ");
      if (age < 0) return line; // not the line tz prints today: pass it on as it is
      const what = rest.slice(0, age); // " in <their worktree>" and " (<intent>)", when tz has them
      const [asEdit, asRead] = [what.indexOf("(pi edit: "), what.indexOf("(pi read: ")];
      const editing = asEdit >= 0 && (asRead < 0 || asEdit < asRead);
      return `tz: ${line.slice("overlap: ".length, at)} is ${editing ? "editing" : "reading"} ${target}${what.replace(editing ? "(pi edit: " : "(pi read: ", "(")}, ${rest.slice(age + ", active ".length).split(", held ")[0]}.`; // how long it was held and when it lapses are for tz claim, not a read
    });
  if (!lines.length || !notes) return lines.join("\n");
  const quoted = /^[\w@%+=:,./-]+$/.test(target) ? target : `'${target.replaceAll("'", `'\\''`)}'`;
  return `${lines.join("\n")} More: tz get ${quoted}`;
}

// Explicit local inputs only. Keep fingerprints in this extension session, never in fleet mail.
function inputReview(config) {
  const map = typeof config === "string" ? JSON.parse(config) : config;
  const valid = (s) => typeof s === "string" && s.length > 0 && !path.isAbsolute(s) &&
    !s.split("/").some((p) => !p || p === "." || p === "..") && !/[\\\x00-\x1f]/.test(s);
  if (!map || Array.isArray(map) || typeof map !== "object") throw new Error("TZ_REVIEW_INPUTS expects a JSON object");
  const rules = new Map(Object.entries(map));
  for (const [file, inputs] of rules) {
    if (!valid(file) || !Array.isArray(inputs) || !inputs.length || inputs.length > 16 || !inputs.every(valid)) {
      throw new Error("Use a relative output path and 1–16 relative input paths per TZ_REVIEW_INPUTS entry");
    }
  }
  const watched = new Set([...rules.values()].flat());
  const pending = new Map(), observed = new Map(), lastWarning = new Map();
  const hash = (data) => createHash("sha256").update(data).digest("hex");
  const version = (file) => {
    let fd;
    try {
      if (fs.realpathSync.native(file) !== file) return null;
      fd = fs.openSync(file, fs.constants.O_RDONLY | fs.constants.O_NOFOLLOW | fs.constants.O_NONBLOCK);
      const stat = fs.fstatSync(fd);
      if (!stat.isFile() || stat.size > 51200) return null; // Pi's read tool truncates past 50 KB
      const data = Buffer.alloc(stat.size + 1);
      if (fs.readSync(fd, data, 0, data.length, 0) !== stat.size) return null;
      return hash(data.subarray(0, stat.size));
    } catch {
      return null;
    } finally {
      if (fd !== undefined) fs.closeSync(fd);
    }
  };
  return {
    enabled: rules.size > 0,
    start(event, cwd) {
      const input = extractReadPath(event, cwd);
      if (!watched.has(input) || event.toolCallId == null) return;
      const file = path.join(realPath(cwd), input);
      pending.set(event.toolCallId, { file, before: version(file) });
    },
    finish(event) {
      const read = pending.get(event.toolCallId);
      if (!read) return;
      pending.delete(event.toolCallId);
      const text = event.content?.length === 1 && event.content[0]?.type === "text" ? event.content[0].text : null;
      if (!event.isError && typeof text === "string" && read.before && hash(text) === read.before &&
          version(read.file) === read.before) observed.set(read.file, read.before);
    },
    check(target, cwd) {
      if (!rules.has(target)) return;
      const root = realPath(cwd);
      for (const input of rules.get(target)) {
        const file = path.join(root, input);
        const prior = observed.get(file);
        const current = version(file);
        if (prior && prior === current) continue;
        const key = path.join(root, target);
        const state = JSON.stringify([input, prior, current]);
        const again = lastWarning.get(key) === state;
        lastWarning.set(key, state);
        if (!current) return { block: true, reason: "tz paused this edit. tz cannot check " + input +
          ". It is missing, a symlink or over 50 KB. Fix it or remove it from TZ_REVIEW_INPUTS." };
        const why = prior ? input + " changed since your read." : "No verified full read of " + input + ".";
        const next = "Read " + input + " in full before editing " + target + ".";
        return { block: true, reason: again ? next : "tz paused this edit. " + why + " " + next };
      }
      lastWarning.delete(path.join(root, target));
    },
    clear() { pending.clear(); observed.clear(); lastWarning.clear(); },
  };
}

/** The real path of `file`. A file that is not there yet gets the real path of its nearest folder that is. */
function realPath(file) {
  const rest = [];
  let dir = path.resolve(file);
  for (;;) {
    try {
      return path.join(fs.realpathSync.native(dir), ...rest);
    } catch {
      const up = path.dirname(dir);
      if (up === dir) return path.resolve(file);
      rest.unshift(path.basename(dir));
      dir = up;
    }
  }
}

function toolPath(event, cwd, tools) {
  if (!event || typeof event !== "object") return null;
  const rawName = event.toolName || event.name || event.tool || "";
  if (typeof rawName !== "string" || !tools.has(rawName.toLowerCase())) {
    return null;
  }
  const payload = event.input || event.args || event.params || event.arguments;
  if (!payload || typeof payload !== "object") return null;

  for (const key of PATH_KEYS) {
    const val = payload[key];
    if (typeof val === "string" && val.trim()) {
      const cleaned = val.trim().replace(/^@/, ""); // some models add an @, and Pi's own tools strip it
      if (!cleaned) continue;
      if (cwd) {
        // Both sides by their real path: /tmp is /private/tmp, and on a disk that ignores case B.txt is b.txt.
        const rel = path.relative(realPath(cwd), realPath(path.resolve(cwd, cleaned)));
        if (rel && !rel.startsWith("..") && !path.isAbsolute(rel)) {
          return rel.split(path.sep).join("/");
        }
      }
      return cleaned.split(path.sep).join("/");
    }
  }
  return null;
}

/**
 * Official Thinkzero (`tz`) Pi extension. Pi has no coordination of its own, so `tz` is that layer.
 *
 * 1. Registers the `tz` MCP server (`tz relay --fleet <fleet>`, exposure: "direct", timeout: 120).
 * 2. `before_agent_start`: injects `tz brief` (what changed since the last look) and `tz peek`
 *    (asks owed, unread mail). Nothing new means nothing injected. On a machine that joined another person's
 *    fleet with an invite it injects one fixed pointer, and nothing the other machine says.
 * 3. `tool_call` on `edit`/`write`: runs `tz claim <path> "<intent>"`. A refused claim blocks the
 *    edit with the conflict as the reason. A shared claim lets the edit run and adds the conflict
 *    to the tool result, so the agent reads who holds the file before its next edit.
 * 4. `tool_call` on `read`: the first read of a file records read interest, a short advisory lease on
 *    `read:<path>`. If another agent is reading or editing that file, the read's result says who, so the
 *    agent knows before it plans. A read is never blocked or held up past the deadline, and a read that
 *    meets nobody adds no text. Read interest never holds off an edit claim, not even an exclusive one.
 *    After every tool call `tz peek --news` asks for a new direction, or a teammate's finished work that names this seat
 *    or a file it holds. The tool's result says it, once.
 * 5. `agent_settled`: starts `tz hook --wake` in the background, which waits for mail to this seat. When mail comes,
 *    `pi.sendMessage` with `triggerTurn` starts the idle session's next turn with it.
 * 6. `session_shutdown`: runs `tz done`, which frees every file this session claimed or read. When Pi quits it also
 *    runs tz's session end hook, which closes the seat, so a teammate who writes to it learns that nobody reads it now.
 *
 * Every `tz` call before an edit or a run has a 300ms deadline. A slow or missing `tz` never blocks an edit.
 */
export default function thinkzeroExtension(pi, opts = {}) {
  const env = opts.env ? { ...process.env, ...opts.env } : process.env;
  const fleet = opts.fleet || env.TZ_FLEET || "";
  const home = opts.home || env.TZ_HOME || undefined;
  const socket = opts.socket || env.TZ_SOCKET || undefined;
  const seat = opts.seat || env.TZ_SEAT || undefined;
  const serverName = opts.serverName || "tz";
  const trackWrites = opts.trackWrites !== undefined ? Boolean(opts.trackWrites) : env.TZ_TRACK_WRITES !== "0";
  const trackReads = opts.trackReads !== undefined ? Boolean(opts.trackReads) : env.TZ_TRACK_READS !== "0";
  const wake = opts.wake !== undefined ? Boolean(opts.wake) : env.TZ_WAKE !== "0";
  const readTtl = Number(opts.readTtl ?? env.TZ_READ_TTL) > 0 ? Number(opts.readTtl ?? env.TZ_READ_TTL) : 60;
  const timeoutMs = opts.timeoutMs ?? opts.peekTimeoutMs ?? 300;
  const claimMode = opts.claimMode || env.TZ_CLAIM_MODE || "";
  // Solo: an edit of a file another seat holds is refused, as Claude Code's tz hook refuses it. TZ_CLAIM_SOLO=0 shares it instead.
  let solo = opts.solo ?? env.TZ_CLAIM_SOLO !== "0";
  const fixedIntent = opts.intent || env.TZ_CLAIM_INTENT || "";

  // One seat for the whole Pi session: the hooks, the relay and any `tz` the agent runs in bash.
  // A seat the user set (`agent`, TZ_AGENT, a seat file) is kept. Otherwise the session is `pi-<pid>`.
  // A Pi started from another Pi's bash tool inherits that Pi's name. It is not ours: sharing it would let this
  // session's `tz done` free the parent's files.
  const inherited = Boolean(env.TZ_AGENT) && env.TZ_AGENT === `pi-${env.TZ_HARNESS_PID}` && env.TZ_HARNESS_PID !== String(process.pid);
  const envAgent = inherited ? undefined : env.TZ_AGENT || undefined;
  const given = opts.agent || envAgent;
  const agent = given || (env.TZ_SEAT_FILE ? undefined : `pi-${process.pid}`);
  const childEnv = { ...env, TZ_HARNESS_PID: String(process.pid) }; // a dead Pi frees its files at once
  if (!childEnv.TZ_HARNESS) childEnv.TZ_HARNESS = "pi"; // Pi sets no marker of its own, so the seat card and the join record would say unknown
  if (agent) childEnv.TZ_AGENT = agent;
  else delete childEnv.TZ_AGENT;
  if (agent && process.env.TZ_AGENT !== agent) process.env.TZ_AGENT = agent; // a `tz ask` typed in Pi's bash tool comes from the seat that holds the claims
  if (agent) process.env.TZ_HARNESS_PID = String(process.pid);
  // One session id as well, the one the hooks below send. By it tz knows which directions this session has heard. A terminal's
  // own id would be another one, and an inherited one is the parent Pi's.
  if (agent && (!env.TZ_SESSION || inherited)) childEnv.TZ_SESSION = process.env.TZ_SESSION = agent;
  if (!process.env.TZ_HARNESS) process.env.TZ_HARNESS = "pi"; // the same for a `tz` typed in Pi's bash tool

  const cmdSpec = resolveTzCommand(opts, env);
  const missing = Boolean(cmdSpec.problem);
  let problem = cmdSpec.problem || "";
  if (problem) console.error(`[tz] ${problem}`);
  const relayArgs = [...cmdSpec.baseArgs, "relay", ...(fleet ? ["--fleet", fleet] : [])];
  if (home) relayArgs.push("--home", String(home));
  if (socket) relayArgs.push("--socket", String(socket));

  const serverSpec = {
    command: cmdSpec.command,
    args: relayArgs,
    exposure: opts.exposure || "direct",
    timeout: opts.timeout ?? 120,
  };
  if (opts.env && typeof opts.env === "object") {
    serverSpec.env = { ...opts.env };
  }
  if (agent && agent !== envAgent) {
    serverSpec.env = { ...serverSpec.env, TZ_AGENT: agent }; // the relay joins as the same seat
  }

  if (pi && typeof pi.registerMcpServer === "function") {
    pi.registerMcpServer(serverName, serverSpec);
  }

  const registerHook =
    pi && typeof pi.on === "function"
      ? (name, fn) => pi.on(name, fn)
      : pi && typeof pi.addHook === "function"
        ? (name, fn) => pi.addHook(name, fn)
        : null;

  if (!registerHook) return;

  const where = [...(fleet ? ["-f", fleet] : []), ...(home ? ["--home", String(home)] : [])];
  const none = { code: -1, stdout: "", stderr: "" };
  // tz says a new direction once, on stderr of whichever command comes first. When that was a call of this extension the
  // agent has not seen it, so the next tool result carries it.
  const heard = (res) => {
    if (res.code >= 0) heardAt = Date.now();
    late.push(...(res?.stderr || "").split("\n").filter((line) => line.startsWith("tz news: ")));
    return res;
  };
  const tzNow = (args, cwd, ms = timeoutMs, extra) => (missing ? Promise.resolve(none) : runTz(cmdSpec, args, { timeoutMs: ms, cwd, env: extra ? { ...childEnv, ...extra } : childEnv }).then(heard));
  // One tz call at a time for this seat. A daemon before 2.1 keeps one connection per seat: a second call that
  // joins while the first is still talking gets the first one closed, and that call is lost.
  // An edit's claim goes first: it waits for the call running now, never for read interest still queued.
  const urgent = [];
  const queued = [];
  let busy = false;
  const pump = () => {
    if (busy) return;
    const job = urgent.shift() || queued.shift();
    if (!job) return;
    busy = true;
    tzNow(...job.call).then(job.resolve).finally(() => {
      busy = false;
      pump();
    });
  };
  const tz = (args, cwd, ms, first = false, extra) => new Promise((resolve) => {
    (first ? urgent : queued).push({ call: [args, cwd, ms, extra], resolve });
    pump();
  });
  const within = (call, ms, late) => new Promise((resolve) => {
    const timer = setTimeout(() => resolve(late), ms);
    call.then((res) => resolve(res), () => resolve(late)).finally(() => clearTimeout(timer));
  });
  const peekArgs = ["peek", ...(fleet ? [fleet] : [])];
  if (home) peekArgs.push("--home", String(home));
  if (socket) peekArgs.push("--socket", String(socket));
  if (agent) peekArgs.push("--agent", String(agent));
  if (seat) peekArgs.push("--seat", String(seat));
  if (opts.session) peekArgs.push("--session", String(opts.session));

  const claims = new Map(); // path -> { at, ttl, state }
  const unread = new Map(); // tool call id -> conflict text the agent has not read yet
  const reads = new Map(); // path -> when this session recorded read interest in it
  const reading = new Map(); // tool call id of a read -> { target, wait: the conflict text, or "" }
  let heardAt = 0; // when tz last answered: that call also said any news
  let asking = null; // the news check running now
  let late = []; // conflict text for a read whose answer came after the deadline: the next tool result carries it
  let pointer = ""; // what tz said at the start on a machine that joined another person's fleet, "" on one's own
  let own = false; // this machine's own fleet answered the last start
  let edited = false;
  let intent = "";
  let lastCall = 0; // start of the last tz call known to have renewed this seat's leases
  let lastRenewTry = 0;
  let workDir = opts.cwd || "";
  let touched = false;

  // A claim or a renew that worked keeps every live lease alive. One that went longer than its ttl with no such call
  // had already lapsed, and nothing brings it back but a new claim. So forget it.
  const renewed = (at) => {
    for (const [file, c] of claims) if (at - Math.max(c.at, lastCall) > (c.ttl || 120) * 1000) claims.delete(file);
    lastCall = at;
  };
  const say = (note, applied) => {
    if (note.state !== "shared") return `tz on ${note.target}:\n${note.text}`;
    const what = applied === true ? " This edit was applied." : applied === false ? " This edit failed." : "";
    return `tz conflict on ${note.target}.${what} Read this before the next edit:\n${note.text}`;
  };

  // An edit of a file this session already holds makes no tz call, and most tools make none either, so after a tool the
  // extension asks for it: `tz peek --news` reads what the log gained and writes no record. The result waits for the
  // answer to the deadline. A later one rides on the next result, so the call is not cut: tz would count it as said.
  // The answer names the log, and while that file has not grown there is nothing to ask.
  let nextNews = missing ? Infinity : 0;
  let log = "", readTo = -1, askedIn = "";
  const logSize = () => (log ? fs.statSync(log, { throwIfNoEntry: false })?.size ?? -1 : -1);
  const news = () => {
    if (Date.now() < nextNews || Date.now() - heardAt < 1000) return Promise.resolve();
    if (askedIn !== workDir) [log, askedIn] = ["", workDir]; // another folder can be another fleet, with a log of its own
    const size = logSize();
    if (!asking && size >= 0 && size === readTo) return Promise.resolve();
    asking ??= tzNow(["peek", ...where, "--news"], workDir || process.cwd(), Math.max(timeoutMs, 3000)).then((res) => {
      if (res.code === 2) nextNews = Infinity; // a tz older than --news, or an invited machine, where there is none
      else if (res.code < 0) nextNews = Date.now() + 30_000; // a tz that hangs does not hold up every tool
      else [log, readTo] = [(/^log (.+)$/m.exec(res.stdout) || [])[1] || "", size];
    }).finally(() => { asking = null; });
    return within(asking, timeoutMs);
  };

  // What the person typed. `tz hook` saves it only while `tz prompts` is on, and nothing waits for it.
  // `pi -p` calls its prompt interactive too, but a program may have written that one.
  registerHook("input", (event, ctx) => {
    if (missing || ctx?.mode !== "tui" || event?.source !== "interactive" || typeof event.text !== "string" || !event.text.trim()) return;
    try {
      const cwd = ctx?.cwd || workDir || process.cwd();
      const child = spawn(cmdSpec.command, [...cmdSpec.baseArgs, "hook", ...(fleet ? ["--fleet", fleet] : []), ...(home ? ["--home", String(home)] : [])],
        { cwd, env: childEnv, windowsHide: true, stdio: ["pipe", "ignore", "ignore"] });
      child.on("error", () => {});
      child.stdin.on("error", () => {});
      child.stdin.end(JSON.stringify({ hook_event_name: "UserPromptSubmit", harness: "pi", source: "interactive", prompt: event.text,
        session_id: agent || `pi-${process.pid}`, conversation: ctx?.sessionManager?.getSessionId?.(), cwd, model: ctx?.model?.id }));
    } catch {
      // never hold up the run
    }
  });

  registerHook("before_agent_start", async (event, ctx) => {
    workDir = ctx?.cwd || workDir;
    const prompt = typeof event?.prompt === "string" ? event.prompt.trim().split("\n")[0].trim() : "";
    if (prompt) intent = prompt.slice(0, 80);
    const parts = [];
    if (problem) {
      parts.push(problem); // say it once, in the session, then stay quiet
      problem = "";
    } else {
      try {
        const cwd = workDir || process.cwd();
        const [brief, peek] = await Promise.all([tz(["brief", ...where], cwd, Math.max(timeoutMs, BRIEF_MS), false, { TZ_START: "1" }), tzNow(peekArgs, cwd)]);
        // This text lands beside the person's own words. In a fleet of another person tz answers with a pointer, and the
        // agent reads that fleet with a tool call.
        if (brief.code === 0 && brief.stdout.startsWith("tz guest ")) {
          if (brief.stdout !== pointer) parts.push(brief.stdout);
          pointer = brief.stdout;
        } else if (!pointer) {
          own = brief.code === 0;
          if (own && brief.stdout) parts.push(cut(brief.stdout, opts.briefMaxChars ?? 2000));
          if (peek.code === 0 && peek.stdout) parts.push(peek.stdout);
        }
      } catch {
        // never hold up the run
      }
    }
    late = [...[...unread.values()].map((note) => say(note)), ...late]; // a conflict no tool result carried
    if (own) parts.push(...late.splice(0)); // on an invited machine, or when tz did not say, it waits for the next tool result
    unread.clear();
    reading.clear();
    if (!parts.length) return undefined;
    return { message: { customType: "tz-alert", content: parts.join("\n"), display: true } };
  });

  // The mail wait. One runs while the session is open, from the end of its first run. `tz hook --wake` holds the rules:
  // which mail wakes a seat, how often, and when to stop. It exits 2 with the mail on stderr, and 0 with nothing to say.
  let waiter = null;
  const stopWaiting = () => {
    const child = waiter;
    waiter = null;
    if (!child) return undefined;
    return new Promise((resolve) => { // until it is gone, so the exit hook below does not take it for another window's wait
      const timer = setTimeout(resolve, 500);
      child.once("close", () => { clearTimeout(timer); resolve(); });
      child.kill();
    });
  };
  registerHook("agent_settled", (_event, ctx) => {
    // `pi -p` and `--mode json` end after their run: nobody is left to wake.
    if (!wake || missing || waiter || typeof pi.sendMessage !== "function" || (ctx?.mode !== "tui" && ctx?.mode !== "rpc")) return;
    let child;
    try {
      child = spawn(cmdSpec.command, [...cmdSpec.baseArgs, "hook", ...(fleet ? ["--fleet", fleet] : []), ...(home ? ["--home", String(home)] : []), "--wake"],
        { cwd: ctx.cwd || workDir || process.cwd(), env: childEnv, windowsHide: true, stdio: ["pipe", "ignore", "pipe"] });
    } catch {
      return;
    }
    waiter = child;
    let mail = "";
    child.stderr.setEncoding("utf8").on("data", (text) => (mail += text));
    child.on("error", () => { if (waiter === child) waiter = null; });
    child.on("close", (code) => {
      if (waiter !== child) return; // the session ended
      waiter = null;
      if (code !== 2 || !mail.startsWith("ok wait mail:")) return; // 2 is also how argparse refuses a flag an older tz lacks
      pi.sendMessage({ customType: "tz-mail", content: mail.trim(), display: true }, { triggerTurn: true, deliverAs: "followUp" });
    });
    child.stdin.on("error", () => {}); // it may be gone already
    child.stdin.end(JSON.stringify({ hook_event_name: "Stop", harness: "pi", session_id: agent || `pi-${process.pid}`, cwd: ctx.cwd || workDir || process.cwd(), model: ctx.model?.id }));
  });
  registerHook("session_shutdown", stopWaiting);

  let review = null;
  if (trackWrites && opts.reviewInputs !== undefined) review = inputReview(opts.reviewInputs);
  else if (trackWrites && env.TZ_REVIEW_INPUTS) {
    try { review = inputReview(env.TZ_REVIEW_INPUTS); }
    catch (e) { console.error(`[tz] TZ_REVIEW_INPUTS ignored: ${e.message}`); } // a bad env value must not drop claims
  }

  pi.registerCommand?.("tz", {
    description: "Check the Thinkzero CLI, seat and edit settings",
    async handler(_args, ctx) {
      const version = await tz(["--version"], ctx.cwd || workDir || process.cwd(), 2000);
      if (version.code !== 0 || !/^tz \d+\./.test(version.stdout)) {
        ctx.ui.notify("Could not verify Thinkzero with tz --version. Run uv tool install thinkzero or set TZ_BIN, then restart Pi.", "warning");
        return;
      }
      const claims = trackWrites ? "claims " + (claimMode || "by fleet policy") : "claims off";
      ctx.ui.notify([
        version.stdout.split("\n")[0],
        "seat " + (agent || "from seat file"),
        "fleet " + (fleet || "from this repo"),
        claims,
        "input review " + (review?.enabled ? "on" : "off"),
      ].join(" · "), "info");
    },
  });

  if (!trackWrites) return;
  registerHook("tool_call", async (event, ctx) => {
    try {
      const cwd = ctx?.cwd || workDir || process.cwd();
      workDir = cwd;
      const target = extractWritePath(event, cwd);
      if (!target) review?.start(event, cwd);
      const now = Date.now();
      const intentOf = () => `${String(typeof fixedIntent === "function" ? fixedIntent(event, ctx) : fixedIntent || intent || "").replace(/\s+/g, " ").trim()}`;
      // Read interest is short. One that outlived its ttl with no edit is given back, so a file read a while ago does not look taken.
      const command = typeof event?.input?.command === "string" ? event.input.command : "";
      const ownTz = /\b(tz|thinkzero)\b/.test(command); // the agent is about to run tz as this seat: a call of ours now could cut its connection
      const stale = ownTz ? [] : [...reads].filter(([, at]) => now - at > readTtl * 1000).map(([file]) => file);
      if (stale.length) {
        for (const file of stale) reads.delete(file);
        tz(["done", ...where, ...stale.map((file) => READ_SCOPE + file), "read interest over"], cwd, Math.max(timeoutMs, 1000));
      }
      if (!target) {
        if (/\b(tz|thinkzero)\s+(done|stop)\b/.test(command)) {
          claims.clear(); // the agent is freeing its files itself: claim again on the next edit
          reads.clear();
          return undefined;
        }
        if (ownTz) return undefined;
        const readTarget = trackReads && !pointer ? extractReadPath(event, cwd) : null;
        // Only a file that is there. To tz a folder covers every file under it, so a read of `src` that fails
        // anyway would meet every reader of a file in `src`.
        const isFile = (file) => fs.statSync(path.resolve(cwd, file), { throwIfNoEntry: false })?.isFile() === true;
        if (readTarget && !reads.has(readTarget) && !claims.has(readTarget) && isFile(readTarget)) {
          // First read of this file: say so on the fleet. Not awaited here, so the read itself starts at once.
          reads.set(readTarget, now);
          touched = true;
          const args = ["claim", ...where, "--mode", "advisory", "--ttl", readTtl, "--", READ_SCOPE + readTarget, `pi read: ${intentOf() || `read ${readTarget}`}`];
          const told = tz(args, cwd).then(async (res) => {
            if (res.code === 0 || res.code === 3) renewed(now);
            if (res.code !== 3 || !readInterestText(res.stdout, readTarget)) return "";
            // Point at `tz get` only when it leads somewhere: a note about the file, not just the claim the line already states.
            const more = await tz(["get", ...where, "--about", readTarget], cwd);
            const notes = more.code === 0 && more.stdout.split("\n").some((line) => line.trim() && !/^(claim\/|at: )/.test(line));
            return readInterestText(res.stdout, readTarget, notes);
          });
          // The read's result waits for the answer, but only to the deadline, counted from now. A later answer rides on the next tool result.
          const wait = within(told, timeoutMs, null).then((text) => {
            if (text === null) told.then((slow) => slow && late.push(slow), () => {});
            return text || "";
          });
          if (event.toolCallId !== undefined) reading.set(event.toolCallId, { target: readTarget, wait });
          else wait.then((text) => text && late.push(text));
          return undefined;
        }
        // Any tool call shows the session is alive. Renew its claims so they hold between edits.
        const live = [...claims.values()].filter((c) => c.state !== "refused");
        const half = (Math.min(...live.map((c) => c.ttl || 120)) * 1000) / 2;
        if (live.length && now - Math.max(lastCall, lastRenewTry) > half) {
          lastRenewTry = now;
          tz(["renew", ...where], cwd).then((res) => {
            if (res.code === 0) renewed(now);
            else if (res.code === 1) claims.clear(); // tz says this seat holds no live lease
          });
        }
        return undefined;
      }
      // A live write lease says nothing about changes to the files this edit relies on.
      const paused = review?.check(target, cwd);
      if (paused) return paused;
      const last = claims.get(target);
      if (last && last.state === "held" && now - Math.max(last.at, lastCall) < ((last.ttl || 120) * 1000) / 2) return undefined;

      const said = intentOf() || `edit ${target}`;
      const args = ["claim", ...where, ...(solo ? ["--solo"] : []), ...(claimMode ? ["--mode", claimMode] : []), ...(opts.claimTtl ? ["--ttl", opts.claimTtl] : []), "--", target, `pi: ${said}`];
      touched = true;
      edited = true;
      const check = solo ? { TZ_EDIT_CHECK_BY: String(Date.now() + timeoutMs * 2) } : undefined; // tz doctor counts an edit as checked only when tz answers by then
      let asked = tz(args, cwd, undefined, true, check);
      let answer = await within(asked, timeoutMs * 2, none); // its own deadline, and one more for the call already running
      if (solo && /unrecognized arguments: --solo/.test(answer?.stderr || "")) {
        solo = false; // a tz older than --solo: claim as before rather than leave the edit unclaimed
        asked = tz(args.filter((a) => a !== "--solo"), cwd, undefined, true);
        answer = await within(asked, timeoutMs * 2, none);
      }
      const claim = readClaim(answer);
      if (claim.state === "unknown") {
        // An answer after the deadline still reaches the agent: a refusal rides on the next tool result.
        asked.then((res) => {
          const slow = readClaim(res);
          if (slow.state === "refused" || (slow.state === "shared" && slow.text)) late.push(say({ target, state: slow.state, text: slow.text }));
        });
        return review?.check(target, cwd); // a local change can still arrive during the timeout
      }
      if (claim.state !== "refused") renewed(now);
      claims.set(target, { at: now, ttl: claim.ttl, state: claim.state });
      if (trackReads && !pointer && claim.state !== "refused") { // an invited machine claims files only
        // A later reader looks at `read:<path>`. Mark it, so that reader is told "is editing" and not "is reading".
        reads.delete(target);
        tz(["claim", ...where, "--mode", "advisory", "--ttl", claim.ttl || 120, "--", READ_SCOPE + target, `pi edit: ${said}`], cwd);
      }
      if (claim.state === "refused") {
        return { block: true, reason: `tz blocked this ${event.toolName || "edit"} of ${target}. Nothing was written.\n${claim.text}` };
      }
      const changed = review?.check(target, cwd);
      if (changed) return changed;
      if (claim.text) unread.set(event.toolCallId ?? `${target}@${now}`, { target, state: claim.state, text: claim.text });
    } catch {
      // never block an edit because the hook broke
    }
    return undefined;
  });

  registerHook("tool_result", (event) => {
    if (!event) return undefined;
    review?.finish(event);
    const patched = (text) => {
      if (!text) return undefined;
      const content = Array.isArray(event.content) ? event.content : [];
      const patch = { content: [...content, { type: "text", text }] };
      if (event.structuredContent !== undefined) patch.structuredContent = event.structuredContent; // Pi drops it when content is replaced alone
      return patch;
    };
    const read = reading.get(event.toolCallId);
    reading.delete(event.toolCallId);
    const note = unread.get(event.toolCallId);
    unread.delete(event.toolCallId);
    return Promise.all([read?.wait, news()]).then(([text]) => // "" when nobody else is on the file
      patched([...late.splice(0), text, note && say(note, !event.isError)].filter(Boolean).join("\n")));
  });

  // The end of the session, told once the files are free. It runs on by itself if Pi exits first, and holds the exit up to a second.
  const closeSeat = (ctx) => new Promise((resolve) => {
    if (missing) return resolve();
    const timer = setTimeout(resolve, 1000);
    const over = () => { clearTimeout(timer); resolve(); };
    try {
      const child = spawn(cmdSpec.command, [...cmdSpec.baseArgs, "hook", ...(fleet ? ["--fleet", fleet] : []), ...(home ? ["--home", String(home)] : [])],
        { cwd: ctx?.cwd || workDir || process.cwd(), env: childEnv, windowsHide: true, detached: true, stdio: ["pipe", "ignore", "ignore"] });
      child.on("error", over);
      child.on("close", over);
      child.stdin.on("error", () => {});
      child.stdin.end(JSON.stringify({ hook_event_name: "SessionEnd", harness: "pi", reason: "quit", session_id: agent || `pi-${process.pid}`, cwd: ctx?.cwd || workDir || process.cwd() }));
      child.unref();
    } catch {
      over();
    }
  });
  registerHook("session_shutdown", async (event, ctx) => {
    review?.clear();
    await freeFiles(ctx);
    if (event?.reason === "quit") await closeSeat(ctx); // after a reload, a new session, a resume or a fork, Pi goes on as the same seat
  });
  const freeFiles = async (ctx) => {
    if (!touched) return;
    touched = false;
    const files = [...claims].filter(([, c]) => c.state !== "refused").map(([file]) => file); // the leases this session got
    const scopes = [...reads.keys()].map((file) => READ_SCOPE + file);
    claims.clear();
    reads.clear();
    if (!files.length && !scopes.length) return; // `done` with no path would free the whole seat
    // A session that only read gives back its read interest by name: nothing was changed, so there is no `done` record to write.
    // Named paths only: a bare `done` would free every claim of the seat, and another session may share the seat name.
    const args = edited
      ? [...files, ...files.map((file) => READ_SCOPE + file), ...scopes, `pi session ended (${files.length} file${files.length === 1 ? "" : "s"})`]
      : [...scopes, "pi session ended, read only"];
    edited = false;
    // Nobody waits on an edit here, so `done` gets up to a second. If it is cut, the leases still end with this process.
    await tz(["done", ...where, ...args], ctx?.cwd || workDir || process.cwd(), Math.max(timeoutMs, 1000));
  };
}
