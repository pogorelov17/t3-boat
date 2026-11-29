#!/usr/bin/env python3
"""Fail-closed checks of the end-to-end test's release evidence (test harness only).

Each check prints one line per problem and exits 1 when there is any, 2 on a usage error, and 0 only when the
evidence is complete. Missing or unreadable evidence is a problem, never a pass. The rules are pure functions,
unit-tested with synthetic evidence (tests/test_e2e_checks.py), and run.sh also runs them against deliberately
broken copies of the real evidence (negative controls), which must fail.

  checks.py released LIST_FILE EXIT_STATUS VM...   `boat-worker list` output and its exit status: exactly one
                                                   row per VM, each deleted, retired and with a confirmed deletion,
                                                   and no other run
  checks.py relay-log LOG_FILE                     one reverse forward started and ready, none refused, and no
                                                   credential in the log
  checks.py absent FILE PATTERN...                 the file exists and contains none of the fixed strings
  checks.py mutation KIND REAL BROKEN VM          BROKEN is byte for byte REAL with exactly one change to VM's
                                                   row: KIND missing-row (the row removed) or unretired (its
                                                   retirement `retired` made `retirement-failed`); used to vet the
                                                   negative controls' inputs
  checks.py startup STUB_LOG TITLE...              the stub lead's log of the workers' startup: exits 0 once every
                                                   worker was delegated to its own child thread, 1 as soon as a
                                                   start exited non-zero or a delegation's structured result is an
                                                   error or names no valid child thread (no delegation can follow),
                                                   and 3 while they are still starting
  checks.py children STUB_LOG TITLE...             from the same parse, one `TITLE CHILD VM` line per worker once
                                                   all are delegated; exits 1, printing none, otherwise
  checks.py scratch-parent STUB_LOG                 the one successful structured `t3_thread_launch` result from
                                                   the bootstrap lead; prints only its scratch thread id
  checks.py threads VIEWS SPEC                     threads.mjs's view of each thread SPEC names ({THREAD: {title,
                                                   banner, reply}}): the error banner T3's client derives is
                                                   shown exactly when `banner` is true (and a clean thread has no
                                                   errored session of its instance), and an assistant message
                                                   still holds `reply`
  checks.py detached SESSIONS INSTANCE THREAD...   sessions.py's evidence: no live binding of INSTANCE is left,
                                                   every detach effect of its sessions succeeded, each THREAD has
                                                   one, and two or more THREADs were detached from one shared
                                                   session
  checks.py once SESSIONS INSTANCE THREAD EFFECT   THREAD's only detach effect among INSTANCE's sessions is EFFECT,
                                                   and it succeeded (a detach dispatched earlier was awaited, not
                                                   dispatched again)
  checks.py untouched BEFORE AFTER INSTANCE...     each INSTANCE kept exactly the bindings and detach effects it
                                                   had, and at least one of them had a binding to keep
"""
import json
import re
import sys

COLUMNS = ("vm", "state", "instance", "provider", "model", "effort", "role", "retirement", "deletion")
DELETED = re.compile(r"deleted:bdop_[A-Za-z0-9]+")
# What a relay log must never hold: a header, a relay credential or an MCP session ID of the relay.
CREDENTIALS = ("Bearer ", "Authorization", "t3b_", "t3s_")


def released(text, status, vms):
    """Problems with the `boat-worker list` evidence that every run in `vms` is fully released."""
    problems = []
    if status != 0:
        problems.append(f"boat-worker list exited with status {status}")
    if text is None:
        return problems + ["no boat-worker list output"]
    if not vms:
        problems.append("no expected runs")
    rows = {}
    for line in text.splitlines():
        if not line.strip():
            continue
        columns = line.split("\t")
        if len(columns) != len(COLUMNS):
            problems.append(f"malformed row: {line!r}")
            continue
        rows.setdefault(columns[0], []).append(dict(zip(COLUMNS, columns)))
    for vm in vms:
        found = rows.get(vm, [])
        if len(found) != 1:
            problems.append(f"{vm}: {'no row' if not found else f'{len(found)} rows'}")
            continue
        (row,) = found
        if row["state"] != "deleted":
            problems.append(f"{vm}: state {row['state']}, not deleted")
        if row["retirement"] != "retired":
            problems.append(f"{vm}: retirement {row['retirement']}, not retired")
        if not DELETED.fullmatch(row["deletion"]):
            problems.append(f"{vm}: deletion {row['deletion']}, not a confirmed deletion")
    for vm in sorted(set(rows) - set(vms)):
        problems.append(f"{vm}: a run the test did not start")
    return problems


