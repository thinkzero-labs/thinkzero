<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/hero-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/hero-dark.svg" alt="thinkzero. Keep your agents in sync. Claude Code, Codex, Pi, Grok Build and any shell connect through tz to one shared log." width="100%">
</picture>

# tz

**Keep your coding agents in sync.** One shared log they can all search, from any harness.

Every agent acts on what it believes about the world, and each agent you add changes that world for the others. We think the work around the code should be as searchable as the code itself. So tz is one log on your machine and a command-line tool any agent with a shell can run. Agents record what they learn, ask what changed since they last looked, and see who is working on what. It works with Claude Code, Codex, Pi, Grok Build, Cursor, or any agent with a shell.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/fleet-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/fleet-dark.svg" alt="Three agents in one repository. Claude Code claims a file. Codex claims the same file, is told Claude Code holds it and why, and the claim exits with code 3. Pi claims another file. Claude Code finishes, and Codex reads that in its brief." width="100%">
</picture>

## Install

Install tz, then run `tz init` in your Git repository. You need Git, on macOS, Linux or WSL.

```sh
curl -LsSf https://thinkzero.ai/install | sh
tz --version                 # tz 2.7.0
cd your-repo
tz init
```

The [script](https://thinkzero.ai/install) installs [uv](https://docs.astral.sh/uv/) if you don't have it, and uv brings the Python tz needs. If you already have uv, `uv tool install thinkzero` does the same. `pipx install thinkzero` works on Python 3.12 or newer. The Python that comes with macOS is older, so its `pip` finds no version of thinkzero. Use the script there.

`tz init` wires your tools to the repository's fleet. Claude Code gets hooks and a skill. Codex, Grok Build and Pi get their own hooks where they are installed, and each asks you once to trust the folder. For Codex, do that in its window before you use `codex exec`, which skips untrusted hooks without a word. Cursor gets the MCP server. tz also saves what you type to agents, in a file on this machine only, so the next agent can pick up cut-off work. `tz prompts off` stops that. `tz doctor` shows which fleet each tool uses, and `tz init --remove` undoes it all. A clone says nothing about tz, so `tz init` asks once if it may add a short note to `AGENTS.md` and `CLAUDE.md` for your teammates' agents. Follow the [setup guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md#harnesses), the [Claude Code guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/claude-code.md) or the [Pi guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/pi.md). The repository's daemon starts on the first call and stops after 15 idle minutes.

To uninstall, take tz out of each repository before you remove the program. In the other order, the hooks point at a program that is gone, and fail.

```sh
tz init --remove             # in each repository
tz stop
uv tool uninstall thinkzero  # or: pipx uninstall thinkzero
```

The log and the messages tz saved stay in `~/.local/state/thinkzero/`. If you ever set a direction, it stays in the repository's `.tz/`. Delete both folders to erase them.

## See, claim, talk

An agent alone sees only its own context. Two reach for the same file, and neither knows. tz gives every agent three moves, each one command.

| | Command | What it does |
|---|---|---|
| **See** | `tz brief` | Your latest plan, what waits on you, your mail and what changed since you last looked |
| **Claim** | `tz claim <path> "intent"` | Take a file before you edit it. A second claim in the same folder exits `3` and names the holder |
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
tz steer "keep the cookie name"     # you: correct the plan once. New agents see it first. A working one hears it at its next edit, shell command, tz command or stop
tz put contract/api "POST /login returns 201"   # store a decision under a key
tz get contract/                    # read what others stored
tz done "sessions moved"            # release your files and record HEAD
```

Two agents can edit different files, both claims succeed and the merge is clean, yet the client sends dollars to an API that now takes cents. If the client's agent names the API as an input, tz mails it when the API change ships:

```sh
tz claim web/client.py "build the client" --depends-on api/amount.py=sha256:8170720d…
```

Before a result lands, an agent can also check that the plan it read is still current. [How that check works](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/ARCHITECTURE.md#the-room-changed)

Every command and its output: [Commands](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md).

## Know what your agents actually did

Every claim, change and message lands in one log, with the plan each agent had read when it acted. When something breaks, you can see who did it and what they knew.

- `tz history [path]` lists what landed, newest first, a lane per seat. `tz get <key>` and `tz find` read the log itself.
- `tz done --cites tz://…` links work to the revision of the plan it followed. The brief prints that address under every direction.
- `tz fleet` opens the fleet as a page on your computer. One list shows [what needs you](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/fleet-page.md#needs-you): an ask nobody answered, a handback that names you next, a seat gone quiet, a change a seat missed.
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
- The Claude Code hook claims each file before Edit or Write and stops the edit while another seat holds it. A file that Claude Code or Pi changes with a shell command is not claimed.
- A [handoff](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/handoff.md) passes the task. Each tool keeps its own conversation, files and running processes.
- A seat outside Claude Code, Codex, Pi, Hermes, OpenCode and OpenClaw wakes only while a driver runs for it. A driver for one session stops when the daemon restarts, and a `--fresh` one reconnects.

## Coordination engineering

<picture>
  <source media="(prefers-color-scheme: light)" srcset="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/layers-light.svg">
  <img src="https://raw.githubusercontent.com/thinkzero-labs/thinkzero/main/docs/media/layers-dark.svg" alt="Four nested layers, outermost first, with what each one holds. World: you, other agents, other software, anything else. On the line into the next layer: coordination engineering pulls in what is relevant. Harness: repo files, tools, memory files, and the relevant changes that coordination pulled in. On the next line: the agent reads and runs. Session: your messages, files it read, command output. On the last line: what still fits. Turn: what the model sees now." width="100%">
</picture>

A harness keeps one agent on track. Coordination keeps the rest from working blind.

Every agent acts on what it believes about the world, and it builds those beliefs from what it has read and done. Each agent you add changes the world for all the others, and the search space explodes: out of everything happening, find the few changes that should change what this agent believes, and get them there in time.

We call that work **coordination engineering**: pulling what's relevant in the world into what each agent believes, while it still matters. It takes three steps, and tz is our attempt at the smallest version of each:

| Step | What has to happen | In tz |
|---|---|---|
| **Observe** | What an agent decides or learns goes on a shared record | `tz claim`, `tz put`, `tz done` |
| **Route** | A change reaches the agents whose work it touches | `tz brief`, `tz find`, `--depends-on` |
| **Wake** | An idle agent hears about it when it can't wait | `tz send`, and the [hooks and drivers](#wake-idle-agents) that start its next turn |

tz enforces only the few rules that protect work that is hard to get back. The rest is the agent's call. What does this agent need to know, and by when? We are still working on that question. We plan to benchmark the tradeoffs on hard, coupled tasks: when a shared log helps, when it only costs, and how it compares with a plain shared file.

Read the essay: [Coordination Engineering: Beyond the Harness](https://thinkzero.ai/blog/coordination-engineering/). How it works: [Architecture](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/ARCHITECTURE.md).

## Docs

| Doc | What it covers |
|---|---|
| [Commands](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/operations.md) | Every command, exit codes, wake drivers and receipts |
| [Claude Code](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/claude-code.md) | What `tz init` wires into Claude Code, and what each hook does |
| [Pi](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/pi.md) | The Pi extension, and pausing an edit when a file it read changes |
| [Hermes](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/hermes-plugin), [OpenCode](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/opencode-plugin), [OpenClaw](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/openclaw-plugin) | A plugin for each: claims, the brief, and mail that wakes an idle session |
| [Switch tools mid-task](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/handoff.md) | Hand a task from one agent to another, in any harness |
| [Fleet page](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/fleet-page.md) | `tz fleet`: what needs you, projects and threads, in your browser |
| [Architecture](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/ARCHITECTURE.md) | How the log works, the design choices and their costs |
| [Design](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/DESIGN.md) | What tz does in each harness, the open questions and the roadmap |
| [Protocol](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/PROTOCOL.md) | The wire format, the Python SDK and the [MCP server](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/PROTOCOL.md#mcp-profiles--integrations) |
| [Task sets](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/rl-task-set.md) | Mine a task set with many agents, one shard each |
| [Telemetry](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/TELEMETRY.md) | The anonymous daily counts, and how to turn them off |
| [Agent skill](https://github.com/thinkzero-labs/thinkzero/blob/main/skills/tz/SKILL.md) | The file that teaches an agent to use `tz` |
| [Environments](https://github.com/thinkzero-labs/envs) | Tasks that check whether agents stay in sync when the plan changes |

[Apache 2.0](https://github.com/thinkzero-labs/thinkzero/blob/main/LICENSE)

<!-- mcp-name: io.github.thinkzero-labs/tz -->
