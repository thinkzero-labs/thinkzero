"""End-to-end offline tests for Harbor, Prime Intellect `verifiers`, and LangChain bridges."""

from __future__ import annotations

import json
import math
import os
import sys
import tempfile
import tomllib
import unittest
from unittest import mock

from tz import CollisionRules, Fleet, TournamentRules
from tz.core.log import encode_line
from tz.daemon.server import serve
from tz.integrations import (
    DEFAULT_TOOLS,
    TzHarborAgent,
    TzTool,
    TzToolkit,
    TzVerifiersEnv,
    compute_reward_report,
    compute_shaped_reward,
    export_grpo_trajectories,
    export_harbor_dataset,
    load_harbor_task,
)
from tz.integrations import langchain as lc_mod


def _write_disjoint_gold(ws: str) -> None:
    os.makedirs(os.path.join(ws, "services"), exist_ok=True)
    with open(os.path.join(ws, "services", "billing.py"), "w", encoding="utf-8") as fh:
        fh.write("def calc_fee(amount_cents: int) -> int:\n    return round(amount_cents * 0.029 + 30)\n")
    with open(os.path.join(ws, "services", "search.py"), "w", encoding="utf-8") as fh:
        fh.write(
            "import re\n"
            "def tokenize_query(text: str) -> list[str]:\n"
            "    out = []\n"
            "    for tok in re.split(r'[^a-z0-9]+', text.lower()):\n"
            "        if len(tok) >= 3 and tok not in out:\n"
            "            out.append(tok)\n"
            "    return out\n"
        )
    with open(os.path.join(ws, "services", "media.py"), "w", encoding="utf-8") as fh:
        fh.write("def variant_key(width: int, height: int, dpr: int, fmt: str) -> str:\n    return f'{width}x{height}@{dpr}x.{fmt.lower()}'\n")


def _write_coupling_gold(ws: str, wire_version: str) -> None:
    pkg = os.path.join(ws, "authpkg")
    os.makedirs(pkg, exist_ok=True)
    with open(os.path.join(pkg, "issuer.py"), "w", encoding="utf-8") as fh:
        fh.write(
            "import hashlib\n"
            "def issue_token(secret: str, uid: str, exp: int) -> str:\n"
            f"    sig = hashlib.sha256(f'{{secret}}|{{uid}}|{{exp}}|{wire_version}'.encode()).hexdigest()[:16]\n"
            "    return f'{uid}:{exp}:{sig}'\n"
        )
    with open(os.path.join(pkg, "verifier.py"), "w", encoding="utf-8") as fh:
        fh.write(
            "import hashlib\n"
            "def verify_token(secret: str, token: str, now: int):\n"
            "    parts = token.split(':')\n"
            "    if len(parts) != 3:\n"
            "        return None\n"
            "    uid, exp_s, sig = parts\n"
            "    try:\n"
            "        exp = int(exp_s)\n"
            "    except ValueError:\n"
            "        return None\n"
            "    if exp < now:\n"
            "        return None\n"
            f"    want = hashlib.sha256(f'{{secret}}|{{uid}}|{{exp}}|{wire_version}'.encode()).hexdigest()[:16]\n"
            "    return uid if sig == want else None\n"
        )


def _write_handover_gold(ws: str) -> None:
    leg = os.path.join(ws, "legacy")
    os.makedirs(leg, exist_ok=True)
    with open(os.path.join(leg, "ledger.py"), "w", encoding="utf-8") as fh:
        fh.write(
            'RATES_TO_USD = {"USD": 1.0, "EUR": 1.10, "JPY": 0.0065}\n'
            "def post_entries(entries: list[dict]) -> dict:\n"
            "    balances, total_usd_cents, seen = {}, 0, set()\n"
            "    for item in entries:\n"
            "        ik = item['idempotency_key']\n"
            "        if ik in seen:\n"
            "            continue\n"
            "        seen.add(ik)\n"
            "        cur = item.get('currency')\n"
            "        if cur not in RATES_TO_USD:\n"
            "            raise ValueError(cur)\n"
            "        usd = round(int(item['amount']) * RATES_TO_USD[cur])\n"
            "        balances[item['account']] = balances.get(item['account'], 0) + usd\n"
            "        total_usd_cents += usd\n"
            "    return {'balances': balances, 'total_usd_cents': total_usd_cents}\n"
        )


