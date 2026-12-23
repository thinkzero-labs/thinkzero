"""Who may use a page: one key for each page, and codes that hand it over.

The port is open to every user of this computer, so the page reads and sends only for a request that shows its key. The key
is made at the start, lives in memory and in the 0600 `page.addr`, and ends with the page. A browser gets it for a code that
works once. The code travels in a private file or in the terminal, never on a command line, which every user can read.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import secrets
import time
from pathlib import Path
from threading import Lock

CODE_S = 600.0


class Door:
    def __init__(self) -> None:
        self.key = secrets.token_urlsafe(32)
        self.codes: dict[str, float] = {}  # code -> when it ends
        self.lock = Lock()

    def code(self) -> str:
        with self.lock:
            now = time.monotonic()
            self.codes = {c: end for c, end in self.codes.items() if end > now}
            code = secrets.token_urlsafe(24)
            self.codes[code] = now + CODE_S
            return code

    def trade(self, code: object) -> str | None:
        """The key, for a code nobody used yet."""
        with self.lock:
            return self.key if self.codes.pop(code if isinstance(code, str) else "", 0.0) > time.monotonic() else None

    def opens(self, key: str | None) -> bool:
        return hmac.compare_digest((key or "").encode(), self.key.encode())


def proof(key: str, ask: str) -> str:
    """Shows that a page has the key, without the key: another program may have taken its port."""
    return hmac.new(key.encode(), ask.encode(), hashlib.sha256).hexdigest()


def link(addr: str, code: str) -> str:
    return f"http://{addr}/#code={code}"  # a browser does not send the part after #


def show(folder: Path, url: str) -> bool:
    """Open `url` in the browser by way of a file only this user can read."""
    import webbrowser

    page, tmp = folder / "page.html", folder / f"page.html.{os.getpid()}"
    try:
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            fh.write(f'<!doctype html><meta charset="utf-8"><meta name="referrer" content="no-referrer"><title>thinkzero</title>'
                     f'<meta http-equiv="refresh" content="0;url={url}"><p><a href="{url}">Open your fleet</a></p>\n')
        os.replace(tmp, page)
        return webbrowser.open(page.absolute().as_uri())
    except (OSError, webbrowser.Error):
        return False
