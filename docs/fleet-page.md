# Fleet page

`tz fleet` opens your fleet as a page in your browser. It shows what changed, what needs you, and each project with its coordinator and threads.

```sh
tz fleet --demo     # a made-up fleet to look around in
tz fleet            # your fleet
tz fleet --stop     # stop the page that runs in the background
```

The first `tz init` or `tz join` you run in a terminal opens this page by itself and leaves it running in the background. `tz fleet` then opens the same address again and gives your prompt back. With no page running, `tz fleet` serves it until you press Ctrl-C. When its output is not a terminal, as when an agent or a script runs it, nobody can press Ctrl-C, so it starts the page in the background, prints the address and returns. `tz fleet --port N` always serves until it is stopped.

The page runs on your computer and listens on loopback only. It reads the fleet log. It sends one thing: a request you reviewed and clicked send on.

## The page

The sidebar lists your agents. **Needs you** opens first: what needs you, what you sent and how it landed, who is working, your requests, and what tz handled without you. Under it, agents are grouped by what they wait for:

| Group | Who |
|---|---|
| Waiting on you | An agent with a decision in Needs you, with how many. Also an agent that waits for you to drive it |
| Working | Active agents, six at first. The number is the one on the page |
| Quiet, holding work | Quiet, with a file or a task. One line until you open it |
| No work in hand | The rest. One line until you open it |

An agent leaves the list after a quiet day, unless it holds a file or a task, asks you something, waits for you to drive it, or got a message from you here in the last day.

An agent's line says its plan, its seat and its latest report. Click it for the agent's own page: what it asks you, its last two hours, what you sent it, its threads and its reports, with the same panel to answer it or write to it. **Find an agent** (`/`) narrows this list and nothing else. Enter opens the first match.

**Waiting for you to drive** means that an agent has been quiet for 15 minutes, has not read a question that is 15 minutes old, and nothing on this computer listens for its mail. A Cursor agent is often in this state, since only you can wake it. Open its window and send it any message, or ask the coordinator to resume its work. Unread notes alone do not count. The state lasts at most seven days. The log does not say which computer an agent is on, so an agent on another computer can show this too. A page that shows a fleet from another computer leaves it out.

**Timeline** shows every agent on a two-hour line. **Activity** has the summary, new reports and what tz did. **Projects** lists each project, and its page has its threads.

On a window narrower than 1,200 pixels the panel is a sheet over the page: from the right, and on a phone from the bottom. It opens when you choose a line. Closing it, Escape or a send puts you back on the line you were on.

Old links to `/view`, `/view#agents` and `/view#activity` open the same places here.

## Needs you

There is one list. A thing that two places name, such as a question and the record of that question, is one row.

| Row | When | Buttons |
|---|---|---|
| Same file | Two seats hold a live claim on one file | `<a> first`, `<b> first`: one pauses with `tz wait <file>`, the other goes on |
| Asked you | A seat's ask to you has no answer. The same question from two seats, word for word, is one row. An `ask/`, `needs/` or `request/` record addressed to you counts too | Yes when it suggests something, then Answer or Answer both |
| Stopped | A thread's seat closed, its wake failed, its reply names no request, or two hours passed with no answer | Open it |
| Your turn | A handback says you act next. Read from its text | Answer |
| Quiet | A seat holds files or a task and has not acted in 15 minutes | Ask coordinator to resume, or Ask `<seat>` |
| Missed | A `change/` or `contract/` about a file a seat holds landed after its last act | Sync `<seat>` |
| Names you | A recent report says it waits on you. A guess from its words | Open it |
| Replied | A thread got a reply you have not verified | Open it |

The panel shows the latest report of the agent that asks, as a link to the record, so you can answer from what it did.

Quiet and Missed are nudges to an agent, not decisions. They fold under **Can wait**, and no count includes them. An agent you owe a decision says **Waits on you** wherever it is listed.

Every row but Same file and Quiet also has **Set aside**, which hides it on this computer and sends nothing. It shows on the line you chose or point at, and in the panel. A row with nothing to send has **Open** as its main button.

A question can say what kind of yes it wants (`tz ask --kind release --recommend "publish it now" --undo "yank it"`). The row then names the kind, the panel shows what it suggests and how to undo it, and **Yes** answers with `Yes: ` and those words. Yes has its own key, `Y`, so `1` always means Answer.

**Answer** on Your turn does two things, and shows both before the press. It sends your words to the seat that wrote the handback, with the handback's name in front. It also files the same words as your decision, `proposal/<your name>-<handback>-<n>`, which cites the handback, so the row leaves for everyone and later seats can find what you said. An answer to a question that is only a record works the same way: the words go to the seat that wrote it, with the record's name in front, and are filed as your decision. When that seat has closed, the row says so and the words go to `coordinator` as a recorded question instead. If your words went out and the record could not be filed, the page says so and does not send them again. A filed answer cannot be taken back: send a correction. Words you typed for a handback that was replaced since come back with a note that says so. The page refuses text that looks like a password or a key.

