# RL task set

Recipe. You have a large pile of your own data. You want hard, checkable tasks made from it. Many agents on different harnesses can mine it at once, if no two read the same shard and one gate reviews what they make. tz does those parts. It does not do the data parts. Nothing here shows a fleet makes better tasks than one agent at equal cost, only that the seats do not collide while they try.

Every command on this page was run on tz 2.1.0 in a scratch home, with the output pasted.

```text
 shard-00 ──► miner-1 (Claude Code) ──┐
                                      ├──► task/* records ──► review/all ──► score
 shard-01 ──► miner-2 (Pi) ───────────┘    in the log         (needs t1, t2)
```

## Status

| Step | Status | How |
|---|---|---|
| Tasks from a program file | Built | `TASKS` in a file given to `tz up` |
| A review task that waits for the rest | Built | `needs`. It shows `blocked` until they finish |
| One seat per shard | Built | `tz claim data://corpus/shard-00 --mode exclusive` |
| Scoring | Built, in Python | `evaluator` on a `Fleet`, called through `score` |
| Seats on Claude Code, Codex, Pi | By hand | point each harness at the fleet |
| Cut data into shards | Not built | you do it |
| Task schema, verifiers, dedup, export | Not built | you do it |
| `SEATS` in a program file | Not built | `tz up` reads it and starts nothing |

## Program

A program is a Python file with `NAME`, `FLEET` and `TASKS`. The review task `needs` the mining tasks. Save it as `fleet.py`:

```python
from tz import StandingRules

NAME = "rl"
FLEET = {"captains": ["lead"], "rules": StandingRules()}
SHARDS = ["shard-00", "shard-01"]
TASKS = [
    {"key": f"mine/{s}", "objective": f"Write task candidates from data://corpus/{s}", "about": [f"data://corpus/{s}"]}
    for s in SHARDS
] + [
    {"key": "review/all", "objective": "Review every candidate", "needs": [f"tz://rl/task/t{i}" for i in (1, 2)], "agent": "lead"},
]
```

