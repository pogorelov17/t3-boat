"""A stand-in for the `t3` command that `t3-boat serve` execs at a container start (tests/test_roles.py).

`t3 auth session issue ...` prints a session token. Any other command line is the server: after FAKE_T3_DELAY
seconds it answers, on the `--port` it was given, T3's environment probe and the WebSocket RPC
`server.refreshProviders` that lib/model_snapshot.mjs sends, from the catalog in FAKE_T3_DIR/catalog.json
({provider: {model: [efforts]}}). While FAKE_T3_DIR/not_ready holds a positive number, a refresh reports the
provider as still starting and counts it down, as T3 does while a provider is not ready yet. Each start and each RPC
request is appended to FAKE_T3_DIR/events.jsonl. It runs until it is signalled.

Simulated: T3 itself. It neither reads nor watches its settings file; whether the real T3 0.1.11 uses the settings
that t3-boat writes after it started is not shown by tests that use this double.
"""
import base64
import hashlib
import json
import os
import struct
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

STATE = Path(os.environ.get("FAKE_T3_DIR", "."))
OPTION = {"codex": "reasoningEffort", "claudeAgent": "effort"}
TOKEN = "fake-session"


def log(**event):
    with (STATE / "events.jsonl").open("a") as events:
        events.write(json.dumps(event) + "\n")


def snapshot(instance):
    """The provider snapshot T3 0.1.11 returns for `instance`, from the current catalog file."""
    pending = STATE / "not_ready"
    waiting = int(pending.read_text()) if pending.exists() else 0
    if waiting > 0:
        pending.write_text(str(waiting - 1))
    models = json.loads((STATE / "catalog.json").read_text()).get(instance, {})
    return {"instanceId": instance, "driver": instance, "enabled": True, "installed": True,
            "status": "starting" if waiting > 0 else "ready", "auth": {"status": "authenticated"},
            "models": [{"slug": slug, "capabilities": {"optionDescriptors": [
                {"type": "select", "id": OPTION[instance], "options": [{"id": effort} for effort in efforts]}]}}
                for slug, efforts in models.items()]}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self):
        if self.path == "/api/auth/websocket-ticket/rpc" and self.headers.get("Authorization") == "Bearer " + TOKEN:
            self.reply(200, {"ticket": "ticket-1"})
        else:
            self.reply(401, {})

    def do_GET(self):
        if self.path == "/.well-known/t3/environment":
            self.reply(200, {"environmentId": "fake-environment"})
            return
        if not self.path.startswith("/ws?") or "wsTicket=ticket-1" not in self.path:
            self.reply(404, {})
            return
        key = self.headers["Sec-WebSocket-Key"]
        accept = base64.b64encode(hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode())
                                  .digest()).decode()
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept)
        self.end_headers()
        self.wfile.flush()
        while (frame := self.frame()) is not None:
            request = json.loads(frame)
            log(event="rpc", tag=request["tag"], payload=request["payload"])
            if request["tag"] == "server.refreshProviders":
                value = {"providers": [snapshot(request["payload"]["instanceId"])]}
                exit = {"_tag": "Success", "value": value}
            else:
                exit = {"_tag": "Failure", "cause": {"_tag": "Fail", "error": {"_tag": "Unsupported"}}}
            self.send(json.dumps({"_tag": "Exit", "requestId": request["id"], "exit": exit}))
        self.close_connection = True

    def frame(self):
        head = self.rfile.read(2)
        if len(head) < 2 or head[0] & 0x0F == 8:
            return None
        length = head[1] & 0x7F
        if length == 126:
            length = struct.unpack(">H", self.rfile.read(2))[0]
        elif length == 127:
            length = struct.unpack(">Q", self.rfile.read(8))[0]
        mask = self.rfile.read(4)
        data = self.rfile.read(length)
        return bytes(b ^ mask[i % 4] for i, b in enumerate(data)).decode()

    def send(self, text):
        data = text.encode()
        header = bytes([0x81]) + (bytes([len(data)]) if len(data) < 126 else
                                  bytes([126]) + struct.pack(">H", len(data)) if len(data) < 65536 else
                                  bytes([127]) + struct.pack(">Q", len(data)))
        self.wfile.write(header + data)
        self.wfile.flush()


def main(argv):
    if argv[:3] == ["auth", "session", "issue"]:
        print(TOKEN)
        return 0
    log(event="exec", argv=argv, pid=os.getpid(), cwd=os.getcwd())
    port = int(argv[argv.index("--port") + 1])
    time.sleep(float(os.environ.get("FAKE_T3_DELAY", "0")))
    server = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    server.daemon_threads = True
    log(event="serving", port=port)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
