# ThinkZero (`tz`)

**Switch tools mid-task.**

ThinkZero is a local tool for agent fleet orchestration. Start in Claude Code, pick up in Codex, and review in Cursor. Your agents share a record of who owns each task, what changed, and what to do next.

![The first agent finds the bug, leaves a shared note and the next agent verifies the fix.](docs/handoff.svg)

[Watch the 36-second handoff](https://thinkzero.ai/try) · [Connect your tools](#harnesses) · [Explore the environments](https://thinkzero.ai/envs)

## Try it locally

Try the profile fix in [one terminal](docs/handoff.md#try-a-handoff-in-one-terminal). You need Git and Python 3.12 or newer on macOS, Linux or WSL.

```sh
uv tool install thinkzero    # or pipx install thinkzero
tz --version                 # tz 2.2.0
```

For a separate example, `tz try` runs a scripted collision in a throwaway repository. Look for the file, the seat working on it and the next action. No model or login is needed.

## Pick up where another agent stopped

A customer profile stops loading. One agent renamed an API field from `user_id` to `id`. Another is about to ship a client that still reads the old name.

- **See the work.** In a connected fleet, run `tz live --focus --once` for a read-only view of tasks, owners and recent results.
- **Switch tools.** The first agent records the failing check and revision, then offers the task to the next agent. The new agent accepts, verifies the checkout and fixes the client.
- **Check the outcome.** The same test now passes. Inspect the diff and the reported result before shipping.

[Run the example without a model](docs/handoff.md) · [Hand off a live task](#hand-work-to-another-session) · [Catch the stale edit in Pi](#two-files-one-dependency)

## Connect two sessions

Run these in the repository you want to share. [Pi](docs/pi.md) has a separate extension and a worked example.

```sh
tz init                      # writes the selected harness settings
tz doctor                    # check which fleet each integration uses
```

`tz init --remove` cleanly restores or removes everything `tz init` wrote. Each git repository (including all its `git worktree` checkouts) shares one fleet automatically (`repo-<sha12>`), with a background daemon that starts on demand and exits after 15 idle minutes.

### One file, two seats

```sh
export TZ_AGENT=alice        # optional; sessions otherwise get a stable 5-letter name (e.g. jejos)
tz brief                     # 1. what changed for you since your last look
tz claim src/auth/jwt.py "refresh rotation"
tz put contract/jwt "Use EdDSA" --about src/auth/jwt.py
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

The default claim is advisory. Exit 3 can mean Bob received a shared grant and a warning. Pause before editing. For an exclusive grant, have Alice use `--mode exclusive` on the initial claim. A conflicting request is then refused. Programs that bypass the integration can still write the file.

Alice finishes with `tz done src/auth/jwt.py "issuer ready"`. Bob can inspect the contract, wait or ask a question. Release any advisory grant with `tz done src/auth/jwt.py "reviewed"` when finished.

```sh
tz wait src/auth/jwt.py                 # unblocks as soon as alice releases or lapses
tz ask alice "done with jwt.py?"        # owed until alice replies
tz recv --wait 60                       # read incoming mail and answers
```

Exit codes: `0` ok, `1` nothing found or timed out, `2` refused or failed, `3` overlap, exclusive/quota conflict, or stale input.

### Two files, one dependency

In Pi, declare that `client.py` depends on `api.py`. Read the API with Pi’s read tool. If that input changes, the extension pauses the next structured client edit and asks for a fresh read. The check uses local bytes. It cannot observe another checkout or an undeclared dependency.

Reproduce the same edit with review off and on from this checkout. The script uses the real Pi tool runner with scripted inputs and the CLI source. It calls no model.

```sh
demo=$(mktemp -d)
npm install --prefix "$demo" --ignore-scripts --no-audit --no-fund @earendil-works/pi-coding-agent@1.9.0
node examples/pi-review.mjs "$demo/node_modules/@earendil-works/pi-coding-agent/dist"
```

Both sessions can edit after an unrelated change. After a field rename, the unguarded edit reaches disk and the test raises `KeyError`. With review on, the edit pauses before writing. A fresh read and correction pass the same test.

## Hand work to another session

Run `tz launch` for a read-only check before starting another worker. It shows recent open seats, older open seats with unanswered asks or active path claims, and public plans. A local process with the recorded PID may be unrelated. An unknown PID may belong to a working session. Verify the holder and inspect `tz tasks` before acting. This command starts nothing.

`tz live --focus` is the operator view in ThinkZero 2.2. Use a matching daemon and separate seat names in one fleet. Check `tz agents --tree` for names and worktrees. Offers in this view go to the named agent, not to other agents sharing a role. The normal `tz live` screen stays read-only.

1. In the operator terminal, open `tz live --focus`. Type `offer ben Check the client against the renamed field` and confirm with `yes`. Note the task ID (for example `t1`). **OFFER** means assigned, not accepted. No agent is started.
2. In Ben’s session, open the same view and type `take t1`. Confirm. Press Enter in the operator view: **TAKEN** means Ben accepted, not that his process is still alive.
3. To change reviewers before acceptance, a seat with steer rights can use `hand t1 ada`. After acceptance, only the accepting seat can use `hand`. Stop work. In the shell, record `tz note "test failing on old field" --task t1 --sha "$(git rev-parse HEAD)"`. Release each file with `tz done <path>` (a bare summary can finish the task). Then hand it over in the view. Ada accepts the same ID and reads the note. Claiming a file adds a write footprint without replacing the note. No files or branches move.
4. Run the test. The holder records the result with `tz finish "client test passed" --task t1`. Refresh to see what landed.

**If a session ends mid-task**, `LOST` means its connection ended, not that the worker stopped. Check the old process, pending writes and claims first. Once all sessions for that holder have ended, an operator with steer rights can confirm `recover t1 ada`. Ada must still take the offer. Silence alone never enables recovery.

**Find one decision.** Type `/seat=ben` or `/t1` (exact ID, not `t10`), or search the whole item with `/client`. A match keeps the task, next step, latest evidence and holder context together. `/` clears the filter, Enter refreshes, `q` quits. Clear the filter before acting on a hidden task. `tz live --focus --once --filter seat=ben` and piped output never prompt or act.

- **HOLD** shows current grants by seat, not proof of work on a task. Overlaps stay visible alongside up to two other holds per holder. Add `--all` for the rest and last activity. Recorded task writes are not live grants.
- Check the author and holder before relying on a result. Ordinary worker commands cannot finish another holder’s task. A programmatic steer override requires the current task revision. The last SHA may predate the note. Use the displayed `tz read` command for clipped evidence. Only the five most recent matching task receipts are shown.

If a response is lost, inspect the queue before repeating an offer. [Handoff rules](docs/PROTOCOL.md#task-handoffs).

## Change direction without restarting a session

In the API session, run `tz sub --key intent/api/`. In your terminal, run `tz put intent/api/goal "Keep v1 working until the client ships"`. Update that same key when the plan changes.

The API session checks `tz brief` before editing and reads `tz get intent/api/goal --full` for the current decision. The prefix is yours to choose. Use `tz sub --clear --key intent/web/` to switch lanes, or `tz sub --clear` for default news. Rules and direct messages still get through. Subscriptions filter news, not access. They don't start a worker or prove it followed the instruction.

### Did someone already merge it?

`tz world --pr https://github.com/OWNER/REPO/pull/19` checks GitHub through `gh` and compares the result with the local fleet. It shows which open tasks mention the full revision, who accepted them, and attributed notes including `review/<full-head-sha>`. A shared GitHub account doesn't tell you who acted. A merge doesn't transfer the review task or authorize release. Check timing describes the runs GitHub shows **now**: a later finish could be a rerun, not proof that a required check was pending.

Listing tasks can reopen the original seat after `tz leave`. If there's been no task update since then, check with the holder before assuming work resumed. A different session with the same name does not inherit the task. For closed tasks, the view checks the SHA on the finish itself, not a prior checkpoint. A matching SHA isn't a review verdict.

To relay a decision, use `tz put context/19 "I handled the merge; keep the audit open" --cites "$url" --cites "$revision"` with `url` and `revision` from `--json`. A new head or merge changes the revision. Notes stay local to the fleet. The view doesn't move your cursor. Exit `1` means GitHub replied but fleet context is unavailable; `2` means the lookup failed.

## Harnesses

- **Claude Code:** `tz init` writes `.mcp.json`, `PreToolUse` / `PostToolUse` radar hooks in `.claude/settings.local.json`, `.claude/skills/tz/SKILL.md`, and `.claude-plugin/plugin.json` (or install via `claude plugin marketplace add thinkzero-labs/thinkzero && claude plugin install tz@thinkzero`).
- **Cursor:** When Cursor is installed or `.cursor/` exists, `tz init` writes `.cursor/mcp.json` and `.cursor/rules/tz.mdc`, and prints the one-time approval command (`cursor-agent mcp enable tz`).
- **Codex:** `tz init` prints the exact command to register the MCP server (`codex mcp add tz -- <path-to-tz> relay --fleet <fleet>`).
- **Pi (`@thinkzero/pi`):** Follow the [Pi guide](docs/pi.md) to install the extension and check the connection.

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
tz done <path> "summary"  # release a grant after verifying your change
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

For a planned path, use `tz get --about newdir/file` to include whole-repo holders. In `tz get newdir/file`, if `newdir` doesn't exist and no narrower grant matches, a grant on `.` alone won't turn a missing key into a hit.

## Telemetry

Off by default. `tz init` asks once at a terminal, and the default is no. It never asks in CI or in an agent's shell.

When on, each command adds one event, whether you or one of your agents ran it: the tz version, the verb (never its arguments), the exit code, the error class name, a random install ID and the hour. Never the log, file paths, or seat, fleet or repo names. The ID is not made from you or your machine, and a new one replaces it every 90 days. The tz daemon sends the events at most once an hour. A command never waits on the network.

```sh
tz telemetry status       # on or off, the ID age, events waiting, and one event as it would be sent
tz telemetry on           # or off. Off forgets the ID and drops events not yet sent
```

`TZ_TELEMETRY=0` or `DO_NOT_TRACK=1` turns it off, whatever you saved.

## Design

```text
  agent (hook)     agent (MCP)     agent (extension)     human (shell)
       │                │                  │                   │
       └────────────────┴─────────┬────────┴───────────────────┘
                                  │
                     one daemon per repo (single writer)
                                  │
                     log.jsonl   append-only event log
```


| Choice | Tradeoff |
|---|---|
| Single append-only JSONL log, deterministic fold | Single writer per repo; no `fsync` on ordinary appends |
| Pure Python 3.12+ stdlib (`core/` <= 2,000 nonblank lines, no sockets/subprocesses) | Zero external dependencies to audit or break |
| TTL resource grants instead of hard locks by default | Long steps call `tz renew`; `--mode exclusive` hard-blocks |
| Silent hook when scopes are disjoint | No alert text on an unrelated edit. The hook still runs. |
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

mcp-name: io.github.thinkzero-labs/tz

## License

Apache-2.0. See [`LICENSE`](LICENSE).
