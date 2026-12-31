"""Unified Thinkzero v2 CLI (`tz`). Zero legacy commands, stdlib only."""

from __future__ import annotations

import argparse
import gc
import json
import os
import re
import sys


def _cmd_up(args: argparse.Namespace) -> int:
    from .daemon.lifecycle import ConfigMismatchError, Daemon, DaemonBusyError, DaemonError, load_program, start_daemon

    if not args.program:
        from .daemon.autostart import ensure_daemon, resolve_repo_fleet

        try:
            fleet, _root = resolve_repo_fleet(fleet=args.fleet)
            info = ensure_daemon(fleet, home=args.home)
        except Exception as err:
            print(f"tz up: {err}", file=sys.stderr)
            return 2
        print(info.get("pid") or "")
        return 0

    if args.daemon:
        try:
            pid = start_daemon(
                args.program,
                home=args.home,
                grace=args.grace,
                log_file=args.log_file,
                allow_config_change=args.allow_config_change,
            )
            print(pid)
            return 0
        except (DaemonBusyError, ConfigMismatchError, DaemonError) as err:
            print(f"tz up -d: {err}", file=sys.stderr)
            return 2

    try:
        prog = load_program(args.program)
        if args.expect and prog.name != args.expect:
            raise DaemonError(f"{args.program} now names fleet {prog.name!r}, not {args.expect!r}. Start {args.expect!r} from its own program file: tz up <program.py> --daemon")
        stand = Daemon(
            prog,
            home=args.home,
            grace=args.grace,
            allow_config_change=args.allow_config_change,
        )
        stand.run()
        return 0
    except (DaemonBusyError, ConfigMismatchError, DaemonError) as err:
        print(f"tz up: refused: {err}", file=sys.stderr)
        return 2


def _cmd_status(args: argparse.Namespace) -> int:
    from .daemon.lifecycle import daemon_status

    info = daemon_status(args.fleet, home=args.home)
    if not info.get("running"):
        print(f"tz status: fleet {args.fleet} is not up", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(info, ensure_ascii=False))
    else:
        print(info["pid"])  # stdout keeps the bare pid for scripts; the sentence goes to stderr
        print(f"tz status: the daemon of fleet {info.get('fleet') or args.fleet or 'this repo'} is up, pid {info['pid']}. More: tz doctor", file=sys.stderr)
    return 0


def _cmd_stop(args: argparse.Namespace) -> int:
    from .daemon.lifecycle import DaemonError, daemon_stop
    from .daemon.listen import stop as stop_listening
    from .daemon.paths import fleet_dir

    if args.fleet:
        stop_listening(fleet_dir(args.fleet, args.home))  # first: a call from another machine would start the daemon again
    try:
        info = daemon_stop(args.fleet, home=args.home, wait=args.wait)
    except (DaemonError, TimeoutError) as err:
        print(f"tz stop: {err}. Check it: tz doctor", file=sys.stderr)
        return 1
    name = info.get("fleet") or "this fleet"
    from .cli.mission import stop_page

    stop_page(info.get("fleet") or args.fleet, args.home)  # the page setup opened goes with its daemon
    if info.get("stopped"):
        print(f"tz stop: stopped the daemon of fleet {name} (pid {info['pid']}). The log is kept. Views like tz brief, tz agents, tz doctor and a bare tz do not start it again. tz claim, put, get, send and the other verbs that ask it do, or start it now: tz up", file=sys.stderr)
        return 0
    print(f"tz stop: fleet {name} has no running daemon. Check it: tz doctor", file=sys.stderr)
    from .daemon.lifecycle import running_elsewhere

    if up := running_elsewhere(args.home):  # each repo has its own, so this folder may just be the wrong one
        print(f"running: {', '.join(n + (f' ({where})' if where else '') for n, where in up[:5])}{f' and {len(up) - 5} more' if len(up) > 5 else ''}. Stop one from anywhere: tz stop -f {up[0][0]}", file=sys.stderr)
    return 1


def _cmd_invite_machine(args: argparse.Namespace) -> int:
    """`tz invite --machine [name]`, --list, --revoke, --close: other people's machines, and yours, over the network."""
    import ipaddress
    import time

    from .daemon import listen
    from .daemon import members as mb
    from .daemon.auth import TicketError, resolve_fleet_dir
    from .daemon.autostart import ensure_daemon, person_name
    from .daemon.listener import invite_url
    from .daemon.netline import may

    folder = resolve_fleet_dir(args.fleet, home=args.home)
    try:
        if args.revoke:
            from .daemon import sessions as ss

            if args.revoke not in mb.members(folder) and any(t.get("id") == args.revoke for t in ss.session_tokens(folder).values()):
                raise mb.Refused(f"{args.revoke} is a session token, not a machine: tz invite --session --revoke {args.revoke}")
            mb.revoke_machine(folder, args.revoke)
            print(f"{args.revoke} is out of the fleet. What it wrote stays")
            return 0
        if args.close:
            print("closed. Machines that joined are cut off until the next tz invite --machine" if listen.close(folder) else "it was not open")
            return 0
        if args.list:
            rows, up, at = mb.members(folder), listen.running(folder) is not None, listen.saved(folder)
            seats: dict[str, list[str]] = {}
            if rows and os.path.isfile(os.path.join(folder, "log.jsonl")):
                from .cli.logview import LogView

                for seat, machine in LogView(args.fleet, folder).state.members.items():
                    seats.setdefault(machine, []).append(seat)
            rows = {k: {**r, "seats": seats.get(k, [])} for k, r in rows.items()}
            if args.jsonl:
                print(json.dumps({"open": up, "at": f"{at['host']}:{at['port']}" if at else None, "machines": {k: {f: r.get(f) for f in ("label", "rights", "joined", "seats", "revoked")} for k, r in rows.items()}}))
                return 0
            print(f"open at {at['host']}:{at['port']}" + (", an address this computer does not have now. It opens when it does" if listen.away(at) else "") if up else "not open to other machines. Open it: tz invite --machine")
            for name, row in rows.items():
                when = time.strftime("%d %b", time.localtime(row.get("joined") or 0))
                print(f"  {name}  " + (f"for {row['label']}  " if row.get("label") else "") + ("out of the fleet" if row.get("revoked") else f"since {when}  may {may(row.get('rights') or {})}") + (f"  seats {', '.join(row['seats'])}" if row.get("seats") else ""))
            return 0 if rows else 1
        if person_name() is None and not args.yes:  # it opens a port on this computer to other people
            print("tz invite: this opens a port on this computer and lets another machine write in the fleet, so a person decides. Ask them, then run it again with --yes", file=sys.stderr)
            return 2
        ensure_daemon(args.fleet, home=args.home)
        door = listen.start(args.fleet, home=args.home, at=args.at)
        got = mb.make_machine_invite(folder, args.fleet, kind=args.kind, ttl=args.ttl or 7 * 86400, label=args.agent)
    except (TicketError, RuntimeError, ValueError, OSError) as err:
        print(f"tz invite: {err}", file=sys.stderr)
        return 2
    url = invite_url(door["host"], door["port"], got["code"], door["pin"])
    if args.jsonl:
        print(json.dumps({"ok": {"url": url, "until": got["until"], "rights": got["rights"], "at": f"{door['host']}:{door['port']}", "started": door["started"]}}))
        return 0
    print(url)
    try:
        local = ipaddress.ip_address(door["host"]).is_private
    except ValueError:  # a name
        local = False
    print(f"send that line to {args.agent or 'one person'} in private: whoever uses it first is in. They run tz join in their clone of this repo and paste it. It works once, until {got['until']}\n"
          f"agents there may {may(got['rights'])}\n"
          + (f"this computer's address was {door['moved']}. Machines that joined there cannot reach it now: send each a new invite\n" if door["moved"] else "")
          + (f"{door['host']} is only reached from this network. For anywhere else: tz invite --machine --at <host others reach>\n" if local else "")
          + (f"this computer now takes calls from machines you invited, on port {door['port']}. Shut it: tz invite --close\n" if door["started"] else "")
          + "who is in: tz invite --list", file=sys.stderr)
    return 0


def _cmd_invite_session(args: argparse.Namespace) -> int:
    """`tz invite --session`, --list, --revoke ID, --door URL: tokens for cloud sessions, and the door they reach."""
    import time

    from .daemon import members as mb
    from .daemon import sessions as ss
    from .daemon.auth import resolve_fleet_dir
    from .daemon.autostart import person_name

    folder = resolve_fleet_dir(args.fleet, home=args.home)
    try:
        if args.door:
            if person_name() is None and not args.yes:  # the daemon calls that address from then on
                print("tz invite: this fleet will pull records from that address and send it the door's secret, so a person decides. Ask them, then run it again with --yes", file=sys.stderr)
                return 2
            got = ss.set_door(folder, args.door, args.door_key)
            print(f"this hub pulls cloud sessions' traces from {got['url']} every {int(ss.PULL_EVERY)} s while its daemon runs, and at once after this computer wakes")
            print(("the door's key is pinned" if got["door"] else "it takes the door's key at its first pull and refuses any other after") + "\n"
                  + ("made a new secret for this door, since it is on another host than the last one" if got.get("new_host")
                     else "made this hub's secret for the door" if got["made_secret"] else "this hub's secret for the door is kept") + f" in {got['secret_file']}. "
                  "The door needs it once, as its HUB_SECRET: npx wrangler secret put HUB_SECRET < that file", file=sys.stderr)
            return 0
        if args.list:
            tokens, ms, door = ss.session_tokens(folder), mb.members(folder), ss.door_config(folder)
            rows = [{"id": t.get("id"), "label": t.get("label"), "made": t.get("made"), "revoked": t.get("revoked") or None,
                     "sessions": sum(1 for r in ms.values() if r.get("via") == "door" and (r.get("rights") or {}).get("token") == t.get("id"))} for t in tokens.values()]
            st = ss.door_status(folder) if door else {}
            if args.jsonl:
                print(json.dumps({"door": door and door["url"], "door_key": door and door.get("door"), "last_pull": st.get("last_try"),
                                  "last_ok": st.get("last_ok"), "error": st.get("error"), "tokens": rows}))
                return 0 if rows or door else 1
            ago = lambda t: f"{int(time.time() - t)} s ago" if time.time() - t < 120 else time.strftime("%d %b %H:%M", time.localtime(t))  # noqa: E731
            print((f"door {door['url']}, " + (f"key {door['door'][:16]}…" if door.get("door") else "key not taken yet: the first pull takes it")) if door
                  else "no door is set: tz invite --session --door <url>")
            if door:
                print("  last pull: " + ("none yet. The hub's daemon pulls every 30 s while it runs" if not st.get("last_try")
                                         else f"ok, {ago(st['last_try'])}" if not st.get("error")
                                         else f"failing since {ago(st.get('failing_since') or st['last_try'])}: {st['error']}"))
            for r in rows:
                when = time.strftime("%d %b", time.localtime(r["made"] or 0))
                print(f"  {r['id']}  " + (f"for {r['label']}  " if r["label"] else "") + (f"revoked {time.strftime('%d %b', time.localtime(r['revoked']))}" if r["revoked"] else f"since {when}")
                      + f"  {r['sessions']} sessions")
            return 0 if rows or door else 1
        if args.revoke:
            ss.revoke_session_token(folder, args.revoke)
            print(f"session token {args.revoke} is revoked: this hub refuses its sessions now, and the door from its next pull. What they wrote stays")
            return 0
        if person_name() is None and not args.yes:  # it lets agents elsewhere write in the fleet
            print("tz invite: a session token lets cloud agent sessions write their traces in this fleet, so a person decides. Ask them, then run it again with --yes", file=sys.stderr)
            return 2
        got = ss.make_session_token(folder, label=args.agent)
    except (ss.Refused, mb.Refused, ValueError, OSError) as err:
        print(f"tz invite: {err}", file=sys.stderr)
        return 2
    print(got["token"])
    door = ss.door_config(folder)
    print(f"that is a session token, id {got['id']}. It is shown once: this hub keeps only its hash, and never writes it in the log.\n"
          "Keep it where only the sandbox's proxy adds it, never in a repo or a prompt. For Claude Code on the web: a network secret on the cloud "
          "environment for the door's host, adding the header X-Tz-Token.\n"
          + ("" if door else "no door is set yet: tz invite --session --door <url>\n")
          + f"the door takes it at the hub's next pull, within {int(ss.PULL_EVERY)} s while the hub's daemon runs. Revoking it takes as long at the door\n"
          + f"revoke it: tz invite --session --revoke {got['id']}", file=sys.stderr)
    return 0


def _cmd_invite(args: argparse.Namespace) -> int:
    from .daemon.auth import MAX_CLI_TTL, TicketError, make_invite, resolve_fleet_dir

    from .daemon.remote import link_of

    if link := link_of(resolve_fleet_dir(args.fleet, home=args.home)):
        print(f"tz invite: this fleet lives on {link['there']}, so invites are made there. An agent on this machine needs none: open it in this repo", file=sys.stderr)
        return 2
    if args.session or args.door:
        return _cmd_invite_session(args)
    if args.machine or args.list or args.revoke or args.close:
        return _cmd_invite_machine(args)
    if not args.agent:
        print("tz invite: name the agent, or invite another machine with: tz invite --machine", file=sys.stderr)
        return 2
    args.ttl = args.ttl or 2_592_000
    try:
        fdir = resolve_fleet_dir(args.fleet, home=args.home)
        ttl = MAX_CLI_TTL if args.ttl > MAX_CLI_TTL else args.ttl
        info = make_invite(fdir, args.fleet, args.agent, role=args.role, ttl=ttl)
    except (TicketError, ValueError) as err:
        print(f"tz invite: refused: {err}", file=sys.stderr)
        return 2
    print(info["code"])
    print(
        f"tz invite: code for {info['agent']}"
        + (f" ({info['role']})" if info.get("role") else "")
        + f" of fleet {args.fleet}, until {info['until']}",
        file=sys.stderr,
    )
    return 0


def _cmd_relay(args: argparse.Namespace) -> int:
    from .mcp.stdio import run_join_relay, run_ticket_relay

    if args.profile == "worker" or args.url:
        from .mcp.worker_stdio import run_relay
        if args.profile in ("core", "full") and args.url:
            raise ValueError(f"--url serves the worker profile; drop --url to run the local {args.profile} relay")
        return run_relay(args)
    if args.ticket_file:
        if not args.socket:
            print("tz relay: --ticket-file requires --socket", file=sys.stderr)
            return 2
        return run_ticket_relay(args.socket, args.ticket_file)
    return run_join_relay(args.fleet, home=args.home, socket_path=args.socket, profile=args.profile or "core")


def _cmd_peek(args: argparse.Namespace) -> int:
    if args.news:  # `_say_direction` prints it after this, from the log alone: nothing is asked of the daemon and nothing is written to the log
        from .daemon.auth import find_fleet_dir

        log = os.path.join(find_fleet_dir(args.fleet, home=args.home, prefer=("sock", "joins")), "log.jsonl")
        if os.path.isfile(log):
            print(f"log {log}")  # a caller that asks often can look at its size first, and ask only when it grew
        return 0
    from .hooks.urgent import run_peek

    return run_peek(
        args.fleet,
        home=args.home,
        agent=args.agent,
        seat=args.seat,
        hook_json=args.claude_hook,
        socket_path=args.socket,
        session=args.session,
    )


def _cmd_hook(args: argparse.Namespace) -> int:
    if args.git_pre_commit:
        from .hooks.pre_commit import run as run_pre_commit

        return run_pre_commit(args.fleet, args.home, args.repo)
    if args.git_post_checkout:
        from .hooks.post_checkout import run as run_post_checkout

        return run_post_checkout(args.repo)
    if args.git_pre_push:
        from .hooks.pre_push import run as run_pre_push

        return run_pre_push(args.fleet, args.home, args.repo, "" if sys.stdin is None or sys.stdin.isatty() else sys.stdin.read())
    from .hooks.install import run_hook

    return run_hook(
        args.fleet,
        home=args.home,
        repo=args.repo,
        socket_path=args.socket, block=args.block, exit_2=args.exit_2, claim=args.claim, wake=args.wake, cursor=args.cursor,
    )


def _cmd_init(args: argparse.Namespace) -> int:
    from .hooks.install import run_init, run_init_remove

    try:
        if args.share:
            from .cli.share import run as run_share

            return run_share(args.dir, args.share)
        from .cli import clones

        if args.remove:
            if there := clones.leave(args.dir, args.home):  # first, so the fleet page of the other clone stays open
                print(f"left the fleet of {there}: agents here no longer share it")
            run_init_remove(directory=args.dir, fleet=args.fleet, home=args.home)
            from .cli.share import left

            left(args.dir)
            return 0
        unshared = None if args.fleet or args.no_daemon else clones.offer(args.dir, args.home)
        ready = run_init(
            directory=args.dir,
            fleet=args.fleet,
            home=args.home,
            no_daemon=args.no_daemon,
            verbose=args.verbose,
        )
        from .cli.prompts import start

        start(ready["fleet"], ready["home"], ready["dir"])
        from .cli.share import ask

        ask(ready["dir"], ready["fleet"], ready["home"])
        if unshared:
            print(clones.hint(unshared))
    except BrokenPipeError:  # `tz init | head -5`: the files are written, and nobody reads on
        raise
    except Exception as err:
        print(f"tz init: {err}", file=sys.stderr)
        return 2
    if not ready.get("guest") and ready["daemon"]["started"]:  # the page is on the computer the fleet lives on
        _print_mission(ready["fleet"], args.home, args.show, ready["width"])
    from .daemon.autostart import person_name
    from .hooks.install import codex_step

    if step := codex_step(ready, person_name() is not None):  # last, where it is read
        print(f"\n{step}")
    return 0


