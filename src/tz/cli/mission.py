"""Mission control at the end of setup: the Fleet page of this fleet, served in the background and opened once.

`tz fleet` holds a terminal. Setup cannot, so it starts the same page in a process of its own and writes the address
to `page.addr` in the fleet folder. Later calls reuse that page. It stops with `tz stop`, `tz fleet --stop`, or after
`IDLE_S` with no request: an open tab keeps it, a hidden one does not poll.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

IDLE_S = 8 * 3600.0
START_S = 6.0  # the first read of a long log is slow
ADDR = "page.addr"


def addr_path(fleet: str, home: str | None) -> Path:
    from ..daemon.paths import fleet_log_path

    return Path(fleet_log_path(fleet, home)).parent / ADDR


def wants_page() -> bool:
    """May setup open a browser? Only for a person at a terminal on the computer in front of them."""
    from ..daemon.autostart import person_name

    env = os.environ
    if any(env.get(k, "").strip() for k in ("SSH_CONNECTION", "SSH_TTY", "CI", "TZ_NO_OPEN")):
        return False
    if sys.platform.startswith("linux") and not any(env.get(k, "").strip() for k in ("DISPLAY", "WAYLAND_DISPLAY")):
        return False
    try:
        return person_name() is not None and sys.stdout.isatty()
    except (AttributeError, ValueError, OSError):
        return False


def saved(fleet: str, home: str | None) -> dict[str, Any]:
    try:
        got = json.loads(addr_path(fleet, home).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return got if isinstance(got, dict) and type(got.get("port")) is int and type(got.get("pid")) is int else {}


def answers(got: dict[str, Any]) -> bool:
    """Is it our page on that port? After a reboot the pid and the port can both belong to something else, also to another user."""
    from ..web.door import proof

    if not got:
        return False
    ask, key = os.urandom(16).hex(), got.get("key")  # a page of an older tz has no key and answers with its id, to the bare address only
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{got['port']}/{ADDR}{'?' + ask if key else ''}", timeout=1.0) as r:
            return bool(json.loads(r.read(200)).get("id") == (proof(key, ask) if key else got.get("id")))
    except (OSError, ValueError, AttributeError):
        return False


def stop_page(fleet: str, home: str | None) -> bool:
    got = saved(fleet, home)
    live = answers(got)  # never signal a pid that is not ours
    if live:
        try:
            os.kill(got["pid"], signal.SIGTERM)
        except OSError:
            live = False
    return live  # the file stays: setup opens the page once, and the next start writes its own address there


def start_page(fleet: str, home: str | None) -> str | None:
    """The address of this fleet's page, starting it if it is not up. None when it did not start."""
    from .. import __version__
    from ..web.page import person_of

    got = saved(fleet, home)
    if answers(got):
        if got.get("version") == __version__ and got.get("key") and got.get("me") == person_of(fleet, home):
            return f"http://127.0.0.1:{got['port']}/"
        stop_page(fleet, home)  # an older tz serves it, or it sends under the name the person had before
    root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([root, *filter(None, env.get("PYTHONPATH", "").split(os.pathsep))]))
    cmd = [sys.executable, "-P", "-m", "tz.cli.mission", fleet, os.path.abspath(home) if home else ""]
    try:
        child = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=env, cwd="/", start_new_session=True, close_fds=True)
    except OSError:
        return None
    end = time.monotonic() + START_S
    while time.monotonic() < end and child.poll() is None:
        now = saved(fleet, home)
        if now.get("pid") == child.pid and answers(now):
            child.returncode = 0  # it outlives this process on purpose: no ResourceWarning at exit
            return f"http://127.0.0.1:{now['port']}/"
        time.sleep(0.03)
    if child.poll() is None:
        child.terminate()
        child.wait()
    return None


def way_in(fleet: str, home: str | None) -> str | None:
    """A link to the running page with a new code in it. It lets one browser in."""
    from ..web.door import link

    got = saved(fleet, home)
    if not answers(got):
        return None
    addr = f"127.0.0.1:{got['port']}"
    ask = urllib.request.Request(f"http://{addr}/code", b"{}", {"Origin": f"http://{addr}", "Content-Type": "application/json", "X-Fleet-Action": "code", "X-Fleet-Key": str(got.get("key"))})
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(ask, timeout=5.0) as r:
            return link(addr, json.loads(r.read(200))["code"])
    except (OSError, ValueError, KeyError):
        return None


def show(fleet: str, home: str | None) -> bool:
    from ..web import door

    url = way_in(fleet, home)
    return bool(url) and door.show(addr_path(fleet, home).parent, str(url))


def after_setup(fleet: str, home: str | None, *, open_it: bool = True) -> str:
    """The last line of `tz init` and `tz join`: where the person steers from. The first setup of a fleet opens it."""
    if open_it and wants_page() and not addr_path(fleet, home).exists() and (url := start_page(fleet, home)):
        if show(fleet, home):
            return f"mission control is open in your browser: {url}  Back to it any time: tz fleet"
        return f"mission control: open {way_in(fleet, home) or url}  Back to it any time: tz fleet"
    return "mission control, the page you steer from: tz fleet"


def serve(fleet: str, home: str | None, idle_s: float = IDLE_S) -> int:
    """The background process. It leaves when nobody has asked for the page in `idle_s`, or when another took its place."""
    from .. import __version__
    from ..web.door import proof
    from ..web.page import Web, make, person_of

    seen, me = [time.monotonic()], os.urandom(8).hex()

    class Page(Web):
        def do_GET(self) -> None:
            path, _, ask = self.path.partition("?")
            if path == f"/{ADDR}":  # `answers` asks who this is. It is not a person looking
                return self.out(200, {"id": proof(self.server.door.key, ask)}) if self.headers.get("Host") == self.server.addr else self.send_error(403)
            super().do_GET()

        def keyed(self) -> bool:
            if ok := super().keyed():
                seen[0] = time.monotonic()
            return ok

    # A free port, picked at random at each start. On an address that comes back, another program could have served its own files while
    # this was down, and a browser that saw them can keep them and run them later in the real page
    try:
        server = make(0, fleet=fleet, home=home, me=(person := person_of(fleet, home)))
    except OSError:
        return 1
    server.RequestHandlerClass = Page
    try:
        server.world.read()
    except (OSError, ValueError):
        pass  # the page says the fleet cannot be read
    path, mine = addr_path(fleet, home), {"id": me, "pid": os.getpid(), "port": server.server_port, "version": __version__, "key": server.door.key, "me": person}
    tmp = path.with_name(f"{ADDR}.{os.getpid()}")
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
        json.dump(mine, fh)
    os.replace(tmp, path)
    checked = [0.0]

    def tick() -> None:  # serve_forever calls this about twice a second
        now = time.monotonic()
        if now - checked[0] < 2:
            return
        checked[0] = now
        if now - seen[0] > idle_s or saved(fleet, home).get("id") != me:
            raise SystemExit(0)

    server.service_actions = tick
    server.daemon_threads = True
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(serve(sys.argv[1], sys.argv[2] or None))
