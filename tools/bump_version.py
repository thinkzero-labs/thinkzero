"""Set the tz version everywhere it is written, or check that every copy matches.

`src/tz/__init__.py` holds the version. The files below need their own copy, because a JSON manifest or a
README cannot read Python. Edit the version only with this script.

    python3 tools/bump_version.py 2.1.1    # write 2.1.1 into every copy
    python3 tools/bump_version.py --check  # print the version, or exit 1 and list each copy that differs
"""
from __future__ import annotations

import json
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
INIT = "src/tz/__init__.py"
INIT_RE = re.compile(r'^(__version__ = ")([^"]+)(")', re.M)
# File, the pattern its version sits in, and how many copies the file holds.
JSON_VER = re.compile(r'("version": ")([^"]+)(")')
COPIES = (
    ("server.json", JSON_VER, 2),
    (".claude-plugin/plugin.json", JSON_VER, 1),
    (".claude-plugin/marketplace.json", JSON_VER, 2),
    ("packages/pi-extension/package.json", JSON_VER, 1),
    ("packages/opencode-plugin/package.json", JSON_VER, 1),
    ("packages/openclaw-plugin/package.json", JSON_VER, 1),
    ("packages/agent-plugin/plugin.json", JSON_VER, 1),
    ("packages/hermes-plugin/plugin.yaml", re.compile(r"^(version: \"?)([^\"\s]+)(\"?)$", re.M), 1),
    ("README.md", re.compile(r"(tz --version +# tz )(\S+)()"), 1),
)
VERSION = re.compile(r"\d+\.\d+\.\d+(?:(?:a|b|rc)\d+)?")


def current() -> str:
    return INIT_RE.search((ROOT / INIT).read_text(encoding="utf-8"))[2]


def mismatches(version: str) -> list[str]:
    bad = []
    for rel, pat, count in COPIES:
        found = [m[2] for m in pat.finditer((ROOT / rel).read_text(encoding="utf-8"))]
        if len(found) != count or any(v != version for v in found):
            bad.append(f"{rel}: {found or 'no version found'}, want {count} x {version}")
    return bad


def write(version: str) -> None:
    """Build and check every new text first, so a bad file leaves the tree untouched."""
    new = {}
    for rel, pat, _ in ((INIT, INIT_RE, 1), *COPIES):
        new[rel] = pat.sub(lambda m: m[1] + version + m[3], (ROOT / rel).read_text(encoding="utf-8"))
        if rel.endswith(".json"):
            json.loads(new[rel])
    for rel, text in new.items():
        (ROOT / rel).write_text(text, encoding="utf-8")


def main(argv: list[str]) -> int:
    if argv == ["--check"]:  # prints the version when every copy matches
        bad = mismatches(version := current())
        for line in bad:
            print(line, file=sys.stderr)
        if not bad:
            print(version)
        return 1 if bad else 0
    if len(argv) != 1 or not VERSION.fullmatch(argv[0]):
        print("usage: bump_version.py X.Y.Z | --check", file=sys.stderr)
        return 2
    write(argv[0])
    bad = mismatches(argv[0])
    for line in bad:
        print(line, file=sys.stderr)
    if not bad:
        print(f"tz {argv[0]} in {INIT} and {len(COPIES)} more files")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