def _print_mission(fleet: str, home: str | None, open_it: bool = True, width: int = 0) -> None:
    """Setup is done either way, so a page that cannot start is never an error."""
    from .cli.mission import after_setup

    try:
        text = after_setup(fleet, home, open_it=open_it)
    except Exception:
        text = "mission control: tz fleet"
    print(("fleet".ljust(width) if width else "") + text)  # init prints it as the last row of its list


def _cmd_fleet(args: argparse.Namespace) -> int:
    from .cli import mission
    from .cli.output import fail
    from .daemon.autostart import person_name, resolve_repo_fleet
    from .daemon.paths import fleet_log_path
    from .web.page import agents_seat, be, named_seat, run

    if args.dry_run or args.json:  # without merge these would serve the page, and a caller that waits for an answer hangs
        return fail("fleet", f"{'--dry-run' if args.dry_run else '--json'} goes with merge", "tz fleet merge OTHER --dry-run")
    args.fleet = resolve_repo_fleet(fleet=args.fleet)[0]
    if args.stop:
        up = mission.stop_page(args.fleet, args.home)
        print("tz fleet: closed the page setup opened. tz fleet brings it back" if up else "tz fleet: no page is running in the background", file=sys.stderr)
        return 0 if up else 1
    typed = args.me and not args.demo and person_name() and not os.environ.get("TZ_AGENT", "").strip()  # by the person, so it holds from now on. An agent's --me is for its own page only
    if typed and be(args.fleet, args.home, args.me):
        print(f"tz fleet: you are {args.me} on this fleet. Plain tz fleet opens as {args.me} from now on", file=sys.stderr)
        args.me = None
    elif typed and named_seat(args.me) and agents_seat(args.fleet, args.home, args.me):
        print(f"tz fleet: {args.me} is an agent's seat, so it is not kept as your name. This page alone sends as {args.me}", file=sys.stderr)
    plain = not (args.demo or args.port is not None or args.me or args.ask)
    up, tty = plain and mission.answers(mission.saved(args.fleet, args.home)), sys.stdout.isatty()
    # nobody at a terminal to press Ctrl-C: an agent that ran the page here would wait on it until its own timeout
    alone = plain and not tty and os.path.isfile(fleet_log_path(args.fleet, args.home))
    if (up or alone) and (url := mission.start_page(args.fleet, args.home)):
        # the page that runs, not a second one. After an upgrade it starts again on the new tz
        print(f"tz fleet: {mission.way_in(args.fleet, args.home) or url}  fleet {args.fleet}, {'already up' if up else 'running in the background'}. Stop it: tz fleet --stop", flush=True)
        if args.show and tty and not os.environ.get("TZ_NO_OPEN", "").strip():
            mission.show(args.fleet, args.home)
        return 0
    if alone:
        return fail("fleet", "the page did not start in the background", "tz fleet --port 0, which serves it until you stop it")
    return run(args.fleet, args.home, demo=args.demo, port=args.port, me=args.me, only=args.ask, show=args.show)


def _cmd_prompts(args: argparse.Namespace) -> int:
    from .cli.prompts import run_prompts

    return run_prompts(args.fleet, args.home, args.action, args.seat, args.said, args.json)


def _cmd_telemetry(args: argparse.Namespace) -> int:
    from . import telemetry

    if args.action in ("on", "off"):
        if args.action == "on" and (forced := telemetry.env_off()):
            print(f"tz telemetry: saved as on, but {forced} keeps it off in this shell", file=sys.stderr)
        telemetry.set_on(telemetry.folder(), args.action == "on")
    print("\n".join(telemetry.status()))
    return 0


def _cmd_board(args: argparse.Namespace) -> int:
    from .daemon.paths import fleet_log_path
    from .cli.status_table import build_board, render_board_markdown, update_board_markers

    log_path = args.log or fleet_log_path(args.fleet, home=args.home)
    if not os.path.isfile(log_path):
        print(f"tz board: no log at {log_path}", file=sys.stderr)
        return 1
    data = build_board(log_path)
    if args.json:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0
    if args.update_file:
        update_board_markers(args.update_file, data)
    print(render_board_markdown(data))
    return 0


def _cmd_bug(args: argparse.Namespace) -> int:
    from .cli.bugs import run_bug

    return run_bug(args.fleet, args.home, " ".join(args.text), about=args.about, again=args.again)


def _cmd_bugs(args: argparse.Namespace) -> int:
    from .cli.bugs import run_bugs

    return run_bugs(args.fleet, args.home, show_all=args.all, json_out=args.json)


def _cmd_dogfood(args: argparse.Namespace) -> int:
    from .daemon.paths import fleet_log_path
    from .cli.daily_stats import daily_stats

    path = args.log or fleet_log_path(args.fleet, home=args.home)
    if not os.path.isfile(path):
        print(f"tz dogfood: no log at {path}", file=sys.stderr)
        return 1
    try:
        for row in daily_stats(path):
            print(json.dumps(row))
    except (OSError, ValueError) as err:
        print(f"tz dogfood: {err}", file=sys.stderr)
        return 2
    return 0


def _cmd_stats(args: argparse.Namespace) -> int:
    import shlex

    from .cli.output import fail
    from .daemon.paths import fleet_log_path

    named = args.log  # a path or a fleet name; with none given, the fleet main() resolved
    if named and args.fleet:
        return fail("stats", "takes a log path or a fleet name, or --fleet, not both", f"tz stats {shlex.quote(named)}")
    again = "tz stats" + (f" {shlex.quote(named)}" if named else f" -f {shlex.quote(args.fleet)}" if args.fleet else "")
    if named and os.path.isfile(named):
        log_path = named
    else:
        try:
            log_path = fleet_log_path(named or args.fleet, home=args.home)
        except ValueError:
            return fail("stats", f"{named} is not a log file or a fleet name", "tz stats <path to log.jsonl>", code=1)
    if not os.path.isfile(log_path):
        return fail("stats", f"no log at {log_path}", "tz doctor", code=1)
    if args.daily:
        from .cli.daily_stats import daily_stats

        if args.since or args.until:
            return fail("stats", "--daily prints every day in the log, so it takes no --since or --until", f"{again} --daily")
        try:
            for row in daily_stats(log_path):
                print(json.dumps(row))
        except (OSError, ValueError) as err:
            return fail("stats", err, "tz doctor")
        return 0
    from .cli.log_report import analyze_log, format_report

    try:
        rep = analyze_log(log_path, from_ts=args.since, to_ts=args.until)
    except ValueError as err:
        return fail("stats", err, f"{again} --since 24h")
    print(json.dumps(rep, indent=2, ensure_ascii=False) if args.json else format_report(rep))
    return 0


def _cmd_check_seat(args: argparse.Namespace) -> int:
    from .runner.check import run_check_seat

    return run_check_seat(
        list_file=args.list,
        ticket_file=args.ticket_file,
        socket_path=args.socket,
        home=args.home,
        repo=args.repo,
        cores=args.cores,
        nice=args.nice,
        idle=args.idle,
        timeout=args.timeout,
    )


def _cmd_link(args: argparse.Namespace) -> int:
    from .runner.check import run_link

    far = list(args.far)
    if far and far[0] == "--":
        far = far[1:]
    return run_link(
        host=args.host,
        remote_dir=args.remote_dir,
        socket_path=args.socket,
        fleet=args.fleet,
        home=args.home,
        ssh=args.ssh,
        far=far,
    )


def _cmd_link_host(args: argparse.Namespace) -> int:
    from .daemon.remote import host_info, host_stream

    try:
        if args.stream:
            return host_stream(args.fleet, args.home)
        if sys.stdout.isatty() or not os.environ.get("SSH_CONNECTION"):  # sshd sets it. An agent that runs this to look would get the fleet's key in its transcript
            print("tz link-host: this is the far end of tz join, and what it prints is secret. Run tz join on the other machine", file=sys.stderr)
            return 2
        print(json.dumps(host_info(args.path, args.home, machine=args.machine, name=args.name)))
        return 0
    except (BrokenPipeError, KeyboardInterrupt):
        return 0
    except Exception as err:
        print(f"tz link-host: {err}", file=sys.stderr)
        return 2


def _join_machine(args: argparse.Namespace) -> int:
    """`tz join you@host:path` or `tz join tzn://…`: this checkout shares a fleet that lives on another machine."""
    import io

    from .hooks.install import run_init

    try:
        if args.code.strip().startswith("tzn://"):
            from .daemon.netline import join_invite as join
        else:
            from .daemon.remote import join_machine as join
        got = join(args.code, home=args.home)
        ready = run_init(directory=got["dir"], home=args.home, stream=io.StringIO())
    except (RuntimeError, OSError, ValueError) as err:
        print(f"tz join: {err}", file=sys.stderr)
        return 2
    if args.jsonl:
        print(json.dumps({"ok": {k: got[k] for k in ("fleet", "host", "here", "there", "dir", "aside")}}))
        return 0
    if got.get("may"):
        print(f"joined {got['there']} (fleet {got['fleet']}). Your invite lets agents here {got['may']}")
    else:
        print(f"joined {got['there']}: agents here and there now see each other's claims, mail and facts (fleet {got['fleet']})")
    for mark, name, detail in ready["checks"]:
        if mark != "ok":
            print(f"{name}: {detail}")
    if got["aside"] and os.path.isfile(os.path.join(got["aside"], "log.jsonl")):
        old = os.path.basename(got["aside"])
        print(f"this machine's own earlier records for this repo are kept in {got['aside']}. Read them: tz find --fleet {old}")
        print("agents already open here still use those. Restart them")
    if not got["ready"]:
        print(f"agents on {got['there']} are not set up yet. There, run: tz init")
    print("next: open your agent here, or run tz brief. To undo this: tz init --remove")
    if not ready.get("guest"):
        _print_mission(got["fleet"], args.home)
    return 0


def _join_clone(args: argparse.Namespace) -> int:
    """`tz join ../app`: this checkout shares the fleet of another clone of the repo on this machine."""
    import io

    from .cli.clones import join, leave
    from .hooks.install import run_init

    try:
        got = join(args.code, home=args.home)
        try:
            run_init(directory=got["dir"], home=args.home, stream=io.StringIO())
        except BaseException:
            if got["new"]:
                leave(got["dir"], args.home, undo=True)
            raise
    except (RuntimeError, OSError, ValueError) as err:
        print(f"tz join: {err}", file=sys.stderr)
        return 2
    if args.jsonl:
        print(json.dumps({"ok": {k: got[k] for k in ("fleet", "dir", "there", "aside", "ready")}}))
        return 0
    print(f"joined {got['there']}: agents here and there now see each other's claims, mail and facts (fleet {got['fleet']})")
    if got["aside"]:
        print(f"this clone's own earlier records are kept in {got['aside']}. Read them: tz find --fleet {os.path.basename(got['aside'])}")
        print("agents already open here still use those. Restart them")
    if not got["ready"]:
        print(f"agents in {got['there']} are not set up yet. There, run: tz init")
    print("next: open your agent here, or run tz brief. To undo this: tz init --remove")
    return 0


def _cmd_git_hook(args: argparse.Namespace) -> int:
    from .hooks.git_commit import emit_post_commit, install_post_commit_hook

    if args.install:
        path = install_post_commit_hook(args.repo, args.fleet, home=args.home)
        print(path)
        return 0
    emit_post_commit(args.fleet, args.repo, home=args.home)
    return 0


def _cli_call_helper(args: argparse.Namespace, calls: list[tuple[str, dict]], *, code: str | None = None, return_ack: bool = False, timeout: float = 30.0) -> Any:
    from .daemon.autostart import auto_join
    from .cli.client import call_cli
    from .daemon.auth import TicketError

    try:
        if code is None and not args.socket and not getattr(args, "ticket_file", None):
            auto_join(args.fleet, args.home)
        return call_cli(
            args.fleet,
            calls,
            home=args.home,
            socket_path=args.socket,
            code=code,
            ticket_file=getattr(args, "ticket_file", None),
            return_ack=return_ack,
            timeout=timeout,
        )
    except (TicketError, RuntimeError, OSError, ValueError) as err:
        from .cli.logview import blocked, can_serve, serve

        if code is None and not args.socket and not getattr(args, "ticket_file", None) and not return_ack and can_serve(calls) and blocked(err):  # a read, and the log is here
            from .cli.verbs import _held_agent

            return serve(args.fleet, args.home, calls, _held_agent(args.fleet, args.home))
        if "ticket expired" not in str(err):
            print(f"tz {args.cmd}: {err}", file=sys.stderr)
            raise SystemExit(2) from None
        from .cli.output import fail
        from .cli.verbs import _way_out

        raise SystemExit(fail(args.cmd, err, _way_out(err, "tz doctor", args.fleet, args.home))) from None


def _pasted_code() -> str:
    """The code or invite for `tz join`, typed or piped in. As an argument it would show in `ps` and stay in the shell's history."""
    if sys.stdin.isatty():
        print("Paste the invite or code you were sent, then press Enter: ", end="", file=sys.stderr, flush=True)
    return sys.stdin.readline().strip().removeprefix("tz join ").strip()


def _cmd_join(args: argparse.Namespace) -> int:
    from .cli.client import emit_output
    from .daemon.remote import parse_target

    if args.code in (None, "-"):
        args.code = _pasted_code()
        if not args.code:
            print("tz join: no invite given. Run tz join in a terminal and paste it, or pipe it in: tz join < file", file=sys.stderr)
            return 2
    if args.code.strip().startswith("tzn://") or parse_target(args.code):
        return _join_machine(args)
    if "/" in args.code or args.code in (".", "..") or os.path.isdir(os.path.expanduser(args.code)):  # a code has no slash
        return _join_clone(args)

    ack, replies = _cli_call_helper(args, [("tasks", {}), ("find", {"kind": "claim", "limit": 200})], code=args.code, return_ack=True)
    tasks_res, find_res = replies[0], replies[1]
    if "refused" in tasks_res:
        emit_output(tasks_res, jsonl=False)
        return 1
    open_tasks = len(tasks_res.get("ok") or ())
    standing = (
        len(tasks_res["brief"].get("standing") or ())
        if isinstance(tasks_res.get("brief"), dict)
        else sum(1 for c in (find_res.get("ok") or ()) if isinstance(c, dict) and c.get("priority") == "standing")
    )
    if args.jsonl:
        payload = {"ok": {"fleet": args.fleet, "agent": ack["agent"], "seat": ack["seat"], "role": ack.get("role"), "open_tasks": open_tasks, "standing_claims": standing}}
        for k in ("brief", "news", "inbox_unread", "inbox_preview"):
            if k in tasks_res:
                payload[k] = tasks_res[k]
        emit_output(payload, jsonl=True)
    else:
        print(f"Joined fleet {args.fleet} as {ack['agent']} — {open_tasks} open tasks, {standing} standing claims")
    return 0


def _body_arg(words: list[str] | str | None, path: str | None, verb: str, *, exact: bool = False) -> str:
    """The text of a put or send: `--file PATH`, `-` for stdin, else the words typed. With `exact`, a file
    or stdin is kept byte for byte, so `tz get KEY --raw` gives back the same file."""
    text = words if isinstance(words, str) else " ".join(words or [])
    exact = exact and bool(path or text == "-")  # typed words are still trimmed
    if path:
        if text and text != "-":
            raise ValueError(f"give the text or --file, not both. Try: tz {verb} ... --file {path}")
        with open(path, encoding="utf-8", newline="" if exact else None) as fh:
            text = fh.read()
    elif text == "-":
        raw = getattr(sys.stdin, "buffer", None) if exact else None
        text = raw.read().decode("utf-8") if raw else sys.stdin.read()  # bytes: text mode would turn \r\n into \n
    if not text.strip():
        raise ValueError(f"nothing to {verb}: give the text, --file PATH, or - for stdin")
    return text if exact else text.strip()


def _cmd_query(args: argparse.Namespace) -> int:
    from .cli.query import run_query

    return run_query(args)


