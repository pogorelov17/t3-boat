"""Native worker runs: provider instance, wrapper, relay, secret delivery, start and stop.

These tests are simulated: Boat VMs are folders and T3's MCP endpoint is a double (native_fakes.py). The real
T3 0.1.11 and real provider flows are exercised separately (see tests/native_e2e/run.sh).
"""
import contextlib
import gc
import http.client
import io
import json
import os
import re
import shlex
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timezone
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import boat_profile
import boat_relay
import boat_run
from native_fakes import FakeT3, install_boat, install_t3, vm_path
from packages import write_package
from test_profile import save as save_profile
from test_t3_sessions import FakeT3Sessions

worker = SourceFileLoader("boat_worker_native_tests", str(ROOT / "bin/boat-worker")).load_module()

LEAD = {"codex": {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"},
        "claudeAgent": {"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"}}
CATALOG = {"codex": {"gpt-6.2-astra": ["low", "high"], "gpt-6.1-astra": ["high"], "gpt-6.2-luna": ["low"]},
           "claudeAgent": {"claude-opus-5-5": ["high", "max"], "claude-sonnet-5-5": ["high"]}}


def snapshot(instance, driver):
    option = boat_profile.OPTION[driver]
    return {"providers": [{
        "instanceId": instance, "driver": driver, "enabled": True, "installed": True, "status": "ready",
        "auth": {"status": "authenticated"},
        "models": [{"slug": model, "capabilities": {"optionDescriptors": [{
            "id": option, "type": "select", "options": [{"id": e} for e in efforts]}]}}
                   for model, efforts in CATALOG[driver].items()]}]}


def post(port, token, payload, path="/mcp"):
    request = urllib.request.Request(
        f"http://127.0.0.1:{port}{path}", data=json.dumps(payload).encode(), method="POST",
        headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                 **({"Authorization": "Bearer " + token} if token else {})})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode(), response.headers.get("Content-Type", "")
    except urllib.error.HTTPError as error:
        return error.code, "", ""


def message(text, content_type):
    if content_type.startswith("text/event-stream"):
        return json.loads(next(line[5:] for line in text.splitlines() if line.startswith("data:")))
    return json.loads(text)


def gone(pid):
    """Whether process `pid` has exited (a zombie counts as exited). One read of /proc, so a process reaped at any
    moment counts as exited instead of raising."""
    try:
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] in ("Z", "X")
    except (FileNotFoundError, ProcessLookupError):
        return True


def secret_call(request_id, label="Deploy key", client="secret-1"):
    return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call", "params": {
        "name": "request_secret", "arguments": {"label": label, "reason": "test", "delivery": "file",
                                                "clientRequestId": client}}}


class NativeBase(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.boat = self.home / "fakeboat"
        tools = self.home / "tools"
        install_boat(tools, self.boat)
        self.env = {"HOME": str(self.home), "PATH": f"{tools}:{os.environ['PATH']}", "PYTHONDONTWRITEBYTECODE": "1",
                    "GIT_CONFIG_NOSYSTEM": "1", "FAKE_BOAT_ROOT": str(self.boat), "FAKE_BOAT_COORD": str(self.home)}
        patcher = patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.t3 = FakeT3(boat_run.secrets_dir())
        self.addCleanup(self.t3.close)
        os.environ["T3_BOAT_T3_PORT"] = str(self.t3.port)

    def run_record(self, vm="bx_one", provider="codex", state="active"):
        record = boat_run.new_record(vm, provider, LEAD[provider]["model"], "high", "a worker",
                                     self.home / "projects/o/r")
        record["state"] = state
        boat_run.save(record)
        return record

    def relay(self, vm, deliver=None):
        relay = boat_relay.Relay(vm, deliver=deliver)
        thread = threading.Thread(target=relay.serve, daemon=True)
        thread.start()
        self.addCleanup(lambda: (relay.stopping.set(), thread.join(15)))
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            record = boat_run.load(vm)
            if relay.proxy and boat_relay.call(vm, {"op": "ping"}) and self.forward_ready(record["remote_port"]):
                return relay
            time.sleep(0.1)
        self.fail("relay did not start")

    def grant(self, vm, thread):
        """T3 issues `thread` an MCP token; a provider process (here, this test) registers an opaque credential."""
        token = self.t3.issue(thread)
        opaque = boat_run.new_credential()
        reply = boat_relay.call(vm, {"op": "register", "credentials": {opaque: token}})
        self.assertTrue(reply and reply["ok"], reply)
        return opaque, token

    def threads(self, instance="boat-bx_one", **statuses):
        """T3 as the relay's renewal check sees it: each thread in `statuses` bound to a session of `instance` in
        T3's database, with that status in `t3 thread show` (FAKE_T3_ROOT). Returns the fake T3 CLI's folder."""
        root = self.home / "faket3"
        install_t3(self.home / "tools", root)
        os.environ["FAKE_T3_ROOT"] = str(root)
        os.environ["FAKE_T3_INSTANCE"] = instance
        if not hasattr(self, "sessions_db"):
            self.sessions_db = FakeT3Sessions(self.home)
        if statuses:
            self.sessions_db.session("session-" + "-".join(statuses), instance, threads=tuple(statuses))
        known = json.loads((root / "threads.json").read_text()) if (root / "threads.json").exists() else {}
        (root / "threads.json").write_text(json.dumps(dict(known, **statuses)))
        return root

    def extends(self):
        path = self.boat / "extends"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @staticmethod
    def forward_ready(port):
        import socket
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            return True
        except OSError:
            return False


class RelayTests(NativeBase):
    def test_the_vm_reaches_only_mcp_and_only_with_a_credential_of_this_run(self):
        record = self.run_record()
        self.relay("bx_one")
        port = record["remote_port"]
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        unregistered = boat_run.new_credential()
        self.assertEqual(post(port, None, ping)[0], 403)
        self.assertEqual(post(port, unregistered, ping)[0], 403)
        mine, upstream = self.grant("bx_one", "child-1")
        lead = self.t3.issue("lead-thread")
        self.assertEqual(post(port, mine, ping)[0], 200)
        # T3's own tokens are never accepted from the VM, not even the one behind this run's credential.
        self.assertEqual(post(port, upstream, ping)[0], 403)
        self.assertEqual(post(port, lead, ping)[0], 403)
        for path in ("/", "/api/auth/websocket-ticket/rpc", "/mcp/../api", "/mcp?x=1", "/.well-known/t3/environment"):
            self.assertEqual(post(port, mine, ping, path)[0], 404, path)
        self.assertTrue(all(path == "/mcp" for path, _, _ in self.t3.requests))
        # T3 received the T3 token behind the credential, never the credential itself.
        self.assertEqual({token for _, token, _ in self.t3.requests}, {upstream})
        boat_relay.call("bx_one", {"op": "release"})
        self.assertEqual(post(port, mine, ping)[0], 403)

    def test_exactly_one_canonical_authorization_header_is_accepted_and_only_t3s_reaches_t3(self):
        record = self.run_record()
        self.relay("bx_one")
        mine, upstream = self.grant("bx_one", "child-1")
        other, _ = self.grant("bx_one", "child-2")
        ping = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}).encode()

        def raw(headers):
            connection = http.client.HTTPConnection("127.0.0.1", record["remote_port"], timeout=30)
            connection.putrequest("POST", "/mcp", skip_accept_encoding=True)
            for name, value in headers:
                connection.putheader(name, value)
            connection.putheader("Content-Type", "application/json")
            connection.putheader("Content-Length", str(len(ping)))
            connection.endheaders(ping)
            status = connection.getresponse().status
            connection.close()
            return status

        before = len(self.t3.requests)
        for headers in ([("Authorization", "Bearer " + mine), ("Authorization", "Bearer " + other)],
                        [("Authorization", "Bearer " + mine), ("authorization", "Bearer " + mine)],
                        [("Authorization", "bearer " + mine)], [("Authorization", "Bearer  " + mine)],
                        [("Authorization", "Bearer " + mine + " x")], [("Authorization", "Basic " + mine)],
                        [("Authorization", "Bearer " + upstream)]):
            with self.subTest(headers=[name for name, _ in headers]):
                self.assertEqual(raw(headers), 403)
        self.assertEqual(len(self.t3.requests), before)  # Refused here; T3 never saw them.
        self.assertEqual(raw([("Authorization", "Bearer " + mine), ("Cookie", "t3=session"),
                              ("Proxy-Authorization", "Bearer " + upstream), ("X-Forwarded-For", "1.2.3.4"),
                              ("Mcp-Protocol-Version", "2025-06-18")]), 200)
        received = dict(self.t3.received[-1]["headers"])
        self.assertEqual([v for k, v in self.t3.received[-1]["headers"] if k == "authorization"],
                         ["Bearer " + upstream])
        for name in ("cookie", "proxy-authorization", "x-forwarded-for"):
            self.assertNotIn(name, received)
        self.assertEqual(received["mcp-protocol-version"], "2025-06-18")

    def test_mcp_sessions_are_opaque_and_bound_to_the_credential_that_opened_them(self):
        record = self.run_record()
        self.relay("bx_one")
        mine, _ = self.grant("bx_one", "child-1")
        other, _ = self.grant("bx_one", "child-2")
        port = record["remote_port"]
        initialize = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}

        def send(credential, session=None):
            headers = {"Content-Type": "application/json", "Authorization": "Bearer " + credential}
            if session:
                headers["Mcp-Session-Id"] = session
            request = urllib.request.Request(f"http://127.0.0.1:{port}/mcp", data=json.dumps(initialize).encode(),
                                             headers=headers, method="POST")
            try:
                with urllib.request.urlopen(request, timeout=30) as response:
                    return response.status, response.headers.get("Mcp-Session-Id"), response.headers.get("Set-Cookie")
            except urllib.error.HTTPError as error:
                return error.code, None, None

        status, session, cookie = send(mine)
        self.assertEqual(status, 200)
        self.assertRegex(session, r"^t3s_")
        self.assertNotIn("child-1", session)  # T3's own session ID stays here.
        self.assertIsNone(cookie)
        self.assertEqual(send(mine, session)[0], 200)
        self.assertEqual(self.t3.received[-1]["headers"].count(("mcp-session-id", "session-child-1")), 1)
        self.assertEqual(send(other, session)[0], 404)  # Another process cannot continue this session...
        self.assertEqual(send(mine, "session-child-1")[0], 404)  # ...nor name T3's session ID directly.

    def test_only_own_thread_tools_reach_t3_and_tools_list_shows_only_them(self):
        record = self.run_record()
        self.relay("bx_one")
        mine, _ = self.grant("bx_one", "child-1")
        port = record["remote_port"]

        def tool(name, arguments=None, request_id=1):
            return {"jsonrpc": "2.0", "id": request_id, "method": "tools/call",
                    "params": {"name": name, "arguments": arguments or {}}}

        before = len(self.t3.received)
        refused = [tool("t3_thread_list"), tool("t3_thread_send", {"threadId": "lead", "message": "x"}),
                   tool("delegate_task", {"task": "x"}), tool("t3_project_list"), tool("REQUEST_SECRET"),
                   tool("request_secret", {"label": "x", "reason": "y", "threadId": "lead"}),
                   tool("send_to_user", {"message": "x", "threadId": "lead"}),
                   {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "send_to_user",
                                                                                  "arguments": "x"}}]
        for payload in refused:
            with self.subTest(payload=payload["params"]):
                status, body, kind = post(port, mine, payload)
                self.assertEqual(status, 200)
                reply = message(body, kind)
                self.assertEqual(reply["id"], 1)
                self.assertTrue(reply["result"]["isError"])
                self.assertIn("T3 Boat", reply["result"]["content"][0]["text"])
        for method in ("resources/list", "resources/read", "prompts/get", "logging/setLevel", "completion/complete",
                       "sampling/createMessage"):
            with self.subTest(method=method):
                reply = message(*post(port, mine, {"jsonrpc": "2.0", "id": 2, "method": method,
                                                   "params": {"uri": "file:///etc/passwd"}})[1:])
                self.assertEqual(reply["error"]["code"], -32601)
        # A batch with one refused request reaches T3 not at all; so does an unknown notification or no JSON.
        batch = [{"jsonrpc": "2.0", "id": 3, "method": "ping"}, tool("t3_thread_list", request_id=4)]
        replies = message(*post(port, mine, batch)[1:])
        self.assertEqual(sorted(reply["id"] for reply in replies), [3, 4])
        self.assertEqual(post(port, mine, {"jsonrpc": "2.0", "method": "notifications/roots/list_changed"})[0], 403)
        self.assertEqual(post(port, mine, [])[0], 403)
        self.assertEqual(len(self.t3.received), before)
        log = (boat_run.run_dir("bx_one") / "relay.log").read_text()
        self.assertIn("refused an MCP request a Boat worker may not make: tools/call t3_thread_send", log)
        self.assertIn("refused an MCP request a Boat worker may not make: resources/read", log)
        self.assertNotIn("lead", log)  # Names only; never arguments.
        # Allowed: the protocol, notifications, and the own-thread tools.
        self.assertEqual(post(port, mine, {"jsonrpc": "2.0", "method": "notifications/initialized"})[0], 202)
        self.assertEqual(message(*post(port, mine, tool("send_to_user", {"message": "hello"}))[1:])["result"],
                         {"content": [{"type": "text", "text": "pong"}]})
        for sse in (False, True):
            self.t3.sse = sse
            listed = message(*post(port, mine, {"jsonrpc": "2.0", "id": 5, "method": "tools/list"})[1:])
            self.assertEqual([t["name"] for t in listed["result"]["tools"]], ["request_secret", "send_to_user"])
        methods = [entry["message"].get("method") or entry["message"].get("params", {}).get("name")
                   for entry in self.t3.received[before:]]
        self.assertEqual(methods, ["notifications/initialized", "tools/call", "tools/list", "tools/list"])

    def test_the_control_socket_trusts_the_kernel_not_the_caller(self):
        self.run_record()
        self.relay("bx_one")
        mine, _ = self.grant("bx_one", "child-1")
        record = boat_run.load("bx_one")
        # Another process can neither release this process's credentials nor take one over.
        script = ("import json, sys; sys.path.insert(0, sys.argv[1]); import boat_relay;"
                  "print(json.dumps([boat_relay.call('bx_one', {'op': 'release', 'owner': int(sys.argv[2])}),"
                  "boat_relay.call('bx_one', {'op': 'register', 'credentials': {sys.argv[3]: 'stolen'}})]))")
        replies = json.loads(subprocess.run([sys.executable, "-c", script, str(ROOT / "lib"), str(os.getpid()), mine],
                                            capture_output=True, text=True, check=True).stdout)
        self.assertEqual(replies, [{"ok": True, "port": replies[0]["port"]}, {"ok": False}])
        self.assertEqual(post(record["remote_port"], mine, {"jsonrpc": "2.0", "id": 1, "method": "ping"})[0], 200)
        for bad in ({}, {"x": "token"}, {mine: boat_run.new_credential()}, {boat_run.new_credential(): "a\r\nb"},
                    "not a mapping"):
            with self.subTest(bad=bad):
                self.assertEqual(boat_relay.call("bx_one", {"op": "register", "credentials": bad}), {"ok": False})

    def test_credentials_of_an_exited_or_reused_process_are_dropped(self):
        credentials = boat_relay.Credentials()
        me = boat_run.identity(os.getpid())
        self.assertIsNotNone(me)
        reused = dict(me, start=me["start"] + 1)  # Same PID, another incarnation.
        live, stale = boat_run.new_credential(), boat_run.new_credential()
        self.assertTrue(credentials.register(me, {live: "t-live"}))
        self.assertTrue(credentials.register(reused, {stale: "t-stale"}))
        self.assertFalse(credentials.register(reused, {live: "t-other"}))
        credentials.prune()
        self.assertEqual(credentials.token(live), "t-live")
        self.assertIsNone(credentials.token(stale))

    def test_a_credential_is_revoked_at_its_next_use_once_its_process_has_exited(self):
        credentials = boat_relay.Credentials()
        child = subprocess.Popen(["sleep", "60"])
        self.addCleanup(child.kill)
        opaque = boat_run.new_credential()
        self.assertTrue(credentials.register(boat_run.identity(child.pid), {opaque: "t-child"}))
        session = credentials.session_out(opaque, "upstream-1")
        self.assertEqual((credentials.token(opaque), credentials.session_in(opaque, session)),
                         ("t-child", "upstream-1"))
        child.kill()
        child.wait()
        # No prune has run: the lookup itself finds the owner gone, and revokes the whole mapping.
        self.assertIsNone(credentials.session_in(opaque, session))
        self.assertIsNone(credentials.token(opaque))
        self.assertIsNone(credentials.session_out(opaque, "upstream-2"))
        self.assertEqual((credentials.upstream, credentials.sessions, credentials.owners), ({}, {}, {}))

    def test_the_relay_refuses_a_credential_whose_process_has_exited_without_waiting_for_a_prune(self):
        record = self.run_record()
        relay = self.relay("bx_one")
        relay.credentials.prune = lambda: None  # Only the lookup can revoke it here.
        token = self.t3.issue("child-gone")
        opaque = boat_run.new_credential()
        script = ("import json, sys, time; sys.path.insert(0, sys.argv[1]); import boat_relay;"
                  "print(json.dumps(boat_relay.call('bx_one', {'op': 'register', 'credentials': {sys.argv[2]: "
                  "sys.argv[3]}})), flush=True); time.sleep(60)")
        owner = subprocess.Popen([sys.executable, "-c", script, str(ROOT / "lib"), opaque, token],
                                 stdout=subprocess.PIPE, text=True)
        self.addCleanup(owner.kill)
        self.assertTrue(json.loads(owner.stdout.readline())["ok"])
        ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
        self.assertEqual(post(record["remote_port"], opaque, ping)[0], 200)
        owner.kill()  # SIGKILL: the process never releases its credential itself.
        owner.wait()
        before = len(self.t3.requests)
        self.assertEqual(post(record["remote_port"], opaque, ping)[0], 403)
        self.assertEqual(len(self.t3.requests), before)

    def test_a_secret_file_reaches_the_vm_atomically_before_the_result_reaches_the_provider(self):
        for sse in (False, True):
            with self.subTest(sse=sse):
                self.t3.sse = sse
                vm = "bx_sse" if sse else "bx_json"
                record = self.run_record(vm)
                self.relay(vm)
                token, _ = self.grant(vm, "child-" + vm)
                os.environ["FAKE_BOAT_SSH_DELAY"] = "0.5"  # A slow copy: the result must still wait for it.
                status, body, kind = post(record["remote_port"], token, secret_call(7))
                os.environ.pop("FAKE_BOAT_SSH_DELAY")
                self.assertEqual(status, 200)
                reply = message(body, kind)
                self.assertEqual(reply["id"], 7)
                path = reply["result"]["structuredContent"]["file"]
                self.assertEqual(Path(path).parent, boat_run.secrets_dir())
                delivered = vm_path(self.boat, vm, path)
                self.assertEqual(delivered.read_text(), f"value-for-child-{vm}")
                self.assertEqual(delivered.stat().st_mode & 0o777, 0o600)
                self.assertEqual(delivered.parent.stat().st_mode & 0o777, 0o700)
                self.assertEqual([p.name for p in delivered.parent.iterdir()], [delivered.name])  # No staging file is left.

    def test_simultaneous_same_label_requests_of_two_runs_each_receive_only_their_own_file(self):
        records = {vm: self.run_record(vm) for vm in ("bx_left", "bx_right")}
        tokens = {}
        for vm in records:
            self.relay(vm)
            tokens[vm], _ = self.grant(vm, "child-" + vm)
        self.t3.delay = 1.0
        replies = {}

        def ask(vm):
            replies[vm] = post(records[vm]["remote_port"], tokens[vm], secret_call(1, "Same label", "same-id"))

        threads = [threading.Thread(target=ask, args=(vm,)) for vm in records]
        started = time.monotonic()
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertLess(time.monotonic() - started, 1.9)  # Both requests were open at the same time.
        files = {}
        for vm, (status, body, kind) in replies.items():
            self.assertEqual(status, 200)
            files[vm] = message(body, kind)["result"]["structuredContent"]["file"]
        self.assertNotEqual(files["bx_left"], files["bx_right"])
        for vm, other in (("bx_left", "bx_right"), ("bx_right", "bx_left")):
            folder = vm_path(self.boat, vm, boat_run.secrets_dir())
            self.assertEqual(sorted(p.name for p in folder.iterdir()), [Path(files[vm]).name])
            self.assertEqual((folder / Path(files[vm]).name).read_text(), f"value-for-child-{vm}")
            self.assertFalse((folder / Path(files[other]).name).exists())

    def test_only_a_delivery_file_t3_wrote_is_ever_sent(self):
        record = self.run_record()
        sent = []
        self.relay("bx_one", deliver=sent.append)
        token, upstream = self.grant("bx_one", "child")
        secrets = boat_run.secrets_dir()
        secrets.mkdir(parents=True, exist_ok=True)
        (secrets / ("a" * 32)).write_text("x")
        os.symlink(secrets / ("a" * 32), secrets / ("b" * 32))
        (secrets / "notes").write_text("x")
        outside = self.home / ("c" * 32)
        outside.write_text("x")
        for named in ("/etc/passwd", str(outside), str(secrets / ("b" * 32)), str(secrets / "notes"),
                      str(secrets / ("d" * 32)), str(secrets / ".." / ("c" * 32)), 42):
            with self.subTest(named=named):
                self.t3.answer = lambda thread, arguments: {"structuredContent": {"status": "saved", "file": named}}
                status, body, kind = post(record["remote_port"], token, secret_call(3))
                reply = message(body, kind)
                if isinstance(named, str):
                    self.assertTrue(reply["result"]["isError"])
                    self.assertNotIn("structuredContent", reply["result"])
                    self.assertNotIn(named, json.dumps(reply))
        self.assertEqual(sent, [])
        # A file the VM merely names in its request is never read: only T3's result decides. (Since the relay
        # checks request_secret's arguments, such a request does not even reach T3.)
        self.t3.answer = lambda thread, arguments: {"structuredContent": {"status": "declined"}}
        payload = secret_call(4)
        payload["params"]["arguments"]["file"] = str(secrets / ("a" * 32))
        before = len(self.t3.received)
        reply = message(*post(record["remote_port"], token, payload)[1:])
        self.assertTrue(reply["result"]["isError"])
        self.assertEqual(len(self.t3.received), before)
        reply = message(*post(record["remote_port"], token, secret_call(4))[1:])
        self.assertEqual(reply["result"], {"structuredContent": {"status": "declined"}})
        self.assertEqual(sent, [])

    def test_a_failed_copy_becomes_a_tool_error_instead_of_a_missing_path(self):
        record = self.run_record()

        def broken(path):
            raise subprocess.CalledProcessError(255, "boat")

        self.relay("bx_one", deliver=broken)
        token, upstream = self.grant("bx_one", "child")
        reply = message(*post(record["remote_port"], token, secret_call(5))[1:])
        self.assertTrue(reply["result"]["isError"])
        self.assertIn("could not deliver", reply["result"]["content"][0]["text"])
        log = (boat_run.run_dir("bx_one") / "relay.log").read_text()
        self.assertNotIn(token, log)
        self.assertNotIn(upstream, log)

    def test_the_reverse_forward_listens_on_the_vm_port_and_reaches_the_relay_here(self):
        # Boat's reverse forward: --local is the port inside the VM, --remote the port on this server.
        record = self.run_record()
        relay = self.relay("bx_one")
        (line,) = (self.boat / "forwards").read_text().splitlines()
        self.assertEqual(line, f"bx_one {record['remote_port']} {relay.proxy.server_address[1]}")
        deadline = time.monotonic() + 10
        while "reverse forward ready" not in (boat_run.run_dir("bx_one") / "relay.log").read_text():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)

    def test_a_forward_whose_ports_are_inverted_is_refused(self):
        # A Boat CLI that reports the forward the other way round (its VM port is not the run's) is not used.
        record = self.run_record()
        relay = boat_relay.Relay("bx_one")
        relay.proxy = type("Proxy", (), {"server_address": ("127.0.0.1", 1)})()
        event = {"direction": "reverse", "event": "forward", "id": "bx_one", "localPort": record["remote_port"],
                 "sandboxPort": 1}
        self.assertFalse(relay.forward_matches(event))
        self.assertTrue(relay.forward_matches(dict(event, localPort=1, sandboxPort=record["remote_port"])))
        self.assertFalse(relay.forward_matches(dict(event, localPort=1, sandboxPort=record["remote_port"],
                                                    id="bx_two")))

    def test_the_relay_stops_once_the_run_has_ended(self):
        record = self.run_record()
        relay = self.relay("bx_one")
        record["state"] = "ended"
        boat_run.save(record)
        deadline = time.monotonic() + 10
        while boat_relay.call("bx_one", {"op": "ping"}, timeout=1) and time.monotonic() < deadline:
            time.sleep(0.2)
        self.assertIsNone(boat_relay.call("bx_one", {"op": "ping"}, timeout=1))
        self.assertFalse(self.forward_ready(record["remote_port"]))
        self.assertIsNotNone(relay.forward.poll())

    # VM renewal (vm_lifetime.py) -------------------------------------------------------------------------------------
    # The relay's clocks are controlled: self.now is the wall time it sees, self.elapsed its monotonic clock, which
    # spaces its checks. advance() moves both, as time passes; a test moves self.now alone to step the wall clock.
    # Boat's expiry in its answer is fixed here.
    EXPIRY = "2026-11-30T16:00:00.000Z"

    def renewal_run(self, left, age=3000, state="active", lifetime=True, **statuses):
        """A run whose VM was created `age` seconds before self.now and has `left` seconds left, with the default
        lifetime settings, and T3 threads bound to its instance with `statuses`."""
        self.now = time.time()
        self.elapsed = 1000.0
        self.clock = patch.object(boat_relay, "clock", side_effect=lambda: self.now)
        self.clock.start()
        self.addCleanup(self.clock.stop)
        monotonic = patch.object(boat_relay, "monotonic", side_effect=lambda: self.elapsed, create=True)
        monotonic.start()
        self.addCleanup(monotonic.stop)
        record = self.run_record(state=state)
        record["created"] = datetime.fromtimestamp(self.now - age, timezone.utc).isoformat(timespec="seconds")
        if lifetime:
            record["vm_lifetime"] = dict(boat_relay.vm_lifetime.DEFAULTS)
            record["archive_after"] = self.now + left
        boat_run.save(record)
        self.assertIsNone(boat_run.record_problem(record))
        self.t3_root = self.threads(**statuses)
        (self.boat / "extend-output").write_text(json.dumps({"sandbox": {"id": "bx_one", "archiveAfter": self.EXPIRY,
                                                                         "ttlSeconds": 3600}}))
        return record

    def advance(self, seconds):
        self.now += seconds
        self.elapsed += seconds

    def relay_log(self):
        path = boat_run.run_dir("bx_one") / "relay.log"
        return path.read_text() if path.exists() else ""

    def wait_for(self, condition, what, seconds=10):
        deadline = time.monotonic() + seconds
        while not condition():
            if time.monotonic() >= deadline:
                self.fail(f"{what} did not happen within {seconds} s")
            time.sleep(0.1)

    def test_a_running_child_renews_a_vm_with_little_time_left_exactly_once_and_records_its_expiry(self):
        self.renewal_run(600, **{"child-1": "running"})
        self.relay("bx_one")
        self.wait_for(lambda: "renewed" in self.relay_log(), "the renewal")
        self.assertEqual(self.extends(), [["extend", "bx_one", "--ttl", "3600", "--json"]])
        expiry = datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc).timestamp()
        self.assertEqual(boat_run.load("bx_one")["archive_after"], expiry)
        boat_run.saved("bx_one")  # Still a record this server writes (raises BadRecord otherwise).
        time.sleep(4.5)  # Two more turns of the relay's loop within the same minute: no second renewal.
        self.assertEqual(len(self.extends()), 1)
        self.assertEqual(self.relay_log().count("renewed"), 1)

    def test_a_second_check_within_a_minute_asks_nothing(self):
        record = self.renewal_run(600, **{"child-1": "running"})
        relay = boat_relay.Relay("bx_one")
        relay.renew()
        self.assertEqual(len(self.extends()), 1)
        boat_run.save(dict(boat_run.load("bx_one"), archive_after=self.now + 600))  # As if it were not renewed.
        calls = (self.t3_root / "calls").read_text()
        for later in (1, 30, 59):
            self.now = record["archive_after"] - 600 + later
            self.elapsed = 1000.0 + later
            relay.renew()
        self.assertEqual(len(self.extends()), 1)
        self.assertEqual((self.t3_root / "calls").read_text(), calls)  # T3 was not asked either.
        self.advance(1)  # 60 s after the first check.
        relay.renew()
        self.assertEqual(len(self.extends()), 2)

    def test_no_renewal_while_no_bound_thread_is_running(self):
        for statuses in ({"child-1": "completed"}, {}):
            with self.subTest(statuses=statuses):
                (self.boat / "extends").unlink(missing_ok=True)
                self.renewal_run(600, **statuses)
                boat_relay.Relay("bx_one").renew()
                self.assertEqual(self.extends(), [])
                self.assertNotIn("renewed", self.relay_log())

    def test_no_renewal_for_an_ended_run_whose_relay_stops(self):
        record = self.renewal_run(600, **{"child-1": "running"})
        relay = boat_relay.Relay("bx_one")
        boat_run.save(dict(record, state="ended", ended=boat_run.now()))
        relay.renew()
        self.assertEqual(self.extends(), [])
        thread = threading.Thread(target=relay.serve, kwargs={"forward": False}, daemon=True)
        thread.start()
        thread.join(15)
        self.assertFalse(thread.is_alive())  # The relay stopped without a renewal.
        self.assertEqual(self.extends(), [])

    def test_no_renewal_once_the_vm_reaches_its_maximum_lifetime_which_is_logged_once(self):
        self.renewal_run(600, age=43200, **{"child-1": "running"})
        relay = boat_relay.Relay("bx_one")
        for _ in range(3):
            relay.renew()
            self.advance(61)
        self.assertEqual(self.extends(), [])
        self.assertEqual(self.relay_log().count("renewal stopped: max lifetime reached"), 1)

    def test_no_renewal_while_more_than_renew_before_expiry_is_left(self):
        self.renewal_run(3000, **{"child-1": "running"})
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(self.extends(), [])
        self.assertFalse((self.t3_root / "calls").exists())  # Nothing was due, so T3 was not asked.

    def test_a_failed_renewal_is_logged_and_retried_a_minute_later_while_the_relay_keeps_serving(self):
        record = self.renewal_run(600, **{"child-1": "running"})
        (self.boat / "extend-status").write_text("1")
        self.relay("bx_one")
        self.wait_for(lambda: "renew failed" in self.relay_log(), "the failed renewal")
        self.assertEqual(len(self.extends()), 1)
        self.assertEqual(boat_run.load("bx_one")["archive_after"], record["archive_after"])
        self.assertTrue(boat_relay.call("bx_one", {"op": "ping"})["ok"])
        self.assertTrue(self.forward_ready(record["remote_port"]))
        self.advance(61)
        self.wait_for(lambda: len(self.extends()) == 2, "the retry")
        self.wait_for(lambda: self.relay_log().count("renew failed") == 2, "the second failure's log line")
        (self.boat / "extend-status").unlink()
        self.advance(61)
        self.wait_for(lambda: "renewed" in self.relay_log(), "the renewal after the failures")
        self.assertEqual(len(self.extends()), 3)
        self.assertTrue(boat_relay.call("bx_one", {"op": "ping"})["ok"])

    def test_a_run_saved_without_lifetime_settings_is_never_renewed(self):
        self.renewal_run(600, lifetime=False, **{"child-1": "running"})
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(self.extends(), [])

    def test_an_unknown_turn_status_is_logged_and_counts_as_running(self):
        self.renewal_run(600, **{"child-1": "running"})
        (self.t3_root / "fail").touch()
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(len(self.extends()), 1)
        self.assertIn("turn status unknown", self.relay_log())

    def test_a_finished_turn_reported_after_the_lookups_deadline_is_unknown_and_renews(self):
        self.renewal_run(600, **{"child-1": "completed"})
        real_run = boat_relay.Children.run

        def late_run(children, command, timeout):
            output = real_run(children, command, timeout)
            self.elapsed += boat_relay.LOOKUP_TIMEOUT + 1  # The answer came after the whole lookup's deadline.
            return output

        with patch.object(boat_relay.Children, "run", late_run):
            boat_relay.Relay("bx_one").renew()
        self.assertEqual(len(self.extends()), 1)
        self.assertIn("turn status unknown", self.relay_log())

    def test_without_boats_expiry_the_renewal_records_now_plus_extend_by(self):
        self.renewal_run(600, **{"child-1": "running"})
        (self.boat / "extend-output").write_text(json.dumps({"sandbox": {"id": "bx_one"}}))
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(boat_run.load("bx_one")["archive_after"], self.now + 3600)

    # Repair round 1 (B1, B3, B4, B5): each case a renewal check met on the PR head that renewed wrongly or stopped.
    def during_lookup(self, action):
        """Patch the turn lookup so that `action` happens while T3 is being asked (after the first checks)."""
        lookup = boat_relay.turn_running

        def slow_lookup(*args, **kwargs):
            running = lookup(*args, **kwargs)
            action()
            return running
        return patch.object(boat_relay, "turn_running", side_effect=slow_lookup)

    def test_a_retirement_that_finishes_during_the_turn_lookup_admits_no_renewal(self):
        self.renewal_run(600, **{"child-1": "running"})
        relay = boat_relay.Relay("bx_one")

        def retire():
            with patch("sys.stderr"):
                worker.end_run(boat_run.load("bx_one"))
        with self.during_lookup(retire):
            relay.renew()
        self.assertEqual(boat_run.load("bx_one")["state"], "ended")
        self.assertEqual(self.extends(), [])
        self.assertNotIn("renewed", self.relay_log())

    def test_the_maximum_lifetime_reached_during_the_turn_lookup_admits_no_renewal(self):
        self.renewal_run(600, age=43198, **{"child-1": "running"})  # 2 s below the 12 h limit when checked.
        with self.during_lookup(lambda: self.advance(5)):
            boat_relay.Relay("bx_one").renew()
        self.assertEqual(self.extends(), [])
        self.assertNotIn("renewed", self.relay_log())

    def test_an_undecodable_diagnostic_of_a_failed_extend_is_logged_and_the_relay_keeps_serving(self):
        record = self.renewal_run(600, **{"child-1": "running"})
        (self.boat / "extend-status").write_text("1")
        (self.boat / "extend-stderr").write_bytes(b"\xff\xfe not text\n")
        relay = self.relay("bx_one")
        self.wait_for(lambda: "renew failed" in self.relay_log(), "the failed renewal's log line")
        self.assertIn("exited with status 1", self.relay_log())
        self.assertTrue(boat_relay.call("bx_one", {"op": "ping"})["ok"])
        self.assertFalse(relay.stopping.is_set())
        self.assertEqual(boat_run.load("bx_one")["archive_after"], record["archive_after"])
        self.advance(61)
        self.wait_for(lambda: len(self.extends()) == 2, "the retry")
        self.wait_for(lambda: self.relay_log().count("renew failed") == 2, "the retry's log line")
        self.assertTrue(boat_relay.call("bx_one", {"op": "ping"})["ok"])
        self.assertNotIn("relay stopped", self.relay_log())

    def test_a_missing_t3_projection_is_an_unknown_turn_status_that_renews(self):
        self.renewal_run(600, **{"child-1": "running"})
        database = boat_relay.t3_sessions.database(self.home)
        for path in database.parent.glob(database.name + "*"):  # The file and its WAL, moved away.
            path.rename(path.with_name("moved-" + path.name))
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(len(self.extends()), 1)
        self.assertEqual(self.relay_log().count("turn status unknown"), 1)

    def test_a_readable_projection_without_bindings_renews_nothing(self):
        self.renewal_run(600)
        self.assertTrue(boat_relay.t3_sessions.database(self.home).is_file())
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(self.extends(), [])
        self.assertNotIn("turn status unknown", self.relay_log())

    def test_a_null_thread_status_is_unknown_and_renews(self):
        self.renewal_run(600, **{"child-1": None})
        boat_relay.Relay("bx_one").renew()
        self.assertEqual(len(self.extends()), 1)
        self.assertEqual(self.relay_log().count("turn status unknown"), 1)

    def test_a_backwards_wall_clock_step_admits_no_second_check_within_a_minute(self):
        self.renewal_run(600, **{"child-1": "running"})
        relay = boat_relay.Relay("bx_one")
        relay.renew()
        self.assertEqual(len(self.extends()), 1)
        # Renewed, but Boat's reported expiry is still within renew_before_expiry.
        boat_run.save(dict(boat_run.load("bx_one"), archive_after=self.now + 600))
        self.now -= 1  # The wall clock steps back 1 s; no time has passed.
        relay.renew()
        self.assertEqual(len(self.extends()), 1)
        # After a failed extend too.
        (self.boat / "extend-status").write_text("1")
        self.advance(60)
        relay.renew()
        self.assertEqual(len(self.extends()), 2)
        self.now -= 1
        relay.renew()
        self.assertEqual(len(self.extends()), 2)
        self.advance(59)
        relay.renew()
        self.assertEqual(len(self.extends()), 2)
        self.advance(1)  # 60 s after the failed check.
        relay.renew()
        self.assertEqual(len(self.extends()), 3)


