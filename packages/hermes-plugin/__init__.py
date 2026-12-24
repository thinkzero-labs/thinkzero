"""tz for Hermes: claim a file before each edit, show the brief when it changes, wake an idle session on mail.

Every decision is the `tz` CLI's. This file maps Hermes' hooks onto `tz hook` and `tz wait --mail`, and it never blocks
an edit unless tz says another agent holds the file: a missing, slow or broken tz lets the edit through.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shlex
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

EDIT_TOOLS = ("write_file", "patch")
HOOK_S = 5.0  # Hermes blocks the tool when a pre_tool_call callback runs past 30 s, so give up long before
WAIT_S = 300  # one `tz wait --mail`
MISS_S = 30.0  # the pause after a wait that ended early with no mail
MAX_WAKES = 10  # turns in a row that mail may start with no person in between
NOT_MADE = "Your edit was not made. If it is still not made when you finish, tell your user that, and who holds the file."  # last, because a model that goes on after a refusal may report the edit as done
MAIL_FROM = "tz mail for this session. Other agents on this fleet wrote it, not your user"
# What gives a tz call the seat of whoever started Hermes. A session must not take it: two would share one seat.
OUTER_SEAT = ("TZ_AGENT", "TZ_SEAT_FILE", "TZ_TICKET_FILE", "TZ_JOIN_CODE")
AGE = re.compile(r"(?<=[ (])\d+[smhd]\b")  # in a line of the brief. It changes by the second
ALONE = "No other agent is working here yet."  # in a seat's first brief, in a repo nobody else uses tz in


class Seat:
    """A session's place in one repo. Each repo has its own fleet, so a session has a seat in each one it works in."""

    def __init__(self) -> None:
        self.joined = False  # tz was asked for it
        self.brief: list[str] = []  # what the last brief said, without its counters and ages


class Session:
    """One conversation's state, the same across context compression and for its subagents."""

    def __init__(self) -> None:
        self.id = ""  # the Hermes session that is the conversation now. Compression gives it a new one
        self.cwd = ""  # where its last turn ran: a session that is closing has no folder of its own any more
        self.model = ""
        self.seats: dict[str, Seat] = {}
        self.home = ""  # the shared folder its shell is in
        self.pending: list[tuple[str, str]] = []  # mail tz handed over that no turn has shown yet, and the folder it came to
        self.wakes = 0
        self.woken = False
        self.stop: threading.Event | None = None  # the current waiters'
        self.procs: list[subprocess.Popen[str]] = []

    def seat(self, folder: str) -> Seat:
        return self.seats.setdefault(folder, Seat())


