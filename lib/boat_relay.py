"""The relay of one native worker run: how its VM reaches T3's MCP endpoint, and how secrets reach the VM.

One relay runs per run, on this server, started by `boat-worker start` or by the run's first provider process. It
holds the run's only reverse forward (`boat forward --reverse`), so any number of concurrent provider processes and
T3 provider probes of the run share it instead of competing for one VM port. The forward ends at a loopback proxy
that accepts exactly one path, `/mcp`, and only requests whose bearer token T3 issued to a provider process of this
run (registered by bin/boat-provider over the run's private control socket before the frame that carries it
reaches the VM). It forwards nothing else of T3 and never reads a path the VM sends.

`request_secret` with `delivery: "file"` (or a pasted `value`) makes T3 write one delivery file here and return
its path. The proxy holds that result, copies exactly that file to the same path on this run's VM, atomically,
and only then returns the result to the provider. Each call names its own file, so simultaneous requests with the
same label, in this run or another, never receive each other's file. If the copy fails, the provider receives a
tool error instead of a path that does not exist on its VM.
"""
import http.client
import json
import os
import signal
import socket
import socketserver
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boat_run

HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
       "transfer-encoding", "host", "content-length"}
SECRET_TOOL = "request_secret"
MAX_BODY = 16 << 20


def log(folder, message):
    """The run's relay log: events only, never a token, header, secret or response body."""
    try:
        with open(Path(folder) / "relay.log", "a") as handle:
            handle.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + message + "\n")
    except OSError:
        pass


class Tokens:
    """Bearer tokens of the run's live provider processes, each owned by one process ID."""

    def __init__(self):
        self.lock = threading.Lock()
        self.owners = {}

    def register(self, owner, tokens):
        with self.lock:
            self.owners.setdefault(owner, set()).update(tokens)

    def release(self, owner):
        with self.lock:
            self.owners.pop(owner, None)

    def prune(self):
        with self.lock:
            for owner in list(self.owners):
                try:
                    os.kill(owner, 0)
                except ProcessLookupError:
                    self.owners.pop(owner, None)
                except PermissionError:
                    pass

    def allowed(self, token):
        with self.lock:
            return any(token in tokens for tokens in self.owners.values())


def secret_calls(body):
    """JSON-RPC ids of the `request_secret` tool calls in one request body (a message or a batch)."""
    try:
        message = json.loads(body)
    except ValueError:
        return set()
    ids = set()
    for item in message if isinstance(message, list) else [message]:
        if (isinstance(item, dict) and item.get("method") == "tools/call" and isinstance(item.get("params"), dict)
                and item["params"].get("name") == SECRET_TOOL and isinstance(item.get("id"), (str, int))):
            ids.add(json.dumps(item["id"]))
    return ids


def result_file(result):
    """The `file` a request_secret result names, from its structured content or its JSON text content."""
    if not isinstance(result, dict):
        return None
    structured = result.get("structuredContent")
    if isinstance(structured, dict) and isinstance(structured.get("file"), str):
        return structured["file"]
    for part in result.get("content") or []:
        if isinstance(part, dict) and part.get("type") == "text":
            try:
                value = json.loads(part.get("text", ""))
            except (TypeError, ValueError):
                continue
            if isinstance(value, dict) and isinstance(value.get("file"), str):
                return value["file"]
    return None


def failed(message_id, text):
    return {"jsonrpc": "2.0", "id": message_id,
            "result": {"isError": True, "content": [{"type": "text", "text": text}]}}