class RenewalHelperTests(NativeBase):
    """What the relay's renewal check asks: whether a turn of the run is running, and Boat to extend the VM."""

    def extend(self, vm, seconds):
        """`boat extend` as the relay's renewal check runs it (Relay.check_renewal): started with Children.start,
        waited for with Children.finish, and Boat's answer read with reported_expiry."""
        children = boat_relay.Children()
        process = children.start(boat_relay.extend_command(vm, seconds))
        return boat_relay.reported_expiry(vm, children.finish(process, boat_relay.EXTEND_TIMEOUT))

    def test_a_turn_is_running_when_one_bound_thread_of_the_instance_is_running(self):
        self.threads(**{"child-1": "completed", "child-2": "running"})
        self.threads(instance="boat-bx_other", **{"other-1": "running"})
        self.assertIs(boat_relay.turn_running("boat-bx_one"), True)

    def test_no_turn_is_running_when_every_bound_thread_reports_another_status_or_none_is_bound(self):
        root = self.threads(**{"child-1": "completed", "child-2": "interrupted"})
        self.threads(instance="boat-bx_other", **{"other-1": "running"})
        self.assertIs(boat_relay.turn_running("boat-bx_one"), False)
        self.assertIs(boat_relay.turn_running("boat-bx_none"), False)
        shown = {json.loads(line)[2] for line in (root / "calls").read_text().splitlines()}
        self.assertEqual(shown, {"child-1", "child-2"})  # Only threads bound to the asked instance.

    def test_the_turn_status_is_unknown_when_t3_or_its_bindings_cannot_be_read(self):
        root = self.threads(**{"child-1": "completed"})
        (root / "fail").touch()
        self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        (root / "fail").unlink()
        with patch.object(boat_relay.t3_sessions, "bindings", side_effect=sqlite3.OperationalError("locked")):
            self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        with patch.object(boat_relay.t3_sessions, "bindings", side_effect=boat_relay.t3_sessions.DetachError("x")):
            self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        (root / "threads.json").write_text(json.dumps({"child-1": "running"}))
        (self.home / "tools/t3").write_text("#!/bin/sh\necho not-json\n")
        self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        (self.home / "tools/t3").unlink()
        self.assertIsNone(boat_relay.turn_running("boat-bx_one"))  # No t3 CLI at all.

    def test_a_running_thread_wins_over_one_whose_status_is_unknown(self):
        self.threads(**{"child-1": "running"})
        self.sessions_db.session("session-lost", "boat-bx_one", threads=("child-lost",))  # Unknown to the CLI.
        self.assertIs(boat_relay.turn_running("boat-bx_one"), True)
        (self.home / "faket3/threads.json").write_text(json.dumps({"child-1": "completed"}))
        self.assertIsNone(boat_relay.turn_running("boat-bx_one"))

    def test_extend_runs_exactly_boats_extend_and_returns_its_expiry(self):
        (self.boat / "extend-output").write_text(json.dumps({"sandbox": {
            "id": "bx_one", "archiveAfter": "2026-11-30T14:42:41.115Z", "ttlSeconds": 3600}}))
        expiry = self.extend("bx_one", 3600)
        self.assertEqual(self.extends(), [["extend", "bx_one", "--ttl", "3600", "--json"]])
        self.assertAlmostEqual(expiry, datetime(2026, 11, 30, 14, 42, 41, 115000, tzinfo=timezone.utc).timestamp())

    def test_extend_returns_none_when_boat_reports_no_expiry_of_this_vm(self):
        for output in ({"sandbox": {"id": "bx_one"}}, {"sandbox": {"id": "bx_one", "archiveAfter": None}},
                       {"sandbox": {"id": "bx_one", "archiveAfter": "tomorrow"}},
                       {"sandbox": {"id": "bx_two", "archiveAfter": "2026-11-30T14:42:41.115Z"}}, {"ok": True}, []):
            with self.subTest(output=output):
                (self.boat / "extend-output").write_text(json.dumps(output))
                self.assertIsNone(self.extend("bx_one", 600))
        (self.boat / "extend-output").write_text("not json")
        self.assertIsNone(self.extend("bx_one", 600))

    def test_extend_raises_when_boat_fails(self):
        (self.boat / "extend-status").write_text("1")
        with self.assertRaises(subprocess.CalledProcessError):
            self.extend("bx_one", 3600)
        self.assertEqual(len(self.extends()), 1)

    def test_a_missing_t3_projection_makes_the_turn_status_unknown(self):
        self.threads(**{"child-1": "running"})
        database = boat_relay.t3_sessions.database(self.home)
        for path in database.parent.glob(database.name + "*"):
            path.rename(path.with_name("moved-" + path.name))
        self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        # The detach path keeps reading a missing projection as one without bindings.
        self.assertEqual(boat_relay.t3_sessions.bindings("boat-bx_one"), [])

    def test_a_null_thread_status_is_unknown_and_a_running_thread_still_wins(self):
        self.threads(**{"child-1": None})
        self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        self.threads(**{"child-2": "running"})
        self.assertIs(boat_relay.turn_running("boat-bx_one"), True)

    def test_extend_raises_with_its_status_on_an_undecodable_diagnostic(self):
        (self.boat / "extend-status").write_text("1")
        (self.boat / "extend-stderr").write_bytes(b"\xff\n")
        with self.assertRaises(subprocess.CalledProcessError) as raised:
            self.extend("bx_one", 3600)
        self.assertEqual(raised.exception.returncode, 1)

    def test_the_whole_turn_lookup_is_bounded_not_only_each_thread(self):
        root = self.threads(**{"child-1": "completed", "child-2": "completed", "child-3": "completed"})
        (root / "sleep").write_text("1")
        started = time.monotonic()
        with patch.object(boat_relay, "LOOKUP_TIMEOUT", 1.5, create=True):
            self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        self.assertLess(time.monotonic() - started, 2.8)
        self.assertLess(len((root / "calls").read_text().splitlines()), 3)  # Not every thread was asked.

    def test_a_projection_read_slower_than_the_lookups_deadline_is_unknown_within_it(self):
        # T3's bindings table, replaced by a view that binds nothing and takes many seconds to read.
        self.threads()
        self.sessions_db.session("session-x", "boat-bx_one")
        with self.sessions_db.db() as db:
            db.execute(f"DROP TABLE {boat_relay.t3_sessions.BINDINGS}")
            db.execute(f"CREATE VIEW {boat_relay.t3_sessions.BINDINGS} (provider_session_id, thread_id) AS "
                       "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 60000000) "
                       "SELECT 'session-x', 'never' FROM c WHERE x < 0")
        started = time.monotonic()
        with patch.object(boat_relay, "LOOKUP_TIMEOUT", 0.5):
            self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_a_locked_projection_is_unknown_within_the_lookups_deadline(self):
        self.threads(**{"child-1": "running"})
        gc.collect()  # Closes the fake's finished connections, which would keep the lock below from being taken.
        holder = sqlite3.connect(boat_relay.t3_sessions.database(self.home), isolation_level=None)
        self.addCleanup(holder.close)
        holder.execute("PRAGMA locking_mode=EXCLUSIVE")
        holder.execute("BEGIN EXCLUSIVE")  # Held for the whole lookup: no reader gets in.
        started = time.monotonic()
        with patch.object(boat_relay, "LOOKUP_TIMEOUT", 0.5):
            self.assertIsNone(boat_relay.turn_running("boat-bx_one"))
        self.assertLess(time.monotonic() - started, 1.5)

    def test_no_bindings_read_after_the_lookups_deadline_are_unknown_not_a_finished_turn(self):
        self.threads()

        def slow(*args, **kwargs):
            time.sleep(0.4)
            return []

        with patch.object(boat_relay, "LOOKUP_TIMEOUT", 0.2), \
                patch.object(boat_relay.t3_sessions, "bindings", side_effect=slow):
            self.assertIsNone(boat_relay.turn_running("boat-bx_one"))

    def answered(self, status, after):
        """turn_running for the one bound thread, whose `t3 thread show` answers `status` `after` seconds into a
        lookup of 0.2 s, on a controlled monotonic clock."""
        clock = [100.0]

        class Answering:
            @staticmethod
            def run(command, timeout):
                clock[0] += after
                return json.dumps({"thread": {"id": command[3], "status": status}})

        with patch.object(boat_relay, "monotonic", lambda: clock[0]), patch.object(boat_relay, "LOOKUP_TIMEOUT", 0.2):
            return boat_relay.turn_running("boat-bx_one", children=Answering())

    def test_a_status_read_after_the_lookups_deadline_is_unknown_unless_it_is_running(self):
        self.threads(**{"child-1": "running"})
        self.assertIsNone(self.answered("completed", 0.4))
        self.assertIs(self.answered("completed", 0.1), False)
        self.assertIs(self.answered("running", 0.4), True)

    def test_a_readable_projection_without_bindings_read_within_the_deadline_is_no_running_turn(self):
        self.threads(**{"child-1": "running"})
        self.sessions_db.session("session-unbound", "boat-bx_unbound")  # A session of the instance, no thread.
        started = time.monotonic()
        with patch.object(boat_relay, "LOOKUP_TIMEOUT", 5):
            self.assertIs(boat_relay.turn_running("boat-bx_unbound"), False)
            self.assertIs(boat_relay.turn_running("boat-bx_none"), False)
        self.assertLess(time.monotonic() - started, 5)


class ReapRacing(subprocess.Popen):
    """A Popen whose next read of `returncode`, once `race` is set, first lets another thread reap it, as the
    renewal thread's Children.finish (communicate) can between Children.cancel's check and its signal."""
    race = False

    @property
    def returncode(self):
        value = self.__dict__.get("_returncode")  # What the reader sees: the reap below comes just after.
        if self.race:
            self.race = False
            reaper = threading.Thread(target=self.poll)  # Reaps the exited leader unless its reaping is held off.
            reaper.start()
            reaper.join(5)
        return value

    @returncode.setter
    def returncode(self, value):
        self.__dict__["_returncode"] = value


class RenewalChildrenTests(unittest.TestCase):
    """A stopping relay ends its renewal children, but never signals a process group whose leader may be reaped:
    its ID may then belong to another process group."""

    def exited(self, cls=subprocess.Popen):
        """A child process that has exited and is not reaped yet, in its own process group."""
        process = cls(["true"], stdin=subprocess.DEVNULL, start_new_session=True)
        self.addCleanup(process.wait)
        deadline = time.monotonic() + 10
        while os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT) is None:
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.01)
        return process

    def signals(self):
        """os.killpg and os.kill, recording for each call whether its target's leader was already reaped."""
        sent = []

        def record(real):
            def call(pid, sig):
                try:
                    os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    reaped = False
                except ChildProcessError:
                    reaped = True
                sent.append((real.__name__, pid, reaped))
                return real(pid, sig)
            return call

        return sent, (patch("os.killpg", side_effect=record(os.killpg)),
                      patch("os.kill", side_effect=record(os.kill)))

    def test_a_leader_reaped_between_cancels_check_and_its_signal_is_never_signalled(self):
        process = self.exited(ReapRacing)
        children = boat_relay.Children()
        children.running.add(process)  # Started, and its finish has not removed it yet.
        sent, patches = self.signals()
        process.race = True
        with patches[0], patches[1]:
            children.cancel()
        self.assertEqual([call for call in sent if call[2]], [])  # No signal to a reaped leader's ID.
        self.assertTrue(children.cancelled)

    def test_a_leader_reaped_before_cancel_is_not_signalled(self):
        process = self.exited()
        process.poll()  # finish's communicate reaped it; finish has not removed it from `running` yet.
        self.assertIsNotNone(process.returncode)
        children = boat_relay.Children()
        children.running.add(process)
        sent, patches = self.signals()
        with patches[0], patches[1]:
            children.cancel()
        self.assertEqual(sent, [])

    def test_cancel_ends_a_running_childs_whole_process_group(self):
        children = boat_relay.Children()
        process = children.start(["sh", "-c", "sleep 60 & echo $!; wait"])
        grandchild = int(process.stdout.readline())
        children.cancel()
        with self.assertRaises(boat_relay.Cancelled):
            children.finish(process, 10)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        deadline = time.monotonic() + 10
        while not gone(grandchild):  # The group's other process ends too (it is reparented; another process reaps it).
            self.assertLess(time.monotonic(), deadline, "the child's process group was not ended")
            time.sleep(0.05)


