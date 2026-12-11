# Pi

Two Pi sessions in one repo cannot see each other. The second write wins and nobody is told. The tz extension tells a session who else is on a file before it edits.

The tz side and the installer on this page were run on tz 2.1.0 in a scratch repo. Pi was not run in a live session. The tool results below come from a node script that fires Pi's events at the installed extension.

## Need

- Python 3.12 or newer, and `tz` (`uv tool install thinkzero`).
- Node, to run the installer.
- Pi, with a login you set up. tz never reads it.
- A clone of this repo. `@thinkzero/pi` is not on npm yet, so install from the clone.

No Pi yet? `tz try` shows a collision between two agents in a throwaway repo.

## Install

From the clone:

```sh
node packages/pi-extension/bin/install.js
```

It writes one file, `~/.pi/agent/extensions/tz.js`. Add `--dir <folder>` to write somewhere else. Output from a run with `--dir /tmp/guides/pi-agent`:

```text
Installed Thinkzero Pi extension -> /tmp/guides/pi-agent/extensions/tz.js (fleet=this repo's)
Pi now claims each file it edits. A file another agent holds shows up in the tool result, or blocks the edit if the hold is exclusive.

Run Pi with Thinkzero enabled:
  pi -e builtin:mcp -e /tmp/guides/pi-agent/extensions/tz.js
```

Start Pi in two terminals in your repo with the command it prints.

## Events

| Pi event | tz call | Result |
|---|---|---|
| start | registers `tz relay` (MCP) | Pi can call tz tools |
| `before_agent_start` | `tz brief`, `tz peek` | What changed since the last look. Nothing new adds nothing |
| `read`, first read of a file | `tz claim --mode advisory --ttl 60 read:<path>` | The read runs at once. If another agent is on the file, the read result says who |
| `edit` or `write` | `tz claim <path> "<intent>"` | Free: the edit runs. Shared: the edit runs and the result says who holds the file. Exclusive: the edit is blocked |
| any other tool | `tz renew` | Keeps claims alive between edits |
| `session_shutdown` | `tz done` | Files are freed |

The intent other agents see is the first line of your prompt. A session is the seat `pi-<pid>` unless `TZ_AGENT` is set.

## Output

Amy edits `a.txt`. Bob reads it. One line is added to his read result:

```text
tz: amy is editing a.txt (rewrite the greeting), 0s ago.
```

Bob edits it anyway. The edit runs and this is added to its result:

```text
tz conflict on a.txt. This edit was applied. Read this before the next edit:
overlap: amy is editing a.txt (pi: rewrite the greeting), active 1s ago. Wait: tz wait a.txt  Ask: tz ask amy 'are you done with a.txt?'
not exclusive: amy holds a.txt, which meets your claim. It is shared (agent=bob lease=cae3bfe8f2951fa2 ttl=120s). Do not edit those until they are done or say yes
```

Amy's next run starts with:

```text
overlap bob also holds a.txt
overlap bob also holds read:a.txt
```

## Exclusive

By default a claim is shared. It warns and does not stop the edit. To make one Pi's claims block other agents, run the installer with `--mode exclusive`. Xena's Pi was installed that way and wrote `b.txt` first. Bob's write of it is blocked:

```text
tz blocked this write of b.txt. Nothing was written.
tz claim: exclusive conflict: b.txt held by xena. Try: tz wait --scope b.txt
```

## Watch

Run `tz live` in a third terminal. It shows each seat, what it holds, open asks and the log. `tz doctor` shows which fleet each door uses.

## Limits

- Each tz call before an edit or a run gets 300 ms. If tz is slow or missing, the edit runs unclaimed. The first claim in a repo starts the daemon and can miss that.
- Only `read`, `edit` and `write` are seen. A file changed by a `bash` command is not claimed.
- A claim lapses after 120 seconds with no tz call. The next edit claims it again.
- A warning does not stop an edit. Use `--mode exclusive` when it must.

## Next

- Options and every limit: [extension README](../packages/pi-extension/README.md)
- Two Claude Code sessions: [Claude Code](claude-code.md)
- Many seats on one data set: [RL task set](rl-task-set.md)
- Why tz is silent when files are apart: [Design choices](ARCHITECTURE.md#design-choices)