def relay_log(text):
    """Problems with one run's relay log."""
    if text is None:
        return ["no relay log"]
    problems = []
    for event in ("reverse forward started", "reverse forward ready"):
        count = text.count(event)
        if count != 1:
            problems.append(f"{count} '{event}' events, expected exactly 1")
    problems += absent(text, ["reverse forward refused", *CREDENTIALS])
    return problems


def absent(text, patterns):
    """Problems for each forbidden fixed string found in `text`; missing text is a problem too."""
    if text is None:
        return ["no log to check"]
    if not patterns:
        return ["no forbidden strings given"]
    return [f"forbidden: {pattern!r} appears {text.count(pattern)} times" for pattern in patterns if pattern in text]


MUTATIONS = ("missing-row", "unretired")


def mutation(kind, real, broken, vm):
    """Problems unless `broken` (bytes) is exactly `real` (bytes) with the one change `kind` made to the single row
    of `vm`. The expected bytes are computed here and compared whole, so the change on another run's row, no
    change at all, or any additional edit (a line, a byte, a line ending) is a problem."""
    if kind not in MUTATIONS:
        return [f"unknown mutation {kind!r}"]
    if real is None or broken is None:
        return ["missing real evidence" if real is None else "missing broken copy"]
    lines = real.split(b"\n")
    rows = [index for index, line in enumerate(lines) if line.split(b"\t")[0] == vm.encode()]
    if len(rows) != 1:
        return [f"{vm}: {len(rows)} rows in the real evidence, expected exactly 1"]
    (index,) = rows
    if kind == "missing-row":
        expected = lines[:index] + lines[index + 1:]
    else:
        columns = lines[index].split(b"\t")
        if len(columns) != len(COLUMNS) or columns[COLUMNS.index("retirement")] != b"retired":
            return [f"{vm}: its real row is not a retired row of {len(COLUMNS)} columns"]
        columns[COLUMNS.index("retirement")] = b"retirement-failed"
        expected = lines[:index] + [b"\t".join(columns)] + lines[index + 1:]
    expected = b"\n".join(expected)
    if broken != expected:
        what = "is the unchanged real evidence" if broken == real else "differs from it in more or other ways"
        return [f"the broken copy {what}, not exactly the {kind} change to {vm}'s row"]
    return []


STARTED = re.compile(r"\S+ boat-worker start (\S+) vm (\S+) exit (-?\d+)")
DELEGATED = re.compile(r"\S+ delegate_task (\S+) (.*)")
LAUNCHED = re.compile(r"\S+ t3_thread_launch (.*)")
VM_ID = re.compile(r"bx_[A-Za-z0-9]+")
# A child thread ID as T3 0.1.11 hands it out (`thread:delegated-task:command%3Amcp%3A...`): one word of URL-safe
# and percent-encoded characters, so `read title child vm` and the UI's URL take it as it is.
CHILD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:%-]{0,511}")


