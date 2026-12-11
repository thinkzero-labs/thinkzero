"""Deterministic read/modify/write replay through the same soft lease used by edit hooks."""
from __future__ import annotations

import json
import subprocess
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

from ..daemon.autostart import hook_touch
from ..daemon.leases import LeaseStore


@dataclass
class Result:
    reads: int = 0
    edits: int = 0
    releases: int = 0
    hook_checks: int = 0
    warnings: int = 0
    discarded_reads: int = 0
    clobbers: int = 0
    wasted_edits: int = 0

    @property
    def calls(self) -> int:
        # Model-visible tool invocations, including refused edits and explicit releases.
        return self.reads + self.edits + self.releases


def replay(seats: int, *, shared: bool, enabled: bool, edits: int = 32) -> Result:
    if not 2 <= seats <= 8 or edits < 1:
        raise ValueError("use 2–8 agents and at least one edit per agent")
    result = Result()
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        repo = root / "repo"
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        home = str(root / "fleets")
        store = LeaseStore("replay", home)
        Path(store.folder).mkdir(parents=True)
        (Path(store.folder) / "log.jsonl").touch()  # the hook says nothing in a fleet with no log, so start one as the first tz call would
        paths = {seat: repo / ("shared" if shared else seat) for seat in (f"s{i}" for i in range(seats))}
        for path in set(paths.values()):
            path.write_text("", encoding="utf-8")

        def edit(seat: str, snapshot: str, i: int) -> bool:
            result.edits += 1
            path = paths[seat]
            if enabled:
                result.hook_checks += 1
                warning = hook_touch("replay", path.name, home=home, cwd=str(repo), agent=seat)
                if warning:
                    if " holds " not in warning:
                        raise RuntimeError(warning)
                    result.warnings += 1
                    return False
            path.write_text(f"{snapshot}{seat}/{i}\n", encoding="utf-8")
            return True

        def release(seat: str) -> None:
            result.releases += 1
            if not store.release(seat)["released"]:
                raise RuntimeError(f"missing lease for {seat}")

        waiting = list(paths)
        while waiting:
            # All first reads in a wave precede every first write in the same wave.
            snapshots = {s: paths[s].read_text(encoding="utf-8") for s in waiting}
            result.reads += len(snapshots)
            active, deferred = [], []
            for seat in waiting:
                if edit(seat, snapshots[seat], 0):
                    active.append(seat)
                else:
                    # The production hook warns but still creates a lease. A cooperative
                    # seat yields it, then reads a fresh snapshot on the next wave.
                    release(seat)
                    result.discarded_reads += 1
                    deferred.append(seat)
            if not active:
                raise RuntimeError("all agents deferred without a writer")
            for i in range(1, edits):
                snapshots = {s: paths[s].read_text(encoding="utf-8") for s in active}
                result.reads += len(snapshots)
                for seat in active:
                    if not edit(seat, snapshots[seat], i):
                        raise RuntimeError("unexpected overlap among admitted writers")
            if enabled:
                for seat in active:
                    release(seat)
            waiting = deferred
        for path in set(paths.values()):
            owners = [seat for seat in paths if paths[seat] == path]
            expected = {f"{seat}/{i}" for seat in owners for i in range(edits)}
            result.clobbers += len(expected - set(path.read_text(encoding="utf-8").splitlines()))
    result.wasted_edits = result.edits - (seats * edits - result.clobbers)
    return result


def main() -> int:
    passed = True
    for n in range(2, 9):
        for shared in (False, True):
            off = replay(n, shared=shared, enabled=False)
            on = replay(n, shared=shared, enabled=True)
            extra = (on.calls - off.calls) / off.calls
            ok = on.clobbers == 0
            if shared:
                ok = ok and off.clobbers > 0 and on.warnings > 0
            else:
                ok = (ok and off.clobbers == 0 and on.warnings == 0 and 0 <= extra < .05
                      and (on.calls - off.calls) / off.edits < .05)
            print(json.dumps({"seats": n, "layout": "shared" if shared else "disjoint",
                              "off": asdict(off), "on": asdict(on),
                              "extra_calls_per_edit": (on.calls - off.calls) / off.edits,
                              "extra_call_fraction": extra, "pass": ok}))
            passed = passed and ok
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
