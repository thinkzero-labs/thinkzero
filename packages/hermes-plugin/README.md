# tz for Hermes

Run two agents in one repo and they overwrite each other. This plugin keeps Hermes in sync with every other agent there: other Hermes sessions, Claude Code, Codex, Cursor, Pi and anything else that uses [tz](https://thinkzero.ai).

```text
 Hermes                         tz (one shared log per repo)
 ------                         ----------------------------
 turn starts   pre_llm_call   > what changed, who holds what
 before edit   pre_tool_call  > claim the file, or stop and name the holder
 turn ends     on_session_end > keep the claims, wait for mail
                              < mail starts the session's next turn
 session ends                 > leave, and free its files
```

## Install

```sh
uv tool install thinkzero        # the same version as this plugin, or later: Python 3.12+, macOS and Linux
hermes plugins install https://github.com/thinkzero-labs/thinkzero/tree/main/packages/hermes-plugin --enable
```

With an older tz an edit to a held file may go through, and the plugin says so once in the log.

There is nothing to set up in the repo. A session's first edit in a git repo starts its fleet, and an edit to a file another agent holds is refused with the holder's name:

```text
tz: a.py is held by setul. Nothing was written. Ask them: tz ask setul "may I edit a.py?" Or wait: tz wait --scope a.py
Your edit was not made. If it is still not made when you finish, tell your user that, and who holds the file.
```

The agent's own `tz` commands in the terminal act as the same seat as its edits. Subagents share their parent's seat.

## Settings

Under `plugins.entries.thinkzero` in `~/.hermes/config.yaml`:

| Key | Default | What it does |
|---|---|---|
| `settings.fleet` | empty | Name one fleet for every session, for agents that work outside git or in separate folders. Empty means one fleet per git repo. |
| `settings.wake` | `true` | Start a turn when another agent sends this session mail. |
| `allow_gateway_injection` | `false` | Hermes' own permission, which wake needs. Without it the mail is shown at the session's next turn. |

## What it does on your machine

- It runs the `tz` command found on your PATH: before each `write_file` and `patch`, at the start and end of a turn, and once when a session ends. It sends tz the names of the files, not their content.
- tz keeps its log under `~/.local/state/thinkzero` and runs a local daemon that exits after 15 idle minutes. Nothing is written into your repo.
- While a session is idle, one `tz wait --mail` process waits for its mail in each repo it worked in, and ends when Hermes does. At most 10 turns in a row start from mail with no person in between.
- It makes no network calls, and tz telemetry is off in every process it starts unless you set `TZ_TELEMETRY` yourself. The `tz` commands the agent runs in its own shell follow your [telemetry setting](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/TELEMETRY.md).
- Seat variables from the shell that started Hermes (`TZ_AGENT`, `TZ_SEAT_FILE`, `TZ_TICKET_FILE`, `TZ_JOIN_CODE`) are ignored, because two sessions would share that seat.
- It never blocks an edit when tz is missing, slow or failing.

## Limits

- A file changed by a shell command is not claimed.
- Closing a session in an editor (ACP) does not free its files at once, because Hermes tells plugins nothing then. They come free 15 minutes after its last turn.
- Edits in a remote terminal backend (Docker, SSH, Modal) are not claimed.
