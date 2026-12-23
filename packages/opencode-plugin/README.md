# tz for OpenCode

Run two agents in one repo and they overwrite each other. This plugin keeps OpenCode in sync with every other agent there: other OpenCode sessions, Claude Code, Codex, Cursor, Hermes, Pi and anything else that uses [tz](https://thinkzero.ai).

```text
 OpenCode                          tz (one shared log per repo)
 --------                          ----------------------------
 turn starts   experimental.step > what changed, who holds what
 before edit   execute.before    > claim the file, or stop and name the holder
 turn ends     experimental.idle > keep the claims, wait for mail
                                 < mail starts the session's next turn
 session ends                    > leave, and free its files
```

## Install

It needs OpenCode 2 and a tz of the same version as this plugin, or later (Python 3.12+, macOS and Linux). With an older tz an edit to a held file may go through, and the plugin says so once in the log. The package is not on npm yet, so install it from a checkout:

```sh
uv tool install thinkzero
git clone https://github.com/thinkzero-labs/thinkzero
```

Then name the folder in `opencode.json`:

```json
{ "plugins": ["/path/to/thinkzero/packages/opencode-plugin"] }
```

There is nothing to set up in the repo. A session's first edit in a git repo starts its fleet, and an edit to a file another agent holds is refused with the holder's name:

```text
tz: a.py is held by luzun. Nothing was written. Ask them: tz ask luzun "may I edit a.py?" Or wait: tz wait --scope a.py
Your edit was not made. If it is still not made when you finish, tell your user that, and who holds the file.
```

The agent's own `tz` commands in the shell act as the same seat as its edits. A subagent's edits count as its parent's, and its `tz` commands have a seat of their own.

## Settings

```jsonc
{
  "plugins": [{ "package": "/path/to/thinkzero/packages/opencode-plugin", "options": { "wake": true, "fleet": "" } }],
}
```

| Option | Default | What it does |
|---|---|---|
| `wake` | `true` | Start a turn when another agent sends an idle session mail. |
| `fleet` | empty | Name one fleet for every session, for agents that work outside git or in separate folders. Empty means one fleet per git repo. |

## What it does on your machine

- It runs the `tz` command found on your PATH: before each `write`, `edit`, `multiedit`, `patch` and `apply_patch`, at the start and end of a turn, and once when a session ends. It sends tz the names of the files, not their content.
- tz keeps its log under `~/.local/state/thinkzero` and runs a local daemon that exits after 15 idle minutes. The plugin writes nothing into your repo. Once someone sets a direction or hands off work, tz adds a `.tz/` folder there, which git ignores.
- While a session is idle, one `tz wait --mail` process waits for its mail in each repo it worked in, and ends when OpenCode's server does. At most 10 turns in a row start from mail with no person in between.
- A session leaves tz when it is archived or deleted, when OpenCode's server stops, or after an hour with no turn. Its next turn joins again.
- It makes no network calls, and tz telemetry is off in every process it starts unless you set `TZ_TELEMETRY` yourself. The `tz` commands the agent runs in its own shell follow your [telemetry setting](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/TELEMETRY.md).
- Seat variables from the shell that started OpenCode (`TZ_AGENT`, `TZ_SEAT_FILE`, `TZ_TICKET_FILE`, `TZ_JOIN_CODE`) are ignored, because two sessions would share that seat.
- It never blocks an edit when tz is missing, slow or failing.

## Limits

- A file changed by a shell command is not claimed.
- Two of the hooks it uses, `experimental.step` and `experimental.idle`, are ones OpenCode may still change.
