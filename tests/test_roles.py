import io
import json
import os
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import boat_profile
import fake_t3
import model_picker
import playbook
import playbook_skills
import role_models
from packages import write_package
from test_model_picker import MODELS
from test_profile import save
from boat_profile import write

cli = SourceFileLoader("t3_boat_role_tests", str(ROOT / "bin/t3-boat")).load_module()
worker = SourceFileLoader("boat_worker_role_tests", str(ROOT / "bin/boat-worker")).load_module()
T3_ONLINE, LIVE_CATALOG, URLOPEN = cli.t3_online, boat_profile.live_catalog, urllib.request.urlopen  # Unpatched.


class RoleModelTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.package_path = write_package(
            self.home / "teams/roles",
            roles={"lead": 1, "builder": 1, "reviewer": 1},
            sets={"codex-team": {
                "lead": {"provider": "codex", "family": "astra", "effort": "high"},
                "builder": {"provider": "codex", "family": "sol", "effort": "medium"},
                "reviewer": {"provider": "codex", "family": "astra", "effort": "high"},
            }},
        )
        self.attachment = {"path": str(self.package_path), "model_set": "codex-team", "lead_role": "lead"}
        save(self.home, "codex-only", self.attachment)
        boat_profile.select_profile("codex-only")
        boat_profile.prepare("codex-only")
        self.available = {"codex": MODELS["codex"]}

    def state(self):
        return json.loads((self.home / "profiles/codex-only.json").read_text())

    def applied(self):
        return json.loads((self.home / "profiles/codex-only.applied.json").read_text())

    def test_show_reports_effective_source_and_cli_defaults_to_show(self):
        output = io.StringIO()
        with patch.object(sys, "argv", ["t3-boat", "roles"]), redirect_stdout(output):
            self.assertEqual(cli.main(), 0)
        report = output.getvalue()
        self.assertIn("lead\t-\tcodex\tmodel:gpt-6.2-astra\thigh\tprofile lead model", report)
        self.assertIn("builder\t1\tcodex\tfamily:sol\tmedium\tmodel set codex-team", report)

    def test_live_catalog_can_be_filtered(self):
        output = io.StringIO()
        with patch.object(cli, "catalog", return_value=self.available), redirect_stdout(output):
            self.assertEqual(cli.show_models("codex-only", "codex"), 0)
        self.assertIn("gpt-6.2-sol: medium, high", output.getvalue())

    def test_family_override_is_applied_immediately_to_future_workers(self):
        output = io.StringIO()
        with patch.object(cli, "catalog", return_value=self.available), redirect_stdout(output):
            self.assertEqual(cli.set_role("codex-only", "builder", "codex", "luna", None, "low"), 0)
        override = {"provider": "codex", "family": "luna", "effort": "low"}
        self.assertEqual(self.state()["playbook"]["role_overrides"], {"builder": override})
        assignment = self.applied()["playbook"]["assignments"]["builder"]
        self.assertEqual(assignment, {"entries": [override], "source": "owner override"})
        skill = (self.home / ".codex/skills/t3-boat/SKILL.md").read_text()
        self.assertIn("| builder | 1 | codex | luna | low | owner override |", skill)
        self.assertIn("owner override: codex family:luna low", worker.worker_plan("builder")[2])
        self.assertIn("Currently resolves to codex / model:gpt-6-luna / low", output.getvalue())
        self.assertIn("no image rebuild or container restart was needed", output.getvalue())

    def test_exact_model_override_and_reset(self):
        with patch.object(cli, "catalog", return_value=self.available):
            cli.set_role("codex-only", "builder", "codex", None, "gpt-6-luna", "low")
        self.assertEqual(self.state()["playbook"]["role_overrides"]["builder"]["model"], "gpt-6-luna")
        cli.reset_roles("codex-only", "builder", False)
        self.assertNotIn("role_overrides", self.state()["playbook"])
        self.assertEqual(self.applied()["playbook"]["assignments"]["builder"]["source"], "model set codex-team")

    def test_reset_all_removes_every_override(self):
        state = self.state()
        state["playbook"]["role_overrides"] = {
            "builder": {"provider": "codex", "family": "luna", "effort": "low"},
            "reviewer": {"provider": "codex", "family": "sol", "effort": "high"},
        }
        boat_profile.prepare("codex-only", state)
        cli.reset_roles("codex-only", None, True)
        self.assertNotIn("role_overrides", self.state()["playbook"])

    def test_invalid_or_unsafe_overrides_are_rejected_without_changing_state(self):
        before = self.state()
        cases = [
            (("builder", "claude", "opus", None, "high"), "provider must be one of codex"),
            (("builder", "codex", "missing", None, "high"), "does not resolve"),
        ]
        for arguments, message in cases:
            with self.subTest(arguments=arguments), patch.object(cli, "catalog", return_value=self.available), \
                    self.assertRaisesRegex(cli.RoleError, message):
                cli.set_role("codex-only", *arguments)
            self.assertEqual(self.state(), before)

    def test_legacy_attachment_without_overrides_remains_valid(self):
        package, model_set, lead_role = boat_profile.check_attachment("codex-only", self.attachment)
        self.assertEqual((package.name, model_set, lead_role), ("harbor-crew", "codex-team", "lead"))
        self.assertNotIn("role_overrides", self.state()["playbook"])

    def test_generated_skill_requires_owner_approval_for_persistent_changes(self):
        skill = (self.home / ".codex/skills/t3-boat/SKILL.md").read_text()
        self.assertIn("another listed model for one delegation without saving it", skill)
        self.assertIn(playbook_skills.approval_rule("lead"), skill)
        self.assertIn("Never persist a model change on your own initiative", skill)


CATALOG = {"codex": MODELS["codex"],
           "claudeAgent": {"claude-opus-5-5": ["medium", "high"], "claude-sonnet-5-2": ["medium", "high"]}}
BASELINE = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "medium"}
ENV = {"id": "env-1", "name": "work", "version": 3, "safeForThirdParties": False, "passGithub": True,
       "passAgentsCredentials": True}
CREDENTIALS = [{"id": "p", "isDefault": True, "connected": ["chatgpt-subscription", "claude-subscription"]}]
# Refusals that earlier versions printed for the team lead's role: the lead now follows the same rules as every role.
PROHIBITIONS = ("change its model with t3-boat setup", "never use this command to change the lead model",
                "The lead model itself remains a setup choice", "the lead's own model and instances are never changed")


class LeadHarness(unittest.TestCase):
    """An installation with an attached playbook, set up as setup saves it, and helpers to run its commands."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        # The container start runs before T3 serves its catalog; set and reset read it from the running T3.
        offline = patch.object(boat_profile, "live_catalog", return_value=None)
        offline.start()
        self.addCleanup(offline.stop)

    def configure(self, profile="codex+claude", lead_role="lead", roles=None):
        self.profile = profile
        roles = roles or {"lead": 1, "builder": 1, "reviewer": 1}
        assignments = {role: {"provider": "codex", "family": "sol", "effort": "medium"} for role in roles}
        package = write_package(self.home / "teams/roles", roles=roles, sets={"codex-team": assignments})
        save(self.home, profile, {"path": str(package), "model_set": "codex-team", "lead_role": lead_role},
             lead=BASELINE)
        boat_profile.select_profile(profile)
        boat_profile.prepare(profile, self.state())  # As setup saves it.
        self.available = {p: m for p, m in CATALOG.items() if p in boat_profile.PROVIDERS[profile]}

    def roles(self, *argv):
        """Run `t3-boat roles ...` as the command line does; returns (exit status, stdout, error message)."""
        output = io.StringIO()
        with patch.object(sys, "argv", ["t3-boat", "roles", *argv]), patch.object(cli, "catalog", return_value=self.available), \
                redirect_stdout(output), self.assertRaises(SystemExit) as raised:
            cli.entry()
        code = raised.exception.code
        if isinstance(code, str):
            return 1, output.getvalue(), code
        return code or 0, output.getvalue(), ""

    def files(self):
        """Every saved and generated file of the installation, by path, without the VM check's state (check())."""
        return {str(path.relative_to(self.home)): path.read_bytes() for path in sorted(self.home.rglob("*"))
                if path.is_file() and not path.name.endswith(".lock") and "teams" not in path.parts
                and ".boat-checks" not in path.parts}

    def check(self):
        """What a VM check would cover now: the applied lead and its generation."""
        with boat_profile.state_lock():
            return boat_profile.lead_check(self.profile)

    def state(self):
        return json.loads((self.home / f"profiles/{self.profile}.json").read_text())

    def record(self):
        return json.loads((self.home / f"profiles/{self.profile}.applied.json").read_text())

    def selection(self):
        return json.loads((self.home / ".t3/userdata/settings.json").read_text())["defaultModelSelection"]

    def skill(self, base=".codex"):
        return (self.home / base / "skills/t3-boat/SKILL.md").read_text()

    def instructions(self, name):
        text = (self.home / name).read_text()
        return text[text.index(boat_profile.BEGIN):text.index(boat_profile.END)]

    def t3_online(self):
        return True

    def status(self):
        output = io.StringIO()
        with patch.object(cli, "t3_online", self.t3_online), patch.object(cli, "logged_in", return_value=True), \
                patch.object(cli, "probe", return_value="ok"), \
                patch.object(cli, "boat_records", side_effect=lambda command, key:
                             [ENV] if key == "environments" else CREDENTIALS), redirect_stdout(output):
            cli.status(self.profile, cli.PROFILES[self.profile])
        return output.getvalue()

    def check_vm(self):
        """What setup records after a successful VM check of the effective lead."""
        signature = cli.check_signature(self.profile, ENV, "p")
        self.assertIsNotNone(signature)
        write(cli.receipt_path(self.profile, None),
              json.dumps({"environment": ENV["id"], "signature": signature, "checked": "2026-12-01T00:00:00+00:00"}))


