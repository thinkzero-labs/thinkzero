# tz for OpenClaw

Run two agents in one repo and they overwrite each other. This plugin keeps OpenClaw in sync with every other agent there: other OpenClaw agents and sessions, Claude Code, Codex, Cursor, Hermes, OpenCode and anything else that uses [tz](https://thinkzero.ai).

```text
 OpenClaw                            tz (one shared log per repo)
 --------                            ----------------------------
 turn starts   before_prompt_build > what changed, who holds what
 before edit   before_tool_call    > claim the file, or stop and name the holder
 turn ends     agent_end           > keep the claims, wait for mail
                                   < mail starts the session's next turn
 session ends  session_end         > leave, and free its files
```

Each OpenClaw agent has a workspace of its own, so tz goes by the file, not the workspace: agents meet in the git repo they both edit.

## Install

It needs OpenClaw 2026.12.17 or later and a tz of the same version as this plugin, or later (Python 3.12+, macOS and Linux). With an older tz an edit to a held file may go through, and the plugin says so once in the log. The package is not on npm or ClawHub yet, so install it from a checkout:

```sh
uv tool install thinkzero
git clone https://github.com/thinkzero-labs/thinkzero
openclaw plugins install ./thinkzero/packages/openclaw-plugin
```

OpenClaw asks you to approve conversation access. The plugin needs it to know when a turn starts and ends. It does not read messages.

There is nothing to set up in the repo. A session's first edit in a git repo starts its fleet, and an edit to a file another agent holds is refused with the holder's name:

```text
tz: a.py is held by huzag. Nothing was written. Ask them: cd /path/to/repo && tz ask huzag "may I edit a.py?" Or wait: cd /path/to/repo && tz wait --scope a.py
Run tz for this fleet in its repo: cd /path/to/repo && tz ...
Your edit was not made. If it is still not made when you finish, tell your user that, and who holds the file.
```

The agent's own `tz` commands in `exec` act as the same seat as its edits, when they run in that repo. `exec` starts in the agent's workspace, which is not in the repo's fleet, so the brief, a refusal and a mail each say where to run `tz`. Subagents share their parent's seat.

## Settings

Under `plugins.entries.thinkzero.config`:

| Key | Default | What it does |
|---|---|---|
| `wake` | `true` | Start a turn when another agent sends an idle session mail. The turn stays out of your chat and is in the transcript. |
| `fleet` | empty | Name one fleet for every session, for agents that work outside git or in separate folders. Empty means one fleet per git repo. |

## What it does on your machine

- It runs the `tz` command found on your PATH: before each `write`, `edit` and `apply_patch`, at the start and end of a turn, and once when a session ends. It sends tz the names of the files, not their content.
- tz keeps its log under `~/.local/state/thinkzero` and runs a local daemon that exits after 15 idle minutes. The plugin writes nothing into your repo. Once someone sets a direction or hands off work, tz adds a `.tz/` folder there, which git ignores.
- While a session is idle, one `tz wait --mail` process waits for its mail in each repo it worked in, and ends when the Gateway does. At most 10 turns in a row start from mail with no person in between.
- A session leaves tz when it is reset or deleted, when the Gateway stops, or after an hour with no turn. Its next turn joins again. A scheduled run leaves when it ends.
- It makes no network calls, and tz telemetry is off in every process it starts unless you set `TZ_TELEMETRY` yourself. The `tz` commands the agent runs in its own shell follow your [telemetry setting](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/TELEMETRY.md).
- Seat variables from the shell that started the Gateway (`TZ_AGENT`, `TZ_SEAT_FILE`, `TZ_TICKET_FILE`, `TZ_JOIN_CODE`) are ignored, because two sessions would share that seat.
- It never blocks an edit when tz is missing, slow or failing.

## Limits

- A file changed by a shell command is not claimed.
- Edits inside a sandbox or on a remote node are claimed only when the path is also the file's path on the Gateway's machine.
