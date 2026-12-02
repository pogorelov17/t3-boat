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
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import boat_profile
import playbook
import playbook_skills
import role_models
from packages import write_package
from test_model_picker import MODELS
from test_profile import save
from boat_profile import write

cli = SourceFileLoader("t3_boat_role_tests", str(ROOT / "bin/t3-boat")).load_module()
worker = SourceFileLoader("boat_worker_role_tests", str(ROOT / "bin/boat-worker")).load_module()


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

    def status(self):
        output = io.StringIO()
        with patch.object(cli, "t3_online", return_value=True), patch.object(cli, "logged_in", return_value=True), \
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
            "@lead": {"provider": "codex", "family": "astra", "effort": "high"},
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
                         {"@lead": {"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"}})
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
        self.assertEqual(set(self.state()["playbook"]["role_overrides"]), {"@lead", "reviewer"})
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
                         {"@lead": {"provider": "codex", "model": "gpt-6-luna", "effort": "low"}})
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
        state["playbook"]["role_overrides"] = {"@lead": {"provider": "codex", "family": "astra", "effort": "high"}}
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


class LeadNameCollisionTests(LeadHarness):
    """A team lead that follows no role, in a playbook with a worker role named `lead`: `lead` keeps addressing that
    worker role, and `@lead` addresses the team lead. The team lead's override is saved as `@lead` in every profile,
    a worker's under its role, so neither becomes the other when names change."""

    WORKER = {"provider": "codex", "family": "luna", "effort": "low"}
    TEAM = {"provider": "codex", "family": "astra", "effort": "high"}
    SET_TEAM = ("--provider", "codex", "--family", "astra", "--effort", "high")
    SET_WORKER = ("--provider", "codex", "--family", "luna", "--effort", "low")

    def configure_collision(self, profile="codex+claude", overrides=None):
        """A profile an earlier release saved: no lead role, and an owner override of the worker role `lead`."""
        self.configure(profile, lead_role=None, roles={"lead": 1, "builder": 1})
        state = self.state()
        state["playbook"]["role_overrides"] = overrides or {"lead": dict(self.WORKER)}
        save(self.home, profile, state["playbook"], lead=BASELINE)
        with redirect_stderr(io.StringIO()):
            boat_profile.prepare(profile, available=CATALOG)  # The container start of this release.

    def both(self, profile="codex+claude"):
        self.configure_collision(profile)
        self.assertEqual(self.roles("set", "@lead", *self.SET_TEAM)[0], 0)

    def package(self, *names, path="teams/roles", name="harbor-crew"):
        """Write a release of the playbook with the roles `names`."""
        root = self.home / path
        if root.exists():
            shutil.rmtree(root)
        rows = {role: {"provider": "codex", "family": "sol", "effort": "medium"} for role in names}
        return write_package(root, roles=dict.fromkeys(names, 1), sets={"codex-team": rows}, name=name)

    def restart(self):
        errors = io.StringIO()
        with redirect_stderr(errors):
            boat_profile.prepare(self.profile)
        return errors.getvalue()

    def overrides(self):
        return self.state()["playbook"].get("role_overrides")

    def assert_team(self, model="gpt-6.2-astra"):
        self.assertEqual(self.selection()["model"], model)
        self.assertEqual(worker.worker_plan()[0]["model"], model)
        self.assertEqual(self.check()["lead"]["model"], model)

    def test_the_worker_override_stays_a_worker_override_and_the_lead_its_baseline(self):
        self.configure_collision()
        self.assert_team(BASELINE["model"])
        self.assertEqual(self.record()["lead"], dict(BASELINE, source="profile lead model", selector=None))
        self.assertEqual(worker.role_entries("lead"), [self.WORKER])
        self.assertEqual(self.check(), {"lead": BASELINE, "generation": 0})
        self.assertEqual(self.overrides(), {"lead": self.WORKER})

    def test_lead_and_at_lead_are_shown_apart_everywhere(self):
        self.both()
        report = self.roles()[1]
        self.assertEqual([row for row in report.splitlines() if "\t" in row and "lead" in row.split("\t")[0]], [
            "@lead\t-\tcodex\tfamily:astra\thigh\towner override", "lead\t1\tcodex\tfamily:luna\tlow\towner override"])
        self.assertIn("`@lead` names the T3 team lead; `lead` names the worker role lead of harbor-crew", report)
        for base in (".codex", ".claude"):
            skill = self.skill(base)
            self.assertIn("| @lead | codex | gpt-6.2-astra | reasoningEffort=high | owner override (family:astra) |",
                          skill)
            self.assertIn("| lead | 1 | codex | luna | low | owner override |", skill)
            self.assertIn(playbook_skills.approval_rule("@lead"), skill)
            self.assertIn("including the team lead (`@lead`)", skill)
            self.assertIn("ROLE `lead` changes only the worker role lead", skill)
        for name in (".codex/AGENTS.md", ".claude/CLAUDE.md"):
            self.assertIn("The lead model of new T3 chats is codex / gpt-6.2-astra / reasoningEffort=high "
                          "(owner override).", self.instructions(name))

    def test_set_and_reset_lead_change_only_the_worker_role(self):
        self.both()
        self.check_vm()
        code, output, error = self.roles("set", "lead", "--provider", "codex", "--model", "gpt-6-luna", "--effort",
                                         "low")
        self.assertEqual((code, error), (0, ""), output)
        changed = {"provider": "codex", "model": "gpt-6-luna", "effort": "low"}
        self.assertEqual(self.overrides(), {"lead": changed, "@lead": self.TEAM})
        self.assertIn("lead: codex / family:luna / low (owner override) -> codex / model:gpt-6-luna / low "
                      "(owner override)", output)
        self.assertIn("Applied to future workers. Running workers", output)
        self.assertNotIn("Lead model of new T3 chats", output)
        code, output, error = self.roles("reset", "lead")
        self.assertEqual((code, error), (0, ""), output)
        self.assertIn("Reset owner overrides: lead\n", output)
        self.assertIn("Future lead workers inherit the selected model set", output)
        self.assertIn("New T3 chats keep the team lead's owner override codex / family:astra / high.", output)
        self.assertEqual(self.overrides(), {"@lead": self.TEAM})
        self.assertEqual(worker.role_entries("lead"), [{"provider": "codex", "family": "sol", "effort": "medium"}])
        self.assert_team()
        self.assertIn("[ok] work: last successful VM check", self.status())

    def test_set_and_reset_at_lead_change_only_the_team_lead(self):
        self.configure_collision()
        boat_profile.prepare(self.profile, self.state())  # As set and reset format the saved profile.
        before = self.files()
        self.check_vm()
        code, output, error = self.roles("set", "@lead", *self.SET_TEAM)
        self.assertEqual((code, error), (0, ""), output)
        self.assertEqual(self.overrides(), {"lead": self.WORKER, "@lead": self.TEAM})
        self.assertEqual(self.state()["lead"], BASELINE)
        self.assertIn("@lead: codex / model:gpt-6.2-sol / medium (profile lead model) -> "
                      "codex / family:astra / high (owner override)", output)
        self.assertNotIn("\nlead: ", "\n" + output)
        self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup", output)
        self.assertIn("Applied to future workers and new T3 chats.", output)
        self.assert_team()
        self.assertEqual(worker.role_entries("lead"), [self.WORKER])
        self.assertIn("[missing] work: last successful VM check", self.status())
        self.check_vm()
        code, output, error = self.roles("reset", "@lead")
        self.assertEqual((code, error), (0, ""), output)
        self.assertIn("Reset owner overrides: @lead\n", output)
        self.assertNotIn("workers inherit", output)
        self.assertIn("New T3 chats use the setup lead model codex / gpt-6.2-sol / medium.", output)
        self.assertIn("rerun it: docker exec -it t3-boat t3-boat setup", output)
        self.assertEqual(self.files(), before)  # The worker's override and every generated file are as they were.
        self.assertIn("[missing] work: last successful VM check", self.status())

    def test_reset_all_removes_both(self):
        self.both()
        code, output, _ = self.roles("reset", "--all")
        self.assertEqual(code, 0)
        self.assertIn("Reset owner overrides: @lead, lead\n", output)
        self.assertIn("Future lead workers inherit", output)
        self.assertIn("New T3 chats use the setup lead model", output)
        self.assertIsNone(self.overrides())
        self.assert_team(BASELINE["model"])

    def test_at_lead_is_refused_like_any_role_and_changes_nothing(self):
        self.configure_collision("codex-only")
        before = self.files()
        for options in (("--provider", "claude", "--family", "opus", "--effort", "high"),
                        ("--provider", "codex", "--model", "gpt-missing", "--effort", "high"),
                        ("--provider", "codex", "--family", "nova", "--effort", "high"),
                        ("--provider", "codex", "--family", "astra", "--effort", "low"),
                        ("--provider", "codex", "--family", "astra", "--model", "gpt-6.2-astra", "--effort", "high")):
            results = []
            for role in ("@lead", "lead", "builder"):
                code, _, error = self.roles("set", role, *options)
                self.assertEqual(self.files(), before)
                results.append((code, error.replace(repr(role), "ROLE")))
            self.assertEqual(results[0][0], 1)
            self.assertEqual(results, results[:1] * 3)

    def test_at_lead_is_a_name_only_while_lead_names_a_worker_role(self):
        for lead_role, roles, name in (("lead", {"lead": 1, "builder": 1}, "lead"),
                                       ("builder", {"lead": 1, "builder": 1}, "builder"),
                                       (None, {"builder": 1}, "lead")):
            with self.subTest(lead_role=lead_role):
                self.package(*roles)
                self.configure("codex-only", lead_role=lead_role, roles=roles)
                before = self.files()
                for argv in (("set", "@lead", *self.SET_TEAM), ("reset", "@lead")):
                    code, _, error = self.roles(*argv)
                    self.assertEqual(code, 1)
                    self.assertIn(f"'@lead' is not a role of harbor-crew or the T3 team lead {name!r}", error)
                    self.assertEqual(self.files(), before)
                self.assertEqual(self.roles("set", name, *self.SET_TEAM)[0], 0)
                self.assertEqual(self.overrides(), {"@lead": self.TEAM})
                self.assert_team()

    def test_a_declared_lead_role_and_a_worker_role_lead_are_separate(self):
        self.configure("codex-only", lead_role="planner", roles={"planner": 1, "lead": 1})
        self.assertEqual(self.roles("set", "planner", *self.SET_TEAM)[0], 0)
        self.assertEqual(self.roles("set", "lead", *self.SET_WORKER)[0], 0)
        self.assertEqual(self.overrides(), {"@lead": self.TEAM, "lead": self.WORKER})
        self.assert_team()
        self.assertEqual(worker.role_entries("lead"), [self.WORKER])
        self.assertEqual(self.roles("reset", "planner")[0], 0)
        self.assertEqual(self.overrides(), {"lead": self.WORKER})
        self.assert_team(BASELINE["model"])

    def test_a_playbook_release_that_adds_a_worker_role_lead_keeps_the_team_leads_override(self):
        self.configure("codex+claude", lead_role=None, roles={"builder": 1})
        self.assertEqual(self.roles("set", "lead", *self.SET_TEAM)[0], 0)
        self.assertEqual(self.roles("set", "builder", *self.SET_WORKER)[0], 0)
        saved = self.overrides()
        self.check_vm()
        self.package("lead", "builder")
        self.assertEqual(self.restart(), "")
        self.assertEqual(self.overrides(), saved)
        self.assert_team()
        self.assertEqual(worker.role_entries("lead"), [{"provider": "codex", "family": "sol", "effort": "medium"}])
        self.assertEqual(worker.role_entries("builder"), [self.WORKER])
        self.assertIn("[ok] work: last successful VM check", self.status())
        # `lead` now names the new worker role, and changes it alone.
        self.assertEqual(self.roles("set", "lead", *self.SET_WORKER)[0], 0)
        self.assertEqual(self.overrides(), {"@lead": self.TEAM, "builder": self.WORKER, "lead": self.WORKER})
        self.assert_team()

    def test_a_playbook_release_that_drops_the_worker_role_lead_never_promotes_its_override(self):
        self.both("codex-only")
        self.package("builder")
        self.assertIn("role override 'lead' is not a role of harbor-crew", self.restart())  # As for any dropped role.
        self.assertEqual(self.overrides(), {"lead": self.WORKER, "@lead": self.TEAM})
        self.assertNotIn("defaultModelSelection", json.loads((self.home / ".t3/userdata/settings.json").read_text()))
        self.package("lead", "builder")  # Restored: the family is resolved again once T3 serves its catalog.
        with patch.object(boat_profile, "live_catalog", return_value=CATALOG):
            self.assertEqual(self.restart(), "")
        self.assert_team()
        self.assertEqual(worker.role_entries("lead"), [self.WORKER])
        self.package("builder")
        attachment, package, output = self.choose("", "none")
        self.assertEqual(attachment["role_overrides"], {"@lead": self.TEAM})
        self.assertIn("the owner override codex / family:luna / low of the worker role 'lead' is removed", output)
        self.accept(attachment, package)
        self.assert_team()

    def choose(self, *replies):
        """Setup's playbook question for the attached package, answered with `replies`."""
        output = io.StringIO()
        with patch("builtins.input", side_effect=list(replies)), redirect_stdout(output):
            attachment, package = cli.choose_playbook(self.profile, self.state()["playbook"])
        return attachment, package, output.getvalue()

    def accept(self, attachment, package):
        """Save the choice as setup does once the owner accepts the lead model."""
        loaded = boat_profile.check_attachment(self.profile, attachment, package)
        boat_profile.prepare(self.profile, {"lead": BASELINE, "playbook": attachment}, loaded=loaded,
                             available=self.available)

    def test_setup_giving_the_lead_the_role_lead_keeps_both_overrides(self):
        self.both("codex-only")
        attachment, package, output = self.choose("")
        self.assertEqual(attachment["lead_role"], "lead")
        self.assertEqual(attachment["role_overrides"], {"lead": self.WORKER, "@lead": self.TEAM})
        self.assertIn("the team lead's owner override codex / family:astra / high is kept; its name is now 'lead'", output)
        self.assertIn("the owner override codex / family:luna / low of the worker role 'lead' stays saved but is not "
                      "used while the T3 team lead follows 'lead'", output)
        self.accept(attachment, package)
        self.assert_team()
        report = self.roles()[1]
        self.assertIn("lead\t-\tcodex\tfamily:astra\thigh\towner override", report)
        unused = "codex / family:luna / low of the worker role 'lead' stays saved but is not used"
        self.assertIn(unused, report)
        self.assertIn(unused, self.skill())
        # The team lead's commands leave the saved worker override alone, and --all removes it too.
        code, output, _ = self.roles("reset", "lead")
        self.assertEqual(code, 0)
        self.assertIn("Reset owner overrides: lead\n", output)
        self.assertEqual(self.overrides(), {"lead": self.WORKER})
        self.assert_team(BASELINE["model"])
        self.assertEqual(self.roles("set", "lead", *self.SET_TEAM)[0], 0)
        self.assertEqual(self.overrides(), {"lead": self.WORKER, "@lead": self.TEAM})
        code, output, _ = self.roles("reset", "--all")
        self.assertIn("Reset owner overrides: lead, lead (unused worker override)\n", output)
        self.assertNotIn("Future lead workers", output)
        self.assertIsNone(self.overrides())

    def test_a_worker_override_is_not_promoted_when_setup_gives_the_lead_its_role(self):
        self.configure_collision("codex-only")
        attachment, package, _ = self.choose("")
        self.accept(attachment, package)
        self.assertEqual(self.overrides(), {"lead": self.WORKER})
        self.assert_team(BASELINE["model"])
        self.assertIn("lead\t-\tcodex\tmodel:gpt-6.2-sol\tmedium\tprofile lead model", self.roles()[1])
        # A release without the lead role does not promote it either.
        self.package("builder")
        attachment, package, output = self.choose("", "none")
        self.assertNotIn("role_overrides", attachment)
        self.assertIn("the owner override codex / family:luna / low of the worker role 'lead' is removed", output)

    def test_reselecting_the_lead_role_keeps_every_override_and_returns_to_it(self):
        self.configure("codex-only", lead_role="planner", roles={"planner": 1, "coordinator": 1})
        self.assertEqual(self.roles("set", "planner", *self.SET_TEAM)[0], 0)
        self.assertEqual(self.roles("set", "coordinator", *self.SET_WORKER)[0], 0)
        saved = {"@lead": self.TEAM, "coordinator": self.WORKER}
        for reply, used in (("coordinator", False), ("none", True), ("planner", True)):
            with self.subTest(reply=reply):
                attachment, package, output = self.choose("", reply)
                self.assertEqual(attachment["role_overrides"], saved)
                self.assertEqual("stays saved but is not used" in output, not used)
                self.accept(attachment, package)
                self.assert_team()
                self.assertEqual(worker.role_entries("coordinator"), [self.WORKER if used else self.TEAM])

    def test_a_release_at_another_path_keeps_the_overrides_of_the_same_playbook(self):
        self.both("codex-only")
        new = self.package("lead", "builder", path="teams/roles-2")
        attachment, package, output = self.choose(str(new))
        self.assertEqual(attachment["path"], str(new))
        self.assertIn("the owner override codex / family:luna / low of the worker role 'lead' is kept.", output)
        self.assertEqual(attachment["role_overrides"], {"lead": self.WORKER, "@lead": self.TEAM})
        self.accept(attachment, package)
        self.assert_team()
        # The earlier release's folder may be gone by then: the applied record names the playbook.
        shutil.rmtree(new)
        newer = self.package("builder", path="teams/roles-3")
        attachment, package, output = self.choose(str(newer), "none")
        self.assertEqual(attachment["role_overrides"], {"@lead": self.TEAM})
        self.assertIn("of the worker role 'lead' is removed: harbor-crew has no such role", output)

    def test_another_playbook_or_none_names_each_override_it_removes(self):
        self.both("codex-only")
        other = self.package("lead", "builder", path="teams/other", name="other-crew")
        for replies in ((str(other),), ("none",)):
            with self.subTest(replies=replies):
                attachment, _, output = self.choose(*replies)
                self.assertNotIn("role_overrides", attachment or {})
                self.assertIn("the team lead's owner override codex / family:astra / high is removed", output)
                self.assertIn("the owner override codex / family:luna / low of the worker role 'lead' is removed", output)
        self.assertEqual(self.overrides(), {"lead": self.WORKER, "@lead": self.TEAM})  # Nothing is saved yet.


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

    def serve(self, catalog, not_ready=0):
        """Start `t3-boat serve` with T3 stopped; it is up once the fake T3 serves. Returns the process."""
        (self.fake / "catalog.json").write_text(json.dumps(catalog))
        (self.fake / "not_ready").write_text(str(not_ready))
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            self.port = probe.getsockname()[1]
        environment = {"HOME": str(self.home), "PATH": f"{self.fake / 'bin'}:{os.environ['PATH']}",
                       "PYTHONDONTWRITEBYTECODE": "1", "T3_BOAT_T3_PORT": str(self.port), "FAKE_T3_DIR": str(self.fake),
                       "FAKE_T3_DELAY": "0.5"}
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
        self.assertEqual({event["payload"]["instanceId"] for event in self.events("rpc")}, {"codex", "claudeAgent"})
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
        before = self.files()
        line = boat_profile.resolve_after_start(self.profile, wait=0.3, poll=0.1)  # live_catalog: None (setUp).
        self.assertIn("T3 served no model catalog within 0.3 seconds", line)
        self.assertEqual(self.files(), before)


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
