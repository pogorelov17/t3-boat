"""The end-to-end test's redacted startup stage (tests/native_e2e/stage.py), with synthetic evidence only.

When the workers' startup fails or times out, run.sh records for each run only whether its instance is in T3's
settings, whether T3's provider registry lists it, and whether a provider process of it was ever admitted. No value
of the evidence (a display name, a path, an error message, an environment value) may appear in that record.
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

HARNESS = Path(__file__).resolve().parent / "native_e2e"
sys.path.insert(0, str(HARNESS))
import stage  # noqa: E402

SECRET = "MARKER-not-a-credential-0003"


def settings(vm, enabled=True):
    return {"providerInstances": {"boat-" + vm: {
        "driver": "codex", "displayName": "Boat " + vm + " " + SECRET, "enabled": enabled,
        "environment": [{"name": "T3_BOAT_RUN", "value": vm, "sensitive": False}],
        "config": {"binaryPath": "/opt/t3-boat/bin/boat-provider " + SECRET}}}}


class StageTests(unittest.TestCase):
    def runs(self, folder, **runs):
        base = Path(folder)
        for vm, (state, admitted, live) in runs.items():
            (base / vm).mkdir(parents=True)
            (base / vm / "run.json").write_text(json.dumps({"vm": vm, "state": state, "label": SECRET}))
            if admitted:
                (base / vm / "procs").mkdir()
                for pid in range(live):
                    (base / vm / "procs" / str(100 + pid)).write_text(SECRET)
        return base

    def test_each_stage_of_each_run_is_named_and_nothing_else_is_shown(self):
        with tempfile.TemporaryDirectory() as folder:
            base = self.runs(folder, bx_sim1=("active", True, 1), bx_sim2=("starting", False, 0))
            registry = {"providersListed": True, "rows": [{"instanceId": "boat-bx_sim1", "enabled": True,
                                                           "status": "ready", "auth": "authenticated",
                                                           "models": 7}]}
            lines = stage.stage(base, settings("bx_sim1"), registry, ["bx_sim2", "bx_sim3"])
        self.assertEqual(lines, [
            "bx_sim1: run=active settings=enabled registry=listed(status=ready auth=authenticated models=7) "
            "wrapper=admitted(live=1)",
            "bx_sim2: run=starting settings=absent registry=absent wrapper=never",
            "bx_sim3: run=absent settings=absent registry=absent wrapper=never"])
        self.assertFalse(any(SECRET in line for line in lines))

    def test_unreadable_or_unexpected_evidence_is_named_never_shown(self):
        with tempfile.TemporaryDirectory() as folder:
            base = self.runs(folder, bx_sim1=("state " + SECRET, True, 0))
            registry = {"providersListed": True, "rows": [{"instanceId": "boat-bx_sim1", "enabled": False,
                                                           "status": SECRET, "auth": None, "models": "x"}]}
            lines = stage.stage(base, settings("bx_sim1", enabled=False), registry, [])
            self.assertEqual(lines, ["bx_sim1: run=other settings=disabled registry=listed(status=other auth=other "
                                     "models=unknown) wrapper=admitted(live=0)"])
            for registry in (None, {"providersListed": False, "rows": []}):
                with self.subTest(registry=registry):
                    self.assertIn("registry=unreadable", stage.stage(base, None, registry, [])[0])
                    self.assertIn("settings=unreadable", stage.stage(base, None, registry, [])[0])
        self.assertEqual(stage.stage(Path(folder) / "none", {}, None, ["bad id; rm"]), ["no runs"])


if __name__ == "__main__":
    unittest.main()
