"""The pinned release of the suggested playbook, and an offline check of a folder against it.

The pin is the commit ID, the ID of that commit's file tree, and a table of every file in that tree: its git
mode, git blob ID and SHA-256. Git IDs name their content, so the table is bound to the commit: the tree ID
computed from the table must equal TREE, and a download checks that the fetched commit's tree is TREE. A folder
holds the pinned release only when it contains exactly the table's files, each a regular file (no link anywhere)
whose bytes have both the listed blob ID and the listed SHA-256, plus the `.commit` file naming the commit. A
`.commit` file alone proves nothing: anyone can write one.
"""
import hashlib
import os
import stat
from pathlib import Path
from typing import NamedTuple

URL = "https://github.com/pogorelov17/agent-playbook"
COMMIT = "4fec124cb74fe4be2791db9aa04380033dc78ce4"  # The same commit scripts/fetch-playbook pins.
TREE = "c5e136aa7b9c01a300f1ef8dc9ca3725fc630807"
FILES = {  # Path: (git mode, git blob ID, SHA-256) of every file in TREE.
    ".github/workflows/check.yml": ("100644", "d12fe9d26811d09e8960d49d490fb898991773bb", "a07e14fbcac2cb6207ea6de0ce048fc570d5cd225419155017c97e52b9968e85"),
    ".gitignore": ("100644", "7a60b85e148f80966a550e5ab6a762a907c69ca6", "862263fa1f46c20f0d1e4dac5ffcc75abd55c08211b2c3864c5f8764b9d87793"),
    "LICENSE": ("100644", "907d38ee66f8c8502863f09989be23e58cbff98e", "e8fda3b053dd61e39eec5c5d6bb58b8e2b13aca4ca103ebb9450a4e74a765336"),
    "README.md": ("100644", "86ff3565692d04a440ba28f899e7b69e1ac3e2b3", "5dc2ae92a59c9937fddbf0ba1cb384da218d8ad333876c41f0ac7eb291f8f84c"),
    "docs/bundles.md": ("100644", "a31067b78d443687a10ffca8d47702bb7c5a7ac3", "f614ee2888e1b78741ad7c7d7f725517444f40c4472182695bff3774066d06da"),
    "docs/contributing.md": ("100644", "695d6cf001f0044188c9d6fdbc7e67e3efc786cc", "2e3624dc09c63190a583ae92dc8c256e63d9a7ae5bf1963c251d2bfa3fd78bf0"),
    "docs/role-contract.md": ("100644", "c0827fc7d0f944a402d506cc930c01e598cf2094", "3ee458bf0669387c19c8949e31c2b99457b8b5470f87d938d07d75c8d8c3f4d5"),
    "models/claude-only.json": ("100644", "730c2018b4e85bcdb36f2c6470bb392f9730be8b", "a738f744426b2515808a8726f4c27034ef4ca0d563705dcaf725ec111dcac674"),
    "models/codex+claude.json": ("100644", "3ca1b22f3228cdf4839bb3e2223fb1cc04b1d96c", "c67041e15c5c7e2a6f45d740e8d1fd8196e9c518104ce166df9de18b2e6b32ff"),
    "models/codex-only.json": ("100644", "e4acb055b6ce944c1baa68001ceeabfe827983dd", "b62319693ab67b3cfc20b5cb1276ad25ce78c959403fe3aabeca77536b9a521c"),
    "roles/arbiter/ROLE.md": ("100644", "0e6cff981b45d7ce1e606f48b16a6cb1b97616c2", "b3dad6022c5e9ff7717b146977cd425c69e0a42dd1fff7394da746f1d56bf9ef"),
    "roles/executor/ROLE.md": ("100644", "094dfb2ae29162a1587e6ff62be1d192f0a0eb8e", "4d56e7d2399c6c87991f47d6782494a2779cdb2a4359f86d41f54359d6327f0b"),
    "roles/executor/skills/following-plan.md": ("100644", "a46e8541c44d95b6cfcdce728eafad01f3f83f81", "39f1e405d67edfcb6960e4f05aab0638c10cafda349b1c8fded9e106bf0b04b5"),
    "roles/executor/skills/handling-review.md": ("100644", "d991f92ba850c13f967394f57819593e6a83530b", "cf90487fcbfead3bcea4a633543eb8021f5445b626fa5fe1cae35b554e36ccb3"),
    "roles/executor/skills/tests-first.md": ("100644", "0dcc102d277f86f0b1480b259f44e5e9e16f43d5", "feb9e377a8e4473b30bb0185bfe59359fdeb16f8cbf0bf8c42262a36ab528a5c"),
    "roles/lead/ROLE.md": ("100644", "d4c527e4dda00587c8c2ca7538d4f6e016fa8087", "ea20e8d614e3420a60bf5878617bd5489ec6f70a135d1a2768f9a4348ecd88c4"),
    "roles/lead/skills/briefing.md": ("100644", "f73836b181b3f93077a450aa389763ceaeb149e1", "be15625dbaad91f8bc555d901f49335b1c3449433e13470eea278e57e7110c47"),
    "roles/lead/skills/clarifying.md": ("100644", "5c36f97eced788aea77f2beeb06276d51b12825f", "2ef6f7f486e6f2caa61e125d284bcfb39458b6e8f1f0d4a368f318a2cc702307"),
    "roles/lead/skills/writing-plan.md": ("100644", "9026088cf56478f8ace91ac7186fc074a5228246", "4bc6849b2a1bf90d3583646c941c1e859abd52eba643e675f3f794102905dc22"),
    "roles/lead/skills/writing-spec.md": ("100644", "9b96cd97f389912e75d323553f3480b98b29723d", "91bf91ad8de738259832674c77ef664205489fcef8a5180593cbacbad1fb023c"),
    "roles/researcher/ROLE.md": ("100644", "91b9213f7d064fc659056829d3c9a77201fa407d", "14d1f9cdb0ac6f4e0f472ec7b2661ddd53550abe1b3fed5320f11a77c6be8c3d"),
    "roles/researcher/skills/researching.md": ("100644", "0d7331730015ffbf574486805512904956a2885c", "6329a0edb9958aa5840449ae9d2b024aad81f813f678942b956951249a862d90"),
    "roles/reviewer/ROLE.md": ("100644", "7f7dc3649d393f19310a5e29644db8d49df5b082", "8bf1a76529ef49886732b3203b47c1dfb97abb7b85941e410bc0f4260c4681f1"),
    "roles/reviewer/skills/reviewing.md": ("100644", "782b3cd32502e0570fc3473d2a83af30804c3b13", "f7804c5e786292242395dad9c156252e815a838f224092b1ad96a478b78dc21b"),
    "roles/scout/ROLE.md": ("100644", "c3f9cf12c5aae4461add218152328e90de40a979", "672b4642a7a7196269b4c309d8f16544aaa9f92a990f0b5f18b156a0c28e8cca"),
    "roles/scout/skills/exploring.md": ("100644", "33ac15e5be0ffa36d44f8e6f1e9bc3cafdfa1d80", "78623046a2a0e26781d31ac384303ab59fd0e3ab89143dcbb7bcf0cafebad0e4"),
    "scripts/check.py": ("100644", "1ba85cae4765cebcc19fc76dc4f547e05a583163", "9887b9431cd5070f0bfeba574b9604b6f62d3e23ed04d16ab3b798445de22c34"),
    "shared/debugging.md": ("100644", "d53d43c902900c9cd0e42fb3e797db7109b0e945", "b731380d393ddbf745eec9efb7aabef31bfefb2b4dc5ae18b8b3f89cea1b1742"),
    "shared/reporting.md": ("100644", "00169738783a5d331e7719371a14163bf68e99df", "93f29c563960d6609d0627f310d386b49684b7823ef3f7ee54b502e2a81ebc17"),
    "shared/severity.md": ("100644", "6ffc1879b2d46c54c51cfbe823f251b9716f1806", "ac6f599db06fe19c25cb8d546ae027159d93bcfe91f780a94c9f6d729aafe03d"),
    "shared/verification.md": ("100644", "aff50dd991e1ba263a7f7e32445b11f8eef4d8fb", "27055b1b8406361d029dfbeae1362e29824e6f65c1631f74c7c5f8fb20abbcac"),
    "team.json": ("100644", "a2962aaae8949a0c69de44a359e9f179e5158fb6", "ce0cdc4c27726049953ff11551d938ad5daceea31736be190382abdd219dcb75"),
    "tests/test_check.py": ("100644", "bcee7d21445af51255404b299eb1a392802759fc", "952c9d78ad72ff3c4d942ca51bf10613334f9d4ba59e21013c9c6a39735a7e21"),
}
MAX_BYTES = 64 << 20  # Of a folder checked against a pin; reading stops there.
MAX_ENTRIES = 10000
SHOWN = 5  # Differences named in one message.


