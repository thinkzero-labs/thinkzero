"""Run one locally configured child per offered fleet wake batch."""
import subprocess

from ..cli.output import fail
from ..mcp.session import encode_message
from ..mcp.worker_stdio import local_transport, rpc


def run_driver(args):
    transport = local_transport(args.fleet, args.home)
    if args.release:
        # The last driver died before it confirmed its offer. Say the mail was not received, so it is offered again.
        offer = rpc(transport, "tz/driver.status", {}).get("offer")
        if not offer:
            print("tz wake-driver: no open offer")
            return 0
        rpc(transport, "tz/driver.reconcile", {"offer": offer["id"], "received": False})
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
    try:
        while True:
            offer = rpc(transport, "tz/driver.next", registration, 35)
            if offer.get("status") == "timeout":
                continue
            # Only the locally supplied argv is executable. Mail is fetched by the child.
            completed = subprocess.run(cmd, input=encode_message(offer), check=False)
            if completed.returncode:
                rpc(transport, "tz/driver.release", {**registration, "offer": offer["id"]})  # not received: the seat stays free and the mail waits
                return 2
            rpc(transport, "tz/driver.ack", {**registration, "offer": offer["id"]})
            if args.once:
                return 0
    finally:
        rpc(transport, "tz/driver.unregister", registration)
