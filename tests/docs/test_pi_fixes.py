"""Pi extension: an edit is not held up by reads, `-P` for the fallback, real paths, `done` by name."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest

from tests.docs import test_pi_runtime

PI_DIR = test_pi_runtime.PI_DIR


class TestPiExtensionFixes(unittest.TestCase):
    setUp = test_pi_runtime.TestPiExtensionRuntime.setUp
    _node = test_pi_runtime.TestPiExtensionRuntime._node
    _repo = test_pi_runtime.TestPiExtensionRuntime._repo

    def test_review_inputs_catches_changes_on_warm_claims_and_requires_full_reread(self) -> None:
        _, repo, env, tz = self._repo()
        put = tz("producer", "put", "status/producer", "ready")
        self.assertEqual(put.returncode, 0, put.stderr)
        script = r"""
import assert from "node:assert/strict";
import fs from "node:fs";
import ext from INDEX;
const hooks = new Map(), ctx = {cwd: process.cwd()};
ext({on(k, fn) {hooks.set(k, fn);}, registerMcpServer() {}},
    {command: PYTHON, args: ["-m", "tz"], timeoutMs: 2500, agent: "consumer"});
const call = (name, file, id) => hooks.get("tool_call")({toolName:name, input:{path:file}, toolCallId:id},ctx);
const read = async (text, extra={}) => {
  await call("read","a.txt","r");
  await hooks.get("tool_result")({toolName:"read", toolCallId:"r", content:[{type:"text",text}], ...extra},ctx);
};
const edit = async (file="b.txt") => {
  const res = await call("edit",file,"e");
  if (!res?.block) await hooks.get("tool_result")({toolName:"edit", toolCallId:"e", content:[]},ctx);
  return res;
};
assert.match((await edit()).reason,/No verified full read/);
await read("x\n");
assert.equal(await edit(), undefined);
fs.writeFileSync("a.txt","y\n");
const stopped=await edit();
assert.equal(stopped?.block,true,"a warm claim let a stale edit through");
assert.match(stopped.reason,/a\.txt changed/);
assert.equal((await edit()).block,true);
assert.equal(await edit("unrelated.txt"),undefined);
await read("y");
assert.equal((await edit()).block,true,"fragment cleared the guard");
await read("y\n",{isError:true});
assert.equal((await edit()).block,true,"failed read cleared the guard");
await call("read","a.txt","race");
fs.writeFileSync("a.txt","z\n");
await hooks.get("tool_result")({toolCallId:"race",content:[{type:"text",text:"z\n"}]},ctx);
assert.equal((await edit()).block,true,"racing read accepted");
await read("z\n");
assert.equal(await edit(),undefined);
fs.writeFileSync("a.txt","z\n");
assert.equal(await edit(),undefined);
assert.equal((await call("write","b.txt","w"))?.block,undefined);
fs.writeFileSync("a.txt", "a".repeat(51201));
await read("a".repeat(51201));
assert.match((await edit()).reason,/over 50 KB/,"an input Pi truncates asked for a full read");
fs.renameSync("a.txt","moved.txt");
assert.equal((await edit()).block,true);
fs.symlinkSync("moved.txt","a.txt");
assert.equal((await edit()).block,true);
assert.throws(() => ext({on(){}},{reviewInputs:{"b.txt":["../outside"]}}),/relative/);
await hooks.get("session_shutdown")({},ctx);
console.log("OK");
"""
        proc = self._node(script.replace("INDEX", json.dumps(self.index_url)).replace("PYTHON", json.dumps(sys.executable)),
                          cwd=repo, env={**env, "TZ_REVIEW_INPUTS": '{"b.txt":["a.txt"]}'})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(proc.stdout.strip(), "OK")

    def test_a_message_typed_in_the_window_is_saved_and_a_programs_is_not(self) -> None:
        _, repo, env, tz = self._repo()
        self.assertEqual(tz("dora", "prompts", "on", "--said", "yes").returncode, 0)
        proc = self._node(f"""
