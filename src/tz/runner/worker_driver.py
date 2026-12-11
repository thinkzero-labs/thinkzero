"""Run one locally configured child per offered fleet wake batch."""
import subprocess

from ..mcp.session import encode_message
from ..mcp.worker_stdio import local_transport, rpc


def run_driver(args):
    cmd = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not cmd:
        raise ValueError("wake-driver requires a local command after --")
    transport = local_transport(args.fleet, args.home)
    registration = rpc(transport, "tz/driver.register", {})
    try:
        while True:
            offer = rpc(transport, "tz/driver.next", registration, 35)
            if offer.get("status") == "timeout":
                continue
            # Only the locally supplied argv is executable. Mail is fetched by the child.
            completed = subprocess.run(cmd, input=encode_message(offer), check=False)
            if completed.returncode:
                return 2
            rpc(transport, "tz/driver.ack", {**registration, "offer": offer["id"]})
            if args.once:
                return 0
    finally:
        rpc(transport, "tz/driver.unregister", registration)
