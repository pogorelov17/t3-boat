"""The relay of one native worker run: how its VM reaches T3's MCP endpoint, and how secrets reach the VM.

One relay runs per run, on this server, started by `boat-worker start` or by the run's first provider process. It
holds the run's only reverse forward (`boat forward --reverse`), so any number of concurrent provider processes and
T3 provider probes of the run share it instead of competing for one VM port. The forward ends at a loopback proxy
that accepts exactly one path, `/mcp`. It forwards nothing else of T3 and never reads a path the VM sends.

Credentials. T3 issues each provider session an MCP token that can act on the whole T3 server. That token stays on
this server: bin/boat-provider hands the VM an opaque credential of its own process instead and registers the pair
with this relay over the run's private control socket, which identifies the registering process by its kernel
credentials, not by what it claims. A request needs exactly one `Authorization: Bearer <opaque>` header naming a
credential of a live provider process of this run; the relay then sends T3 that process's own T3 token, and no
other client header but the MCP protocol ones. MCP session IDs are opaque per credential too, so the VM can neither
name nor continue another session.

Authority. A worker acts only on its own thread. The relay answers `initialize`, `ping`, the protocol
notifications and `tools/list` (whose result lists only the tools below), and passes `tools/call` only for
`request_secret` and `send_to_user` with their documented arguments; both act on the caller's own thread and name
no other thread, project or machine. Every other method or tool is refused here, before T3 sees it.

`request_secret` with `delivery: "file"` (or a pasted `value`) makes T3 write one delivery file here and return
its path. The proxy holds that result, copies exactly that file to the same path on this run's VM, atomically,
and only then returns the result to the provider. Each call names its own file, so simultaneous requests with the
same label, in this run or another, never receive each other's file. If the copy fails, the provider receives a
tool error instead of a path that does not exist on its VM.
"""
import http.client
import json
import os
import re
import secrets
import signal
import socket
import socketserver
import struct
import subprocess
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import boat_run
import t3_sessions
import vm_lifetime

SECRET_TOOL = "request_secret"
RENEW_INTERVAL = 60  # Seconds at least between two renewal checks of the run's VM (vm_lifetime.py).
T3_TIMEOUT = 20  # Seconds one `t3 thread show` may take.
LOOKUP_TIMEOUT = 30  # Seconds one whole turn lookup may take, over every bound thread.
EXTEND_TIMEOUT = 60  # Seconds one `boat extend` may take.
clock = time.time  # The wall clock: a VM's age and expiry (tests control it).
monotonic = time.monotonic  # The clock that spaces renewal checks and bounds a lookup (tests control it).
# The tools a worker may call, each with the arguments T3 0.1.11 documents for it. Both act on the calling thread.
ALLOWED_TOOLS = {
    SECRET_TOOL: {"label", "reason", "url", "placeholder", "delivery", "value", "timeoutMs", "clientRequestId"},
    "send_to_user": {"message"},
}
ALLOWED_METHODS = {"initialize", "ping", "tools/list", "tools/call"}
ALLOWED_NOTIFICATIONS = {"notifications/initialized", "notifications/cancelled", "notifications/progress"}
# Client headers T3 receives; everything else the VM sends (cookies, forwarding headers, a second Authorization)
# stays here. Authorization and Mcp-Session-Id are set by the relay.
FORWARDED = {"content-type", "accept", "mcp-protocol-version", "last-event-id"}
DROPPED_RESPONSE = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailer",
                    "transfer-encoding", "content-length", "set-cookie", "mcp-session-id", "www-authenticate"}
SESSION = re.compile(r"t3s_[A-Za-z0-9_-]{32}")
UPSTREAM_SESSION = re.compile(r"[\x21-\x7e]{1,1024}")
MAX_BODY = 16 << 20


def log(folder, message):
    """The run's relay log: events only, never a token, header, secret or response body."""
    try:
        with open(Path(folder) / "relay.log", "a") as handle:
            handle.write(time.strftime("%Y-%m-%dT%H:%M:%S ") + message + "\n")
    except OSError:
        pass


