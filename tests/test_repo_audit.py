"""Guards for the shipped files: T3 Boat launches workers and leaves every workflow rule to an attached package."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHIPPED = [path for path in (*sorted((ROOT / "bin").iterdir()), *sorted((ROOT / "lib").glob("*.py")),
                             ROOT / "lib/model_snapshot.mjs", ROOT / "lib/t3_sessions.mjs",
                             *sorted((ROOT / "skills").rglob("*.md")),
                             ROOT / "Dockerfile", ROOT / ".dockerignore", *sorted((ROOT / "scripts").iterdir()),
                             ROOT / "README.md", *sorted((ROOT / "docs").glob("*.md")),
                             ROOT / ".github/workflows/release.yml") if path.is_file()]

# Role names and model families of agent-playbook, and the words of its fixed review sequence.
PACKAGE_WORDS = re.compile(r"\b(executor|reviewers?[12]?|arbiter|scout|researcher|adjudicator|orchestrator|"
                           r"[Aa]stra|Sol|Luna|APPROVE|REQUEST_CHANGES|model rules? between)\b")
# Branches for earlier installations: T3 Boat supports clean installs only.
LEGACY_WORDS = re.compile(r"(?i)(migrat|legacy|downgrad|earlier (release|image|installation)|0\.1\.x|"
                          r"setup-pending|profiles/workflow|playbook-skills|playbook\.md|upgrad)")


def without_pin_table(path):
    """A shipped file's text, without the pinned release's file table: content addresses of the suggested
    playbook's files, which name them only so a changed or missing file can be reported. The table must hold
    nothing but path and hash rows."""
    text = path.read_text()
    if path.name != "playbook_pin.py":
        return text
    start = text.index("FILES = {")
    end = text.index("\n}\n", start) + 3
    rows = text[start:end].splitlines()[1:-1]
    row = re.compile(r'    "[A-Za-z0-9._/+-]+": \("100(644|755)", "[0-9a-f]{40}", "[0-9a-f]{64}"\),')
    assert rows and all(row.fullmatch(line) for line in rows), "the pin table holds more than path and hash rows"
    return text[:start] + text[end:]


def section(text, heading):
    """The text under a heading, up to the next heading of the same or a higher level."""
    level = heading.split(" ")[0]
    start = text.index(f"\n{heading}\n") + 1
    ends = [text.find(f"\n{'#' * n} ", start + 1) for n in range(1, len(level) + 1)]
    ends = [end for end in ends if end != -1]
    return text[start:min(ends)] if ends else text[start:]


class AuditTests(unittest.TestCase):
    def test_readme_sends_an_ai_installer_to_its_rules_before_any_command(self):
        readme = (ROOT / "README.md").read_text()
        quick = section(readme, "## Quick start")
        notice = quick.index("**Installing with an AI agent? It must follow [docs/ai-install.md](docs/ai-install.md)")
        self.assertLess(notice, quick.index("```"))
        self.assertIn("before running anything.**", quick[notice:quick.index("```")])

    def test_ai_installer_waits_for_owner_choices_before_commands(self):
        ai = (ROOT / "docs/ai-install.md").read_text()
        rule = section(ai, "## Installation contract")
        self.assertIn("OWNER_INPUT_REQUIRED", rule)
        self.assertIn("stop its turn and wait", rule)
        self.assertIn("must not rerun setup with `--owner-approved` until the owner replies", rule)
        self.assertIn("must not infer", rule)
        for outcome in ("codex-only", "claude-only", "codex+claude", "neither stops the installation"):
            self.assertIn(outcome, rule)
        for choice in ("no playbook", "suggested `agent-playbook`", "custom package path",
                       "explicitly defer it", "only the installation source"):
            self.assertIn(choice, rule)
        readme = (ROOT / "README.md").read_text()
        quick = section(readme, "## Quick start")
        steps = [quick[quick.index("**1. Start the container"):quick.index("**2. Run setup")],
                 section((ROOT / "docs/setup.md").read_text(), "## Start the container")]
        for start in steps:
            self.assertNotIn("T3_BOAT_PROFILE", start)
            self.assertIn("No provider is selected by this command", start)

    def test_ai_installer_cannot_silently_choose_playbook_or_repository(self):
        guide = (ROOT / "docs/setup.md").read_text()
        ai = (ROOT / "docs/ai-install.md").read_text()
        self.assertIn("(ai-install.md#choose-a-playbook)", section(guide, "## Choose a playbook (optional)"))
        self.assertIn("(ai-install.md#connect-your-accounts-and-verify-a-worker)",
                      section(guide, "## Connect your accounts and verify a worker"))
        playbook = section(ai, "## Choose a playbook")
        # The owner's steps and the AI installer's rules are checked where each must stand, never in a merged text.
        setup = section(guide, "## Connect your accounts and verify a worker")
        rules = section(ai, "## Connect your accounts and verify a worker")
        self.assertIn("wait for the owner", playbook)
        for choice in ("enter `agent-playbook`", "unresolved role", "unresolved role or model-set prompt"):
            self.assertIn(choice, playbook)
        for step in ("complete both sides", "**T3:**", "**Boat:**", "read the repository's refs"):
            self.assertIn(step, setup)
        for rule in ("must not silently defer", "must pause at each undecided choice",
                     "status says access is deferred"):
            self.assertIn(rule, rules)

    def test_remote_server_uses_connect_before_an_explicit_verified_ssh_fallback(self):
        remote = (ROOT / "docs/remote-access.md").read_text()
        connect = remote.index("t3 connect --headless")
        fallback = remote.index("## Use a direct SSH route")
        self.assertLess(remote.index("(ai-install.md#connect-your-devices)"), connect)
        self.assertLess(connect, fallback)
        self.assertIn("needs no public port, SSH tunnel or localhost pairing link", remote[:fallback])
        self.assertIn("ssh -N -L 127.0.0.1:3773:127.0.0.1:3773", remote[fallback:])
        rules = section((ROOT / "docs/ai-install.md").read_text(), "## Connect your devices")
        offer = rules.index("It must offer T3 Connect first for a remote server")
        self.assertIn("Creating a pairing link does not open an SSH tunnel", rules[offer:])
        tunnel = rules.index("must never say the tunnel is open unless it started and verified")
        self.assertLess(rules.index("Creating a pairing link does not open an SSH tunnel"), tunnel)
        readme = (ROOT / "README.md").read_text()
        devices = readme[readme.index("**3. Connect your devices"):readme.index("**4. Open your first chat")]
        self.assertIn("t3 connect --headless", devices)
        self.assertIn("(docs/remote-access.md)", devices)
        for direct in ("ssh -N -L", "t3 auth pairing create"):
            self.assertNotIn(direct, readme)

    def test_shipped_files_name_no_package_role_family_or_review_rule(self):
        for path in SHIPPED:
            text = without_pin_table(path)
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertEqual([m[0] for m in PACKAGE_WORDS.finditer(text)], [])

    def test_shipped_files_have_no_migration_or_downgrade_paths(self):
        for path in SHIPPED:
            with self.subTest(path=path.relative_to(ROOT)):
                self.assertEqual([m[0] for m in LEGACY_WORDS.finditer(path.read_text())], [])

    def test_only_the_generic_workflow_and_the_shared_skill_ship_as_instructions(self):
        self.assertEqual(sorted(p.name for p in (ROOT / "skills/t3-boat").iterdir()), ["SKILL.md", "generic.md"])

    def test_only_conventional_lead_and_an_unambiguous_provider_set_are_inherited(self):
        setup = (ROOT / "bin/t3-boat").read_text()
        self.assertIn('if "lead" in roles:', setup)
        self.assertIn("if len(exact) == 1:", setup)
        self.assertIn("when no such role exists", setup)
        self.assertIn("when compatible model sets remain ambiguous", setup)

    def test_generic_instructions_set_no_branch_pull_request_or_merge_rule(self):
        # What a worker delivers, and how, comes from the brief or an attached package.
        worker = (ROOT / "bin/boat-worker").read_text()
        texts = {
            "SKILL.md": (ROOT / "skills/t3-boat/SKILL.md").read_text(),
            "generic.md": (ROOT / "skills/t3-boat/generic.md").read_text(),
            "WORKER_NOTE": worker[worker.index("WORKER_NOTE ="):worker.index("def worker_instructions")],
            "playbook_skills": (ROOT / "lib/playbook_skills.py").read_text(),
            "boat_profile": (ROOT / "lib/boat_profile.py").read_text(),
        }
        rule = re.compile(r"(?i)(draft|pull request|\bPR\b|task branch|target branch|head branch|\bpush|merge)")
        for label, text in texts.items():
            with self.subTest(label):
                self.assertEqual(rule.findall(text), [])

    def test_the_default_image_build_never_fetches_a_playbook(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        step = next(block for block in dockerfile.split("\n\n") if "fetch-playbook" in block)
        self.assertIn('if [ "$BUNDLE_PLAYBOOK" = 1 ]; then', step)
        self.assertIn("ARG BUNDLE_PLAYBOOK=0", step)


if __name__ == "__main__":
    unittest.main()
