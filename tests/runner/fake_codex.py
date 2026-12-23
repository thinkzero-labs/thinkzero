"""A stand-in for the Codex app-server control socket: thread/start, thread/resume, thread/read, turn/start."""
import base64, hashlib, json, os, socket, struct, threading
class Server:
    def __init__(self, path):
        self.path, self.threads, self.calls, self.answers, self.lock = path, {}, [], [], threading.Lock()  # id -> {"status", "turns", "opts"}
        os.makedirs(os.path.dirname(path), exist_ok=True); self.fail_read = self.lag = self.deny = False; self.after_read = None
        self.sock = None; self.up()
    def up(self):
        if os.path.exists(self.path): os.unlink(self.path)
        self.sock = socket.socket(socket.AF_UNIX); self.sock.bind(self.path); self.sock.listen(); self.sock.settimeout(0.05); self.on = True
        self.thread = threading.Thread(target=self._accept, args=(self.sock,), daemon=True); self.thread.start()
    def down(self):
        self.on = False; self.thread.join(); self.sock.close()
    def crash(self):
        """The process dies: nothing is loaded any more. Saved threads stay."""
        self.down(); os.unlink(self.path)
        for t in self.threads.values(): t["status"] = {"type": "notLoaded"}; t["opts"] = None
    def _accept(self, sock):
        while self.on:
            try: c, _ = sock.accept()
            except TimeoutError: continue
            c.settimeout(None)
            threading.Thread(target=self._serve, args=(c,), daemon=True).start()
    def _serve(self, c):
        with c, c.makefile("rb") as f: self._talk(c, f)
    def _talk(self, c, f):
        key = b""
        while (line := f.readline().strip()):
            if line.lower().startswith(b"sec-websocket-key:"): key = line.split(b":", 1)[1].strip()
        ok = base64.b64encode(hashlib.sha1(key + b"258EAFA5-E914-47DA-95CA-C5AB0DC85B11").digest())
        c.sendall(b"HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: " + ok + b"\r\n\r\n")
        while (h := f.read(2)):
            n = h[1] & 127
            n = struct.unpack(">H", f.read(2))[0] if n == 126 else struct.unpack(">Q", f.read(8))[0] if n == 127 else n
            m = f.read(4); msg = json.loads(bytes(b ^ m[i % 4] for i, b in enumerate(f.read(n))))
            if "id" not in msg: continue
            if "method" not in msg: self.answers.append(msg); continue  # the client answered a request of ours. It never may
            with self.lock: self.calls.append(msg["method"]); out = self.answer(msg["method"], msg["params"])
            data = json.dumps({"id": msg["id"], **out}).encode()
            size = bytes([len(data)]) if len(data) < 126 else b"\x7e" + struct.pack(">H", len(data))
            # an approval request to this client comes first, as the real server does. It must never be answered
            ask = json.dumps({"id": 900, "method": "item/commandExecution/requestApproval", "params": {}}).encode()
            c.sendall(b"\x81" + bytes([len(ask)]) + ask + b"\x81" + size + data)
    def answer(self, method, p):
        t = self.threads.get(p.get("threadId"))
        if method == "thread/start":
            tid = f"t{len(self.threads) + 1}"; self.threads[tid] = {"status": {"type": "idle"}, "turns": [], "opts": p}; return {"result": {"thread": {"id": tid}}}
        if method == "thread/read":
            if self.fail_read: return {"error": {"message": "rollout read timed out"}}
            out = {"result": {"thread": {"status": t["status"]}}}
            if self.after_read: t["status"], self.after_read = self.after_read, None  # it moved on just after it was read
            return out
        if method == "thread/resume":
            if t["status"]["type"] == "notLoaded": t.update(status={"type": "idle"}, opts=p)
            return {"result": {}}
        if method == "turn/start":
            if self.deny: return {"error": {"message": "usage limit reached, try again later"}}
            if t["status"]["type"] == "notLoaded": return {"error": {"message": "thread not loaded"}}
            t["turns"].append(p["input"][0]["text"])
            if not self.lag: t["status"] = {"type": "active", "activeFlags": []}
            return {"result": {}}
        return {"result": {}}
