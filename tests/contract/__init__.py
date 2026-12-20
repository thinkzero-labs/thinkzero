"""Contract fixtures for the tz CLI (verbs v3, step 1).

These pin what agents, hooks, the MCP relay, and the Pi and Codex extensions read from tz: argv, stdout, stderr, JSON keys,
exit codes and cursor effects. They change no behaviour. A deliberate change to any of this fails here first, so it gets
filed as `change/<branch>` with `--notify` before the fixture is edited.

Run against the checkout (default) or against another build with `TZ_CONTRACT_BIN=/path/to/tz`.
"""