**Your turn** reads the text, so agents should write it one way: `Next: Ada merges #12`, with your name as a name. `Next actor:`, `Who acts next:` and `Ada acts next` work too, and so do a bullet, bold or `@ada`. So do `Waiting on Ada:`, `Open for Ada:`, `Left for Ada:` and `Needs Ada:`, with the colon and what for. "Next: reed reviews, then Ada merges" is reed's turn, and "Ada can try it" is an offer, so neither makes a row. The row leaves when the handback is replaced or withdrawn, when a later `proposal/<you>-*` cites it, when tz saw every pull request it names as `owner/repo#12` merge, or its own text says they merged, when you press **Catch up**, or after seven days. A question sent with `tz ask` stays until you answer it, so it is the better way to ask.

Buttons name seats. Work that may need a new owner goes to the fixed seat `coordinator`. A quiet seat is unknown, not gone: it may sit in `tz wait --mail` and make no call, so it keeps its work until it answers or closes. **Ask coordinator to resume** sends the coordinator a recorded question, as `tz ask` does: it stays open as `ask/coordinator/<you>-<n>` until answered, and asks the coordinator to check with the quiet seat first. If the coordinator seat is closed, a configured `tz wake-driver --fresh coordinator` may start one for it. Nothing moves work on its own. A question that was asked today and has no answer yet is not offered again. When only part of a choice went out, the row stays and offers the rest of that choice.

Every send shows first: the exact text, who gets it, that seat's state and the cost. When only your own words go out, the box is that text, and one line above it says who gets them. Picking a choice opens a copy of that row, and nothing on the page changes the copy. Enter sends it and Escape closes it. The row's id seals its recipients and text, so if the row changed meanwhile the server refuses: nothing goes out, your words stay, the panel shows the new version, and the next press only goes on. One send goes out at a time, and until it lands nothing in it can be edited. A held key sends nothing. What you type stays with its question until the server takes those exact words, or you reload the page. When the line you chose leaves, nothing is chosen until you choose again. Nothing wakes anyone and nothing costs money. A note goes from your seat as a notice, which never answers an ask that seat owes you. Only Answer closes an ask. `U` takes a send back while nobody has seen it, and taking back a question closes its record.

Sent rows track each recipient from the log alone: **Sent**, or **Queued** while a question is open, **Seen** (its tz call read it), **Replied** (it answered this message) and **Acted** (a later record of its cites this message, the only green). Other work by that seat does not count. Handled rows are `handled/` records the daemon wrote, like an ask it closed, and seats it closed. The page keeps which message each row sent in `page.json`.

An agent's own row offers **Write**, a message in your words that it reads on its next tz call, then **Sync** and, when it has been quiet for 15 minutes, **Ask coordinator to resume**. An answer cannot be taken back, because it closed the question: send a correction instead. Keys: `←` `→` change page, `J` `K` move, `1` `2` pick, Enter send or open, Escape close, `U` undo the sent line you chose (on a small window that does not show it, the first press shows it), `Y` yes, `W` write (on an agent's own page, always to that agent), `S` sync, `H` ask coordinator to resume, `A` timeline (not from an agent's page), `/` find an agent, `T` theme, `?` list the keys.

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

A request is one task. Its row on Now shows the latest question or result and one action for you. A question in a request is in Needs you instead. Set it aside there and the request is back under In progress.

| Group | When | Action |
|---|---|---|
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

A thread with no answer after two hours shows under Needs you.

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

These stay in `page.json` beside the fleet log and never reach the fleet: the other name agents call you, goals, who coordinates each project, what you verified, what you set aside, and where you caught up to.

## Flags

| Flag | What it does |
|---|---|
| `--demo` | Open a made-up fleet |
| `--me NAME` | The seat you send as. Default is your login name. If agents call you something else, the page asks once and then reads for both names |
| `--ask SEAT` | Only these seats can be asked. Repeat for more |
| `--port N` | Default 8830, or 8831 with `--demo` |
| `--no-open` | Print the address only |

## Limits

- The page cannot open or resume an agent's session. Copy check-in gives you text to paste there.
- It does not write summaries, switch harnesses or move work. A handoff is a note you paste.
- Reports are filed under a project by keyword. That is a guess, not ownership.
- Text that looks like a key, a login or a signed link is hidden on the page and refused in a request. The check is a pattern match. It can miss a secret, so keep them out of the fleet. It also hides some plain text: a 40-character commit id, a link with `?`, the words after "password". A title or project name with such a word is refused too, so say "sign-in reset", not "password reset".
- Any program on your computer that can reach the port can act as the page. Other sites cannot.
