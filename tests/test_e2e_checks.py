"""The end-to-end test's release and log checks (tests/native_e2e/checks.py), with synthetic evidence only.

Each check must pass only for complete evidence and fail for a failed command, a missing, duplicate or extra row,
a run that is deleted but not retired, an unconfirmed deletion, missing logs and every forbidden log condition.
"""
import json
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
NO_CHILD = "No childThreadId was returned"


def response(child="thread-1", is_error=False, **fields):
    """A synthetic JSON-RPC response of T3's delegate_task, as the stub lead logs it."""
    result = {"content": [{"type": "text", "text": json.dumps({"childThreadId": child, "status": "running"})}],
              "structuredContent": {"childThreadId": child, "status": "running"}, "isError": is_error}
    result.update(fields)
    return {"jsonrpc": "2.0", "id": 3, "result": result}


def started(title, vm="bx_sim1", status=0):
    return f"10:00:01 boat-worker start {title} vm {vm} exit {status}\n"


def delegated(title, child="thread-1", logged=None):
    logged = json.dumps(response(child)) if logged is None else logged
    return f"10:00:02 delegate_task {title} {logged if isinstance(logged, str) else json.dumps(logged)}\n"


def launched(thread="thread-scratch-1", is_error=False, **fields):
    result = {"content": [{"type": "text", "text": "scratch thread launched"}],
              "structuredContent": {"threadId": thread, "status": "running"}, "isError": is_error}
    result.update(fields)
    return "10:00:00 t3_thread_launch " + json.dumps({"jsonrpc": "2.0", "id": 2, "result": result}) + "\n"


def both(first="thread-1", second="thread-2"):
    return (started(TITLES[0]) + started(TITLES[1], "bx_sim2") + delegated(TITLES[0], first)
            + delegated(TITLES[1], second))


