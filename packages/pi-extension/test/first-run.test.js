import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";
import extension from "../index.js";

test("Pi can discover the entry point in the npm package", () => {
  const pkg = JSON.parse(fs.readFileSync(new URL("../package.json", import.meta.url)));
  assert.deepEqual(pkg.pi?.extensions, ["./index.js"]);
  assert.ok(pkg.files.includes("index.js"));
  assert.ok(pkg.keywords.includes("pi-package"));
});

test("the standalone installer respects Pi's agent directory without writing on dry run", () => {
  const dir = path.join(os.tmpdir(), "tz-pi-preview-" + process.pid);
  const output = execFileSync(process.execPath, [fileURLToPath(new URL("../bin/install.js", import.meta.url)), "--dry-run"],
    { encoding: "utf8", env: { PI_CODING_AGENT_DIR: dir } });
  assert.ok(output.includes(path.join(dir, "extensions", "tz.js")));
  assert.equal(fs.existsSync(dir), false);
});

async function check(options) {
  const commands = new Map();
  extension({ on() {}, registerCommand(name, command) { commands.set(name, command); } },
    { agent: "demo", fleet: "example", env: { TZ_TRACK_WRITES: "1", TZ_REVIEW_INPUTS: "" }, ...options });
  const messages = [];
  await commands.get("tz").handler("", { ui: { notify(...args) { messages.push(args); } } });
  assert.equal(messages.length, 1);
  return messages[0];
}

test("/tz checks the executable and distinguishes review, default and disabled claims", async () => {
  const cmd = { command: process.execPath, args: ["-e", "console.log('tz 1.2.3')", "--"] };
  const [text, level] = await check({ ...cmd, reviewInputs: { "client.py": ["api.py"] } });
  assert.equal(level, "info");
  for (const word of ["tz 1.2.3", "demo", "example", "review on"]) assert.ok(text.includes(word), text);
  assert.match((await check(cmd))[0], /review off/);
  assert.match((await check({ ...cmd, trackWrites: false }))[0], /claims off/);
  assert.equal((await check({ command: process.execPath }))[1], "warning", "wrong executable");
  const [failure, warning] = await check({ command: "/missing/tz" });
  assert.equal(warning, "warning");
  assert.match(failure, /TZ_BIN/);
});

test("mail wakes an idle session, and a session nobody can wake never waits", async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "tz-pi-wake-"));
  t.after(() => fs.rmSync(dir, { recursive: true, force: true }));
  // Stands in for `tz hook --wake`: note the payload, then exit 2 with mail, as the hook does.
  const seen = path.join(dir, "payload.json");
  const script = `let s = ""; process.stdin.on("data", (d) => (s += d)).on("end", () => {
    require("node:fs").writeFileSync(${JSON.stringify(seen)}, JSON.stringify({ args: process.argv.slice(1), ...JSON.parse(s) }));
    console.error("ok wait mail: 1 for demo\\nfrom bob: rebase please"); process.exit(2); });`;
  const run = (options, mode) => new Promise((done) => {
    const late = setTimeout(() => done(null), 1500);
    const resolve = (sent) => { clearTimeout(late); done(sent); };
    const hooks = {};
    extension({ on: (name, fn) => (hooks[name] ??= []).push(fn), registerCommand() {}, sendMessage: (...sent) => resolve(sent) },
      { agent: "demo", fleet: "example", env: {}, command: process.execPath, args: ["-e", script, "--"], trackWrites: false, trackReads: false, ...options });
    for (const fn of hooks.agent_settled ?? []) fn({}, { mode, cwd: dir });
  });
  assert.equal(await run({}, "print"), null, "pi -p ends after its run");
  assert.equal(await run({ wake: false }, "tui"), null, "wake: false turns it off");
  assert.equal(fs.existsSync(seen), false);
  const [message, options] = await run({}, "tui");
  assert.deepEqual(options, { triggerTurn: true, deliverAs: "followUp" });
  assert.match(message.content, /from bob: rebase please/);
  const payload = JSON.parse(fs.readFileSync(seen, "utf8"));
  assert.deepEqual(payload.args, ["hook", "--fleet", "example", "--wake"]);
  assert.equal(payload.harness, "pi");
  assert.equal(payload.session_id, "demo");
});

test("the brief reaches a run when tz needs longer than the deadline of an edit", async () => {
  const hooks = {};
  // Stands in for a `tz` on a busy machine: `tz brief` answers after 0.6 s, twice the 0.3 s an edit waits.
  const args = ["-e", `if (process.argv.includes("brief")) setTimeout(() => console.log("Direction: ship login"), 600); else process.exit(1);`, "--"];
  extension({ on: (name, fn) => (hooks[name] ??= []).push(fn), registerCommand() {} },
    { command: process.execPath, args, agent: "demo", fleet: "example", env: { TZ_WAKE: "0" } });
  const said = [];
  for (const hook of hooks.before_agent_start) said.push(await hook({ prompt: "hello" }, { cwd: os.tmpdir() }));
  assert.match(said.find(Boolean)?.message.content ?? "nothing", /Direction: ship login/);
});
