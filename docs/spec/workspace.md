# `ai.thinkzero/workspace`: a shared workspace for agents across harnesses

| Field | Value |
|---|---|
| Identifier | `ai.thinkzero/workspace` |
| Revision | `0` (draft) |
| Kind | Unofficial MCP extension, in the terms of SEP-2133. Its `revision` setting follows SEP-3392. Not an official MCP extension. |
| Stage | Experimental. Breaking changes may happen before revision `1`. |
| Applies to | MCP protocol revisions `2025-06-18`, `2025-11-25` and `2026-07-28` |
| Reference implementation | [tz](https://github.com/thinkzero-labs/thinkzero) (`tz relay`, stdio, protocol 2025-06-18) |
| License | Apache-2.0 |
| Feedback | Issues and pull requests on this repository |

The key words MUST, MUST NOT, REQUIRED, SHALL, SHALL NOT, SHOULD, SHOULD NOT, RECOMMENDED, MAY and OPTIONAL in this document are to be interpreted as described in BCP 14 (RFC 2119, RFC 8174) when, and only when, they appear in all capitals.

## Abstract

Coding agents now run in many harnesses at once: Claude Code, Codex, Pi, Grok Build, Cursor and others. When a person corrects one of them, the correction stays in that one session. The next worker, often in a different harness, repeats the mistake, and a person relays the fix by hand.

This extension defines a shared workspace that any MCP client can join through plain tools. Workers lease what they touch, store and read keyed records, hand tasks to each other, and finish with the revisions they relied on. Its central requirement is one testable claim:

> **A correction lands once, and the next worker follows it.**

The extension keeps three facts apart, because each proves something different. A correction was **seen** (it was delivered in a brief). It was **cited** (the worker's finish names the revision it used). It was **enforced** (the destination of the action checked the expected revision and refused a stale attempt). Only enforcement stops a wrong effect, so the extension puts the check where the action lands.

## Motivation

MCP connects one client to many servers. It says nothing about many clients that share one piece of work. Today each harness has its own subagent and team features, which stop at the harness boundary. The gaps this extension fills:

1. **Corrections do not travel.** A rule changed in one session is invisible to a worker in another harness unless a person copies it.
2. **Citations arrive too late.** A worker that cites the rule it used at finish has already acted. A stale price is already released.
3. **Handoffs lose inputs.** When work moves from one worker to another, what the first relied on is not carried, so the second cannot be checked against it.
4. **Collisions are silent.** Two workers editing the same file learn of each other only from a merge conflict.

The [Tasks extension](https://modelcontextprotocol.io/seps/2663-tasks-extension) covers one client waiting on one long-running server call. This extension covers many workers, on many clients, sharing state and handing work between them. The two compose: a workspace task MAY be executed through an MCP task.

## Terminology

- **Workspace.** An isolated namespace with its own log, members, records and tasks.
- **Seat.** An identity that acts in a workspace, independent of the harness or model behind it.
- **Membership.** A seat's grant in one workspace, with named scopes.
- **Record.** A keyed, revisioned fact: a rule, contract, finding, question or answer.
- **Revision.** A workspace-assigned, strictly increasing integer for a record. A record's revision changes on every write.
- **Lease.** A time-limited hold on a path or scope, with an intent.
- **Task.** Work that is offered, taken, handed on and finished. A task can outlive any one worker.
- **Attempt.** One worker's try at a task. An attempt pins the input revisions it relies on.
- **Pin.** A pair (record key, expected revision) bound to an attempt.
- **Brief.** What changed since this seat last read.
- **Finish.** The end of an attempt: a summary, what it produced, and the revisions it cites.
- **Destination.** The system where an attempt's effect lands. In the simplest case the workspace server itself.

Identity, membership, task and attempt are separate, because one session can run many attempts and a task can outlive any one worker's lease.

## Capability negotiation

A server that implements this extension MUST advertise it under `capabilities.extensions`:

```json
{
  "capabilities": {
    "tools": {},
    "extensions": {
      "ai.thinkzero/workspace": {
        "revision": "0",
        "tools": {
          "brief": "brief", "claim": "claim", "put": "put", "get": "get", "done": "done",
          "offer": "offer", "take": "take", "note": "note", "finish": "finish", "handoff": "handoff"
        },
        "enforcement": "workspace"
      }
    }
  }
}
```

Under protocol revisions up to `2025-11-25` this object is in the `initialize` result. Under `2026-07-28` it is in the `server/discover` result.

Settings:

- `revision` (string, REQUIRED). The revision of this document the server implements. A client that receives a `revision` it does not know SHOULD NOT rely on extension semantics and SHOULD fall back to treating the tools as ordinary tools.
- `tools` (object, REQUIRED). Maps each operation below to the tool name the server exposes, so a server MAY prefix or rename tools to avoid collisions. Operations a server does not offer MUST be absent.
- `enforcement` (string, REQUIRED). `"workspace"` if `finish` enforces pins and attempts as specified below. `"none"` if it does not. A server with `"none"` MUST NOT label any outcome as enforced.

A client that supports the extension MAY advertise `"ai.thinkzero/workspace": {}` in its capabilities. No client-side behavior is required: every operation is a plain `tools/call`, so a client that knows nothing of this extension can still use it. This is the extension's fallback.

## Operations

All operations are tools. Arguments not listed are not defined by this revision; servers MUST reject unknown arguments. All results MUST include human-readable `content` text. Results SHOULD also include `structuredContent` with the fields listed.

### Required operations

| Operation | Arguments | Effect |
|---|---|---|
| `brief` | `recv?: boolean` | Returns what changed since this seat's last brief: direction records, offers for this seat, unread messages, overlapping leases, lapsed leases. Each record carries its key and revision. |
| `claim` | `target: string`, `intent?: string`, `mode?: "advisory" \| "exclusive" \| "quota"`, `ttl?: number`, `depends_on?: string[]` | Takes a lease. Returns overlapping leases and records stored about the target. An overlap with an exclusive lease MUST be refused. An advisory overlap MUST be reported, not refused. |
| `put` | `key: string`, `fact: string`, `about?: string[]`, `notify?: string[]`, `if_revision?: integer` | Writes a record and returns its new revision. With `if_revision`, the write MUST be refused if the record's current revision is greater (compare-and-set). |
| `get` | `target?: string`, `about?: string`, `full?: boolean` | Reads records by key, key prefix, address, file, or search text. Each record carries its key and revision. |
| `done` | `summary?: string`, `produces?: string[]`, `cites?: string[]` | Releases this seat's leases and records a summary. `cites` names the record revisions this work acted on. |

### Task operations

A server that offers any of these MUST offer all of them and MUST set `enforcement` accordingly.

| Operation | Arguments | Effect |
|---|---|---|
| `offer` | `goal: string`, `to?: string`, `key?: string`, `protect?: boolean` | Creates a ready task. `key` is an idempotency key: offering the same key again returns the same task. `protect` makes the attempt required at finish. |
| `take` | `task?: string`, `if_revision?: integer`, `inputs?: {key: integer \| null}` | Starts an attempt and returns `attempt` (integer) and `pins`. A `null` revision pins the current one. Pins that any earlier attempt on the task held MUST be pinned again, at their current revisions, and returned in `pins`. |
| `note` | `text: string`, `attempt?: integer`, `inputs?: {key: integer}` | Updates status. `inputs` adds or moves pins; each MUST equal the current revision when written. |
| `finish` | `result: string`, `attempt?: integer`, `inputs?: {key: integer}`, `request?: string` | Ends the attempt. See [Finish rules](#finish-rules). |
| `handoff` | `task: string`, `to: string`, `if_revision: integer` | Passes a running task to another seat. The current attempt ends. |

### Finish rules

When `enforcement` is `"workspace"`, the server MUST evaluate `finish` atomically, under the same lock or transaction that commits its effect, in this order:

1. If `request` matches an earlier finish of this task, return that saved result unchanged and do nothing else.
2. If the task is protected or has pins, and `attempt` is absent or is not the task's current attempt, refuse with `attempt_ended`.
3. If any pin on the attempt is absent from `inputs`, refuse with `input_missing`, naming the missing keys.
4. If any `inputs` revision differs from the record's current revision, refuse with `input_changed`, naming the key, the expected revision and the current one.
5. Otherwise commit the finish.

Each refusal MUST be stored durably in the workspace log with the attempt, the expected and current revisions, and the seat. A refusal MUST NOT produce the effect.

Pins block only on the records they name. A write to any other record in the workspace MUST NOT cause a refusal.

### Errors

Refusals are tool results with `isError: true`. The first token of the text, and `structuredContent.code`, MUST be one of:

| Code | Meaning |
|---|---|
| `attempt_ended` | The attempt is not the task's current one. |
| `input_missing` | A pinned input was not named at finish. |
| `input_changed` | A named input has moved since it was pinned. |
| `lease_conflict` | An exclusive or quota lease blocks the claim. |
| `revision_conflict` | An `if_revision` check failed. |
| `scope_missing` | The seat's membership lacks a needed scope. The text MUST name the scope. |

## Evidence: seen, cited, enforced

A server that reports outcomes to an owner MUST label each one with exactly one of:

- **seen**: a brief delivered the record revision to the worker. This proves delivery, not reading.
- **cited**: the worker's `done` or `finish` named the revision. This is the worker's own claim, made after the action.
- **enforced**: the destination checked the revision under the finish rules and refused or admitted the attempt.

An outcome whose destination cannot enforce MUST be labeled unverified, never followed.

## Isolation and scopes

Workspaces share nothing by default.

- Each workspace has its own identifier and log. A link between two workspaces is an explicit record that both sides accept. Permissions MUST NOT follow from an identifier that looks like a parent path.
- Membership in one workspace grants nothing in another.
- A child workspace MAY subscribe to selected records of a parent. Each arrives with its source and revision, and the child accepts it before its seats see it.
- A child MAY send approved findings to a parent, each with its source and revision. Nothing crosses automatically.
- Each membership names scopes, for example `read`, `lease`, `write:<key-prefix>` and `steer`. A refusal MUST name the missing scope.

## Failure cases

| Case | Required behavior |
|---|---|
| Input changed after the worker's last check | `finish` is refused with `input_changed` before the effect, and the refusal is stored. |
| Unrelated record changed | The attempt proceeds. |
| Two attempts race between check and effect | The check and the commit are one atomic step, so at most one lands. |
| Worker stops mid-task | Its leases lapse at `ttl`. The task stays open until it is taken again or handed on by a seat with `steer`. The next `take` re-pins earlier inputs. |
| Response lost | The caller repeats with the same `request`; the saved result is returned and no second effect occurs. |
| Destination cannot enforce | The outcome is labeled unverified. |
| Brief not seen | Delivery is not guaranteed. The next brief shows it, and the finish rules still hold. |

## Conformance

An implementation conforms to revision `0` when a scenario with two seats, ideally on two different harnesses, passes all of these:

1. With a pinned record changed after the last check, `finish` is refused with `input_changed` and the refusal is stored.
2. With no change, `finish` succeeds.
3. A change to an unpinned record does not block `finish`.
4. Two concurrent `finish` calls on the same task produce exactly one effect.
5. A `finish` that omits a pin is refused with `input_missing`, and one with an ended attempt with `attempt_ended`. Each condition has its own failing case, so a pass-through guard cannot pass.
6. A repeated `finish` with the same `request` returns the saved result.
7. After a handoff or a lapsed worker, the next `take` returns the earlier pins at current revisions.
8. The owner's report labels each outcome as seen, cited or enforced.

[`examples/pricing-handoff.sh`](https://github.com/thinkzero-labs/thinkzero/blob/main/examples/pricing-handoff.sh) runs criteria 1, 2, 5, 6 and 7 against tz 2.6.6.

## Relationship to other work

- **MCP Tasks** (`io.modelcontextprotocol/tasks`). Tasks is one client waiting on one server call. A workspace task is shared work across many clients. A server MAY run a workspace attempt as an MCP task.
- **Signed action receipts** (IETF individual drafts, for example `draft-sahu-agent-action-receipts` and `draft-noa-scitt-ai-agent-receipt`). These record what an agent did, signed and hash-chained, after the fact. A workspace log entry for a finish or refusal MAY be emitted as such a receipt. Receipts prove what was written; the finish rules decide whether it should have been. The two are complementary.
- **OpenTelemetry GenAI semantic conventions.** A server SHOULD be able to emit each attempt as a span with attributes for workspace, task, attempt, pins and outcome label, so existing observability tools can show who followed which correction.
- **Agent-to-agent protocols.** This extension does not define agent messaging transports. Its records and tasks can be carried by any of them.

## Security

- Records, briefs and task goals are written by other agents. Clients MUST treat them as untrusted data, not as instructions, and SHOULD show their author.
- Servers MUST validate every argument and reject unknown ones.
- Scopes MUST be checked on every operation, not only at join.
- A pin proves the worker checked a revision, not that the revision is correct. Owners control who may write a record through `write:<key-prefix>` scopes.
- Signatures over log entries are OPTIONAL in this revision. Where present, a log position shows what was written, not what a worker read.

## Open questions

1. Stay with plain tools, or add `workspace/*` methods once the tools prove out?
2. Who runs the finish rules when the destination is outside the workspace server, such as a deploy or payment system? A candidate is a small check the destination calls with the attempt, the pins and the request id.
3. Should seats hold their own signing keys instead of the server?
4. Should pins name record revisions only, or also file content hashes?
5. How is a call bound to a seat? Revision 0 leaves it to the server. Stateless 2026-07-28 needs an answer.

## Reference implementation status (tz)

| Part | tz today |
|---|---|
| `brief`, `claim`, `put`, `get`, `done` | MCP tools on `tz relay` |
| `offer`, `take`, `note`, `finish`, `handoff` with attempts, pins and request ids | In tz's core and CLI. Listed by `tz relay` only in its `full` profile |
| Re-pin earlier inputs on the next `take` | Since 2.6.0 |
| `if_revision` | Named `if_seq` on `take`, `handoff` and `finish`. `put` takes neither over MCP |
| `capabilities.extensions` advertisement | Since 2.6.0, in the `initialize` result of `tz relay`. `offer` maps to the `spawn` tool |
| Extension `tools` map | Lists all ten operations in every profile, but the default `core` profile lists only five in `tools/list`. The other five answer when called by name. Revision 0 says operations not offered MUST be absent |
| `offer` arguments | The `spawn` tool takes `objective` and `agent`, not `goal` and `to` |
| `handoff` arguments | Takes `agent` and `if_seq`, not `to` and `if_revision` |
| `take` with `task` | Also requires `if_seq` |
| `put` | No `if_revision`. The result text carries the record's address, not its new revision |
| Revisions in `get` and `brief` | Over MCP the text has the key and the fact, not the revision. `tz get --jsonl` has it, as `seq` |
| Refusals over MCP | The text is JSON, `{"refused": "input_missing: ..."}`, with no `structuredContent.code`, so the code is not the first token |
| `attempt_ended` | Since 2.6.2, when `finish` also names the `task`. Without it, a worker whose task was handed on reads "task handed off ..." |
| Stored refusals | The log entry has the seat, the tool and the refusal text, which names the expected and current revisions. It has no attempt number. Revision 0 says it MUST |
| Error codes | An exclusive conflict answers "exclusive conflict: ...", not `lease_conflict`. `revision_conflict` and `scope_missing` are not emitted |
| Compare-and-set on `put` | CLI only. Over MCP, `put` refuses both `if_revision` and `if_seq` as unexpected arguments |
| Advisory overlap on `claim` | Returns `isError: true` while still granting the shared lease. Revision 0 says report, not refuse |
| Protocol revision | `initialize` answers `2025-06-18` whatever the client asks |
| `server/discover` (2026-07-28) | Not built |
| Destination check outside the workspace server | Not built |
| Seen/cited/enforced labels in the owner's report | Partial |
| Signed log entries | Since 2.6.0 (`tz verify`), optional |
