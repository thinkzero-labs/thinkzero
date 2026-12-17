# Overhead

What tz adds to one agent session, measured offline.

## Session

`python3.12 tools/overhead.py` runs one scripted Claude Code session on a throwaway fleet, through the real CLI and the real hook command. It has 10 edits, 3 reads, 5 shell calls, a steer after edit 5, a handoff and a close. It is a best case: one seat, ten different files, no `tz claim`.

## Numbers

| Per session | Before | After |
|---|---|---|
| RPCs to the daemon | 75 | 38 |
| RPCs from the hook | 46 | 13 |
| Log records | 44 | 12 |
| Files opened to read | 282 | 270 |
| Files opened to write | 30 | 49 |
| Chars into context | 629 | 543 |
| Chars that carried the steer | 0 | 88 |
| Edits made before the agent saw the steer | 5 | 0 |

## Passive mode

This is the default. The hook takes no lease on an edit and writes no log record.

- A write always asks the daemon who holds the file. An exclusive claim by another seat denies it.
- If the daemon gives no usable answer (down, slow, or older than this tz), the hook reads the lease log. It never takes a lease in passive mode.
- With no daemon and no readable lease log there is no exclusive check, and the edit goes through.
- The daemon renews a seat's claims on the hook's call, in an isolated fleet too. With no daemon the hook renews them itself, a quarter of the claim's life apart, and only for a seat that may hold one. That renewal reads the whole log, about a second at 20 MB, and writes down any lapsed claim it finds.
- A read asks once per path. Reads, shell calls and PostToolUse otherwise ask only if the log has news for the seat.
- A patch gets one second in total.
- A new direction or a handoff is printed once, in quotes. A handoff is marked untrusted.
- A touch file shows another seat's edit for two minutes, and old ones are pruned. Any local process can write one.
- Drift warnings need `TZ_HOOK_LEASES=1`.
- `tz brief` ends with "Nothing else is new" under a printed direction.

## Leases

Set `TZ_HOOK_LEASES=1` in the hook's environment. The hook takes a 120 second lease on every edit, as before. `--block` is unchanged.

## Not measured

- No real model.
- No run with several seats.
- The `call` receipt written for every RPC is in core. It is the read cursor, so it stays.
