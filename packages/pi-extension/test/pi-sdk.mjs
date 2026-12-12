// Optional integration test. Point PI_SDK_DIR at @earendil-works/pi-coding-agent
// and PI_PACKAGE_DIR at a scratch install of the packed @thinkzero/pi.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { pathToFileURL } from "node:url";

const { PI_SDK_DIR, PI_PACKAGE_DIR } = process.env;

test("Pi loads the installed package and checks only declared local inputs", {
  skip: !PI_SDK_DIR || !PI_PACKAGE_DIR,
}, async () => {
  const root = fs.mkdtempSync(path.join(os.tmpdir(), "tz-pi-sdk-"));
  const cwd = path.join(root, "a", "repo");
  const clone = path.join(root, "clone");
  const other = path.join(root, "b", "repo");
  const agentDir = path.join(root, "agent");
  Object.assign(process.env, {
    HOME: root, PI_CODING_AGENT_DIR: agentDir, PI_OFFLINE: "1",
    TZ_HOME: path.join(root, "state"), TZ_FLEET: "pi-test", TZ_AGENT: "consumer",
    TZ_SESSION: "consumer", TZ_REVIEW_INPUTS: '{"client.txt":["api.txt"]}',
  });
  for (const name of ["TZ_FLEET_HOME", "TZ_SOCKET", "TZ_SEAT_FILE", "TZ_CLAIM_MODE", "TZ_TRACK_WRITES", "TZ_TRACK_READS"]) {
    delete process.env[name];
  }
  const sdk = await import(pathToFileURL(path.join(PI_SDK_DIR, "dist/index.js")));
  const git = (...args) => execFileSync("git", args, { cwd: root, stdio: "ignore" });
  git("init", cwd);
  git("clone", "--local", cwd, clone);
  git("init", other);
  const setApi = (dir, value) => fs.writeFileSync(path.join(dir, "api.txt"), value);
  for (const dir of [cwd, clone, other]) setApi(dir, "v1\n");

  const settingsManager = sdk.SettingsManager.inMemory({ packages: [path.resolve(PI_PACKAGE_DIR)] });
  const loader = new sdk.DefaultResourceLoader({
    cwd, agentDir, settingsManager, noContextFiles: true, noSkills: true, noPromptTemplates: true, noThemes: true,
  });
  await loader.reload();
  const { errors, extensions, runtime } = loader.getExtensions();
  assert.deepEqual(errors, []);
  assert.equal(extensions.length, 1);
  const [ext] = extensions;
  const runner = new sdk.ExtensionRunner(extensions, runtime, cwd, null, null);
  const messages = [];
  const ctx = { cwd, ui: { notify(message) { messages.push(message); } } };
  await ext.commands.get("tz").handler("", ctx);
  assert.match(messages[0], /tz .*consumer.*review on/);

  // Feed Pi tool events directly, with no model, credentials or session provider.
  let id = 0;
  async function invoke(tool, input) {
    const event = { toolCallId: String(++id), toolName: tool.name, input };
    const decision = await runner.emitToolCall({ ...event, type: "tool_call" });
    if (decision?.block) return decision.reason;
    const result = await tool.execute(event.toolCallId, input);
    await runner.emitToolResult({ ...event, ...result, type: "tool_result", isError: false });
  }
  const read = () => invoke(sdk.createReadTool(cwd), { path: "api.txt" });
  const write = (content, file = "client.txt") => invoke(sdk.createWriteTool(cwd), { path: file, content });
  const edit = () => invoke(sdk.createEditTool(cwd), {
    path: "client.txt", edits: [{ oldText: "old", newText: "new" }],
  });
  const client = () => fs.readFileSync(path.join(cwd, "client.txt"), "utf8");
  try {
    assert.match(await write("old"), /No verified full read/);
    await read();
    assert.equal(await write("old"), undefined, "unchanged");
    setApi(other, "v2\n");
    assert.equal(await write("old"), undefined, "same names in an unrelated repository");
    setApi(clone, "v2\n");
    assert.equal(await write("old"), undefined, "a remote change is invisible to a local hash");
    setApi(cwd, "v2\n");
    assert.match(await edit(), /changed since your read/);
    assert.equal(client(), "old");
    assert.equal(await write("notes", "notes.txt"), undefined, "unrelated output");
    await read();
    assert.equal(await edit(), undefined, "recovery");
    assert.equal(client(), "new");
    fs.renameSync(path.join(cwd, "api.txt"), path.join(cwd, "gone.txt"));
    assert.match(await write("old"), /cannot check api.txt/);
    assert.equal(client(), "new");
  } finally {
    await runner.emit({ type: "session_shutdown", reason: "quit" });
    execFileSync(process.env.TZ_BIN || "tz", ["stop"], { cwd, stdio: "ignore" });
  }
});
