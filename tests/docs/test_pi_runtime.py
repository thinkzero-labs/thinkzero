"""@thinkzero/pi run under node against a real daemon. Kept out of test_docs: these take 25 s and every docs edit runs that one."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from collections.abc import Callable
from unittest import mock

from tests.docs.test_docs import PI_DIR, SRC_DIR


class TestPiExtensionRuntime(unittest.TestCase):
    """The extension under node, against a real daemon in a scratch home. Node plays Pi: it fires Pi's events in Pi's order."""

    def setUp(self) -> None:
        self.node = shutil.which("node")
        if not self.node or not shutil.which("git"):
            self.skipTest("node or git is not on PATH")
        self.enterContext(mock.patch.dict(os.environ))
        for name in ("TZ_HOME", "TZ_FLEET_HOME", "TZ_SOCKET", "TZ_FLEET", "TZ_BIN", "TZ_AGENT", "TZ_SEAT_FILE", "TZ_HARNESS_PID", "TZ_CLAIM_MODE", "TZ_CLAIM_INTENT", "TZ_TRACK_WRITES", "TZ_TRACK_READS", "TZ_READ_TTL"):
            os.environ.pop(name, None)
        self.index_url = "file://" + os.path.join(PI_DIR, "index.js")

    def _node(self, script: str, **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.run([self.node, "--input-type=module", "-e", script], capture_output=True, text=True, encoding="utf-8", check=False, timeout=60, **kwargs)  # type: ignore[call-overload]

    def _repo(self) -> tuple[str, str, dict[str, str], Callable[..., subprocess.CompletedProcess[str]]]:
        """A git repo with a.txt and b.txt, a scratch tz home, and `tz` run in that repo as a named agent."""
        from tz.daemon.autostart import resolve_repo_fleet
        from tz.daemon.lifecycle import stand_stop

        tmp = self.enterContext(tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzpi-"))
        repo, home = os.path.join(tmp, "repo"), os.path.join(tmp, "home")
        os.makedirs(repo)
        os.makedirs(home)
        for args in (["init", "-q"], ["config", "user.email", "t@example.com"], ["config", "user.name", "t"]):
            subprocess.check_call(["git", "-C", repo, *args])
        for name in ("a.txt", "b.txt"):
            with open(os.path.join(repo, name), "w", encoding="utf-8") as fh:
                fh.write("x\n")
        subprocess.check_call(["git", "-C", repo, "add", "."])
        subprocess.check_call(["git", "-C", repo, "commit", "-qm", "init"])
        env = {**os.environ, "PYTHONPATH": SRC_DIR, "TZ_HOME": home}

        def tz(agent: str, *args: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run([sys.executable, "-m", "tz", *args], cwd=repo, env={**env, "TZ_AGENT": agent}, capture_output=True, text=True, encoding="utf-8", timeout=20)

        self.addCleanup(lambda: stand_stop(resolve_repo_fleet(repo)[0], home=home, wait=10))
        return tmp, repo, env, tz

    def test_registers_the_relay_and_reads_tool_paths(self) -> None:
        proc = self._node(f"""
import assert from "node:assert/strict";
import thinkzeroExtension, {{ extractReadPath, extractWritePath, readInterestText, resolveTzCommand }} from {json.dumps(self.index_url)};

assert.deepEqual(resolveTzCommand({{ bin: "/opt/bin/tz" }}), {{ command: "/opt/bin/tz", baseArgs: [] }});
const servers = new Map();
const hooks = new Map();
thinkzeroExtension({{ registerMcpServer(name, spec) {{ servers.set(name, spec); }}, on(event, fn) {{ hooks.set(event, fn); }} }}, {{ fleet: "demo", bin: "/opt/bin/tz", agent: "amy" }});
const spec = servers.get("tz");
assert.equal(spec.command, "/opt/bin/tz");
assert.deepEqual(spec.args, ["relay", "--fleet", "demo"]);
assert.deepEqual([spec.exposure, spec.timeout, spec.env.TZ_AGENT], ["direct", 120, "amy"]);
assert.deepEqual([...hooks.keys()], ["input", "before_agent_start", "agent_settled", "session_shutdown", "tool_call", "tool_result"]);

assert.equal(extractWritePath({{ toolName: "read", input: {{ path: "a.py" }} }}), null);
assert.equal(extractWritePath({{ toolName: "edit", input: {{ path: "/repo/src/a.py" }} }}, "/repo"), "src/a.py");
assert.equal(extractWritePath({{ toolName: "write", input: {{ path: "/elsewhere/a.py" }} }}, "/repo"), "/elsewhere/a.py");
assert.equal(extractWritePath({{ toolName: "write", input: {{ path: "@src/a.py" }} }}, "/repo"), "src/a.py");  // Pi's tools strip the @ too

