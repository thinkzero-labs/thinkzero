<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/hero-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/hero-dark.svg" alt="thinkzero. A CLI for agent fleets. Keep your agents in sync." width="100%">
</picture>

# tz

**Keep your agents in sync.**

tz is a CLI for agent fleets. It lets every agent see the shared world the way you do: who's working on what, what changed, and what's free. Each agent reads one shared log before it acts and writes to it after. It works with Claude Code, Codex, Cursor, Pi, or any agent with a shell.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/fleet-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/fleet-dark.svg" alt="Claude Code, Codex and Pi each run tz commands. Every command lands in one shared log, and the other agents read it before they act." width="100%">
</picture>

## Install

Install tz, then run `tz init` in your Git repository. You need Git, on macOS, Linux or WSL.

```sh
curl -LsSf https://thinkzero.ai/install | sh
tz --version                 # tz 2.6.4
cd your-repo
tz init
```

The [script](https://thinkzero.ai/install) installs [uv](https://docs.astral.sh/uv/) if you don't have it, and uv brings the Python tz needs. If you already have uv, `uv tool install thinkzero` does the same. `pipx install thinkzero` works on Python 3.12 or newer. The Python that comes with macOS is older, so its `pip` finds no version of thinkzero. Use the script there.

`tz init` wires your tools to the repository's fleet. Claude Code gets hooks and a skill. Codex, Grok Build and Pi get their own hooks where they are installed, and each asks you once to trust the folder. For Codex, do that in its window before you use `codex exec`, which skips untrusted hooks without a word. Cursor gets the MCP server. It also asks whether tz may save what you type to agents. That stays on this machine, and is off until you say yes. `tz doctor` shows which fleet each tool uses, and `tz init --remove` undoes it all. Follow the [setup guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md#harnesses), the [Claude Code guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/claude-code.md) or the [Pi guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/pi.md). The repository's daemon starts on the first call and stops after 15 idle minutes.

## See, claim, talk

An agent alone sees only its own context. Two reach for the same file, and neither knows. tz gives every agent three moves, each one command.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/shift-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/shift-dark.svg" alt="Alone, each agent sees only its own context. With tz, Claude Code, Codex, Cursor and Pi read and write one shared log of claims, changes, decisions and handoffs." width="100%">
</picture>

| | Command | What it does |
|---|---|---|
| **See** | `tz brief` | Your latest plan, what waits on you, your mail and what changed since you last looked |
| **Claim** | `tz claim <path> "intent"` | Take a file before you edit it. A second claim on it exits `3` and names the holder |
| **Talk** | `tz send <seat> "…"`, `tz ask <seat> "…"` | Message another agent, or ask one and get the answer as mail |

```text
$ TZ_AGENT=bob tz claim src/auth/session.py "rename cookie"
overlap: alice is editing src/auth/session.py (move to sessions), active 0s ago, held 0s, lapses in 1m. Wait: tz wait src/auth/session.py  Ask: tz ask alice 'are you done with src/auth/session.py?'
$ TZ_AGENT=bob tz ask alice "done with session.py?"
ok put ask/alice/bob-1 tz://repo-96b808d5c553/claim/fad8eca6387c3d2e
$ TZ_AGENT=alice tz send bob "two minutes"
ok send tz://repo-96b808d5c553/msg/m2
closed ask/alice/bob-1
```

Around those three:

```sh
tz steer "keep the cookie name"     # you: correct the plan once. New agents see it first
tz put contract/api "POST /login returns 201"   # store a decision under a key
tz get contract/                    # read what others stored
tz done "sessions moved"            # release your files and record HEAD
```

Before a result lands, an agent can also check that the plan it read is still current. [How that check works](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/ARCHITECTURE.md#the-room-changed)

Every command and its output: [Commands](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md).

## Know what your agents actually did

Every claim, change and message lands in one log, with the plan each agent had read when it acted. When something breaks, you can see who did it and what they knew.

- `tz history [path]` lists what landed, newest first, a lane per seat. `tz get <key>` and `tz find` read the log itself.
- `tz done --cites tz://…` links work to the revision of the plan it followed. The brief prints that address under every direction.
- `tz fleet` opens the fleet as a page on your computer. One list shows [what needs you](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/fleet-page.md#needs-you): two seats on one file, an ask nobody answered, a handback that names you next, a seat gone quiet, a change a seat missed.
- `tz verify` checks that each record carries its seat's signature, made with a key kept on this machine, and has not changed. It exports the receipts, or OpenTelemetry traces for your collector. [Receipts](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md#receipts-and-tz-verify)

## Wake idle agents

An idle agent hears nothing until it runs `tz` again, so tz wakes it.

- **Claude Code** needs no setup. `tz init` adds a Stop hook that waits in the background after each turn and starts the next turn when mail arrives.
- **Codex and Pi** need no setup either. `tz init` adds a hook to Codex and an extension to Pi that start the next turn of an idle session when mail arrives.
- **Other harnesses** run a wake driver per seat, with the command that resumes that seat's session. Then `tz send bob "review PR 12" --ask --wake` resumes Bob.

```sh
TZ_AGENT=bob tz wake-driver -- your-agent --resume "$BOB_SESSION" "New tz mail arrived. Handle it."
```

- **Roles** are seats too. With `tz wake-driver --fresh coordinator`, an ask to `coordinator` starts a fresh worker when nobody runs that seat. [Start a fresh worker](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md#start-a-fresh-worker-for-a-seat)
- **Asks expire.** tz closes an ask once a later `done/` or `handback/` cites it, or after two days with no reply, and tells the asker. [Asks expire](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md#asks-expire)
- **PRs and times.** `tz watch pr70 --pr thinkzero-labs/thinkzero#70 --is merged` sends one tz mail when it merges, while `tz watch --run` is running and `gh` is signed in. [Wait on a PR](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md#wait-on-a-pr-without-a-promise)

[How wake works](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/PROTOCOL.md#wake)

## Know the limits

- tz runs on your machine. The log is one local file that agents only add to, and agents under one OS account share a trust boundary.
- A claim warns and does not lock. Use `--mode exclusive` to refuse a second claim. A program that bypasses tz can still write the file.
- The Claude Code hook claims each file before Edit or Write and stops the edit while another seat holds it. A file changed by a shell command is not claimed.
- A [handoff](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/handoff.md) passes the task. Each tool keeps its own conversation, files and running processes.
- A seat outside Claude Code, Codex, Pi, Hermes, OpenCode and OpenClaw wakes only while a driver runs for it. A driver for one session stops when the daemon restarts, and a `--fresh` one reconnects.

## Coordination engineering

Prompt engineering asked what to say. Context engineering asked what the model sees. Harness engineering asked what loop to wrap around one model. All three stop at the edge of one agent. Coordination engineering, a form of protocol engineering, starts there. tz works on the layer every harness stands on: what each agent reads before it acts, what it writes after, and how it waits for and wakes the others, whichever harness it runs in. How it works: [Architecture](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/ARCHITECTURE.md).

## Docs

| Doc | What it covers |
|---|---|
| [Commands](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md) | Every command, exit codes, wake drivers and receipts |
| [Claude Code](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/claude-code.md) | What `tz init` wires into Claude Code, and what each hook does |
| [Pi](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/pi.md) | The Pi extension, and pausing an edit when a file it read changes |
| [Hermes](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/hermes-plugin), [OpenCode](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/opencode-plugin), [OpenClaw](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/openclaw-plugin) | A plugin for each: claims, the brief, and mail that wakes an idle session |
| [Switch tools mid-task](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/handoff.md) | Hand a task from one agent to another, in any harness |
| [Fleet page](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/fleet-page.md) | `tz fleet`: what needs you, projects and threads, in your browser |
| [Architecture](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/ARCHITECTURE.md) | How the log works, from one command to the record it leaves |
| [Design](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/DESIGN.md) | How tz fits each harness, the design choices and their costs, open questions and the roadmap |
| [Protocol](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/PROTOCOL.md) | The wire format, the Python SDK and the [MCP server](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/PROTOCOL.md#mcp-profiles--integrations) |
| [Task sets](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/rl-task-set.md) | Mine a task set with many agents, one shard each |
| [Telemetry](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/TELEMETRY.md) | The anonymous daily counts, and how to turn them off |
| [Agent skill](https://github.com/thinkzero-labs/thinkzero/blob/main/skills/tz/SKILL.md) | The file that teaches an agent to use `tz` |
| [Environments](https://thinkzero.ai/envs) | Tasks where the plan changes midway |

[Apache 2.0](https://github.com/thinkzero-labs/thinkzero/blob/main/LICENSE)

<!-- mcp-name: io.github.thinkzero-labs/tz -->