class StartupTests(unittest.TestCase):
    """The workers' startup is decided from each delegation's structured result, parsed whole: a child thread counts
    only from a non-error result's structuredContent, never from a substring of a message, an error or a prompt.
    The wait ends at once when a start or a delegation failed."""

    def test_every_worker_delegated_to_its_own_child_thread_is_delegated(self):
        self.assertEqual(checks.startup(both(), TITLES), ("delegated", []))
        # T3 0.1.11's own form of a child thread ID: percent-encoded and longer than a UUID (synthetic values).
        real_form = ["thread:delegated-task:command%3Amcp%3A00000000-0000-4000-8000-00000000000" + str(n)
                     + "%3Adelegate-task%3Astub-" + title for n, title in enumerate(TITLES)]
        self.assertEqual(checks.children(both(*real_form), TITLES),
                         ([(TITLES[0], real_form[0], "bx_sim1"), (TITLES[1], real_form[1], "bx_sim2")], []))
        self.assertEqual(checks.children(both(), TITLES),
                         ([(TITLES[0], "thread-1", "bx_sim1"), (TITLES[1], "thread-2", "bx_sim2")], []))

    def test_a_child_thread_in_a_result_t3_marked_as_an_error_fails_at_once(self):
        # The regression: a valid-looking child next to isError true and T3's own "no child" text.
        error = response("thread-1", is_error=True, content=[{"type": "text", "text": NO_CHILD}])
        text = started(TITLES[0]) + started(TITLES[1], "bx_sim2") + delegated(TITLES[0], logged=error)
        state, problems = checks.startup(text, TITLES)
        self.assertEqual(state, "failed")
        self.assertEqual(problems, [f"{TITLES[0]}: delegate_task: T3 reported an error (isError true)"])
        self.assertEqual(checks.children(text + delegated(TITLES[1], "thread-2"), TITLES)[0], [])

    def test_a_delegation_whose_result_has_no_usable_child_thread_fails(self):
        def result(**fields):
            return dict(response(), result=dict(response()["result"], **fields))

        broken = {
            "an error flag that is not a boolean": result(isError="false"),
            "no error flag": {"jsonrpc": "2.0", "id": 3, "result": {
                key: value for key, value in response()["result"].items() if key != "isError"}},
            "a child named only in its text": result(structuredContent=None),
            "no structured result": {"jsonrpc": "2.0", "id": 3, "result": {
                "content": [{"type": "text", "text": '{"childThreadId": "thread-1"}'}], "isError": False}},
            "a structured result that is not an object": result(structuredContent=["thread-1"]),
            "an empty child": response(""), "a blank child": response("  "), "a child that is not text": response(7),
            "a null child": response(None), "a child with spaces": response("thread 1"),
            "a child in another key": result(structuredContent={"childThread": "thread-1", "status": "running"}),
            "a JSON-RPC error": {"jsonrpc": "2.0", "id": 3, "error": {"code": -32603, "message": "childThreadId"}},
            "a result that is not an object": {"jsonrpc": "2.0", "id": 3, "result": "childThreadId: thread-1"},
            "the stub's exception": {"stubException": "Exception('childThreadId')"},
            "a prompt that names a child": result(structuredContent={"status": "running"},
                                                  prompt='{"childThreadId": "thread-1"}'),
        }
        texts = {name: json.dumps(value) for name, value in broken.items()}
        texts["not JSON"] = 'childThreadId thread-1'
        texts["JSON that is not an object"] = '["childThreadId", "thread-1"]'
        texts["cut-off JSON"] = json.dumps(response())[:60]
        for name, logged in texts.items():
            with self.subTest(name):
                text = started(TITLES[0]) + started(TITLES[1], "bx_sim2") + delegated(TITLES[0], logged=logged) \
                    + delegated(TITLES[1], "thread-2")
                state, problems = checks.startup(text, TITLES)
                self.assertEqual(state, "failed", problems)
                self.assertEqual(len(problems), 1, problems)
                self.assertTrue(problems[0].startswith(f"{TITLES[0]}: delegate_task: "), problems)
                self.assertEqual(checks.children(text, TITLES)[0], [])

    def test_both_delegations_must_be_distinct_and_each_intended_worker_delegated_once(self):
        cases = {
            "the same child twice": (both("thread-1", "thread-1"), "the same child thread thread-1"),
            "two delegations of one worker": (both() + delegated(TITLES[0], "thread-3"), "2 delegate_task results"),
            "two starts of one worker": (both() + started(TITLES[1], "bx_sim3"), "2 boat-worker start results"),
            "a delegation of an unexpected worker": (both() + delegated("e2e-other", "thread-3"),
                                                     "e2e-other: a delegation the test did not intend"),
            "a start of an unexpected worker": (both() + started("e2e-other", "bx_sim3"),
                                                "e2e-other: a start the test did not intend"),
            "a delegation before its start": (started(TITLES[0]) + delegated(TITLES[0]) + delegated(TITLES[1], "t-2"),
                                              "delegated without a logged start"),
            "a start without a VM": (both().replace("vm bx_sim2", "vm None"), "no Boat VM ID"),
        }
        for name, (text, expected) in cases.items():
            with self.subTest(name):
                state, problems = checks.startup(text, TITLES)
                self.assertEqual(state, "failed", problems)
                self.assertTrue(any(expected in problem for problem in problems), problems)
                self.assertEqual(checks.children(text, TITLES)[0], [])

    def test_a_start_that_exits_non_zero_fails_at_once_even_while_the_other_still_starts(self):
        for status in (1, 2, 124, -9):
            with self.subTest(status=status):
                state, problems = checks.startup(started(TITLES[1], status=status), TITLES)
                self.assertEqual(state, "failed")
                self.assertEqual(problems, [f"{TITLES[1]}: boat-worker start exited with status {status}"])


