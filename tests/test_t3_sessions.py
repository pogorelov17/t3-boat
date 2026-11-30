"""Detaching a retiring run's T3 provider sessions before its provider processes end (lib/t3_sessions.py).

Simulated: T3 is a double (FakeT3Sessions) that keeps the projection tables and the effect outbox T3 0.1.11 reads
and writes in an SQLite database of the same name and schema, answers the two operations of the RPC helper, and
completes, fails or holds each detach effect as the test sets it. The RPC helper itself (lib/t3_sessions.mjs) is
exercised against a WebSocket double of T3's RPC endpoint; the real T3 0.1.11 in tests/native_e2e/run.sh.
"""
import base64
import hashlib
import json
import os
import shutil
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, quote, urlparse

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import t3_sessions

SCHEMA = """
CREATE TABLE orchestration_v2_projection_provider_sessions (
  provider_session_id TEXT PRIMARY KEY, thread_id TEXT, provider TEXT NOT NULL, status TEXT NOT NULL, model TEXT,
  updated_at TEXT NOT NULL, payload_json TEXT NOT NULL, driver TEXT, provider_instance_id TEXT);
CREATE TABLE orchestration_v2_projection_provider_session_bindings (
  provider_session_id TEXT NOT NULL, thread_id TEXT NOT NULL, PRIMARY KEY (provider_session_id, thread_id));
CREATE TABLE orchestration_v2_effect_outbox (
  effect_id TEXT PRIMARY KEY, command_id TEXT NOT NULL, thread_id TEXT NOT NULL, effect_type TEXT NOT NULL,
  payload_json TEXT NOT NULL, status TEXT NOT NULL, attempt_count INTEGER NOT NULL DEFAULT 0,
  available_at TEXT NOT NULL, lease_owner TEXT, lease_expires_at TEXT, created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL, completed_at TEXT, last_error TEXT);
"""