class Credentials:
    """Opaque credentials of the run's live provider processes, each mapped to that process's T3 token.

    An owner is a process incarnation (boat_run.identity): a credential dies with its process, and a later process
    that reuses the PID never inherits it. Every lookup checks that the owner still runs and revokes the owner's
    whole mapping (credentials and sessions) as soon as it does not, so a credential of an exited process is never
    used again, even before the periodic prune. Each credential has its own MCP sessions, also under opaque IDs.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.owners = {}  # (pid, start, boot) -> set of opaque credentials
        self.owner_of = {}  # opaque credential -> (pid, start, boot)
        self.upstream = {}  # opaque credential -> T3 token
        self.sessions = {}  # opaque credential -> {opaque session ID: T3 session ID}

    def register(self, owner, mapping):
        key = (owner["pid"], owner["start"], owner["boot"])
        with self.lock:
            for opaque, token in mapping.items():
                if opaque in self.upstream and self.owner_of.get(opaque) != key:
                    return False  # Another process's credential.
            for opaque, token in mapping.items():
                self.upstream[opaque] = token
                self.sessions.setdefault(opaque, {})
                self.owners.setdefault(key, set()).add(opaque)
                self.owner_of[opaque] = key
        return True

    def release(self, owner):
        with self.lock:
            self._drop((owner["pid"], owner["start"], owner["boot"]))

    def _drop(self, key):
        for opaque in self.owners.pop(key, ()):
            self.upstream.pop(opaque, None)
            self.sessions.pop(opaque, None)
            self.owner_of.pop(opaque, None)

    @staticmethod
    def _running(key):
        return boat_run.same_process({"pid": key[0], "start": key[1], "boot": key[2]})

    def _live(self, opaque):
        """Whether `opaque` belongs to a process that still runs; revokes its owner's mapping when not. Locked."""
        key = self.owner_of.get(opaque)
        if key is None:
            return False
        if not self._running(key):
            self._drop(key)
            return False
        return True

    def prune(self):
        with self.lock:
            for key in list(self.owners):
                if not self._running(key):
                    self._drop(key)

    def token(self, opaque):
        with self.lock:
            return self.upstream.get(opaque) if self._live(opaque) else None

    def session_in(self, opaque, session):
        """The T3 session behind an opaque session ID this credential was given, else None."""
        with self.lock:
            return self.sessions.get(opaque, {}).get(session) if self._live(opaque) else None

    def session_out(self, opaque, upstream):
        """The opaque session ID that stands for T3's session `upstream` towards this credential."""
        with self.lock:
            sessions = self.sessions.get(opaque) if self._live(opaque) else None
            if sessions is None:
                return None
            for mine, theirs in sessions.items():
                if theirs == upstream:
                    return mine
            mine = "t3s_" + secrets.token_urlsafe(24)
            sessions[mine] = upstream
            return mine

    def end_session(self, opaque, session):
        with self.lock:
            self.sessions.get(opaque, {}).pop(session, None)


def error(message_id, code, text):
    return {"jsonrpc": "2.0", "id": message_id, "error": {"code": code, "message": text}}


def failed(message_id, text):
    return {"jsonrpc": "2.0", "id": message_id,
            "result": {"isError": True, "content": [{"type": "text", "text": text}]}}


def review(message):
    """(allowed, reply, kind) for one client JSON-RPC message. `reply` answers a refused request with an ID;
    `kind` is "secret" or "tools" when the response to an allowed request must be settled or filtered."""
    if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
        return False, None, None
    message_id = message.get("id")
    has_id = isinstance(message_id, (str, int)) and not isinstance(message_id, bool)
    method = message.get("method")
    if method is None:
        # A response to a request T3 sent the client.
        return has_id and ("result" in message or "error" in message), None, None
    if not isinstance(method, str):
        return False, None, None
    if not has_id:
        return method in ALLOWED_NOTIFICATIONS, None, None
    if method not in ALLOWED_METHODS:
        return False, error(message_id, -32601, f"T3 Boat: {method} is not available to a Boat worker"), None
    if method == "tools/list":
        return True, None, "tools"
    if method != "tools/call":
        return True, None, None
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    arguments = params.get("arguments", {}) if isinstance(params, dict) else None
    if name not in ALLOWED_TOOLS:
        return False, failed(message_id, f"T3 Boat: the tool {name!r} is not available to a Boat worker; it may "
                                         "only use request_secret and send_to_user for its own thread"), None
    if not isinstance(arguments, dict) or not set(arguments) <= ALLOWED_TOOLS[name]:
        return False, failed(message_id, f"T3 Boat: {name} was called with arguments a Boat worker may not "
                                         "pass"), None
    return True, None, "secret" if name == SECRET_TOOL else None