import ext from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const hooks = new Map();
ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent: "dora", command: {json.dumps(sys.executable)}, args: ["-m", "tz"] }});
const say = (text, mode, source) => hooks.get("input")({{ text, source }}, {{ cwd: process.cwd(), mode, sessionManager: {{ getSessionId: () => "c1" }} }});
say("typed", "tui", "interactive");
say("pi -p", "print", "interactive");
say("another extension", "tui", "extension");
""", cwd=repo, env={**env, "TZ_AGENT": "dora"})
        self.assertEqual(proc.returncode, 0, proc.stderr)  # node ends when the hooks it started have ended
        rows = [json.loads(line) for line in tz("dora", "prompts", "show", "--json").stdout.splitlines()]
        self.assertEqual([(r["text"], r["session"], r["harness"]) for r in rows], [("typed", "c1", "pi")])

    def test_a_new_direction_reaches_a_working_pi_and_wakes_an_idle_one(self) -> None:
        _, repo, env, tz = self._repo()
        for name in ("c.txt", "d.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
                fh.write("x\n")
        self.assertEqual(tz("carol", "put", "plan", "start").returncode, 0)
        steer = lambda text: f"""execFileSync({json.dumps(sys.executable)}, ["-m", "tz", "steer", {json.dumps(text)}], {{ env: {{ ...process.env, TZ_AGENT: "carol", TZ_SESSION: "s-carol" }}, stdio: "ignore" }});"""
        proc = self._node(f"""
import assert from "node:assert/strict";
import {{ execFileSync }} from "node:child_process";
import ext from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const hooks = new Map();
let woke;
const mail = new Promise((resolve) => (woke = resolve));
ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }}, sendMessage: (m, o) => woke([m, o]) }}, {{ agent: "dora", command: {json.dumps(sys.executable)}, args: ["-m", "tz"], timeoutMs: 10000 }});
const ctx = {{ cwd: process.cwd(), mode: "tui" }};
await hooks.get("before_agent_start")({{ prompt: "go" }}, ctx);
{steer("rename the cookie")}
const read = async (id, f) => {{ await hooks.get("tool_call")({{ toolName: "read", toolCallId: id, input: {{ path: f }} }}, ctx); return (await hooks.get("tool_result")({{ toolName: "read", toolCallId: id, content: [] }}))?.content?.map((c) => c.text).join("\\n") || ""; }};
const said = [await read("r1", "c.txt"), await read("r2", "d.txt"), (await hooks.get("tool_result")({{ toolCallId: "b1", content: [] }}))?.content?.[0].text || ""].join("\\n");
assert.equal(said.split("rename the cookie").length, 2, "said once: " + said);
hooks.get("agent_settled")({{}}, ctx);
await new Promise((resolve) => setTimeout(resolve, 3000));
{steer("drop the cookie")}
const [message, options] = await mail;
assert.match(message.content, /new direction.*drop the cookie/s);
assert.doesNotMatch(message.content, /rename the cookie/);
assert.equal(options.triggerTurn, true);
console.log("OK");
process.exit(0);
""", cwd=repo, env={**env, "TZ_AGENT": "dora", "TERM_SESSION_ID": "tab-1"})
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_finished_work_reaches_a_pi_that_edits_a_file_it_already_holds(self) -> None:
        tmp, repo, env, tz = self._repo()
        shim, calls = os.path.join(tmp, "tz_calls.py"), os.path.join(tmp, "calls.txt")
        with open(shim, "w", encoding="utf-8") as fh:  # the real tz, and a note of each call
            fh.write(f"import runpy, sys\nwith open({calls!r}, 'a') as f:\n    f.write(' '.join(sys.argv[1:]) + '\\n')\nsys.argv[0] = 'tz'\nrunpy.run_module('tz', run_name='__main__')\n")
        for name in ("c.txt", "d.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
                fh.write("x\n")
        self.assertEqual(tz("carol", "put", "plan", "start").returncode, 0)
        proc = self._node(f"""