def child_thread(logged):
    """(child thread ID, problem) of one delegation, from the stub lead's logged JSON-RPC response of T3's
    `delegate_task`, parsed whole. Only a result T3 explicitly marked as no error (`isError` false) whose
    `structuredContent` object names a valid `childThreadId` gives a child; anything else is a problem, whatever
    the response's text, error message or prompt says."""
    try:
        message = json.loads(logged)
    except ValueError:
        return None, "its logged response is not JSON"
    if not isinstance(message, dict):
        return None, "its logged response is not a JSON object"
    if "stubException" in message:
        return None, "the call raised in the stub lead"
    if "error" in message:
        return None, "T3 answered with a JSON-RPC error"
    result = message.get("result")
    if not isinstance(result, dict):
        return None, "its response has no result object"
    if result.get("isError") is True:
        return None, "T3 reported an error (isError true)"
    if result.get("isError") is not False:
        return None, "its result does not say isError false"
    structured = result.get("structuredContent")
    if not isinstance(structured, dict):
        return None, "its result has no structuredContent object"
    child = structured.get("childThreadId")
    if not isinstance(child, str) or not CHILD_ID.fullmatch(child):
        return None, "its structuredContent has no valid childThreadId"
    return child, None


def scratch_parent(text):
    """(thread id, problems) from exactly one complete, successful structured `t3_thread_launch` log line."""
    complete = (text or "").split("\n")[:-1]
    launched = [match[1] for line in complete if (match := LAUNCHED.fullmatch(line))]
    if len(launched) != 1:
        return None, [f"{len(launched)} scratch parent launch results, expected one"]
    try:
        message = json.loads(launched[0])
    except ValueError:
        return None, ["the scratch parent launch response is not JSON"]
    if not isinstance(message, dict) or "error" in message:
        return None, ["the scratch parent launch has no successful JSON-RPC response"]
    result = message.get("result")
    if not isinstance(result, dict) or result.get("isError") is not False:
        return None, ["T3 did not mark the scratch parent launch successful"]
    structured = result.get("structuredContent")
    thread = structured.get("threadId") if isinstance(structured, dict) else None
    if not isinstance(thread, str) or not CHILD_ID.fullmatch(thread):
        return None, ["the scratch parent launch has no valid structured threadId"]
    return thread, []


def parse_startup(text, titles):
    """(state, problems, children) of the workers' startup from the stub lead's log. `children` lists
    (title, child, vm) per title once every title is delegated, else it is empty. Only complete lines count: a last
    line without its newline is still being written. Every start and delegation in the log must be one the test
    intended, once each, with distinct child threads."""
    if not titles:
        return "failed", ["no expected workers"], []
    complete = (text or "").split("\n")[:-1]
    starts, delegations, problems = {}, {}, []
    for line in complete:
        if match := STARTED.fullmatch(line):
            starts.setdefault(match[1], []).append((match[2], int(match[3])))
        elif match := DELEGATED.fullmatch(line):
            delegations.setdefault(match[1], []).append(match[2])
    for title in sorted(set(starts) - set(titles)):
        problems.append(f"{title}: a start the test did not intend")
    for title in sorted(set(delegations) - set(titles)):
        problems.append(f"{title}: a delegation the test did not intend")
    children = {}
    for title in titles:
        started, results = starts.get(title, []), delegations.get(title, [])
        if len(started) > 1:
            problems.append(f"{title}: {len(started)} boat-worker start results, expected one")
            continue
        if started and started[0][1] != 0:
            problems.append(f"{title}: boat-worker start exited with status {started[0][1]}")
            continue
        if started and not VM_ID.fullmatch(started[0][0]):
            problems.append(f"{title}: its start succeeded but named no Boat VM ID")
            continue
        if len(results) > 1:
            problems.append(f"{title}: {len(results)} delegate_task results, expected one")
            continue
        if results and not started:
            problems.append(f"{title}: delegated without a logged start")
            continue
        if results:
            child, problem = child_thread(results[0])
            if problem:
                problems.append(f"{title}: delegate_task: {problem}")
                continue
            children[title] = (title, child, started[0][0])
    owners = {}
    for title, child, _ in children.values():
        owners.setdefault(child, []).append(title)
    for child, owned in owners.items():
        if len(owned) > 1:
            problems.append(f"{', '.join(owned)}: the same child thread {child}")
    if problems:
        return "failed", problems, []
    if all(title in children for title in titles):
        return "delegated", [], [children[title] for title in titles]
    return "starting", [], []


