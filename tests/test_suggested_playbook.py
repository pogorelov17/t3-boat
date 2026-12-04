"""The suggested external playbook: offered in setup, and only when selected, downloaded at the latest stable release
that GitHub Releases names for the official repository."""
import io
import json
import os
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "lib"))
import boat_profile
import playbook
import playbook_fetch
import playbook_skills
from packages import write_package
from test_profile import save
import test_setup_playbook

GIT = {"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
       "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
UNREACHABLE = "https://127.0.0.1:9/repos/pogorelov17/agent-playbook/releases/latest"  # Nothing listens there.
READ_HTTPS = playbook_fetch.read_https
READ_REDIRECT = playbook_fetch.read_redirect


def git(repository, *args):
    return subprocess.run(["git", "-C", str(repository), *args], check=True, capture_output=True, text=True,
                          env=dict(os.environ, **GIT)).stdout.strip()


def release_package(repository, version, tag=None, link=False):
    """Commit a package whose team.json names `version` to a local repository and tag the commit `tag` (by default
    v`version`). The repository stands in for the official one, so these tests never use the network."""
    if not (repository / ".git").exists():
        repository.mkdir(parents=True, exist_ok=True)
        git(repository, "init", "--quiet")
    write_package(repository, name="suggested-crew", roles={"helm": 1, "deck": 2}, sets={}, version=version)
    if link:
        (repository / "shortcut.md").symlink_to("team.json")
    git(repository, "add", "-A")
    git(repository, "commit", "--quiet", "--allow-empty", "-m", f"release {version}")
    git(repository, "tag", "-a", "-m", "release", tag or "v" + version)


def snapshot(folder):
    """Every entry under a folder, with link targets and file bytes, to show it was left as it was."""
    result = {}
    for path in sorted(Path(folder).rglob("*")):
        rel = str(path.relative_to(folder))
        result[rel] = (("link", os.readlink(path)) if path.is_symlink() else ("file", path.read_bytes())
                       if path.is_file() else ("folder", None))
    return result


class Suggested:
    """Point the suggested playbook at a local repository and a stand-in for GitHub's latest-release answer."""

    def use_repository(self, version="7.1.0", link=False):
        self.repository = self.home / "remote"
        release_package(self.repository, version, link=link)
        self.requests = []
        self.publish("v" + version)
        for name, value in (("REPOSITORY", "file://" + str(self.repository)), ("read_https", self.answer)):
            patcher = patch.object(playbook_fetch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.target = self.home / "teams" / f"agent-playbook-{version}"

    def publish(self, tag, **fields):
        """What GitHub's latest-release endpoint answers from now on."""
        self.latest = json.dumps({"tag_name": tag, "draft": False, "prerelease": False, **fields}).encode()

    def answer(self, url):
        self.requests.append(url)
        if self.latest is None:  # The network is down: the real request fails as it does then.
            return READ_HTTPS(UNREACHABLE)
        if url != playbook_fetch.API:
            raise AssertionError(f"unexpected request to {url}")
        return self.latest

    def offline(self):
        """Fail the test if anything runs git or asks GitHub, and so if anything reaches the network."""
        for name in ("_git", "read_https", "read_redirect"):
            patcher = patch.object(playbook_fetch, name, side_effect=AssertionError(f"{name} ran"))
            patcher.start()
            self.addCleanup(patcher.stop)

    def break_network(self):
        self.latest = None


class ChooseSuggestedTests(Suggested, unittest.TestCase):
    setUp = test_setup_playbook.ChoosePlaybookTests.setUp
    choose = test_setup_playbook.ChoosePlaybookTests.choose

    def test_fresh_enter_attaches_nothing_and_downloads_nothing(self):
        self.offline()
        result, output = self.choose("codex-only", None, "")
        self.assertIsNone(result)
        self.assertIn("Suggested: agent-playbook, the latest release of https://github.com/pogorelov17/agent-playbook. "
                      f"Enter 'agent-playbook' to download it into {self.home / 'teams'}/agent-playbook-VERSION", output)
        self.assertIn("Enter for none, 'agent-playbook' for the suggested playbook", output)
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), ["harbor"])

    def test_selecting_it_downloads_the_latest_release_and_attaches_it(self):
        self.use_repository()
        result, output = self.choose("codex-only", None, "agent-playbook", "helm")
        self.assertEqual(result, {"path": str(self.target), "model_set": None, "lead_role": "helm"})
        self.assertIn("Downloading the latest release of https://github.com/pogorelov17/agent-playbook ...", output)
        self.assertIn(f"Attaching suggested-crew (version 7.1.0) at {self.target}", output)
        self.assertEqual(self.requests, [playbook_fetch.API])
        self.assertFalse((self.target / ".commit").exists())  # Nothing records or names a commit.
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()),
                         sorted(["harbor", self.target.name]))  # No temporary download is left.
        # Selecting it again while that release is still the latest finds the same files and reuses the folder.
        current = result
        result, output = self.choose("codex-only", current, "agent-playbook", "", "")
        self.assertEqual(result, current)
        self.assertNotIn("could not be downloaded", output)
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), sorted(["harbor", self.target.name]))

    def test_a_new_compatible_latest_release_is_selected_without_changing_t3_boat(self):
        self.use_repository("7.1.0")
        first, _ = self.choose("codex-only", None, "agent-playbook", "helm")
        before = snapshot(self.target)
        release_package(self.repository, "7.2.0")
        self.publish("v7.2.0")  # Published upstream; nothing in T3 Boat changes.
        result, output = self.choose("codex-only", first, "agent-playbook", "helm")
        newer = self.home / "teams/agent-playbook-7.2.0"
        self.assertEqual(result, {"path": str(newer), "model_set": None, "lead_role": "helm"})
        self.assertIn(f"Attaching suggested-crew (version 7.2.0) at {newer}", output)
        self.assertEqual(snapshot(self.target), before)  # The release attached before is left as it was.

    def test_the_attached_release_is_kept_when_a_newer_one_appears(self):
        self.use_repository("7.1.0")
        current, _ = self.choose("codex-only", None, "agent-playbook", "helm")
        release_package(self.repository, "7.2.0")
        self.publish("v7.2.0")
        self.offline()
        result, output = self.choose("codex-only", current, "", "", "")  # Enter keeps the current playbook.
        self.assertEqual(result, current)
        self.assertIn(f"Attaching suggested-crew (version 7.1.0) at {self.target}", output)
        self.assertFalse((self.home / "teams/agent-playbook-7.2.0").exists())

    def test_a_release_whose_tag_and_package_version_differ_is_refused(self):
        self.use_repository("7.1.0")
        current, _ = self.choose("codex-only", None, "agent-playbook", "helm")
        release_package(self.repository, "7.2.0", tag="v7.3.0")
        self.publish("v7.3.0")
        result, output = self.choose("codex-only", current, "agent-playbook", "", "", "")
        self.assertEqual(result, current)
        self.assertIn("agent-playbook could not be downloaded: release v7.3.0 holds a team.json of version 7.2.0, "
                      "not 7.3.0. Nothing was changed.", output)
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), sorted(["harbor", self.target.name]))

    def test_a_failed_download_keeps_the_current_choice_and_offers_a_retry(self):
        self.use_repository()
        self.break_network()
        current = {"path": str(self.custom), "model_set": "codex-crew", "lead_role": "qa_bot"}
        result, output = self.choose("codex-only", current, "agent-playbook", "", "", "")
        self.assertEqual(result, current)
        self.assertIn(f"agent-playbook could not be downloaded: {UNREACHABLE} cannot be read: ", output)
        self.assertIn("Nothing was changed. Check this server's network and enter 'agent-playbook' to retry, "
                      "Enter to keep the current playbook, 'none' to detach it, or the path", output)
        self.assertFalse(self.target.exists())
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), ["harbor"])
        result, output = self.choose("codex-only", None, "agent-playbook", "")
        self.assertIsNone(result)
        self.assertIn("retry, Enter for none, or the path", output)
        result, _ = self.choose("codex-only", None, "agent-playbook", str(self.custom), "rigger", "none")
        self.assertEqual(result, {"path": str(self.custom), "model_set": "codex-crew", "lead_role": "rigger"})

    def test_retry_after_the_network_returns(self):
        self.use_repository()
        self.break_network()

        def restore():
            self.publish("v7.1.0")
            return "agent-playbook"
        result, output = self.choose("claude-only", None, "agent-playbook", restore, "none")
        self.assertEqual(result, {"path": str(self.target), "model_set": None, "lead_role": None})
        self.assertIn("could not be downloaded", output)

    def test_a_changed_folder_is_refused_and_left_as_it_is(self):
        self.use_repository()
        playbook_fetch.fetch(self.home / "teams")
        pristine = snapshot(self.target)
        guide = self.target / "crew/helm/ROLE.md"
        outside = self.home / "copy.md"
        damages = {
            "changed": (lambda: guide.write_text("EDITED\n"), "crew/helm/ROLE.md differs from release v7.1.0"),
            "added": (lambda: (self.target / "crew/helm/extra.md").write_text("x\n"), "crew/helm/extra.md was added"),
            "added folder": (lambda: (self.target / "notes").mkdir(), "notes/ was added"),
            "missing": (lambda: (self.target / "common/report.md").unlink(), "common/report.md is missing"),
            # A link to a byte-identical copy is still refused: only plain files are read.
            "symlinked file": (lambda: (outside.write_bytes(guide.read_bytes()), guide.unlink(),
                                        guide.symlink_to(outside)), "crew/helm/ROLE.md is a link"),
            "symlinked folder": (lambda: (shutil.copytree(self.target / "crew/deck", self.home / "deck"),
                                          shutil.rmtree(self.target / "crew/deck"),
                                          (self.target / "crew/deck").symlink_to(self.home / "deck")),
                                 "crew/deck is a link"),
        }
        for label, (damage, reason) in damages.items():
            with self.subTest(label):
                shutil.rmtree(self.target)
                shutil.rmtree(self.home / "deck", ignore_errors=True)
                for rel, (kind, data) in pristine.items():
                    if kind == "folder":
                        (self.target / rel).mkdir(parents=True, exist_ok=True)
                    else:
                        (self.target / rel).parent.mkdir(parents=True, exist_ok=True)
                        (self.target / rel).write_bytes(data)
                damage()
                before = snapshot(self.target)
                result, output = self.choose("codex-only", None, "agent-playbook", "")
                self.assertIsNone(result)  # Enter then attaches nothing.
                self.assertIn(f"agent-playbook was not attached: {self.target} does not hold release v7.1.0: ", output)
                self.assertIn(reason, output)
                self.assertIn("Enter its path to attach it as your own package", output)
                self.assertNotIn("Attaching", output)
                self.assertEqual(snapshot(self.target), before)  # Left exactly as the owner had it.
                self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()),
                                 sorted(["harbor", self.target.name]))
                if label in ("changed", "added"):
                    # Its path attaches it as the owner's own package.
                    result, output = self.choose("codex-only", None, str(self.target), "helm")
                    self.assertEqual(result["path"], str(self.target))
                    self.assertEqual(snapshot(self.target), before)

    def test_a_folder_changed_after_its_check_is_not_attached(self):
        self.use_repository()
        fetch = playbook_fetch._fetch

        def tamper(*args, **kwargs):
            result = fetch(*args, **kwargs)
            (result[0] / "crew/helm/ROLE.md").write_text("# helm\n\nSWAPPED\n")
            return result
        with patch.object(playbook_fetch, "_fetch", side_effect=tamper):
            result, output = self.choose("codex-only", None, "agent-playbook", "")
        self.assertIsNone(result)
        self.assertIn("crew/helm/ROLE.md differs from release v7.1.0", output)
        self.assertNotIn("Attaching", output)

    def test_a_commit_file_is_neither_read_nor_shown(self):
        (self.custom / ".commit").write_text("a" * 40 + "\n")
        result, output = self.choose("codex-only", None, str(self.custom), "rigger", "none")
        self.assertEqual(result["path"], str(self.custom))
        self.assertIn(f"Attaching harbor-crew (version 7.1.0) at {self.custom}", output)
        self.assertNotIn("commit", playbook.load(str(self.custom)).label())