// Read interest is for files of this repo, under one name however the path was spelled.
assert.equal(extractReadPath({{ toolName: "edit", input: {{ path: "a.py" }} }}, "/repo"), null);
assert.equal(extractReadPath({{ toolName: "read", input: {{ path: "/repo/src/a.py" }} }}, "/repo"), "src/a.py");
assert.equal(extractReadPath({{ toolName: "read", input: {{ path: "./src/../src/a.py" }} }}, "/repo"), "src/a.py");
assert.equal(extractReadPath({{ toolName: "read", input: {{ path: "/etc/hosts" }} }}, "/repo"), null);
assert.equal(extractReadPath({{ toolName: "read", input: {{ path: "../x.py" }} }}, "/repo"), null);
// tz calls every holder of `read:<path>` "editing". A reader is told who only read the file and who edited it, and no more.
const printed = [
  "overlap: amy is editing read:$&.py (pi read: fix it (pi edit: no)), active 5s ago. Wait: tz wait 'read:$&.py'  Ask: tz ask amy 'are you done with read:$&.py?'",
  "overlap: ben is editing read:$&.py in /wt/x (pi edit: add b), active 1m ago. Wait: tz wait 'read:$&.py'  Ask: tz ask ben 'are you done with read:$&.py?'",
  "not exclusive: both of you may edit read:$&.py. Agree who goes first.",
].join("\\n");
const told = ["tz: amy is reading $&.py (fix it (pi edit: no)), 5s ago.", "tz: ben is editing $&.py in /wt/x (add b), 1m ago."].join("\\n");
assert.equal(readInterestText(printed, "$&.py"), told);
assert.equal(readInterestText(printed, "$&.py", true), told + " More: tz get '$&.py'");  // only when a note about the file is on record
assert.equal(readInterestText("overlap: cy holds read:a.py now", "a.py"), "overlap: cy holds read:a.py now");  // a line tz does not print today is passed on
assert.equal(readInterestText("ok claim read:a.py agent=amy ttl=60s", "a.py"), "");

// One seat per session: a `tz` the agent runs in Pi's bash tool acts as the seat that holds the claims.
const load = (opts) => thinkzeroExtension({{ registerMcpServer(name, spec) {{ servers.set(name, spec); }}, on() {{}} }}, {{ bin: "/opt/bin/tz", ...opts }});
assert.equal(process.env.TZ_AGENT, "amy");
delete process.env.TZ_AGENT;
load({{}});  // no seat given: the session names itself
assert.equal(process.env.TZ_AGENT, `pi-${{process.pid}}`);
assert.equal(servers.get("tz").env.TZ_AGENT, `pi-${{process.pid}}`);
Object.assign(process.env, {{ TZ_AGENT: "pi-1", TZ_HARNESS_PID: "1" }});  // started from another Pi's bash tool
load({{}});
assert.equal(process.env.TZ_AGENT, `pi-${{process.pid}}`);  // not the parent's seat, or quitting would free the parent's files
console.log("OK");
""")
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_a_slow_or_missing_tz_never_blocks_an_edit_or_a_read(self) -> None:
        proc = self._node(f"""
