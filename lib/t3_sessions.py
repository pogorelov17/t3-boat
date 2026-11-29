"""Detach a retiring run's T3 provider sessions from their threads before its provider processes end.

T3 0.1.11 keeps a Codex app server open after a turn. When that process ends while a thread is still attached to
its session (the provider instance is disabled, boat-worker ends the process, or the VM is deleted), T3 records a
provider failure on that thread, and its row shows a red error banner although the turn completed. T3's own
`provider-session.detach` command, dispatched before the process ends, takes the thread off the session first; the
process then ends with no thread attached, and T3 records nothing on the thread. Its transcript is unaffected.

Scope (boat-worker's end_run calls this once the run is ended, so no provider is admitted any more, and once the
run's instance is verified as created by boat-worker for that run):
- only sessions of the run's own provider instance, by its exact ID;
- every thread bound to each such session (one Codex app server can serve several threads);
- only live sessions: one T3 already marked `error` (an unexpected exit) or `stopped` is left as it is, so the
  error of an unexpected crash stays visible.

Reads and writes. Nothing here writes to T3's database. The candidates come from T3's projection tables, read with
a read-only connection, since no T3 RPC lists the sessions of an instance across threads; each candidate is then
confirmed with T3's own `orchestration.getThreadProjection` before it is detached with
`orchestration.dispatchCommand` (lib/t3_sessions.mjs). A dispatch's receipt, and the binding's removal from the
projection, come before T3 has detached anything: the detach is done only when T3's effect outbox records that
command's effect `succeeded`, which no RPC exposes, so it is read the same read-only way. A detach an earlier,
interrupted stop dispatched is waited for in the same way and never dispatched twice. Waits and retries are
bounded; whatever is left is returned as a problem, and the caller goes on with the release.
"""
import contextlib
import json
import sqlite3
import subprocess
import time
import urllib.parse
import uuid
from pathlib import Path

import boat_profile
import boat_run

HELPER = Path(__file__).with_name("t3_sessions.mjs")
DETACH = "provider-session.detach"
REASON = "client-requested"
SETTLED = ("stopped", "error")  # Session statuses that are never detached: closed, or failed on its own.
UNFINISHED = ("pending", "running")  # Effect statuses before T3's effect worker has finished an effect.
WAIT = 30.0  # Seconds all rounds together may wait for T3's detach effects.
ROUNDS = 3  # Dispatch rounds at most: a binding still live after a round is confirmed and detached again.
POLL = 0.2

SESSIONS = "orchestration_v2_projection_provider_sessions"
BINDINGS = "orchestration_v2_projection_provider_session_bindings"
OUTBOX = "orchestration_v2_effect_outbox"


class DetachError(RuntimeError):
    """T3 could not be asked: its RPC endpoint, its session token or its database cannot be reached or read."""


def database(home=None):
    """T3's database, next to its settings: `<T3 home>/userdata/statev2.sqlite`."""
    return boat_profile.settings_path(Path(home or Path.home())).parent / "statev2.sqlite"


@contextlib.contextmanager
def reading(home=None):
    """A read-only connection to T3's database, or None when T3 has none (it never ran here)."""
    path = database(home)
    if not path.is_file():
        yield None
        return
    try:
        db = sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True, timeout=5)
    except sqlite3.Error as error:
        raise DetachError(f"T3's database cannot be read: {error}") from None
    try:
        db.execute("PRAGMA query_only = ON")
        yield db
    except sqlite3.Error as error:
        raise DetachError(f"T3's database cannot be read: {error}") from None
    finally:
        db.close()


def bindings(instance, home=None):
    """Every thread binding of a session of exactly `instance` in T3's projection: [(thread, session, status)]."""
    with reading(home) as db:
        if db is None:
            return []
        return [tuple(row) for row in db.execute(
            f"SELECT b.thread_id, s.provider_session_id, s.status FROM {BINDINGS} b JOIN {SESSIONS} s "
            "ON s.provider_session_id = b.provider_session_id WHERE s.provider_instance_id = ? ORDER BY 1, 2",
            (instance,))]


def detach_effects(instance, home=None):
    """Every detach effect T3 recorded for a session of exactly `instance`: {effect: (status, thread, session)}."""
    with reading(home) as db:
        if db is None:
            return {}
        sessions = {row[0] for row in db.execute(
            f"SELECT provider_session_id FROM {SESSIONS} WHERE provider_instance_id = ?", (instance,))}
        rows = db.execute(f"SELECT effect_id, status, thread_id, payload_json FROM {OUTBOX} WHERE effect_type = ?",
                          (DETACH,)).fetchall()
    found = {}
    for effect, status, thread, payload in rows:
        try:
            session = json.loads(payload).get("providerSessionId")
        except (ValueError, AttributeError):
            continue
        if session in sessions:
            found[effect] = (status, thread, session)
    return found


