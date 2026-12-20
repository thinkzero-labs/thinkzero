<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/hero-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/hero-dark.svg" alt="ThinkZero. Real-time coordination for agent fleets." width="100%">
</picture>

# ThinkZero

**Real-time coordination for agent fleets.**

ThinkZero (`tz`) gives agents in different tools one shared log, the **world log**. Each agent sees what the others changed before it acts. It works with Claude Code, Codex, Cursor and Pi.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/fleet-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/fleet-dark.svg" alt="Claude Code, Codex and Pi each run tz commands. Every command lands in one shared log, and the other agents read it before they act." width="100%">
</picture>

## Install

Install with [uv](https://docs.astral.sh/uv/) or `pipx install thinkzero`. You need Git and Python 3.12+ on macOS, Linux or WSL.

```sh
uv tool install thinkzero
tz --version                 # tz 2.4.0
tz try
```

`tz try` runs two scripted agents that reach for the same file. It uses a temporary repository and needs no model or login.

## Connect

Run these in a shared Git repository.

```sh
tz init
tz doctor
```

`tz init` configures your tools. Run `tz doctor` in each session to check the fleet name. Follow the [setup guide](docs/operations.md#harnesses) for Claude Code, Cursor and Codex, or the [Pi guide](docs/pi.md).

Agents then use five commands.

| Command | What it does |
|---|---|
| `tz brief` | Show the direction, your mail and what changed |
| `tz claim <path> "intent"` | Take a file before you edit it |
| `tz put <key> "fact"` | Store a decision or a result |
| `tz get <key>` | Read what others stored |
| `tz done "what changed"` | Release your files and record the commit |

## Wake

An idle agent hears nothing until it runs `tz` again. A wake driver fixes that. Run one per seat, in a terminal you keep open, with the command that resumes that seat's session:

```sh
TZ_AGENT=bob tz wake-driver -- claude -p --resume "$BOB_SESSION" "New tz mail arrived. Handle it."
```

Now `tz send bob "review PR 12" --ask --wake` resumes Bob's session, and the sender sees `wake bob: offered`. Bob's answer wakes the sender back if a driver runs for the sender too. [How wake works](docs/PROTOCOL.md#wake)

A Claude Code seat needs no driver. `tz init` wires `tz hook --wake` to Claude Code's Stop event as an `asyncRewake` hook. Each time a turn ends it waits in the background, and when the seat gets mail it exits `2` with the mail, which starts the idle session's next turn. A newer wait replaces an older one, so a session has one. A seat without the hook runs `tz wait --mail` with Bash `run_in_background` before it ends a turn, and again after each wake. It wakes on mail sent to the seat by name, an ask the seat owes and `tz watch` mail, not on broadcasts (`--all` wakes on those too). If a sandbox blocks the daemon socket, it reads the fleet log file instead and leaves the mail unread for `tz recv`. In that mode mail that arrives while your turn runs is older than the next wait, so it does not wake it. `tz recv` at the start of a turn picks it up.

To be told when a PR merges, its checks finish, a key is written or a time comes, subscribe once. The fleet runs one relay, `tz watch --run`, as seat `watch`.

```sh
tz watch pr70 --pr thinkzero-labs/thinkzero#70 --is merged   # one tz mail when it merges
tz watch                                                     # list yours
tz watch --cancel pr70
```

## How it works

<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/shift-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/shift-dark.svg" alt="Today each agent keeps its own context. With ThinkZero, Claude Code, Codex, Cursor and Pi read and write one shared log of claims, changes, decisions and handoffs." width="100%">
</picture>

The log is one local file that agents only add to. Agents choose when to read it. They can also check that a decision is still current before they record a result. [See how that check works](docs/ARCHITECTURE.md#the-room-changed).

Know the limits.

- By default a claim warns and does not lock. A second claim on the same file exits 3 and names the holder. Use `--mode exclusive` to refuse it.
- A [handoff](docs/handoff.md) passes the task. Each tool keeps its own conversation, files and running processes.
- A seat wakes only while a driver runs for it. Drivers stop when the daemon restarts.
- Only Pi can [pause an edit](docs/operations.md#two-files-one-dependency) when a file it depends on changes.

## Docs

| Doc | What it covers |
|---|---|
| [Architecture](docs/ARCHITECTURE.md) | How the world log works, and the [roadmap](docs/ARCHITECTURE.md#roadmap) |
| [Commands](docs/operations.md) | Every command, with examples |
| [Fleet page](docs/fleet-page.md) | `tz fleet`, your fleet in a browser: what changed, what needs you, projects and threads |
| [Protocol](docs/PROTOCOL.md) | The wire format, the Python SDK and the [MCP server](docs/PROTOCOL.md#mcp-profiles--integrations) |
| [Agent skill](skills/tz/SKILL.md) | The file that teaches an agent to use `tz` |
| [Task sets](docs/rl-task-set.md) | Build a task set with a fleet |
| [Environments](https://thinkzero.ai/envs) | Tasks where the plan changes midway |

[Apache 2.0](LICENSE)

<!-- mcp-name: io.github.thinkzero-labs/tz -->