import assert from "node:assert/strict";
import thinkzeroExtension from {json.dumps(self.index_url)};
const ctx = {{ cwd: process.cwd() }};
const edit = {{ toolName: "edit", toolCallId: "c1", input: {{ path: "a.txt" }} }};
for (const opts of [
  {{ command: {json.dumps(sys.executable)}, args: ["-c", "import time; time.sleep(30)"] }},  // a tz that hangs
  {{ bin: "/nonexistent/tz" }},
]) {{
  const hooks = new Map();
  thinkzeroExtension({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ ...opts, agent: "amy", timeoutMs: 200 }});
  const t0 = Date.now();
  assert.equal(await hooks.get("before_agent_start")({{ prompt: "go" }}, ctx), undefined);
  assert.equal(await hooks.get("tool_call")(edit, ctx), undefined);
  assert.equal(await hooks.get("tool_result")({{ toolCallId: "c1", content: [] }}), undefined);
  assert.equal(await hooks.get("tool_call")({{ toolName: "read", toolCallId: "r1", input: {{ path: "b.txt" }} }}, ctx), undefined);
  assert.equal(await hooks.get("tool_result")({{ toolCallId: "r1", content: [] }}), undefined);  // the read's result is not changed
  assert.ok(Date.now() - t0 < 5000, `waited ${{Date.now() - t0}}ms on a dead tz`);
}}
console.log("OK");
""")
        self.assertEqual((proc.returncode, proc.stdout.strip()), (0, "OK"), proc.stderr)

    def test_claims_on_edit_shows_a_shared_file_blocks_an_exclusive_one_and_frees_on_exit(self) -> None:
        tmp, repo, env, tz = self._repo()
        agent_dir = os.path.join(tmp, "pi-agent")
        # The real tz behind a shim that lists each call, so the test can count the claims one session made.
        calls, shim = os.path.join(tmp, "calls.jsonl"), os.path.join(tmp, "tz_logged.py")
        with open(shim, "w", encoding="utf-8") as fh:
            fh.write("import json, os, runpy, sys\n"
                     "with open(os.environ['TZ_CALL_LOG'], 'a', encoding='utf-8') as fh:\n"
                     "    fh.write(json.dumps(sys.argv[1:]) + '\\n')\n"
                     "sys.argv[0] = 'tz'\n"
                     "runpy.run_module('tz', run_name='__main__')\n")
        env["TZ_CALL_LOG"] = calls

        self.assertEqual(tz("alice", "claim", "a.txt", "rewrite the greeting").returncode, 0)
        self.assertEqual(tz("alice", "claim", "b.txt", "--mode", "exclusive", "own b").returncode, 0)

        # The installer writes one file into a Pi agent folder. `--mode exclusive` makes that Pi's claims block others.
        installer = os.path.join(PI_DIR, "bin", "install.js")
        res = subprocess.run([self.node, installer, "--dir", agent_dir, "--mode", "exclusive"], capture_output=True, text=True, encoding="utf-8", check=False)
        self.assertEqual(res.returncode, 0, res.stderr)
        installed = os.path.join(agent_dir, "extensions", "tz.js")

        pi = f"""
import {{ execFileSync }} from "node:child_process";
import readline from "node:readline";
import bobExt from {json.dumps(self.index_url)};
import xenaExt from {json.dumps("file://" + installed)};
const load = (ext, agent, more = {{}}) => {{
  const hooks = new Map();
  ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent, command: {json.dumps(sys.executable)}, args: ["-m", "tz"], timeoutMs: 10000, ...more }});
  return hooks;
}};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const ctx = {{ cwd: process.cwd() }};
const bob = load(bobExt, "bob", {{ solo: false }});  // the shared story below; solo, the default, refuses a.txt as the hook does
const xena = load(xenaExt, "xena");
const out = {{}};
out.start = await bob.get("before_agent_start")({{ messageType: "user", prompt: "add a footer\\nand keep the header" }}, ctx);
out.shared = await bob.get("tool_call")({{ toolName: "edit", toolCallId: "c1", input: {{ path: process.cwd() + "/a.txt" }} }}, ctx);
out.sharedResult = await bob.get("tool_result")({{ toolCallId: "c1", content: [{{ type: "text", text: "edit applied" }}] }});
out.blocked = await bob.get("tool_call")({{ toolName: "write", toolCallId: "c2", input: {{ path: "b.txt" }} }}, ctx);
out.clean = await bob.get("tool_call")({{ toolName: "write", toolCallId: "c3", input: {{ path: "new.txt" }} }}, ctx);
out.cleanResult = await bob.get("tool_result")({{ toolCallId: "c3", content: [] }});
out.xena = await xena.get("tool_call")({{ toolName: "write", toolCallId: "x1", input: {{ path: "x.txt" }} }}, ctx);
out.failed = await bob.get("tool_call")({{ toolName: "edit", toolCallId: "c4", input: {{ path: "a.txt" }} }}, ctx);
out.failedResult = await bob.get("tool_result")({{ toolCallId: "c4", content: [], isError: true }});

