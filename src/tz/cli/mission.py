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
    """Is it our page on that port? After a reboot the pid and the port can both belong to something else."""
    if not got:
        return False
    try:
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(f"http://127.0.0.1:{got['port']}/{ADDR}", timeout=1.0) as r:
            return json.loads(r.read(200)).get("id") == got.get("id")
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
    return live  # the file stays: setup opens the page once, and the next start takes the same address


def start_page(fleet: str, home: str | None) -> str | None:
    """The address of this fleet's page, starting it if it is not up. None when it did not start."""
    from .. import __version__

    got = saved(fleet, home)
    if answers(got):
        if got.get("version") == __version__:
            return f"http://127.0.0.1:{got['port']}/"
        stop_page(fleet, home)  # an older tz serves it
    root = str(Path(__file__).resolve().parents[2])
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(dict.fromkeys([root, *filter(None, env.get("PYTHONPATH", "").split(os.pathsep))]))
    cmd = [sys.executable, "-P", "-m", "tz.cli.mission", fleet, os.path.abspath(home) if home else "", str(got.get("port") or 0)]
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


def show(url: str) -> bool:
    import webbrowser

    try:
        return webbrowser.open(url)
    except (OSError, webbrowser.Error):
        return False


def after_setup(fleet: str, home: str | None, *, open_it: bool = True) -> str:
    """The last line of `tz init` and `tz join`: where the person steers from. The first setup of a fleet opens it."""
    if open_it and wants_page() and not addr_path(fleet, home).exists() and (url := start_page(fleet, home)):
        if show(url):
            return f"mission control is open in your browser: {url}  Back to it any time: tz fleet"
        return f"mission control: open {url}  Back to it any time: tz fleet"
    return "mission control, the page you steer from: tz fleet"


def serve(fleet: str, home: str | None, port: int, idle_s: float = IDLE_S) -> int:
    """The background process. It leaves when nobody has asked for the page in `idle_s`, or when another took its place."""
    from .. import __version__
    from ..daemon.autostart import os_user
    from ..web.page import PORT, Web, make

    seen, me = [time.monotonic()], os.urandom(8).hex()

    class Page(Web):
        def do_GET(self) -> None:
            if self.path == f"/{ADDR}":  # `answers` asks who this is. It is not a person looking
                return self.out(200, {"id": me}) if self.headers.get("Host") == self.server.addr else self.send_error(403)
            seen[0] = time.monotonic()
            super().do_GET()

        def do_POST(self) -> None:
            seen[0] = time.monotonic()
            super().do_POST()

    server = None
    for want in dict.fromkeys((port or PORT, PORT, 0)):  # the address it had before, so an old tab finds it again
        try:
            server = make(want, fleet=fleet, home=home, me=os_user() or "human")
            break
        except OSError:
            continue
    if server is None:
        return 1
    server.RequestHandlerClass = Page
    try:
        server.world.read()
    except (OSError, ValueError):
        pass  # the page says the fleet cannot be read
    path, mine = addr_path(fleet, home), {"id": me, "pid": os.getpid(), "port": server.server_port, "version": __version__}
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
    sys.exit(serve(sys.argv[1], sys.argv[2] or None, int(sys.argv[3])))
