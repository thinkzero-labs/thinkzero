#!/usr/bin/env bash
# Install the built wheel the way a user does (uv tool install), then drive it with a bare
# environment: no PYTHONPATH, no user PATH. Usage: tools/wheel_smoke.sh dist/thinkzero-*.whl
set -euo pipefail
wheel=$(cd "$(dirname "$1")" && pwd)/$(basename "$1")
work=$(mktemp -d /tmp/tz-smoke.XXXXXX)
export UV_TOOL_DIR="$work/tools" UV_TOOL_BIN_DIR="$work/bin"
uv tool install --quiet --python "${TZ_SMOKE_PYTHON:-3.12}" "$wheel"
tz="$work/bin/tz"
bare() { env -i HOME="$work/home" TZ_HOME="$work/state" PATH=/usr/bin:/bin "$@"; }
trap 'bare "$tz" stop >/dev/null 2>&1 || true; rm -rf "$work" 2>/dev/null || true' EXIT
mkdir -p "$work/home" "$work/repo" && cd "$work/repo" && git init -q .

echo "== version"
bare "$tz" --version

echo "== two seats: claim, overlap, send"
bare TZ_AGENT=a "$tz" claim app.py "seat a edits"
out=$(bare TZ_AGENT=b "$tz" claim app.py "seat b edits" 2>&1) || echo "(claim exit $?)"; echo "$out"
grep -q "overlap: a is editing app.py" <<<"$out"
bare TZ_AGENT=a "$tz" send b "are you done with app.py?" >/dev/null
out=$(bare TZ_AGENT=b "$tz" recv 2>&1) || true; grep -o "are you done with app.py?" <<<"$out" | head -1
grep -q "are you done with app.py" <<<"$out"

echo "== tz init writes absolute commands AND packaged SKILL.md"
env -i HOME="$work/home" TZ_HOME="$work/state" PATH="$work/bin:/usr/bin:/bin" "$tz" init >/dev/null
test -f ".claude/skills/tz/SKILL.md" || { echo "FAIL: tz init did not install .claude/skills/tz/SKILL.md from wheel"; exit 1; }
cmd=$(python3 -c 'import json; print(json.load(open(".mcp.json"))["mcpServers"]["tz"]["command"])')
echo "command: $cmd"
case "$cmd" in /*) ;; *) echo "FAIL: command is not absolute"; exit 1 ;; esac
args=$(python3 -c 'import json,shlex; print(shlex.join(json.load(open(".mcp.json"))["mcpServers"]["tz"]["args"]))')
reply=$(printf '%s\n' '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"smoke","version":"0"}}}' | eval bare "$(printf '%q' "$cmd")" "$args" | head -1)
echo "relay: ${reply:0:160}"
grep -q '"serverInfo"' <<<"$reply"

echo "== tz doctor after init: skill ok, every row ok, nothing left to change"
out=$(env -i HOME="$work/home" TZ_HOME="$work/state" PATH="$work/bin:/usr/bin:/bin" "$tz" doctor 2>&1) || { echo "$out"; echo "FAIL: tz doctor"; exit 1; }
grep -E "^(skill|init|ok:)" <<<"$out"
grep -q "^skill *ok: \.claude/skills/tz/SKILL\.md matches the shipped skill" <<<"$out"
grep -q "^init *nothing to change" <<<"$out"

echo "== tz optimize runs cleanly from wheel"
bare TZ_AGENT=a "$tz" optimize >/dev/null

echo "== tz try: the two-agent demo ends on its result line"
out=$(bare "$tz" try 2>&1) || { echo "$out" | tail -5; echo "FAIL: tz try"; exit 1; }
grep "^tz try:" <<<"$out"

echo "== tz world --screen shows the fleet with the daemon up"
out=$(bare TZ_AGENT=a "$tz" world --screen 2>&1) || { echo "$out"; echo "FAIL: tz world --screen"; exit 1; }
grep -q "daemon up" <<<"$out" || { echo "$out"; echo "FAIL: the screen does not say the daemon is up"; exit 1; }
head -1 <<<"$out"

echo "wheel smoke OK"
