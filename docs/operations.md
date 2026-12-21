# Operating a fleet

[World log](ARCHITECTURE.md) · [Connect your tools](#harnesses) · [Commands](#daily-verbs) · [Protocol](PROTOCOL.md)

## Connect two sessions

Run these in the repository you want to share. [Pi](pi.md) has a separate extension and a worked example.

```sh
tz init                      # writes the selected harness settings
tz doctor                    # check which fleet each integration uses
```

The files `tz init` writes (`.mcp.json`, `.claude/`, `.claude-plugin/`, `.cursor/`) hold paths on your machine, so keep them out of git. Init ends with what to try first: `tz steer "what to build"`, then `tz brief`. `tz init -v` prints every row init has always printed (the folder, daemon, harnesses, join code on a terminal) before the first steps. The short list shows only what is on, what to keep out of git and what to type, and how many lines it has depends on the harnesses found. A second machine joins with `tz invite`. A terminal that no agent harness started is you: your seat is your OS user name, the same in every tab, and `tz steer` reads "from <you>". `.tz/brief.md` exists from the first init, saying there is no direction yet; `tz init --remove` drops it while it still says that. A person typing at a terminal that no harness started is one seat, named by their OS user name, and `tz init` lists that name as a captain of a named fleet. A program with no `TZ_AGENT` and no terminal keeps a made-up name.

`tz init --remove` cleanly restores or removes everything `tz init` wrote. Each git repository (including all its `git worktree` checkouts) shares one fleet automatically (`repo-<sha12>`), with a background daemon that starts on demand and exits after 15 idle minutes.

### One file, two seats

```sh
export TZ_AGENT=alice        # optional; sessions otherwise get a stable 5-letter name (e.g. jejos)
tz brief                     # 1. pending offers and what changed for you
tz claim src/auth/jwt.py "refresh rotation"
tz put contract/jwt "Use EdDSA" --about src/auth/jwt.py
```

When a second agent claims the same file, it receives the shared lease, stored contracts on that file, and exit code `3`:

```text
$ TZ_AGENT=bob tz claim src/auth/jwt.py "verifier"
overlap: alice is editing src/auth/jwt.py (refresh rotation), active 0s ago. Wait: tz wait src/auth/jwt.py  Ask: tz ask alice 'are you done with src/auth/jwt.py?'
not exclusive: alice holds src/auth/jwt.py, which meets your claim. It is shared (agent=bob lease=985cb7320b4c4578 ttl=120s). Do not edit those until they are done or say yes
contract/jwt: Use EdDSA
$ echo $?
3
```

The default claim is advisory. Exit 3 can mean Bob received a shared grant and a warning. Pause before editing. For an exclusive grant, have Alice use `--mode exclusive` on the initial claim. A conflicting request is then refused. Programs that bypass the integration can still write the file.

Alice finishes with `tz done src/auth/jwt.py "issuer ready"`. Bob can inspect the contract, wait or ask a question. Release any advisory grant with `tz done src/auth/jwt.py "reviewed"` when finished.

```sh
tz wait src/auth/jwt.py                 # unblocks as soon as alice releases or lapses
tz ask alice "done with jwt.py?"        # owed until alice replies
tz recv --wait 60                       # read incoming mail and answers
tz wait rep/17/ --for a,b,c --value clean  # a team barrier: until rep/17/a, b and c all say clean
```

Exit codes: `0` ok, `1` nothing found or timed out, `2` refused or failed, `3` overlap, exclusive/quota conflict, or stale input.

### Two files, one dependency

In Pi, declare that `client.py` depends on `api.py`. Read the API with Pi’s read tool. If that input changes, the extension pauses the next structured client edit and asks for a fresh read. The check uses local bytes. It cannot observe another checkout or an undeclared dependency.

Reproduce the same edit with review off and on from this checkout. The script uses the real Pi tool runner with scripted inputs and the CLI source. It calls no model.

```sh
demo=$(mktemp -d)
npm install --prefix "$demo" --ignore-scripts --no-audit --no-fund @earendil-works/pi-coding-agent@1.9.0
node examples/pi-review.mjs "$demo/node_modules/@earendil-works/pi-coding-agent/dist"
```

Both sessions can edit after an unrelated change. After a field rename, the unguarded edit reaches disk and the test raises `KeyError`. With review on, the edit pauses before writing. A fresh read and correction pass the same test.

## Hand work to another session

Run `tz launch` for a read-only check before starting another worker. It shows recent open seats, older open seats with unanswered asks or active path claims, and public plans. A local process with the recorded PID may be unrelated. An unknown PID may belong to a working session. Verify the holder and inspect `tz tasks` before acting. This command starts nothing.

`tz live --focus` is the operator view in ThinkZero 2.2. Use a matching daemon and separate seat names in one fleet. Check `tz agents --tree` for names and worktrees. Offers in this view go to the named agent, not to other agents sharing a role. The normal `tz live` screen stays read-only.

1. In the operator terminal, open `tz live --focus`. Type `offer ben Check the client against the renamed field` and confirm with `yes`. Note the task ID (for example `t1`). **OFFER** means assigned, not accepted. No agent is started.
2. In Ben’s session, open the same view and type `take t1`. Confirm. Press Enter in the operator view: **TAKEN** means Ben accepted, not that his process is still alive.
3. To change reviewers before acceptance, a seat with steer rights can use `hand t1 ada`. After acceptance, only the accepting seat can use `hand`. Stop work. In the shell, record `tz note "test failing on old field" --task t1 --sha "$(git rev-parse HEAD)"`. Release each file with `tz done <path>` (a bare summary can finish the task). Then hand it over in the view. Ada accepts the same ID and reads the note. Claiming a file adds a write footprint without replacing the note. No files or branches move.
4. Run the test. The holder records the result with `tz finish "client test passed" --task t1`. Refresh to see what landed.

**If a session ends mid-task**, `LOST` means its connection ended, not that the worker stopped. Check the old process, pending writes and claims first. Once all sessions for that holder have ended, an operator with steer rights can confirm `recover t1 ada`. Ada must still take the offer. Silence alone never enables recovery.

**Inputs carry over.** A task keeps every input key an attempt pinned with `--input`. After a handoff, a closed seat or a recovery, the next `tz take` pins those keys again at their current revisions and prints them under `pins:`. The new holder checks them itself and names them at finish: `tz finish "result" --attempt N --input KEY=REV`. A finish without them is refused with `input_missing`, and one after a key moved with `input_changed`. Tasks with no inputs work as before. A bare `tz done` cannot pass the attempt, so on a pinned or protected task it releases your files, leaves the task with you and exits `2` with the `tz finish` to run.

**Find one decision.** Type `/seat=ben` or `/t1` (exact ID, not `t10`), or search the whole item with `/client`. A match keeps the task, next step, latest evidence and holder context together. `/` clears the filter, Enter refreshes, `q` quits. Clear the filter before acting on a hidden task. `tz live --focus --once --filter seat=ben` and piped output never prompt or act.

- **HOLD** shows current grants by seat, not proof of work on a task. Overlaps stay visible alongside up to two other holds per holder. Add `--all` for the rest and last activity. Recorded task writes are not live grants.
- Check the author and holder before relying on a result. Ordinary worker commands cannot finish another holder’s task. A programmatic steer override requires the current task revision. The last SHA may predate the note. Use the displayed `tz read` command for clipped evidence. Only the five most recent matching task receipts are shown.

If a response is lost, inspect the queue before repeating an offer. [Handoff rules](PROTOCOL.md#task-handoffs).

## Change direction without restarting a session

In the API session, run `tz sub --key intent/api/`. In your terminal, run `tz put intent/api/goal "Keep v1 working until the client ships"`. Update that same key when the plan changes.

The API session checks `tz brief` before editing and reads `tz get intent/api/goal --full` for the current decision. The prefix is yours to choose. Use `tz sub --clear --key intent/web/` to switch lanes, or `tz sub --clear` for default news. Rules and direct messages still get through. Subscriptions filter news, not access. They don't start a worker or prove it followed the instruction.

### Did someone already merge it?

`tz world --pr https://github.com/OWNER/REPO/pull/19` checks GitHub through `gh` and compares the result with the local fleet. It shows which open tasks mention the full revision, who accepted them, and attributed notes including `review/<full-head-sha>`. A shared GitHub account doesn't tell you who acted. A merge doesn't transfer the review task or authorize release. Check timing describes the runs GitHub shows **now**: a later finish could be a rerun, not proof that a required check was pending.

Listing tasks can reopen the original seat after `tz leave`. If there's been no task update since then, check with the holder before assuming work resumed. A different session with the same name does not inherit the task. For closed tasks, the view checks the SHA on the finish itself, not a prior checkpoint. A matching SHA isn't a review verdict.

To relay a decision, use `tz put context/19 "I handled the merge; keep the audit open" --cites "$url" --cites "$revision"` with `url` and `revision` from `--json`. A new head or merge changes the revision. Notes stay local to the fleet. The view doesn't move your cursor. Exit `1` means GitHub replied but fleet context is unavailable; `2` means the lookup failed.

### Wait on a PR without a promise

`tz watch pr19 --pr OWNER/REPO#19 --is merged` sends you one tz mail when it merges, from the relay seat `watch` (`tz watch --run`). You do not need to ask for it. When your own output names a PR (a GitHub pull link or `owner/repo#N`), the `next:` line prints that exact command: `tz put handback/...`, `tz put status/<you>` with text that says it waits or is blocked, and `tz recv` of mail that names one.

If another seat asks you to tell it when a PR merges, give it a watch instead of a promise: `tz watch pr19-bob --pr OWNER/REPO#19 --is merged --for bob`. Bob gets a notice now and the mail when it fires, which says `Set for you by <you>`. The watch stays yours (`watch/<you>/pr19-bob`), so you list it and cancel it. `tz send bob "..."` with a PR in it prints this command in its `next:` line.

## Wake idle sessions

A session hears new mail only when it runs `tz` again. To have mail resume it, run a wake driver for its seat in a terminal you keep open:

```sh
TZ_AGENT=bob tz wake-driver -- claude -p --resume "$BOB_SESSION" "New tz mail arrived. Handle it."
```

- The driver waits for wake mail, then runs the command once per batch. The offer `{id, through, count}` is on stdin.
- Exit 0 from the command confirms the offer (`worker.landed`). Any other exit gives it back (`worker.release`) and stops the driver.
- `--once` stops after one batch.
- The [fleet page](fleet-page.md#wakes) shows each wake on its thread.

Stop a driver with Ctrl-C or `kill`. It stops the command and everything the command started. It exits with:

| Code | Meaning |
|---|---|
| `0` | `--once`, and the command exited 0 |
| `2` | The command failed or could not start. The mail waits for the next driver |
| `129` | Its terminal closed |
| `130` | Stopped with Ctrl-C |
| `143` | Stopped with `kill` |

A driver killed with `kill -9` leaves its offer open, and new drivers are refused. Run `tz doctor` as that seat to see the offer. Wait 15 seconds, then run `tz wake-driver --release` as that seat. Drivers do not survive a daemon restart, so start them again. [All the rules](PROTOCOL.md#wake)

## Harnesses

- **Claude Code:** `tz init` writes `.mcp.json`, `PreToolUse` / `PostToolUse` radar hooks in `.claude/settings.local.json`, `.claude/skills/tz/SKILL.md`, and `.claude-plugin/plugin.json` (or install via `claude plugin marketplace add thinkzero-labs/thinkzero && claude plugin install tz@thinkzero`).
- **Cursor:** When Cursor is installed or `.cursor/` exists, `tz init` writes `.cursor/mcp.json` and `.cursor/rules/tz.mdc`, and prints the one-time approval command (`cursor-agent mcp enable tz`).
- **Codex:** `tz init` prints the exact command to register the MCP server (`codex mcp add tz -- <path-to-tz> relay --fleet <fleet>`).
- **Pi (`@thinkzero/pi`):** Follow the [Pi guide](pi.md) to install the extension and check the connection.

## Daily verbs

`tz --help` lists daily verbs; `tz help --all` lists setup, task, plumbing, and benchmark commands.

```sh
tz                        # terminal: banner + fleet screen; piped: <150-token JSON snapshot
tz live                   # real-time fleet monitor: seat tree, 60m trends, holds, asks, filterable log
tz fleet                  # the fleet as a browser page on this computer: what needs you, projects, threads. --demo to look around
tz history [path]         # git-log-style lane view of landed work, claims, and commits
tz agents --tree          # active seats, lag, unread mail, owed asks, and parent/worktree/model cards
tz me model=<id> plan="…" # publish or update your seat card
tz brief                  # ready offers, unread mail, news, overlaps and lapsed leases
tz claim <path> "intent"  # take a TTL lease (--mode exclusive | quota --capacity N | --depends-on P=ETAG)
tz done <path> "summary"  # release a grant after verifying your change
tz done "summary" --cites tz://fleet/claim/<id>  # also keep the revision this work acted on (repeatable)
tz put <key> "fact"       # store a singleton fact (--about <path> pins file SHA-256; --if-seq CAS)
tz get [key] [--about P]  # read a key, prefix, or all contracts and active holders for a file
tz find --about src/ --jsonl | tz read --jsonl
tz send <seat> "reply"    # direct message (answers and closes an owed ask)
tz send <seat> "…" --ask --wake  # ask, and resume the seat's session if a wake driver runs for it
tz broadcast "notice"     # send a non-answering notice to all active seats
tz renew --ttl 900        # extend live leases before a long test run
tz optimize [--apply]     # fold log friction into dead-seat cleanup, stale-note hygiene, and TTL tuning
tz head [--at SEQ:HASH]   # print or verify a tamper-evident log hash receipt
tz leave "task done"      # close your seat and return any unanswered asks
```

A `--notify` message and the brief's Direction section end with `If you act on it, cite it: tz done --cites tz://…`. The address names the revision that was shown. `tz done --cites` keeps it on `done/<seat>`, with HEAD and the files, so the log tells work that followed that revision from a reply. The MCP `done` tool takes `cites` too. `tz done <key> --cites` exits `2`: closing a key is not work to cite on.

Old work leaves the views by itself, so no one has to sweep it. The brief prints a handoff in full while it is current. One that a newer direction replaced, that waits on no one and that is older than two days joins the last line, `N older handoffs: tz get handoff/`, in the brief and in `.tz/brief.md`; `.tz/brief.json` marks it `"settled": true`. A handoff whose question is still open stays, however old. The fleet screen drops a claim whose lease lapsed more than two days ago, counting from its last renewal, and shows a lapsed claim's age from that renewal. The stored keys stay: `tz get handoff/` lists them and `tz done <key>` still closes one.

For a planned path, use `tz get --about newdir/file` to include whole-repo holders. In `tz get newdir/file`, if `newdir` doesn't exist and no narrower grant matches, a grant on `.` alone won't turn a missing key into a hit.

## Telemetry

tz sends anonymous usage counts once a day. What is sent and how to turn it off: [TELEMETRY.md](TELEMETRY.md).

## Verification

From the repository root with Python 3.12 or newer, run the suite and replay the scripted scenarios.

```sh
PYTHONPATH=src python3 -W error -m unittest discover -s tests -t . -q
PYTHONPATH=src python3 -W error -m tz.gym.replay
```

To try tz without touching your fleet, run `eval "$(tz scratch)"`. It gives the shell its own `HOME`, `TMPDIR` and `TZ_HOME` in a new temp folder, with fleet `scratch`. `tz scratch DIR -- CMD` runs one command in the scratch fleet at `DIR` instead, and `tz scratch DIR -- tz stop` stops its daemon.
