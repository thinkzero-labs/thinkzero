# Overhead

What tz adds to one agent session, measured offline.

## Session

`python3.12 tools/overhead.py` runs one scripted Claude Code session on a throwaway fleet, through the real CLI and the real hook command. It has 10 edits, 3 reads, 5 shell calls, a steer after edit 5, a handoff and a close. `--leases` runs the old hook.

## Numbers

| Per session | Before | After |
|---|---|---|
| RPCs to the daemon | 75 | 35 |
| RPCs from the hook | 46 | 10 |
| Log records | 44 | 12 |
| Files opened to read | 256 | 202 |
| Files opened to write | 22 | 31 |
| Chars into context | 629 | 543 |
| Chars that carried the steer | 0 | 88 |
| Edits made before the agent saw the steer | 5 | 0 |

## Passive mode

This is the default. The hook takes no lease on an edit and writes no log record.

- A write always asks the daemon who holds the file. An exclusive claim by another seat denies it.
- If the daemon gives no usable answer (down, slow, or older than this tz), the hook falls back to the lease log, as before. That fallback takes a lease.
- With no daemon and no readable lease log there is no exclusive check, and the edit goes through.
- A seat's claims stay live; the daemon renews them on the hook's call.
- Reads, shell calls and PostToolUse ask the daemon only if the log has something new for the seat.
- A new direction or a handoff is printed once, in quotes. A handoff is marked untrusted.
- A touch file shows another seat's edit for two minutes. It is unverified, since any local process can write it.
- Drift warnings need `TZ_HOOK_LEASES=1`.
- `tz brief` now ends with "Nothing else is new" under a printed direction, not "nothing new".

## Leases

Set `TZ_HOOK_LEASES=1` in the hook's environment. The hook takes a 120 second lease on every edit, as before. `--block` is unchanged.

## Not measured

- No real model.
- No run with several seats. A busy log makes the quiet path rarer.
- The `call` receipt written for every RPC is in core. It is the read cursor, so it stays.
