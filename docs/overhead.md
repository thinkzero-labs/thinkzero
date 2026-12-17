# Overhead

What tz adds to one normal agent session, measured offline.

## Session

`python3.12 tools/overhead.py` runs one scripted Claude Code session on a throwaway fleet. It uses the real CLI and the real hook command. The steps: `tz me`, `tz brief`, 10 edits and 3 reads (each through PreToolUse and PostToolUse), 5 shell calls, a steer from a captain after edit 5, `tz handoff`, `tz done`, `tz leave`.

## Numbers

| Per session | Before | After |
|---|---|---|
| RPCs to the daemon | 75 | 35 |
| RPCs from the hook | 46 | 10 |
| Log records | 44 | 12 |
| Files opened to read | 256 | 202 |
| Files opened to write | 22 | 31 |
| Chars into context | 629 | 541 |
| Chars that carried the steer | 0 | 86 |
| Edits made before the agent saw the steer | 5 | 0 |

Writes rose because the hook now keeps two tiny files: a log marker and a per-seat touch file.

## Changes

- The hook takes no lease on an edit. Edits, reads and shell calls write nothing to the log.
- A seat that holds a claim keeps it live. The daemon renews it on the hook's radar call.
- An exclusive claim still stops a second writer. `tz claim` and exit code 3 are unchanged.
- The hook reads the new part of the log file. If the direction changed or a handoff landed, the next hook call prints one line, once. After that it stays silent.
- If nothing relevant changed, the hook makes no daemon call.
- Other seats see an edit for two minutes, from a touch file: `X edited path 40s ago`.
- `tz brief` no longer ends with "nothing new" under a printed direction.

## Leases

Set `TZ_HOOK_LEASES=1` in the hook's environment. The hook then takes a 120 second lease on every edit, as before. `tz hook --block` is unchanged.

## Not measured

- No real model. Context cost is the hook text only.
- No run with several seats. The log gate saves less when many seats write all the time.
- Drift warnings need leases, so they appear only with `TZ_HOOK_LEASES=1`.
- The `call` receipt written for every RPC is in core. It is the read cursor, so it was not cut.