def review_body(body):
    """(forward, refusal, kinds): whether a POST body may reach T3; else the refusal body (or None for a bare 403);
    and the response kinds to apply by JSON-RPC ID."""
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return False, None, {}
    batch = isinstance(message, list)
    items = message if batch else [message]
    if not items:
        return False, None, {}
    reviewed = [review(item) for item in items]
    if all(allowed for allowed, _, _ in reviewed):
        return True, None, {json.dumps(item["id"]): kind for item, (_, _, kind) in zip(items, reviewed) if kind}
    replies = []
    for item, (allowed, reply, _) in zip(items, reviewed):
        if reply is None and isinstance(item, dict) and isinstance(item.get("id"), (str, int)) \
                and "method" in item:
            reply = error(item["id"], -32600, "T3 Boat: refused with another request of this batch")
        if reply is not None:
            replies.append(reply)
    if not replies:
        return False, None, {}
    return False, replies if batch else replies[0], {}


def names(body):
    """What a request body asks for, for the log: each method, and a tools/call's tool name. Names only, and only
    plain ones; never an argument or ID."""
    try:
        message = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return "not JSON"
    found = []
    for item in (message if isinstance(message, list) else [message])[:8]:
        method = item.get("method") if isinstance(item, dict) else None
        params = item.get("params") if isinstance(item, dict) else None
        tool = params.get("name") if method == "tools/call" and isinstance(params, dict) else None
        found.append(" ".join(value if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./-]{1,64}", value)
                              else "?" for value in (method, tool) if value is not None) or "?")
    return ", ".join(found) or "?"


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


def filter_tools(message):
    """A tools/list response that lists only the tools a worker may call."""
    result = message.get("result") if isinstance(message, dict) else None
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        result["tools"] = [tool for tool in result["tools"]
                           if isinstance(tool, dict) and tool.get("name") in ALLOWED_TOOLS]
    return message


class Cancelled(Exception):
    """The relay is stopping: the renewal's running child process was ended, and no new one starts."""


class Children:
    """The child processes of the relay's renewal checks (`t3 thread show`, `boat extend`). Each runs in its own
    process group, its output captured as bytes, so no diagnostic it prints can fail its caller. A stopping relay
    ends them at once (cancel) instead of waiting for them, and none starts after that."""

    def __init__(self):
        self.lock = threading.Lock()
        self.cancelled = False
        self.running = set()

    def start(self, command):
        """Start `command`; raises Cancelled once the relay is stopping, or OSError when it cannot start."""
        with self.lock:
            if self.cancelled:
                raise Cancelled()
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                       stderr=subprocess.PIPE, start_new_session=True)
            self.running.add(process)
        return process

    def finish(self, process, timeout):
        """The standard output (bytes) of `process` once it has exited with status 0. Raises Cancelled when the
        relay ended it, TimeoutExpired (having ended it) when it takes longer than `timeout` seconds, and
        CalledProcessError when it exits with another status."""
        try:
            stdout, stderr = process.communicate(timeout=timeout)
            timed_out = False
        except subprocess.TimeoutExpired:
            self.kill(process)
            try:
                process.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            timed_out = True
        with self.lock:
            self.running.discard(process)
            if self.cancelled:
                raise Cancelled()
        if timed_out:
            raise subprocess.TimeoutExpired(process.args, timeout)
        if process.returncode:
            raise subprocess.CalledProcessError(process.returncode, process.args, stdout, stderr)
        return stdout

    def run(self, command, timeout):
        return self.finish(self.start(command), timeout)

    @staticmethod
    def kill(process):
        """End `process` and its process group, only while its leader is known not to be reaped: once reaped, its
        ID may belong to another process group, and nothing is signalled. The check and the signal hold Popen's own
        wait lock, which CPython's Popen holds whenever it reaps (wait, poll and communicate, which finish runs
        without the children lock), so the leader cannot be reaped between them. Popen holds that lock while it
        blocks only in a wait without a timeout, which nothing here does, so taking it never waits long."""
        with process._waitpid_lock:
            if process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except OSError:
                    pass

    def cancel(self):
        """End every running child now; no child starts after this. Its caller's finish raises Cancelled."""
        with self.lock:
            self.cancelled = True
            for process in self.running:
                self.kill(process)


