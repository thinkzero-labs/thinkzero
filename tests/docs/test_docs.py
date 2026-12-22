"""Executable verification suite for Thinkzero docs, SVGs, @thinkzero/pi, MCP registry & Claude plugin."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
import types
import unittest
import xml.etree.ElementTree as ET
from collections.abc import Callable
from unittest import mock

import tz
from tz import CollisionRules, Fleet
from tz.__main__ import build_parser
from tz.face import make_invite, serve

REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
SRC_DIR = os.path.join(REPO_ROOT, "src")
DOCS_DIR = os.path.join(REPO_ROOT, "docs")
PI_DIR = os.path.join(REPO_ROOT, "packages", "pi-extension")

REQUIRED_DOCS = (
    os.path.join(REPO_ROOT, "README.md"),
    os.path.join(DOCS_DIR, "PROTOCOL.md"),
    os.path.join(DOCS_DIR, "ARCHITECTURE.md"),
    os.path.join(DOCS_DIR, "operations.md"),
)


def _extract_python_blocks(md_text: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"```python\n(.*?)```", md_text, flags=re.DOTALL)]


def _extract_sh_blocks(md_text: str) -> list[str]:
    return [m.group(1) for m in re.finditer(r"```sh\n(.*?)```", md_text, flags=re.DOTALL)]


def _extract_svg_blocks(md_text: str) -> list[str]:
    return [m.group(0) for m in re.finditer(r'<svg\b[^>]*class="[^"]*\bdg\b[^"]*"[^>]*>.*?</svg>', md_text, flags=re.DOTALL)]


def _make_optional_shims() -> dict[str, types.ModuleType]:
    """Minimal in-memory shims for optional external libraries (langgraph, verifiers) if absent."""
    shims: dict[str, types.ModuleType] = {}

    if "langgraph" not in sys.modules:
        lg = types.ModuleType("langgraph")
        lg_graph = types.ModuleType("langgraph.graph")
        END = "__end__"

        class StateGraph:
            def __init__(self, _state_type=dict):
                self._nodes: dict[str, object] = {}
                self._edges: dict[str, str] = {}
                self._entry: str | None = None

            def add_node(self, name: str, fn):
                self._nodes[name] = fn

            def set_entry_point(self, name: str):
                self._entry = name

            def add_edge(self, src: str, dst: str):
                self._edges[src] = dst

            def compile(self):
                nodes, edges, entry = dict(self._nodes), dict(self._edges), self._entry

                class _Compiled:
                    def invoke(self, state: dict) -> dict:
                        cur = entry
                        out = dict(state)
                        while cur and cur != END:
                            out = nodes[cur](out)  # type: ignore[operator]
                            cur = edges.get(cur, END)
                        return out

                return _Compiled()

        lg_graph.StateGraph = StateGraph  # type: ignore[attr-defined]
        lg_graph.END = END  # type: ignore[attr-defined]
        lg.graph = lg_graph  # type: ignore[attr-defined]
        shims["langgraph"] = lg
        shims["langgraph.graph"] = lg_graph

    if "verifiers" not in sys.modules:
        vf = types.ModuleType("verifiers")

        class Rubric:
            def __init__(self, funcs=None):
                self.funcs = list(funcs or [])

        vf.Rubric = Rubric  # type: ignore[attr-defined]
        shims["verifiers"] = vf

    return shims


class TestPackagingAndManifests(unittest.TestCase):
    def test_every_version_copy_matches_tz_version(self) -> None:
        done = subprocess.run([sys.executable, os.path.join(REPO_ROOT, "tools", "bump_version.py"), "--check"],
                              capture_output=True, text=True, timeout=30)
        self.assertEqual(done.returncode, 0, "run python3 tools/bump_version.py <version>:\n" + done.stderr)

    def test_server_json_mcp_registry_schema(self) -> None:
        path = os.path.join(REPO_ROOT, "server.json")
        self.assertTrue(os.path.isfile(path), "missing root server.json")
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)

        self.assertEqual(data["name"], "io.github.thinkzero-labs/tz")
        self.assertIsInstance(data["description"], str)
        self.assertLessEqual(len(data["description"]), 100, "MCP registry description must be <= 100 chars")
        self.assertGreater(len(data["description"]), 10)
        self.assertIn("$schema", data)

        pkgs = data.get("packages") or []
        self.assertGreaterEqual(len(pkgs), 1)
        pypi = next((p for p in pkgs if p.get("registryType") == "pypi"), None)
        self.assertIsNotNone(pypi, "server.json must declare a pypi package")
        assert pypi is not None
        self.assertEqual(pypi["identifier"], "thinkzero")
        self.assertEqual(pypi["transport"]["type"], "stdio")
        arg_vals = [a.get("value") or a.get("name") for a in pypi.get("packageArguments", [])]
        self.assertIn("relay", arg_vals)
        self.assertFalse(any(a.get("name") == "--fleet" for a in pypi.get("packageArguments", [])), "the relay picks the repo fleet")

    def test_claude_plugin_and_marketplace_manifests(self) -> None:
        plugin_path = os.path.join(REPO_ROOT, ".claude-plugin", "plugin.json")
        market_path = os.path.join(REPO_ROOT, ".claude-plugin", "marketplace.json")
        self.assertTrue(os.path.isfile(plugin_path))
        self.assertTrue(os.path.isfile(market_path))

        with open(plugin_path, encoding="utf-8") as fh:
            plugin = json.load(fh)
        self.assertEqual(plugin["name"], "tz")
        self.assertEqual(plugin["license"], "Apache-2.0")
        tz_mcp = plugin["mcpServers"]["tz"]
        self.assertEqual(tz_mcp["command"], "tz")
        self.assertEqual(tz_mcp["args"], ["relay"])
        from tz.hooks.install import claude_hooks

        self.assertNotIn("hooks", plugin)  # Codex reads only the file, and Claude Code would run both
        with open(os.path.join(REPO_ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
            hooks = json.load(fh)["hooks"]
        for entry in (e for entries in hooks.values() for e in entries):
            for hook in entry["hooks"]:
                hook["command"] = hook["command"].removeprefix('[ -z "$CLAUDE_CODE_SESSION_ID" ] || exit 0; ')
                self.assertTrue(hook["command"].startswith("command -v tz >/dev/null 2>&1 || "))  # quiet where tz is not installed
                hook["command"] = hook["command"].rpartition("; exec ")[2]  # exec: the mail wait watches its parent, the harness
        self.assertTrue(hooks["Stop"][1]["hooks"][0].pop("async"))  # Codex's word for a background hook
        edit = hooks["PreToolUse"][0]  # Codex and Grok Build also edit with apply_patch and from the shell, and Grok gets its brief with the first call
        self.assertEqual([e.pop("matcher") for e in hooks["PreToolUse"]], ["Edit|Write|apply_patch", "Bash", "read_file|list_dir"])
        self.assertEqual(hooks["PreToolUse"], [edit] * 3)
        hooks["PreToolUse"] = [edit]
        same = claude_hooks({}, "tz hook")
        del same["PreToolUse"][0]["matcher"]
        self.assertEqual(hooks, same)  # beyond that, the plugin guards a repo the way tz init does

        with open(market_path, encoding="utf-8") as fh:
            market = json.load(fh)
        self.assertEqual(market["name"], "thinkzero")
        entries = market.get("plugins") or []
        self.assertTrue(any(p.get("name") == "tz" and p.get("source") == "./" for p in entries))

    def test_pyproject_and_readme_packaging(self) -> None:
        with open(os.path.join(REPO_ROOT, "pyproject.toml"), "rb") as fh:
            pyproj = tomllib.load(fh)
        proj = pyproj["project"]
        self.assertEqual(proj["name"], "thinkzero")
        self.assertEqual(proj["dynamic"], ["version"])
        self.assertEqual(pyproj["tool"]["setuptools"]["dynamic"]["version"], {"attr": "tz.__version__"})
        self.assertEqual(proj["dependencies"], [])
        self.assertEqual(proj["scripts"]["tz"], "tz.__main__:main")
        self.assertEqual(proj["scripts"]["thinkzero"], "tz.__main__:main")

        with open(os.path.join(REPO_ROOT, "README.md"), encoding="utf-8") as fh:
            readme = fh.read()
        self.assertIn("mcp-name: io.github.thinkzero-labs/tz", readme)

    def test_pi_extension_package_json_zero_deps(self) -> None:
        pkg_path = os.path.join(PI_DIR, "package.json")
        self.assertTrue(os.path.isfile(pkg_path))
        with open(pkg_path, encoding="utf-8") as fh:
            pkg = json.load(fh)

        self.assertEqual(pkg["name"], "@thinkzero/pi")
        self.assertEqual(pkg["license"], "Apache-2.0")
        self.assertEqual(pkg["main"], "index.js")
        self.assertEqual(pkg["types"], "index.d.ts")
        self.assertEqual(pkg["bin"]["tz-pi-install"], "./bin/install.js")
        self.assertFalse(pkg.get("dependencies"), "@thinkzero/pi must have zero external runtime dependencies")
        self.assertFalse(pkg.get("devDependencies"), "@thinkzero/pi must have zero external dev dependencies")

        for rel in ("index.js", "index.d.ts", "bin/install.js", "README.md"):
            self.assertTrue(os.path.isfile(os.path.join(PI_DIR, rel)), f"missing packages/pi-extension/{rel}")

    def test_package_readmes_use_absolute_links(self) -> None:
        # PyPI and npm show these READMEs away from the repo, where a relative link or image is a dead route.
        blob = "https://github.com/thinkzero-labs/thinkzero/blob/main/"
        raw = "https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/"
        targets = re.compile(r'\]\(\s*<?([^)\s>]+)|(?:src|href|srcset)\s*=\s*"([^"]+)"|^\s*\[[^\]]+\]:\s*(\S+)', re.M)
        for readme in (os.path.join(REPO_ROOT, "README.md"), os.path.join(PI_DIR, "README.md")):
            with open(readme, encoding="utf-8") as fh:
                text = fh.read()
            urls = [u.strip().split()[0] for m in targets.finditer(text) for g in m.groups() if g for u in g.split(",") if u.strip()]
            self.assertTrue(urls or readme.startswith(PI_DIR), readme)
            for url in urls:
                with self.subTest(readme=os.path.relpath(readme, REPO_ROOT), url=url):
                    self.assertRegex(url, r"^(https?:|mailto:|#)", "use an absolute URL: PyPI and npm cannot follow a relative one")
                    for prefix in (blob, raw):
                        if url.startswith(prefix):
                            path = url[len(prefix):].split("#")[0]
                            self.assertTrue(os.path.exists(os.path.join(REPO_ROOT, path)), f"{url} names no file in the repo")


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
  assert.equal(hooks.get("tool_result")({{ toolCallId: "c1", content: [] }}), undefined);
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
out.sharedResult = bob.get("tool_result")({{ toolCallId: "c1", content: [{{ type: "text", text: "edit applied" }}] }});
out.blocked = await bob.get("tool_call")({{ toolName: "write", toolCallId: "c2", input: {{ path: "b.txt" }} }}, ctx);
out.clean = await bob.get("tool_call")({{ toolName: "write", toolCallId: "c3", input: {{ path: "new.txt" }} }}, ctx);
out.cleanResult = bob.get("tool_result")({{ toolCallId: "c3", content: [] }});
out.xena = await xena.get("tool_call")({{ toolName: "write", toolCallId: "x1", input: {{ path: "x.txt" }} }}, ctx);
out.failed = await bob.get("tool_call")({{ toolName: "edit", toolCallId: "c4", input: {{ path: "a.txt" }} }}, ctx);
out.failedResult = bob.get("tool_result")({{ toolCallId: "c4", content: [], isError: true }});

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


class TestDocsDiagramsAndExecutableExamples(unittest.TestCase):
    def test_public_docs_clean_links_and_no_internal_artifacts(self) -> None:
        for forbidden in (os.path.join("docs", "site"), os.path.join("docs", "L2-PILOT.md")):
            self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, forbidden)), f"internal/AI artifact still present: {forbidden}")
        # AGENTS.md and CLAUDE.md are public agent docs: no local paths or private fleet records in them
        for name in ("AGENTS.md", "CLAUDE.md"):
            with open(os.path.join(REPO_ROOT, name), encoding="utf-8") as fh:
                text = fh.read()
            for leak in ("/Users/", "/home/", "contract/now", "proposal/sam", "@thinkzero.ai"):
                self.assertNotIn(leak, text, f"{name} carries private material: {leak}")
        with open(os.path.join(REPO_ROOT, "CLAUDE.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.readline().strip(), "@AGENTS.md", "CLAUDE.md must load AGENTS.md first")

        for path in REQUIRED_DOCS:
            rel = os.path.relpath(path, REPO_ROOT)
            self.assertTrue(os.path.isfile(path), f"missing {rel}")
            with open(path, encoding="utf-8") as fh:
                md = fh.read()
            self.assertNotIn("<svg", md, f"{rel} contains raw <svg> HTML that GitHub strips into mangled text")
            base = os.path.dirname(path)
            for m in re.finditer(r"\[[^\]]+\]\(([^)]+)\)", md):
                target = m.group(1).strip()
                if target.startswith(("http://", "https://", "#", "mailto:")):
                    continue
                file_part = target.split("#", 1)[0]
                if not file_part:
                    continue
                resolved = os.path.normpath(os.path.join(base, file_part))
                self.assertTrue(os.path.exists(resolved), f"broken relative link {target!r} in {rel}")

    def test_execute_all_python_code_blocks_in_docs(self) -> None:
        shims = _make_optional_shims()
        inserted = [k for k in shims if k not in sys.modules]
        for k in inserted:
            sys.modules[k] = shims[k]
        executed = 0
        try:
            for path in REQUIRED_DOCS:
                rel = os.path.relpath(path, REPO_ROOT)
                with open(path, encoding="utf-8") as fh:
                    md = fh.read()
                for idx, code in enumerate(_extract_python_blocks(md), start=1):
                    label = f"{rel}#py{idx}"
                    compiled = compile(code, label, "exec")
                    ns: dict[str, object] = {"__name__": "__main__"}
                    exec(compiled, ns, ns)
                    executed += 1
        finally:
            for k in inserted:
                sys.modules.pop(k, None)

        self.assertGreaterEqual(executed, 5, "expected at least 5 executable Python blocks across public docs")

    def test_skill_matches_the_cli(self) -> None:
        """The shipped skill names only real verbs and flags, and is packaged."""
        path = os.path.join(REPO_ROOT, "skills", "tz", "SKILL.md")
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
        head = re.match(r"---\n(.*?)\n---\n", text, re.S)
        self.assertIsNotNone(head, "SKILL.md needs YAML frontmatter")
        assert head is not None
        self.assertRegex(head.group(1), r"(?m)^name: tz$")
        self.assertRegex(head.group(1), r"(?m)^description: \S")

        parser = build_parser()
        verbs = next(a for a in parser._actions if getattr(a, "choices", None)).choices
        seen: set[str] = set()
        for block in _extract_sh_blocks(text):
            for line in block.splitlines():
                for m in re.finditer(r"(?:^|\s)tz\s+([a-z][a-z-]*)((?:\s+(?:\"[^\"]*\"|\S+))*)", line.split("#")[0]):
                    verb, rest = m.group(1), m.group(2)
                    self.assertIn(verb, verbs, f"skill names an unknown verb: {line.strip()}")
                    seen.add(verb)
                    known = {o for act in verbs[verb]._actions for o in act.option_strings}
                    for flag in re.findall(r"(?<=\s)--[a-z-]+", rest):
                        self.assertIn(flag, known, f"skill names an unknown flag for tz {verb}: {line.strip()}")
        self.assertTrue({"claim", "done", "brief", "ask", "recv", "send", "put", "get", "doctor", "init"} <= seen)
        with open(os.path.join(REPO_ROOT, "MANIFEST.in"), encoding="utf-8") as fh:
            self.assertIn("graft skills", fh.read())
        with open(os.path.join(SRC_DIR, "tz", "SKILL.md"), encoding="utf-8") as fh:
            self.assertEqual(fh.read(), text, "src/tz/SKILL.md must match skills/tz/SKILL.md")
        with open(os.path.join(SRC_DIR, "tz", "pi_extension.js"), encoding="utf-8") as shipped, open(os.path.join(REPO_ROOT, "packages", "pi-extension", "index.js"), encoding="utf-8") as fh:
            self.assertEqual(shipped.read(), fh.read(), "src/tz/pi_extension.js must match packages/pi-extension/index.js")  # tz init loads the shipped one

    def test_packages_ship_the_same_copies(self) -> None:
        def read(*parts: str) -> str:
            with open(os.path.join(REPO_ROOT, *parts), encoding="utf-8") as fh:
                return fh.read()

        for package in ("agent-plugin", "hermes-plugin", "openclaw-plugin", "opencode-plugin"):
            self.assertEqual(read("packages", package, "skills", "tz", "SKILL.md"), read("skills", "tz", "SKILL.md"), package)
        self.assertEqual(read("packages", "openclaw-plugin", "tz.js"), read("packages", "opencode-plugin", "tz.js"))

    def test_cli_verbs_and_unix_pipe_example(self) -> None:
        parser = build_parser()
        subparsers_action = next(a for a in parser._actions if getattr(a, "choices", None))
        valid_cmds = set(subparsers_action.choices.keys()) | {"init"}  # `init` lands in parallel Lane 1 (`v2/dx`)

        found_cmds: set[str] = set()
        for path in REQUIRED_DOCS:
            rel = os.path.relpath(path, REPO_ROOT)
            with open(path, encoding="utf-8") as fh:
                md = fh.read()
            for block in _extract_sh_blocks(md):
                for line in block.splitlines():
                    stripped = line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    for m in re.finditer(r"(?:^|\|\s*|&&\s*)(?:tz|uvx\s+thinkzero)\s+([a-z][a-z0-9-]*)", stripped):
                        cmd = m.group(1)
                        found_cmds.add(cmd)
                        self.assertIn(cmd, valid_cmds, f"unknown tz CLI subcommand {cmd!r} in {rel}: {stripped}")

        self.assertTrue({"claim", "put", "get", "done", "find", "read", "optimize"}.issubset(found_cmds))

        # Execute the documented `tz find --about src/auth/ --kind decision --jsonl | tz read --jsonl` pipeline live!
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzdoc-") as tmp:
            with Fleet("docpipe", home=tmp, rules=CollisionRules()) as fleet:
                fleet.publish(
                    {"kind": "decision", "priority": "standing", "body": {"alg": "EdDSA"}},
                    key="contract/jwt",
                    about=["src/auth/jwt.py"],
                )
                with serve(fleet, home=tmp):
                    inv = make_invite(os.path.join(tmp, "docpipe"), "docpipe", "alice")
                    env = {
                        **os.environ,
                        "PYTHONPATH": SRC_DIR,
                        "TZ_SEAT_FILE": os.path.join(tmp, "seat.json"),
                    }
                    join_res = subprocess.run(
                        [sys.executable, "-m", "tz", "join", inv["code"], "-f", "docpipe", "--home", tmp],
                        capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                    )
                    self.assertEqual(join_res.returncode, 0, join_res.stderr)

                    find_res = subprocess.run(
                        [sys.executable, "-m", "tz", "find", "--about", "src/auth/", "--kind", "decision", "--jsonl", "-f", "docpipe", "--home", tmp],
                        capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                    )
                    self.assertEqual(find_res.returncode, 0, find_res.stderr)
                    self.assertIn("contract/jwt", find_res.stdout)

                    read_res = subprocess.run(
                        [sys.executable, "-m", "tz", "read", "--jsonl", "-f", "docpipe", "--home", tmp],
                        input=find_res.stdout, capture_output=True, text=True, encoding="utf-8", env=env, check=False,
                    )
                    self.assertEqual(read_res.returncode, 0, read_res.stderr)
                    items = [json.loads(line) for line in read_res.stdout.splitlines() if line.strip()]
                    self.assertEqual(len(items), 1)
                    self.assertEqual(items[0]["body"], {"alg": "EdDSA"})


if __name__ == "__main__":
    unittest.main()
