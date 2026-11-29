"""The end-to-end test's release and log checks (tests/native_e2e/checks.py), with synthetic evidence only.

Each check must pass only for complete evidence and fail for a failed command, a missing, duplicate or extra row,
a run that is deleted but not retired, an unconfirmed deletion, missing logs and every forbidden log condition.
"""
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parent / "native_e2e"
sys.path.insert(0, str(HARNESS))
import checks  # noqa: E402

VMS = ["bx_simaaaa", "bx_simbbbb"]


def row(vm, state="deleted", retirement="retired", deletion="deleted:bdop_1"):
    return "\t".join([vm, state, "boat-" + vm, "codex", "gpt-6.2-astra", "low", "-", retirement, deletion])


GOOD = "\n".join(row(vm) for vm in VMS) + "\n"
RELAY = ("2026-11-29T10:00:00 relay ready\n"
         "2026-11-29T10:00:00 reverse forward started: VM 127.0.0.1:47001 -> relay\n"
         "2026-11-29T10:00:01 reverse forward ready: VM 127.0.0.1:47001 -> relay\n"
         "2026-11-29T10:00:09 delivered secret file 0123456789abcdef0123456789abcdef to bx_simaaaa\n"
         "2026-11-29T10:00:30 relay stopped\n")


class ReleasedTests(unittest.TestCase):
    def test_every_run_deleted_retired_and_confirmed_passes(self):
        self.assertEqual(checks.released(GOOD, 0, VMS), [])

    def test_a_failed_list_command_fails_even_with_good_output(self):
        self.assertEqual(checks.released(GOOD, 1, VMS), ["boat-worker list exited with status 1"])
        self.assertTrue(checks.released("", 1, VMS))
        self.assertTrue(checks.released(None, 0, VMS))

    def test_a_missing_row_of_either_run_fails(self):
        for missing in VMS:
            with self.subTest(missing=missing):
                text = "\n".join(row(vm) for vm in VMS if vm != missing)
                self.assertEqual(checks.released(text, 0, VMS), [f"{missing}: no row"])
        self.assertEqual(len(checks.released("", 0, VMS)), 2)
        self.assertTrue(checks.released(GOOD, 0, []))

    def test_a_deleted_run_that_is_not_retired_fails(self):
        for retirement in ("retirement-failed", "-", ""):
            with self.subTest(retirement=retirement):
                text = row(VMS[0], retirement=retirement) + "\n" + row(VMS[1])
                self.assertEqual(checks.released(text, 0, VMS),
                                 [f"{VMS[0]}: retirement {retirement}, not retired"])

    def test_a_run_not_deleted_or_without_a_confirmed_deletion_fails(self):
        for change in ({"state": "ended"}, {"state": "active"}, {"deletion": "deletion-pending"},
                       {"deletion": "deletion-requested"}, {"deletion": "deleted:"}, {"deletion": "-"}):
            with self.subTest(change=change):
                text = row(VMS[0], **change) + "\n" + row(VMS[1])
                self.assertEqual(len(checks.released(text, 0, VMS)), 1)

    def test_duplicate_extra_and_malformed_rows_fail(self):
        self.assertEqual(checks.released(GOOD + row(VMS[0]), 0, VMS), [f"{VMS[0]}: 2 rows"])
        self.assertEqual(checks.released(GOOD + row("bx_other"), 0, VMS), ["bx_other: a run the test did not start"])
        self.assertTrue(checks.released(GOOD + "bx_simaaaa deleted retired\n", 0, VMS))


class LogTests(unittest.TestCase):
    def test_a_clean_relay_log_passes(self):
        self.assertEqual(checks.relay_log(RELAY), [])

    def test_every_forbidden_relay_log_condition_fails(self):
        for bad in (RELAY + "x reverse forward refused: Boat reported other ports than the run's; relay stops\n",
                    RELAY + "x reverse forward exited with status 1; restarting\n"
                            "x reverse forward started: VM 127.0.0.1:47001 -> relay\n",
                    RELAY.replace("reverse forward ready", "reverse forward pending"),
                    RELAY + "x Authorization: Bearer t3b_" + "A" * 43 + "\n",
                    RELAY + "x session t3s_" + "B" * 32 + "\n", "", None):
            with self.subTest(bad=bad and bad[len(RELAY) - 20:]):
                self.assertTrue(checks.relay_log(bad))

    def test_absent_fails_on_any_forbidden_string_and_on_missing_evidence(self):
        self.assertEqual(checks.absent("agent ready\nbx_a created\n", ["address in use"]), [])
        self.assertEqual(checks.absent("bx_a forward 47001 refused: address in use\n", ["address in use"]),
                         ["forbidden: 'address in use' appears 1 times"])
        self.assertEqual(checks.absent(None, ["address in use"]), ["no log to check"])
        self.assertEqual(checks.absent("x", []), ["no forbidden strings given"])