class ScratchParentTests(unittest.TestCase):
    def test_one_successful_structured_launch_names_the_scratch_parent(self):
        self.assertEqual(checks.scratch_parent(launched()), ("thread-scratch-1", []))

    def test_missing_repeated_partial_or_error_launches_fail_closed(self):
        bad = {
            "missing": "",
            "partial": launched().rstrip("\n"),
            "repeated": launched() + launched("thread-scratch-2"),
            "reported error": launched(is_error=True),
            "text only": launched(structuredContent=None),
            "invalid id": launched("thread scratch"),
            "rpc error": "10:00:00 t3_thread_launch " + json.dumps({
                "jsonrpc": "2.0", "id": 2, "error": {"code": -32603, "message": "failed"}}) + "\n",
        }
        for name, text in bad.items():
            with self.subTest(name=name):
                thread, problems = checks.scratch_parent(text)
                self.assertIsNone(thread)
                self.assertTrue(problems)

    def test_nothing_yet_or_only_part_is_still_starting(self):
        partial = started(TITLES[0]) + started(TITLES[1], "bx_sim2") + delegated(TITLES[0])
        for text in (None, "", started(TITLES[0]), started(TITLES[0]) + delegated(TITLES[0]), partial,
                     # A last line still being written counts once it is complete, never as a broken result.
                     partial + delegated(TITLES[1], "thread-2")[:50], partial + delegated(TITLES[1], "thread-2")[:-1]):
            with self.subTest(text=text):
                self.assertEqual(checks.startup(text, TITLES), ("starting", []))
                self.assertEqual(checks.children(text, TITLES)[0], [])
        self.assertEqual(checks.startup("", []), ("failed", ["no expected workers"]))

    def test_the_commands_exit_0_delegated_1_failed_3_starting(self):
        error = response("thread-2", is_error=True, content=[{"type": "text", "text": NO_CHILD}])
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "stub-lead.log"
            startup = [sys.executable, str(HARNESS / "checks.py"), "startup", str(log), *TITLES]
            children = [sys.executable, str(HARNESS / "checks.py"), "children", str(log), *TITLES]
            for text, status in ((started(TITLES[0]), 3), (started(TITLES[0], status=1), 1),
                                 (started(TITLES[0]) + started(TITLES[1], "bx_sim2") + delegated(TITLES[0])
                                  + delegated(TITLES[1], logged=error), 1),
                                 (both(), 0)):
                log.write_text(text)
                with self.subTest(status=status):
                    self.assertEqual(subprocess.run(startup, capture_output=True, timeout=30).returncode, status)
                    listed = subprocess.run(children, capture_output=True, text=True, timeout=30)
                    self.assertEqual(listed.returncode, 0 if status == 0 else 1, listed.stdout)
                    if status == 0:
                        self.assertEqual(listed.stdout, f"{TITLES[0]} thread-1 bx_sim1\n{TITLES[1]} thread-2 bx_sim2\n")
                    else:
                        self.assertNotRegex(listed.stdout, r"(?m)^e2e-\S+ \S+ bx_")
            log.unlink()
            self.assertEqual(subprocess.run(startup, capture_output=True, timeout=30).returncode, 3)
            self.assertEqual(subprocess.run(children, capture_output=True, timeout=30).returncode, 1)


def view(banner=None, statuses=("ready",), reply="E2E_DONE status=saved", instance="boat-bx_simaaaa"):
    return {"instance": instance, "latestRun": "completed", "banner": banner,
            "sessions": [{"id": f"s{i}", "providerInstanceId": instance, "status": status,
                          "lastError": banner if status == "error" else None} for i, status in enumerate(statuses)],
            "assistant": ["working", reply]}


