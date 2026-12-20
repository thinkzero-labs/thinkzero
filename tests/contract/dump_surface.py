"""Print the argv surface of whichever tz this interpreter imports, as JSON.

Run by test_surface.py under the build being tested: this checkout (PYTHONPATH=src) or an installed tz (its own
interpreter), so the installed build is held to the same fixture. Stdlib only, no imports from the test package.

stdin: a JSON object {verb: [minimal argv]} to try parsing. stdout: {"verbs": {...}, "parses": {verb: exit code}}.
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import sys

from tz.__main__ import build_parser


def shape(sp: argparse.ArgumentParser) -> dict:
    flags, pos = {}, []
    for a in sp._actions:
        if isinstance(a, argparse._HelpAction):
            continue
        extra = {"choices": sorted(map(str, a.choices))} if a.choices else {}
        if a.option_strings:
            flags["|".join(a.option_strings)] = {"kind": type(a).__name__.removeprefix("_").removesuffix("Action"), **extra}
        else:
            pos.append({"name": a.dest, "nargs": a.nargs if a.nargs is None or isinstance(a.nargs, str) else int(a.nargs), **extra})
    return {"flags": dict(sorted(flags.items())), "positionals": pos}


def main() -> int:
    parser = build_parser()
    verbs = next(a for a in parser._actions if isinstance(a, argparse._SubParsersAction)).choices
    tries = json.loads(sys.stdin.read() or "{}")
    parses = {}
    for verb, rest in tries.items():
        try:
            with contextlib.redirect_stderr(io.StringIO()):
                parser.parse_args([verb, *rest])
            parses[verb] = 0
        except SystemExit as e:  # argparse exits 2 on a bad argv
            parses[verb] = e.code
    aliases = {n: next(m for m, p in verbs.items() if p is sp) for n, sp in verbs.items()}
    out = {
        "verbs": {n: shape(sp) for n, sp in sorted(verbs.items())},
        "aliases": {n: first for n, first in sorted(aliases.items()) if first != n},
        "parses": parses,
    }
    json.dump(out, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