def turn_running(instance, home=None, children=None):
    """Whether a turn of the run is running in T3: True when a thread bound to a session of provider instance
    `instance` has status `running` (`t3 thread show THREAD --json`), False when T3's projection can be read and
    every bound thread reports another status or none is bound, and None when that cannot be told: the projection
    is missing, locked or cannot be read, a thread's status cannot be read or is null, or the lookup took
    LOOKUP_TIMEOUT seconds in all, the read of the projection included. A running thread wins over unknown ones. The
    thread IDs come from T3's projection (t3_sessions.bindings), since `t3 thread list` omits child threads. Raises
    Cancelled when the relay stops."""
    children = children or Children()
    budget = t3_sessions.Budget(LOOKUP_TIMEOUT, clock=monotonic)  # The whole lookup's one deadline.
    try:
        # Bounded by the budget: its wait for a lock, and a statement still running when it is spent, end then.
        threads = sorted({thread for thread, _, _ in t3_sessions.bindings(instance, home, required=True,
                                                                         budget=budget)})
    except Exception:  # T3's database is missing, locked or cannot be read in time; the caller treats the turn
        return None  # as running.
    if budget.left() <= 0:
        return None  # Read too late to tell: even "no thread is bound" may no longer hold.
    unknown = False
    for thread in threads:
        left = budget.left()
        if left <= 0:
            return None  # The lookup's time is spent; the threads not asked are unknown.
        try:
            status = json.loads(children.run(["t3", "thread", "show", thread, "--json"],
                                             min(T3_TIMEOUT, left)))["thread"]["status"]
        except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError):
            unknown = True
            continue
        if status == "running":
            return True
        if not isinstance(status, str) or not status:
            unknown = True  # A null or missing status says nothing about the turn.
    return None if unknown else False


def extend_command(vm, seconds):
    """`boat extend VM --ttl SECONDS --json`, which sets the time `vm` has left to `seconds` (Boat CLI 1.0.112)."""
    return ["boat", "extend", vm, "--ttl", str(seconds), "--json"]


def reported_expiry(vm, stdout):
    """The new expiry Boat's `boat extend` answer reports for `vm` (its `archiveAfter`) in epoch seconds, or None
    when it holds none."""
    try:
        sandbox = json.loads(stdout)["sandbox"]
        if sandbox["id"] != vm:
            return None
        return datetime.fromisoformat(sandbox["archiveAfter"].replace("Z", "+00:00")).timestamp()
    except (ValueError, TypeError, KeyError, AttributeError):
        return None


def extend(vm, seconds, children=None):
    """Ask Boat to let `vm` live `seconds` more from now (extend_command). Returns the new expiry Boat reports
    (reported_expiry). Raises CalledProcessError or TimeoutExpired when Boat does not extend it."""
    children = children or Children()
    return reported_expiry(vm, children.run(extend_command(vm, seconds), EXTEND_TIMEOUT))


def peer(connection):
    """The process at the other end of a Unix socket, from the kernel: its identity, or None."""
    try:
        pid, uid, _ = struct.unpack("3i", connection.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED,
                                                                 struct.calcsize("3i")))
    except (OSError, AttributeError):
        return None
    if uid != os.getuid():
        return None
    return boat_run.identity(pid)


