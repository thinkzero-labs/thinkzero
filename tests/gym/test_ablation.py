"""Tests for the matched-budget 3-arm benchmark runner (`tz bench` / `tz.gym.ablation`)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from unittest import mock

from tz.core import Fleet, StandingRules
from tz.gym.ablation import (
    ARMS,
    PLAIN_CHAT_TOOLS,
    _PlainChatFleet,
    _build_no_mcp_command,
    _detect_task_python,
    _fleet_log_stats,
    _parse_arms,
    _twist_call_threshold,
    _twist_fallback_s,
    done_twice,
    patch_items,
    run_ablation,
    run_arm_trial,
    session_items,
    work_markers,
)


def _make_coupled_task(root: str, *, conflict_on_blind: bool = False) -> str:
    tdir = os.path.join(root, "coupled__demo__001")
    ws = os.path.join(tdir, "environment", "workspace")
    for sub in ("agents", "tests", "environment/workspace"):
        os.makedirs(os.path.join(tdir, sub), exist_ok=True)

    with open(os.path.join(tdir, "task.toml"), "w", encoding="utf-8") as f:
        f.write(
            'version = "2.0"\nid = "coupled__demo__001"\nlicense = "MIT"\n'
            'regime = "hidden_coupling"\nnum_agents = 2\ncoupling_rho = 0.30\n'
            'equal_token_budget = 50000\n\n[agents]\norder = ["agent_1", "agent_2"]\n'
        )
    with open(os.path.join(ws, "mod_a.py"), "w", encoding="utf-8") as f:
        f.write("SCALE = 0\n")
    with open(os.path.join(ws, "mod_b.py"), "w", encoding="utf-8") as f:
        f.write("SCALE = -1\n")
    with open(os.path.join(ws, "shared.py"), "w", encoding="utf-8") as f:
        f.write("TAG = 'base'\n")

    with open(os.path.join(tdir, "agents", "agent_1.md"), "w", encoding="utf-8") as f:
        f.write("Agent 1 in `{workspace}`" + (" CONFLICT" if conflict_on_blind else "") + "\n")
    with open(os.path.join(tdir, "agents", "agent_2.md"), "w", encoding="utf-8") as f:
        f.write("Agent 2 in `{workspace}`" + (" CONFLICT" if conflict_on_blind else "") + "\n")

    with open(os.path.join(tdir, "seed_claims.jsonl"), "w", encoding="utf-8") as f:
        f.write(json.dumps({"claim": {"fact": "target scale is 42"}, "key": "spec/scale", "about": ["mod_a.py"]}) + "\n")

    with open(os.path.join(tdir, "tests", "run_base_tests.sh"), "w", encoding="utf-8") as f:
        f.write('#!/bin/sh\npython3 -c "import mod_a, mod_b"\n')
    with open(os.path.join(tdir, "tests", "test_hidden.sh"), "w", encoding="utf-8") as f:
        f.write(
            "#!/bin/sh\n"
            "python3 - <<'PY'\n"
            "import json, os, mod_a, mod_b\n"
            "ok = int(mod_a.SCALE > 0 and mod_a.SCALE == mod_b.SCALE)\n"
            "with open(os.path.join(os.environ['TZ_VERIFIER_DIR'], 'reward.json'), 'w') as out:\n"
            "    json.dump({'pass': ok, 'reward': float(ok), 'metrics': {'a': mod_a.SCALE, 'b': mod_b.SCALE}}, out)\n"
            "PY\n"
        )
    return tdir


WORKER_SCRIPT = """
import itertools, json, os, subprocess, sys, threading, time

args = sys.argv[1:]
ws = os.environ.get("TZ_WORKSPACE", os.getcwd())
agent = os.environ.get("TZ_AGENT", "")

if "--no-mcp" in args:
    arm = os.environ.get("TZ_ARM", "")
    if arm in ("solo", "native_subagents"):
        if arm == "native_subagents" and "--native-subagents" not in args:
            sys.exit(2)
        open(os.path.join(ws, "mod_a.py"), "w").write("SCALE = 42\\n")
        open(os.path.join(ws, "mod_b.py"), "w").write("SCALE = 42\\n")
        print(json.dumps({"usage": {"input": 500, "cache_read": 0, "cache_write": 0, "output": 50}}), flush=True)
        sys.exit(0)
    # Blind parallel: no coordination possible -> divergent constants (or merge conflict if requested)
    if agent == "agent_1":
        open(os.path.join(ws, "mod_a.py"), "w").write("SCALE = 42\\n")
        if "--conflict" in args:
            open(os.path.join(ws, "shared.py"), "w").write("TAG = 'from_1'\\n")
    else:
        open(os.path.join(ws, "mod_b.py"), "w").write("SCALE = 99\\n")
        if "--conflict" in args:
            open(os.path.join(ws, "shared.py"), "w").write("TAG = 'from_2'\\n")
    print(json.dumps({"usage": {"input": 1000, "cache_read": 500, "cache_write": 0, "output": 100}}), flush=True)
    sys.exit(0)