def _cmd_find(args: argparse.Namespace) -> int:
    from .cli.client import emit_output

    recent = getattr(args, "sort", None) == "recent"
    fargs: dict[str, object] = {"limit": max(args.limit, 100) if recent else args.limit, "since": args.since}
    if args.query:
        fargs["query"] = args.query
    for k in ("kind", "key", "about", "agent", "status"):
        if getattr(args, k, None):
            fargs[k] = getattr(args, k)
    if "about" in fargs:
        from .cli.file_versions import repo_scope
        fargs["about"] = repo_scope(str(fargs["about"]), os.getcwd())
    res = _cli_call_helper(args, [("find", fargs)])[0]
    if "refused" in res:
        emit_output(res, jsonl=False)
        return 2
    rows = res.get("ok", [])
    if recent and isinstance(rows, list):  # newest first, then cut: relevance alone puts week-old rows on top
        rows = sorted(rows, key=lambda r: -int(r.get("seq") or 0) if isinstance(r, dict) else 0)[: args.limit]
    if args.query and isinstance(rows, list) and not args.since and not any(getattr(args, k, None) for k in ("kind", "key", "about", "agent", "status")) and not (args.socket or getattr(args, "ticket_file", None)):
        # What the person typed to other sessions, when they said yes to saving it. The file is read here, on this machine:
        # the daemon also answers seats on other machines, so it never holds these. They have no seq, so --since leaves
        # them out, and they take only the room the log's rows leave under --limit.
        from .cli.client import held_ticket, is_joined
        from .cli.prompts import found
        from .daemon.autostart import resolve_repo_fleet

        name = resolve_repo_fleet(fleet=args.fleet, root_needed=False)[0]
        if not is_joined(held_ticket(name)):
            rows = [*rows, *found(name, args.home, args.query, min(5, args.limit - len(rows)))]
    emit_output(rows, jsonl=args.jsonl)
    from .cli.output import merged_pipe, next_step

    cut = [r["address"] for r in rows if isinstance(r, dict) and r.get("address") and str(r.get("head") or "").endswith("...")]
    if cut and not args.jsonl and not merged_pipe():  # agents ran one tz read per address in a shell loop, which a harness may refuse
        next_step(f"the whole text of {f'the first 8 of the {len(cut)}' if len(cut) > 8 else 'what was'} cut above, in one call: tz read {' '.join(cut[:8])}")
    if "about" in fargs and not (args.socket or getattr(args, "ticket_file", None)):
        import contextlib

        from .cli.finished import about
        from .daemon.autostart import resolve_repo_fleet

        with contextlib.suppress(Exception):  # the rows were found whatever happens here
            if said := about(resolve_repo_fleet(fleet=args.fleet, root_needed=False)[0], args.home, str(fargs["about"])):
                print(said, file=sys.stderr, flush=True)
    return 0 if rows else 1


def _cmd_read(args: argparse.Namespace) -> int:
    from .cli.client import emit_output

    addrs = list(args.addresses)
    piped = not addrs and not sys.stdin.isatty()
    if piped:
        raw_in = sys.stdin.read()
        if raw_in.lstrip().startswith("["):
            try:
                arr = json.loads(raw_in)
                if isinstance(arr, list):
                    for obj in arr:
                        if isinstance(obj, dict) and isinstance(obj.get("address"), str):
                            addrs.append(obj["address"])
                        elif isinstance(obj, str) and obj.strip():
                            addrs.append(obj.strip())
                    raw_in = ""
            except ValueError:
                pass
        for raw in raw_in.splitlines():
            s = raw.strip()
            if not s:
                continue
            if s.startswith("{"):
                try:
                    obj = json.loads(s)
                    if isinstance(obj, dict) and isinstance(obj.get("address"), str):
                        addrs.append(obj["address"])
                        continue
                except ValueError:
                    pass
            addrs.append(s)
    if not addrs:
        if piped:
            print("tz read: nothing to read", file=sys.stderr)
            return 1
        print("tz read: provide one or more addresses as args or via stdin pipe", file=sys.stderr)
        return 2
    calls = [("read", {"address": _msg_address(args.fleet, a), "offset": args.offset, "limit": args.limit}) for a in addrs]
    replies = _cli_call_helper(args, calls)
    from .cli.file_versions import freshness
    from .mcp.stdio import name_session_file
    items = [name_session_file(freshness(r.get("ok", r), os.getcwd())) for r in replies]
    emit_output(items if len(items) > 1 or args.jsonl else items[0], jsonl=args.jsonl)
    return 0 if all("refused" not in r for r in replies) else 2


def _pins(items: list[str]) -> dict[str, int | None]:
    """--input KEY=REV, repeatable. REV is the record's seq (tz get KEY --jsonl), or the pins tz take printed.
    A bare KEY pins the revision current now. Only take and note accept that."""
    out: dict[str, int | None] = {}
    for it in items:
        key, sep, rev = it.rpartition("=")
        if sep and key and rev.isdigit():
            out[key] = int(rev)
        elif "=" not in it and it:
            out[it] = None
        else:
            raise SystemExit(f"tz: --input wants KEY or KEY=REV, got {it!r}")
    return out


def _task_extras(args: argparse.Namespace, out: dict[str, object]) -> dict[str, object]:
    """The attempt fence, pinned inputs and request id, where this verb has them."""
    if getattr(args, "attempt", None) is not None:
        out["attempt"] = args.attempt
    if getattr(args, "input", None):
        out["inputs"] = _pins(args.input)
    if getattr(args, "request", None):
        out["request"] = args.request
    return out


def _task_cmd(verb: str, text: str | None, attempt: object, inputs: dict[str, object], task: str | None = None, sha: str | None = None) -> str:
    """The command as a person types it. A long or many-line text is shown as `result`: the seat has it already."""
    import shlex

    said = [] if text is None else [shlex.quote(text) if len(text) <= 80 and "\n" not in text else "result"]
    return " ".join(["tz", verb, *said, *(["--task", shlex.quote(task)] if task else []), *([f"--attempt {attempt}"] if attempt is not None else []),
                     *(f"--input {shlex.quote(k if v is None else f'{k}={v}')}" for k, v in inputs.items()), *([f"--sha {shlex.quote(sha)}"] if sha else [])])


def _pin_hint(verb: str, reason: str, args: argparse.Namespace) -> str:
    """What gets a seat past a refusal about pinned inputs. It never looks the attempt up: only the seat that took the
    task was given it, so a replaced worker cannot copy its successor's from here."""
    import shlex

    text = getattr(args, "result", None) or getattr(args, "text", None)
    named: dict[str, object] = dict(_pins(getattr(args, "input", None) or []))
    task, attempt, sha = getattr(args, "task", None), getattr(args, "attempt", None), getattr(args, "sha", None)
    if re.search(r" is (protected|pinned to inputs)\. Pass the attempt", reason) or "input_missing: finish must name" in reason:
        keys = [k for k in reason.split("the pinned inputs ", 1)[1].split(", ") if k] if "the pinned inputs " in reason else ["KEY"] if "pinned to inputs" in reason and not named else []
        return _task_cmd(verb, text, attempt if attempt is not None else "N", {**named, **({k: "REV" for k in keys} if verb == "finish" else {})}, task, sha) + ", with the numbers tz take printed"
    if now := re.search(r"^input_changed: (.+) pinned at \d+, now (\d+)\.", reason):
        moved = [now[1]]
        named[now[1]] = int(now[2])
    elif was := re.search(r"^input_changed: (.+) pinned at [\d, ]+\. Check the new revision and pin it", reason):  # finish named a newer one than the task pins
        moved = [k for k in was[1].split(", ") if k in named]
    else:
        return "tz tasks"
    see = ", ".join(f"tz {'read' if k.startswith('tz://') else 'get'} {shlex.quote(k)}{' --full' if not k.startswith('tz://') else ''}" for k in moved) or "tz tasks"
    again = _task_cmd(verb, text, attempt, named, task, sha)
    if verb == "finish" and attempt is not None:  # the task holds the old pin until a note moves it
        again = _task_cmd("note", f"checked {', '.join(moved)}", attempt, {k: named[k] for k in moved}, task) + " && " + again
    return f"{see}, and if your result still holds: {again}" if verb == "finish" else f"{see}, then {again}"


def _task_said(verb: str, res: dict, args: argparse.Namespace) -> int:
    """take, note and finish: one line for a person, the raw reply with --jsonl, a refusal on stderr."""
    from .cli.client import emit_output
    from .cli.output import fail

    if args.jsonl:
        emit_output(res.get("ok") if verb == "take" and "ok" in res else res, jsonl=True)
        return 0 if "refused" not in res else 1
    if "refused" in res:
        return fail(verb, str(res["refused"]), _pin_hint(verb, str(res["refused"]), args), code=1)
    ok = res.get("ok")
    if not isinstance(ok, dict):
        print("ok take: nothing to take. Open tasks: tz tasks" if verb == "take" else f"ok {verb}", flush=True)
        return 0
    tail = {"take": f"attempt {ok.get('attempt')}", "finish": str(ok.get("status") or "")}.get(verb, "")
    files = ", ".join(str(p) for p in ok.get("writes") or [])
    print(f"ok {verb} {ok.get('address')}" + (f" {tail}" if tail else "") + (f" writes {files}" if files else ""), flush=True)
    if verb == "take":
        print(str(ok.get("objective") or ""), flush=True)  # the objective in full: it is the work
        for k in ("note", "needs", "needs_any", "reads", "writes", "sha", "parent", "pins"):
            v = ok.get(k)
            if v and not (k == "writes" and files):
                print(f"{k}: " + (v if isinstance(v, str) else " ".join(f"{a}={b}" for a, b in v.items()) if isinstance(v, dict) else ", ".join(map(str, v))), flush=True)
        if ok.get("pins") or ok.get("protected"):  # the only finish this task accepts
            print("finish: " + _task_cmd("finish", "result", ok.get("attempt"), ok.get("pins") or {}), flush=True)
    return 0


def _cmd_take(args: argparse.Namespace) -> int:
    take = lambda: _cli_call_helper(args, [("take", _task_extras(args, {}))])[0]
    if args.wait is None:
        return _task_said("take", take(), args)
    from .cli import standby
    from .cli.output import EXIT_MISS, fail

    if not 0 < args.wait <= standby.HOURS * 3600:
        return fail("take", f"--wait takes up to {standby.HOURS * 3600} seconds", "tz take --wait 3600")
    log_path = None
    if not args.socket and not args.ticket_file:  # a fleet joined over a socket has no log here: it is asked again instead
        from .daemon.autostart import resolve_repo_fleet
        from .daemon.paths import fleet_log_path

        log_path = fleet_log_path(resolve_repo_fleet(None, fleet=args.fleet)[0], args.home)
    res = standby.wait_take(take, log_path, args.wait)
    if not standby.got(res):
        return fail("take", f"nothing to take in {args.wait:g}s", f"tz take --wait {args.wait:g}", code=EXIT_MISS)
    return _task_said("take", res, args)


def _cmd_offer(args: argparse.Namespace) -> int:
    from .cli.client import emit_output
    from .cli.output import fail

    try:
        text = _body_arg(args.goal, args.file, "offer")
    except (OSError, ValueError) as err:
        return fail("offer", err, "tz offer -h")
    if args.or_any and (not args.to or args.key):
        return fail("offer", "--or-any goes with --to and no --key", 'tz offer "goal" --to SEAT --or-any')
    sargs: dict[str, object] = {"objective": text, "agent": args.to, "key": args.key, "named": bool(args.to and not args.key), **({"protect": True} if args.protect else {}), **({"or_any": True} if args.or_any else {})}
    res = _cli_call_helper(args, [("spawn", sargs)])[0]
    if "refused" in res and not args.jsonl:
        return fail("offer", str(res["refused"]), "tz offer -h")
    if args.jsonl or "refused" in res:
        emit_output(res, jsonl=args.jsonl)
        return 0 if "refused" not in res else 2
    print(f"ok offer {res.get('ok')}. " + (f"{args.to} sees it in tz brief and takes it with tz take" if args.to else "Every seat sees it in tz brief. The first tz take gets it"), flush=True)
    if args.to and not (args.socket or args.ticket_file):  # a closed seat reads it when it is back; a typo is never taken
        from .cli.verbs import _held_agent, warn_reach
        from .daemon.autostart import resolve_repo_fleet

        name = resolve_repo_fleet(None, fleet=args.fleet)[0]
        warn_reach(name, args.home, args.to, _held_agent(name, args.home), "offer", f" Take it back: tz cancel {res.get('ok')}")
    return 0


def _cmd_note(args: argparse.Namespace) -> int:
    nargs: dict[str, object] = {"text": args.text}
    if args.task:
        nargs["task"] = args.task
    if args.writes:
        nargs["writes"] = list(args.writes)
    if args.reads:
        nargs["reads"] = list(args.reads)
    if args.sha:
        nargs["sha"] = args.sha
    res = _cli_call_helper(args, [("note", _task_extras(args, nargs))])[0]
    return _task_said("note", res, args)


def _cmd_publish(args: argparse.Namespace) -> int:
    from .cli.client import emit_output

    body: object = args.body
    if body == "-" and not sys.stdin.isatty():
        body = sys.stdin.read()
    try:
        parsed = json.loads(str(body))
    except ValueError:
        parsed = body
    claim: dict[str, object] = {"kind": args.kind, "priority": args.priority, "body": parsed}
    if args.cites:
        claim["cites"] = list(args.cites)
    pargs: dict[str, object] = {"claim": claim}
    if args.board:
        pargs["board"] = args.board
    if args.key:
        pargs["key"] = args.key
    if args.about:
        from .cli.file_versions import pin_scopes
        pargs["about"] = pin_scopes(claim, list(args.about), os.getcwd())
    if args.if_seq is not None:
        pargs["if_seq"] = args.if_seq
    res = _cli_call_helper(args, [("publish", pargs)])[0]
    emit_output(res, jsonl=args.jsonl)
    return 0 if "refused" not in res else 1


def _msg_address(fleet: str, ref: str) -> str:
    """tz recv prints a message as m592. Give the daemon the address it checks: tz://<fleet>/msg/m592."""
    ref = ref.strip()
    if re.fullmatch(r"m\d+", ref):
        return f"tz://{fleet}/msg/{ref}"
    return ref


def _asked_in(args: argparse.Namespace, ref: str) -> str:
    """The message behind an ask's key (ask/bob/ann-1) or its record, the two names `tz ask` prints. Any other ref as it is."""
    if ref.startswith("ask/"):
        rows = _cli_call_helper(args, [("find", {"key": ref, "limit": 20})])[0].get("ok") or []
        address = next((r["address"] for r in rows if isinstance(r, dict) and r.get("key") == ref), None)
        if address is None:
            raise ValueError(f"no open ask is {ref}. It may be answered already")
    elif "/claim/" in ref:
        address = ref
    else:
        return ref
    rec = _cli_call_helper(args, [("read", {"address": address})])[0].get("ok")
    rec = rec if isinstance(rec, dict) else {}
    cited = next((c for c in rec.get("cites") or [] if isinstance(c, str) and "/msg/" in c), None) if str(rec.get("key") or "").startswith("ask/") else None
    if cited is None:
        raise ValueError(f"{ref} has no message to answer. Send yours without --re")
    return cited


def _ok_line(verb: str, res: dict) -> str:
    """One line for a verb that worked: what it acted on and what changed, not the daemon's whole reply. Pure."""
    ok = res.get("ok")
    head = str(ok)
    if isinstance(ok, dict):
        head = " ".join(str(ok[k]) for k in ("address", "status") if ok.get(k)) or str(ok.get("key") or ok)
        also = [a for a in ok.get("cancelled") or [] if a != ok.get("address")]
        head += f", also cancelled {', '.join(also[:4])}{f' (+{len(also) - 4})' if len(also) > 4 else ''}" if also else ""
        rep = ok.get("replaced_by")
        head += f", replaced by {rep.get('address') if isinstance(rep, dict) else rep}" if rep else ""
    unread = int(res.get("inbox_unread") or 0)
    return f"ok {verb} {head}" + (f". {unread} unread: tz recv" if unread else "")


def _cmd_send(args: argparse.Namespace) -> int:
    from .cli.asks import fields
    from .cli.client import emit_output
    from .cli.output import fail
    from .cli.verbs import asks_from, misses_ask
    from .core.types import valid_name

    try:
        text = _body_arg(args.body, args.file, "send")
    except (OSError, ValueError) as err:
        return fail("send", err, "tz send -h")
    if args.re:  # once, before any copy goes out: the first reply closes the ask, and its key then names nothing
        try:
            args = argparse.Namespace(**{**vars(args), "re": _asked_in(args, _msg_address(args.fleet, args.re))})
        except ValueError as err:
            return fail("send", err, f"tz send {args.to} \"...\"")
    several = "," in args.to and "/" not in args.to
    if not (args.ask or args.socket or args.ticket_file or getattr(args, "checked", False)) and (why := misses_ask(args.fleet, args.home, [n.strip() for n in args.to.split(",") if n.strip()] if several else [args.to], args.re)):
        return fail("send", why, "tz send <asker> \"<your answer>\" --re <id>")
    if several:  # one text for several agents: each gets its own copy, which names the others, so nobody passes it on
        names = list(dict.fromkeys(n.strip() for n in args.to.split(",") if n.strip()))
        if bad := [n for n in names if not valid_name(n.removeprefix("#"))]:  # before any copy goes out, or a retry sends the others a second one
            return fail("send", f"invalid agent name {', '.join(map(repr, bad))}, so nothing was sent", "tz agents")
        codes = []
        head = fields(text)[0]
        for name in names:
            others = ", ".join(n for n in names if n != name)
            note = f"\n(also sent to {others})" if others else ""  # above an ask's closing `kind:` block, which counts only as the last thing in the text
            one = {**vars(args), "to": name, "file": None, "body": head + note + text[len(head):], "key": f"{args.key}:{name}" if args.key else args.key, "checked": True}
            codes.append(_cmd_send(argparse.Namespace(**one)))
        return max(codes, default=2) if names else fail("send", "name at least one agent", "tz agents")
    sargs: dict[str, object] = {"to": args.to, "body": text, "ask": args.ask, "wake": args.wake}
    if args.re:
        sargs["re"] = args.re
    if args.key:
        sargs["key"] = args.key
    if args.task:
        sargs["thread"] = args.task
    answers = [] if args.ask or "/" in args.to else (asks_from(args.fleet, args.home, args.to) or [])  # the daemon closes the one this reply answers
    res = _cli_call_helper(args, [("send", sargs)])[0]
    if "refused" in res and not args.jsonl:  # one line and the way out, not the raw reply
        why = str(res["refused"])
        return fail("send", why, "tz agents" if "/" not in args.to and re.search(r"agent|seat|program|role", why) else "tz send -h")
    emit_output(res, jsonl=True) if args.jsonl else print(_ok_line("send", res), flush=True)
    if "refused" not in res and not args.to.startswith("#") and "/" not in args.to and not (args.socket or args.ticket_file):  # an explicit socket or ticket may be another fleet
        from .daemon.autostart import resolve_repo_fleet
        from .cli.verbs import _held_agent, warn_reach

        name = resolve_repo_fleet(None, fleet=args.fleet)[0]
        delivery = None
        if args.wake and isinstance(res.get("ok"), str):
            from .mcp.worker_stdio import local_transport, rpc
            try:
                delivery = rpc(local_transport(name, args.home), "tz/reach", {"message": res["ok"]})["delivery"]
                print(f"wake {args.to}: {delivery}", file=sys.stderr)
            except (OSError, ValueError):
                pass  # Older daemons still report the existing reachability hint.
        if delivery in (None, "queued_no_driver"):
            warn_reach(name, args.home, args.to, _held_agent(name, args.home), "send")
    still = asks_from(args.fleet, args.home, args.to) if answers and "refused" not in res else None
    for key in sorted(set(answers) - set(still)) if still is not None else ():
        print(f"closed {key}", file=sys.stderr)
    if "refused" not in res and not args.jsonl and not args.to.startswith("#") and "/" not in args.to:
        from .cli.watch import offer

        if cmd := offer(text, args.to):  # a PR in the mail: hand them a watch, so nobody keeps a promise to tell them
            from .cli.output import next_step

            next_step(f"{cmd} (mails {args.to} when it merges, so nobody keeps a promise)")
    return 0 if "refused" not in res else 2


