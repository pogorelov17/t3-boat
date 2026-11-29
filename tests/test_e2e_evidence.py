"""The end-to-end test's row evidence rule (tests/native_e2e/evidence.mjs), with synthetic observations only.

It must pass exactly when the opened row is the expected child thread and an assistant-authored message reports
the expected VM, byte count and digest; swapped digests, a prompt-only line, a wrong row or an error fail.
"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

EVIDENCE = Path(__file__).resolve().parent / "native_e2e/evidence.mjs"
NODE = shutil.which("node")
BASE = "http://127.0.0.1:3892/env-1/"
CODEX = {"childUrl": BASE + "thread%3Acodex", "vm": "bx_simaaaa", "bytes": 33, "sha256_16": "0123456789abcdef",
         "status": "saved"}
CLAUDE = {"childUrl": BASE + "thread%3Aclaude", "vm": "bx_simbbbb", "bytes": 34, "sha256_16": "fedcba9876543210",
          "status": "saved"}


def line(expected, **changes):
    values = dict(expected, **changes)
    return (f"E2E_DONE status={values['status']} vm={values['vm']} pwd=/tmp/nwt-coord/home/projects/sample/repo "
            f"bytes={values['bytes']} sha256_16={values['sha256_16']}")


@unittest.skipUnless(NODE, "node is not installed")
class EvidenceTests(unittest.TestCase):
    def check(self, observed, expected):
        script = (f"import {{ check }} from {json.dumps(EVIDENCE.as_uri())};"
                  "const [o, e] = JSON.parse(process.argv[1]); console.log(JSON.stringify(check(o, e)));")
        result = subprocess.run([NODE, "--input-type=module", "-e", script, json.dumps([observed, expected])],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def test_the_expected_child_row_with_its_own_assistant_line_passes(self):
        for expected in (CODEX, CLAUDE):
            observed = {"url": expected["childUrl"].replace("%3A", ":"),
                        "assistantTexts": ["Working on it.", line(expected)]}
            self.assertEqual(self.check(observed, expected), [])

    def test_swapped_digests_fail(self):
        observed = {"url": CODEX["childUrl"], "assistantTexts": [line(CODEX, sha256_16=CLAUDE["sha256_16"])]}
        self.assertIn(f"assistant reported sha256_16={CLAUDE['sha256_16']}, expected {CODEX['sha256_16']}",
                      self.check(observed, CODEX))

    def test_another_vm_or_byte_count_or_status_fails(self):
        for change in ({"vm": CLAUDE["vm"]}, {"bytes": 32}, {"status": "declined"}):
            with self.subTest(change=change):
                observed = {"url": CODEX["childUrl"], "assistantTexts": [line(CODEX, **change)]}
                self.assertTrue(self.check(observed, CODEX))

    def test_a_line_only_in_the_prompt_fails(self):
        # ui.mjs passes only assistant-authored rows; the user prompt that carries the line is not among them.
        observed = {"url": CODEX["childUrl"], "assistantTexts": ["[stub lead] received turn 0"]}
        self.assertEqual(self.check(observed, CODEX), ["no assistant-authored E2E_DONE line"])
        self.assertEqual(self.check({"url": CODEX["childUrl"], "assistantTexts": []}, CODEX),
                         ["no assistant-authored E2E_DONE line"])

    def test_the_wrong_row_fails_even_with_the_right_line(self):
        observed = {"url": CLAUDE["childUrl"], "assistantTexts": [line(CODEX)]}
        self.assertEqual(self.check(observed, CODEX),
                         [f"opened {CLAUDE['childUrl']}, not the child thread {CODEX['childUrl']}"])
        self.assertTrue(self.check({"url": BASE.rstrip("/"), "assistantTexts": [line(CODEX)]}, CODEX))

    def test_two_lines_that_disagree_fail(self):
        observed = {"url": CODEX["childUrl"], "assistantTexts": [line(CODEX), line(CLAUDE)]}
        self.assertTrue(self.check(observed, CODEX))

    def test_errors_and_incomplete_expectations_fail_closed(self):
        good = {"url": CODEX["childUrl"], "assistantTexts": [line(CODEX)]}
        self.assertIn("error: timeout", self.check(dict(good, error="timeout"), CODEX))
        self.assertTrue(self.check({}, CODEX))
        self.assertTrue(self.check(good, dict(CODEX, sha256_16="")))
        self.assertTrue(self.check(good, {}))


if __name__ == "__main__":
    unittest.main()