class TestHarborBridge(unittest.TestCase):
    def test_harbor_roundtrip_gold_and_parsimony_penalty(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-h-") as tmp:
            out_dir = os.path.join(tmp, "dataset")
            dirs = export_harbor_dataset(out_dir)
            self.assertEqual(len(dirs), 3)

            # Verify every exported Harbor task bundle structure & tomllib parsing
            for tdir in dirs:
                toml_path = os.path.join(tdir, "task.toml")
                self.assertTrue(os.path.isfile(toml_path))
                with open(toml_path, "rb") as fh:
                    meta = tomllib.load(fh)
                self.assertEqual(meta["version"], "2.0")
                self.assertIn("coupling_rho", meta)
                self.assertIn("equal_token_budget", meta)
                self.assertTrue(os.path.isfile(os.path.join(tdir, "instruction.md")))
                self.assertTrue(os.path.isfile(os.path.join(tdir, "environment", "Dockerfile")))
                self.assertTrue(os.path.isfile(os.path.join(tdir, "seed_claims.jsonl")))
                test_sh = os.path.join(tdir, "tests", "test.sh")
                self.assertTrue(os.path.isfile(test_sh))
                self.assertTrue(os.access(test_sh, os.X_OK))
                for ag in meta["agents"]["order"]:
                    self.assertTrue(os.path.isfile(os.path.join(tdir, "agents", f"{ag}.md")))

            disjoint_dir = os.path.join(out_dir, "disjoint_noise")
            shift_dir = os.path.join(out_dir, "shift_handover")
            coupled_dir = os.path.join(out_dir, "hidden_coupling")

            # Verify 1-arg load_harbor_task spawns seed claims and dependency DAG onto a Fleet
            loaded = load_harbor_task(shift_dir)
            try:
                self.assertEqual(loaded["agent_order"], ["shift1", "shift2"])
                tasks = {t["agent"]: t for t in loaded["fleet"].tasks(all=True)}
                self.assertEqual(tasks["shift1"]["status"], "ready")
                self.assertEqual(tasks["shift2"]["status"], "blocked")
            finally:
                loaded["fleet"].close()
                if loaded["owns_fleet"] and os.path.isdir(loaded["home"]):
                    import shutil
                    shutil.rmtree(loaded["home"], ignore_errors=True)

            # 1) Gold execution on disjoint_noise with 0 needless messages -> pass=1, parsimony=1.0, reward=1.0
            agent = TzHarborAgent()

            def run_disjoint(extra_msgs: int):
                def _driver(fleet: Fleet, bundle: dict, ws: str) -> None:
                    for ag, scope in (("billing", "services/billing.py"), ("search", "services/search.py"), ("media", "services/media.py")):
                        s = fleet.join(ag)
                        fleet.call(s.token, "take", {})
                        hits = fleet.call(s.token, "find", {"about": scope})["ok"]
                        self.assertTrue(hits)
                        fleet.call(s.token, "read", {"address": hits[0]["address"]})
                        fleet.call(s.token, "note", {"text": f"editing {scope}", "writes": [scope]})
                        if ag == "billing":
                            for i in range(extra_msgs):
                                fleet.call(s.token, "send", {"to": "search", "body": f"needless ping {i}"})
                        fleet.call(s.token, "finish", {"result": f"{ag} ok"})
                    _write_disjoint_gold(ws)
                return _driver

            ws_clean = os.path.join(tmp, "ws_clean")
            res_clean = agent.run_trial(disjoint_dir, ws_clean, agent_fn=run_disjoint(0))
            self.assertEqual(res_clean["verifier_returncode"], 0)
            self.assertEqual(res_clean["pass"], 1)
            self.assertEqual(res_clean["components"]["all_features_pass"], 1)
            self.assertEqual(res_clean["components"]["zero_base_regressions"], 1)
            self.assertEqual(res_clean["components"]["parsimony_score"], 1.0)
            self.assertEqual(res_clean["components"]["causal_hygiene"], 1.0)
            self.assertEqual(res_clean["reward"], 1.0)
            with open(res_clean["reward_json_path"], "r", encoding="utf-8") as fh:
                rj = json.load(fh)
            self.assertEqual(rj["pass"], 1)
            with open(res_clean["reward_txt_path"], "r", encoding="utf-8") as fh:
                self.assertAlmostEqual(float(fh.read().strip()), 1.0, places=6)

            # 2) Inject 1 needless message + 20k tokens on rho == 0 -> pass=1, exact parsimony & token penalty!
            def run_disjoint_chatty(fleet: Fleet, bundle: dict, ws: str) -> None:
                run_disjoint(1)(fleet, bundle, ws)
                s = fleet.join("meter")
                fleet.spent(s, 20_000, input=15_000, output=5_000)
                fleet.gone(s.id, "exit")

            ws_chatty = os.path.join(tmp, "ws_chatty")
            res_chatty = agent.run_trial(disjoint_dir, ws_chatty, agent_fn=run_disjoint_chatty)
            self.assertEqual(res_chatty["pass"], 1)
            self.assertEqual(res_chatty["diagnostics"]["msgs_sent"], 1)
            self.assertEqual(res_chatty["diagnostics"]["total_tokens"], 20_000)
            self.assertAlmostEqual(res_chatty["components"]["parsimony_score"], 0.95, places=6)
            # 1.0 - 0.15*(20000/100000) - 0.05 = 0.92
            self.assertAlmostEqual(res_chatty["reward"], 0.92, places=6)

            # 2b) Standalone tests/test.sh works with ZERO PYTHONPATH (bare Harbor container simulation)
            import subprocess
            bare_dir = os.path.join(tmp, "bare_verifier")
            os.makedirs(bare_dir, exist_ok=True)
            bare_env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHON": sys.executable,  # the script would otherwise need python3 on PATH
                "TZ_WORKSPACE": ws_chatty,
                "TZ_VERIFIER_DIR": bare_dir,
                "TZ_FLEET_LOG": res_chatty["log_path"],
                "TZ_TASK_TOML": os.path.join(disjoint_dir, "task.toml"),
            }
            proc = subprocess.run([os.path.join(disjoint_dir, "tests", "test.sh")], env=bare_env, capture_output=True, text=True)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            with open(os.path.join(bare_dir, "reward.json"), "r", encoding="utf-8") as fh:
                bare_rj = json.load(fh)
            self.assertEqual(bare_rj["pass"], 1)
            self.assertAlmostEqual(bare_rj["components"]["parsimony_score"], 0.95, places=6)
            self.assertAlmostEqual(bare_rj["reward"], 0.92, places=6)

            # 3) Inject 6 needless messages on rho == 0 -> penalty capped at 0.25!
            ws_noisy = os.path.join(tmp, "ws_noisy")
            res_noisy = agent.run_trial(disjoint_dir, ws_noisy, agent_fn=run_disjoint(6))
            self.assertEqual(res_noisy["pass"], 1)
            self.assertAlmostEqual(res_noisy["components"]["parsimony_score"], 0.75, places=6)
            self.assertAlmostEqual(res_noisy["reward"], 0.75, places=6)

            # 4) Built-in `script` harness over real Unix socket Runner completes tasks, verifier rejects missing code (pass=0)
            ws_script = os.path.join(tmp, "ws_script")
            res_script = agent.run_trial(disjoint_dir, ws_script, harness="script", rules="collision")
            self.assertTrue(res_script["done"])
            self.assertEqual(res_script["pass"], 0)
            self.assertEqual(res_script["reward"], 0.0)

            # 5) Coupled scenario (rho=0.25 > 0): messages are NOT parsimony-penalized
            def run_coupled(fleet: Fleet, bundle: dict, ws: str) -> None:
                p = fleet.join("producer")
                c = fleet.join("consumer")
                fleet.call(p.token, "take", {})
                fleet.call(c.token, "take", {})
                fleet.call(p.token, "note", {"text": "claim contract", "writes": ["authpkg/issuer.py", "authpkg/contract"]})
                fleet.call(c.token, "note", {"text": "claim contract", "writes": ["authpkg/verifier.py", "authpkg/contract"]})
                fleet.call(p.token, "publish", {"key": "contract/wire-version", "about": ["authpkg/contract"], "claim": {"kind": "evidence", "priority": "high", "body": "v2-bridge-1"}})
                fleet.call(p.token, "send", {"to": "consumer", "body": "published wire version"})
                _write_coupling_gold(ws, "v2-bridge-1")
                fleet.call(p.token, "finish", {"result": "v2-bridge-1"})
                fleet.call(c.token, "finish", {"result": "synced"})

            res_coupled = agent.run_trial(coupled_dir, os.path.join(tmp, "ws_coupled"), agent_fn=run_coupled)
            self.assertEqual(res_coupled["pass"], 1)
            self.assertEqual(res_coupled["diagnostics"]["msgs_sent"], 1)
            self.assertGreaterEqual(res_coupled["diagnostics"]["collisions_detected"], 1)
            self.assertEqual(res_coupled["components"]["parsimony_score"], 1.0)
            self.assertEqual(res_coupled["reward"], 1.0)

            # 6) Shift handover + custom scenario export
            def run_shift(fleet: Fleet, bundle: dict, ws: str) -> None:
                s1 = fleet.join("shift1")
                t1 = fleet.call(s1.token, "take", {})["ok"]
                fleet.call(
                    s1.token,
                    "publish",
                    {"key": "handover/ledger", "about": ["legacy/ledger.py"], "claim": {"kind": "finding", "cites": [t1["address"]], "priority": "high", "body": "bugs 2&3 left"}},
                )
                fleet.call(s1.token, "finish", {"result": "handed over"})
                s2 = fleet.join("shift2")
                fleet.call(s2.token, "take", {})
                _write_handover_gold(ws)
                fleet.call(s2.token, "finish", {"result": "fixed all 3"})

            res_shift = agent.run_trial(shift_dir, os.path.join(tmp, "ws_shift"), rules="standing", agent_fn=run_shift)
            self.assertEqual(res_shift["pass"], 1)
            self.assertEqual(res_shift["components"]["zero_base_regressions"], 1)

            custom_dirs = export_harbor_dataset(
                os.path.join(tmp, "custom_ds"),
                scenarios=[{"id": "custom_ping", "regime": "disjoint_noise", "coupling_rho": 0.0, "agents": {"solo": "Do ping."}}],
            )
            self.assertEqual(len(custom_dirs), 1)
            with open(os.path.join(custom_dirs[0], "task.toml"), "rb") as fh:
                self.assertEqual(tomllib.load(fh)["id"], "custom_ping")

    def test_coordgym100_seed_claims_and_twist_events(self) -> None:
        from tz.integrations.harbor import load_twists

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-cg-") as tmp:
            os.makedirs(os.path.join(tmp, "agents"))
            with open(os.path.join(tmp, "task.toml"), "w", encoding="utf-8") as fh:
                fh.write(
                    'version = "2.0"\n'
                    'id = "click__option-type-and-default-reconciliation__069"\n'
                    'repo = "https://github.com/pallets/click"\n'
                )
            with open(os.path.join(tmp, "agents", "agent_1.md"), "w", encoding="utf-8") as fh:
                fh.write("Edit src/click/core.py in {workspace}.\n")
            rows = [
                {
                    "id": "spec_initial", "kind": "decision", "priority": "high",
                    "key": "initial.option-type-and-default-reconciliation", "about": ["click"],
                    "content": "Use the declared Click option type consistently.",
                },
                {
                    "id": "distractor_003", "kind": "finding", "priority": "low",
                    "key": "history.click.8231bdfa", "about": ["click", "utils"],
                    "source_ref": "click@8231bdfa790d (2025-06-17)",
                    "content": "Historical repo note: move header to top of",
                },
                {
                    "kind": "finding", "priority": "normal", "key": "history.click.ac6374c0",
                    "about": ["click"], "content": "Fix typo",
                },
                {
                    "claim": {"kind": "finding", "priority": "high", "body": "noted", "cites": ["note-1"]},
                    "key": "native/finding", "about": ["mod.py"],
                },
            ]
            with open(os.path.join(tmp, "seed_claims.jsonl"), "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")
            with open(os.path.join(tmp, "twists.json"), "w", encoding="utf-8") as fh:
                json.dump({
                    "regime": "midrun_twist",
                    "events": [
                        {"type": "shift_kill", "trigger_budget_fraction": 0.33, "preserve": ["repo_tree"]},
                        {
                            "type": "standing_claim_injection",
                            "trigger_budget_fraction": 0.3,
                            "target_agents": ["agent_1", "agent_2"],
                            "claim": {
                                "key": "twist.constraint.option-type-and-default-reconciliation",
                                "standing": True,
                                "content": "For an Enum choice, show the Enum value itself.",
                            },
                        },
                    ],
                }, fh)

            twists = load_twists(tmp)
            self.assertEqual(len(twists), 1)
            self.assertEqual(twists[0]["trigger_at_call_fraction"], 0.3)
            self.assertEqual(twists[0]["key"], "twist.constraint.option-type-and-default-reconciliation")
            self.assertEqual(twists[0]["claim"]["kind"], "decision")
            self.assertEqual(twists[0]["claim"]["priority"], "standing")
            self.assertEqual(twists[0]["claim"]["body"], "For an Enum choice, show the Enum value itself.")

            bundle = load_harbor_task(tmp, home=os.path.join(tmp, "home"))
            try:
                by_key = {c.get("key"): c for c in bundle["fleet"].state.claims.claims.values()}
                spec = by_key["initial.option-type-and-default-reconciliation"]
                self.assertEqual(spec["kind"], "decision")
                self.assertEqual(spec["body"], "Use the declared Click option type consistently.")
                mined = by_key["history.click.8231bdfa"]
                self.assertEqual(mined["kind"], "finding")
                self.assertEqual(mined["cites"], ["click@8231bdfa790d (2025-06-17)"])
                bare = by_key["history.click.ac6374c0"]
                self.assertEqual(bare["cites"], ["history.click.ac6374c0"])
                self.assertEqual(bare["priority"], "low")
                native = by_key["native/finding"]
                self.assertEqual(native["cites"], ["note-1"])
                self.assertEqual(native["body"], "noted")
                self.assertEqual(bundle["twists"], twists)
            finally:
                bundle["fleet"].close()


