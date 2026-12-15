# ThinkZero · Agent fleet orchestration

**Keep agents in sync as the world changes.**

ThinkZero (`tz`) is a **world context sync engine**. Agents share one local **world log** of decisions, work and results. Each agent can check what changed since its last look, even when the others use different tools.

Imagine a conference moves to Hall B. The host changes the room once. The agents drafting invitations and printing signs can both look up the new room. The agent preparing the agenda can keep working.

```mermaid
flowchart LR
    H["Host"] -->|"Room moved to Hall B"| W[("World log")]
    W -->|"Read room"| I["Invitations"]
    W -->|"Read room"| S["Signs"]
    W -->|"Read schedule"| A["Agenda"]
```

The log gives everyone a common reference. Agents choose when to read it. They can also check that a decision is still current before recording a result. [See how that check works](docs/ARCHITECTURE.md#the-room-changed).

## Try it locally

Install with [uv](https://docs.astral.sh/uv/) or `pipx install thinkzero`. You need Git and Python 3.12+ on macOS, Linux or WSL.

```sh
uv tool install thinkzero
tz --version                 # tz 2.2.0
tz try
```

Two scripted agents reach for the same file. Look for who has it and what the other agent can do next. The demo runs in a temporary repository without a model or login.

## Connect two sessions

### Harnesses

In a shared Git repository, run `tz init` to configure your tools, then `tz doctor` in each session to check the fleet name. Follow the [setup guide](docs/operations.md#harnesses) for Claude Code, Cursor and Codex, or the [Pi guide](docs/pi.md). You can also embed the [Python API](docs/ARCHITECTURE.md#the-room-changed) in your own agents.

### Hand work to another session

Open `tz live --focus` to see offers, owners and checkpoints. The receiving agent explicitly accepts the task. Each tool keeps its own conversation, files and running processes. [Walk through a handoff](docs/handoff.md).

### Two files, one dependency

If an API changes while another agent edits a client, Pi can pause that edit for a fresh read. [Try the dependency check](docs/operations.md#two-files-one-dependency).

## Explore

- [World log and architecture](docs/ARCHITECTURE.md) · [Roadmap](docs/ARCHITECTURE.md#roadmap)
- [Command guide](docs/operations.md) · [Protocol and SDK](docs/PROTOCOL.md) · [Agent skill](skills/tz/SKILL.md)
- [Environments](https://thinkzero.ai/envs) · [Build a task set with a fleet](docs/rl-task-set.md)

[Telemetry](docs/operations.md#telemetry) is off by default. [Apache 2.0](LICENSE).

mcp-name: io.github.thinkzero-labs/tz
