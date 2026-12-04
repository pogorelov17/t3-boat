"""Download the suggested external playbook, only when the owner selects it in setup: the latest stable release that
GitHub Releases names for the official repository.

Nothing else downloads it: the default image, its build and a container start never fetch a playbook. Setup asks
GitHub's latest-release endpoint over HTTPS which release is current. GitHub names only a published, stable release
there, and the answer is checked again: not a draft, not a prerelease, and a tag of the form vMAJOR.MINOR.PATCH.
When GitHub's API refuses this address's unauthenticated requests (HTTP 403 or 429, as on shared addresses), the
repository's latest-release link (/releases/latest), which leads to the same release, is read instead: it must
redirect to that repository's /releases/tag/vMAJOR.MINOR.PATCH.
Git then fetches that tag from the official repository over HTTPS, Python writes each file of its tree as a plain
file, and the result must load as a playbook (playbook.load) whose team.json names the tag's version. Nothing here
names a release, a commit or a file table, so a new release of the playbook needs no change to T3 Boat. The download
is data only: no code from the package runs on this server, and no hook, filter, link or submodule from the
repository is followed.

The release lands in its own folder under /data/teams, named after its version, so a later setup or container start
reads it from the volume without the network, and an attached release stays attached when a newer one is published,
until the owner selects the suggested playbook again. A folder of that name is used again only when it holds exactly
the files just downloaded; a folder that differs is refused and left as it is, since the owner may have edited it on
purpose. Every check runs on a temporary copy before the release gets that folder, so a refused release leaves
nothing behind and changes no selection.

An image built with BUNDLE_PLAYBOOK=1 holds the release that was the latest when it was built (bundle). Setup's
`bundled` choice copies it into the same kind of folder, offline and under the same checks (keep_bundled), so it
stays selected when the image is replaced by one that bundles a newer release.
"""
import hashlib
import http.client
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import NamedTuple

import playbook

NAME = "agent-playbook"
URL = "https://github.com/pogorelov17/agent-playbook"
REPOSITORY = URL + ".git"
API = "https://api.github.com/repos/pogorelov17/agent-playbook/releases/latest"
LINK = URL + "/releases/latest"  # GitHub's documented link to the latest release; it redirects to the release's tag.
TAG_PAGE = URL + "/releases/tag/"
# A stable version tag: no prerelease or build suffix, no leading zeros, ASCII digits only.
TAG = re.compile(r"v((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))")
MAX_ANSWER = 1 << 20    # Bytes of the latest-release answer.
MAX_TREE = 64 << 20     # Bytes of the whole downloaded tree; the package's own limits are checked when it loads.
MAX_ENTRIES = 10000     # Entries of a folder compared with a download.
REQUEST_TIMEOUT = 30
TIMEOUT = 300
SHOWN = 5               # Differences named in one message.
# The file the bundling helper of earlier T3 Boat versions wrote beside the release's files, at the top of its output,
# to name the commit it had pinned. Only the bundling helper allows it in a folder it reuses (bundle); it is neither read
# nor trusted, and every other file must still be exactly the release's.
EARLIER_HELPER_FILE = ".commit"


class FetchError(Exception):
    """The suggested playbook could not be downloaded or is not a valid release; the message says why."""


class Limited(FetchError):
    """GitHub's API refused the request for its rate limit (HTTP 403 or 429)."""


class Mismatch(FetchError):
    """The download folder exists but does not hold the release just downloaded. It is left as it is."""


class Release(NamedTuple):
    tag: str        # As published, for example v1.2.3.
    version: str    # The tag without its v: the version the package's team.json must name.


def destination(teams, release):
    return Path(teams) / f"{NAME}-{release.version}"


