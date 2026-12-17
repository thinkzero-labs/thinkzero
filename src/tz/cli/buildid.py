"""`tz --version`: a checkout says which commit it is, an installed copy says the release."""

from __future__ import annotations

import os
import subprocess


def version_string(release: str, pkg_dir: str | None = None) -> str:
    """`2.2.0`, or `2.2.0+g<sha>` and `.dirty` for tracked edits when the package sits in a git work tree.
    One git call, two seconds at most. Any problem gives the plain release."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if pkg_dir is None else os.path.abspath(pkg_dir)
    parts = here.split(os.sep)
    if "site-packages" in parts or "dist-packages" in parts:  # installed, even if the venv lives inside some repo
        return release
    top = here
    while not os.path.lexists(os.path.join(top, ".git")):
        parent = os.path.dirname(top)
        if parent == top:
            return release
        top = parent
    try:
        res = subprocess.run(["git", "-C", here, "status", "--porcelain=v2", "--branch", "--untracked-files=no"],
                             capture_output=True, text=True, timeout=2, check=False)
    except (OSError, subprocess.SubprocessError):
        return release
    if res.returncode != 0:
        return release
    sha, dirty = "", False
    for line in res.stdout.splitlines():
        if line.startswith("# branch.oid "):
            sha = line.split()[2][:7]
        elif not line.startswith("#"):
            dirty = True
    if len(sha) < 7 or any(c not in "0123456789abcdef" for c in sha):
        return release
    return f"{release}+g{sha}" + (".dirty" if dirty else "")
