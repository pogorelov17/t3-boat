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
interrupted stop dispatched is waited for in the same way and never dispatched twice; one that failed, even after its
binding is gone, is reported.

Bounds. Everything here (each read of T3's database, the session token, each run of the RPC helper, the retries and
the waits for effects) shares one budget of WAIT seconds on the monotonic clock: each blocking operation is bounded by
what is left of it, and none starts once it is spent. Whatever is left undone is returned as a problem, and the
caller goes on with the release.

IDs. T3 0.1.11's thread, provider session and command IDs are trimmed, non-blank strings of any length
(TrimmedNonEmptyString); a child's thread ID holds its delegate_task clientRequestId percent-encoded twice, so it can
be thousands of characters long. A binding whose ID T3 would not accept as it is (blank, padded with whitespace, or
not valid Unicode) is reported and left out of the batch, so the other bindings are still detached.
"""
import contextlib
import contextvars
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
WAIT = 30.0  # Seconds everything here may take together, on the monotonic clock.
ROUNDS = 3  # Dispatch rounds at most: a binding still live after a round is confirmed and detached again.
POLL = 0.2
DB_TIMEOUT = 5.0  # Seconds at most for one read of T3's database to wait for a lock.
TOKEN_TIMEOUT = 20.0
HELPER_TIMEOUT = 90.0
HELPER_MARGIN = 0.5  # Seconds the RPC helper keeps for itself to print its answers before its budget ends.
# The whitespace JavaScript's String.prototype.trim removes, as T3's TrimmedString does.
JS_SPACE = "\t\n\v\f\r \u00a0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a\u2028\u2029" \
           "\u202f\u205f\u3000\ufeff"

SESSIONS = "orchestration_v2_projection_provider_sessions"
BINDINGS = "orchestration_v2_projection_provider_session_bindings"
OUTBOX = "orchestration_v2_effect_outbox"


class DetachError(RuntimeError):
    """T3 could not be asked: its RPC endpoint, its session token or its database cannot be reached or read."""


class Expired(Exception):
    """The budget of a detach_run_sessions call is spent: nothing more is started. `maybe_sent` is true when the RPC
    helper had to be ended, so it is unknown which of its ops T3 received."""

    def __init__(self, maybe_sent=False):
        super().__init__()
        self.maybe_sent = maybe_sent


class Budget:
    """One total budget, on the monotonic clock (or `clock`), for everything a detach_run_sessions call does, or
    for a bindings read that is given one."""

    def __init__(self, seconds, clock=None):
        self.clock = clock
        self.deadline = self.now() + seconds

    def now(self):
        return (self.clock or time.monotonic)()

    def left(self):
        return self.deadline - self.now()

    def bound(self, limit):
        """The time an operation that would take at most `limit` seconds may take; raises Expired when none is left,
        so no operation starts once the budget is spent."""
        left = self.left()
        if left <= 0:
            raise Expired()
        return min(limit, left)

    def check(self):
        """Raises Expired when the budget is spent."""
        self.bound(0)

    def sleep(self, seconds):
        time.sleep(self.bound(seconds))


BUDGET = contextvars.ContextVar("t3_sessions_budget", default=None)  # The running call's budget, if any.


def bounded(limit):
    budget = BUDGET.get()
    return limit if budget is None else budget.bound(limit)


def t3_id(value):
    """Whether T3 0.1.11 takes `value` as the ID it is: a non-blank string that trimming leaves as it is, of valid
    Unicode (lib/t3_sessions.mjs refuses anything else before it sends a request)."""
    if not isinstance(value, str) or not value or value.strip(JS_SPACE) != value:
        return False
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:  # A lone surrogate.
        return False
    return True


def database(home=None):
    """T3's database, next to its settings: `<T3 home>/userdata/statev2.sqlite`."""
    return boat_profile.settings_path(Path(home or Path.home())).parent / "statev2.sqlite"


@contextlib.contextmanager
def reading(home=None):
    """A read-only connection to T3's database, or None when T3 has none (it never ran here)."""
    budget = BUDGET.get()
    timeout = bounded(DB_TIMEOUT)
    path = database(home)
    if not path.is_file():
        yield None
        return
    try:
        db = sqlite3.connect(f"file:{urllib.parse.quote(str(path))}?mode=ro", uri=True, timeout=timeout)
    except sqlite3.Error as error:
        raise DetachError(f"T3's database cannot be read: {error}") from None
    if budget is not None:  # A statement still running when the budget is spent is interrupted.
        db.set_progress_handler(lambda: 1 if budget.left() <= 0 else 0, 1000)
    try:
        db.execute("PRAGMA query_only = ON")
        yield db
    except sqlite3.Error as error:
        if budget is not None and budget.left() <= 0:
            raise Expired() from None
        raise DetachError(f"T3's database cannot be read: {error}") from None
    finally:
        db.close()