def startup(text, titles):
    """(state, problems) of the workers' startup (parse_startup): "delegated" once every title was delegated to its
    own child thread, "failed" as soon as one cannot be (its start exited non-zero, its delegation's result is an
    error or names no child thread, or the log holds an unintended or repeated start or delegation), else
    "starting". Missing log text is "starting": the stub has logged nothing yet."""
    state, problems, _ = parse_startup(text, titles)
    return state, problems


def children(text, titles):
    """(children, problems): the (title, child, vm) of every title, from the same parse as startup(), so the run's
    later steps use exactly the child threads the startup check accepted; empty, with problems, unless delegated."""
    state, problems, found = parse_startup(text, titles)
    if state != "delegated":
        return [], problems or [f"the workers' startup is {state}, not delegated"]
    return found, []


SETTLED = ("stopped", "error")


def thread_view(view, expect):
    """Problems with what one thread shows once its run is released (threads.mjs summary): its error banner must
    be shown exactly when `expect["banner"]` is true; a thread that must be clean also has no errored session of its
    own instance; and some assistant message must still hold `expect["reply"]` (its transcript is kept)."""
    if not isinstance(expect, dict) or not isinstance(expect.get("reply"), str) or not expect["reply"] \
            or not isinstance(expect.get("banner"), bool):
        return ["an expectation without its banner and reply"]
    if not isinstance(view, dict) or "error" in view:
        return ["no view of the thread"]
    problems = []
    banner = view.get("banner")
    if expect["banner"] and not banner:
        problems.append("shows no error banner, but its provider exited unexpectedly")
    if not expect["banner"]:
        if banner:
            problems.append(f"shows the error banner {str(banner)[:200]!r}")
        for session in view.get("sessions") or []:
            if session.get("providerInstanceId") == view.get("instance") and session.get("status") == "error":
                problems.append(f"its session {session.get('id')} of {view.get('instance')} is in error")
    if not any(expect["reply"] in str(text) for text in view.get("assistant") or []):
        problems.append(f"no assistant message holds {expect['reply']!r}")
    return problems


def detached(evidence, instance, threads):
    """Problems with sessions.py's evidence that a released run's threads were detached before its processes
    ended: no live binding of `instance` is left, every detach effect of its sessions succeeded, every thread in
    `threads` has a succeeded one, and two or more threads were detached from one session they shared."""
    record = (evidence or {}).get(instance) if isinstance(evidence, dict) else None
    if not isinstance(record, dict):
        return [f"{instance}: no evidence"]
    if not threads:
        return ["no threads expected"]
    problems = [f"{instance}: thread {thread} is still bound to session {session} ({status})"
                for thread, session, status in record.get("bindings", []) if status not in SETTLED]
    sessions = {}
    for effect, status, thread, session in record.get("effects", []):
        if status != "succeeded":
            problems.append(f"{instance}: detach effect {effect} is {status}")
        else:
            sessions.setdefault(thread, set()).add(session)
    for thread in threads:
        if thread not in sessions:
            problems.append(f"{instance}: thread {thread} has no succeeded detach")
    if len(threads) > 1 and not problems and not set.intersection(*(sessions[thread] for thread in threads)):
        problems.append(f"{instance}: threads {', '.join(threads)} were not detached from one shared session")
    return problems


def once(evidence, instance, thread, effect):
    """Problems unless `thread`'s only detach effect among `instance`'s sessions is `effect`, succeeded."""
    record = (evidence or {}).get(instance) if isinstance(evidence, dict) else None
    if not isinstance(record, dict):
        return [f"{instance}: no evidence"]
    mine = [(e, status) for e, status, t, _ in record.get("effects", []) if t == thread]
    if mine != [(effect, "succeeded")]:
        return [f"{instance}: thread {thread} has the detach effects {mine}, not only {effect} succeeded"]
    return []