// lou: when a claim is trusted and when it is made again. His tz lists its calls and his claims live 4 seconds.
// He trusts a claim for half its ttl, counted from when the claim call started, so a slow runner needs the room.
const lou = load(bobExt, "lou", {{ args: [{json.dumps(shim)}], claimTtl: 4 }});
const write = () => lou.get("tool_call")({{ toolName: "write", toolCallId: "w", input: {{ path: "l.txt" }} }}, ctx);
await write();
await write();  // held a moment ago: no second claim
// The edit claim also marks `read:l.txt`, after the edit has started. Lou's own tz comes a model turn later, so wait for the mark.
const top = () => {{ try {{ return execFileSync({json.dumps(sys.executable)}, ["-m", "tz", "world", "--screen"], {{ env: {{ ...process.env, TZ_AGENT: "carol" }}, encoding: "utf-8", stdio: ["ignore", "pipe", "ignore"] }}); }} catch {{ return ""; }} }};
for (let i = 0; i < 50 && !top().includes("pi edit: edit l.txt"); i++) await sleep(100);
execFileSync({json.dumps(sys.executable)}, ["-m", "tz", "done", "step one"], {{ env: {{ ...process.env, TZ_AGENT: "lou" }}, stdio: "ignore" }});
await lou.get("tool_call")({{ toolName: "bash", toolCallId: "b", input: {{ command: "tz done 'step one'" }} }}, ctx);
await write();  // he freed his files from bash: claim again
await sleep(4200);
await lou.get("before_agent_start")({{ prompt: "next" }}, ctx);
await write();  // the claim lapsed while he was idle: claim again
console.log(JSON.stringify(out, (k, v) => v === undefined ? null : v));
const lines = readline.createInterface({{ input: process.stdin }})[Symbol.asyncIterator]();
await lines.next();  // the test looks at the fleet while this Pi is still alive
await bob.get("session_shutdown")({{ reason: "quit" }}, ctx);
console.log("QUIT");
await lines.next();
process.exit(0);
"""
        proc = subprocess.Popen([self.node, "--input-type=module", "-e", pi], cwd=repo, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8")
        self.addCleanup(lambda: (proc.kill(), proc.communicate()))
        first = proc.stdout.readline()  # type: ignore[union-attr]
        self.assertTrue(first.strip(), "the Pi stand-in printed nothing")
        out = json.loads(first)

        # a.txt is shared: the edit runs, and the tool result tells bob who holds it and why
        self.assertIsNone(out["shared"])
        kept, told = out["sharedResult"]["content"]
        self.assertEqual(kept["text"], "edit applied")
        self.assertIn("tz conflict on a.txt. This edit was applied.", told["text"])
        self.assertIn("overlap: alice is editing a.txt (rewrite the greeting)", told["text"])
        self.assertIn("tz ask alice", told["text"])
        # b.txt is held exclusively: the write is blocked with the conflict as the reason
        self.assertIs(out["blocked"]["block"], True)
        self.assertIn("exclusive conflict: b.txt held by alice", out["blocked"]["reason"])
        # a free file: no block, nothing added to the result
        self.assertEqual((out["clean"], out["cleanResult"], out["xena"]), (None, None, None))
        # an edit that failed is not reported as applied
        self.assertIn("tz conflict on a.txt. This edit failed.", out["failedResult"]["content"][0]["text"])
        with open(calls, encoding="utf-8") as fh:
            claimed = [json.loads(line)[-2:] for line in fh if json.loads(line)[0] == "claim"]
        self.assertEqual([call for call in claimed if call[0] == "l.txt"], [["l.txt", "pi: edit l.txt"]] * 2 + [["l.txt", "pi: next"]], claimed)
        # each edit claim also marks `read:l.txt`, which is where a later reader looks
        self.assertEqual([call for call in claimed if call[0] != "l.txt"][:2], [["read:l.txt", "pi edit: edit l.txt"]] * 2, claimed)

        # the other side: bob's intent is the first line of his prompt, and xena's hold is exclusive
        seen = tz("carol", "claim", "new.txt", "look")
        self.assertEqual(seen.returncode, 3, seen.stdout + seen.stderr)
        self.assertIn("overlap: bob is editing new.txt (pi: add a footer)", seen.stdout)
        refused = tz("carol", "claim", "x.txt", "look")
        self.assertEqual(refused.returncode, 3)
        self.assertIn("exclusive conflict: x.txt held by xena", refused.stderr)
        # alice's next run starts with the news
        news = tz("alice", "brief")
        self.assertIn("overlap bob also holds a.txt", news.stdout)

        # bob quits: tz done frees his files while his process is still alive
        proc.stdin.write("quit\n")  # type: ignore[union-attr]
        proc.stdin.flush()  # type: ignore[union-attr]
        self.assertEqual(proc.stdout.readline().strip(), "QUIT")  # type: ignore[union-attr]
        self.assertEqual(tz("carol", "done", "looked").returncode, 0)
        free = tz("carol", "claim", "new.txt", "look again")
        self.assertEqual(free.returncode, 0, free.stdout + free.stderr)

    def test_a_read_tells_the_second_reader_who_is_on_the_file_and_holds_off_nobody(self) -> None:
        _tmp, repo, env, tz = self._repo()
        self.assertEqual(tz("carol", "put", "status/carol", "up").returncode, 0)  # the daemon is up before Pi asks it anything
        pi = f"""
