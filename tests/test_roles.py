import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import boat_profile
import playbook
import playbook_skills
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


class LeadRoleModelTests(unittest.TestCase):
    """The team lead's model is changed and reset with the same roles commands, validation, storage and display
    as every worker role; the setup baseline stays saved, and every consumer reads the effective lead."""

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
        """Every saved and generated file of the installation, by path."""
        return {str(path.relative_to(self.home)): path.read_bytes() for path in sorted(self.home.rglob("*"))
                if path.is_file() and not path.name.endswith(".lock") and "teams" not in path.parts}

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
        self.assertIn("[ok] work: last successful VM check", report)  # The baseline the check covered is back.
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
        self.assertEqual(cli.check_signature(self.profile, ENV, "p"), signature)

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