class FetchTests(Suggested, unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.home = Path(temporary.name)

    def assert_nothing_left(self):
        teams = self.home / "teams"
        self.assertEqual(list(teams.iterdir()) if teams.exists() else [], [])

    def test_the_official_repository_and_endpoint_over_https(self):
        self.assertEqual(playbook_fetch.REPOSITORY, "https://github.com/pogorelov17/agent-playbook.git")
        self.assertEqual(playbook_fetch.API, "https://api.github.com/repos/pogorelov17/agent-playbook/releases/latest")
        for script in ("lib/playbook_fetch.py", "scripts/fetch-playbook", "bin/t3-boat", "lib/playbook.py",
                       "Dockerfile"):
            with self.subTest(script):  # No release is named: nothing must change when a new one is published.
                text = (ROOT / script).read_text()
                self.assertNotRegex(text, r"\bcommit=[0-9a-f]{40}\b|\b4fec124cb74f")
                self.assertNotRegex(text, r"\bv?1\.0\.\d\b")
        self.assertFalse((ROOT / "lib/playbook_pin.py").exists())

    def test_only_https_is_requested_and_redirects_cannot_leave_it(self):
        for url in ("http://api.github.com/repos/x/y/releases/latest", "file:///etc/passwd", "ftp://example.com/"):
            with self.subTest(url), self.assertRaisesRegex(playbook_fetch.FetchError, "is not an HTTPS address"):
                READ_HTTPS(url)
        handler = playbook_fetch.HttpsOnly()
        request = urllib.request.Request(playbook_fetch.API)
        with self.assertRaisesRegex(playbook_fetch.FetchError, "redirected to http://example.com/x"):
            handler.redirect_request(request, None, 302, "Found", {}, "http://example.com/x")
        self.assertIsNotNone(handler.redirect_request(request, None, 302, "Found", {}, "https://example.com/x"))

    def test_an_unreachable_endpoint_is_a_fetch_error(self):
        with self.assertRaisesRegex(playbook_fetch.FetchError, f"{UNREACHABLE} cannot be read: "):
            READ_HTTPS(UNREACHABLE)
        with self.assertRaisesRegex(playbook_fetch.FetchError, f"{UNREACHABLE} cannot be read: "):
            READ_REDIRECT(UNREACHABLE)
        with self.assertRaisesRegex(playbook_fetch.FetchError, "is not an HTTPS address"):
            READ_REDIRECT("http://github.com/pogorelov17/agent-playbook/releases/latest")

    def rate_limited(self, link):
        """GitHub's API refuses this address's unauthenticated requests; the latest-release link leads to `link`."""
        self.links = []

        def limited(url):
            raise playbook_fetch.Limited(f"{url} answered HTTP 403 rate limit exceeded")

        def redirect(url):
            self.links.append(url)
            return link
        for name, value in (("read_https", limited), ("read_redirect", redirect)):
            patcher = patch.object(playbook_fetch, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_a_rate_limited_api_falls_back_to_the_latest_release_link(self):
        self.use_repository()
        self.rate_limited("https://github.com/pogorelov17/agent-playbook/releases/tag/v7.1.0")
        self.assertEqual(playbook_fetch.fetch(self.home / "teams"), self.target)
        self.assertEqual(self.links, ["https://github.com/pogorelov17/agent-playbook/releases/latest"])
        self.assertEqual(playbook.load(str(self.target)).version, "7.1.0")

    def test_the_latest_release_link_must_lead_to_a_stable_tag_of_the_official_repository(self):
        self.use_repository()
        for link in (None, "https://github.com/pogorelov17/agent-playbook/releases",
                     "https://github.com/someone/agent-playbook/releases/tag/v7.1.0",
                     "https://github.com/pogorelov17/agent-playbook/releases/tag/v7.1.0-rc.1",
                     "https://github.com/pogorelov17/agent-playbook/releases/tag/v7.1.0/x",
                     "http://github.com/pogorelov17/agent-playbook/releases/tag/v7.1.0"):
            with self.subTest(link):
                self.rate_limited(link)
                with self.assertRaisesRegex(playbook_fetch.FetchError,
                                            "answered HTTP 403 rate limit exceeded, and .* is not a stable release"):
                    playbook_fetch.fetch(self.home / "teams")
                self.assert_nothing_left()

    def test_only_a_rate_limit_falls_back(self):
        self.use_repository()
        self.break_network()
        patcher = patch.object(playbook_fetch, "read_redirect", side_effect=AssertionError("fell back"))
        patcher.start()
        self.addCleanup(patcher.stop)
        with self.assertRaisesRegex(playbook_fetch.FetchError, "cannot be read"):
            playbook_fetch.fetch(self.home / "teams")
        self.assert_nothing_left()

    def test_only_a_stable_release_with_a_version_tag_is_accepted(self):
        self.use_repository()
        answers = {
            "not JSON": (b"<html>", "is not JSON"),
            "a list": (b"[]", "names no release tag"),
            "no tag": (json.dumps({"draft": False, "prerelease": False}).encode(), "names no release tag"),
            "draft": (json.dumps({"tag_name": "v7.1.0", "draft": True, "prerelease": False}).encode(),
                      "is a draft or a prerelease"),
            "prerelease": (json.dumps({"tag_name": "v7.1.0", "draft": False, "prerelease": True}).encode(),
                           "is a draft or a prerelease"),
            "no draft flag": (json.dumps({"tag_name": "v7.1.0", "prerelease": False}).encode(),
                              "is a draft or a prerelease"),
            "branch name": (json.dumps({"tag_name": "main", "draft": False, "prerelease": False}).encode(),
                            "'main' is not a stable version tag"),
            "prerelease tag": (json.dumps({"tag_name": "v7.1.0-rc.1", "draft": False, "prerelease": False}).encode(),
                               "'v7.1.0-rc.1' is not a stable version tag"),
            "option": (json.dumps({"tag_name": "--upload-pack=x", "draft": False, "prerelease": False}).encode(),
                       "is not a stable version tag"),
            "leading zero": (json.dumps({"tag_name": "v07.1.0", "draft": False, "prerelease": False}).encode(),
                             "is not a stable version tag"),
        }
        for label, (body, message) in answers.items():
            with self.subTest(label):
                self.latest = body
                with self.assertRaisesRegex(playbook_fetch.FetchError, message):
                    playbook_fetch.fetch(self.home / "teams")
                self.assert_nothing_left()

    def test_a_published_tag_that_cannot_be_fetched_leaves_nothing(self):
        self.use_repository()
        self.publish("v9.9.9")  # The answer names a tag the repository does not hold.
        with self.assertRaisesRegex(playbook_fetch.FetchError, "git fetch failed"):
            playbook_fetch.fetch(self.home / "teams")
        self.assert_nothing_left()

    def test_the_download_is_written_as_data_and_never_runs_package_code(self):
        self.use_repository()
        marker = self.home / "ran"
        script = self.repository / "scripts/check.py"
        script.parent.mkdir()
        script.write_text(f"open({str(marker)!r}, 'w').close()\n")
        script.chmod(0o755)
        release_package(self.repository, "7.2.0")
        self.publish("v7.2.0")
        target = playbook_fetch.fetch(self.home / "teams")
        self.assertFalse(marker.exists())
        self.assertEqual(target, self.home / "teams/agent-playbook-7.2.0")
        self.assertEqual(playbook.load(str(target)).version, "7.2.0")
        self.assertFalse(os.access(target / "scripts/check.py", os.X_OK))
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), [target.name])

    def test_links_are_refused_and_nothing_is_left(self):
        self.use_repository(link=True)
        with self.assertRaisesRegex(playbook_fetch.FetchError, "shortcut.md in release v7.1.0 is not a regular file"):
            playbook_fetch.fetch(self.home / "teams")
        self.assert_nothing_left()

    def test_an_invalid_package_in_the_release_is_refused(self):
        self.use_repository()
        (self.repository / "team.json").write_text("{}")
        git(self.repository, "commit", "--quiet", "-am", "break")
        git(self.repository, "tag", "v7.2.0")
        self.publish("v7.2.0")
        with self.assertRaisesRegex(playbook_fetch.FetchError, "release v7.2.0 is not a valid playbook: .*schema 1"):
            playbook_fetch.fetch(self.home / "teams")
        self.assert_nothing_left()

    def test_a_schema_that_is_not_the_integer_1_is_refused(self):
        # agent-playbook's own checker, which the bundled build ran before T3 Boat validated the download itself,
        # accepts only the JSON integer 1: true (which Python compares equal to 1) and 1.0 are refused, in team.json
        # and in every model set file.
        self.use_repository()
        manifest = json.loads((self.repository / "team.json").read_text())
        model_set = {"schema": 1, "name": "solo", "roles": {"helm": {"provider": "codex", "family": "sol",
                                                                     "effort": "high"}}}
        cases = (("team.json", "true", "team.json: schema must be the integer 1, got True"),
                 ("team.json", "1.0", "team.json: schema must be the integer 1, got 1.0"),
                 ("sets/solo.json", "true", "sets/solo.json: schema must be the integer 1, got True"),
                 ("sets/solo.json", None, "sets/solo.json: schema must be the integer 1, got None"))
        for number, (name, schema, message) in enumerate(cases):
            with self.subTest(file=name, schema=schema):
                tag = f"v7.{number + 2}.0"
                written = dict(manifest, version=tag[1:], model_sets={"solo": "sets/solo.json"})
                written_set = dict(model_set)
                target = written if name == "team.json" else written_set
                if schema is None:
                    del target["schema"]
                else:
                    target["schema"] = json.loads(schema)
                (self.repository / "sets").mkdir(exist_ok=True)
                (self.repository / "sets/solo.json").write_text(json.dumps(written_set))
                (self.repository / "team.json").write_text(json.dumps(written))
                self.assertIsNotNone(playbook.load(str(self.repository)))  # T3 Boat's loader alone accepts it.
                git(self.repository, "add", "-A")
                git(self.repository, "commit", "--quiet", "-m", tag)
                git(self.repository, "tag", tag)
                self.publish(tag)
                with self.assertRaises(playbook_fetch.FetchError) as caught:
                    playbook_fetch.load(self.home / "teams")
                self.assertIs(type(caught.exception), playbook_fetch.FetchError)
                self.assertIn(f"release {tag} is not a valid playbook: {message}", str(caught.exception))
                self.assert_nothing_left()

    def test_a_release_without_a_package_name_or_with_a_role_missing_from_a_model_set_is_refused(self):
        # agent-playbook's own checker, which the bundled build ran before T3 Boat validated the download itself,
        # requires a non-empty package name and a model in every model set for every role team.json declares.
        # T3 Boat's loader alone accepts both (it names an unnamed package "playbook" and leaves a role without a
        # model to the team lead), so the download refuses them before the release gets its folder.
        self.use_repository()
        manifest = json.loads((self.repository / "team.json").read_text())
        both = {"helm": {"provider": "codex", "family": "sol", "effort": "high"},
                "deck": {"provider": "codex", "family": "luna", "effort": "low"}}
        cases = (("no name", {"name": None}, both, "team.json: name must be a non-empty string, got None"),
                 ("empty name", {"name": " "}, both, "team.json: name must be a non-empty string, got ' '"),
                 ("number name", {"name": 7}, both, "team.json: name must be a non-empty string, got 7"),
                 ("role without a model", {}, {"helm": both["helm"]}, "sets/solo.json: role 'deck' has no model"))
        for number, (label, fields, assignments, message) in enumerate(cases):
            with self.subTest(label):
                tag = f"v7.{number + 2}.0"
                written = dict(manifest, version=tag[1:], model_sets={"solo": "sets/solo.json"})
                for key, value in fields.items():
                    if value is None:
                        del written[key]
                    else:
                        written[key] = value
                (self.repository / "sets").mkdir(exist_ok=True)
                (self.repository / "sets/solo.json").write_text(
                    json.dumps({"schema": 1, "name": "solo", "roles": assignments}))
                (self.repository / "team.json").write_text(json.dumps(written))
                self.assertIsNotNone(playbook.load(str(self.repository)))  # T3 Boat's loader alone accepts it.
                git(self.repository, "add", "-A")
                git(self.repository, "commit", "--quiet", "-m", tag)
                git(self.repository, "tag", tag)
                self.publish(tag)
                with self.assertRaises(playbook_fetch.FetchError) as caught:
                    playbook_fetch.load(self.home / "teams")
                self.assertIs(type(caught.exception), playbook_fetch.FetchError)
                self.assertIn(f"release {tag} is not a valid playbook: {message}", str(caught.exception))
                self.assert_nothing_left()
                # The same package in an image's bundled copy is refused before it is copied or selected.
                bundled = self.home / f"image-{number}"
                shutil.copytree(self.repository, bundled, ignore=shutil.ignore_patterns(".git"))
                with self.assertRaises(playbook_fetch.FetchError) as caught:
                    playbook_fetch.keep_bundled(self.home / "teams", bundled)
                self.assertIn(f"release {tag} is not a valid playbook: {message}", str(caught.exception))
                self.assert_nothing_left()
        # A complete release with the same model set is accepted.
        (self.repository / "sets/solo.json").write_text(json.dumps({"schema": 1, "name": "solo", "roles": both}))
        (self.repository / "team.json").write_text(json.dumps(dict(manifest, version="7.9.0",
                                                                   model_sets={"solo": "sets/solo.json"})))
        git(self.repository, "add", "-A")
        git(self.repository, "commit", "--quiet", "-m", "complete")
        git(self.repository, "tag", "v7.9.0")
        self.publish("v7.9.0")
        self.assertEqual(playbook_fetch.load(self.home / "teams").model_set("solo")["roles"]["deck"][0]["family"],
                         "luna")

    def test_a_release_over_a_limit_is_refused_before_its_folder_is_created(self):
        # Every check the attached read runs also runs before the release gets its folder, so a refused release
        # leaves no folder of its version behind to block a later valid one of the same version.
        self.use_repository()
        extra = self.repository / "extra"
        extra.mkdir()
        for number in range(40):
            (extra / f"{number}.md").write_text(f"{number}\n")
        release_package(self.repository, "7.2.0")
        self.publish("v7.2.0")
        with patch.object(playbook_fetch, "MAX_ENTRIES", 30):
            with self.assertRaises(playbook_fetch.FetchError) as caught:
                playbook_fetch.load(self.home / "teams")
            self.assertIs(type(caught.exception), playbook_fetch.FetchError)
            self.assertIn("release v7.2.0 holds more than 30 files and folders", str(caught.exception))
            self.assert_nothing_left()
            # The same version, published again within the limit, is then downloaded and attached.
            shutil.rmtree(extra)
            git(self.repository, "add", "-A")
            git(self.repository, "commit", "--quiet", "-m", "smaller")
            git(self.repository, "tag", "-f", "-a", "-m", "release", "v7.2.0")
            package = playbook_fetch.load(self.home / "teams")
        self.assertEqual((package.root, package.version), (self.home / "teams/agent-playbook-7.2.0", "7.2.0"))
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), ["agent-playbook-7.2.0"])

    def test_a_release_without_a_package_version_is_refused(self):
        self.use_repository()
        manifest = json.loads((self.repository / "team.json").read_text())
        del manifest["version"]
        (self.repository / "team.json").write_text(json.dumps(manifest))
        git(self.repository, "commit", "--quiet", "-am", "unversioned")
        git(self.repository, "tag", "v7.2.0")
        self.publish("v7.2.0")
        with self.assertRaisesRegex(playbook_fetch.FetchError, "release v7.2.0 holds a team.json of version none, "
                                                               "not 7.2.0"):
            playbook_fetch.fetch(self.home / "teams")
        self.assert_nothing_left()

    def test_an_owner_folder_with_the_download_name_is_never_replaced(self):
        self.use_repository()
        self.target.mkdir(parents=True)
        (self.target / "mine.md").write_text("mine\n")
        with self.assertRaisesRegex(playbook_fetch.Mismatch, "does not hold release v7.1.0: .*mine.md was added"):
            playbook_fetch.fetch(self.home / "teams")
        self.assertEqual([p.name for p in self.target.iterdir()], ["mine.md"])
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), [self.target.name])

    def test_the_bundled_build_downloads_into_the_named_folder(self):
        self.use_repository()
        target = self.home / "image/playbook"
        result = subprocess.run(
            [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import playbook_fetch; "
             "playbook_fetch.REPOSITORY = sys.argv[3]; playbook_fetch.read_https = lambda url: sys.argv[4].encode(); "
             "playbook_fetch.bundle(sys.argv[2])",
             str(ROOT / "lib"), str(target), playbook_fetch.REPOSITORY, self.latest.decode()],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"suggested-crew (version 7.1.0) at {target}", result.stderr)
        self.assertEqual(playbook.load(str(target)).version, "7.1.0")
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["playbook"])

    def bundle(self, target):
        return subprocess.run(
            [sys.executable, "-I", "-c", "import sys; sys.path.insert(0, sys.argv[1]); import playbook_fetch; "
             "playbook_fetch.REPOSITORY = sys.argv[3]; playbook_fetch.read_https = lambda url: sys.argv[4].encode(); "
             "playbook_fetch.bundle(sys.argv[2])",
             str(ROOT / "lib"), str(target), playbook_fetch.REPOSITORY, self.latest.decode()],
            capture_output=True, text=True)

    def test_the_bundled_build_reuses_an_earlier_helper_output_of_the_same_release(self):
        # The helper before this change (scripts/fetch-playbook at a pinned commit) wrote a `.commit` file beside the
        # release's files and reused its output when that file named its pin. Run again on that untouched output of
        # the same release, the helper reuses it: every other file must still be exactly the release's, and the
        # `.commit` file is neither read nor trusted, only allowed as a regular file at the top.
        self.use_repository()
        target = self.home / "image/playbook"
        self.assertEqual(self.bundle(target).returncode, 0)
        (target / ".commit").write_text("4fec124cb74fe4be2791db9aa04380033dc78ce4\n")
        before = snapshot(target)
        result = self.bundle(target)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"suggested-crew (version 7.1.0) at {target}", result.stderr)
        self.assertEqual(snapshot(target), before)
        self.assertEqual(sorted(p.name for p in target.parent.iterdir()), ["playbook"])
        # Anything else that differs is still refused and left as it is, also beside a `.commit` file.
        (target / "crew/helm/ROLE.md").write_text("EDITED\n")
        before = snapshot(target)
        result = self.bundle(target)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("crew/helm/ROLE.md differs from release v7.1.0", result.stderr)
        self.assertEqual(snapshot(target), before)
        (target / "crew/helm/ROLE.md").write_bytes(
            subprocess.run(["git", "-C", str(self.repository), "show", "v7.1.0:crew/helm/ROLE.md"],
                           capture_output=True, check=True).stdout)
        for kind in ("folder", "link"):
            with self.subTest(kind):
                (target / ".commit").unlink() if not (target / ".commit").is_dir() else (target / ".commit").rmdir()
                if kind == "folder":
                    (target / ".commit").mkdir()
                else:
                    (target / ".commit").symlink_to("team.json")
                result = self.bundle(target)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(".commit", result.stderr)
        # The setup download keeps no such allowance: its folder never held a `.commit` file.
        (target / ".commit").unlink()
        teams = self.home / "teams"
        shutil.copytree(target, self.target)
        (self.target / ".commit").write_text("4fec124cb74fe4be2791db9aa04380033dc78ce4\n")
        with self.assertRaisesRegex(playbook_fetch.Mismatch, r"\.commit was added"):
            playbook_fetch.load(teams)

    def test_the_bundle_script_uses_the_same_download(self):
        script = (ROOT / "scripts/fetch-playbook").read_text()
        self.assertIn("playbook_fetch.bundle(", script)
        self.assertNotIn("check.py", script)  # No code from the package runs, at build time either.


