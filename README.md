# Thinkzero (`tz`)

A queryable world for agent fleets.

Agents that share a repository cannot see each other, so the last write wins and free-form group chat burns context tokens. `tz` gives parallel coding and research agents one local append-only log (`log.jsonl`) and one collision rule: claim a scope before you edit it. When scopes are disjoint, `tz` injects zero tokens. When two agents overlap, `tz` warns before the write with who holds the scope, their intent, and the next command to run.

mcp-name: io.github.thinkzero-labs/tz

```text
  agent (hook)     agent (MCP)     agent (extension)     human (shell)
       │                │                  │                   │
       └────────────────┴─────────┬────────┴───────────────────┘
                                  │
                     one daemon per repo (single writer)
                                  │
                     log.jsonl   append-only event log
```

## Install

macOS, Linux, and WSL. Python 3.12 or newer, `0` runtime dependencies.

```sh
uv tool install thinkzero    # or: pipx install thinkzero
tz --version                 # tz 2.1.1
```

## Quick start

```sh
cd your-repo
tz try                       # see a two-worktree collision in a throwaway repo (~0.5s)
tz init                      # wire MCP, hooks, and agent skill (.claude/, .mcp.json, .cursor/)
tz doctor                    # verify machine checks, log hash chain, and wired doors
```

`tz init --remove` cleanly restores or removes everything `tz init` wrote. Each git repository (including all its `git worktree` checkouts) shares one fleet automatically (`repo-<sha12>`), with a background daemon that starts on demand and exits after 15 idle minutes.

### The loop

```sh
export TZ_AGENT=alice        # optional; sessions otherwise get a stable 5-letter name (e.g. jejos)
tz brief                     # 1. what changed for you since your last look
tz claim src/auth/jwt.py "refresh rotation"
tz put contract/jwt "Use EdDSA" --about src/auth/jwt.py
tz done src/auth/jwt.py "issuer ready"
```

When a second agent claims the same file, it receives the shared lease, stored contracts on that file, and exit code `3`:

```text
$ TZ_AGENT=bob tz claim src/auth/jwt.py "verifier"
overlap: alice is editing src/auth/jwt.py (refresh rotation), active 0s ago. Wait: tz wait src/auth/jwt.py  Ask: tz ask alice 'are you done with src/auth/jwt.py?'
not exclusive: alice holds src/auth/jwt.py, which meets your claim. It is shared (agent=bob lease=985cb7320b4c4578 ttl=120s). Do not edit those until they are done or say yes
contract/jwt: Use EdDSA
$ echo $?
3
```

Then `bob` waits, asks, or works elsewhere:

```sh
tz wait src/auth/jwt.py                 # unblocks as soon as alice releases or lapses
tz ask alice "done with jwt.py?"        # owed until alice replies
tz recv --wait 60                       # read incoming mail and answers
```

Exit codes: `0` ok, `1` nothing found or timed out, `2` refused or failed, `3` overlap, exclusive/quota conflict, or stale input.

## Harnesses

- **Claude Code:** `tz init` writes `.mcp.json`, `PreToolUse` / `PostToolUse` radar hooks in `.claude/settings.local.json`, `.claude/skills/tz/SKILL.md`, and `.claude-plugin/plugin.json` (or install via `claude plugin marketplace add thinkzero-labs/thinkzero && claude plugin install tz@thinkzero`).
- **Cursor:** When Cursor is installed or `.cursor/` exists, `tz init` writes `.cursor/mcp.json` and `.cursor/rules/tz.mdc`, and prints the one-time approval command (`cursor-agent mcp enable tz`).
- **Codex:** `tz init` prints the exact command to register the MCP server (`codex mcp add tz -- <path-to-tz> relay --fleet <fleet>`).
- **Pi (`@thinkzero/pi`):** From a clone, run `node packages/pi-extension/bin/install.js` to wire automatic `brief`, `claim` on edit, `renew`, and `done` on shutdown.

## Daily verbs

`tz --help` lists daily verbs; `tz help --all` lists setup, task, plumbing, and benchmark commands.

