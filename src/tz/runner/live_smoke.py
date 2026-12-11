"""Live multi-harness validation suite for Thinkzero v2 (`claude`, `codex`, `pi`, `mixed`).

Tests an authentic "messy workspace" coordination scenario on Protocol v2:
1. Seeded global log with relevant architecture decisions AND irrelevant distractor noise (tests selective agentic pull via `find(about=...)`).
2. Two parallel seats (`alpha`, `beta`) working on coupled subsystems where `writes` collide on a shared schema (`schema/session.json`), requiring keyed `publish(key=...)` + `recv()` alignment.
3. A dependent verifier task (`verify`, `needs=[t_alpha, t_beta]`) that only unblocks when BOTH complete, verifies consistency via `find`/`read`, and calls `score()`.
"""

from __future__ import annotations

import argparse
import os
import sys
import tempfile
import time

from tz import CollisionRules, Fleet
from tz.daemon.server import serve
from tz.runner import Runner
from tz.cli.log_report import analyze_log
from tz.cli.status_table import build_board, render_board_markdown

MAGIC_TOKEN = "tz2-epoch-741"
DISTRACTORS = [
    ("billing/stripe.py", "Stripe webhook retry backoff is 30s, 120s, 600s."),
    ("ui/theme.css", "Primary signal accent is #ff4d00 on #fafaf9 paper."),
    ("cad/step_parser.py", "STEP AP214 entities must preserve millimeter units."),
    ("infra/redis.conf", "Port 6380 is isolated for local benchmark spools."),
]


def make_evaluator():
    def evaluate(reads) -> dict[str, float | int]:
        tasks = reads.tasks(all=True)
        done = {t["key"]: t for t in tasks if t["status"] == "completed"}
        found = reads.find(key="contract/session")
        contract_ok = 1 if (found and MAGIC_TOKEN in str(found[0].get("head", "")) + str(reads.read(found[0]["address"]))) else 0
        verify_ok = 1 if ("verify" in done and MAGIC_TOKEN in str(reads.read(done["verify"]["address"]))) else 0
        parts = sum(1 for k in ("alpha", "beta", "verify") if k in done) / 3.0
        return {"parts": round(parts, 2), "contract": contract_ok, "verified": verify_ok, "total": int(parts == 1.0 and contract_ok and verify_ok)}

    return evaluate


def run_live_smoke(harness: str, timeout: float = 120.0) -> int:
    t0 = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="tz-v2-live-") as tmp:
        with Fleet("smoke", home=tmp, evaluator=make_evaluator(), score=True, boards={"runner": []}, rules=CollisionRules()) as fleet:
            # 1. Seed distractor claims + 1 target architecture decision
            for path, text in DISTRACTORS:
                fleet.publish({"kind": "evidence", "priority": "low", "body": text}, key=f"doc/{path}", about=[path])
            fleet.publish(
                {
                    "kind": "decision",
                    "priority": "low",
                    "body": f"Session contract token MUST be '{MAGIC_TOKEN}' with field `session_epoch: int`.",
                },
                key="spec/auth-session",
                about=["auth/session.py"],
            )

            t_a = fleet.spawn(
                "You own `alpha`. 1) Call `find` with `about='auth/session.py'` (and `read` the hit) to pull the required session contract token (ignore unrelated docs). "
                "2) Call `note` with `writes=['auth/session.py']`. "
                "3) Call `publish` with `key='contract/session'`, `about=['auth/session.py']`, and `claim={'kind': 'evidence', 'priority': 'high', 'body': '<the exact token you found>'}`. "
                "4) Call `finish` with the token.",
                agent="alpha",
                key="alpha",
            )
            t_b = fleet.spawn(
                "You own `beta`. 1) Call `note` with `writes=['auth/session.py']` to register your write footprint. "
                "2) Call `find` with `about='auth/session.py'` and `read` the hit to pull the required session contract token. "
                "3) Call `finish` with `{ 'consumer_ready': True, 'token': '<the exact token>' }`.",
                agent="beta",
                key="beta",
            )
            t_v = fleet.spawn(
                "You own `verify` (unblocked after alpha and beta complete). "
                "1) Call `find` with `key='contract/session'` and `read` the claim to verify the published token. "
                "2) Call `score` once to record the evaluator score. "
                "3) Call `finish` with the verified token string.",
                needs=[t_a, t_b],
                agent="verifier",
                key="verify",
            )

            pi_bin = os.path.expanduser("~/.cache/thinkzero/pi-2/prefix/bin/pi")
            pi_agent = os.path.expanduser("~/.cache/thinkzero/pi-2/agent")
            pi_opts = {
                "harness": "pi",
                "model": "openai-codex/gpt-5.4",
                **({"bin": pi_bin} if os.path.isfile(pi_bin) else {}),
                **({"agent_dir": pi_agent} if os.path.isdir(pi_agent) else {}),
            }

            if harness == "mixed":
                seats = {
                    "alpha": {"harness": "claude", "model": "haiku"},
                    "beta": {"harness": "codex", "model": "gpt-5.4"},
                    "verifier": dict(pi_opts),
                }
            elif harness == "pi":
                seats = {a: dict(pi_opts) for a in ("alpha", "beta", "verifier")}
            elif harness == "codex":
                seats = {a: {"harness": "codex", "model": "gpt-5.4"} for a in ("alpha", "beta", "verifier")}
            elif harness == "claude":
                seats = {a: {"harness": "claude", "model": "haiku"} for a in ("alpha", "beta", "verifier")}
            else:
                raise ValueError(f"unsupported harness: {harness}")

            with serve(fleet, home=tmp) as door:
                with Runner(fleet, door, seats=seats) as runner:
                    ok = runner.wait([t_a, t_b, t_v], timeout=timeout)
                    if runner.errors or runner.moved:
                        print(f"Runner errors: {runner.errors} moved: {runner.moved}", file=sys.stderr)

            elapsed = time.monotonic() - t0
            board_md = render_board_markdown(build_board(fleet.path))
            rep = analyze_log(fleet.path)
            # Evaluate final score directly via a quick scorer seat if verifier missed calling score()
            s = fleet.join("judge")
            score_res = fleet.call(s.token, "score", {})
            fleet.gone(s.id, "exit")

            print(f"=== LIVE RUN ({harness}) finished in {elapsed:.1f}s (ok={ok}) ===")
            print(f"Score: {score_res.get('ok')}")
            print(f"Tokens & Efficiency: {rep['tokens']}")
            print(f"Collisions detected: {rep['collisions']}")
            print(board_md)
            score_val = (score_res.get("ok") or {}).get("total", 0)
            return 0 if (ok and score_val == 1) else 1


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--harness", choices=("claude", "codex", "pi", "mixed"), default="mixed")
    p.add_argument("--timeout", type=float, default=120.0)
    args = p.parse_args()
    return run_live_smoke(args.harness, timeout=args.timeout)


if __name__ == "__main__":
    raise SystemExit(main())