Tasks get the addresses `tz://rl/task/t1`, `t2` and so on, in the order of `TASKS`. More on `needs`: [Conditional task DAGs](PROTOCOL.md#conditional-task-dags-needs-needs_any-first_pass).

## Start

```sh
tz up fleet.py -d
TZ_FLEET=rl tz tasks --jsonl
```

```text
{"address":"tz://rl/task/t1","key":"mine/shard-00","agent":null,"holder":null,"status":"ready","writes":[],"head":"Write task candidates from data://corpus/shard-00"}
{"address":"tz://rl/task/t2","key":"mine/shard-01","agent":null,"holder":null,"status":"ready","writes":[],"head":"Write task candidates from data://corpus/shard-01"}
{"address":"tz://rl/task/t3","key":"review/all","agent":"lead","holder":null,"status":"blocked","writes":[],"head":"Review every candidate"}
```

## Seats

Any harness that can run a shell command can be a seat. Give each one the fleet and a name:

```sh
export TZ_FLEET=rl TZ_AGENT=miner-1
```

Start each seat yourself, one terminal each, and give them all the same loop: take a task, do it, finish it, take another. A harness with MCP can use `tz relay --fleet rl`. A Pi seat takes the extension installed with `--fleet rl`, see [Pi](pi.md). `tz init` binds a Claude Code session to the repo's own fleet, not `rl`, so a Claude Code seat here runs `tz` from its shell with the two variables set.

## Mine

One seat takes a task, claims its shard so no other seat reads it, stores a record and lets go:

```sh
tz take --jsonl
tz claim data://corpus/shard-00 "mine candidates" --mode exclusive --ttl 900
tz put task/shard-00-1 --file cand.json --about data://corpus/shard-00
tz finish "1 candidate"
tz done data://corpus/shard-00
```

```text
{"id": "t1", "address": "tz://rl/task/t1", "key": "mine/shard-00", "objective": "Write task candidates from data://corpus/shard-00", "holder": "miner-1", "about": ["data://corpus/shard-00"], "status": "running"}
ok claim data://corpus/shard-00 exclusive agent=miner-1 lease=b16e14c3701f40b9 ttl=900s
ok put task/shard-00-1 tz://rl/claim/278d63562fb1eca4
ok finish tz://rl/task/t1 completed
ok done data://corpus/shard-00 released
```

A second seat that reaches for the same shard gets exit 3:

```text
tz claim: exclusive conflict: data://corpus/shard-00 held by miner-1. Try: tz wait --scope data://corpus/shard-00
```

It waits with `tz wait --scope data://corpus/shard-00` or takes another task. If a seat dies, its shard frees itself when the lease lapses, 900 seconds here.

What goes in `cand.json` is up to you, such as a prompt, a verifier command and a source pointer. tz stores it and checks none of it.

## Review

When both mining tasks finish, `review/all` turns from `blocked` to `ready`. The reviewer is any seat, a person or a stronger model. It reads every candidate and writes one `review/<id>` record each:

```sh
export TZ_FLEET=rl TZ_AGENT=lead
tz take --jsonl
tz find --about data://corpus/ --jsonl | tz read --jsonl
tz put review/shard-00-1 '{"of": "task/shard-00-1", "keep": true}'
tz finish "reviewed 2, kept 1"
```

For code tasks in the Harbor or CoordGym layout (`task.toml`, `gold/`, `tests/`), `tz audit-tasks <dir>` runs six gates with no model calls. With `--json` each gate is `true` (passed), `false` (ran and failed) or `"not_run"` (skipped, as gates 3 to 6 are with `--schema-only`). A `--schema-only` run exits 0 when gates 1 and 2 pass, but `admitted` stays `false`: read that, not the exit code, to know a task passed all six. Gate 4 needs a gold reward above 0.8. A task with a noisy reward can set its own minimum in `task.toml`: `min_gold_reward = 0.6` under `[verifier]`. The audit prints the minimum it used and whether the task set it, so look twice at a task that lowered its own. It was not run for this page. For other data, write your own gate.

## Score

An `evaluator` runs over the log and returns your score. This block runs as is:

```python
import json
import tempfile
from tz import Fleet


def evaluator(world):
    """Score = how many task records a reviewer approved."""
    rows = [r for r in world.find(limit=200) if r["key"]]
    tasks = [r for r in rows if r["key"].startswith("task/")]
    kept = [r for r in rows if r["key"].startswith("review/") and json.loads(r["head"]).get("keep") is True]
    return {"candidates": len(tasks), "kept": len(kept)}


with tempfile.TemporaryDirectory() as home:
    with Fleet("rl", home=home, evaluator=evaluator, score=True) as fleet:
        miner = fleet.join("miner-1", role="miner")
        lead = fleet.join("lead", role="reviewer")
        miner.call("publish", {"claim": {"kind": "evidence", "body": {"prompt": "fix pager"}}, "key": "task/s0-1"})
        miner.call("publish", {"claim": {"kind": "evidence", "body": {"prompt": "weak one"}}, "key": "task/s0-2"})
        lead.call("publish", {"claim": {"kind": "evidence", "body": {"of": "task/s0-1", "keep": True}}, "key": "review/s0-1"})
        lead.call("publish", {"claim": {"kind": "evidence", "body": {"of": "task/s0-2", "keep": False}}, "key": "review/s0-2"})
        result = lead.call("score")
        assert result["ok"] == {"candidates": 2, "kept": 1}, result
```

`find` returns a short `head` of each record, not the whole body. Keep the fields you score on small. We ran this in Python, not under `tz up`.

## Freeze

When you freeze the set, record the log's stamp. Later, check the log still holds that history:

```sh
tz head
tz head --at 71:94229df17c3a7695d6822d0717b0b74674bc0e5d46fe7a2b405b75261f809cd4
```

```text
71:94229df17c3a7695d6822d0717b0b74674bc0e5d46fe7a2b405b75261f809cd4
ok head 71:94229df17c3a7695d6822d0717b0b74674bc0e5d46fe7a2b405b75261f809cd4 is part of this log, now at seq 71
```

A stamp that does not match exits 2. A full rewrite of the log with new hashes is not caught. See [Checking the log](PROTOCOL.md#checking-the-log).