```sh
tz                        # terminal: banner + fleet screen; piped: <150-token JSON snapshot
tz live                   # real-time fleet monitor: seat tree, 60m trends, holds, asks, filterable log
tz history [path]         # git-log-style lane view of landed work, claims, and commits
tz agents --tree          # active seats, lag, unread mail, owed asks, and parent/worktree/model cards
tz me model=<id> plan="…" # publish or update your seat card
tz brief                  # delta since your last look (unread mail, news, overlaps, lapsed leases)
tz claim <path> "intent"  # take a TTL lease (--mode exclusive | quota --capacity N | --depends-on P=ETAG)
tz put <key> "fact"       # store a singleton fact (--about <path> pins file SHA-256; --if-seq CAS)
tz get [key] [--about P]  # read a key, prefix, or all contracts and active holders for a file
tz find --about src/ --jsonl | tz read --jsonl
tz send <seat> "reply"    # direct message (answers and closes an owed ask)
tz broadcast "notice"     # send a non-answering notice to all active seats
tz renew --ttl 900        # extend live leases before a long test run
tz optimize [--apply]     # fold log friction into dead-seat cleanup, stale-note hygiene, and TTL tuning
tz head [--at SEQ:HASH]   # print or verify a tamper-evident log hash receipt
tz leave "task done"      # close your seat and return any unanswered asks
```

## Telemetry

Off by default. `tz init` asks once at a terminal, and the default is no. It never asks in CI or in an agent's shell.

When on, each command adds one event, whether you or one of your agents ran it: the tz version, the verb (never its arguments), the exit code, the error class name, a random install ID and the hour. Never the log, file paths, or seat, fleet or repo names. The ID is not made from you or your machine, and a new one replaces it every 90 days. The tz daemon sends the events at most once an hour. A command never waits on the network.

```sh
tz telemetry status       # on or off, the ID age, events waiting, and one event as it would be sent
tz telemetry on           # or off. Off forgets the ID and drops events not yet sent
```

`TZ_TELEMETRY=0` or `DO_NOT_TRACK=1` turns it off, whatever you saved.

## Design

| Choice | Tradeoff |
|---|---|
| Single append-only JSONL log, deterministic fold | Single writer per repo; no `fsync` on ordinary appends |
| Pure Python 3.12+ stdlib (`core/` <= 2,000 nonblank lines, no sockets/subprocesses) | Zero external dependencies to audit or break |
| TTL resource grants instead of hard locks by default | Long steps call `tz renew`; `--mode exclusive` hard-blocks |
| Silent hook when scopes are disjoint | Zero token tax on independent parallel work |
| Symmetric 5-tool MCP (`brief`, `claim`, `put`, `get`, `done`) + UNIX CLI | Minimal schema overhead in MCP; zero schema tokens in shell |

## Performance & verification

On Apple Silicon, `tests/core/test_crash_and_scale.py` at `100,000` log events measures `0.034ms–0.039ms` median `Fleet.call()` latency (asserting `< 2ms`). Run the full verification suite locally:

```sh
PYTHONPATH=src python3 -W error -m unittest discover -s tests -t . -q
PYTHONPATH=src python3 -W error -m tz.gym.replay
```

## Documentation

- [`docs/pi.md`](docs/pi.md): two Pi sessions in one repo, with the tz extension
- [`docs/claude-code.md`](docs/claude-code.md): two Claude Code sessions in one repo
- [`docs/rl-task-set.md`](docs/rl-task-set.md): many seats mine one data set into reviewed tasks
- [`docs/PROTOCOL.md`](docs/PROTOCOL.md): resource grants, causal etags, CAS keys, split cursors, CLI & MCP wire contracts, and Python `Fleet` SDK
- [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md): package boundaries, event model, daemon lifecycle, hash chain, and contributor guide
- [`skills/tz/SKILL.md`](skills/tz/SKILL.md): agent skill installed by `tz init` and the Claude Code plugin
- Website & research writeups: [thinkzero.ai](https://thinkzero.ai)

## License

Apache-2.0. See [`LICENSE`](LICENSE).