class Relay:
    def __init__(self, vm, base=None, deliver=None):
        self.vm = vm
        self.base = base
        self.folder = boat_run.run_dir(vm, base)
        self.record = boat_run.load(vm, base)
        self.credentials = Credentials()
        self.deliver = deliver or self.copy_to_vm
        self.stopping = threading.Event()
        self.forward = None
        self.proxy = None
        self.control = None
        self.last_renewal_check = None  # monotonic() of the last renewal check
        self.max_lifetime_logged = False
        self.children = Children()  # The renewal's child processes, ended when the relay stops.
        self.renewal = None  # The thread that runs the renewal checks while the relay serves.

    # VM renewal ------------------------------------------------------------------------------------------------------
    def renew(self):
        """One renewal check of the run's VM (lib/vm_lifetime.py), at most once every RENEW_INTERVAL seconds on the
        monotonic clock: while the run is starting or active, a turn of it runs in T3 and the VM is younger than its
        maximum lifetime, a VM with at most `renew_before_expiry` seconds left is extended by `extend_by`, and its new
        expiry is saved in the run record. A run saved without lifetime settings is never renewed. Every problem is
        logged and the check is simply made again a minute later: it never ends the relay. The parent thread is not
        told. Once the relay stops, its running child process is ended and the check ends (Children.cancel)."""
        started = monotonic()
        if self.last_renewal_check is not None and started - self.last_renewal_check < RENEW_INTERVAL:
            return
        self.last_renewal_check = started
        try:
            self.check_renewal()
        except Cancelled:
            log(self.folder, "renewal check ended: the relay is stopping")
        except Exception as error:  # Never ends the relay; checked again a minute later.
            log(self.folder, f"renewal check failed: {type(error).__name__}")

    def due(self, record, now):
        """The run's lifetime settings when `record` makes its VM due for renewal at wall time `now`, whatever T3
        says (vm_lifetime.decide); else None."""
        settings = record.get("vm_lifetime")
        if record.get("state") not in ("starting", "active") or not isinstance(settings, dict) \
                or boat_run.record_problem(record):
            return None
        created = boat_run.timestamp(record["created"])
        if now - created >= settings["max_lifetime"]:
            if not self.max_lifetime_logged:
                log(self.folder, "renewal stopped: max lifetime reached")
                self.max_lifetime_logged = True
            return None
        return settings if vm_lifetime.decide(now, created, record["archive_after"], settings, None) else None

    def check_renewal(self):
        record = boat_run.load(self.vm, self.base)
        if self.due(record, clock()) is None:
            return  # Not due whatever T3 says, so T3 is not asked.
        running = turn_running(record["instance"], self.base, self.children)  # Slow: no lock is held.
        if running is None:
            log(self.folder, "turn status unknown (T3 could not be asked); treated as running")
        if running is False:
            return
        # Admission, under the run lock that retirement takes to end the run: the record and the time are read
        # again after the lookup, and the call starts before the lock is released. So a retirement either ends the
        # run first, and no call starts, or comes after the call has started, and its stop of this relay ends it.
        with boat_run.run_lock(self.vm, f"VM renewal of run {self.vm}", self.base):
            settings = self.due(boat_run.load(self.vm, self.base), clock())
            if settings is None:
                return
            try:
                process = self.children.start(extend_command(self.vm, settings["extend_by"]))
            except OSError as error:
                return self.renew_failed(error)
        try:
            expiry = reported_expiry(self.vm, self.children.finish(process, EXTEND_TIMEOUT))
        except (OSError, subprocess.SubprocessError) as error:
            return self.renew_failed(error)
        expiry = expiry if expiry is not None else clock() + settings["extend_by"]
        try:
            with boat_run.run_lock(self.vm, f"VM renewal of run {self.vm}", self.base):
                saved = boat_run.load(self.vm, self.base)
                if saved.get("state") in ("starting", "active") and not boat_run.record_problem(saved):
                    saved["archive_after"] = expiry
                    boat_run.save(saved, self.base)
        except Exception as error:
            log(self.folder, f"renewed {self.vm}, but its new expiry could not be saved ({type(error).__name__}); "
                             f"checked again in {RENEW_INTERVAL} s")
            return
        log(self.folder, f"renewed {self.vm} by {settings['extend_by']} s; it now expires at "
                         + time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(expiry)))

    def renew_failed(self, error):
        status = getattr(error, "returncode", None)
        log(self.folder, f"renew failed: boat extend {self.vm} " +
            (f"exited with status {status}" if status is not None else f"did not answer ({type(error).__name__})")
            + f"; retried in {RENEW_INTERVAL} s")

    def renewing(self):
        """The renewal thread: a check (renew) every turn until the relay stops. It runs apart from the serve loop,
        so slow renewal I/O never holds up the relay's stop."""
        while not self.stopping.is_set():
            self.renew()
            self.stopping.wait(2)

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

    def settle_body(self, body, content_type, kinds):
        """The response body with request_secret results settled and tool lists filtered, in its own framing."""
        def handle(message):
            if isinstance(message, list):
                return [handle(item) for item in message]
            kind = kinds.get(json.dumps(message.get("id"))) if isinstance(message, dict) else None
            if kind == "secret":
                return self.settle(message)
            if kind == "tools":
                return filter_tools(message)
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

            def answer(self, value):
                data = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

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

            def credential(self):
                """The caller's opaque credential: exactly one canonical bearer header naming a live one."""
                values = self.headers.get_all("Authorization") or []
                if len(values) != 1:
                    return None
                match = re.fullmatch(r"Bearer (t3b_[A-Za-z0-9_-]{43})", values[0])
                if match is None or relay.credentials.token(match.group(1)) is None:
                    return None
                return match.group(1)

            def relay(self):
                if self.path != "/mcp":
                    return self.deny(404)
                opaque = self.credential()
                if opaque is None:
                    return self.deny(403)
                sessions = self.headers.get_all("Mcp-Session-Id") or []
                upstream_session = None
                if len(sessions) > 1:
                    return self.deny(400)
                if sessions:
                    upstream_session = relay.credentials.session_in(opaque, sessions[0])
                    if upstream_session is None:
                        return self.deny(404)  # MCP: an unknown session; the client starts a new one.
                try:
                    body = self.body()
                except ValueError:
                    return self.deny(413)
                kinds = {}
                if self.command == "POST":
                    forward, refusal, kinds = review_body(body)
                    if not forward:
                        log(relay.folder, f"refused an MCP request a Boat worker may not make: {names(body)}")
                        return self.answer(refusal) if refusal is not None else self.deny(403)
                token = relay.credentials.token(opaque)
                if token is None:
                    return self.deny(403)
                headers = {k: v for k, v in self.headers.items() if k.lower() in FORWARDED}
                headers["Host"] = f"127.0.0.1:{relay.record['t3_port']}"
                headers["Authorization"] = "Bearer " + token
                if upstream_session is not None:
                    headers["Mcp-Session-Id"] = upstream_session
                upstream = http.client.HTTPConnection("127.0.0.1", relay.record["t3_port"], timeout=None)
                try:
                    upstream.request(self.command, "/mcp", body=body if self.command == "POST" else None,
                                     headers=headers)
                    response = upstream.getresponse()
                except OSError:
                    return self.deny(502)
                try:
                    kept = [(k, v) for k, v in response.getheaders() if k.lower() not in DROPPED_RESPONSE]
                    issued = response.getheader("Mcp-Session-Id")
                    if issued is not None and UPSTREAM_SESSION.fullmatch(issued):
                        mine = relay.credentials.session_out(opaque, issued)
                        if mine is not None:
                            kept.append(("Mcp-Session-Id", mine))
                    if self.command == "DELETE" and sessions and response.status < 300:
                        relay.credentials.end_session(opaque, sessions[0])
                    if kinds:
                        data = relay.settle_body(response.read(), response.getheader("Content-Type", ""), kinds)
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
                owner = peer(self.connection)
                for line in self.rfile:
                    try:
                        request = json.loads(line)
                        op = request.get("op")
                        if op == "register":
                            mapping = request.get("credentials")
                            if owner is None or not isinstance(mapping, dict) or not mapping or not all(
                                    isinstance(o, str) and boat_run.OPAQUE.fullmatch(o) and isinstance(t, str)
                                    and boat_run.BEARER.fullmatch("Bearer " + t) and not boat_run.OPAQUE.fullmatch(t)
                                    for o, t in mapping.items()):
                                raise ValueError
                            if not relay.credentials.register(owner, mapping):
                                raise ValueError
                        elif op == "release":
                            if owner is None:
                                raise ValueError
                            relay.credentials.release(owner)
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
            self.renewal = threading.Thread(target=self.renewing, daemon=True)
            self.renewal.start()
            while not self.stopping.is_set() and self.active():
                if forward and (self.forward is None or self.forward.poll() is not None):
                    if self.forward is not None:
                        log(self.folder, f"reverse forward exited with status {self.forward.returncode}; restarting")
                    self.start_forward()
                self.credentials.prune()
                self.stopping.wait(2)
        finally:
            self.close()

    def close(self):
        self.stopping.set()  # Also when the run has ended: the renewal thread stops too.
        self.children.cancel()  # A renewal's running child process ends now; none starts after this.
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
        if self.renewal is not None:
            self.renewal.join(5)  # Its child, if any, has been ended; at most a local read or write is left.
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