class MutationTests(unittest.TestCase):
    """The negative-control inputs must be exactly the real evidence with one change to the first run's row."""
    REAL = GOOD.encode()
    FIRST, OTHER = VMS

    def lines(self, vm=None, retirement=None):
        return [row(v, retirement=retirement or "retired") if v == vm else row(v) for v in VMS]

    def missing(self, vm):
        return "".join(line + "\n" for line, v in zip(self.lines(), VMS) if v != vm).encode()

    def unretired(self, vm):
        return "".join(line + "\n" for line in self.lines(vm, "retirement-failed")).encode()

    def test_the_exact_change_to_the_first_run_passes(self):
        self.assertEqual(checks.mutation("missing-row", self.REAL, self.missing(self.FIRST), self.FIRST), [])
        self.assertEqual(checks.mutation("unretired", self.REAL, self.unretired(self.FIRST), self.FIRST), [])

    def test_the_change_to_another_run_no_change_or_an_extra_edit_fails(self):
        for kind, make in (("missing-row", self.missing), ("unretired", self.unretired)):
            exact = make(self.FIRST)
            for label, broken in (("other VM", make(self.OTHER)), ("unchanged", self.REAL),
                                  ("extra line", exact + row("bx_simcccc").encode() + b"\n"),
                                  ("other row edited", exact.replace(b"gpt-6.2-astra", b"gpt-6.2-luna")
                                   if kind == "unretired" else exact.replace(b"low", b"high")),
                                  ("trailing space", exact.rstrip(b"\n") + b" \n"),
                                  ("no final newline", exact.rstrip(b"\n")),
                                  ("CRLF", exact.replace(b"\n", b"\r\n")), ("empty", b""), ("missing", None)):
                with self.subTest(kind=kind, broken=label):
                    self.assertTrue(checks.mutation(kind, self.REAL, broken, self.FIRST))
        both = "".join(row(v, retirement="retirement-failed") + "\n" for v in VMS).encode()
        self.assertTrue(checks.mutation("unretired", self.REAL, both, self.FIRST))
        self.assertTrue(checks.mutation("missing-row", self.REAL, b"", self.FIRST))

    def test_real_evidence_without_exactly_one_retired_row_of_the_vm_fails(self):
        for real in (self.missing(self.FIRST), self.REAL + row(self.FIRST).encode() + b"\n", None):
            with self.subTest(real=real):
                self.assertTrue(checks.mutation("missing-row", real, self.missing(self.FIRST), self.FIRST))
        unretired = self.unretired(self.FIRST)
        self.assertTrue(checks.mutation("unretired", unretired, unretired, self.FIRST))
        self.assertTrue(checks.mutation("swap", self.REAL, self.missing(self.FIRST), self.FIRST))

    def test_the_command_reports_the_comparison_by_its_exit_status_also_under_pipefail(self):
        with tempfile.TemporaryDirectory() as folder:
            real, exact, other = (Path(folder) / name for name in ("real", "exact", "other"))
            real.write_bytes(self.REAL)
            exact.write_bytes(self.missing(self.FIRST))
            other.write_bytes(self.missing(self.OTHER))
            command = [sys.executable, str(HARNESS / "checks.py"), "mutation", "missing-row", str(real)]
            for broken, status in ((exact, 0), (other, 1), (real, 1)):
                with self.subTest(broken=broken.name):
                    script = 'set -euo pipefail; "$@" | cat >/dev/null'  # A pipeline must not hide the status.
                    result = subprocess.run(["bash", "-c", script, "bash", *command, str(broken), self.FIRST],
                                            capture_output=True, timeout=30)
                    self.assertEqual(result.returncode, status, result.stderr)
            result = subprocess.run([*command, str(exact)], capture_output=True, timeout=30)
            self.assertEqual(result.returncode, 2)  # No VM given.

