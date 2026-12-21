"""`tz verify`: check that each record in the log was signed by the seat that wrote it and has not changed since.

Reads the fleet folder only. No daemon is needed, and no private key except for `--export checkpoint` and the
signatures inside `--export aat`."""
from __future__ import annotations

import json
import os
import sys
from typing import TextIO

from .output import EXIT_ERR, EXIT_MISS, fail

FORMATS = ("receipts", "checkpoint", "keys", "aat", "otlp")


def run_verify(fleet: str | None, home: str | None, since: int = 0, export: str | None = None, out_path: str | None = None, json_out: bool = False, out: TextIO | None = None) -> int:
    from ..daemon.paths import fleet_dir
    from ..proof import verify as pv

    if not (fleet := fleet or os.environ.get("TZ_FLEET")):
        return fail("verify", "no fleet named", "tz verify --fleet <name>")
    folder = fleet_dir(fleet, home)
    if not os.path.exists(os.path.join(folder, "log.jsonl")):
        return fail("verify", f"no log yet in {folder}", "tz doctor", code=EXIT_MISS)
    if export:
        return _export(folder, export, since, out_path, out)
    out = out or sys.stdout
    rep = pv.check(folder, since=since)
    if json_out:
        print(json.dumps(rep, ensure_ascii=False, sort_keys=True), file=out)
        return 0 if rep["ok"] and rep["receipts"] else (EXIT_ERR if not rep["ok"] else EXIT_MISS)
    head = f"{rep['head']['seq']}:{(rep['head']['sha256'] or '')[:16]}"
    if not rep["ok"]:
        print(f"fail tz verify: fleet {rep['fleet']}, {len(rep['problems'])} problem{'s' if len(rep['problems']) != 1 else ''}, head {head}", file=out)
        for p in rep["problems"][:20]:
            print(f"  {p['what']}{'' if p['seq'] is None else ' at seq ' + str(p['seq'])}: {p['detail']}", file=out)
        if len(rep["problems"]) > 20:
            print(f"  and {len(rep['problems']) - 20} more: tz verify --json", file=out)
        print(f"next: compare with a backup in {os.path.join(folder, 'backups')}, then tz doctor", file=out)
        return EXIT_ERR
    if not rep["receipts"]:
        print(f"ok log {rep['records']} records, head {head}, {rep['marks']} marks match. No receipts yet: the daemon signs each record from the next one it writes", file=out)
        print("next: run tz doctor to see the daemon's version; receipts need this tz or newer", file=out)
        return EXIT_MISS
    seats = ", ".join(f"{s} {n}" for s, n in rep["seats"].items())
    skipped = rep["receipts"] - rep["signatures_checked"]
    print(f"ok tz verify: fleet {rep['fleet']}, {rep['receipts']} receipts from seq {rep['first_signed']} to {rep['records']}, every one signed by its seat and matching the log", file=out)
    torn = f", {rep['torn']} torn lines skipped" if rep["torn"] else ""
    print(f"  log: {rep['records']} records, head {head}, {rep['marks']} marks match{torn}", file=out)
    print(f"  signatures: {rep['signatures_checked']} checked{f', {skipped} at or before seq {since} not checked' if skipped else ''}", file=out)
    print(f"  seats: {seats}", file=out)
    if rep["first_signed"] and rep["first_signed"] > 1:
        print(f"  records 1 to {rep['first_signed'] - 1} were written before signing began, so only the log's hash chain covers them", file=out)
    print("next: tz verify --export receipts --out receipts.jsonl, or --export otlp for an OpenTelemetry collector", file=out)
    return 0


def _export(folder: str, fmt: str, since: int, out_path: str | None, out: TextIO | None) -> int:
    from ..proof import verify as pv

    if fmt not in FORMATS:
        return fail("verify", f"--export takes {', '.join(FORMATS)}, not {fmt!r}", "tz verify -h")
    try:
        if fmt in ("receipts", "aat"):
            lines = list(pv.export_receipts(folder, since) if fmt == "receipts" else pv.export_aat(folder, since))
            text = "".join(line + "\n" for line in lines)
        else:
            obj = pv.export_checkpoint(folder) if fmt == "checkpoint" else pv.export_keys(folder) if fmt == "keys" else pv.export_otlp(folder, since)
            text, lines = json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n", [None]
    except ValueError as err:
        return fail("verify", err, "tz verify")
    if out_path:
        with open(out_path, "w", encoding="utf-8") as fh:
            fh.write(text)
        print(f"ok wrote {len(lines)} {fmt} line{'s' if len(lines) != 1 else ''} to {out_path}", file=out or sys.stderr)
    else:
        (out or sys.stdout).write(text)
    return 0 if lines else EXIT_MISS
