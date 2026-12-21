# Fleet page

`tz fleet` opens your fleet as a page in your browser. It shows what changed, what needs you, and each project with its coordinator and threads.

```sh
tz fleet --demo     # a made-up fleet to look around in
tz fleet            # your fleet
```

The page runs on your computer and listens on loopback only. It reads the fleet log. It sends one thing: a request you reviewed and clicked send on.

## Fleet view

`/view` on the same page, linked as **Fleet view**, is for running the fleet rather than one project. It lists what needs you, what you sent and how it landed, what tz handled without you, and every agent on a two-hour line.

| Row | When | Buttons |
|---|---|---|
| Same file | Two seats hold a live claim on one file | `<a> first`, `<b> first`: one pauses with `tz wait <file>`, the other goes on |
| Quiet | A seat holds files or a task and has not acted in 15 minutes | Hand off to its role, or Wait for it |
| Asked you | A seat's ask to you has no answer. The same question from two seats is one row | Answer, or Answer both |
| Missed | A `change/` or `contract/` about a file a seat holds landed after its last act | Sync its role, or It does not matter |

Buttons name roles, not seats. A role is a `role/<name>` record listing its holders: `tz put role/review "reed iris"`. A send to a role goes to its first holder active in the last two minutes, else the first with an open seat, the rule `tz ask role:NAME` uses. The seat is picked again when you send, so a holder that left is skipped.

Every send shows first: the exact text, who gets it, the role and holder, and the cost. It goes from your seat as a plain note with no wake, so it costs nothing, and a note never answers an ask that seat owes you. Only Answer closes an ask. `U` takes a send back while nobody has read it.

Sent rows track each recipient: **Sent**, **Read** (its next tz call fetched it), **Changed** (it acted after that, inferred, so drawn dashed) and **Checked** (a check passed after it, the only green). Handled rows are `handled/` records the daemon wrote, like an ask it closed, and seats it closed.

An agent's own row offers **Sync** and, only when it is not working, **Hand off**. Keys: `J` `K` move, `1` `2` pick, Enter send, `U` undo, `S` sync, `H` hand off, `T` theme.

## Model

```
you ──── coordinator ──┬── thread ── agent
          (an agent)   ├── thread ── agent
                       └── thread ── agent
```

- A **project** is a name, a goal and its threads.
- A **thread** is one request to one agent, with its replies and follow-ups.
- The **coordinator** is the agent the page sends as. You talk to the coordinator. It talks to the agents.

No agent coordinates until it offers. It runs this from its own session, with its own seat name in place of `nova`:

```sh
tz put page/coordinator/nova yes --notify none
```

The offer counts only when it is written under that seat's own name. tz trusts the seat name a local session gives, here as everywhere. `no` takes the offer back, and the threads that seat sent stay readable.

Whoever started a project keeps it until you switch on the Hand off page. A project you made or wrote to first is yours, and your requests go out in your name. A seat that offers later cannot take a project, by offering or by sending to it. A closed seat does not coordinate. Its old threads stay readable.

## Requests

A request is one task. Its row on Today shows the latest question or result and one action for you.

| Group | When | Action |
|---|---|---|
| Needs you | A message linked to the task asks you and has no answer | Answer |
| Ready to review | It finished and you have not reviewed that result, or an input changed since | Review or Compare |
| In progress | A worker holds it | Open |
| Available | Nobody holds it yet | Open |

Open a request to see the goal, the question for you, its result, its inputs and its history: offer, takes with their attempt, checkpoints, handoffs and linked messages. **New request** runs `tz offer` as you, for anyone or one seat. **Answer** runs `tz send <asker> --re <question> --task <task>` as you. The answer goes to the asker only. **Mark reviewed** names the exact result rev and is stored on this computer only. A newer result needs its own review.

An agent links a message to a request with `tz send <seat> --task tz://<fleet>/task/<id>` or `tz ask <seat> --task ...`. Replies with `--re` join the thread. Nothing is inferred from titles or times.

## Threads from an agent

A coordinator can open a thread from its own session. The page shows it when the key and the first line match this form. Run it as the coordinator, here `nova` asking `iris` in project `Ledger`:

```sh
tid=$(openssl rand -hex 8)
tz send iris - --ask --wake --key "brief:Ledger:$tid:$tid" <<'EOF'
[Fleet/Ledger/Check the gates] Check the timing gates. Offline only.
Reply with evidence or a blocker using tz send nova --re <this message address>.
EOF
```

- The project is one word, up to 24 letters, numbers, dashes or underscores. It starts with a letter.
- The title is up to 68 letters, numbers and simple punctuation.
- To follow up, send to the same agent with the same project, title and `$tid`, and a new 16-character id at the end of the key.
- The sender must have offered to coordinate. A project it writes to first is its own.
- The agent answers with `tz send nova --re <address>`. Only that marks the thread Replied.

## States

A thread moves through four steps. Each one needs its own proof.

| State | What proves it |
|---|---|
| Queued | The request is in the fleet log |
| Read | The agent's session fetched it |
| Replied | A reply that names this request with `--re` |
| Verified | You checked the latest reply and marked it |

A read is not a resume. A wake driver that ran is not a resume either. Only a reply that names the request counts as an answer.

Three more states cover failure. **Seat closed** means the seat closed before it answered. Unread mail waits for it if it comes back, but nothing wakes it. **Unmatched** means a message came back that names no request. **Cancelled** means the request was withdrawn.

A request with no answer after two hours shows under Needs you.

## Wakes

If a seat runs a wake driver, the page shows what the driver's records say.

| Line | Record |
|---|---|
| A wake driver took it | `worker.offer` |
| Its command ran | `worker.landed` |
| Its command failed, try 2 of 3 | `worker.release` |
| Resume failed 3 times | three `worker.release` in a row |
| Driver lost | `worker.lost` |

After a reply, an open offer means the agent is still working. When the offer lands, the turn is finished.

## Summaries

An agent writes the summary. The page never does. Copy the request from the page and paste it into the coordinator's session. It stores JSON under its own key, here project `ledger` and seat `nova`:

```sh
tz put summary/ledger/nova --file summary.json --notify none
```

Each line can cite a record. A cited line opens that record. A line with no cite is marked "no source".

## Local

These stay in `page.json` beside the fleet log and never reach the fleet: goals, who coordinates each project, what you verified, what you set aside, and where you caught up to.

## Flags

| Flag | What it does |
|---|---|
| `--demo` | Open a made-up fleet |
| `--me NAME` | The seat you send as. Default is your login name |
| `--ask SEAT` | Only these seats can be asked. Repeat for more |
| `--port N` | Default 8830, or 8831 with `--demo` |
| `--no-open` | Print the address only |

## Limits

- The page cannot open or resume an agent's session. Copy check-in gives you text to paste there.
- It does not write summaries, switch harnesses or move work. A handoff is a note you paste.
- Reports are filed under a project by keyword. That is a guess, not ownership.
- Text that looks like a key, a login or a signed link is hidden on the page and refused in a request. The check is a pattern match. It can miss a secret, so keep them out of the fleet. It also hides some plain text: a 40-character commit id, a link with `?`, the words after "password". A title or project name with such a word is refused too, so say "sign-in reset", not "password reset".
- Any program on your computer that can reach the port can act as the page. Other sites cannot.