class WrapperTests(NativeBase):
    def fake_cli(self, name):
        """A provider CLI on the fake VM that records its arguments and standard input, then echoes one line."""
        path = self.boat / "vmtools" / name
        path.write_text("#!/bin/sh\n"
                        'printf "%s\\n" "$PWD" "$*" > "$HOME/args-$$"\n'
                        'cat > "$HOME/stdin-$$"\n'
                        "echo provider-output\n")
        path.chmod(0o755)

    def wrapper(self, vm, args, stdin=b"", cwd=None):
        env = dict(os.environ, **{boat_run.RUN_ENV: vm})
        return subprocess.run([ROOT / "bin/boat-provider", *args], input=stdin, capture_output=True,
                              env=env, cwd=cwd or self.home, timeout=60)

    def test_frames_reach_the_vm_with_the_relay_url_and_their_tokens_registered(self):
        for provider, name in (("codex", "codex"), ("claudeAgent", "claude")):
            with self.subTest(provider=provider):
                vm = "bx_" + name
                record = self.run_record(vm, provider)
                self.fake_cli(name)
                token = self.t3.issue("child-" + name)
                url = f"http://127.0.0.1:{self.t3.port}/mcp"
                if provider == "codex":
                    frame = {"id": 2, "method": "thread/start", "params": {"cwd": "/x", "config": {
                        "mcp_servers.t3-code": {"url": url, "http_headers": {"Authorization": "Bearer " + token}}}}}
                    args = ["app-server", "-c", "thread_unload_delay_secs=0"]
                else:
                    frame = {"type": "control_request", "request": {"subtype": "mcp_set_servers", "servers": {
                        "t3-code": {"type": "http", "url": url, "headers": {"Authorization": "Bearer " + token}}}}}
                    args = ["--output-format", "stream-json", "--input-format", "stream-json"]
                workspace = self.home / "projects/o/r"
                workspace.mkdir(parents=True, exist_ok=True)
                stdin = b'{"plain":"frame"}\n' + json.dumps(frame).encode() + b"\n"
                result = self.wrapper(vm, args, stdin, cwd=workspace)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stdout, b"provider-output\n")
                home = self.boat / vm / "home"
                (args_file,) = home.glob("args-*")
                cwd, argv = args_file.read_text().splitlines()
                self.assertEqual(cwd, str(vm_path(self.boat, vm, workspace)))  # The same folder, on the VM.
                self.assertEqual(argv, " ".join(args))
                (stdin_file,) = home.glob("stdin-*")
                lines = stdin_file.read_text().splitlines()
                self.assertEqual(lines[0], '{"plain":"frame"}')
                relay_url = f"http://127.0.0.1:{record['remote_port']}/mcp"
                self.assertIn(relay_url, lines[1])
                self.assertNotIn(url, lines[1])
                # T3's token never reaches the VM: the provider holds an opaque credential of this process instead.
                self.assertNotIn(token, stdin_file.read_text() + args_file.read_text())
                (credential,) = re.findall(r"Bearer (t3b_[A-Za-z0-9_-]{43})", lines[1])
                # The process has exited, so its credential was released again.
                ping = {"jsonrpc": "2.0", "id": 1, "method": "ping"}
                self.assertEqual(post(record["remote_port"], credential, ping)[0], 403)

    def test_codex_scratch_workspaces_exist_before_start_resume_fork_and_turn_reach_the_vm(self):
        vm = "bx_scratch"
        self.run_record(vm)
        scratch = self.home / ".t3/scratch"
        first, second = scratch / "2026-11-29-first-1234abcd", scratch / "2026-11-29-second-5678efab"
        first_on_vm, second_on_vm = vm_path(self.boat, vm, first), vm_path(self.boat, vm, second)
        vm_path(self.boat, vm, scratch).mkdir(parents=True)  # Native bootstrap prepares the fixed root.
        cli = self.boat / "vmtools/codex"
        cli.write_text(
            "#!/bin/sh\n"
            'out="$HOME/received"\n'
            'IFS= read -r line && printf "%s\\n" "$line" >> "$out" || exit 31\n'
            'test -d ' + shlex.quote(str(first_on_vm)) + ' || exit 41\n'
            'IFS= read -r line && printf "%s\\n" "$line" >> "$out" || exit 32\n'
            'test -d ' + shlex.quote(str(first_on_vm)) + ' || exit 42\n'
            'IFS= read -r line && printf "%s\\n" "$line" >> "$out" || exit 33\n'
            'test -d ' + shlex.quote(str(second_on_vm)) + ' || exit 43\n'
            'IFS= read -r line && printf "%s\\n" "$line" >> "$out" || exit 34\n'
            'test -d ' + shlex.quote(str(second_on_vm)) + ' || exit 44\n'
            'IFS= read -r line && printf "%s\\n" "$line" >> "$out" || exit 35\n')
        cli.chmod(0o755)
        frames = [
            {"id": 1, "method": "thread/start", "params": {"cwd": str(first)}},
            {"id": 2, "method": "thread/resume", "params": {"threadId": "one", "cwd": str(first)}},
            {"id": 3, "method": "thread/fork", "params": {"threadId": "one", "cwd": str(second)}},
            {"id": 4, "method": "turn/start", "params": {"threadId": "two", "cwd": str(second), "input": []}},
            {"id": 5, "method": "turn/start", "params": {"threadId": "two", "cwd": None, "input": []}},
        ]
        result = self.wrapper(vm, ["app-server"], b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual([json.loads(line) for line in (self.boat / vm / "home/received").read_text().splitlines()],
                         frames)
        self.assertTrue(first_on_vm.is_dir())
        self.assertTrue(second_on_vm.is_dir())
        self.assertNotEqual(first_on_vm, second_on_vm)
        calls = [json.loads(line) for line in (self.boat / "calls").read_text().splitlines()]
        preparations = [call[2] for call in calls
                        if call[:2] == ["ssh", vm] and call[2].startswith("umask 077; python3 -c")]
        self.assertEqual(len(preparations), 2)  # start/resume and fork/turn each share their one prepared cwd.

    def test_an_unrelated_non_string_method_does_not_starve_the_next_scratch_request(self):
        vm = "bx_nonstringmethod"
        self.run_record(vm)
        self.fake_cli("codex")
        scratch = self.home / ".t3/scratch/2026-11-30-after-list-1234abcd"
        vm_path(self.boat, vm, scratch.parent).mkdir(parents=True)  # Native bootstrap prepares the fixed root.
        frames = [
            {"id": 1, "method": ["not", "a", "method"], "params": {"cwd": str(scratch)}},
            {"id": 2, "method": "thread/start", "params": {"cwd": str(scratch)}},
        ]
        result = self.wrapper(vm, ["app-server"],
                              b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
        self.assertEqual(result.returncode, 0, result.stderr)
        (stdin_file,) = (self.boat / vm / "home").glob("stdin-*")
        self.assertEqual([json.loads(line) for line in stdin_file.read_text().splitlines()], frames)
        self.assertTrue(vm_path(self.boat, vm, scratch).is_dir())

    def test_a_provider_started_in_a_managed_scratch_workspace_keeps_that_default_cwd(self):
        root = self.home / ".t3/scratch"
        scratch = root / "2026-11-30-initial-1234abcd"
        scratch.mkdir(parents=True)  # T3 made the coordinator workspace before starting its provider.
        for provider, name, args in (("codex", "codex", ["app-server"]),
                                     ("claudeAgent", "claude", ["--output-format", "stream-json"])):
            with self.subTest(provider=provider):
                vm = "bx_" + name
                self.run_record(vm, provider)
                self.fake_cli(name)
                vm_path(self.boat, vm, root).mkdir(parents=True)  # Native bootstrap prepared only the fixed VM root.
                result = self.wrapper(vm, args, b'{"method":"config/read"}\n', cwd=scratch)
                self.assertEqual(result.returncode, 0, result.stderr)
                (args_file,) = (self.boat / vm / "home").glob("args-*")
                self.assertEqual(args_file.read_text().splitlines()[0], str(vm_path(self.boat, vm, scratch)))
                calls = [json.loads(line) for line in (self.boat / "calls").read_text().splitlines()]
                preparations = [call for call in calls
                                if call[:2] == ["ssh", vm] and call[2].startswith("umask 077; python3 -c")]
                self.assertEqual(len(preparations), 1)

    def test_existing_scratch_folder_is_kept_and_ordinary_or_unrelated_cwds_are_not_created(self):
        vm = "bx_existingscratch"
        self.run_record(vm)
        self.fake_cli("codex")
        scratch = self.home / ".t3/scratch"
        existing = scratch / "2026-11-29-existing-1234abcd"
        existing_on_vm = vm_path(self.boat, vm, existing)
        existing_on_vm.mkdir(parents=True)
        marker = existing_on_vm / "kept"
        marker.write_text("yes")
        project = self.home / "projects/o/r"
        nested = scratch / "nested/not-a-t3-thread-folder"
        frames = [
            {"id": 1, "method": "thread/resume", "params": {"threadId": "one", "cwd": str(existing)}},
            {"id": 2, "method": "thread/start", "params": {"cwd": str(project)}},
            {"id": 3, "method": "thread/start", "params": {"cwd": str(nested)}},
            {"id": 4, "method": "config/read", "params": {"cwd": str(scratch / "unrelated")}},
        ]
        result = self.wrapper(vm, ["app-server"], b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(marker.read_text(), "yes")
        self.assertFalse(vm_path(self.boat, vm, nested).exists())
        self.assertFalse(vm_path(self.boat, vm, scratch / "unrelated").exists())
        (stdin_file,) = (self.boat / vm / "home").glob("stdin-*")
        self.assertEqual([json.loads(line) for line in stdin_file.read_text().splitlines()], frames)

    def test_a_scratch_symlink_or_prepare_failure_refuses_the_frame_and_every_frame_after_it(self):
        self.fake_cli("codex")
        scratch = self.home / ".t3/scratch"
        target = scratch / "2026-11-29-linked-1234abcd"
        frames = [
            {"id": 1, "method": "thread/start", "params": {"cwd": str(target)}},
            {"id": 2, "method": "turn/start", "params": {"threadId": "one", "cwd": str(target), "input": []}},
        ]
        for kind, vm in (("root", "bx_scratchrootlink"), ("child", "bx_scratchchildlink")):
            with self.subTest(kind=kind):
                self.run_record(vm)
                root_on_vm = vm_path(self.boat, vm, scratch)
                target_on_vm = vm_path(self.boat, vm, target)
                outside = self.boat / vm / "outside"
                outside.mkdir(parents=True)
                if kind == "root":
                    root_on_vm.parent.mkdir(parents=True)
                    root_on_vm.symlink_to(outside, target_is_directory=True)
                else:
                    target_on_vm.parent.mkdir(parents=True)
                    target_on_vm.symlink_to(outside, target_is_directory=True)
                result = self.wrapper(vm, ["app-server"],
                                      b"".join(json.dumps(frame).encode() + b"\n" for frame in frames))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn(b"could not prepare its T3 scratch workspace", result.stderr)
                self.assertNotIn(str(target).encode(), result.stderr)
                (stdin_file,) = (self.boat / vm / "home").glob("stdin-*")
                self.assertEqual(stdin_file.read_bytes(), b"")
                self.assertEqual(list(outside.iterdir()), [])

    def test_a_frame_that_cannot_be_made_credential_free_ends_the_input_and_never_reaches_the_vm(self):
        record = self.run_record("bx_closed")
        self.addCleanup(boat_relay.stop, "bx_closed")
        self.fake_cli("codex")
        token = self.t3.issue("child-closed")
        start = {"id": 2, "method": "thread/start", "params": {"config": {"mcp_servers.t3-code": {
            "url": f"http://127.0.0.1:{self.t3.port}/mcp", "http_headers": {"Authorization": "Bearer " + token}}}}}
        process = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.home,
                                   env=dict(os.environ, **{boat_run.RUN_ENV: "bx_closed"}))
        process.stdin.write(json.dumps(start).encode() + b"\n")
        process.stdin.flush()
        home = self.boat / "bx_closed" / "home"
        deadline = time.monotonic() + 30
        while not any(f.read_text() for f in home.glob("stdin-*")):
            self.assertLess(time.monotonic(), deadline)
            time.sleep(0.1)
        (stdin_file,) = home.glob("stdin-*")
        (opaque,) = re.findall(r"Bearer (t3b_[A-Za-z0-9_-]{43})", stdin_file.read_text())
        # T3's token as a key next to the key it would become: refused, and nothing after it is sent either.
        process.stdin.write(json.dumps({"x": {token: 1, opaque: 2}}).encode() + b"\n" + b'{"after":1}\n')
        process.stdin.flush()
        out, err = process.communicate(timeout=60)
        self.assertEqual(process.returncode, 0, err)
        self.assertEqual(out, b"provider-output\n")
        self.assertIn(b"T3 Boat worker: a frame from T3 holds a T3 credential in an object key", err)
        self.assertNotIn(token.encode(), err)
        sent = stdin_file.read_text()
        self.assertEqual(len(sent.splitlines()), 1)
        self.assertNotIn(token, sent)
        self.assertNotIn("after", sent)

    def test_a_refused_argument_or_provider_command_starts_nothing_on_the_vm(self):
        # In-process, so the final check can be observed: a harmless marker stands for a T3 token. When the final
        # check refuses an argument (T3's own MCP URL here) or the assembled VM command, the wrapper exits 127,
        # prints nothing on standard output and never runs `boat ssh`.
        provider = SourceFileLoader("boat_provider_native_tests", str(ROOT / "bin/boat-provider")).load_module()
        record = self.run_record("bx_refuse")
        for signum in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            self.addCleanup(signal.signal, signum, signal.getsignal(signum))
        url, relay = f"http://127.0.0.1:{self.t3.port}/mcp", f"http://127.0.0.1:{record['remote_port']}/mcp"
        marker = "MARKER-not-a-credential-0002"
        server = json.dumps({"url": url, "headers": {"Authorization": "Bearer " + marker}})
        real = boat_run.check_clean

        def refuse_relay_url(data, credentials, what):
            if data == relay.encode():
                raise boat_run.RunError(f"{what} refused by the final check")
            return real(data, credentials, what)

        cases = {"argument": (["app-server", url], patch.object(boat_run, "check_clean", side_effect=refuse_relay_url)),
                 "command": (["app-server", server], patch.object(boat_run, "provider_command",
                                                                  return_value="codex --x=" + marker))}
        for case, (argv, refusing) in cases.items():
            with self.subTest(case=case), refusing, patch.object(sys, "argv", ["boat-provider", *argv]), \
                    patch.dict(os.environ, {boat_run.RUN_ENV: "bx_refuse"}), \
                    patch.object(provider.boat_relay, "ensure"), \
                    patch.object(provider.boat_relay, "call", return_value={"ok": True}), \
                    patch.object(provider.subprocess, "Popen", side_effect=AssertionError("boat ssh was launched")) \
                    as popen, \
                    patch("sys.stdout") as stdout, patch("sys.stderr") as stderr, \
                    self.assertRaises(SystemExit) as exited:
                provider.main()
            self.assertEqual(exited.exception.code, 127)
            popen.assert_not_called()
            stdout.write.assert_not_called()
            written = "".join(call.args[0] for call in stderr.write.call_args_list)
            self.assertIn("refused" if case == "argument" else "still held a T3 credential", written)
            self.assertNotIn(marker, written)
            self.assertEqual(self.boat_ssh_calls(), [])
            self.assertEqual(boat_run.providers("bx_refuse"), [])

    def boat_ssh_calls(self):
        path = self.boat / "calls"
        return [c for c in map(json.loads, path.read_text().splitlines()) if c[0] == "ssh"] if path.exists() else []

    def test_the_exit_status_survives_a_provider_that_exits_while_t3_keeps_stdin_open(self):
        # T3 runs `--version` probes with standard input left open; a reader thread still waiting on it must not
        # turn the provider's exit into an interpreter abort (status 134).
        self.run_record("bx_open")
        self.addCleanup(boat_relay.stop, "bx_open")
        path = self.boat / "vmtools" / "codex"
        path.write_text("#!/bin/sh\necho 'codex-cli 0.172.0'\nexit 3\n")
        path.chmod(0o755)
        process = subprocess.Popen([ROOT / "bin/boat-provider", "--version"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                   env=dict(os.environ, **{boat_run.RUN_ENV: "bx_open"}))
        try:
            out = process.stdout.read()
            status = process.wait(timeout=60)
        finally:
            process.stdin.close()
        self.assertEqual(out, b"codex-cli 0.172.0\n")
        self.assertEqual(status, 3, process.stderr.read())

    def test_a_stopped_provider_gets_end_of_input_first_and_leaves_no_process_record(self):
        # T3, or boat-worker stop, ends a provider with SIGTERM: the VM process first sees its input end, as when
        # T3 closes a session, so it can exit cleanly instead of being killed.
        self.run_record("bx_term")
        self.addCleanup(boat_relay.stop, "bx_term")
        path = self.boat / "vmtools" / "codex"
        path.write_text("#!/bin/sh\necho ready\ncat >/dev/null\necho clean-exit\n")
        path.chmod(0o755)
        process = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                   stdout=subprocess.PIPE, env=dict(os.environ, **{boat_run.RUN_ENV: "bx_term"}))
        self.assertEqual(process.stdout.readline(), b"ready\n")
        self.assertEqual([p["pid"] for p in boat_run.providers("bx_term")], [process.pid])
        process.terminate()
        self.assertEqual(process.stdout.read(), b"clean-exit\n")
        self.assertEqual(process.wait(timeout=30), 0)
        process.stdin.close()
        self.assertEqual(boat_run.providers("bx_term"), [])

    def test_concurrent_probes_share_one_relay_and_one_reverse_forward(self):
        self.run_record("bx_probe")
        self.fake_cli("codex")
        results = [None] * 4

        def probe(index):
            results[index] = self.wrapper("bx_probe", ["app-server", "-c", "thread_unload_delay_secs=0"])

        threads = [threading.Thread(target=probe, args=(index,)) for index in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        self.addCleanup(boat_relay.stop, "bx_probe")
        self.assertEqual([r.returncode for r in results], [0] * 4, [r.stderr for r in results])
        time.sleep(1)
        forwards = (self.boat / "forwards").read_text().splitlines()
        self.assertEqual(len(forwards), 1, forwards)
        self.assertTrue(forwards[0].startswith("bx_probe "))

    def test_probes_of_two_runs_each_reach_only_their_own_vm(self):
        for vm in ("bx_first", "bx_second"):
            self.run_record(vm)
        self.fake_cli("codex")
        for vm in ("bx_first", "bx_second"):
            self.addCleanup(boat_relay.stop, vm)
            self.assertEqual(self.wrapper(vm, ["--version"]).returncode, 0)
        calls = [json.loads(line) for line in (self.boat / "calls").read_text().splitlines()]
        ssh = [call[1] for call in calls if call[0] == "ssh"]
        self.assertEqual(ssh, ["bx_first", "bx_second"])
        for vm in ("bx_first", "bx_second"):
            self.assertEqual(len(list((self.boat / vm / "home").glob("args-*"))), 1)

    def test_an_ended_or_unknown_run_starts_nothing(self):
        self.run_record("bx_done", state="ended")
        for vm in ("bx_done", "bx_missing", ""):
            with self.subTest(vm=vm):
                result = self.wrapper(vm, ["--version"])
                self.assertEqual(result.returncode, 127)
                self.assertIn(b"T3 Boat worker:", result.stderr)
        self.assertFalse((self.boat / "calls").exists())


    # Admission and retirement: one per-run lock orders them. -----------------------------------------------------
    def stalled_relay(self, vm):
        """A recorded relay that runs but never answers, so a provider waits in its startup (a stalled startup)."""
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.kill)
        time.sleep(0.1)
        (boat_run.run_dir(vm) / "relay.pid").write_text(json.dumps(boat_run.identity(process.pid)))
        return process

    def ssh_calls(self):
        path = self.boat / "calls"
        return [c for c in map(json.loads, path.read_text().splitlines()) if c[0] == "ssh"] if path.exists() else []

    def test_a_retirement_that_holds_the_run_first_refuses_a_provider_that_arrives_meanwhile(self):
        record = self.run_record("bx_order1")
        self.fake_cli("codex")
        entered, release, real = threading.Event(), threading.Event(), boat_run.save
        problems = []

        def save(rec, base=None):
            if rec.get("state") == "ended" and not entered.is_set():
                entered.set()  # Retirement is inside its critical section; hold it there.
                release.wait(30)
            return real(rec, base)

        def retire():
            with patch.object(worker.boat_run, "save", side_effect=save), patch("sys.stderr"):
                problems.extend(worker.end_run(dict(record)))

        retirement = threading.Thread(target=retire)
        retirement.start()
        self.assertTrue(entered.wait(30))
        provider = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.home,
                                    env=dict(os.environ, **{boat_run.RUN_ENV: "bx_order1"}))
        time.sleep(1.5)
        self.assertIsNone(provider.poll())  # It waits for the run lock instead of reading a stale state.
        release.set()
        out, err = provider.communicate(b"", timeout=60)
        retirement.join(60)
        self.assertEqual(provider.returncode, 127, err)
        self.assertIn(b"has ended", err)
        self.assertEqual(problems, [])
        self.assertEqual(self.ssh_calls(), [])  # Nothing ran on the VM,
        self.assertFalse((self.boat / "forwards").exists())  # no forward was opened,
        self.assertFalse((boat_run.run_dir("bx_order1") / "relay.pid").exists())  # and no relay was started.
        self.assertEqual(boat_run.providers("bx_order1"), [])

    def test_a_provider_admitted_before_retirement_is_seen_and_ended_by_it_before_anything_launches(self):
        record = self.run_record("bx_order2")
        self.fake_cli("codex")
        self.stalled_relay("bx_order2")
        provider = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.home,
                                    env=dict(os.environ, **{boat_run.RUN_ENV: "bx_order2"}))
        self.addCleanup(provider.kill)
        deadline = time.monotonic() + 30
        while not boat_run.providers("bx_order2"):  # Admitted: its identity is recorded before it launches.
            self.assertLess(time.monotonic(), deadline, "the provider was not admitted")
            time.sleep(0.05)
        with patch.object(worker, "PROVIDER_GRACE", 0.5), patch("sys.stderr"):
            problems = worker.end_run(dict(record))
        self.assertEqual(problems, [])
        # Retirement reports done only once the admitted provider has ended, and it never reached the VM.
        self.assertIsNotNone(provider.poll())
        err = provider.stderr.read()
        self.assertNotEqual(provider.returncode, 0, err)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(boat_run.providers("bx_order2"), [])
        self.assertEqual(boat_run.load("bx_order2")["retirement"]["status"], "done")

    def test_a_provider_whose_startup_finishes_after_retirement_began_launches_nothing(self):
        # Admitted while the run was active, then stalled in its startup; the retirement ends the run, and only then
        # does the startup finish (a relay answers). The launch, under the run lock, sees the ended run.
        import socket
        import socketserver
        record = self.run_record("bx_late")
        self.fake_cli("codex")
        self.stalled_relay("bx_late")
        provider = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.home,
                                    env=dict(os.environ, **{boat_run.RUN_ENV: "bx_late"}))
        self.addCleanup(provider.kill)
        deadline = time.monotonic() + 30
        while not boat_run.providers("bx_late"):
            self.assertLess(time.monotonic(), deadline, "the provider was not admitted")
            time.sleep(0.05)
        retirement = threading.Thread(target=lambda: (patch("sys.stderr").start(), worker.end_run(dict(record))))
        with patch.object(worker, "PROVIDER_GRACE", 6):
            retirement.start()
            while boat_run.load("bx_late").get("state") != "ended":
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)

            class Answer(socketserver.StreamRequestHandler):
                def handle(self):
                    for _ in self.rfile:
                        self.wfile.write(b'{"ok": true, "port": 1}\n')

            server = socketserver.UnixStreamServer(str(boat_run.run_dir("bx_late") / "relay.sock"), Answer)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                out, err = provider.communicate(b"", timeout=20)  # Its startup finishes now.
            finally:
                server.shutdown()
                server.server_close()
            retirement.join(60)
        patch.stopall()
        self.assertEqual(provider.returncode, 127, err)
        self.assertIn(b"has ended", err)
        self.assertEqual(self.ssh_calls(), [])

    def test_a_running_provider_is_ended_by_retirement_and_leaves_no_vm_process(self):
        record = self.run_record("bx_order3")
        path = self.boat / "vmtools" / "codex"
        path.write_text("#!/bin/sh\necho ready\necho $$ > \"$HOME/pid\"\ncat >/dev/null\n")
        path.chmod(0o755)
        provider = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=self.home,
                                    env=dict(os.environ, **{boat_run.RUN_ENV: "bx_order3"}))
        self.addCleanup(provider.kill)
        self.assertEqual(provider.stdout.readline(), b"ready\n")
        vm_pid = int((self.boat / "bx_order3" / "home" / "pid").read_text())
        with patch.object(worker, "PROVIDER_GRACE", 0.5), patch("sys.stderr"):
            self.assertEqual(worker.end_run(dict(record)), [])
        self.assertIsNotNone(provider.poll())
        self.assertIsNone(boat_run.identity(vm_pid))  # The VM process ended with it.

    def test_a_killed_provider_leaves_no_vm_session_behind(self):
        self.run_record("bx_killed")
        self.addCleanup(boat_relay.stop, "bx_killed")
        path = self.boat / "vmtools" / "codex"
        path.write_text("#!/bin/sh\necho $$ > \"$HOME/pid\"\necho ready\nexec sleep 60\n")  # Ignores its input.
        path.chmod(0o755)
        provider = subprocess.Popen([ROOT / "bin/boat-provider", "app-server"], stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, env=dict(os.environ, **{boat_run.RUN_ENV: "bx_killed"}))
        self.assertEqual(provider.stdout.readline(), b"ready\n")
        session = int((self.boat / "bx_killed" / "home" / "pid").read_text())  # The `boat ssh` process itself.
        self.addCleanup(lambda: boat_run.signal_process(boat_run.identity(session), signal.SIGKILL))
        provider.kill()
        provider.wait(10)
        deadline = time.monotonic() + 10
        while boat_run.identity(session) is not None and time.monotonic() < deadline:
            time.sleep(0.1)
        self.assertIsNone(boat_run.identity(session))

    def test_a_provider_whose_admission_cannot_be_recorded_launches_nothing(self):
        self.run_record("bx_norecord")
        self.fake_cli("codex")
        (boat_run.run_dir("bx_norecord") / "procs").write_text("not a folder")  # Recording the process fails.
        result = self.wrapper("bx_norecord", ["app-server"])
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertEqual(self.ssh_calls(), [])
        self.assertEqual(list((self.boat / "bx_norecord" / "home").glob("args-*")) if
                         (self.boat / "bx_norecord" / "home").exists() else [], [])

    def test_a_stalled_cleanup_never_blocks_a_new_provider_which_is_refused_at_once(self):
        record = self.run_record("bx_slow")
        self.fake_cli("codex")
        stubborn = subprocess.Popen(["sh", "-c", "trap '' TERM; sleep 60"])
        self.addCleanup(stubborn.kill)
        time.sleep(0.1)
        boat_run.track("bx_slow", stubborn.pid)
        retirement = threading.Thread(target=lambda: (patch("sys.stderr").start(), worker.end_run(dict(record))))
        with patch.object(worker, "PROVIDER_GRACE", 3):
            retirement.start()
            deadline = time.monotonic() + 10
            while boat_run.load("bx_slow").get("state") != "ended":
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.05)
            began = time.monotonic()
            result = self.wrapper("bx_slow", ["app-server"])
            took = time.monotonic() - began
            retirement.join(60)
        patch.stopall()
        self.assertEqual(result.returncode, 127, result.stderr)
        self.assertLess(took, 3)  # Not kept waiting for the cleanup, which still runs.
        self.assertEqual(self.ssh_calls(), [])

    def test_a_run_lock_held_by_a_stuck_process_times_out_naming_its_holder_and_what_is_unfinished(self):
        record = self.run_record("bx_stuck")
        holder = subprocess.Popen([sys.executable, "-c", (
            "import sys, time; sys.path.insert(0, sys.argv[1]); import boat_run\n"
            "with boat_run.run_lock(sys.argv[2], 'a test holder'):\n"
            "    print('held', flush=True); time.sleep(60)"), str(ROOT / "lib"), "bx_stuck"],
            stdout=subprocess.PIPE, env=os.environ)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline(), b"held\n")
        with patch.object(boat_run, "LOCK_TIMEOUT", 0.5):
            began = time.monotonic()
            with self.assertRaisesRegex(boat_run.RunError, rf"admission of provider process {os.getpid()} to run "
                                        rf"bx_stuck did not happen: PID {holder.pid} \(a test holder\) has held"):
                boat_run.admit("bx_stuck", os.getpid())
            self.assertLess(time.monotonic() - began, 3)
            self.assertEqual(boat_run.providers("bx_stuck"), [])  # Nothing was recorded.
            with patch.object(worker, "stop_providers"), patch.object(worker.boat_relay, "stop"), patch("sys.stderr"):
                problems = worker.end_run(dict(record))
        self.assertTrue(any(f"retirement of run bx_stuck did not happen: PID {holder.pid}" in p for p in problems),
                        problems)
        self.assertEqual(boat_run.load("bx_stuck")["retirement"]["status"], "failed")

    def test_no_relay_starts_for_an_ended_run_and_a_relay_that_never_answers_is_named(self):
        self.run_record("bx_relayend", state="ended")
        with self.assertRaisesRegex(boat_run.RunError, "bx_relayend has ended"):
            boat_relay.ensure("bx_relayend", wait=1)
        self.assertFalse((boat_run.run_dir("bx_relayend") / "relay.pid").exists())
        self.run_record("bx_relaystall")
        stalled = self.stalled_relay("bx_relaystall")
        with self.assertRaisesRegex(boat_run.RunError, rf"relay of Boat worker run bx_relaystall \(PID "
                                                       rf"{stalled.pid}\) did not answer within 1 s"):
            boat_relay.ensure("bx_relaystall", wait=1)
        cancelled = threading.Event()
        cancelled.set()
        began = time.monotonic()
        with self.assertRaisesRegex(boat_run.RunError, "stopped while the relay of run bx_relaystall was starting"):
            boat_relay.ensure("bx_relaystall", wait=30, cancelled=cancelled)
        self.assertLess(time.monotonic() - began, 5)