class LeadRoleModelTests(LeadHarness):
    """The team lead's model is changed and reset with the same roles commands, validation, storage and display
    as every worker role; the setup baseline stays saved, and every consumer reads the effective lead."""

    def test_a_family_lead_override_is_stored_like_a_worker_override_and_reaches_every_consumer(self):
        self.configure()
        code, output, error = self.roles("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")
        self.assertEqual((code, error), (0, ""), output)
        self.assertEqual(self.roles("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low")[0], 0)
        state = self.state()
        self.assertEqual(state["playbook"]["role_overrides"], {
            "lead": {"provider": "codex", "family": "astra", "effort": "high"},
            "builder": {"provider": "codex", "family": "luna", "effort": "low"}})
        self.assertEqual(state["lead"], BASELINE)  # The setup baseline is kept.
        self.assertEqual(self.selection(), {"instanceId": "codex", "model": "gpt-6.2-astra",
                                            "options": [{"id": "reasoningEffort", "value": "high"}]})
        for base in (".codex", ".claude"):
            self.assertIn("| lead | codex | gpt-6.2-astra | reasoningEffort=high | owner override (family:astra) |",
                          self.skill(base))
            self.assertIn("| lead | 1 | codex | astra | high | owner override |", self.skill(base))
        for name in (".codex/AGENTS.md", ".claude/CLAUDE.md"):
            self.assertIn("The lead model of new T3 chats is codex / gpt-6.2-astra / reasoningEffort=high "
                          "(owner override).", self.instructions(name))
        self.assertEqual(self.record()["lead"], {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high",
                                                 "source": "owner override",
                                                 "selector": {"provider": "codex", "family": "astra", "effort": "high"}})
        exact = {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}
        lead, providers, label, note = worker.worker_plan()
        self.assertEqual((lead, label), (exact, "a worker"))
        self.assertEqual(worker.run_selector(lead, providers), dict(exact, source="lead model"))
        # A worker role's family is still resolved on its VM when it starts.
        self.assertEqual(worker.role_entries("builder"), [{"provider": "codex", "family": "luna", "effort": "low"}])

    def test_an_exact_claude_lead_model_is_applied_to_the_claude_files(self):
        self.configure()
        code, output, error = self.roles("set", "lead", "--provider", "claude", "--model", "claude-opus-5-5",
                                         "--effort", "high")
        self.assertEqual((code, error), (0, ""), output)
        self.assertEqual(self.state()["playbook"]["role_overrides"],
                         {"lead": {"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"}})
        self.assertEqual(self.selection(), {"instanceId": "claudeAgent", "model": "claude-opus-5-5",
                                            "options": [{"id": "effort", "value": "high"}]})
        self.assertIn("| lead | claudeAgent | claude-opus-5-5 | effort=high | owner override (model:claude-opus-5-5) |",
                      self.skill(".claude"))
        self.assertIn("The lead model of new T3 chats is claudeAgent / claude-opus-5-5 / effort=high (owner override).",
                      self.instructions(".claude/CLAUDE.md"))
        self.assertEqual(worker.worker_plan()[0],
                         {"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"})

    def test_lead_and_worker_refusals_share_exit_and_message_and_change_nothing(self):
        self.configure("codex-only")
        before = self.files()
        cases = {
            "provider outside the profile": ("--provider", "claude", "--family", "opus", "--effort", "high"),
            "model missing from the catalog": ("--provider", "codex", "--model", "gpt-missing", "--effort", "high"),
            "family that matches nothing": ("--provider", "codex", "--family", "nova", "--effort", "high"),
            "unsupported effort of a family": ("--provider", "codex", "--family", "astra", "--effort", "low"),
            "unsupported effort of a model": ("--provider", "codex", "--model", "gpt-6.2-astra", "--effort", "low"),
            "both selectors": ("--provider", "codex", "--family", "astra", "--model", "gpt-6.2-astra",
                               "--effort", "high"),
        }
        for case, options in cases.items():
            results = {}
            for role in ("lead", "builder"):
                with self.subTest(case=case, role=role):
                    code, output, error = self.roles("set", role, *options)
                    self.assertEqual(code, 1, output)
                    self.assertTrue(error.startswith("T3 Boat roles: "), error)
                    self.assertEqual(self.files(), before)
                    results[role] = error.replace(repr(role), "ROLE").replace(f"{role}:", "ROLE:")
            self.assertEqual(results["lead"], results["builder"], case)
        self.assertNotIn("role_overrides", self.state()["playbook"])

    def test_set_and_reset_print_old_and_new_and_status_names_the_vm_check_to_rerun(self):
        self.configure()
        self.check_vm()
        self.assertIn("[ok] work: last successful VM check", self.status())
        code, output, _ = self.roles("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")
        self.assertEqual(code, 0)
        self.assertIn("lead: codex / model:gpt-6.2-sol / medium (profile lead model) -> "
                      "codex / family:astra / high (owner override)", output)
        self.assertIn("Currently resolves to codex / model:gpt-6.2-astra / high.", output)
        self.assertIn("Lead model of new T3 chats: codex / gpt-6.2-sol / medium -> codex / gpt-6.2-astra / high", output)
        self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup", output)
        report = self.status()
        self.assertIn("[missing] work: last successful VM check", report)
        self.assertIn("Lead model: codex / gpt-6.2-astra / high (owner override)", report)
        self.assertIn("[ok] Global profile codex+claude applied", report)
        code, output, _ = self.roles("reset", "lead")
        self.assertEqual(code, 0)
        self.assertIn("lead: codex / family:astra / high (owner override) -> "
                      "codex / model:gpt-6.2-sol / medium (profile lead model)", output)
        self.assertIn("Lead model of new T3 chats: codex / gpt-6.2-astra / high -> codex / gpt-6.2-sol / medium", output)
        self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup", output)
        report = self.status()
        # The baseline the earlier check covered is back, but every change asks for a new check (criterion 4).
        self.assertIn("[missing] work: last successful VM check", report)
        self.assertIn("Lead model: codex / gpt-6.2-sol / medium (profile lead model)", report)

    def test_a_worker_change_leaves_the_lead_and_its_vm_check_alone(self):
        self.configure()
        self.check_vm()
        code, output, _ = self.roles("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low")
        self.assertEqual(code, 0)
        self.assertIn("builder: codex / family:sol / medium (model set codex-team) -> "
                      "codex / family:luna / low (owner override)", output)
        self.assertNotIn("rerun it", output)
        self.assertIn("[ok] work: last successful VM check", self.status())

    def test_reset_lead_restores_the_setup_baseline_everywhere(self):
        self.configure()
        before = self.files()
        signature = cli.check_signature(self.profile, ENV, "p")
        self.roles("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")
        self.assertNotEqual(self.files(), before)
        self.assertNotEqual(cli.check_signature(self.profile, ENV, "p"), signature)
        self.assertEqual(self.roles("reset", "lead")[0], 0)
        self.assertEqual(self.files(), before)
        self.assertNotIn("role_overrides", self.state()["playbook"])
        self.assertEqual(self.selection()["model"], "gpt-6.2-sol")
        self.assertIn("| lead | codex | gpt-6.2-sol | reasoningEffort=medium | profile lead model |", self.skill())
        self.assertEqual(self.record()["lead"], dict(BASELINE, source="profile lead model", selector=None))
        self.assertEqual(worker.worker_plan()[0], BASELINE)
        # Only the VM check differs: a check made before the two changes covers neither (criterion 4).
        self.assertEqual(self.check(), {"lead": BASELINE, "generation": 2})
        self.assertNotEqual(cli.check_signature(self.profile, ENV, "p"), signature)

    def test_reset_all_removes_the_worker_and_lead_overrides(self):
        self.configure()
        before = self.files()
        self.roles("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")
        self.roles("set", "reviewer", "--provider", "codex", "--model", "gpt-6-luna", "--effort", "low")
        self.assertEqual(set(self.state()["playbook"]["role_overrides"]), {"lead", "reviewer"})
        code, output, _ = self.roles("reset", "--all")
        self.assertEqual(code, 0)
        self.assertIn("Reset owner overrides: lead, reviewer", output)
        self.assertIn("reviewer: codex / model:gpt-6-luna / low (owner override) -> "
                      "codex / family:sol / medium (model set codex-team)", output)
        self.assertNotIn("role_overrides", self.state()["playbook"])
        self.assertEqual(self.files(), before)

    def test_roles_labels_the_lead_source_before_and_after_a_change(self):
        self.configure()
        rows = lambda: [line for line in self.roles()[1].splitlines() if line.startswith("lead\t")]
        self.assertEqual(rows(), ["lead\t-\tcodex\tmodel:gpt-6.2-sol\tmedium\tprofile lead model"])
        self.roles("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")
        self.assertEqual(rows(), ["lead\t-\tcodex\tfamily:astra\thigh\towner override"])
        self.assertIn("Lead model of new T3 chats: codex / gpt-6.2-astra / high (owner override)", self.roles()[1])
        self.roles("reset", "lead")
        self.assertEqual(rows(), ["lead\t-\tcodex\tmodel:gpt-6.2-sol\tmedium\tprofile lead model"])

    def test_without_a_lead_role_the_team_lead_is_named_lead(self):
        self.configure(lead_role=None, roles={"builder": 1, "reviewer": 1})
        code, output, error = self.roles("set", "lead", "--provider", "codex", "--model", "gpt-6-luna", "--effort", "low")
        self.assertEqual((code, error), (0, ""), output)
        self.assertEqual(self.state()["playbook"]["role_overrides"],
                         {"lead": {"provider": "codex", "model": "gpt-6-luna", "effort": "low"}})
        self.assertEqual(self.selection()["model"], "gpt-6-luna")
        self.assertIn("lead\t-\tcodex\tmodel:gpt-6-luna\tlow\towner override", self.roles()[1])
        self.assertEqual(self.roles("reset", "lead")[0], 0)
        self.assertEqual(self.selection()["model"], "gpt-6.2-sol")
        code, _, error = self.roles("set", "pilot", "--provider", "codex", "--model", "gpt-6-luna", "--effort", "low")
        self.assertEqual(code, 1)
        self.assertIn("is not a role of harbor-crew", error)

    def test_a_container_start_keeps_the_resolved_lead_and_resolves_again_when_t3_serves_its_catalog(self):
        self.configure()
        self.roles("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")
        applied = self.files()
        with redirect_stderr(io.StringIO()):
            boat_profile.prepare(self.profile)  # T3 is not serving its catalog yet.
        self.assertEqual(self.files(), applied)
        newer = {"codex": dict(CATALOG["codex"], **{"gpt-6.3-astra": ["high"]}), "claudeAgent": CATALOG["claudeAgent"]}
        with patch.object(boat_profile, "live_catalog", return_value=newer):
            boat_profile.prepare(self.profile)
        self.assertEqual(self.selection()["model"], "gpt-6.3-astra")
        self.assertEqual(self.record()["lead"]["model"], "gpt-6.3-astra")

    def test_a_family_lead_that_cannot_be_resolved_leaves_the_profile_unapplied(self):
        self.configure()
        state = self.state()
        state["playbook"]["role_overrides"] = {"lead": {"provider": "codex", "family": "astra", "effort": "high"}}
        (self.home / f"profiles/{self.profile}.json").write_text(json.dumps(state))
        (self.home / f"profiles/{self.profile}.applied.json").unlink()
        errors = io.StringIO()
        with redirect_stderr(errors):
            boat_profile.prepare(self.profile)
        self.assertIn("codex / family:astra / high", errors.getvalue())
        self.assertFalse((self.home / f"profiles/{self.profile}.applied.json").exists())
        self.assertNotIn("defaultModelSelection", json.loads((self.home / ".t3/userdata/settings.json").read_text()))
        self.assertIn("T3 Boat is not ready", self.instructions(".codex/AGENTS.md"))

    def test_the_generated_skill_states_one_approval_rule_for_every_role(self):
        self.configure()
        for base in (".codex", ".claude"):
            skill = self.skill(base)
            self.assertIn(playbook_skills.approval_rule("lead"), skill)
            self.assertIn("first show the current assignment and the exact proposed diff", skill)
            for text in PROHIBITIONS:
                self.assertNotIn(text, skill)
        rule = playbook_skills.approval_rule("lead")
        self.assertIn("`t3-boat roles set ROLE", rule)
        self.assertIn("`t3-boat roles reset ROLE`", rule)
        self.assertIn("including the team lead (`lead`)", rule)

    def test_no_source_keeps_an_earlier_refusal_for_the_lead(self):
        for folder in ("skills", "docs", "bin", "lib"):
            for path in (ROOT / folder).rglob("*"):
                if path.is_file():
                    text = path.read_text(errors="replace")
                    for prohibition in PROHIBITIONS:
                        self.assertNotIn(prohibition, text, f"{path}: {prohibition}")


NEWER = {"codex": dict(CATALOG["codex"], **{"gpt-6.3-astra": ["high"]}), "claudeAgent": CATALOG["claudeAgent"]}
ASTRA = ("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")