def ensure(vm, base=None, wait=30, cancelled=None):
    """Make sure the run's relay is running; start it detached when none answers. Returns its ping reply.

    The relay is started under the run lock, and only while the run is starting or active, so a retirement (which
    ends the run under the same lock) never misses a relay started before it, and no relay starts after it. Its
    process is recorded before the lock is released. The wait for its answer happens outside the lock, bounded by
    `wait` seconds, and ends early once `cancelled` (a threading.Event) is set. Raises RunError naming what is
    unfinished: the run has ended, the relay exited before it answered, or it did not answer in time.
    """
    reply = call(vm, {"op": "ping"}, base, timeout=2)
    if reply and reply.get("ok"):
        return reply
    folder = boat_run.run_dir(vm, base)
    with boat_run.run_lock(vm, f"relay start of run {vm}", base):
        reply = call(vm, {"op": "ping"}, base, timeout=1)
        if reply and reply.get("ok"):
            return reply
        if boat_run.load(vm, base).get("state") not in ("starting", "active"):
            raise boat_run.RunError(f"the Boat worker run {vm} has ended; its relay is not started")
        recorded = recorded_relay(folder)
        if boat_run.same_process(recorded):
            process = None  # Another provider of the run has just started it; wait for it to answer.
        else:
            process = subprocess.Popen([sys.executable, str(Path(__file__).resolve()), vm],
                                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                       stderr=subprocess.DEVNULL, start_new_session=True, cwd="/")
            record_relay(folder, process.pid)
            recorded = boat_run.identity(process.pid)
    pid = process.pid if process is not None else recorded["pid"]
    deadline = time.monotonic() + wait
    while time.monotonic() < deadline:
        if cancelled is not None and cancelled.is_set():
            raise boat_run.RunError(f"the provider was stopped while the relay of run {vm} was starting")
        reply = call(vm, {"op": "ping"}, base, timeout=1)
        if reply and reply.get("ok"):
            return reply
        if (process.poll() is not None) if process is not None else not boat_run.same_process(recorded):
            raise boat_run.RunError(f"The relay of Boat worker run {vm} (PID {pid}) exited before it answered; "
                                    f"see {folder / 'relay.log'}")
        time.sleep(0.2)
    raise boat_run.RunError(f"The relay of Boat worker run {vm} (PID {pid}) did not answer within {wait:g} s; see "
                            f"{folder / 'relay.log'}")


