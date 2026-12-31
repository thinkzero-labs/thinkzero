# thinkzero

This repository is `tz`, a CLI that keeps coding agents in sync. Agents in Claude Code, Codex, Cursor, Pi or any shell share one append-only log, the world log. Python 3.12+, standard library only, no runtime dependencies. Users install it with `uv tool install thinkzero`.

The daemon (`src/tz/daemon/`) owns the log file and its socket. `src/tz/core/` holds the log logic as plain functions. `docs/operations.md` shows the verbs in use (`tz help --all` lists every one), and `packages/pi-extension/` is the Pi extension.

## Test

Run from the repository root. Tests start real daemons, so give them a scratch home. That keeps them off any fleet you run yourself. `tz scratch` makes one in a new folder under `/tmp` (macOS caps a socket path at 104 bytes, and its default temp folder is long enough to fail two tests) and runs the command after `--` with its own `HOME`, `TMPDIR` and `TZ_HOME`.

```sh
PYTHONPATH=src python3 -m tz scratch -- python3 tools/run_tests.py
PYTHONPATH=src python3 -W error -m tz.gym.replay
```

The runner uses every CPU, `-j 4` uses four, and the suite takes about 5 minutes. Some tests also need Node 22. Name a folder, file, class or test to run only that: `python3 tools/run_tests.py tests.core.test_core`. A test must pass beside others and on any computer: no fixed port, process name or path, and no guess about the computer's name, temp folder or locale.

Before a release change, also run `uv build --wheel --sdist --out-dir dist .` and `bash tools/gate_smoke.sh`. CI runs all of this on every pull request, on Linux and macOS with Python 3.12 to 3.14, plus an awkward Linux setup (see CONTRIBUTING.md).

## Rules

- `src/tz/core/` imports only the standard library, opens no sockets, starts no processes, and stays at or under 2,000 non-blank lines. Core has to run inside any agent sandbox and stay small enough to audit. `tests/core/test_wall.py` fails the build otherwise.
- Keep `dependencies = []` in `pyproject.toml`. A coordination tool installed into every agent's shell should not pull a supply chain with it. Open an issue before proposing one.
- Treat everything an agent sees from tz as an API: verbs, flags, exit codes, printed output, hooks, the skill and MCP tools. Other agents parse it. When you change one, update `docs/operations.md` and the skill in the same change, and say so in the PR body. Exit codes stay `0` ok, `1` nothing found or a refused task call, `2` refused or failed, `3` overlap or stale.
- Keep `src/tz/SKILL.md` identical to `skills/tz/SKILL.md`. A doc test checks this.
- Tests use real daemons and real files, with no mocks of the socket or the log, no network and no API keys. Mocked coordination tests pass while real fleets break.
- Warnings are errors (`-W error`). A warning in an agent's shell is noise that costs it context.
- Telemetry never records arguments, paths, or seat, fleet or repo names. That promise is in `docs/TELEMETRY.md`.
- `AGENTS.md` and `CLAUDE.md` never ship in the package. The CI sdist check rejects them.
- Read [CONTRIBUTING.md](CONTRIBUTING.md) before proposing a change. The burden of proof is on the proposer: show the value with a representative experiment.
- Start any command you expect to take over a minute in the background, and keep working on what does not need its result. Run short commands in the foreground.

## Using tz while you work here

If more than one agent works in this checkout, coordinate with an installed `tz`:

```sh
tz init        # once per repository: hooks, MCP server, skill
tz brief       # at the start: direction, your mail, what changed
tz claim src/tz/cli/verbs.py "add --json to tz get"
tz done "tz get --json, tests in tests/face"
```

A claim that exits `3` means another agent holds the file. Ask them with `tz ask <seat> "..."` before you edit it. When you change agent-visible output, also record it for the fleet with `tz put change/<branch> "what changed" --notify <seats>`, since those agents parse it.

With one git worktree per agent, run `tz wt sync` before you open a PR, so the branch sits on the latest main. After it merges, `tz wt retire <folder>` removes the worktree.

To try your changes, run `PYTHONPATH=src python3 -m tz scratch -- python3 -m tz ...`. Do not restart or kill a daemon you did not start, because other agents depend on it.

## Safety

- Never read or print `.env` files, tokens or keys. `.claude/settings.json` denies those reads for Claude Code.
- Ask a maintainer before `git push`, `gh release`, `uv publish` or editing `.github/workflows/`. A PyPI release is permanent and goes to every user.
