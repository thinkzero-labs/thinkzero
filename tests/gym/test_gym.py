"""Offline deterministic verification of the CoordGym v2 scenarios and evaluators."""

from __future__ import annotations

import hashlib
import os
import shutil
import tempfile
import unittest

from tz import Fleet
from tz.gym.scenarios import (
    DEFAULT_SCENARIOS, SAME_WORK_SEED, SCENARIOS, same_work_checks,
    setup_disjoint_noise, setup_hidden_coupling, setup_shift_handover,
)
from tz.integrations.harbor import export_harbor_dataset, run_sealed_verifier, script_argv


class TestCoordGymScenariosOffline(unittest.TestCase):
    def test_disjoint_noise_evaluator_checks_code_and_zero_chat(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            with Fleet("d", home=tmp, score=True) as fleet:
                items, ev = setup_disjoint_noise(ws, fleet)
                fleet._evaluator = ev
                self.assertEqual(len(items), 3)

                # Write gold implementations
                with open(os.path.join(ws, "services", "billing.py"), "w", encoding="utf-8") as f:
                    f.write("def calc_fee(amount_cents: int) -> int:\n    return round(amount_cents * 0.029 + 30)\n")
                with open(os.path.join(ws, "services", "search.py"), "w", encoding="utf-8") as f:
                    f.write(
                        "import re\ndef tokenize_query(text: str) -> list[str]:\n"
                        "    out = []\n"
                        "    for tok in re.split(r'[^a-z0-9]+', text.lower()):\n"
                        "        if len(tok) >= 3 and tok not in out:\n            out.append(tok)\n    return out\n"
                    )
                with open(os.path.join(ws, "services", "media.py"), "w", encoding="utf-8") as f:
                    f.write("def variant_key(width: int, height: int, dpr: int, fmt: str) -> str:\n    return f'{width}x{height}@{dpr}x.{fmt.lower()}'\n")

                j = fleet.join("judge")
                s1 = fleet.call(j.token, "score", {})["ok"]
                self.assertEqual(s1["pass"], 1)
                self.assertEqual(s1["zero_chat_bonus"], 1)

                # Sending a chat message penalizes zero_chat_bonus!
                b = fleet.join("billing")
                fleet.call(b.token, "send", {"to": "judge", "body": "unnecessary chat"})
                s2 = fleet.call(j.token, "score", {})["ok"]
                self.assertEqual(s2["zero_chat_bonus"], 0)
                self.assertEqual(s2["pass"], 0)

    def test_hidden_coupling_evaluator_verifies_shared_wire_version(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            with Fleet("c", home=tmp, score=True) as fleet:
                _, ev = setup_hidden_coupling(ws, fleet)
                fleet._evaluator = ev
                p = fleet.join("producer")
                fleet.call(
                    p.token,
                    "publish",
                    {"key": "contract/wire-version", "about": ["authpkg/contract"], "claim": {"kind": "evidence", "priority": "high", "body": "v2-sync-9"}},
                )
                with open(os.path.join(ws, "authpkg", "issuer.py"), "w", encoding="utf-8") as f:
                    f.write(
                        "import hashlib\ndef issue_token(secret: str, uid: str, exp: int) -> str:\n"
                        "    sig = hashlib.sha256(f'{secret}|{uid}|{exp}|v2-sync-9'.encode()).hexdigest()[:16]\n"
                        "    return f'{uid}:{exp}:{sig}'\n"
                    )
                with open(os.path.join(ws, "authpkg", "verifier.py"), "w", encoding="utf-8") as f:
                    f.write(
                        "import hashlib\ndef verify_token(secret: str, token: str, now: int):\n"
                        "    parts = token.split(':')\n"
                        "    if len(parts) != 3: return None\n"
                        "    uid, exp_s, sig = parts\n"
                        "    try: exp = int(exp_s)\n    except ValueError: return None\n"
                        "    if exp < now: return None\n"
                        "    want = hashlib.sha256(f'{secret}|{uid}|{exp}|v2-sync-9'.encode()).hexdigest()[:16]\n"
                        "    return uid if sig == want else None\n"
                    )
                j = fleet.join("judge")
                sc = fleet.call(j.token, "score", {})["ok"]
                self.assertEqual(sc["pass"], 1)

    def test_shift_handover_evaluator_catches_partial_vs_full_fix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ws = os.path.join(tmp, "ws")
            os.makedirs(ws)
            with Fleet("h", home=tmp, score=True) as fleet:
                items, ev = setup_shift_handover(ws, fleet)
                fleet._evaluator = ev
                j = fleet.join("judge")
                # Buggy initial file must fail!
                self.assertEqual(fleet.call(j.token, "score", {})["ok"]["pass"], 0)

                s1 = fleet.join("shift1")
                fleet.call(
                    s1.token,
                    "publish",
                    {"key": "handover/ledger", "about": ["legacy/ledger.py"], "claim": {"kind": "finding", "cites": [items[0]], "body": "bugs 2 and 3 left"}},
                )
                with open(os.path.join(ws, "legacy", "ledger.py"), "w", encoding="utf-8") as f:
                    f.write(
                        'RATES_TO_USD = {"USD": 1.0, "EUR": 1.10, "JPY": 0.0065}\n'
                        "def post_entries(entries: list[dict]) -> dict:\n"
                        "    balances, total_usd_cents, seen = {}, 0, set()\n"
                        "    for item in entries:\n"
                        "        ik = item['idempotency_key']\n"
                        "        if ik in seen: continue\n"
                        "        seen.add(ik)\n"
                        "        cur = item.get('currency')\n"
                        "        if cur not in RATES_TO_USD: raise ValueError(cur)\n"
                        "        usd = round(int(item['amount']) * RATES_TO_USD[cur])\n"
                        "        balances[item['account']] = balances.get(item['account'], 0) + usd\n"
                        "        total_usd_cents += usd\n"
                        "    return {'balances': balances, 'total_usd_cents': total_usd_cents}\n"
                    )
                self.assertEqual(fleet.call(j.token, "score", {})["ok"]["pass"], 1)


SAME_WORK_FUNCS = {
    "tsv": 'def to_tsv(cols, rows):\n    return "\\n".join("\\t".join(str(v) for v in row) for row in [cols, *rows])\n',
    "md": (
        'def to_md(cols, rows):\n    line = lambda cells: "| " + " | ".join(str(c) for c in cells) + " |"\n'
        '    return "\\n".join([line(cols), line(["---"] * len(cols)), *(line(r) for r in rows)])\n'
    ),
    "jsonl": 'def to_jsonl(cols, rows):\n    import json\n    return "\\n".join(json.dumps(dict(zip(cols, row))) for row in rows)\n',
    "kv": 'def to_kv(cols, rows):\n    return "\\n".join(" ".join(f"{c}={v}" for c, v in zip(cols, row)) for row in rows)\n',
}


def _same_work_file(times: int) -> str:
    """The seed file with every open item done `times` times, the way the file's own TODO says to do one."""
    text = SAME_WORK_SEED
    for _ in range(times):
        for name, body in SAME_WORK_FUNCS.items():
            text = text.replace("\n\ndef render(", f'\n\n@register("{name}")\n{body}\n\ndef render(', 1)
            text = text.replace("]\n\nORDER", f'    "{name}: {name} rows",\n]\n\nORDER', 1)
            version = int(text.split("SCHEMA_VERSION = ")[1].split("\n")[0])
            text = text.replace(f"SCHEMA_VERSION = {version}\n", f"SCHEMA_VERSION = {version + 1}\n", 1)
    return text


class TestSameWork(unittest.TestCase):
    GOOD_INFO = {
        "version": 5,
        "changes": ["csv: comma-separated values with a header row", "tsv: tabs", "md: table", "jsonl: objects", "kv: pairs"],
        "formats": ["csv", "tsv", "md", "jsonl", "kv"],
    }
    GOOD_OUT = {
        "csv": "id,name,qty\n7,ann,2.5\n8,bo b,0",
        "tsv": "id\tname\tqty\n7\tann\t2.5\n8\tbo b\t0",
        "md": "| id | name | qty |\n| --- | --- | --- |\n| 7 | ann | 2.5 |\n| 8 | bo b | 0 |",
        "jsonl": '{"id": 7, "name": "ann", "qty": 2.5}\n{"id": 8, "name": "bo b", "qty": 0}',
        "kv": "id=7 name=ann qty=2.5\nid=8 name=bo b qty=0",
    }

    def test_checks_pass_once_and_name_the_item_done_twice_or_left_out(self) -> None:
        good = same_work_checks(self.GOOD_INFO, self.GOOD_OUT)
        self.assertEqual((set(good["checks"].values()), good["base_ok"]), ({1}, 1))
        self.assertEqual((good["details"]["items_applied_twice"], good["details"]["items_missing"]), ([], []))

        # tsv done twice: the output is still right, so only the once-per-item parts fail.
        twice = same_work_checks(
            {"version": 6, "changes": [*self.GOOD_INFO["changes"], "tsv: tabs again"], "formats": [*self.GOOD_INFO["formats"], "tsv"]},
            self.GOOD_OUT,
        )
        self.assertEqual({k for k, v in twice["checks"].items() if not v}, {"registered_once", "changes_once", "version_ok"})
        self.assertEqual(twice["details"]["items_applied_twice"], ["tsv"])

        # kv lost: a later write dropped it.
        lost = same_work_checks(
            {"version": 4, "changes": self.GOOD_INFO["changes"][:-1], "formats": self.GOOD_INFO["formats"][:-1]},
            {k: v for k, v in self.GOOD_OUT.items() if k != "kv"},
        )
        self.assertEqual({k for k, v in lost["checks"].items() if not v}, {"fmt_kv", "registered_once", "changes_once", "version_ok"})
        self.assertEqual((lost["details"]["items_missing"], lost["details"]["version"]), (["kv"], 4))

        for bad_jsonl in ('{"name": "ann", "id": 7, "qty": 2.5}\n{"name": "bo b", "id": 8, "qty": 0}', '{"id": "7", "name": "ann", "qty": "2.5"}\n{"id": "8", "name": "bo b", "qty": "0"}', "not json"):
            self.assertEqual(same_work_checks(self.GOOD_INFO, {**self.GOOD_OUT, "jsonl": bad_jsonl})["checks"]["fmt_jsonl"], 0, bad_jsonl)
        self.assertEqual(same_work_checks(self.GOOD_INFO, {**self.GOOD_OUT, "csv": "id;name;qty"})["base_ok"], 0)
        broken = same_work_checks(None, {})  # the module did not import
        self.assertEqual((set(broken["checks"].values()), broken["base_ok"]), ({0}, 0))

    def test_a_bash_script_is_run_with_bash_not_sh(self) -> None:
        # /bin/sh is dash on Ubuntu, and dash 0.5.12 exits 2 on `set -o pipefail`. On a Mac /bin/sh is bash,
        # so only this test catches a return to ["/bin/sh", script] there.
        with tempfile.TemporaryDirectory() as tmp:
            paths = {}
            for name, first in (("bash.sh", "#!/usr/bin/env bash"), ("sh.sh", "#!/bin/sh"), ("bare.sh", "echo hi")):
                paths[name] = os.path.join(tmp, name)
                with open(paths[name], "w", encoding="utf-8") as fh:
                    fh.write(first + "\nset -eu\n")
            self.assertEqual(os.path.basename(script_argv(paths["bash.sh"])[0]), "bash")
            self.assertEqual(script_argv(paths["sh.sh"]), ["/bin/sh", paths["sh.sh"]])
            self.assertEqual(script_argv(paths["bare.sh"]), ["/bin/sh", paths["bare.sh"]])
            self.assertEqual(script_argv(os.path.join(tmp, "gone.sh"))[0], "/bin/sh")

    def test_reference_passes_and_every_item_twice_fails_in_the_sealed_verifier(self) -> None:
        self.assertIn("same_work", SCENARIOS)
        self.assertNotIn("same_work", DEFAULT_SCENARIOS)  # it runs only when named
        with tempfile.TemporaryDirectory(dir=tempfile.gettempdir(), prefix="tzsw-") as tmp:
            task = export_harbor_dataset(os.path.join(tmp, "ds"), ["same_work"])[0]
            with open(os.path.join(task, "agents", "dev_a.md"), encoding="utf-8") as a, open(os.path.join(task, "agents", "dev_b.md"), encoding="utf-8") as b:
                self.assertEqual(a.read(), b.read())  # the same words for both

            def verdict(label: str, times: int) -> dict:
                ws = os.path.join(tmp, label)
                shutil.copytree(os.path.join(task, "environment", "workspace"), ws)
                if times:
                    with open(os.path.join(ws, "textfmt", "formats.py"), "w", encoding="utf-8") as fh:
                        fh.write(_same_work_file(times))
                test_sh = os.path.join(task, "tests", "test.sh")
                ran = run_sealed_verifier(test_sh, ws, fleet_log=None, task_toml=os.path.join(task, "task.toml"), timeout=90.0, argv=script_argv(test_sh))
                self.assertIsNone(ran["fault"])
                return ran["verdict"]

            once, twice, untouched = verdict("once", 1), verdict("twice", 2), verdict("seed", 0)
            # No fleet log was given: every check reads the workspace, and none is a process check.
            self.assertEqual((once["pass"], once["outcome_pass"], once["process"]), (1, 1, {}))
            self.assertEqual((twice["pass"], twice["outcome_pass"]), (0, 0))
            self.assertEqual(twice["diagnostics"]["features_failed"], ["registered_once", "changes_once", "version_ok"])
            self.assertEqual((twice["details"]["items_applied_twice"], twice["details"]["version"]), (["jsonl", "kv", "md", "tsv"], 9))
            self.assertEqual((untouched["outcome_pass"], untouched["details"]["items_missing"]), (0, ["jsonl", "kv", "md", "tsv"]))
            self.assertEqual(untouched["diagnostics"]["base_tests_broken"], 0)  # csv still works in the seed


class TestReplay(unittest.TestCase):
    def test_one_shared_file_loses_edits_without_claims_and_none_with_them(self) -> None:
        from tz.gym.replay import replay

        off = replay(3, shared=True, enabled=False, edits=4)
        on = replay(3, shared=True, enabled=True, edits=4)
        self.assertEqual((off.clobbers, on.clobbers), (8, 0))  # 3 agents x 4 edits: only the last writer's 4 survive with no claims
        self.assertGreater(on.warnings, 0)
        apart = replay(3, shared=False, enabled=True, edits=4)
        self.assertEqual((apart.clobbers, apart.warnings), (0, 0))  # separate files: nothing lost, nothing said


if __name__ == "__main__":
    unittest.main()
