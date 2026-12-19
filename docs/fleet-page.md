# Fleet page

`tz fleet` opens your fleet as a page in your browser. It shows what changed, what needs you, and each project with its coordinator and threads.

```sh
tz fleet --demo     # a made-up fleet to look around in
tz fleet            # your fleet
```

The page runs on your computer and listens on loopback only. It reads the fleet log. It sends one thing: a request you reviewed and clicked send on.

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

Until an agent offers, you coordinate, and your requests go out in your name. The coordinator that started a project keeps it until you switch on the Hand off page. A seat that offers later cannot take a project by sending to it. A closed seat does not coordinate. Its old threads stay readable.

## States

A thread moves through four steps. Each one needs its own proof.

| State | What proves it |
|---|---|
| Queued | The request is in the fleet log |
| Read | The agent's session fetched it |
| Replied | A reply that names this request with `--re` |
| Verified | You checked the latest reply and marked it |

A read is not a resume. A wake driver that ran is not a resume either. Only a reply that names the request counts as an answer.

Three more states cover failure. **Not delivered** means the seat is closed. **Unmatched** means a message came back that names no request. **Cancelled** means the request was withdrawn.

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
