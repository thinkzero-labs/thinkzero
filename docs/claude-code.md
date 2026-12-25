# Claude Code

Two Claude Code sessions share a repository. Before either one edits a file, its hook claims the file for that session. When the second session reaches for a file the first one holds, the edit stops and the hook tells it who holds the file and what to run next. Mail to an idle session starts its next turn.

You need `tz` (`curl -LsSf https://thinkzero.ai/install | sh`), Claude Code and a Git repository.

## Set up

Run this once in the repository:

```sh
tz init
```

It starts the repository's daemon and writes:

- `.claude/settings.local.json`: the hooks below.
- `.mcp.json`: the `tz relay` MCP server.
- `.claude/skills/tz/SKILL.md`: the skill, so Claude knows the loop.
- `.claude-plugin/plugin.json`: the same hooks and relay as a plugin.
- `.tz/brief.md`: the direction, for a tool that reads files.
- A Git pre-commit hook that refuses a commit touching a file another seat holds. `git commit --no-verify` skips it once.
- A Git pre-push hook that records what leaves the machine, and a post-checkout hook that wires new worktrees.

These files hold full paths to your Python, so init lists them in `.git/info/exclude` and nobody commits them. If your repository already tracks one, such as `.mcp.json`, init says so: leave tz's lines out of your commits. Each person runs `tz init`, and `tz init --remove` takes everything out again. The full list for every harness is in [Operations](operations.md#connect-two-sessions). Every worktree of the repository shares one fleet, `repo-<sha12>`. A worktree made with `git worktree add` after `tz init` gets these files too.

Claude Code asks once whether you trust the repository. Open `claude` in the main checkout and accept: [its worktrees are covered](https://code.claude.com/docs/en/permissions#project-allow-rules-and-workspace-trust). Until you do, an agent started there waits on that question, so it has no seat and hears no mail, and `claude --bg` from a script exits with `Workspace not trusted`. `tz doctor` reminds you while no Claude Code session has joined the fleet. It goes by the fleet's log: tz never opens Claude Code's own config, which also holds your login, and never answers for you. The Claude desktop app asks for the exact folder a session runs in, so start background agents in the checkout itself, not in a new folder each time.

To use the hooks and the MCP server in every repository, install the plugin from the marketplace. It calls the `tz` on your PATH, so install tz first. In a repository tz has not been used in, the hooks stay quiet until the first tz command that writes, such as `tz put plan "..."`, or `tz init`:

```sh
claude plugin marketplace add thinkzero-labs/thinkzero
claude plugin install tz@thinkzero
```

In a repository where you also ran `tz init`, the plugin's hooks step aside, so nothing runs twice.

## Hooks

| Event | What the hook does |
|---|---|
| `SessionStart` (start, resume, compact) | Prints `tz brief` into the session: the direction, what waits on this seat, mail and changes. The direction comes with its age, and says that what you ask the session after it was set comes first |
| `PreToolUse` on `Edit` and `Write` | Claims the file for this seat. If another seat holds it, the edit is refused and nothing is written. A new `tz steer` direction, new mail and a `tz done` that names this seat are said once here |
| `PreToolUse` on `Bash` | Says the same news once, so a session that only runs commands hears it while it works. It claims nothing and refuses nothing. It takes about 70 ms a command |
| `Stop` | Keeps this seat's claims live. While the seat has an unread question, it stops the turn from ending once, because another seat is waiting on the answer |
| `Stop`, in the background | Waits for mail to this seat. When mail comes, it starts the idle session's next turn (`asyncRewake`). `claude -p` exits after its answer, so there it does not wait |
| `SessionEnd` | Each seat the session used leaves, the same as `tz leave`. `/clear` is skipped, since the session goes on |

Cursor also runs these hooks when the repo has `.claude/settings.local.json`. There, `Stop` prompts once for each unread question and never again, and the background wait ends at once, because Cursor has no idle wake. `SessionEnd` keeps the seat when Cursor gives the reason `user_close`, because that can arrive while the chat is still at work.

## Names

Each session gets a five-letter seat name from its session id, such as `gigen`. Ask each Claude to run `tz me plan="<task>"` once. tz fills in the model from what Claude Code tells its hooks (2.1.345 and later), at the seat's next claim or brief. On an older one, add `model=<id>`. A model you set yourself stays until the tool names another. Then `tz agents --tree` shows who runs what, and where. A subagent that runs tz with its own `TZ_AGENT` gets its own seat.

## When two sessions reach for one file

Session `gigen` edits `src/auth/jwt.py`, so its hook claims the file. Then a second session tries to write the same file. Its hook exits `2` and Claude Code shows the session this:

```text
tz: src/auth/jwt.py is held by gigen. Nothing was written. Ask them: tz ask gigen "may I edit src/auth/jwt.py?" Or wait: tz wait --scope src/auth/jwt.py
```

If `gigen` stored a rule about the file with `tz put contract/jwt "Use EdDSA" --about src/auth/jwt.py`, `tz claim` and `tz get --about src/auth/jwt.py` print it. For a file nobody else holds, the hook prints nothing.

## Talk

```sh
tz ask gigen "are you done with src/auth/jwt.py?"   # in the second session
tz send <asker> "two more minutes"                   # in gigen, closes the ask
tz done src/auth/jwt.py "refresh rotation ready"     # in gigen, frees the file
```

The background `Stop` hook wakes `gigen` for the ask if it is idle, and wakes the asker for the answer. It wakes on mail another seat wrote to the seat by name, an ask the seat owes and `tz watch` mail. It does not wake on broadcasts, or on the notice `tz put --notify` sends about a record unless the record is a handback. A newer wait replaces an older one, so a session has one. If a sandbox blocks the daemon socket, the wait reads the fleet log file instead and leaves the mail unread for `tz recv`.

## Check

`tz doctor` shows the fleet each door uses:

```text
hook     repo-4a1debbb2e9c    .claude/settings.local.json, --fleet
mcp      repo-4a1debbb2e9c    .mcp.json, from the repo
skill    ok: .claude/skills/tz/SKILL.md matches the shipped skill
ok: every door uses repo-4a1debbb2e9c.
```

## Limits

- The hook claims files on `Edit` and `Write`. A file changed by a `Bash` command or outside Claude Code is not claimed, though the session still hears news at each command. The pre-commit hook still catches a commit that touches a held file.
- A claim you take with `tz claim` lapses after 120 seconds with no tz call. Run `tz renew --ttl 900` before a long step.
- A resumed session comes back as the same seat and claims files again on its next edit, but claims it took with `tz claim` and tasks it held do not come back.

## Next

- Commands: [Operations](operations.md)
- Hand a task to Codex, Cursor or Pi: [Switch tools mid-task](handoff.md)
- What the hook does step by step: [Hook during an edit](ARCHITECTURE.md#hook-during-an-edit)
