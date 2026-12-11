"""One authenticated worker RPC per exchange. Hosted clients need only a URL and ticket."""
from __future__ import annotations

import base64
import hashlib
import http.client
import json
import secrets
import socket
import ssl
import struct
from http.server import BaseHTTPRequestHandler
from typing import Protocol
from urllib.parse import unquote, urlsplit

from .session import encode_message

MAX_PACKET = 4 * 1024 * 1024


class Transport(Protocol):
    def exchange(self, request: dict, timeout: float = 35) -> dict: ...


def decode(raw, rid):
    if not raw or len(raw) > MAX_PACKET:
        raise ValueError("missing or oversized worker reply")
    obj = json.loads(raw)
    if not isinstance(obj, dict) or obj.get("jsonrpc") != "2.0" or obj.get("id") != rid:
        raise ValueError("invalid worker reply")
    return obj


class UnixTransport:
    def __init__(self, path, ticket):
        self.path, self.ticket = path, ticket

    def exchange(self, request, timeout=35):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
            sock.settimeout(timeout)
            sock.connect(self.path)
            sock.sendall(encode_message({"tz": 2, "ticket": self.ticket, "worker": request}))
            with sock.makefile("rb") as stream:
                return decode(stream.readline(MAX_PACKET + 1), request.get("id"))


class HostedTransport:
    def __init__(self, url, ticket, *, context=None):
        self.url = urlsplit(url)
        u = self.url
        if (u.username is not None or u.password is not None or u.fragment or not u.hostname
                or u.scheme not in ("https", "http", "ws", "wss")
                or any(ord(c) < 33 or ord(c) > 126 for c in url)):
            raise ValueError("invalid hosted worker endpoint")
        if u.scheme in ("http", "ws") and u.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("hosted worker transport requires TLS")
        if not ticket or any(ord(c) <= 32 or ord(c) >= 127 for c in ticket):
            raise ValueError("missing or invalid worker credential")
        self.ticket, self.context = ticket, context
        self.path = (u.path or "/") + ("?" + u.query if u.query else "")

    def exchange(self, request, timeout=35):
        u = self.url
        if u.scheme in ("wss", "ws"):
            return self.websocket(request, timeout)
        if u.scheme == "https":
            conn = http.client.HTTPSConnection(u.hostname, u.port, timeout=timeout, context=self.context)
        else:
            conn = http.client.HTTPConnection(u.hostname, u.port, timeout=timeout)
        try:
            conn.request("POST", self.path, encode_message(request),
                         {"Authorization": "Bearer " + self.ticket, "Content-Type": "application/json"})
            response = conn.getresponse()
            if response.status != 200:
                raise ValueError(f"hosted worker endpoint returned HTTP {response.status}")
            return decode(response.read(MAX_PACKET + 1), request.get("id"))
        finally:
            conn.close()

    def websocket(self, request, timeout):
        u = self.url
        tls = u.scheme == "wss"
        with socket.create_connection((u.hostname, u.port or (443 if tls else 80)), timeout) as raw:
            sock = (self.context or ssl.create_default_context()).wrap_socket(raw, server_hostname=u.hostname) if tls else raw
            with sock, sock.makefile("rb") as stream:
                key = base64.b64encode(secrets.token_bytes(16)).decode()
                handshake = (f"GET {self.path} HTTP/1.1\r\nHost: {u.netloc}\r\n"
                             f"Authorization: Bearer {self.ticket}\r\nUpgrade: websocket\r\n"
                             f"Connection: Upgrade\r\nSec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n")
                sock.sendall(handshake.encode("ascii"))
                if stream.readline(4096).split()[1:2] != [b"101"]:
                    raise ValueError("WebSocket upgrade refused")
                headers = http.client.parse_headers(stream)
                expected = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()).decode()
                if (headers.get("Sec-WebSocket-Accept") != expected or headers.get("Upgrade", "").lower() != "websocket"
                        or "upgrade" not in [v.strip().lower() for v in headers.get("Connection", "").split(",")]):
                    raise ValueError("invalid WebSocket upgrade")
                sock.sendall(masked_frame(1, encode_message(request)))
                message = bytearray()
                started = False
                while True:
                    first, size = exact(stream, 2)
                    fin, opcode = first & 128, first & 15
                    if first & 0x70 or size & 128 or (opcode >= 8 and (not fin or size > 125)):
                        raise ValueError("invalid WebSocket frame")
                    if size == 126:
                        size = int.from_bytes(exact(stream, 2), "big")
                    elif size == 127:
                        size = int.from_bytes(exact(stream, 8), "big")
                    if size + len(message) > MAX_PACKET:
                        raise ValueError("oversized WebSocket reply")
                    data = exact(stream, size)
                    if opcode == 9:
                        sock.sendall(masked_frame(10, data))
                    elif opcode == 10:
                        continue
                    elif opcode == (0 if started else 1):
                        message.extend(data)
                        started = True
                        if fin:
                            sock.sendall(masked_frame(8, struct.pack("!H", 1000)))
                            return decode(message, request.get("id"))
                    else:
                        raise ValueError("unexpected WebSocket frame")


def exact(stream, size):
    raw = stream.read(size)
    if len(raw) != size:
        raise EOFError("truncated WebSocket frame")
    return raw


def masked_frame(opcode, payload):
    n = len(payload)
    if n > MAX_PACKET:
        raise ValueError("request exceeds packet limit")
    size = bytes([128 | n]) if n < 126 else (b"\xfe" + struct.pack("!H", n) if n < 65536 else b"\xff" + struct.pack("!Q", n))
    mask = secrets.token_bytes(4)
    return bytes([128 | opcode]) + size + mask + bytes(v ^ mask[i % 4] for i, v in enumerate(payload))


def transport_for(url, ticket, *, context=None):
    parsed = urlsplit(url)
    if parsed.scheme == "unix":
        if parsed.netloc or not parsed.path.startswith("/") or parsed.query or parsed.fragment:
            raise ValueError("expected unix:///absolute/socket")
        return UnixTransport(unquote(parsed.path), ticket)
    return HostedTransport(url, ticket, context=context)


def http_handler(dispatch, path="/world"):
    """Mount behind TLS. dispatch verifies the supplied credential on every request."""
    class WorkerHTTP(BaseHTTPRequestHandler):
        def do_POST(self):
            if self.path != path:
                self.send_error(404)
                return
            scheme, _, ticket = self.headers.get("Authorization", "").partition(" ")
            if scheme.lower() != "bearer" or not ticket:
                self.send_error(401)
                return
            try:
                size = int(self.headers.get("Content-Length", "-1"))
                if not 0 < size <= MAX_PACKET:
                    raise ValueError("invalid length")
                req = json.loads(self.rfile.read(size))
                if not isinstance(req, dict):
                    raise ValueError("invalid request")
                payload = encode_message(dispatch(ticket, req))
            except (ValueError, OSError, EOFError, RecursionError):
                self.send_error(400)
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)

        def log_message(self, fmt, *args):
            pass

    return WorkerHTTP