class Relay:
    def __init__(self, vm, base=None, deliver=None):
        self.vm = vm
        self.base = base
        self.folder = boat_run.run_dir(vm, base)
        self.record = boat_run.load(vm, base)
        self.tokens = Tokens()
        self.deliver = deliver or self.copy_to_vm
        self.stopping = threading.Event()
        self.forward = None
        self.proxy = None
        self.control = None

    # Secret delivery -------------------------------------------------------------------------------------------
    def copy_to_vm(self, path):
        with open(path, "rb") as source:
            boat_run.remote(self.vm, boat_run.deliver_command(path), stdin=source, timeout=120)

    def settle(self, message):
        """Deliver the file a request_secret result names, or turn the result into a tool error."""
        if not isinstance(message, dict) or "result" not in message:
            return message
        named = result_file(message["result"])
        if named is None:
            return message  # Declined, cancelled, timed out, or a secretRef: nothing to deliver.
        path = boat_run.secret_file(self.record, named)
        if path is None:
            log(self.folder, "refused to deliver a file outside T3's secret delivery folder")
            return failed(message.get("id"), "T3 Boat did not deliver this secret file to the worker VM.")
        try:
            self.deliver(path)
        except (OSError, subprocess.SubprocessError) as error:
            log(self.folder, f"secret file delivery failed: {type(error).__name__}")
            return failed(message.get("id"), "T3 Boat could not deliver the secret file to the worker VM. "
                                             "Ask again with a new clientRequestId.")
        log(self.folder, f"delivered secret file {os.path.basename(path)} to {self.vm}")
        return message

    def settle_body(self, body, content_type, ids):
        """The response body with every matching request_secret result settled, in its original framing."""
        def handle(message):
            if isinstance(message, list):
                return [handle(item) for item in message]
            if isinstance(message, dict) and json.dumps(message.get("id")) in ids:
                return self.settle(message)
            return message

        if content_type.startswith("text/event-stream"):
            events = body.decode("utf-8").split("\n\n")
            out = []
            for event in events:
                lines = event.split("\n")
                data = [line[5:].lstrip(" ") for line in lines if line.startswith("data:")]
                if not data:
                    out.append(event)
                    continue
                try:
                    message = json.loads("\n".join(data))
                except ValueError:
                    out.append(event)
                    continue
                kept = [line for line in lines if not line.startswith("data:")]
                out.append("\n".join(kept + ["data: " + json.dumps(handle(message))]))
            return "\n\n".join(out).encode("utf-8")
        try:
            return json.dumps(handle(json.loads(body))).encode()
        except ValueError:
            return body

    # Proxy --------------------------------------------------------------------------------------------------------
    def handler(self):
        relay = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def deny(self, status):
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def body(self):
                if self.headers.get("Transfer-Encoding", "").lower() == "chunked":
                    chunks, total = [], 0
                    while True:
                        size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                        if size == 0:
                            while self.rfile.readline() not in (b"\r\n", b"\n", b""):
                                pass
                            return b"".join(chunks)
                        total += size
                        if total > MAX_BODY:
                            raise ValueError("body too large")
                        chunks.append(self.rfile.read(size))
                        self.rfile.readline()
                length = int(self.headers.get("Content-Length") or 0)
                if length < 0 or length > MAX_BODY:
                    raise ValueError("body too large")
                return self.rfile.read(length) if length else b""

            def relay(self):
                if self.path != "/mcp":
                    return self.deny(404)
                authorization = self.headers.get("Authorization", "")
                if not authorization.startswith("Bearer ") or not relay.tokens.allowed(authorization[7:]):
                    return self.deny(403)
                try:
                    body = self.body()
                except ValueError:
                    return self.deny(413)
                ids = secret_calls(body) if self.command == "POST" else set()
                upstream = http.client.HTTPConnection("127.0.0.1", relay.record["t3_port"], timeout=None)
                headers = {k: v for k, v in self.headers.items() if k.lower() not in HOP}
                headers["Host"] = f"127.0.0.1:{relay.record['t3_port']}"
                try:
                    upstream.request(self.command, "/mcp", body=body if self.command == "POST" else None,
                                     headers=headers)
                    response = upstream.getresponse()
                except OSError:
                    return self.deny(502)
                try:
                    kept = [(k, v) for k, v in response.getheaders() if k.lower() not in HOP]
                    if ids:
                        data = relay.settle_body(response.read(), response.getheader("Content-Type", ""), ids)
                        self.send_response(response.status, response.reason)
                        for key, value in kept:
                            self.send_header(key, value)
                        self.send_header("Content-Length", str(len(data)))
                        self.end_headers()
                        self.wfile.write(data)
                        return
                    self.send_response(response.status, response.reason)
                    for key, value in kept:
                        self.send_header(key, value)
                    length = response.getheader("Content-Length")
                    if length is not None:
                        self.send_header("Content-Length", length)
                        self.end_headers()
                        self.wfile.write(response.read())
                        return
                    self.send_header("Transfer-Encoding", "chunked")
                    self.end_headers()
                    while chunk := response.read1(65536):
                        self.wfile.write(b"%x\r\n%s\r\n" % (len(chunk), chunk))
                        self.wfile.flush()
                    self.wfile.write(b"0\r\n\r\n")
                except (BrokenPipeError, ConnectionResetError):
                    self.close_connection = True
                finally:
                    upstream.close()

            do_POST = do_GET = do_DELETE = relay

            def do_PUT(self):
                self.deny(405)

            do_PATCH = do_OPTIONS = do_HEAD = do_PUT

        return Handler

    # Control socket -------------------------------------------------------------------------------------------------
    def control_handler(self):
        relay = self

        class Control(socketserver.StreamRequestHandler):
            def handle(self):
                for line in self.rfile:
                    try:
                        request = json.loads(line)
                        op = request.get("op")
                        if op == "register":
                            tokens = request.get("tokens", [])
                            if not isinstance(request.get("owner"), int) or not all(
                                    isinstance(t, str) and t for t in tokens):
                                raise ValueError
                            relay.tokens.register(request["owner"], tokens)
                        elif op == "release":
                            relay.tokens.release(request.get("owner"))
                        elif op != "ping":
                            raise ValueError
                        reply = {"ok": True, "port": relay.proxy.server_address[1]}
                    except (ValueError, AttributeError, TypeError):
                        reply = {"ok": False}
                    self.wfile.write(json.dumps(reply).encode() + b"\n")
                    self.wfile.flush()

        return Control

    def forward_command(self):
        """The run's reverse forward. With `--reverse`, Boat's `--local` is the port that listens inside the VM and
        `--remote` the port on this server it reaches (observed with Boat CLI 1.0.111, whose forward event reports
        them as `sandboxPort` and `localPort`; its help text describes the flags the other way round)."""
        return ["boat", "forward", self.vm, "--reverse", "--json", "--bind", "127.0.0.1",
                "--local", str(self.record["remote_port"]), "--remote", str(self.proxy.server_address[1])]

    def forward_matches(self, event):
        """Whether Boat's forward event describes the run's VM port reaching this relay, and nothing else."""
        return (isinstance(event, dict) and event.get("id") in (None, self.vm)
                and event.get("sandboxPort") == self.record["remote_port"]
                and event.get("localPort") == self.proxy.server_address[1])

    def watch_forward(self, process):
        """Read the forward's events; close a forward whose ports Boat reports differently from the run's."""
        for line in process.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if not isinstance(event, dict) or event.get("event") != "forward":
                continue
            if self.forward_matches(event):
                log(self.folder, f"reverse forward ready: VM 127.0.0.1:{event['sandboxPort']} -> relay")
            else:
                log(self.folder, "reverse forward refused: Boat reported other ports than the run's; relay stops")
                self.stopping.set()
                process.terminate()
        process.stdout.close()

    def start_forward(self):
        self.forward = subprocess.Popen(self.forward_command(), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)
        threading.Thread(target=self.watch_forward, args=(self.forward,), daemon=True).start()
        log(self.folder, f"reverse forward started: VM 127.0.0.1:{self.record['remote_port']} -> relay")

    def active(self):
        try:
            return boat_run.load(self.vm, self.base).get("state") in ("starting", "active")
        except boat_run.RunError:
            return False

    def serve(self, forward=True):
        """Run until the run ends or the relay is stopped. Returns once everything is closed."""
        self.proxy = ThreadingHTTPServer(("127.0.0.1", 0), self.handler())
        self.proxy.daemon_threads = True
        sock_path = self.folder / "relay.sock"
        sock_path.unlink(missing_ok=True)
        old = os.umask(0o177)
        try:
            self.control = socketserver.ThreadingUnixStreamServer(str(sock_path), self.control_handler())
        finally:
            os.umask(old)
        self.control.daemon_threads = True
        threads = [threading.Thread(target=server.serve_forever, daemon=True) for server in (self.proxy, self.control)]
        for thread in threads:
            thread.start()
        log(self.folder, "relay ready")
        try:
            while not self.stopping.is_set() and self.active():
                if forward and (self.forward is None or self.forward.poll() is not None):
                    if self.forward is not None:
                        log(self.folder, f"reverse forward exited with status {self.forward.returncode}; restarting")
                    self.start_forward()
                self.tokens.prune()
                self.stopping.wait(2)
        finally:
            self.close()

    def close(self):
        if self.forward is not None and self.forward.poll() is None:
            self.forward.terminate()
            try:
                self.forward.wait(10)
            except subprocess.TimeoutExpired:
                self.forward.kill()
        for server in (self.proxy, self.control):
            if server is not None:
                server.shutdown()
                server.server_close()
        (self.folder / "relay.sock").unlink(missing_ok=True)
        log(self.folder, "relay stopped")