class LeadCheckTests(LeadHarness):
    """Every change of the effective lead model asks for a new VM check, reset and `reset --all` included; a change
    that leaves the effective lead as it was keeps the check."""

    def checked(self):
        return [line for line in self.status().splitlines() if "last successful VM check" in line][0]

    def test_every_effective_lead_change_asks_for_a_new_vm_check(self):
        self.configure()
        self.check_vm()
        self.assertTrue(self.checked().startswith("[ok]"))
        steps = [ASTRA, ("reset", "--all"), ("set", "lead", "--provider", "codex", "--model", "gpt-6.2-astra",
                                              "--effort", "high"), ("reset", "lead"), ASTRA, ("reset", "--all")]
        for number, argv in enumerate(steps):
            with self.subTest(argv=argv):
                self.check_vm()
                if number == 5:  # A worker override too, which reset --all removes with the lead's.
                    self.roles("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low")
                    self.assertTrue(self.checked().startswith("[ok]"))
                code, output, error = self.roles(*argv)
                self.assertEqual((code, error), (0, ""), output)
                self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup", output)
                self.assertTrue(self.checked().startswith("[missing]"), self.checked())
        self.assertEqual(self.check(), {"lead": BASELINE, "generation": 6})

    def test_worker_changes_and_an_unchanged_effective_lead_keep_the_vm_check(self):
        self.configure()
        self.check_vm()
        steps = [("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low"),
                 ("reset", "builder"),
                 ("set", "reviewer", "--provider", "codex", "--model", "gpt-6-luna", "--effort", "low"),
                 ("reset", "--all"),
                 ("set", "lead", "--provider", "codex", "--model", BASELINE["model"], "--effort", "medium"),
                 ("reset", "lead")]
        for argv in steps:
            with self.subTest(argv=argv):
                code, output, error = self.roles(*argv)
                self.assertEqual((code, error), (0, ""), output)
                self.assertNotIn("rerun it", output)
                self.assertNotIn("Lead model of new T3 chats", output)
                self.assertTrue(self.checked().startswith("[ok]"), self.checked())
        self.assertEqual(self.check(), {"lead": BASELINE, "generation": 0})

    def test_reset_says_which_model_new_chats_use(self):
        self.configure()
        self.roles(*ASTRA)
        self.roles("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low")
        code, output, _ = self.roles("reset", "builder")
        self.assertEqual(code, 0)
        self.assertIn("Future builder workers inherit the selected model set", output)
        self.assertIn("New T3 chats keep the team lead's owner override codex / family:astra / high.", output)
        self.assertNotIn("setup lead model", output)
        self.assertEqual(self.selection()["model"], "gpt-6.2-astra")
        code, output, _ = self.roles("reset", "lead")
        self.assertEqual(code, 0)
        self.assertIn("New T3 chats use the setup lead model codex / gpt-6.2-sol / medium.", output)
        self.assertNotIn("workers inherit", output)


