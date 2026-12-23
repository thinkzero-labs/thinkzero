# Design

How tz fits the harness you already use, why it is built this way, what we don't know yet and what comes next.

Coordination engineering is how an agent queries the shared world and leaves a trace in it, from any session or harness. This page says how tz does it.

[Harnesses](#how-tz-fits-your-harness) · [Design choices](#design-choices) · [Open questions](#open-questions) · [Roadmap](#roadmap) · [Architecture](ARCHITECTURE.md)

## How tz fits your harness

A harness runs one agent's loop. tz touches that loop at four moments and leaves the rest alone.

```text
   YOUR HARNESS                                   THE SHARED LOG

   1  a session starts   ──── what changed? ────▶  direction, mail, news
          │
   2  before an edit     ──── is it free? ──────▶  who holds it, and why
          │
   3  work goes on       ◀─── only what touches the work
          │
   4  the session idles  ◀─── mail starts the next turn
```

Each tool opens different doors, so tz can do more in some than in others. This is what tz 2.6.4 does after `tz init`, or after you install the plugin:

| Tool | 1. Start | 2. Before an edit | 3. While working | 4. Idle | You do once |
|---|---|---|---|---|---|
| **Claude Code** | Brief | Stops an edit to a held file | A new direction and mail come with the next edit | Mail starts a turn | Trust the repo |
| **Codex** | Brief | Stops it, for patches and for shell commands that name the file | A new direction and mail come with the next edit | Mail starts a turn | Open Codex, then **Trust all and continue** |
| **Grok Build** | Brief, with the first tool call | Stops it, also for shell commands that name the file | A new direction comes with the next edit | A `tz wait` the agent leaves running | `/hooks-trust` |
| **Pi** | Brief, at each run | Warns. Stops it if a session asked for exclusive claims | Can pause an edit when a file it depends on has changed | Mail starts a turn | Trust the folder |
| **Hermes, OpenCode, OpenClaw** | Brief, at each turn | Stops it | News comes at the next turn | Mail starts a turn | Install the plugin |
| **Cursor** | The agent asks, over MCP | tz says no. No one has confirmed that Cursor obeys | The agent asks | A [wake driver](operations.md#wake-idle-sessions) you run | Approve the MCP server |
| **Any agent with a shell** | The agent runs `tz brief` | The agent runs `tz claim`, which exits `3` if the file is held | Mail prints with `tz claim` and `tz done` | A [wake driver](operations.md#wake-idle-sessions) you run | Nothing |

Three limits to know:

- **Shell writes slip past most hooks.** Codex and Grok Build catch the ones that name the file. After `tz init`, the git pre-commit check still refuses a commit that touches a held file, unless you pass `--no-verify`.
- **A broken hook doesn't block work.** If tz can't tell who holds a file, the edit goes through. `tz hook --block` turns that around.
- **An untrusted hook is silent.** The tool gives no error, so `tz doctor` says which tools are guarded.

Setup for each tool is in [Commands](operations.md#harnesses).

## Design choices

**Make the world easy to query, and push only what touches the work.** Agents are already good at search and are getting better, so tz keeps everything in one place they can ask. A push spends the reader's context, so it has to earn it.

Each choice has a reason and a cost. Other pages link here instead of repeating it.

| Choice | Why | What it costs |
|---|---|---|
| Queryable first | Better models ask better questions, and tz gains from that without a change | An agent that never asks misses news |
| Push only what touches the work | A direction, a direct message or a held file can change the next edit. Anything else stays silent, so agents are not trained to ignore noise | Someone has to decide what counts as touching. An idle session wakes only where its harness has a way to be woken |
| No opinion on how agents work | Teams split work in ways we can't predict | tz won't fix a bad plan |
| Meet each tool at its own hooks | Nobody has to change harness | Every tool has different gaps, as the table above shows |
| One append-only JSONL log, one fold | A restart rebuilds state from complete recorded events. You can search the log with `grep` | Replay time grows with the log. One writer. No `fsync`, so a power cut can lose the newest lines |
| Leases with TTLs, not locks | A dead agent cannot hold a file forever. No cleanup job | A long step can lapse. The agent must `tz renew`, or claim again |
| Warn on overlap first | The agent decides, so there is no deadlock and a mistaken claim is cheap | A warning can be ignored. `--mode exclusive` refuses, but only tz callers see it |
| Pure Python 3.12 stdlib, zero runtime deps | Installs anywhere. Nothing to audit but this repo | The socket server, JSON-RPC and the MCP session are written here by hand |
| `core/` at most 2,000 nonblank lines, no sockets, no subprocesses | The part that must be right stays small enough to read in one sitting, and runs in a test with no daemon | New features live outside `core/`. Some glue repeats. A test enforces the cap, so it can block a useful change |
| Two doors, CLI and MCP, on one world | The CLI costs 0 schema tokens. MCP reaches clients with no shell | Two surfaces to keep in step. A new MCP tool must also work from the CLI, or be left out on purpose |
| A hash on the log | A reader can check that history was not changed, and a reply can name the log position it was read at | It catches edits to records before a mark. It does not stop a full rewrite. See [Checking the log](ARCHITECTURE.md#checking-the-log) |
| Lazy imports | `tz --version` and a hook call load only what they use | An import error shows up on the verb that needs it, not at start |

## Open questions

We haven't settled these. Each one names a test that would settle it, so anyone can try. Read [CONTRIBUTING.md](../CONTRIBUTING.md) first.

| Question | Where it stands | What would settle it |
|---|---|---|
| When should news reach an agent that is already working? | Direct messages show at the next claim or finish. News inside a `tz done` note or a contract still waits for a brief | The same job with and without the push: did the agent act on the news, and what did it cost in tokens? |
| Does an agent act on what it was shown? | Seen, cited and enforced are three different things, and only enforced stops a mistake | Count how often a shown change alters the next action |
| Can agents learn to query the world well? | They get one skill file and a few commands | A practice environment that rewards the right question at the right time |
| When does shared state beat one strong agent? | If one agent can finish the job, use one | Jobs too big or too coupled for one agent, scored by a fixed grader |
| Which merges are clean and still break? | A claim guards one file, not what depends on it | Run the repo's own tests on a trial merge, and count the breaks it catches |
| What should every harness offer? | Hooks differ, and some tools have no way to wake an idle session | Two or more harnesses supporting the same four moments |
| Which parts belong in an open standard? | The [workspace extension](spec/workspace.md) for MCP is a public draft | A second project builds it without our code |

## Roadmap

The order follows one rule: an item moves up when it helps an agent learn something it needs in time. Nothing here has a promised date. An item is done when its test passes, not when its code merges.

**In 2.6.4**

- A direct message shows at the next `tz claim` or `tz done`.
- `tz init` sets up Codex, Grok Build and Pi.
- What you ask a session yourself comes before an older direction.

**Next**

| Item | Done when |
|---|---|
| Hear when something your work depends on changes | An agent that never runs `tz brief` learns of a changed contract before it finishes |
| Watch a file without holding it | An agent hears once about a change to a file it doesn't hold, and nothing else wakes it |
| Ask the log anything | A read-only query answers a question that no `tz` command was written for |
| Try a merge before it lands | A trial merge names the branch that breaks the repo's tests, and stays quiet when nothing breaks |

**Exploring**

| Goal | How we would know it helps |
|---|---|
| An open standard for a shared workspace | A second project builds the [draft](spec/workspace.md) without our code |
| Hooks that anyone can extend | Someone outside the team builds something on tz that we didn't plan |
| Environments for learning to query | An agent trained there asks better questions on a job it has never seen |
| A fleet you can read at a glance | A person can name the current owner, the evidence and the next decision without reading a transcript. The [Fleet page](fleet-page.md) is the first step |
| Work that carries across more tools | A new session can resume a task and preserve valid results with fewer repeated explanations |
| Coordination at higher update rates | A change reaches the relevant decision in time while unrelated agents keep working |