class RetiredThreadTests(unittest.TestCase):
    """What a thread shows once its run is released: its banner, as T3's client derives it, and its transcript."""

    def test_a_completed_child_without_a_banner_and_with_its_reply_passes(self):
        self.assertEqual(checks.thread_view(view(statuses=()), {"banner": False, "reply": "E2E_DONE"}), [])
        self.assertEqual(checks.thread_view(view(statuses=("stopped",)), {"banner": False, "reply": "E2E_DONE"}), [])

    def test_a_banner_or_an_errored_session_of_its_instance_fails_a_clean_child(self):
        self.assertTrue(checks.thread_view(view(banner="Provider process exited", statuses=("error",)),
                                           {"banner": False, "reply": "E2E_DONE"}))
        errored = view(statuses=("error",))  # Even where the client would show another session's state.
        self.assertTrue(checks.thread_view(errored, {"banner": False, "reply": "E2E_DONE"}))

    def test_a_crashed_child_must_still_show_its_banner(self):
        crashed = view(banner="Provider process exited", statuses=("error",))
        self.assertEqual(checks.thread_view(crashed, {"banner": True, "reply": "E2E_DONE"}), [])
        self.assertTrue(checks.thread_view(view(), {"banner": True, "reply": "E2E_DONE"}))

    def test_a_lost_transcript_or_missing_view_fails(self):
        self.assertTrue(checks.thread_view(view(reply="something else"), {"banner": False, "reply": "E2E_DONE"}))
        self.assertTrue(checks.thread_view(None, {"banner": False, "reply": "E2E_DONE"}))
        self.assertTrue(checks.thread_view({"error": "projection not available"}, {"banner": False, "reply": "x"}))
        self.assertTrue(checks.thread_view(view(), {"banner": False}))  # An expectation without its reply.


def evidence(bindings=(), effects=()):
    return {"boat-bx_simaaaa": {"bindings": [list(b) for b in bindings], "effects": [list(e) for e in effects]}}