class SetupCheckRaceTests(LeadHarness):
    """Setup records a VM check only for the lead model and generation that boat-worker verify probed. The other
    writers of the profile run concurrently: here the container start's live resolution (boat_profile.prepare with a
    catalog), run in another thread at a controlled point of the check."""

    def setUp(self):
        super().setUp()
        self.configure()
        self.assertEqual(self.roles(*ASTRA)[0], 0)
        self.probes, self.provisioned, self.hooks = [], [], {}
        fake = SimpleNamespace(run=self.ssh, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
                               CalledProcessError=subprocess.CalledProcessError)
        for patcher in (patch.object(worker, "subprocess", fake), patch.object(worker, "provision", self.provision),
                        patch.object(worker, "delete_check_vm", lambda vm: None),
                        patch.object(cli, "run", self.run_command)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def provision(self, name, environment):
        self.provisioned.append(name)
        return name

    def ssh(self, argv, **options):
        command = argv[-1]
        if "BOAT_OK" in command and "codex exec" in command:  # The probe of the lead's provider.
            self.probes.append(command)
            self.concurrently("probe")
        return subprocess.CompletedProcess(argv, 0)

    def run_command(self, *argv):
        """`run("boat-worker", "verify", ...)` as setup calls it: the boat-worker command line, in this process."""
        self.assertEqual(argv[:2], ("boat-worker", "verify"))
        self.concurrently("before")
        try:
            with redirect_stdout(io.StringIO()):
                worker.main(list(argv[1:]))
        except (ValueError, RuntimeError) as error:
            raise cli.SetupError(f"boat-worker failed: {error}") from None
        self.concurrently("after")

    def concurrently(self, moment):
        """Run the changes planned for `moment` once, in another thread, to completion, while the check waits."""
        for catalog in self.hooks.pop(moment, []):
            thread = threading.Thread(target=lambda: boat_profile.prepare(self.profile, available=catalog))
            thread.start()
            thread.join()

    def setup_check(self):
        """What setup runs for one project: the VM check, then the record of it."""
        with redirect_stdout(io.StringIO()):
            checked = cli.vm_check(self.profile, ENV, None)
            cli.save_check(self.profile, ENV, None, "p", checked)

    def test_a_check_without_a_change_is_recorded_for_the_model_it_probed(self):
        self.setup_check()
        self.assertEqual(len(self.probes), 1)
        self.assertIn("--model gpt-6.2-astra -c", self.probes[0])
        self.assertIn('model_reasoning_effort="high"', self.probes[0])
        self.assertIn("[ok] work: last successful VM check", self.status())

    def test_a_change_while_the_check_runs_is_not_certified(self):
        cases = {"change during the probe": {"probe": [NEWER]},
                 "change and change back during the probe": {"probe": [NEWER, CATALOG]},
                 "change after the probe, before setup records it": {"after": [NEWER]},
                 "change and change back after the probe": {"after": [NEWER, CATALOG]}}
        for case, hooks in cases.items():
            with self.subTest(case=case):
                boat_profile.prepare(self.profile, available=CATALOG)
                self.probes.clear()
                cli.receipt_path(self.profile, None).unlink(missing_ok=True)
                self.hooks = hooks
                with self.assertRaisesRegex(cli.SetupError, "changed while the VM check ran"):
                    self.setup_check()
                self.assertEqual(len(self.probes), 1)
                self.assertIn("--model gpt-6.2-astra", self.probes[0])  # What was probed: the earlier lead.
                self.assertFalse(cli.receipt_path(self.profile, None).exists())
                self.assertNotIn("[ok] work: last successful VM check", self.status())

    def test_a_change_before_the_vm_reads_the_lead_starts_no_check(self):
        self.hooks = {"before": [NEWER]}
        with self.assertRaisesRegex(cli.SetupError, "model changed after setup read it"):
            self.setup_check()
        self.assertEqual((self.provisioned, self.probes), ([], []))
        self.assertFalse(cli.receipt_path(self.profile, None).exists())
        self.assertNotIn("[ok] work: last successful VM check", self.status())
        self.hooks = {}
        self.setup_check()  # Rerunning setup checks the model that is applied now.
        self.assertIn("--model gpt-6.3-astra", self.probes[0])
        self.assertIn("[ok] work: last successful VM check", self.status())


class SetupHarness(LeadHarness):
    """Setup and boat-worker verify run whole; T3, sign-in, Boat and the VM are stand-ins."""

    def setUp(self):
        super().setUp()
        self.configure()
        self.probes, self.verified = [], []
        fake = SimpleNamespace(run=self.ssh, DEVNULL=subprocess.DEVNULL, TimeoutExpired=subprocess.TimeoutExpired,
                               CalledProcessError=subprocess.CalledProcessError)
        for patcher in (patch.object(worker, "subprocess", fake), patch.object(worker, "delete_check_vm"),
                        patch.object(worker, "provision", side_effect=lambda name, environment: name),
                        patch.object(cli, "run", self.run_command), patch.object(cli, "add_workspace"),
                        patch.object(cli, "t3_online", self.t3_online), patch.object(cli, "projects", return_value=[]),
                        patch.object(cli, "logged_in", return_value=True), patch.object(cli, "probe", return_value="ok"),
                        patch.object(cli, "boat_records", side_effect=lambda command, key:
                                     [ENV] if key == "environments" else CREDENTIALS)):
            patcher.start()
            self.addCleanup(patcher.stop)

    def ssh(self, argv, **options):
        if "BOAT_OK" in argv[-1]:
            self.probes.append(argv[-1])
        return subprocess.CompletedProcess(argv, 0)

    def run_command(self, *argv):
        if argv[0] == "boat-worker":
            self.verified.append(argv)
            worker.main(list(argv[1:]))

    def setup_again(self, *picker, catalog=CATALOG, replies=None):
        """Rerun setup, keeping the playbook and model set and giving `picker` to the lead-model questions, or with
        `replies` for every question. Returns the whole output, and what was shown for each accept-or-edit
        confirmation since the prompt before it."""
        replies = replies or iter(("", "", *picker, "", ""))
        self.probes.clear()
        output, shown, start = io.StringIO(), [], [0]

        def answer(prompt):
            print(prompt)
            text = output.getvalue()
            if "'edit' to change it" in prompt:
                shown.append(text[start[0]:])
            start[0] = len(text)
            return next(replies)

        with patch("builtins.input", answer), redirect_stdout(output), redirect_stderr(io.StringIO()), \
                patch.object(model_picker, "catalog", **({"return_value": catalog} if isinstance(catalog, dict)
                                                         else {"side_effect": catalog})):
            cli.setup(self.profile, cli.PROFILES[self.profile])
        return output.getvalue(), shown


class SetupWithOverrideTests(SetupHarness):
    """Rerunning setup while the team lead has an owner override. Setup edits the saved baseline only, so every
    confirmation must call it that and show the model that new T3 chats, workers without a role and setup's VM check
    really use."""
    LUNA = {"provider": "codex", "model": "gpt-6-luna", "effort": "low"}
    OPUS = ("set", "lead", "--provider", "claude", "--model", "claude-opus-5-5", "--effort", "high")
    EDIT = ("edit", "codex", "gpt-6-luna", "")  # Luna lists one effort, so it is not asked.

    def assert_shown(self, shown, baselines, lead, source):
        """Each confirmation names its baseline as such, and `lead` as the model in use and checked."""
        text = " / ".join(lead[key] for key in role_models.EXACT)
        self.assertEqual(len(shown), len(baselines), shown)
        for confirmation, baseline in zip(shown, baselines):
            self.assertIn("lead baseline (not used while the owner override is set): "
                          + " / ".join(baseline[key] for key in role_models.EXACT) + "\n", confirmation)
            self.assertIn(f"Lead model after you accept: {text} ({source}). New T3 chats, workers without a role "
                          "and this setup's VM check use it, not the baseline.\n", confirmation)
            self.assertNotIn("\nlead: ", "\n" + confirmation)
            self.assertNotIn("The lead model is the model of your T3 chats", confirmation)

    def assert_used(self, baseline, lead):
        """`baseline` is saved; `lead` is what new chats, workers without a role and the VM check use."""
        self.assertEqual(self.state()["lead"], baseline)
        self.assertEqual((self.selection()["instanceId"], self.selection()["model"],
                          self.selection()["options"][0]["value"]), tuple(lead[key] for key in role_models.EXACT))
        self.assertEqual(worker.worker_plan()[0], lead)
        self.assertEqual(self.check()["lead"], lead)
        command = "codex exec" if lead["provider"] == "codex" else "claude -p"
        probes = [probe for probe in self.probes if command in probe]
        self.assertEqual(len(probes), 1, self.probes)
        self.assertIn("--model " + lead["model"], probes[0])
        self.assertIn(lead["effort"], probes[0])
        self.assertIn("[ok] work: last successful VM check", self.status())

    def test_accepting_and_editing_the_baseline_show_the_lead_in_use_that_is_then_checked(self):
        astra = {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}
        opus = {"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"}
        for argv, lead, source in ((ASTRA, astra, "owner override family:astra"),
                                   (self.OPUS, opus, "owner override model:claude-opus-5-5")):
            for action, replies, baselines in (("accept", ("",), [BASELINE]),
                                               ("edit", self.EDIT, [BASELINE, self.LUNA])):
                with self.subTest(source=source, action=action):
                    self.configure()
                    self.assertEqual(self.roles(*argv)[0], 0)
                    output, shown = self.setup_again(*replies)
                    self.assert_shown(shown, baselines, lead, source)
                    self.assertIn(f"subscription reply ({lead['model']} / {lead['effort']})", output)
                    self.assert_used(baselines[-1], lead)

    def test_a_family_is_shown_as_this_setup_resolves_it(self):
        newest = {"provider": "codex", "model": "gpt-6.3-astra", "effort": "high"}
        for action, replies, baselines in (("accept", ("",), [BASELINE]), ("edit", self.EDIT, [BASELINE, self.LUNA])):
            with self.subTest(action=action):
                self.configure()
                self.assertEqual(self.roles(*ASTRA)[0], 0)
                self.assertEqual(self.record()["lead"]["model"], "gpt-6.2-astra")
                output, shown = self.setup_again(*replies, catalog=NEWER)
                self.assert_shown(shown, baselines, newest, "owner override family:astra")
                self.assertNotIn("gpt-6.2-astra / high", output)
                self.assert_used(baselines[-1], newest)

    def test_a_family_without_a_listed_release_is_shown_as_unusable_and_accepting_saves_nothing(self):
        self.assertEqual(self.roles(*ASTRA)[0], 0)
        before = self.files()
        output = io.StringIO()
        catalog = {"codex": {"gpt-6.2-sol": ["medium"]}, "claudeAgent": {}}
        replies = iter(("", "", ""))

        def answer(prompt):
            print(prompt)
            return next(replies)

        with patch("builtins.input", answer), redirect_stdout(output), redirect_stderr(io.StringIO()), \
                patch.object(model_picker, "catalog", return_value=catalog), \
                self.assertRaisesRegex(boat_profile.ProfileError, "codex / family:astra / high does not resolve"):
            cli.setup(self.profile, cli.PROFILES[self.profile])
        self.assertIn("Lead model after you accept: none; the team lead's owner override codex / family:astra / high does "
                      "not resolve to a currently selectable model and effort. Accepting stops setup and saves nothing; "
                      "change or reset the override with `t3-boat roles` first.", output.getvalue())
        self.assertEqual(self.files(), before)
        self.assertEqual(self.probes, [])

    def test_without_a_lead_override_setup_still_shows_the_choice_as_the_lead_model(self):
        self.roles("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low")  # A worker's only.
        output, shown = self.setup_again(*self.EDIT)
        self.assertIn("\nlead: codex / gpt-6.2-sol / medium\n", shown[0])
        self.assertIn("The lead model is the model of your T3 chats", shown[0])
        self.assertIn("lead: codex / gpt-6-luna / low\nEnter to accept, 'edit' to change it", shown[1])
        for text in ("baseline", "Lead model after you accept"):
            self.assertNotIn(text, output)
        self.assert_used(self.LUNA, self.LUNA)


# One `t3-boat roles ...` command in its own process. It says when it starts to wait for the lock that commands share,
# and, with a `gate` file name, when it has read the profile; it then goes on only once that file exists.
COMMAND = """
import fcntl, sys, time
from importlib.machinery import SourceFileLoader
from pathlib import Path
source, marks, gate, available, *argv = sys.argv[1:]
import json
cli = SourceFileLoader("t3_boat_command", source).load_module()
marks, lock = Path(marks), fcntl.flock

def flock(file, operation):
    if Path(file.name).name == ".boat-setup.lock":
        marks.with_suffix(".waits").touch()
    return lock(file, operation)

def pause():
    if gate:
        marks.with_suffix(".reads").touch()
        while not Path(gate).exists():
            time.sleep(0.02)

def catalog(profile):
    pause()
    return json.loads(available)

def check(profile, attachment, *rest, check=cli.boat_profile.check_attachment):
    result = check(profile, attachment, *rest)
    if "reset" in argv:  # A reset reads no catalog: pause it right after it read the profile.
        pause()
    return result

fcntl.flock, cli.catalog, cli.boat_profile.check_attachment = flock, catalog, check
sys.argv = ["t3-boat", "roles", *argv]
cli.entry()
"""


class ConcurrentChangeTests(LeadHarness):
    """Role changes that run at the same time, each in its own process, as the owner and the team lead run them."""

    LEAD = {"provider": "codex", "family": "astra", "effort": "high"}
    BUILDER = {"provider": "codex", "family": "luna", "effort": "low"}
    SET = {"lead": ("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high"),
           "builder": ("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low")}

    def start(self, name, *argv, gate=""):
        process = subprocess.Popen(
            [sys.executable, "-c", COMMAND, str(ROOT / "bin/t3-boat"), str(self.home / name), str(gate),
             json.dumps(self.available), *argv], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.addCleanup(lambda: (process.poll() is None and process.kill(), process.communicate()))
        return process

    def wait(self, ready, what):
        deadline = time.monotonic() + 60
        while not ready():
            self.assertLess(time.monotonic(), deadline, what)
            time.sleep(0.02)

    def together(self, first, second):
        """Run `first` until it has read the profile, start `second`, and let `first` go on only once `second` waits
        for it (or has finished, when nothing makes it wait). Both must succeed."""
        gate = self.home / "gate"
        for name in ("gate", "first.reads", "first.waits", "second.waits"):
            (self.home / name).unlink(missing_ok=True)
        one = self.start("first", *first, gate=gate)
        self.wait((self.home / "first.reads").exists, "the first command did not read the profile")
        two = self.start("second", *second)
        self.wait(lambda: (self.home / "second.waits").exists() or two.poll() is not None,
                  "the second command neither waited nor finished")
        gate.touch()
        for process in (one, two):
            output, error = process.communicate(timeout=60)
            self.assertEqual((process.returncode, error), (0, ""), output)

    def overrides(self):
        return self.state()["playbook"].get("role_overrides", {})

    def assert_applied(self, lead, builder):
        """The saved overrides, and every file generated from them, name both roles' models."""
        self.assertEqual(self.overrides(), {role: row for role, row in (("lead", lead), ("builder", builder)) if row})
        self.assertEqual(self.record()["profile"], self.state())
        self.assertEqual(self.record()["playbook"]["assignments"]["builder"]["entries"],
                         [builder or {"provider": "codex", "family": "sol", "effort": "medium"}])
        self.assertEqual(self.selection()["model"], "gpt-6.2-astra" if lead else BASELINE["model"])
        self.assertTrue(boat_profile.applied(self.profile))

    def test_changes_of_two_roles_at_the_same_time_are_both_saved(self):
        for order in (("lead", "builder"), ("builder", "lead")):
            with self.subTest(order=order):
                self.configure()
                self.together(self.SET[order[0]], self.SET[order[1]])
                self.assert_applied(self.LEAD, self.BUILDER)

    def test_a_set_and_a_reset_of_two_roles_at_the_same_time_are_both_saved(self):
        for first, second in ((self.SET["lead"], ("reset", "builder")), (("reset", "builder"), self.SET["lead"])):
            with self.subTest(first=first):
                self.configure()
                self.roles(*self.SET["builder"])
                self.together(first, second)
                self.assert_applied(self.LEAD, None)

    def test_direct_calls_at_the_same_time_are_both_saved(self):
        self.configure()
        reading, go = threading.Event(), threading.Event()

        def catalog(profile):
            if threading.current_thread().name == "lead":
                reading.set()
                go.wait(60)
            return self.available

        arguments = {"lead": ("lead", "codex", "astra", None, "high"), "builder": ("builder", "codex", "luna", None, "low")}
        waits, lock = threading.Event(), cli.fcntl.flock

        def flock(file, operation):
            if threading.current_thread().name == "builder" and Path(file.name).name == ".boat-setup.lock":
                waits.set()
            return lock(file, operation)

        with patch.object(cli, "catalog", catalog), patch.object(cli.fcntl, "flock", flock), \
                redirect_stdout(io.StringIO()):
            threads = [threading.Thread(target=cli.set_role, args=(self.profile, *arguments[name]), name=name)
                       for name in ("lead", "builder")]
            threads[0].start()
            self.assertTrue(reading.wait(60))
            threads[1].start()
            self.wait(lambda: waits.is_set() or not threads[1].is_alive(), "the second change did not run")
            go.set()
            for thread in threads:
                thread.join(60)
        self.assert_applied(self.LEAD, self.BUILDER)

    def test_a_change_that_waited_while_setup_selected_another_profile_changes_nothing(self):
        self.configure("codex+claude")
        self.configure("codex-only")  # Each profile is saved; this one is selected.
        with (self.home / ".boat-setup.lock").open("a") as setup:
            cli.fcntl.flock(setup, cli.fcntl.LOCK_EX)
            change = self.start("second", *self.SET["builder"])
            self.wait((self.home / "second.waits").exists, "the command did not wait for setup")
            boat_profile.select_profile("codex+claude")
            boat_profile.prepare("codex+claude")
            before = self.files()
        output, error = change.communicate(timeout=60)
        self.assertEqual(change.returncode, 1, output)
        self.assertIn("T3 Boat roles: setup selected the provider profile codex+claude while this command waited", error)
        self.assertEqual({k: v for k, v in self.files().items() if not k.startswith("second.")},
                         {k: v for k, v in before.items() if not k.startswith("second.")})


class LeadNameTests(LeadHarness):
    """Which role name addresses the team lead, when the playbook or the owner's choice changes it."""

    def test_a_worker_role_lead_keeps_its_command_and_a_lead_without_a_role_its_baseline(self):
        self.configure(lead_role=None, roles={"lead": 1, "builder": 1})
        self.check_vm()
        code, output, error = self.roles(*ASTRA)
        self.assertEqual((code, error), (0, ""), output)
        row = {"provider": "codex", "family": "astra", "effort": "high"}
        self.assertEqual(self.state()["playbook"]["role_overrides"], {"lead": row})
        self.assertEqual(worker.role_entries("lead"), [row])
        self.assertEqual(self.selection()["model"], BASELINE["model"])
        self.assertEqual(worker.worker_plan()[0], BASELINE)
        self.assertIn("T3 team lead\t-\tcodex\tmodel:gpt-6.2-sol\tmedium\tprofile lead model", self.roles()[1])
        self.assertIn(playbook_skills.approval_rule(None), self.skill())
        self.assertEqual(self.roles("reset", "lead")[0], 0)
        self.assertNotIn("role_overrides", self.state()["playbook"])
        self.assertIn("[ok] work: last successful VM check", self.status())

    def test_no_other_name_addresses_the_team_lead(self):
        for lead_role, roles in (("lead", None), ("planner", {"planner": 1, "builder": 1}), (None, {"builder": 1}),
                                 (None, {"lead": 1, "builder": 1})):
            with self.subTest(lead_role=lead_role, roles=roles):
                self.configure("codex-only", lead_role=lead_role, roles=roles)
                before = self.files()
                for argv in (("set", "@lead", *ASTRA[2:]), ("reset", "@lead")):
                    code, output, error = self.roles(*argv)
                    self.assertEqual(code, 1, output)
                    self.assertIn("'@lead' is not a role of harbor-crew", error)
                self.assertEqual(self.files(), before)

    def choose(self, *replies):
        """Setup's playbook question for the attached package, answered with `replies`."""
        output = io.StringIO()
        with patch("builtins.input", side_effect=list(replies)), redirect_stdout(output):
            attachment, package = cli.choose_playbook(self.profile, self.state()["playbook"])
        return attachment, package, output.getvalue()

    def accept(self, attachment, package):
        """Save the choice as setup does once the owner accepts the lead model."""
        loaded = boat_profile.check_attachment(self.profile, attachment, package)
        boat_profile.prepare(self.profile, {"lead": BASELINE, "playbook": attachment}, loaded=loaded)

    def test_setup_renaming_the_lead_keeps_its_override_and_the_profile_valid(self):
        team = {"provider": "codex", "model": "gpt-6-luna", "effort": "low"}
        for reply, name in (("coordinator", "coordinator"), ("none", "lead")):
            with self.subTest(reply=reply):
                self.configure("codex-only", lead_role="planner", roles={"planner": 1, "coordinator": 1})
                self.roles("set", "planner", "--provider", "codex", "--model", "gpt-6-luna", "--effort", "low")
                self.roles("set", "coordinator", "--provider", "codex", "--family", "astra", "--effort", "high")
                attachment, package, output = self.choose("", reply)
                worker_row = {"provider": "codex", "family": "astra", "effort": "high"}
                self.assertEqual(attachment["role_overrides"],
                                 {name: team, **({} if name == "coordinator" else {"coordinator": worker_row})})
                self.assertIn(f"the team lead's owner override codex / model:gpt-6-luna / low is kept under its new "
                              f"name {name!r}", output)
                if name == "coordinator":
                    self.assertIn("the owner override codex / family:astra / high of the worker role 'coordinator' "
                                  "is removed", output)
                self.accept(attachment, package)
                self.assertEqual(self.selection()["model"], "gpt-6-luna")
                self.assertEqual(worker.worker_plan()[0], team)


@unittest.skipUnless(shutil.which("node"), "the live catalog is read with node (lib/model_snapshot.mjs)")
class StartupResolutionTests(LeadHarness):
    """The container start, `t3-boat serve`, run as the container runs it: it prepares the profile before T3 runs,
    then execs `t3`, here tests/fake_t3.py, which serves T3's environment probe and catalog RPC on the port it is
    given. A team lead's family override is resolved once more, in that T3's live catalog, after it starts.

    What these tests show is what t3-boat writes for T3 (its settings file, skill, instructions, applied record and
    the VM check ledger) and what every t3-boat consumer reads. That the running T3 reloads the settings file it
    serves new chats from is T3's own behaviour, which the fake does not have."""

    def setUp(self):
        super().setUp()
        self.fake = self.home / "fake-t3"
        (self.fake / "bin").mkdir(parents=True)
        command = self.fake / "bin/t3"
        command.write_text(f"#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(ROOT / 'tests/fake_t3.py'))}"
                           ' "$@"\n')
        command.chmod(0o755)
        self.configure()
        self.assertEqual(self.roles(*ASTRA)[0], 0)  # Resolved to gpt-6.2-astra by the running T3 of that time.
        self.servers = []

    def environment(self):
        return {"HOME": str(self.home), "PATH": f"{self.fake / 'bin'}:{os.environ['PATH']}",
                "PYTHONDONTWRITEBYTECODE": "1", "T3_BOAT_T3_PORT": str(self.port), "FAKE_T3_DIR": str(self.fake),
                "FAKE_T3_DELAY": "0.5"}

    def list_models(self, catalog):
        """Change what the running fake T3 lists, in one step: it may be reading the file."""
        (self.fake / "catalog.json.new").write_text(json.dumps(catalog))
        os.replace(self.fake / "catalog.json.new", self.fake / "catalog.json")

    def serve(self, catalog, not_ready=0):
        """Start `t3-boat serve` with T3 stopped; it is up once the fake T3 serves. Returns the process."""
        self.list_models(catalog)
        (self.fake / "not_ready").write_text(str(not_ready))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        environment = self.environment()
        self.log = self.fake / f"container-{len(self.servers)}.log"
        with self.log.open("w") as log:
            server = subprocess.Popen([sys.executable, str(ROOT / "bin/t3-boat"), "serve"], env=environment,
                                      stdin=subprocess.DEVNULL, stdout=log, stderr=log)
        self.servers.append(server)
        self.addCleanup(self.stop, server)
        return server

    def stop(self, server):
        if server.poll() is None:
            server.terminate()
            server.wait(10)
        self.wait(lambda: not self.resolvers(), "the one-time resolution to end")

    def files(self):
        return {path: data for path, data in super().files().items() if not path.startswith("fake-t3/")}

    def resolvers(self):
        """The running one-time resolutions this test started (boat_profile.py --after-start)."""
        found = []
        for entry in Path("/proc").iterdir():
            try:
                if (entry.name.isdigit() and b"--after-start" in (entry / "cmdline").read_bytes()
                        and f"FAKE_T3_DIR={self.fake}".encode() in (entry / "environ").read_bytes().split(b"\0")):
                    found.append(int(entry.name))
            except OSError:
                pass
        return found

    def wait(self, ready, what, timeout=60):
        deadline = time.monotonic() + timeout
        while not ready():
            self.assertLess(time.monotonic(), deadline, f"timed out waiting for {what}")
            time.sleep(0.1)

    def events(self, kind):
        path = self.fake / "events.jsonl"
        lines = path.read_text().splitlines() if path.exists() else []
        return [event for event in map(json.loads, lines) if event["event"] == kind]

    def started(self, server):
        """Wait until the T3 that `server` execs serves, then for its one-time resolution to end; returns the log."""
        self.wait(lambda: len(self.events("serving")) == len(self.servers), "T3 to serve")
        self.wait(lambda: not self.resolvers(), "the one-time resolution to end")
        self.assertIsNone(server.poll(), self.log.read_text())  # T3 is still running.
        return self.log.read_text()

    def assert_everywhere(self, model):
        """Every file t3-boat writes for T3, and every t3-boat consumer, names `model` as the lead model."""
        exact = {"provider": "codex", "model": model, "effort": "high"}
        self.assertEqual(self.selection(), {"instanceId": "codex", "model": model,
                                            "options": [{"id": "reasoningEffort", "value": "high"}]})
        for base in (".codex", ".claude"):
            self.assertIn(f"| lead | codex | {model} | reasoningEffort=high | owner override (family:astra) |",
                          self.skill(base))
        for name in (".codex/AGENTS.md", ".claude/CLAUDE.md"):
            self.assertIn(f"The lead model of new T3 chats is codex / {model} / reasoningEffort=high",
                          self.instructions(name))
        self.assertEqual(role_models.exact(self.record()["lead"]), exact)
        self.assertEqual(worker.worker_plan()[0], exact)
        self.assertEqual(self.check()["lead"], exact)
        self.assertIn(f"Lead model: codex / {model} / high (owner override)", self.status())
        self.assertIn(f"Lead model of new T3 chats: codex / {model} / high (owner override)", self.roles()[1])

    def test_a_start_resolves_the_family_in_the_live_catalog_of_the_t3_it_execs(self):
        self.check_vm()
        server = self.serve(NEWER)
        log = self.started(server)
        self.assert_everywhere("gpt-6.3-astra")
        self.assertIn("the team lead's model of new T3 chats is now codex / gpt-6.3-astra / reasoningEffort=high", log)
        self.assertEqual(self.check()["generation"], 2)
        self.assertIn("[missing] work: last successful VM check", self.status())
        # T3 replaced the container start's process: same PID, the arguments and folder as before.
        [started] = self.events("exec")
        self.assertEqual((started["pid"], started["argv"], started["cwd"]),
                         (server.pid, ["--no-browser", "--host", "0.0.0.0", "--port", str(self.port)], str(self.home)))
        # Only the catalog of the override's own provider is read.
        self.assertEqual({event["payload"]["instanceId"] for event in self.events("rpc")}, {"codex"})
        server.terminate()
        self.assertEqual(server.wait(10), -signal.SIGTERM)  # The container's stop signal reaches T3 itself.

    def test_a_start_without_the_applied_record_applies_the_profile_once_t3_serves(self):
        (self.home / f"profiles/{self.profile}.applied.json").unlink()
        server = self.serve(NEWER)
        log = self.started(server)
        self.assertIn("cannot be resolved until T3 serves its live model catalog", log)  # Before T3 ran.
        self.assert_everywhere("gpt-6.3-astra")

    def test_a_playbook_restored_after_an_unapplied_start_is_applied_at_the_next_start(self):
        package = self.home / "teams/roles"
        package.rename(self.home / "teams/away")
        first = self.serve(CATALOG)
        self.assertIn("T3 starts without the codex+claude profile", self.started(first))
        self.assertFalse((self.home / f"profiles/{self.profile}.applied.json").exists())
        self.assertNotIn("defaultModelSelection", json.loads((self.home / ".t3/userdata/settings.json").read_text()))
        self.assertEqual(self.events("rpc"), [])  # Nothing to resolve for a profile that is not applied.
        self.stop(first)
        (self.home / "teams/away").rename(package)
        self.started(self.serve(CATALOG))
        self.assert_everywhere("gpt-6.2-astra")

    def test_a_provider_that_is_not_ready_yet_is_asked_again(self):
        server = self.serve(NEWER, not_ready=2)
        self.started(server)
        self.assert_everywhere("gpt-6.3-astra")
        self.assertGreater(len(self.events("rpc")), 2)

    def test_a_start_without_a_family_override_of_the_lead_reads_no_catalog(self):
        self.roles("set", "lead", "--provider", "codex", "--model", "gpt-6.2-astra", "--effort", "high")
        before = self.files()
        self.started(self.serve(NEWER))
        self.assertEqual(self.files(), before)
        self.assertEqual(self.events("rpc"), [])

    def test_a_t3_that_serves_no_catalog_in_time_leaves_the_last_resolution(self):
        before, run = self.files(), boat_profile.run_path().read_bytes()
        line = boat_profile.resolve_after_start(self.profile, wait=0.3, poll=0.1)  # live_catalog: None (setUp).
        self.assertIn("T3 served no selectable codex models within 0.3 seconds", line)
        self.assertEqual((self.files(), boat_profile.run_path().read_bytes()), (before, run))

    # Each lead: its override, the exact lead before, the newer exact lead, and the catalogs T3 serves before and after.
    # The other provider lists nothing after.
    OPUS = ("set", "lead", "--provider", "claude", "--family", "opus", "--effort", "high")
    LEADS = {
        "codex": (ASTRA, "gpt-6.2-astra", "gpt-6.3-astra", {"codex": NEWER["codex"], "claudeAgent": {}}),
        "claudeAgent": (OPUS, "claude-opus-5-5", "claude-opus-5-6",
                        {"codex": {}, "claudeAgent": {**CATALOG["claudeAgent"], "claude-opus-5-6": ["medium", "high"]}}),
    }

    def lead_of(self, provider):
        """The override of the lead of `provider`, applied and covered by a VM check, and what LEADS says of it."""
        argv, old, new, newer = self.LEADS[provider]
        self.configure()
        self.assertEqual(self.roles(*argv)[0], 0)
        self.assertEqual(self.record()["lead"]["model"], old)
        self.check_vm()
        self.assertIn("[ok] work: last successful VM check", self.status())
        return old, new, newer, self.check()["generation"]

    def assert_moved(self, provider, model, generation):
        """The lead is `model` in T3's settings, the skills, the applied record and for workers, in the generation
        after `generation`, so the earlier VM check does not cover it."""
        exact = {"provider": provider, "model": model, "effort": "high"}
        self.assertEqual(self.selection(), {"instanceId": provider, "model": model, "options": [
            {"id": boat_profile.OPTION[provider], "value": "high"}]})
        for base in (".codex", ".claude"):
            self.assertIn(f"| lead | {provider} | {model} | {boat_profile.OPTION[provider]}=high | owner override",
                          self.skill(base))
        self.assertEqual(role_models.exact(self.record()["lead"]), exact)
        self.assertEqual(worker.worker_plan()[0], exact)
        self.assertEqual(self.check(), {"lead": exact, "generation": generation + 1})
        report = self.status()
        self.assertIn(f"Lead model: {provider} / {model} / high (owner override)", report)
        self.assertIn("[missing] work: last successful VM check", report)

    def test_a_start_moves_the_lead_once_while_the_other_provider_lists_nothing(self):
        for provider in self.LEADS:
            with self.subTest(lead=provider):
                old, new, newer, generation = self.lead_of(provider)
                server = self.serve(newer)
                self.assertIn(f"the team lead's model of new T3 chats is now {provider} / {new} / ", self.started(server))
                self.assert_moved(provider, new, generation)
                self.stop(server)
                server = self.serve(newer)  # Another start finds the same model: no second move.
                self.assertIn("is current in the live T3 catalog", self.started(server))
                self.assert_moved(provider, new, generation)
                self.stop(server)

    def test_a_worker_reset_moves_the_lead_once_while_the_other_provider_lists_nothing(self):
        for provider in self.LEADS:
            with self.subTest(lead=provider):
                old, new, newer, generation = self.lead_of(provider)
                server = self.serve(CATALOG)
                self.started(server)
                self.assertEqual(self.check()["generation"], generation)
                self.list_models(newer)
                for attempt in ("first", "second"):
                    result = subprocess.run([sys.executable, str(ROOT / "bin/t3-boat"), "roles", "reset", "builder"],
                                            env=self.environment(), stdin=subprocess.DEVNULL, capture_output=True,
                                            text=True, timeout=60)
                    self.assertEqual((result.returncode, result.stderr), (0, ""))
                    move = f"Lead model of new T3 chats: {provider} / {old} / high -> {provider} / {new} / high"
                    self.assertEqual(move in result.stdout, attempt == "first", result.stdout)
                    self.assertEqual(cli.VM_CHECK in result.stdout, attempt == "first", result.stdout)
                    self.assert_moved(provider, new, generation)
                self.stop(server)

    def resolve(self, wait=0.6):
        """The one-time resolution, in this process, in the live catalog of the fake T3 that serves now."""
        with patch.dict(os.environ, self.environment()), patch.object(boat_profile, "live_catalog", LIVE_CATALOG), \
                redirect_stderr(io.StringIO()):
            return boat_profile.resolve_after_start(self.profile, wait=wait, poll=0.1)

    def refreshed(self):
        return {event["payload"]["instanceId"] for event in self.events("rpc")}

    def test_the_lead_never_comes_from_the_other_provider(self):
        # The other provider's only model has the family of the lead's override, and it is healthy.
        others = {"codex": {"claudeAgent": {"claude-astra-9": ["high"], "gpt-6.9-astra": ["high"]}, "codex": {}},
                  "claudeAgent": {"codex": {"gpt-9-opus": ["high"], "claude-opus-9": ["high"]}, "claudeAgent": {}}}
        for provider, listed in others.items():
            with self.subTest(lead=provider):
                old, new, newer, generation = self.lead_of(provider)
                server = self.serve(CATALOG)
                self.started(server)
                before, checked = self.files(), self.check()
                (self.fake / "events.jsonl").unlink()
                self.list_models(listed)
                # The override was resolved before: that resolution is kept, and so is its VM check.
                self.assertIn(f"T3 served no selectable {provider} models within 0.6 seconds", self.resolve())
                self.assertEqual(self.refreshed(), {provider})
                self.assertGreater(len(self.events("rpc")), 1)  # Asked again until the deadline.
                self.assertEqual((self.files(), self.check()), (before, checked))
                self.assertIn("[ok] work: last successful VM check", self.status())
                # No resolution of this override is recorded: the profile stays unapplied.
                (self.home / f"profiles/{self.profile}.applied.json").unlink()
                with redirect_stderr(io.StringIO()):
                    boat_profile.prepare(self.profile)  # As a container start does, before T3 serves.
                self.assertIn(f"T3 served no selectable {provider} models", self.resolve())
                self.assertFalse((self.home / f"profiles/{self.profile}.applied.json").exists())
                self.assertNotIn("defaultModelSelection",
                                 json.loads((self.home / ".t3/userdata/settings.json").read_text()))
                self.assertIn("[missing] Global profile codex+claude applied", self.status())
                # Once its own provider lists models, it is resolved there.
                self.list_models(newer)
                self.resolve(wait=30)
                self.assert_moved(provider, new, generation)
                self.assertEqual(self.refreshed(), {provider})
                self.stop(server)
                (self.fake / "events.jsonl").unlink()
                self.servers.clear()

    def test_a_lead_moved_to_the_other_provider_while_a_start_waits_is_resolved_in_its_own_catalog(self):
        self.lead_of("codex")
        server = self.serve(CATALOG)
        self.started(server)
        opus = dict(CATALOG["claudeAgent"], **{"claude-opus-5-6": ["medium", "high"]})
        self.list_models({"codex": NEWER["codex"], "claudeAgent": opus})

        def changed_meanwhile(provider):
            found = LIVE_CATALOG(provider)
            if provider == "codex":  # The owner's change lands between this read and what the start does with it.
                self.assertEqual(self.roles(*self.OPUS)[0], 0)
            return found

        with patch.dict(os.environ, self.environment()), patch.object(boat_profile, "live_catalog", changed_meanwhile):
            line = boat_profile.resolve_after_start(self.profile, wait=10, poll=0.1)
        self.assertIn("is now claudeAgent / claude-opus-5-6 / effort=high", line)
        self.assertEqual(self.selection()["model"], "claude-opus-5-6")


class LateResponseTests(SetupHarness):
    """A model list that T3 was asked for before another change was applied, and that arrives after it. It must not
    undo that change. Models are never compared by version: a model that T3 really withdrew is still replaced."""

    OLD = {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}
    NEW = {"provider": "codex", "model": "gpt-6.3-astra", "effort": "high"}

    def setUp(self):
        super().setUp()
        self.assertEqual(self.roles(*ASTRA)[0], 0)
        self.listed, self.asked, self.lines, self.thread = CATALOG, [], [], None
        self.waiting, self.release = threading.Event(), threading.Event()

    def live_catalog(self, provider):
        """What T3 lists when it is asked; the answer to the first request arrives only after `release`."""
        answer = {provider: self.listed[provider]}
        self.asked.append(provider)
        if len(self.asked) == 1:
            self.waiting.set()
            self.assertTrue(self.release.wait(60))
        return answer

    def start(self, listed):
        """A container start whose first request T3 answers with `listed`, late."""
        self.listed = listed
        patcher = patch.object(boat_profile, "live_catalog", self.live_catalog)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.thread = threading.Thread(target=lambda: self.lines.append(
            boat_profile.resolve_after_start(self.profile, wait=30, poll=0.01)))
        self.thread.start()
        self.addCleanup(self.arrive)
        self.assertTrue(self.waiting.wait(60))

    def arrive(self):
        self.release.set()
        self.thread.join(60)
        self.assertFalse(self.thread.is_alive())

    def in_use(self):
        """The lead model in T3's settings, the applied record, a worker without a role, and what a check covers."""
        selection = self.selection()
        return [{"provider": selection["instanceId"], "model": selection["model"],
                 "effort": selection["options"][0]["value"]},
                role_models.exact(self.record()["lead"]), worker.worker_plan()[0], self.check()["lead"]]

    def assert_lead(self, lead, generation, receipt):
        self.assertEqual(self.in_use(), [lead] * 4)
        self.assertIn(f"| lead | codex | {lead['model']} |", self.skill())
        self.assertIn(f"codex / {lead['model']} / reasoningEffort=high", self.instructions(".codex/AGENTS.md"))
        self.assertEqual(self.check()["generation"], generation)
        self.assertIn(f"[{receipt}] work: last successful VM check", self.status())

    def assert_probed(self, lead):
        [probe] = [probe for probe in self.probes if "codex exec" in probe]
        self.assertIn("--model " + lead["model"] + " -c", probe)

    def test_a_start_response_that_arrives_between_setup_and_its_vm_check_does_not_undo_setup(self):
        generation = self.check()["generation"]
        self.start(CATALOG)
        self.listed = NEWER
        vm_check = cli.vm_check

        def late(*args):
            self.arrive()
            return vm_check(*args)

        with patch.object(cli, "vm_check", late):
            shown = self.setup_again("", catalog=NEWER)[1]
        self.assertIn("Lead model after you accept: codex / gpt-6.3-astra / high", shown[0])
        self.assert_probed(self.NEW)
        self.assert_lead(self.NEW, generation + 1, "ok")
        self.assertEqual(self.asked, ["codex", "codex"])  # The late answer was dropped and T3 was asked again.
        self.assertIn("gpt-6.3-astra / reasoningEffort=high is current", self.lines[0])

    def test_a_start_response_that_arrives_after_setups_vm_check_does_not_undo_setup(self):
        generation = self.check()["generation"]
        self.start(CATALOG)
        self.listed = NEWER
        self.setup_again("", catalog=NEWER)
        self.assert_probed(self.NEW)
        self.assert_lead(self.NEW, generation + 1, "ok")
        self.arrive()
        self.assert_lead(self.NEW, generation + 1, "ok")

    def test_a_late_response_does_not_undo_a_setup_that_confirmed_the_lead_already_in_use(self):
        boat_profile.prepare(self.profile, available=NEWER)
        generation = self.check()["generation"]
        self.start(CATALOG)  # T3 lists the newer model again only after this answer.
        self.listed = NEWER
        self.setup_again("", catalog=NEWER)
        self.assert_lead(self.NEW, generation, "ok")  # The lead did not change, so neither did its generation.
        self.arrive()
        self.assert_lead(self.NEW, generation, "ok")

    def test_a_model_withdrawn_after_setup_is_replaced_when_the_late_response_is_asked_for_again(self):
        generation = self.check()["generation"]
        self.start(CATALOG)
        self.setup_again("", catalog=NEWER)
        self.assert_lead(self.NEW, generation + 1, "ok")
        self.listed = CATALOG  # T3 withdrew the newer model.
        self.arrive()
        self.assertEqual(len(self.asked), 2)
        self.assert_lead(self.OLD, generation + 2, "missing")
        self.assertIn("is now codex / gpt-6.2-astra", self.lines[0])

    def test_a_model_withdrawn_before_a_later_start_is_replaced(self):
        self.setup_again("", catalog=NEWER)
        generation = self.check()["generation"]
        self.assert_lead(self.NEW, generation, "ok")
        self.start(CATALOG)
        self.arrive()
        self.assertEqual(len(self.asked), 1)
        self.assert_lead(self.OLD, generation + 1, "missing")

    def test_a_late_response_that_nothing_overtook_is_applied(self):
        generation = self.check()["generation"]
        self.check_vm()
        self.start(NEWER)
        self.arrive()
        self.assertEqual(len(self.asked), 1)
        self.assert_lead(self.NEW, generation + 1, "missing")

    def test_a_late_response_for_an_earlier_override_changes_nothing(self):
        changes = {"exact model": ("set", "lead", "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "high"),
                   "reset": ("reset", "lead")}
        for case, argv in changes.items():
            with self.subTest(case=case):
                self.configure()
                self.assertEqual(self.roles(*ASTRA)[0], 0)
                self.asked.clear()
                self.waiting.clear()
                self.release.clear()
                self.lines.clear()
                self.start(NEWER)
                self.assertEqual(self.roles(*argv)[0], 0)
                self.check_vm()
                before, checked = self.files(), self.check()
                self.arrive()
                self.assertEqual((self.files(), self.check(), self.lines), (before, checked, [None]))
                self.assertIn("[ok] work: last successful VM check", self.status())

    def test_a_late_response_for_a_profile_that_is_no_longer_selected_changes_nothing(self):
        self.configure("codex-only")
        self.configure("codex+claude")
        self.assertEqual(self.roles(*ASTRA)[0], 0)
        self.start(NEWER)
        boat_profile.select_profile("codex-only")
        with redirect_stderr(io.StringIO()):
            boat_profile.prepare("codex-only")
        before = self.files()
        self.arrive()
        self.assertEqual(self.files(), before)
        self.assertEqual(len(self.asked), 1)

    def test_a_late_response_for_a_profile_deselected_without_an_apply_changes_nothing(self):
        self.start(NEWER)
        boat_profile.select_profile("codex-only")  # As setup saves it before the restart it asks for.
        before = self.files()
        self.arrive()
        self.assertEqual(self.files(), before)

    def test_a_list_that_a_role_change_read_before_a_start_moved_the_lead_does_not_move_it_back(self):
        boat_profile.prepare(self.profile, available=CATALOG)
        answers = iter((CATALOG, NEWER))

        def catalog(profile):
            answer = next(answers)
            if answer is CATALOG:  # The start applies the newer model while this answer is on its way.
                boat_profile.prepare(self.profile, available=NEWER)
            return answer

        output = io.StringIO()
        with patch.object(cli, "catalog", catalog), redirect_stdout(output):
            cli.set_role(self.profile, "builder", "codex", "luna", None, "low")
        self.assertEqual(self.in_use(), [self.NEW] * 4)
        self.assertEqual(self.state()["playbook"]["role_overrides"]["builder"]["family"], "luna")

    def test_a_list_that_setup_read_before_a_start_moved_the_lead_is_read_and_shown_again(self):
        generation = self.check()["generation"]
        lists = iter((CATALOG, NEWER))
        accept, done = boat_profile.prepare, []

        def overtaken(name, *args, **options):
            if not done:  # The start applies the newer model just before the owner's accept is applied.
                done.append(True)
                accept(name, available=NEWER)
            return accept(name, *args, **options)

        with patch.object(model_picker, "prepare", overtaken):
            output, shown = self.setup_again("", "", catalog=lists)
        self.assertEqual(len(shown), 2)
        self.assertIn("Lead model after you accept: codex / gpt-6.2-astra / high", shown[0])
        self.assertIn("Lead model after you accept: codex / gpt-6.3-astra / high", shown[1])
        self.assert_probed(self.NEW)
        self.assert_lead(self.NEW, generation + 1, "ok")

    def checked_old_lead(self):
        """6.2 is in use and a VM check covers it. Returns what a check covers and the installation's files."""
        self.configure()
        self.assertEqual(self.roles(*ASTRA)[0], 0)
        self.check_vm()
        self.asked.clear()
        self.waiting.clear()
        self.release.clear()
        self.lines.clear()
        checked = self.check()
        self.assert_lead(self.OLD, checked["generation"], "ok")
        return checked, self.files()

    def start_confirms(self, checked, before):
        """A whole container start, while another command's answer, which lists 6.3, is on its way: T3 has withdrawn
        6.3, so the start finds 6.2 current. It ends after one request and changes neither the lead nor its VM check."""
        kept = [boat_profile.ledger_path(self.profile), cli.receipt_path(self.profile, None)]
        contents = [path.read_bytes() for path in kept]
        self.start(CATALOG)
        self.arrive()
        self.assertEqual(self.asked, ["codex"])
        self.assertIn("gpt-6.2-astra / reasoningEffort=high is current", self.lines[0])
        self.assertEqual((self.files(), self.check()), (before, checked))
        self.assertEqual([path.read_bytes() for path in kept], contents)

    def test_a_role_change_drops_a_list_that_was_on_its_way_when_a_start_confirmed_the_lead(self):
        for role, family, effort in (("lead", "astra", "high"), ("builder", "luna", "low")):
            with self.subTest(role=role):
                checked, before = self.checked_old_lead()
                answers = []

                def catalog(profile):
                    answers.append(CATALOG if answers else NEWER)
                    if len(answers) == 1:
                        self.start_confirms(checked, before)
                    return answers[-1]

                output = io.StringIO()
                with patch.object(cli, "catalog", catalog), redirect_stdout(output):
                    cli.set_role(self.profile, role, "codex", family, None, effort)
                self.assert_lead(self.OLD, checked["generation"], "ok")
                self.assertEqual(answers, [NEWER, CATALOG])
                self.assertNotIn("Lead model of new T3 chats:", output.getvalue())
                self.assertNotIn("rerun it", output.getvalue())
                overrides = self.state()["playbook"]["role_overrides"]
                self.assertEqual(overrides["lead"], {"provider": "codex", "family": "astra", "effort": "high"})
                self.assertEqual(overrides[role], {"provider": "codex", "family": family, "effort": effort})

    def setup_while_a_start_confirms(self, moment):
        """Setup reads a list with 6.3, and a start confirms 6.2 `moment`: "before display" (the list is on its way),
        "after prompt" (the owner is asked to accept) or "before save" (the owner accepted). Returns what setup showed
        for each confirmation, the lists it read and what the VM check covered before."""
        checked, before = self.checked_old_lead()
        answers, commit, confirmed = [], boat_profile.prepare, []

        def confirm():
            if not confirmed:
                confirmed.append(True)
                self.start_confirms(checked, before)

        def catalog(profile):
            answers.append(CATALOG if answers else NEWER)
            if moment == "before display":
                confirm()
            return answers[-1]

        def replies():
            yield from ("", "")
            if moment == "after prompt":
                confirm()
            yield from ("", "", "", "")

        def prepare(*args, **options):
            if moment == "before save":
                confirm()
            return commit(*args, **options)

        with patch.object(model_picker, "prepare", prepare):
            output, shown = self.setup_again(catalog=catalog, replies=replies())
        self.assertTrue(confirmed)
        return output, shown, answers, checked

    def test_setup_shows_the_lead_again_when_a_start_confirmed_it_while_setup_held_an_older_list(self):
        for moment in ("before display", "after prompt", "before save"):
            with self.subTest(moment=moment):
                output, shown, answers, checked = self.setup_while_a_start_confirms(moment)
                self.assert_probed(self.OLD)
                self.assert_lead(self.OLD, checked["generation"], "ok")
                self.assertEqual(answers, [NEWER, CATALOG])
                self.assertEqual(len(shown), 2)
                self.assertIn("Lead model after you accept: codex / gpt-6.3-astra / high", shown[0])
                self.assertIn("nothing was saved yet", shown[1])
                self.assertIn("Lead model after you accept: codex / gpt-6.2-astra / high", shown[1])
                self.assertEqual(self.state()["playbook"]["role_overrides"],
                                 {"lead": {"provider": "codex", "family": "astra", "effort": "high"}})

    def around_the_commit(self, before=None, after=None):
        """Run `before` just before, or `after` just after, the first commit of a role command's change. The command
        runs in this thread and holds no state lock at either moment; the container start runs in its own thread."""
        commit, pending = boat_profile.prepare, [True]

        def prepare(*args, **options):
            if threading.current_thread() is self.thread or not pending:
                return commit(*args, **options)
            pending.clear()
            if before:
                before()
            result = commit(*args, **options)
            if after:
                after()
            return result

        return patch.object(boat_profile, "prepare", prepare)

    def use_the_old_model_as_the_baseline(self):
        """The baseline and the family's current release are both 6.2, and a VM check covers it."""
        boat_profile.prepare(self.profile, dict(self.state(), lead=self.OLD), available=CATALOG)
        self.check_vm()
        generation = self.check()["generation"]
        self.assert_lead(self.OLD, generation, "ok")
        return generation

    def test_a_reset_after_a_start_moved_the_lead_prints_the_model_that_it_replaced(self):
        for argv in (("reset", "lead"), ("reset", "--all")):
            with self.subTest(argv=argv):
                self.configure()
                self.assertEqual(self.roles(*ASTRA)[0], 0)
                self.asked.clear()
                self.waiting.clear()
                self.release.clear()
                self.lines.clear()
                generation = self.use_the_old_model_as_the_baseline()
                self.start(NEWER)
                moved = []

                def start_commits():
                    self.arrive()
                    moved.append(self.check())

                with self.around_the_commit(before=start_commits):
                    code, output, error = self.roles(*argv)
                self.assertEqual((code, error), (0, ""), output)
                self.assertEqual(moved, [{"lead": self.NEW, "generation": generation + 1}])
                self.assertIn("Lead model of new T3 chats: codex / gpt-6.3-astra / high -> codex / gpt-6.2-astra / high. "
                              "Existing chats keep their model.\n", output)
                self.assertEqual(output.count("Lead model of new T3 chats:"), 1)
                self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup\n", output)
                self.assert_lead(self.OLD, generation + 2, "missing")

    def test_a_reset_before_a_late_response_prints_no_model_change_and_keeps_the_vm_check(self):
        generation = self.use_the_old_model_as_the_baseline()
        self.start(NEWER)
        with self.around_the_commit(after=self.arrive):
            code, output, error = self.roles("reset", "lead")
        self.assertEqual((code, error), (0, ""), output)
        self.assertIn("lead: codex / family:astra / high (owner override) -> "
                      "codex / model:gpt-6.2-astra / high (profile lead model)\n", output)
        self.assertNotIn("Lead model of new T3 chats:", output)
        self.assertNotIn("rerun it", output)
        self.assertEqual(self.lines, [None])
        self.assert_lead(self.OLD, generation, "ok")

    def test_a_change_before_a_start_moves_the_lead_does_not_print_the_starts_change(self):
        changes = {"set": ("set", "builder", "--provider", "codex", "--family", "luna", "--effort", "low"),
                   "reset": ("reset", "builder"),
                   "set lead": ("set", "lead", "--provider", "codex", "--family", "astra", "--effort", "high")}
        for case, argv in changes.items():
            with self.subTest(case=case):
                self.configure()
                self.assertEqual(self.roles(*ASTRA)[0], 0)
                self.asked.clear()
                self.waiting.clear()
                self.release.clear()
                self.lines.clear()
                self.check_vm()
                generation = self.check()["generation"]
                self.start(CATALOG)

                def start_commits():
                    self.assertEqual(self.check(), {"lead": self.OLD, "generation": generation})
                    self.listed = NEWER
                    self.arrive()

                with self.around_the_commit(after=start_commits):
                    code, output, error = self.roles(*argv)
                self.assertEqual((code, error), (0, ""), output)
                self.assertNotIn("Lead model of new T3 chats:", output)
                self.assertNotIn("rerun it", output)
                self.assertIn("is now codex / gpt-6.3-astra", self.lines[0])
                self.assert_lead(self.NEW, generation + 1, "missing")

    def test_a_set_that_asks_t3_again_prints_the_change_of_the_attempt_that_was_saved(self):
        self.check_vm()
        generation = self.check()["generation"]
        self.start(NEWER)
        with self.around_the_commit(before=self.arrive):
            code, output, error = self.roles("set", "lead", "--provider", "codex", "--model", "gpt-6.2-astra",
                                             "--effort", "high")
        self.assertEqual((code, error), (0, ""), output)
        self.assertEqual(output.count("Lead model of new T3 chats:"), 1)
        self.assertIn("Lead model of new T3 chats: codex / gpt-6.3-astra / high -> codex / gpt-6.2-astra / high. ", output)
        self.assertEqual(output.count("lead: codex / family:astra / high (owner override) -> "), 1)
        self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup\n", output)
        self.assert_lead(self.OLD, generation + 2, "missing")

    OTHER = {"provider": "codex", "model": "gpt-6.2-sol", "effort": "high"}

    def after_a_start_without_the_family(self, baseline):
        """A VM check covers 6.2; then a container start finds no model of the lead's family, so the profile is not
        applied. T3 lists the family again before the owner's next command. Returns the checked generation."""
        self.configure()
        self.assertEqual(self.roles(*ASTRA)[0], 0)
        boat_profile.prepare(self.profile, dict(self.state(), lead=baseline), available=CATALOG)
        self.check_vm()
        generation = self.check()["generation"]
        self.assert_lead(self.OLD, generation, "ok")
        self.asked.clear()
        self.waiting.clear()
        self.release.clear()
        self.lines.clear()
        self.start(dict(CATALOG, codex={model: efforts for model, efforts in CATALOG["codex"].items()
                                        if "astra" not in model}))
        with redirect_stderr(io.StringIO()):
            self.arrive()
        self.assertIn("was not applied after T3 started", self.lines[0])
        self.assertFalse((self.home / f"profiles/{self.profile}.applied.json").exists())
        self.assertIn("[missing] work: last successful VM check", self.status())
        self.listed = CATALOG
        return generation

    def test_the_checked_lead_applied_again_after_a_start_without_its_family_keeps_the_vm_check(self):
        for argv in (("reset", "lead"), ASTRA):
            with self.subTest(argv=argv):
                generation = self.after_a_start_without_the_family(self.OLD)
                code, output, error = self.roles(*argv)
                self.assertEqual((code, error), (0, ""), output)
                self.assertIn("Lead model of new T3 chats: not resolved -> codex / gpt-6.2-astra / high. "
                              "Existing chats keep their model.\n", output)
                self.assertNotIn("VM check", output)
                self.assertNotIn("rerun it", output)
                self.assert_lead(self.OLD, generation, "ok")

    def test_another_lead_applied_after_a_start_without_the_family_asks_for_a_new_vm_check(self):
        other = ("set", "lead", "--provider", "codex", "--model", "gpt-6.2-sol", "--effort", "high")
        for argv in (("reset", "lead"), other):
            with self.subTest(argv=argv):
                generation = self.after_a_start_without_the_family(self.OTHER)
                code, output, error = self.roles(*argv)
                self.assertEqual((code, error), (0, ""), output)
                self.assertIn("Lead model of new T3 chats: not resolved -> codex / gpt-6.2-sol / high. "
                              "Existing chats keep their model.\n", output)
                self.assertIn("The last VM check covered the earlier lead model, so t3-boat status reports it missing; "
                              "rerun it: docker exec -it t3-boat t3-boat setup\n", output)
                self.assert_lead(self.OTHER, generation + 1, "missing")


class ServePortTests(SetupHarness):
    """`t3-boat status` and setup look for T3 on the port `t3-boat serve` uses. The readiness request and the server
    that answers it are real; a request to any port but the one T3 listens on is refused here, so another T3 on the
    machine that runs the tests cannot answer."""

    def setUp(self):
        self.requested = []
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), fake_t3.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        patcher = patch.object(urllib.request, "urlopen", self.urlopen)
        patcher.start()
        self.addCleanup(patcher.stop)
        super().setUp()

    def t3_online(self):
        return T3_ONLINE()

    def urlopen(self, url, **options):
        port = urlsplit(url).port
        self.requested.append(port)
        if port != self.listening:
            raise urllib.error.URLError(ConnectionRefusedError("refused"))
        return URLOPEN(url.replace(f":{port}/", f":{self.server.server_port}/"), **options)

    def use(self, configured, listening):
        """T3_BOAT_T3_PORT is `configured` (None: not set) and T3 listens only on `listening`."""
        os.environ.pop("T3_BOAT_T3_PORT", None)
        if configured is not None:
            os.environ["T3_BOAT_T3_PORT"] = configured
        self.listening = listening
        self.requested.clear()

    def test_the_prescribed_setup_rerun_records_the_check_on_the_configured_and_the_default_port(self):
        exact = {"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}
        for configured, port in (("43983", 43983), (None, 3773)):
            with self.subTest(port=port):
                self.configure()
                self.use(configured, port)
                self.check_vm()
                report = self.status()
                self.assertIn("[ok] T3 HTTP server", report)
                self.assertIn("[ok] work: last successful VM check", report)
                code, output, _ = self.roles(*ASTRA)
                self.assertEqual(code, 0)
                self.assertIn("rerun it: " + cli.VM_CHECK, output)
                report = self.status()
                self.assertIn("[ok] T3 HTTP server", report)
                self.assertIn("[missing] work: last successful VM check", report)
                self.verified.clear()
                output, _ = self.setup_again("")
                self.assertEqual([argv[:3] for argv in self.verified], [("boat-worker", "verify", "work")])
                self.assertEqual(len([probe for probe in self.probes if "codex exec" in probe]), 1)
                self.assertEqual(self.check()["lead"], exact)
                receipt = cli.read_receipt(self.profile, None)
                self.assertEqual(receipt["environment"], ENV["id"])
                self.assertEqual(receipt["signature"], cli.check_signature(self.profile, ENV, "p"))
                self.assertIn("docker exec -it t3-boat t3 auth pairing create --ttl 5m --base-url "
                              f"http://127.0.0.1:{port}\n", output)
                report = self.status()
                self.assertIn("[ok] T3 HTTP server", report)
                self.assertIn("[ok] work: last successful VM check", report)
                self.assertEqual(set(self.requested), {port})

    def test_a_t3_on_another_port_is_not_taken_for_this_one(self):
        for configured, expected, listening in (("43983", 43983, 3773), (None, 3773, 43983)):
            with self.subTest(configured=configured):
                self.configure()
                self.use(configured, listening)
                self.assertIn("[missing] T3 HTTP server", self.status())
                with self.assertRaisesRegex(cli.SetupError, "T3 is starting or unreachable"):
                    self.setup_again("")
                self.assertEqual((self.verified, set(self.requested)), ([], {expected}))

    def test_a_port_that_serve_refuses_is_named(self):
        for value in ("", "0", "65536", "http"):
            with self.subTest(value=value):
                self.use(value, 3773)
                output = io.StringIO()
                with patch.object(sys, "argv", ["t3-boat", "status"]), patch.object(cli, "t3_online", T3_ONLINE), \
                        redirect_stdout(output), self.assertRaises(SystemExit) as raised:
                    cli.entry()
                self.assertIn("T3_BOAT_T3_PORT must be a TCP port", str(raised.exception.code))
                self.assertEqual(self.requested, [])


class RemovedModelRuleTests(unittest.TestCase):
    """Packages written for earlier versions may still declare `model_rules` in team.json and `exceptions` in a
    model set. T3 Boat no longer reads either: such a package loads and works, and nothing of them is enforced or
    shown to the lead."""

    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        environment = {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1"}
        patcher = patch.dict(os.environ, environment, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        root = write_package(self.home / "teams/legacy", roles={"lead": 1, "executor": 1, "reviewer": 2, "arbiter": 1},
                             sets={"codex-team": {
                                 "lead": {"provider": "codex", "family": "astra", "effort": "high"},
                                 "executor": {"provider": "codex", "family": "sol", "effort": "medium"},
                                 "reviewer": {"provider": "codex", "family": "astra", "effort": "high"},
                                 "arbiter": {"provider": "codex", "family": "astra", "effort": "high"}}})
        manifest = json.loads((root / "team.json").read_text())
        manifest["model_rules"] = [{"roles": ["reviewer", "arbiter"], "must_differ_from": "executor"}]
        (root / "team.json").write_text(json.dumps(manifest))
        model_set = root / "assignments/codex-team.json"
        model_set.write_text(json.dumps(dict(json.loads(model_set.read_text()), exceptions=[
            {"role": "reviewer", "instance": 2, "reason": "may share the executor's model"}])))
        self.attachment = {"path": str(root), "model_set": "codex-team", "lead_role": "lead"}
        save(self.home, "codex-only", self.attachment)
        boat_profile.select_profile("codex-only")
        boat_profile.prepare("codex-only")
        self.available = {"codex": MODELS["codex"]}

    def test_a_package_with_model_rules_and_exceptions_loads_and_the_lead_skill_shows_neither(self):
        package = playbook.load(self.attachment["path"])
        self.assertEqual(set(package.roles), {"lead", "executor", "reviewer", "arbiter"})
        self.assertEqual(package.model_set("codex-team")["roles"]["executor"],
                         [{"provider": "codex", "family": "sol", "effort": "medium"}])
        skill = (self.home / ".codex/skills/t3-boat/SKILL.md").read_text()
        self.assertIn("| executor | 1 | codex | sol | medium | model set codex-team |", skill)
        for text in ("model_rules", "must_differ_from", "Model rules", "must differ", "exceptions", "Exceptions"):
            self.assertNotIn(text, skill)

    def test_a_reviewer_may_use_the_executors_model(self):
        output = io.StringIO()
        with patch.object(cli, "catalog", return_value=self.available), redirect_stdout(output):
            self.assertEqual(cli.set_role("codex-only", "reviewer", "codex", "sol", None, "medium"), 0)
        override = {"provider": "codex", "family": "sol", "effort": "medium"}
        state = json.loads((self.home / "profiles/codex-only.json").read_text())
        self.assertEqual(state["playbook"]["role_overrides"], {"reviewer": override})
        applied = json.loads((self.home / "profiles/codex-only.applied.json").read_text())
        self.assertEqual(applied["playbook"]["assignments"]["reviewer"]["entries"],
                         applied["playbook"]["assignments"]["executor"]["entries"])
        with patch.object(cli, "catalog", return_value=self.available), redirect_stdout(io.StringIO()):
            self.assertEqual(cli.set_role("codex-only", "arbiter", "codex", None, "gpt-6.2-sol", "medium"), 0)


if __name__ == "__main__":
    unittest.main()
