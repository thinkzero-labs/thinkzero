# Switch tools mid-task

<picture>
  <source media="(prefers-color-scheme: light)" srcset="media/handoff-light.svg">
  <img src="media/handoff-dark.svg" alt="The first agent leaves the goal and next check in a shared note. The next agent, in another harness, reads it and verifies the fix." width="100%">
</picture>

[Try this in one terminal](#try-a-handoff-in-one-terminal) or explore the [world log](ARCHITECTURE.md). You can share a note without transferring task ownership.

You started in Claude Code. Now you want to continue in Codex or Cursor. Open the same repository on the same machine. Run `tz doctor` in both sessions and compare the fleet names. If they differ, check the repository and fleet settings before continuing.

## Keep the same team

If you just want to see what happened, run this in the new tool’s terminal.

```sh
tz live --focus --once
```

Look for the task, who accepted it and the last checkpoint. If the same agent is still fixing the customer profile, leave the task with them. You can coordinate from the new tool without interrupting the work.

## Change who does the work

Use a handoff when one agent stops and another takes over. Here, the first agent found a renamed API field. The next agent will fix the client. Both need access to the same code.

### Find the two agents

Run `tz agents --tree` and check that both names appear. Use those names in place of `builder` and `reviewer`. If the recipient is missing, have them run `tz put status/reviewer "Ready for handoff"` in their own session with their actual name, then check again. `tz doctor` alone does not register them.

### Start a task if you need one

If you already have a task, skip to the checkpoint. Otherwise, run `tz live --focus` in an interactive terminal. Type the following inside the view.

```text
offer builder Fix the customer profile after the API rename
```

Confirm with `yes`. In the builder’s session, open the same view and enter `take t1`. Use the ID you received instead of `t1` throughout. Confirm and press `q` to return to the shell.

### Leave a checkpoint

The current holder stops editing and saves the work in a commit the recipient can access. If changes are uncommitted, use the same checkout and mention the local diff in your note.

```sh
tz note "API now returns id. Fix client.py and run python3 -B check.py." --task t1 --sha "$(git rev-parse HEAD)"
```

**No files claimed? Skip this step.** Only run `tz done <path>` for a file you still hold. A bare `tz done` or a path you never claimed can finish the task before you hand it over.

### Hand it over

The current holder opens `tz live --focus`, types `hand t1 reviewer` and confirms. **OFFER** means the next agent still needs to accept. The recipient can check `tz brief` for ready offers addressed to them. This does not wake an idle session or send inbox mail. If needed, contact them directly with the task ID.

The recipient checks `git status --short` and `git rev-parse HEAD` against the checkpoint. Inspect differences before proceeding. In the focus view, enter `take t1` and confirm. Press Enter to refresh. **TAKEN** means the recipient accepted.

### Verify the fix

The new holder claims the file, fixes it and runs the check. Inspect the diff and commit the fix before recording a passing result with its revision.

```sh
tz finish "Profile check passed. Customer ID is 42." --task t1 --sha "$(git rev-parse HEAD)"
```

Anyone on the fleet can inspect the reported result with `tz live --focus --once --filter t1`. Verify the test output and revision before shipping.

## What stays behind

A handoff transfers responsibility. Files, private chats, permissions and running processes stay where they are. If you see **LOST**, check that the worker has stopped and inspect pending edits. An authorized operator can reoffer an eligible task with `recover t1 reviewer`. The recipient must still accept.

## Try a handoff in one terminal

Run this in a fresh shell with Git, Python 3.12+ and tz installed. No model or integration setup required. This script plays both roles in a temporary Git repository and prints its location. Expect a deliberate `KeyError` followed by a one-line fix and **PASS**. The API and the check stay unchanged.

```sh
(
  set -eu
  unset TZ_HOME TZ_SESSION TZ_SOCKET TZ_TICKET_FILE PYTHONOPTIMIZE
  work=$(mktemp -d)
  echo "Demo folder $work"
  export HOME="$work"
  export TZ_FLEET_HOME="$work/fleets" TZ_FLEET=handoff
  git init -q "$work/shop"
  cd "$work/shop"
  printf '%s\n' 'def user(): return {"id": 42}' > api.py
  printf '%s\n' 'from api import user' 'def customer_id(): return user()["user_id"]' > client.py
  printf '%s\n' 'from client import customer_id' 'assert customer_id() == 42' > check.py
  git add api.py client.py check.py

  export TZ_AGENT=builder
  tz put goal/profile "Show the customer ID without changing the API"
  tz put handoff/profile "API now returns id. Client still reads user_id. Run python3 -B check.py" --about client.py
  if python3 -B check.py; then exit 1; fi

  export TZ_AGENT=reviewer
  tz get goal/profile --full
  tz get handoff/profile --full
  cat api.py
  tz claim client.py "Read the new field"
  printf '%s\n' 'from api import user' 'def customer_id(): return user()["id"]' > client.py
  python3 -B check.py
  tz done client.py "Profile check passed"
  git diff -- client.py
  echo "PASS · customer ID is 42"
)
```

This is a scripted exchange of notes, with a real check. A note is enough to share context. Use a task when you also need to know who accepted responsibility.
