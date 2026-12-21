#!/usr/bin/env bash
# The Linux step of tools/release_check.sh. Runs inside a clean python:3.12-slim container.
# /src is the exported commit (read-only), /dist holds the wheel built from it.
# git and node are installed first, so the Pi extension tests run too.
# It runs the suite and the replay from source, then installs the wheel with no network and has two seats claim one file.
set -uo pipefail
cp -r /src /work && cd /work
(apt-get update -qq && apt-get install -y -qq git nodejs >/dev/null) 2>&1 | grep -v debconf | tail -1
git config --global user.email check@example.invalid && git config --global user.name check && git config --global --add safe.directory '*'
[ -d .git ] || { git init -q . && git add -A && git commit -qm "exported commit"; }
echo "== $(uname -sm) $(python -V) git $(git --version | cut -d' ' -f3) node $(command -v node >/dev/null && node --version || echo none)"

PYTHONPATH=src python -W error -m unittest discover -s tests >/tmp/suite.log 2>&1; rc=$?
grep -E '^Ran |^OK|^FAILED' /tmp/suite.log
grep -E '^(ERROR|FAIL):' /tmp/suite.log | head -20
[ $rc -eq 0 ] || { echo "FAIL: suite"; exit 1; }

PYTHONPATH=src python -W error -m tz.gym.replay >/dev/null || { echo "FAIL: replay"; exit 1; }

python -m venv /v && /v/bin/pip install -q --no-index /dist/thinkzero-*.whl || { echo "FAIL: wheel install"; exit 1; }
mkdir /r && cd /r && git init -q .
bare() { env -i HOME=/root PATH=/v/bin:/usr/bin:/bin "$@"; }
bare tz --version || { echo "FAIL: tz --version"; exit 1; }
bare TZ_AGENT=a tz claim app.py "seat a edits" >/dev/null || { echo "FAIL: tz claim"; exit 1; }
out=$(bare TZ_AGENT=b tz claim app.py "seat b edits" 2>&1); rc=$?
[ $rc -eq 3 ] && grep -q "overlap: a is editing app.py" <<<"$out" || { echo "$out"; echo "FAIL: the second claim did not see the first (exit $rc)"; exit 1; }
echo "linux check OK"
