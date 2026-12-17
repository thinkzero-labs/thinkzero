"""`tz --version`: a checkout says which commit it is, an installed copy says the release."""

from __future__ import annotations

import json
import os
import subprocess


def local_tag(direct_url: str | None) -> str:
    """What the installer recorded about where this copy came from (PEP 610 `direct_url.json`).
    `+g<sha>` for a git install, `+local` for a folder install, nothing for a release from an index."""
    try:
        rec = json.loads(direct_url or "")
    except ValueError:
        return ""
    if not isinstance(rec, dict):
        return ""
    vcs = rec.get("vcs_info")
    sha = str(vcs.get("commit_id") or "")[:7] if isinstance(vcs, dict) else ""
    if len(sha) == 7 and all(c in "0123456789abcdef" for c in sha):
        return f"+g{sha}"
    return "+local" if isinstance(rec.get("dir_info"), dict) else ""


def _installed(release: str) -> str:
    try:
        from importlib.metadata import distribution

        return release + local_tag(distribution("thinkzero").read_text("direct_url.json"))
    except Exception:  # no metadata, or metadata we cannot read: say the release
        return release


def version_string(release: str, pkg_dir: str | None = None) -> str:
    """`2.2.0`, or `2.2.0+g<sha>` and `.dirty` for tracked edits when the package sits in a git work tree.
    An installed copy built from a folder says `2.2.0+local`. One git call, two seconds at most.
    Any problem gives the plain release."""
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__))) if pkg_dir is None else os.path.abspath(pkg_dir)
    parts = here.split(os.sep)
    if "site-packages" in parts or "dist-packages" in parts:  # installed, even if the venv lives inside some repo
        return _installed(release) if pkg_dir is None else release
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