TITLES = ["e2e-codex-worker", "e2e-claude-worker"]
DELEGATED = ('{"structuredContent": {"childThreadId": "%s", "status": "running"}}')


def started(title, vm="bx_sim1", status=0):
    return f"10:00:01 boat-worker start {title} vm {vm} exit {status}\n"


def delegated(title, child="thread-1"):
    return f"10:00:02 delegate_task {title} " + DELEGATED % child + "\n"


class StartupTests(unittest.TestCase):
    """The wait for the workers' delegations ends at once when a start or a delegation failed."""

    def test_every_worker_delegated_with_its_child_thread_is_delegated(self):
        text = started(TITLES[0]) + started(TITLES[1], "bx_sim2") + delegated(TITLES[0]) + delegated(TITLES[1])
        self.assertEqual(checks.startup(text, TITLES), ("delegated", []))

    def test_a_start_that_exits_non_zero_fails_at_once_even_while_the_other_still_starts(self):
        for status in (1, 2, 124, -9):
            with self.subTest(status=status):
                state, problems = checks.startup(started(TITLES[1], status=status), TITLES)
                self.assertEqual(state, "failed")
                self.assertEqual(problems, [f"{TITLES[1]}: boat-worker start exited with status {status}"])

    def test_a_delegation_without_a_child_thread_fails(self):
        text = started(TITLES[0]) + f'10:00:02 delegate_task {TITLES[0]} {{"error": "Exception()"}}\n'
        self.assertEqual(checks.startup(text, TITLES),
                         ("failed", [f"{TITLES[0]}: delegate_task returned no child thread"]))

    def test_nothing_yet_or_only_part_is_still_starting(self):
        for text in (None, "", started(TITLES[0]), started(TITLES[0]) + delegated(TITLES[0]),
                     started(TITLES[0]) + started(TITLES[1]) + delegated(TITLES[0])):
            with self.subTest(text=text):
                self.assertEqual(checks.startup(text, TITLES), ("starting", []))
        self.assertEqual(checks.startup("", []), ("failed", ["no expected workers"]))

    def test_the_command_exits_0_delegated_1_failed_3_starting(self):
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "stub-lead.log"
            command = [sys.executable, str(HARNESS / "checks.py"), "startup", str(log), *TITLES]
            for text, status in ((started(TITLES[0]), 3), (started(TITLES[0], status=1), 1),
                                 (started(TITLES[0]) + started(TITLES[1]) + delegated(TITLES[0])
                                  + delegated(TITLES[1]), 0)):
                log.write_text(text)
                with self.subTest(status=status):
                    self.assertEqual(subprocess.run(command, capture_output=True, timeout=30).returncode, status)
            log.unlink()
            self.assertEqual(subprocess.run(command, capture_output=True, timeout=30).returncode, 3)


class CommandTests(unittest.TestCase):
    def run_checks(self, *args):
        return subprocess.run([sys.executable, str(HARNESS / "checks.py"), *args], capture_output=True, text=True,
                              timeout=30)

    def test_the_command_exits_0_only_for_complete_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            good, relay = Path(folder) / "list.txt", Path(folder) / "relay.log"
            good.write_text(GOOD)
            relay.write_text(RELAY)
            self.assertEqual(self.run_checks("released", str(good), "0", *VMS).returncode, 0)
            self.assertEqual(self.run_checks("relay-log", str(relay)).returncode, 0)
            self.assertEqual(self.run_checks("absent", str(relay), "address in use").returncode, 0)
            failed = self.run_checks("released", str(good), "1", *VMS)
            self.assertEqual(failed.returncode, 1)
            self.assertIn("problem: boat-worker list exited with status 1", failed.stdout)
            self.assertEqual(self.run_checks("released", str(good), "0", VMS[0]).returncode, 1)
            missing = str(Path(folder) / "none")
            self.assertEqual(self.run_checks("released", missing, "0", *VMS).returncode, 1)
            self.assertEqual(self.run_checks("relay-log", missing).returncode, 1)
            self.assertEqual(self.run_checks("absent", missing, "address in use").returncode, 1)
            self.assertEqual(self.run_checks("released", str(good), "x", *VMS).returncode, 2)
            self.assertEqual(self.run_checks("unknown").returncode, 2)


if __name__ == "__main__":
    unittest.main()