def _cmd_recv(args: argparse.Namespace) -> int:
    import time as _time
    from .cli.client import emit_output

    want_answered = bool(getattr(args, "answered", False))
    wait_budget = max(0.0, float(args.wait or 0))
    deadline = _time.monotonic() + wait_budget if wait_budget > 0 else None
    took = False

    def _pull(limit: int, *, all_flag: bool = False) -> dict[str, object]:
        rem_wait = max(0.0, deadline - _time.monotonic()) if deadline is not None else 0.0
        rargs: dict[str, object] = {"wait": rem_wait}
        if args.board:
            rargs["board"] = args.board
        if all_flag:
            rargs["all"] = True
        elif limit != 1:
            rargs["limit"] = limit
        nonlocal took
        out = _cli_call_helper(args, [("recv", rargs)], timeout=max(30.0, rem_wait + 10.0))[0]  # the socket must outlive the wait
        took = took or bool(out.get("ok"))
        return out

    if args.all:
        res = _pull(args.limit, all_flag=True)
        if "refused" not in res and not want_answered and isinstance(res.get("ok"), list):
            res["ok"] = [m for m in res["ok"] if not (isinstance(m, dict) and m.get("answered_by"))]
    elif want_answered:
        res = _pull(args.limit)
    else:
        picked: list[object] = []
        res = _pull(args.limit)
        while "refused" not in res and res.get("ok"):
            got_now = res["ok"]
            batch = got_now if isinstance(got_now, list) else [got_now]
            fresh = [m for m in batch if not (isinstance(m, dict) and m.get("answered_by"))]
            picked.extend(fresh)
            if len(picked) >= args.limit or len(fresh) == len(batch):
                break
            res = _pull(args.limit - len(picked))
        if "refused" not in res:
            res["ok"] = picked[: args.limit] if args.limit > 1 else (picked[0] if picked else None)

    if isinstance(res.get("news"), list) and res["news"]:  # the seat's `tz sub` filter also applies to the news a recv carries
        try:
            from .cli.client import held_ticket
            from .cli.inbox import _wanted, load_seen
            from .daemon.autostart import seat_in

            me = seat_in(args.fleet, os.environ.get("TZ_AGENT") or str(held_ticket(args.fleet).get("agent") or ""), args.home)
            sub = load_seen(args.fleet, args.home, me).get("sub") or {}
            if me and sub:
                res["news"] = [n for n in res["news"] if not isinstance(n, dict) or not n.get("key") or _wanted(str(n["key"]), [a for a in n.get("about") or [] if isinstance(a, str)], me, sub)]
        except Exception:
            pass
    if args.jsonl and isinstance(res.get("ok"), list):
        emit_output(res["ok"], jsonl=True)
    elif args.jsonl or res.get("ok") or "ok" not in res or not args.wait:  # an empty wait prints one line on stderr, not a null
        emit_output(res, jsonl=args.jsonl)
    got = res.get("ok")
    asks = [m for m in (got if isinstance(got, list) else [got]) if isinstance(m, dict) and m.get("ask") and not m.get("answered_by") and m.get("from")]
    left = 0 if args.all or args.jsonl or args.board else int(res.get("inbox_unread") or 0)
    more = f"tz recv --all ({left} more unread)" if got and left else ""  # agents took a full mailbox one message at a time, and answered mail a later one had settled
    if asks:  # each by its id: a bare reply closes the oldest one from that seat, which may be another. An ask stays owed until its target answers the asker
        from .cli.output import next_step

        next_step((f"{more}, then " if more else "") + "; ".join(f'tz send {m["from"]} "<your answer>" --re {m.get("id")}' for m in asks[:5]) + (f"; and {len(asks) - 5} more" if len(asks) > 5 else "") + " (the reply closes the ask)")
    elif more:
        from .cli.output import next_step

        next_step(more)
    elif not args.jsonl:
        from .cli.watch import SET_FOR, offer

        cmd = next((c for m in (got if isinstance(got, list) else [got]) if isinstance(m, dict) and m.get("from") != "watch" and SET_FOR not in str(m.get("body") or "") and (c := offer(m.get("body")))), "")
        if cmd:  # mail names a PR: watch it instead of waiting on a promise to be told
            from .cli.output import next_step

            next_step(f"{cmd} (one tz mail when it merges)")
    if took:
        sys.stdout.flush()  # shown first: a harness that stops this command in the call below has the mail
        try:  # the daemon marks mail read on the seat's next call, so a one-shot recv makes that call itself; peek and the hook then count it read
            _cli_call_helper(args, [("agents", {})])
        except Exception:
            pass
    if args.wait and "ok" in res and not got:  # a wait that ends empty is a miss, like tz wait
        print(f"no mail in {args.wait:g}s", file=sys.stderr)
        return 1
    from .cli.output import merged_pipe

    if "ok" in res and not got and not args.jsonl and not merged_pipe():  # {"ok": null} alone reads like a failed call. `2>&1 | jq` must still parse
        print("no unread mail", file=sys.stderr)
    return 0 if "refused" not in res else 2


def _cmd_cancel(args: argparse.Namespace) -> int:
    from .cli.client import emit_output

    res = _cli_call_helper(args, [("cancel", {"item": args.item})])[0]
    if "refused" in res and (address := _msg_address(args.fleet, args.item)) != args.item:  # a task with this key or id came first
        res = _cli_call_helper(args, [("cancel", {"item": address})])[0]
    if "refused" in res and "/" in args.item and not args.item.startswith("tz://") and not (args.socket or args.ticket_file):  # a key like ask/bob/alice-1 or a claimed path: withdraw it as tz done does
        import io

        from .cli.verbs import close_one

        code = close_one(args.fleet, args.home, args.item, out=(buf := io.StringIO()))
        if code == 0:
            emit_output({"ok": args.item}, jsonl=True) if args.jsonl else print(buf.getvalue(), end="")
            return 0
        if code is not None and "no open key or claim" not in buf.getvalue():  # a better reason than core's, like "is a task, not a key"
            print(buf.getvalue(), end="", file=sys.stderr)
            return code
    if args.jsonl:
        emit_output(res, jsonl=True)
        return 0 if "refused" not in res else 1
    if "refused" in res:
        from .cli.output import fail

        return fail("cancel", res["refused"], "tz tasks", code=1)  # exit 1 as before: a missing item is the usual case
    print(_ok_line("cancel", res), flush=True)
    return 0


def _cmd_finish(args: argparse.Namespace) -> int:
    fargs: dict[str, object] = {"result": args.result}
    if args.task:
        fargs["task"] = args.task
    if args.sha:
        fargs["sha"] = args.sha
    res = _cli_call_helper(args, [("finish", _task_extras(args, fargs))])[0]
    return _task_said("finish", res, args)


def _cmd_tasks(args: argparse.Namespace) -> int:
    from .cli.client import emit_output

    targs: dict[str, object] = {"all": args.all}
    if args.agent:
        targs["agent"] = args.agent
    if args.status:
        targs["status"] = args.status
    res = _cli_call_helper(args, [("tasks", targs)])[0]
    emit_output(res.get("ok", []), jsonl=args.jsonl)
    return 0 if "refused" not in res else 1


def _cmd_stand_serve(args: argparse.Namespace) -> int:
    from .daemon.autostart import serve_auto_stand

    try:
        serve_auto_stand(args.fleet, home=args.home, grace=args.grace, idle=args.idle)
    except Exception as err:
        print(f"tz stand-serve: {err}", file=sys.stderr)
        return 2
    return 0


def _cmd_world(args: argparse.Namespace) -> int:
    from .cli.verbs import run_screen, run_world

    if args.pr is not None:
        from .cli.pr_context import run_pr

        return run_pr(args.fleet, args.home, args.pr, json_out=args.json or args.agent)
    if args.screen:
        return run_screen(args.fleet, args.home)
    return run_world(args.fleet, args.home, agent=args.agent, json_out=args.json, animate=not args.no_anim, every=args.all)


def _cmd_claim(args: argparse.Namespace) -> int:
    from .cli.verbs import run_claim_argv

    code = run_claim_argv(args.fleet, args.home, [args.target, *args.intent], ttl=args.ttl, exclusive=args.block, mode=args.mode, depends_on=args.depends_on, capacity=args.capacity, request_id=args.request_id, solo=args.solo, wait=args.wait)
    return _say_mail(args, [args.target, *args.intent], code)


def _say_mail(args: argparse.Namespace, words: list[str], code: int) -> int:
    from .cli.said_mail import after_verb

    said = after_verb(args.fleet, args.home, words, read=False)  # a shell may cut or drop this, so it stays unread
    try:
        sys.stdout.write(said)
        sys.stdout.flush()
    except BrokenPipeError:  # `tz claim x | head -1`: the claim stands, and so does its exit code
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
    return code


def _cmd_put(args: argparse.Namespace) -> int:
    from .cli.output import fail
    from .cli.verbs import run_put

    try:
        text = _body_arg(args.fact, args.file, "put", exact=True)
    except (OSError, ValueError) as err:
        if str(err).startswith("nothing to put"):  # an empty put is most often a seat clearing its status
            return fail("put", f"{err}. To close {args.key} instead", f"tz done {args.key}")
        return fail("put", err, "tz put -h")
    return run_put(
        args.fleet,
        args.home,
        args.key,
        text,
        about=[] if args.about == ["none"] else list(args.about) if args.about else None,
        notify=list(args.notify) if args.notify else None,
        if_seq=args.if_seq,
        kind=args.kind,
        priority=args.priority,
        cites=list(args.cites) if args.cites else None,
    )


def _cmd_brief(args: argparse.Namespace) -> int:
    from .cli.verbs import run_brief

    if args.invited:
        from .cli.handoff import invited_text
        from .cli.verbs import _held_agent, resolve_repo_fleet

        name, _root = resolve_repo_fleet(fleet=args.fleet, root_needed=False)
        text = invited_text(name, args.home, _held_agent(name, args.home))
        print(text.rstrip("\n") if text else "nothing from invited machines")
        return 0 if text else 1
    return run_brief(args.fleet, args.home, keep=args.keep, json_out=args.json, show_all=args.all)


def _cmd_steer(args: argparse.Namespace) -> int:
    from .cli.handoff import run_accept, run_steer
    from .cli.output import fail

    if args.redo and args.answer:
        return fail("steer", "--redo goes with a new direction, and --answer leaves it as it is", 'tz steer "..." --redo')
    if args.accept:
        if args.text or args.about:
            return fail("steer", f"--accept takes a seat, not {'text' if args.text else '--about'}", "tz steer --accept SEAT")
        return run_accept(args.fleet, args.home, args.accept, redo=args.redo)
    if not args.text:
        args.steer_parser.error("the following arguments are required: text")
    try:
        text = _body_arg(args.text, None, "steer")
    except (OSError, ValueError) as err:
        return fail("steer", err, "tz steer -h")
    return run_steer(args.fleet, args.home, text, answer=args.answer, about=args.about, redo=args.redo)


def _cmd_handoff(args: argparse.Namespace) -> int:
    from .cli.handoff import run_handoff
    from .cli.output import fail

    try:
        text = _body_arg(args.next, None, "handoff")
    except (OSError, ValueError) as err:
        return fail("handoff", err, "tz handoff -h")
    return run_handoff(args.fleet, args.home, text, left=args.left, ask=args.ask, decider=args.decider, made=args.made, used=args.used)


def _cmd_sub(args: argparse.Namespace) -> int:
    from .cli.verbs import run_sub

    return run_sub(args.fleet, args.home, about=list(args.about or []), keys=list(args.key or []), clear=args.clear)


def _cmd_renew(args: argparse.Namespace) -> int:
    from .cli.verbs import run_renew

    return run_renew(args.fleet, args.home, args.ttl)


def _cmd_get(args: argparse.Namespace) -> int:
    from .cli.verbs import run_get

    if args.raw:
        from .cli.verbs import run_get_raw

        if args.full or args.jsonl or args.about:
            from .cli.output import fail

            return fail("get", "--raw reads one key alone, so it takes no --full, --jsonl or --about", f"tz get {args.target or 'KEY'} --raw")
        return run_get_raw(args.fleet, args.home, args.target)
    return run_get(args.fleet, args.home, args.target, about=args.about, full=args.full, jsonl=args.jsonl)


def _cmd_wt(args: argparse.Namespace) -> int:
    from .cli import worktrees

    here = os.getcwd()
    if args.action == "sync":
        return worktrees.run_sync(here, every=args.all)
    if args.action == "retire":
        if not (args.paths or args.merged or args.moved):
            print("tz wt retire: name a worktree folder, or pass --merged or --moved. List them: tz wt", file=sys.stderr)
            return 2
        return worktrees.run_retire(here, args.paths, merged_only=args.merged, moved=args.moved, unmerged=args.unmerged, every=args.all)
    return worktrees.run_list(here, every=args.all, json_out=args.json)


def _cmd_ask(args: argparse.Namespace) -> int:
    from .cli.output import fail
    from .cli.verbs import run_ask

    try:
        from .cli.asks import with_fields

        text = with_fields(_body_arg(args.question, args.file, "ask"), args.kind, args.recommend, args.undo, title=args.title, waits=args.waits)
    except (OSError, ValueError) as err:
        return fail("ask", err, "tz ask -h")
    return run_ask(args.fleet, args.home, args.target, text, thread=args.task)


def _seconds(text: str) -> float:
    """A length of time: a number of seconds, or a span as `tz watch` takes it."""
    from .cli.watch import span

    try:
        got = float(span(text) if text[-1:] in ("s", "m", "h", "d") else text)
    except (ValueError, OverflowError):
        got = float("nan")
    if not abs(got) < float("inf"):  # nan too
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of seconds, or a length like 90s, 30m or 3h")
    return got


def _cmd_wait(args: argparse.Namespace) -> int:
    if args.mail:
        from .cli.wake import run_wait_mail

        return run_wait_mail(args.fleet, args.home, everything=args.all, parent=args.parent, **({"timeout": args.timeout} if args.timeout is not None else {}))
    from .cli.output import fail
    from .cli.verbs import run_wait

    if not args.topic:
        return fail("wait", "name a key or a file to wait on", "tz wait <path> --timeout 60   or   tz wait --mail")
    names = None if args.names is None else [n.strip() for n in args.names.split(",")]
    return run_wait(args.fleet, args.home, args.topic, timeout=30.0 if args.timeout is None else args.timeout, kind=args.wait_kind, since=args.since, names=names, value=args.value, alone=args.alone)


def _cmd_watch(args: argparse.Namespace) -> int:
    from .cli.watch import run_watch

    return run_watch(args)


def _cmd_done(args: argparse.Namespace) -> int:
    from .cli.verbs import run_done

    code = run_done(args.fleet, args.home, " ".join(args.summary), words=list(args.summary), etag=args.etag, produces=args.produces, cites=args.cites, used=args.used)
    return _say_mail(args, args.summary, code)


def _cmd_gym(args: argparse.Namespace) -> int:
    from .gym.scenarios import main as gym_main

    argv = ["--scenario", args.scenario, "--harness", args.harness, "--timeout", str(args.timeout)]
    if args.model:
        argv += ["--model", args.model]
    if args.out:
        argv += ["--out", args.out]
    return gym_main(argv)


def _cmd_bench(args: argparse.Namespace) -> int:
    from .gym.ablation import main as bench_main

    argv = [args.target, "--arms", args.arms, "--harness", args.harness, "--timeout", str(args.timeout)]
    if args.model:
        argv += ["--model", args.model]
    if args.budget is not None:
        argv += ["--budget", str(args.budget)]
    if args.strict_budget:
        argv.append("--strict-budget")
    if args.subagent_tz:
        argv.append("--subagent-tz")
    if args.out:
        argv += ["--out", args.out]
    if args.json:
        argv.append("--json")
    return bench_main(argv)