class DetachedTests(unittest.TestCase):
    """T3's own record that a released run's threads were detached from its sessions before its processes ended."""

    SHARED = [("effect:c1:provider-session.detach:s1", "succeeded", "t1", "s1"),
              ("effect:c2:provider-session.detach:s1", "succeeded", "t2", "s1")]

    def test_both_threads_of_one_shared_session_detached_by_succeeded_effects_pass(self):
        self.assertEqual(checks.detached(evidence(effects=self.SHARED), "boat-bx_simaaaa", ["t1", "t2"]), [])
        stopped = evidence(bindings=[("t1", "s1", "stopped")], effects=self.SHARED)  # T3 closed it afterwards.
        self.assertEqual(checks.detached(stopped, "boat-bx_simaaaa", ["t1", "t2"]), [])

    def test_a_live_binding_an_unfinished_effect_or_a_thread_without_one_fails(self):
        live = evidence(bindings=[("t2", "s1", "ready")], effects=self.SHARED[:1])
        self.assertTrue(checks.detached(live, "boat-bx_simaaaa", ["t1"]))
        pending = evidence(effects=[self.SHARED[0], (*self.SHARED[1][:1], "pending", *self.SHARED[1][2:])])
        self.assertTrue(checks.detached(pending, "boat-bx_simaaaa", ["t1", "t2"]))
        self.assertTrue(checks.detached(evidence(effects=self.SHARED[:1]), "boat-bx_simaaaa", ["t1", "t2"]))
        self.assertTrue(checks.detached(evidence(), "boat-bx_simaaaa", ["t1"]))
        self.assertTrue(checks.detached({}, "boat-bx_simaaaa", ["t1"]))
        self.assertTrue(checks.detached(evidence(effects=self.SHARED), "boat-bx_simaaaa", []))

    def test_threads_that_did_not_share_one_session_fail_as_shared(self):
        apart = evidence(effects=[self.SHARED[0], ("effect:c2:provider-session.detach:s2", "succeeded", "t2", "s2")])
        self.assertEqual(checks.detached(apart, "boat-bx_simaaaa", ["t1"]), [])
        self.assertTrue(checks.detached(apart, "boat-bx_simaaaa", ["t1", "t2"]))

    def test_a_thread_detached_once_by_exactly_the_given_effect_passes(self):
        shared = evidence(effects=self.SHARED)
        self.assertEqual(checks.once(shared, "boat-bx_simaaaa", "t2", self.SHARED[1][0]), [])
        self.assertTrue(checks.once(shared, "boat-bx_simaaaa", "t2", self.SHARED[0][0]))  # Another effect.
        again = evidence(effects=[*self.SHARED, ("effect:c3:provider-session.detach:s1", "succeeded", "t2", "s1")])
        self.assertTrue(checks.once(again, "boat-bx_simaaaa", "t2", self.SHARED[1][0]))  # Detached twice.
        failed = evidence(effects=[(self.SHARED[1][0], "failed", "t2", "s1")])
        self.assertTrue(checks.once(failed, "boat-bx_simaaaa", "t2", self.SHARED[1][0]))
        self.assertTrue(checks.once({}, "boat-bx_simaaaa", "t2", self.SHARED[1][0]))

    def test_an_instance_whose_bindings_and_detach_effects_stayed_as_they_were_is_untouched(self):
        before = evidence(bindings=[("t3", "s3", "error")])
        self.assertEqual(checks.untouched(before, before, ["boat-bx_simaaaa"]), [])
        # T3's own earlier detach (a delegated task's release) is part of what was there before.
        own = evidence(bindings=[("t3", "s3", "error")], effects=self.SHARED[:1])
        self.assertEqual(checks.untouched(own, own, ["boat-bx_simaaaa"]), [])
        self.assertTrue(checks.untouched(before, evidence(), ["boat-bx_simaaaa"]))
        self.assertTrue(checks.untouched(before, own, ["boat-bx_simaaaa"]))  # A detach appeared meanwhile.
        settled = evidence(bindings=[("t3", "s3", "error")], effects=[(*self.SHARED[0][:1], "pending",
                                                                       *self.SHARED[0][2:])])
        self.assertTrue(checks.untouched(settled, own, ["boat-bx_simaaaa"]))  # An effect's status changed.
        self.assertTrue(checks.untouched(evidence(), evidence(), ["boat-bx_simaaaa"]))  # Nothing to compare.
        self.assertTrue(checks.untouched(before, before, []))

    def test_one_instance_with_a_binding_is_enough_to_show_the_others_were_left_alone(self):
        other = {"boat-bx_simbbbb": {"bindings": [], "effects": [list(self.SHARED[0])]}}
        both = dict(evidence(bindings=[("t3", "s3", "error")]), **other)
        self.assertEqual(checks.untouched(both, both, ["boat-bx_simaaaa", "boat-bx_simbbbb"]), [])
        self.assertTrue(checks.untouched(other, other, ["boat-bx_simbbbb"]))

    def test_the_commands_exit_0_only_for_complete_evidence(self):
        with tempfile.TemporaryDirectory() as folder:
            views, spec, sessions = (Path(folder) / name for name in ("views.json", "spec.json", "sessions.json"))
            views.write_text(json.dumps({"t1": view(statuses=())}))
            spec.write_text(json.dumps({"t1": {"title": "a", "banner": False, "reply": "E2E_DONE"}}))
            sessions.write_text(json.dumps(evidence(effects=self.SHARED)))
            run = lambda *args: subprocess.run([sys.executable, str(HARNESS / "checks.py"), *args],
                                               capture_output=True, timeout=30).returncode
            self.assertEqual(run("threads", str(views), str(spec)), 0)
            self.assertEqual(run("detached", str(sessions), "boat-bx_simaaaa", "t1", "t2"), 0)
            self.assertEqual(run("untouched", str(sessions), str(sessions), "boat-bx_simaaaa"), 1)  # No binding.
            spec.write_text(json.dumps({"t1": {"title": "a", "banner": True, "reply": "E2E_DONE"}}))
            self.assertEqual(run("threads", str(views), str(spec)), 1)
            self.assertEqual(run("threads", str(views), str(Path(folder) / "none")), 1)
            self.assertEqual(run("detached", str(sessions), "boat-bx_simaaaa", "t3"), 1)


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
