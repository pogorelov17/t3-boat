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
                                                   worker was delegated to its child thread, 1 as soon as a start
                                                   exited non-zero or a delegation came back without a child thread
                                                   (no delegation can follow), and 3 while they are still starting
"""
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


STARTED = re.compile(r"\S+ boat-worker start (\S+) vm \S+ exit (-?\d+)")
DELEGATED = re.compile(r"\S+ delegate_task (\S+) (.*)")


def startup(text, titles):
    """(state, problems) of the workers' startup from the stub lead's log: "delegated" once every title was
    delegated to a child thread, "failed" as soon as one cannot be (its start exited non-zero, or its delegation
    returned no child thread), else "starting". Missing log text is "starting": the stub has logged nothing yet."""
    if not titles:
        return "failed", ["no expected workers"]
    exits, delegations = {}, {}
    for line in (text or "").splitlines():
        if match := STARTED.fullmatch(line):
            exits[match[1]] = int(match[2])
        elif match := DELEGATED.fullmatch(line):
            delegations[match[1]] = "childThreadId" in match[2]
    problems = []
    for title in titles:
        if exits.get(title, 0) != 0:
            problems.append(f"{title}: boat-worker start exited with status {exits[title]}")
        elif delegations.get(title) is False:
            problems.append(f"{title}: delegate_task returned no child thread")
    if problems:
        return "failed", problems
    return ("delegated" if all(delegations.get(title) for title in titles) else "starting"), []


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
