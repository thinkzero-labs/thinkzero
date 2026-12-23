#!/usr/bin/env python3
"""A stand-in for the claude CLI's background sessions, with the rules seen live on 2.1.352 (21 Dec 2026).

State is one JSON file ($FAKE_CLAUDE). A resume starts a copy when the session runs, when any flag is passed, or while
`reviving` is set. `agents --json` leaves out pid and status for a session with no process. `ctl` injects faults: the
listing fails, prints a warning line, leaves out or lags a session, or the CLI words its answer another way."""
import fcntl, json, os, sys, time
sys.stdout.reconfigure(encoding="utf-8")  # like the real one, whatever the locale
path, a = os.environ["FAKE_CLAUDE"], sys.argv[1:]
lock = open(path + ".lock", "a"); fcntl.flock(lock, fcntl.LOCK_EX)  # two at once would undo each other's changes
db = json.load(open(path)) if os.path.exists(path) else {"n": 0, "s": [], "calls": []}
db["calls"].append(a); ctl = db.setdefault("ctl", {})
def new(name, prompt):
    db["n"] += 1
    sid = f"{db['n']:08x}-0000-4000-8000-000000000000"
    db["s"].append({"id": sid[:8], "sessionId": sid, "name": name, "cwd": os.getcwd(), "pid": 1000 + db["n"], "status": "busy", "state": "working", "prompts": [prompt]})
    return db["s"][-1]
if a[:1] == ["agents"]:
    if ctl.get("fail") or (ctl.get("fail_after_start") and any("-n" in c for c in db["calls"])):
        json.dump(db, open(path, "w")); sys.exit("agents: cannot reach the supervisor")
    if ctl.get("warn"): print("warning: a new version is available")
    lag = ("pid", "status") if ctl.get("lag") else ()
    print(json.dumps([{k: v for k, v in s.items() if v is not None and k not in ("prompts", "reviving", *lag)} for s in db["s"] if not ctl.get("hide")]))
elif a[:1] == ["stop"]:
    s = next(s for s in db["s"] if s["id"] == a[1]); s.update(pid=None, status=None, state="stopped"); print("stopped", a[1])
elif a[:1] == ["--bg"]:
    if db.get("broken"): json.dump(db, open(path, "w")); sys.exit("cannot reach the supervisor")
    if "--resume" in a:
        time.sleep(ctl.get("slow", 0))
        s = next(s for s in db["s"] if s["sessionId"] == a[a.index("--resume") + 1])
        if a[1] == "--resume" and len(a) == 4 and not s["pid"] and not s.get("reviving"):
            s.update(pid=5000 + db["n"], status="busy", state="working"); s["prompts"].append(a[3])
            print(f"note: woke session {s['id']} with its saved options (-n).", file=sys.stderr)
        else: s = new(a[-1], a[-1])
    else: s = new(a[a.index("-n") + 1], next(x for x in a if x.startswith("You are seat")))
    print(f"{ctl.get('word', 'backgrounded')} · {ctl.get('says') or s['id']} · {s['name']}")
json.dump(db, open(path, "w"))