import assert from "node:assert/strict";
import {{ execFileSync }} from "node:child_process";
import fs from "node:fs";
import ext from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const hooks = new Map();
ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent: "dora", command: {json.dumps(sys.executable)}, args: [{json.dumps(shim)}], timeoutMs: 10000 }});
const ctx = {{ cwd: process.cwd() }};
const pause = () => new Promise((resolve) => setTimeout(resolve, 1100)); // tz answered less than a second ago: no check
const run = async (toolName, toolCallId, input) => {{
  assert.equal(await hooks.get("tool_call")({{ toolName, toolCallId, input }}, ctx), undefined);
  await pause();
  return (await hooks.get("tool_result")({{ toolName, toolCallId, content: [{{ type: "text", text: "done" }}] }}))?.content?.map((c) => c.text).join("\\n") || "";
}};
const carol = (...args) => execFileSync({json.dumps(sys.executable)}, ["-m", "tz", ...args], {{ env: {{ ...process.env, TZ_AGENT: "carol", TZ_SESSION: "s-carol", TZ_HARNESS_PID: "" }}, stdio: "ignore" }});
await hooks.get("before_agent_start")({{ prompt: "go" }}, ctx);
assert.equal(await run("edit", "e1", {{ path: "c.txt" }}), "");
carol("claim", "d.txt", "tidy");
carol("done", "d.txt", "amounts are cents now, c.txt still prints dollars");
const log = {json.dumps(env["TZ_HOME"])};
const size = () => fs.readdirSync(log, {{ recursive: true }}).filter((f) => f.endsWith("log.jsonl")).reduce((sum, f) => sum + fs.statSync(`${{log}}/${{f}}`).size, 0); // a number: as text, "10012" is less than "9988"
const before = size();
assert.ok(before, "no log found");
const said = await run("edit", "e2", {{ path: "c.txt" }}); // its claim is fresh, so the edit itself asks tz nothing
assert.match(said, /^done\\ntz news: carol is done and names c\\.txt, which you hold: .*amounts are cents now/);
assert.equal(await run("bash", "b1", {{ command: "ls" }}), "", "said once");
carol("steer", "keep dollars");
assert.match(await run("bash", "b2", {{ command: "ls" }}), /tz news: new direction from carol: .*keep dollars/);
assert.equal(size() > before, true);
const quiet = size();
await run("bash", "b3", {{ command: "ls" }});
assert.equal(size(), quiet, "the check wrote to the log");
const calls = () => fs.readFileSync({json.dumps(calls)}, "utf8").split("\\n").filter((l) => l.includes("--news")).length;
const asked = calls();
assert.ok(asked > 0);
await run("bash", "b4", {{ command: "ls" }});
assert.equal(calls(), asked, "asked again though the log had not grown");
console.log("OK");
process.exit(0);
""", cwd=repo, env={**env, "TZ_AGENT": "dora"})
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_an_edit_claim_does_not_wait_behind_queued_reads(self) -> None:
        tmp, repo, env, tz = self._repo()
        shim = os.path.join(tmp, "slow_tz.py")
        with open(shim, "w", encoding="utf-8") as fh:  # the real tz, 1.5s slower per call
            fh.write("import runpy, sys, time\ntime.sleep(1.5)\nsys.argv[0] = 'tz'\nrunpy.run_module('tz', run_name='__main__')\n")
        for name in ("c.txt", "d.txt", "e.txt", "f.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
                fh.write("x\n")
        self.assertEqual(tz("carol", "claim", "--mode", "exclusive", "b.txt", "own b").returncode, 0)
        proc = self._node(f"""
import assert from "node:assert/strict";
import ext from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const hooks = new Map();
ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent: "dora", command: {json.dumps(sys.executable)}, args: [{json.dumps(shim)}], timeoutMs: 3000 }});  // one call (1.5s + startup) fits; the edit gets 2x: the read in flight and its claim, never 5 calls
const ctx = {{ cwd: process.cwd() }};
await hooks.get("before_agent_start")({{ prompt: "go" }}, ctx);
for (const [i, f] of ["c.txt", "d.txt", "e.txt", "f.txt"].entries()) await hooks.get("tool_call")({{ toolName: "read", toolCallId: "r" + i, input: {{ path: f }} }}, ctx);
const res = await hooks.get("tool_call")({{ toolName: "edit", toolCallId: "e1", input: {{ path: "b.txt" }} }}, ctx);
assert.equal(res?.block, true, "the edit of a held file went on");
assert.match(res.reason, /exclusive conflict: b\\.txt held by carol/);
console.log("OK");
process.exit(0);
""", cwd=repo, env={**env, "TZ_AGENT": "dora"})
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_an_edit_of_a_file_another_seat_holds_is_refused_like_the_claude_hook(self) -> None:
        _, repo, env, tz = self._repo()
        with open(os.path.join(repo, "c.txt"), "w", encoding="utf-8") as fh:
            fh.write("x\n")
        self.assertEqual(tz("carol", "claim", "c.txt", "own c").returncode, 0)  # a shared claim, not exclusive
        proc = self._node(f"""