def bindings(instance, home=None, required=False, budget=None):
    """Every thread binding of a session of exactly `instance` in T3's projection: [(thread, session, status)]. A
    missing database has none, unless `required`: then it raises DetachError, since the projection cannot be read.
    Given a `budget` (a Budget), the read is bounded by it as within detach_run_sessions: its wait for a lock takes
    at most what is left, a statement still running when it is spent is interrupted, and Expired is raised when it
    is spent."""
    reset = BUDGET.set(budget) if budget is not None else None
    try:
        with reading(home) as db:
            if db is None:
                if required:
                    raise DetachError(f"T3's database {database(home)} does not exist")
                return []
            return [tuple(row) for row in db.execute(
                f"SELECT b.thread_id, s.provider_session_id, s.status FROM {BINDINGS} b JOIN {SESSIONS} s "
                "ON s.provider_session_id = b.provider_session_id WHERE s.provider_instance_id = ? ORDER BY 1, 2",
                (instance,))]
    finally:
        if reset is not None:
            BUDGET.reset(reset)


def detach_effects(instance, home=None):
    """Every detach effect T3 recorded for a session of exactly `instance`, oldest first:
    {effect: (status, thread, session)}."""
    with reading(home) as db:
        if db is None:
            return {}
        sessions = {row[0] for row in db.execute(
            f"SELECT provider_session_id FROM {SESSIONS} WHERE provider_instance_id = ?", (instance,))}
        rows = db.execute(f"SELECT effect_id, status, thread_id, payload_json FROM {OUTBOX} WHERE effect_type = ? "
                          "ORDER BY created_at, rowid", (DETACH,)).fetchall()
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


def session_token(timeout):
    """A short-lived T3 session token of this server's T3, for the RPC helper."""
    return subprocess.run(
        ["t3", "auth", "session", "issue", "--scope", "orchestration:read", "--scope", "orchestration:operate",
         "--ttl", "5m", "--token-only"], stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=timeout,
    ).stdout.decode().strip()


def rpc(ops):
    """Run `ops` against this server's T3 with lib/t3_sessions.mjs, under a short-lived T3 session of its own;
    returns one answer per op. The token passes only through standard input, never an argument. Within a
    detach_run_sessions call, the token and the helper take only what is left of its budget: an op the helper had
    no time to send is answered NotSent, one T3 did not answer in time NoAnswer, and Expired is raised when no time
    is left to start, or when the helper had to be ended (then it is unknown which ops were sent)."""
    try:
        token = session_token(bounded(TOKEN_TIMEOUT))
        request = {"bearer": token, "ops": ops}
        timeout = bounded(HELPER_TIMEOUT)
        if BUDGET.get() is not None:
            if timeout <= HELPER_MARGIN:
                raise Expired()  # Too little left for the helper to send anything and answer.
            request["budgetMs"] = int((timeout - HELPER_MARGIN) * 1000)
        result = subprocess.run(["node", str(HELPER), str(boat_run.t3_port())], capture_output=True, check=True,
                                input=json.dumps(request).encode(), timeout=timeout)
        answers = json.loads(result.stdout)
    except subprocess.TimeoutExpired as error:
        if BUDGET.get() is not None and BUDGET.get().left() <= 0:
            raise Expired(maybe_sent=error.cmd[0] == "node") from None
        raise DetachError("T3's RPC endpoint could not be asked to detach the run's sessions") from None
    except (OSError, subprocess.SubprocessError, ValueError, boat_run.RunError):
        # The helper exits 1 before it sends anything; near the limit, that is its own budget running out.
        if BUDGET.get() is not None and BUDGET.get().left() <= HELPER_MARGIN:
            raise Expired() from None
        # Its output is not shown: T3's answers and URLs can hold private account information.
        raise DetachError("T3's RPC endpoint could not be asked to detach the run's sessions") from None
    if not isinstance(answers, list) or len(answers) != len(ops) or not all(isinstance(a, dict) for a in answers):
        raise DetachError("T3's RPC endpoint gave an unexpected answer")
    return answers