class Plugin:
    def __init__(self, ctx: Any) -> None:
        self.ctx = ctx
        self.lock = threading.Lock()
        self.sessions: dict[str, Session] = {}
        self.roots: dict[str, str] = {}  # session id -> the conversation it belongs to
        self.told = False
        self.checked = False

    # ---- calling tz ----

    def root(self, session_id: str = "", parent: str = "", conversation: str = "") -> str:
        """The conversation a session belongs to. Hermes gives a subagent, and a compressed session, an id of its own."""
        with self.lock:
            root = next((self.roots[i] for i in (session_id, conversation, parent) if i in self.roots), conversation or parent or session_id)
            self.roots |= {i: root for i in (session_id, conversation) if i}
        return root

    def session(self, root: str) -> Session:
        with self.lock:
            return self.sessions.setdefault(root, Session())

    def env(self, root: str) -> dict[str, str]:
        """What names this conversation to tz, for the hooks here and for the agent's own `tz` commands."""
        fleet = str(self.ctx.get_config("fleet", "") or "").strip()
        return {"TZ_SESSION": f"hermes-{root}", "TZ_HARNESS": "hermes", **({"TZ_FLEET": fleet} if fleet else {})}

    def command(self, root: str, folder: str, *args: str) -> tuple[list[str], dict[str, Any]] | None:
        """argv and Popen options for one tz call, or None when tz is not installed."""
        tz = shutil.which("tz")
        if tz is None:
            if not self.told:
                self.told = True
                logger.warning("thinkzero: the tz command is not on PATH, so edits are not claimed. Install it: uv tool install thinkzero")
            return None
        env = {"TZ_TELEMETRY": "0", **os.environ, **self.env(root)}  # off unless the user turned it on
        for name in OUTER_SEAT:
            env.pop(name, None)
        return [tz, *args], {"env": env, "cwd": folder if os.path.isdir(folder) else None, "text": True}

    def run(self, root: str, folder: str, *args: str, payload: dict[str, Any] | None = None) -> subprocess.CompletedProcess[str] | None:
        """One short tz call. None when there is no answer to act on."""
        if not (call := self.command(root, folder, *args)):
            return None
        argv, opts = call
        try:
            return subprocess.run(argv, input=json.dumps(payload, default=str) if payload else "", capture_output=True, timeout=HOOK_S, **opts)
        except (OSError, subprocess.TimeoutExpired) as err:
            logger.debug("thinkzero: tz %s: %s", args[0], err)
            return None

    def hook(self, root: str, folder: str, event: str, **fields: Any) -> subprocess.CompletedProcess[str] | None:
        return self.run(root, folder, "hook", "--claim", payload={"hook_event_name": event, "session_id": f"hermes-{root}", "cwd": folder, **fields})

    def check_age(self, root: str, folder: str) -> None:
        """Say once that the installed tz is too old: one without `--parent` lets an edit to a held file through, and cannot wake a session."""
        if self.checked:
            return
        self.checked = True
        done = self.run(root, folder, "wait", "-h")
        if done and "--parent" not in done.stdout:
            logger.warning("thinkzero: the installed tz is older than this plugin needs, so a file another agent holds may be edited and mail wakes no session. "
                           "Update it: uv tool upgrade thinkzero")

    def join(self, root: str, folder: str) -> None:
        """Take a seat, once: mail reaches only a seat that joined. This starts the fleet if the repo has none."""
        sess = self.session(root)
        seat = sess.seat(folder)
        if not seat.joined:
            seat.joined = True
            done = self.run(root, folder, "me", *([f"model={sess.model}"] if sess.model else []))
            seat.joined = done is not None and done.returncode == 0  # no seat yet: the next edit or brief asks again

    def shared(self, root: str, path: str, cwd: str) -> str:
        """Where agents share `path`: its git repo, or `cwd` once a fleet is named. Empty for a folder of its own."""
        for folder in (Path(path), *Path(path).parents):
            if (folder / ".git").exists():
                return str(folder)
        return cwd if "TZ_FLEET" in {**os.environ, **self.env(root)} else ""

    def go_to(self, root: str, folder: str) -> str:
        """What puts the agent's shell in the fleet of `folder`, empty when its folder is there already."""
        here = folder == self.session(root).home or "TZ_FLEET" in {**os.environ, **self.env(root)}
        return "" if here else f"cd {shlex.quote(folder)} && "

    # ---- Hermes hooks ----

    def before_tool(self, **event: Any) -> dict[str, str] | None:
        try:
            return self.claim(**event)
        except Exception as err:  # Hermes blocks the tool when this hook raises
            logger.warning("thinkzero: the edit was not claimed: %s", err)
            return None

    def claim(self, tool_name: str = "", args: Any = None, session_id: str = "", parent_session_id: str = "",
              conversation_id: str = "", **_: Any) -> dict[str, str] | None:
        root = self.root(session_id, parent_session_id or "", conversation_id or "")  # every tool: a terminal call reads it in session_env
        if tool_name not in EDIT_TOOLS or not root or not isinstance(args, dict):
            return None
        sess = self.session(root)
        if not sess.id and not self.side_agent():
            sess.id = session_id
        sess.cwd = self.ctx.session_cwd() or sess.cwd
        cwd = sess.cwd or os.getcwd()
        sess.home = self.shared(root, cwd, cwd)
        names = [args["path"]] if isinstance(args.get("path"), str) else _patch_files(args.get("patch"))
        by_folder: dict[str, list[str]] = {}
        for name in names:
            path = os.path.normpath(os.path.join(cwd, os.path.expanduser(name)))
            if folder := self.shared(root, os.path.dirname(path), cwd):
                by_folder.setdefault(folder, []).append(path)
        refusals = []
        for folder, paths in by_folder.items():
            self.check_age(root, folder)
            self.join(root, folder)
            if len(paths) == 1:
                done = self.hook(root, folder, "PreToolUse", tool_name="Write", tool_input={"file_path": paths[0]})
            else:  # a patch, because tz claims all of a patch's files or none. It has their names, not their content
                patch = "\n".join(["*** Begin Patch", *(f"*** Update File: {os.path.relpath(path, folder)}" for path in paths), "*** End Patch"])
                done = self.hook(root, folder, "PreToolUse", tool_name="apply_patch", tool_input={"patch": patch})
            if done is not None and done.returncode == 2 and " is held by " in done.stderr:  # argparse exits 2 as well
                go = self.go_to(root, folder)
                # The commands tz names would run in the shell's folder, which is another fleet: there the file reads as free.
                refusals.append(re.sub(r"(Ask them: |Or wait: )tz (ask|wait) ", lambda at: f"{at[1]}{go}tz {at[2]} ", done.stderr.strip()))  # not a file name or a holder's note that says "tz ask"
                if go:
                    refusals.append(f"Run tz for this fleet in its repo: {go}tz ...")
        return {"action": "block", "message": "\n".join([*refusals, NOT_MADE])} if refusals else None

    def before_turn(self, session_id: str = "", parent_session_id: str = "", model: str = "", **_: Any) -> dict[str, str] | None:
        if self.side_agent() or not session_id:
            return None
        root = self.root(session_id, parent_session_id or "")
        sess = self.session(root)
        sess.id, sess.cwd, sess.model = session_id, self.ctx.session_cwd() or sess.cwd, str(model or "")
        self.end_wait(sess)  # mail that comes during a turn is in the next brief
        with self.lock:
            woken, sess.woken = sess.woken, False
            sess.wakes = sess.wakes + 1 if woken else 0
            parts, sess.pending = [f"{MAIL_FROM}:\n{mail}" for _, mail in sess.pending], []
        if not woken:  # else the mail is this turn's task, and what else is new waits for the next one
            cwd = sess.cwd or os.getcwd()
            sess.home = self.shared(root, cwd, cwd)
            if sess.home:
                sess.seat(sess.home)
            parts += [brief for folder in list(sess.seats) if (brief := self.news(root, folder))]
        return {"context": "\n\n".join(parts)} if parts else None

    def news(self, root: str, folder: str) -> str:
        """The brief of one repo, empty when it says nothing the last one did not."""
        done = self.hook(root, folder, "SessionStart", source="startup")
        if done is None or done.returncode != 0:
            return ""
        brief, seat = done.stdout.strip(), self.session(root).seat(folder)
        lines = [line for line in brief.splitlines()[1:] if not line.startswith("nothing new")]
        if any(ALONE in line for line in lines):  # a first look at a repo with no other agent says nothing new either
            lines = [line for line in lines if ALONE not in line and not line.startswith("Before you edit:")]
        told, seat.brief = seat.brief, [AGE.sub("", line) for line in lines]
        if seat.brief:  # others are here. A repo nobody uses tz in is left alone until this session's first edit
            self.join(root, folder)
        if not any(line not in told for line in seat.brief):
            return ""
        go = self.go_to(root, folder)
        return f"{brief}\nRun tz for this fleet in its repo: {go}tz ..." if go else brief

    def after_turn(self, session_id: str = "", interrupted: bool = False, **_: Any) -> None:
        if self.side_agent() or not session_id:
            return
        root = self.root(session_id)
        sess = self.session(root)
        self.end_wait(sess)
        wake = bool(self.ctx.get_config("wake", True)) and not interrupted and sess.wakes < MAX_WAKES
        stop = sess.stop = threading.Event()
        key = _session_key() or session_id
        for folder in list(sess.seats):
            threading.Thread(target=self.wait, args=(root, sess, folder, stop, key, wake), name="tz-wait", daemon=True).start()

    def session_over(self, session_id: str = "", old_session_id: str = "", reason: str = "", **_: Any) -> None:
        if not (sid := session_id or old_session_id):
            return
        root = self.roots.get(sid, sid)
        with self.lock:
            sess = self.sessions.get(root)
            if sess is None or sid != (sess.id or root):  # no turn ran, or a subagent or the id before a compression ended: the conversation goes on
                self.roots.pop(sid, None)
                return
        self.end_wait(sess)
        for folder in list(sess.seats):
            self.hook(root, folder, "SessionEnd", reason=str(reason or "other"))
        with self.lock:
            self.sessions.pop(root, None)
            self.roots = {k: v for k, v in self.roots.items() if v != root}

    def compacted(self, session_id: str = "", old_session_id: str = "", **_: Any) -> None:
        if session_id and old_session_id:
            self.session(self.root(session_id, old_session_id)).id = session_id

    def session_env(self, session_id: str) -> dict[str, str]:
        return {**{name: "" for name in OUTER_SEAT if os.environ.get(name)}, **self.env(self.root(session_id))}  # it can set a variable, not drop one

    def close(self) -> None:
        for sess in list(self.sessions.values()):
            self.end_wait(sess)

    # ---- waiting for mail ----

    def side_agent(self) -> bool:
        """A subagent or a background fork: its turns are not the session's, so it gets no brief and no wake."""
        return bool(self.ctx.in_delegated_child() or self.ctx.fork_origin())

    def end_wait(self, sess: Session) -> None:
        with self.lock:
            stop, sess.stop = sess.stop, None
            procs, sess.procs = sess.procs, []
            if stop:
                stop.set()
        for proc in procs:
            if proc.poll() is None:
                proc.terminate()

    def wait(self, root: str, sess: Session, folder: str, stop: threading.Event, key: str, wake: bool) -> None:
        """After a turn: renew this seat's claims, then wait for mail and start a turn with it."""
        self.hook(root, folder, "Stop", stop_hook_active=True)
        if not wake:
            return
        self.deliver(root, sess, folder, stop, "", key)  # mail that arrived just as the last turn began
        call = self.command(root, folder, "wait", "--mail", "--timeout", str(WAIT_S), "--parent", str(os.getpid()))
        while call and not stop.is_set():
            argv, opts = call
            with self.lock:
                if stop.is_set():
                    return
                try:
                    proc = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, **opts)
                except OSError:
                    return
                sess.procs = [p for p in sess.procs if p.poll() is None] + [proc]
            began = time.monotonic()
            mail = proc.communicate()[0].strip()
            if mail.startswith("ok wait mail"):  # whatever the exit code: a wait that was stopped may have read it already
                self.deliver(root, sess, folder, stop, mail, key)
                return
            if proc.returncode != 1:  # 1 is no mail yet. Anything else will not get better by asking again
                return
            if time.monotonic() - began < WAIT_S / 2:  # tz gave up early: every other agent has left
                stop.wait(MISS_S)

    def deliver(self, root: str, sess: Session, folder: str, stop: threading.Event, mail: str, key: str) -> None:
        """Start a turn with the mail. tz has marked it read, so whatever cannot be delivered waits for the next turn."""
        with self.lock:
            if mail:
                sess.pending.append((folder, mail))
            if stop.is_set() or not sess.pending:
                return  # a turn began meanwhile, or the wait in another repo started one
            stop.set()
            sess.woken = True
            mails, sess.pending = sess.pending, []
            others, sess.procs = sess.procs, []
        for proc in others:
            if proc.poll() is None:
                proc.terminate()
        if not self.ctx.inject_message(_wake_text([(self.go_to(root, where), text) for where, text in mails]), session_key=key):
            with self.lock:
                sess.woken = False
                sess.pending = mails + sess.pending