class LiveReleaseTests(unittest.TestCase):
    """Against GitHub: the real latest release of the official repository downloads, its tag matches its package
    version, it loads, a second selection reuses it, and a tampered copy is refused and left as it is. Skipped only
    when GitHub cannot be reached."""

    def test_real_latest_release(self):
        if os.environ.get("T3_BOAT_OFFLINE") == "1":
            self.skipTest("T3_BOAT_OFFLINE=1")
        try:
            release = playbook_fetch.latest_release()
        except playbook_fetch.FetchError as error:
            if "cannot be read" in str(error):
                self.skipTest(f"GitHub is unreachable from here: {error}")
            raise
        # The latest-release link, used when the API is rate-limited, names the same release.
        self.assertEqual(playbook_fetch.linked_release(), release)
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        teams = Path(temporary.name)
        package = playbook_fetch.load(teams)
        target = teams / f"agent-playbook-{release.version}"
        self.assertEqual(package.root, target)
        self.assertEqual(package.name, "agent-playbook")
        self.assertEqual("v" + package.version, release.tag)
        self.assertIn(f"agent-playbook (version {release.version}) at {target}", package.label())
        self.assertFalse((target / ".commit").exists())
        self.assertEqual(sorted(p.name for p in teams.iterdir()), [target.name])
        self.assertEqual(playbook_fetch.load(teams).root, target)  # Reused: the same files.
        (target / "roles/lead/ROLE.md").write_text("TAMPERED\n")
        before = snapshot(target)
        with self.assertRaisesRegex(playbook_fetch.Mismatch, f"roles/lead/ROLE.md differs from release {release.tag}"):
            playbook_fetch.load(teams)
        self.assertEqual(snapshot(target), before)
        self.assertEqual(sorted(p.name for p in teams.iterdir()), [target.name])