import {{ spawnSync }} from "node:child_process";
import {{ mkdirSync, writeFileSync }} from "node:fs";
import ext from {json.dumps(self.index_url)};
const load = (agent, more = {{}}) => {{
  const hooks = new Map();
  ext({{ registerMcpServer() {{}}, on(e, fn) {{ hooks.set(e, fn); }} }}, {{ agent, command: {json.dumps(sys.executable)}, args: ["-m", "tz"], timeoutMs: 10000, ...more }});
  return hooks;
}};
const ctx = {{ cwd: process.cwd() }};
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const tz = (...args) => spawnSync({json.dumps(sys.executable)}, ["-m", "tz", ...args], {{ env: {{ ...process.env, TZ_AGENT: "carol" }}, encoding: "utf-8" }});
const until = async (what) => {{ for (let i = 0; i < 50 && !what(); i++) await sleep(100); }};
const hot = () => JSON.parse(tz("world", "--json").stdout).hot_files;
const read = async (who, id, file) => {{
  const call = await who.get("tool_call")({{ toolName: "read", toolCallId: id, input: {{ path: file }} }}, ctx);
  const res = await who.get("tool_result")({{ toolCallId: id, content: [{{ type: "text", text: "x" }}] }});
  return call || (res ? res.content.map((c) => c.text) : null);
}};
const [amy, ben, cy, dan] = [load("amy"), load("ben"), load("cy"), load("dan", {{ readTtl: 3 }})];
await amy.get("before_agent_start")({{ prompt: "fix the header\\nthen the footer" }}, ctx);
await ben.get("before_agent_start")({{ prompt: "fix the header" }}, ctx);
const out = {{}};
out.first = await read(amy, "r1", "a.txt");
out.second = await read(ben, "r1", process.cwd() + "/a.txt");
out.other = await read(ben, "r2", "b.txt");
out.again = await read(ben, "r3", "a.txt");
// Two readers are on a.txt. Neither holds off an editor, not even one who wants the file alone.
out.exclusive = tz("claim", "--mode", "exclusive", "--", "a.txt", "take it").status;
tz("done", "a.txt", "gave it back");
out.edit = await amy.get("tool_call")({{ toolName: "edit", toolCallId: "e1", input: {{ path: "a.txt" }} }}, ctx);
await until(() => tz("world", "--screen").stdout.includes("pi edit: "));
tz("put", "contract/header", "the header is one line", "--about", "a.txt");  // now there is something to look up
out.afterEdit = await read(cy, "r1", "a.txt");
// A folder is not a file. To tz it covers every file under it, so cy's read of it must leave no trace.
mkdirSync("d");
writeFileSync("c.txt", "x");
out.folder = await read(cy, "r2", "d");
// dan's read interest lasts 3 seconds, long enough to see it on a slow runner. His next tool call after that gives it back.
out.dan = await read(dan, "r1", "c.txt");
out.danHeld = hot().includes("dan:read:c.txt");
await sleep(3200);
await dan.get("tool_call")({{ toolName: "bash", toolCallId: "b1", input: {{ command: "ls" }} }}, ctx);
await until(() => !hot().includes("dan:read:c.txt"));
await ben.get("session_shutdown")({{ reason: "quit" }}, ctx);  // ben only read
out.hot = hot().sort();
console.log(JSON.stringify(out, (k, v) => v === undefined ? null : v));
"""
        proc = self._node(pi, cwd=repo, env=env)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        out = json.loads(proc.stdout)
        # the first reader, a file nobody else is on, and a second read of the same file: nothing is added
        self.assertEqual((out["first"], out["other"], out["again"], out["dan"], out["folder"]), (None, None, None, None, None))
        kept, told = out["second"]
        self.assertEqual(kept, "x")
        # who, reading or editing, their intent, how long ago, and where to look. No advice.
        self.assertRegex(told, r"\Atz: amy is reading a\.txt \(fix the header\), \d+s ago\.\Z")  # no note on a.txt yet, so no pointer
        self.assertEqual((out["exclusive"], out["edit"]), (0, None))
        # after amy's edit a new reader is told she is editing, and that ben has only read
        self.assertIn("tz: amy is editing a.txt (fix the header), ", out["afterEdit"][1])
        self.assertIn("tz: ben is reading a.txt (fix the header), ", out["afterEdit"][1])
        self.assertEqual(out["afterEdit"][1].count("More: tz get a.txt"), 1)
        self.assertTrue(out["danHeld"])
        self.assertEqual(out["hot"], ["amy:a.txt", "amy:read:a.txt", "cy:read:a.txt"])
