#!/usr/bin/env bash
# Upgrade a repo in use from the version on PyPI to the built wheel, as a user does, in a folder with a space in its name.
# Usage: tools/upgrade_smoke.sh dist/thinkzero-*.whl. Its files stay in /tmp for a look after a failure.
set -euo pipefail
wheel=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
work=$(mktemp -d "/tmp/tz up.XXXXXX")
export UV_TOOL_DIR="$work/tools" UV_TOOL_BIN_DIR="$work/bin"
tz() { env -i HOME="$work/home" TZ_HOME="$work/state" TZ_TELEMETRY=0 TZ_AGENT="$seat" PATH="$work/bin:/usr/bin:/bin" "$work/bin/tz" "$@"; }
fail() { echo "FAIL: $*"; exit 1; }
seat=a
trap 'tz stop >/dev/null 2>&1 || true' EXIT
mkdir -p "$work/home" "$work/repo" && cd "$work/repo" && git init -q .

uv tool install --quiet --python "${TZ_SMOKE_PYTHON:-3.12}" thinkzero
echo "from $(tz --version)"
tz init >/dev/null
tz put notes/plan "ship friday" >/dev/null
tz claim app.py "seat a edits" --ttl 600 >/dev/null
tz ask b "are you done with app.py?" >/dev/null

uv tool install --quiet --force --python "${TZ_SMOKE_PYTHON:-3.12}" "$wheel" # the old daemon still runs, as it does for a user
echo "to   $(tz --version)"
out=$(tz get notes/plan 2>&1) || true
grep -q "ship friday" <<<"$out" || { echo "$out"; fail "a fact is not read while the old daemon still runs"; }
tz stop >/dev/null
tz init >/dev/null
seat=b
out=$(tz claim app.py "seat b edits" 2>&1) || true
grep -q "overlap: a is editing app.py" <<<"$out" || { echo "$out"; fail "a claim made before the upgrade is not seen after it"; }
echo x >app.py && git add app.py
out=$(env -i HOME="$work/home" TZ_HOME="$work/state" TZ_TELEMETRY=0 TZ_AGENT=b PATH="$work/bin:/usr/bin:/bin" git -c user.name=ada -c user.email=ada@example.com commit -qm x 2>&1) && fail "git let seat b commit the file seat a holds"
grep -q "app.py is held by a" <<<"$out" || { echo "$out"; fail "the commit hook does not run in a folder with a space"; }
out=$(tz recv 2>&1) || true
grep -q "are you done with app.py" <<<"$out" || { echo "$out"; fail "mail sent before the upgrade is lost"; }
out=$(tz get notes/plan 2>&1) || true
grep -q "ship friday" <<<"$out" || { echo "$out"; fail "a fact is lost after the upgrade"; }
out=$(tz doctor 2>&1) || { echo "$out"; fail "tz doctor"; }
grep -q "^init *nothing to change" <<<"$out" || { echo "$out"; fail "tz init left something to change"; }
echo "upgrade smoke OK"
