// Scripted tool calls. No model, credentials, Pi settings or production fleet.
import assert from "node:assert/strict";
import { execFileSync, spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { pathToFileURL, fileURLToPath } from "node:url";
import plugin from "../packages/pi-extension/index.js";

const root = fileURLToPath(new URL("../", import.meta.url));
const sdk = process.argv[2];
if (!sdk) throw new Error("Pass the Pi 1.9.0 dist directory as the first argument");
const version = JSON.parse(fs.readFileSync(path.resolve(sdk, "../package.json"), "utf8")).version;
assert.equal(version, "1.9.0", "This fixture uses the Pi 1.9.0 tool interface");
const load = name => import(pathToFileURL(path.resolve(sdk, "core", name + ".js")));
const { createReadTool } = await load("tools/read");
const { createEditTool } = await load("tools/edit");
const { createExtensionRuntime, loadExtensionFromFactory } = await load("extensions/loader");
const { ExtensionRunner } = await load("extensions/runner");
const { createEventBus } = await load("event-bus");
const python = process.env.PYTHON || "python3.12";
const scratch = fs.mkdtempSync(path.join(os.tmpdir(), "tz-review-"));

async function trial(guarded) {
  const cwd = fs.mkdtempSync(path.join(scratch, "pair-"));
  const env = {
    PATH: process.env.PATH, HOME: cwd, PYTHONDONTWRITEBYTECODE: "1",
    PYTHONPATH: path.join(root, "src"), TZ_FLEET: "demo", TZ_HOME: path.join(cwd, "state"),
    TZ_SESSION: "consumer", TZ_AGENT: "consumer"
  };
  const options = { cwd, env: { ...env, TZ_SESSION: "producer", TZ_AGENT: "producer" },
                    encoding: "utf8", stdio: ["ignore", "pipe", "pipe"] };
  const tz = (...args) => execFileSync(python, ["-m", "tz", ...args], options);
  const write = (name, text) => fs.writeFileSync(path.join(cwd, name), text + "\n");
  const client = () => fs.readFileSync(path.join(cwd, "client.py"), "utf8");
  const check = () => spawnSync(python, ["check.py"], options);
  execFileSync("git", ["init", "-q"], options);
  write("api.py", 'row = {"user_id": 7}');
  write("client.py", "def key(row): return None");
  write("check.py", "from api import row\nfrom client import key\nassert key(row) == 7");
  const runtime = createExtensionRuntime();
  const ext = await loadExtensionFromFactory(pi => plugin(pi, {
    command: python, args: ["-m", "tz"], timeoutMs: 4000, agent: "consumer",
    reviewInputs: guarded ? { "client.py": ["api.py"] } : {}, env
  }), cwd, createEventBus(), runtime);
  const runner = new ExtensionRunner([ext], runtime, cwd, null, null);
  let count = 0;
  async function tool(t, input) {
    const toolCallId = "step-" + ++count;
    const event = { toolName: t.name, toolCallId, input };
    const gate = await runner.emitToolCall({ ...event, type: "tool_call" });
    if (gate?.block) return gate;
    const result = await t.execute(toolCallId, input);
    await runner.emitToolResult({ ...event, type: "tool_result", ...result, isError: false });
  }
  const read = () => tool(createReadTool(cwd), { path: "api.py" });
  const edit = (oldText, newText) => tool(createEditTool(cwd),
    { path: "client.py", edits: [{ oldText, newText }] });
  const old = 'row["user_id"]';
  const stale = 'int(row["user_id"])';
  try {
    tz("put", "status/producer", "ready");
    await read();
    assert.equal(await edit("None", old), undefined);
    assert.equal(check().status, 0);
    write("notes.txt", "unrelated");
    assert.equal(await edit("return ", "return  "), undefined);
    assert.equal(check().status, 0);
    tz("claim", "api.py", "rename field");
    write("api.py", 'row = {"id": 7}');
    tz("done", "api.py", "field renamed");
    const before = client();
    const result = await edit(old, stale);
    if (guarded) {
      assert.equal(result?.block, true);
      assert.match(result.reason, /api\.py changed/);
      assert.equal(client(), before);
    } else {
      assert.equal(result, undefined);
      assert.ok(client().includes(stale));
      const failed = check();
      assert.equal(failed.status, 1);
      assert.match(failed.stderr, /KeyError: 'user_id'/);
    }
    await read();
    assert.equal(await edit(guarded ? old : stale, 'int(row["id"])'), undefined);
    assert.equal(check().status, 0);
    console.log(JSON.stringify({ guarded, unrelated: "allowed", stale: result?.reason || "written, KeyError", recovery: "pass" }));
  } finally {
    await runner.emit({ type: "session_shutdown", reason: "quit" });
    tz("stop");
  }
}

await trial(false);
await trial(true);
console.log("Inspect the two scratch repositories at", scratch);
