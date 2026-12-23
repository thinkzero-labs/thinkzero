#!/usr/bin/env bash
# One command for "is this commit ready to ship". Run from a clone, on the commit you mean to release.
# Usage: tools/release_check.sh [--need-linux]
set -uo pipefail
here=$(cd "$(dirname "$0")/.." && pwd)
need_linux=0; [ "${1:-}" = "--need-linux" ] && need_linux=1
py=${TZ_CHECK_PYTHON:-python3.12}
sha=$(git -C "$here" rev-parse --short HEAD)
out=$(mktemp -d "/tmp/tz-release-check.$sha.XXXXXX")
sum="$out/summary.txt"; : >"$sum"
bad=""; skipped_linux=0
clean() { env -u TZ_FLEET -u TZ_AGENT -u TZ_HOME -u PYTHONDONTWRITEBYTECODE "$@"; }
row() { printf '%-5s %-12s %s\n' "$1" "$2" "$3" | tee -a "$sum"; [ "$1" = FAIL ] && bad="$bad $2"; return 0; }

echo "release check of $sha, logs in $out"
cd "$here"

dirty=$(git status --porcelain | head -3)
if [ -z "$dirty" ]; then row PASS tree "clean at $sha"; else row FAIL tree "uncommitted or untracked files, so the suite does not test $sha"; fi

clean TZ_TELEMETRY=0 PYTHONPATH=src "$py" -W error -m unittest discover -s tests >"$out/suite.log" 2>&1; rc=$?
ran=$(grep -E '^Ran [0-9]+ tests' "$out/suite.log" | tail -1)
if [ $rc -eq 0 ]; then row PASS suite "$ran, $(tail -1 "$out/suite.log")"; else row FAIL suite "${ran:-did not run}, see $out/suite.log"; fi

if clean PYTHONPATH=src "$py" -W error -m tz.gym.replay >"$out/replay.log" 2>&1; then row PASS replay "$(wc -l <"$out/replay.log" | tr -d ' ') cases"; else row FAIL replay "see $out/replay.log"; fi

core=$(cat src/tz/core/*.py | grep -vc '^[[:space:]]*$')
if [ "$core" -le 2000 ]; then row PASS core "$core of 2000 nonblank lines"; else row FAIL core "$core nonblank lines, the cap is 2000"; fi

if clean bash tools/gate_smoke.sh >"$out/gate.log" 2>&1; then row PASS gate "$(tail -1 "$out/gate.log")"
else row FAIL gate "see $out/gate.log"; fi

mkdir -p "$out/src" && git archive HEAD | tar -x -C "$out/src"
wheel=""; sdist=""
if ! command -v uv >/dev/null; then row FAIL build "uv is not installed"
elif (cd "$out/src" && uv build --wheel --sdist --out-dir "$out/dist" . >"$out/build.log" 2>&1); then
  wheel=$(ls "$out"/dist/thinkzero-*.whl | head -1)
  sdist=$(ls "$out"/dist/thinkzero-*.tar.gz | head -1)
  row PASS build "$(basename "$wheel"), $(basename "$sdist")"
else row FAIL build "see $out/build.log"; fi

if [ -n "$wheel" ]; then
  private=$(tar -tzf "$sdist" | grep -iE 'hold-?out|held.?out|(^|/)\.env|secret|ledger|salt|CLAUDE\.md|AGENTS\.md|explainer\.html|docs/site|telemetry-worker|door-worker' | head -3)
  if [ -z "$private" ]; then row PASS sdist "clean archive (0 private/AI-internal files)"; else row FAIL sdist "$(echo "$private" | tr '\n' ' ')"; fi
  if clean bash -c "uv venv --quiet --python 3.12 '$out/svenv' && uv pip install --quiet --python '$out/svenv/bin/python' '$sdist' && env -i HOME='$out/shome' PATH='$out/svenv/bin:/usr/bin:/bin' '$out/svenv/bin/tz' --version" >"$out/sdist-smoke.log" 2>&1; then
    row PASS sdist-smoke "$(cat "$out/sdist-smoke.log")"
  else
    row FAIL sdist-smoke "see $out/sdist-smoke.log"
  fi
  for v in 3.12 3.13 3.14; do
    if ! UV_PYTHON_DOWNLOADS=never uv python find "$v" >/dev/null 2>&1; then row SKIP "wheel-$v" "python $v is not installed here"; continue; fi
    if TZ_SMOKE_PYTHON=$v UV_PYTHON_DOWNLOADS=never clean bash tools/wheel_smoke.sh "$wheel" >"$out/wheel-$v.log" 2>&1; then row PASS "wheel-$v" "$(tail -1 "$out/wheel-$v.log")"
    else row FAIL "wheel-$v" "see $out/wheel-$v.log"; fi
  done
  if ! docker info >/dev/null 2>&1; then row SKIP linux "docker is not running"; skipped_linux=1
  else
    case "$(uname -m)" in arm64|aarch64) plat=linux/arm64 ;; *) plat=linux/amd64 ;; esac
    plat=${TZ_CHECK_LINUX_PLATFORM:-$plat}
    if docker run --rm --platform "$plat" -v "$out/src:/src:ro" -v "$out/dist:/dist:ro" python:3.12-slim bash /src/tools/linux_check.sh >"$out/linux.log" 2>&1; then
      row PASS linux "$(grep -E '^== ' "$out/linux.log" | head -1 | cut -c4-), $(grep -E '^Ran ' "$out/linux.log"), $(grep -E '^OK' "$out/linux.log")"
    else row FAIL linux "see $out/linux.log"; fi
  fi
else
  row SKIP wheel "no wheel was built"; row SKIP linux "no wheel was built"; skipped_linux=1
fi

[ $need_linux -eq 1 ] && [ $skipped_linux -eq 1 ] && bad="$bad linux-skipped"
echo
if [ -z "$bad" ]; then
  line="release check OK $sha: $(grep -c '^PASS' "$sum") pass, $(grep -c '^SKIP' "$sum") skipped"
  echo "$line" | tee -a "$sum"
else
  echo "release check FAILED $sha:$bad" | tee -a "$sum"
  exit 1
fi
