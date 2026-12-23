# Hosted sessions (experimental)

`tz host` keeps an agent's session on this machine, starts its next turn when mail comes, and lets you open that same session at any time. The agent keeps what it learned from its earlier tasks. Commands and output may still change. It runs on macOS and Linux. We tested it on macOS with Claude Code 2.1.355. With Codex we have only tried an earlier version of it in a real session.

## Try it

In a repository that `tz init` set up, start a session as the seat `helper`:

```sh
tz host start helper --harness claude "Wait for mail. Reply only: ready."
```

Then leave this running in a terminal:

```sh
tz host run
```

In another terminal, ask it something, see how it is doing, and open it:

```sh
tz ask helper "What is 2 + 2?"
tz host
tz host open helper
```

Ctrl-Z leaves a Claude Code session, and it keeps running. `tz host stop helper` ends the wakes and keeps the conversation.

Use `--harness codex` for a Codex session. Start Claude Code sessions in a folder you have already trusted in Claude Code. Trusting its parent folder is not enough.

## When a seat is woken

| The session is | Unread mail does this |
|---|---|
| Idle or closed | Starts its next turn |
| Working | Waits for the turn to end |
| Waiting for a person | Waits. tz never answers a permission prompt |
| Unknown | Waits, and `tz host` says so |

tz never types into a terminal, and never stops a session to wake it.

A broadcast, a notice about a record and a new direction do not wake a closed session or a Codex session. The seat sees them in its next turn.

One message starts one turn. An open Claude Code session is woken by tz's Stop hook, which `tz init` writes, at most 8 times in 10 minutes. `tz host run` wakes a closed one, and every Codex session.

Each wake is a paid turn, so there are limits:

- **Per seat:** 50 wakes in any 24 hours. `tz host run --cap N` changes it. Turns started by the Stop hook are not counted.
- **Mail that stays unread:** tried at once, after 20 seconds and after an hour. Then the seat waits for a person, even if newer mail comes. This is a known issue: one message that the agent acts on but never opens can hold back a later question. Once the seat reads its mail, it is woken again.
- **Wakes that fail:** tried again after 15 seconds, then twice as long each time, up to 6 hours. A broken seat costs 14 tries on its first day and 4 a day after that. `tz host open`, or a new `tz host run`, brings the next try forward to about 20 seconds.

**Do not start `tz host run` from a login job, a service manager or a script that repeats it.** Each start clears the waits after failed wakes. A job that keeps starting it lets a broken seat try up to the cap of 50 a day.

## When something goes wrong

- `tz host` shows each seat's state, its unread mail and a note on what needs a person.
- An ask that a wake showed and the seat answered counts as read, whether it answered with a command or a tz tool. A message that is not an ask counts as read once the seat reads its mail.
- While `tz host run` is up, a seat counts as reachable with its session closed too: `tz ask` does not warn, and `tz alive` says not to take its work over.
- A seat that needs a person for a minute is told once, in a tz message to the seat that started it. `--tell SEAT` picks another one. On macOS a notification shows it too. Linux has none yet, so read the terminal or `tz host`.
- After 15 minutes of that, tz counts the seat as one that mail does not reach: `tz ask` warns about it, and tz may close it and give its open asks back, as for any quiet seat. One good look makes it count again, and its next tz call opens it if it was closed.
- `tz host run` starts its loop again after a crash. After six crashes within an hour it stops and says so.
- One `tz host run` works on a fleet at a time. A second one says so and exits.
- Ctrl-C finishes the wake it is in, 90 seconds at most. A second Ctrl-C ends it at once. The sessions stay as they are.
- While `tz host run` is not running, only open Claude Code sessions hear mail.

Codex may ask you to trust tz's hooks the first time you open a hosted seat in a repository that `tz init` set up. That is your choice. The seat is woken either way.

The Claude app lists hosted sessions too. One in a folder it does not trust shows there as untitled.

## For programs

`tz host --json` prints a list with one object for each seat:

| Field | Value |
|---|---|
| `seat`, `harness`, `session`, `cwd` | Which session this is. `harness` is `claude` or `codex` |
| `state` | `idle`, `working`, `prompt` (waits for a person), `closed` or `unknown` |
| `open` | `true` or `false`, or `null` when the state is `unknown`. Do not show `unknown` as closed |
| `mail` | How many unread messages would wake it |
| `note` | Why a wake is held and what a person can do, or empty |
| `attach` | The command that opens it, from any folder |

Exit codes are `0` for done and `2` for refused or failed. `tz host run` exits `1` when it stops after repeated crashes.
