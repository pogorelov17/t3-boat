"""Doubles for native worker tests: a Boat CLI whose VMs are folders, and a T3 MCP endpoint.

Everything here is simulated. A "VM" is the folder FAKE_BOAT_ROOT/VM: `boat ssh` runs the command with `sh` and
HOME set to its `home` folder, with every occurrence of FAKE_BOAT_COORD (this server's home) in the command moved
under its `coord` folder, so a file written "at the same absolute path on the VM" lands in the VM folder and never
on the coordinator's copy. `boat forward --reverse` listens on the VM port given as `--local` and reaches this
server's port given as `--remote`, as the real Boat CLI does (its help text says the opposite; its forward event
does not), and prints the same forward event.
"""
import hashlib
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

FAKE_BOAT = r'''#!/usr/bin/env python3
import json, os, socket, sys, threading, time
from pathlib import Path
root, coord = Path(os.environ["FAKE_BOAT_ROOT"]), os.environ["FAKE_BOAT_COORD"]
args = sys.argv[1:]
with open(root / "calls", "a") as log:
    log.write(json.dumps(args[:3]) + "\n")
if args[0] == "ssh":
    vm, command = args[1], args[2]
    if (root / vm / "gone").exists():
        sys.exit(255)
    time.sleep(float(os.environ.get("FAKE_BOAT_SSH_DELAY", "0")))
    home = root / vm / "home"
    home.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ, HOME=str(home), PATH=str(root / "vmtools") + ":" + os.environ["PATH"])
    os.execve("/bin/sh", ["sh", "-c", command.replace(coord, str(root / vm / "coord") + coord)], env)
if args[0] == "forward":
    # Boat CLI 1.0.111, as observed: with --reverse, --local is the port that listens inside the sandbox and
    # --remote the port on this machine it reaches (the CLI's own event names them sandboxPort and localPort).
    vm = args[1]
    if "--reverse" not in args:
        sys.exit(2)
    vm_port = int(args[args.index("--local") + 1]); coord_port = int(args[args.index("--remote") + 1])
    with open(root / "forwards", "a") as log:
        log.write(f"{vm} {vm_port} {coord_port}\n")
    server = socket.socket(); server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    server.bind(("127.0.0.1", vm_port)); server.listen(64)
    print(json.dumps({"direction": "reverse", "event": "forward", "id": vm, "localAddress": "127.0.0.1",
                      "localPort": coord_port, "sandboxAddress": "127.0.0.1", "sandboxPort": vm_port}), flush=True)
    def pipe(a, b):
        try:
            while data := a.recv(65536):
                b.sendall(data)
        except OSError:
            pass
        finally:
            for s in (a, b):
                try: s.shutdown(socket.SHUT_RDWR)
                except OSError: pass
    while True:
        client, _ = server.accept()
        upstream = socket.create_connection(("127.0.0.1", coord_port))
        threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
if args[0] == "new":
    # What `boat new --json` prints and its exit status, as the test sets them.
    sys.stdout.write(os.environ.get("FAKE_BOAT_NEW_OUTPUT", ""))
    sys.exit(int(os.environ.get("FAKE_BOAT_NEW_STATUS", "0")))
def gone(vm):
    (root / vm).mkdir(parents=True, exist_ok=True); (root / vm / "gone").touch()
def operation(op, vm, status, kind="sandbox"):
    print(json.dumps({"operation": {"id": op, "targetId": vm, "kind": kind, "status": status}}))
def refuse(status, code, text):
    print(json.dumps({"code": code, "error": text, "event": "error", "status": status}))
    sys.exit(1)
if args[0] == "delete":
    # Each request is a new operation bdop_N. Its status is FAKE_BOAT_ROOT/delete-status (default completed); a
    # completed one deletes the VM. With FAKE_BOAT_ROOT/delete-lost, Boat acts on the request but its answer is lost.
    # With FAKE_BOAT_ROOT/delete-hold, the request first marks delete-entered and waits (at most 60 s) for
    # delete-release before Boat acts on it: a barrier, so a test can act while a request is in flight.
    if (root / "delete-hold").exists():
        (root / "delete-entered").touch()
        held = time.monotonic() + 60
        while not (root / "delete-release").exists() and time.monotonic() < held:
            time.sleep(0.05)
    vm, ops = args[2], root / "ops"
    ops.mkdir(exist_ok=True)
    op = f"bdop_{len([p for p in ops.iterdir() if '.' not in p.name]) + 1}"
    status = (root / "delete-status").read_text().strip() if (root / "delete-status").exists() else "completed"
    (ops / op).write_text(json.dumps({"vm": vm, "status": status}))
    if status == "completed":
        gone(vm)
    if (root / "delete-lost").exists():
        sys.exit(1)
    operation(op, vm, status)
    sys.exit(0)
if args[0] == "deletion" and args[1] == "status":
    # An operation reports its recorded status; FAKE_BOAT_ROOT/ops/OP.next is the status it reaches next. A test
    # may record an "id" or "kind" for OP, which Boat then reports instead of OP's own (an answer about another).
    path = root / "ops" / args[2]
    if not path.exists():
        refuse(404, "not_found", "not found (404)")
    data = json.loads(path.read_text())
    later = path.with_name(args[2] + ".next")
    if later.exists():
        data["status"] = later.read_text().strip()
        path.write_text(json.dumps(data))
        later.unlink()
    if data["status"] == "completed":
        gone(data["vm"])
    operation(data.get("id", args[2]), data["vm"], data["status"], data.get("kind", "sandbox"))
    sys.exit(0)
if args[0] == "info":
    # Boat's answer for one sandbox: 404 once it is deleted; 403 when FAKE_BOAT_ROOT/info-forbidden exists.
    if (root / "info-forbidden").exists():
        refuse(403, "api_key_sandbox_forbidden", "This API key cannot access that sandbox.")
    if (root / args[1] / "gone").exists():
        refuse(404, "not_found", "not found (404)")
    print(json.dumps({"sandbox": {"id": args[1], "state": "idle"}}))
    sys.exit(0)
sys.exit(3)
'''


