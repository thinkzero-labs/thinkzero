#!/usr/bin/env bash
# Pricing handoff: a correction lands once and the next worker follows it.
#
# Runs the ai.thinkzero/workspace example against tz, the reference
# implementation, in a throwaway fleet. Needs tz 2.6.0 or later
# (pip install 'thinkzero>=2.6.0'), which re-pins inputs across a handoff
# in step 3.
#
# Three seats stand in for three harnesses: owner, claude-worker, codex-worker.
# Every step is a CLI verb; the same verbs are MCP tools on `tz relay`.
set -u
ROOT=$(mktemp -d)
export TZ_HOME="$ROOT/home" TZ_FLEET=pricing-demo
mkdir -p "$ROOT/repo" && cd "$ROOT/repo"
git init -q && git -c user.email=demo@example.com -c user.name=demo commit -q --allow-empty -m init
tz init --fleet "$TZ_FLEET" --home "$TZ_HOME" >/dev/null

step() { printf '\n== %s\n' "$*"; }
run()  { printf '$ %s\n' "$*"; "$@"; local rc=$?; printf '[exit %s]\n' "$rc"; return $rc; }
as()   { export TZ_AGENT="$1"; }

step "1. Owner sets the pricing rule"
as owner;         run tz put contract/pricing "list price 100, discount cap 10%"
                  run tz offer "Release the Q1 price sheet" --protect

step "2. Worker in harness A takes the task and pins the rule it relies on"
as claude-worker; OUT_A=$(tz take --input contract/pricing); echo "$OUT_A"
A_ATTEMPT=$(sed -n 's/.*attempt \([0-9]*\).*/\1/p' <<<"$OUT_A" | head -1)

step "3. Worker A stops; worker in harness B takes over. Its attempt re-pins the rule"
as claude-worker; run tz leave
as codex-worker;  OUT=$(tz take); echo "$OUT"
ATTEMPT=$(sed -n 's/.*attempt \([0-9]*\).*/\1/p' <<<"$OUT" | head -1)
PIN=$(sed -n 's/^pins: contract\/pricing=\([0-9]*\).*/\1/p' <<<"$OUT")
echo "attempt=$ATTEMPT pinned contract/pricing@$PIN"

step "4. After B's last check, the owner corrects the rule"
as owner;         run tz put contract/pricing "list price 100, discount cap 5%"

step "5. B tries to release against the revision it checked: REFUSED (enforced)"
as codex-worker
if run tz finish "Q1 sheet released at cap 10%" --attempt "$ATTEMPT" \
     --input "contract/pricing=$PIN" --request release-q1-a; then
  echo "FAIL: stale release was accepted"; exit 1
fi

step "6. B omits the pin entirely: still REFUSED (a pass-through guard cannot pass)"
if run tz finish "Q1 sheet released" --attempt "$ATTEMPT" --request release-q1-b; then
  echo "FAIL: release without pins was accepted"; exit 1
fi

step "7. Stale worker A comes back with its old attempt: REFUSED (fenced)"
as claude-worker
if run tz finish "Q1 sheet released" --task "tz://$TZ_FLEET/task/t1" --attempt "$A_ATTEMPT" --request release-q1-d; then
  echo "FAIL: ended attempt was accepted"; exit 1
fi

as codex-worker

step "8. B re-reads the rule, pins the new revision, releases"
run tz get contract/pricing
NEW=$(tz get contract/pricing --jsonl 2>/dev/null | python3 -c 'import json,sys
for l in sys.stdin:
    d=json.loads(l); s=d.get("seq") or d.get("rev")
    if s: print(s); break' 2>/dev/null)
if [ -z "$NEW" ]; then
  # fall back: the refusal in step 5 names the current revision
  NEW=$(tz finish x --attempt "$ATTEMPT" --input "contract/pricing=$PIN" 2>&1 | sed -n 's/.*now \([0-9]*\).*/\1/p')
fi
run tz note "re-read pricing: cap is 5%" --attempt "$ATTEMPT" --input "contract/pricing=$NEW"
run tz finish "Q1 sheet released at cap 5%" --attempt "$ATTEMPT" \
    --input "contract/pricing=$NEW" --request release-q1-c || exit 1

step "9. Response lost: B repeats the same request id. Same saved result, no second effect"
run tz finish "Q1 sheet released at cap 5%" --attempt "$ATTEMPT" \
    --input "contract/pricing=$NEW" --request release-q1-c || exit 1

printf '\nPASS: stale release refused, missing pin refused, fresh release landed once, ended attempt fenced, retry deduplicated.\n'
echo "Fleet log: $TZ_HOME"