_FLEET_HELP = "Fleet name (default: $TZ_FLEET, then the fleet tz init wired, then this repo's fleet)"
# Verbs whose fleet is resolved up front by `resolve_repo_fleet`. `hook` resolves from the hook
# payload's cwd and `init` from --dir; the day-0 verbs resolve in face/world_cli.py.
_RESOLVE_FLEET = {
    "status", "dogfood", "bug", "bugs", "stop", "invite", "board", "stats", "report", "peek", "git-hook", "relay", "join",
    "find", "read", "take", "offer", "note", "publish", "send", "broadcast", "recv", "cancel", "finish", "tasks", "head", "verify", "host",
}


# One-shot views that fold the whole log and exit. Cyclic GC walking that heap was about a fifth of their time, and the
# process ends before garbage matters. Anything that loops or serves (up, relay, wait, watch, live, narrate) keeps it.
_NO_GC = {"world", "agents", "heard", "brief", "bugs", "fleet", "history", "me", "get", "find", "query", "read", "tasks", "doctor", "stats", "report", "head", "verify", "peek", "status"}
_STAMPED = {"find", "read", "tasks", "get", "brief"}  # verbs that show shared state end with an `at:` line on stderr


def _resolve_fleet(args: argparse.Namespace) -> None:
    from .daemon.autostart import resolve_repo_fleet

    if args.cmd == "relay" and (args.ticket_file or args.url):
        return
    if args.cmd in ("stats", "report") and args.log:  # an explicit log or fleet needs no fleet of its own
        return
    cwd = args.repo if args.cmd == "git-hook" else None
    args.fleet = resolve_repo_fleet(cwd, fleet=args.fleet or getattr(args, "fleet_pos", None))[0]


class _VerbParser(argparse.ArgumentParser):
    """A verb that reads an option between its positionals: tz claim a.txt --mode exclusive "own it".

    Python 3.12.3 (Ubuntu 24.04's stock python3) refuses that with "unrecognized arguments". Newer 3.12 patch
    releases accept it. Intermixed parsing gives the same answer on every patch release. Verbs that pass the
    rest of the line through (nargs=REMAINDER) keep the plain parser, which intermixed parsing rejects.
    """

    _plain = False

    def parse_known_args(self, args=None, namespace=None):
        if self._plain or any(a.nargs == argparse.REMAINDER for a in self._actions):
            return super().parse_known_args(args, namespace)
        self._plain = True  # parse_known_intermixed_args calls back into this method for its two passes
        try:
            return self.parse_known_intermixed_args(args, namespace)
        finally:
            self._plain = False


class _VersionAction(argparse.Action):
    """Looks up the commit only when --version is asked for."""

    def __init__(self, option_strings: list[str], dest: str = argparse.SUPPRESS, default: str = argparse.SUPPRESS, help: str | None = "show program's version number and exit") -> None:
        super().__init__(option_strings, dest, nargs=0, default=default, help=help)

    def __call__(self, parser: argparse.ArgumentParser, namespace: argparse.Namespace, values: Any, option_string: str | None = None) -> None:
        from .cli.buildid import version_string

        sys.stdout.write(f"tz {version_string(__import__('tz').__version__)}\n")
        parser.exit()


class _TailParser(_VerbParser):
    """A verb whose words after `--` go to another program as they are, in `extra`."""

    def parse_known_args(self, args=None, namespace=None):
        args = list(args or [])
        i = args.index("--") if "--" in args else len(args)
        space, odd = super().parse_known_args(args[:i], namespace)
        space.extra = args[i + 1:] or getattr(space, "extra", [])
        return space, odd


def _add_hook_verbs(sub: Any) -> None:
    """`peek` and `hook`, the two verbs a harness runs on its own, many times a turn. They are declared apart from
    the rest so that `_hook_parser` can build these two alone."""
    pk = sub.add_parser("peek", help="Sub-millisecond urgent-update check for PreToolUse hooks")
    pk.add_argument("fleet_pos", nargs="?", metavar="fleet", help="Optional positional fleet name")
    pk.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
    pk.add_argument("--home", help="Base fleets state directory")
    pk.add_argument("--socket", help="Explicit Unix socket path")
    pk.add_argument("--agent", help="Agent name")
    pk.add_argument("--seat", help=argparse.SUPPRESS)  # connection id; hooks pass it, people use --agent
    pk.add_argument("--session", help="Session id")
    pk.add_argument("--claude-hook", action="store_true", help="Emit Claude Code PreToolUse JSON")
    pk.add_argument("--news", action="store_true", help="Only say what this session has not heard: a new direction, or a teammate's finished work that names it (on stderr)")
    pk.set_defaults(fn=_cmd_peek)

    hk = sub.add_parser("hook", help="Harness hooks: brief at SessionStart, a claim before each edit, a question check at Stop, a leave at SessionEnd")
    hk.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
    hk.add_argument("--home", help="Base fleets state directory")
    hk.add_argument("--repo", help="Repository root for normalizing file paths")
    hk.add_argument("--socket", help="Explicit Unix socket path")
    hk.add_argument("--block", action="store_true", help="Require a conflict-free write; fail closed on unknown writes")
    hk.add_argument("--exit-2", action="store_true", help="Report a blocking hook decision on stderr with exit 2")
    hk.add_argument("--claim", action="store_true", help="Before Edit or Write: claim the file; exit 2 naming the holder when another seat holds it")
    hk.add_argument("--wake", action="store_true", help="At Stop, as an asyncRewake hook: wait in the background for mail to this seat and exit 2 with it, which wakes the idle session")
    hk.add_argument("--cursor", action="store_true", help="As one of Cursor's own hooks (.cursor/hooks.json): answer in Cursor's words, with the brief at sessionStart and unread mail at stop")
    hk.add_argument("--git-pre-commit", action="store_true", help="As a git pre-commit hook: refuse a commit that touches a file another seat holds")
    hk.add_argument("--git-post-checkout", action="store_true", help="As a git post-checkout hook: give a new worktree the files tz init wrote in the main checkout")
    hk.add_argument("--git-pre-push", action="store_true", help="As a git pre-push hook: write what this push sends to the fleet log, with the seat and session. Never refuses a push")
    hk.set_defaults(fn=_cmd_hook)


