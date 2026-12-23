# Operating a fleet

[World log](ARCHITECTURE.md) · [Connect your tools](#harnesses) · [Commands](#daily-verbs) · [Protocol](PROTOCOL.md)

## Connect two sessions

Run these in the repository you want to share. [Pi](pi.md) has a separate extension and a worked example.

```sh
tz init                      # writes the selected harness settings
tz doctor                    # check which fleet each integration uses
```

The files `tz init` writes (`.mcp.json`, `.claude/settings.local.json`, `.claude/skills/tz/`, `.claude-plugin/plugin.json`, `.cursor/mcp.json`, `.cursor/rules/tz.mdc`, `.codex/hooks.json`, `.codex/config.toml`, `.grok/hooks/tz.json`, `.pi/extensions/tz.js`, and `fleet_program.py` for a named fleet) hold paths on your machine, so init lists them in a marked block of `.git/info/exclude` (`# tz init` to `# /tz init`), which every worktree shares and nobody commits. A path git already tracks stays out of the block, and `tz init --remove` takes the block out. A `fleet_program.py` is code, so `tz init` starts only the one it wrote. Any other it leaves alone and says so: read it, then start the fleet from it with `tz up fleet_program.py -d` before any agent works there, because the first `tz claim` starts a new fleet without it for good. After that tz starts it again by itself while the file stays the same. Init then reads back what it wrote and prints one row per harness: `✓ claude code` (hooks and MCP server), `✓ cursor` (MCP server, with the one-time approval), `✓ codex`, `✓ grok` and `✓ pi` (the files it wrote, and the one-time trust each asks for), `✓ git` (the pre-commit claim check), and `✓ shell` when `tz` is on PATH. A `✗` row ends with `fix:` and the command to run. A stream that cannot print these marks gets `ok`, `x` and `->`. Init ends with the `next` row, which agents to open here, and the `steer` row, `tz steer "what to build"`. The last row, `fleet`, is mission control, the [Fleet page](fleet-page.md) you steer from. The first init of a fleet that a person runs in a terminal starts that page in the background and opens it in the browser. A pipe, an agent, CI, an SSH session, a Linux shell with no display, a scratch fleet, `--no-open` and every later init only print `tz fleet`. The background page stops with `tz stop`, with `tz fleet --stop`, or after 8 hours with nobody looking. `tz init -v` prints every row init has always printed (the folder, daemon, harnesses, join code on a terminal) before the first steps. The short list shows only what is on, what it wired and what to type, and how many lines it has depends on the harnesses found. A second machine joins with [`tz join you@host:path`](#a-second-machine). `tz init` alone gives the same repository a separate fleet there, and a `tz invite` code works only on the machine that made it. A terminal that no agent harness started is you: your seat is your OS user name, the same in every tab, and `tz steer` reads "from <you>". `.tz/brief.md` exists from the first init, saying there is no direction yet; `tz init --remove` drops it while it still says that. A person typing at a terminal that no harness started is one seat, named by their OS user name, and `tz init` lists that name as a captain of a named fleet. A program with no `TZ_AGENT` and no terminal keeps a made-up name. A seat that may not steer has its `tz steer` text kept as a proposal, and a captain accepts it with `tz steer --accept <seat>`. Run from any other seat, `--accept` exits 2 with `tz steer: only a captain (<names>) can accept, and this seat is <seat>. Try: run it from a captain's seat: TZ_AGENT=<captain> tz steer --accept <seat>`.

A worktree made with `git worktree add` after `tz init` is wired like the main checkout. Init writes a git post-checkout hook that copies tz's own entries, and nothing else of yours, into the new folder. A file already there is left alone. If the repository has its own post-checkout hook or sets `core.hooksPath`, init leaves it and says to run `tz init` in each new worktree. Codex, Pi and Claude Code still ask once whether you trust the new folder.

`tz init --remove` in the main checkout also takes tz out of the worktrees. In a worktree it takes tz out of that one only, and leaves the git hooks and the exclude block for the rest. It cleanly restores or removes everything `tz init` wrote, and closes the mission control page if setup left it running. It also undoes a [join to another machine](#a-second-machine). The log stays. Each git repository (including all its `git worktree` checkouts) shares one fleet automatically (`repo-<sha12>`), with a background daemon that starts on demand and exits after 15 idle minutes.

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
overlap: alice is editing src/auth/jwt.py (refresh rotation), active 0s ago, held 0s, lapses in 1m. Wait: tz wait src/auth/jwt.py  Ask: tz ask alice 'are you done with src/auth/jwt.py?'
not exclusive: alice holds src/auth/jwt.py, which meets your claim. It is shared (agent=bob lease=985cb7320b4c4578 ttl=120s). Do not edit those until they are done or say yes
contract/jwt: Use EdDSA
$ echo $?
3
```

The default claim is advisory. Exit 3 can mean Bob received a shared grant and a warning. Pause before editing. For an exclusive grant, have Alice use `--mode exclusive` on the initial claim. A conflicting request is then refused. With the hooks from `tz init`, the seat that claimed a file first goes on editing and committing it. A later seat's edits and commits are stopped until the first runs `tz done` or its claim lapses. If the first seat claims the file again, it gets `note: bob claimed src/auth/jwt.py after you, so you keep it` and exit 0. A claim on one file gives no place in line for the rest of its folder. Programs that bypass the integration can still write the file.

Alice finishes with `tz done src/auth/jwt.py "issuer ready"`. Bob can inspect the contract, wait or ask a question. Release any advisory grant with `tz done src/auth/jwt.py "reviewed"` when finished.

```sh
tz wait src/auth/jwt.py                 # unblocks as soon as alice releases or lapses
tz ask alice "done with jwt.py?"        # owed until alice replies
tz recv --wait 60                       # read incoming mail and answers
tz wait rep/17/ --for a,b,c --value clean  # a team barrier: until rep/17/a, b and c all say clean
```

**An ask that waits on a yes** can say what the yes allows: `tz ask dana "Push wake-notice and open its PR?" --kind push --recommend "Push and open the PR" --undo "delete the branch on origin"`. `--kind` is one of `push`, `merge`, `local`, `deploy`, `release`, `spend` or `choice`. Any other value exits `2` and sends nothing. The three ride as the last lines of the question, after a blank line and in this order: `kind: push`, `recommend: ...`, `undo: ...`, each one line of at most 240 characters. Leave `--undo` out when the step cannot be undone. An ask to a person can carry two more, for the person: `--title "Push the wake fix and open its PR?"` is the question or action in plain words, at most 80 characters, with no path, commit or record key, and `--waits "the 2.6.3 release waits on it"` is what waits until they answer, one line. A decision queue such as the Fleet page shows the title as the row and the rest behind it. They ride in the same block, `title:` first and `waits:` last, so the full order is `title`, `kind`, `recommend`, `undo`, `waits`. A handback that names a person as next can end with the same block. A tz older than this one reads a block with `title:` or `waits:` in it as plain text. Whoever answers sees them as text, and a program reads them back with `tz.cli.asks.fields(text)`, which returns the question and the fields. Text with no such last block is a plain question. tz acts on `kind`, `recommend` and `undo` in one case only, the dial below, and never on `title` or `waits`. Otherwise they tell the reader what they are saying yes to.

**The dial** is one record, `rule/autonomy`, that a seat writes for the asks addressed to it: `tz put rule/autonomy "level: autopilot"`. Its text is a `level:` line (`ask`, `review` or `autopilot`) and an optional `until:` line with an ISO time (UTC when it names no zone), after which the level is `ask` again. Other lines are ignored. A `rule/` key needs the steer right. With no record, a level tz does not know, a second `level:` or `until:` line, or a time it cannot read, the level is `ask`: every ask is sent, as before. Turn it off with `level: ask` or `tz done rule/autonomy`. When the level covers an ask's kind, `tz ask` does not send the ask. It records the recommended option as `proposal/auto-<asker>-<n>`, citing the dial, mails nobody, prints `ok auto proposal/auto-<asker>-<n> <address>`, then `answered by rule/autonomy (<level>), not sent to <seat>: <recommend>`, and exits `0`. `review` covers `local`. `autopilot` covers `local` and `choice`. `push`, `merge`, `deploy`, `release` and `spend` are sent to the person at every level. An ask is answered only when the seat it is addressed to wrote the dial itself, the asker is another seat, and the ask carries all three of `--kind`, `--recommend` and `--undo`. A person is often asked by a short name while their own seat is their login name (the name a bare terminal and the Fleet page write as). The dial can list those names on one line, `names: dana`, and it counts only when the login-name seat wrote the dial, so an agent seat cannot answer for another seat. The record's text is `auto: <level> for <seat>`, a blank line, then the ask as typed. A program reads it back with `tz.cli.asks.auto_read(text)` and the level in force with `tz.cli.asks.level(text, now)`. The dial is advice to seats, not a lock: tz stops no shell command, so it covers only steps that are safe when taken wrongly.

`tz send` and `tz ask` print a `warn` line on stderr when nobody will read the message soon: the seat is idle and nothing on this machine is waiting to wake it, it is closed, or no agent has that name. Both also say when the seat has finished: `warn send: alice ran tz done 4m ago and holds nothing. It is stored, but no reader is confirmed. If it is about a file, that file is free: tz claim <path>.` The message is still sent, and the exit code stays `0`.

Exit codes: `0` ok, `1` nothing found or timed out, `2` refused or failed, `3` overlap, an exclusive or quota conflict, or a stale input on `tz claim --depends-on`. One exception: a refused `tz finish`, `tz note` or `tz cancel` exits `1`. For `tz finish` that is whether a pinned input is missing (`input_missing`), one moved (`input_changed`) or another take replaced the attempt (`you do not hold <task>`).

A `tz wait` also ends early, with exit `1`, once every other seat that joined the fleet has left with `tz leave` or `tz close`: no one is left to write the key, free the file or send mail. It says so, `tz wait: no change on handoff/next: every other seat left (bob), so nothing more will come. Try: tz get handoff/next`, and `--mail` and the `--for` barrier end the same way. A wait that is already met still returns `0`, so a file the last seat freed when it left reads as free. The wait runs the whole time again once any seat is back. The Stop hook's wait does not end this way, since a seat that comes back later may still send mail. So run `tz leave` when your part is done: a seat waiting on you stops waiting. `tz wait --mail --parent PID` ends the same way once that process is gone, for a plugin whose host may be killed. A `--mail` wait also ends, with exit `1` and its mail left unread, once its own seat is closed while it waits, by its own `tz leave`, its session's end or another seat's `tz close`: `tz wait: no mail for bob: bob is closed (left: done), so its mail stays unread. Try: stop here if you are done, since any tz call opens bob again`. The Stop hook's wait ends the same way, quietly, so mail that comes after a session ended does not open its seat again, unless the close lands in the few milliseconds the wait takes to receive mail already there. The daemon's idle close ends neither, and a seat that joined again since its close is open, so its waits go on.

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

The walkthrough, with a demo you can run in one terminal, is [Switch tools mid-task](handoff.md). This section is the reference.

Run `tz launch` for a read-only check before starting another worker. It shows recent open seats, older open seats with unanswered asks or active path claims, and public plans. A local process with the recorded PID may be unrelated. An unknown PID may belong to a working session. Verify the holder and inspect `tz tasks` before acting. This command starts nothing.

`tz live --focus` is the operator view. Use a matching daemon and separate seat names in one fleet. Check `tz agents --tree` for names and worktrees. Offers in this view go to the named agent, not to other agents sharing a role. The normal `tz live` screen stays read-only.

1. In the operator terminal, open `tz live --focus`. Type `offer ben Check the client against the renamed field` and confirm with `yes`. Note the task ID (for example `t1`). **OFFER** means assigned, not accepted. No agent is started.
2. In Ben’s session, open the same view and type `take t1`. Confirm. Press Enter in the operator view: **TAKEN** means Ben accepted, not that his process is still alive.
3. To change reviewers before acceptance, a seat with steer rights can use `hand t1 ada`. After acceptance, only the accepting seat can use `hand`. Stop work. In the shell, record `tz note "test failing on old field" --task t1 --sha "$(git rev-parse HEAD)"`. Release each file with `tz done <path>` (a bare summary can finish the task). Then hand it over in the view. Ada accepts the same ID and reads the note. Claiming a file adds a write footprint without replacing the note. No files or branches move.
4. Run the test. The holder records the result with `tz finish "client test passed" --task t1`. Refresh to see what landed.

**Before you take over a seat's work**, run `tz alive <seat>`. Only a seat that is closed or gone is free to take over. Gone means it held files in a Claude Code or Codex window whose process has ended, and it holds nothing else. It exits `1` when every named seat is closed, gone or not in the fleet, and `0` when any may still be running: `active` (a tz call in the last 2 minutes) prints `<seat>: active, last acted 46s ago, holds 9. Do not take over: tz ask <seat>`, and `quiet` (open, no recent call) prints `<seat>: no reply yet, last acted 3h ago, holds 2. It may still be running: tz ask <seat> first`, because a session that sits in `tz wait --mail` makes no call. A registered thread (below) also counts, because tz cannot see it run. The states are the same as `tz wait`'s. `--json` prints `{"alive": bool, "seats": [{"name", "alive", "state", "says"}]}`, with `state` one of `active`, `quiet`, `closed`, `gone`, `absent`, `thread`. A project coordinator runs it before it starts a new thread for work another seat holds.

**Threads tz cannot see.** A cloud session or a project thread with no tz cannot join the fleet. The seat that starts or learns of one registers it: `tz thread add homepage title="Rewrite the homepage" branch=homepage touches=site/ pr=<url>`. That writes the note `thread/homepage`, one `key: value` per line plus `where: cloud` and `registered_by`. `tz agents` and `tz live` list it as a seat on harness `cloud`; in `tz agents` its state is `unseen` and its reason names who registered it. `tz thread` lists them (exit `1` when there are none), `--json` prints them, and `tz thread done homepage` removes one when the thread ends. `tz put thread/<name> "title: …"` works the same from any client, so a coordinator with only the MCP tools can register each cloud thread it starts.

**If a session ends mid-task**, `LOST` means its connection ended, not that the worker stopped. Check the old process, pending writes and claims first. Once all sessions for that holder have ended, an operator with steer rights can confirm `recover t1 ada`. Ada must still take the offer. Silence alone never enables recovery.

**Inputs carry over.** A task keeps every input key an attempt pinned with `--input`. After a handoff, a closed seat or a recovery, the next `tz take` pins those keys again at their current revisions and prints them under `pins:`. The new holder checks them itself and names them at finish: `tz finish "result" --attempt N --input KEY=REV`. `tz take` prints that command filled in, on a `finish:` line. A finish without them is refused with `input_missing`, and one after a key moved with `input_changed`. Both exit `1`, and the refusal prints the way on: `tz get KEY --full` to read the new version, then, if the result still holds, the `tz note` that pins it and the `tz finish` to run. Tasks with no inputs work as before. A bare `tz done` cannot pass the attempt, so on a pinned or protected task it releases your files, leaves the task with you and exits `2` with the `tz finish` to run.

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
| `warns` | The agent is told who holds the file, and the edit goes through. Pi works this way. Cursor shows this too: tz says no to the edit, and no one has confirmed that Cursor obeys |
| `ready` | tz's hooks run there. No edit has come yet |
| `OFF` | Agents use tz there and its hooks never ran, or Codex has not run them since tz changed its edit check. `tz doctor` gives the fix |

It counts per fleet, so one worktree where the hooks run shows its tool as `on` for all of them.

- **Claude Code:** `tz init` writes `.mcp.json`, `.claude/skills/tz/SKILL.md`, `.claude-plugin/plugin.json` (or install via `claude plugin marketplace add thinkzero-labs/thinkzero && claude plugin install tz@thinkzero`), and hooks in `.claude/settings.local.json`: the brief at `SessionStart`, a claim before each Edit or Write (`PreToolUse`), a question check and a background mail wait at `Stop`, and `tz leave` at `SessionEnd`.
- **Cursor:** When Cursor is installed or `.cursor/` exists, `tz init` writes `.cursor/mcp.json` and `.cursor/rules/tz.mdc`, and prints the one-time approval command (`cursor-agent mcp enable tz`).
- **Codex:** Where Codex is installed or `.codex/` exists, `tz init` writes `.codex/hooks.json`: the brief at session start, a claim before each `apply_patch` and before a shell command that names the file it writes (`>`, `tee`, `sed -i`, `mv`, `cp`, `rm`), a question check and a background mail wait at turn end, and `tz leave` at session end. Mail to an idle session starts its next turn through `codex queue`. It also writes the MCP server to `.codex/config.toml`, unless that file is your own. That file lets Codex call tz's own five tools (`brief`, `claim`, `put`, `get`, `done`) without asking, because a session that mail wakes has nobody there to approve its reply. To be asked, delete the `default_tools_approval_mode` line; the next `tz init` writes it again unless you also delete the first line, which marks the file as tz's. Check that every command in `.codex/hooks.json` runs tz, because a repo can bring its own. Then open Codex in the repo once and trust the folder, then the hooks (**Trust all and continue**). Until then Codex skips them, also in `codex exec`. For every repo at once, install the plugin instead: `codex plugin marketplace add thinkzero-labs/thinkzero && codex plugin add tz@thinkzero`.
- **Grok Build:** It reads the hooks in `.claude/settings.local.json`. `tz init` adds `.grok/hooks/tz.json`, which gives the session its brief with the first tool call and claims files written from the shell. Trust the folder once with `/hooks-trust`. Grok has no hook that starts a turn, so while another seat is here the turn-end hook asks the agent to leave `tz wait --mail --parent <Grok's pid>` running as a background command. When it ends, Grok starts the next turn. Grok does not stop a background command when it exits, so `--parent` ends the wait with it.
- **Pi:** Where Pi is installed or `.pi/` exists, `tz init` writes `.pi/extensions/tz.js`, which loads the extension that ships inside tz. Pi asks once to trust the folder. If `@thinkzero/pi` is already in your Pi settings, init leaves it to that. The [Pi guide](pi.md) shows what the extension does.
- **Hermes, OpenCode and OpenClaw:** A plugin for each gives it what Claude Code gets from its hooks: the brief when a turn starts, a claim before each edit, mail that wakes an idle session, and a seat that leaves when the session ends. Follow the [Hermes](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/hermes-plugin), [OpenCode](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/opencode-plugin) or [OpenClaw](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/openclaw-plugin) guide.
- **Any agent that reads [Agent Plugins](https://agent-plugins.org):** [`packages/agent-plugin`](https://github.com/thinkzero-labs/thinkzero/tree/main/packages/agent-plugin) is the tz skill in that format.

In every harness, mail wakes one session at most 8 times in 10 minutes. After that it stays unread until the oldest of those wakes is 10 minutes old, so two idle agents cannot answer each other all night.

`tz hook --claim` reads the edit tools of Claude Code, Codex, Cursor, Hermes, Qwen Code, Gemini CLI, Grok Build and Goose, so it works as a `PreToolUse` or `BeforeTool` hook command in any of them. It claims every file a patch names, or none of them when another seat holds one. In Claude Code, Codex and Grok Build it also says a new `tz steer` direction once, with the first edit after it lands. In Claude Code and Codex the same edit also says new mail, as `message from alice (another agent): "..."`. Your own message, from a terminal or the Fleet page, comes without `(another agent)`. `tz claim` and `tz done` say it too, after their own lines, in any shell. Each place says a message once. After an edit it is read. After a shell `tz claim` or `tz done`, whose output may be cut, it stays unread, so `tz recv` or the brief can show it once more. At most three are said at a time, 600 characters of each, and `tz recv --all` gives the rest. Mail that is older than the last 4 MB of the log is not said here, so a claim stays quick in a long-lived fleet: the brief and `tz recv` still have it. A question said this way still counts as unanswered. With no new mail nothing is added. A session that never ran `tz` frees the files it claimed when its `SessionEnd` hook runs. A killed window runs no such hook, so in Claude Code and in a `codex` in a terminal the hook's claim ends with the session's process. A file the agent claimed itself with `tz claim` stays held until it lapses. Elsewhere the claim lapses after 15 minutes.

In a shell that Hermes, OpenCode, Qwen Code or Crush opens, `tz` takes the seat of that agent's session, from the session id the agent puts there.

`tz relay` advertises the [`ai.thinkzero/workspace`](spec/workspace.md) extension in its `initialize` result, under `capabilities.extensions`: revision `"0"`, enforcement `"workspace"`, and a map from each workspace operation to the tool that serves it (`offer` is `spawn`; the rest keep their names). Every mapped tool answers by name in both profiles, even where `tools/list` shows only the five verbs.

MCP `brief` shows pending mail. Pass `recv: true` to also receive and acknowledge it. With `json: true`, `unread` is the snapshot taken before the receive and `received` lists the messages returned by the receive. If receiving or confirming the acknowledgment fails, the brief and any returned mail are still included, `isError` is `true`, and JSON includes the reason in `recv_error`.

When Pi quits, its seat leaves too, unless another live session holds a file or waits for mail under the same name. `codex exec` runs a project's hooks only once a person has trusted them, so its seat stays open after an untrusted run: `tz send` warns when that seat last ran `tz done`.

When a Claude Code session ends, each seat it used leaves, a subagent's `TZ_AGENT` seat too, the same as `tz leave`: its claims are released, asks it owes go back to the asker with a note, asks it sent are cancelled and tasks it holds go back to ready. A task offered to it by name waits 15 minutes for it. Then, if tz named the seat for a session or the offer said `--or-any`, it becomes an open offer that every seat sees in `tz brief`, and the seat that offered it is told. A task for a name somebody chose waits for that seat, since it may be a person. A seat waiting on it learns it is gone. A seat that already ran `tz leave` is left as it closed. Every reason counts except `/clear`, after which the session goes on, and Cursor's `user_close`, which can arrive while the chat is still at work. If that chat was really closed, run `tz leave` for its seat: tz closes a seat it named itself after a quiet hour with no claim, and never one with a chosen name. The hook prints nothing, stays well inside the 1.5 s Claude Code gives it, and exits 0 without starting a daemon when the daemon is down. A session you resume, with `--resume` or `/resume`, comes back as the same seat on its next `tz` call and claims a file again on its next edit, but its explicit claims (`tz claim`) and held tasks do not come back: claim and take them again.

## Daily verbs

`tz --help` lists daily verbs; `tz help --all` lists setup, task, plumbing, and benchmark commands.

```sh
tz                        # terminal: banner + fleet screen; piped: <150-token JSON snapshot
tz live                   # real-time fleet monitor: seat tree, 60m trends, holds, asks, filterable log
tz fleet                  # the fleet as a browser page on this computer: what needs you, projects, threads, agents. --demo to look around. With no terminal it starts the page in the background, prints the address and returns. --stop: close that page
tz history [path]         # git-log-style lane view of landed work, claims, and commits
tz agents --tree          # active seats, lag, unread mail, owed asks, and parent/worktree/model cards
tz alive <seat>           # before a takeover: exit 1 only if it is closed, gone or absent; quiet means ask it first
tz thread add <name> k=v  # register a cloud thread tz cannot see, so seats see its work (tz thread done <name>)
tz me model=<id> plan="…" # publish or update your seat card
tz brief                  # ready offers, unread mail, news, overlaps, lapsed leases and what other seats plan
tz take --wait 3600       # stand ready when you are free: block until there is a task to take, exit 1 when none came
tz claim <path> "intent"  # take a TTL lease (--mode exclusive | quota --capacity N | --depends-on P=ETAG)
tz done <path> "summary"  # release a grant after verifying your change
tz done "summary" --cites tz://fleet/claim/<id>  # also keep the revision this work acted on (repeatable)
tz put <key> "fact"       # store a singleton fact (--about <path> pins file SHA-256; --if-seq CAS)
tz get [key] [--about P]  # read a key, prefix, or all contracts and active holders for a file
tz find --about src/ --jsonl | tz read --jsonl
tz send <seat> "reply"    # direct message (answers and closes an owed ask)
tz send ana,ben "text"    # one copy each, ending "(also sent to ben)"; a bad name exits 2 before any copy goes out
tz send <seat> "…" --ask --wake  # ask, and resume the seat's session if a wake driver runs for it
tz broadcast "notice"     # send a non-answering notice to all active seats
tz renew --ttl 900        # extend live leases before a long test run
tz optimize [--apply]     # fold log friction into dead-seat cleanup, stale-note hygiene, and TTL tuning
tz head [--at SEQ:HASH]   # print or verify a tamper-evident log hash receipt
tz verify [--export F]    # check every record's signed receipt; export receipts, checkpoint, keys, aat or otlp
tz leave "task done"      # close your seat and return any unanswered asks
```

A `--notify` message is plain mail: an idle seat is not woken for it, and reads it with its next mail that does wake or at its next brief. A `handback/` key is the exception, since it names who acts next: the seats it names are woken. To wake a seat for anything else, use `tz ask` or `tz send --wake`. A `--notify` message and the brief's Direction section end with `If you act on it, cite it: tz done --cites tz://…`. The address names the revision that was shown. `tz done --cites` keeps it on `done/<seat>`, with HEAD and the files, so the log tells work that followed that revision from a reply. The MCP `done` tool takes `cites` too. `tz done <key> --cites` exits `2`: closing a key is not work to cite on.

For a planned path, use `tz get --about newdir/file` to include whole-repo holders. In `tz get newdir/file`, if `newdir` doesn't exist and no narrower grant matches, a grant on `.` alone won't turn a missing key into a hit.

### Asks expire

The daemon's once-a-minute sweep closes an open ask `ask/<target>/<asker>-<n>` the log shows nobody needs answered: a later `done/` or `handback/` record from the asker or the asked seat cites the ask (`answered in done/ada`), or nobody replied for two days (`no reply in 2 days`). Only a cite counts, so a handback that says "still waiting on ask/dana/ada-1" leaves it open. It cancels the ask's message, so the asked seat owes nothing, writes `handled/<ask key>` with one line on why, and sends each asker one message per sweep: `tz closed your ask <key> to <target>: <why>. Ask again if you still need it: tz ask`, or `tz closed N of your asks: ...` for several. To close an ask as answered, cite its address or key: `tz done "reran the seeds" --cites ask/dana/ada-2` while you hold work, or `tz put handback/<name> "reran the seeds" --cites ask/dana/ada-2` when you hold nothing. A seat that loses its connection keeps its asks. `tz leave` returns them. `tz get handled/` lists what tz closed.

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

`tz init --remove` on the second machine undoes the join: the repo there goes back to its own fleet and earlier records, and the copied key is deleted. The copy of the first machine's records is kept, and the command prints where. If a first join cannot connect, it undoes itself the same way.

### Which clones are one repo

Two seats meet on a file when their checkouts are the same repo, wherever the folders are. tz takes two clones as one repo when any of these holds:

- They share a git dir: a checkout and its worktrees.
- They have the same `origin`. `git@host:a/b.git` and `https://host/a/b` are the same, and a folder on this disk does not count.
- They have the same first commit, and one has no `origin`, or both origins end in the same name (an SSH host alias, a mirror or a fork). Two projects started from one template have different names, so they stay apart.

A shallow clone does not know its first commit, so its `origin` decides. tz keeps what it read in `tz-repo` in the git dir. Before 2.6.3 only checkouts that share a git dir met, or that `tz join` had paired. Two clones that claimed files under an older tz become one repo when each has claimed again.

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

tz sends anonymous usage counts once a day. What is sent and how to turn it off: [TELEMETRY.md](TELEMETRY.md).

## Verification

From the repository root with Python 3.12 or newer, run the suite in a scratch home and replay the scripted scenarios. The tests start real daemons, and the scratch home keeps them off any fleet you run. The suite takes about 5 minutes, and some tests need Node 22.

```sh
PYTHONPATH=src python3 -m tz scratch -- python3 -W error -m unittest discover -s tests -t . -q
PYTHONPATH=src python3 -W error -m tz.gym.replay
```

To try tz without touching your fleet, run `eval "$(tz scratch)"`. It gives the shell its own `HOME`, `TMPDIR` and `TZ_HOME` in a new temp folder, with fleet `scratch`. `tz scratch DIR -- CMD` runs one command in the scratch fleet at `DIR` instead, and `tz scratch DIR -- tz stop` stops its daemon. Without `DIR`, `tz scratch -- CMD` stops the daemons it started when `CMD` ends.