def detach_run_sessions(instance, home=None, wait=WAIT, rounds=ROUNDS):
    """Detach every thread from each live session of provider instance `instance`, and wait for T3 to finish.

    Returns the problems that are left (empty when nothing of `instance` is still attached): a detach whose effect
    failed (this call's or an earlier stop's) or did not finish in time, a binding still live after the last round
    or when the budget of `wait` seconds ran out, or one whose IDs T3 would not accept. Raises DetachError when T3 or
    its database cannot be reached. Running it again is safe: what is detached is no longer bound, and a detach still
    under way is waited for, not repeated."""
    budget = Budget(wait)
    seen = {"effects": {}, "live": {}}  # What the last reads of T3's database showed.
    ours = {}  # effect ID -> (thread, session) for each detach dispatched here and acknowledged by T3
    unanswered = {}  # the same for each detach sent here that T3 did not acknowledge in time
    odd = set()  # (thread, session) bindings whose IDs T3 would not accept as they are
    reset = BUDGET.set(budget)
    try:
        for _ in range(rounds):
            # Detaches already dispatched for this instance (this call's, an interrupted stop's, or T3's own) finish
            # first: until then the provider process may still hold their thread.
            settle(instance, home, budget, seen)
            live = read_live(instance, home, seen)
            odd |= {pair for pair in live if not (t3_id(pair[0]) and t3_id(pair[1]))}
            live = {pair: status for pair, status in live.items() if pair not in odd}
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
            budget.check()  # Nothing is dispatched once the budget is spent.
            ops = [{"op": "detach", "threadId": thread, "providerSessionId": session,
                    "commandId": str(uuid.uuid4())} for thread, session in sorted(confirmed)]
            try:
                answers = rpc(ops)
            except Expired as error:
                if error.maybe_sent:
                    unanswered.update((effect_id(op), (op["threadId"], op["providerSessionId"])) for op in ops)
                raise
            for op, answer in zip(ops, answers):
                if answer.get("ok"):
                    ours[effect_id(op)] = (op["threadId"], op["providerSessionId"])
                elif answer.get("error") == "NoAnswer":  # It may still have been dispatched.
                    unanswered[effect_id(op)] = (op["threadId"], op["providerSessionId"])
        settle(instance, home, budget, seen)
        read_live(instance, home, seen)
        expired = False
    except Expired:
        expired = True
    finally:
        BUDGET.reset(reset)
    return report(seen, ours, unanswered, odd, expired, wait)


def read_live(instance, home, seen):
    """The live bindings of `instance`: {(thread, session): status}, also kept in `seen`."""
    seen["live"] = {(thread, session): status for thread, session, status in bindings(instance, home)
                    if status not in SETTLED}
    return seen["live"]


def report(seen, ours, unanswered, odd, expired, wait):
    """The problems left, from the last reads of T3's database (`seen`) and what this call dispatched."""
    late = f"; the {wait:g}-second limit for detaching ran out" if expired else ""
    problems = []
    latest = {}  # (thread, session) -> (effect, status) of the latest detach T3 recorded for that binding
    for effect, (status, thread, session) in seen["effects"].items():
        latest[(thread, session)] = (effect, status)
    mine = {**unanswered, **ours}
    for (thread, session), (effect, status) in sorted(latest.items()):
        which = f"T3's detach of session {session} from thread {thread}" if effect in mine else \
            f"an earlier detach of session {session} from thread {thread}"
        if status == "failed":
            problems.append(f"{which} failed")
        elif status != "succeeded":
            problems.append(f"{which} is still {status}{late}")
    for effect, (thread, session) in sorted(mine.items()):
        if effect in seen["effects"]:
            continue  # Reported above by the status T3 recorded.
        if effect in unanswered:
            problems.append(f"T3 did not confirm the detach of session {session} from thread {thread} in time; it "
                            f"may still be under way{late}")
        elif expired:
            problems.append(f"T3's detach of session {session} from thread {thread} was dispatched but not seen to "
                            f"finish{late}")
        else:
            problems.append(f"T3 recorded no detach of session {session} from thread {thread}")
    dispatched = set(mine.values())
    for (thread, session), status in sorted(seen["live"].items()):
        if (thread, session) in odd:
            continue
        if expired and (thread, session) in dispatched:
            continue  # Read before this call dispatched its detach, which is reported above.
        problems.append(f"thread {thread} is still attached to session {session} ({status}){late}")
    for thread, session in sorted(odd):
        problems.append(f"thread {thread!r} is attached to session {session!r}, an ID T3 would not take as it is "
                        "(blank, padded with whitespace or not valid Unicode), so it was not detached")
    if expired and not problems:
        problems.append(f"the {wait:g}-second limit for detaching ran out before T3's sessions could be checked")
    return problems


def settle(instance, home, budget, seen):
    """Wait, within `budget`, for every detach effect recorded for a session of `instance` to finish; the last
    effects read are kept in `seen`. Raises Expired when the budget is spent first."""
    while True:
        seen["effects"] = detach_effects(instance, home)
        if not any(status in UNFINISHED for status, _, _ in seen["effects"].values()):
            return
        budget.sleep(POLL)