relay = args[args.index("--") + 1:]
proc = subprocess.Popen(relay, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
ids, got, cv = itertools.count(1), {}, threading.Condition()
def reader():
    for raw in proc.stdout:
        try:
            m = json.loads(raw.decode())
            if "id" in m:
                with cv:
                    got[m["id"]] = m
                    cv.notify_all()
        except Exception:
            pass
threading.Thread(target=reader, daemon=True).start()

def req(method, params=None):
    rid = next(ids)
    proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\\n").encode())
    proc.stdin.flush()
    with cv:
        cv.wait_for(lambda: rid in got, timeout=15)
        return got.pop(rid)["result"]

def call(name, **kw):
    return json.loads(req("tools/call", {"name": name, "arguments": kw})["content"][0]["text"])

req("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "2.0"}})
proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\\n").encode())
proc.stdin.flush()

tools = {t["name"] for t in req("tools/list")["tools"]}
task = call("take").get("ok") or {}
obj = task.get("objective", "")
is_a1 = "Agent 1" in obj

if "publish" in tools:
    # tz_collision arm: coordinate via keyed claim!
    if is_a1:
        call("note", text="writing mod_a", writes=["mod_a.py"])
        call("publish", key="contract/shared", about=["contract"], claim={"kind": "evidence", "priority": "high", "body": {"scale": 42}})
        open(os.path.join(ws, "mod_a.py"), "w").write("SCALE = 42\\n")
    else:
        call("note", text="writing mod_b", writes=["mod_b.py"])
        scale = 0
        for _ in range(30):
            hits = call("find", key="contract/shared").get("ok") or []
            if hits:
                scale = call("read", address=hits[0]["address"])["ok"]["body"]["scale"]
                break
            time.sleep(0.05)
        open(os.path.join(ws, "mod_b.py"), "w").write(f"SCALE = {scale}\\n")
else:
    # plain_chat arm: verify publish is refused, align over send/recv if needed
    ref = call("publish", claim={"kind": "evidence", "priority": "low", "body": "x"})
    assert "refused" in ref
    if is_a1:
        open(os.path.join(ws, "mod_a.py"), "w").write("SCALE = 42\\n")
        call("send", to="agent_2", body="42")
    else:
        val = 7
        m = call("recv", wait=2.0).get("ok")
        if m and str(m.get("body")).isdigit():
            val = int(m["body"])
        open(os.path.join(ws, "mod_b.py"), "w").write(f"SCALE = {val}\\n")

call("finish", result="done", task=task.get("address"))
proc.stdin.close()
proc.wait(5)
print(json.dumps({"usage": {"input": 800, "cache_read": 400, "cache_write": 0, "output": 80}}), flush=True)
"""


TWIST_WORKER = r"""
import itertools, json, os, subprocess, sys, threading

REPORT_DIR = __REPORT_DIR__
os.makedirs(REPORT_DIR, exist_ok=True)
args = sys.argv[1:]
relay = args[args.index("--") + 1:]
proc = subprocess.Popen(relay, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
ids, got, cv = itertools.count(1), {}, threading.Condition()

def reader():
    for raw in proc.stdout:
        try:
            m = json.loads(raw.decode())
            if "id" in m:
                with cv:
                    got[m["id"]] = m
                    cv.notify_all()
        except Exception:
            pass
threading.Thread(target=reader, daemon=True).start()

def req(method, params=None):
    rid = next(ids)
    proc.stdin.write((json.dumps({"jsonrpc": "2.0", "id": rid, "method": method, "params": params or {}}) + "\n").encode())
    proc.stdin.flush()
    with cv:
        cv.wait_for(lambda: rid in got, timeout=15)
        return got.pop(rid)["result"]

def call(name, **kw):
    return json.loads(req("tools/call", {"name": name, "arguments": kw})["content"][0]["text"])

req("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "2.0"}})
proc.stdin.write((json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode())
proc.stdin.flush()

r_take = call("take")
obj = (r_take.get("ok") or {}).get("objective") or ""
r_next = call("agents")
who = "agent_1" if "Agent 1" in obj else "agent_2"
label = (os.environ.get("TZ_ARM") or "arm") + "-" + who
blob_take, blob_next = json.dumps(r_take), json.dumps(r_next)
with open(os.path.join(REPORT_DIR, label + ".json"), "w", encoding="utf-8") as fh:
    json.dump({"on_take": "spec/mid-twist" in blob_take, "on_later": "spec/mid-twist" in blob_next}, fh)
call("finish", result="done", task=(r_take.get("ok") or {}).get("address"))
proc.stdin.close()
proc.wait(5)
print(json.dumps({"usage": {"input": 100, "cache_read": 0, "cache_write": 0, "output": 10}}), flush=True)
"""


class TestAblationRunner(unittest.TestCase):
    def test_plain_chat_proxy_blocks_claims_and_notes(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzp-") as tmp:
            with Fleet("pc", home=tmp, rules=StandingRules()) as fleet:
                seat = fleet.join("alice")
                proxy = _PlainChatFleet(fleet)
                exposed = {t["name"] for t in proxy.tools(seat.token)}
                self.assertEqual(exposed, PLAIN_CHAT_TOOLS)
                for blocked in ("publish", "find", "read", "note"):
                    res = proxy.call(seat.token, blocked, {})
                    self.assertIn("refused", res)

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_three_arms_end_to_end_and_merge_conflict_detection(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzab-") as tmp:
            tdir = _make_coupled_task(tmp)
            worker_py = os.path.join(tmp, "worker.py")
            with open(worker_py, "w", encoding="utf-8") as f:
                f.write(WORKER_SCRIPT)

            rep = run_ablation(
                tdir,
                arms=("blind_parallel", "plain_chat", "tz_collision"),
                harness="script",
                script_cmd=[sys.executable, worker_py],
                quiet=True,
            )
            by_arm = rep["summary_by_arm"]
            self.assertEqual(by_arm["blind_parallel"]["passed"], 0)
            self.assertEqual(by_arm["tz_collision"]["passed"], 1)
            self.assertEqual(by_arm["tz_collision"]["total_claims_published"], 1)
            self.assertGreater(by_arm["tz_collision"]["mean_reward"], 0.8)

            # Verify 3-way git merge conflict detection when blind agents touch same file
            cres = run_arm_trial(
                tdir,
                "blind_parallel",
                harness="script",
                script_cmd=[sys.executable, worker_py, "--conflict"],
            )
            self.assertGreaterEqual(cres["coordination"]["merge_conflicts"], 1)
            self.assertEqual(cres["pass"], 0)

    def test_coordgym_export_admitted_schema_and_script_ablation(self) -> None:
        from tz.gym.audit_tasks import audit_suite
        from tz.integrations.harbor import export_harbor_dataset

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzcg-") as tmp:
            export_harbor_dataset(tmp)
            schema_res = audit_suite(tmp, run_exec=False)
            self.assertEqual(schema_res["total_candidates"], 3)
            for row in schema_res["tasks"]:
                self.assertTrue(row["gates"]["G1_schema_license"], row["faults"])
                self.assertTrue(row["gates"]["G2_zero_leak_tells"], row["faults"])


def _disabled(argv: list[str]) -> list[str]:
    return [argv[i + 1] for i, tok in enumerate(argv[:-1]) if tok == "--disable"]


def _flag(argv: list[str], name: str) -> str:
    return argv[argv.index(name) + 1]


class TestFairArmsAndTwists(unittest.TestCase):
    def test_arm_parser_and_twist_thresholds(self) -> None:
        self.assertEqual(tuple(_parse_arms("all")), ARMS)
        self.assertEqual(_parse_arms("blind_parallel,plain_chat,tz_collision"), ["blind_parallel", "plain_chat", "tz_collision"])
        self.assertEqual(_parse_arms("solo,native_subagents,tz_collision"), ["solo", "native_subagents", "tz_collision"])
        self.assertEqual(
            _parse_arms("solo,native_subagents,plain_chat,tz_collision"),
            ["solo", "native_subagents", "plain_chat", "tz_collision"],
        )
        self.assertEqual(_twist_call_threshold(0.30, 2), 3)
        self.assertEqual(_twist_fallback_s(0.30, 240.0), 60.0)
        self.assertAlmostEqual(_twist_fallback_s(0.30, 8.0), 2.4)

    def test_native_and_solo_command_builders(self) -> None:
        common = dict(session_dir="/tmp/s", prompt="do the task", scratch_home="/tmp/scratch-home", cwd="/tmp/w", agent="root")
        solo, _ = _build_no_mcp_command("codex", {"model": "gpt-5.4"}, **common)
        native, _ = _build_no_mcp_command("codex", {"model": "gpt-5.4", "native_subagents": True}, **common)
        self.assertIn("multi_agent", _disabled(solo))
        self.assertNotIn("multi_agent", _disabled(native))
        self.assertIn("browser_use", _disabled(native))
        self.assertIn("sleep_tool", _disabled(solo))

        claude_solo, _ = _build_no_mcp_command("claude", {"model": "haiku"}, **common)
        claude_native, _ = _build_no_mcp_command("claude", {"model": "haiku", "native_subagents": True}, **common)
        self.assertNotIn("Agent", _flag(claude_solo, "--tools").split(","))
        self.assertIn("Agent", _flag(claude_native, "--tools").split(","))
        self.assertIn("Agent", _flag(claude_native, "--allowedTools").split(","))
        self.assertIn("Bash", _flag(claude_native, "--tools").split(","))

        script_argv, script_env = _build_no_mcp_command(
            "script",
            {"cmd": [sys.executable, "-c", "pass"], "native_subagents": True},
            session_dir="/tmp/s", prompt="p", scratch_home=None, cwd="/tmp/w", agent="root",
        )
        self.assertIn("--no-mcp", script_argv)
        self.assertIn("--native-subagents", script_argv)
        self.assertEqual(script_env["TZ_ARM"], "native_subagents")

    def test_tool_env_is_forwarded(self) -> None:
        keys = ("TZ_TOOL_PATH", "COORDGYM_TOOLS_DIR", "GOPATH", "GOCACHE")
        saved = {k: os.environ.get(k) for k in keys}
        try:
            os.environ["TZ_TOOL_PATH"] = "/tmp/tz-tools"
            os.environ["COORDGYM_TOOLS_DIR"] = "/tmp/cg"
            os.environ["GOPATH"] = "/tmp/gopath"
            os.environ["GOCACHE"] = "/tmp/gocache"
            _, env = _build_no_mcp_command(
                "script",
                {"cmd": [sys.executable, "-c", "pass"]},
                session_dir="/tmp/s", prompt="p", scratch_home=None, cwd="/tmp/w", agent="root",
            )
            self.assertEqual(env["TZ_TOOL_PATH"], "/tmp/tz-tools")
            self.assertEqual(env["COORDGYM_TOOLS_DIR"], "/tmp/cg")
            self.assertEqual(env["GOPATH"], "/tmp/gopath")
            self.assertEqual(env["GOCACHE"], "/tmp/gocache")
        finally:
            for key, val in saved.items():
                if val is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = val

    def test_task_python_prefers_coordgym_venv_with_pytest(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-py-") as tmp:
            py = os.path.join(tmp, "envs", "py-click", "bin", "python")
            os.makedirs(os.path.dirname(py))
            with open(py, "w", encoding="utf-8") as fh:
                fh.write("#!/bin/sh\nexit 0\n")
            os.chmod(py, 0o755)
            tdir = os.path.join(tmp, "task")
            os.makedirs(tdir)
            with open(os.path.join(tdir, "task.toml"), "w", encoding="utf-8") as fh:
                fh.write('repo = "https://github.com/pallets/click"\n')
            saved = os.environ.get("COORDGYM_TOOLS_DIR")
            os.environ["COORDGYM_TOOLS_DIR"] = tmp
            try:
                self.assertEqual(_detect_task_python(tdir), py)
            finally:
                if saved is None:
                    os.environ.pop("COORDGYM_TOOLS_DIR", None)
                else:
                    os.environ["COORDGYM_TOOLS_DIR"] = saved

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_twists_load_without_seeding_and_inject_mid_run(self) -> None:
        from tz.integrations.harbor import load_harbor_task, load_twists

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tztw-") as tmp:
            tdir = _make_coupled_task(tmp)
            with open(os.path.join(tdir, "twists.json"), "w", encoding="utf-8") as fh:
                json.dump([
                    {
                        "trigger_at_call_fraction": 0.30,
                        "key": "spec/mid-twist",
                        "about": ["mod_a.py"],
                        "claim": {"kind": "decision", "priority": "standing", "body": "use scale 42"},
                    },
                    {
                        "trigger_budget_fraction": 0.50,
                        "key": "spec/budget-twist",
                        "about": ["mod_b.py"],
                        "kind": "evidence",
                        "priority": "high",
                        "body": "secondary",
                    },
                ], fh)
            loaded_rows = load_twists(tdir)
            self.assertEqual(loaded_rows[0]["claim"]["priority"], "standing")
            self.assertEqual(loaded_rows[1]["claim"], {"kind": "evidence", "priority": "high", "body": "secondary"})
            self.assertEqual(loaded_rows[1]["trigger_at_call_fraction"], 0.50)
            loaded = load_harbor_task(tdir, home=os.path.join(tmp, "probe-home"))
            try:
                keys = [c.get("key") for c in loaded["fleet"].state.claims.claims.values()]
                self.assertNotIn("spec/mid-twist", keys)
                self.assertEqual(len(loaded["twists"]), 2)
            finally:
                loaded["fleet"].close()

            report_dir = os.path.join(tmp, "reports")
            worker_py = os.path.join(tmp, "twist_worker.py")
            with open(worker_py, "w", encoding="utf-8") as fh:
                fh.write(TWIST_WORKER.replace("__REPORT_DIR__", json.dumps(report_dir)))
            rep = run_ablation(
                tdir,
                arms=("plain_chat", "tz_collision"),
                harness="script",
                script_cmd=[sys.executable, worker_py],
                timeout=20,
                quiet=True,
            )
            self.assertEqual(len(rep["trials"]), 2)
            for trial in rep["trials"]:
                self.assertGreaterEqual(trial["coordination"]["twists_injected"], 1)
                self.assertEqual(trial["coordination"]["twists_injected"], 2)
            for arm in ("plain_chat", "tz_collision"):
                rows = []
                for who in ("agent_1", "agent_2"):
                    with open(os.path.join(report_dir, f"{arm}-{who}.json"), encoding="utf-8") as fh:
                        rows.append(json.load(fh))
                self.assertTrue(any(not row["on_take"] for row in rows), rows)
                self.assertTrue(all(row["on_take"] or row["on_later"] for row in rows), rows)

    @unittest.skipUnless(shutil.which("git"), "git is not on PATH")
    def test_solo_and_native_subagents_script_arms(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzsolo-") as tmp:
            tdir = _make_coupled_task(tmp)
            with open(os.path.join(tdir, "instruction.md"), "w", encoding="utf-8") as fh:
                fh.write("Set both SCALE values to the shared target in `{workspace}`.\n")
            worker_py = os.path.join(tmp, "worker.py")
            with open(worker_py, "w", encoding="utf-8") as fh:
                fh.write(WORKER_SCRIPT)
            rep = run_ablation(
                tdir,
                arms=("solo", "native_subagents"),
                harness="script",
                script_cmd=[sys.executable, worker_py],
                timeout=20,
                quiet=True,
            )
            by_arm = rep["summary_by_arm"]
            self.assertEqual(by_arm["solo"]["passed"], 1)
            self.assertEqual(by_arm["native_subagents"]["passed"], 1)
            for trial in rep["trials"]:
                self.assertEqual(trial["coordination"]["twists_injected"], 0)
                self.assertEqual(trial["pass"], 1)
    def test_a_declared_order_is_the_whole_team(self) -> None:
        from tz.integrations.harbor import load_harbor_task

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzorder-") as tmp:
            tdir = _make_coupled_task(tmp)
            with open(os.path.join(tdir, "agents", "solo.md"), "w", encoding="utf-8") as fh:
                fh.write("One agent does both files.\n")
            bundle = load_harbor_task(tdir, home=os.path.join(tmp, "h1"))
            bundle["fleet"].close()
            self.assertEqual(bundle["agent_order"], ["agent_1", "agent_2"])  # was: solo joined as a third seat and edited the whole repo
            self.assertNotIn("solo", bundle["agents"])
            os.rename(os.path.join(tdir, "agents", "agent_2.md"), os.path.join(tdir, "agents", "spare.md"))
            with self.assertRaisesRegex(ValueError, "order names agent_2, but agents/agent_2.md is missing"):  # a team of one must not start by accident
                load_harbor_task(tdir, home=os.path.join(tmp, "h2"))
            os.rename(os.path.join(tdir, "agents", "agent_1.md"), os.path.join(tdir, "agents", "other.md"))
            with self.assertRaisesRegex(ValueError, "order names agent_1, agent_2"):  # no declared name has a file: every file used to join, solo too
                load_harbor_task(tdir, home=os.path.join(tmp, "h3"))
            for old, new in (("other", "agent_1"), ("spare", "agent_2")):
                os.rename(os.path.join(tdir, "agents", f"{old}.md"), os.path.join(tdir, "agents", f"{new}.md"))
            with open(os.path.join(tdir, "task.toml"), "a", encoding="utf-8") as fh:
                fh.write('\n[agents.needs]\nagent_2 = ["solo"]\n')
            with self.assertRaisesRegex(ValueError, "needs names solo, which .agents..order leaves out"):  # was: the step a seat waits on dropped without a word
                load_harbor_task(tdir, home=os.path.join(tmp, "h4"))


if __name__ == "__main__":
    unittest.main()


# A stand-in for the `pi` binary. It loads the extension file the bench installed, the way Pi does, and
# sends each write through the extension's hooks. The tz CLI, the daemon and the log are all real.
FAKE_PI = r"""#!/usr/bin/env node
const fs = require("fs"), path = require("path");
const { pathToFileURL } = require("url");
const { execFileSync } = require("child_process");
const argv = process.argv.slice(2);
const exts = argv.flatMap((a, i) => (a === "-e" && argv[i + 1] !== "builtin:mcp" ? [argv[i + 1]] : []));
const agent = process.env.TZ_AGENT, ws = process.cwd(), ctx = { cwd: ws };
const hooks = {};
const pi = { registerMcpServer() {}, on(name, fn) { (hooks[name] = hooks[name] || []).push(fn); } };
const emit = (o) => console.log(JSON.stringify(o));
const fire = async (name, ev) => { let out; for (const fn of hooks[name] || []) out = (await fn(ev, ctx)) || out; return out; };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const until = async (ok) => { for (let i = 0; i < 400 && !ok(); i++) await sleep(50); };
const has = (rel, text) => fs.readFileSync(path.join(ws, rel), "utf8").includes(text);
let n = 0;
async function write(rel, content) {
  const toolCallId = `${agent}-${++n}`, args = { path: rel, content };
  emit({ type: "tool_execution_start", toolCallId, toolName: "write", args });
  const verdict = await fire("tool_call", { toolName: "write", toolCallId, input: args });
  let result = { content: [{ type: "text", text: `wrote ${rel}` }] }, isError = false;
  if (verdict && verdict.block) {
    isError = true;
    result = { content: [{ type: "text", text: verdict.reason }] };
  } else {
    fs.writeFileSync(path.join(ws, rel), content);
    const patch = await fire("tool_result", { toolName: "write", toolCallId, input: args, content: result.content, isError });
    if (patch && patch.content) result = { content: patch.content };
  }
  emit({ type: "tool_execution_end", toolCallId, toolName: "write", result, isError });
}
(async () => {
  for (const ext of exts) {
    fs.writeFileSync(path.join(path.dirname(ext), "package.json"), '{"type":"module"}');
    (await import(pathToFileURL(ext).href)).default(pi, { timeoutMs: 10000 });
  }
  const tz = (...args) => execFileSync(process.env.TZ_BIN, args, { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"] });
  await fire("before_agent_start", { prompt: argv[argv.length - 1] });
  if (agent === "agent_1") {
    await write("mod_a.py", "SCALE = 42\n");
    if (exts.length) tz("put", "contract/shared", "42");
    await write("shared.py", "TAG = 'from_1'\n");
    await until(() => has("shared.py", "from_2"));  // stay alive, so the claim on shared.py is live when agent_2 edits
  } else {
    await until(() => has("shared.py", "from_1"));
    const scale = exts.length ? tz("get", "contract/shared").split("\t")[1].trim() : "99";
    await write("mod_b.py", `SCALE = ${scale}\n`);
    await write("shared.py", "TAG = 'from_2'\n");
  }
  emit({ type: "message_end", message: { role: "assistant", usage: { input: 1000, cacheRead: 0, cacheWrite: 0, output: 100 } } });
  await fire("session_shutdown", { reason: "quit" });
  process.exit(0);
})();
"""


class TestWorkItemCounts(unittest.TestCase):
    MARKERS = work_markers({"work_items": {n: rf"""register\(\s*["']{n}["']\s*\)""" for n in ("tsv", "md", "kv")}})

    def test_a_patch_counts_the_items_on_its_added_lines_only(self) -> None:
        patch = (
            "--- a/textfmt/formats.py\n+++ b/textfmt/formats.py\n@@ -1,3 +1,6 @@\n"
            ' @register("csv")\n-@register("md")\n+@register(\'tsv\')\n+def to_tsv(cols, rows):\n+@register( "kv" )\n'
        )
        self.assertEqual(patch_items(patch, self.MARKERS), ["kv", "tsv"])
        self.assertEqual(work_markers({}), {})

    def test_a_session_counts_what_it_added_and_not_what_it_read_or_was_refused(self) -> None:
        ok = lambda tool, args, said="ok": (tool, args, said, False)
        calls = [
            ok("read", {"path": "f.py"}, 'x\n@register("md")\ndef to_md'),  # md was there already
            ok("edit", {"path": "f.py", "edits": [{"oldText": "def render", "newText": '@register("tsv")\ndef to_tsv\ndef render'}]}),
            ("edit", {"path": "f.py", "oldText": "a", "newText": '@register("kv")'}, "tz blocked this edit of f.py", True),
            ok("write", {"path": "f.py", "content": '@register("md")\n@register("tsv")\n'}),  # a rewrite of what it knew
            ok("bash", {"command": "grep -n 'register(\"kv\")' f.py"}, ""),  # looking is not doing
        ]
        self.assertEqual(session_items(calls, self.MARKERS), ["tsv"])
        self.assertEqual(session_items(calls, self.MARKERS, tried=True), ["kv", "tsv"])  # the refused kv edit was still written out
        # A second edit that puts md in again, after reading that it was there, is the item done twice.
        again = [*calls[:1], ok("edit", {"path": "f.py", "oldText": "def render", "newText": '@register("md")\ndef to_md2\ndef render'})]
        self.assertEqual(session_items(again, self.MARKERS), ["md"])
        # A whole-file write with no read before it, and a shell heredoc, both count.
        blind = [ok("write", {"path": "f.py", "content": '@register("kv")\n'}), ok("bash", {"command": "cat >> f.py <<'E'\n@register(\"md\")\nE"})]
        self.assertEqual(session_items(blind, self.MARKERS), ["kv", "md"])

    def test_done_twice_counts_items_more_than_one_agent_did(self) -> None:
        self.assertEqual(done_twice({"a": ["tsv", "md"], "b": ["md", "kv"]}), 1)
        self.assertEqual(done_twice({"a": ["tsv", "md"], "b": []}), 0)
        self.assertIsNone(done_twice(None))  # a harness with no event stream cannot be counted

    def test_read_interest_is_not_counted_as_a_file_claim(self) -> None:
        take = lambda agent, scope, note: {"kind": "resource.tx", "agent": agent, "body": {"op": "acquire", "scope": scope, "note": note}}
        met = lambda agent, *paths: {"kind": "claim", "agent": agent, "body": {"body": {"observation": "claim.overlap", "warnings": [{"paths": [p], "seat": "a"} for p in paths]}}}
        log = [
            take("a", "read:f.py", "pi read: go"), take("b", "read:f.py", "pi read: go"), met("b", "read:f.py"),
            take("a", "f.py", "pi: go"), take("a", "read:f.py", "pi edit: go"),  # the edit, and the mark it leaves for readers
            take("b", "f.py", "pi: go"), met("b", "f.py"), take("b", "read:f.py", "pi edit: go"), met("b", "read:f.py"),
        ]
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzri-") as tmp:
            path = os.path.join(tmp, "log.jsonl")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write("".join(json.dumps(ev) + "\n" for ev in log))
            stats = _fleet_log_stats(path)
        self.assertEqual((stats["file_claims"], stats["claim_overlaps"], stats["read_interests"], stats["read_overlaps"]), (2, 1, 2, 2))


class TestSharedWorkspaceArms(unittest.TestCase):
    def test_all_stays_the_five_old_arms_and_pi_tz_ext_refuses_other_harnesses(self) -> None:
        self.assertEqual(_parse_arms("all"), ["solo", "native_subagents", "blind_parallel", "plain_chat", "tz_collision"])
        self.assertEqual(_parse_arms("shared_blind,pi_tz_ext"), ["shared_blind", "pi_tz_ext"])
        for harness in ("script", "codex", "claude"):
            with self.assertRaisesRegex(ValueError, f"needs --harness pi \\(got '{harness}'\\)"):
                run_ablation("no-such-task", arms=("shared_blind", "pi_tz_ext"), harness=harness, quiet=True)
        # Only a seat with the extension installed loads it. Every other Pi session stays bare.
        common = dict(session_dir="/tmp/s", prompt="go", scratch_home="/tmp/h", cwd="/tmp/w", agent="a")
        bare, _ = _build_no_mcp_command("pi", {}, **common)
        ext, _ = _build_no_mcp_command("pi", {"pi_extension": "/tmp/h/extensions/tz.js"}, **common)
        self.assertNotIn("-e", bare)
        self.assertEqual(ext[ext.index("--no-extensions"):ext.index("--tools")], ["--no-extensions", "-e", "builtin:mcp", "-e", "/tmp/h/extensions/tz.js"])
        self.assertEqual(_flag(ext, "--tools"), _flag(bare, "--tools"))

    def test_shared_blind_puts_every_session_in_one_workspace_with_no_merge(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzsh-") as tmp:
            tdir = _make_coupled_task(tmp)
            worker_py = os.path.join(tmp, "worker.py")
            with open(worker_py, "w", encoding="utf-8") as f:
                f.write(WORKER_SCRIPT)
            # Both workers write shared.py. In worktrees that is a merge conflict. In one folder the last write wins.
            res = run_arm_trial(tdir, "shared_blind", harness="script", script_cmd=[sys.executable, worker_py, "--conflict"])
            self.assertEqual(res["errors"], [])
            self.assertEqual(res["coordination"]["merge_conflicts"], 0)
            self.assertEqual(res["verifier_metrics"], {"a": 42, "b": 99})
            self.assertEqual(res["pass"], 0)
            self.assertEqual(res["tokens"]["tokens"], 2 * 1600)

    @unittest.skipUnless(shutil.which("node"), "the Pi extension runs under node")
    def test_pi_tz_ext_claims_through_the_installed_extension_on_a_fleet_the_cli_started(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzpx-") as tmp:
            tdir = _make_coupled_task(tmp)
            fake_pi = os.path.join(tmp, "pi")
            with open(fake_pi, "w", encoding="utf-8") as f:
                f.write(FAKE_PI)
            os.chmod(fake_pi, 0o700)
            real_home = os.path.join(tmp, "pi-agent")
            os.makedirs(real_home)
            with open(os.path.join(real_home, "auth.json"), "w", encoding="utf-8") as f:
                f.write("{}")
            seat = {"bin": fake_pi, "agent_dir": real_home}

            ext = run_arm_trial(tdir, "pi_tz_ext", harness="pi", seat_overrides=seat, timeout=60.0)
            self.assertEqual(ext["errors"], [])
            coord = ext["coordination"]
            # Two files each. The second claim on shared.py meets the first one, and that agent is told.
            self.assertEqual((coord["file_claims"], coord["claim_overlaps"], coord["conflicts_shown"], coord["blocked_edits"]), (4, 1, 1, 0))
            self.assertEqual(coord["claims_published"], 1)  # contract/shared, put from the agent's shell
            self.assertEqual(ext["verifier_metrics"], {"a": 42, "b": 42})
            self.assertEqual((ext["pass"], ext["done"]), (1, True))
            self.assertEqual(ext["tokens"]["tokens"], 2 * 1100)

            blind = run_arm_trial(tdir, "shared_blind", harness="pi", seat_overrides=seat, timeout=60.0)
            self.assertEqual(blind["errors"], [])
            self.assertEqual(blind["verifier_metrics"], {"a": 42, "b": 99})
            self.assertEqual(blind["pass"], 0)
            # No tz, so nothing is claimed. Both wrote shared.py and the first write is gone.
            self.assertEqual((blind["coordination"]["shared_files"], blind["coordination"]["lost_edits"]), (1, 1))
            self.assertNotIn("file_claims", blind["coordination"])

    def test_work_a_seat_commits_itself_still_counts(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzcm-") as tmp:
            tdir = _make_coupled_task(tmp)
            worker_py, commits_py = os.path.join(tmp, "worker.py"), os.path.join(tmp, "commits.py")
            with open(worker_py, "w", encoding="utf-8") as f:
                f.write(WORKER_SCRIPT)
            with open(commits_py, "w", encoding="utf-8") as f:  # some models commit their own work before they stop
                f.write("import subprocess, sys\n"
                        f"rc = subprocess.run([sys.executable, {worker_py!r}, *sys.argv[1:]]).returncode\n"
                        "subprocess.run(['git', 'add', '-A'], check=True)\n"
                        "subprocess.run(['git', '-c', 'user.name=w', '-c', 'user.email=w@w', 'commit', '-q', '-m', 'mine'], check=True)\n"
                        "sys.exit(rc)\n")
            with mock.patch.dict(os.environ, {"GIT_TRACE": "1"}):  # git may also talk on stderr: the base ref is the SHA alone
                res = run_arm_trial(tdir, "tz_collision", harness="script", script_cmd=[sys.executable, commits_py])
            self.assertEqual((res["errors"], res["pass"]), ([], 1))  # was 0: the patch was cut against HEAD, which the seat had moved, so it came out empty

    def test_subagents_with_tz_share_one_fleet_and_the_flag_turns_it_on(self) -> None:
        # One root process stands in for two subagents. With tz each uses its own TZ_AGENT, as the arm's prompt tells them to.
        worker = '''
import json, os, subprocess, sys
assert "--no-mcp" in sys.argv and "--native-subagents" in sys.argv, sys.argv
ws, arm = os.environ["TZ_WORKSPACE"], os.environ["TZ_ARM"]
def write(name, value):
    with open(os.path.join(ws, name), "w") as fh:
        fh.write(f"SCALE = {value}\\n")
if arm == "native_subagents":  # no shared channel: the two halves pick different constants
    write("mod_a.py", 42)
    write("mod_b.py", 99)
elif arm == "native_subagents_tz":
    def tz(who, *args, check=True):  # the bare command, as the arm's prompt teaches it: the bench puts tz first on PATH
        return subprocess.run(["tz", *args], cwd=ws, env={**os.environ, "TZ_AGENT": who}, check=check, capture_output=True, text=True)
    tz("sub_a", "claim", "mod_a.py", "sub_a owns mod_a")
    assert tz("sub_b", "claim", "mod_a.py", "sub_b wants it too", check=False).returncode == 3  # two names, so the second claim is told
    write("mod_a.py", 42)
    tz("sub_a", "put", "contract/scale", "SCALE = 42", "--about", "mod_a.py")
    tz("sub_a", "done", "mod_a.py", "wrote SCALE=42")
    tz("sub_b", "claim", "mod_b.py", "sub_b owns mod_b")
    write("mod_b.py", 42 if "SCALE = 42" in tz("sub_b", "get", "contract/scale").stdout else 0)
    tz("sub_b", "done", "mod_b.py", "matched the contract")
else:
    sys.exit(3)
print(json.dumps({"usage": {"input": 600, "cache_read": 0, "cache_write": 0, "output": 60}}), flush=True)
'''
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tznsub-") as tmp:
            tdir = _make_coupled_task(tmp)
            with open(os.path.join(tdir, "instruction.md"), "w", encoding="utf-8") as fh:
                fh.write("Spawn subagents to implement mod_a.py and mod_b.py in `{workspace}`.\n")
            wpy = os.path.join(tmp, "subagent_worker.py")
            with open(wpy, "w", encoding="utf-8") as fh:
                fh.write(worker)
            rep = run_ablation(tdir, arms=("native_subagents", "native_subagents_tz"), harness="script", script_cmd=[sys.executable, wpy], timeout=30, quiet=True)
            plain, with_tz = ({t["arm"]: t for t in rep["trials"]}[arm] for arm in ("native_subagents", "native_subagents_tz"))
            self.assertEqual((plain["errors"], plain["outcome_pass"]), ([], 0))
            self.assertEqual((with_tz["errors"], with_tz["outcome_pass"]), ([], 1))
            self.assertEqual(plain["equal_token_budget"], with_tz["equal_token_budget"])
            self.assertGreaterEqual(with_tz["coordination"]["file_claims"], 2)
            self.assertGreaterEqual(with_tz["coordination"]["claims_published"], 1)
            self.assertEqual(with_tz["coordination"]["tz_names"], 2)

        shy = worker.replace('arm == "native_subagents_tz"', 'arm == "never"').replace("else:\n    sys.exit(3)", 'elif arm == "native_subagents_tz":\n    write("mod_a.py", 1)\nelse:\n    sys.exit(3)')
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tznsub-") as tmp:  # a root that never writes to tz is a row, not an error
            tdir = _make_coupled_task(tmp)
            open(os.path.join(tdir, "seed_claims.jsonl"), "w").close()  # no seed claims either, so the scratch fleet has no log at all
            wpy = os.path.join(tmp, "shy_worker.py")
            with open(wpy, "w", encoding="utf-8") as fh:
                fh.write(shy)
            res = run_arm_trial(tdir, "native_subagents_tz", harness="script", script_cmd=[sys.executable, wpy])
            self.assertEqual((res["errors"], res["coordination"]["tz_names"]), ([], 0))

        self.assertEqual(_parse_arms("all"), list(ARMS))  # off by default: `all` is still the five arms
        self.assertEqual(_parse_arms("solo,native_subagents", subagent_tz=True), ["solo", "native_subagents_tz"])
        self.assertEqual(_parse_arms("native_subagents,native_subagents_tz", subagent_tz=True), ["native_subagents_tz"])
        self.assertEqual(_parse_arms("solo,tz_collision", subagent_tz=True), ["solo", "tz_collision"])
