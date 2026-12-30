#!/usr/bin/env python3
"""Run the test suite in many processes at once. Most tests wait for a daemon, so this is far faster than one process.

    python3 tools/run_tests.py [-j N] [--shard 1/3] [name ...]

A name is a folder, file, module, class or test: tests/core, tests.face.test_init_hooks. None means every test.
Big runs on one machine take turns, because several at once start several processes for each CPU and tests with
a time limit then fail. TZ_TESTS_TURN=0 runs at once.
Exit 0 only when every test that was found also ran and none failed."""
import argparse
import concurrent.futures
import os
import re
import signal
import subprocess
import sys
import time
import unittest
import warnings

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
AT_ONCE = 8  # tests one process runs, so a slow file is shared out


def ids(suite):
    for item in suite:
        if isinstance(item, unittest.TestSuite):
            yield from ids(item)
        else:
            yield item.id()


def find(names):
    loader, found = unittest.TestLoader(), []
    for name in names or ["tests"]:
        if os.path.isdir(folder := name.replace(".", "/")):
            suite = loader.discover(folder, top_level_dir=".")
        else:
            suite = loader.loadTestsFromName(name.removesuffix(".py").strip("/").replace("/", "."))
        found += ids(suite)
    if loader.errors:
        sys.exit("cannot load the tests:\n" + "\n".join(loader.errors))
    return list(dict.fromkeys(found))


def parts(tests):
    """Up to AT_ONCE tests of one class each, so what a class sets up once is set up in few places."""
    classes = {}
    for test in tests:
        classes.setdefault(test.rpartition(".")[0], []).append(test)
    return [group[i:i + AT_ONCE] for group in classes.values() for i in range(0, len(group), AT_ONCE)]


def run(part, limit, env):
    start = time.monotonic()
    try:
        p = subprocess.run([sys.executable, "-W", "error", "-m", "unittest", "--durations", "3", *part], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace", timeout=limit, env=env)
        code, out = p.returncode, p.stdout
    except subprocess.TimeoutExpired as err:
        code, out = 1, (err.stdout or b"").decode("utf-8", "replace") + f"\nstopped after {limit} s: {' '.join(part)}"
    ran = re.findall(r"^Ran (\d+) tests? in", out, re.M)
    skipped = re.findall(r"^(?:OK|FAILED) \(.*?skipped=(\d+)", out, re.M)
    return part, code, out, int(ran[-1]) if ran else 0, int(skipped[-1]) if skipped else 0, time.monotonic() - start


def turn(todo, at_once):
    """Hold this machine's turn for a big run until the process ends. A small run, or a machine with no such lock, goes ahead."""
    if len(todo) <= 2 * at_once or os.environ.get("TZ_TESTS_TURN") == "0":
        return None
    try:
        import fcntl
        path = os.environ.get("TZ_TESTS_LOCK") or f"/tmp/tz-tests-{os.getuid()}.lock"  # not TMPDIR: tz scratch gives every run its own
        lock = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0), 0o600)  # never empties a file, never follows a link left there
    except (ImportError, OSError):
        return None
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("another big test run is going on this machine, waiting for it (TZ_TESTS_TURN=0 runs at once)", flush=True)
        fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("names", nargs="*")
    ap.add_argument("-j", type=int, default=os.cpu_count() or 2, help="processes at once (default: one for each CPU)")
    ap.add_argument("--shard", default="1/1", help="run one part of the suite, as 2/3")
    ap.add_argument("--limit", type=float, default=600, help="seconds one process may take")
    a = ap.parse_args()
    nth, of = map(int, a.shard.split("/"))
    if not 1 <= nth <= of:
        ap.error("--shard is N/M, with N from 1 to M")
    os.chdir(ROOT)
    sys.path[:0] = [ROOT, os.path.join(ROOT, "src")]
    env = {**os.environ, "PYTHONPATH": os.path.join(ROOT, "src")}  # this checkout, whatever tz is installed. Copied now: loading the tests moves TMPDIR
    warnings.simplefilter("error")  # finding the tests compiles them, so a warning from the compiler shows up here only
    todo = parts(find(a.names))[nth - 1::of]
    held = turn(todo, a.j)  # kept open until the process ends
    want, start, bad, slow = sum(map(len, todo)), time.monotonic(), [], []
    ran = skipped = 0
    if not want:
        sys.exit("no tests found")
    with concurrent.futures.ThreadPoolExecutor(max(1, a.j)) as pool:
        jobs = [pool.submit(run, part, a.limit, env) for part in todo]
        signal.signal(signal.SIGINT, lambda *_: (pool.shutdown(wait=False, cancel_futures=True), os._exit(130)))  # Ctrl-C starts no more parts
        for job in concurrent.futures.as_completed(jobs):
            part, code, out, n, s, _ = job.result()
            ran, skipped = ran + n, skipped + s
            slow += [(float(t), name) for t, name in re.findall(r"^([\d.]+)s\s+\S+ \((\S+)\)", out, re.M)]
            if code or n != len(part):
                bad.append(part)
                print(f"{out}\nFAILED, run it again: python3 -W error -m unittest {' '.join(part)}\n", flush=True)
    print("slowest: " + ", ".join(f"{name.rpartition('.')[2]} {t:.0f} s" for t, name in sorted(slow, reverse=True)[:5]))
    print(f"{ran} of {want} tests ran, {skipped} skipped, {len(bad)} of {len(todo)} parts failed, {time.monotonic() - start:.0f} s with {a.j} at once")
    return 1 if bad or ran != want else 0


if __name__ == "__main__":
    sys.exit(main())