def _hook_parser() -> argparse.ArgumentParser:
    """The parser for `tz hook` and `tz peek` alone. A harness starts one of them before each edit and at each stop,
    and declaring every other verb's flags first was a fifth of that call. Same parser classes, same flags, same errors.
    Help is not asked of it: `_main` builds the whole table for that."""
    from .cli.output import USAGE

    p = argparse.ArgumentParser(prog="tz")
    p.add_argument("--version", action=_VersionAction)
    _add_hook_verbs(p.add_subparsers(dest="cmd", required=True, parser_class=_VerbParser))
    p.usage = USAGE  # set last, as polish_help does: a verb takes its own name from the parser as it was when the verb was added
    return p


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="tz", description="Thinkzero v2: multi-agent fleet kernel & CLI")
    p.add_argument("--version", action=_VersionAction)
    sub = p.add_subparsers(dest="cmd", required=True, parser_class=_VerbParser)

    u = sub.add_parser("up", help="Start a standing fleet daemon from a program.py file, or the repo fleet")
    u.add_argument("program", nargs="?", help="Path to fleet program Python file (omit to auto-start the repo fleet)")
    u.add_argument("--fleet", "-f", default=None, help="Fleet when no program is given (default: $TZ_FLEET, then the fleet tz init wired, then this repo's fleet)")
    u.add_argument("--daemon", "-d", action="store_true", help="Detach into background session (start_new_session=True)")
    u.add_argument("--log-file", help="Daemon stdout/stderr log path when -d is set")
    u.add_argument("--home", help="Base fleets state directory")
    u.add_argument("--grace", type=float, default=120.0, help="Reconnect grace period in seconds")
    u.add_argument("--allow-config-change", action="store_true", help="Allow boards/rights/captains changes on reopen")
    u.add_argument("--expect", help=argparse.SUPPRESS)  # restart path: refuse a program that no longer names this fleet
    u.set_defaults(fn=_cmd_up)

    default_fleet = None  # resolved in main(): --fleet, then $TZ_FLEET, then this repo's fleet

    st = sub.add_parser("status", help="Check if a standing fleet is running")
    st.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    st.add_argument("--home", help="Base fleets state directory")
    st.add_argument("--json", action="store_true", help="Emit full status JSON")
    st.set_defaults(fn=_cmd_status)

    sp = sub.add_parser("stop", help="Cleanly stop a standing fleet daemon")
    sp.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    sp.add_argument("--home", help="Base fleets state directory")
    sp.add_argument("--wait", type=float, default=30.0, help="Seconds to wait for shutdown")
    sp.set_defaults(fn=_cmd_stop)

    inv = sub.add_parser("invite", help="Mint a one-time join code for an agent here, or an invite for another machine")
    inv.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    inv.add_argument("agent", nargs="?", help="Agent name. With --machine, who the invite is for (optional)")
    inv.add_argument("--role", help="Optional role pool name")
    inv.add_argument("--ttl", type=int, help="Ticket TTL in seconds (default 30d), or how long a --machine invite waits (default 7d). The code itself works once")
    inv.add_argument("--machine", action="store_true", help="Invite another machine over the network: prints the tz join line to send")
    inv.add_argument("--at", metavar="HOST[:PORT]", help="The address others reach this computer by (default: its own on this network)")
    inv.add_argument("--kind", choices=("reporter", "collaborator"), help="What agents there may do. reporter (default): report and read bugs under dogfood/. collaborator: also claim files, which warns your seats and never stops them, and write notes under change/, dogfood/, finding/, handback/ and note/")
    inv.add_argument("--session", action="store_true", help="A token for cloud agent sessions, which leave their traces at a door while this computer sleeps. Shown once. With --list or --revoke ID: those tokens")
    inv.add_argument("--door", metavar="URL", help="With --session: the door this hub pulls cloud sessions' traces from, outbound")
    inv.add_argument("--door-key", metavar="HEX", help="With --door: the door's public key, if you have it. Otherwise the hub takes it at the first pull")
    inv.add_argument("--yes", action="store_true", help="A person said yes to opening this computer to another machine, or to a session token")
    inv.add_argument("--list", action="store_true", help="Show the machines that joined and what each may do")
    inv.add_argument("--revoke", metavar="MACHINE", help="Take a machine out of the fleet, or with --session revoke a session token by its id. What it wrote stays")
    inv.add_argument("--close", action="store_true", help="Stop listening until the next --machine invite")
    inv.add_argument("--jsonl", action="store_true", help="Machine-readable output for --machine and --list")
    inv.add_argument("--home", help="Base fleets state directory")
    inv.set_defaults(fn=_cmd_invite)

    rel = sub.add_parser("relay", help="Run stdio MCP relay (join mode or ticket mode)")
    rel.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
    rel.add_argument("--home", help="Base fleets state directory")
    rel.add_argument("--socket", help="Explicit Unix socket path")
    rel.add_argument("--ticket-file", help="Explicit ticket file path (ticket mode)")
    rel.add_argument(
        "--profile", choices=("core", "worker", "full"),
        help="core (default): brief, claim, put, get, done. worker: four hosted worker tools. full: every operator tool and join",
    )
    rel.add_argument("--url", help="Worker endpoint: unix:///path, https://host/world or wss://host/world")
    rel.add_argument("--auth-env", default="TZ_RELAY_TOKEN", help="Environment variable containing the hosted credential")
    rel.set_defaults(fn=_cmd_relay)
    driver = sub.add_parser("wake-driver", help="Run one operator-supplied local command per wake batch")
    driver.add_argument("--fleet", "-f", default=default_fleet)
    driver.add_argument("--home")
    driver.add_argument("--once", action="store_true")
    driver.add_argument("--release", action="store_true", help="Close an offer left open by a driver that died, so its mail is offered again")
    driver.add_argument("--fresh", metavar="SEAT", help="Start a fresh worker as SEAT when an ask waits for it and nobody runs SEAT")
    driver.add_argument("--cap", type=int, help="With --fresh: most worker starts a day (default 3)")
    driver.add_argument("command", nargs=argparse.REMAINDER)
    driver.set_defaults(fn=lambda a: __import__("tz.runner.worker_driver", fromlist=["run_driver"]).run_driver(a))

    ho_ = sub.add_parser("host", help="Experimental. Keep agent sessions that wake when mail comes and that a person can open. With no action: list them")
    ho_._plain = True  # its actions are verbs of their own, which intermixed parsing rejects
    ho_.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
    ho_.add_argument("--home", help="Base fleets state directory")
    ho_.add_argument("--json", action="store_true", help="The list as JSON: seat, harness, session, cwd, open, state, mail, note, attach")
    acts = ho_.add_subparsers(dest="action", metavar="{start,run,open,stop}", parser_class=_TailParser)
    hs = acts.add_parser("start", help="Start a session as a seat. It stays open between tasks")
    hs.add_argument("seat")
    hs.add_argument("task", help="Its first message, like \"Wait for mail.\"")
    hs.add_argument("--harness", choices=("claude", "codex"), required=True)
    hs.add_argument("--cwd", default=os.curdir, help="The folder it works in (default: this one). Claude Code must already trust it")
    hs.add_argument("--model")
    hs.add_argument("--effort", help="Codex reasoning effort")
    hs.add_argument("--approval", help="Codex approval policy (default: on-request)")
    hs.add_argument("--sandbox", help="Codex sandbox (default: workspace-write)")
    hs.add_argument("--settings", type=json.loads, metavar="JSON", help="More Claude Code settings. Words after -- go to claude as they are")
    hs.add_argument("--tell", metavar="SEAT", help="Who gets a tz message when this seat needs a person (default: your seat)")
    hr = acts.add_parser("run", help="Wake the hosted seats until Ctrl-C. Starts itself again after a crash. One per fleet")
    hl = acts.add_parser("loop")  # what run starts and looks after. Nobody else calls it, so it has no help
    hl.add_argument("--by", type=int, required=True)
    for cmd in (hr, hl):
        cmd.add_argument("--poll", type=float, default=1.0, help="Seconds between looks (default: 1)")
        cmd.add_argument("--cap", type=int, default=50, help="Most wakes in any 24 hours for one seat (default: 50). Each is a paid turn")
    hr.add_argument("--tell", metavar="SEAT", help="Who gets a tz message when the wakes stop for good (default: your seat)")
    for name, text in (("open", "Open the session in this terminal"), ("stop", "Stop waking the seat, and close its Claude Code session. The conversation is kept")):
        acts.add_parser(name, help=text).add_argument("seat")
    for cmd in set(acts.choices.values()):
        cmd.add_argument("--fleet", "-f", default=argparse.SUPPRESS, help=_FLEET_HELP)  # not None: that would undo a -f given before the action
        cmd.add_argument("--home", default=argparse.SUPPRESS, help="Base fleets state directory")
    ho_.set_defaults(fn=lambda a: __import__("tz.runner.host", fromlist=["run_host"]).run_host(a))

    _add_hook_verbs(sub)

    ini = sub.add_parser("init", help="Zero-config workspace setup: files, hooks, plugin manifest, stand & invite")
    ini.add_argument("--dir", default=".", help="Workspace directory (default: .)")
    ini.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    ini.add_argument("--home", help="Base fleets state directory")
    ini.add_argument("--no-daemon", action="store_true", help="Write workspace files and invite without starting daemon")
    ini.add_argument("--remove", action="store_true", help="Undo tz init here: restore the files it changed, drop the ones it made")
    ini.add_argument("--verbose", "-v", action="store_true", help="Print everything init found and did: harness checks, join code, each file")
    ini.add_argument("--share", choices=("yes", "no"), help="Only this: add (yes) or take out (no) a note about tz in the repo's AGENTS.md and CLAUDE.md, so teammates' agents know of it. You commit it")
    ini.add_argument("--no-open", dest="show", action="store_false", help="Do not open mission control in a browser. Only the first init a person runs in a terminal opens it")
    ini.set_defaults(fn=_cmd_init)

    tl = sub.add_parser("telemetry", help="Anonymous daily usage counts, off unless you turn them on: status (what would be sent), on, or off. TZ_TELEMETRY=0 always wins")
    tl.add_argument("action", nargs="?", choices=("on", "off", "status"), default="status", help="Default: status")
    tl.set_defaults(fn=_cmd_telemetry)

    pr = sub.add_parser("prompts", help="Save what you type to agents here, on this machine only, so the next agent can pick up cut-off work. On from tz init, until tz prompts off")
    pr.add_argument("action", nargs="?", choices=("on", "off", "status", "show", "clear"), default="status", help="Default: status. clear deletes every saved message")
    pr.add_argument("seat", nargs="?", help="With show: only what was typed to this seat")
    pr.add_argument("--said", help="With on or off, from an agent: the person's answer, in their words")
    pr.add_argument("--json", action="store_true", help="JSON: one message a line for show")
    pr.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    pr.add_argument("--home", help="Base fleets state directory")
    pr.set_defaults(fn=_cmd_prompts)

    bd = sub.add_parser("board", help="Render single-source-of-truth markdown/JSON board from log")
    bd.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    bd.add_argument("--log", help="Direct path to log.jsonl")
    bd.add_argument("--home", help="Base fleets state directory")
    bd.add_argument("--json", action="store_true", help="Emit JSON")
    bd.add_argument("--update-file", help="Update <!-- tz:board:start --> markers in file")
    bd.set_defaults(fn=_cmd_board)

    bug = sub.add_parser("bug", help="Report what went wrong using tz to the fleet's dogfood log, as dogfood/<you>-<n>")
    bug.add_argument("text", nargs="+", help="What happened, in one line")
    bug.add_argument("--about", action="append", default=[], metavar="PATH", help="A file or topic it is about (repeatable)")
    bug.add_argument("--again", metavar="KEY", help="Report an existing bug again, which opens it again: dogfood/<seat>-<n>")
    bug.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    bug.add_argument("--home", help="Base fleets state directory")
    bug.set_defaults(fn=_cmd_bug)
    bugs = sub.add_parser("bugs", help="The dogfood board: open bugs, newest first. A fix cites one: tz done \"...\" --cites dogfood/<seat>-<n>")
    bugs.add_argument("--all", action="store_true", help="Also the fixed and closed ones")
    bugs.add_argument("--json", action="store_true", help="Emit JSON")
    bugs.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    bugs.add_argument("--home", help="Base fleets state directory")
    bugs.set_defaults(fn=_cmd_bugs)

    daily = sub.add_parser("dogfood", help="Print one UTC daily stats row per observed day")
    daily.add_argument("--log", help="Path to log.jsonl (default: the selected fleet)")
    daily.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    daily.add_argument("--home", help="Base fleets state directory")
    daily.set_defaults(fn=_cmd_dogfood)

    rp = sub.add_parser("stats", aliases=["report"], help="Lag, collisions and tokens from the log. --daily: one row per day")
    rp.add_argument("log", nargs="?", help="Path to log.jsonl or a fleet name (default: this repo's fleet)")
    rp.add_argument("--fleet", "-f", default=default_fleet, help=_FLEET_HELP)
    rp.add_argument("--home", help="Base fleets state directory")
    rp.add_argument("--since", help="Start of the window: 90m, 24h, 7d back from now, or an ISO time")
    rp.add_argument("--until", help="End of the window, same forms as --since")
    rp.add_argument("--json", action="store_true", help="Emit JSON")
    rp.add_argument("--daily", action="store_true", help="One JSON row per UTC day: warnings, clobbers, asks, answers, findings, joins")
    rp.set_defaults(fn=_cmd_stats)

    cs = sub.add_parser("check-agent", aliases=["check-seat"], help="Run the walled deterministic check agent")
    cs.add_argument("--list", required=True, help="JSON check definitions file")
    cs.add_argument("--ticket-file", required=True, help="Ticket file path")
    cs.add_argument("--socket", required=True, help="Unix socket path")
    cs.add_argument("--home", default=os.path.expanduser("~/tz/check"), help="Check agent work home")
    cs.add_argument("--repo", required=True, help="Bare git repo path")
    cs.add_argument("--cores", help="Optional CPU core list for taskset")
    cs.add_argument("--nice", type=int, default=10, help="Nice priority")
    cs.add_argument("--idle", type=float, default=60.0, help="Idle wait seconds")
    cs.add_argument("--timeout", type=float, default=3600.0, help="Per-check timeout seconds")
    cs.set_defaults(fn=_cmd_check_seat)

    lk = sub.add_parser("link", help="Keep SSH Unix-socket forward and remote agent alive")
    lk.add_argument("--host", required=True, help="SSH user@host")
    lk.add_argument("--remote-dir", required=True, help="Remote directory for forwarded socket")
    lk.add_argument("--socket", help="Local Unix socket path")
    lk.add_argument("--fleet", "-f", help="Fleet name (resolves local socket)")
    lk.add_argument("--home", help="Base fleets state directory")
    lk.add_argument("--ssh", default="ssh", help="SSH binary")
    lk.add_argument("far", nargs=argparse.REMAINDER, help="Remote command after --")
    lk.set_defaults(fn=_cmd_link)

    gh = sub.add_parser("git-hook", help="Install or emit event-driven post-commit head/* claims")
    gh.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
    gh.add_argument("--repo", default=".", help="Git repository or worktree path")
    gh.add_argument("--home", help="Base fleets state directory")
    gh.add_argument("--install", action="store_true", help="Install post-commit hook")
    gh.set_defaults(fn=_cmd_git_hook)

    def _add_client_flags(sp_cmd: argparse.ArgumentParser) -> None:
        sp_cmd.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
        sp_cmd.add_argument("--home", help="Base fleets state directory")
        sp_cmd.add_argument("--socket", help="Explicit Unix socket path")
        sp_cmd.add_argument("--ticket-file", help="Explicit ticket file")
        sp_cmd.add_argument("--jsonl", action="store_true", help="Compact 1-line JSONL output for UNIX piping")

    jn = sub.add_parser("join", help="Join a fleet from shell and cache the agent's credentials")
    jn.add_argument("code", nargs="?", metavar="code|folder|you@host:path|tzn://...", help="Leave it out to paste an invite or a code, which keeps it out of your shell's history. A one-time join code (xxxx-xxxx-xxxx), another clone of this repo on this machine, this repo on your other machine over your own SSH, or an invite from someone else's machine")
    _add_client_flags(jn)
    jn.set_defaults(fn=_cmd_join)

    fn = sub.add_parser("find", help="Search claims, tasks, messages, and commits (pipeable to `tz read`)")
    fn.add_argument("query", nargs="?", help="Optional BM25 full-text query")
    fn.add_argument("--kind", help="Filter by kind (decision, evidence, finding, question, task, msg)")
    fn.add_argument(
        "--key",
        help="Match an exact key (status/agent), or its descendants if the key is absent. "
        "Use finding/ for descendants, 'finding/*' to include the parent, "
        "or 'finding/dogfood-*' for a text prefix.",
    )
    fn.add_argument("--about", help="Filter by file/symbol scope overlap (e.g. src/auth/)")
    fn.add_argument("--agent", help="Filter by author/holder agent")
    fn.add_argument("--status", help="Filter task status")
    fn.add_argument("--since", type=int, default=0, help="Only events with seq > since")
    fn.add_argument("--limit", type=int, default=20, help="Max results")
    fn.add_argument("--sort", choices=("relevance", "recent"), default="relevance", help="recent: newest first (default: best match first)")
    _add_client_flags(fn)
    fn.set_defaults(fn=_cmd_find)

    qy = sub.add_parser("query", help="Ask the fleet log anything in SQL: one read-only table, log. No SQL prints what is in it")
    qy.add_argument("sql", nargs="*", help="One select over the table log (seq, t, kind, agent, task, session, key, body). Quote it")
    qy.add_argument("--since", default="14d", help="How far back to load: 14d (default), 36h, 90m, all, or a time like 2026-12-22T05:00")
    qy.add_argument("--limit", type=int, default=50, help="Rows to print (default 50)")
    qy.add_argument("--bytes", type=int, default=8000, help="Most output to print (default 8000)")
    qy.add_argument("--jsonl", action="store_true", help="One JSON object per row")
    qy.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
    qy.add_argument("--home", help="Base fleets state directory")
    qy.set_defaults(fn=_cmd_query)

    rd = sub.add_parser("read", help="Read full items by address (accepts addresses or `tz find --jsonl` on stdin!)")
    rd.add_argument("addresses", nargs="*", help="Item addresses (or pipe from stdin)")
    rd.add_argument("--offset", type=int, default=0, help="Byte/char offset for large values")
    rd.add_argument("--limit", type=int, default=65_536, help="Max bytes/chars")
    _add_client_flags(rd)
    rd.set_defaults(fn=_cmd_read)

    tk = sub.add_parser("take", help="Claim next ready task for this agent or role pool. Prints the attempt: pass it to tz finish --attempt")
    tk.add_argument("--input", action="append", default=[], help="KEY or KEY=REV: an input this work depends on. A bare KEY pins the current revision. The finish must still match it. Inputs an earlier attempt pinned come back pinned at their current revision (repeatable)")
    tk.add_argument("--wait", type=float, default=None, metavar="S", help="Stand ready: block up to S seconds until there is a task to take. Exit 1 when none came")
    _add_client_flags(tk)
    tk.set_defaults(fn=_cmd_take)

    of = sub.add_parser("offer", help="Offer a goal as a ready task. --to SEAT: that seat takes it (it waits while the seat is closed). No --to: any seat can tz take it")
    of.add_argument("goal", nargs="*", help="The goal, or - for stdin")
    of.add_argument("--file", help="Offer the text of this file")
    of.add_argument("--to", help="The one seat it is for")
    of.add_argument("--or-any", action="store_true", help="With --to: once that seat has been closed for 15 minutes, any seat may take it")
    of.add_argument("--key", help="Idempotency key: offering the same key again returns the same task")
    of.add_argument("--protect", action="store_true", help="Finishing needs the attempt from tz take, so a replaced worker cannot finish it")
    _add_client_flags(of)
    of.set_defaults(fn=_cmd_offer)

    nt = sub.add_parser("note", help="Update task status and live read/write file footprint")
    nt.add_argument("text", help="Short status line")
    nt.add_argument("--task", help="Explicit task address")
    nt.add_argument("--writes", action="append", default=[], help="File/symbol write scope (repeatable)")
    nt.add_argument("--reads", action="append", default=[], help="File/symbol read scope (repeatable)")
    nt.add_argument("--sha", help="Current git commit SHA")
    nt.add_argument("--input", action="append", default=[], help="KEY or KEY=REV: pin an input the finish must still match (repeatable)")
    nt.add_argument("--attempt", type=int, help="The attempt tz take printed")
    _add_client_flags(nt)
    nt.set_defaults(fn=_cmd_note)

    pb = sub.add_parser("publish", help="Publish a keyed claim/contract/question with optional CAS")
    pb.add_argument("body", help="Claim body string/JSON (or '-' for stdin)")
    pb.add_argument("--kind", default="evidence", choices=("evidence", "finding", "row", "decision", "question"))
    pb.add_argument("--priority", default="low", choices=("low", "high", "standing"))
    pb.add_argument("--key", help="Singleton topic key (auto-replaces prior claim on board)")
    pb.add_argument("--about", action="append", default=[], help="File/symbol scope (repeatable)")
    pb.add_argument("--cites", action="append", default=[], help="Cited address (repeatable)")
    pb.add_argument("--board", help="Optional private board name")
    pb.add_argument("--if-seq", type=int, help="Atomic CAS precondition seq")
    _add_client_flags(pb)
    pb.set_defaults(fn=_cmd_publish)

    sy = sub.add_parser("broadcast", help="Tell every active seat one thing, as plain messages from your seat. --all: every open seat")
    sy.add_argument("text", help="What to tell them")
    sy.add_argument("--all", dest="every", action="store_true", help="Every open seat that joined, not only those tz agents shows")
    _add_client_flags(sy)
    sy.set_defaults(fn=lambda a: __import__("tz.cli.broadcast", fromlist=["run_broadcast"]).run_broadcast(a, a.text, every=a.every))
    sd = sub.add_parser("send", help="Send a direct, role, task, or board message")
    sd.add_argument("to", help="Recipient (agent, or several as ana,ben; role, tz://.../task/tN, #board, or _tz to answer an ask the program sent)")
    sd.add_argument("body", nargs="?", help="Message text, or - for stdin")
    sd.add_argument("--file", help="Send the text of this file")
    sd.add_argument("--ask", action="store_true", help="Mark as owed question")
    sd.add_argument("--wake", action="store_true", help="Request immediate host wake")
    sd.add_argument("--re", help="The message this answers: m12, its tz:// address, or the ask's key (ask/bob/ann-1)")
    sd.add_argument("--key", help="Idempotency key: the same message again is sent once, another message under it is refused")
    sd.add_argument("--task", help="Link to this task's thread. The recipient stays the same")
    _add_client_flags(sd)
    sd.set_defaults(fn=_cmd_send)

    rv = sub.add_parser("recv", help="Read and acknowledge unread inbox message(s)")
    rv.add_argument("--board", help="Optional board filter")
    rv.add_argument("--wait", type=float, default=0.0, help="Long-poll wait seconds")
    rv.add_argument("--all", action="store_true", help="Drain all unread inbox messages in one call")
    rv.add_argument("--answered", action="store_true", help="Include messages that already have an answer")
    rv.add_argument("--limit", type=int, default=1, help="Max messages to receive (default: 1)")
    _add_client_flags(rv)
    rv.set_defaults(fn=_cmd_recv)

    cn = sub.add_parser("cancel", help="Cancel an open task, message, or withdraw a claim")
    cn.add_argument("item", help="Task/message/claim address (or task id/key)")
    _add_client_flags(cn)
    cn.set_defaults(fn=_cmd_cancel)

    fin = sub.add_parser("finish", help="Complete task and release write footprint leases")
    fin.add_argument("result", help="Task result summary")
    fin.add_argument("--task", help="Explicit task address")
    fin.add_argument("--sha", help="Result git commit SHA")
    fin.add_argument("--attempt", type=int, help="The attempt tz take printed. Refused once another take replaced it")
    fin.add_argument("--input", action="append", default=[], help="KEY=REV: an input this result was checked against, as tz take printed in pins. Refused if it changed (repeatable)")
    fin.add_argument("--request", help="Request id. A retry with the same id returns the saved result")
    _add_client_flags(fin)
    fin.set_defaults(fn=_cmd_finish)

    tls = sub.add_parser("tasks", help="List compact task rows")
    tls.add_argument("--all", action="store_true", help="Include completed/failed/cancelled tasks")
    tls.add_argument("--agent", help="Filter by agent")
    tls.add_argument("--status", help="Filter by status")
    _add_client_flags(tls)
    tls.set_defaults(fn=_cmd_tasks)

    gm = sub.add_parser("gym", help="Run CoordGym v2 3-scenario messy-horizon benchmark suite")
    gm.add_argument(
        "--scenario", default="all", choices=("all", "disjoint_noise", "hidden_coupling", "shift_handover", "same_work"),
        help="`all` is the first three. `same_work` runs only when named",
    )
    gm.add_argument("--harness", default="claude", choices=("claude", "codex", "pi"))
    gm.add_argument("--model", help="Optional model override")
    gm.add_argument("--timeout", type=float, default=180.0, help="Per-scenario timeout seconds")
    gm.add_argument("--out", help="Write JSON results summary to path")
    gm.set_defaults(fn=_cmd_gym)

    bn = sub.add_parser("bench", help="Run matched-budget multi-arm benchmark ablation")
    bn.add_argument("target", help="Harbor/CoordGym task or suite directory, or CoordGym scenario ('coordgym' / name)")
    bn.add_argument("--arms", default="all", help="Comma-separated arms: solo,native_subagents,blind_parallel,plain_chat,tz_collision, or 'all' for those five. Run only when named: shared_blind, pi_tz_ext (--harness pi only), native_subagents_tz")
    bn.add_argument("--subagent-tz", action="store_true", help="Give the native_subagents arm a shared scratch tz fleet: it runs as native_subagents_tz. Off by default")
    bn.add_argument("--harness", default="codex", choices=("codex", "pi", "claude", "script"), help="Agent harness (default: codex)")
    bn.add_argument("--model", help="Optional model override (default: gpt-5.4 for codex)")
    bn.add_argument("--budget", type=int, help="Optional equal_token_budget override")
    bn.add_argument("--strict-budget", action="store_true", help="Enforce strict budget cap on pass_within_budget")
    bn.add_argument("--timeout", type=float, default=240.0, help="Per-arm trial timeout seconds")
    bn.add_argument("--out", help="Write JSON scorecard to path")
    bn.add_argument("--json", action="store_true", help="Emit raw JSON scorecard only")
    bn.set_defaults(fn=_cmd_bench)

    lh = sub.add_parser("link-host", help="Internal: the far end of tz join you@host:path")
    lh.add_argument("path", nargs="?", default=".")
    lh.add_argument("--stream", action="store_true")
    lh.add_argument("--machine", default="")
    lh.add_argument("--as", dest="name", default="")
    lh.add_argument("--fleet", "-f")
    lh.add_argument("--home")
    lh.set_defaults(fn=_cmd_link_host)

    ss = sub.add_parser("stand-serve", help="Internal repo-scoped stand (CollisionRules, score on)")
    ss.add_argument("--fleet", "-f", required=True)
    ss.add_argument("--home")
    ss.add_argument("--grace", type=float, default=120.0)
    ss.add_argument("--idle", type=float, default=900.0)
    ss.set_defaults(fn=_cmd_stand_serve)

    def _world_flags(cmd: argparse.ArgumentParser) -> None:
        cmd.add_argument("--fleet", "-f", default=None, help=_FLEET_HELP)
        cmd.add_argument("--home", help="Base fleets state directory")

    wd = sub.add_parser("world", help="Same as a bare tz: the banner and the fleet screen on a terminal, the JSON snapshot when piped")
    _world_flags(wd)
    wd.add_argument("--no-anim", action="store_true", help=argparse.SUPPRESS)
    wd.add_argument("--agent", action="store_true", help="Emit the compact agent snapshot")
    wd.add_argument("--all", action="store_true", help="On a terminal, print the long view: every claim, contract and event, as before the calm screen")
    view = wd.add_mutually_exclusive_group()
    view.add_argument("--screen", action="store_true", help="Print the fleet screen as plain text: work, asks, handbacks, log. Joins nothing and moves no cursor")
    view.add_argument("--pr", metavar="URL", help="Read a GitHub PR via gh and show local tasks and notes for that revision. No cursor change")
    wd.add_argument("--json", action="store_true", help="Emit the compact agent snapshot")
    wd.set_defaults(fn=_cmd_world)

    cl = sub.add_parser("claim", help="Auto-join and take a TTL lease on a path or topic; any tz call from the agent renews it")
    cl.add_argument("target")
    cl.add_argument("--ttl", type=float, default=None, help="Seconds the lease lives with no call from this agent (default: the policy of the scope, else 120)")
    cl.add_argument("intent", nargs="*", default=[], help="More paths that exist, then one quoted intent")
    _world_flags(cl)
    cl.add_argument("--block", "--exclusive", dest="block", action="store_true", help="Same as --mode exclusive")
    cl.add_argument("--solo", action="store_true", help="Take nothing and exit 3 while another seat holds any of the files, as the edit hook does")
    cl.add_argument("--wait", type=float, default=None, metavar="SECONDS", help="While another seat is in the way, wait up to this long (600 at most) and take the claim the moment it can be had. Exit 3 with nothing taken if it could not. A plain claim waits until nobody else holds the file")
    cl.add_argument("--mode", choices=("advisory", "exclusive", "quota"), default=None, help="advisory warns on overlap, exclusive refuses it, quota admits up to the scope's capacity (default: the fleet's policy for the scope, else advisory)")
    cl.add_argument("--capacity", type=int, default=None, help="With --mode quota and no fleet policy: how many agents may hold the scope at once (default 1). A later caller can only ask for less")
    cl.add_argument("--request-id", default=None, help="A key for safe retries: the same id returns the same live grant")
    cl.add_argument("--depends-on", action="append", default=[], metavar="PATH[=ETAG]", help="A file this work is built on, at the version it has now. PATH=ETAG names another version. The claim warns when that input has moved, and a later tz done on it mails you. Repeatable")
    cl.set_defaults(fn=_cmd_claim)

    pu = sub.add_parser("put", help="Upsert a keyed claim; kind and priority follow the key prefix")
    pu.add_argument("key")
    pu.add_argument("fact", nargs="*", help="The text, or - for stdin")
    pu.add_argument("--file", help="Store the text of this file")
    pu.add_argument("--notify", action="append", help="Message the named agent about it (repeatable, or a comma list). It is plain mail, read at their next brief; on a handback/ key the named agents are woken. handback/ and proposal/ keys tell the fleet captains unasked, as plain mail; --notify none turns that off")
    pu.add_argument("--about", action="append", metavar="PATH", help="A file this is about. Repeatable. none means no file (a file of that name is ./none). Without it a contract/ or rule/ key keeps the files of its last version, and any other record names the files git shows as changed")
    pu.add_argument("--if-seq", type=int)
    pu.add_argument("--kind", choices=("evidence", "finding", "row", "decision", "question"))
    pu.add_argument("--priority", choices=("low", "high", "standing"))
    pu.add_argument("--cites", action="append", help="Address this rests on (repeatable). A finding needs one")
    _world_flags(pu)
    pu.set_defaults(fn=_cmd_put)

    ag = sub.add_parser("agents", help="One row per seat: when it last acted, events it has not been told, unread mail, asks it owes, claims and tasks it holds")
    _world_flags(ag)
    ag.add_argument("--all", dest="every", action="store_true", help="Every seat, not only those active in the last day or with work waiting")
    ag.add_argument("--tree", action="store_true", help="Who started whom, with each seat's harness, model, worktree, branch and plan from its card")
    ag.add_argument("--json", action="store_true")
    ag.set_defaults(fn=lambda a: __import__("tz.cli.agents", fromlist=["run_agents"]).run_agents(a.fleet, a.home, every=a.every, json_out=a.json, as_tree=a.tree))
    hd = sub.add_parser("heard", help="Who has been told the current direction, who has claimed or finished something since, and who still works without it. Exit 0 when no agent holds a file without having been told, else 1")
    _world_flags(hd)
    hd.add_argument("--wait", type=float, metavar="SECS", help="Look until exit 0 would be true, at most this long")
    hd.add_argument("--settled", action="store_true", help="Also ask that no file is still held from before its holder was told: the work of the old direction is over")
    hd.add_argument("--finished", action="store_true", help="Also list the files that were finished under an earlier direction, and ask that none is left. Claiming and finishing one again clears it")
    hd.add_argument("--json", action="store_true")
    hd.set_defaults(fn=lambda a: __import__("tz.cli.heard", fromlist=["run_heard"]).run_heard(a.fleet, a.home, wait=a.wait, settled=a.settled, done=a.finished, json_out=a.json))
    al = sub.add_parser("alive", help="Before you take over a seat's work: may it still be running? Exit 0 if a named seat is active, quiet or a cloud thread (do not take over: tz ask it), 1 if every one is closed, gone (its window's process has ended) or not in the fleet")
    _world_flags(al)
    al.add_argument("names", nargs="+", metavar="SEAT", help="Seats to check")
    al.add_argument("--json", action="store_true")
    al.set_defaults(fn=lambda a: __import__("tz.cli.agents", fromlist=["run_alive"]).run_alive(a.fleet, a.home, a.names, json_out=a.json))
    th = sub.add_parser("thread", help="Register a thread tz cannot see run (a cloud session, a project thread with no tz), so other seats see its work. tz agents and tz live list it on harness cloud")
    _world_flags(th)
    th.add_argument("action", nargs="?", choices=("list", "add", "done", "folder"), default="list", help="list (default), add NAME key=value... (sets fields; key= drops one), done NAME, or folder NAME (writes the thread as files under .tz/threads/NAME/, a view of the log that changes nothing)")
    th.add_argument("name", nargs="?", default=None, help="The thread's name, such as homepage")
    th.add_argument("sets", nargs="*", metavar="key=value", help='Fields: title="..." branch=... touches=src/area/ pr=<url> plan="..."')
    th.add_argument("--json", action="store_true")
    th.add_argument("--out", default=None, metavar="DIR", help="With folder: write the files in DIR, which must be new, empty or this thread's folder already")
    th.set_defaults(fn=lambda a: __import__("tz.cli.threads", fromlist=["run_thread"]).run_thread(a.fleet, a.home, a.action, a.name, a.sets, json_out=a.json, into=a.out))
    la = sub.add_parser("launch", help="Show recent seats, local PID hints, plans and outstanding asks. Starts nothing")
    _world_flags(la)
    la.set_defaults(fn=lambda a: __import__("tz.cli.launch", fromlist=["run_launch"]).run_launch(a.fleet, a.home))
    li = sub.add_parser("live", help="The fleet screen, kept current: seats as a tree, trends for the last hour, holds, asks and a log you can filter. Keys: q f c t a. Piped, --once or TERM=dumb: one frame")
    _world_flags(li)
    li.add_argument("--filter", default="", metavar="TEXT", help="Start with this log filter: seat=<name>, kind=claim,ask (any of claim overlap ask done put msg task join refused commit), other words match the text")
    li.add_argument("--all", dest="every", action="store_true", help="Every seat, not only those that acted in the last hour")
    li.add_argument("-n", "--every", dest="every_s", type=lambda v: __import__("tz.cli.live", fromlist=["seconds"]).seconds(v), default=2.0, metavar="SECONDS", help="Seconds between redraws, 0.2 to 3600 (default 2)")
    li.add_argument("--once", action="store_true", help="Print one frame and stop, also on a terminal")
    li.add_argument("--focus", action="store_true", help="Review blockers and offer, accept or hand off tasks. Enter refreshes; piped or --once is read-only")
    li.set_defaults(fn=lambda a: __import__("tz.cli.focus", fromlist=["run"]).run(a) if a.focus else __import__("tz.cli.live", fromlist=["run_live"]).run_live(a.fleet, a.home, every_s=a.every_s, text=a.filter, all_seats=a.every, once=a.once))
    fl = sub.add_parser("fleet", help="The fleet as a page in your browser, on this computer only: what changed, what needs you, each project with its coordinator and threads. It sends nothing until you review a request and click send. --demo: a made-up fleet to look around in")
    _world_flags(fl)
    fl.add_argument("--demo", action="store_true", help="Open a made-up fleet. Nothing in it reaches a real agent")
    fl.add_argument("--port", type=int, default=None, metavar="N", help="Loopback port (default: a new one at each start, or 8831 with --demo). With it the page runs until you stop it, also with no terminal")
    fl.add_argument("--me", default=None, metavar="NAME", help="The seat name you send as and get replies under (default: your login name)")
    fl.add_argument("--ask", action="append", default=[], metavar="SEAT", help="Only these seats can be asked from the page. Repeat for more (default: every agent)")
    fl.add_argument("--no-open", dest="show", action="store_false", help="Print the address and do not open a browser")
    fl.add_argument("--stop", action="store_true", help="Stop the page that runs in the background, from setup or from tz fleet with no terminal")
    fl.add_argument("action", nargs="?", choices=("merge",), help="merge OTHER: bring another fleet's records into this one, keeping its log as a copy. Run it on the machine that writes this fleet's log")
    fl.add_argument("source", nargs="?", metavar="OTHER", help="With merge: the other fleet's name, folder or log.jsonl")
    fl.add_argument("--dry-run", action="store_true", help="With merge: print what would land and write nothing")
    fl.add_argument("--json", action="store_true", help="With merge: one JSON object")
    fl.set_defaults(fn=lambda a: __import__("tz.cli.fleetmerge", fromlist=["main_merge"]).main_merge(a) if a.action else _cmd_fleet(a))
    hi = sub.add_parser("history", help="What landed, newest first, one lane per seat, like git log for the fleet. Give paths to see what happened to those files")
    _world_flags(hi)
    hi.add_argument("paths", nargs="*", metavar="PATH", help="Files or folders: show their claims, releases and done records")
    hi.add_argument("--seat", default="", help="Only this seat, matched by its start")
    hi.add_argument("--since", type=lambda v: __import__("tz.cli.history", fromlist=["since_seconds"]).since_seconds(v), default=None, metavar="SPAN", help="Only this recent: 30m, 6h, 2d or 1w")
    hi.add_argument("-n", type=int, default=30, metavar="N", help="Rows to show, newest first (default 30)")
    hi.add_argument("--all", dest="every", action="store_true", help="Also claims, asks, puts, messages and joins, not only what landed")
    hi.add_argument("--jsonl", action="store_true", help="One JSON object a row, for scripts")
    hi.set_defaults(fn=lambda a: __import__("tz.cli.history", fromlist=["run_history"]).run_history(a.fleet, a.home, a.paths, seat=a.seat, since_s=a.since, limit=a.n, every=a.every, jsonl=a.jsonl))
    for verb, text in (("leave", "Close this seat: you are done here. Asks it owes go back to the asker. Your next tz call brings it back"), ("close", "Close another seat whose session is over. Takes the steer right: a captain, or any seat on a fleet tz started on its own")):
        lv = sub.add_parser(verb, help=text)
        _world_flags(lv)
        if verb == "close":
            lv.add_argument("seat", help="The seat to close, as tz agents --all names it")
        lv.add_argument("why", nargs="?", default="", help="Why, in a few words. Askers and tz agents --all show it")
        lv.add_argument("--json", action="store_true")
        lv.set_defaults(fn=lambda a: __import__("tz.cli.agents", fromlist=["run_leave"]).run_leave(a.fleet, a.home, getattr(a, "seat", None), a.why, json_out=a.json))
    me = sub.add_parser("me", help="Print this seat's card: harness, model, parent, worktree, branch, plan. tz me key=value sets a field, any key is allowed")
    _world_flags(me)
    me.add_argument("sets", nargs="*", metavar="key=value", help='A field to set, such as model=<model id>, plan="what you are doing" or touches=src/area/. key= drops it')
    me.add_argument("--json", action="store_true")
    me.set_defaults(fn=lambda a: __import__("tz.cli.cards", fromlist=["run_me"]).run_me(a.fleet, a.home, a.sets, json_out=a.json))
    bf = sub.add_parser("brief", help="Ready offers for this agent, unread mail, news, overlaps and lapsed claims")
    bf.add_argument("--keep", action="store_true", help="Do not move the cursor: the next brief shows the same news")
    bf.add_argument("--all", action="store_true", help="Print every news line. By default the text brief shows the newest 12")
    bf.add_argument("--json", action="store_true")
    bf.add_argument("--invited", action="store_true", help="Print what invited machines and cloud sessions wrote, which the brief only counts")
    _world_flags(bf)
    bf.set_defaults(fn=_cmd_brief)

    st = sub.add_parser("steer", help="Change direction. Every seat reads it first in tz brief and in .tz/brief.md")
    st.add_argument("text", nargs="*", help="The direction, or - for stdin")
    st.add_argument("--about", action="append", metavar="PATH", help="A file or folder the direction is about. When one changes, tz brief says so under the direction. A file named in the text counts without this (repeatable)")
    st.add_argument("--accept", metavar="SEAT", help="Steer with the proposal that seat stored when it could not steer (captains only)")
    st.add_argument("--answer", metavar="HANDOFF", help="This settles the decision that handoff asked for, e.g. handoff/claude-a")
    st.add_argument("--redo", action="store_true", help="Offer each finished file that used what this changes as a task, once, for free agents to take (at most 20 at a time). Work that never said what it used counts. Off by default: agents that take one spend tokens on it")
    _world_flags(st)
    st.set_defaults(fn=_cmd_steer, steer_parser=st)

    ho = sub.add_parser("handoff", help="Stop here so another seat, on any harness, can start from tz brief")
    ho.add_argument("next", nargs="+", help="What the next seat does first, or - for stdin")
    ho.add_argument("--left", action="append", help="Something still to do (repeatable)")
    ho.add_argument("--ask", help="A decision only someone else can make. The next seat is told to stop until it is answered")
    ho.add_argument("--decider", help="Who decides. Only their tz steer --answer settles it")
    ho.add_argument("--made", action="append", help="A file you produced, pinned by SHA-256 (repeatable)")
    ho.add_argument("--used", action="append", help="A file you relied on, pinned by SHA-256 (repeatable)")
    _world_flags(ho)
    ho.set_defaults(fn=_cmd_handoff)

    sb = sub.add_parser("sub", help="Set the paths and key prefixes this agent wants news about")
    sb.add_argument("--about", action="append", help="A path or folder (repeatable)")
    sb.add_argument("--key", action="append", help="A key prefix like contract/api (repeatable)")
    sb.add_argument("--clear", action="store_true", help="Drop the filter: all news again")
    _world_flags(sb)
    sb.set_defaults(fn=_cmd_sub)

    rn = sub.add_parser("renew", help="Keep this agent's live leases; --ttl sets a longer life for a long run")
    rn.add_argument("--ttl", type=float, default=None, help="New seconds of life with no call from this agent")
    _world_flags(rn)
    rn.set_defaults(fn=_cmd_renew)

    gt = sub.add_parser("get", help="Read what is stored under a key, a key prefix or a file path. With no target: list the stored keys")
    gt.add_argument("target", nargs="?", help="A key (contract/jwt), a prefix (note/), a path (src/auth.py) or a word to search for")
    gt.add_argument("--about", help="Only what is about this file or folder, alone or beside a key. Never a word search")
    gt.add_argument("--full", action="store_true")
    gt.add_argument("--jsonl", action="store_true")
    gt.add_argument("--raw", action="store_true", help="Print one key's stored value exactly, nothing else. Exit 1 if the key is missing or the target is a prefix")
    _world_flags(gt)
    gt.set_defaults(fn=_cmd_get)

    ak = sub.add_parser("ask", help="Ask an agent or ask about a path. The agent reads it with tz recv and answers with tz send <you> \"...\"; you read the answer with tz recv")
    ak.add_argument("target")
    ak.add_argument("question", nargs="*", help="The question, or - for stdin")
    ak.add_argument("--file", help="Ask the text of this file")
    ak.add_argument("--task", help="Link the ask to this task's thread")
    ak.add_argument("--kind", help="What a yes allows: push, merge, local, deploy, release, spend or choice")
    ak.add_argument("--recommend", help="The option you recommend, in one line")
    ak.add_argument("--undo", help="How the step is undone, in one line. Leave it out when it cannot be")
    ak.add_argument("--title", help="For a person: the question or action in plain words, at most 80 characters, with no path, commit or record key")
    ak.add_argument("--waits", help="For a person: what waits until they answer, in one line")
    _world_flags(ak)
    ak.set_defaults(fn=_cmd_ask)

    wt = sub.add_parser("wait", help="Block until a matching key changes seq, any key under a prefix (rules/) changes, or a path lease is released")
    wt.add_argument("topic", nargs="?")
    wt.add_argument("--mail", action="store_true", help="Block until this seat gets watch mail, an ask it owes, a handback that names it, or mail another seat wrote to it by name. Run it in the background before you end a turn. Works when the daemon socket is blocked")
    wt.add_argument("--all", action="store_true", help="With --mail: wake on broadcasts too")
    wt.add_argument("--parent", type=int, default=None, metavar="PID", help="With --mail: stop once this process is gone, and leave the mail unread. For a plugin whose host may be killed")
    kinds = wt.add_mutually_exclusive_group()
    kinds.add_argument("--scope", action="store_const", dest="wait_kind", const="free", help="Wait for a claim: until every other holder has left, or a quota has a free place")
    kinds.add_argument("--key", action="store_const", dest="wait_kind", const="changed", help="Wait for a key to change")
    wt.add_argument("--alone", action="store_true", help="With --scope: wait until every other holder has left, on a quota too. For a claim with --solo or --mode exclusive")
    wt.add_argument("--timeout", type=_seconds, default=None, metavar="S|SPAN", help="Seconds, or a length like 90s, 30m or 3h: 0 to 600 seconds (default: 30). With --mail: up to 43200, or 12h (default: 43200)")
    wt.add_argument("--since", type=int, default=None, metavar="SEQ", help="Wake on a change after this seq, not only after now. A prefix wait (rules/) prints 'ok wait KEY SEQ'; pass that SEQ back so a loop misses nothing. With --for: only keys written after SEQ count")
    wt.add_argument("--for", dest="names", metavar="A,B,C", help="With a prefix (rep/17/): block until every name has a key under it, rep/17/a and so on. Prints 'ok wait rep/17/ SEQ'. Exit 1 on timeout names who is missing")
    wt.add_argument("--value", metavar="TEXT", help="With --for: each key must equal TEXT, for example clean")
    _world_flags(wt)
    wt.set_defaults(fn=_cmd_wait)

    wc = sub.add_parser("watch", help="Get one tz mail when a PR merges, checks finish, a key is written or a time comes")
    wc.add_argument("id", nargs="?", help="A name for this watch. With no id: list yours")
    wc.add_argument("spec", nargs="?", help='Or give the whole thing as JSON: \'{"when": {"pr": "o/r#70", "is": "merged"}, "until": "2026-12-22T09:00"}\'')
    wc.add_argument("--pr", metavar="O/R#N", help="A GitHub PR, with --is or --checks")
    wc.add_argument("--is", dest="is_", choices=("merged", "closed", "open"), help="With --pr: fire when it is this")
    wc.add_argument("--checks", action="store_true", help="With --pr: fire when every check has finished")
    wc.add_argument("--key", metavar="PREFIX", help="Fire when another seat writes a key under this prefix, like handback/")
    wc.add_argument("--at", metavar="ISO", help="Fire at this time, like 2026-12-20T09:00 (no zone is local time)")
    wc.add_argument("--every", metavar="SPAN", help="Fire each time this passes: 30m, 1h, 1d. Cancel it to stop")
    wc.add_argument("--until", metavar="ISO|SPAN", help="Give up then, like 6h or an ISO time (default: 24h)")
    wc.add_argument("--wake", action="store_true", help="Ask for a wake with the mail. Needs a wake driver on your seat")
    wc.add_argument("--for", dest="for_", metavar="SEAT", help="Mail this seat instead of you, and tell it now. Hand an asker a watch instead of a promise. It stays yours to cancel")
    wc.add_argument("--cancel", metavar="ID", help="Cancel one of yours")
    wc.add_argument("--run", action="store_true", help="Run the relay as seat watch. One per fleet")
    wc.add_argument("--poll", type=float, default=60.0, help="With --run: seconds between passes (default: 60)")
    wc.add_argument("--once", action="store_true", help="With --run: one pass, then exit")
    wc.add_argument("--gh", default="gh", help=argparse.SUPPRESS)
    _world_flags(wc)
    wc.set_defaults(fn=_cmd_watch)

    dn = sub.add_parser("done", help="Record HEAD, release your claims, finish a held task. tz done <key> withdraws one key, tz done <path> releases one claim")
    dn.add_argument("summary", nargs="*", default=[], metavar="[path ...] [summary]", help="Paths or a key first: only those are released. With no path, every claim you hold is. Then what you did, in quotes")
    dn.add_argument("--etag", default=None, help="With one path: name the version you made (default: the file's sha256)")
    dn.add_argument("--produces", action="append", default=[], metavar="SCOPE", help="With one path: another scope this work also sets to that version. Repeatable")
    dn.add_argument("--cites", action="append", default=[], metavar="ADDRESS", help="A record this work acted on, such as the tz:// revision a notice or the brief named. Kept on done/<you>. Repeatable")
    dn.add_argument("--used", action="append", metavar="WORDS", help="The words of the direction this work used, or none. When that sentence changes, tz lists the work to be checked, and otherwise leaves it alone. Repeatable")
    _world_flags(dn)
    dn.set_defaults(fn=_cmd_done)

    wt = sub.add_parser("wt", help="Worktrees of this repo: behind main, merged, uncommitted. sync brings them to the latest main, retire removes merged ones")
    wt.add_argument("action", nargs="?", choices=("list", "sync", "retire"), default="list", help="list (default), sync (fetch, fast-forward main, rebase this worktree if never pushed) or retire")
    wt.add_argument("paths", nargs="*", help="retire: worktree folders to remove. Each must be merged and have nothing uncommitted")
    wt.add_argument("--merged", action="store_true", help="retire: every clean merged worktree. Retire your own, ask before a sweep")
    wt.add_argument("--unmerged", action="store_true", help="retire: also a named clean worktree whose branch has not merged. The branch keeps every commit")
    wt.add_argument("--moved", action="store_true", help="retire: unregister worktrees moved by hand (a .trash folder) or deleted. Their files stay")
    wt.add_argument("--all", action="store_true", help="Every worktree of every repo in the folder that holds this one. With sync: the human's sweep")
    wt.add_argument("--json", action="store_true", help="list: one JSON object")
    wt.set_defaults(fn=_cmd_wt)
    dr = sub.add_parser("doctor", help="Show the fleet the cli, hook and MCP each use, the daemon, machine checks, and what init would change")
    _world_flags(dr)
    dr.add_argument("--prune", action="store_true", help="Move fleet folders whose repo is gone or moved, quiet for a week, to <home>-trash. Nothing is deleted")
    dr.set_defaults(fn=lambda a: __import__("tz.cli.output", fromlist=["run_doctor"]).run_doctor(a.fleet, a.home, prune=a.prune))
    op = sub.add_parser("optimize", help="Inspect and fix fleet friction from the log: dead sh<pid> seats, stale pinned notes, overlap hotspots, and TTL lapses")
    _world_flags(op)
    op.add_argument("--apply", action="store_true", help="Close dead sh<pid> seats, withdraw superseded/orphaned keys, and apply recommended file:// TTL policy")
    op.add_argument("--json", action="store_true", help="Emit JSON report")
    op.set_defaults(fn=lambda a: __import__("tz.cli.optimize", fromlist=["run_optimize"]).run_optimize(a.fleet, a.home, apply=a.apply, json_out=a.json))
    hd = sub.add_parser("head", help="Print seq:hash, the name of the log's whole history. --at checks a stamp from a reply")
    _world_flags(hd)
    hd.add_argument("--at", metavar="SEQ:HASH", help="The `at` value of a reply. Exit 0 if this log still holds that history, 1 if it has not reached that seq, 2 if it differs")
    hd.set_defaults(fn=lambda a: __import__("tz.cli.output", fromlist=["run_head"]).run_head(a.fleet, a.home, a.at))
    vf = sub.add_parser("verify", help="Check that each record was signed by the seat that wrote it and is unchanged. --export writes receipts, AAT or OpenTelemetry")
    _world_flags(vf)
    vf.add_argument("--since", type=int, default=0, metavar="SEQ", help="Check signatures, or export records, only after this seq (hashes are always checked)")
    vf.add_argument("--export", choices=("receipts", "checkpoint", "keys", "aat", "otlp"), help="receipts: noa.receipt/0.1 JSONL (IETF SCITT agent receipts draft). checkpoint: signed head. keys: JWK Set. aat: Agent Audit Trail JSONL (IETF draft). otlp: OpenTelemetry OTLP/JSON spans")
    vf.add_argument("--out", metavar="FILE", help="With --export: write to FILE instead of stdout")
    vf.add_argument("--json", action="store_true", help="One JSON object with every check")
    vf.set_defaults(fn=lambda a: __import__("tz.cli.verify", fromlist=["run_verify"]).run_verify(a.fleet, a.home, a.since, a.export, a.out, a.json))
    na_ = sub.add_parser("narrate", help="Post a plain summary of what the fleet did since the last one (status/digest). Runs Claude on your subscription, never an API key")
    _world_flags(na_)
    na_.add_argument("--every", type=float, default=0, help="Seconds between runs; 0 runs once (try 900)")
    na_.add_argument("--model", default="haiku", help="Claude model to ask (default haiku)")
    na_.add_argument("--hours", type=float, default=24, help="How far back the first summary looks (default 24)")
    na_.add_argument("--least", type=int, default=5, help="Skip the run when fewer new events than this (default 5)")
    na_.add_argument("--dry-run", action="store_true", help="Print the prompt and stop. Nothing is sent to Claude or posted")
    na_.set_defaults(
        fn=lambda a: __import__("tz.runner.narrate", fromlist=["run"]).run(
            a.fleet or __import__("tz.daemon.autostart", fromlist=["resolve_repo_fleet"]).resolve_repo_fleet()[0],
            every=a.every, model=a.model, hours=a.hours, least=a.least, dry=a.dry_run, home=a.home,
        )
    )
    hp = sub.add_parser("help", help="Show this list. --all adds setup, tasks, plumbing and bench verbs. tz help <verb>: that verb's help")
    hp.add_argument("verb", nargs="?", help="Show the help of this verb, same as tz <verb> -h")
    hp.add_argument("--all", action="store_true", help="Every verb")

    sc = sub.add_parser("scratch", help="Make a throwaway fleet home and print its exports for eval, or run a command in it: tz scratch [DIR] -- CMD")
    sc.add_argument("--fleet", "-f", default="scratch", help="Fleet name inside the scratch home (default scratch)")
    sc.add_argument("rest", nargs=argparse.REMAINDER, metavar="[DIR] [-- CMD ...]", help="Folder to use (default: a new temp folder), then a command to run in it")
    sc.set_defaults(fn=lambda a: __import__("tz.runner.scratch", fromlist=["run_scratch"]).run_scratch(a.rest, a.fleet))

    at = sub.add_parser("audit-tasks", help="Run every audit gate on mined benchmark task bundles")
    at.add_argument("path", help="Task directory (with task.toml) or suite folder of tasks")
    at.add_argument("--schema-only", action="store_true", help="Check Gates 1-2 only (skip shell execution). Exit 0 when both pass; the task is not admitted, since Gates 3-6 did not run")
    at.add_argument("--json", action="store_true", help="Emit JSON report")
    at.set_defaults(
        fn=lambda a: __import__("tz.gym.audit_tasks", fromlist=["main"]).main(
            [a.path, *(["--schema-only"] if a.schema_only else []), *(["--json"] if a.json else [])]
        )
    )

    from .cli.output import polish_help

    return polish_help(p)