class FakeT3Sessions:
    """T3's provider session projection and effect outbox, in T3's own database file and tables, with the two RPC
    operations of lib/t3_sessions.mjs. `outcome` decides what each detach effect becomes after `delay` seconds:
    succeeded, failed, or None (it stays pending, as when T3's effect worker is busy)."""

    def __init__(self, home, outcome="succeeded", delay=0.2):
        self.path = t3_sessions.database(home)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.outcome, self.delay = outcome, delay
        self.calls, self.dispatched = [], []
        self.lock = threading.Lock()
        self.reattach = False  # T3 binds a detached thread to its session again (a misbehaving server).
        self.projection_override = {}  # thread -> sessions the projection RPC reports instead of the tables.
        with self.db() as db:
            db.execute("PRAGMA journal_mode=WAL")  # As T3 opens it.
            db.executescript(SCHEMA)

    def db(self):
        return sqlite3.connect(self.path, timeout=5, isolation_level=None)

    def session(self, session, instance, status="ready", threads=()):
        with self.db() as db:
            db.execute("INSERT INTO orchestration_v2_projection_provider_sessions VALUES (?, ?, 'codex', ?, NULL, "
                       "'now', '{}', 'codex', ?)", (session, threads[0] if threads else None, status, instance))
            for thread in threads:
                db.execute("INSERT INTO orchestration_v2_projection_provider_session_bindings VALUES (?, ?)",
                           (session, thread))

    def effect(self, effect, thread, session, status, kind="provider-session.detach"):
        with self.db() as db:
            db.execute("INSERT INTO orchestration_v2_effect_outbox (effect_id, command_id, thread_id, effect_type, "
                       "payload_json, status, available_at, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'now', "
                       "'now', 'now')", (effect, "cmd-" + effect, thread, kind,
                                         json.dumps({"type": kind, "providerSessionId": session}), status))

    def settle(self, effect, status):
        with self.db() as db:
            db.execute("UPDATE orchestration_v2_effect_outbox SET status = ? WHERE effect_id = ?", (status, effect))

    def statuses(self):
        with self.db() as db:
            return dict(db.execute("SELECT effect_id, status FROM orchestration_v2_effect_outbox"))

    def bound(self):
        with self.db() as db:
            return sorted(db.execute("SELECT thread_id, provider_session_id FROM "
                                     "orchestration_v2_projection_provider_session_bindings"))

    def call(self, ops):
        with self.lock:
            self.calls.append([op["op"] for op in ops])
        return [self.sessions(op["threadId"]) if op["op"] == "sessions" else self.detach(op) for op in ops]

    def sessions(self, thread):
        if thread in self.projection_override:
            return {"ok": True, "sessions": self.projection_override[thread]}
        with self.db() as db:
            rows = db.execute("SELECT s.provider_session_id, s.provider_instance_id, s.status FROM "
                              "orchestration_v2_projection_provider_session_bindings b JOIN "
                              "orchestration_v2_projection_provider_sessions s USING (provider_session_id) "
                              "WHERE b.thread_id = ?", (thread,)).fetchall()
        return {"ok": True, "sessions": [{"id": s, "providerInstanceId": i, "status": st} for s, i, st in rows]}

    def detach(self, op):
        """As T3's dispatchProviderSessionDetach: the binding goes at once, the effect is only queued."""
        thread, session, command = op["threadId"], op["providerSessionId"], op["commandId"]
        with self.db() as db:
            if not db.execute("SELECT 1 FROM orchestration_v2_projection_provider_session_bindings WHERE "
                              "provider_session_id = ? AND thread_id = ?", (session, thread)).fetchone():
                return {"ok": False, "error": "OrchestrationV2DispatchCommandError"}
            if not self.reattach:
                db.execute("DELETE FROM orchestration_v2_projection_provider_session_bindings WHERE "
                           "provider_session_id = ? AND thread_id = ?", (session, thread))
        effect = f"effect:{command}:provider-session.detach:{session}"
        self.effect(effect, thread, session, "pending")
        with self.lock:
            self.dispatched.append((thread, session, command))
        if self.outcome is not None:
            timer = threading.Timer(self.delay, self.settle, (effect, self.outcome))
            timer.daemon = True
            timer.start()
        return {"ok": True, "sequence": len(self.dispatched)}


class DetachTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patcher = patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("T3CODE_HOME", None)

    def t3(self, **options):
        fake = FakeT3Sessions(self.home, **options)
        patcher = patch.object(t3_sessions, "rpc", side_effect=fake.call)
        patcher.start()
        self.addCleanup(patcher.stop)
        return fake

    def test_every_thread_of_each_live_session_of_the_instance_is_detached_and_its_effect_awaited(self):
        t3 = self.t3(delay=0.4)
        t3.session("s-shared", "boat-bx_a", "ready", ["t1", "t2"])  # One Codex app server, two threads.
        t3.session("s-other", "boat-bx_b", "ready", ["t3"])  # Another run's instance.
        t3.session("s-crashed", "boat-bx_a", "error", ["t4"])  # An unexpected exit: its error must stay.
        t3.session("s-closed", "boat-bx_a", "stopped", ["t5"])
        t3.session("s-alike", "boat-bx_a2", "ready", ["t6"])  # A name that only starts like the instance.
        t3.session("s-lead", "codex", "ready", ["t7"])
        started = time.monotonic()
        self.assertEqual(t3_sessions.detach_run_sessions("boat-bx_a"), [])
        self.assertGreaterEqual(time.monotonic() - started, 0.4)  # Not done at the receipt: at the effect.
        self.assertEqual(sorted((t, s) for t, s, _ in t3.dispatched), [("t1", "s-shared"), ("t2", "s-shared")])
        self.assertEqual(len({c for _, _, c in t3.dispatched}), 2)  # A command ID of its own each.
        self.assertEqual(set(t3.statuses().values()), {"succeeded"})
        self.assertEqual(t3.bound(), [("t3", "s-other"), ("t4", "s-crashed"), ("t5", "s-closed"),
                                      ("t6", "s-alike"), ("t7", "s-lead")])

    def test_an_effect_that_never_completes_is_reported_once_the_bounded_wait_ends(self):
        t3 = self.t3(outcome=None)
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        started = time.monotonic()
        problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=1)
        self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(len(t3.dispatched), 1)  # The binding is gone, so nothing is dispatched again.
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("t1", problems[0])
        self.assertIn("pending", problems[0])

    def test_a_failed_effect_is_reported(self):
        t3 = self.t3(outcome="failed")
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=5)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("failed", problems[0])

    def test_a_detach_an_interrupted_stop_dispatched_is_awaited_and_not_repeated(self):
        t3 = self.t3()
        # The earlier stop's command already removed the binding; its effect is still queued.
        t3.session("s1", "boat-bx_a", "ready", [])
        t3.effect("effect:earlier:provider-session.detach:s1", "t1", "s1", "running")
        t3.effect("effect:x:provider-session.detach:s9", "t9", "s9", "running")  # Another instance's session.
        threading.Timer(0.5, t3.settle, ("effect:earlier:provider-session.detach:s1", "succeeded")).start()
        started = time.monotonic()
        self.assertEqual(t3_sessions.detach_run_sessions("boat-bx_a", wait=5), [])
        self.assertGreaterEqual(time.monotonic() - started, 0.5)
        self.assertEqual(t3.dispatched, [])

    def test_an_interrupted_detach_that_never_finishes_is_reported(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", [])
        t3.effect("effect:earlier:provider-session.detach:s1", "t1", "s1", "pending")
        problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=1)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("t1", problems[0])

    def test_a_failed_detach_of_an_earlier_stop_is_reported_although_its_binding_is_gone(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", [])  # The earlier stop's dispatch removed the binding.
        t3.effect("effect:earlier:provider-session.detach:s1", "t1", "s1", "failed")
        t3.session("s9", "boat-bx_b", "ready", [])  # Another run's failure is not this run's problem.
        t3.effect("effect:other:provider-session.detach:s9", "t9", "s9", "failed")
        problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=2)
        self.assertEqual(t3.dispatched, [])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("an earlier detach of session s1 from thread t1 failed", problems[0])
        self.assertNotIn("s9", problems[0])

    def test_an_earlier_detach_that_fails_during_the_wait_is_reported_and_not_dispatched_again(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", [])
        t3.effect("effect:earlier:provider-session.detach:s1", "t1", "s1", "running")
        timer = threading.Timer(0.3, t3.settle, ("effect:earlier:provider-session.detach:s1", "failed"))
        timer.start()
        self.addCleanup(timer.cancel)
        problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=5)
        self.assertEqual(t3.statuses(), {"effect:earlier:provider-session.detach:s1": "failed"})
        self.assertEqual(t3.dispatched, [])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("an earlier detach of session s1 from thread t1 failed", problems[0])

    def test_an_earlier_failure_followed_by_a_successful_detach_of_the_same_thread_is_not_reported(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", ["t1"])  # Bound again after the earlier detach failed.
        t3.effect("effect:earlier:provider-session.detach:s1", "t1", "s1", "failed")
        self.assertEqual(t3_sessions.detach_run_sessions("boat-bx_a", wait=5), [])
        self.assertEqual([(t, s) for t, s, _ in t3.dispatched], [("t1", "s1")])

    def clock(self):
        """A monotonic clock that moves only when the test moves it; returns [now]."""
        now = [0.0]
        patcher = patch.object(t3_sessions.time, "monotonic", side_effect=lambda: now[0])
        patcher.start()
        self.addCleanup(patcher.stop)
        return now

    def read_times(self, now):
        """The clock reading at each connection to T3's database, with its lock timeout: [(now, timeout)]."""
        times, real = [], sqlite3.connect

        def spy(*args, **kwargs):
            if kwargs.get("uri"):  # t3_sessions' read-only connection, not the double's own.
                times.append((now[0], kwargs.get("timeout")))
            return real(*args, **kwargs)

        patcher = patch.object(t3_sessions.sqlite3, "connect", side_effect=spy)
        patcher.start()
        self.addCleanup(patcher.stop)
        return times

    def test_no_operation_starts_once_the_total_budget_is_spent(self):
        t3 = FakeT3Sessions(self.home)
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        now = self.clock()
        reads, started = self.read_times(now), []

        def slow(ops):
            started.append((now[0], [op["op"] for op in ops]))
            now[0] += 45
            return t3.call(ops)

        with patch.object(t3_sessions, "rpc", side_effect=slow):
            problems = t3_sessions.detach_run_sessions("boat-bx_a")
        self.assertEqual(started, [(0, ["sessions"])])  # Nothing is dispatched after the budget ran out.
        self.assertTrue(reads and all(t < 30 and t + timeout <= 30 for t, timeout in reads), reads)
        self.assertEqual(t3.dispatched, [])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("thread t1 is still attached to session s1", problems[0])
        self.assertIn("30-second", problems[0])

    def test_a_detach_dispatched_before_the_budget_ran_out_is_reported_unfinished_without_reading_again(self):
        t3 = FakeT3Sessions(self.home, outcome=None)
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        now = self.clock()
        reads, started = self.read_times(now), []

        def slow(ops):
            started.append((now[0], [op["op"] for op in ops]))
            now[0] += 20
            return t3.call(ops)

        with patch.object(t3_sessions, "rpc", side_effect=slow):
            problems = t3_sessions.detach_run_sessions("boat-bx_a")
        self.assertEqual(started, [(0, ["sessions"]), (20, ["detach"])])
        self.assertTrue(reads and all(t < 30 and t + timeout <= 30 for t, timeout in reads), reads)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("session s1 from thread t1", problems[0])
        self.assertIn("30-second", problems[0])

    def test_authentication_and_the_rpc_helper_run_only_within_what_is_left_of_the_budget(self):
        t3 = FakeT3Sessions(self.home)
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        now, calls = self.clock(), []

        def run(command, **options):
            budget = json.loads(options["input"]).get("budgetMs") if command[0] == "node" else None
            calls.append((now[0], command[0], options.get("timeout"), budget))
            if command[0] == "t3":
                now[0] += 12
                return subprocess.CompletedProcess(command, 0, b"token\n", b"")
            now[0] += 1
            answers = t3.call(json.loads(options["input"])["ops"])
            return subprocess.CompletedProcess(command, 0, json.dumps(answers).encode(), b"")

        with patch.object(t3_sessions.subprocess, "run", side_effect=run), \
                patch.object(t3_sessions.boat_run, "t3_port", return_value=1):
            problems = t3_sessions.detach_run_sessions("boat-bx_a")
        self.assertEqual(problems, [])
        self.assertEqual([c[1] for c in calls], ["t3", "node", "t3", "node"])
        for start, _, timeout, budget in calls:
            self.assertLess(start, 30)
            self.assertLessEqual(start + timeout, 30)
            if budget is not None:
                self.assertLessEqual(start + budget / 1000, 30)

        # Authentication that uses up the budget starts nothing after it.
        t3.session("s2", "boat-bx_a", "ready", ["t2"])
        now[0], calls[:] = 0, []

        def slow_token(command, **options):
            calls.append((now[0], command[0]))
            now[0] += 31
            return subprocess.CompletedProcess(command, 0, b"token\n", b"")

        with patch.object(t3_sessions.subprocess, "run", side_effect=slow_token), \
                patch.object(t3_sessions.boat_run, "t3_port", return_value=1):
            problems = t3_sessions.detach_run_sessions("boat-bx_a")
        self.assertEqual(calls, [(0, "t3")])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("thread t2 is still attached to session s2", problems[0])

    def test_a_detach_batch_ended_by_the_budget_is_reported_as_unconfirmed_and_one_never_sent_as_still_attached(self):
        for ended_in, expected in (("node", "T3 did not confirm the detach of session s1 from thread t1 in time"),
                                   ("t3", "thread t1 is still attached to session s1 (ready)")):
            with self.subTest(ended_in=ended_in):
                home = self.home / ended_in
                t3 = FakeT3Sessions(home, outcome=None)
                t3.session("s1", "boat-bx_a", "ready", ["t1"])
                now, runs = self.clock(), []

                def run(command, **options):
                    ops = json.loads(options["input"])["ops"] if command[0] == "node" else []
                    runs.append((command[0], [op["op"] for op in ops]))
                    detaching = len(runs) >= 3
                    now[0] += 30 if detaching and command[0] == ended_in else 1
                    if detaching and command[0] == "node":
                        raise subprocess.TimeoutExpired(command, options["timeout"])
                    out = b"token\n" if command[0] == "t3" else json.dumps(t3.call(ops)).encode()
                    return subprocess.CompletedProcess(command, 0, out, b"")

                with patch.object(t3_sessions.subprocess, "run", side_effect=run), \
                        patch.object(t3_sessions.boat_run, "t3_port", return_value=1):
                    problems = t3_sessions.detach_run_sessions("boat-bx_a", home)
                self.assertEqual(runs[:3], [("t3", []), ("node", ["sessions"]), ("t3", [])])
                self.assertEqual(len(runs), 4 if ended_in == "node" else 3)  # No helper starts after the limit.
                self.assertEqual(len(problems), 1, problems)
                self.assertIn(expected, problems[0])
                self.assertIn("30-second", problems[0])

    def test_effect_waits_and_database_reads_are_bounded_by_what_is_left_of_the_budget(self):
        t3 = self.t3(outcome=None)  # The detach effect never finishes.
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        now = self.clock()
        reads, sleeps = self.read_times(now), []

        def sleep(seconds):
            sleeps.append((now[0], seconds))
            now[0] += max(seconds, 0.7)  # A poll that takes longer than asked, as on a loaded host.

        with patch.object(t3_sessions.time, "sleep", side_effect=sleep):
            problems = t3_sessions.detach_run_sessions("boat-bx_a")
        self.assertTrue(sleeps)
        self.assertTrue(all(start + seconds <= 30 for start, seconds in sleeps), sleeps)
        self.assertTrue(reads and all(t < 30 and t + timeout <= 30 for t, timeout in reads), reads)
        self.assertGreater(max(t for t, _ in reads), 25)  # It kept polling until close to the limit.
        self.assertEqual(len(t3.dispatched), 1)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("pending", problems[0])
        self.assertIn("30-second", problems[0])

    def test_a_second_run_finds_nothing_left_and_dispatches_nothing(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", ["t1", "t2"])
        self.assertEqual(t3_sessions.detach_run_sessions("boat-bx_a"), [])
        calls = len(t3.calls)
        self.assertEqual(t3_sessions.detach_run_sessions("boat-bx_a"), [])
        self.assertEqual(len(t3.dispatched), 2)
        self.assertEqual(len(t3.calls), calls)  # Nothing to confirm, so T3 is not even asked.

    def test_only_what_t3s_projection_confirms_is_detached(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        t3.session("s2", "boat-bx_a", "ready", ["t2"])
        t3.session("s3", "boat-bx_a", "ready", ["t3"])
        t3.projection_override = {
            "t1": [{"id": "s1", "providerInstanceId": "boat-bx_a", "status": "error"}],  # Crashed meanwhile.
            "t2": [{"id": "s2", "providerInstanceId": "boat-bx_other", "status": "ready"}],
            "t3": [{"id": "s3", "providerInstanceId": "boat-bx_a", "status": "ready"}]}
        t3_sessions.detach_run_sessions("boat-bx_a", wait=2)
        self.assertEqual([(t, s) for t, s, _ in t3.dispatched], [("t3", "s3")])

    def test_retries_are_bounded_when_a_binding_stays(self):
        t3 = self.t3()
        t3.reattach = True
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=5)
        self.assertEqual(len(t3.dispatched), t3_sessions.ROUNDS)
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("still", problems[0])

    def test_without_t3s_database_nothing_is_asked(self):
        with patch.object(t3_sessions, "rpc") as rpc:
            self.assertEqual(t3_sessions.detach_run_sessions("boat-bx_a"), [])
        rpc.assert_not_called()

    def test_the_database_is_only_read(self):
        t3 = self.t3()
        t3.session("s1", "boat-bx_a", "ready", ["t1"])
        with t3_sessions.reading() as db:
            with self.assertRaises(sqlite3.OperationalError):
                db.execute("DELETE FROM orchestration_v2_projection_provider_session_bindings")
        self.assertEqual(t3.bound(), [("t1", "s1")])

    def test_an_unreachable_t3_raises(self):
        FakeT3Sessions(self.home).session("s1", "boat-bx_a", "ready", ["t1"])
        with patch.object(t3_sessions.subprocess, "run", side_effect=FileNotFoundError("t3")), \
                self.assertRaises(t3_sessions.DetachError):
            t3_sessions.detach_run_sessions("boat-bx_a")


def node_has_websocket():
    node = shutil.which("node")
    return node is not None and subprocess.run(
        [node, "-e", "process.exit(typeof WebSocket === 'function' ? 0 : 1)"]).returncode == 0


class FakeRpcServer:
    """T3's WebSocket RPC endpoint as lib/t3_sessions.mjs uses it: a ticket for the bearer token, then one socket
    on /ws (orchestrationProtocol=2) carrying `Request` frames, each answered by an `Exit` frame."""

    def __init__(self, bearer, answer):
        self.requests, self.tickets = [], []
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                ok = self.path == "/api/auth/websocket-ticket/rpc" and \
                    self.headers.get("Authorization") == "Bearer " + bearer
                body = json.dumps({"ticket": "ticket-1"}).encode() if ok else b"{}"
                self.send_response(200 if ok else 401)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                url = urlparse(self.path)
                query = parse_qs(url.query)
                fake.tickets.append((url.path, query.get("wsTicket"), query.get("orchestrationProtocol")))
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
                    fake.requests.append(request)
                    exit = answer(request["tag"], request["payload"])
                    if exit is not None:  # None: T3 never answers this request.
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

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.port = self.server.server_address[1]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@unittest.skipUnless(node_has_websocket(), "needs Node.js with a global WebSocket (Node 22 or later)")
class HelperTests(unittest.TestCase):
    def helper(self, answer, ops, bearer="t3-session"):
        server = FakeRpcServer("t3-session", answer)
        self.addCleanup(server.close)
        result = subprocess.run(["node", str(t3_sessions.HELPER), str(server.port)], capture_output=True,
                                input=json.dumps({"bearer": bearer, "ops": ops}).encode(), timeout=30)
        return server, result

    def test_it_reads_sessions_and_dispatches_detach_commands_and_passes_on_only_their_fields(self):
        def answer(tag, payload):
            if tag == "orchestration.getThreadProjection":
                return {"_tag": "Success", "value": {
                    "thread": {"id": payload["threadId"]}, "messages": [{"text": "private transcript"}],
                    "providerSessions": [{"id": "s1", "providerInstanceId": "boat-bx_a", "status": "ready",
                                          "lastError": None, "cwd": "/private/path"}]}}
            if payload["providerSessionId"] == "s-gone":
                return {"_tag": "Failure", "cause": {"_tag": "Fail", "error": {
                    "_tag": "OrchestrationV2DispatchCommandError", "message": "private detail"}}}
            return {"_tag": "Success", "value": {"sequence": 41}}

        child = "thread:delegated-task:command%3Amcp%3Astub-e2e"  # A child thread ID as T3 hands it out.
        ops = [{"op": "sessions", "threadId": child},
               {"op": "detach", "threadId": child, "providerSessionId": "s1", "commandId": "c1"},
               {"op": "detach", "threadId": child, "providerSessionId": "s-gone", "commandId": "c2"}]
        server, result = self.helper(answer, ops)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [
            {"ok": True, "sessions": [{"id": "s1", "providerInstanceId": "boat-bx_a", "status": "ready"}]},
            {"ok": True, "sequence": 41},
            {"ok": False, "error": "OrchestrationV2DispatchCommandError"}])
        self.assertNotIn(b"private", result.stdout + result.stderr)
        self.assertEqual(server.tickets, [("/ws", ["ticket-1"], ["2"])])
        self.assertEqual([r["tag"] for r in server.requests], ["orchestration.getThreadProjection",
                                                                "orchestration.dispatchCommand",
                                                                "orchestration.dispatchCommand"])
        self.assertEqual(server.requests[0]["payload"], {"threadId": child})
        self.assertEqual(server.requests[1]["payload"], {
            "type": "provider-session.detach", "commandId": "c1", "threadId": child, "providerSessionId": "s1",
            "reason": "client-requested"})

    def test_it_writes_the_complete_response_when_stdout_is_a_pipe(self):
        session = {"id": "shared-session", "providerInstanceId": "boat-bx_a", "status": "ready"}
        ops = [{"op": "sessions", "threadId": f"thread-{i}"} for i in range(1500)]
        reply = {"_tag": "Success", "value": {"providerSessions": [session]}}
        server, result = self.helper(lambda tag, payload: reply, ops)
        self.assertEqual(len(server.requests), len(ops))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"ok": True, "sessions": [session]}] * len(ops))

    def test_a_refused_session_token_prints_nothing_and_fails(self):
        server, result = self.helper(lambda tag, payload: {"_tag": "Success", "value": {}},
                                     [{"op": "sessions", "threadId": "t1"}], bearer="wrong")
        self.assertEqual(result.returncode, 1)
        self.assertEqual(result.stdout, b"")
        self.assertEqual(server.requests, [])

    def test_an_unknown_or_malformed_operation_is_refused_before_anything_is_sent(self):
        # T3's IDs are trimmed, non-blank strings (TrimmedNonEmptyString in T3 0.1.11's contracts): one T3 would
        # trim names another thread, so it is refused, like a blank one or one that is not valid Unicode.
        for op in ({"op": "delete-thread", "threadId": "t1"}, {"op": "sessions", "threadId": " t1"},
                   {"op": "sessions", "threadId": "t1\n"}, {"op": "sessions", "threadId": ""},
                   {"op": "sessions", "threadId": "\ud800"}, {"op": "sessions", "threadId": 7},
                   {"op": "detach", "threadId": "t1", "providerSessionId": "s1"}):
            server, result = self.helper(lambda tag, payload: {"_tag": "Success", "value": {}},
                                         [{"op": "sessions", "threadId": "t1"}, op])
            self.assertEqual(result.returncode, 1)
            self.assertEqual((server.requests, result.stdout), ([], b""))


    def test_long_percent_encoded_child_ids_of_unicode_client_request_ids_are_accepted(self):
        # T3 derives a child's ID from its delegate_task clientRequestId (at most 256 UTF-16 code units, any
        # Unicode) by percent-encoding it twice; T3 sets no length limit on thread IDs.
        for key in ("日本語のレビュー" * 5, "日" * 256, "😀" * 128):
            command = "command:mcp:00000000-0000-4000-8000-000000000001:delegate-task:" + quote(key, safe="")
            child = "thread:delegated-task:" + quote(command, safe="")
            with self.subTest(length=len(child)):
                server, result = self.helper(
                    lambda tag, payload: {"_tag": "Success", "value": {"providerSessions": []}},
                    [{"op": "sessions", "threadId": child},
                     {"op": "detach", "threadId": child, "providerSessionId": "s1", "commandId": "c1"}])
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual([r["payload"]["threadId"] for r in server.requests], [child, child])
        self.assertEqual(len("thread:delegated-task:" + quote("command:mcp:00000000-0000-4000-8000-000000000001:"
                                                              "delegate-task:" + quote("日本語のレビュー" * 5, safe=""),
                                                              safe="")), 693)  # The reviewer's child.

    def test_within_its_budget_it_answers_what_was_sent_and_sends_nothing_once_the_budget_is_spent(self):
        def answer(tag, payload):
            return None if payload["providerSessionId"] == "s-slow" else {"_tag": "Success", "value": {"sequence": 1}}

        ops = [{"op": "detach", "threadId": "t1", "providerSessionId": session, "commandId": command}
               for session, command in (("s1", "c1"), ("s-slow", "c2"), ("s3", "c3"))]
        server = FakeRpcServer("t3-session", answer)
        self.addCleanup(server.close)
        started = time.monotonic()
        result = subprocess.run(["node", str(t3_sessions.HELPER), str(server.port)], capture_output=True,
                                input=json.dumps({"bearer": "t3-session", "ops": ops, "budgetMs": 1500}).encode(),
                                timeout=30)
        self.assertLess(time.monotonic() - started, 6)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [{"ok": True, "sequence": 1}, {"ok": False, "error": "NoAnswer"},
                                                     {"ok": False, "error": "NotSent"}])
        self.assertEqual([r["payload"]["providerSessionId"] for r in server.requests], ["s1", "s-slow"])


