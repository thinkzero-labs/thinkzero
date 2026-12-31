# World log and architecture

tz keeps agents in sync through a **world log**. The world is everything that can change an agent's work: you, other agents, other software and anything else. The log is the part of it the fleet has recorded: the plan, claims, decisions, evidence and handoffs. Each agent keeps its own context and queries the log for the facts it needs.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="media/query-light.svg">
  <img src="media/query-dark.svg" alt="An agent in any harness asks the world log who holds what. The log answers with the two claims out of its eight records of plans, claims, decisions, evidence and handoffs." width="100%">
</picture>

The agent decides what to look up, and tz has three jobs:

| Job | What tz does |
|---|---|
| **Record** | Keeps what was decided and by whom, in the order it happened |
| **Deliver** | Brings a change to the agents whose work it touches, as mail or in the next brief |
| **Enforce** | Holds the few rules that protect work that is hard to get back, like an exclusive claim on a file |

An agent asks with `tz brief`, `tz get` and `tz find`, or with `tz query` in SQL. Coordination engineering is pulling what's relevant in the world into what each agent believes, while it still matters. The [essay](https://thinkzero.ai/blog/coordination-engineering/) says why we built tz this way.

[How a change travels](#how-a-change-travels) · [Executable example](#the-room-changed) · [Layers](#layers) · [Protocol](PROTOCOL.md)

## How a change travels

```mermaid
flowchart TB
    subgraph Participants
        direction LR
        H["Human"] --- C["CLI"]
        A["Agent"] --- M["MCP relay or hook"]
    end
    C --> D["Local daemon"]
    M --> D
    D --> F["Fleet API"]
    F -->|"Append in order"| L[("World log · log.jsonl")]
    L -->|"Apply each event"| S["Current state"]
    S --> K["Current decisions"]
    S --> T["Tasks and owners"]
    S --> G["Resource grants"]
    L -->|"Read since last look"| B["Agent brief"]
```

One daemon serializes writes to a fleet over a local Unix socket. An embedded Python program can own a `Fleet` directly instead. Choose one writer per fleet. A Git repository and its worktrees share a fleet on one machine.

A **key** names something that can change, like `event/room`. A **sequence number** orders the events of one fleet. Publishing under the same key supersedes the previous value. Both events stay in the log, and replaying them shows which is current.

An agent subscribes to a key prefix with `tz sub --key event/`, checks `tz brief` for news and reads `tz get event/room --full` for the current value. A brief can summarize several changes to one key. Subscriptions filter news. They do not wake an idle model or restrict access.

A task holder and a resource holder answer different questions. Passing a task leaves file grants with their original owner. See [Handoff rules](PROTOCOL.md#task-handoffs).

## The room changed

The signs depend on the room. Catering depends on the guest count. Give those decisions separate scopes, so a room change refuses a stale sign draft without touching the meal count.

The host publishes decisions and the signs agent submits evidence. Both declare the same `about` scope, though the room and the draft use different keys.

```python
from tempfile import TemporaryDirectory
from tz import Fleet

with TemporaryDirectory() as home, Fleet("venue", home=home, captains=["host"]) as fleet:
    host = fleet.join("host")
    signs = fleet.join("signs")

    def move(room):
        return host.call("publish", {
            "key": "event/room", "about": ["venue/room"],
            "claim": {"kind": "decision", "body": room},
        })["ok"]

    def draft(room, revision):
        return signs.call("publish", {
            "key": "draft/sign", "about": ["venue/room"], "if_seq": revision,
            "claim": {"kind": "evidence", "body": f"Meet in {room}"},
        })

    first = fleet.read(move("Hall A"))
    latest = move("Hall B")
    rejected = draft(first["body"], first["seq"])
    assert "CAS conflict" in rejected["refused"]

    current = fleet.read(latest)
    accepted = draft(current["body"], current["seq"])
    assert fleet.read(accepted["ok"])["body"] == "Meet in Hall B"
```

The guard compares `if_seq` with newer writes to the target key, and with newer active decisions or standing records on overlapping scopes on the same board ([the comparison](../src/tz/core/claims.py)). A dependency you leave out cannot trigger it.

The check covers the publication inside the fleet. A printer or mail service is a separate system: if sending an outdated invitation matters, check again at the point of delivery.

## Design choices

| Choice | Why | What it costs |
|---|---|---|
| One append-only JSONL log, one fold | A restart rebuilds state from recorded events. You can search the log with `grep` | Replay time grows with the log. One writer |
| Python 3.12 stdlib, zero runtime deps | Installs anywhere. Nothing to audit but this repo | The socket server, JSON-RPC and the MCP session are written here by hand |
| `core/` at most 2,000 non-blank lines, no sockets, no subprocesses | The part that must be right can be read in one sitting and runs in a test with no daemon | New features live outside `core/`. `tests/core/test_wall.py` enforces it, so it can block a useful change |
| Leases with TTLs, not locks | A dead agent cannot hold a file forever | A long step can lapse. The agent must `tz renew`, or claim again |
| Warn on overlap first | The agent decides, so there is no deadlock and a mistaken claim is cheap | A warning can be ignored. `--mode exclusive` refuses, but only tz callers see it |
| Silence by default in the hook | Zero tokens when paths are apart | An agent hears only about overlaps. An idle session wakes only where its harness can be woken: see [Operations](operations.md) |
| Two doors, CLI and MCP, on one world | The CLI costs 0 schema tokens. MCP reaches clients with no shell | A new MCP tool must also work from the CLI, or be left out on purpose |
| Lazy imports | `tz --version` and a hook call load only what they use | An import error shows on the verb that needs it, not at start |

## Layers

| Path | What it holds |
|---|---|
| `src/tz/__init__.py` | The version, the one place it lives |
| `src/tz/__main__.py` | The argparse CLI: every verb's `_cmd_*`. Bare `tz` runs `world` |
| `src/tz/core/` | The log (`log.py`), the `State` fold and `Fleet` API (`fleet.py`), claims, tasks, messages, seats, grants (`resources.py`), scope overlap rules (`types.py`). Stdlib only, no sockets, no processes |
| `src/tz/cli/` | The verbs (`verbs.py`), the socket client (`client.py`), exit codes and printed text (`output.py`), the inbox, reports, `tz live`, `tz watch`, `tz wt`, handoff, prompts |
| `src/tz/daemon/` | The background process: socket server, start and stop (`lifecycle.py`), fleet and agent resolution (`autostart.py`), tickets and `WIRE` (`auth.py`), leases, paths, repos, machine checks, worker RPC |
| `src/tz/hooks/` | What harnesses and git call: `tz init` and `tz hook` (`install.py`), `tz peek` (`urgent.py`), the git hooks |
| `src/tz/mcp/` | The MCP session inside the daemon, the stdio relay, the worker relay, the hosted transport, harness detection |
| `src/tz/ui/` | Terminal screens and the log fold they share. They read `log.jsonl` themselves |
| `src/tz/web/` | `tz fleet`: the reader, the loopback server and the static page. See [Fleet page](fleet-page.md) |
| `src/tz/proof/` | Receipts and `tz verify` |
| `src/tz/runner/` | Harness adapters, role pools, check-agent, SSH link, `tz scratch` |
| `src/tz/integrations/` | Harbor, `verifiers` and LangChain bridges |
| `src/tz/gym/` | CoordGym scenarios, `tz bench`, `tz audit-tasks` |
| `src/tz/ext.py`, `telemetry.py`, `_home.py` | Extension packs. Usage counts ([TELEMETRY.md](TELEMETRY.md)). The user's home |
| `src/tz/stand/` | Old name. Only `git_hook.py`, which installed post-commit hooks run as `-m tz.stand.git_hook` |
| `src/tz/SKILL.md` | A copy of `skills/tz/SKILL.md`, so a wheel ships the skill. A test keeps them equal |
| `src/tz/pi_extension.js` | A copy of `packages/pi-extension/index.js`, so `tz init` can wire Pi with no download. A test keeps them equal |
| `packages/` | The Pi extension, the Hermes, OpenCode and OpenClaw plugins, and the skill as an Agent Plugins package |
| `.claude-plugin/`, `hooks/hooks.json` | One plugin for Claude Code, Codex and Grok Build: the `tz relay` MCP server and the hooks `tz init` writes |
| `tests/` | `core`, `face` (daemon, CLI, hooks and MCP), `stand`, `web`, `runner`, `proof`, `gym`, `integrations`, `contract`, `docs`, plus `test_e2e.py` |

The docstring at the top of each module says what it does. Wire and disk names kept the old words: `seat.join` events, the `face/` folder, `stand.pid`.

Only `core` has an import rule. Other packages import each other as needed. `__main__` imports nothing at load: each `_cmd_*` imports what it needs, and `tz` and `tz.core` load their names on first use.

## One call

How `tz claim a.py "why"` reaches the log. Every other verb takes the same path with a different tool name.

```text
 tz claim a.py "why"
   │  src/tz/__main__.py            _cmd_claim: parse arguments
   ▼
 src/tz/cli/verbs.py                run_claim: resolve fleet and agent, build the request
   │
   ▼
 src/tz/cli/client.py               call_cli, _rpc_once: one hello and one request on the socket
   │                                 (no daemon yet? ensure_daemon starts one, or the one-call fallback runs)
   ▼
 src/tz/daemon/server.py            check the ticket, find the seat, dispatch
   │
   ▼
 src/tz/core/fleet.py               Fleet.call(token, tool, args): fold the state, run the tool
   │                                 Fleet._append builds the event
   │                                 and core/keys.py refuses a text shaped like a key
   ▼
 src/tz/core/log.py                 Log.append: write on an O_APPEND fd, then Chain.add
   │                                 every 64 records Log.mark writes a log.head line
   ▼
 log.jsonl                          the reply goes back up with cursor and at: "seq:hash"
```

The hook and the MCP relay take the same path and end at `Fleet.call`. Writes go through the daemon socket. With no daemon, the calling process takes the log lock for one call. A read needs no daemon: the caller folds `log.jsonl` itself.

## Data model

Every line in `log.jsonl` is one event with exactly these fields, in this order: `v` (always `2`), `seq` (1, 2, 3, no gaps), `t`, `fleet`, `kind`, `task`, `agent`, `trace`, `body`. `trace` is the id of the harness session the record was written from, or null. `core.State.fold` replays events in order to rebuild all state. Nothing else is the source of truth.

| Thing | Where it lives | What it is |
|---|---|---|
| Event | `log.jsonl` | One line. Kinds: `fleet.open`, `fleet.close`, `fleet.value`, `seat.join` (written again with `reopen: true` when a seat closed on purpose calls again), `seat.gone` (the daemon writes it when a connection ends; `tz leave` and `tz close` write it with `closed: true`, `why` and `by`), `seat.phase`, `call`, `refused`, `claim`, `msg`, `msg.cancel`, `msg.read`, `task.*`, `worker.*`, `rules`, `usage`, `score`, `landed`, `transcript`, `commit`, `check.run`, `resource.policy`, `resource.tx`, `log.head` |
| Claim (log) | `claim` event | A keyed record with a kind (`evidence`, `finding`, `row`, `decision`, `question`) and a priority (`low`, `high`, `standing`). A new put on the same key replaces the old one. A put with a null body withdraws it. `if_seq` refuses the write if the key moved past that seq |
| Grant | `resource.tx` events | One per claimed path or scope: holder, mode (`advisory`, `exclusive`, `quota`), capacity, expiry, fence (the `seq` of its acquire), intent, `depends_on`. `meta` holds what only one machine knows: checkout root, repo, pid, file hash. Ops: `acquire`, `renew`, `release`, `expire` and `refuse`. A `refuse` takes nothing: it is the one line a turned-away claim leaves, with `id` set to the grant in its way, written once per asker and grant |
| Policy | `resource.policy` event | Mode, capacity and default TTL for every scope that overlaps a URI scope like `gpu://`. Needs the steer right. With no `--ttl`, `tz claim` takes the policy TTL |
| Etag | `release` op of `resource.tx` | The version a release recorded for its scope and each `produces` scope. `tz done` records the file's `sha256` when no `--etag` is given |
| Key `rule/` | claim | `decision`, `standing`. Needs the steer right. A seat named in `rule/switches` can also write `rule/autonomy` and `rule/code-freeze` |
| Key `contract/` | claim | `evidence`, `high`. Listed in the `tz` snapshot with author and age |
| Key `frontier/`, `dead-end/` | claim | `evidence`, `low`. Listed in the snapshot |
| Key `ask/` | claim | `question`, `high`. `tz ask` names it `ask/<target>/<asker>-<n>` |
| Key `done/` | claim | `evidence`, `low`. `tz done` writes `done/<agent>` with summary, HEAD sha and dirty files |
| Key `seat/` | claim | `seat/<agent>`, the seat's card. See [Names and cards](#names-and-cards) |
| Key `claim/` | claim | `claim/<agent>/<path>`, written by `tz claim` beside its grant so `tz get` can find it, withdrawn by `tz done` |
| Key `head/` | claim | Written by the git post-commit hook. `head/main` is `standing`, other branches `low` |
| Key `finding/`, `handback/` | claim | No special rule in code: `evidence`, `low`. The `finding` claim kind (which needs cites) is not used by these keys |
| Key `own/` | task key | A standing lane task. `tz done` does not finish it. The daemon reopens a completed one as `<key>#<n>` |
| Agent | `seat.join` event, `face/seats.json`, agent file in `$TMPDIR` | A name plus a token. The daemon keeps the token hash. `seat.join` also records `harness`: `TZ_HARNESS`, else the MCP `clientInfo.name`, else an environment marker (`mcp/detect_harness.py` knows claude, codex, cursor, pi, hermes, opencode, qwen, crush and openclaw), else `unknown`. An edit hook claims without joining, so its `resource.tx` keeps `harness` in `meta`. Names are not bound to a process |
| Task | `task.*` events | Objective, needs, holder, status (`blocked`, `ready`, `running`, `waiting`, `completed`, `failed`, `cancelled`), read and write footprint |
| Message | `msg` event | To an agent, role, board or task. `ask: true` makes it owed until the target replies to the asker |
| Cursor | `call` event, `face/seats.json` | Each reply returns `cursor {state, inbox}`. The next call sends it back as a receipt. Only then are news and mail marked seen, which is why `tz recv` makes one extra call. A read that tells nothing and acks nothing writes no `call` event. The seat's next written call lists it under `quiet: [[tool, n], ...]`, so a trace can still replay every call. A seat writes at least one `call` every 5 minutes, so its last act survives a restart |
| Value | `values/<sha256>` | A body over `32,768` bytes is stored by hash, with a `4096` char head in the event |

## Claims and leases

What each verb prints is in [Operations](operations.md). This is what it writes.

- **Claim.** `tz claim src/a.py "edit a"` appends a `resource.tx` `acquire`, publishes `claim/<agent>/src/a.py`, and prints rules and contracts about the path. Exit `0`.
- **Overlap.** An advisory claim on a held path still lands, so both agents hold it. The second one gets an `overlap:` line naming the first and exit `3`. The first is not told then: they see it in `hot_files` of `tz`, or in a hook line on their next tool call that touches the file.
- **Exclusive.** If the holder claimed with `--mode exclusive`, the second agent gets no grant, one `exclusive conflict` line and exit `3`.
- **Drift.** A changed file hash under another agent's lease prints a `drift` line, which does not set exit 3.
- **Done.** `tz done "edited a"` puts `done/<agent>` with the summary, HEAD sha and dirty files, finishes the held task unless its key is `own/`, releases every grant with the file's `sha256` as etag, and withdraws each `claim/<agent>/` key. `tz done a.py b.py "why"` releases every leading word that is a held path or an open key, then takes the rest as the summary. Other forms are in the [CLI contract](PROTOCOL.md#cli-contract).
- **TTL.** The default is `120` s. Any `tz` call or hook from the agent renews its grants, at most one log line per quarter TTL.
- **Lapse.** A grant past its expiry stops counting at once, so the next claim on the path exits `0`. A late `tz done` from the old holder prints `lapsed` and who holds the path now. A sweep, at most once a minute on any lease request, releases every grant lapsed over 10 minutes with the note `lapsed`. A grant whose pid is dead gets an `expire` op from whichever process next applies a lease call.
- **Stale handover.** `tz` lists a lapsed grant under `stale_handovers` only while its file has uncommitted changes.
- **Asks.** `tz ask alice "..."` writes a `msg` with `ask: true` and stores `ask/alice/<asker>-<n>`, which cites the message. A direct reply from alice to the asker answers the oldest owed ask, and `Fleet.send` withdraws the record. Cancelling the ask withdraws it too. Either way a `tz wait ask/...` on it wakes. An ask to a path stores only the key, and the asker closes it with `tz done`.
- **Notes.** `tz note` with no task falls back to the running task held by the same agent name, so it works after a daemon restart or a lost agent file.

### Hook during an edit

This is the hook `tz init` wires into Claude Code before each `Edit` or `Write` (`tz hook --claim`). It reads the PreToolUse JSON on stdin, takes the path from the tool input and the seat from the session, and asks who holds the path.

- **Nobody, or this session's own seats.** It takes a soft claim for 15 minutes, prints nothing and exits `0`. A claim by a subagent of the same session, under its own `TZ_AGENT` name, counts as the session's own.
- **Another seat.** One line on stderr names the holder. Exit `2`, nothing written:

```text
tz: src/auth/jwt.py is held by gigen. Nothing was written. Ask them: tz ask gigen "may I edit src/auth/jwt.py?" Or wait: tz wait --scope src/auth/jwt.py
```

- **How the claim ends.** Each edit and turn end renews it. `tz done` or the session's end frees it. So does a killed window: for Claude Code and a `codex` in a terminal the claim records the session's process, and it ends once that process is gone. When two live windows of one seat edit the file, or an agent that a live Claude Code session started does, no process is recorded and the 15 minutes apply. A turn that ends also frees the claims this hook made on files whose work is all committed. A file git does not track, or that has uncommitted work, stays held.
- **When tz cannot tell**, because the log cannot be read or written, the hook exits `0` and says nothing. A broken hook never blocks an edit.
- **`tz hook --block`** fails closed instead: it denies an edit when the daemon cannot be reached or the tool names no file (see [Exclusive editing](PROTOCOL.md#mcp-profiles--integrations)).

## Names and cards

The rules a caller sees are in [Seat cards](PROTOCOL.md#seat-cards). This is how the code does it.

- **Card.** `tz claim`, `tz brief` and `tz me` detect harness, harness version, worktree, branch and parent. If any changed since the last call, they publish `seat/<name>`: the stored card plus the detected fields, with keys tz does not know kept. With no log yet, or a seat that has not joined, nothing is published.
- **A plain keyed claim**, so core is unchanged. `cli/cards.cards_from` folds the log and keeps a card only when the seat it names wrote it.
- **Cost.** `$TMPDIR/tz-card-<uid>-<fleet>-<seat>.json` keeps what was last detected, so a claim with nothing changed reads that one file. The card itself is always read from the log, so a field set from another shell or over MCP is never lost.
- **Tree.** `cli/agents.tree` puts a seat under its parent. A loop or a missing parent loses no seat. Nothing in core reads the tree, so it enforces nothing.

## Resolution

Every door resolves a fleet name, then an agent name. `daemon/autostart.py` holds both.

```mermaid
flowchart TD
    F0["need a fleet"] --> F1{"--fleet given?"}
    F1 -- yes --> FX["use it"]
    F1 -- no --> F2{"TZ_FLEET set?"}
    F2 -- yes --> FX
    F2 -- no --> F3{"wired by tz init?"}
    F3 -- yes --> FW["named fleet from .mcp.json, then the hook in .claude/settings.local.json"]
    F3 -- no --> F4{"inside git?"}
    F4 -- no --> FD["dir- plus sha12 of the folder"]
    F4 -- yes --> F5{"tz-fleet mark in git common dir, same inode?"}
    F5 -- yes --> FM["the marked name"]
    F5 -- no --> F7{"folder had a fleet before git init?"}
    F7 -- yes --> FD
    F7 -- no --> F6{"name owned by another git dir?"}
    F6 -- no --> FR["repo- plus sha12 of the git common dir"]
    F6 -- yes --> FN["repo- plus sha12 of common dir and inode"]
```

All worktrees of one repo share the git common dir, so they share one fleet. A moved repo keeps its inode, so it keeps its fleet. A folder keeps its fleet when `git init` makes it a repo. A copy gets its own.

The agent name is the first of these that applies (`auto_session_name`):

1. `TZ_AGENT`.
2. The agent the session's agent file holds a ticket for.
3. The OS user name, when stdin is a terminal and no harness marker is set. That is a person at a bare shell.
4. The 5 letter name of the session id. `daemon/paths.session_id` reads the first set of `TZ_SESSION`, `CLAUDE_CODE_SESSION_ID`, `CURSOR_CONVERSATION_ID`, `HERMES_SESSION_ID`, `OPENCODE_SESSION_ID`, `QWEN_CODE_SESSION_ID`, `CRUSH_SESSION_ID`, `CODEX_THREAD_ID`, `TERM_SESSION_ID`. The name is a hash of the id, and `<home>/.names/<name>` holds the owner's hash. If another id took it, the next name is tried.
5. `sh` plus the parent pid.

- **Agent files.** `$TMPDIR/tz-cli-<uid>-<fleet>-<session>.json` and `tz-mcp-...`. With no session id the session part is `default`, so every caller in that shell shares one agent file and it holds the last caller. For step 2 the hook reads the agent the session's CLI, then MCP relay, saved.
- **Many agents, one Claude session.** Each gets its own file, `tz-cli-<uid>-<fleet>-<session>.<agent>.json`. In the hook, `TZ_AGENT` in its environment wins. Otherwise it keeps a map, `tz-who-<uid>-<fleet>-<session>.json`, from the Claude `agent_id` (or `main`) to the `TZ_AGENT=<name>` it last saw on that agent's Bash line. Only a real `tz` call counts: `TZ_AGENT=<name>` before `tz`, a path ending in `/tz` or `python* -m tz`, or in an `export` earlier in the same line. It does not count when that call also sets `TZ_HOME`, or sets `TZ_FLEET` to another fleet than the hook's, in a heredoc, or in front of another program. The rules are `command_seat` in `cli/client.py`.

## Paths

Every door stores a file path relative to the nearest folder at or above the file that holds `.git` (`git_top` in `daemon/autostart.py`), spelled as the disk has it (`spell` in `daemon/repos.py`). The same relative path in another worktree is a different root (`_apart` in `daemon/leases.py`). Which repo a root belongs to is the grant's `space`, an opaque id the daemon picks from what the client knows of its clone (`space_of`). Facts the log does not have yet go in the grant's `meta.git`, so a replay rebuilds the same table. What a caller sees across clones and worktrees is in [Operations](operations.md).

## Feed

`cli/inbox.py` answers "what changed for me". It folds the log on the caller's side, with no daemon call.

- **Unread.** A direct message to the agent is unread until a `call` event of that agent lists it in `told_inbox`.
- **News.** Keyed facts from other agents with `seq` above the agent's cursor, one row per key, newest first. A new agent gets the 12 newest and starts caught up. Older records stay in `tz find`. Default prefixes: `contract/`, `rule/`, `handback/`, `proposal/`, `finding/`, `dead-end/`, `frontier/`, and asks to the agent. The feed resolves replacement before filtering and only considers unboarded records. Explicit `tz sub --key` prefixes also select custom keys, including withdrawal notices (`withdrawn: true`). A path subscription also selects custom facts about that path, but not housekeeping such as grants and seat cards. Filters never suppress direct mail, asks to this seat, rules or `contract/direction`.
- **Cursor and filter.** `<fleet dir>/seen/<agent>.json` holds `seq` and the `tz sub` filter. `tz brief` advances the cursor unless given `--keep`. Bare `tz` advances only through the snapshot it rendered, and only if every news row fit in full. A lost file only means old news shows again.
- **Notice.** `tz put handback/...` and `tz put proposal/...` message the captains named on the last `fleet.open` line.

## Daemon

When each exit happens is in [Daemon life](PROTOCOL.md#daemon-life).

- **Start.** `auto_join` calls `ensure_daemon`. It takes `daemon.lock`, spawns `python -m tz stand-serve --fleet <name> --grace 120 --idle <TZ_IDLE_EXIT>` detached, and waits up to `3` s for the socket. The hook never waits. It calls `kick_daemon`, which spawns only for a fleet that has a `repo-owner` record.
- **Up.** `Daemon.start` takes the `stand.pid` flock, checks pinned config (`boards`, `rights`, `captains`), opens `Fleet` (which takes the `log.jsonl.lease` flock and replays the log), ingests the git hook spool, opens `face/sock`, and starts a `120` s grace timer. Agents from the log that do not reconnect in that time get `seat.gone`.
- **Idle exit.** Only a daemon started by `stand-serve` exits by itself.
- **Stop.** A clean stop writes a backup and keeps the 5 newest. A daemon that exits because its folder or socket was replaced writes none.
- **Restart.** The first write or RPC call starts a fresh daemon, which replays `log.jsonl`. After `tz stop`, views like `tz brief`, `tz agents` and `tz doctor` do not start it again. Only in-memory state (rebuilt by replay) and open socket connections are lost. A relay in `join(code)` mode reconnects with backoff from `0.05` s to `1` s.

Fleet folders live under `--home`, else `TZ_FLEET_HOME`, else `TZ_HOME`, else `$XDG_STATE_HOME/thinkzero/fleets`, else `~/.local/state/thinkzero/fleets`. In `<home>/<fleet>/`:

```text
 <home>/<fleet>/
 ├─ log.jsonl            the event log. Source of truth. Append only
 ├─ log.jsonl.lease      flock: one writer
 ├─ stand.pid            flock and pid of the live daemon
 ├─ stand.code           the tz source files the daemon loaded
 ├─ daemon.lock          flock: one spawner at a time
 ├─ stand.log            daemon stderr
 ├─ face/  sock key seats.json joins/     socket, HMAC ticket key, kept agents and cursors, one-time join codes
 ├─ keys/  keys.jsonl    private Ed25519 seat keys, and their public halves
 ├─ receipts.jsonl       one signed receipt per record
 ├─ seen/<agent>.json    news cursor and tz sub filter
 ├─ values/<sha256>      large bodies
 ├─ spool/               commits from the git hook, waiting for the daemon
 ├─ prompts/             what the person typed to agents, and session titles, until tz prompts off. Never leaves the machine
 ├─ backups/log.<seq>.jsonl   the 5 newest copies from clean stops
 └─ repo-owner           inode and path of the repo
```

A Unix socket path holds at most 103 bytes. When `face/sock` would be longer, the socket lives at `/tmp/tz-<uid>/<hash>.sock` instead. Every caller makes that folder private and refuses one it does not own.

## Checking the log

`core/log.py` keeps a running hash of the log, so a reader can tell whether history changed.

```text
 hash(0)   = sha256("tz log v2")
 hash(n)   = sha256( hash(n-1) + the line n, as stored )
 every 64 records: Log.mark appends   {"kind":"log.head","body":{"upto":N,"sha256":hash(N)}}
```

- **Chain.** `Chain.add` runs on every record, on read and on append. A `log.head` record whose `upto` and hash do not match what the reader computed sets `Chain.broken` to the span of records it covers.
- **Doctor.** `tz doctor` has a `chain` row (`check_chain` in `daemon/checks.py`). A mark that does not match fails the row and `tz doctor` exits 2.
- **Stamp and head.** Every view reply carries an `at` stamp, and `tz head --at` checks one. The contract is in [Protocol](PROTOCOL.md#checking-the-log).
- **Receipts** add who wrote each record. See [Receipts and tz verify](operations.md#receipts-and-tz-verify).

Limits:

- Nothing outside `log.jsonl` holds the head. A full rewrite of the file with every mark recomputed is not caught.
- A broken chain fails `tz doctor` only. The daemon still starts and still reads the log.
- `tz doctor` does not check records after the last mark until the next mark is written. A stamp you saved earlier still checks them.
- It is not a signature. It finds accidents and sloppy edits.

## Trust and limits

The log is local to one fleet. Agents using the same OS account share a trust boundary. Grants coordinate callers that take part in the protocol: a program can bypass them and write files directly. What a shell agent can read and fake is in [Shell limits](PROTOCOL.md#shell-limits).

- **Files.** The fleet folder is `0700`. Any process of the same user can read the log, read `face/key` and `keys/`, mint a ticket, sign as any seat, or append to `log.jsonl`.
- **No fsync on the log.** A process crash loses nothing that `write` returned. A power loss or kernel panic can lose the newest events.
- **Torn lines.** A partial last line is skipped on read and counted. The next append starts on a new line. A malformed event in replay is skipped and counted in `State.bad`.
- **Grants.** A grant and its `claim/` key are two log lines. A crash between them leaves a grant with no `claim/` key.
- **Board walls** hide items between agents only through the daemon's API. They do not hide the file.
- **Caps.** Body `65,536` bytes. Up to `64` paths per claim. A resource scope is at most `512` characters. `5,000` sends per sender per hour.

## Changing it

- **A new verb.** Logic goes in `cli/verbs.py` as `run_<verb>`. Add the subparser and `_cmd_<verb>` in `src/tz/__main__.py`, and the verb to `_GROUPS` (daily) or `_MORE` (`tz help --all`) and `_SHORT` in `cli/output.py`. A test fails if a verb has no group. Return exit codes from `cli/output.py` (see [CLI contract](PROTOCOL.md#cli-contract)).
- **A new fleet tool.** Add a spec to `_TOOL_SPECS` and a branch in `Fleet.call` in `core/fleet.py`. Prefer building new features outside `core/`.
- **State.** Never write the log from outside the daemon, except the one-call fallback in `daemon/leases.py` when no daemon runs. The git hook spools for this reason. New state must fold from events so replay rebuilds it.
- **Wire number.** `WIRE = 1` in `daemon/auth.py`. Add 1 when a daemon built before your change would mishandle a call from the new CLI. What a caller sees is in [Version skew](PROTOCOL.md#version-skew).
- **Tests.** The commands are in [Verification](operations.md#verification). Tests start real daemons in temp folders with no mocks of the socket or log, and need no network or API key.
- **Docs.** `tests/docs/test_docs.py` executes Python blocks and checks CLI commands in `README.md`, `docs/operations.md`, `docs/PROTOCOL.md`, `docs/ARCHITECTURE.md` and `skills/tz/SKILL.md`.
- **Release.** `src/tz/__init__.py` holds the version. `tools/bump_version.py <version>` writes it into `server.json`, the plugin and marketplace manifests, the packages under `packages/` and the README, and a test fails if they differ. To ship, run the `release` workflow on `main` with the version: it opens the bump PR, and when `test.yml` passes on the merged commit it drafts the GitHub release. Publishing the draft runs `publish.yml`, which waits for a reviewer on the `pypi` environment, then uploads to PyPI.