def main(argv: list[str] | None = None) -> int:
    """Run the CLI. A closed stdout (`tz find | head`) ends quietly with 141, like any Unix filter."""
    for name in ("stdout", "stderr"):  # `tz world >&-` starts Python with no stream at all
        if getattr(sys, name) is None:
            setattr(sys, name, open(os.devnull, "w", encoding="utf-8"))
    for stream in (sys.stdout, sys.stderr):  # tz prints JSON and a few non-ASCII marks; a C or Latin-1 locale must not crash it
        if (getattr(stream, "encoding", None) or "").lower().replace("-", "") != "utf8" and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    try:
        os.getcwd()
    except FileNotFoundError:  # every verb reads paths and the repo from here, so none can run; say so once, not as a crash per verb
        given = list(sys.argv[1:] if argv is None else argv)
        if not {"hook", "-h", "--help", "--version"} & set(given):  # a hook runs as before: quiet and 0, but --block still denies
            print("tz: the folder you are in was deleted, so tz cannot tell which repo or file you mean. Try: cd ~, or any folder that exists", file=sys.stderr)
            return 2
    try:
        try:
            code = _main(argv)
        finally:  # argparse leaves through SystemExit on --help, so flush on every way out
            sys.stdout.flush()
        return code
    except BrokenPipeError:
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())  # so the exit flush cannot raise again
        except (OSError, ValueError):
            pass
        return 141