def call(vm, request, base=None, timeout=10):
    """Send one control request to the run's relay; None when no relay answers."""
    path = boat_run.run_dir(vm, base) / "relay.sock"
    try:
        with socket.socket(socket.AF_UNIX) as sock:
            sock.settimeout(timeout)
            sock.connect(str(path))
            sock.sendall(json.dumps(request).encode() + b"\n")
            reply = sock.makefile("rb").readline()
        return json.loads(reply)
    except (OSError, ValueError):
        return None


def ensure(vm, base=None, wait=30):
    """Make sure the run's relay is running; start it detached when none answers. Returns its ping reply."""
    reply = call(vm, {"op": "ping"}, base)
    if reply and reply.get("ok"):
        return reply
    folder = boat_run.run_dir(vm, base)
    import fcntl
    with open(folder / "relay.lock", "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        reply = call(vm, {"op": "ping"}, base)
        if reply and reply.get("ok"):
            return reply
        process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), vm],
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                   start_new_session=True, cwd="/")
        (folder / "relay.pid").write_text(f"{process.pid}\n")
        deadline = time.monotonic() + wait
        while time.monotonic() < deadline:
            reply = call(vm, {"op": "ping"}, base)
            if reply and reply.get("ok"):
                return reply
            if process.poll() is not None:
                break
            time.sleep(0.2)
    raise boat_run.RunError(f"The relay of Boat worker run {vm} did not start; see {folder / 'relay.log'}")


def stop(vm, base=None):
    """Stop the run's relay, if one runs; it also stops on its own once the run has ended."""
    folder = boat_run.run_dir(vm, base)
    try:
        pid = int((folder / "relay.pid").read_text())
    except (OSError, ValueError):
        return
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        pass
    for _ in range(50):
        if call(vm, {"op": "ping"}, base, timeout=1) is None:
            break
        time.sleep(0.2)
    (folder / "relay.pid").unlink(missing_ok=True)


def main(vm):
    os.umask(0o077)
    relay = Relay(vm)
    signal.signal(signal.SIGTERM, lambda *_: relay.stopping.set())
    signal.signal(signal.SIGINT, lambda *_: relay.stopping.set())
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
    relay.serve()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: boat_relay.py VM")
    try:
        main(sys.argv[1])
    except boat_run.RunError as error:
        sys.exit(f"Boat relay: {error}")
