"""Where the user's home is. No imports from tz, so `stand` and `face` can both use it."""

from __future__ import annotations

import os

NO_HOME = "cannot find a home folder: HOME is unset and this user has no passwd entry. Set TZ_HOME to a folder you own"


def user_home() -> str:
    """`~` expanded. With no HOME and no passwd entry it stays a literal `~`; refuse that by name."""
    if (path := os.path.expanduser("~")).startswith("~"):
        raise ValueError(NO_HOME)
    return path