class EarlierBundledSelectionTests(Suggested, unittest.TestCase):
    """A bundled choice that an earlier T3 Boat saved as the image's own folder (/opt/t3-boat/playbook) and applied.
    When the image is replaced by one that bundles another release, the container start keeps the release that was
    applied: before anything overwrites the applied record, it finds that release by the record's version, label, worker
    guides and model assignments, in the image when it still bundles it, in the saved copy on the volume, or else at
    the official repository's tag of that version (never Latest), and attaches it from the volume. When none matches,
    the new image's release is not applied and the record is kept."""
    choose = test_setup_playbook.ChoosePlaybookTests.choose
    PROFILE = "claude-only"
    EARLIER_LABEL = "agent-playbook (version 7.1.0, commit 4fec124cb74f)"  # As the earlier T3 Boat labelled it.

    def setUp(self):
        test_setup_playbook.ChoosePlaybookTests.setUp(self)
        # The official repository, with the bundled release at its tag v7.1.0. Latest is never asked.
        self.repository = self.home / "remote"
        shutil.copytree(self.bundled, self.repository)
        git(self.repository, "init", "--quiet")
        git(self.repository, "add", "-A")
        git(self.repository, "commit", "--quiet", "-m", "release 7.1.0")
        git(self.repository, "tag", "-a", "-m", "release", "v7.1.0")
        for name, value in (("REPOSITORY", "file://" + str(self.repository)),
                            ("read_https", AssertionError("Latest was asked")),
                            ("read_redirect", AssertionError("Latest was asked"))):
            patcher = (patch.object(playbook_fetch, name, value) if isinstance(value, str)
                       else patch.object(playbook_fetch, name, side_effect=value))
            patcher.start()
            self.addCleanup(patcher.stop)
        self.kept = self.home / "teams/agent-playbook-7.1.0"
        self.attachment = {"path": str(self.bundled), "model_set": "claude-only", "lead_role": "lead"}
        self.saved = save(self.home, self.PROFILE, self.attachment)
        self.applied = boat_profile.applied_path(self.PROFILE)
        boat_profile.prepare(self.PROFILE)  # As the earlier T3 Boat applied it, from the image's folder.
        record = json.loads(self.applied.read_text())
        label = record["playbook"]["label"]
        self.assertEqual(label, "agent-playbook (version 7.1.0)")
        record["playbook"]["label"] = self.EARLIER_LABEL
        record["playbook"]["roles"] = {role: text.replace(label, self.EARLIER_LABEL, 1)
                                       for role, text in record["playbook"]["roles"].items()}
        self.applied.write_text(json.dumps(record, indent=2) + "\n")
        self.record = self.applied.read_text()
        self.earlier = record["playbook"]

    def replace_image(self, version="7.2.0"):
        """A newer image whose build bundled another release at the same path: other guides and other models."""
        test_setup_playbook.ChoosePlaybookTests.replace_image(self, version)
        lead = self.bundled / "crew/lead/ROLE.md"
        lead.write_text(lead.read_text() + "NEWER-RELEASE\n")
        model_set = self.bundled / "assignments/claude-only.json"
        model_set.write_text(model_set.read_text().replace("opus", "sonnet"))

    def start(self):
        """The container start (boat_profile.py PROFILE), before T3 runs and before any setup prompt."""
        output = io.StringIO()
        with redirect_stderr(output):
            boat_profile.prepare(self.PROFILE, start=True)
        return output.getvalue()

    def generated(self):
        return "".join(path.read_text() for path in sorted((self.home / ".claude").rglob("*")) if path.is_file())

    def assert_kept(self, path):
        state = json.loads(self.saved.read_text())
        self.assertEqual(state["playbook"], dict(self.attachment, path=str(path)))
        self.assertTrue(boat_profile.applied(self.PROFILE))
        record = json.loads(self.applied.read_text())["playbook"]
        self.assertEqual(record["label"], "agent-playbook (version 7.1.0)")
        self.assertEqual(record["assignments"], self.earlier["assignments"])
        self.assertEqual(record["assignments"]["lead"]["entries"][0]["family"], "opus")
        self.assertEqual(sorted(record["roles"]), sorted(self.earlier["roles"]))
        for role, text in record["roles"].items():
            self.assertEqual(text.replace("agent-playbook (version 7.1.0)", self.EARLIER_LABEL, 1),
                             self.earlier["roles"][role])
        self.assertNotIn("NEWER-RELEASE", self.generated())
        self.assertNotIn("7.2.0", self.generated())
        self.assertFalse(boat_profile.held_path(self.PROFILE).exists())
        self.assertEqual(playbook.load(str(path)).version, "7.1.0")

    def assert_held(self):
        self.assertEqual(json.loads(self.saved.read_text())["playbook"], self.attachment)  # The choice is unchanged.
        self.assertFalse(self.applied.exists())  # No worker starts from it, nor from the new image's release.
        with self.assertRaisesRegex(playbook.PlaybookError, "could not be restored"):
            boat_profile.applied(self.PROFILE)  # As for any attachment that cannot be read (t3-boat status).
        self.assertNotIn("NEWER-RELEASE", self.generated())
        self.assertNotIn("7.2.0", self.generated())
        self.assertFalse(list((self.home / ".claude/skills").glob("playbook-*")))
        with self.assertRaisesRegex(playbook.PlaybookError, "could not be restored"):
            boat_profile.check_attachment(self.PROFILE, self.attachment)
        self.assertIn("cannot be read: ", test_setup_playbook.cli.describe(self.attachment, self.PROFILE))
        self.assertNotIn("7.2.0", test_setup_playbook.cli.describe(self.attachment, self.PROFILE))

    def test_a_replaced_image_keeps_the_applied_release_from_its_tag_and_later_starts_offline(self):
        self.replace_image()
        output = self.start()
        self.assertIn(f"kept at {self.kept}", output)
        self.assert_kept(self.kept)
        self.assertEqual(sorted(p.name for p in (self.home / "teams").iterdir()), ["agent-playbook-7.1.0", "harbor"])
        # A later start reads the copy on the volume, offline, and changes nothing.
        self.offline()
        before = {path: path.read_bytes() for path in (self.saved, self.applied)}
        self.assertEqual(self.start(), "")
        self.assert_kept(self.kept)
        self.assertEqual({path: path.read_bytes() for path in before}, before)

    def test_the_container_start_command_restores_it_before_applying(self):
        # What `t3-boat serve` runs before T3: lib/boat_profile.py PROFILE.
        self.replace_image()
        output = io.StringIO()
        with patch.object(sys, "argv", ["boat_profile.py", self.PROFILE]), redirect_stderr(output):
            runpy.run_path(str(ROOT / "lib/boat_profile.py"), run_name="__main__")
        self.assertIn(f"kept at {self.kept}", output.getvalue())
        self.assert_kept(self.kept)

    def test_an_image_that_still_bundles_the_applied_release_is_copied_offline(self):
        self.offline()
        self.start()
        self.assert_kept(self.kept)

    def test_a_saved_copy_of_the_applied_version_is_used_offline(self):
        playbook_fetch.keep_bundled(self.home / "teams", self.bundled)
        self.replace_image()
        self.offline()
        self.start()
        self.assert_kept(self.kept)

    def test_an_unavailable_tag_keeps_the_record_and_applies_no_new_release(self):
        self.replace_image()
        git(self.repository, "tag", "-d", "v7.1.0")
        output = self.start()
        self.assertIn("could not be restored", output)
        self.assertIn("git fetch failed", output)
        held = boat_profile.held_path(self.PROFILE)
        self.assertIn(f"{held} keeps the record", output)
        self.assertEqual(held.read_text(), self.record)  # The record of the applied release is kept as evidence.
        self.assert_held()
        self.assertFalse(self.kept.exists())
        # Setup's Enter does not attach the new image's release in its place.
        result, shown = self.choose(self.PROFILE, self.attachment, "", "none")
        self.assertIsNone(result)
        self.assertIn("could not be restored", shown)
        self.assertNotIn("Attaching", shown)
        # Once the tag can be fetched again, the next start restores the release from the kept record.
        git(self.repository, "tag", "-a", "-m", "release", "v7.1.0", "HEAD")
        self.start()
        self.assert_kept(self.kept)

    def test_without_a_matching_record_no_new_release_is_applied_until_setup_chooses(self):
        self.applied.unlink()
        self.replace_image()
        output = self.start()
        self.assertIn("could not be restored", output)
        self.assert_held()
        # The owner chooses in setup: `bundled` copies the new image's release and applies it; the hold ends.
        result, _ = self.choose(self.PROFILE, self.attachment, "bundled")
        newer = self.home / "teams/agent-playbook-7.2.0"
        self.assertEqual(result, dict(self.attachment, path=str(newer)))
        state = dict(json.loads(self.saved.read_text()), playbook=result)
        boat_profile.prepare(self.PROFILE, state, loaded=boat_profile.check_attachment(self.PROFILE, result))
        self.assertFalse(boat_profile.held_path(self.PROFILE).exists())
        self.assertTrue(boat_profile.applied(self.PROFILE))
        self.assertIn("NEWER-RELEASE", self.generated())

    def test_a_tag_that_differs_from_the_applied_release_is_not_used(self):
        self.replace_image()
        (self.repository / "crew/lead/ROLE.md").write_text("# lead\n\nRETAGGED\n")
        git(self.repository, "commit", "--quiet", "-am", "retag")
        git(self.repository, "tag", "-f", "-a", "-m", "release", "v7.1.0")
        output = self.start()
        self.assertIn("could not be restored", output)
        self.assert_held()
        self.assertNotIn("RETAGGED", self.generated())


