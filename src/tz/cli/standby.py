"""`tz take --wait`: a seat that stands ready for work.

`tz take` answers at once. With `--wait` it tries again each time the fleet's log shows a task that is new, handed
back, finished or cancelled, until it gets one or the time is up. It reads the log as a file between tries, so a seat
that waits makes about one call a minute. That one call is for what no log line announces: a task offered by name to a
seat that closed becomes free for any seat 15 minutes after the close. A fleet with no log on this machine (a joined
remote one) is asked every `REMOTE_S` instead.
"""

from __future__ import annotations

import os
import re
import time
from typing import Any, Callable

HOURS = 12  # as tz wait --mail: a background command should not run for days
POLL_S = 1.0
REMOTE_S = 15.0
AGAIN_S = 60.0
_TASK = re.compile(rb'"kind":\s*"task\.(add|hand|end|cancel)"')  # what can make a task ready: a new one, one handed back, one a waiting task needed


def got(res: dict[str, Any]) -> bool:
    """A take that returned a task, or a refusal: either ends the wait."""
    return "refused" in res or isinstance(res.get("ok"), dict)


def wait_take(take: Callable[[], dict[str, Any]], log_path: str | None, timeout: float, *, poll: float = POLL_S, remote: float = REMOTE_S, again: float = AGAIN_S) -> dict[str, Any]:
    """The first take that returns a task or a refusal. The last empty reply when `timeout` seconds pass with none."""
    deadline = time.monotonic() + timeout
    local = bool(log_path) and os.path.isfile(str(log_path))
    offset = os.path.getsize(str(log_path)) if local else 0  # read before the first take, so a task offered during it is not missed
    res = take()
    last, part = time.monotonic(), b""  # part: the end of a line the log had only half written
    while not got(res) and time.monotonic() < deadline:
        time.sleep(min(poll, max(0.0, deadline - time.monotonic())))
        if local:
            try:
                size = os.path.getsize(str(log_path))
                if size < offset:  # the log was replaced: start over and ask once
                    offset, part, seen = 0, b"", True
                else:
                    with open(str(log_path), "rb") as fh:
                        fh.seek(offset)
                        data = part + fh.read(size - offset)
                    offset, part, seen = size, data[data.rfind(b"\n") + 1:], bool(_TASK.search(data))
            except OSError:
                seen = False
            if not seen and time.monotonic() - last < again:
                continue
        elif time.monotonic() - last < remote:
            continue
        res, last = take(), time.monotonic()
    return res
