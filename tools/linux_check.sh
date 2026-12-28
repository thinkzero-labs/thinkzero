#!/usr/bin/env bash
# The Linux step of tools/release_check.sh. Runs inside a clean python:3.12-slim container.
# /src is the exported commit (read-only), /dist holds the wheel built from it.
# git, node and ps are installed first: the Pi extension tests need node, and tz and its tests ask ps about processes.
# The suite and the replay run as a plain user. Root can read and write any file, so tests of a refused file fail for it.
# It runs the suite and the replay from source, then installs the wheel with no network and has two seats claim one file.
set -uo pipefail
(apt-get update -qq && apt-get install -y -qq git nodejs procps >/dev/null) 2>&1 | grep -v debconf | tail -1
command -v ps >/dev/null || { echo "FAIL: ps did not install"; exit 1; }
useradd -m check && cp -r /src /work && chown -R check: /work && cd /work || { echo "FAIL: no plain user to test as"; exit 1; }
plain() { runuser -u check -- env HOME=/home/check "$@"; }
plain git config --global user.email check@example.invalid && plain git config --global user.name check
[ -d .git ] || { plain git init -q . && plain git add -A && plain git commit -qm "exported commit"; }
echo "== $(uname -sm) $(python -V) git $(git --version | cut -d' ' -f3) node $(command -v node >/dev/null && node --version || echo none)"

plain python tools/run_tests.py >/tmp/suite.log 2>&1; rc=$?
tail -1 /tmp/suite.log
grep -E '^(ERROR|FAIL):' /tmp/suite.log | head -20
[ $rc -eq 0 ] || { echo "FAIL: suite"; exit 1; }

plain PYTHONPATH=src python -W error -m tz.gym.replay >/dev/null || { echo "FAIL: replay"; exit 1; }

python -m venv /v && /v/bin/pip install -q --no-index /dist/thinkzero-*.whl || { echo "FAIL: wheel install"; exit 1; }
mkdir /r && cd /r && git init -q .
bare() { env -i HOME=/root PATH=/v/bin:/usr/bin:/bin "$@"; }
bare tz --version || { echo "FAIL: tz --version"; exit 1; }
bare TZ_AGENT=a tz claim app.py "seat a edits" >/dev/null || { echo "FAIL: tz claim"; exit 1; }
out=$(bare TZ_AGENT=b tz claim app.py "seat b edits" 2>&1); rc=$?
[ $rc -eq 3 ] && grep -q "overlap: a is editing app.py" <<<"$out" || { echo "$out"; echo "FAIL: the second claim did not see the first (exit $rc)"; exit 1; }
echo "linux check OK"
