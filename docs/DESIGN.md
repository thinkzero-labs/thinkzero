# Design

How tz fits the harness you already use, why it is built this way, what we don't know yet and what comes next.

Coordination engineering is how an agent queries the shared world and leaves a trace in it, from any session or harness. The [essay](https://thinkzero.ai/blog/coordination-engineering/) says why. This page says how tz does it.

[Harnesses](#how-tz-fits-your-harness) · [Design choices](#design-choices) · [Open questions](#open-questions) · [Roadmap](#roadmap) · [Architecture](ARCHITECTURE.md)

## How tz fits your harness

A harness runs one agent's loop. tz touches that loop at four moments and leaves the rest alone.

<picture>
  <source media="(prefers-color-scheme: light)" srcset="media/moments-light.svg">
  <img src="media/moments-dark.svg" alt="Four moments in a harness. 1, a session starts and asks what changed: direction, mail and news. 2, before an edit it asks if the file is free: who holds it, and why. 3, while work goes on tz tells it only what touches the work: a new direction or message. 4, when the session idles, mail for it starts the next turn." width="100%">
</picture>

Each tool opens different doors, so tz can do more in some than in others. This is what tz 2.6.6 does after `tz init`, or after you install the plugin:

| Tool | 1. Start | 2. Before an edit | 3. While working | 4. Idle | You do once |
|---|---|---|---|---|---|
| **Claude Code** | Brief | Stops an edit to a held file | A new direction, mail and finished work that names it come with the next edit | Mail or a new direction starts a turn | Trust the repo |
| **Codex** | Brief | Stops it, for patches and for shell commands that name the file | The same as Claude Code | Mail starts a turn | Open Codex, then **Trust all and continue** |
| **Grok Build** | Brief, with the first tool call | Stops it, also for shell commands that name the file | A new direction and finished work that names it come with the next edit | A `tz wait` the agent leaves running | `/hooks-trust` |
| **Pi** | Brief, at each run | Stops it | A new direction and finished work that names it come with the next tool result | Mail or a new direction starts a turn | Trust the folder |
| **Hermes, OpenCode, OpenClaw** | Brief, at each turn | Stops it | News comes at the next turn | Mail starts a turn | Install the plugin |
| **Cursor** | Brief | tz says no. No one has confirmed that Cursor obeys | A new direction comes after a tool call. Mail comes when the turn ends | Nothing wakes it | Approve the MCP server |
| **Any agent with a shell** | The agent runs `tz brief` | The agent runs `tz claim`, which exits `3` if the file is held | Mail prints with `tz claim` and `tz done` | A [wake driver](operations.md#wake-idle-sessions) you run | Nothing |

Three limits to know:

- **Shell writes slip past most hooks.** Codex and Grok Build catch the ones that name the file. After `tz init`, the git pre-commit check still refuses a commit that touches a held file, unless you pass `--no-verify`.
- **A broken hook doesn't block work.** If tz can't tell who holds a file, the edit goes through. `tz hook --block` turns that around.
- **An untrusted hook is silent.** The tool gives no error, so `tz doctor` says which tools are guarded.

Setup for each tool is in [Commands](operations.md#harnesses).

## Design choices

**Make the world easy to query, and push only what touches the work.** Agents are already good at search and are getting better, so tz keeps everything in one place they can ask. A push spends the reader's context, so it has to earn it.

| Choice | Why | What it costs |
|---|---|---|
| Queryable first | Better models ask better questions, and tz gains from that without a change | An agent that never asks misses news |
| Push only what touches the work | A direction, a direct message or a held file can change the next edit. Anything else stays silent, so agents are not trained to ignore noise | Someone has to decide what counts as touching. An idle session wakes only where its harness can be woken |
| No opinion on how agents work | Teams split work in ways we can't predict | tz won't fix a bad plan |
| Meet each tool at its own hooks | Nobody has to change harness | Every tool has different gaps, as the table above shows |

The choices inside tz, such as one log, leases and no dependencies, are in [Architecture](ARCHITECTURE.md#design-choices) with their costs.

## Open questions

We haven't settled these. Each one names a test that would settle it, so anyone can try. Read [CONTRIBUTING.md](../CONTRIBUTING.md) first.

| Question | Where it stands | What would settle it |
|---|---|---|
| When should news reach an agent that is already working? | In 2.6.6 a direction and finished work that names the agent or its file reach most tools mid-task, and mail reaches Claude Code and Codex. A changed contract still waits for a brief or a claim, and a dead end waits for a brief or a search | The same job with and without the push: did the agent act on the news, and what did it cost in tokens? |
| Does an agent act on what it was shown? | Seen, cited and enforced are three different things, and only enforced stops a mistake | Count how often a shown change alters the next action |
| Can agents learn to query the world well? | They get one skill file and a few commands | A practice environment that rewards the right question at the right time |
| When does shared state beat one strong agent? | If one agent can finish the job, use one | Jobs too big or too coupled for one agent, scored by a fixed grader |
| Which merges are clean and still break? | A claim guards one file, not what depends on it | Run the repo's own tests on a trial merge, and count the breaks it catches |
| What should every harness offer? | Hooks differ, and some tools have no way to wake an idle session | Two or more harnesses supporting the same four moments |
| Which parts belong in an open standard? | The [workspace extension](spec/workspace.md) for MCP is a public draft | A second project builds it without our code |

## Roadmap

The order follows one rule: an item moves up when it helps an agent learn something it needs in time. Nothing here has a promised date. An item is done when its test passes, not when its code merges.

**In 2.6.6**

- [`tz query`](operations.md#ask-the-log-anything) answers any question you can write in SQL.
- A working agent hears once when a teammate's finished work names it or a file it holds.
- A new direction wakes an idle Claude Code or Pi session once.
- [Another person's machine](operations.md#someone-elses-machine) can join a fleet with an invite. It writes only as itself, and its claims warn and never block.
- [`tz host`](tz-host.md) keeps a session running in the background and starts its next turn when mail comes. It is experimental.

**Next**

| Item | What changes in tz | Done when |
|---|---|---|
| Tell an agent when something it depends on changes | A `contract/` or `tz done` about a file the agent holds reaches it through the edit hook, once, with no `tz brief` | An agent that never runs `tz brief` learns of the change before it finishes |
| Show what others learned about a file before an agent touches it | `tz claim` and the edit hook share one filter. It passes live `rule/`, `contract/`, `finding/`, `dead-end/` and `learn/` notes whose `--about` covers the path | An agent that claims or edits the file sees each note once a session, with its first sentence whole. An agent on other files sees nothing |
| Link a note to its file | `tz put` fills in `about` when the text names a file in the repo, so `--about` is optional | `tz get --about <path>` finds a note that only named the path in its text |
| Know whether a wake worked | `worker.landed` proves only that the wake command exited 0. The log also records whether a turn followed | Every wake in the log has an outcome: a turn, or none |
| Try a merge before it lands | Run the repo's own tests on a trial merge of the active branches | It names the branch that breaks the tests, and stays quiet when nothing breaks |
| Run the fleet from the [Fleet page](fleet-page.md) | `tz fleet` shows every seat and what waits on you, and sends or wakes from there. Its Missed row uses the same filter as `tz claim` | A person can name the current owner, the evidence and the next decision without reading a transcript |
| Let one agent coordinate | `tz put handback/...` and `proposal/...` also mail the `coordinator` seat while it runs, not only the captains named when the fleet opened | A running coordinator hears of each hand-over at its next edit or tz command, without `--notify` |

**Exploring**

| Goal | How we would know it helps |
|---|---|
| An open standard for a shared workspace | A second project builds the [draft](spec/workspace.md) without our code |
| Hooks that anyone can extend | Someone outside the team builds something on tz that we didn't plan |
| Environments for learning to query | An agent trained there asks better questions on a job it has never seen |
| Work that carries across more tools | A new session can resume a task and preserve valid results with fewer repeated explanations |
| Coordination at higher update rates | A change reaches the relevant decision in time while unrelated agents keep working |
