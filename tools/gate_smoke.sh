#!/usr/bin/env bash
# Release & crash-recovery gate:
# - When `old-ref` (default `release`) exists in git, verify live upgrade from old-ref -> HEAD.
# - In every clone (including fresh CI checkouts without `release`), verify `kill -9`, torn final line, and damaged middle line recovery.
# Usage: tools/gate_smoke.sh [old-ref]
set -euo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
explicit_ref=${1:-}
old_ref=${explicit_ref:-release}
py=${TZ_SMOKE_PYTHON:-python3}
work=$(mktemp -d /tmp/tz-gate.XXXXXX)
mkdir -p "$work/repo" && cd "$work/repo" && git init -q . && echo x > a.py
run() { local src=$1 agent=$2; shift 2; TZ_HOME="$work/state" TZ_FLEET=gate TZ_AGENT=$agent PYTHONPATH="$src/src" "$py" -m tz "$@"; }
new() { run "$here" "$@"; }
trap 'new ada stop >/dev/null 2>&1 || true; rm -rf "$work" 2>/dev/null || true' EXIT
log="$work/state/gate/log.jsonl"

have_old=0
if git -C "$here" rev-parse -q --verify "$old_ref" >/dev/null 2>&1; then
  have_old=1
  mkdir -p "$work/old"
  git -C "$here" archive "$old_ref" | tar -x -C "$work/old"
elif [ -n "$explicit_ref" ]; then
  echo "FAIL: explicit old-ref '$explicit_ref' not found in git" >&2
  exit 1
fi

if [ "$have_old" -eq 1 ]; then
  old() { run "$work/old" "$@"; }
  echo "== upgrade: state written by $old_ref"
  old ada claim a.py "old claim" >/dev/null 2>&1
  old bob send ada "hello from old" >/dev/null 2>&1
  old ada put status/old "written by old code" >/dev/null 2>&1

  echo "== new client, old daemon"
  rc=0; out=$(new bob claim a.py "new client" 2>&1) || rc=$?
  grep -q "overlap: ada is editing a.py" <<<"$out"
  [ "$rc" = 3 ] || { [ "$rc" = 2 ] && grep -q "daemon is older than this tz.*Try: tz stop" <<<"$out"; } || { echo "FAIL: new client on the old daemon exited $rc: $out"; exit 1; }
  new ada recv 2>&1 | grep -q "hello from old"

  echo "== new daemon opens the old log"
  new ada stop >/dev/null 2>&1
  new ada get status/old 2>&1 | grep -q "written by old code"
else
  echo "== seed state on current HEAD (no '$old_ref' ref in this clone)"
  new ada claim a.py "initial claim" >/dev/null 2>&1
  new ada put status/old "written by old code" >/dev/null 2>&1
fi

echo "== kill -9 the daemon, the next call brings it back"
kill -9 "$(cat "$work/state/gate/stand.pid")"
new ada put status/after-kill "still here" >/dev/null 2>&1
new ada get status/after-kill 2>&1 | grep -q "still here"

echo "== torn last line"
new ada stop >/dev/null 2>&1
printf '{"v":2,"seq":' >> "$log"
new ada get status/after-kill 2>&1 | grep -q "still here"

echo "== damaged middle line is refused, nothing is written, a backup restores"
new ada stop >/dev/null 2>&1
cp "$log" "$work/log.before"
"$py" - "$log" <<'PY'
import sys
p = sys.argv[1]
lines = open(p, "rb").read().split(b"\n")
lines[2] = b"NOT A RECORD"
open(p, "wb").write(b"\n".join(lines))
PY
size=$(wc -c < "$log")
out=$(new ada get status/old 2>&1) && { echo "FAIL: a damaged log was served"; exit 1; }
grep -q "damaged near line 3" <<<"$out"
[ "$(wc -c < "$log")" = "$size" ] || { echo "FAIL: the damaged log was written to"; exit 1; }
doc=$(new ada doctor 2>&1) || true
grep -q "^log .*FAIL" <<<"$doc" || { echo "FAIL: doctor does not show the damaged log"; exit 1; }
backup=$(grep -o "cp [^ ]* " <<<"$out" | awk '{print $2}')
cp "$backup" "$log"
new ada get status/old 2>&1 | grep -q "written by old code"

if [ "$have_old" -eq 1 ]; then
  echo "gate smoke OK ($old_ref -> $(git -C "$here" rev-parse --short HEAD))"
else
  echo "gate smoke OK (crash/torn/corrupt recovery at $(git -C "$here" rev-parse --short HEAD))"
fi