class Pin(NamedTuple):
    commit: str
    tree: str
    files: dict


PIN = Pin(COMMIT, TREE, FILES)


def blob_id(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def tree_id(files):
    """The git tree ID of a table of files, computed as git does."""
    def build(entries):
        rows, folders = [], {}
        for parts, (mode, blob) in entries.items():
            if len(parts) == 1:
                rows.append((parts[0].encode(), mode.encode(), bytes.fromhex(blob)))
            else:
                folders.setdefault(parts[0], {})[parts[1:]] = (mode, blob)
        rows += [(name.encode(), b"40000", bytes.fromhex(build(sub))) for name, sub in folders.items()]
        # Git sorts a folder's entries by name, comparing a folder's name as if it ended with "/".
        rows.sort(key=lambda row: row[0] + (b"/" if row[1] == b"40000" else b""))
        body = b"".join(mode + b" " + name + b"\0" + raw for name, mode, raw in rows)
        return hashlib.sha1(b"tree %d\0" % len(body) + body).hexdigest()
    return build({tuple(path.split("/")): (mode, blob) for path, (mode, blob, _) in files.items()})


def _read(path):
    """A regular file's bytes, refusing a link or anything else at the path without blocking."""
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW | os.O_NOCTTY | os.O_CLOEXEC)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise OSError(f"{path} is not a regular file")
        return handle.read(MAX_BYTES + 1)