def _stamp(at: str) -> None:
    """Print the log position a view was read at. Check it later: tz head --at <it>. Not when stderr is merged into a
    piped stdout: there it would break the JSON or text a script reads."""
    from .cli.output import merged_pipe

    if merged_pipe():
        return
    try:
        print(f"at: {at}", file=sys.stderr, flush=True)
    except OSError:  # the reader left (tz get k 2>&1 | grep -q x). The view was served, so its exit code stands
        try:
            os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stderr.fileno())  # so the exit flush cannot fail and turn 0 into 120
        except (OSError, ValueError):
            pass


_HEARS_DIRECTION = frozenset({"done", "claim", "renew", "send", "ask", "put", "me", "brief"})  # what an agent runs while it works


def _say_direction(args: argparse.Namespace) -> None:
    """After a command a session runs while it works: one line on stderr for a direction that landed since the session
    last heard one. The edit hook and the stop share the marker, so it is said once. `tz brief` shows the direction
    itself, so there the marker only moves. Outside a harness session, or when anything fails, nothing is printed."""
    try:
        import contextlib

        from .daemon.paths import session_id

        if not (session := session_id()) or (args.cmd != "brief" and any(getattr(args, flag, False) for flag in ("json", "jsonl", "raw"))):
            return  # output a program reads is left alone, and the direction waits for the next plain command
        from .cli.verbs import _held_agent
        from .daemon.autostart import resolve_repo_fleet
        from .hooks.install import codex_skips, direction_news

        home = getattr(args, "home", None)
        fleet = resolve_repo_fleet(fleet=getattr(args, "fleet", None), root_needed=False)[0]  # as the command itself found it
        with contextlib.suppress(Exception):  # a fault here does not cost the session its direction
            if skipped := codex_skips(home, always=args.cmd == "brief"):
                sys.stdout.flush()
                print(skipped, file=sys.stderr, flush=True)
        news = direction_news(fleet, home, session, os.environ.get("TZ_AGENT") or _held_agent(fleet, home), brief=args.cmd == "brief")
        if news and args.cmd != "brief":
            sys.stdout.flush()
            print(news, file=sys.stderr, flush=True)
    except Exception:
        pass


def _main(argv: list[str] | None = None) -> int:
    effective = list(sys.argv[1:] if argv is None else argv)
    if (odd := next((a for a in effective if any(0xDC80 <= ord(c) <= 0xDCFF for c in a)), None)) is not None:
        from .cli.output import fail

        # the name came in as raw bytes this locale cannot read; stored that way it would never meet the same file claimed from a UTF-8 shell
        verb, show = (effective[0] if not effective[0].startswith("-") else "world"), lambda a: a.encode("utf-8", "backslashreplace").decode()  # noqa: E731
        try:
            real = [os.fsencode(a).decode("utf-8") for a in (odd, *effective[:2])]
        except UnicodeDecodeError:  # no locale reads these bytes, so no setting helps
            return fail(verb, f"{show(odd)} is not UTF-8, and tz keeps names and text as UTF-8", "give it as UTF-8 (rename the file if it is a file), then run this again")
        return fail(verb, f"this shell's locale cannot read {real[0]!r}", "PYTHONUTF8=1 tz " + " ".join(real[1:]) + " ...")
    if not effective:
        effective = ["world"]
    elif effective[0].startswith("-") and effective[0] not in ("-h", "--help", "--version"):
        effective = ["world", *effective]
    # the two verbs a harness runs on its own get a parser of their own; asking for help still reads the whole table
    parser = _hook_parser() if effective[0] in ("hook", "peek") and not {"-h", "--help"} & set(effective) else build_parser()
    from .cli.output import did_you_mean, flag_misuse

    if (miss := did_you_mean(parser, effective)) is not None or (miss := flag_misuse(effective)) is not None:
        return miss
    if effective[0] == "note" and "-h" not in effective and "--help" not in effective:
        from .cli.output import note_misuse

        if (misuse := note_misuse(parser, effective)) is not None:
            return misuse
    args = parser.parse_args(effective)
    from .cli.output import fail, warn_new_fleet
    from .telemetry import record

    try:
        from .cli import member

        if args.cmd not in member.HERE and (guest := member.net_link(getattr(args, "fleet", None), getattr(args, "home", None))):
            record(args.cmd, agent=os.environ.get("TZ_AGENT"), fleet=guest[0])
            return member.run(args, parser, *guest)
        if args.cmd in _RESOLVE_FLEET:
            _resolve_fleet(args)
        # Anonymous daily counts (docs/TELEMETRY.md): the verb, never its arguments. Names only add to local distinct counts
        record(args.cmd, agent=os.environ.get("TZ_AGENT"), fleet=getattr(args, "fleet", None) or os.environ.get("TZ_FLEET"),
               wake=args.cmd == "wake-driver" or getattr(args, "wake", False) is True, mcp=args.cmd == "relay")
        if args.cmd in ("claim", "put", "ask", "done"):
            warn_new_fleet(args.cmd, args.fleet, args.home)
        gc_was = gc.isenabled()
        if args.cmd in _NO_GC:
            gc.disable()
        try:
            code = int(args.fn(args))
        finally:  # main() also runs inside other programs and tests: leave their collector as it was
            if gc_was:
                gc.enable()
        if args.cmd in _STAMPED and not getattr(args, "raw", False) and (at := getattr(sys.modules.get("tz.cli.client"), "LAST_AT", None)):  # --raw prints the value alone
            _stamp(at)
        if args.cmd in _HEARS_DIRECTION or (args.cmd == "peek" and args.news):
            _say_direction(args)
        if args.cmd in ("world", "live") and not getattr(args, "json", False):  # what a person opens
            from .cli.prompts import tell

            tell(getattr(args, "fleet", None), getattr(args, "home", None))
        return code
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:
        raise
    except OSError as err:  # a full disk, a read-only mount, a wrong owner: name what failed and where
        if not (err.filename and err.strerror):
            return fail(args.cmd, err, f"tz {args.cmd} -h")
        return fail(args.cmd, f"{err.strerror}: {err.filename}", "tz doctor")
    except Exception as err:  # one line, never a traceback
        return fail(args.cmd, err, "tz doctor" if isinstance(err, ValueError) else f"tz {args.cmd} -h")


if __name__ == "__main__":
    raise SystemExit(main())