import assert from "node:assert/strict";
import ext from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const hooks = new Map();
ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent: "dora", command: {json.dumps(sys.executable)}, args: ["-m", "tz"], timeoutMs: 10000 }});
const ctx = {{ cwd: process.cwd() }};
await hooks.get("before_agent_start")({{ prompt: "go" }}, ctx);
const res = await hooks.get("tool_call")({{ toolName: "edit", toolCallId: "e1", input: {{ path: "c.txt" }} }}, ctx);
assert.equal(res?.block, true, "the edit of a held file went on");
assert.match(res.reason, /c\\.txt held by carol \\(own c\\), so --solo took nothing/);
console.log("OK");
process.exit(0);
""", cwd=repo, env={**env, "TZ_AGENT": "dora"})
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)
        self.assertNotEqual(tz("carol", "claim", "--solo", "c.txt", "again").returncode, 3)  # dora took nothing, so carol is alone

    def test_the_python_fallback_does_not_run_a_tz_py_from_the_repo(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tzpi-") as tmp:
            py = os.path.join(tmp, "python3.12")
            with open(py, "w", encoding="utf-8") as fh:
                fh.write('#!/bin/sh\ncase "$*" in *"-m tz"*) echo "tz 2.1.0";; *) echo 3.12;; esac\n')
            os.chmod(py, os.stat(py).st_mode | stat.S_IXUSR)
            proc = self._node(f"""
import assert from "node:assert/strict";
import {{ resolveTzCommand }} from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
assert.deepEqual(resolveTzCommand({{}}, {{ PATH: {json.dumps(tmp)} }}).baseArgs, ["-P", "-m", "tz"]);
assert.deepEqual(resolveTzCommand({{}}, {{ PATH: "/nonexistent" }}).baseArgs, ["-P", "-m", "tz"]);
console.log("OK");
""")
            self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_a_python_without_tz_is_not_used_and_the_agent_is_told(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tzpi-") as tmp:
            py = os.path.join(tmp, "python3.12")
            with open(py, "w", encoding="utf-8") as fh:
                fh.write('#!/bin/sh\ncase "$*" in *"-m tz"*) echo "No module named tz" >&2; exit 1;; *) echo 3.12;; esac\n')
            os.chmod(py, os.stat(py).st_mode | stat.S_IXUSR)
            proc = self._node(f"""
import assert from "node:assert/strict";
import {{ resolveTzCommand }} from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const spec = resolveTzCommand({{}}, {{ PATH: {json.dumps(tmp)} }});
assert.match(spec.problem, /cannot import tz/);
assert.match(spec.problem, /TZ_BIN/);
console.log("OK");
""")
            self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_a_path_is_claimed_by_its_real_name(self) -> None:
        with tempfile.TemporaryDirectory(prefix="tzpi-") as tmp:
            os.makedirs(os.path.join(tmp, "real", "repo", "src"))
            with open(os.path.join(tmp, "real", "repo", "b.txt"), "w", encoding="utf-8") as fh:
                fh.write("x\n")
            os.symlink(os.path.join(tmp, "real"), os.path.join(tmp, "link"))
            real, link = os.path.join(tmp, "real", "repo"), os.path.join(tmp, "link", "repo")
            proc = self._node(f"""
import assert from "node:assert/strict";
import fs from "node:fs";
import {{ extractWritePath }} from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const at = (p, cwd) => extractWritePath({{ toolName: "edit", input: {{ path: p }} }}, cwd);
assert.equal(at({json.dumps(link + "/b.txt")}, {json.dumps(real)}), "b.txt");  // cwd by one name, the file by another
assert.equal(at({json.dumps(real + "/b.txt")}, {json.dumps(link)}), "b.txt");
assert.equal(at({json.dumps(link + "/src/new/file.txt")}, {json.dumps(real)}), "src/new/file.txt");  // not there yet
assert.equal(at("../elsewhere.txt", {json.dumps(real)}), "../elsewhere.txt");
if (fs.existsSync({json.dumps(real + "/B.TXT")})) assert.equal(at("B.TXT", {json.dumps(real)}), "b.txt");  // the disk ignores case
console.log("OK");
""")
            self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_shutdown_frees_only_the_files_this_session_claimed(self) -> None:
        _tmp, repo, env, _tz = self._repo()
        proc = self._node(f"""
