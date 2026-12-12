# Operator succession: proposed, not available

**Do not use `--allow-config-change` to transfer authority.** It bypasses the
startup diff check, not the real `Fleet` replay check. Adding a named `steer`
entry to an existing fleet still fails with `reopen options conflict with
fleet.open`. After that refusal, restore the prior program; do not rewrite the
log. A new key referencing the prior record can carry an update when its writer
is gone. It does not transfer ownership.

## Why the flag is insufficient

- `load_program` executes Python. `--expect` compares fleet names, and the PID
  and log locks serialize writers. None authenticates the program owner.
  `recorded_program` is a restart hint: starting a different file with the same
  pinned options replaces it. Even a path equality check on the next start
  would accept that file. Checking after loading is too late.
- `State.rights` combines agent and role grants. `rights["operator"]` also
  grants every seat in the `operator` role. A captain is agent-only but gets
  both `view` and `steer`. Neither represents a single new steer-only grant.
  A display name alone cannot establish which process may use the grant.
- The [protocol trust boundary](PROTOCOL.md) matters: local shell processes
  sharing the fleet owner's OS account share its filesystem authority. A
  confirmation flag, seat name or file mode cannot isolate those processes.

The real-factory tests in `tests/stand/test_stand.py` cover refusal, restoration,
private board continuity and the two ambiguous bindings. The fake factory
writes a new `fleet.open` on every start; its success is not migration evidence.

## Decision required before implementation

Require a separately administered startup principal and an authenticated
operator identity unavailable to ordinary workers. For example, keep program,
state and startup control under an isolated owner account; workers use only
restricted connections. Pin the reviewed program and operator identity in
owner-controlled policy **before** execution, including detached starts. Legacy
fleets without that binding require independent owner enrollment; never infer
it from the last program, a worker request or the first migration attempt.
Refuse shared-shell deployments that cannot enforce the boundary.

If that model is accepted, limit the first migration to one agent-only `steer`
grant or its revocation:

1. The owner explicitly approves the fleet instance, reviewed program digest,
   expected config revision and digest, operator identity and exact delta.
   No auto-start, worker tool, role grant, arbitrary ACL diff or implicit retry.
2. With both writer locks held, replay and compare the last effective config
   (`fleet.open` initially). Reject stale revisions even if values have cycled
   back. Require unchanged boards, captains, role rights and other settings.
   Reject unbound, ambiguous or reusable identities. Check operator identity
   on every privileged call, not just when writing the grant.
3. Append and sync one `fleet.config` with prior revision, authorized identity,
   delta and resulting digest before serving. Fold the same event in startup
   checks and core replay. Do not emit a second open or reset salt, claims or
   private history. Require compatible readers before enabling migration.
4. On uncertain completion inspect the effective revision before retrying.
   Before commit the old program still works; after commit a stale program
   must fail closed. Roll back via an independently approved inverse event at
   the new revision, never by truncation. Revocation cannot undo past actions.

Acceptance requires restart and crash-boundary tests for both directions,
stale and duplicate approvals, substituted programs, same-name and same-role
peers, ordinary seat denial, and unchanged private board access even for the
operator. The current tests prove no successful migration.
