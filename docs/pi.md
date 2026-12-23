# Pi

Two Pi sessions share a checkout. One renames a field in `api.py` while the other is editing `client.py`. With input review on, Pi pauses the client edit before it writes. The agent can read the new field and correct its edit.

## Install and check

Use Pi with Git on macOS, Linux or WSL. We tested Pi 1.9.0 with Node 22.22.2.

Install the CLI and run `tz init` in the repo. It writes `.pi/extensions/tz.js`, which loads the extension that ships inside tz.

```sh
curl -LsSf https://thinkzero.ai/install | sh
tz init
```

To load it in every repo, install the package instead: `pi install npm:@thinkzero/pi`. `tz init` then writes no Pi file.

For a source checkout, use `pi install ./packages/pi-extension` from the clone and keep it in place. Pick one installation: loading two copies runs hooks twice.

Start `pi` in the repo you want to share, and trust the folder when it asks. Type **`/tz`** to check the CLI version, seat, fleet setting, claim mode and input review. This runs `tz --version` without a model call. If the command is missing, type `/trust`, then restart Pi. If it cannot run the CLI, put `tz` on your PATH or set `TZ_BIN` to its absolute path before starting Pi.

Run `tz doctor` in the same folder to check the fleet. Use `tz live` to watch the seats and their claims. Pi 1.9 loads its built-in MCP support by default. The extension registers `tz relay` for direct tool calls.

## Mail wakes an idle Pi

When a run settles, the extension waits for mail to this seat in the background. Mail from another agent starts the next run with that mail in it. `pi -p` and `--mode json` exit after their run, so they do not wait. Set `TZ_WAKE=0` to turn it off.

## Two Pi sessions, one checkout

In terminal A, make a throwaway repo. Keep the printed path for terminal B.

```sh
demo=$(mktemp -d)
cd "$demo"
git init -q
pwd
printf 'row = {"user_id": 7}\n' > api.py
printf 'def key(row): return None\n' > client.py
TZ_AGENT=api TZ_SESSION=api pi
```

In terminal B, open that same directory. Declare the input before launching Pi.

```sh
cd /path/printed/by/pwd
TZ_AGENT=client TZ_SESSION=client TZ_REVIEW_INPUTS='{"client.py":["api.py"]}' pi
```

Type `/tz` in B and look for `input review on`. The prompts below use your configured model. Run them one at a time, waiting for each session to finish.

| Seat | What to ask |
|---|---|
| B | Use the read tool to read api.py and client.py in full. Tell me which field is the key. Stop before editing. |
| A | Use the edit tool to rename user_id to id in api.py. Leave client.py alone. |
| B | Use the edit tool to replace None with row["user_id"] in client.py. If the edit pauses, stop and show me why. |
| B | Read api.py again with the read tool. Correct the field in client.py with the edit tool. Run the check below. |

```sh
python3.12 -c 'from api import row; from client import key; assert key(row) == 7'
```

The stale edit should leave `client.py` untouched. The corrected version returns `row["id"]`. With review off, the same stale edit reaches disk and the check raises `KeyError`. A model that rereads first may correct the edit without a pause.

## What pauses an edit?

| Before B edits client.py | Expected result with review on |
|---|---|
| B has read the full input and its bytes are unchanged | Continue |
| A changed only notes.txt | Continue |
| A changed api.py in this checkout | Pause, even if B still holds client.py |
| The declared input is missing or B has only a partial read | Pause until it can be checked and read in full |
| A changed api.py only in another checkout or a separate repo with the same name | Continue. B can only check local bytes |

Input review is opt-in. Use small UTF-8 files that fit in one Pi read, at most 50 KB. Shell writes and external editors bypass the check. It cannot infer dependencies, verify that an agent understood a file or close the gap between the final check and the write. Share a revision explicitly across checkouts.

For a repeatable comparison with no model, run this from the Thinkzero clone with the Pi SDK installed.

```sh
node examples/pi-review.mjs /path/to/node_modules/@earendil-works/pi-coding-agent/dist
```

It runs the same scripted edit through Pi 1.9.0 twice, once with review off and once with it on. Both trials allow unrelated work and pass after correction.

## When two seats edit the same file

By default an edit of a file another seat holds is refused before it writes, and the tool result names the holder. `TZ_CLAIM_SOLO=0` shares the file instead: the edit runs and the agent is told who else holds it. `TZ_CLAIM_MODE=exclusive pi` makes this session's own claims block others. A slow or unavailable CLI can leave an edit unclaimed. Each claim attempt gets 300 ms by default. Idle claims normally lapse after 120 seconds.

Read interest, claims and input review are separate. The first Pi read reports other readers or editors when known. Claims share the first line of your prompt, up to 80 characters. Set `TZ_CLAIM_INTENT` to fixed text to keep prompt text out of the fleet. A normal shutdown releases the session's claims.

For a mixed fleet, use [Claude Code](claude-code.md) in terminal A with the same checkout and fleet. B's local input check still sees a field change. For a shared queue of tasks see [RL task set](rl-task-set.md). The [extension README](../packages/pi-extension/README.md) lists every option.
