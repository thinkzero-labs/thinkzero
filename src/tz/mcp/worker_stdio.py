"""Worker stdio relay and authenticated local worker connections."""
from __future__ import annotations

import concurrent.futures
import json
import os
import sys
import threading
import uuid

from ..daemon.paths import fleet_dir
from .session import encode_message, jsonrpc_error
from ..daemon.auth import read_secret_file, sock_path
from .transport import UnixTransport, transport_for


def local_transport(fleet, home=None, socket_path=None, ticket_file=None, *, start=True):
    from ..daemon.autostart import ensure_daemon, ensure_local_seat, resolve_repo_fleet
    from ..cli.client import held_ticket

    name = resolve_repo_fleet(fleet=fleet)[0]
    folder = fleet_dir(name, home)
    path = socket_path or sock_path(folder)
    ticket_file = ticket_file or os.environ.get("TZ_TICKET_FILE")
    if ticket_file:
        ticket = read_secret_file(ticket_file)
    elif code := os.environ.get("TZ_JOIN_CODE"):
        # One-time codes must pass the normal join/consume path.
        from ..cli.client import call_cli
        call_cli(name, [], home=home, socket_path=path, code=code)
        ticket = held_ticket(name)["ticket"]
    else:
        if not socket_path and not os.path.exists(path):
            if not start:
                raise ValueError(f"worker socket unavailable for {name}: its daemon is not running. Start it: tz up -f {name} --daemon")
            ensure_daemon(name, home=home)
        held = held_ticket(name)
        if not held or held.get("role") == "local":
            held = ensure_local_seat(name, home)
        ticket = held["ticket"]
    return UnixTransport(path, ticket)


def rpc(transport, method, params, timeout=35):
    reply = transport.exchange({"jsonrpc": "2.0", "id": 1, "method": method, "params": params}, timeout)
    if "error" in reply:
        raise ValueError(reply["error"]["message"])
    return reply["result"]


def relay(transport, stdin, stdout):
    # Keep stdin responsive while a different request is in a long poll.
    output = threading.Lock()
    pending = {}
    session = uuid.uuid4().hex
    last_receipt = None
    log_id = None

    def emit(msg):
        with output:
            stdout.write(encode_message(msg))
            stdout.flush()

    def cancel_wait(rid, pair):
        pair[0].set()
        if not pair[1].cancel():
            try:
                rpc(transport, "tz/cancel", {"wait_id": session + ":" + str(rid)}, timeout=2)
            except (OSError, ValueError, EOFError):
                pass

    def execute(msg, cancel):
        nonlocal last_receipt, log_id
        rid, method = msg.get("id"), msg.get("method")
        try:
            params = msg.setdefault("params", {})
            if not isinstance(params, dict):
                raise ValueError("params must be an object")
            if method == "tools/call":
                meta = params.setdefault("_meta", {})
                if not isinstance(meta, dict):
                    raise ValueError("invalid _meta")
                meta.setdefault("request_id", uuid.uuid4().hex)
                args = params.get("arguments", {})
                if not isinstance(args, dict):
                    raise ValueError("arguments must be an object")
                if params.get("name") == "tz_sync" and args.get("ack") is True and "ack" not in meta:
                    if last_receipt is None:
                        raise ValueError("no delivered window to acknowledge")
                    meta["ack"] = last_receipt
                if log_id:
                    meta.setdefault("log_id", log_id)
            reply = transport.exchange(msg, 615)
            if cancel.is_set():
                return
            result = reply.get("result", {})
            if method == "initialize":
                log_id = result.get("log_id")
            if method == "tools/call" and result.get("content"):
                payload = json.loads(result["content"][0]["text"])
                if isinstance(payload, dict) and (receipt := payload.pop("receipt", None)):
                    result["_meta"] = {"receipt": receipt}
                    result["content"][0]["text"] = json.dumps(payload, separators=(",", ":"))
                    with output:
                        if not cancel.is_set():
                            stdout.write(encode_message(reply))
                            stdout.flush()
                            last_receipt = receipt
                    return
            emit(reply)
        except (OSError, ValueError, EOFError, KeyError, TypeError) as err:
            if not cancel.is_set():
                emit(jsonrpc_error(rid, -32000, str(err)))

    with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
        for line in stdin:
            try:
                msg = json.loads(line)
                if not isinstance(msg, dict) or not isinstance(msg.get("method"), str):
                    raise ValueError("invalid request")
                rid, method = msg.get("id"), msg["method"]
                if method == "notifications/cancelled":
                    pair = pending.get(msg.get("params", {}).get("requestId"))
                    if pair:
                        cancel_wait(msg["params"]["requestId"], pair)
                    continue
                if rid is None:
                    continue
                if not isinstance(rid, (str, int)):
                    raise ValueError("invalid request id")
                pending = {i: x for i, x in pending.items() if not x[1].done()}
                params = msg.get("params") or {}
                slow = method in ("tz/subscribe", "tz/driver.next") or (
                    method == "tools/call" and (params.get("arguments") or {}).get("wait_ms"))
                cancel = threading.Event()
                if slow:
                    if len(pending) >= 8 or rid in pending:
                        emit(jsonrpc_error(rid, -32000, "too many pending requests"))
                        continue
                    metadata = params.setdefault("_meta", {}) if method == "tools/call" else params
                    metadata["wait_id"] = session + ":" + str(rid)
                    pending[rid] = cancel, pool.submit(execute, msg, cancel)
                else:
                    execute(msg, cancel)
            except (ValueError, TypeError, AttributeError, RecursionError):
                emit(jsonrpc_error(None, -32600, "invalid worker request"))
        if pending:
            # Drained pipes can still have immediately ready replies. An abandoned
            # long poll must not keep the relay or daemon wait slot alive on EOF.
            concurrent.futures.wait([pair[1] for pair in pending.values()], timeout=0.25)
            for rid, pair in pending.items():
                if not pair[1].done():
                    cancel_wait(rid, pair)
    return 0


def run_relay(args):
    if args.url:
        ticket = read_secret_file(args.ticket_file) if args.ticket_file else os.environ.get(args.auth_env)
        if not ticket:
            raise ValueError("set the worker credential environment variable")
        transport = transport_for(args.url, ticket)
    else:
        transport = local_transport(args.fleet, args.home, args.socket, args.ticket_file, start=True)  # like the core relay: a tool call on a fresh or idle repo starts its daemon
    return relay(transport, sys.stdin.buffer, sys.stdout.buffer)
