"""A small JSON-RPC client for the Codex app-server control socket (a WebSocket over a Unix socket). Standard library only.

It never answers a request the server sends, so it can never approve a permission prompt."""

from __future__ import annotations

import base64
import json
import os
import socket
import struct
import time
from typing import Any


class RpcError(RuntimeError):
    pass


class Refused(RpcError):
    """The server answered with an error, so the request did nothing."""


class Client:
    def __init__(self, path: str, timeout: float = 10.0) -> None:
        self.sock = socket.socket(socket.AF_UNIX)
        self.sock.settimeout(timeout)
        self.timeout, self.next_id, self.buf = timeout, 0, b""
        self.notes: list[dict[str, Any]] = []  # notifications and server requests, read only
        try:
            self.sock.connect(path)
            key = base64.b64encode(os.urandom(16)).decode()
            self.sock.sendall((f"GET / HTTP/1.1\r\nHost: localhost\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                               f"Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: {key}\r\n\r\n").encode())
            while b"\r\n\r\n" not in self.buf:
                self._fill()
            head, self.buf = self.buf.split(b"\r\n\r\n", 1)
            if b" 101 " not in head.split(b"\r\n", 1)[0]:
                raise RpcError(f"no websocket upgrade: {head[:80]!r}")
            self.call("initialize", {"clientInfo": {"name": "tz-host", "version": "0"}, "capabilities": {"experimentalApi": True}})
            self._send({"method": "initialized"})
        except BaseException:
            self.sock.close()
            raise

    def __enter__(self) -> "Client":
        return self

    def __exit__(self, *exc: object) -> None:
        self.sock.close()

    def _fill(self) -> None:
        data = self.sock.recv(65536)
        if not data:
            raise RpcError("the app-server closed the connection")
        self.buf += data

    def _take(self, n: int) -> bytes:
        while len(self.buf) < n:
            self._fill()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _frame(self, op: int, data: bytes) -> None:
        mask, n = os.urandom(4), len(data)
        size = bytes([0x80 | n]) if n < 126 else b"\xfe" + struct.pack(">H", n) if n < 65536 else b"\xff" + struct.pack(">Q", n)
        self.sock.sendall(bytes([0x80 | op]) + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _send(self, obj: dict[str, Any]) -> None:
        self._frame(1, json.dumps(obj).encode())

    def _recv(self) -> dict[str, Any]:
        whole = b""
        while True:
            b0, b1 = self._take(2)
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._take(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._take(8))[0]
            data, op = self._take(n), b0 & 0x0F
            if op == 8:
                raise RpcError("the app-server closed the connection")
            if op == 9:
                self._frame(10, data)
            elif op in (0, 1, 2):
                whole += data
                if b0 & 0x80:
                    return json.loads(whole)

    def call(self, method: str, params: dict[str, Any] | None = None) -> Any:
        self.next_id += 1
        mine = self.next_id
        self._send({"id": mine, "method": method, "params": params or {}})
        end = time.monotonic() + self.timeout
        while time.monotonic() < end:
            msg = self._recv()
            if msg.get("id") == mine and "method" not in msg:
                if "error" in msg:
                    raise Refused(str(msg["error"].get("message") or msg["error"]))
                return msg.get("result")
            self.notes.append(msg)
        raise RpcError(f"{method}: no answer in {self.timeout:g}s")
