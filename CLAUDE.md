@AGENTS.md

## Claude Code

- `.claude/settings.json` blocks reads of secret files and asks before push, merge, release, publish, deploy or a workflow edit. Keep personal settings in `.claude/settings.local.json`. `tz init` writes its hooks there too.
- Run the full suite with `run_in_background`. It takes about 5 minutes.
- Under the Claude Code sandbox, `tz` in Bash may fail to reach the daemon socket. The tz hooks and the tz MCP server run outside the sandbox and keep working.