@unittest.skipUnless(node_has_websocket(), "needs Node.js with a global WebSocket (Node 22 or later)")
class DetachThroughTheHelperTests(unittest.TestCase):
    """detach_run_sessions with the real RPC helper (lib/t3_sessions.mjs), against a WebSocket double of T3's RPC
    endpoint that answers from FakeT3Sessions."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        patcher = patch.dict(os.environ, {"HOME": str(self.home)})
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("T3CODE_HOME", None)

    def test_valid_bindings_are_dispatched_in_one_batch_beside_a_long_child_id_and_an_id_t3_would_not_accept(self):
        t3 = FakeT3Sessions(self.home, delay=0.1)

        def answer(tag, payload):
            if tag == "orchestration.getThreadProjection":
                return {"_tag": "Success", "value": {"providerSessions": t3.sessions(payload["threadId"])["sessions"]}}
            reply = t3.detach(payload)
            if reply["ok"]:
                return {"_tag": "Success", "value": {"sequence": reply["sequence"]}}
            return {"_tag": "Failure", "cause": {"_tag": "Fail", "error": {"_tag": reply["error"]}}}

        server = FakeRpcServer("t3-session", answer)
        self.addCleanup(server.close)
        command = ("command:mcp:00000000-0000-4000-8000-000000000001:delegate-task:"
                   + quote("日本語のレビュー" * 5, safe=""))
        child = "thread:delegated-task:" + quote(command, safe="")
        t3.session("s-shared", "boat-bx_a", "ready", [child, "t-short"])
        t3.session("s-odd", "boat-bx_a", "ready", [" t-padded"])  # T3 would trim it to another thread's ID.
        with patch.object(t3_sessions, "session_token", return_value="t3-session"), \
                patch.object(t3_sessions.boat_run, "t3_port", return_value=server.port):
            problems = t3_sessions.detach_run_sessions("boat-bx_a", wait=10)
        self.assertEqual(len(server.tickets), 2)  # One helper run confirms, one dispatches: both bindings each.
        dispatched = [r["payload"] for r in server.requests if r["tag"] == "orchestration.dispatchCommand"]
        self.assertEqual(sorted(p["threadId"] for p in dispatched), sorted([child, "t-short"]))
        self.assertEqual({p["providerSessionId"] for p in dispatched}, {"s-shared"})
        self.assertNotIn(" t-padded", [r["payload"]["threadId"] for r in server.requests])
        self.assertEqual(set(t3.statuses().values()), {"succeeded"})
        self.assertEqual(t3.bound(), [(" t-padded", "s-odd")])
        self.assertEqual(len(problems), 1, problems)
        self.assertIn("' t-padded'", problems[0])

if __name__ == "__main__":
    unittest.main()