class StartStopTests(NativeBase):
    def setUp(self):
        super().setUp()
        self.package = write_package(self.home / "team", roles={"lead": 1, "maker": 1, "checker": 2}, sets={
            "duo": {"lead": {"provider": "codex", "family": "astra", "effort": "high"},
                    "maker": {"provider": "codex", "family": "astra", "effort": "high"},
                    "checker": [{"provider": "claude", "family": "opus", "effort": "max"},
                                {"provider": "codex", "family": "luna", "effort": "low"}]}})
        self.stub = self.home / "projects/o/r"
        self.stub.mkdir(parents=True)
        for command in (["git", "init", "-q"], ["git", "config", "remote.origin.url", "https://github.com/o/r.git"],
                        ["git", "config", "boat.environment", "team"]):
            subprocess.run(command, cwd=self.stub, check=True)
        os.chdir(self.stub)
        self.addCleanup(os.chdir, "/")

    def apply(self, lead, overrides=None):
        attachment = {"path": str(self.package), "model_set": "duo", "lead_role": "lead"}
        if overrides:
            attachment["role_overrides"] = overrides
        save_profile(self.home, "codex+claude", attachment, LEAD[lead])
        with patch("sys.stderr"):
            boat_profile.prepare("codex+claude")
        os.environ["T3_BOAT_PROFILE"] = "codex+claude"
        boat_profile.select_profile("codex+claude")

    def settings(self):
        return json.loads(boat_profile.settings_path(self.home).read_text())

    def start(self, *args, **kwargs):
        scripts = []

        def output(*command, stdin=None):
            scripts.append(stdin)
            return ""

        printed = self.printed = []  # Everything start printed, also to stderr: kept when the start fails.
        with patch.object(worker, "create_vm", return_value=("bx_run", None)), \
                patch.object(worker, "output", side_effect=output), \
                patch.object(worker.boat_relay, "ensure") as ensure, \
                patch.object(worker, "wait_for_tunnel") as tunnel, \
                patch.object(worker.model_catalog, "provider_snapshot",
                             side_effect=lambda instance: snapshot(instance, self.driver)), \
                patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            worker.start_native(*args, **kwargs)
        ensure.assert_called_once_with("bx_run")
        tunnel.assert_called_once()
        target = json.loads(next(line for line in printed if line.startswith("Delegation target: "))[19:])
        return scripts[0], target, printed

    def test_every_lead_and_worker_provider_combination_routes_only_the_worker_to_the_vm(self):
        for lead in ("codex", "claudeAgent"):
            for role, driver, option, model in (("maker", "codex", "reasoningEffort", "gpt-6.2-astra"),
                                                ("checker", "claudeAgent", "effort", "claude-opus-5-5")):
                with self.subTest(lead=lead, worker=driver):
                    boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
                    self.apply(lead)
                    self.driver = driver
                    script, target, printed = self.start(role, instance=1 if role == "checker" else None)
                    effort = "max" if role == "checker" else "high"
                    self.assertEqual(target, {"providerInstanceId": "boat-bx_run", "model": model,
                                              "options": [{"id": option, "value": effort}]})
                    settings = self.settings()
                    # The lead keeps its own model and local instances; only the run's instance reaches the VM.
                    self.assertEqual(settings["defaultModelSelection"]["instanceId"], lead)
                    self.assertEqual(settings["defaultModelSelection"]["model"], LEAD[lead]["model"])
                    for local in ("codex", "claudeAgent"):
                        self.assertNotIn("config", settings["providerInstances"][local])
                    instance = settings["providerInstances"]["boat-bx_run"]
                    self.assertEqual(instance["driver"], driver)
                    self.assertTrue(instance["enabled"])
                    self.assertEqual(instance["config"], {"binaryPath": str(ROOT / "bin/boat-provider")})
                    self.assertEqual(instance["environment"],
                                     [{"name": "T3_BOAT_RUN", "value": "bx_run", "sensitive": False}])
                    self.assertIn(f"· {role}", instance["displayName"])
                    # The VM gets this provider's subscription check and instructions, and no T3 of its own.
                    self.assertIn("claude auth status" if driver == "claudeAgent" else "codex login status", script)
                    self.assertNotIn("codex login status" if driver == "claudeAgent" else "claude auth status", script)
                    self.assertIn("CLAUDE.md" if driver == "claudeAgent" else "AGENTS.md", script)
                    self.assertNotIn("npm install", script)
                    self.assertIn(f"ROLE-RULES-{role}", script)
                    self.assertIn(str(self.stub), script)
                    self.assertIn(str(boat_run.secrets_dir()), script)
                    record = boat_run.load("bx_run")
                    self.assertEqual((record["state"], record["provider"], record["model"]), ("active", driver, model))
                    self.assertIn("boat-worker stop bx_run", printed[-1])

    def test_a_generic_worker_runs_the_lead_model_and_an_explicit_choice_overrides_it(self):
        for lead in ("codex", "claudeAgent"):
            with self.subTest(lead=lead):
                self.apply(lead)
                self.driver = lead
                _, target, _ = self.start()
                self.assertEqual(target["providerInstanceId"], "boat-bx_run")
                self.assertEqual(target["model"], LEAD[lead]["model"])
        self.driver = "codex"
        _, target, _ = self.start(provider="codex", model="gpt-6.1-astra", effort="high")
        self.assertEqual(target["model"], "gpt-6.1-astra")
        self.assertEqual(self.settings()["defaultModelSelection"]["instanceId"], "claudeAgent")

    def test_a_role_selection_that_cannot_run_is_refused_before_any_vm(self):
        self.apply("codex")
        for kwargs, message in [({"role": "checker"}, "choose one with --instance 1 to 2"),
                                ({"role": "checker", "instance": 3}, "--instance must be 1 to 2"),
                                ({"provider": "codex"}, "together"),
                                ({"provider": "pi", "model": "m", "effort": "e"}, "--provider must be one of"),
                                ({"provider": "codex", "model": "a b", "effort": "e"}, "not a model")]:
            with self.subTest(kwargs=kwargs), patch.object(worker, "create_vm") as provision, \
                    self.assertRaisesRegex(ValueError, message):
                worker.start_native(**kwargs)
            provision.assert_not_called()

    def deletions(self, *outcomes):
        """A double of delete_check_vm: each call takes the next outcome, ("completed", op), ("pending", op),
        ("failed", op) (Boat reports that the operation failed) or ("lost", None) (Boat's answer never arrived),
        reports each status of its operation like delete_check_vm does, and records how it was called."""
        calls, outcomes = [], list(outcomes)

        def delete(vm, operation_id=None, progress=None):
            calls.append((vm, operation_id))
            status, operation = outcomes.pop(0)
            if operation and progress:
                progress(operation, "pending")
                if status != "pending":
                    progress(operation, status)
            if status == "completed":
                return operation
            if status == "failed":
                raise worker.DeletionFailed(vm, operation, status)
            raise RuntimeError(f"Deletion of {vm} is {status}")

        return patch.object(worker, "delete_check_vm", side_effect=delete), calls

    def test_the_vm_lifetime_settings_and_the_initial_expiry_are_saved_with_the_run(self):
        self.apply("codex")
        self.driver = "codex"
        subprocess.run(["git", "config", "--local", "boat.vm.extend-by", "2h"], cwd=self.stub, check=True)
        self.start()
        record = boat_run.load("bx_run")
        self.assertEqual(record["vm_lifetime"], {"renew_before_expiry": 900, "extend_by": 7200, "max_lifetime": 43200})
        created = boat_run.timestamp(record["created"])
        self.assertEqual(record["archive_after"], created + boat_run.INITIAL_TTL)
        self.assertEqual(boat_run.INITIAL_TTL, 3600)
        self.assertIsNone(boat_run.record_problem(record))
        # A run saved before these fields existed is still a valid record; malformed ones are not.
        old = {k: v for k, v in record.items() if k not in ("vm_lifetime", "archive_after")}
        self.assertIsNone(boat_run.record_problem(old))
        for change in ({"vm_lifetime": {"extend_by": 7200}}, {"vm_lifetime": dict(record["vm_lifetime"], extend_by=0)},
                       {"vm_lifetime": dict(record["vm_lifetime"], extend_by="2h")}, {"archive_after": "soon"},
                       {"archive_after": True}, {"vm_lifetime": dict(record["vm_lifetime"], renew_before_expiry=7200)},
                       {"vm_lifetime": dict(record["vm_lifetime"], renew_before_expiry=7201)}):
            with self.subTest(change=change):
                self.assertIsNotNone(boat_run.record_problem(dict(record, **change)))
        self.assertIsNotNone(boat_run.record_problem({k: v for k, v in record.items() if k != "archive_after"}))

    def test_the_profiles_vm_lifetime_section_reaches_the_run_and_git_overrides_it_per_key(self):
        self.apply("codex")
        path = boat_profile.profile_path("codex+claude")
        path.write_text(json.dumps(dict(json.loads(path.read_text()),
                                        vm_lifetime={"renew_before_expiry": "10m", "max_lifetime": "8h"})))
        with patch("sys.stderr"):
            boat_profile.prepare("codex+claude")
        subprocess.run(["git", "config", "--local", "boat.vm.max-lifetime", "6h"], cwd=self.stub, check=True)
        self.driver = "codex"
        self.start()
        self.assertEqual(boat_run.load("bx_run")["vm_lifetime"],
                         {"renew_before_expiry": 600, "extend_by": 3600, "max_lifetime": 21600})

    def test_an_invalid_vm_lifetime_setting_fails_the_start_before_any_vm_and_names_its_key(self):
        self.apply("codex")
        os.environ["FAKE_BOAT_NEW_OUTPUT"] = json.dumps({"event": "ready", "id": "bx_never"}) + "\n"
        for key, value, named in (("extend-by", "0", "boat.vm.extend-by"),
                                  ("max-lifetime", "-5m", "boat.vm.max-lifetime"),
                                  ("renew-before-expiry", "abc", "boat.vm.renew-before-expiry"),
                                  ("extend-by", "1d", "boat.vm.extend-by"),
                                  ("renew-before-expiry", "2h", "renew_before_expiry")):
            with self.subTest(key=key, value=value):
                subprocess.run(["git", "config", "--local", "boat.vm." + key, value], cwd=self.stub, check=True)
                result = subprocess.run([sys.executable, str(ROOT / "bin/boat-worker"), "start"], cwd=self.stub,
                                        env=dict(os.environ), capture_output=True, text=True, timeout=60)
                subprocess.run(["git", "config", "--local", "--unset", "boat.vm." + key], cwd=self.stub, check=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(result.stderr.startswith("Boat worker: "), result.stderr)
                self.assertIn(named, result.stderr)
                self.assertEqual(self.boat_calls("new"), [])
                self.assertFalse(boat_run.run_dir("bx_never").exists())

    def test_an_invalid_profile_vm_lifetime_value_fails_the_start_before_any_vm_and_names_its_key(self):
        self.apply("codex")
        path = boat_profile.profile_path("codex+claude")
        path.write_text(json.dumps(dict(json.loads(path.read_text()), vm_lifetime={"extend_by": "0"})))
        with patch("sys.stderr"):
            boat_profile.prepare("codex+claude")
        result = subprocess.run([sys.executable, str(ROOT / "bin/boat-worker"), "start"], cwd=self.stub,
                                env=dict(os.environ), capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.startswith("Boat worker: "), result.stderr)
        self.assertIn("vm_lifetime.extend_by", result.stderr)
        self.assertEqual(self.boat_calls("new"), [])

    def test_a_git_value_with_a_carriage_return_or_bytes_that_are_not_utf8_is_invalid_and_names_its_key(self):
        # Only the newline git ends its answer with is removed; the rest is decoded strictly and checked as it is.
        self.apply("codex")
        os.environ["FAKE_BOAT_NEW_OUTPUT"] = json.dumps({"event": "ready", "id": "bx_never"}) + "\n"
        for value in (b"2h\r", b"2h\xa0", b"\xff2h", b"2h\n"):
            with self.subTest(value=value):
                subprocess.run([b"git", b"config", b"--local", b"boat.vm.extend-by", value], cwd=self.stub,
                               check=True)
                created = len(self.boat_calls("new"))
                self.assertEqual(subprocess.run(["git", "config", "--local", "--get", "boat.vm.extend-by"],
                                                cwd=self.stub, capture_output=True).stdout, value + b"\n")
                result = subprocess.run([sys.executable, str(ROOT / "bin/boat-worker"), "start"], cwd=self.stub,
                                        env=dict(os.environ), capture_output=True, timeout=60)
                subprocess.run(["git", "config", "--local", "--unset", "boat.vm.extend-by"], cwd=self.stub,
                               check=True)
                stderr = result.stderr.decode("utf-8", "replace")
                self.assertNotEqual(result.returncode, 0)
                self.assertTrue(stderr.startswith("Boat worker: "), stderr)
                self.assertIn("boat.vm.extend-by", stderr)
                self.assertEqual(len(self.boat_calls("new")), created)  # No VM was asked for.

    # Repair round 1 (B2, B6, A1) ---------------------------------------------------------------------------------
    def failed_start(self):
        result = subprocess.run([sys.executable, str(ROOT / "bin/boat-worker"), "start"], cwd=self.stub,
                                env=dict(os.environ), capture_output=True, text=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertTrue(result.stderr.startswith("Boat worker: "), result.stderr)
        self.assertEqual(self.boat_calls("new"), [])
        return result.stderr

    def test_a_git_duration_with_surrounding_spaces_is_invalid_and_names_its_key(self):
        self.apply("codex")
        os.environ["FAKE_BOAT_NEW_OUTPUT"] = json.dumps({"event": "ready", "id": "bx_never"}) + "\n"
        for value in (" 2h ", "2h ", " 2h"):
            with self.subTest(value=value):
                subprocess.run(["git", "config", "--local", "boat.vm.extend-by", value], cwd=self.stub, check=True)
                with self.assertRaisesRegex(ValueError, "boat.vm.extend-by"):
                    worker.lifetime_settings()
                self.assertIn("boat.vm.extend-by", self.failed_start())
                self.assertFalse(boat_run.run_dir("bx_never").exists())
        subprocess.run(["git", "config", "--local", "boat.vm.extend-by", "2h"], cwd=self.stub, check=True)
        self.assertEqual(worker.lifetime_settings()["extend_by"], 7200)

    def test_a_profile_duration_with_surrounding_spaces_is_invalid_and_names_its_key(self):
        self.apply("codex")
        path = boat_profile.profile_path("codex+claude")
        for value in (" 2h ", "2h\n"):
            with self.subTest(value=value):
                path.write_text(json.dumps(dict(json.loads(path.read_text()), vm_lifetime={"extend_by": value})))
                with patch("sys.stderr"):
                    boat_profile.prepare("codex+claude")
                self.assertIn("vm_lifetime.extend_by", self.failed_start())

    def test_an_expiry_the_relay_saves_during_the_start_survives_activation_and_the_model_choice(self):
        self.apply("codex")
        self.driver = "codex"
        seen = []  # The expiry the run record held when each renewal came, and the one it saved.

        def relay_renews():
            with boat_run.run_lock("bx_run", "the relay's renewal (test)"):
                saved = boat_run.load("bx_run")
                seen.append(saved["archive_after"])
                saved["archive_after"] += 1800
                boat_run.save(saved)
                seen.append(saved["archive_after"])

        real_discover = worker.discover
        with patch.object(worker, "create_vm", return_value=("bx_run", None)), \
                patch.object(worker, "output", return_value=""), patch.object(worker.boat_relay, "ensure"), \
                patch.object(worker, "wait_for_tunnel", side_effect=lambda record: relay_renews()), \
                patch.object(worker, "discover", side_effect=lambda record: (relay_renews(), real_discover(record))[1]), \
                patch.object(worker.model_catalog, "provider_snapshot",
                             side_effect=lambda instance: snapshot(instance, self.driver)), patch("builtins.print"):
            worker.start_native()
        record = boat_run.load("bx_run")
        initial = boat_run.timestamp(record["created"]) + boat_run.INITIAL_TTL
        # The renewal before activation was still saved when the next one came, and that one after the model save.
        self.assertEqual(seen, [initial, initial + 1800, initial + 1800, initial + 3600])
        self.assertEqual(record["archive_after"], initial + 3600)
        self.assertEqual((record["state"], record["model"]), ("active", "gpt-6.2-astra"))
        self.assertIsNone(boat_run.record_problem(record))

    def renewing_relay(self):
        """A started run (its relay not yet started) whose VM is due for renewal while a bound thread runs. Returns
        the fake T3 CLI's folder and the saved record."""
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        record = boat_run.load("bx_run")
        record["archive_after"] = time.time() + 600
        boat_run.save(record)
        root = self.home / "faket3"
        install_t3(self.home / "tools", root)
        os.environ.update(FAKE_T3_ROOT=str(root), FAKE_T3_INSTANCE="boat-bx_run")
        FakeT3Sessions(self.home).session("session-child", "boat-bx_run", threads=("child-1",))
        (root / "threads.json").write_text(json.dumps({"child-1": "running"}))
        return root, record

    def stop_during_slow_renewal(self, started_file):
        boat_relay.ensure("bx_run")
        relay = json.loads((boat_run.run_dir("bx_run") / "relay.pid").read_text())
        deadline = time.monotonic() + 15
        while not started_file.exists():
            self.assertLess(time.monotonic(), deadline, "the slow renewal call did not start")
            time.sleep(0.1)
        time.sleep(0.3)
        child = int(started_file.read_text().split()[0])
        self.assertFalse(gone(child))
        began = time.monotonic()
        with patch("builtins.print"), patch("sys.stderr"):
            worker.stop("bx_run")  # The first stop: it raises unless the whole release is confirmed.
        self.assertLess(time.monotonic() - began, 10)
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["retirement"]["status"], record["deletion"]["status"]),
                         ("deleted", "done", "confirmed"))
        self.assertFalse(boat_run.same_process(relay))
        self.assertTrue(gone(child), "the renewal's subprocess was left running")
        return record

    def test_the_first_stop_succeeds_while_the_relay_waits_for_a_slow_turn_lookup(self):
        root, _ = self.renewing_relay()
        (root / "sleep").write_text("16")
        self.stop_during_slow_renewal(root / "pids")
        self.assertEqual(self.boat_calls("extend"), [])

    def test_the_first_stop_succeeds_while_the_relay_waits_for_a_slow_boat_extend(self):
        _, saved = self.renewing_relay()
        (self.boat / "extend-sleep").write_text("50")
        record = self.stop_during_slow_renewal(self.boat / "extend-pids")
        self.assertEqual(len(self.boat_calls("extend")), 1)
        self.assertEqual(record["archive_after"], saved["archive_after"])

    def boat_calls(self, command):
        path = self.boat / "calls"
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call for call in calls if call[0] == command]

    def ended_run(self, vm, deletion):
        """A run whose local retirement is done and whose deletion is in the state `deletion` (None: not begun)."""
        record = boat_run.new_record(vm, "codex", "gpt-6.2-astra", "high", "a worker", self.stub)
        record.update(state="ended", retirement={"status": "done", "at": boat_run.now(), "problems": []})
        if deletion is not None:
            record["deletion"] = deletion
        boat_run.save(record)
        return record

    def test_a_confirmation_lost_across_invocations_resumes_its_operation_and_deletes_exactly_once(self):
        # Real delete_check_vm against the Boat double: Boat completes the deletion, but its confirmation cannot be
        # saved. The saved record holds the completed operation; the next stop checks that operation instead of
        # requesting another deletion.
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        saving, _ = self.saving(lambda record, _: (record.get("deletion") or {}).get("status") == "confirmed")
        with saving, patch.object(worker, "PERSIST_DELAY", 0), patch.object(worker.time, "sleep"), \
                patch.object(worker.boat_relay, "stop"), patch("builtins.print"), patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "bdop_1.*could not be recorded"):
            worker.stop("bx_run")
        record = boat_run.load("bx_run")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("completed", "bdop_1"))
        with patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(len(self.boat_calls("delete")), 1, self.boat_calls("delete"))
        self.assertEqual(self.boat_calls("deletion"), [["deletion", "status", "bdop_1"]])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"]),
                         ("deleted", "confirmed", "bdop_1"))

    def test_a_request_whose_operation_was_never_saved_is_reconciled_with_boat_and_never_repeated(self):
        # Every save after the request is lost: only "requested" is on disk, without an operation. Boat's own
        # answer for the VM (404: it no longer exists) is the proof the next stop uses; it requests nothing.
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        saving, _ = self.saving(lambda record, _: (record.get("deletion") or {}).get("status") not in
                                (None, "requested"))
        with saving, patch.object(worker, "PERSIST_DELAY", 0), patch.object(worker.time, "sleep"), \
                patch.object(worker.boat_relay, "stop"), patch("builtins.print"), patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "could not be recorded"):
            worker.stop("bx_run")
        self.assertEqual(boat_run.load("bx_run")["deletion"]["status"], "requested")
        self.assertIsNone(boat_run.load("bx_run")["deletion"]["operation"])
        printed = []
        with patch.object(worker.boat_relay, "stop"), \
                patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            worker.stop("bx_run")
            worker.list_runs()
        self.assertEqual(len(self.boat_calls("delete")), 1)
        self.assertEqual(self.boat_calls("info"), [["info", "bx_run", "--json"]])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["evidence"]),
                         ("deleted", "confirmed", "absent"))
        self.assertIn("deleted:vm-absent", printed[-1].split("\t"))

    def test_an_authoritative_failure_keeps_its_operation_and_a_retry_checks_it_before_deleting_again(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        (self.boat / "delete-status").write_text("failed")
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "bdop_1 of bx_run failed.*boat-worker stop bx_run"):
            worker.stop("bx_run")
        record = boat_run.load("bx_run")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("failed", "bdop_1"))
        # Boat still reports bdop_1 failed: that is the proof it did not delete the VM, so one new request follows.
        (self.boat / "delete-status").write_text("completed")
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        calls = [json.loads(line)[:3] for line in (self.boat / "calls").read_text().splitlines()]
        self.assertEqual([c for c in calls if c[0] in ("delete", "deletion")],
                         [["delete", "--yes", "bx_run"], ["deletion", "status", "bdop_1"], ["delete", "--yes", "bx_run"]])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["operation"], record["deletion"]["previous"]),
                         ("deleted", "bdop_2", ["bdop_1"]))

    def test_a_failed_operation_that_completes_later_is_confirmed_without_a_new_request(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        (self.boat / "delete-status").write_text("failed")
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                patch("sys.stderr"), self.assertRaises(RuntimeError):
            worker.stop("bx_run")
        (self.boat / "ops" / "bdop_1.next").write_text("completed")
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(len(self.boat_calls("delete")), 1)
        self.assertEqual(boat_run.load("bx_run")["deletion"]["operation"], "bdop_1")

    def test_an_ambiguous_deletion_is_never_requested_again_without_proof(self):
        self.apply("codex")
        cases = {"bx_requested": {"status": "requested", "operation": None, "at": "t"},  # The process died.
                 "bx_legacy": {"status": "failed", "operation": None, "at": "t", "error": "timed out"}}
        for vm, deletion in cases.items():
            with self.subTest(vm=vm):
                self.ended_run(vm, deletion)
                # Boat still shows the VM: a deletion may be under way, so its outcome is unknown. The command exits
                # non-zero, names the VM and the unknown outcome, and requests nothing.
                result = subprocess.run([ROOT / "bin/boat-worker", "stop", vm], capture_output=True, text=True,
                                        env=os.environ, timeout=60)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn(vm, result.stderr)
                self.assertIn("outcome is unknown", result.stderr)
                self.assertIn(f"boat-worker stop {vm}", result.stderr)
                self.assertEqual(self.boat_calls("delete"), [])
                self.assertEqual(boat_run.load(vm)["deletion"]["status"], deletion["status"])
                self.assertEqual(boat_run.load(vm)["state"], "ended")
                # Once Boat answers that the VM is gone (deleted, or ended by its TTL), stop records that and ends.
                (self.boat / vm).mkdir(parents=True, exist_ok=True)
                (self.boat / vm / "gone").touch()
                with patch("builtins.print"):
                    worker.stop(vm)
                self.assertEqual(self.boat_calls("delete"), [])
                record = boat_run.load(vm)
                self.assertEqual((record["state"], record["deletion"]["status"]), ("deleted", "confirmed"))

    def test_a_deletion_whose_answer_was_lost_is_not_repeated_and_an_unanswered_lookup_proves_nothing(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        (self.boat / "delete-status").write_text("pending")
        (self.boat / "delete-lost").touch()  # Boat accepted the request; its answer never arrived.
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                patch("sys.stderr"), self.assertRaisesRegex(RuntimeError, "bx_run"):
            worker.stop("bx_run")
        record = boat_run.load("bx_run")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("requested", None))
        (self.boat / "info-forbidden").touch()  # No authoritative answer about the VM.
        for _ in range(2):
            with patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                    self.assertRaisesRegex(RuntimeError, "bx_run.*outcome is unknown"):
                worker.stop("bx_run")
        (self.boat / "info-forbidden").unlink()
        with patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                self.assertRaisesRegex(RuntimeError, "outcome is unknown"):
            worker.stop("bx_run")  # Boat shows the VM, still being deleted: not a proof either way.
        self.assertEqual(len(self.boat_calls("delete")), 1)
        self.assertEqual(boat_run.load("bx_run")["state"], "ended")

    def test_a_model_the_vm_does_not_offer_deletes_the_vm_and_leaves_no_instance(self):
        self.apply("codex")
        self.driver = "codex"
        deleting, calls = self.deletions(("completed", "bdop_1"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "not available on the VM"):
            self.start(provider="codex", model="gpt-9-none", effort="high")
        self.assertEqual(calls, [("bx_run", None)])
        self.assertNotIn("boat-bx_run", self.settings()["providerInstances"])
        record = boat_run.load("bx_run")
        self.assertEqual(record["state"], "deleted")
        self.assertEqual(record["deletion"]["status"], "confirmed")
        self.assertEqual(record["deletion"]["operation"], "bdop_1")
        self.assertEqual(record["retirement"]["status"], "done")

    def test_a_failed_start_deletes_the_vm_even_when_local_cleanup_fails(self):
        self.apply("codex")
        self.driver = "codex"
        for broken in ("setup", "relay"):
            with self.subTest(broken=broken):
                boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
                deleting, calls = self.deletions(("completed", "bdop_2"))
                failing = (patch.object(worker, "output", side_effect=subprocess.CalledProcessError(1, "boat"))
                           if broken == "setup" else
                           patch.object(worker, "wait_for_tunnel", side_effect=RuntimeError("no tunnel")))
                with deleting, failing, patch("sys.stderr"), \
                        patch.object(worker.boat_relay, "stop", side_effect=OSError("relay folder gone")), \
                        patch.object(worker.boat_run, "remove_instance", side_effect=boat_run.RunError("settings")), \
                        patch.object(worker, "create_vm", return_value=("bx_run", None)), \
                        patch.object(worker.boat_relay, "ensure"), patch("builtins.print"), \
                        self.assertRaisesRegex(RuntimeError, "setup on bx_run failed|no tunnel"):
                    worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
                self.assertEqual(calls, [("bx_run", None)])  # The remote deletion was still requested and confirmed.
                record = boat_run.load("bx_run")
                self.assertEqual(record["deletion"]["status"], "confirmed")
                self.assertEqual(record["retirement"]["status"], "failed")
                self.assertTrue(any("relay folder gone" in p for p in record["retirement"]["problems"]))
                self.assertEqual(record["state"], "ended")  # Not "deleted": the local part is still to retry.

    def test_a_vm_that_boat_created_before_its_creation_failed_is_recorded_and_its_deletion_confirmed(self):
        self.apply("codex")
        events = [{"event": "created", "id": "bx_half"}, {"event": "error", "error": "the VM did not become ready"}]
        os.environ["FAKE_BOAT_NEW_OUTPUT"] = "".join(json.dumps(event) + "\n" for event in events)
        os.environ["FAKE_BOAT_NEW_STATUS"] = "1"
        deleting, calls = self.deletions(("pending", "bdop_12"))
        saved = []
        real = boat_run.save
        with deleting, patch.object(worker.boat_run, "save", side_effect=lambda r, b=None: (saved.append(dict(r)),
                                                                                           real(r, b))), \
                patch.object(worker.boat_relay, "stop"), patch("builtins.print"), patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "Boat creation failed"):
            worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
        self.assertEqual(saved[0]["vm"], "bx_half")  # Recorded before the rollback asked Boat for anything.
        self.assertNotIn("deletion", saved[0])
        self.assertEqual(calls, [("bx_half", None)])
        record = boat_run.load("bx_half")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("pending", "bdop_12"))
        boat_calls = [json.loads(line) for line in (self.boat / "calls").read_text().splitlines()]
        self.assertFalse(any(call[0] == "delete" for call in boat_calls), boat_calls)  # Only the tracked deletion.
        # The unconfirmed rollback is retryable: stop resumes the recorded operation.
        deleting, calls = self.deletions(("completed", "bdop_12"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_half")
        self.assertEqual(calls, [("bx_half", "bdop_12")])
        self.assertEqual(boat_run.load("bx_half")["state"], "deleted")

    def test_a_start_whose_vm_cannot_be_recorded_requests_no_untracked_deletion_and_says_so(self):
        self.apply("codex")
        os.environ["FAKE_BOAT_NEW_OUTPUT"] = json.dumps({"event": "ready", "id": "bx_nosave"}) + "\n"
        deleting, calls = self.deletions(("completed", "bdop_14"))
        saving, _ = self.saving(lambda record, _: True)
        with deleting, saving, patch.object(worker, "PERSIST_DELAY", 0), patch.object(worker.boat_relay, "stop"), \
                patch("builtins.print") as printed, \
                self.assertRaisesRegex(boat_run.RunError, "cannot save the run record of bx_nosave"):
            worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
        self.assertEqual(calls, [])
        warned = " ".join(str(call.args[0]) for call in printed.call_args_list if call.kwargs.get("file"))
        self.assertIn("boat delete --yes bx_nosave", warned)

    def test_an_interrupted_creation_records_the_vm_boat_made_and_rolls_it_back(self):
        self.apply("codex")
        real = subprocess.run

        def run(command, *args, **kwargs):
            if command[:2] == ["boat", "new"]:
                raise KeyboardInterrupt
            return real(command, *args, **kwargs)

        deleting, calls = self.deletions(("completed", "bdop_13"))
        with deleting, patch.object(worker.subprocess, "run", side_effect=run), \
                patch.object(worker, "find_created_by_name", return_value="bx_cut"), \
                patch.object(worker.boat_relay, "stop"), patch("builtins.print"), patch("sys.stderr"), \
                self.assertRaises(KeyboardInterrupt):
            worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
        self.assertEqual(calls, [("bx_cut", None)])
        self.assertEqual(boat_run.load("bx_cut")["state"], "deleted")

    def test_an_unconfirmed_rollback_deletion_is_recorded_and_stop_resumes_that_operation(self):
        self.apply("codex")
        self.driver = "codex"
        deleting, calls = self.deletions(("pending", "bdop_3"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "not available on the VM"):
            self.start(provider="codex", model="gpt-9-none", effort="high")
        record = boat_run.load("bx_run")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("pending", "bdop_3"))
        self.assertEqual(record["state"], "ended")
        deleting, calls = self.deletions(("completed", "bdop_3"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", "bdop_3")])  # Resumed the same operation, no second deletion.
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_deletion_reports_its_operation_and_resumes_it_without_a_second_request(self):
        def result(status):
            data = {"operation": {"id": "bdop_7", "targetId": "bx_run", "kind": "sandbox", "status": status}}
            return subprocess.CompletedProcess([], 0, stdout=json.dumps(data))

        for resume, first in ((None, ["boat", "delete", "--yes", "bx_run", "--json"]),
                              ("bdop_7", ["boat", "deletion", "status", "bdop_7", "--json"])):
            with self.subTest(resume=resume), patch.object(worker.time, "sleep"), \
                    patch.object(worker.subprocess, "run", side_effect=[result("pending"), result("completed")]) as run:
                seen = []
                self.assertEqual(worker.delete_check_vm("bx_run", resume, lambda *a: seen.append(a)), "bdop_7")
                self.assertEqual(run.call_args_list[0].args[0], first)
                self.assertEqual(seen, [("bdop_7", "pending"), ("bdop_7", "completed")])
        with self.assertRaisesRegex(RuntimeError, "not a Boat deletion operation"):
            worker.delete_check_vm("bx_run", "x; rm -rf /")

    MISSING = object()

    def boat_answer(self, status=MISSING, op="bdop_7", vm="bx_run", kind="sandbox"):
        operation = {"id": op, "targetId": vm, "kind": kind}
        if status is not self.MISSING:
            operation["status"] = status
        return subprocess.CompletedProcess([], 0, stdout=json.dumps({"operation": operation}))

    def test_only_boats_exact_failed_status_for_this_operation_and_vm_proves_a_deletion_failed(self):
        # Blank, missing, differently spelled, future or non-text statuses prove nothing: the outcome stays
        # unknown, the operation ID is still reported (so it is saved and resumed), and DeletionFailed, the one
        # outcome that allows a new request, is never raised.
        unknown = [self.MISSING, None, "", " ", "Failed", "FAILED", " failed", "failed\n", "failure", "error",
                   "cancelled", "canceled", "rejected", "aborted", "queued", "deleting", "completed-with-errors",
                   "x" * 5000, 0, 1, True, ["failed"], {"status": "failed"}]
        for resume in (None, "bdop_7"):
            for status in unknown:
                with self.subTest(resume=resume, status=status), patch.object(worker.time, "sleep"), \
                        patch.object(worker.subprocess, "run", side_effect=[self.boat_answer(status)]):
                    seen = []
                    with self.assertRaises(RuntimeError) as caught:
                        worker.delete_check_vm("bx_run", resume, lambda *a: seen.append(a))
                    self.assertNotIsInstance(caught.exception, worker.DeletionFailed)
                    self.assertIn("bdop_7", str(caught.exception))
                    self.assertIn("unknown", str(caught.exception))
                    self.assertLess(len(str(caught.exception)), 600)
                    self.assertEqual(seen, [("bdop_7", "unknown")])
            # Boat's exact `failed`, for this operation of this VM: an authoritative failure.
            with self.subTest(resume=resume, status="failed"), patch.object(worker.time, "sleep"), \
                    patch.object(worker.subprocess, "run", side_effect=[self.boat_answer("pending"),
                                                                        self.boat_answer("failed")]):
                seen = []
                with self.assertRaises(worker.DeletionFailed) as caught:
                    worker.delete_check_vm("bx_run", resume, lambda *a: seen.append(a))
                self.assertEqual((caught.exception.operation, caught.exception.status), ("bdop_7", "failed"))
                self.assertEqual(seen, [("bdop_7", "pending"), ("bdop_7", "failed")])
        # `failed` for another operation, another VM or another kind identifies nothing: no ID is reported at all.
        for answer, resume in ((self.boat_answer("failed", op="bdop_8"), "bdop_7"),
                               (self.boat_answer("failed", vm="bx_other"), None),
                               (self.boat_answer("failed", vm="bx_other"), "bdop_7"),
                               (self.boat_answer("failed", kind="volume"), None),
                               (self.boat_answer("failed", op="bdop_x;"), None)):
            with self.subTest(answer=answer.stdout, resume=resume), \
                    patch.object(worker.subprocess, "run", side_effect=[answer]):
                seen = []
                with self.assertRaisesRegex(RuntimeError, "unexpected deletion operation") as caught:
                    worker.delete_check_vm("bx_run", resume, lambda *a: seen.append(a))
                self.assertNotIsInstance(caught.exception, worker.DeletionFailed)
                self.assertEqual(seen, [])

    def test_an_unknown_deletion_status_keeps_its_operation_and_is_never_replayed(self):
        # Against the Boat double: Boat answers the request with statuses that are not its exact `failed`. Each
        # stop keeps the operation ID, resumes it by that ID, and never requests a second deletion; only Boat's
        # later `completed` for that operation releases the run.
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        (self.boat / "delete-status").write_text("Failed")
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                patch("sys.stderr"), self.assertRaisesRegex(RuntimeError, "bdop_1.*unknown"):
            worker.stop("bx_run")
        record = boat_run.load("bx_run")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("unknown", "bdop_1"))
        for later in ("", "cancelled", "FAILED"):
            (self.boat / "ops" / "bdop_1.next").write_text(later)
            with self.subTest(later=later), patch.object(worker.time, "sleep"), \
                    patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                    self.assertRaisesRegex(RuntimeError, "bdop_1.*unknown"):
                worker.stop("bx_run")
            record = boat_run.load("bx_run")
            self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"], record["state"]),
                             ("unknown", "bdop_1", "ended"))
            self.assertEqual(record["deletion"]["previous"], [])
        (self.boat / "ops" / "bdop_1.next").write_text("completed")
        with patch.object(worker.time, "sleep"), patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(self.boat_calls("delete"), [["delete", "--yes", "bx_run"]])
        self.assertEqual(self.boat_calls("deletion"), [["deletion", "status", "bdop_1"]] * 4)
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"]),
                         ("deleted", "confirmed", "bdop_1"))

    def test_stop_retires_the_instance_keeps_its_name_and_deletes_the_vm(self):
        self.apply("claudeAgent")
        self.driver = "codex"
        self.start("maker")
        record = boat_run.load("bx_run")
        before = self.settings()["providerInstances"]["boat-bx_run"]
        deleting, calls = self.deletions(("completed", "bdop_9"))
        with deleting, patch.object(worker.boat_relay, "stop") as stop, patch("builtins.print"):
            worker.stop("bx_run")
            worker.stop("bx_run")  # Already released: nothing happens twice.
        self.assertEqual(calls, [("bx_run", None)])
        stop.assert_called_once_with("bx_run")
        after = self.settings()["providerInstances"]["boat-bx_run"]
        self.assertFalse(after["enabled"])
        self.assertEqual({k: v for k, v in after.items() if k != "enabled"},
                         {k: v for k, v in before.items() if k != "enabled"})
        released = boat_run.load("bx_run")
        self.assertEqual(released["state"], "deleted")
        self.assertEqual((released["deletion"]["status"], released["deletion"]["operation"]), ("confirmed", "bdop_9"))
        self.assertEqual(released["retirement"]["status"], "done")
        self.assertEqual(record["instance"], "boat-bx_run")
        # A container start regenerates the settings and keeps the retired instance.
        with patch("sys.stderr"):
            boat_profile.prepare("codex+claude")
        self.assertEqual(self.settings()["providerInstances"]["boat-bx_run"], after)

    def test_stop_detaches_the_runs_t3_sessions_once_admission_is_closed_and_before_its_instance_and_providers_go(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        steps = []

        def detach(instance):
            # Admission is closed (the run is ended) and the instance is still enabled with its providers running.
            steps.append(("detach", instance, boat_run.load("bx_run")["state"],
                          self.settings()["providerInstances"]["boat-bx_run"]["enabled"]))
            return []

        real_set_instance = boat_run.set_instance
        deleting, _ = self.deletions(("completed", "bdop_9"))
        with deleting, patch.object(worker.boat_relay, "stop", side_effect=lambda vm: steps.append("relay")), \
                patch.object(worker.t3_sessions, "detach_run_sessions", side_effect=detach) as detached, \
                patch.object(worker.boat_run, "set_instance",
                             side_effect=lambda *a: (steps.append("disable"), real_set_instance(*a))), \
                patch.object(worker, "stop_providers", side_effect=lambda vm: steps.append("providers")), \
                patch("builtins.print"):
            worker.stop("bx_run")
            worker.stop("bx_run")  # Already released: nothing is detached again.
        detached.assert_called_once_with("boat-bx_run")
        self.assertEqual(steps, [("detach", "boat-bx_run", "ended", True), "disable", "providers", "relay"])
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_a_detach_problem_is_a_warning_and_the_release_still_completes(self):
        for outcome in (["T3's detach of session s1 from thread t1 is failed"],
                        worker.t3_sessions.DetachError("T3's RPC endpoint could not be asked"),
                        sqlite3.DatabaseError("malformed")):
            with self.subTest(outcome=outcome):
                boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
                self.apply("codex")
                self.driver = "codex"
                self.start("maker")
                deleting, calls = self.deletions(("completed", "bdop_9"))
                effect = {"side_effect": outcome} if isinstance(outcome, Exception) else {"return_value": outcome}
                with deleting, patch.object(worker.boat_relay, "stop"), patch("sys.stdout", new_callable=io.StringIO), \
                        patch.object(worker.t3_sessions, "detach_run_sessions", **effect), \
                        patch("sys.stderr", new_callable=io.StringIO) as stderr:
                    worker.stop("bx_run")
                record = boat_run.load("bx_run")
                self.assertEqual((record["state"], record["retirement"]["status"]), ("deleted", "done"))
                self.assertEqual(calls, [("bx_run", None)])
                self.assertFalse(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
                self.assertIn("Warning: ", stderr.getvalue())
                self.assertIn("boat-bx_run", stderr.getvalue())
                self.assertIn("provider error", stderr.getvalue())

    def test_no_session_is_detached_for_an_instance_boat_worker_did_not_create_for_the_run(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        settings = self.settings()
        settings["providerInstances"]["boat-bx_run"]["environment"] = [{"name": "T3_BOAT_RUN", "value": "bx_else"}]
        boat_profile.settings_path(self.home).write_text(json.dumps(settings))
        record = boat_run.load("bx_run")
        with patch.object(worker.boat_relay, "stop"), patch.object(worker, "stop_providers"), \
                patch.object(worker.t3_sessions, "detach_run_sessions") as detached, \
                patch("sys.stderr", new_callable=io.StringIO) as stderr:
            problems = worker.end_run(record)
        detached.assert_not_called()
        self.assertTrue(any("not created by boat-worker" in p for p in problems), problems)  # As before.
        self.assertIn("no T3 session was detached", stderr.getvalue())
        # Without an instance in T3's settings there is no session of it to detach either.
        del settings["providerInstances"]["boat-bx_run"]
        boat_profile.settings_path(self.home).write_text(json.dumps(settings))
        with patch.object(worker.boat_relay, "stop"), patch.object(worker, "stop_providers"), \
                patch.object(worker.t3_sessions, "detach_run_sessions") as detached, patch("sys.stderr"):
            worker.end_run(record)
        detached.assert_not_called()

    def test_a_state_lock_that_cannot_be_taken_detaches_nothing_and_the_rest_of_the_release_goes_on_as_before(self):
        # Ownership of the instance cannot be verified (its settings are read under the state lock): no session is
        # detached and the settings are not changed, while the run-scoped steps go on as on the base, the problem is
        # reported and a later stop finishes the retirement.
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        lock = self.home / ".t3-boat-state.lock"
        lock.chmod(0o400)
        self.addCleanup(lock.chmod, 0o600)
        settings = boat_profile.settings_path(self.home).read_bytes()
        deleting, calls = self.deletions(("completed", "bdop_9"))
        with deleting, patch.object(worker.boat_relay, "stop") as relay, \
                patch.object(worker, "stop_providers") as providers, \
                patch.object(worker.t3_sessions, "detach_run_sessions", return_value=[]) as detached, \
                patch("sys.stdout", new_callable=io.StringIO), \
                patch("sys.stderr", new_callable=io.StringIO) as stderr, self.assertRaises(RuntimeError):
            worker.stop("bx_run")
        detached.assert_not_called()
        providers.assert_called_once_with("bx_run")
        relay.assert_called_once_with("bx_run")
        self.assertEqual(calls, [("bx_run", None)])
        self.assertEqual(boat_profile.settings_path(self.home).read_bytes(), settings)
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["retirement"]["status"], record["deletion"]["status"]),
                         ("ended", "failed", "confirmed"))  # As on the base: the retirement is left to a retry.
        self.assertTrue(any("Permission denied" in p for p in record["retirement"]["problems"]), record)
        self.assertIn("no T3 session was detached for boat-bx_run", stderr.getvalue())
        self.assertIn("could not be verified", stderr.getvalue())
        self.assertIn("Permission denied", stderr.getvalue())

        lock.chmod(0o600)
        with patch.object(worker.boat_relay, "stop"), patch.object(worker, "stop_providers"), \
                patch.object(worker.t3_sessions, "detach_run_sessions", return_value=[]) as detached, \
                patch("sys.stdout", new_callable=io.StringIO), patch("sys.stderr", new_callable=io.StringIO):
            worker.stop("bx_run")
        detached.assert_called_once_with("boat-bx_run")
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["retirement"]["status"]), ("deleted", "done"))
        self.assertFalse(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
        self.assertEqual(calls, [("bx_run", None)])  # The confirmed deletion is not requested again.

    def test_any_failure_to_verify_ownership_or_to_detach_is_a_warning_and_never_ends_the_release(self):
        for target, error in (("boat_run.instance_owned", OSError(5, "Input/output error")),
                              ("boat_run.instance_owned", ValueError("bad settings")),
                              ("t3_sessions.detach_run_sessions", TypeError("unexpected row"))):
            with self.subTest(target=target, error=error):
                record = {"instance": "boat-bx_run", "vm": "bx_run"}
                module, name = target.split(".")
                with patch.object(getattr(worker, module), name, side_effect=error), \
                        patch.object(worker.boat_run, "instance_owned", return_value=True) \
                        if module == "t3_sessions" else contextlib.nullcontext():
                    warnings = worker.detach_sessions(record)
                self.assertEqual(len(warnings), 1, warnings)
                self.assertIn("boat-bx_run", warnings[0])
                self.assertIn(str(error.args[-1]), warnings[0])

    def test_a_failed_starts_rollback_detaches_nothing(self):
        self.apply("codex")
        self.driver = "codex"
        deleting, calls = self.deletions(("completed", "bdop_3"))
        with deleting, patch.object(worker, "create_vm", return_value=("bx_run", None)), \
                patch.object(worker, "output", return_value=""), patch.object(worker.boat_relay, "ensure"), \
                patch.object(worker.boat_relay, "stop"), patch.object(worker, "wait_for_tunnel"), \
                patch.object(worker, "discover", side_effect=RuntimeError("no models")), \
                patch.object(worker.t3_sessions, "detach_run_sessions") as detached, \
                patch("builtins.print"), patch("sys.stderr"), self.assertRaisesRegex(RuntimeError, "no models"):
            worker.start_native("maker")
        detached.assert_not_called()  # The start never handed out its delegation target: no thread ran.
        self.assertEqual(calls, [("bx_run", None)])
        self.assertNotIn("boat-bx_run", self.settings()["providerInstances"])

    def test_stop_deletes_the_vm_when_local_retirement_fails_and_a_retry_finishes_only_what_is_left(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls = self.deletions(("completed", "bdop_4"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"), patch("sys.stderr"), \
                patch.object(worker.boat_run, "set_instance", side_effect=boat_run.RunError("settings locked")), \
                self.assertRaisesRegex(RuntimeError, "boat-worker stop bx_run"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", None)])
        record = boat_run.load("bx_run")
        self.assertEqual(record["deletion"]["status"], "confirmed")
        self.assertEqual(record["retirement"], dict(record["retirement"], status="failed",
                                                    problems=["settings locked"]))
        self.assertEqual(record["state"], "ended")
        self.assertTrue(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
        deleting, calls = self.deletions()
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [])  # The VM's deletion is confirmed: it is never requested again.
        self.assertFalse(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_a_failed_deletion_keeps_the_local_retirement_and_a_retry_deletes_again(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls = self.deletions(("failed", "bdop_15"))
        with deleting, patch.object(worker.boat_relay, "stop") as stop, patch("builtins.print"), \
                patch("sys.stderr"), self.assertRaisesRegex(RuntimeError, "boat-worker stop bx_run"):
            worker.stop("bx_run")
        record = boat_run.load("bx_run")
        self.assertEqual(record["retirement"]["status"], "done")
        self.assertEqual((record["deletion"]["status"], record["deletion"]["operation"]), ("failed", "bdop_15"))
        self.assertFalse(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
        # The retry first checks the failed operation; Boat still reports it failed, so one new deletion follows.
        deleting, calls = self.deletions(("failed", "bdop_15"), ("completed", "bdop_5"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", "bdop_15"), ("bx_run", None)])
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")
        printed = []
        with patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))):
            worker.list_runs()
        self.assertEqual(printed[0].split("\t")[:2], ["bx_run", "deleted"])
        self.assertIn("retired", printed[0].split("\t"))
        self.assertIn("deleted:bdop_5", printed[0].split("\t"))

    def saving(self, fails):
        """A double of boat_run.save that raises OSError whenever `fails(record, attempt)` says so."""
        real, attempts = boat_run.save, []

        def save(record, base=None):
            attempts.append(json.loads(json.dumps(record)))
            if fails(record, len(attempts)):
                raise OSError("disk full")
            return real(record, base)

        return patch.object(worker.boat_run, "save", side_effect=save), attempts

    def test_a_confirmed_deletion_that_cannot_be_recorded_is_not_reported_and_a_retry_never_deletes_again(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls = self.deletions(("completed", "bdop_6"))
        confirmed = lambda record, _: (record.get("deletion") or {}).get("status") == "confirmed"
        saving, _ = self.saving(confirmed)
        printed = []
        with deleting, saving, patch.object(worker.boat_relay, "stop"), patch.object(worker, "PERSIST_DELAY", 0), \
                patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))), \
                self.assertRaisesRegex(RuntimeError, "bdop_6.*could not be recorded.*boat-worker stop bx_run"):
            worker.stop("bx_run")
        self.assertFalse(any("Deleted" in line for line in printed), printed)
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"]),
                         ("ended", "completed", "bdop_6"))
        deleting, calls = self.deletions(("completed", "bdop_6"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", "bdop_6")])  # The recorded operation is checked; no second deletion.
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_a_released_state_that_cannot_be_recorded_fails_and_a_retry_only_records_it(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls = self.deletions(("completed", "bdop_8"))
        saving, _ = self.saving(lambda record, _: record.get("state") == "deleted")
        with deleting, saving, patch.object(worker.boat_relay, "stop"), patch.object(worker, "PERSIST_DELAY", 0), \
                patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "could not be recorded"):
            worker.stop("bx_run")
        self.assertEqual(boat_run.load("bx_run")["state"], "ended")
        deleting, calls = self.deletions()
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [])
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_transient_write_failures_are_retried_and_the_release_still_completes_once(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls = self.deletions(("completed", "bdop_10"))
        saving, attempts = self.saving(lambda record, attempt: attempt % 2 == 1)  # Every other write fails.
        with deleting, saving, patch.object(worker.boat_relay, "stop"), patch.object(worker, "PERSIST_DELAY", 0), \
                patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", None)])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["retirement"]["status"]),
                         ("deleted", "confirmed", "done"))

    def test_no_vm_deletion_is_requested_unless_the_request_is_recorded_first(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls = self.deletions(("completed", "bdop_11"))
        saving, _ = self.saving(lambda record, _: True)
        with deleting, saving, patch.object(worker.boat_relay, "stop"), patch.object(worker, "PERSIST_DELAY", 0), \
                patch("builtins.print"), patch("sys.stderr"), \
                self.assertRaisesRegex(RuntimeError, "not fully released"):
            worker.stop("bx_run")
        self.assertEqual(calls, [])  # Without a durable record of the request, Boat is never asked to delete.
        self.assertEqual(boat_run.load("bx_run")["state"], "active")

    # Concurrent releases. Barriers make each interleaving deterministic: a deletion double that holds the first
    # request in flight until the test releases it, and an event set once a second caller finds the run's release
    # lock held, so the test knows that caller is waiting rather than racing.

    def held_deletion(self):
        """A double of delete_check_vm: the first call reports its operation bdop_1 pending, sets `entered` and
        waits for `release` before Boat completes it; any later call completes at once (a new request gets the next
        bdop_N, a resumed one its own ID). Records each call as (vm, operation_id)."""
        calls, entered, release = [], threading.Event(), threading.Event()

        def delete(vm, operation_id=None, progress=None):
            calls.append((vm, operation_id))
            operation = operation_id or f"bdop_{len(calls)}"
            if len(calls) == 1:
                progress(operation, "pending")
                entered.set()
                self.assertTrue(release.wait(60), "the test never released the held deletion")
            progress(operation, "completed")
            return operation

        return patch.object(worker, "delete_check_vm", side_effect=delete), calls, entered, release

    @staticmethod
    def contention(name="release.lock"):
        """An event set once a caller finds the run's lock file `name` held by another holder."""
        waiting, real = threading.Event(), boat_run.fcntl.flock

        def flock(fd, operation):
            try:
                return real(fd, operation)
            except BlockingIOError:
                try:
                    if os.readlink(f"/proc/self/fd/{fd}").endswith("/" + name):
                        waiting.set()
                except OSError:
                    pass
                raise

        return patch.object(boat_run.fcntl, "flock", side_effect=flock), waiting

    @staticmethod
    def in_thread(function, *args, **kwargs):
        outcome = {}

        def run():
            try:
                outcome["result"] = function(*args, **kwargs)
            except BaseException as error:  # Reported to the test, which asserts on it.
                outcome["error"] = error

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, outcome

    def starting(self, snapshot_of=None):
        """The patches of a start on the simulated VM, without the printing that self.start() captures."""
        return [patch.object(worker, "create_vm", return_value=("bx_run", None)),
                patch.object(worker, "output", return_value=""), patch.object(worker.boat_relay, "ensure"),
                patch.object(worker, "wait_for_tunnel"),
                patch.object(worker.model_catalog, "provider_snapshot",
                             side_effect=snapshot_of or (lambda instance: snapshot(instance, "codex")))]

    def printing(self):
        printed = []
        return patch("builtins.print", side_effect=lambda *a, **k: printed.append(" ".join(map(str, a)))), printed

    def test_two_concurrent_stops_request_one_deletion_and_the_second_reports_the_release(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        deleting, calls, entered, release = self.held_deletion()
        contending, waiting = self.contention()
        printing, printed = self.printing()
        with deleting, contending, printing, patch.object(worker.boat_relay, "stop"):
            first, one = self.in_thread(worker.stop, "bx_run")
            self.assertTrue(entered.wait(30))  # The first stop's deletion request is in flight.
            second, two = self.in_thread(worker.stop, "bx_run")
            self.assertTrue(waiting.wait(10), "the second stop did not wait for the first")
            self.assertEqual(calls, [("bx_run", None)])
            release.set()
            first.join(60)
            second.join(60)
        self.assertEqual((one.get("error"), two.get("error")), (None, None))
        self.assertEqual(calls, [("bx_run", None)])  # One deletion, never resumed or requested again.
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"],
                          record["retirement"]["status"]), ("deleted", "confirmed", "bdop_1", "done"))
        self.assertEqual(sum("already released (deletion bdop_1)" in line for line in printed), 1, printed)

    def test_a_stop_during_a_start_rollback_waits_for_it_and_deletes_nothing_again(self):
        self.apply("codex")
        deleting, calls, entered, release = self.held_deletion()
        contending, waiting = self.contention()
        printing, printed = self.printing()
        with contextlib.ExitStack() as patches:
            for patcher in [*self.starting(), deleting, contending, printing, patch("sys.stderr"),
                            patch.object(worker.boat_relay, "stop")]:
                patches.enter_context(patcher)
            starting, started = self.in_thread(worker.start_native, provider="codex", model="gpt-9-none",
                                               effort="high")
            self.assertTrue(entered.wait(30))  # The rollback's deletion request is in flight.
            stopping, stopped = self.in_thread(worker.stop, "bx_run")
            self.assertTrue(waiting.wait(10), "the stop did not wait for the rollback")
            release.set()
            starting.join(60)
            stopping.join(60)
        self.assertRegex(str(started.get("error")), "not available on the VM")
        self.assertIsNone(stopped.get("error"))
        self.assertEqual(calls, [("bx_run", None)])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"],
                          record["retirement"]["status"]), ("deleted", "confirmed", "bdop_1", "done"))
        self.assertNotIn("boat-bx_run", self.settings()["providerInstances"])
        self.assertTrue(any("already released (deletion bdop_1)" in line for line in printed), printed)

    def test_a_start_ended_by_a_concurrent_stop_rolls_back_without_a_second_deletion_or_a_stale_overwrite(self):
        # The stop releases the run while the start waits for T3's catalog; the start then finds its run ended. Its
        # rollback reads the saved record, sees the release, and neither overwrites it with the start's older copy
        # nor requests another deletion. It removes the instance, since the start never handed out its target.
        self.apply("codex")
        discovering, resume = threading.Event(), threading.Event()

        def catalog_after_the_stop(instance):
            discovering.set()
            self.assertTrue(resume.wait(60))
            return snapshot(instance, "codex")

        deleting, calls = self.deletions(("completed", "bdop_1"))
        printing, printed = self.printing()
        with contextlib.ExitStack() as patches:
            for patcher in [*self.starting(catalog_after_the_stop), deleting, printing, patch("sys.stderr"),
                            patch.object(worker.boat_relay, "stop")]:
                patches.enter_context(patcher)
            starting, started = self.in_thread(worker.start_native, "maker")
            self.assertTrue(discovering.wait(30))  # The run is active and its instance enabled.
            worker.stop("bx_run")
            self.assertEqual(boat_run.load("bx_run")["state"], "deleted")
            resume.set()
            starting.join(60)
        self.assertRegex(str(started.get("error")), "ended while it started")
        self.assertEqual(calls, [("bx_run", None)])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"],
                          record["retirement"]["status"]), ("deleted", "confirmed", "bdop_1", "done"))
        self.assertNotIn("boat-bx_run", self.settings()["providerInstances"])
        self.assertFalse(any("Delegation target" in line for line in printed), printed)

    # A saved run record that cannot be trusted (unreadable, invalid, or gone after the start saved it) may hold a
    # confirmed deletion. A release never replaces it with an older copy and never requests a deletion from it.

    SPOILED = {"truncated": b'{"vm": "bx_run", "state": "del', "not an object": b"[]\n",
               "another run": b'{"vm": "bx_other", "state": "deleted"}\n',
               "unknown state": b'{"vm": "bx_run", "state": "paused"}\n',
               "deletion not an object": b'{"vm": "bx_run", "state": "ended", "deletion": "confirmed"}\n'}

    def spoilings(self):
        return ([] if os.geteuid() == 0 else ["unreadable"]) + ["missing", *self.SPOILED]

    @staticmethod
    def spoil(how):
        """Make the run's saved record untrustworthy in way `how`, its folder still writable; returns a function
        that puts the original back."""
        path = boat_run.run_dir("bx_run") / "run.json"
        original = path.read_bytes()
        if how == "unreadable":
            path.chmod(0)
        elif how == "missing":
            path.unlink()
        else:
            path.write_bytes(StartStopTests.SPOILED[how])
        return lambda: (path.unlink(missing_ok=True), path.write_bytes(original), path.chmod(0o600))

    @staticmethod
    def evidence():
        """The saved record as it is on disk: its bytes and inode identity, or None when there is none."""
        path = boat_run.run_dir("bx_run") / "run.json"
        try:
            status = path.stat()
        except FileNotFoundError:
            return None
        mode = status.st_mode & 0o777
        path.chmod(0o600)
        try:
            data = path.read_bytes()
        finally:
            path.chmod(mode)
        return status.st_ino, status.st_mtime_ns, data

    def test_a_rollback_after_a_stop_released_the_run_never_trusts_an_unreadable_or_invalid_record(self):
        # The stop releases the run (one confirmed deletion) while the start waits for T3's catalog. The saved record
        # then becomes unreadable, invalid or disappears, its folder still writable. The start fails, and its
        # rollback must neither rewrite that record from the start's older copy nor request another deletion.
        self.apply("codex")
        for how in self.spoilings():
            with self.subTest(spoiled=how):
                boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
                deleting, calls = self.deletions(("completed", "bdop_1"))
                discovering, resume = threading.Event(), threading.Event()

                def catalog_after_the_stop(instance):
                    discovering.set()
                    self.assertTrue(resume.wait(60))
                    return snapshot(instance, "codex")

                printing, printed = self.printing()
                with contextlib.ExitStack() as patches:
                    for patcher in [*self.starting(catalog_after_the_stop), deleting, printing,
                                    patch.object(worker.boat_relay, "stop")]:
                        patches.enter_context(patcher)
                    starting, started = self.in_thread(worker.start_native, "maker")
                    self.assertTrue(discovering.wait(30))
                    worker.stop("bx_run")
                    self.assertEqual(boat_run.load("bx_run")["state"], "deleted")
                    restore = self.spoil(how)
                    before = self.evidence()
                    resume.set()
                    starting.join(60)
                    self.assertIsNotNone(started.get("error"))  # The start fails: `boat-worker start` exits non-zero.
                    self.assertEqual(self.evidence(), before)  # Not rewritten, not replaced, not recreated.
                    self.assertEqual(calls, [("bx_run", None)])
                    self.assertTrue(any("was not rolled back" in line and "boat-worker stop bx_run" in line
                                        for line in printed), printed)
                    # A stop on the spoiled record also changes nothing and fails.
                    with self.assertRaises(boat_run.RunError):
                        worker.stop("bx_run")
                    self.assertEqual(self.evidence(), before)
                    self.assertEqual(calls, [("bx_run", None)])
                    # Once the record reads again, a stop reports the release; still one deletion across all calls.
                    restore()
                    worker.stop("bx_run")
                self.assertEqual(calls, [("bx_run", None)])
                record = boat_run.load("bx_run")
                self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"]),
                                 ("deleted", "confirmed", "bdop_1"))
                self.assertTrue(any("already released (deletion bdop_1)" in line for line in printed), printed)

    def test_a_rollback_that_cannot_trust_the_saved_record_requests_nothing_and_a_stop_recovers_it(self):
        # Nothing released the run, but its saved record cannot be trusted when the start's rollback reads it: the
        # rollback changes and requests nothing. Once the record reads again, one stop deletes the VM once.
        self.apply("codex")
        for how in self.spoilings():
            with self.subTest(spoiled=how):
                boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
                spoiled = {}

                def catalog_then_spoil(instance):
                    spoiled["restore"] = self.spoil(how)
                    spoiled["before"] = self.evidence()
                    return snapshot(instance, "codex")

                deleting, calls = self.deletions(("completed", "bdop_7"))
                printing, printed = self.printing()
                with contextlib.ExitStack() as patches:
                    for patcher in [*self.starting(catalog_then_spoil), deleting, printing,
                                    patch.object(worker.boat_relay, "stop")]:
                        patches.enter_context(patcher)
                    with self.assertRaises(Exception):
                        worker.start_native(provider="codex", model="gpt-9-none", effort="high")
                    self.assertEqual(self.evidence(), spoiled["before"])
                    self.assertEqual(calls, [])
                    self.assertTrue(any("was not rolled back" in line for line in printed), printed)
                    spoiled["restore"]()
                    worker.stop("bx_run")
                self.assertEqual(calls, [("bx_run", None)])
                self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_a_release_whose_record_becomes_untrustworthy_under_its_lock_changes_and_requests_nothing(self):
        # The release read a good record, but the run lock's fresh read of it then fails: nothing is retired,
        # rewritten or deleted.
        self.apply("codex")
        self.driver = "codex"
        for how in self.spoilings():
            with self.subTest(spoiled=how):
                boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
                self.start("maker")
                record = boat_run.load("bx_run")
                restore = self.spoil(how)
                before = self.evidence()
                deleting, calls = self.deletions(("completed", "bdop_8"))
                with deleting, patch.object(worker.boat_relay, "stop") as relay_stop, patch("builtins.print"), \
                        self.assertRaises(boat_run.RunError):
                    worker.release(record)
                self.assertEqual(self.evidence(), before)
                self.assertEqual(calls, [])
                relay_stop.assert_not_called()
                restore()
                self.assertTrue(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])

    def test_a_start_whose_first_record_was_never_saved_still_rolls_back_once_saving_works_again(self):
        # The start's very first save failed every attempt, so nothing was ever saved for the run and no deletion of
        # it can have been confirmed: the rollback works from the start's copy, records the deletion before it
        # requests it, and confirms it.
        self.apply("codex")
        saving, attempts = self.saving(lambda record, attempt: attempt <= worker.PERSIST_ATTEMPTS)
        deleting, calls = self.deletions(("completed", "bdop_9"))
        with saving, deleting, patch.object(worker, "PERSIST_DELAY", 0), patch.object(worker.boat_relay, "stop"), \
                patch.object(worker, "create_vm", return_value=("bx_run", None)), patch("builtins.print"), \
                self.assertRaisesRegex(boat_run.RunError, "cannot save the run record of bx_run"):
            worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
        self.assertEqual(calls, [("bx_run", None)])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"]),
                         ("deleted", "confirmed", "bdop_9"))

    def test_a_rollback_never_trusts_a_deletion_that_lost_its_status_and_a_restored_record_recovers(self):
        # A start's rollback confirms the deletion of its VM but cannot retire the run locally, so the run stays
        # ended. Its saved deletion then loses its status and operation, keeping its confirmation evidence. A
        # second rollback must not read that as "never requested": it writes and requests nothing. Once the record
        # is restored, a stop finishes the retirement without a second deletion.
        record = boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "low", "a worker", self.stub)
        boat_run.save(record)
        deleting, calls = self.deletions(("completed", "bdop_1"), ("completed", "bdop_2"))
        printing, printed = self.printing()
        with deleting, printing, patch("sys.stderr"), patch.object(worker.boat_run, "remove_instance"), \
                patch.object(worker, "stop_providers"), \
                patch.object(worker.boat_relay, "stop", side_effect=boat_run.RunError("the relay still runs")):
            worker.roll_back(dict(record))
            saved = boat_run.load("bx_run")
            self.assertEqual((saved["state"], saved["retirement"]["status"], saved["deletion"]["status"],
                              saved["deletion"]["operation"]), ("ended", "failed", "confirmed", "bdop_1"))
            original = (boat_run.run_dir("bx_run") / "run.json").read_bytes()
            del saved["deletion"]["status"], saved["deletion"]["operation"]
            boat_run.save(saved)
            before = self.evidence()
            with self.assertRaisesRegex(boat_run.BadRecord, "deletion"):
                boat_run.saved("bx_run")
            worker.roll_back(dict(record))
            self.assertEqual(self.evidence(), before)
            self.assertEqual(calls, [("bx_run", None)])
            self.assertTrue(any("was not rolled back" in line for line in printed), printed)
        with self.assertRaises(boat_run.RunError):
            worker.stop("bx_run")
        self.assertEqual(self.evidence(), before)
        self.assertEqual(calls, [("bx_run", None)])
        (boat_run.run_dir("bx_run") / "run.json").write_bytes(original)
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", None)])
        saved = boat_run.load("bx_run")
        self.assertEqual((saved["state"], saved["retirement"]["status"], saved["deletion"]["operation"]),
                         ("deleted", "done", "bdop_1"))

    def test_a_deletion_is_requested_only_for_a_record_without_one_never_for_an_invalid_one(self):
        record = self.ended_run("bx_run", None)
        for deletion in ({"at": boat_run.now(), "previous": [], "evidence": "operation"}, None, "requested",
                         {"status": "pending", "operation": None, "at": boat_run.now()}):
            with self.subTest(deletion=deletion):
                deleting, calls = self.deletions(("completed", "bdop_1"))
                with deleting, patch.object(worker, "vm_absent") as absent, \
                        self.assertRaisesRegex(boat_run.BadRecord, "no deletion is requested"):
                    worker.confirm_deletion(dict(record, deletion=deletion))
                self.assertEqual(calls, [])
                absent.assert_not_called()
        deleting, calls = self.deletions(("completed", "bdop_1"))
        with deleting:
            self.assertEqual(worker.confirm_deletion(dict(record)), "bdop_1")
        self.assertEqual(calls, [("bx_run", None)])

    def captured_saves(self):
        """boat_run.save, also keeping a copy of each record it saved (as JSON reads it back)."""
        real, records = boat_run.save, []

        def save(record, base=None):
            real(record, base)
            records.append(json.loads(json.dumps(record)))

        return patch.object(worker.boat_run, "save", side_effect=save), records

    def genuine_records(self):
        """Every run record this server's writers save while runs go through starts, failed starts and stops:
        each deletion outcome (pending, Boat's unknown and failed status, a lost answer, an unknown outcome, the VM
        reported gone, a completed operation), a failed and a done retirement, and the provisional record of a
        start that failed before its full record was made."""
        self.apply("codex")
        self.driver = "codex"
        capturing, records = self.captured_saves()

        def fresh():
            boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)

        def stop(*outcomes, absent=None, relay=None):
            deleting, _ = self.deletions(*outcomes)
            with deleting, patch.object(worker, "vm_absent", return_value=absent), \
                    patch.object(worker.boat_relay, "stop", side_effect=relay), contextlib.suppress(RuntimeError):
                worker.stop("bx_run")

        with contextlib.ExitStack() as patches:
            for patcher in (capturing, patch("builtins.print"), patch("sys.stderr"),
                            patch.object(worker, "PERSIST_DELAY", 0)):
                patches.enter_context(patcher)
            fresh()
            self.start("maker")
            stop(("pending", "bdop_1"), relay=boat_run.RunError("the relay still runs"))
            stop(("unknown", "bdop_1"))
            stop(("failed", "bdop_1"), ("lost", None))
            stop(absent=False)
            stop(absent=True)
            fresh()
            self.start("maker")
            stop(("completed", "bdop_2"))
            fresh()
            deleting, _ = self.deletions(("pending", "bdop_3"))
            with deleting, patch.object(worker.boat_relay, "stop"), \
                    patch.object(worker, "create_vm", return_value=("bx_run", None)), \
                    patch.object(worker.boat_run, "new_record", side_effect=boat_run.RunError("no full record")), \
                    self.assertRaisesRegex(boat_run.RunError, "no full record"):
                worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
            stop(("completed", "bdop_3"))
        fresh()
        return records

    @staticmethod
    def shape(record):
        deletion = record.get("deletion") or {}
        return (record["state"], "version" in record, (record.get("retirement") or {}).get("status"),
                deletion.get("status"), deletion.get("operation") is None, deletion.get("evidence"))

    def test_every_record_the_production_writers_save_is_trusted_by_a_release(self):
        records = self.genuine_records()
        shapes = {self.shape(record) for record in records}
        for expected in [("starting", True, None, None, True, None), ("active", True, None, None, True, None),
                         ("ended", True, "failed", "requested", True, None),
                         ("ended", True, "failed", "pending", False, None),
                         ("ended", True, "done", "unknown", False, None), ("ended", True, "done", "failed", False, None),
                         ("ended", True, "done", "requested", True, None),
                         ("ended", True, "done", "confirmed", True, "absent"),
                         ("deleted", True, "done", "confirmed", True, "absent"),
                         ("deleted", True, "done", "confirmed", False, "operation"),
                         ("ended", False, "done", "pending", False, None),
                         ("deleted", False, "done", "confirmed", False, "operation")]:
            self.assertIn(expected, shapes)
        for record in records:
            with self.subTest(shape=self.shape(record)):
                boat_run.save(record)
                self.assertEqual(boat_run.saved("bx_run"), record)

    def test_records_of_earlier_versions_and_requests_without_an_id_are_trusted_and_never_repeated(self):
        self.apply("codex")
        at = boat_run.now()
        ended = dict(boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "high", "a worker", self.stub),
                     state="ended", ended=at, retirement={"status": "done", "at": at, "problems": []})
        legacy_released = dict(ended, state="deleted")
        del legacy_released["retirement"]
        # An earlier version's confirmation counts once Boat reports that very operation completed (see
        # test_a_confirmation_an_earlier_version_saved_counts_only_once_boat_reports_that_operation_completed).
        self.boat_operation("bdop_4", "completed")
        cases = [  # (record, Boat shows the VM, expected deletion calls, final state)
            (dict(ended, deletion={"status": "confirmed", "operation": "bdop_4", "at": at}), True, [], "deleted"),
            (legacy_released, True, [], "deleted"),
            (dict(ended, deletion={"status": "failed", "operation": None, "at": at}), True, [], "ended"),
            (dict(ended, deletion={"status": "failed", "operation": None, "at": at}), False, [], "deleted"),
            (dict(ended, deletion={"status": "requested", "operation": None, "at": at, "previous": ["bdop_3"],
                                   "error": "Boat did not answer"}), True, [], "ended"),
            (dict(ended, deletion={"status": "running", "operation": "bdop_5", "at": at}), True,
             [("bx_run", "bdop_5")], "deleted"),
        ]
        for record, shown, expected, state in cases:
            with self.subTest(deletion=record.get("deletion"), shown=shown):
                boat_run.save(record)
                self.assertEqual(boat_run.saved("bx_run"), record)
                deleting, calls = self.deletions(("completed", "bdop_5"))
                with deleting, patch.object(worker, "vm_absent", return_value=not shown), \
                        patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                        contextlib.suppress(RuntimeError):
                    worker.stop("bx_run")
                self.assertEqual(calls, expected)
                self.assertEqual(boat_run.load("bx_run")["state"], state)

    # The deletion records the writer of 4edd889 (an earlier version of this server) saved, captured by running
    # that version's own confirm_deletion and released with Boat's answers canned (requested, pending until the wait
    # ended, completed): its every distinct save, with only the times left out. Its run records hold these fields.
    WRITER_4EDD889_FIELDS = ["created", "deletion", "effort", "ended", "instance", "label", "model", "provider",
                             "remote_port", "retirement", "role", "secrets_dir", "state", "t3_port", "version", "vm",
                             "workspace"]
    WRITER_4EDD889 = {
        "requested, before Boat answered": ("ended", {"operation": None, "status": "requested"}),
        "Boat's raw requested, with its operation": ("ended", {"operation": "bdop_1", "status": "requested"}),
        "Boat's raw pending": ("ended", {"operation": "bdop_1", "status": "pending"}),
        "pending when the wait ended": ("ended", {"error": "Deletion of bx_run is pending. Check: boat deletion "
                                                           "status bdop_1", "operation": "bdop_1", "status": "pending"}),
        "failed, without its operation": ("ended", {"error": "Deletion of bx_run is requested. Check: boat deletion "
                                                             "status bdop_1", "operation": None, "status": "failed"}),
        "Boat's raw completed": ("ended", {"operation": "bdop_1", "status": "completed"}),
        "confirmed": ("ended", {"operation": "bdop_1", "status": "confirmed"}),
        "released": ("deleted", {"operation": "bdop_1", "status": "confirmed"}),
    }

    def historical(self, name):
        """Save the run record the writer of 4edd889 saved in state `name` (WRITER_4EDD889); returns it."""
        state, deletion = self.WRITER_4EDD889[name]
        at = boat_run.now()
        record = dict(boat_run.new_record("bx_run", "codex", "fixture", "low", "fixture", self.stub), state=state,
                      ended=at, retirement={"status": "done", "at": at, "problems": []}, deletion=dict(deletion, at=at))
        self.assertEqual(sorted(record), self.WRITER_4EDD889_FIELDS)
        boat_run.save(record)
        return record

    def boat_operation(self, op, status, **answer):
        """Make the Boat double hold deletion operation `op` of bx_run in `status`; `answer` may name the VM, kind
        or ID Boat reports for it instead (an answer about another operation)."""
        (self.boat / "ops").mkdir(parents=True, exist_ok=True)
        (self.boat / "ops" / op).write_text(json.dumps(dict({"vm": "bx_run", "status": status}, **answer)))

    def boat_deletion_calls(self):
        """Every deletion request, deletion status query and VM query made to the Boat double, in order."""
        path = self.boat / "calls"
        calls = [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        return [call[:3] for call in calls if call[0] in ("delete", "deletion", "info")]

    def release_spies(self):
        """Patches that count every local retirement step a release could take, and Boat's answer about the VM."""
        return [patch.object(owner, name) for owner, name in [
            (worker.boat_relay, "stop"), (worker, "stop_providers"), (worker.boat_run, "set_instance"),
            (worker.boat_run, "remove_instance"), (worker, "vm_absent")]]

    def test_every_deletion_record_the_4edd889_writer_saved_is_trusted(self):
        for name in self.WRITER_4EDD889:
            with self.subTest(saved=name):
                record = self.historical(name)
                self.assertEqual(boat_run.saved("bx_run"), record)

    def test_an_operation_an_earlier_version_saved_as_requested_is_resumed_by_its_id_never_deleted_again(self):
        # 4edd889 saved Boat's own status: `requested`, with the operation Boat named. A retry checks that operation
        # with Boat (the real delete_check_vm against the Boat double) and requests no second deletion.
        self.historical("Boat's raw requested, with its operation")
        self.boat_operation("bdop_1", "completed")
        with patch.object(worker.time, "sleep"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"],
                          record["deletion"]["evidence"]), ("deleted", "confirmed", "bdop_1", "operation"))

    def test_a_requested_operation_that_boat_reports_failed_is_retried_once_and_others_never(self):
        # Boat's exact `failed` for that operation of that VM is still the proof that allows one new deletion.
        self.historical("Boat's raw requested, with its operation")
        self.boat_operation("bdop_1", "failed")
        with patch.object(worker.time, "sleep"), patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"], ["delete", "--yes", "bx_run"]])
        record = boat_run.load("bx_run")
        self.assertEqual((record["state"], record["deletion"]["operation"], record["deletion"]["previous"]),
                         ("deleted", "bdop_2", ["bdop_1"]))

    def test_a_requested_operation_with_an_answer_about_another_is_kept_and_resumed_later(self):
        # An answer about another VM, kind or operation proves nothing: nothing is requested, the operation is kept,
        # and the record it leaves is trusted by the next stop, which resumes the same operation.
        for answer in ({"vm": "bx_other"}, {"kind": "snapshot"}, {"id": "bdop_2"}):
            with self.subTest(answer=answer):
                (self.boat / "calls").unlink(missing_ok=True)
                self.historical("Boat's raw requested, with its operation")
                self.boat_operation("bdop_1", "completed", **answer)
                with patch.object(worker.time, "sleep"), patch("builtins.print"), \
                        self.assertRaisesRegex(RuntimeError, "unexpected deletion operation"):
                    worker.stop("bx_run")
                record = boat_run.saved("bx_run")
                self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"]),
                                 ("ended", "requested", "bdop_1"))
                self.boat_operation("bdop_1", "completed")
                with patch.object(worker.time, "sleep"), patch("builtins.print"):
                    worker.stop("bx_run")
                self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]] * 2)
                self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_a_confirmation_an_earlier_version_saved_counts_only_once_boat_reports_that_operation_completed(self):
        # 4edd889 saved a confirmation as status, operation and time only: also what its pending record becomes
        # when only its status is flipped. Before a release counts it, one read-only query of that operation must
        # report it completed, for this VM and kind. Any other answer changes nothing and requests nothing.
        path = boat_run.run_dir("bx_run") / "run.json"
        no_proof = {"pending": ("pending", {}), "failed": ("failed", {}), "unknown": ("cancelled", {}),
                    "spelled otherwise": ("Completed", {}), "another VM": ("completed", {"vm": "bx_other"}),
                    "another kind": ("completed", {"kind": "snapshot"}), "another operation": ("completed", {"id": "bdop_2"}),
                    "no such operation": (None, {})}
        for name in ("confirmed", "released"):
            for case, (status, answer) in no_proof.items():
                with self.subTest(saved=name, boat=case):
                    (self.boat / "calls").unlink(missing_ok=True)
                    shutil.rmtree(self.boat / "ops", ignore_errors=True)
                    self.historical(name)
                    if status is not None:
                        self.boat_operation("bdop_1", status, **answer)
                    before = self.evidence()
                    with contextlib.ExitStack() as patches:
                        spies = [patches.enter_context(patcher) for patcher in self.release_spies()]
                        patches.enter_context(patch("builtins.print"))
                        with self.assertRaisesRegex(RuntimeError, "bdop_1"):
                            worker.stop("bx_run")
                    self.assertEqual(self.evidence(), before)
                    self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]])
                    for spy in spies:
                        spy.assert_not_called()
            with self.subTest(saved=name, boat="completed"):
                (self.boat / "calls").unlink(missing_ok=True)
                self.historical(name)
                self.boat_operation("bdop_1", "completed")
                printing, printed = self.printing()
                with printing:
                    worker.stop("bx_run")
                    worker.stop("bx_run")  # Now confirmed with its evidence: no further query.
                self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]])
                record = json.loads(path.read_text())
                self.assertEqual((record["state"], record["deletion"]), ("deleted", {
                    "status": "confirmed", "operation": "bdop_1", "at": record["deletion"]["at"], "previous": [],
                    "evidence": "operation"}))
                self.assertTrue(any("already released (deletion bdop_1)" in line for line in printed), printed)

    def test_a_pending_deletion_flipped_to_confirmed_is_refused_and_changes_nothing(self):
        # The reviewer's scenario: a stop leaves Boat's operation pending (with its error and previous operations).
        # Its status alone is then flipped to confirmed, with no evidence or a null one, and also with the run
        # flipped to released. A stop or a rollback must not count that: the record keeps its bytes, nothing local
        # is retired and Boat is not asked anything. Also for the earlier version's pending record with its error.
        record = boat_run.new_record("bx_run", "codex", "fixture", "low", "fixture", self.stub)
        boat_run.save(record)
        deleting, calls = self.deletions(("pending", "bdop_1"))
        with deleting, patch.object(worker.boat_relay, "stop"), patch("builtins.print"), \
                self.assertRaisesRegex(RuntimeError, "pending"):
            worker.stop("bx_run")
        pending = boat_run.load("bx_run")
        self.assertEqual((pending["state"], pending["retirement"]["status"], pending["deletion"]["status"],
                          pending["deletion"]["previous"], "error" in pending["deletion"]),
                         ("ended", "done", "pending", [], True))
        flips = {"no evidence": {"status": "confirmed"}, "null evidence": {"status": "confirmed", "evidence": None}}
        path = boat_run.run_dir("bx_run") / "run.json"
        sources = {"this server's pending record": pending,
                   "4edd889's pending record with its error": self.historical("pending when the wait ended")}
        for source, saved in sources.items():
            for flip, change in flips.items():
                for state in ("ended", "deleted"):
                    with self.subTest(source=source, flip=flip, state=state):
                        (self.boat / "calls").unlink(missing_ok=True)
                        corrupted = dict(saved, state=state, deletion=dict(saved["deletion"], **change))
                        path.write_text(json.dumps(corrupted, indent=2, sort_keys=True) + "\n")
                        before = self.evidence()
                        with self.assertRaises(boat_run.BadRecord):
                            boat_run.saved("bx_run")
                        deleting, calls = self.deletions(("completed", "bdop_1"))
                        with contextlib.ExitStack() as patches:
                            spies = [patches.enter_context(patcher) for patcher in self.release_spies()]
                            for patcher in (deleting, patch("builtins.print"), patch("sys.stderr")):
                                patches.enter_context(patcher)
                            with self.assertRaises(boat_run.BadRecord):
                                worker.stop("bx_run")
                            worker.roll_back(dict(record))
                        self.assertEqual(self.evidence(), before)
                        self.assertEqual(calls, [])
                        self.assertEqual(self.boat_deletion_calls(), [])
                        for spy in spies:
                            spy.assert_not_called()
        # The genuine pending record, restored, is resumed by its operation: no second deletion.
        boat_run.save(pending)
        deleting, calls = self.deletions(("completed", "bdop_1"))
        with deleting, patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(calls, [("bx_run", "bdop_1")])
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    NO_PROOF = {"pending": ("pending", {}), "failed": ("failed", {}), "unknown": ("cancelled", {}),
                "spelled otherwise": ("Completed", {}), "another VM": ("completed", {"vm": "bx_other"}),
                "another kind": ("completed", {"kind": "snapshot"}),
                "another operation": ("completed", {"id": "bdop_2"}), "no such operation": (None, {})}

    def start_released_meanwhile(self, deletion):
        """Start a run whose catalog query fails after a stop saved it released, with `deletion` (its time added) as
        the confirmation. Returns the warnings the start printed and the saved record's evidence before the rollback."""
        self.apply("codex")
        self.driver = "codex"
        (self.boat / "calls").unlink(missing_ok=True)
        boat_run.run_dir("bx_run").joinpath("run.json").unlink(missing_ok=True)
        seen = {}

        def released_then_failed(record):
            at = boat_run.now()
            boat_run.save(dict(record, state="deleted", ended=at, retirement={"status": "done", "at": at,
                                                                                "problems": []},
                               deletion=dict(deletion, at=at)))
            seen["before"] = self.evidence()
            self.assertTrue(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
            raise RuntimeError("catalog interrupted")

        with patch.object(worker, "discover", side_effect=released_then_failed), \
                self.assertRaisesRegex(RuntimeError, "^catalog interrupted$"):  # The start's own failure.
            self.start("maker")
        return "\n".join(line for line in self.printed if line.startswith("Warning")), seen["before"]

    def test_a_failed_start_counts_a_release_by_an_earlier_confirmation_only_on_boat_proof(self):
        # A stop released the run while it started, by a confirmation in the shape an earlier version recorded (no
        # evidence: also what a pending record becomes when only its status is flipped). The rollback must verify
        # that operation by its ID, as a stop does, before it treats the run as released and removes the instance.
        earlier = {"status": "confirmed", "operation": "bdop_1"}
        for case, (status, answer) in self.NO_PROOF.items():
            with self.subTest(boat=case):
                shutil.rmtree(self.boat / "ops", ignore_errors=True)
                if status is not None:
                    self.boat_operation("bdop_1", status, **answer)
                warned, before = self.start_released_meanwhile(earlier)
                self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]])  # No new deletion.
                self.assertEqual(self.evidence(), before)  # The record is left exactly as it was.
                self.assertIn("boat-bx_run", self.settings()["providerInstances"])  # So is the instance.
                self.assertRegex(warned, r"bx_run.*not rolled back.*bdop_1")
                self.assertIn("boat-worker stop bx_run", warned)
        with self.subTest(boat="completed"):
            shutil.rmtree(self.boat / "ops", ignore_errors=True)
            self.boat_operation("bdop_1", "completed")
            warned, _ = self.start_released_meanwhile(earlier)
            self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]])
            self.assertNotIn("boat-bx_run", self.settings()["providerInstances"])
            record = boat_run.load("bx_run")
            self.assertEqual((record["state"], record["deletion"]["status"], record["deletion"]["operation"],
                              record["deletion"]["evidence"]), ("deleted", "confirmed", "bdop_1", "operation"))
            self.assertEqual(warned, "")
        # A confirmation this server recorded with its evidence is proof already: no query, normal cleanup.
        for evidence, operation in (("operation", "bdop_1"), ("absent", None)):
            with self.subTest(fast_path=evidence):
                shutil.rmtree(self.boat / "ops", ignore_errors=True)
                warned, before = self.start_released_meanwhile(
                    {"status": "confirmed", "operation": operation, "previous": [], "evidence": evidence})
                self.assertEqual(self.boat_deletion_calls(), [])
                self.assertEqual(self.evidence(), before)
                self.assertNotIn("boat-bx_run", self.settings()["providerInstances"])
                self.assertEqual(warned, "")

    def listed_and_checked(self):
        """`boat-worker list` as printed, and the exit status of the e2e release check run on that very output."""
        listing = io.StringIO()
        with contextlib.redirect_stdout(listing):
            worker.list_runs()
        path = self.home / "list"
        path.write_text(listing.getvalue())
        check = subprocess.run([sys.executable, str(ROOT / "tests/native_e2e/checks.py"), "released", str(path), "0",
                                "bx_run"], capture_output=True, text=True)
        (row,) = listing.getvalue().splitlines()
        return row.split("\t"), check.returncode

    def test_list_cannot_certify_a_record_rejected_by_stop(self):
        self.historical("released")
        self.boat_operation("bdop_1", "completed")
        with patch("builtins.print"):
            worker.stop("bx_run")
        released = boat_run.load("bx_run")
        self.assertEqual(self.listed_and_checked()[1], 0)
        for name, changes in self.corruptions(released):
            with self.subTest(corruption=name):
                if changes.get("vm") != "bx_run":
                    continue  # A mismatched VM is rejected by load(), before listing.
                boat_run.save(changes)
                self.assertIsNotNone(boat_run.record_problem(changes))
                output = io.StringIO()
                with contextlib.redirect_stdout(output):
                    worker.list_runs()
                self.assertEqual(output.getvalue().split()[:2], ["bx_run", "invalid-record"])
        damaged = dict(released["deletion"])
        del damaged["evidence"]
        boat_run.save(dict(released, deletion=damaged))
        self.assertEqual(self.listed_and_checked()[1], 1)

    def test_the_list_and_the_release_check_tell_an_unverified_earlier_confirmation_from_a_proven_deletion(self):
        for name in ("confirmed", "released"):
            with self.subTest(saved=name):
                (self.boat / "calls").unlink(missing_ok=True)
                shutil.rmtree(self.boat / "ops", ignore_errors=True)
                self.historical(name)
                columns, status = self.listed_and_checked()
                self.assertEqual(columns[-1], "deletion-unverified:bdop_1")  # Not `deleted:bdop_1`.
                self.assertEqual(status, 1)
                self.assertEqual(self.boat_deletion_calls(), [])  # Listing asks Boat nothing.
                # A stop with Boat still reporting the operation pending changes nothing, so neither does the list.
                self.boat_operation("bdop_1", "pending")
                with patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "bdop_1"):
                    worker.stop("bx_run")
                self.assertEqual(self.listed_and_checked(), (columns, 1))
                # Once Boat reports it completed, the stop records the evidence and the row is a proven deletion.
                self.boat_operation("bdop_1", "completed")
                with patch("builtins.print"):
                    worker.stop("bx_run")
                columns, status = self.listed_and_checked()
                self.assertEqual(columns[1:2] + columns[-2:], ["deleted", "retired", "deleted:bdop_1"])
                self.assertEqual(status, 0)
                self.assertEqual(self.boat_deletion_calls(), [["deletion", "status", "bdop_1"]] * 2)
        # Confirmations this server recorded with their evidence keep their rows.
        at = boat_run.now()
        record = boat_run.load("bx_run")
        boat_run.save(dict(record, deletion={"status": "confirmed", "operation": None, "at": at, "previous": [],
                                             "evidence": "absent"}))
        self.assertEqual(self.listed_and_checked()[0][-1], "deleted:vm-absent")

    @staticmethod
    def corruptions(record):
        """Plausible corruptions of a genuine record: a field dropped or of the wrong type, an unknown field, or
        parts that contradict each other or its state. Yields (name, corrupted record)."""
        def variant(change):
            copy = json.loads(json.dumps(record))
            change(copy)
            return copy

        def drop(*path):
            def change(copy):
                for key in path[:-1]:
                    copy = copy[key]
                del copy[path[-1]]
            return change

        def put(*path_value):
            *path, value = path_value

            def change(copy):
                for key in path[:-1]:
                    copy = copy[key]
                copy[path[-1]] = value
            return change

        wrong = {"version": "1", "vm": None, "instance": "boat-bx_other", "provider": "pi", "model": 5, "effort": None,
                 "role": 5, "label": None, "workspace": 7, "t3_port": "3773", "remote_port": True,
                 "secrets_dir": None, "state": "paused", "created": 0, "ended": 5,
                 "vm_lifetime": {"extend_by": "1h"}, "archive_after": "soon"}
        for key in record:
            if key not in ("retirement", "deletion"):
                if key != "ended":  # A time no release step reads, and absent from some test records.
                    yield f"no {key}", variant(drop(key))
                yield f"{key} of a wrong type", variant(put(key, wrong[key]))
        yield "an unknown field", variant(put("extra", 1))
        if "vm_lifetime" in record:  # Settings a start refuses: each renewal would leave the VM no more time.
            limit = record["vm_lifetime"]["extend_by"]
            yield "a renewal threshold of extend_by", variant(put("vm_lifetime", "renew_before_expiry", limit))
            yield "a renewal threshold over extend_by", variant(put("vm_lifetime", "renew_before_expiry", limit + 1))
        if "version" in record:
            yield "version 2", variant(put("version", 2))
        state = record["state"]
        if state in ("starting", "active"):
            at = boat_run.now()
            yield "a retirement while running", variant(put("retirement", {"status": "done", "at": at, "problems": []}))
            yield "a deletion while running", variant(put("deletion", {"status": "requested", "operation": None,
                                                                       "at": at, "previous": []}))
            yield "ended while running", variant(put("ended", at))
        retirement, deletion = record.get("retirement"), record.get("deletion")
        if retirement is not None:
            for key in retirement:
                yield f"retirement without {key}", variant(drop("retirement", key))
            yield "a retirement that is text", variant(put("retirement", "done"))
            yield "a retirement status that is not written", variant(put("retirement", "status", "maybe"))
            yield "retirement problems that are text", variant(put("retirement", "problems", "relay"))
            yield "retirement problems that are not text", variant(put("retirement", "problems", [5]))
            yield "a retirement time that is not text", variant(put("retirement", "at", 5))
            yield "a retirement with an unknown field", variant(put("retirement", "extra", 1))
            flipped = "failed" if retirement["status"] == "done" else "done"
            yield "a retirement status contradicting its problems", variant(put("retirement", "status", flipped))
            if state == "deleted":
                yield "released without its retirement", variant(drop("retirement"))
                yield "released with a failed retirement", variant(put("retirement", {
                    "status": "failed", "at": retirement["at"], "problems": ["relay"]}))
        if deletion is not None:
            yield "a deletion without status and operation", variant(
                lambda copy: (copy["deletion"].pop("status"), copy["deletion"].pop("operation")))
            for key in ("status", "operation", "at"):
                yield f"deletion without {key}", variant(drop("deletion", key))
            if deletion.get("evidence") == "absent":
                yield "confirmed absent without evidence", variant(drop("deletion", "evidence"))
            yield "a deletion that is text", variant(put("deletion", "confirmed"))
            for value in (None, 5, "", "x" * 41, "pending\nforged"):
                yield f"deletion status {value!r}", variant(put("deletion", "status", value))
            for value in (5, "", "bdop_1; rm", ["bdop_1"]):
                yield f"deletion operation {value!r}", variant(put("deletion", "operation", value))
            yield "deletion previous that is text", variant(put("deletion", "previous", "bdop_1"))
            yield "deletion previous that are not IDs", variant(put("deletion", "previous", [5]))
            yield "a deletion time that is not text", variant(put("deletion", "at", None))
            yield "a deletion error that is not text", variant(put("deletion", "error", 5))
            yield "a deletion with an unknown field", variant(put("deletion", "extra", 1))
            yield "deletion evidence that is not written", variant(put("deletion", "evidence", "maybe"))
            if deletion["status"] != "confirmed":
                yield "confirmation evidence of an unconfirmed deletion", variant(put("deletion", "evidence", "operation"))
                # Only the step that confirms a deletion writes `confirmed`, always with its evidence and never with
                # an error: a status flipped to it, with no evidence or a null one, confirms nothing.
                yield "a status flipped to confirmed", variant(put("deletion", "status", "confirmed"))
                yield "a status flipped to confirmed with null evidence", variant(
                    lambda copy: copy["deletion"].update(status="confirmed", evidence=None))
                if state == "ended":
                    yield "released by a status flipped to confirmed", variant(
                        lambda copy: (copy.update(state="deleted"), copy["deletion"].update(status="confirmed")))
            else:
                yield "a confirmation with null evidence", variant(put("deletion", "evidence", None))
                yield "a confirmation with an error", variant(put("deletion", "error", "Deletion of bx_run is pending"))
            if deletion["operation"] is None:
                yield "a pending deletion without its ID", variant(put("deletion", "status", "pending"))
                if deletion["status"] == "confirmed":
                    yield "confirmed by an operation without its ID", variant(put("deletion", "evidence", "operation"))
            elif deletion["status"] == "confirmed":
                yield "confirmed absent with an operation ID", variant(put("deletion", "evidence", "absent"))
            if state == "deleted":
                yield "released without its deletion", variant(drop("deletion"))
                pending = {"status": "pending", "operation": deletion["operation"] or "bdop_9",
                           "at": deletion["at"], "previous": []}
                yield "released with a pending deletion", variant(put("deletion", pending))

    def test_a_corrupted_record_is_refused_before_any_retirement_or_deletion_and_its_bytes_are_kept(self):
        records = {self.shape(record): record for record in self.genuine_records()}
        self.assertTrue(any("vm_lifetime" in record for record in records.values()))  # Its corruptions are covered.
        path = boat_run.run_dir("bx_run") / "run.json"
        for record in records.values():
            for name, corrupted in self.corruptions(record):
                with self.subTest(shape=self.shape(record), corruption=name):
                    boat_run.save(record)
                    original = path.read_bytes()
                    path.write_text(json.dumps(corrupted, indent=2, sort_keys=True) + "\n")
                    before = self.evidence()
                    with self.assertRaises(boat_run.BadRecord):
                        boat_run.saved("bx_run")
                    deleting, calls = self.deletions(("completed", "bdop_9"))
                    with deleting, patch.object(worker, "vm_absent", return_value=True) as absent, \
                            patch.object(worker.boat_relay, "stop") as relay_stop, \
                            patch.object(worker, "stop_providers") as providers_stop, \
                            patch.object(worker.boat_run, "set_instance") as set_instance, \
                            patch.object(worker.boat_run, "remove_instance") as remove_instance, \
                            patch("builtins.print"), patch("sys.stderr"):
                        with self.assertRaises(boat_run.RunError):
                            worker.stop("bx_run")
                        worker.roll_back(dict(record))
                    self.assertEqual(self.evidence(), before)
                    self.assertEqual(calls, [])
                    for spy in (absent, relay_stop, providers_stop, set_instance, remove_instance):
                        spy.assert_not_called()
                    path.write_bytes(original)
                    self.assertEqual(boat_run.saved("bx_run"), record)
                    operation = (record.get("deletion") or {}).get("operation") or "bdop_9"
                    deleting, calls = self.deletions(("completed", operation))
                    with deleting, patch.object(worker, "vm_absent", return_value=True), \
                            patch.object(worker.boat_relay, "stop"), patch("builtins.print"):
                        worker.stop("bx_run")
                    self.assertEqual(boat_run.load("bx_run")["state"], "deleted")
                    self.assertLessEqual(len(calls), 1)

    def test_a_release_killed_during_its_request_frees_the_lock_and_its_unknown_request_is_never_repeated(self):
        # A real `boat-worker stop` is killed (with its `boat delete`) while the request is in flight: only
        # "requested", without an operation ID, was saved. The lock went with the process, so the next stop runs at
        # once; with no ID and Boat still showing the VM, the outcome is unknown and nothing is requested again.
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        (self.boat / "delete-hold").touch()
        process = subprocess.Popen([ROOT / "bin/boat-worker", "stop", "bx_run"], env=os.environ,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
        try:
            deadline = time.monotonic() + 60
            while not (self.boat / "delete-entered").exists():
                self.assertLess(time.monotonic(), deadline, "the stop never requested the deletion")
                self.assertIsNone(process.poll())
                time.sleep(0.05)
            self.assertEqual(boat_run.load("bx_run")["deletion"]["status"], "requested")
        finally:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(30)
        (self.boat / "delete-hold").unlink()
        began = time.monotonic()
        with patch("builtins.print"), self.assertRaisesRegex(RuntimeError, "bx_run.*outcome is unknown"):
            worker.stop("bx_run")
        self.assertLess(time.monotonic() - began, 15)  # It never waited for the killed holder.
        self.assertEqual(len(self.boat_calls("delete")), 1)
        self.assertIsNone(boat_run.load("bx_run")["deletion"]["operation"])
        (self.boat / "bx_run").mkdir(parents=True, exist_ok=True)
        (self.boat / "bx_run" / "gone").touch()  # Boat now reports the VM gone (deleted, or ended by its TTL).
        with patch("builtins.print"):
            worker.stop("bx_run")
        self.assertEqual(len(self.boat_calls("delete")), 1)
        self.assertEqual(boat_run.load("bx_run")["state"], "deleted")

    def test_a_release_that_cannot_get_the_release_lock_in_time_changes_nothing_and_names_the_holder(self):
        self.apply("codex")
        self.driver = "codex"
        self.start("maker")
        before = boat_run.load("bx_run")
        deleting, calls = self.deletions()
        printing, printed = self.printing()
        with boat_run.release_lock("bx_run", "release of run bx_run by a stuck test", timeout=1), deleting, \
                printing, patch.object(worker, "RELEASE_WAIT", 0.3), patch.object(worker.boat_relay, "stop"):
            began = time.monotonic()
            with self.assertRaisesRegex(boat_run.RunError, r"release of run bx_run did not happen: PID \d+ "
                                        r"\(release of run bx_run by a stuck test\).*nothing was changed"):
                worker.stop("bx_run")
            self.assertLess(time.monotonic() - began, 5)
            # A rollback that cannot get the lock leaves the run to `boat-worker stop` and requests nothing.
            worker.roll_back(dict(before))
        self.assertEqual(calls, [])
        self.assertEqual(boat_run.load("bx_run"), before)
        self.assertTrue(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])
        self.assertTrue(any("was not rolled back" in line and "boat-worker stop bx_run" in line
                            for line in printed), printed)

    def test_ending_a_run_stops_its_provider_processes_before_the_vm_goes(self):
        self.apply("codex")
        record = boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "high", "a worker", self.stub)
        record["state"] = "active"
        boat_run.save(record)
        stubborn = subprocess.Popen(["sh", "-c", "trap '' TERM; sleep 60"])
        polite = subprocess.Popen(["sleep", "60"])
        bystanders = [subprocess.Popen(["sleep", "60"]) for _ in range(2)]
        for process in (stubborn, *bystanders):
            self.addCleanup(process.kill)
        for process in (stubborn, polite):
            boat_run.track("bx_run", process.pid)
        procs = boat_run.run_dir("bx_run") / "procs"
        # Records that must never lead to a signal: a bare PID without its identity, and a PID that another
        # process now holds (same PID, another start time). Both name a live bystander.
        (procs / str(bystanders[0].pid)).touch()
        reused = boat_run.identity(bystanders[1].pid)
        (procs / str(bystanders[1].pid)).write_text(json.dumps(dict(reused, start=reused["start"] - 1)))
        (procs / "999999999").write_text(json.dumps({"pid": 999999999, "start": 1, "boot": boat_run.boot_id()}))
        self.assertEqual(sorted(p["pid"] for p in boat_run.providers("bx_run")), sorted([stubborn.pid, polite.pid]))
        with patch.object(worker.boat_relay, "stop"), patch.object(worker, "PROVIDER_GRACE", 1), \
                patch("sys.stderr"):
            worker.end_run(record)
        self.assertEqual(polite.wait(timeout=5), -15)
        self.assertEqual(stubborn.wait(timeout=5), -9)
        for bystander in bystanders:
            self.assertIsNone(bystander.poll())
        self.assertEqual(boat_run.providers("bx_run"), [])
        self.assertFalse((procs / str(bystanders[1].pid)).exists())  # A reused PID's record is dropped.
        self.assertFalse((procs / "999999999").exists())
        self.assertEqual(boat_run.unverified_providers("bx_run"), [bystanders[0].pid])
        self.assertFalse(self.settings()["providerInstances"]["boat-bx_run"]["enabled"])

    def test_a_run_is_not_retired_while_a_provider_process_may_still_run(self):
        self.apply("codex")
        record = boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "high", "a worker", self.stub)
        record["state"] = "active"
        boat_run.save(record)
        survivor = subprocess.Popen(["sleep", "60"])
        self.addCleanup(survivor.kill)
        boat_run.track("bx_run", survivor.pid)
        # The signals do not reach it (as for a process this user may no longer signal): it keeps running.
        with patch.object(worker.boat_relay, "stop"), patch.object(worker, "PROVIDER_GRACE", 0.2), \
                patch.object(worker.boat_run, "signal_process", return_value=False), patch("sys.stderr"):
            problems = worker.end_run(record)
        self.assertIsNone(survivor.poll())
        self.assertTrue(any(str(survivor.pid) in p and "still running" in p for p in problems), problems)
        self.assertEqual(boat_run.load("bx_run")["retirement"]["status"], "failed")
        survivor.kill()
        survivor.wait()
        # A record without its process identity whose PID is in use cannot be verified as stopped either.
        bystander = subprocess.Popen(["sleep", "60"])
        self.addCleanup(bystander.kill)
        (boat_run.run_dir("bx_run") / "procs" / str(bystander.pid)).touch()
        with patch.object(worker.boat_relay, "stop"), patch.object(worker, "PROVIDER_GRACE", 0.2), \
                patch("sys.stderr"):
            problems = worker.end_run(record)
        self.assertIsNone(bystander.poll())  # Never signalled.
        self.assertTrue(any(str(bystander.pid) in p and "cannot be verified" in p for p in problems), problems)
        self.assertEqual(boat_run.load("bx_run")["retirement"]["status"], "failed")
        (boat_run.run_dir("bx_run") / "procs" / str(bystander.pid)).unlink()
        with patch.object(worker.boat_relay, "stop"), patch("sys.stderr"):
            self.assertEqual(worker.end_run(record), [])
        self.assertEqual(boat_run.load("bx_run")["retirement"]["status"], "done")

    def test_a_run_is_not_retired_while_its_relay_still_runs(self):
        self.apply("codex")
        record = boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "high", "a worker", self.stub)
        record["state"] = "active"
        boat_run.save(record)
        folder = boat_run.run_dir("bx_run")
        stubborn = subprocess.Popen(["sh", "-c", "trap '' TERM; sleep 60"])
        self.addCleanup(stubborn.kill)
        time.sleep(0.2)
        (folder / "relay.pid").write_text(json.dumps(boat_run.identity(stubborn.pid)))
        with self.assertRaisesRegex(boat_run.RunError, "relay of run bx_run is still running"):
            boat_relay.stop("bx_run", wait=1)
        self.assertTrue((folder / "relay.pid").exists())  # Kept, so a retry can stop exactly that process.
        stubborn.kill()
        stubborn.wait()
        # A relay that answers for the run without a process record is not stopped either.
        (folder / "relay.pid").unlink()
        relay = self.relay("bx_run")
        with self.assertRaisesRegex(boat_run.RunError, "still running"):
            boat_relay.stop("bx_run", wait=1)
        with patch.object(worker, "stop_providers"), patch.object(worker.boat_relay, "stop",
                                                                  side_effect=boat_run.RunError("relay up")):
            self.assertEqual(worker.end_run(dict(record)), ["relay up"])
        relay.stopping.set()
        boat_relay.stop("bx_run", wait=5)  # Once it has stopped, stop verifies that and succeeds.

    def test_signals_go_only_to_the_recorded_incarnation_through_a_pidfd(self):
        process = subprocess.Popen(["sleep", "60"])
        self.addCleanup(process.kill)
        me = boat_run.identity(process.pid)
        for record in (process.pid, {"pid": process.pid}, dict(me, start=me["start"] + 1),
                       dict(me, boot="another-boot"), {"pid": True, "start": 0, "boot": me["boot"]}):
            with self.subTest(record=record):
                self.assertFalse(boat_run.signal_process(record, signal.SIGTERM))
        self.assertIsNone(process.poll())
        with patch.object(boat_run.os, "kill", side_effect=AssertionError("os.kill must not be used")):
            self.assertTrue(boat_run.signal_process(me, signal.SIGTERM))
        self.assertEqual(process.wait(timeout=5), -15)
        self.assertFalse(boat_run.signal_process(me, signal.SIGTERM))  # It has exited.

    def test_stopping_a_relay_signals_only_its_recorded_incarnation(self):
        self.apply("codex")
        record = boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "high", "a worker", self.stub)
        boat_run.save(record)
        folder = boat_run.run_dir("bx_run")
        bystander = subprocess.Popen(["sleep", "60"])
        self.addCleanup(bystander.kill)
        for content in (f"{bystander.pid}\n", json.dumps(dict(boat_run.identity(bystander.pid), start=1))):
            with self.subTest(content=content):
                (folder / "relay.pid").write_text(content)
                boat_relay.stop("bx_run")
                self.assertIsNone(bystander.poll())
        # A real relay records its own incarnation, and stop ends exactly that process.
        record["state"] = "active"
        boat_run.save(record)
        boat_relay.ensure("bx_run")
        identity = json.loads((folder / "relay.pid").read_text())
        self.assertTrue(boat_run.same_process(identity))
        boat_relay.stop("bx_run")
        self.assertFalse(boat_run.same_process(identity))
        self.assertIsNone(boat_relay.call("bx_run", {"op": "ping"}, timeout=1))
        self.assertFalse((folder / "relay.pid").exists())
        self.assertIsNone(bystander.poll())

    def test_an_instance_boat_worker_did_not_create_is_never_replaced(self):
        self.apply("codex")
        settings = self.settings()
        settings["providerInstances"]["boat-bx_run"] = {"driver": "codex", "enabled": True}
        boat_profile.settings_path(self.home).write_text(json.dumps(settings))
        record = boat_run.new_record("bx_run", "codex", "gpt-6.2-astra", "high", "a worker", self.stub)
        for action in (lambda: boat_run.set_instance(record, True), lambda: boat_run.remove_instance(record)):
            with self.assertRaisesRegex(boat_run.RunError, "not created by boat-worker"):
                action()
        self.assertEqual(self.settings()["providerInstances"]["boat-bx_run"], {"driver": "codex", "enabled": True})
        lead = dict(record, instance="codex")
        with self.assertRaisesRegex(boat_run.RunError, "lead instance"):
            boat_run.set_instance(lead, True)

    def test_a_stub_origin_with_credentials_is_refused_before_any_vm_and_never_shown(self):
        self.apply("codex")
        secret = "ghp_" + "S3cr3t" * 6
        for origin in (f"https://user:{secret}@github.com/o/r.git", f"https://github.com/o/r.git?access_token={secret}"):
            with self.subTest(origin=origin), patch.object(worker, "create_vm") as provision, \
                    patch("builtins.print") as printed:
                subprocess.run(["git", "config", "remote.origin.url", origin], cwd=self.stub, check=True)
                with self.assertRaises((ValueError, RuntimeError)) as caught:
                    worker.start_native(provider="codex", model="gpt-6.2-astra", effort="high")
                provision.assert_not_called()
                self.assertNotIn("S3cr3t", str(caught.exception) + repr(printed.call_args_list))
        # An accepted form reaches the VM only as its canonical, credential-free URL.
        subprocess.run(["git", "config", "remote.origin.url", "git@github.com:o/r.git"], cwd=self.stub, check=True)
        self.driver = "codex"
        script, _, _ = self.start(provider="codex", model="gpt-6.2-astra", effort="high")
        self.assertIn("git config remote.origin.url https://github.com/o/r.git", script)
        self.assertNotIn("git@github.com", script)
        with self.assertRaises(boat_run.RunError):
            worker.native_bootstrap("codex", "guide", "/w", "/s", f"https://u:{secret}@github.com/o/r.git")

    def test_the_native_vm_script_prepares_the_folders_t3_names_and_the_instructions(self):
        vm_home = self.home / "vm"
        vm_home.mkdir()
        fixed_home = self.home / "fresh-data"  # A new VM has neither /data nor /data/.t3.
        self.addCleanup(subprocess.run, ["sudo", "-n", "chown", "-R", f"{os.getuid()}:{os.getgid()}",
                                         str(fixed_home)], check=False)
        tools = self.boat / "vmtools"
        for name, body in (("codex", "echo 'Logged in using ChatGPT'"),
                           ("claude", 'case "$1" in --version) echo 2.1.330 ;; *) echo \'{"loggedIn":true,'
                                      '"apiProvider":"firstParty","authMethod":"oauth_token"}\' ;; esac')):
            (tools / name).write_text(f"#!/bin/sh\n{body}\n")
            (tools / name).chmod(0o755)
        workspace, secrets = vm_home / "data/projects/o/r", vm_home / "data/.t3/userdata/secrets/files"
        for provider, file in (("codex", ".codex/AGENTS.md"), ("claudeAgent", ".claude/CLAUDE.md")):
            with self.subTest(provider=provider):
                with patch.object(worker.boat_run, "home", return_value=fixed_home):
                    script = worker.native_bootstrap(provider, "THE GUIDE", str(workspace), str(secrets),
                                                 "https://github.com/o/r.git")
                subprocess.run(["sh", "-c", script], check=True, capture_output=True,
                               env={"HOME": str(vm_home), "PATH": f"{tools}:{os.environ['PATH']}"})
                self.assertIn("THE GUIDE", (vm_home / file).read_text())
                self.assertEqual(secrets.stat().st_mode & 0o777, 0o700)
                self.assertEqual((fixed_home / ".t3/scratch").stat().st_mode & 0o777, 0o700)
                origin = subprocess.run(["git", "-C", str(workspace), "config", "remote.origin.url"],
                                        capture_output=True, text=True).stdout.strip()
                self.assertEqual(origin, "https://github.com/o/r.git")
        with self.assertRaisesRegex(ValueError, "NUL byte"):
            worker.native_bootstrap("codex", "a\0b", "/w", "/s", "https://github.com/o/r.git")

    def test_native_bootstrap_prepares_only_the_fixed_scratch_root_under_a_nonwritable_parent(self):
        if subprocess.run(["sudo", "-n", "true"], stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL).returncode:
            self.skipTest("passwordless sudo is unavailable")
        vm_home = self.home / "bootstrap-vm"
        vm_home.mkdir()
        fixed_home = self.home / "root-layout/data"
        scratch = fixed_home / ".t3/scratch"
        uid, gid = os.getuid(), os.getgid()
        subprocess.run(["sudo", "-n", "install", "-d", "-m", "755", "-o", "root", "-g", "root",
                        str(fixed_home / ".t3")], check=True)
        self.addCleanup(subprocess.run, ["sudo", "-n", "chown", "-R", f"{uid}:{gid}",
                                         str(self.home / "root-layout")], check=False)
        before = [(path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777)
                  for path in (fixed_home, fixed_home / ".t3")]
        tools = self.boat / "vmtools"
        (tools / "codex").write_text("#!/bin/sh\necho 'Logged in using ChatGPT'\n")
        (tools / "codex").chmod(0o755)
        workspace, secrets = vm_home / "project", vm_home / "secrets"
        with patch.object(worker.boat_run, "home", return_value=fixed_home):
            script = worker.native_bootstrap("codex", "THE GUIDE", str(workspace), str(secrets),
                                             "https://github.com/o/r.git")
        subprocess.run(["sh", "-c", script], check=True, capture_output=True,
                       env={"HOME": str(vm_home), "PATH": f"{tools}:{os.environ['PATH']}"})
        self.assertEqual([(path.stat().st_uid, path.stat().st_gid, path.stat().st_mode & 0o777)
                          for path in (fixed_home, fixed_home / ".t3")], before)
        self.assertEqual((scratch.stat().st_uid, scratch.stat().st_gid, scratch.stat().st_mode & 0o777),
                         (uid, gid, 0o700))
        child = scratch / "2026-11-30-bootstrapped-1234abcd"
        with patch.dict(os.environ, {"HOME": str(fixed_home)}):
            command = boat_run.scratch_prepare_command(str(child))
        subprocess.run(["sh", "-c", command], check=True)
        self.assertEqual((child.stat().st_uid, child.stat().st_gid, child.stat().st_mode & 0o777),
                         (uid, gid, 0o700))