class TestVerifiersAndGRPO(unittest.TestCase):
    def test_first_pass_4_lane_race_and_zero_mean_group_advantage(self) -> None:
        race_task = {
            "name": "race-4",
            "regime": "first_pass",
            "rules": TournamentRules(),
            "rho": 0.0,
            "budget": 100_000,
            "tasks": [
                {"objective": "Solve shared benchmark bug", "agent": f"lane{i}", "key": f"first_pass/lane{i}"}
                for i in range(1, 5)
            ],
        }

        def race_policy(env: TzVerifiersEnv, obs: dict) -> None:
            # All 4 sibling lanes join and start working
            for i in range(1, 5):
                ag = f"lane{i}"
                env.step(ag, "take", {})
                env.step(ag, "note", {"text": f"{ag} exploring"})
            # lane1 finishes cleanly with 10k tokens and 0 msgs; others lose when first_pass cancels them
            env.record_usage("lane1", 10_000, input=8_000, output=2_000)
            env.record_usage("lane2", 12_000, input=10_000, output=2_000)
            env.record_usage("lane3", 9_000, input=7_000, output=2_000)
            env.record_usage("lane4", 15_000, input=12_000, output=3_000)
            env.step("lane1", "finish", {"result": "patch ready"})

        with TzVerifiersEnv() as env:
            ds = env.format_dataset()
            self.assertEqual(len(ds), 3)
            self.assertEqual(ds[0]["answer"], "disjoint_noise")

            ep = env.run_episode(race_task, race_policy, wait_mode="first_pass", k=1, reward_fn=lambda _f, _o: 1.0)
            self.assertTrue(ep["wait"]["done"])
            self.assertEqual(len(ep["wait"]["winners"]), 1)
            self.assertEqual(len(ep["wait"]["cancelled"]), 3)

            trajs = export_grpo_trajectories(ep["log_path"], reward=1.0, rho=0.0, budget=100_000)
            self.assertEqual(len(trajs), 4)

            expected_keys = {
                "fleet", "agent", "seat", "task", "calls", "tokens",
                "msgs_sent", "collisions", "written_behind",
                "raw_reward", "shaped_reward", "group_advantage",
            }
            for tr in trajs:
                self.assertEqual(set(tr.keys()), expected_keys)
                self.assertGreaterEqual(len(tr["calls"]), 2)

            by_agent = {tr["agent"]: tr for tr in trajs}
            want_win = compute_shaped_reward(1.0, tokens=10_000, budget=100_000, rho=0.0, msgs_sent=0, written_behind=0)
            self.assertAlmostEqual(want_win, 0.985, places=6)
            self.assertAlmostEqual(by_agent["lane1"]["shaped_reward"], want_win, places=6)
            for loser in ("lane2", "lane3", "lane4"):
                self.assertEqual(by_agent[loser]["raw_reward"], 0.0)
                self.assertEqual(by_agent[loser]["shaped_reward"], 0.0)

            advs = [tr["group_advantage"] for tr in trajs]
            mean_adv = sum(advs) / len(advs)
            std_adv = math.sqrt(sum((a - mean_adv) ** 2 for a in advs) / len(advs))
            self.assertAlmostEqual(mean_adv, 0.0, places=9)
            self.assertAlmostEqual(std_adv, 1.0, places=9)
            self.assertAlmostEqual(by_agent["lane1"]["group_advantage"], math.sqrt(3.0), places=9)
            for loser in ("lane2", "lane3", "lane4"):
                self.assertAlmostEqual(by_agent[loser]["group_advantage"], -1.0 / math.sqrt(3.0), places=9)

    def test_best_of_k_and_coupled_episode_and_written_behind_penalty(self) -> None:
        # 1) Coupled episode on TzVerifiersEnv (`hidden_coupling`, rho=0.25)
        def coupled_policy(env: TzVerifiersEnv, obs: dict) -> None:
            ws = obs["work_dir"]
            env.step("producer", "take", {})
            env.step("consumer", "take", {})
            env.step("producer", "note", {"text": "issuer work", "writes": ["authpkg/issuer.py", "authpkg/contract"]})
            env.step("consumer", "note", {"text": "verifier work", "writes": ["authpkg/verifier.py", "authpkg/contract"]})
            env.step(
                "producer",
                "publish",
                {"key": "contract/wire-version", "about": ["authpkg/contract"], "claim": {"kind": "evidence", "priority": "high", "body": "v2-grpo-7"}},
            )
            env.step("producer", "send", {"to": "consumer", "body": "contract up"})
            hits = env.step("consumer", "find", {"key": "contract/wire-version"})["result"]
            self.assertTrue(hits)
            claim = env.step("consumer", "read", {"address": hits[0]["address"]})["result"]
            self.assertEqual(claim["body"], "v2-grpo-7")
            _write_coupling_gold(ws, "v2-grpo-7")
            env.record_usage("producer", 20_000, input=16_000, output=4_000)
            env.record_usage("consumer", 10_000, input=8_000, output=2_000)
            env.step("producer", "finish", {"result": "v2-grpo-7"})
            env.step("consumer", "finish", {"result": "synced"})

        with TzVerifiersEnv() as env:
            ep = env.run_episode("hidden_coupling", coupled_policy)
            self.assertEqual(ep["raw_reward"], 1.0)
            self.assertEqual(ep["verdict"]["pass"], 1)
            by_ag = {tr["agent"]: tr for tr in ep["trajectories"]}
            self.assertEqual(set(by_ag.keys()), {"producer", "consumer"})
            # rho=0.25 > 0 -> producer's message is NOT parsimony-penalized
            self.assertAlmostEqual(by_ag["producer"]["shaped_reward"], 1.0 - 0.15 * (20_000 / 100_000), places=6)
            self.assertAlmostEqual(by_ag["consumer"]["shaped_reward"], 1.0 - 0.15 * (10_000 / 100_000), places=6)
            self.assertGreaterEqual(by_ag["producer"]["collisions"], 1)
            self.assertGreaterEqual(by_ag["consumer"]["collisions"], 1)
            self.assertEqual(by_ag["producer"]["group_advantage"], 0.0)
            self.assertEqual(by_ag["consumer"]["group_advantage"], 0.0)

        # 1b) 4-lane best_of_k race where all 4 lanes finish with varying tokens & needless msgs on rho=0.0
        bok_task = {
            "name": "bok-4",
            "regime": "best_of_k",
            "rules": TournamentRules(),
            "rho": 0.0,
            "budget": 100_000,
            "tasks": [
                {"objective": "Optimize parser", "agent": f"k{i}", "key": f"best_of_k/k{i}"}
                for i in range(1, 5)
            ],
        }

        def bok_policy(env: TzVerifiersEnv, obs: dict) -> None:
            specs = [("k1", 10_000, 0), ("k2", 20_000, 1), ("k3", 30_000, 2), ("k4", 40_000, 0)]
            for ag, toks, msgs in specs:
                env.step(ag, "take", {})
                for m in range(msgs):
                    env.step(ag, "send", {"to": "k1", "body": f"chatter {m}"})
                env.record_usage(ag, toks, input=toks, output=0)
                env.step(ag, "finish", {"result": f"{ag} ok"})

        with TzVerifiersEnv() as env:
            ep = env.run_episode(bok_task, bok_policy, reward_fn=lambda _f, _o: 1.0)
            by_k = {tr["agent"]: tr for tr in ep["trajectories"]}
            self.assertAlmostEqual(by_k["k1"]["shaped_reward"], 0.985, places=6)
            self.assertAlmostEqual(by_k["k2"]["shaped_reward"], 0.92, places=6)
            self.assertAlmostEqual(by_k["k3"]["shaped_reward"], 0.855, places=6)
            self.assertAlmostEqual(by_k["k4"]["shaped_reward"], 0.94, places=6)
            advs = [tr["group_advantage"] for tr in ep["trajectories"]]
            mean_adv = sum(advs) / len(advs)
            std_adv = math.sqrt(sum((a - mean_adv) ** 2 for a in advs) / len(advs))
            self.assertAlmostEqual(mean_adv, 0.0, places=9)
            self.assertAlmostEqual(std_adv, 1.0, places=9)
            self.assertGreater(by_k["k1"]["group_advantage"], by_k["k4"]["group_advantage"])
            self.assertGreater(by_k["k4"]["group_advantage"], by_k["k2"]["group_advantage"])
            self.assertGreater(by_k["k2"]["group_advantage"], by_k["k3"]["group_advantage"])

        # 2) Verify `written_behind > 0` AND `msgs_sent > 0` on rho=0.0 in `export_grpo_trajectories`
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-wb-") as tmp:
            log_path = os.path.join(tmp, "log.jsonl")
            events = [
                {"v": 2, "seq": 1, "t": "2026-12-04T12:00:00.000Z", "fleet": "wb", "kind": "fleet.open", "task": None, "agent": "coach", "trace": None, "body": {"salt": "abc"}},
                {"v": 2, "seq": 2, "t": "2026-12-04T12:00:01.000Z", "fleet": "wb", "kind": "seat.join", "task": None, "agent": "alice", "trace": None, "body": {"seat": "s1", "agent": "alice", "role": None}},
                {"v": 2, "seq": 3, "t": "2026-12-04T12:00:02.000Z", "fleet": "wb", "kind": "task.add", "task": "t1", "agent": "coach", "trace": None, "body": {"id": "t1", "objective": "work", "agent": "alice", "key": "k1", "parent": None}},
                {"v": 2, "seq": 4, "t": "2026-12-04T12:00:03.000Z", "fleet": "wb", "kind": "task.take", "task": "t1", "agent": "alice", "trace": None, "body": {"agent": "alice", "seat": "s1"}},
                {"v": 2, "seq": 5, "t": "2026-12-04T12:00:04.000Z", "fleet": "wb", "kind": "claim", "task": None, "agent": "coach", "trace": None, "body": {"id": "c1", "kind": "decision", "priority": "standing", "key": "policy/x", "body": "stop"}},
                {"v": 2, "seq": 6, "t": "2026-12-04T12:00:10.000Z", "fleet": "wb", "kind": "msg", "task": None, "agent": "alice", "trace": None, "body": {"id": "m1", "to": "bob", "body": "noise"}},
                {"v": 2, "seq": 7, "t": "2026-12-04T12:02:00.000Z", "fleet": "wb", "kind": "task.end", "task": "t1", "agent": "alice", "trace": None, "body": {"status": "completed", "result": "done"}},
            ]
            with open(log_path, "wb") as fh:
                for ev in events:
                    fh.write(encode_line(ev))

            trajs = export_grpo_trajectories(log_path, reward=1.0, rho=0.0, budget=100_000)
            self.assertEqual(len(trajs), 1)
            tr = trajs[0]
            self.assertEqual(tr["msgs_sent"], 1)
            self.assertEqual(tr["written_behind"], 1)
            # 1.0 - 0.05 (1 msg on rho=0) - 0.15 (1 written_behind) = 0.80
            self.assertAlmostEqual(tr["shaped_reward"], 0.80, places=6)

    def test_verifiers_upgrades_to_multiturn_env_subclass_when_installed(self) -> None:
        import importlib
        import sys
        import types
        from tz.integrations import verifiers as vf_mod

        class _FakeMultiTurnEnv:
            def __init__(self, max_turns: int = 16) -> None:
                self.base_max_turns = max_turns

        fake_pkg = types.ModuleType("verifiers")
        fake_pkg.MultiTurnEnv = _FakeMultiTurnEnv  # type: ignore[attr-defined]
        try:
            with mock.patch.dict(sys.modules, {"verifiers": fake_pkg}):
                reloaded = importlib.reload(vf_mod)
                self.assertTrue(reloaded.HAS_VERIFIERS)
                self.assertTrue(issubclass(reloaded.TzVerifiersEnv, _FakeMultiTurnEnv))
                with reloaded.TzVerifiersEnv(max_turns=12) as env:
                    self.assertEqual(env.base_max_turns, 12)
                    obs = env.reset("disjoint_noise")
                    self.assertEqual(len(obs["tasks"]), 3)
        finally:
            importlib.reload(vf_mod)


