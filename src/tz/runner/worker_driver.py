"""Run one locally configured child per offered fleet wake batch."""
import os
import signal
import subprocess
import sys

from ..cli.output import fail
from ..mcp.session import encode_message
from ..mcp.worker_stdio import local_transport, rpc


def run_child(cmd, offer, beat, env=None):
    """Run the resume command with the offer on stdin and return its exit code. `beat` runs every 5 s while it does."""
    try:
        # Its own session and process group, so a stop reaches what the command started too. Ctrl-C still reaches the driver.
        child = subprocess.Popen(cmd, stdin=subprocess.PIPE, start_new_session=True, env=env)
    except OSError as err:
        print(f"tz wake-driver: {err}", file=sys.stderr)
        return 127  # the command cannot start: a failed resume like any other
    data = encode_message(offer)
    with child:
        try:
            while True:
                try:
                    child.communicate(data, timeout=5)
                    return child.returncode
                except subprocess.TimeoutExpired:
                    data = None
                    beat()
        except BaseException:
            try:
                os.killpg(child.pid, signal.SIGKILL)  # the command and its tool or MCP children
            except OSError:
                child.kill()  # the group is gone already
            raise


def run_driver(args):
    if args.fresh:
        from .fresh_driver import run_fresh_driver
        return run_fresh_driver(args)
    if args.cap is not None:
        raise ValueError("--cap goes with --fresh: tz wake-driver --fresh SEAT --cap N -- <command>")
    transport = local_transport(args.fleet, args.home)
    if args.release:
        # The last driver died before it confirmed its offer. Say the mail was not received, so it is offered again.
        offer = rpc(transport, "tz/driver.status", {}).get("offer")
        if not offer:
            print("tz wake-driver: no open offer")
            return 0
        try:
            rpc(transport, "tz/driver.reconcile", {"offer": offer["id"], "received": False})
        except ValueError as err:
            return fail("wake-driver", err, "tz wake-driver --release")
        print(f"tz wake-driver: released offer {offer['id']}. Its mail is offered to the next driver")
        return 0
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        raise ValueError("wake-driver requires a local command after --")
    try:
        registration = rpc(transport, "tz/driver.register", {})
    except ValueError as err:
        if "offer is still open" not in str(err):
            raise
        return fail("wake-driver", f"{err}. If that resume is not running, offer its mail again", "tz wake-driver --release")

    def beat():
        try:
            rpc(transport, "tz/driver.renew", registration)  # still here: the offer reads `offered`, not `delivery_unknown`
        except (ValueError, OSError):
            pass  # an older daemon, or one that restarted. The resume goes on

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))  # a stopped driver leaves through the same door as Ctrl-C
    signal.signal(signal.SIGHUP, lambda *_: sys.exit(129))  # so does a closed terminal. The command is in its own session and gets no hangup
    try:
        while True:
            offer = rpc(transport, "tz/driver.next", registration, 35)
            if offer.get("status") == "timeout":
                continue
            # Only the locally supplied argv is executable. Mail is fetched by the child.
            failed = True
            try:
                failed = run_child(cmd, offer, beat)
            finally:
                if failed:  # not received, or the driver was stopped mid-command: the seat stays free and the mail waits
                    rpc(transport, "tz/driver.release", {**registration, "offer": offer["id"]})
            if failed:
                return 2
            rpc(transport, "tz/driver.ack", {**registration, "offer": offer["id"]})
            if args.once:
                return 0
    finally:
        try:
            rpc(transport, "tz/driver.unregister", registration)
        except ValueError as err:
            if str(err) != "unknown driver":  # the daemon drops a driver whose wait was cut: it is already gone
                raise