def check(root, pin=None):
    """Compare the folder `root` with a pin. Returns (differences, digests): each difference is a sentence naming
    a path relative to `root`, and digests maps each file that matches to its SHA-256. No difference means the
    folder holds exactly the pinned release."""
    pin = pin or PIN
    if tree_id(pin.files) != pin.tree:
        return [f"the file table of commit {pin.commit[:12]} does not hash to its tree {pin.tree[:12]}"], {}
    root = Path(root)
    differences, digests, seen, total = [], {}, set(), 0
    folders = {"/".join(path.split("/")[:end]) for path in pin.files for end in range(1, path.count("/") + 1)}
    try:
        if root.is_symlink() or not root.is_dir():
            return [f"{root} is not a folder"], {}
    except OSError as error:
        return [f"{root}: {error.strerror or error}"], {}
    pending = [""]
    while pending:
        folder = pending.pop()
        try:
            entries = sorted(os.scandir(root / folder), key=lambda entry: entry.name)
        except OSError as error:
            differences.append(f"{folder or '.'} cannot be read: {error.strerror or error}")
            continue
        for entry in entries:
            rel = f"{folder}/{entry.name}" if folder else entry.name
            if len(seen) >= MAX_ENTRIES or total > MAX_BYTES:
                return differences + [f"it holds more than the pinned release ({MAX_ENTRIES} entries or "
                                      f"{MAX_BYTES} bytes)"], digests
            seen.add(rel)
            try:
                kind = entry.stat(follow_symlinks=False).st_mode
            except OSError as error:
                differences.append(f"{rel} cannot be read: {error.strerror or error}")
                continue
            if stat.S_ISLNK(kind):
                differences.append(f"{rel} is a link")
            elif stat.S_ISDIR(kind):
                if rel in folders:
                    pending.append(rel)
                else:
                    differences.append(f"{rel}/ was added")
            elif rel == ".commit":
                try:
                    if _read(entry.path) != (pin.commit + "\n").encode():
                        differences.append(f".commit does not name commit {pin.commit[:12]}")
                except OSError as error:
                    differences.append(f".commit cannot be read: {error.strerror or error}")
            elif rel not in pin.files:
                differences.append(f"{rel} was added")
            else:
                try:
                    data = _read(entry.path)
                except OSError as error:
                    differences.append(f"{rel} is not a readable regular file: {error.strerror or error}")
                    continue
                total += len(data)
                digest = hashlib.sha256(data).hexdigest()
                _, blob, expected = pin.files[rel]
                if blob_id(data) != blob or digest != expected:
                    differences.append(f"{rel} differs from the pinned commit")
                else:
                    digests[rel] = digest
    differences += [f"{rel} is missing" for rel in sorted(set(pin.files) - seen)]
    if ".commit" not in seen:
        differences.append(".commit is missing")
    return differences, digests


def summary(differences):
    shown = "; ".join(differences[:SHOWN])
    return shown + (f"; and {len(differences) - SHOWN} more" if len(differences) > SHOWN else "")
