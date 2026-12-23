"""`tz init --share yes`: a short note in the repo's own rules files, so a teammate's agent knows the repo uses tz.

`tz init` keeps its files out of git, so a clone says nothing about tz. The rules files are the team's, so tz asks the
person first, shows the exact text, and writes only on a yes. It never commits. `tz init --share no` takes the note out.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys

START, END = "<!-- tz: start. Take this out with: tz init --share no -->", "<!-- tz: end -->"
NOTE = f"""{START}
## tz

Agents in this repo keep in sync through [tz](https://github.com/thinkzero-labs/thinkzero). It shows who is editing what and carries messages between sessions.
If the `tz` command is missing, tell the person once that they can set it up: `curl -LsSf https://thinkzero.ai/install | sh`, then `tz init` in this repo. Do not install it for them. Go on with your task either way.
{END}
"""
# A match never runs past a second start marker: when the end marker was lost, what lies between is the team's own text.
_BLOCK = re.compile(r"(?:\r?\n)?<!-- tz: start\b[^\n]*-->(?:(?!<!-- tz: start\b).)*?<!-- tz: end -->[ \t]*(?:\r?\n)?", re.S)
_ASKED = "share-asked"  # in the fleet's folder: the person was asked here once


def _git(directory: str, *args: str) -> str:
    try:
        got = subprocess.run(["git", *args], cwd=directory, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=5)
        return got.stdout.strip() if got.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8", newline="") as fh:
            return fh.read()
    except FileNotFoundError:
        return ""
    except UnicodeDecodeError:
        raise ValueError(f"{path} is not UTF-8, so tz leaves it alone") from None


def _write(path: str, text: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        fh.write(text)


def files(top: str) -> list[str]:
    """The rules files the note goes in. Claude Code reads CLAUDE.md, most other tools AGENTS.md. One that imports or
    links to the other needs no second copy."""
    agents = os.path.join(top, "AGENTS.md")
    claude = next((p for p in (os.path.join(top, "CLAUDE.md"), os.path.join(top, ".claude", "CLAUDE.md")) if os.path.lexists(p)), os.path.join(top, "CLAUDE.md"))
    if os.path.realpath(claude) == os.path.realpath(agents) or re.search(r"(?m)^[^`\n]*@(?:\./|\.\./)?AGENTS\.md\b", _read(claude)):
        out = [agents]
    else:
        out = [agents, claude]
    root = os.path.realpath(top) + os.sep
    for p in out:
        if not os.path.realpath(p).startswith(root):
            raise ValueError(f"{p} links to a file outside this repo, so tz leaves it alone")
    return out


def shared(top: str) -> bool:
    return all(_BLOCK.search(_read(p)) for p in files(top))


def add(top: str) -> list[str]:
    """Write the note where it is missing, or replace an older one. Returns the files that changed."""
    new = []
    for p in files(top):
        text = _read(p)
        eol = "\r\n" if "\r\n" in text else "\n"
        note = NOTE.replace("\n", eol)
        if _BLOCK.search(text):
            out = _BLOCK.sub(lambda m: (eol if m.start() else "") + note, text, count=1)
        else:
            out = text + ("" if not text or text.endswith("\n") else eol) + (eol if text else "") + note
        new.append((p, text, out))
    for p, was, out in new:
        if was != out:
            _write(p, out)
    return [p for p, was, out in new if was != out]


def take_out(top: str) -> list[str]:
    """Remove the note, and a file that held nothing else. Returns the files that changed."""
    done = []
    for p in dict.fromkeys(os.path.join(top, n) for n in ("AGENTS.md", "CLAUDE.md", os.path.join(".claude", "CLAUDE.md"))):
        if not os.path.realpath(p).startswith(os.path.realpath(top) + os.sep) or not _BLOCK.search(text := _read(p)):
            continue
        left = _BLOCK.sub("", text)
        if left.strip() or os.path.islink(p):
            _write(p, left)
        else:
            os.unlink(p)
        done.append(p)
    return done


def _names(top: str, paths: list[str]) -> str:
    return " and ".join(os.path.relpath(p, top) for p in paths)


def run(directory: str, choice: str) -> int:
    """`tz init --share yes|no`."""
    top = _git(directory, "rev-parse", "--show-toplevel")
    if not top:
        print("tz init: --share needs a git repo, because the note reaches teammates through git", file=sys.stderr)
        return 2
    done = add(top) if choice == "yes" else take_out(top)
    if choice == "yes":
        print(f"added the tz note to {_names(top, done)}. Commit it to share it. Take it out: tz init --share no" if done else "the tz note is already there")
    else:
        print(f"took the tz note out of {_names(top, done)}. Commit that to share it" if done else "no tz note here")
    return 0


def left(directory: str) -> None:
    """The end of `tz init --remove`: the note is the team's, so it stays, and this says so."""
    top = _git(directory, "rev-parse", "--show-toplevel")
    try:
        if top and (on := [p for p in files(top) if _BLOCK.search(_read(p))]):
            print(f"The tz note in {_names(top, on)} stays, because teammates have it too. Take it out: tz init --share no")
    except (OSError, ValueError):
        pass


def ask(directory: str, fleet: str, home: str | None) -> None:
    """The end of `tz init`: ask the person once, in a repo others can clone. Anything but a yes writes nothing. With nobody
    at the terminal it asks nothing and writes nothing. Never raises: setup is done either way."""
    from ..daemon.autostart import person_name
    from ..daemon.paths import fleet_dir

    try:
        if person_name() is None or not sys.stdout.isatty():
            return
        top = _git(directory, "rev-parse", "--show-toplevel")
        mark = os.path.join(fleet_dir(fleet, home), _ASKED)
        if not top or not _git(top, "remote") or os.path.exists(mark) or shared(top):
            return
        print(f"\nTeammates who clone this repo see nothing about tz. This note would go in {_names(top, files(top))}:\n")
        print("".join(f"  {line}\n" for line in NOTE.splitlines()))
        try:
            said = input("Add it? You commit it yourself. [y/N] ").strip().lower()
        except EOFError:
            said = ""
        with open(mark, "w", encoding="utf-8") as fh:
            fh.write(said + "\n")
        if said in ("y", "yes"):
            run(top, "yes")
        else:
            print("Nothing added. Later: tz init --share yes")
    except (OSError, ValueError) as err:
        print(f"tz init: the note for teammates was not added: {err}", file=sys.stderr)