def untouched(before, after, instances):
    """Problems unless each instance kept exactly the bindings and the detach effects (with their statuses) it had
    before, so nothing detached any of its threads meanwhile; at least one of them must have had a binding, or
    nothing shows that anything was left alone. (T3 itself may have detached a thread earlier, for example when a
    delegated task's run was released; that effect is then part of what was there before.)"""
    if not instances:
        return ["no instances expected"]
    problems = []
    if not any(isinstance(before, dict) and isinstance(before.get(i), dict) and before[i].get("bindings")
               for i in instances):
        problems.append("no instance had a binding before, so nothing shows that one was left alone")
    for instance in instances:
        old = (before or {}).get(instance) if isinstance(before, dict) else None
        new = (after or {}).get(instance) if isinstance(after, dict) else None
        if not isinstance(old, dict) or not isinstance(new, dict):
            problems.append(f"{instance}: no evidence")
            continue
        if old.get("bindings") != new.get("bindings"):
            problems.append(f"{instance}: its bindings changed from {old.get('bindings')} to {new.get('bindings')}")
        if old.get("effects") != new.get("effects"):
            problems.append(f"{instance}: its detach effects changed from {old.get('effects')} to "
                            f"{new.get('effects')}")
    return problems


def read_json(path):
    text = read(path)
    try:
        return None if text is None else json.loads(text)
    except ValueError:
        return None


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def read_bytes(path):
    try:
        with open(path, "rb") as handle:
            return handle.read()
    except OSError:
        return None


def main(argv):
    if len(argv) == 5 and argv[0] == "mutation":
        problems = mutation(argv[1], read_bytes(argv[2]), read_bytes(argv[3]), argv[4])
        if problems and problems[0].startswith("unknown mutation"):
            print(__doc__, file=sys.stderr)
            return 2
    elif len(argv) >= 3 and argv[0] == "released":
        try:
            status = int(argv[2])
        except ValueError:
            return 2
        problems = released(read(argv[1]), status, argv[3:])
    elif len(argv) == 2 and argv[0] == "relay-log":
        problems = relay_log(read(argv[1]))
    elif len(argv) >= 2 and argv[0] == "absent":
        problems = absent(read(argv[1]), argv[2:])
    elif len(argv) == 3 and argv[0] == "threads":
        views, spec = read_json(argv[1]), read_json(argv[2])
        if not isinstance(spec, dict) or not spec:
            problems = ["no expectations"]
        else:
            problems = [f"{expect.get('title', thread) if isinstance(expect, dict) else thread}: {problem}"
                        for thread, expect in spec.items()
                        for problem in thread_view((views or {}).get(thread) if isinstance(views, dict) else None,
                                                   expect)]
    elif len(argv) >= 3 and argv[0] == "detached":
        problems = detached(read_json(argv[1]), argv[2], argv[3:])
    elif len(argv) == 5 and argv[0] == "once":
        problems = once(read_json(argv[1]), *argv[2:])
    elif len(argv) >= 3 and argv[0] == "untouched":
        problems = untouched(read_json(argv[1]), read_json(argv[2]), argv[3:])
    elif len(argv) >= 2 and argv[0] == "children":
        found, problems = children(read(argv[1]), argv[2:])
        for problem in problems:
            print("problem:", problem)
        for row in found:
            print(*row)
        return 1 if problems else 0
    elif len(argv) == 2 and argv[0] == "scratch-parent":
        thread, problems = scratch_parent(read(argv[1]))
        for problem in problems:
            print("problem:", problem)
        if thread is not None:
            print(thread)
        return 1 if problems else 0
    elif len(argv) >= 2 and argv[0] == "startup":
        state, problems = startup(read(argv[1]), argv[2:])
        for problem in problems:
            print("problem:", problem)
        print(state.upper(), " ".join(argv[2:]))
        return {"delegated": 0, "failed": 1}.get(state, 3)
    else:
        print(__doc__, file=sys.stderr)
        return 2
    for problem in problems:
        print("problem:", problem)
    print(("NOT VERIFIED " if problems else "VERIFIED ") + " ".join(argv[:2]))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