def recorded_relay(folder):
    try:
        process = json.loads((Path(folder) / "relay.pid").read_text())
    except (OSError, ValueError):
        return None
    return process if isinstance(process, dict) else None


def record_relay(folder, pid):
    """Record the relay's process incarnation (boat_run.identity), the only form stop() ever signals."""
    process = boat_run.identity(pid)
    if process is not None:
        boat_run.boat_profile.write(Path(folder) / "relay.pid", json.dumps(process) + "\n")


def stop(vm, base=None, wait=10):
    """Stop the run's relay, if one runs, and verify that it has stopped; it also stops on its own once the run has
    ended. Raises RunError when the recorded relay still runs, or a relay still answers on the run's socket.

    Only the recorded relay incarnation is signalled, through a pidfd. A bare PID without its identity is never
    signalled: that relay still stops by itself within seconds once its run is no longer active.
    """
    folder = boat_run.run_dir(vm, base)
    path = folder / "relay.pid"
    process = recorded_relay(folder)
    if process is not None:
        boat_run.signal_process(process, signal.SIGTERM)
    deadline = time.monotonic() + wait
    while True:
        running = boat_run.same_process(process)
        answering = call(vm, {"op": "ping"}, base, timeout=1) is not None
        if not running and not answering:
            path.unlink(missing_ok=True)
            return
        if time.monotonic() >= deadline:
            break
        time.sleep(0.2)
    raise boat_run.RunError(f"the relay of run {vm} is still running"
                            + (f" (PID {process['pid']})" if running else " and answers on its control socket"))


def main(vm):
    os.umask(0o077)
    relay = Relay(vm)
    record_relay(relay.folder, os.getpid())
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