class SetupSuggestedTests(Suggested, unittest.TestCase):
    setUp = test_setup_playbook.SetupWithPlaybookTests.setUp
    run_setup = test_setup_playbook.SetupWithPlaybookTests.run_setup

    def test_setup_downloads_applies_and_reports_the_suggested_playbook(self):
        self.use_repository()
        code, output = self.run_setup("codex-only", "agent-playbook", "helm", "gpt-6-luna", "", "", "")
        self.assertEqual(code, 0, output)
        state = json.loads((self.home / "profiles/codex-only.json").read_text())
        self.assertEqual(state["playbook"], {"path": str(self.target), "model_set": None, "lead_role": "helm"})
        self.assertIn(f"Playbook: suggested-crew (version 7.1.0) at {self.target}", output)
        package = playbook.load(str(self.target))
        for role in package.roles:
            self.assertTrue(playbook_skills.generated(playbook_skills.skill_path(self.home / ".codex", package, role)))
        self.assertIn("helm guide at", (self.home / ".codex/AGENTS.md").read_text())

    def test_a_saved_release_stays_selected_when_a_newer_one_is_published(self):
        self.use_repository("7.1.0")
        saved = save(self.home, "codex-only", {"path": str(self.target), "model_set": None, "lead_role": "helm"})
        playbook_fetch.fetch(self.home / "teams")
        release_package(self.repository, "7.2.0")
        self.publish("v7.2.0")
        self.offline()
        code, output = self.run_setup("codex-only", "", "", "", "", "", "")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(saved.read_text())["playbook"]["path"], str(self.target))
        self.assertIn(f"Playbook: suggested-crew (version 7.1.0) at {self.target}", output)
        self.assertFalse((self.home / "teams/agent-playbook-7.2.0").exists())

    def test_a_failed_download_resumes_the_saved_package_and_applies_provider_inheritance(self):
        self.use_repository()
        self.break_network()
        saved = save(self.home, "codex-only", {"path": str(self.custom), "model_set": None, "lead_role": "rigger"})
        before = saved.read_text()
        code, output = self.run_setup("codex-only", "agent-playbook", "", "", "", "", "")
        self.assertEqual(code, 0, output)
        self.assertIn("could not be downloaded", output)
        expected = json.loads(before)["playbook"]
        expected["model_set"] = "codex-crew"
        self.assertEqual(json.loads(saved.read_text())["playbook"], expected)
        self.assertFalse(self.target.exists())

    def test_setup_without_a_playbook_stays_generic_and_offline(self):
        self.use_repository()
        self.offline()
        code, output = self.run_setup("codex-only", "", "gpt-6-luna", "", "", "")
        self.assertEqual(code, 0, output)
        self.assertIsNone(json.loads((self.home / "profiles/codex-only.json").read_text())["playbook"])
        self.assertIn("## Workers and briefs", (self.home / ".codex/skills/t3-boat/SKILL.md").read_text())
        self.assertFalse(list((self.home / ".codex/skills").glob("playbook-*")))


if __name__ == "__main__":
    unittest.main()