class TestLangChainToolkit(unittest.TestCase):
    def _exercise_toolkit(self, tk: TzToolkit, fleet: Fleet) -> None:
        tools = tk.get_tools()
        names = [t.name for t in tools]
        self.assertEqual(names, list(DEFAULT_TOOLS))
        by_name = {t.name: t for t in tools}

        # Validate OpenAI & Anthropic tool definitions across find, publish, note, take, finish
        for tname in ("find", "publish", "note", "take", "finish"):
            tool = by_name[tname]
            self.assertIsInstance(tool, TzTool)
            oa = tool.to_openai_tool()
            self.assertEqual(oa["type"], "function")
            self.assertEqual(oa["function"]["name"], tname)
            self.assertEqual(oa["function"]["parameters"]["type"], "object")
            an = tool.to_anthropic_tool()
            self.assertEqual(an["name"], tname)
            self.assertEqual(an["input_schema"]["type"], "object")

        # 1) publish
        pub_resp = by_name["publish"].invoke(
            {
                "key": "contract/api",
                "about": ["src/api.py"],
                "claim": {"kind": "evidence", "priority": "high", "body": "v2-json"},
            }
        )
        self.assertIn("ok", pub_resp)
        claim_addr = pub_resp["ok"]

        # 2) find & read (also exercise JSON string input & __call__)
        find_resp = by_name["find"].invoke(json.dumps({"key": "contract/api"}))
        self.assertEqual(len(find_resp["ok"]), 1)
        self.assertEqual(find_resp["ok"][0]["address"], claim_addr)
        read_resp = by_name["read"](address=claim_addr)
        self.assertEqual(read_resp["ok"]["body"], "v2-json")

        # 2b) send, recv, tasks
        send_resp = by_name["send"].invoke({"to": tk.agent, "body": "self-check"})
        self.assertIn("ok", send_resp)
        recv_resp = by_name["recv"].invoke({})
        self.assertEqual(recv_resp["ok"]["body"], "self-check")
        tasks_resp = by_name["tasks"].invoke({"all": True})
        self.assertGreaterEqual(len(tasks_resp["ok"]), 1)

        # 3) take -> note -> finish
        take_resp = by_name["take"].invoke({})
        self.assertIn("ok", take_resp)
        self.assertIsNotNone(take_resp["ok"])
        taddr = take_resp["ok"]["address"]

        note_resp = by_name["note"].invoke({"text": "editing api", "writes": ["src/api.py"]})
        self.assertEqual(note_resp["ok"]["address"], taddr)
        self.assertEqual(note_resp["ok"]["writes"], ["src/api.py"])

        fin_resp = by_name["finish"].invoke({"result": "api ready"})
        self.assertEqual(fin_resp["ok"]["status"], "completed")

        # Verify task completed on Fleet
        self.assertEqual(fleet.read(taddr)["status"], "completed")

    def test_toolkit_in_process_fleet_mode(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-lc-") as tmp:
            with Fleet("lc-inproc", home=tmp, rules=CollisionRules()) as fleet:
                fleet.spawn("Implement API", agent="worker", key="k/api")
                with TzToolkit(fleet, "worker", role="dev") as tk:
                    self._exercise_toolkit(tk, fleet)

    def test_toolkit_live_socket_daemon_mode(self) -> None:
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-ls-") as tmp:
            with Fleet("lc-sock", home=tmp, rules=CollisionRules()) as fleet:
                fleet.spawn("Implement API over socket", agent="sockworker", key="k/sock")
                with serve(fleet, home=tmp):
                    with TzToolkit("lc-sock", "sockworker", role="dev", home=tmp) as tk:
                        self._exercise_toolkit(tk, fleet)

    def test_toolkit_upgrades_when_langchain_structured_tool_present(self) -> None:
        class _FakeStructuredTool:
            def __init__(self, func, name, description):
                self.func = func
                self.name = name
                self.description = description

            @classmethod
            def from_function(cls, func, name, description):
                return cls(func, name, description)

            def invoke(self, inp):
                return self.func(**(inp or {}))

        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tz-lcu-") as tmp:
            with Fleet("lc-up", home=tmp) as fleet:
                fleet.spawn("Test upgrade", agent="u1")
                with mock.patch.object(lc_mod, "_StructuredTool", _FakeStructuredTool):
                    with TzToolkit(fleet, "u1") as tk:
                        tools = tk.get_tools()
                        self.assertEqual(len(tools), len(DEFAULT_TOOLS))
                        self.assertIsInstance(tools[0], _FakeStructuredTool)
                        self.assertTrue(hasattr(tools[0], "to_openai_tool"))
                        self.assertTrue(hasattr(tools[0], "to_anthropic_tool"))
                        take_res = next(t for t in tools if t.name == "take").invoke({})
                        self.assertEqual(take_res["ok"]["agent"], "u1")


class TestOutcomeAndProcessChecks(unittest.TestCase):
    def test_a_failed_process_check_fails_pass_but_not_outcome_pass(self) -> None:
        code = ["roundtrip_ok", "tamper_rejected", "expired_rejected"]
        process = ["contract_published"]
        spend = dict(tokens=20_000, budget=100_000)

        # The code works and nothing was published: a run with no fleet.
        no_fleet = compute_reward_report(all_features_pass=0, features_passed=code, features_failed=process, process_checks=process, **spend)
        self.assertEqual((no_fleet["pass"], no_fleet["reward"]), (0, 0.0))
        self.assertEqual((no_fleet["outcome_pass"], no_fleet["outcome_reward"]), (1, 0.97))
        self.assertEqual(no_fleet["process"], {"contract_published": 0})

        # Everything passes. Messages and a written-behind edit lower `reward` only.
        full = compute_reward_report(
            all_features_pass=1, features_passed=[*process, *code], process_checks=process, msgs_sent=2, written_behind=1, **spend,
        )
        self.assertEqual((full["pass"], full["reward"]), (1, 0.72))
        self.assertEqual((full["outcome_pass"], full["outcome_reward"]), (1, 0.97))
        self.assertEqual(full["process"], {"contract_published": 1})

        # A failed check on the code fails both. So does a base regression, and so does a fail with no check named.
        for broken in (
            dict(features_passed=code[:1], features_failed=[*process, *code[1:]]),
            dict(features_passed=code, features_failed=process, zero_base_regressions=0),
            dict(),
        ):
            rep = compute_reward_report(all_features_pass=0, process_checks=process, **spend, **broken)
            self.assertEqual((rep["pass"], rep["outcome_pass"], rep["outcome_reward"]), (0, 0, 0.0), broken)

        # No process checks named: the old score, and outcome equals it.
        old = compute_reward_report(all_features_pass=0, features_passed=code, features_failed=process, **spend)
        self.assertEqual((old["pass"], old["outcome_pass"], old["process"]), (0, 0, {}))


if __name__ == "__main__":
    unittest.main()
