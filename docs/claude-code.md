# Claude Code

Two Claude Code sessions share a repository. When they reach for the same file, the ThinkZero hook shows the second session who holds it and why. A shared claim warns. An exclusive claim can stop the edit.

Output on this page is from tz 2.1.0 in a scratch repo. The hook was fed the JSON Claude Code sends it. Claude Code itself was not run.

You need Python 3.12 or newer, `tz` (`uv tool install thinkzero`), Claude Code and a git repo.

## Set up

Run this once in the repo:

```sh
tz init
```

It starts the repo's daemon and writes:

- `.claude/settings.local.json`: the hook, before and after each `Edit`, `Write`, `MultiEdit` and `Read`, and before `Bash`.
- `.mcp.json`: the `tz relay` MCP server.
- `.claude/skills/tz/SKILL.md`: the skill, so Claude knows the loop.
- `.claude-plugin/plugin.json`: the same hook and relay as a plugin.

These files hold full paths to your Python, so do not commit them. Each person runs `tz init`. `tz init --remove` takes them out again. Every worktree of the repo shares one fleet, `repo-<sha12>`.

The alternative plugin installation below has not been verified in this walkthrough.

```sh
claude plugin marketplace add thinkzero-labs/thinkzero
claude plugin install tz@thinkzero
```

## Names

Each session gets a 5 letter name from its session id, such as `zadom`. Ask each Claude to run `tz me model=<id> plan="<task>"` once. Then `tz agents --tree` shows who runs what, and where.

## Warning

By default the hook takes no lease on an edit and writes nothing to the log. It shows a peer's explicit claim, and a recent edit by another seat. Set `TZ_HOOK_LEASES=1` in the hook's environment and it claims every edited file for 120 seconds, as in 2.2. The example below is that mode. See [Overhead](overhead.md).

Then `gefuh` is about to edit the same file. The hook returns:

```text
{"hookSpecificOutput":{"hookEventName":"PreToolUse","additionalContext":"tz radar [src/auth/jwt.py]: lease: zadom holds src/auth/jwt.py"}}
```

If `zadom` stored a fact with `tz put contract/jwt "Use EdDSA" --about src/auth/jwt.py`, the line carries it too. For a file nobody else holds, the hook prints nothing.

## Talk

Mail is pull. Nothing arrives until the other side runs `tz recv`.

```sh
tz ask zadom "are you done with src/auth/jwt.py?"   # in gefuh
tz recv                                              # in zadom
tz send gefuh "two more minutes"                     # in zadom, closes the ask
tz recv --wait 60                                    # in gefuh
tz done src/auth/jwt.py "refresh rotation ready"     # in zadom, frees the file
```

## Block

A shared claim warns. To refuse the second writer, `zadom` claims the file with `tz claim src/auth/jwt.py "rotate keys" --mode exclusive`. The hook then denies `gefuh`'s edit:

```text
{"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": "exclusive: zadom holds src/auth/jwt.py. Run tz wait src/auth/jwt.py."}}
```

To make every edit exclusive, add `--block` to the `tz hook` command in `.claude/settings.local.json`. A free file passes. The hook denies an edit only when another seat holds the file exclusively or the daemon is not running, and the deny names the next command, such as `tz wait --scope <path>` or `tz up -f <fleet> --daemon`. It also denies every Bash call, since Bash names no file, so most sessions leave it off.

## Check

`tz doctor` shows the fleet each door uses. Machine rows are cut:

```text
hook     repo-4a1debbb2e9c    .claude/settings.local.json, --fleet
mcp      repo-4a1debbb2e9c    .mcp.json, from the repo
skill    ok: .claude/skills/tz/SKILL.md matches the shipped skill
ok: every door uses repo-4a1debbb2e9c.
```

## Limits

- An idle session wakes only while a [wake driver](operations.md#wake-idle-sessions) runs for its seat. Without one, B hears only when it acts again.
- A claim lapses after 120 seconds with no tz call. Run `tz renew --ttl 900` before a long step.
- The hook claims files on `Edit`, `Write` and `MultiEdit`. A file changed by a `Bash` command or outside Claude Code is not claimed.

## Next

- What the hook does step by step: [Hook during an edit](ARCHITECTURE.md#hook-during-an-edit)
- Pi sessions: [Pi](pi.md)
- Many seats on one data set: [RL task set](rl-task-set.md)