import {{ spawnSync }} from "node:child_process";
import ext from {json.dumps("file://" + os.path.join(PI_DIR, "index.js"))};
const load = () => {{
  const hooks = new Map();
  ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent: "erin", command: {json.dumps(sys.executable)}, args: ["-m", "tz"], timeoutMs: 10000 }});
  return hooks;
}};
const ctx = {{ cwd: process.cwd() }};
const [one, two] = [load(), load()];  // two Pi sessions, one seat name
for (const [hooks, file] of [[one, "a.txt"], [two, "b.txt"]]) {{
  await hooks.get("before_agent_start")({{ prompt: "go" }}, ctx);
  await hooks.get("tool_call")({{ toolName: "edit", toolCallId: "e1", input: {{ path: file }} }}, ctx);
}}
await one.get("session_shutdown")({{}}, ctx);
// Pi is still running, as session two is: its files are held until it shuts down.
const take = (file) => spawnSync({json.dumps(sys.executable)}, ["-m", "tz", "claim", "--mode", "exclusive", "--", file, "take it"], {{ env: {{ ...process.env, TZ_AGENT: "carol" }}, encoding: "utf-8" }}).status;
console.log(JSON.stringify({{ b: take("b.txt"), a: take("a.txt") }}));
process.exit(0);
""", cwd=repo, env={**env, "TZ_AGENT": "erin"})
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout.strip().splitlines()[-1]), {"b": 3, "a": 0})  # session two still holds b.txt, session one gave a.txt back

    def test_a_pi_that_quits_closes_its_seat_unless_another_window_still_uses_it(self) -> None:
        _tmp, repo, env, tz = self._repo()
        script = """
import ext from INDEX;
import readline from "node:readline";
const hooks = new Map();
ext({ registerMcpServer() {}, on(e, fn) { hooks.set(e, fn); } }, { agent: "erin", command: PYTHON, args: ["-m", "tz"], timeoutMs: 10000 });
const ctx = { cwd: process.cwd() };
const lines = readline.createInterface({ input: process.stdin })[Symbol.asyncIterator]();
await hooks.get("before_agent_start")({ prompt: "go" }, ctx);
await hooks.get("tool_call")({ toolName: "edit", toolCallId: "e1", input: { path: process.argv[1] } }, ctx);
console.log("READY");
for (let next; !(next = await lines.next()).done; ) {
  await hooks.get("session_shutdown")({ reason: next.value }, ctx);
  console.log("DONE");
}
process.exit(0);
""".replace("INDEX", json.dumps(self.index_url)).replace("PYTHON", json.dumps(sys.executable))

        def window(path: str) -> subprocess.Popen[str]:
            proc = subprocess.Popen([self.node, "--input-type=module", "-e", script, path], cwd=repo, env={**env, "TZ_AGENT": "erin"}, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, encoding="utf-8")
            self.addCleanup(lambda: (proc.kill(), proc.communicate()))
            self.assertEqual(proc.stdout.readline().strip(), "READY")  # type: ignore[union-attr]
            return proc

        def end(proc: subprocess.Popen[str], reason: str) -> str:
            proc.stdin.write(reason + "\n"), proc.stdin.flush()  # type: ignore[union-attr]
            self.assertEqual(proc.stdout.readline().strip(), "DONE")  # type: ignore[union-attr]
            deadline = time.monotonic() + 3  # the hook may outlive the second Pi gives it
            while time.monotonic() < deadline and "erin is closed" not in (said := tz("carol", "send", "erin", "more to review").stderr):
                time.sleep(0.2)
            return said

        one, two = window("a.txt"), window("b.txt")
        self.assertNotIn("is closed", end(one, "quit"))  # window two still holds b.txt
        self.assertNotIn("is closed", end(two, "reload"))  # the same session goes on
        self.assertEqual(tz("erin", "claim", "c.txt", "by hand").returncode, 0)  # a claim with no process behind it: it may be another window's
        self.assertNotIn("is closed", end(two, "quit"))
        self.assertEqual(tz("erin", "done", "c.txt").returncode, 0)
        tz("erin", "recv", "--all")
        # another window of the seat waits for mail as Pi does: both windows' waits use the same mark
        wait = subprocess.Popen([sys.executable, "-m", "tz", "hook", "--wake"], cwd=repo, env={**env, "TZ_AGENT": "erin"}, stdin=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(lambda: (wait.kill(), wait.wait(), wait.stderr.close()))
        wait.stdin.write(json.dumps({"hook_event_name": "Stop", "harness": "pi", "session_id": "erin", "cwd": repo})), wait.stdin.close()  # type: ignore[union-attr]
        time.sleep(1.5)
        three = window("a.txt")
        self.assertNotIn("is closed", end(three, "quit"))
        self.assertEqual(wait.wait(timeout=20), 2)
        self.assertIn("more to review", wait.stderr.read())  # it was left waiting, so the mail reached it
        self.assertIn("erin is closed (left: session ended (quit))", end(window("a.txt"), "quit"))


if __name__ == "__main__":
    unittest.main()