class HttpsOnly(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another HTTPS address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not newurl.startswith("https://"):
            raise FetchError(f"{req.full_url} redirected to {newurl}, which is not an HTTPS address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    """Follow no redirect: the redirect itself is the answer (read_redirect)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def read_https(url):
    """The body of a GET request to an HTTPS address, at most MAX_ANSWER bytes. Raises FetchError naming the reason,
    Limited for a rate limit."""
    if not url.startswith("https://"):
        raise FetchError(f"{url} is not an HTTPS address")
    request = urllib.request.Request(url, headers={"Accept": "application/vnd.github+json", "User-Agent": "t3-boat",
                                                   "X-GitHub-Api-Version": "2022-11-28"})
    try:
        with urllib.request.build_opener(HttpsOnly).open(request, timeout=REQUEST_TIMEOUT) as response:
            data = response.read(MAX_ANSWER + 1)
    except urllib.error.HTTPError as error:
        kind = Limited if error.code in (403, 429) else FetchError
        raise kind(f"{url} answered HTTP {error.code} {error.reason}") from None
    except urllib.error.URLError as error:
        raise FetchError(f"{url} cannot be read: {error.reason}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise FetchError(f"{url} cannot be read: {error}") from None
    if len(data) > MAX_ANSWER:
        raise FetchError(f"{url} answered more than {MAX_ANSWER} bytes")
    return data


def read_redirect(url):
    """Where a HEAD request to an HTTPS address redirects, as an absolute address, or None if it does not redirect.
    Raises FetchError naming the reason."""
    if not url.startswith("https://"):
        raise FetchError(f"{url} is not an HTTPS address")
    request = urllib.request.Request(url, method="HEAD", headers={"User-Agent": "t3-boat"})
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=REQUEST_TIMEOUT):
            return None
    except urllib.error.HTTPError as error:
        if 300 <= error.code < 400 and error.headers.get("Location"):
            return urllib.parse.urljoin(url, error.headers["Location"])
        raise FetchError(f"{url} answered HTTP {error.code} {error.reason}") from None
    except urllib.error.URLError as error:
        raise FetchError(f"{url} cannot be read: {error.reason}") from None
    except (OSError, ValueError, http.client.HTTPException) as error:
        raise FetchError(f"{url} cannot be read: {error}") from None


def linked_release():
    """The release the repository's latest-release link leads to: GitHub redirects it to that release's tag page."""
    target = read_redirect(LINK)
    tag = target[len(TAG_PAGE):] if target and target.startswith(TAG_PAGE) else ""
    match = TAG.fullmatch(tag)
    if not match:
        raise FetchError(f"{LINK} leads to {target or 'no release'}, which is not a stable release tag of {URL}")
    return Release(tag, match[1])


def latest_release():
    """The release GitHub Releases names as the latest of the official repository: stable and tagged vX.Y.Z. Read from
    GitHub's API, or from the latest-release link while the API refuses this address for its rate limit."""
    try:
        data = read_https(API)
    except Limited as error:
        try:
            return linked_release()
        except FetchError as fallback:
            raise FetchError(f"{error}, and {fallback}") from None
    try:
        answer = json.loads(data)
    except (ValueError, RecursionError):
        raise FetchError(f"the answer of {API} is not JSON") from None
    tag = answer.get("tag_name") if isinstance(answer, dict) else None
    if not isinstance(tag, str):
        raise FetchError(f"the answer of {API} names no release tag")
    if answer.get("draft") is not False or answer.get("prerelease") is not False:
        raise FetchError(f"the latest release {tag!r} is a draft or a prerelease")
    match = TAG.fullmatch(tag)
    if not match:
        raise FetchError(f"the latest release tag {tag!r} is not a stable version tag (vMAJOR.MINOR.PATCH)")
    return Release(tag, match[1])


def _git(work, *args):
    env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "HOME": str(work), "GIT_CONFIG_NOSYSTEM": "1",
           "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    command = ["git", "-c", "protocol.allow=never", "-c", "protocol.https.allow=always",
               "-c", "protocol.file.allow=always", "-c", "credential.helper=", "-c", "core.hooksPath=" + os.devnull,
               "-C", str(work / "repo"), *args]
    try:
        result = subprocess.run(command, capture_output=True, env=env, stdin=subprocess.DEVNULL, timeout=TIMEOUT)
    except subprocess.TimeoutExpired:
        raise FetchError(f"git {args[0]} did not finish within {TIMEOUT} seconds") from None
    except OSError as error:
        raise FetchError(f"git cannot run: {error.strerror or error}") from None
    if result.returncode:
        detail = " ".join(result.stderr.decode("utf-8", errors="replace").split())[-300:]
        raise FetchError(f"git {args[0]} failed" + (f": {detail}" if detail else ""))
    return result.stdout


def _write_tree(work, tree, tree_id, tag):
    """Write the files of git tree `tree_id` under `tree` from git's object data: regular files only, nothing
    executable. Returns the SHA-256 of each file by its relative path."""
    listing = _git(work, "ls-tree", "-r", "-z", tree_id)
    files, total = {}, 0
    entries = list(filter(None, listing.split(b"\0")))
    folders = {name.rsplit(b"/", end)[0] for entry in entries for name in [entry.partition(b"\t")[2]]
               for end in range(1, name.count(b"/") + 1)}
    if len(entries) + len(folders) > MAX_ENTRIES:
        raise FetchError(f"release {tag} holds more than {MAX_ENTRIES} files and folders")
    for entry in entries:
        meta, _, name = entry.partition(b"\t")
        mode, kind, blob = meta.decode("ascii").split()
        path = name.decode("utf-8", errors="replace")
        parts = path.split("/")
        if mode not in ("100644", "100755") or kind != "blob":
            raise FetchError(f"{path} in release {tag} is not a regular file (mode {mode})")
        if path.startswith("/") or any(part in ("", ".", "..") for part in parts):
            raise FetchError(f"{path!r} in release {tag} is not a plain relative path")
        data = _git(work, "cat-file", "blob", blob)
        total += len(data)
        if total > MAX_TREE:
            raise FetchError(f"release {tag} holds more than {MAX_TREE} bytes")
        target = tree.joinpath(*parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "xb") as handle:
            handle.write(data)
        files[path] = hashlib.sha256(data).hexdigest()
    return files


def _read(path):
    """A regular file's bytes, refusing a link or anything else at the path without blocking."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        return handle.read(MAX_TREE + 1)


def differences(root, files, tag, allowed=()):
    """How the folder `root` differs from a download: `files` maps each downloaded file's relative path to its
    SHA-256. Each difference is a sentence naming a path relative to `root`; none means the folder holds exactly
    those files, each a regular file, with no link anywhere. A name in `allowed` may also be at the top of the folder,
    as a regular file of any content."""
    root = Path(root)
    found, seen, total = [], set(), 0
    folders = {"/".join(path.split("/")[:end]) for path in files for end in range(1, path.count("/") + 1)}
    try:
        if root.is_symlink() or not root.is_dir():
            return [f"{root} is not a folder"]
    except OSError as error:
        return [f"{root}: {error.strerror or error}"]
    pending = [""]
    while pending:
        folder = pending.pop()
        try:
            entries = sorted(os.scandir(root / folder), key=lambda entry: entry.name)
        except OSError as error:
            found.append(f"{folder or '.'} cannot be read: {error.strerror or error}")
            continue
        for entry in entries:
            rel = f"{folder}/{entry.name}" if folder else entry.name
            if len(seen) >= MAX_ENTRIES or total > MAX_TREE:
                return found + [f"it holds more than release {tag} ({MAX_ENTRIES} entries or {MAX_TREE} bytes)"]
            seen.add(rel)
            try:
                kind = entry.stat(follow_symlinks=False).st_mode
            except OSError as error:
                found.append(f"{rel} cannot be read: {error.strerror or error}")
                continue
            if stat.S_ISLNK(kind):
                found.append(f"{rel} is a link")
            elif rel in allowed and rel not in files and stat.S_ISREG(kind):
                continue
            elif stat.S_ISDIR(kind):
                if rel in folders:
                    pending.append(rel)
                else:
                    found.append(f"{rel}/ was added")
            elif rel not in files:
                found.append(f"{rel} was added")
            else:
                try:
                    data = _read(entry.path)
                except OSError as error:
                    found.append(f"{rel} is not a readable regular file: {error.strerror or error}")
                    continue
                total += len(data)
                if hashlib.sha256(data).hexdigest() != files[rel]:
                    found.append(f"{rel} differs from release {tag}")
    return found + [f"{rel} is missing" for rel in sorted(set(files) - seen)]


def summary(found):
    shown = "; ".join(found[:SHOWN])
    return shown + (f"; and {len(found) - SHOWN} more" if len(found) > SHOWN else "")


def _release_rules(tree, package, tag):
    """agent-playbook's own rules, which its checker applies and the loader does not, so an owner's own package is
    still read as before: team.json and every model set file name `schema` as the JSON integer 1 (not true, not 1.0),
    team.json names the package (a non-empty string), and every model set names a model for every role team.json
    declares. The files are read again as data, the way the download reads them (_read)."""
    def invalid(message):
        return FetchError(f"release {tag} is not a valid playbook: {message}")

    for rel in ["team.json", *package.model_set_paths.values()]:
        try:
            data = json.loads(_read(tree / rel))
        except (OSError, ValueError, RecursionError) as error:
            raise invalid(f"{rel} cannot be read: {error}") from None
        if not isinstance(data, dict):
            raise invalid(f"{rel}: expected a JSON object")
        schema = data.get("schema")
        if type(schema) is not int or schema != 1:
            raise invalid(f"{rel}: schema must be the integer 1, got {schema!r}")
        if rel == "team.json":
            name = data.get("name")
            if not isinstance(name, str) or not name.strip():
                raise invalid(f"{rel}: name must be a non-empty string, got {name!r}")
            declared = list(data.get("roles") or ())
        else:
            assigned = data.get("roles") if isinstance(data.get("roles"), dict) else {}
            for role in declared:
                if role not in assigned:
                    raise invalid(f"{rel}: role {role!r} has no model")


def _validate(tree, files, release):
    """Every check a release must pass, run on its temporary copy before it gets its folder: it loads as a package
    that names the release's version, and the folder check the attached read runs again (differences) finds nothing.
    A release refused here therefore never leaves a folder of its version behind."""
    try:
        package = playbook.load(str(tree))
    except playbook.PlaybookError as error:
        raise FetchError(f"release {release.tag} is not a valid playbook: {error}") from None
    _release_rules(tree, package, release.tag)
    if package.version != release.version:
        raise FetchError(f"release {release.tag} holds a team.json of version {package.version or 'none'}, "
                         f"not {release.version}")
    found = differences(tree, files, release.tag)
    if not found and any(files.get(rel) != digest for rel, digest in package.files.items()):
        found = ["it changed while it was read"]
    if found:
        raise FetchError(f"release {release.tag} cannot be kept: {summary(found)}")


def _save(target, release, fill, allowed=()):
    """Write a release into a temporary folder next to `target` (fill(work, tree) writes it under `tree` and returns
    the SHA-256 of each file by its relative path), validate it in full, then give it its folder by a rename.
    A folder already at `target` is used only if it holds exactly those files; otherwise Mismatch names the
    differences and the folder is never changed or replaced: it may be the owner's; `allowed` names files it may
    also hold (differences). Returns the files. Raises FetchError naming the reason; nothing is left behind by a
    failure."""
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        work = Path(tempfile.mkdtemp(prefix=".download-", dir=target.parent))
    except OSError as error:
        raise FetchError(f"{target.parent}: cannot be written: {error.strerror or error}") from None
    try:
        tree = work / "tree"
        tree.mkdir()
        files = fill(work, tree)
        _validate(tree, files, release)
        if target.exists() or target.is_symlink():
            if found := differences(target, files, release.tag, allowed):
                raise Mismatch(f"{target} does not hold release {release.tag}: {summary(found)}")
        else:
            try:
                os.rename(tree, target)
            except OSError as error:
                raise FetchError(f"{target}: cannot be created: {error.strerror or error}") from None
    except OSError as error:
        raise FetchError(f"{work}: {error.strerror or error}") from None
    finally:
        shutil.rmtree(work, ignore_errors=True)
    return files


def _fetch(teams, target=None, allowed=(), release=None):
    """Download the latest release, or `release` when given, and return (folder, release, files). The folder is
    `target`, by default destination(teams, release); see _save."""
    release = release or latest_release()
    target = Path(target) if target else destination(teams, release)

    def download(work, tree):
        (work / "repo").mkdir()
        _git(work, "init", "--quiet")
        _git(work, "fetch", "--quiet", "--depth", "1", "--no-tags", REPOSITORY, "refs/tags/" + release.tag)
        tree_id = _git(work, "rev-parse", "--verify", "FETCH_HEAD^{tree}").decode().strip()
        return _write_tree(work, tree, tree_id, release.tag)
    return target, release, _save(target, release, download, allowed)


def fetch(teams, target=None):
    """The folder holding the latest release, downloaded first (see _fetch)."""
    return _fetch(teams, target)[0]


def _applied(target, release, files, allowed=()):
    """The release in `target` as a loaded package, checked against `files` in the very read that is applied.
    Raises Mismatch if the folder differs from them, also when it changes after _save compared it."""
    try:
        package = playbook.load(str(target))
    except playbook.PlaybookError as error:
        raise Mismatch(f"{target} does not hold release {release.tag}: {error}") from None
    found = differences(target, files, release.tag, allowed)
    if not found and any(files.get(rel) != digest for rel, digest in package.files.items()):
        found = ["it changed while it was read"]
    if found:
        raise Mismatch(f"{target} does not hold release {release.tag}: {summary(found)}")
    return package


def load(teams, target=None, allowed=()):
    """The latest release as a loaded package: downloaded, and checked against the download in the very read that
    is applied (_applied)."""
    target, release, files = _fetch(teams, target, allowed)
    return _applied(target, release, files, allowed)


def load_release(teams, version):
    """The official repository's release of `version` (MAJOR.MINOR.PATCH), fetched by its tag vVERSION, not by asking
    which release is the latest, into destination(teams, release) and loaded as load does. A release attached by an
    earlier T3 Boat is restored this way (boat_profile.recover_bundled)."""
    match = TAG.fullmatch("v" + (version or ""))
    if not match:
        raise FetchError(f"{version!r} is not a release version (MAJOR.MINOR.PATCH)")
    target, release, files = _fetch(teams, release=Release(match[0], match[1]))
    return _applied(target, release, files)


def _copy_tree(source, tree, tag):
    """Copy the files under `source` to `tree`: regular files only, nothing executable, within the download's
    limits. Returns the SHA-256 of each file by its relative path."""
    files, total, count, pending = {}, 0, 0, [""]
    try:
        while pending:
            folder = pending.pop()
            for entry in sorted(os.scandir(source / folder), key=lambda entry: entry.name):
                rel = f"{folder}/{entry.name}" if folder else entry.name
                count += 1
                if count > MAX_ENTRIES:
                    raise FetchError(f"release {tag} holds more than {MAX_ENTRIES} files and folders")
                kind = entry.stat(follow_symlinks=False).st_mode
                if stat.S_ISDIR(kind):
                    (tree / rel).mkdir()
                    pending.append(rel)
                elif stat.S_ISREG(kind):
                    data = _read(entry.path)
                    total += len(data)
                    if total > MAX_TREE:
                        raise FetchError(f"release {tag} holds more than {MAX_TREE} bytes")
                    with open(tree / rel, "xb") as handle:
                        handle.write(data)
                    files[rel] = hashlib.sha256(data).hexdigest()
                else:
                    raise FetchError(f"{rel} in release {tag} is not a regular file")
    except OSError as error:
        raise FetchError(f"{source}: {error.strerror or error}") from None
    return files


def keep_bundled(teams, source):
    """Copy the release an image built with BUNDLE_PLAYBOOK=1 holds at `source` into its own folder under `teams`,
    named after its version as a download is, and return it loaded from there. The selection then names a folder on
    the volume, so the release stays selected when the image is replaced by one that bundles a newer release. The
    copy passes the same checks as a download, the same folder rule applies (_save), and nothing runs the network."""
    source = Path(source)
    try:
        version = playbook.load(str(source)).version
    except playbook.PlaybookError as error:
        raise FetchError(f"the bundled playbook cannot be read: {error}") from None
    match = TAG.fullmatch("v" + (version or ""))
    if not match:
        raise FetchError(f"the bundled playbook at {source} names no release version (MAJOR.MINOR.PATCH)")
    release = Release(match[0], match[1])
    target = destination(teams, release)
    return _applied(target, release, _save(target, release, lambda work, tree: _copy_tree(source, tree, release.tag)))


def bundle(path):
    """Download the latest release into `path`, for an image built with BUNDLE_PLAYBOOK=1 (scripts/fetch-playbook).
    An earlier output of the same release in `path` is reused, also one the earlier helper wrote with its
    EARLIER_HELPER_FILE; anything else there is refused and left as it is."""
    path = Path(path).absolute()
    try:
        package = load(path.parent, path, allowed=(EARLIER_HELPER_FILE,))
    except FetchError as error:
        raise SystemExit(f"agent-playbook could not be bundled: {error}") from None
    print(f"Bundled {package.label()}", file=sys.stderr)