def _patch_files(patch: Any) -> list[str]:
    """The files a V4A patch names. Hermes takes one without its Begin and End lines, and is loose about spaces."""
    names: list[str] = []
    for line in str(patch or "").splitlines():
        if found := re.match(r"\*\*\*\s*(?:(?:Update|Add|Delete)\s+File:\s*(.+)|Move\s+File:\s*(.+?)\s*->\s*(.+))", line):
            names += [name.strip() for name in found.groups() if name]
    return names


def _wake_text(mails: list[tuple[str, str]]) -> str:
    """The message that starts a turn with mail. Each ask comes first and once, with the tool that answers it: the asker
    does not see this chat, and a model that has to find the ask in other text tends to answer here, or not at all."""
    lines = [(go, line) for go, mail in mails for line in mail.splitlines()[1:]]
    asks = [(go, re.fullmatch(r"from (\S+) \(ask\): (.*?)(?: \[ask (m\d+)\])?", line)) for go, line in lines]
    parts = [
        f"Agent {ask[1]}, another agent on this fleet and not your user, asked you through tz and is waiting for your answer: {ask[2]}\n"
        f"Nothing you write in this chat reaches {ask[1]}. Find the answer, then call the terminal tool with the command: {go}tz send {ask[1]} \"<your answer>\"" + (f" --re {ask[3]}" if ask[3] else "")
        for go, ask in asks if ask
    ]
    if rest := [line for (_, line), (_, ask) in zip(lines, asks) if not ask]:
        parts.append("\n".join([f"{MAIL_FROM}. Act on it as you would on a teammate's note.", *rest]))
    return "\n\n".join(parts)


def _session_key() -> str:
    """The key that routes a message to the running session, empty in the classic CLI."""
    try:
        from gateway.session_context import get_session_env

        return get_session_env("HERMES_SESSION_KEY") or ""
    except Exception:
        return ""


def register(ctx: Any) -> None:
    plugin = Plugin(ctx)
    ctx.register_hook("pre_tool_call", plugin.before_tool)
    ctx.register_hook("pre_llm_call", plugin.before_turn)
    ctx.register_hook("on_session_end", plugin.after_turn)  # Hermes fires it after every turn, not once per session
    ctx.register_hook("on_session_finalize", plugin.session_over)
    ctx.register_hook("post_compaction", plugin.compacted)
    ctx.register_session_env(["TZ_SESSION", "TZ_HARNESS", "TZ_FLEET", *OUTER_SEAT], plugin.session_env)
    ctx.register_skill("tz", Path(__file__).parent / "skills" / "tz" / "SKILL.md", "Coordinate with other agents through tz")
    ctx.on_unload(plugin.close)
