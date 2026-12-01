import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import boat_profile
import playbook
from packages import CUSTOM_ROLES, write_package
from test_profile import LEADS, save as save_profile

worker = SourceFileLoader("boat_worker_tests", str(ROOT / "bin/boat-worker")).load_module()


def save(home, profile, attachment=None, lead=None):
    """Save a profile and apply it, as setup or a container start does."""
    path = save_profile(home, profile, attachment, lead)
    with patch.dict(os.environ, HOME=str(home)), patch("sys.stderr"):
        boat_profile.prepare(profile)
    return path


class WorkerTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)
        self.env = {"HOME": str(self.home), "PATH": os.environ["PATH"], "PYTHONDONTWRITEBYTECODE": "1",
                    "GIT_CONFIG_NOSYSTEM": "1"}
        patcher = patch.dict(os.environ, self.env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.package = write_package(self.home / "team")
        self.attachment = {"path": str(self.package), "model_set": None, "lead_role": "harbor-master"}

    def test_a_worker_without_a_role_gets_the_note_the_lead_model_and_every_provider(self):
        for profile in LEADS:
            with self.subTest(profile=profile), patch.dict(os.environ, T3_BOAT_PROFILE=profile):
                save(self.home, profile, self.attachment if profile == "codex+claude" else None)
                lead, providers, label, note = worker.worker_plan()
                self.assertEqual(lead, LEADS[profile])
                self.assertEqual(providers, worker.PROVIDERS[profile])
                self.assertIs(note, worker.WORKER_NOTE)

    def test_any_role_of_the_attached_package_gets_its_own_guide(self):
        save(self.home, "codex+claude", self.attachment)
        package = playbook.load(str(self.package))
        with patch.dict(os.environ, T3_BOAT_PROFILE="codex+claude"):
            for role in CUSTOM_ROLES:
                with self.subTest(role=role):
                    lead, providers, label, note = worker.worker_plan(role)
                    self.assertEqual(lead, LEADS["codex+claude"])
                    self.assertEqual(providers, ("codex", "claudeAgent"))
                    self.assertTrue(note.endswith(package.bundle(role)))
                    self.assertIn(f"`{role}` role of the playbook harbor-crew (version 7.1.0)", note)
                    self.assertNotIn(str(self.package), note)  # A server path means nothing on the VM.
            with self.assertRaisesRegex(ValueError, "Its roles: harbor-master, rigger, cartographer, qa_bot"):
                worker.worker_plan("executor")

    def test_a_role_without_an_attached_package_is_refused(self):
        save(self.home, "codex-only")
        with patch.dict(os.environ, T3_BOAT_PROFILE="codex-only"), \
                self.assertRaisesRegex(ValueError, "No playbook is attached"):
            worker.worker_plan("rigger")

    def test_the_profile_is_read_from_the_active_file_when_the_variable_is_missing(self):
        save(self.home, "claude-only")
        (self.home / "profiles/active").write_text("claude-only\n")
        self.assertEqual(worker.worker_plan()[0], LEADS["claude-only"])

    def test_bootstrap_opens_with_the_lead_model_and_enables_every_listed_provider(self):
        script = worker.bootstrap(LEADS["codex+claude"], "GUIDE", ("codex", "claudeAgent"))
        settings = json.loads(shlex.split(script.split("printf '%s\\n' ", 1)[1].split("\n", 1)[0])[0])
        self.assertEqual(settings["defaultModelSelection"]["model"], "gpt-6.2-astra")
        self.assertTrue(all(row["enabled"] for row in settings["providerInstances"].values()))
        self.assertIn("codex login status", script)
        self.assertIn("claude auth status", script)
        self.assertEqual(script.count("GUIDE"), 2)

    def test_instructions_reach_agents_md_or_a_nonempty_codex_override_after_its_text(self):
        for override, target in (("", ".codex/AGENTS.md"), ("Owner text\n", ".codex/AGENTS.override.md")):
            with self.subTest(override=bool(override)), tempfile.TemporaryDirectory() as vm:
                path = Path(vm, ".codex/AGENTS.override.md")
                path.parent.mkdir()
                path.write_text(override)
                Path(vm, ".codex/AGENTS.md").write_text("Existing\n")
                for provider in ("codex", "claudeAgent"):
                    subprocess.run(["sh", "-ec", worker.worker_instructions(provider, "THE GUIDE")],
                                   env={"HOME": vm, "PATH": os.environ["PATH"]}, check=True, capture_output=True)
                text = Path(vm, target).read_text()
                self.assertTrue(text.startswith(override or "Existing\n"))
                self.assertTrue(text.endswith("<!-- BEGIN t3-boat -->\nTHE GUIDE\n<!-- END t3-boat -->\n"))
                self.assertIn("THE GUIDE", Path(vm, ".claude/CLAUDE.md").read_text())

    def test_every_worker_leaves_cleanup_to_the_vm_deletion_and_never_forces_rm(self):
        # Codex asks the owner before any force-style rm, so a worker that cleans up interrupts the owner.
        # The rule must also win over a role guide that says to delete a throwaway copy, as agent-playbook's does.
        steps = self.package / "crew/rigger/how/steps.md"
        steps.write_text(steps.read_text() + "Experiment in a throwaway copy of the tree, then delete the copy.\n")
        save(self.home, "codex+claude", self.attachment)
        files = {"codex": ".codex/AGENTS.md", "claudeAgent": ".claude/CLAUDE.md"}
        with patch.dict(os.environ, T3_BOAT_PROFILE="codex+claude"):
            guides = {role: worker.worker_plan(role)[3] for role in (None, "rigger")}
        for role, guide in guides.items():
            for provider, target in files.items():
                with self.subTest(role=role, provider=provider), tempfile.TemporaryDirectory() as vm:
                    subprocess.run(["sh", "-ec", worker.worker_instructions(provider, guide)],
                                   env={"HOME": vm, "PATH": os.environ["PATH"]}, check=True, capture_output=True)
                    text = Path(vm, target).read_text()
                    for phrase in ("This VM is deleted after the task",
                                   "do not clean up throwaway copies or temporary folders",
                                   "Never run `rm` with `-f`, `-rf`, `-fr` or `--force`",
                                   "Codex then stops the task for the owner's approval",
                                   "use `git rm`",
                                   "This rule takes precedence over any cleanup or deletion step in your role guide "
                                   "or the brief: leave throwaway copies and temporary folders in place even where "
                                   "they say to delete them"):
                        self.assertIn(phrase, text)
                    if role:
                        self.assertIn("then delete the copy", text)

    def test_verify_probes_the_lead_model_and_the_cli_default_of_other_providers(self):
        rows = worker.probe_rows(LEADS["codex+claude"], "codex+claude")
        self.assertEqual(rows, {"codex": LEADS["codex+claude"], "claudeAgent": None})
        self.assertEqual(worker.probe_rows(LEADS["claude-only"], "claude-only"), {"claudeAgent": LEADS["claude-only"]})

    def test_linked_start_uses_the_bound_environment_writes_the_guide_and_deletes_on_failure(self):
        project = self.home / "project"
        project.mkdir()
        for command in (["git", "init", "-q"], ["git", "config", "remote.origin.url", "https://github.com/sample/repo.git"],
                        ["git", "config", "boat.environment", "team"]):
            subprocess.run(command, cwd=project, env=self.env, check=True)
        boat = self.home / "bin/boat"
        boat.parent.mkdir()
        boat.write_text("""#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
a = sys.argv[1:]
home = Path(os.environ['HOME'])
stdin = sys.stdin.read() if a[0] == 'ssh' else ''
with (home/'calls').open('a') as f: f.write(json.dumps(a + [stdin])+'\\n')
if a[0] == 'new':
    (home/'name').write_text(a[a.index('--name')+1])
    if os.environ['T3_BOAT_PROFILE'] != 'claude-only': print(json.dumps({'event':'ready','id':'bx_1'}))
elif a[0] == 'list': print(json.dumps({'sandboxes':[{'id':'bx_1','name':(home/'name').read_text()}]}))
elif a[0] == 'ssh': sys.exit(9)
elif a[0] != 'delete': sys.exit(10)
""")
        boat.chmod(0o755)
        for profile, role, expected in [
            ("codex-only", None, ["codex login status"]),
            ("claude-only", "cartographer", ["claude auth status", "STEPS-cartographer"]),
            ("codex+claude", "qa_bot", ["codex login status", "claude auth status", "ROLE-RULES-qa_bot"]),
        ]:
            with self.subTest(profile=profile):
                save(self.home, profile, None if role is None else self.attachment)
                calls = self.home / "calls"
                calls.unlink(missing_ok=True)
                env = self.env | {"PATH": str(boat.parent) + ":" + self.env["PATH"], "T3_BOAT_PROFILE": profile}
                result = subprocess.run([ROOT / "bin/boat-worker", "start", "--linked", *([role] if role else [])],
                                        cwd=project, env=env, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(f"for {'a worker' if role is None else 'the harbor-crew ' + role + ' role'}", result.stdout)
                invoked = [json.loads(line) for line in calls.read_text().splitlines()]
                self.assertIn("--no-snapshots", invoked[0])
                self.assertEqual(invoked[0][-3:-1], ["--environment", "team"])
                self.assertEqual(invoked[-1], ["delete", "--yes", "bx_1", ""])
                ssh = next(cmd for cmd in invoked if cmd[0] == "ssh")
                self.assertEqual(ssh[2], worker.RUN_STDIN)  # The script travels on standard input only.
                script = ssh[3]
                for text in expected:
                    self.assertIn(text, script)
                self.assertEqual("You are a worker on a disposable Boat VM, started by the T3 team lead." in script,
                                 role is None)
                self.assertNotIn("git clone", script)

    def fake_boat(self, ssh):
        """A Boat CLI double on PATH; `ssh` is the shell snippet run for `boat ssh` (with the VM's stdin)."""
        tools = self.home / "tools"
        tools.mkdir(exist_ok=True)
        (tools / "boat").write_text(f"""#!/bin/sh
printf '%s\\n' "$*" >> "$HOME/boat-calls"
case "$1" in
  new) echo '{{"event":"ready","id":"bx_1"}}' ;;
  ssh) {ssh} ;;
  delete) touch "$HOME/deleted" ;;
  *) exit 1 ;;
esac
""")
        (tools / "boat").chmod(0o755)
        project = self.home / "project"
        project.mkdir(exist_ok=True)
        for command in (["git", "init", "-q"], ["git", "config", "remote.origin.url", "https://github.com/a/b.git"],
                        ["git", "config", "boat.environment", "team"]):
            subprocess.run(command, cwd=project, env=self.env, check=True)
        return project, self.env | {"PATH": f"{tools}:{self.env['PATH']}"}

    def test_a_long_valid_guide_reaches_both_providers_on_a_dual_provider_linked_worker(self):
        # 71698 bytes passed twice in one argument exceeded the kernel's 128 KiB argument limit (E2BIG).
        package = write_package(self.home / "long", roles={"scribe": 1}, sets={})
        role_file = package / "crew/scribe/ROLE.md"
        role_file.write_text("x" * 71697 + "\n")
        self.assertEqual(role_file.stat().st_size, 71698)
        save(self.home, "codex+claude", {"path": str(package), "model_set": None, "lead_role": None})
        # The double runs the received script on a pretend VM home, up to the point T3 would be installed.
        project, env = self.fake_boat('cat > "$HOME/received"; sed -n "/^npm install/q;p" "$HOME/received" > '
                                      '"$HOME/until-npm"; VM="$HOME/vm"; TOOLS="$HOME/vmtools"; mkdir -p "$VM"; '
                                      'HOME="$VM" PATH="$TOOLS:$PATH" sh -e "$HOME/until-npm"; exit 7')
        vmtools = self.home / "vmtools"
        vmtools.mkdir()
        for name, body in (("codex", "echo 'Logged in using ChatGPT'"), ("claude", 'case "$1" in --version) echo 2.1.330 ;; *) echo \'{"loggedIn":true,"apiProvider":"firstParty","authMethod":"oauth_token"}\' ;; esac')):
            (vmtools / name).write_text(f"#!/bin/sh\n{body}\n")
            (vmtools / name).chmod(0o755)
        result = subprocess.run([ROOT / "bin/boat-worker", "start", "--linked", "scribe"], cwd=project, env=env | {
            "T3_BOAT_PROFILE": "codex+claude"}, text=True, capture_output=True)
        self.assertNotIn("Argument list too long", result.stderr)
        self.assertIn("exit status 7", result.stderr)  # The double's own failure, after the guides were written.
        self.assertTrue((self.home / "deleted").exists())
        self.assertLess(max(map(len, (self.home / "boat-calls").read_text().splitlines())), 4096)
        received = (self.home / "received").read_text()
        self.assertGreater(len(received.encode()), 2 * 71698)
        for target in (".codex/AGENTS.md", ".claude/CLAUDE.md"):
            text = (self.home / "vm" / target).read_text()
            self.assertIn("x" * 71697, text)
            self.assertTrue(text.endswith("<!-- END t3-boat -->\n"))

    def test_a_worker_is_refused_before_any_vm_while_the_profile_cannot_be_applied(self):
        package = write_package(self.home / "big", roles={"scribe": 1}, sets={})
        save(self.home, "codex+claude", {"path": str(package), "model_set": None, "lead_role": None})
        (package / "crew/scribe/ROLE.md").write_text("x" * (playbook.MAX_FILE + 1))
        with patch("sys.stderr"):
            boat_profile.prepare("codex+claude")  # A container start: the oversized file disables the profile.
        project, env = self.fake_boat("exit 1")
        for role in ("scribe", None):
            with self.subTest(role=role):
                result = subprocess.run([ROOT / "bin/boat-worker", "start", *([role] if role else [])], cwd=project,
                                        env=env | {"T3_BOAT_PROFILE": "codex+claude"}, text=True, capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("profile is not applied, so no worker can start", result.stderr)
                self.assertFalse((self.home / "boat-calls").exists())
        with self.assertRaisesRegex(playbook.PlaybookError, "ROLE.md: larger than 1048576 bytes"):
            playbook.load(str(package))

    def test_a_nul_byte_in_the_applied_guide_is_refused_before_any_vm(self):
        save(self.home, "codex+claude", self.attachment)
        record = boat_profile.applied_path("codex+claude", self.home)
        data = json.loads(record.read_text())
        data["playbook"]["roles"]["rigger"] += "\0after"
        record.write_text(json.dumps(data))  # A record edited by hand; the package itself is refused when read.
        project, env = self.fake_boat("exit 1")
        result = subprocess.run([ROOT / "bin/boat-worker", "start", "rigger"], cwd=project, text=True,
                                capture_output=True, env=env | {"T3_BOAT_PROFILE": "codex+claude"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("contain a NUL byte", result.stderr)
        self.assertFalse((self.home / "boat-calls").exists())
        with self.assertRaisesRegex(ValueError, "NUL byte"):
            worker.bootstrap(LEADS["codex-only"], "a\0b", ("codex",))

    def test_link_reports_the_environment_and_the_worker_project_folder(self):
        environment = "6f1c1a0e-7d55-4a43-9d4b-2a0d3c0f1e2a"
        replies = {'cat "$HOME/.t3/userdata/environment-id"': environment,
                   'cd "$HOME/t3-worker" && pwd -P': "/home/user/t3-worker",
                   '"$HOME/t3-worker-runtime/node_modules/.bin/t3" auth pairing create --ttl 2m --json':
                       json.dumps({"credential": "secret-token"})}
        calls = []

        def output(*args, stdin=None):
            calls.append(args)
            return "" if args[3] == worker.RUN_STDIN else replies[args[3]]

        class Tunnel:
            def poll(self):
                return None

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        with patch.object(worker, "output", side_effect=output), \
                patch.object(worker.subprocess, "Popen", return_value=Tunnel()), \
                patch.object(worker.urllib.request, "urlopen", return_value=Response()), \
                patch.object(worker.subprocess, "run") as run, patch("builtins.print") as printed:
            worker.link("bx_1", "SCRIPT")
        lines = [call.args[0] for call in printed.call_args_list]
        self.assertEqual(lines, [f"Boat bx_1 linked to T3 environment {environment}",
                                 "Worker T3 project folder: /home/user/t3-worker"])
        self.assertEqual(run.call_args.args[0][:3], ["t3", "environment", "link"])
        self.assertNotIn("secret-token", " ".join(lines))

    def test_an_unbound_stub_refuses_before_any_vm(self):
        save(self.home, "codex-only")
        stub = self.home / "start-here"
        stub.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=stub, env=self.env, check=True)
        result = subprocess.run([ROOT / "bin/boat-worker", "start"], cwd=stub, text=True, capture_output=True,
                                env=self.env | {"T3_BOAT_PROFILE": "codex-only", "PATH": "/nonexistent:" + self.env["PATH"]})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Run t3-boat setup with a GitHub URL", result.stderr)


if __name__ == "__main__":
    unittest.main()