# Some of the tools T3 0.1.11 advertises on its MCP endpoint, as names only.
TOOLS = ["request_secret", "send_to_user", "t3_thread_list", "t3_thread_send", "delegate_task", "t3_project_list"]


def install_boat(tools, root):
    tools.mkdir(parents=True, exist_ok=True)
    (root / "vmtools").mkdir(parents=True, exist_ok=True)
    (tools / "boat").write_text(FAKE_BOAT)
    (tools / "boat").chmod(0o755)


def vm_path(root, vm, path):
    """Where a coordinator absolute path lands on a fake VM."""
    return Path(root) / vm / "coord" / Path(path).relative_to("/")


class FakeT3:
    """T3's `/mcp` endpoint, for the tokens it issued. `request_secret` writes one delivery file per thread and
    request, named like T3's (32 hex digits), after `delay` seconds, then returns its path."""

    def __init__(self, secrets, delay=0.3, sse=False, answer=None):
        self.secrets = Path(secrets)
        self.delay = delay
        self.sse = sse
        self.answer = answer
        self.tokens = {}
        self.requests = []
        self.received = []
        self.lock = threading.Lock()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def do_POST(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                token = self.headers.get("Authorization", "")[7:]
                try:
                    message = json.loads(body)
                except ValueError:
                    message = None
                with fake.lock:
                    fake.requests.append((self.path, token, self.headers.get("Host")))
                    fake.received.append({"headers": [(k.lower(), v) for k, v in self.headers.items()],
                                          "message": message})
                thread = fake.tokens.get(token)
                if thread is None:
                    self.send_response(401)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if not isinstance(message, dict) or "id" not in message:
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                params = message.get("params", {})
                if message.get("method") == "tools/list":
                    result = {"tools": [{"name": name, "inputSchema": {"type": "object"}} for name in TOOLS]}
                elif params.get("name") == "request_secret":
                    time.sleep(fake.delay)
                    result = fake.secret(thread, params.get("arguments", {}))
                else:
                    result = {"content": [{"type": "text", "text": "pong"}]}
                reply = {"jsonrpc": "2.0", "id": message.get("id"), "result": result}
                if fake.sse:
                    data = b"event: message\ndata: " + json.dumps(reply).encode() + b"\n\n"
                    kind = "text/event-stream"
                else:
                    data, kind = json.dumps(reply).encode(), "application/json"
                self.send_response(200)
                self.send_header("Content-Type", kind)
                self.send_header("Mcp-Session-Id", "session-" + thread)
                self.send_header("Set-Cookie", "t3=internal")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def issue(self, thread):
        token = hashlib.sha256(("token-" + thread).encode()).hexdigest()
        self.tokens[token] = thread
        return token

    def secret(self, thread, arguments):
        if self.answer is not None:
            return self.answer(thread, arguments)
        name = hashlib.sha256(f"{thread}\0{arguments.get('clientRequestId')}".encode()).hexdigest()[:32]
        self.secrets.mkdir(parents=True, exist_ok=True)
        path = self.secrets / name
        path.write_text(f"value-for-{thread}")
        os.chmod(path, 0o600)
        value = {"status": "saved", "file": str(path)}
        return {"structuredContent": value, "content": [{"type": "text", "text": json.dumps(value)}]}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
