# World log and architecture

tz keeps agents in sync through a **world log**. A world is the part of a job the fleet has recorded together. It includes decisions, open work and evidence. Each agent keeps its own context and reads the shared facts it needs.

[How a change travels](#how-a-change-travels) · [Executable example](#the-room-changed) · [Roadmap](#roadmap) · [Implementation](#layers) · [Protocol](PROTOCOL.md)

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

In the CLI, one daemon serializes writes to a fleet over a local Unix socket. An embedded Python program can own a `Fleet` directly instead. Choose one writer per fleet. A Git repository and its worktrees normally share a fleet on one machine.

A **key** names something that can change, like `event/room`. A **sequence number** orders recorded events within this fleet. Publishing a new room under the same key supersedes its previous value. Both events remain in the log. Replaying them reconstructs which room is current.

An agent can subscribe to a key prefix with `tz sub --key event/`, check `tz brief` for news and read `tz get event/room --full` for the current value. A brief is selective. It can summarize several changes to the same key. Subscriptions filter news and do not wake an idle model or restrict access.

## What the fleet shares

| Question | Primitive | How to use it |
|---|---|---|
| Who is here? | A seat identifies a session acting for an agent. | `tz agents --tree` shows recorded activity and a state for each seat. The state comes from the log alone, so check liveness separately. |
| What changed? | A keyed record has an author, sequence and optional scope. | Publish with `tz put`. Use `tz get` for current records or `tz read` for a specific address. |
| Who owns the next step? | A task has an objective, status, holder and checkpoints. | Offer and accept in `tz live --focus`. Save progress with `tz note`. |
| Who is using a resource? | A grant names a scope, holder, mode and expiry. | `tz claim` requests a temporary grant. Advisory overlaps can return exit 3 with a shared grant. |
| Did the evidence change? | An input version or sequence can guard a specific operation. | Use `--depends-on` for versioned resources or `if_seq` for a conditional publication. |
| Who needs an answer? | Messages have separate read state. | `tz ask` records a question. `tz recv` reads mail. Reading news leaves the inbox intact. |

A task holder and a resource holder answer different questions. Passing a task leaves file grants with their original owner. [Handoff rules](PROTOCOL.md#task-handoffs) explain how to stop work, release grants and transfer responsibility.

## The room changed

The invitations and signs depend on the room assignment. Catering depends on the guest count, still 120. Give those decisions separate scopes so a room change can invalidate a sign draft without changing the meal count.

```mermaid
sequenceDiagram
    participant H as Host
    participant W as World log
    participant S as Signs agent
    H->>W: Record Hall A
    S->>W: Read current room
    W-->>S: Hall A at revision r
    H->>W: Move to Hall B
    S->>W: Publish draft based on r
    W-->>S: Refused, room changed
    S->>W: Read room again
    W-->>S: Hall B at revision s
    S->>W: Publish draft based on s
    W-->>S: Accepted
```

Run this with the installed Python package. The host can publish decisions. The signs agent can submit evidence. Both declare the same `about` scope even though the room and the draft use different keys.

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

The example passes the address of the new decision directly between two seats in one program. Independent agents can find the current record by key. The guard compares the supplied sequence with newer writes to the target key and newer active decisions or standing records on overlapping scopes on the same board. See [the comparison](../src/tz/core/claims.py) and [protocol](PROTOCOL.md).

The check covers the publication **inside the fleet**. A printer or mail service is a separate system. If sending an outdated invitation matters, the application needs a final check at the point of delivery and a way to avoid sending twice. An omitted dependency cannot trigger the guard.

## Frequent updates

When many agents contribute at different rates, the important distinction is between **how often the world changes** and **how often an agent needs to reconsider its work**.

- Record a change once under a stable key. Keep the reason and a reference to evidence alongside it.
- Read relevant news when work resumes. Fetch the full record before relying on a summary.
- Check only the dependencies that determine whether the result is valid. If they moved, re-read those inputs and retry only the affected step.
- Measure rejected stale actions, unnecessary retries and time to a correct outcome alongside event throughput. A fast local API call alone says little about full agent latency.

## Roadmap

**Available today.** Local fleets, keyed decisions, scoped checks, grants, explicit handoffs and replay. Python 3.12+ and the standard library power the core.

**Directions to explore.** These are research and product goals.

| Goal | How we would know it helps |
|---|---|
| Make a fleet legible at a glance | A person can name the current owner, the evidence and the next decision without reading a transcript. The [Fleet page](fleet-page.md) is the first step. |
| Carry work across more tools | A new session can resume a task and preserve valid results with fewer repeated explanations. |
| Coordinate at higher update rates | A change reaches the relevant decision in time while unrelated agents keep working. Compare with a checked file and a fresh read. |

## What it is

The log is local to one fleet. Agents using the same OS account share a trust boundary. Grants coordinate callers that participate in the protocol. A program can bypass them and write files directly. Running or scheduling agents is a separate choice, available through `tz.runner`.

## Design choices

Each choice has a reason and a cost. Other pages link here instead of repeating it.

| Choice | Why | What it costs |
|---|---|---|
| One append-only JSONL log, one fold | A restart rebuilds state from complete recorded events. You can search the log with `grep` | Replay time grows with the log. One writer. No `fsync`, so a power cut can lose the newest lines |
| Pure Python 3.12 stdlib, zero runtime deps | Installs anywhere. Nothing to audit but this repo | The socket server, JSON-RPC and the MCP session are written here by hand |
| `core/` at most 2,000 nonblank lines, no sockets, no subprocesses | The part that must be right stays small enough to read in one sitting, and runs in a test with no daemon | New features live outside `core/`. Some glue repeats. A test enforces the cap, so it can block a useful change |
| Leases with TTLs, not locks | A dead agent cannot hold a file forever. No cleanup job | A long step can lapse. The agent must `tz renew`, or claim again |
| Warn on overlap first | The agent decides, so there is no deadlock and a mistaken claim is cheap | A warning can be ignored. `--mode exclusive` refuses, but only tz callers see it |
| Silence by default in the hook | Zero tokens when paths are apart. Agents are not trained to ignore noise | An agent hears only about overlaps. An idle session wakes only where its harness has a way to be woken: see [Operations](operations.md) |
| Two doors, CLI and MCP, on one world | The CLI costs 0 schema tokens. MCP reaches clients with no shell | Two surfaces to keep in step. A new MCP tool must also work from the CLI, or be left out on purpose |
| A hash on the log | A reader can check that history was not changed, and a reply can name the log position it was read at | It catches edits to records before a mark. It does not stop a full rewrite. See [Checking the log](#checking-the-log) |
| Lazy imports | `tz --version` and a hook call load only what they use | An import error shows up on the verb that needs it, not at start |

## Layers

```text
 tz/
 ├─ core/     the log, claims, tasks, messages, resource grants. Stdlib only, no sockets, no processes
 ├─ cli/      the tz command: verbs, printed text, inbox, reports
 ├─ daemon/   the background process: socket server, start and stop, auth, leases, paths, worker RPC
 ├─ hooks/    what harnesses and git call: tz init, tz hook, tz peek, post-commit
 ├─ mcp/      the MCP session, the stdio relay, the worker relay, the hosted transport
 ├─ ui/       fleet screen and log fold
 ├─ ext.py    extension packs: tz-code, tz-research, tz-data, tz-ops
 ├─ face/     old name. Re-exports only
 └─ stand/    old name. Re-exports only, plus git_hook.py for installed hooks
```

```mermaid
flowchart TD
    CLI["cli: tz verb"]
    MCPR["mcp: tz relay, worker relay, hosted transport"]
    HOOK["hooks: tz hook, tz peek, post-commit"]
    UI["ui: fleet screen, log fold"]
    PLUG["Claude plugin"]
    PI["Pi extension"]
    DAEMON["daemon: socket server, lifecycle, auth, leases, worker RPC"]
    CORE["core: Log, State fold, Fleet API, ResourceStore"]
    LOG[("log.jsonl")]
    PLUG --> MCPR
    PLUG --> HOOK
    PI --> MCPR
    PI --> CLI
    CLI --> DAEMON
    MCPR --> DAEMON
    HOOK --> DAEMON
    UI --> DAEMON
    DAEMON --> CORE
    CORE --> LOG
```

`face/` and `stand/` keep old imports working. An installed post-commit hook runs `python3.12 -P -m tz.stand.git_hook`, so that module stays real. Wire and disk names kept the old words: `seat.join` events, the `face/` folder, `stand.pid`.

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
   ▼
 src/tz/core/log.py                 Log.append: one os.write on an O_APPEND fd, then Chain.add
   │                                 every 64 records Log.mark writes a log.head line
   ▼
 log.jsonl                          the reply goes back up with cursor and at: "seq:hash"
```

The hook (`hooks/`) and the MCP relay (`mcp/`) take the same path and end at `Fleet.call`. Writes go through the daemon socket. With no daemon, the calling process takes the log lock for one call. A read needs no daemon: the caller folds `log.jsonl` itself.

Only `core` has an import rule: stdlib only, no `subprocess`, `socket`, `asyncio` and others. `tests/core/test_wall.py` enforces it. Other packages import each other as needed. `__main__` imports nothing at load: each `_cmd_*` imports what it needs, and `tz` and `tz.core` load their names on first use (`__getattr__`).

## Data model

Every line in `log.jsonl` is one event with exactly these fields, in this order: `v` (always `2`), `seq` (1, 2, 3, no gaps), `t`, `fleet`, `kind`, `task`, `agent`, `trace`, `body`. `core.State.fold` replays events in order to rebuild all state. Nothing else is the source of truth.

| Thing | Where it lives | What it is |
|---|---|---|
| Event | `log.jsonl` | One line. Kinds: `fleet.open`, `fleet.close`, `fleet.value`, `seat.join` (written again for the same seat id, with `reopen: true`, when a seat closed on purpose calls again), `seat.gone` (the daemon writes it when a connection ends; `tz leave` and `tz close` write it with `closed: true`, `why` and `by`), `seat.phase`, `call`, `refused`, `claim`, `msg`, `msg.cancel`, `msg.read`, `task.*`, `rules`, `usage`, `landed`, `transcript`, `commit`, `check.run`, `resource.policy`, `resource.tx`, `log.head` |
| Claim (log) | `claim` event | A keyed record with a kind (`evidence`, `finding`, `row`, `decision`, `question`) and a priority (`low`, `high`, `standing`). A new put on the same key replaces the old one. A put with a null body withdraws it. `if_seq` refuses the write if the key moved past that seq |
| Grant | `resource.tx` events | One per claimed path or scope: holder, mode (`advisory`, `exclusive`, `quota`), capacity, expiry, fence (the `seq` of its acquire), intent, `depends_on`. `meta` holds what only one machine knows: checkout root, repo, pid, file hash. Ops: `acquire`, `renew`, `release`, `expire`, and `refuse`. A `refuse` takes nothing. It is the one line a turned-away claim leaves, with `id` set to the grant in its way, written once per asker and grant so the log can count conflicts avoided. `tz claim` takes grants and overlap checks read them |
| Policy | `resource.policy` event | Mode, capacity and default TTL for every scope that overlaps a URI scope like `gpu://`. Needs the steer right. With no `--ttl` or `ttl_ms`, `tz claim` and worker `tz_claim` take the policy TTL too |
| Etag | `release` op of `resource.tx` | The version a release recorded for its scope and each `produces` scope. `tz done` records the file's `sha256` when no `--etag` is given |
| Key `rule/` | claim | `decision`, `standing`. Needs the steer right |
| Key `contract/` | claim | `evidence`, `high`. Listed in the `tz` snapshot with author and age |
| Key `frontier/`, `dead-end/` | claim | `evidence`, `low`. Listed in the snapshot |
| Key `ask/` | claim | `question`, `high`. `tz ask` names it `ask/<target>/<asker>-<n>` |
| Key `done/` | claim | `evidence`, `low`. `tz done` writes `done/<agent>` with summary, HEAD sha and dirty files |
| Key `seat/` | claim | `seat/<agent>`, the seat's card. See [Names and cards](#names-and-cards) |
| Key `claim/` | claim | `claim/<agent>/<path>`, written by `tz claim` beside its grant so `tz get` can find it, withdrawn by `tz done` |
| Key `head/` | claim | Written by the git post-commit hook. `head/main` is `standing`, other branches `low` |
| Key `finding/`, `handback/` | claim | No special rule in code. They fall to the default, `evidence`, `low`. The `finding` claim kind (which needs cites) is not used by these keys |
| Key `own/` | task key | A standing lane task. `tz done` does not finish it. The stand reopens a completed one as `<key>#<n>` |
| Agent | `seat.join` event, `face/seats.json`, agent file in `$TMPDIR` | A name plus a token. The daemon keeps the token hash. `seat.join` also records `harness` (`claude`, `codex`, `pi`, `unknown`): `TZ_HARNESS`, else the MCP `clientInfo.name`, else `CLAUDECODE` / `CODEX_THREAD_ID`. Old joins have none. An edit hook claims without joining, so its `resource.tx` keeps `harness` in `meta`. Names are not bound to a process |
| Task | `task.*` events | Objective, needs, holder, status (`blocked`, `ready`, `running`, `waiting`, `completed`, `failed`, `cancelled`), read and write footprint |
| Message | `msg` event | To an agent, role, board or task. `ask: true` makes it owed until the target replies to the asker |
| Cursor | `call` event, `face/seats.json` | Each reply returns `cursor {state, inbox}`. The next call sends it back as a receipt. Only then are news and mail marked seen. This is why `tz recv` makes one extra call. A read (find, read, tasks, agents, recv, wait and the like) that tells nothing and acks nothing writes no `call` event and changes no state. The seat's next written call lists it under `quiet: [[tool, n], ...]`, runs in call order, so a trace can still replay every call. A seat writes at least one `call` every 5 minutes, so its last act survives a restart |
| Value | `values/<sha256>` | A body over `32,768` bytes is stored by hash, with a `4096` char head in the event |

## Sequences

### Claim, no overlap

```mermaid
sequenceDiagram
    participant A as Agent alice
    participant C as tz CLI
    participant D as Daemon
    participant L as log.jsonl
    A->>C: tz claim src/a.py "edit a"
    C->>C: resolve fleet, auto join, renew agent
    C->>D: acquire on the socket
    D->>L: append resource.tx acquire
    D-->>C: grant id and fence, no overlaps
    C->>D: publish key claim/alice/src/a.py
    C->>D: find rules and contracts about src/a.py
    C-->>A: ok claim, then next step. Exit 0
```

### Overlap, exit 3

An advisory claim still lands. Both agents now hold the path.

```mermaid
sequenceDiagram
    participant B as Agent bob
    participant C as tz CLI
    participant D as Daemon
    B->>C: tz claim src/a.py "edit a too"
    C->>D: acquire on the socket
    D-->>C: grant, overlap with alice
    C->>D: publish key claim/bob/src/a.py
    C-->>B: overlap line naming alice, then a not exclusive line. Exit 3
    Note over B: Next: tz wait src/a.py or tz ask alice
```

What bob saw in a scratch repo:

```text
overlap: alice is editing src/a.py (edit a), active 0s ago, held 0s, lapses in 1m. Wait: tz wait src/a.py  Ask: tz ask alice 'are you done with src/a.py?'
not exclusive: alice holds src/a.py, which meets your claim. It is shared (agent=bob lease=33210eebd4a2 ttl=120s). Do not edit those until they are done or say yes
```

If alice holds the path with `--mode exclusive`, bob gets no grant, one line and exit `3`:

```text
tz claim: exclusive conflict: src/a.py held by alice. Try: tz wait --scope src/a.py
```

alice is not told then. She sees bob in `hot_files` of `tz`, or in a hook line on her next tool call that touches the file. A changed file hash under another agent's lease prints a `drift` line, which does not set exit 3.

### Hook during an edit

This is the hook `tz init` wires into Claude Code before each `Edit` or `Write` (`tz hook --claim`).

```mermaid
sequenceDiagram
    participant H as Harness
    participant K as tz hook
    participant D as Lease store
    H->>K: PreToolUse JSON on stdin
    K->>K: path from tool input, seat from session
    K->>D: who holds this path?
    alt nobody, or this session's own seats
        K->>D: soft claim for this seat, 15 minutes
        K-->>H: no output. Exit 0
    else another seat holds it
        K-->>H: one line on stderr naming the holder. Exit 2, nothing written
    end
```

- The claim lasts 15 minutes and each edit and turn end renews it. `tz done` or the session's end frees it. So does a killed window: for Claude Code and a `codex` in a terminal the claim records the session's process, and it ends once that process is gone, saved or not. When two live windows of one seat edit the file, or an agent that a live Claude Code session started does, no process is recorded and the 15 minutes apply. A turn that ends also frees the claims this hook made on files whose work is all committed. A file git does not track, or that has uncommitted work, stays held.
- A claim by a subagent of the same session, under its own `TZ_AGENT` name, counts as the session's own.
- When tz cannot tell, because the log cannot be read or written, the hook exits `0` and says nothing. A broken hook never blocks an edit.
- As `tz hook --block` it fails closed instead: it denies an edit when the daemon cannot be reached or the tool names no file (see [Exclusive editing](PROTOCOL.md#mcp-profiles--integrations)).

Output seen in a scratch repo, when a second session writes a file the first one holds:

```text
tz: src/auth/jwt.py is held by gigen. Nothing was written. Ask them: tz ask gigen "may I edit src/auth/jwt.py?" Or wait: tz wait --scope src/auth/jwt.py
```

### Ask and answer

```mermaid
sequenceDiagram
    participant B as Agent bob
    participant D as Daemon
    participant A as Agent alice
    B->>D: tz ask alice "done with src/a.py?"
    Note over D: msg with ask true, owed by alice
    Note over D: key ask/alice/bob-1 stored
    A->>D: tz recv
    D-->>A: the message as JSON
    A->>D: tz send bob "yes, 2 min"
    Note over D: a direct reply to the asker answers the oldest owed ask
    B->>D: tz recv
    D-->>B: the answer
```

The record cites the message. When alice's reply answers an ask, the message layer marks it answered and `Fleet.send` in core withdraws the record that cites it. When bob cancels the ask message, `Fleet.cancel` withdraws the record too. Either way the ask leaves the fleet screen and a `tz wait ask/...` on it wakes. An ask to a path stores only the key; the asker closes it with `tz done`.

`tz note` with no task falls back to the running task held by the same agent name, so it still works after a daemon restart or a lost agent file.

### tz done

```mermaid
sequenceDiagram
    participant A as Agent alice
    participant C as tz CLI
    participant D as Daemon
    A->>C: tz done "edited a"
    C->>D: tasks, find claim/alice keys
    C->>C: git HEAD sha and dirty files
    C->>D: put done/alice with summary, sha, dirty
    C->>D: finish held task, unless its key is own/
    C->>D: release all of alice's grants, each with its file sha256 as etag
    C->>D: withdraw each claim/alice key
    C-->>A: ok done, released count, any lapsed paths
```

`tz done a.py b.py "why"` releases every leading word that is a held path or an open key, then takes the rest as the summary. The other forms (`tz done <key>`, `<path>`, `--etag`) are in the [CLI contract](PROTOCOL.md#cli-contract).

### Lease lapse

```mermaid
sequenceDiagram
    participant X as Agent dave
    participant L as Daemon and log
    participant Y as Agent erin
    X->>L: tz claim src/b.py --ttl 2
    Note over X: no tz call from dave for 2 s
    Y->>L: tz claim src/b.py
    L->>L: dave's grant is past its expiry
    L-->>Y: grant, no overlap. Exit 0
    X->>L: tz done "late"
    L-->>X: lapsed src/b.py, now held by erin
```

- A dead pid gets an `expire` op, written by whichever process next applies a lease call (the daemon, or the one-call fallback).
- A grant that only ran out of time gets no op. It stops counting at its expiry, and `drop` later closes it with a `release` noted `lapsed`.
- The default TTL is `120` s. Any `tz` call or hook from the agent renews its grants, at most one log line per quarter TTL.
- A lapsed grant shows for `24` h. `tz` lists it under `stale_handovers` only while its file has uncommitted changes.

## Names and cards

The rules a caller sees are in [Seat cards](PROTOCOL.md#seat-cards). This is how the code does it.

```
 TZ_AGENT set? ── yes ──► that name
      │ no
      ▼
 session id? ──── yes ──► assigned_name(id): 5 letters, hash of the id
      │ no                  <home>/.names/<name> holds the owner's hash
      ▼                     taken by another id: try the next name
   sh<pid>

 tz claim / tz brief / tz me
      │  detect(): harness, harness_version, worktree, branch, parent
      ▼
 changed since the last call? ── no ──► nothing (one small file read)
      │                              no log yet, or not joined: nothing
      │ yes
      ▼
 publish seat/<name>   (stored card + detected fields; keys tz does not know are kept)
```

- **Session id.** `daemon/paths.session_id` reads it. The seat file, the hook and the name all use it.
- **Card.** A plain keyed claim, so core is unchanged. `cli/cards.cards_from` folds the log and keeps a card only when the seat it names wrote it.
- **Cost.** `$TMPDIR/tz-card-<uid>-<fleet>-<seat>.json` keeps what was last detected. A claim with nothing changed reads that one file. The card itself is always read from the log, so a field set from another shell or over MCP is never lost.
- **Tree.** `cli/agents.tree` puts a seat under its parent. A loop or a missing parent loses no seat. Nothing in core reads the tree, so it enforces nothing.
- **Extending it.** A new field is a new `key: value` line. A check that reads cards (area overlap from `touches`, plans in the same area) is a pure function over `cards_from(events)`, outside core.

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
    F5 -- no --> F6{"name owned by another git dir?"}
    F6 -- no --> FR["repo- plus sha12 of the git common dir"]
    F6 -- yes --> FN["repo- plus sha12 of common dir and inode"]
```

All worktrees of one repo share the git common dir, so they share one fleet. A moved repo keeps its inode, so it keeps its fleet. A copy gets its own.

```mermaid
flowchart TD
    S0["need an agent name"] --> S1{"TZ_AGENT set?"}
    S1 -- yes --> SX["use it"]
    S1 -- no --> S2{"agent file holds a ticket?"}
    S2 -- yes --> SJ["that agent"]
    S2 -- no --> S3{"session id: TZ_SESSION, CLAUDE_CODE_SESSION_ID, CURSOR_CONVERSATION_ID, CODEX_THREAD_ID or TERM_SESSION_ID"}
    S3 -- yes --> SS["its 5 letter name"]
    S3 -- no --> SP["sh plus parent pid"]
```

- **Agent files.** `$TMPDIR/tz-cli-<uid>-<fleet>-<session>.json` and `tz-mcp-...`. With no session id the session part is `default`, so every caller in that shell shares one agent file and it holds the last caller. For step 2 the hook reads the agent the session's CLI, then MCP relay, saved.
- **Many agents, one Claude session.** Each gets its own file, `tz-cli-<uid>-<fleet>-<session>.<agent>.json`. In the hook, `TZ_AGENT` in its environment wins. Otherwise it keeps a map, `tz-who-<uid>-<fleet>-<session>.json`, from the Claude `agent_id` (or `main`) to the `TZ_AGENT=<name>` it last saw on that agent's Bash line. Only a real `tz` call counts: `TZ_AGENT=<name>` before `tz`, a path ending in `/tz` or `python* -m tz`, or in an `export` earlier in the same line. It does not count when that call also sets `TZ_HOME`, or sets `TZ_FLEET` to another fleet than the hook's (a scratch run), in a heredoc, or in front of another program. Rules in `command_seat` in `cli/client.py`. This was probed with hand-made hook input only, not a real subagent.

## Paths

Every door stores a file path relative to the nearest folder at or above the file that holds `.git` (`git_top` in `daemon/autostart.py`). So `tz claim README.md` in a worktree and a hook call from the parent folder both store `README.md`, and the overlap is seen. On a disk that ignores case the path is spelled as the disk has it (`spell` in `daemon/repos.py`). A claim whose paths sit in two repos or worktrees is refused with exit `2`. The same relative path in another worktree is a different root, and the warning names the root.

Which repo that root belongs to is the grant's `space`, an opaque id. A client sends what it knows of its clone (git dir, `origin`, first commits) and the daemon picks the space of a clone it has seen before, or a new one. Facts the log does not have yet go in the grant's `meta.git`, so a replay rebuilds the same table and each fact is written once. A tz from before 2.6.3 sends only the git dir, which still matches.

## Feed

`cli/inbox.py` answers "what changed for me". It folds the log on the caller's side, with no daemon call.

- **Unread.** A direct message to the agent is unread until a `call` event of that agent lists it in `told_inbox`.
- **News.** Keyed facts from other agents with `seq` above the agent's cursor, one row per key, newest first. A new agent gets the 12 newest and starts caught up. Older records stay in `tz find`. Default prefixes: `contract/`, `rule/`, `handback/`, `proposal/`, `finding/`, `dead-end/`, `frontier/`, and asks to the agent. The local feed resolves replacement before filtering and only considers unboarded records. Explicit `tz sub --key` prefixes also select custom keys, including withdrawal notices (`withdrawn: true`). A path subscription also selects custom facts about that path, but not housekeeping such as grants and seat cards. Filters never suppress direct mail, asks to this seat, rules or `contract/direction`. They do not retroactively move the cursor or wake a process.
- **Cursor and filter.** `<fleet dir>/seen/<agent>.json` holds `seq` and the `tz sub` filter. One file per agent. `tz brief` advances the cursor unless given `--keep`. Bare `tz` advances only through the snapshot it rendered, and only if every news row fit in full. A clipped preview may repeat; use `tz brief` to read the complete delta. A lost file only means old news shows again.
- **Notice.** `tz put handback/...` and `tz put proposal/...` message the captains named on the last `fleet.open` line.

## Daemon

```mermaid
stateDiagram-v2
    [*] --> Starting: first CLI or MCP call
    Starting --> Up: pid lock, replay log, open socket
    Up --> Stopping: tz stop, SIGTERM or SIGINT
    Up --> Stopping: idle, auto stand only
    Up --> Stopping: tz sources changed, auto stand only
    Up --> Stopping: folder or socket replaced
    Stopping --> [*]: fleet.close, backup, release lock
```

When each exit happens is in [Daemon life](PROTOCOL.md#daemon-life).

- **Start.** `auto_join` calls `ensure_daemon`. It takes `daemon.lock`, spawns `python -m tz stand-serve --fleet <name> --grace 120 --idle <TZ_IDLE_EXIT>` detached, and waits up to `3` s for the socket. The hook never waits. It calls `kick_daemon`, which spawns only for a fleet that has a `repo-owner` record.
- **Up.** `Daemon.start` (old name `Stand`) takes the `stand.pid` flock, checks pinned config (`boards`, `rights`, `captains`), opens `Fleet` (which takes the `log.jsonl.lease` flock and replays the log), ingests the git hook spool, opens `face/sock`, and starts a `120` s grace timer. Agents from the log that do not reconnect in that time get `seat.gone`.
- **Idle exit.** Only a stand started by `stand-serve` exits by itself. In a scratch home with `TZ_IDLE_EXIT=20`, `stand.log` read `stand exit: idle: no agent and no call for 20 s` and `backups/log.58.jsonl` appeared.
- **Stop.** A clean stop writes a backup. A stand that exits because its folder or socket was replaced writes none.
- **Restart.** The next CLI call, MCP call or hook starts a fresh stand, which replays `log.jsonl`. Only in-memory state (rebuilt by replay) and open socket connections are lost. A relay in `join(code)` mode reconnects with backoff from `0.05` s to `1` s.

Fleet folders live under `--home`, else `TZ_FLEET_HOME`, else `TZ_HOME`, else `$XDG_STATE_HOME/thinkzero/fleets`, else `~/.local/state/thinkzero/fleets`. Usage counts live in `<TZ_FLEET_HOME or TZ_HOME>/.telemetry`, else `$XDG_STATE_HOME/thinkzero/telemetry` ([TELEMETRY.md](TELEMETRY.md)). In `<home>/<fleet>/`:

```text
 <home>/<fleet>/
 ├─ log.jsonl            the event log. Source of truth. Append only
 ├─ log.jsonl.lease      flock: one writer
 ├─ stand.pid            flock and pid of the live daemon
 ├─ daemon.lock          flock: one spawner at a time
 ├─ stand.log            daemon stderr
 ├─ face/  sock key seats.json joins/     socket, HMAC ticket key, kept agents and cursors, one-time join codes
 ├─ values/<sha256>      large bodies
 ├─ spool/               commits from the git hook, waiting for the daemon
 ├─ prompts/             what the person typed to agents, only after they said yes (tz prompts). Never leaves the machine
 ├─ backups/log.<seq>.jsonl   copy at each clean stop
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

- **Chain.** `Chain.add` runs on every record, on read and on append. A `log.head` record whose `upto` and hash do not match what the reader computed sets `Chain.broken` to the span of records it covers. An older reader skips `log.head` as an ordinary record.
- **Doctor.** `tz doctor` has a `chain` row (`daemon/checks.py` `check_chain`). `ok: head 030fd6f0b161f144 at seq 120, 1 mark matches, 55 records since the last`. After one byte of record 20 changed, in a copy: `FAIL: records 1 to 64 were changed after they were written: the mark at seq 65 does not match them`. It exits 2.
- **Stamp and head.** Every view reply carries an `at` stamp, and `tz head --at` checks one. The contract, exit codes and which MCP tools keep `at` are in [Protocol](PROTOCOL.md#checking-the-log).

Limits:

- Nothing outside `log.jsonl` holds the head. A full rewrite of the file with every mark recomputed is not caught.
- A broken chain fails `tz doctor` only. The daemon still starts and still reads the log.
- `tz doctor` does not check records after the last mark until the next mark is written. A stamp you saved earlier still checks them.
- It is not a signature. It finds accidents and sloppy edits.

Receipts add who wrote each record: the daemon signs a receipt per record with the writing seat's Ed25519 key, and `tz verify` checks them and exports them somewhere the fleet machine cannot rewrite. See [Receipts and tz verify](operations.md#receipts-and-tz-verify).

### Wire number

`WIRE = 1` in `daemon/auth.py`. What it means for a caller is in [Protocol](PROTOCOL.md#version-skew). Add 1 to it when a daemon built before your change would mishandle a call from the new CLI.

## Trust and limits

What a shell agent can read and fake is in [Shell limits](PROTOCOL.md#shell-limits).

- **Files.** `0600`, folders `0700`. Any process of the same user can read the log, read `face/key`, mint a ticket, or append to `log.jsonl`.
- **No fsync on the log.** `Log.append` calls `os.write` with no `fsync`. A process crash loses nothing that `write` returned. A power loss or kernel panic can lose the newest events.
- **Torn lines.** A partial last line is skipped on read and counted. The next append starts on a new line. A malformed event in replay is skipped and counted in `State.bad`.
- **Grants.** A grant and its `claim/` key are two log lines. A crash between them leaves a grant with no `claim/` key. A grant is only as durable as the log line.
- **Board walls** hide items between agents only through the daemon's API. They do not hide the file.
- **Caps.** Body `65,536` bytes. Up to `64` paths per claim. A resource scope is at most `512` characters. `5,000` open messages per sender.

## Changing it

- **Pure stdlib & core cap.** `src/tz/` has zero runtime dependencies (`Python >= 3.12`). `src/tz/core/*.py` stays at or under `2,000` non-blank lines with no sockets and no subprocesses (`tests/core/test_wall.py` enforces both).
- **A new verb.** Logic goes in `cli/verbs.py` as `run_<verb>`. Add the subparser and `_cmd_<verb>` in `src/tz/__main__.py`, and the verb to `_GROUPS` (daily) or `_MORE` (`tz help --all`) and `_SHORT` in `cli/output.py`. A test fails if a verb has no group. Return exit codes from `cli/output.py` (`0` ok, `1` miss/timeout, `2` refused/invalid, `3` overlap; see [CLI contract](PROTOCOL.md#cli-contract)).
- **A new fleet tool.** Add a spec to `_TOOL_SPECS` and a branch in `Fleet.call` in `core/fleet.py`. Prefer building new features outside `core/`.
- **State.** Never write the log from outside the daemon, except the one-call fallback in `daemon/leases.py` when no daemon runs. The git hook spools for this reason. New state must fold from events so replay rebuilds it.
- **Tests.** Run `PYTHONPATH=src python3 -W error -m unittest discover -s tests` and `tools/gate_smoke.sh` in an isolated scratch environment (`HOME`, `TZ_HOME`, `XDG_STATE_HOME`, `TMPDIR`). Tests start real daemons in temp folders with no mocks of the socket or log, and need no network or API key.
- **Release.** `src/tz/__init__.py` holds the version. Never edit a copy by hand: `tools/bump_version.py <version>` writes it into `server.json`, the plugin and marketplace manifests, the packages under `packages/` and the README, and a test fails if they differ. To ship, run the `release` workflow on `main` with the version. It opens the bump PR (the repo must allow GitHub Actions to create pull requests; if not, the run prints a link to open it). When test.yml passes on the merged commit, the workflow drafts the GitHub release. Publishing the draft runs `publish.yml`, which waits for a reviewer on the `pypi` environment, then uploads to PyPI.
- **Docs.** `tests/docs/test_docs.py` executes Python blocks and checks CLI commands in `README.md`, `docs/operations.md`, `docs/PROTOCOL.md`, `docs/ARCHITECTURE.md`, and `skills/tz/SKILL.md`.

## File map

| File | Role |
|---|---|
| `src/tz/__init__.py` | Version, the one place it lives |
| `src/tz/__main__.py` | argparse CLI, every verb's `_cmd_*`. Bare `tz` runs `world` |
| `src/tz/ext.py` | Extension packs and `PackRegistry` |
| `src/tz/_home.py` | The user's home, refused by name when `HOME` and the passwd entry are both missing |
| `src/tz/core/log.py` | Single-writer JSONL log, flock lease, torn-line scan, tail follow |
| `src/tz/core/types.py` | Envelope, limits, errors, `Caller`, scope overlap rules for paths and URIs |
| `src/tz/core/fleet.py` | `State` fold, `Fleet` API, visibility walls, `call` dispatch, tool specs |
| `src/tz/core/resources.py` | Grants, policies, fences and etags, folded from `resource.policy` and `resource.tx` |
| `src/tz/core/claims.py` | Keyed claims, replace, withdraw, `if_seq` check |
| `src/tz/core/tasks.py` | Task DAG: spawn, take, note, finish, fail, write footprints |
| `src/tz/core/messages.py`, `seats.py` | Messages, asks owed, inbox marks. Agents (stored as seats), cursor projection, news buckets |
| `src/tz/core/sync.py`, `search.py`, `values.py` | Visibility rules, news, brief, usage. In-memory token and `about` index for `find`. Content-addressed store for large bodies |
| `src/tz/cli/verbs.py` | Daily verbs: `tz`, `claim`, `put`, `get`, `ask`, `wait`, `done` |
| `src/tz/cli/client.py` | One-shot socket client, agent files, `find`/`read` pipe output |
| `src/tz/cli/output.py` | Exit codes, error and next-step lines, help, `tz doctor` |
| `src/tz/cli/inbox.py` | Unread, news since the last look, the `tz sub` filter, fleet captains |
| `src/tz/cli/log_report.py`, `daily_stats.py`, `status_table.py`, `file_versions.py` | One-pass log report (lag, collisions, tokens). Daily stats from a log. Board and `NOW.md` text from the log. Git blob pins for stored notes |
| `src/tz/cli/live.py` | `tz live`. Pure parts fold trends and a filterable log; `run_live` owns the terminal. It reloads when the log moved, at most every 2 s, and every 10 s so ages stay right. A key only redraws |
| `src/tz/web/reader.py` | Folds the log into what a person needs: agents, open asks, recent reports. Redacts secrets. Reads only |
| `src/tz/web/page.py` | `tz fleet`. Threads from keyed asks and their `--re` replies, wake lines from `worker.*` records, the loopback server, and the one send. `Demo` is a made-up fleet. See [Fleet page](fleet-page.md) |
| `src/tz/web/needs.py` | The one Needs you list: clashes, asks, stopped threads, handbacks, quiet seats and missed changes, one row per thing, with ids that seal what each row sends. Also the sent tracker and the handled list. Pure, from one folded State |
| `src/tz/web/static/` | The page itself: one HTML file, two scripts, one stylesheet. No build step, no outside requests |
| `src/tz/cli/history.py` | `tz history`. `rows` picks the events, `lanes` places the seats. Reads only |
| `src/tz/cli/agents.py` | `tz agents`, and `tree` for `--tree`. Replays the log, so it needs no daemon |
| `src/tz/cli/cards.py` | Seat cards: `cards_from` folds them from the log. No core change |
| `src/tz/cli/broadcast.py` | `tz broadcast`: one `send` per active seat with an idempotency key per seat, so a retry sends nothing new |
| `src/tz/daemon/server.py` | Unix socket server: hello, tickets, kept agents, radar, peek |
| `src/tz/daemon/lifecycle.py` | Daemon: pid lock, pinned config, grace, idle exit, backups, `tz up`, `tz stop` |
| `src/tz/daemon/autostart.py` | Fleet and agent resolution, `ensure_daemon`, `hook_touch` |
| `src/tz/daemon/leases.py` | Path leases as grants in the log: `LeaseStore`, socket requests, the no-daemon fallback |
| `src/tz/daemon/repos.py` | Which clones are one repo (`git_facts`, `space_of`), and one spelling per path (`spell`) |
| `src/tz/daemon/worker.py` | Worker RPC behind the four worker tools, for the Unix and hosted transports |
| `src/tz/daemon/auth.py` | HMAC tickets, join codes, key file, socket path, `WIRE` |
| `src/tz/daemon/paths.py` | Fleet home and folder paths. `session_id` names the harness session |
| `src/tz/daemon/checks.py` | Machine checks: state folder writes, file locks, home, git. Run before a daemon starts and by `tz doctor` |
| `src/tz/daemon/process.py` | Detached spawn and git helpers |
| `src/tz/hooks/install.py` | `tz init` (writes `.mcp.json`, Claude hooks, plugin manifest, `.cursor/`, `.codex/`, `.grok/` and `.pi/` files where that harness is found) and `tz hook` |
| `src/tz/hooks/urgent.py` | `tz peek`: fast check for urgent asks and collisions |
| `src/tz/hooks/git_commit.py` | Post-commit hook: spools `head/<branch>` claims for the daemon |
| `src/tz/mcp/session.py` | JSON-RPC MCP session inside the daemon |
| `src/tz/mcp/stdio.py` | Stdio MCP relay: local mode, `join(code)` mode, reconnect, usage tailer. After a join, `brief`, `claim`, `put`, `get` and `done` run as the joined seat through its own seat file, which names the relay's pid. If that file is gone or its ticket expired they are refused, never run as a local seat. While a verb runs, `PINNED_SEAT` in `daemon/autostart.py` makes `auto_join` and `ensure_local_seat` refuse too, so a sweep in mid-call cannot mint one |
| `src/tz/mcp/worker_stdio.py` | `tz relay --profile worker`: the four worker tools over stdio |
| `src/tz/mcp/transport.py` | Hosted worker transport: HTTPS and WSS, `http_handler` |
| `src/tz/mcp/detect_harness.py` | Detects claude, codex, cursor, pi, hermes, opencode, qwen, crush, openclaw |
| `src/tz/cli/optimize.py` | `tz optimize`: folds log friction into dead-shell cleanup, stale-key hygiene, hotspot alerts and TTL policy tuning |
| `src/tz/SKILL.md` | Packaged copy of `skills/tz/SKILL.md` so wheel installs and `tz init` ship the agent skill |
| `src/tz/ui/seat_state.py` | One state per seat (running, blocked, assigned, finished, has mail, quiet) with a reason. Pure. `tz agents` and `tz world` both read it. Its docstring lists the precedence and what each state does not mean |
| `src/tz/ui/top.py` | The long fleet screen (`tz world --all`, `tz world --screen`): work, asks, handbacks, log. `tz agents` and the narrator reuse its fold |
| `src/tz/ui/calm.py` | The calm screen bare `tz` prints on a terminal. `load` folds the log once, `frame` is pure text (data in, string out), and `step` is the line editor `tz live` uses for `d` and `s`. Fleet text has its control characters cleaned before it is drawn. Only a terminal run loads it |
| `src/tz/ui/fold.py` | The log in plain words: seats, work threads, event feed. The narrator reads it |
| `src/tz/face/`, `src/tz/stand/` | Old names. Re-exports only. `stand/git_hook.py` runs installed hooks |
| `src/tz/runner/` | Harness adapters, role pools, check-agent, SSH link |
| `src/tz/integrations/` | Harbor, `verifiers`, LangChain bridges |
| `src/tz/gym/` | CoordGym scenarios, `tz bench`, `tz audit-tasks` |
| `packages/pi-extension/` | Pi: registers `tz relay`, runs `tz brief` before a run, `tz claim` on edits (blocks on an exclusive hold), `tz done` at exit |
| `packages/hermes-plugin/` | Hermes: `tz hook --claim` before an edit, the brief at a turn's start, `tz wait --mail` while idle |
| `packages/opencode-plugin/`, `packages/openclaw-plugin/` | The same for OpenCode and OpenClaw. Both ship one `tz.js`, and a test keeps the copies equal |
| `packages/agent-plugin/` | The skill as an Agent Plugins package |
| `.claude-plugin/`, `hooks/hooks.json` | One plugin for Claude Code, Codex and Grok Build: `tz relay` MCP server, and the hooks `tz init` writes |
| `src/tz/pi_extension.js` | A copy of `packages/pi-extension/index.js`, so `tz init` can wire Pi with no download. A test keeps them equal |
| `tests/` | One folder per package, plus `test_e2e.py` and `test_trial_fixes.py` |
