# `@thinkzero/pi`

Keep Pi sessions in the same repository in sync with [tz](https://github.com/thinkzero-labs/thinkzero), a CLI any agent can run. An edit of a file another seat holds is refused, and the agent is told who holds it. With input review enabled, Pi also pauses an edit when a file it depends on has changed.

## Install and check

Install the Thinkzero CLI. Pi 1.9.0 needs Node 22.19 or newer. The extension has no npm dependencies.

```sh
curl -LsSf https://thinkzero.ai/install | sh
pi install npm:@thinkzero/pi
pi list
```

`tz init` in a repo loads the copy of this extension that ships inside tz, with no npm. Install the package to have it in every repo.

For a local installation, use `pi install ./packages/pi-extension` from the [Thinkzero clone](https://github.com/thinkzero-labs/thinkzero) in place of the registry command. Keep that directory in place.

Start `pi` in your repo and type **`/tz`**. It runs `tz --version` and shows your seat, fleet setting, claims and input review without a model call. If the command is missing, check `pi list` and restart Pi. If the CLI is missing, set `TZ_BIN` to its absolute path before starting Pi. Run `tz doctor` from the same directory to check the fleet.

Open a second Pi in the same checkout. Have the first edit a scratch file. Ask the second to edit that file while the first still holds it. The edit is refused and the tool result names the other seat. Run `tz live` in another terminal to watch. The [two-seat guide](https://github.com/thinkzero-labs/thinkzero/blob/main/docs/pi.md) also walks through a field rename and correction.

For a standalone copy, `node bin/install.js --dry-run` previews the destination and `node bin/install.js` writes `extensions/tz.js` in the Pi agent directory. Use `--dir` for a different directory or `--mode exclusive` to request exclusive claims. Choose one install method to avoid duplicate hooks.

## What it does

```
 Pi session                      tz                 what the agent gets
 ----------                      --                 -------------------
 run starts     ──► tz brief ──► news               a message, or nothing
 read a.txt     ──► tz claim ──► nobody else        nothing is added
  (first time)      read:a.txt   someone is on it   the read result says who, and if they read or edit
 edit a.txt     ──► tz claim ──► free               the edit runs
                                 shared             the edit runs, the tool result says who holds it
                                 exclusive hold     the edit is blocked, the reason says who holds it
 other tool     ──► tz renew                        claims stay alive between edits
 session ends   ──► tz done  ──► files freed
 Pi quits       ──► tz hook  ──► seat closed        a teammate who writes to it learns nobody reads it now
```

| Pi event | `tz` call | Result |
|---|---|---|
| `before_agent_start` | `tz brief` and `tz peek` | The agent reads what changed since its last look, asks it owes and unread mail. Nothing new means nothing is added. On a machine that joined another person's fleet with an invite it adds one fixed pointer instead, and the agent reads that fleet with `tz brief` itself. |
| `tool_call` on `read`, first read of a file | `tz claim --mode advisory --ttl 60 read:<path> "pi read: <intent>"` | The read runs at once. If another agent is on the file, the read result says who. See Read interest. |
| `tool_call` on `edit` or `write` | `tz claim <path> "<intent>"`, then a mark on `read:<path>` | See the three cases above. |
| `tool_call` on any other tool | `tz renew`, once a claim is half way to lapsing | Nothing is shown. |
| `tool_result` | `tz peek --news` | Adds the conflict text from the claim to the result of that read or edit. Adds, once, a new direction (`tz steer`) or a teammate's finished work that names this seat or a file it holds. The check reads the log and writes nothing. It takes 0.05 to 0.2 seconds, and the result waits 0.3 seconds for it at most. It is skipped while the log has not grown, when tz answered less than a second ago, and for 30 seconds after tz did not answer. |
| `session_shutdown` | `tz done` | Every file this session claimed or read is free. Files of another session with the same seat name stay held. |
| `session_shutdown`, reason `quit` | `tz hook` | The seat leaves, as with `tz leave`: asks it owes go back to the asker, and `tz send` to it says it is closed. It stays open while another live session holds a file or waits for mail under the same name. |

It also registers the `tz` MCP server (`tz relay`, `exposure: "direct"`, `timeout: 120`), so the agent can call `tz` tools.

## Pause an edit when its input changes

For two seats in the same checkout, tell Pi which files a particular edit depends on.
Run this from the project directory with the extension loaded.

```sh
TZ_REVIEW_INPUTS='{"client.py":["api.py"]}' pi
```

Read all of `api.py` with the Pi read tool, then edit `client.py`. If the input changes,
the next edit pauses even if you still hold the file. Read the input again, revise
your edit and run your project's test. Unrelated edits follow the usual claim rules.

This optional map uses relative paths under the Pi working directory. Set it in your
own environment or pass the same object as `reviewInputs` to the extension. Use
small, non-sensitive UTF-8 text files that fit in a single Pi result. The extension
checks up to 50 KB, the Pi read limit, and stores only hashes in session memory. A missing input,
a symlink, a truncated result or a failed read cannot establish a new baseline.
Use a smaller contract file if Pi truncates the input. An empty map disables review. An invalid
`TZ_REVIEW_INPUTS` value disables review with a warning. Turning off write tracking
also turns off this check.

The check compares local bytes. It cannot see another checkout, infer undeclared
dependencies, guard shell commands or prevent a change after the final comparison.
The usual fleet claim timeout behavior still applies. Use `tz claim --depends-on`
and published versions for cross-worktree handoffs.

## Conflict

The text comes from `tz claim`, word for word. It names the holder, their intent and the next command.

A file another seat holds. Nothing is written and this is the block reason, the same refusal Claude Code's tz hook gives:

```
tz blocked this edit of a.txt. Nothing was written.
tz claim: a.txt held by alice (pi: rewrite the greeting), so --solo took nothing. Try: tz ask alice "may I edit a.txt?", or tz wait --scope a.txt
```

With `TZ_CLAIM_SOLO=0` the file is shared instead. The edit runs and this is added to its tool result:

```
tz conflict on a.txt. This edit was applied. Read this before the next edit:
overlap: alice is editing a.txt (pi: rewrite the greeting), active 0s ago. Wait: tz wait a.txt  Ask: tz ask alice 'are you done with a.txt?'
not exclusive: alice holds a.txt, which meets your claim. It is shared (agent=bob lease=94b6257756207d9b ttl=120s). Do not edit those until they are done or say yes
```

An exclusive hold. Nothing is written and this is the block reason:

```
tz blocked this edit of b.txt. Nothing was written.
tz claim: exclusive conflict: b.txt held by xena. Try: tz wait --scope b.txt
```

A claim is exclusive when the fleet's policy for the path says so, or when the holder asked for it.

## Read interest

An agent reads a file, plans, and only then edits. A claim at edit time comes after the plan. So the first read of a file says "I am looking at this" on the fleet, and a second agent learns of the first before it plans.

A second reader gets one line added to its read result:

```
tz: amy is reading a.txt (fix the header), 4s ago. More: tz get a.txt
```

If amy has edited the file, the line says `amy is editing a.txt`. If she works in another worktree, it says where.

The line states facts. It gives no advice. What to do next is the agent's call.

`More: tz get a.txt` is there only when an agent has put a note on record about the file. With no note the line ends at `4s ago.`, so the pointer never adds a command that only repeats the line.

`tz get a.txt` works at any time, for any agent. It lists who is reading or editing the file and every note about it. It exits `1` when nobody is on the file and nothing is stored about it.

- It is weaker than a claim. It lives on the name `read:<path>`, not on the file, so it never holds off an edit, not even an exclusive one.
- A read that meets nobody adds no text.
- The read itself is never held. Its result waits for `tz` for at most 300 ms. An answer that comes later is added to the next tool result.
- It lives 60 seconds if the file is not edited. The next tool call after that gives it back.
- It covers files in the repo that exist. A read of a folder or of a missing file records nothing. It covers only Pi sessions with this extension. An agent that claimed the file with plain `tz claim` shows up at edit time, as before.

## Limits

- Each `tz` call before an edit or a run gets 300 ms. If `tz` is slow or missing, the edit runs unclaimed. The first claim in a repo also starts the daemon and can miss the deadline. `tz done` at exit gets 1 second.
- A held file, a full quota or an input review failure stops the edit. With `TZ_CLAIM_SOLO=0` a held file is shared and the edit runs.
- Only `edit` and `write` are claimed. A file changed by a `bash` command is not. Only the `read` tool records read interest. A `cat` in `bash` does not.
- The extension runs one `tz` call at a time. A daemon before 2.1 keeps one connection per seat, and a second call from the same seat cuts the first. When the agent runs `tz` in `bash`, the extension makes no call of its own for that tool call.
- Several reads sent at once are asked about one after the other. From about the third, the answer misses the 300 ms and rides on the next tool result.
- A claim lives 120 seconds with no `tz` call. Tool calls renew it. It lapses if the session sits idle, or one tool call runs, for longer than that. The next edit claims the file again.
- Other agents see your intent. It is the first line of your prompt, cut to 80 characters. Set `TZ_CLAIM_INTENT` to send fixed text.
- The default seat is `pi-<pid>`. If naming seats, give each a unique `TZ_AGENT` and matching `TZ_SESSION`. The extension sets `TZ_AGENT` in Pi's own environment, so a `tz ask` from Pi's `bash` tool comes from the seat that holds the claims. A Pi started from another Pi's `bash` tool gets its own seat.
- If Pi is killed, its claims end with the process.

## Options

```js
import thinkzeroExtension from "@thinkzero/pi";

export default function (pi) {
  thinkzeroExtension(pi, {
    claimMode: "exclusive",
    timeoutMs: 300,
  });
}
```

| Option | Variable | Default | Purpose |
|---|---|---|---|
| `fleet` | `TZ_FLEET` | this repo's fleet | Fleet name |
| `agent` | `TZ_AGENT` | `pi-<pid>` | Seat name |
| `bin` | `TZ_BIN` | `tz`, `thinkzero`, then `python3.12 -P -m tz` | Path to `tz`. A Python older than 3.12 is skipped and the fix is printed |
| `home` | `TZ_HOME` | default state folder | Where fleets keep state |
| `socket` | `TZ_SOCKET` | auto | Socket for `tz relay` and `tz peek` |
| `claimMode` | `TZ_CLAIM_MODE` | the fleet's policy, else `advisory` | `exclusive` makes this session's claims block others |
| `solo` | `TZ_CLAIM_SOLO` | on | an edit of a file another seat holds is refused, naming the holder. `TZ_CLAIM_SOLO=0` shares it instead |
| `intent` | `TZ_CLAIM_INTENT` | first line of the prompt | The intent other agents see |
| `reviewInputs` | `TZ_REVIEW_INPUTS` | off | JSON map from each output to its required local input paths |
| `trackWrites` | `TZ_TRACK_WRITES` | on | Set the option to `false` or the variable to `0` to turn claims off |
| `trackReads` | `TZ_TRACK_READS` | on | Set the option to `false` or the variable to `0` to turn read interest off. It is also off when `trackWrites` is off |
| `readTtl` | `TZ_READ_TTL` | `60` | Seconds a read interest lives when the file is not edited |
| `claimTtl` | none | the fleet's policy, else 120 | Seconds a claim lives with no `tz` call |
| `timeoutMs` | none | `300` | Deadline for each `tz` call before an edit or a run, in ms. `tz brief` gets at least 3000 |
| `briefMaxChars` | none | `2000` | Longest `tz brief` text added to a run |
