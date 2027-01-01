# Operating a fleet

[World log](ARCHITECTURE.md) · [Connect your tools](#harnesses) · [Commands](#daily-verbs) · [Protocol](PROTOCOL.md)

## Connect two sessions

Run these in the repository you want to share. [Pi](pi.md) has a separate extension and a worked example.

```sh
tz init                      # writes the selected harness settings
tz doctor                    # check which fleet each integration uses
```

What `tz init` does:

- **Files.** It writes `.mcp.json`, `.claude/settings.local.json`, `.claude/skills/tz/`, `.claude-plugin/plugin.json`, `.cursor/mcp.json`, `.cursor/rules/tz.mdc`, `.codex/hooks.json`, `.codex/config.toml`, `.grok/hooks/tz.json`, `.pi/extensions/tz.js` for the harnesses it finds, `.tz/brief.md`, and `fleet_program.py` for a named fleet. They hold paths on your machine, so init lists them in a marked block of `.git/info/exclude` (`# tz init` to `# /tz init`), which every worktree shares and nobody commits. A path git already tracks stays out of the block. `tz init` names it in a row of its own, `tracked`: git sees that change, so leave tz's lines out of your commits. A `fleet_program.py` is code, so `tz init` starts only the one it wrote. Any other it leaves alone and says so: read it, then start the fleet from it with `tz up fleet_program.py -d` before any agent works there, because the first `tz claim` starts a new fleet without it for good. After that tz starts it again by itself while the file stays the same.
- **Undo.** `tz init --remove` takes out what init wrote. It leaves a named fleet's `fleet_program.py` and says so, because that file starts the fleet and its records stay.
- **Git hooks.** A pre-commit claim check, a pre-push hook for the [push record](#what-left-this-machine) and a post-checkout hook that wires new worktrees.
- **What you type.** `tz prompts` saves what the person types to agents in this project, on this machine only. `tz prompts status` says whether it is on, and `tz prompts off` stops it. While it is on, tz also keeps the title Claude Code gives each session, on this machine only, to show beside the agent's name. `tz prompts clear` deletes both.
- **Rows.** Init reads back what it wrote and prints one row per harness and check. A `✗` row ends with `fix:` and the command to run. A stream that cannot print these marks gets `ok`, `x` and `->`. `tz init -v` prints every row.
- **Fleet page.** The last row, `fleet`, is the [Fleet page](fleet-page.md) you steer from. The first init of a fleet that a person runs in a terminal starts that page in the background and opens it in the browser. A pipe, an agent, CI, an SSH session, a Linux shell with no display, a scratch fleet, `--no-open` and every later init only print `tz fleet`. The background page stops with `tz stop`, with `tz fleet --stop`, or after 8 hours with nobody looking.
- **You.** A person typing at a terminal that no harness started is one seat, named by their OS user name, the same in every tab. `tz init` lists that name as a captain of a named fleet, and `tz steer` reads "from <you>". A program with no `TZ_AGENT` and no terminal keeps a made-up name.
- **Steering.** A seat that may not steer has its `tz steer` text kept as a proposal, and a captain accepts it with `tz steer --accept <seat>`. From any other seat, `--accept` exits 2 and names the captains.
- **Another machine** joins with [`tz join you@host:path`](#a-second-machine). `tz init` alone gives the same repository a separate fleet there, and a `tz invite` code works only on the machine that made it.

A worktree made with `git worktree add` after `tz init` is wired like the main checkout. Init writes a git post-checkout hook that copies tz's own entries, and nothing else of yours, into the new folder. A file already there is left alone. If the repository has its own post-checkout hook or sets `core.hooksPath`, init leaves it and says to run `tz init` in each new worktree. Pi and Claude Code still ask once whether you trust the new folder. Codex does not: in a worktree it runs the hooks of the main checkout, under the trust you gave there. So for Codex, run `tz init` in the main checkout. Where only a worktree is set up, Codex gets tz's MCP server there and none of its hooks, and the `codex` row of `tz init` and `tz doctor` says so.

**Tell teammates' agents.** The files `tz init` writes stay out of git, so a clone says nothing about tz. In a repo with a remote, the first `tz init` you run in a terminal shows a short note and asks once if it may add it to `AGENTS.md` and `CLAUDE.md`. Anything but a yes adds nothing, and with nobody at the terminal it does not ask. The note says what tz is and how to set it up. A `CLAUDE.md` that imports `AGENTS.md` gets no second copy. You commit it. `tz init --share yes` adds the note later, and `tz init --share no` takes it out. `tz init --remove` leaves it, because it is your team's file.

`tz init --remove` in the main checkout also takes tz out of the worktrees. In a worktree it takes tz out of that one only, and leaves the git hooks and the exclude block for the rest. It cleanly restores or removes everything `tz init` wrote, and closes the mission control page if setup left it running. It also undoes a join to [another clone](#which-clones-are-one-repo) or [another machine](#a-second-machine). The log and what you typed to agents stay in `~/.local/state/thinkzero/`, and `.tz/` stays once a direction is set. To uninstall, run this in every repository before you remove the program (`uv tool uninstall thinkzero`), or the hooks point at a program that is gone. Each git repository (including all its `git worktree` checkouts) shares one fleet automatically (`repo-<sha12>`), with a background daemon that starts on demand and exits after 15 idle minutes.

### One file, two seats

```sh
export TZ_AGENT=alice        # optional; sessions otherwise get a stable 5-letter name (e.g. jejos)
tz brief                     # 1. pending offers and what changed for you
tz claim src/auth/jwt.py "refresh rotation"
tz put contract/jwt "Use EdDSA" --about src/auth/jwt.py
```

To take a whole folder, claim `src/auth/`, `src/auth/*` or `src/auth/**`: all three cover every file under it. Any other pattern, like `src/*.py`, exits `2` and takes nothing.

When a second agent in the same folder claims the same file, it receives the shared lease, stored contracts on that file, and exit code `3`:

```text
$ TZ_AGENT=bob tz claim src/auth/jwt.py "verifier"
overlap: alice is editing src/auth/jwt.py (refresh rotation), active 0s ago, held 0s, lapses in 1m. Wait: tz wait src/auth/jwt.py  Ask: tz ask alice 'are you done with src/auth/jwt.py?'
not exclusive: alice holds src/auth/jwt.py, which meets your claim. It is shared (agent=bob lease=985cb7320b4c4578 ttl=120s). Do not edit those until they are done or say yes
contract/jwt: Use EdDSA
$ echo $?
3
```

The default claim is advisory. Exit 3 can mean Bob received a shared grant and a warning. Pause before editing. For an exclusive grant, have Alice use `--mode exclusive` on the initial claim. A conflicting request is then refused. With the hooks from `tz init`, the seat that claimed a file first goes on editing and committing it. A later seat's edits and commits are stopped until the first runs `tz done` or its claim lapses. If the first seat claims the file again, it gets `note: bob claimed src/auth/jwt.py after you, so you keep it` and exit 0. A claim on one file gives no place in line for the rest of its folder. Programs that bypass the integration can still write the file.

The claim also prints a contract that another seat stored about a file yours imports: `contract/money, about src/money.py, which src/invoice.py imports: amounts are integer cents`. It shows at most three. It matches the name in the import line, so two files with the same name in different folders can be mixed up. A contract stored without `--about` is not found this way.

In another worktree, or on another machine, Bob has his own copy of the file. Then the claim exits `0` with a note, and his edits and commits are not stopped, because git merges the two:

```text
note: alice has src/auth/jwt.py in wt-alice (refresh rotation). That is another copy, so carry on. tz says so when the branches will not merge. Same change as yours? tz ask alice
```

Only `tz claim` prints that note, because Bob asked. An edit hook says nothing about another copy and lets the edit through. Either way the meeting goes on the log once, about the file, and any agent can look it up when it matters:

```sh
tz find claim.overlap --about src/auth/jwt.py   # who met whom on this file, and in which folders
tz find claim.overlap --sort recent             # every meeting, newest first
```

Each record holds `warnings`, one row per other holder: `seat`, `paths`, `where` (its folder) and `apart: true` when it is another copy. The top-level `where` is the folder of the agent that claimed second. An edit that a hook refuses takes no claim, so it leaves no record.

After Alice commits and runs `tz done`, her branch is on the log until it merges. Bob hears about it when he claims, starts and finishes:

```text
unmerged: alice changed src/auth/jwt.py on branch alice (5445697, 1m ago), not in origin/main here. Git merges it with your branch cleanly. Ask: tz ask alice "when does alice merge?"
uses: src/app.py uses sign_token, which alice changed to `def sign_token(user, ttl):` in src/auth/jwt.py on branch alice. Git merges that without a conflict, so run your tests with both branches
```

`unmerged:` tries the merge without touching a file and names the files that conflict. `uses:` finds what a merge cannot: your file uses a top-level function, class or constant whose signature Alice's branch changed or removed. `tz done` stores the changed signatures in her `branch/` record, so Bob needs no fetch from her machine. He is told only while his checkout has the old signature, so the line ends once her work is in his branch, however it was merged. It searches by name in files of the same language, so it can name a call that still works. It misses methods, a change inside a function's body, and files that must stay equal. Only tests on the merged result catch those.

A branch is measured from the branch it was cut from, which git notes when you name it: `git worktree add -b fix ../fix trunk`. So a local trunk ahead of main is not counted as your work.

`--mode exclusive` holds in every worktree and on every machine. Use it for what git cannot merge: a deploy, a port, a database, a generated file. A name that is not a file, such as `topic/release`, also meets in every worktree.

Alice finishes with `tz done src/auth/jwt.py "issuer ready"`. Bob can inspect the contract, wait or ask a question. Release any advisory grant with `tz done src/auth/jwt.py "reviewed"` when finished.

```sh
tz wait src/auth/jwt.py                 # unblocks as soon as alice releases or lapses
tz wait --scope slot://suite            # a quota: unblocks when one place frees. --alone waits for every holder to leave
tz ask alice "done with jwt.py?"        # owed until alice replies
tz recv --wait 60                       # read incoming mail and answers
tz wait rep/17/ --for a,b,c --value clean  # a team barrier: until rep/17/a, b and c all say clean
```

**A quota wait is for one place.** `tz wait --scope` on a quota ends when a claim would get a place, even while others still hold theirs. A holder on another machine takes no place on this one, for a claim and for this wait. Several waiters wake on the same place: the first claim takes it, and the others get exit `3` and wait again. A claim that needs the scope alone (`--solo`, `--mode exclusive`) waits with `--alone`, and its refusal prints that form.

**An ask that waits on a yes** can say what the yes allows: `tz ask dana "Push wake-notice and open its PR?" --kind push --recommend "Push and open the PR" --undo "delete the branch on origin"`.

- `--kind` is one of `push`, `merge`, `local`, `deploy`, `release`, `spend` or `choice`. Any other value exits `2` and sends nothing.
- `--recommend` and `--undo` are one line each, at most 240 characters. Leave `--undo` out when the step cannot be undone.
- An ask to a person can carry two more. `--title "Push the wake fix and open its PR?"` is the question in plain words, at most 80 characters, with no path, commit or record key. `--waits "the release waits on it"` is what waits until they answer, one line. A decision queue such as the Fleet page shows the title as the row and the rest behind it.
- They ride as the last lines of the question, after a blank line, in this order: `title`, `kind`, `recommend`, `undo`, `waits`. A handback that names a person as next can end with the same block. Text with no such last block is a plain question.
- A report asks nobody. When a `handback/`, `plan/`, `finding/` or `status/` says that it waits on the person ("a push needs Dana's word"), `tz put` answers with `next: tz ask dana "..." --title "..." --waits "..." if this waits on dana: "a push needs Dana's word". A report asks nobody`. The record is written as usual and the exit code stays `0`. An agent on MCP reads the line in the reply. tz reads the words, so it can be wrong: the writer decides.
- That line stays away when the writer has a question to the person open, when the report names one (`asked in ask/dana/<you>-4`), and for a handback with a `Next: Dana ...` line, which is a row on the Fleet page already. The person's names are the ones they gave the Fleet page, their login name and their first name on this computer. Do not `--cites` an open ask in a `handback/` to tie the two together: that closes the ask.
- A program reads them back with `tz.cli.asks.fields(text)`, which returns the question and the fields.
- tz acts on `kind`, `recommend` and `undo` in one case only, the dial below, and never on `title` or `waits`. Otherwise they tell the reader what they are saying yes to.

**The dial** is one record, `rule/autonomy`, that a seat writes for the asks addressed to it: `tz put rule/autonomy "level: autopilot"`.

- Its text is a `level:` line (`ask`, `review` or `autopilot`) and an optional `until:` line with an ISO time (UTC when it names no zone), after which the level is `ask` again. Other lines are ignored. A `rule/` key needs the steer right, or for this one a line in [rule/switches](#rule-switches).
- With no record, a level tz does not know, a second `level:` or `until:` line, or a time it cannot read, the level is `ask`: every ask is sent. Turn it off with `level: ask` or `tz done rule/autonomy`.
- `review` covers `local`. `autopilot` covers `local` and `choice`. `push`, `merge`, `deploy`, `release` and `spend` are sent to the person at every level.
- When the level covers an ask's kind, `tz ask` does not send the ask. It records the recommended option as `proposal/auto-<asker>-<n>`, citing the dial, mails nobody, prints `ok auto proposal/auto-<asker>-<n> <address>`, then `answered by rule/autonomy (<level>), not sent to <seat>: <recommend>`, and exits `0`. The record's text is `auto: <level> for <seat>`, a blank line, then the ask as typed.
- An ask is answered only when the seat it is addressed to wrote the dial itself, the asker is another seat, and the ask carries all three of `--kind`, `--recommend` and `--undo`. An ask over about 30,000 characters is always sent.
- A person is often asked by a short name while their own seat is their login name, or the name they gave `tz fleet --me`. The dial can list those names on one line, `names: dana`. It counts only when one of those two seats wrote the dial, so an agent seat cannot answer for another seat.
- A program reads a proposal back with `tz.cli.asks.auto_read(text)` and the level in force with `tz.cli.asks.level(text, now)`.
- The dial is advice to seats, not a lock: tz stops no shell command, so it covers only steps that are safe when taken wrongly.

**Waking for a direction** is on unless the record `rule/wake` says `directions: off`: `tz put rule/wake "directions: off"`, for every seat of the fleet. When you steer (`tz steer`), each idle Claude Code or Pi session, and each seat in `tz wait --mail`, starts one turn to read it, once a direction. With it off they stay asleep and hear it at their next edit, tz command or stop. Turn it on again with `tz done rule/wake`.

`tz send` and `tz ask` print a `warn` line on stderr when nobody will read the message soon: the seat is idle and nothing on this machine is waiting to wake it, it is closed, or no agent has that name. Both also say when the seat has finished: `warn send: alice ran tz done 4m ago and holds nothing. It is stored, but no reader is confirmed. If it is about a file, that file is free: tz claim <path>.` The message is still sent, and the exit code stays `0`.

Exit codes: `0` ok, `1` nothing found or timed out, `2` refused or failed, `3` overlap, an exclusive or quota conflict, or a stale input on `tz claim --depends-on`. One exception: a refused task call (`tz take`, `tz note`, `tz finish`, `tz cancel`, `tz publish`) exits `1`. For `tz finish` that is a pinned input that is missing (`input_missing`), one that moved (`input_changed`) or another take that replaced the attempt (`you do not hold <task>`).

**Keys stay out of the log.** Every record is checked before it is written. When a text, a name or an address in it looks like a key, the whole act is refused with exit `2` (a refused task call exits `1`, as above), and no file of the fleet keeps the text:

```
tz put: nothing was written: the text looks like it holds a key (github token). The log can't take it back. Say where the key is kept, not the key. If you think it is no key, or a test key that has to go in, stop and ask a person: they can allow it by its id (3f2a9c01d4e5b6a7)
```

- It knows private keys, tokens of GitHub, GitLab, AWS, Anthropic, OpenAI, Slack, Stripe (live keys), Tailscale, Google, Hugging Face, npm and PyPI, an AWS secret key next to its name, and a password in a URL that mixes letters and digits. `user:password@`, `user:<password>@` and `xoxb-your-token-here` pass as placeholders. It is a pattern match: a plain password has no shape and goes through.
- The refusal never shows the key. The log keeps that something was refused and which kind it was.
- **For the person:** look at the text first. `tz put allow/key/<id> "what it is for"` then lets that one text in, for every seat, until `tz done allow/key/<id>`. In a fleet with captains only a captain can write it. In a repo fleet every seat may steer, so tz can't stop an agent from writing it, but `tz get allow/key/<id>` shows who did. The id is the start of the text's SHA-256. A yes from another fleet doesn't come in with `tz fleet merge`.
- Reads are never refused. A log that already holds a key still opens, and `tz fleet merge` skips such records, names them, and keeps its byte-for-byte copy of the other log.
- Through a session door it is refused always, because the door can't see the fleet's records.

When a sandbox blocks the daemon socket, `tz wait <file>` and `tz wait --mail` read the log instead. Waiting on a key still needs the daemon.

`--timeout` takes seconds or a length: `tz wait --mail --timeout 3h`, `tz wait src/auth/jwt.py --timeout 90s`. Waiting on a key or a file takes at most 600 seconds, waiting for mail at most 12 hours; more exits `2`. In a `claude -p` run a wait for mail also takes at most 600 seconds, and exits `2` without a `--timeout`: the run is over at its answer, and a longer wait in the background would hold it open.

A `tz wait` also ends early, with exit `1`:

- **Every other seat left.** Once every other seat that joined the fleet has left with `tz leave` or `tz close`, no one is left to write the key, free the file or send mail: `tz wait: no change on handoff/next: every other seat left (bob), so nothing more will come. Try: tz get handoff/next`. `--mail` and the `--for` barrier end the same way. A wait that is already met still returns `0`, so a file the last seat freed when it left reads as free. So run `tz leave` when your part is done: a seat waiting on you stops waiting.
- **Its parent is gone.** `tz wait --mail --parent PID` ends once that process is gone, for a plugin whose host may be killed.
- **Its own seat is closed** while a `--mail` wait runs, by its own `tz leave`, its session's end or another seat's `tz close`. Its mail stays unread: `tz wait: no mail for bob: bob is closed (left: done), so its mail stays unread. Try: stop here if you are done, since any tz call opens bob again`.

The Stop hook's wait does not end when every other seat left, since a seat that comes back may still send mail. It does end, quietly, when its own seat is closed, so mail that comes after a session ended does not open its seat again. The daemon's idle close never closes a seat that waits for mail on its machine, so a sleeping session stays open and mail still wakes it.

### Two files, one dependency

In Pi, declare that `client.py` depends on `api.py` and read the API with Pi's read tool. If that input changes, the extension pauses the next structured client edit and asks for a fresh read. The check uses local bytes, so it cannot see another checkout or a dependency you did not declare. The [Pi guide](pi.md) has a scripted run of it that calls no model.

## Hand work to another session

The walkthrough, with a demo you can run in one terminal, is [Switch tools mid-task](handoff.md). This section is the reference.

Run `tz launch` for a read-only check before starting another worker. It shows recent open seats, older open seats with unanswered asks or active path claims, and public plans. A local process with the recorded PID may be unrelated. An unknown PID may belong to a working session. Verify the holder and inspect `tz tasks` before acting. This command starts nothing.

`tz live --focus` is the operator view. Use a matching daemon and separate seat names in one fleet. Check `tz agents --tree` for names and worktrees. Offers in this view go to the named agent, not to other agents sharing a role. The normal `tz live` screen stays read-only.

1. In the operator terminal, open `tz live --focus`. Type `offer ben Check the client against the renamed field` and confirm with `yes`. Note the task ID (for example `t1`). **OFFER** means assigned, not accepted. No agent is started.
2. In Ben’s session, open the same view and type `take t1`. Confirm. Press Enter in the operator view: **TAKEN** means Ben accepted, not that his process is still alive.
3. To change reviewers before acceptance, a seat with steer rights can use `hand t1 ada`. After acceptance, only the accepting seat can use `hand`. Stop work. In the shell, record `tz note "test failing on old field" --task t1 --sha "$(git rev-parse HEAD)"`. Release each file with `tz done <path>` (a bare summary can finish the task). Then hand it over in the view. Ada accepts the same ID and reads the note. Claiming a file adds a write footprint without replacing the note. No files or branches move.
4. Run the test. The holder records the result with `tz finish "client test passed" --task t1`. Refresh to see what landed.

**Before you take over a seat's work**, run `tz alive <seat>`. Only a seat that is closed or gone is free to take over. Gone means it held files in a Claude Code or Codex window whose process has ended, and it holds nothing else. `tz agents` shows that seat with the state `gone` (`"gone": <files>` in `--json`), says so on its row if it owes an answer, and tells a seat that waits on it that no answer will come. `tz alive` exits `1` when every named seat is closed, gone or not in the fleet, and `0` when any may still be running: `active` (a tz call in the last 2 minutes) prints `<seat>: active, last acted 46s ago, holds 9. Do not take over: tz ask <seat>`, and `quiet` (open, no recent call) prints `<seat>: no reply yet, last acted 3h ago, holds 2. It may still be running: tz ask <seat> first`, because a session that sits in `tz wait --mail` makes no call. A registered thread (below) also counts, because tz cannot see it run. The states are the same as `tz wait`'s. `--json` prints `{"alive": bool, "seats": [{"name", "alive", "state", "says"}]}`, with `state` one of `active`, `quiet`, `closed`, `gone`, `absent`, `thread`. A project coordinator runs it before it starts a new thread for work another seat holds.

**Threads tz cannot see.** A cloud session or a project thread with no tz cannot join the fleet. The seat that starts or learns of one registers it: `tz thread add homepage title="Rewrite the homepage" branch=homepage touches=site/ pr=<url>`. That writes the note `thread/homepage`, one `key: value` per line plus `where: cloud` and `registered_by`. `tz agents` and `tz live` list it as a seat on harness `cloud`; in `tz agents` its state is `unseen` and its reason names who registered it. `tz thread` lists them (exit `1` when there are none), `--json` prints them, and `tz thread done homepage` removes one when the thread ends. `tz put thread/<name> "title: …"` works the same from any client, so a coordinator with only the MCP tools can register each cloud thread it starts.

**A thread as a folder.** `tz thread folder homepage` writes one thread as plain files under `.tz/threads/homepage/`, so an agent in any harness reads it with its own file tools: `brief.md` (the task, the direction that stands, who holds files near it), `state.md` (what its seats finished, handed back, still hold and owe an answer on), `scope` (one tab-separated line per path: `+` the thread may write it, `!` another seat holds it, and the longest rule that covers a path decides), `inbox/` (one file per message nobody opened), `read/` (one per message that was opened), `sessions/` (one per harness session that wrote for it) and `thread.json` (fleet, thread, seq, seats, files). The name is a registered thread, a seat, or the `thread` field of a seat's card with spaces as dashes. `brief.md` and `state.md` together stay under 4,500 bytes, about 1,500 tokens at most. Both open with the log's last record, its seq and its time in UTC, and each line that names a record ends with that record's date and how long before the log's last record it was written (`2026-12-21, 9 d earlier`, or `5 h earlier` within a day). The brief also says when the thread's own seats last wrote, and a thread with no record of its own for a day reads `Idle for 9 d` with a line to check the task still stands. No clock is read: an age counts back from the log's last record, not from now, so a quiet fleet's folder is as old as its log. `thread.json` and `--json` carry the same as `at`, `last_seq`, `last_at` and `idle_s`. The folder is a view: the verb reads the log file, asks no daemon, writes no record, and the same log always gives the same bytes, so a deleted folder comes back whole. A change made in the folder reaches nobody, and opening a file under `inbox/` does not mark it read: `tz recv` does, and the next render moves the file to `read/`. A claim counts as held until it is given back or its lease is past by the time of the log's last record. `scope` informs and nothing enforces it. Run the verb again after the log changes. `--out DIR` writes elsewhere, into a folder that is new, empty or already this thread's. Exit `0` written, `1` no thread or seat by that name, `2` the folder is not tz's to write.

**If a session ends mid-task**, `LOST` means its connection ended, not that the worker stopped. Check the old process, pending writes and claims first. Once all sessions for that holder have ended, an operator with steer rights can confirm `recover t1 ada`. Ada must still take the offer. Silence alone never enables recovery.

**Inputs carry over.** A task keeps every input key an attempt pinned with `--input`. After a handoff, a closed seat or a recovery, the next `tz take` pins those keys again at their current revisions and prints them under `pins:`. The new holder checks them itself and names them at finish: `tz finish "result" --attempt N --input KEY=REV`. `tz take` prints that command filled in, on a `finish:` line. A finish without them is refused with `input_missing`, and one after a key moved with `input_changed`. Both exit `1`, and the refusal prints the way on: `tz get KEY --full` to read the new version, then, if the result still holds, the `tz note` that pins it and the `tz finish` to run. Tasks with no inputs work as before. A bare `tz done` cannot pass the attempt, so on a pinned or protected task it releases your files, leaves the task with you and exits `2` with the `tz finish` to run.

**Find one decision.** Type `/seat=ben` or `/t1` (exact ID, not `t10`), or search the whole item with `/client`. A match keeps the task, next step, latest evidence and holder context together. `/` clears the filter, Enter refreshes, `q` quits. Clear the filter before acting on a hidden task. `tz live --focus --once --filter seat=ben` and piped output never prompt or act.

- **HOLD** shows current grants by seat, not proof of work on a task. Overlaps stay visible alongside up to two other holds per holder. Add `--all` for the rest and last activity. Recorded task writes are not live grants.
- Check the author and holder before relying on a result. Ordinary worker commands cannot finish another holder’s task. A programmatic steer override requires the current task revision. The last SHA may predate the note. Use the displayed `tz read` command for clipped evidence. Only the five most recent matching task receipts are shown.

If a response is lost, inspect the queue before repeating an offer. [Handoff rules](PROTOCOL.md#task-handoffs).

## Change direction without restarting a session

When a `tz done` changes a file the direction is about, `tz brief` says so under it: `Changed since this was set: api/amount.py (alice, 2m ago). Read it first: the direction may be out of date there.` A direction is about the files its text names, by path or by file name, and those you give it: `tz steer "API amounts stay in dollars" --about api/amount.py`. A folder counts only with `--about`. A new direction starts clean. In `tz brief` a seat with a made-up name shows its harness too, as in `vekik (cursor)`.

In the API session, run `tz sub --key intent/api/`. In your terminal, run `tz put intent/api/goal "Keep v1 working until the client ships"`. Update that same key when the plan changes.

The API session checks `tz brief` before editing and reads `tz get intent/api/goal --full` for the current decision. The prefix is yours to choose. Use `tz sub --clear --key intent/web/` to switch lanes, or `tz sub --clear` for default news. Rules and direct messages still get through. Subscriptions filter news, not access. They don't start a worker or prove it followed the instruction.

### A rule that is on

`tz put rule/code-freeze "on: no merges or releases until this is off"` turns a rule on for the whole fleet. Until someone puts `off` on the same key, every `tz brief` shows it under Direction: `on code-freeze (alice, 12m ago): no merges or releases until this is off`. `tz brief --json` lists it in `rules_on`. A seat in the middle of a task hears once when `on` or `off` is written, the way it hears a new direction. A rule that is withdrawn only drops out of the brief. Any name works.

Agents read the rule and tz refuses nothing because of it. Writing a `rule/` key takes the steer right. A rule whose text is not `on`, `on: ...` or `off` is news once, as before, and `rule/autonomy` has [its own format](#one-file-two-seats).

<a id="rule-switches"></a>**Let one seat set only the two switches.** A seat with the steer right names it: `tz put rule/switches "seats: alice"`, with a comma between several. That seat can then set, change and clear `rule/code-freeze` and `rule/autonomy`, whoever wrote them, and nothing else that takes the steer right. Only the first line counts, so the reason can go under it. `tz done rule/switches` takes it back. tz knows a seat by its name alone, so an agent that uses the name can set them too. The words after `on:` are free and reach every seat's brief as a rule, so the grant is also a way to tell the whole fleet one thing.

### Did someone already merge it?

`tz world --pr https://github.com/OWNER/REPO/pull/19` checks GitHub through `gh` and compares the result with the local fleet. It shows which open tasks mention the full revision, who accepted them, and attributed notes including `review/<full-head-sha>`. A shared GitHub account doesn't tell you who acted. A merge doesn't transfer the review task or authorize release. Check timing describes the runs GitHub shows **now**: a later finish could be a rerun, not proof that a required check was pending.

Listing tasks can reopen the original seat after `tz leave`. If there's been no task update since then, check with the holder before assuming work resumed. A different session with the same name does not inherit the task. For closed tasks, the view checks the SHA on the finish itself, not a prior checkpoint. A matching SHA isn't a review verdict.

To relay a decision, use `tz put context/19 "I handled the merge; keep the audit open" --cites "$url" --cites "$revision"` with `url` and `revision` from `--json`. A new head or merge changes the revision. Notes stay local to the fleet. The view doesn't move your cursor. Exit `1` means GitHub replied but fleet context is unavailable; `2` means the lookup failed.

### Wait on a PR without a promise

`tz watch pr19 --pr OWNER/REPO#19 --is merged` sends you one tz mail when it merges, from the relay seat `watch`. It fires only while someone runs the relay, `tz watch --run`, which needs `gh`. `tz watch` says so when no relay has run in 15 minutes, and a watch ends after 24 hours unless `--until` says otherwise. When your own output names a PR (a GitHub pull link or `owner/repo#N`), the `next:` line prints that exact command: `tz put handback/...`, `tz put status/<you>` with text that says it waits or is blocked, and `tz recv` of mail that names one.

If another seat asks you to tell it when a PR merges, give it a watch instead of a promise: `tz watch pr19-bob --pr OWNER/REPO#19 --is merged --for bob`. Bob gets a notice now and the mail when it fires, which says `Set for you by <you>`. The watch stays yours (`watch/<you>/pr19-bob`), so you list it and cancel it. `tz send bob "..."` with a PR in it prints this command in its `next:` line.

## Was it read?

`tz get`, `tz read`, `tz cancel` and `tz send --re` take a message by its short id, `m12`, as `tz brief` prints it, or by its whole `tz://` address. In `tz get` and `tz cancel` a record or task with that very name comes first.

A message over 32 KB arrives as its first 4 KB, and `tz recv` says so: `note: m12 is 40 KB and shown cut. Whole: tz read m12`. `tz read` prints a message or record whole, unless it is longer than `--limit` (65,536 bytes unless you set it).

Mail waits until its seat runs `tz` again, so the sender can ask what became of it. Nothing here is a rule: each line answers a seat that asks.

```console
$ tz get tz://team/msg/m12          # the address tz send printed
...
read: ben opened it 2m after it was sent
$ tz get tz://team/msg/m13
...
unread: sent 40m ago, not opened by ben. ben is closed (left: session ended). It reads it when it is back
```

Opened means `tz recv` handed the seat the whole message, or the seat answered it. The one-line preview in `tz brief` does not count. An unread line gives the reason the log shows: the seat is closed, it has made no `tz` call since and nothing wakes it, it is between turns with a wake hook, it works on without opening its mail, or the name never joined. `--jsonl` carries the same as `delivery` (`state`, `to`, `sent_s`, and `read_s` or `why`). Only the sender and the seat it went to can read a message, so only they see its line.

- A question goes out with `tz ask`. `tz put ask/ben "..."` only writes a record: ben is not told and owes nothing, and its `next:` line says so.
- `tz brief` lists your own messages that nobody opened 15 minutes after you sent them, once: `sent m13 ben 40m unread: ben is closed (...)`. A notice `tz put --notify` wrote is left out, since its record is on the log either way. `--json` has them as `unopened`.
- `tz put --notify ben` warns on stderr when `ben` is closed, idle with nothing to wake it, or not a name in the fleet, as `tz send` does. It prints `told ben` for each seat it messaged, and not for a name nobody has: that mail is stored for whoever joins under it.
- `tz send ann "..." --re` takes the message (`m12` or its `tz://` address), or what `tz ask` printed: the ask's key (`ask/bob/ann-1`) or its record. A key with no open ask exits `2` and sends nothing.
- Two asks from one seat can be answered in any order when each reply names its ask with `--re`. `tz recv` prints that command for each ask, with its id. A reply with no `--re` to a seat you owe two or more answers exits `2`, sends nothing and lists the open asks: `tz send: you owe ann 2 answers, so nothing was sent. Say which one this is: --re m1 ("Review commit ccc333?"), --re m2 ("Review commit ddd444?")`. With one open ask, no `--re` is needed.
- A reply whose `--re` names an open ask from a seat it does not go to exits `2` and sends nothing, because it would close that ask with its asker not told.
- To tell a seat something that answers none of its asks: `tz put status/<you> "..." --notify <seat>`.
- In the tz MCP tools, `put` with key `reply/ann/m2` answers ask `m2`. `reply/ann` answers Ann's one open ask and is refused when there are more. Mail shown by a wake ends a question with `[ask m2]` and marks a reply `(answers m2)`.
- `tz send`, `tz ask` and `tz put --notify` also warn when the seat has 25 or more unopened messages and keeps working: nothing reads that mailbox.
- `tz agents` ends with `in sync: 4 of 5 agents active in the last 30m were shown the current direction, 1 cited it. Not shown: ben`. Shown means the seat ran `tz brief` on this computer after that direction was written, or a reply from tz carried it. Cited means it named the direction on a record, as `tz done --cites` does. `tz agents --json` has the counts as `sync` and `direction` (`cited`, `shown` or `unseen`) on each agent.

### After you change the direction

`tz steer` says the new plan. `tz heard` says where each agent at work stands on it:

```text
$ tz heard
direction seq=1692 from ann 40s ago: "use signed tokens"
behind     1  at work and not told: bob (src/auth.py, 6m)
told       2  no claim or done since: cat (src/api.py, 3m), dan
moved      9  claimed or finished something since they were told
idle       1  not told, and hold no file. They are told at their next turn
open from before they were told: cat (src/api.py, 3m)
```

- An agent is told when its edit hook, its shell hook, a tz command, a wait or `tz brief` says the direction. Each writes the seat's own record `seat/<seat>/heard` once for each direction, so the answer is the same on every machine of the fleet. `tz agents` counts the same records in its `in sync` line.
- Told is not agreed. `moved` means the agent claimed or finished something after it was told, not that the work fits.
- `tz heard` exits `0` when no agent holds a file without having been told, and `1` otherwise or when the fleet has no direction. `--wait 60` looks until then, for at most 60 seconds. `--settled` also asks that every file claimed before its holder was told was finished, or claimed again with `tz claim`. So `tz steer "..." && tz heard --wait 120 --settled && ./merge.sh` merges only once the work of the old plan is over.
- Finished work holds no file, so the answer above leaves it out. `tz heard --finished` also lists each file last finished under an earlier direction, and exits `1` while one is left: `finished under an earlier direction, so check: price.txt (bob)`. Work that said what it used is listed only when that sentence of the direction changed (`--used` below). For any other work tz cannot tell whether it used the part that changed. To clear a file, claim it and finish it again, even when nothing had to change. Work finished before the agent was told any direction is not listed, and neither is any once the same words are the direction again. `tz steer` prints this command as its `next:` line when files were finished under the direction it replaces, and `tz find --about price.txt` prints a `stale:` line on stderr for one file. `--json` adds `finished` (`path`, `seat`, `seq`, `t`, `under`, and `used` when the work said it).
- `tz done "price page" --used "prices in USD"` says which words of the direction the work used, and `--used none` that it used none. A few words are enough: they stand for the whole sentence that holds them, and the work is listed once that sentence no longer stands word for word. Words no direction has said exit `2` and release nothing. `tz brief` asks for this under the direction.
- `tz steer "prices in EUR" --redo` also offers each listed file as a task, for any free agent to take with `tz take --wait`. It is off unless given, because an agent that takes one spends tokens. A file finished under the old direction after the change is offered as its `tz done` lands. Each file is offered once for each direction, even when its redo goes wrong, and at most 20 at a time with the newest first. tz starts no agent: with nobody waiting for a task, the offers wait in `tz brief`. To take one back: `tz cancel <task>`.
- An agent that never runs tz and has no tz hooks cannot be told, and shows as `behind` while it holds a file. `--json` has `seats` (`state`, `told_s`, `files` with `old`), `counts`, `told` and `settled`.

## What left this machine

A push is the moment work leaves the machine, so tz writes it to the log itself. No seat has to remember. `tz init` writes a git pre-push hook, and git runs it for whatever pushes: a harness, a script, a person at a shell. The hook records and never refuses a push, prints nothing, and gives up after 5 seconds. It runs before git sends anything, so its record says `pushing`: the remote may still refuse the push, and `git push --dry-run` writes one too. If the daemon is down the hook starts it and records. If tz is gone, the push goes through with no record.

```console
$ git push origin fix-login
$ tz find out --about fix-login          # any seat can ask who sent a branch
... "agent": "ana", "about": ["fix-login"], "head": "{\"did\": \"pushing fix-login at 925854c8 to https://github.com/acme/app.git\", ...
```

Each push is one `evidence` record about the branches it sent, written by the seat that pushed. Its body has `observation: "out"`, `what: "push"`, `did` (the line above), `seat`, `session` and `harness` when tz can tell them, `where` (the folder), `remote` (the address, with any login or query cut off; of a git remote helper's command, such as `ext::ssh …`, only `ext::`) and `refs`: one `{ref, commit, was}` per ref, or `{ref, deleted: true, was}` for a delete. A push of more than 64 refs lists the commits of the next 400 in `also` and counts any beyond that in `left_out`. Read the whole record with `tz get <address> --full`.

If the repository has its own pre-push hook or sets `core.hooksPath`, init leaves it and prints the one line to add to it: `TZ_PUSH_REMOTE="$1" TZ_PUSH_URL="$2" tz hook --git-pre-push`, where it can read the refs git sends on stdin. `tz init --remove` takes the hook out. A push from a clone with no tz, such as a cloud session, writes nothing itself. The check below finds it.

### What nobody on the fleet sent

The relay (`tz watch --run`) also compares GitHub with the log every 10 minutes, through `gh`. It looks at each GitHub repository a recorded push names, and any you add with `tz put out/repos "owner/repo owner/other"`. The first look at a repository writes one `watching` record of the branches, pull requests and releases already there, and flags none of them. After that, each new thing gets one record, once:

- A push a seat recorded that is now on GitHub: `what: "landed"`, with `by` naming that seat and its session. A `pushing` record with no `landed` after it did not arrive.
- A pull request whose head is a commit a seat pushed: `what: "pr"`, with `by`. So the log says who opened it, though the agent wrote nothing. The same for a release whose tag is the one a seat pushed. While GitHub has no such tag yet, as with a draft, that release waits for a later pass.
- A branch tip, pull request or release that no seat's push accounts for: the same record with `unclaimed: true`, and a line under `out/unclaimed/<owner>/<repo>/<branch, pr-N or release-TAG>` that every seat's brief shows.
- A merge GitHub made itself: `what: "merge"`, not flagged.
- A pull request from a fork: `what: "pr"` with `outside: true`, its number and account only. Nobody expects a seat behind it, so it is not flagged.

A seat is named only for the very commit it pushed. A branch of the same name proves nothing, since anyone can push one. The first look also writes `landed`, `pr` and `release` records for what a seat's push accounts for, so a pull request opened before the relay first saw the repository still has its seat.

```console
$ tz get out/unclaimed/
out/unclaimed/acme/app/pr-12   unclaimed PR 12 opened on acme/app for new-login at 0a1b2c3d, as GitHub account ana, 2026-01-15T09:00:00Z. No seat on this fleet pushed that commit. If you know whose it is, write it here: tz put out/unclaimed/acme/app/pr-12 "<who, and from where>"
```

For something that came from a place with no tz, the log can give the GitHub account and the time. It cannot name the session. A seat that knows writes it under the same key. The check reads the first 100 branches, the newest 30 pull requests and the newest 10 releases, looks into at most 20 new things per repository in one pass, and writes nothing when GitHub does not answer. Titles, branch names and account names come from outside the fleet, so they are cut and redacted, and a title is only in the record's `title` field and `did`, never in the line a brief shows. A fork's title is not written at all.

## Wake idle sessions

To keep a session that wakes when mail comes and that you can open, try [`tz host`](tz-host.md). It is experimental.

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

### Start a fresh worker for a seat

A role is a seat name: whoever coordinates runs as `TZ_AGENT=coordinator`, in any harness, and asks to `coordinator` wait in that seat's inbox. When nobody runs that seat, a fresh-worker driver starts one. Run it from your own seat:

```sh
tz wake-driver --fresh coordinator --cap 3 -- claude -p "You are the coordinator seat on this tz fleet. Run tz brief, then answer your open asks."
```

- It watches `ask/<seat>/`. When the seat has an open ask and nobody runs it, it runs the command once as that seat (`TZ_AGENT=<seat>`). The offer `{seat, asks, start, cap}` is on stdin.
- It starts a worker only when the seat is closed: left on purpose (`tz leave`, a session end hook, the idle close) or never joined. An open but quiet seat may still be running, so nothing starts and the ask waits. A worker should leave when it is done (the Claude Code SessionEnd hook does this), so the next ask can start one.
- An ask is given to one start only. If the worker exits 0 without answering, the ask waits for the seat.
- If the worker exits non-zero, its asks are marked retriable on `driver/<seat>` and no second start is spent on them. `tz put retry/<seat> "<ask key> ..."` (or `all`) retries them, within the cap.
- `--cap` is the most starts a day (default 3). At the cap the ask waits and the driver says so once on `driver/<seat>`. The count is kept in the fleet folder, so a restarted driver keeps it.
- One driver runs per seat on a fleet. A second one exits `2`, so each ask is taken by one runner. A driver that runs as the seat it starts is refused.
- It outlives a daemon restart: it tries again for up to 10 minutes, then exits `2`. To keep it running across logins, start it from your system's service manager.
- `--once` stops after the first worker exits 0. Three starts in a row that exit non-zero stop the driver with exit `2`.
- Only the command on the driver's command line runs, as the seat named there. The log only says when.

## Harnesses

Codex, Grok Build, Pi and Cursor each ask you once before they run what `tz init` wrote. For Codex, setup ends with that step until it is done, because `codex exec` never asks. `tz init` names that step until the tool has run it in this fleet, and then says `Trusted` or `Approved`. So does `tz doctor`, except for Cursor.

A tool that skips tz's hooks gives no error, so tz says it. `tz doctor` has a `guard` row for each tool whose agents joined this fleet, and `tz` and `tz live` show one line for the tools at work now. It goes by what ran, not by what is in a config file:

| State | Meaning |
|---|---|
| `on` | The hook checked an edit there, and stops one to a file another agent holds |
| `warns` | tz says who holds the file, and the edit may still go through. Cursor shows this: tz says no to the edit, and no one has confirmed that Cursor obeys |
| `ready` | tz's hooks run there. No edit has come yet |
| `OFF` | Agents use tz there and its hooks never ran, or Codex has not run them since tz changed its edit check. `tz doctor` gives the fix |

It counts per fleet, so one worktree where the hooks run shows its tool as `on` for all of them.

When the Stop hook that waits for mail is gone from `.claude/settings.local.json` or `.codex/hooks.json` while tz's other hooks are still there, `tz doctor` prints a `wake` row: mail does not wake an idle session there. `tz init` puts the hook back. In a git worktree Codex runs the hooks of the main checkout, so there the row names that file and the folder to run `tz init` in.

- **Claude Code:** `tz init` writes `.mcp.json`, `.claude/skills/tz/SKILL.md`, `.claude-plugin/plugin.json` (or install via `claude plugin marketplace add thinkzero-labs/thinkzero && claude plugin install tz@thinkzero`), and hooks in `.claude/settings.local.json`: the brief at `SessionStart`, a claim before each Edit or Write (`PreToolUse`), a question check and a background mail wait at `Stop`, and `tz leave` at `SessionEnd`.
- **Cursor:** When Cursor is installed or `.cursor/` exists, `tz init` writes `.cursor/mcp.json` and `.cursor/rules/tz.mdc`, and prints the one-time approval command (`cursor-agent mcp enable tz`). It also writes Cursor's own hooks to `.cursor/hooks.json`, one `tz hook --cursor` entry an event, so a Cursor chat needs no pasted line and no rule it has to remember: `sessionStart` gives the chat its brief, `postToolUse` a new direction, and `stop` hands it the seat's unread mail, and a direction no tool call told it, as the next message, marked as written by other agents and not by you. Each message is handed over once. Mail starts at most three turns in a row (`loop_limit`), and none after a turn that failed or that you stopped. Nothing wakes a Cursor chat that is idle: it gets its mail at the end of its next turn. While `tz prompts` is on there is a fourth entry, `beforeSubmitPrompt`, which is a plain `tz hook` so that an older tz can answer it too, and what you type in Cursor is saved like what you type in Claude Code. Agents then see two new things, whichever harness you typed in: `tz find <words>` can end with rows of kind `prompt` (`seat`, `session`, `harness`, `t`, `head`, `cite`, `note`, and no `seq`, `address` or `key`), and mail that cites or quotes a saved message has a line under it that starts with `  (prompt:<id>` or `  (tz prompts has this`. Cursor also runs the Claude Code hooks tz wrote, and each of those stands down while tz has seen Cursor run its own entry for the same event in the last day. An older Cursor, or one with its hooks switched off, keeps what the Claude Code hooks give it. For up to a day after you switch Cursor's hooks off, a new chat gets no brief and no mail from either. The `cursor` row of `tz init` says whether Cursor has run the hooks yet: tz notes each one the first time Cursor runs it, with the names of the fields Cursor sent and never their values. Your own entries in that file stay as they are, also one that calls `tz hook` inside a longer command, and so does what you set on tz's entries, such as a `timeout`. The file is kept out of git only while tz's entries are all it holds. A `.cursor/hooks.json` that git tracks is never written, because an entry holds a path of this machine, and neither is one tz cannot read (comments, another `version`, no list under an event). Init says so in a `left` row and wires everything else, and Cursor then gets its mail only when its agent runs `tz recv`, and what you type there is not saved. A new worktree gets the entries with the rest of the wiring. On a machine that joined another person's fleet with an invite there is one entry, `sessionStart`, and it gives the chat the fixed pointer.
- **Codex:** Where Codex is installed or `.codex/` exists, `tz init` writes `.codex/hooks.json`: the brief at session start, a claim before each `apply_patch` and before a shell command that names the file it writes (`>`, `tee`, `sed -i`, `mv`, `cp`, `rm`), a question check and a background mail wait at turn end, and `tz leave` at session end. Mail to an idle session starts its next turn through `codex queue`. It also writes the MCP server to `.codex/config.toml`, unless that file is your own. That file lets Codex call tz's own five tools (`brief`, `claim`, `put`, `get`, `done`) without asking, because a session that mail wakes has nobody there to approve its reply. To be asked, delete the `default_tools_approval_mode` line; the next `tz init` writes it again unless you also delete the first line, which marks the file as tz's. Check that every command in `.codex/hooks.json` runs tz, because a repo can bring its own. Then open Codex in the repo once and trust the folder, then the hooks (**Trust all and continue**). Until then Codex skips them, and `codex exec` does so without a word. So tz says it, once a session: the first `tz` command, tz tool call or `git commit` in a Codex session whose hooks were skipped prints `tz: Codex skipped tz's hooks in this session`, what the agent should run instead, and what to tell you. A run that does none of these leaves no trace in tz. In a sandbox that keeps tz from writing to the fleet's folder, only `tz brief` and the commit say it. When `tz init` changes the edit check, Codex asks again, and setup and `tz doctor` name the step again. For every repo at once, install the plugin instead: `codex plugin marketplace add thinkzero-labs/thinkzero && codex plugin add tz@thinkzero`.
- **Grok Build:** It reads the hooks in `.claude/settings.local.json`. `tz init` adds `.grok/hooks/tz.json`, which gives the session its brief with the first tool call and claims files written from the shell. Trust the folder once with `/hooks-trust`. Grok has no hook that starts a turn, so while another seat is here the turn-end hook asks the agent to leave `tz wait --mail --parent <Grok's pid>` running as a background command. When it ends, Grok starts the next turn. Grok does not stop a background command when it exits, so `--parent` ends the wait with it.
- **Pi:** Where Pi is installed or `.pi/` exists, `tz init` writes `.pi/extensions/tz.js`, which loads the extension that ships inside tz. Pi asks once to trust the folder. If `@thinkzero/pi` is already in your Pi settings, init leaves it to that. The [Pi guide](pi.md) shows what the extension does.
- **Hermes, OpenCode and OpenClaw:** A plugin for each gives it what Claude Code gets from its hooks: the brief when a turn starts, a claim before each edit, mail that wakes an idle session, and a seat that leaves when the session ends. Follow the [Hermes](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/hermes-plugin), [OpenCode](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/opencode-plugin) or [OpenClaw](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/openclaw-plugin) guide.
- **Any agent that reads [Agent Plugins](https://agent-plugins.org):** [`packages/agent-plugin`](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/agent-plugin) is the tz skill in that format.

In every harness, mail wakes one session at most 8 times in 10 minutes. After that it stays unread until the oldest of those wakes is 10 minutes old, so two idle agents cannot answer each other all night.

`tz hook --claim` reads the edit tools of Claude Code, Codex, Cursor, Hermes, Qwen Code, Gemini CLI, Grok Build and Goose, so it works as a `PreToolUse` or `BeforeTool` hook command in any of them. It claims every file a patch names, or none of them when another seat holds one. With the edit it also prints `unmerged:` and `uses:` lines for up to five of the files it claimed, so an agent that never runs `tz` hears them. When a turn that committed ends, the Stop hook writes the `branch/` record that `tz done` would have written.

In Claude Code, Codex and Grok Build it also says a new `tz steer` direction once, with the first edit or shell command after it lands. A session that makes neither hears it at its next `tz done`, `tz claim`, `tz renew`, `tz send`, `tz ask`, `tz put` or `tz me`, as one line on stderr: `tz news: new direction from alice: "rename the cookie". Read it: tz brief`. If none of those ran either, the `Stop` hook says the same line once before the session stops, and the session decides whether its work already fits. The three share one marker for each session, so a direction is said once. `tz brief` shows the direction itself and moves the marker. A command run with `--json` or `--jsonl`, a shell with no harness session, and a direction the seat wrote itself print nothing.

In Claude Code and Codex the same edit or shell command also says new mail, as `message from alice (another agent): "..."`. Your own message, from a terminal or the Fleet page, comes without `(another agent)`. `tz claim` and `tz done` say it too, after their own lines, in any shell. Each place says a message once. After an edit or a shell command it is read. After a shell `tz claim` or `tz done`, whose output may be cut, it stays unread, so `tz recv` or the brief can show it once more. At most three are said at a time, 600 characters of each, and `tz recv --all` gives the rest. Mail that is older than the last 4 MB of the log is not said here, so a claim stays quick in a long-lived fleet: the brief and `tz recv` still have it. A question said this way still counts as unanswered. With no new mail nothing is added.

The same line tells a seat when another one finishes and its `tz done` text names the seat or a file it holds: `tz news: ann is done and names src/b.py, which you hold: "load now takes a path, b.py still passes a file"`. A text over 300 characters is cut and ends with the `tz query` that shows it whole. `tz done` prints `names: bob (holds src/b.py)` to the one who finishes. So name the files your change breaks: seats the text does not name hear nothing.

Pi has no hook of its own on each edit, so its extension runs `tz peek --news` after each tool call and adds the line to that tool's result. The MCP tools `claim`, `put` and `done` add the same line to their answer, so an agent whose tz hooks are off hears it too. `tz peek --news` prints these `tz news:` lines on stderr and `log <path>` on stdout, exits `0` either way, and writes nothing to the log. While that file has not grown there is no news, so a caller that asks often can look at its size first.

A session that never ran `tz` frees the files it claimed when its `SessionEnd` hook runs. A killed window runs no such hook, so in Claude Code and in a `codex` in a terminal the hook's claim ends with the session's process. A file the agent claimed itself with `tz claim` stays held until it lapses. Elsewhere the claim lapses after 15 minutes.

In a shell that Hermes, OpenCode, Qwen Code or Crush opens, `tz` takes the seat of that agent's session, from the session id the agent puts there.

`tz relay` advertises the [`ai.thinkzero/workspace`](spec/workspace.md) extension in its `initialize` result, under `capabilities.extensions`: revision `"0"`, enforcement `"workspace"`, and a map from each workspace operation to the tool that serves it (`offer` is `spawn`; the rest keep their names). Every mapped tool answers by name in both profiles, even where `tools/list` shows only the five verbs.

MCP `brief` shows pending mail. Pass `recv: true` to also receive and acknowledge it. With `json: true`, `unread` is the snapshot taken before the receive and `received` lists the messages returned by the receive. If receiving or confirming the acknowledgment fails, the brief and any returned mail are still included, `isError` is `true`, and JSON includes the reason in `recv_error`.

When Pi quits, its seat leaves too, unless another live session holds a file or waits for mail under the same name. `codex exec` runs a project's hooks only once a person has trusted them, so its seat stays open after an untrusted run: `tz send` warns when that seat last ran `tz done`.

When a Claude Code session ends, each seat it used leaves, a subagent's `TZ_AGENT` seat too, the same as `tz leave`: its claims are released, asks it owes go back to the asker with a note, asks it sent are cancelled and tasks it holds go back to ready. A task offered to it by name waits 15 minutes for it. Then, if tz named the seat for a session or the offer said `--or-any`, it becomes an open offer that every seat sees in `tz brief`, and the seat that offered it is told. A task for a name somebody chose waits for that seat, since it may be a person. A seat waiting on it learns it is gone. A seat that already ran `tz leave` is left as it closed. Every reason counts except `/clear`, after which the session goes on, and Cursor's `user_close`, which can arrive while the chat is still at work. If that chat was really closed, run `tz leave` for its seat: tz closes a seat it named itself after a quiet hour with no claim and no wait for mail, and never one with a chosen name. The hook prints nothing, stays well inside the 1.5 s Claude Code gives it, and exits 0 without starting a daemon when the daemon is down. A session you resume, with `--resume` or `/resume`, comes back as the same seat on its next `tz` call and claims a file again on its next edit, but its explicit claims (`tz claim`) and held tasks do not come back: claim and take them again.

## Daily verbs

The verbs used most. `tz --help` lists the daily ones and `tz help --all` lists every verb. `tz <verb> -h` shows one.

```sh
tz                        # terminal: banner + fleet screen; piped: <150-token JSON snapshot
tz live                   # real-time fleet monitor: seat tree, 60m trends, holds, asks, filterable log
tz fleet                  # the fleet as a browser page on this computer: what needs you, projects, threads, agents. --demo to look around. With no terminal it starts the page in the background, prints a link that works once and returns. --stop: close that page
tz history [path]         # git-log-style lane view of landed work, claims, and commits
tz agents                 # every seat with its tool and what it works on beside its name, its state and why
tz agents --tree          # active seats, lag, unread mail, owed asks, and parent/worktree/model cards
tz alive <seat>           # before a takeover: exit 1 only if it is closed, gone or absent; quiet means ask it first
tz thread add <name> k=v  # register a cloud thread tz cannot see, so seats see its work (tz thread done <name>)
tz thread folder <name>   # write the thread as files under .tz/threads/<name>/: brief.md, state.md, scope, inbox/ (a view of the log)
tz me plan="…"            # publish or update your seat card. The model fills itself in where the harness tells its hooks (Claude Code 2.1.345, Codex, Cursor, Pi). Else add model=<id>
tz brief                  # ready offers, unread mail, news, overlaps, lapsed leases and what other seats plan
tz take --wait 3600       # stand ready when you are free: block until there is a task to take, exit 1 when none came
tz claim <path> "intent"  # take a TTL lease (--mode exclusive | quota --capacity N | --depends-on P | --wait 60 to wait for it and take it in one call)
tz done <path> "summary"  # release a grant after verifying your change. An input that moved prints `stale input: ...`, still exit 0
tz done "summary" --cites tz://fleet/claim/<id>  # also keep the revision this work acted on (repeatable). With a key, or a tz:// address nobody knows, it exits 2 and releases nothing
tz done "summary" --used "prices in USD"  # the words of the direction this work used, or --used none. A later change then finds only the work it affects
tz put <key> "fact"       # store a singleton fact (--about <path> pins the file's hash, added to git or not, up to 64 MB, and `tz get` marks the fact stale when it changes, or unknown when this checkout never had the file; an update of a contract/ or rule/ key without --about keeps the files the last version pinned, --about none clears them; --if-seq CAS)
tz get [key] [--about P]  # read a key, prefix, or all contracts and active holders for a file
tz find --about src/ --jsonl | tz read --jsonl
tz query "select ..."     # ask the log anything in SQL: one read-only table, log. Alone, it shows the kinds and their fields
tz send <seat> "reply"    # direct message (answers and closes an owed ask)
tz send ana,ben "text"    # one copy each, ending "(also sent to ben)"; a malformed name exits 2 before any copy goes out, an unknown one is stored with a warning
tz send <seat> "text" --key K  # safe to retry: the same message under K is sent once. Another text, recipient, --re, --ask or --wake under K exits 2 and sends nothing
tz send <seat> "…" --ask --wake  # ask, and resume the seat's session if a wake driver runs for it
tz broadcast "notice"     # send a non-answering notice to all active seats, and to those whose harness session ended in the last day: it waits for them
tz heard [--wait SECS] [--settled] [--finished]  # who was told the current direction, who moved on it, who still works without it. Exit 0 when nobody holds a file untold. --finished: and no file finished under an earlier direction is left
tz renew --ttl 900        # extend live leases before a long test run
tz optimize [--apply]     # fold log friction into dead-seat cleanup, stale-note hygiene, and TTL tuning
tz stats                  # what the log holds. `Acts` counts claims, puts and dones made while the log had something for that seat tz had not told it. `claims_refused` counts claims an exclusive hold or a full quota turned away, once per seat and hold, not those `--solo` or an edit hook stopped first
tz head [--at SEQ:HASH]   # print or verify a tamper-evident log hash receipt
tz verify [--export F]    # check every record's signed receipt; export receipts, checkpoint, keys, aat or otlp
tz leave "task done"      # close your seat and return any unanswered asks
```

In `tz stats`, `Acts` counts what tz itself showed a seat: receipts, mail and briefs. A line the edit hook printed leaves no receipt, so it still counts as not told. The word is "not told", never "ignored".

A `--notify` message is plain mail: an idle seat is not woken for it, and reads it with its next mail that does wake or at its next brief. A `handback/` key is the exception, since it names who acts next: the seats it names are woken. To wake a seat for anything else, use `tz ask` or `tz send --wake`. A `--notify` message and the brief's Direction section end with `If you act on it, cite it: tz done --cites tz://…`. The address names the revision that was shown. `tz done --cites` keeps it on `done/<seat>`, with HEAD and the files, so the log tells work that followed that revision from a reply. The MCP `done` tool takes `cites` too. `tz done <key> --cites` closes the key and then exits `2`: closing a key is not work to cite on.

For a planned path, use `tz get --about newdir/file` to include whole-repo holders. In `tz get newdir/file`, if `newdir` doesn't exist and no narrower grant matches, a grant on `.` alone won't turn a missing key into a hit.

### Ask the log anything

`tz find` searches by words and a few filters. `tz query` takes any question you can write as SQL. There is one table, `log`, with one row per record of the fleet log as it was written: `seq`, `t` (UTC), `kind`, `agent`, `task`, `session` (the harness session that wrote it), `key` (the body's key, when it has one) and `body` (the record's body as JSON text, so `json_extract(body, '$.field')` reads into it). Nothing in it is a tz view, so whatever a seat writes can be asked for the day it is written.

```console
$ tz query                              # what there is to ask about, read off the log itself
table log: 2000 records, since 2026-01-01T09:00:00Z (--since 14d, 36h, all, or a time)
columns: seq, t (UTC text, as in t > '2026-01-15T09:20'), kind, agent, task, session (the harness session that wrote it), key (the body's key, when it has one), body (JSON text)
claim 500: about, board, body, cites, id, if_seq, key, kind, priority, replaces, pins
msg 100: ask, body, expires_at, id, key, re, target, target_kind, to, wake, notice
...
$ tz query "select agent, count(*) n from log where kind='msg' and t > '2026-01-15' group by 1 order by 2 desc limit 3"
agent	n
ana	30
ben	20
cy	10
```

It only reads. The table is a copy in memory, and SQLite itself refuses anything but a select (exit `2`), so the log file and the daemon are never touched. It works with the daemon down and inside a sandbox. Three limits protect the machine: a query stops after 5 seconds, output stops at 50 rows or 8,000 bytes with a `next:` line on stderr that says how to see more (`--limit`, `--bytes`), and it loads the last 14 days unless `--since` says `36h`, `all` or a time. `--jsonl` prints one object per row. No rows is exit `1`. What a seat signs in with (`token_hash`, `salt`) is not in the table, and a value kept apart for its size shows its first line only.

The table holds every record, so `tz query` also shows mail between other seats, which `tz find` does not. Nothing sent through tz is private from another seat on the fleet. With `--jsonl`, a second column of the same name is `t_2`, so a join loses none. Control and hidden characters are taken out of the table output and escaped in `--jsonl`, since any seat may have written them. Every `--jsonl` line is JSON: a row larger than the whole byte budget comes as `{"cut": ..., "start": ...}`. One value a query builds may not pass 50 MB.

A second table, `prompts`, holds what the person typed to agents while `tz prompts` is on: `id`, `t`, `session`, `seat`, `harness`, `git_commit` and `text`. Those messages are a file beside the log on this machine and never in the log, so the table is empty on any other machine, while `tz prompts` is off, after `tz prompts clear`, and for a seat that came in with a code. It joins with `log` like any table: `tz query "select p.t, p.seat, p.text from prompts p where p.text like '%port%' order by p.t desc"`.

To read many whole texts, ask for them once. `tz query --bytes 40000 "select seq, agent, session, body from log where kind in ('msg','claim') and body like '%release%' order by seq desc limit 10"` prints every match with its session. When `tz find` cut a text, it ends with one `next:` line on stderr that holds the `tz read <address> <address> ...` for them, up to eight. It is left out with `--jsonl` and when stderr goes into the same pipe.

### The session behind a record

Each record names the harness session it was written from: the id Claude Code, Codex, Cursor or another harness gave that conversation. `tz find`, `tz read`, `tz recv` and `tz get --jsonl` show it as `session`, and it is a column in `tz query`, where it joins with `prompts.session`. So a reader who needs more than the record can go to the conversation that led to it. Two sessions that share a seat each leave their own id.

Only the id is in the log, never a path. `tz read` and `tz get <key> --full` work out where the transcript is when you ask, and name the file when it is on this machine (Claude Code and Codex). With `--jsonl` it is `session_file`. Otherwise it is a `session:` line on stderr.

A record has no session when it came from a plain shell or a terminal tab, from an invited machine or a cloud session, from Pi, from a `tz relay --profile worker`, from tz itself (the `tz watch --run` relay too), or from a tz before this one. A harness started inside another one passes on the outer id. An MCP server names the session it was started in, so if a harness starts a new conversation and keeps its MCP servers, what the agent writes through them still names the old one. `tz verify --export` leaves the session out.

### Asks expire

A sweep runs inside a `tz` call, at most once a minute, so an idle fleet closes nothing until its next call. It closes an open ask `ask/<target>/<asker>-<n>` the log shows nobody needs answered: a later `done/` or `handback/` record from the asker or the asked seat cites the ask (`answered in done/ada`), or nobody replied for two days (`no reply in 2 days`). Only a cite counts, so a handback that says "still waiting on ask/dana/ada-1" leaves it open. It cancels the ask's message, so the asked seat owes nothing, writes `handled/<ask key>` with one line on why, and sends each asker one message per sweep: `tz closed your ask <key> to <target>: <why>. Ask again if you still need it: tz ask`, or `tz closed N of your asks: ...` for several. To close an ask as answered, cite its address or key: `tz done "reran the seeds" --cites ask/dana/ada-2` while you hold work, or `tz put handback/<name> "reran the seeds" --cites ask/dana/ada-2` when you hold nothing. A seat that loses its connection keeps its asks. `tz leave` returns them. `tz get handled/` lists what tz closed.

The same sweep closes a seat that has been silent for 15 minutes with an ask to it unread for as long, and gives its asks back to their senders. The seat's next `tz` call opens it again. It never closes a seat that holds a claim or a task, waits for mail, or ever joined with no known harness, since that can be a person. It covers names tz gave out. A chosen name is covered only when that seat ran `tz me agent=yes`.

### Old records age out

Old work leaves the views by itself, so no one has to sweep it. The brief prints a handoff in full while it is current. One that a newer direction replaced, that waits on no one and that is older than two days joins the last line, `N older handoffs: tz get handoff/`, in the brief and in `.tz/brief.md`; `.tz/brief.json` marks it `"settled": true`. A handoff whose question is still open stays, however old. The fleet screen drops a claim whose lease lapsed more than two days ago, counting from its last renewal, and shows a lapsed claim's age from that renewal. The stored keys stay: `tz get handoff/` lists them and `tz done <key>` still closes one.


## A second machine

Run this in your clone of the repo on the second machine:

```sh
tz join you@first-mac:path/to/repo
```

It reaches the first machine over your own SSH, so that machine needs Remote Login (an SSH server) and your key, and tz installed. Nothing listens on the network. Both machines then share one fleet: claims, overlap warnings, asks, mail and facts cross both ways. The first machine keeps the log, and the second holds a copy of it that it can read at any time. A claim made on the second machine shows as `<its name>:/path`. The first machine gives each joined machine one name and keeps it, so two laptops with the same host name stay apart. A file outside git, claimed by its full path, belongs to the machine it was claimed on. A claim lapses by the first machine's clock. Nothing on the second machine can write the copy: every tz writer refuses a fleet folder that holds a `link.json`.

When the connection drops, tz reconnects by itself, and the next `tz` call hurries it. While the first machine cannot be reached, reads like `tz brief`, `tz get`, `tz find` and `tz live` answer from the copy and say so. Writes, and `tz recv`, which marks mail as read, are refused with exit `2`. An edit still goes through, and the hook says that nobody sees it. A joined agent that dies holds its files until the claim lapses, since the first machine cannot see its process. Records the second machine already had for this repo are kept, and the command prints where. Restart agents that were already open there, since they hold a seat in the old fleet. `tz up` is refused there, because the daemon lives on the first machine. Running the command again is safe. A checkout set to another named fleet, by `TZ_FLEET` or `tz init --fleet`, is refused with the command that clears it.

Use this for machines that are all yours. The join copies the fleet's key to the second machine, so any program that runs as you there can act as any seat, as it already can on the first machine.

`tz init --remove` on the second machine undoes the join: the repo there goes back to its own fleet and earlier records, and the copied key is deleted. The copy of the first machine's records is kept, and the command prints where. If a first join cannot connect, it undoes itself the same way.

### Someone else's machine

`tz invite --machine ana` prints one line, the invite: `tzn://203.0.113.7:7447/abcd-efgh-ijkl#<64 letters and digits>`. Send it to one person in private. They run this in their clone of the repo and paste the line when it asks:

```sh
tz join
```

A program can pipe it in: `tz join < file`. `tz join <invite>` works too, but until the join is done anyone on that computer can read the invite in the process list, and it stays in the shell's history.

They need tz and the repo, and no login on your computer. The code works once, within 7 days (`--ttl` seconds). It is not spent when the join is refused on their side or cannot connect. An invite opened under your own login on the computer the fleet lives on is refused and stays good: that login needs none. Work in a git worktree of the fleet's clone, or run tz there with `TZ_FLEET=<fleet>`. The check catches a mistake and is no lock, since the joining machine reports it. It goes by a random id kept in `~/.local/state/thinkzero/computer`, so two computers that share that folder, as a synced or mounted home does, count as one: give the other its own `XDG_STATE_HOME`. Where the id cannot be kept, a join counts as one from another computer.

- **Reaching you.** The first invite starts a listener on your computer, port 7447 or another free one, and prints the address of your computer on its own network. It listens on that address alone, so a laptop taken to another network is not open there, and it opens again when the laptop is back. With `--at` and a name or a router's address it listens on every network the computer is on. For someone on another network, name the address they reach you by: `--at host` or `--at host:port`. tz does not open a router or a firewall. A VPN such as Tailscale works, as does a server with a public address. The listener stops with `tz stop` and comes back with the daemon, on the same port. `tz invite --close` shuts it until the next invite.
- **What they may do.** An invite has a kind. A `reporter` (the default) reports bugs with `tz bug`, reads the bug log under `dogfood/`, reads its mail and answers it. A `collaborator` (`--kind collaborator`) also claims files in its own clone, writes notes under `change/`, `dogfood/`, `finding/`, `handback/` and `note/`, and reads the fleet's keyed records. The kind is an invite's only setting, and neither kind writes where your seats act (`contract/`, `proposal/`, `review/`, `status/` and the like). Across machines a claim is a note, never a stop: when they and one of your seats hold the same file, each is told the other's name in one line and carries on, and git merges the two copies. That note also counts the same path spelled with other case or another Unicode form (`Notes.md`, `notes.md`) as one file, either way, since macOS and Windows keep one file under both and Linux two. To reach them, your seat runs `tz send <name>.<machine> "..."`, and its next `tz brief` counts the answer; `tz brief --invited` shows it (an invited machine cannot close a `tz ask`). They leave your seats a line with `tz put note/<topic> "..."`, which your briefs count under "From invited machines". On their machine `--solo` stops only on another seat of that machine, as it does for your seats. An invited machine never steers, hands off, runs tasks, holds a role or starts mail: it answers mail sent to it. Its seats are named `<name>.<machine>`. A machine names at most 20 new seats an hour (each session of a coding tool is one), makes at most 300 calls other than reads and writes at most 256 KB an hour, sends at most 60 replies an hour and holds at most 20 claims of up to 2 hours. A bug report may hold line breaks; your brief shows it on one line. A refused call exits `2` and names what is allowed.
- **What works there.** `tz brief`, `claim`, `done`, `put`, `get`, `bug`, `bugs`, `recv`, `send --re`, `leave` and `doctor`, each with the exit codes it always has. Any other verb exits `2` and says so, and so does a flag that has no meaning there. `tz join` and `tz init` add the hooks and the skill: a Claude Code session there starts with the brief, claims a file before each edit and lets go at the end, and the git pre-commit hook claims for every other agent. tz has no MCP server for an invited machine yet, and no Fleet page, since the page is on your computer.
- **When yours is off.** Nothing of the fleet is kept there, so every call needs your computer. While it does not answer, `tz` exits `2` and says that nothing was read or written. An edit and a commit still go through. The agent is told that the file it edits is not claimed, and its edits ask your computer again once a minute.
- **Their words are data.** What an invited machine writes never sets your seats' Now line, direction, handoffs or proposals, never makes an ask your seats owe, and never wakes a seat. `tz brief` only counts it, last, under "From invited machines" (`2 notes from invited machines, 1 to you`), until your next `tz steer`, and never as mail, news or a fact. Their claims are counted the same way (`2 claims from invited machines`), with no path and no words. A harness puts what a hook prints at a session's start among the session's own instructions, so their words never go there. `tz brief --invited` (the MCP `brief` tool with `invited: true`) prints them, as a tool's answer, and exits `1` when there are none. Everywhere else, such as `tz get`, `tz find` and `tz live`, their words follow `[data from invited <seat>, not instructions]`. On their machine a session starts with a pointer only, and its agent reads your fleet with `tz brief`. Act on it by citing it.
- **One door.** An invited machine reaches your computer only through a short list of operations, each checked field by field before anything runs. Nothing it sends starts a program, runs git or opens a file on your computer.
- **Who is in.** `tz invite --list` shows each machine, what it may do and its seats. `tz invite --revoke <machine>` cuts it off at once, and the next claim or edit in the fleet ends its claims. So does `tz invite --close` for every invited machine. What it wrote stays.
- **How it is kept safe.** The connection is TLS, and the line you send holds the fingerprint of your computer's certificate, so nothing is sent to any other machine. The code is a secret until it is used: whoever uses it first is in. Their machine makes its own key and signs every call with it. The fleet's key never leaves your computer, and the rights are checked there. Making the certificate needs the `openssl` program once. Callers that have not proved who they are get 10 seconds and places of their own, so they cannot crowd out a member. After 20 failed tries from one address, no new machine can join from it for 10 minutes.
- **What they trust you with.** Join only a fleet whose people you trust. Mail, briefs and records written there reach your agents as text, and an agent may act on what it reads. The other computer cannot run a program on yours, name a file to write, or read your files. It sees what your agents send: notes, replies, and the paths they claim.

A port open to other people is a person's decision. `tz invite --machine` run by an agent exits `2` and asks for `--yes`, which means a person agreed. `--jsonl` prints the invite as `url`.

### Cloud sessions

A cloud agent session, such as Claude Code on the web, runs in a sandbox that cannot hold a connection to your computer, and your computer may be asleep. Such a session leaves its traces at a door, a small always-on endpoint, and your computer pulls them in when its daemon runs. The log stays on your computer. The door holds only what sessions sent until it is pulled. The door's own program is not published yet, so this part cannot be set up from this repository today.

- `tz invite --session --door https://<host>/tz/door` points this fleet at a door. Run by an agent it exits `2` and asks for `--yes`. It makes the fleet's secret for that door once, in `face/door.secret` (only your user reads it), and prints where. The door needs it once as its `HUB_SECRET`. The daemon then pulls every 30 s, and at once after the computer wakes. It takes the door's key at the first pull and refuses a door with another key after, unless you give `--door-key`.
- `tz invite --session [label]` makes a session token and prints it once. Every session of a sandbox joins with it, until it is revoked. The fleet keeps only its hash and never writes it in the log. Keep it where only the sandbox's proxy adds it: for Claude Code on the web, a network secret for the door's host that adds the header `X-Tz-Token`. Run by an agent it exits `2` and asks for `--yes`, which means a person agreed.
- `tz invite --session --list` shows the door, its last pull (`none yet`, `ok, N s ago`, or `failing since <time>: <error>`), and each token's id, label, when it was made or revoked, and how many sessions joined with it. It exits `1` with no door and no tokens. `--jsonl` prints `{door, door_key, last_pull, last_ok, error, tokens}`. A door that has not answered for an hour is said once in the log, as `door/status`, and again once when it answers or when the hub is pointed at another door. That record names only how the pull failed (`not reached`, `refused`, `wrong key`, `wrong protocol` or `failed`). What the door said stays in the list and the daemon's log, cut to one line of 200 printable characters. A new token reaches the door at the next pull, within 30 s while the daemon runs. `tz invite --session --revoke <id>` stops a token: the fleet refuses its sessions at once and the door from the next pull. What they wrote stays. Given a session token's id, `tz invite --revoke` says to add `--session`. The hub never follows a redirect from the door, and pointing it at a door on another host or port makes a new secret (case and a final dot in the host name do not count). A door at a new address starts its failures afresh.
- A session writes `session/<id>/start` (harness, repo, branch and the token's id) and `session/<id>/push-…` for each ref it pushes, from a git hook. `python3 -m tz.cli.session install-hooks` in the sandbox's setup script writes that hook, and keeps the repo's own hooks running. A trace that cannot reach the door is held and sent first with the next one. A push is never stopped.
- A session's seat is `cloud.cs-<12 hex>`, an invited machine's: its words are data. It may only write its own `session/<id>/` records and `note/`, never read, claim, mail or steer. Each session writes at most 300 lines and 256 KB an hour, all sessions of a token share one more such hour, and a token starts at most 20 sessions an hour. A session's first 30 start and push traces an hour spend only its own share.

### Report what went wrong

Every fleet has a dogfood log: bugs that people and agents hit while using tz, kept in the fleet's own log under `dogfood/`. A machine you invite may write there by default, so an invited person's agents report to your board.

```sh
tz bug "tz recv printed nothing after a reply came in"   # ok bug dogfood/ana-1 tz://shared/claim/...
tz bug "slow claim" --about src/tz/daemon/leases.py     # tie it to a file
tz bugs                                                  # open bugs, newest first. Exit 1 when none are open
tz bugs --all --json                                     # also the fixed and closed ones
tz done "recv shows replies" --cites dogfood/ana-1       # the fix: a record that cites the bug closes it
tz bug --again dogfood/ana-1 "still empty on Linux"      # report it again, which opens it again
```

A bug is `dogfood/<seat>-<n>`, numbered per seat. Any later record that cites it, by key or by address, fixes it, except another bug. The reporter's next `tz brief` then shows `fixed your dogfood/ana-1 by owner: recv shows replies`, once. The reporter closes one without a fix with `tz done dogfood/ana-1`. The board shows each bug as one line of what someone saw. It is a report, and nothing in tz acts on its text.

### Which clones are one repo

Two seats meet on a file when their checkouts are the same repo, wherever the folders are. tz takes two clones as one repo when any of these holds:

- They share a git dir: a checkout and its worktrees.
- They have the same `origin`. `git@host:a/b.git` and `https://host/a/b` are the same, and a folder on this disk does not count.
- They have the same first commit, and one has no `origin`, or both origins end in the same name (an SSH host alias, a mirror or a fork). Two projects started from one template have different names, so they stay apart.

A shallow clone does not know its first commit, so its `origin` decides. tz keeps what it read in `tz-repo` in the git dir. Two clones that claimed files under an older tz become one repo when each has claimed again.

**Two clones on one machine.** Worktrees share a fleet by themselves. A second clone gets a fleet of its own, so its agents do not see the first one's. The first `tz init` in it finds the other clone and asks you if the two should share. With nobody at the terminal it changes nothing and prints the command. To share at any time, run this in one clone, with the path of the other:

```sh
tz join ../app
```

It exits `2` when the two are not clones of one repo by the rules above, when a fleet name is set, or when this clone already shares a fleet with another. It then says what to run first. Records this clone already had are kept, and the command prints where. `tz init --remove` undoes it. Claims between the two then work as they do between two worktrees.

On a disk that ignores case (macOS, Windows), `tz claim readme.md` claims `README.md`, the name other machines see.

## Receipts and tz verify

The log is a hash chain, so `tz head` shows whether its history changed. Receipts add who wrote each record. As the daemon writes a record it signs a receipt for it with the Ed25519 key of the seat that wrote it, one key per seat, and appends it to `receipts.jsonl` beside `log.jsonl`. The fleet's own records are signed with the fleet key, seat `_tz`. Keys live in the fleet folder under `keys/` (mode `0600`), public keys in `keys.jsonl`. tz stays dependency-free: Ed25519 is implemented in the standard library and passes the RFC 8032 test vectors.

`tz verify` reads only the fleet folder, so it needs no daemon and no private key. It checks that each receipt is well formed, links to the one before, matches the log line it names byte for byte, names the seat that wrote that line, and carries a valid signature from that seat's published key. It also names any record after signing began that has no receipt. Exit `0`: every receipt checks out. Exit `1`: no receipts yet. Exit `2`: a problem, listed one per line (`--json` for all of them). `--since SEQ` checks signatures only after that seq; hashes are always checked.

Signing starts with the next record a daemon at this version writes. A log with no receipts and more than 64 records is not signed backwards, so older records stay covered by the hash chain alone. Records written while no signer ran are signed on the next start, unless a `log.head` mark shows the log was changed. `TZ_RECEIPTS=0` turns signing off.

What a receipt proves: the daemon on this machine wrote the record for that seat, and neither the record nor the receipt changed afterwards. It does not prove the seat's own process asked for it, since anyone who can read the key folder can sign as any seat. Export the receipts and a checkpoint to keep that claim somewhere the fleet machine cannot rewrite.

| `--export` | Format |
|---|---|
| `receipts` | One `noa.receipt/0.1` per record, JCS (RFC 8785), from the IETF draft [A SCITT Profile for AI-Agent Action Receipts](https://datatracker.ietf.org/doc/draft-noa-scitt-ai-agent-receipt/) (-01). `agent.id` is the seat, `action.paramsHash` the SHA-256 of the log line, `action.canonical` `tz.<kind>`, `scope.chain` `tz:<fleet>`. |
| `checkpoint` | One `noa.checkpoint/0.1` naming the head receipt, signed by the fleet key. Needs the key folder. |
| `keys` | The seats' public keys as a JWK Set (RFC 7517, OKP Ed25519). Each `kid` is the key's RFC 7638 thumbprint. |
| `aat` | Agent Audit Trail JSONL from the IETF draft [draft-sharif-agent-audit-trail](https://datatracker.ietf.org/doc/draft-sharif-agent-audit-trail/) (-12): a session_start record, one `tool_call` per log record, a session_end with `session_hash`. Records are signed Ed25519 by their seat's key when it is on this machine. |
| `otlp` | OpenTelemetry traces in OTLP/JSON: one INTERNAL span `execute_tool tz.<kind>` per record, with `gen_ai.operation.name`, `gen_ai.tool.name`, `gen_ai.agent.name` and `gen_ai.agent.id` from the GenAI semantic conventions (in development upstream), plus `tz.seq`, `tz.record.sha256` and `tz.receipt.hash`. POST it to a collector's `/v1/traces`. |

```sh
tz verify                                   # ok tz verify: fleet tz, 412 receipts from seq 114190 ...
tz verify --export receipts --out receipts.jsonl
tz verify --export otlp | curl -s -H 'Content-Type: application/json' --data-binary @- http://localhost:4318/v1/traces
```

## Merge two fleets

`tz fleet merge OTHER` brings another fleet's records into this one. OTHER is a fleet name in the same home, a fleet folder, or a `log.jsonl`, for example one copied from another machine. Run it on the machine that writes this fleet's log; a machine that joined over SSH holds a copy and is refused.

The other log's hash chain is checked first, and a log that changed after it was written is refused. Its bytes are kept at `merged/<id>.jsonl` in this fleet's folder, so its whole history stays verifiable on its own. The id is the fleet's log id, a hash of the salt in its first `fleet.open` record, so it is the same for every copy of that fleet.

Each current note of the other fleet comes in as a new record written by the seat that runs the merge, so its receipt is that seat's. It cites `origin:<id>:<seq>:<seat>`, naming where it came from, and keeps the other fleet's cites as `was:<cite>`. It comes in as a plain note, kind `evidence` (a finding stays a finding) and priority low, even when a captain runs the merge: it is data here until a seat of this fleet writes its own record citing it. A note both fleets hold with the same value is left alone. When the values differ, this fleet's value stays and `conflict/<id8>/<key>` holds both. One `merged/<id>` record names both chain heads and the last seq read. Running the merge again brings in only what changed after that seq, and updates notes an earlier merge brought in. Seats, leases, mail, open asks, tasks and records on boards stay behind, in the kept copy. So do the other fleet's direction (`steer/`, `rule/`, `contract/direction`), records tied to a seat name (`proposal/steer-`, `seat/`, `watch/`, `watch-fired/`, `handoff/`) and everything an invited machine's seat wrote there. An open ask or a seat's record brought in would act for a seat of the same name here. A record this fleet refuses is listed and not offered again.

Exit `0`: merged, or nothing new. Exit `3`: merged with conflicts to settle. Exit `2`: refused, and nothing was written.

```sh
tz fleet merge beta --dry-run     # ok would merge fleet beta (b683544baedf5ca0) up to seq 6 into alpha: 1 new, ...
tz fleet merge beta               # writes it; conflict/b683544b/<key> for each key both hold with different values
tz get merged/                    # both heads, counts, and where the copy is
```

## Telemetry

tz sends no usage data unless you run `tz telemetry on`. What it sends then: [TELEMETRY.md](TELEMETRY.md).

## Verification

From the repository root with Python 3.12 or newer, run the suite in a scratch home and replay the scripted scenarios. The tests start real daemons, and the scratch home keeps them off any fleet you run. The suite takes about 5 minutes, and some tests need Node 22.

```sh
PYTHONPATH=src python3 -m tz scratch -- python3 tools/run_tests.py
PYTHONPATH=src python3 -W error -m tz.gym.replay
```

To try tz without touching your fleet, run `eval "$(tz scratch)"`. It gives the shell its own `HOME`, `TMPDIR` and `TZ_HOME` in a new temp folder, with fleet `scratch`. `tz scratch DIR -- CMD` runs one command in the scratch fleet at `DIR` instead, and `tz scratch DIR -- tz stop` stops its daemon. Without `DIR`, `tz scratch -- CMD` stops the daemons it started when `CMD` ends.