class TranslationTests(unittest.TestCase):
    record = {"t3_port": 3773, "remote_port": 47123}

    def test_only_t3_mcp_urls_change_and_t3s_token_is_swapped_for_an_opaque_credential(self):
        tokens = {}
        frame = {"a": "http://127.0.0.1:3773/mcp", "b": ["http://localhost:3773/mcp", "http://127.0.0.1:3773/api"],
                 "c": {"url": "http://127.0.0.1:3773/mcp", "headers": {"Authorization": "Bearer abc"}},
                 "d": {"url": "http://127.0.0.1:9999/mcp", "headers": {"Authorization": "Bearer other"}},
                 "e": "see http://127.0.0.1:3773/mcp in text", "f": "env T3_TOKEN=abc"}
        line = json.dumps(frame).encode() + b"\n"
        rewritten = json.loads(boat_run.rewrite_line(line, self.record, tokens))
        relay = "http://127.0.0.1:47123/mcp"
        self.assertEqual(list(tokens), ["abc"])
        opaque = tokens["abc"]
        self.assertRegex(opaque, boat_run.OPAQUE.pattern)
        self.assertEqual(rewritten["a"], relay)
        self.assertEqual(rewritten["b"], [relay, "http://127.0.0.1:3773/api"])
        self.assertEqual(rewritten["c"], {"url": relay, "headers": {"Authorization": "Bearer " + opaque}})
        self.assertEqual(rewritten["d"], frame["d"])
        self.assertEqual(rewritten["e"], frame["e"])
        self.assertEqual(rewritten["f"], "env T3_TOKEN=" + opaque)  # A known T3 token never passes, anywhere.
        # The same T3 token keeps its credential in later frames and arguments; a malformed header is dropped.
        again = {"servers": {"t3": {"url": "http://[::1]:3773/mcp", "http_headers": {"authorization": "Bearer abc",
                                                                                   "X-Other": "kept"}}}}
        self.assertEqual(json.loads(boat_run.rewrite_line(json.dumps(again).encode(), self.record, tokens)),
                         {"servers": {"t3": {"url": relay, "http_headers": {"authorization": "Bearer " + opaque,
                                                                            "X-Other": "kept"}}}})
        self.assertEqual(boat_run.rewrite_line(b"plain abc\n", self.record, tokens), f"plain {opaque}\n".encode())
        self.assertEqual(boat_run.rewrite_arg("--token=abc", self.record, tokens), "--token=" + opaque)
        odd = {"url": "http://127.0.0.1:3773/mcp", "headers": {"Authorization": "Token abc def", "Accept": "x"}}
        self.assertEqual(json.loads(boat_run.rewrite_line(json.dumps(odd).encode(), self.record, {}))["headers"],
                         {"Accept": "x"})
        # Only a string that is T3's URL changes: object and list `url` fields stay exactly as they are.
        shaped = {"url": {"href": "http://127.0.0.1:3773/mcp"}, "servers": [{"url": ["http://127.0.0.1:3773/mcp"]},
                                                                          {"url": None}, {"url": 3773}]}
        rewritten = json.loads(boat_run.rewrite_line(json.dumps(shaped).encode(), self.record, {}))
        self.assertEqual(rewritten["url"], {"href": relay})
        self.assertEqual(rewritten["servers"], [{"url": [relay]}, {"url": None}, {"url": 3773}])
        nested = {"url": {"url": "http://127.0.0.1:3773/mcp", "headers": {"Authorization": "Bearer nested"}}}
        found = {}
        self.assertEqual(json.loads(boat_run.rewrite_line(json.dumps(nested).encode(), self.record, found))["url"],
                         {"url": relay, "headers": {"Authorization": "Bearer " + found["nested"]}})
        self.assertEqual(list(found), ["nested"])
        for unchanged in (b"not json /mcp\n", b'{"x":1}\n', b'{"x":"http://127.0.0.1:3774/mcp"}\n'):
            self.assertIs(boat_run.rewrite_line(unchanged, self.record, tokens), unchanged)
        argument = json.dumps({"mcpServers": {"t3-code": frame["c"]}})
        self.assertIn(relay, boat_run.rewrite_arg(argument, self.record, tokens))
        self.assertEqual(boat_run.rewrite_arg("--model", self.record, tokens), "--model")

    def test_a_known_t3_token_is_removed_from_keys_and_escaped_text_and_a_collision_fails_closed(self):
        url = "http://127.0.0.1:3773/mcp"
        tokens = {}
        frame = {"server": {"url": url, "headers": {"Authorization": "Bearer abc"}}, "abc": {"x-abc-y": "abc"}}
        out = boat_run.rewrite_line(json.dumps(frame).encode() + b"\n", self.record, tokens)
        opaque = tokens["abc"]
        self.assertNotIn(b"abc", out)
        self.assertEqual(json.loads(out)[opaque], {f"x-{opaque}-y": opaque})
        self.assertEqual(list(json.loads(out)), ["server", opaque])  # Order is kept.
        # Later frames: the known token as a key only, and JSON-escaped forms of the token or of T3's URL.
        for line in (b'{"abc":1}\n', b'{"\\u0061bc":1}\n', b'{"x":"\\u0061bc"}\n', b'["a\\u0062c"]\n'):
            with self.subTest(line=line):
                out = boat_run.rewrite_line(line, self.record, tokens)
                self.assertNotIn("abc", json.loads(out) if isinstance(json.loads(out), list) else
                                 json.dumps(json.loads(out)))
                self.assertIn(opaque, json.dumps(json.loads(out)))
        fresh = {}
        escaped = json.dumps({"url": url, "headers": {"Authorization": "Bearer xyz"}}).replace("/", "\\/").encode()
        out = boat_run.rewrite_line(escaped, self.record, fresh)
        self.assertEqual(json.loads(out)["url"], "http://127.0.0.1:47123/mcp")
        self.assertNotIn(b"xyz", out)
        # A key that would become another key once the token is replaced: the frame is refused, never merged.
        for collision in ({"abc": 1, opaque: 2}, {opaque: 1, "abc": 2}, {"k": {"abc": 1, opaque: 2}},
                          {"k": [{"x-abc": 1, f"x-{opaque}": 2}]}):
            with self.subTest(collision=collision), self.assertRaises(boat_run.RunError) as caught:
                boat_run.rewrite_line(json.dumps(collision).encode(), self.record, tokens)
            self.assertNotIn("abc", str(caught.exception))
        self.assertNotIn("abc", boat_run.rewrite_arg(json.dumps({"abc": {"url": url}}), self.record, tokens))
        with self.assertRaises(boat_run.RunError):
            boat_run.rewrite_arg(json.dumps({"abc": 1, opaque: 2}), self.record, tokens)

    # Harmless sentinels stand for T3 tokens: no real credential is used, and nothing is sent anywhere.
    SENTINEL = "SENTINEL-not-a-credential-0001"

    def known(self):
        return {self.SENTINEL: "t3b_" + "s" * 43}

    @staticmethod
    def escaped(text):
        return "".join(f"\\u{ord(c):04x}" for c in text)

    def holds(self, data):
        """Whether `data` (an outbound frame) holds the sentinel, as bytes or anywhere once decoded as JSON."""
        if self.SENTINEL.encode() in data:
            return True
        try:
            return self.SENTINEL in json.dumps(json.loads(data))
        except ValueError:
            return False

    def test_a_root_scalar_frame_or_argument_holding_a_known_token_is_rewritten_plain_or_escaped(self):
        opaque = self.known()[self.SENTINEL]
        for line in (json.dumps(self.SENTINEL).encode() + b"\n", f'"{self.escaped(self.SENTINEL)}"\n'.encode(),
                     f'"x {self.escaped(self.SENTINEL)} y"'.encode()):
            with self.subTest(line=line):
                out = boat_run.rewrite_line(line, self.record, self.known())
                self.assertFalse(self.holds(out), out)
                self.assertIn(opaque, json.loads(out))
                self.assertEqual(out.endswith(b"\n"), line.endswith(b"\n"))
        self.assertEqual(json.loads(boat_run.rewrite_line(b'"http://127.0.0.1:3773/mcp"', self.record, {})),
                         "http://127.0.0.1:47123/mcp")
        for arg in (json.dumps(self.SENTINEL), f'"{self.escaped(self.SENTINEL)}"'):
            with self.subTest(arg=arg):
                out = boat_run.rewrite_arg(arg, self.record, self.known())
                self.assertFalse(self.holds(out.encode()), out)
                self.assertEqual(json.loads(out), opaque)
        # Not JSON: the token is replaced and every other byte is kept, also bytes that are not UTF-8.
        raw = b"\xff\xfe " + self.SENTINEL.encode() + b" \x80\n"
        self.assertEqual(boat_run.rewrite_line(raw, self.record, self.known()), raw.replace(
            self.SENTINEL.encode(), opaque.encode()))

    def test_every_outbound_frame_and_argument_passes_a_final_check_even_if_rewriting_missed_a_token(self):
        # Structural: with the rewriting disabled, the final check alone must refuse every form that holds the
        # sentinel, and pass a clean frame byte for byte.
        holding = [json.dumps(self.SENTINEL).encode(), f'"{self.escaped(self.SENTINEL)}"'.encode(),
                   json.dumps({"a": {"b": [self.SENTINEL]}}).encode(), json.dumps({self.SENTINEL: 1}).encode(),
                   f'{{"k":"{self.escaped(self.SENTINEL)}"}}'.encode(), f'{{"{self.escaped(self.SENTINEL)}":1}}'.encode(),
                   b"not json " + self.SENTINEL.encode(), json.dumps(self.SENTINEL).encode("utf-16"),
                   b"null " + self.SENTINEL.encode()]
        with patch.object(boat_run, "rewrite_value", side_effect=lambda value, *a: (value, False)), \
                patch.object(boat_run, "scrub_bytes", side_effect=lambda data, *a: data), \
                patch.object(boat_run, "scrub_text", side_effect=lambda text, *a: text):
            for line in holding:
                with self.subTest(line=line), self.assertRaises(boat_run.RunError) as caught:
                    boat_run.rewrite_line(line, self.record, self.known())
                self.assertNotIn(self.SENTINEL, str(caught.exception))
            for arg in (json.dumps(self.SENTINEL), f'"{self.escaped(self.SENTINEL)}"', "--x=" + self.SENTINEL,
                        json.dumps({"k": [self.SENTINEL]})):
                with self.subTest(arg=arg), self.assertRaises(boat_run.RunError):
                    boat_run.rewrite_arg(arg, self.record, self.known())
            for clean in (b'{"x": 1,  "y":"\\u0041"}\n', b"plain\n", b'"text"', b"null\n"):
                with self.subTest(clean=clean):
                    self.assertIs(boat_run.rewrite_line(clean, self.record, self.known()), clean)

    def test_every_argument_passes_the_final_check_exactly_as_returned_t3s_own_mcp_url_included(self):
        # Structural: whatever path the rewriting takes, every argument's output passes the final check once, and
        # what was checked is exactly what is returned. T3's own MCP URL, in each spelling, has no shortcut.
        relay = "http://127.0.0.1:47123/mcp"
        args = [*sorted(boat_run.mcp_urls(3773)), "--model", "--x=" + self.SENTINEL,
                json.dumps("http://localhost:3773/mcp"), json.dumps({"url": "http://127.0.0.1:3773/mcp"})]
        real = boat_run.check_clean
        for credentials in ({}, self.known()):
            checked = []

            def counting(data, known, what):
                checked.append(data)
                return real(data, known, what)

            with self.subTest(credentials=bool(credentials)), \
                    patch.object(boat_run, "check_clean", side_effect=counting):
                out = [boat_run.rewrite_arg(arg, self.record, dict(credentials)) for arg in args]
                self.assertEqual(out[:3], [relay] * 3)
                self.assertEqual(json.loads(out[5]), relay)
                self.assertEqual(json.loads(out[6]), {"url": relay})
                self.assertEqual(checked, [arg.encode() for arg in out])
        # A final check that refuses stops every argument, T3's URL first of all.
        with patch.object(boat_run, "check_clean", side_effect=boat_run.RunError("refused by the final check")):
            for arg in args:
                with self.subTest(refused=arg), self.assertRaisesRegex(boat_run.RunError, "final check"):
                    boat_run.rewrite_arg(arg, self.record, self.known())

    def test_a_refused_frame_is_never_written_and_ends_the_stream(self):
        opaque = self.known()[self.SENTINEL]
        written, registered = [], []
        collision = json.dumps({self.SENTINEL: 1, opaque: 2}).encode() + b"\n"
        for frames, expected in (([collision, b'{"after":1}\n'], []),
                                 ([b'{"before":1}\n', collision, b'{"after":1}\n'], [b'{"before":1}\n'])):
            written.clear()
            with self.subTest(frames=frames), self.assertRaises(boat_run.RunError):
                boat_run.forward_frames(iter(frames), written.append, self.record, self.known(),
                                        lambda: registered.append(1))
            self.assertEqual(written, expected)  # Zero bytes of the refused frame or of anything after it.
        with patch.object(boat_run, "rewrite_value", side_effect=lambda value, *a: (value, False)):
            written.clear()
            with self.assertRaises(boat_run.RunError):
                boat_run.forward_frames(iter([json.dumps([self.SENTINEL]).encode()]), written.append, self.record,
                                        self.known(), lambda: None)
            self.assertEqual(written, [])

    def test_a_frame_is_sanitized_and_checked_before_its_preparation_side_effect(self):
        credentials = self.known()
        opaque = credentials[self.SENTINEL]
        scratch = "/tmp/.t3/scratch/2026-11-30-allowed-1234abcd"
        collision = json.dumps({"method": "thread/start", "params": {"cwd": scratch},
                                self.SENTINEL: 1, opaque: 2}).encode() + b"\n"
        prepared, written = [], []
        with self.assertRaises(boat_run.RunError):
            boat_run.forward_frames(iter([collision]), written.append, self.record, credentials,
                                    before_frame=prepared.append)
        self.assertEqual(prepared, [])
        self.assertEqual(written, [])

        allowed = json.dumps({"method": "thread/start", "params": {"cwd": scratch},
                              "token": self.SENTINEL}).encode() + b"\n"
        boat_run.forward_frames(iter([allowed]), written.append, self.record, credentials,
                                before_frame=prepared.append)
        self.assertEqual(prepared, written)
        self.assertEqual(json.loads(prepared[0])["params"]["cwd"], scratch)
        self.assertEqual(json.loads(prepared[0])["token"], opaque)

    def test_scratch_preparation_refuses_a_known_marker_before_launching_ssh(self):
        credentials = {"allowed": "opaque"}
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"HOME": folder}), \
                patch.object(boat_run, "scratch_prepare_command", return_value="mkdir allowed"), \
                patch.object(boat_run, "remote", side_effect=AssertionError("boat ssh was launched")) as remote:
            with self.assertRaisesRegex(boat_run.RunError, "could not prepare"):
                boat_run.prepare_scratch({"vm": "bx_one"},
                                         str(Path(folder) / ".t3/scratch/2026-11-30-one-1234abcd"), credentials)
        remote.assert_not_called()

    def test_scratch_creation_validates_every_ancestor_before_any_mutation(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"HOME": folder}):
            outside = Path(folder) / "outside"
            outside.mkdir()
            (Path(folder) / ".t3").symlink_to(outside, target_is_directory=True)
            target = Path(folder) / ".t3/scratch/2026-11-30-one-1234abcd"
            result = subprocess.run(["sh", "-c", boat_run.scratch_prepare_command(str(target))],
                                    capture_output=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(list(outside.iterdir()), [])

    def test_only_codex_workspace_requests_name_a_direct_managed_scratch_child(self):
        with tempfile.TemporaryDirectory() as folder, patch.dict(os.environ, {"HOME": folder}):
            root = Path(folder) / ".t3/scratch"
            scratch = root / "2026-11-29-thread-1234abcd"
            methods = ("thread/start", "thread/resume", "thread/fork", "turn/start")
            for method in methods:
                frame = json.dumps({"id": 1, "method": method, "params": {"cwd": str(scratch)}}).encode()
                with self.subTest(method=method):
                    self.assertEqual(boat_run.codex_scratch_cwd({"provider": "codex"}, frame), str(scratch))
            refused = [
                ({"provider": "claudeAgent"}, {"method": "thread/start", "params": {"cwd": str(scratch)}}),
                ({"provider": "codex"}, {"method": "config/read", "params": {"cwd": str(scratch)}}),
                ({"provider": "codex"}, {"method": "thread/start", "params": {"cwd": str(root)}}),
                ({"provider": "codex"}, {"method": "thread/start", "params": {"cwd": str(root / "a/b")}}),
                ({"provider": "codex"}, {"method": "thread/start", "params": {"cwd": str(root / "a/../b")}}),
                ({"provider": "codex"}, {"method": "thread/start", "params": {"cwd": None}}),
                ({"provider": "codex"}, {"method": "thread/start", "params": {"cwd": 7}}),
                ({"provider": "codex"}, {"method": [], "params": {"cwd": str(scratch)}}),
                ({"provider": "codex"}, {"method": {}, "params": {"cwd": str(scratch)}}),
            ]
            for record, frame in refused:
                with self.subTest(frame=frame):
                    self.assertIsNone(boat_run.codex_scratch_cwd(record, json.dumps(frame).encode()))
            for not_json in (b"not json", b"[]", b"null"):
                self.assertIsNone(boat_run.codex_scratch_cwd({"provider": "codex"}, not_json))

    def test_the_vm_command_keeps_arguments_and_passes_only_listed_safe_variables(self):
        record = {"provider": "claudeAgent"}
        command = boat_run.provider_command(record, ["-p", "a b; rm -rf /"], "/data/projects/o/r", {
            "T3CODE_THREAD_ID": "thread-1", "CLAUDE_CODE_ENTRYPOINT": "t3-code", "CLAUDE_CODE_OAUTH_TOKEN": "secret",
            "OPENAI_API_KEY": "secret"})
        self.assertIn("exec env T3CODE_THREAD_ID=thread-1 CLAUDE_CODE_ENTRYPOINT=t3-code claude -p 'a b; rm -rf /'",
                      command)
        self.assertNotIn("secret", command)
        unsafe = boat_run.provider_command(record, [], "/w", {"T3CODE_THREAD_ID": "x;y"})
        self.assertNotIn("T3CODE_THREAD_ID", unsafe)

    def test_the_vm_gets_only_a_canonical_credential_free_github_origin(self):
        for given in ("https://github.com/o/r.git", "https://github.com/o/r", "https://GitHub.com/o/r.git/",
                      "git@github.com:o/r.git", "git@GITHUB.COM:o/r"):
            with self.subTest(given=given):
                self.assertEqual(boat_run.canonical_origin(given), "https://github.com/o/r.git")
        self.assertEqual(boat_run.canonical_origin("https://github.com/Owner-1/Repo_2.x.git"),
                         "https://github.com/Owner-1/Repo_2.x.git")
        secret = "ghp_" + "S3cr3t" * 6
        for refused in (f"https://user:{secret}@github.com/o/r.git", f"https://{secret}@github.com/o/r.git",
                        f"https://x-access-token:{secret}@github.com/o/r", f"https://github.com/o/r.git?token={secret}",
                        f"https://github.com/o/r.git#{secret}", f"ssh://git:{secret}@github.com/o/r.git",
                        f"https://github.com@{secret}.example/o/r.git", f"http://github.com/o/{secret}",
                        "https://gitlab.com/o/r.git", "https://github.com/o/r/tree/main", "https://github.com/o/..",
                        f"https://github.com/o/r.git\n{secret}", "", None):
            with self.subTest(refused=refused), self.assertRaises(boat_run.RunError) as caught:
                boat_run.canonical_origin(refused)
            self.assertNotIn(secret, str(caught.exception))
            self.assertNotIn("S3cr3t", str(caught.exception))

    def test_a_secret_file_must_be_a_regular_file_t3_named_in_its_folder(self):
        with tempfile.TemporaryDirectory() as folder:
            record = {"secrets_dir": folder}
            good = Path(folder) / ("e" * 32)
            good.write_text("x")
            self.assertEqual(boat_run.secret_file(record, str(good)), str(good))
            self.assertIsNone(boat_run.secret_file(record, str(good) + ".partial"))
            self.assertIsNone(boat_run.secret_file(record, folder + "/x/../" + "e" * 32 + "/"))
            self.assertIsNone(boat_run.secret_file(record, None))


class DeliveryTests(unittest.TestCase):
    """The VM command that publishes one secret file (boat_run.deliver_command), run here with `sh`."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.folder = self.root / "secrets/files"
        self.path = self.folder / ("f" * 32)

    def deliver(self, stdin=subprocess.PIPE, env=None):
        return subprocess.Popen(["sh", "-c", boat_run.deliver_command(str(self.path))], stdin=stdin,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)

    def test_concurrent_copies_of_one_file_stage_privately_and_publish_it_whole(self):
        first, second = b"A" * 4096 + b"-first", b"B" * 1024 + b"-second"
        slow = self.deliver()
        slow.stdin.write(first[:2048])
        slow.stdin.flush()
        time.sleep(0.5)  # The slow copy is half written when the second copy of the same file runs from start to end.
        fast = self.deliver()
        fast.communicate(second, timeout=30)
        time.sleep(0.2)
        slow.stdin.write(first[2048:])
        slow.stdin.close()
        slow.wait(timeout=30)
        self.assertEqual((fast.returncode, slow.returncode), (0, 0))
        self.assertEqual(self.path.read_bytes(), first)  # The last copy to finish, whole; never a mixture.
        self.assertEqual([p.name for p in self.folder.iterdir()], [self.path.name])  # No staging file is left.
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_a_failed_copy_removes_only_its_own_staging_file(self):
        self.folder.mkdir(parents=True)
        self.path.write_bytes(b"published")
        strangers = {f".{self.path.name}.partial": b"another copy", f".{self.path.name}.AbCdEfGhIj": b"another"}
        for name, data in strangers.items():
            (self.folder / name).write_bytes(data)
        tools = self.root / "tools"
        tools.mkdir()
        (tools / "cat").write_text("#!/bin/sh\nprintf half\nexit 1\n")  # The copy breaks after part of the file.
        (tools / "cat").chmod(0o755)
        process = self.deliver(subprocess.DEVNULL, env=dict(os.environ, PATH=f"{tools}:{os.environ['PATH']}"))
        process.wait(timeout=30)
        self.assertNotEqual(process.returncode, 0)
        self.assertEqual(self.path.read_bytes(), b"published")  # The published file is never partly replaced.
        self.assertEqual({p.name: p.read_bytes() for p in self.folder.iterdir() if p != self.path}, strangers)


if __name__ == "__main__":
    unittest.main()