def effect_id(op):
    """The ID T3 0.1.11 gives the effect of a `provider-session.detach` command (Orchestrator.ts)."""
    return f"effect:{op['commandId']}:{DETACH}:{op['providerSessionId']}"


def rpc(ops):
    """Run `ops` against this server's T3 with lib/t3_sessions.mjs, under a short-lived T3 session of its own;
    returns one answer per op. The token passes only through standard input, never an argument."""
    try:
        token = subprocess.run(
            ["t3", "auth", "session", "issue", "--scope", "orchestration:read", "--scope", "orchestration:operate",
             "--ttl", "5m", "--token-only"], stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=20,
        ).stdout.decode().strip()
        result = subprocess.run(["node", str(HELPER), str(boat_run.t3_port())], capture_output=True, check=True,
                                input=json.dumps({"bearer": token, "ops": ops}).encode(), timeout=90)
        answers = json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError, boat_run.RunError):
        # Its output is not shown: T3's answers and URLs can hold private account information.
        raise DetachError("T3's RPC endpoint could not be asked to detach the run's sessions") from None
    if not isinstance(answers, list) or len(answers) != len(ops) or not all(isinstance(a, dict) for a in answers):
        raise DetachError("T3's RPC endpoint gave an unexpected answer")
    return answers


def detach_run_sessions(instance, home=None, wait=WAIT, rounds=ROUNDS):
    """Detach every thread from each live session of provider instance `instance`, and wait for T3 to finish.

    Returns the problems that are left (empty when nothing of `instance` is still attached): a detach whose effect
    failed or did not finish in time, or a binding still live after the last round. Raises DetachError when T3 or
    its database cannot be reached. Running it again is safe: what is detached is no longer bound, and a detach still
    under way is waited for, not repeated."""
    deadline = time.monotonic() + wait
    ours = {}  # effect ID -> (thread, session) for each detach dispatched here
    for _ in range(rounds):
        # Detaches already dispatched for this instance (this call's, an interrupted stop's, or T3's own) finish
        # first: until then the provider process may still hold their thread.
        settle(instance, home, deadline)
        live = {(thread, session) for thread, session, status in bindings(instance, home) if status not in SETTLED}
        if not live:
            break
        threads = sorted({thread for thread, _ in live})
        answers = rpc([{"op": "sessions", "threadId": thread} for thread in threads])
        confirmed = []
        for thread, answer in zip(threads, answers):
            for session in (answer.get("sessions") or []) if answer.get("ok") else []:
                if (isinstance(session, dict) and session.get("providerInstanceId") == instance
                        and session.get("status") not in SETTLED and (thread, session.get("id")) in live):
                    confirmed.append((thread, session["id"]))
        if not confirmed:
            continue  # T3 sees none of them live any more; the next round reads the projection again.
        ops = [{"op": "detach", "threadId": thread, "providerSessionId": session, "commandId": str(uuid.uuid4())}
               for thread, session in sorted(confirmed)]
        for op, answer in zip(ops, rpc(ops)):
            if answer.get("ok"):
                ours[effect_id(op)] = (op["threadId"], op["providerSessionId"])
    settle(instance, home, deadline)
    problems = []
    effects = detach_effects(instance, home)
    for effect in sorted(set(ours) - set(effects)):
        problems.append(f"T3 recorded no detach of session {ours[effect][1]} from thread {ours[effect][0]}")
    for effect, (status, thread, session) in sorted(effects.items()):
        if effect in ours and status != "succeeded":
            problems.append(f"T3's detach of session {session} from thread {thread} is {status}")
        elif effect not in ours and status in UNFINISHED:
            problems.append(f"an earlier detach of session {session} from thread {thread} is still {status}")
    for thread, session, status in bindings(instance, home):
        if status not in SETTLED:
            problems.append(f"thread {thread} is still attached to session {session} ({status})")
    return problems


def settle(instance, home, deadline):
    """Wait, until `deadline`, for every detach effect recorded for a session of `instance` to finish."""
    while any(status in UNFINISHED for status, _, _ in detach_effects(instance, home).values()):
        if time.monotonic() >= deadline:
            return
        time.sleep(POLL)
