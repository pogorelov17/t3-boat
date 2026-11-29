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


def read(path):
    try:
        with open(path, encoding="utf-8", errors="replace") as handle:
            return handle.read()
    except OSError:
        return None


def main(argv):
    if len(argv) >= 3 and argv[0] == "released":
        try:
            status = int(argv[2])
        except ValueError:
            return 2
        problems = released(read(argv[1]), status, argv[3:])
    elif len(argv) == 2 and argv[0] == "relay-log":
        problems = relay_log(read(argv[1]))
    elif len(argv) >= 2 and argv[0] == "absent":
        problems = absent(read(argv[1]), argv[2:])
    else:
        print(__doc__, file=sys.stderr)
        return 2
    for problem in problems:
        print("problem:", problem)
    print(("NOT VERIFIED " if problems else "VERIFIED ") + " ".join(argv[:2]))
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
