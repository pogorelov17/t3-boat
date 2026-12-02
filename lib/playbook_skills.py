"""Install an attached playbook's role guides as provider skills on this T3 server, and describe it to the lead.

Each role's guide is its package bundle. On this machine every guide becomes a skill for each enabled provider,
so the team lead can read what each role receives and delivers. A Boat worker started for a role receives that
role's guide in its provider's instruction file on its VM (see boat-worker).
"""
import json
import os
import re
import stat
from pathlib import Path

from playbook import read_regular, skill_name
import role_models

MARK = "<!-- t3-boat: generated from an attached playbook"


def skill_path(base, package, role):
    return Path(base) / "skills" / skill_name(package.name, role) / "SKILL.md"


def description(package, role, lead_role):
    count = package.roles[role]["instances"]
    use = ("Load before your first response as the T3 Boat team lead, including ordinary discussion, and follow it "
           "for the whole conversation." if role == lead_role else
           f"Read it to brief a Boat worker for the {role} role (`boat-worker start {role}`).")
    return (f"{package.name} {role} role guide ({count} instance{'s' if count != 1 else ''} declared). "
            f"{use} {package.summary(role)}").strip()


def skill_text(package, role, lead_role):
    return (f"---\nname: {skill_name(package.name, role)}\ndescription: {json.dumps(description(package, role, lead_role))}\n---\n\n"
            f"{MARK} {package.label()}. t3-boat replaces this file; delete this line to keep your edits. -->\n\n"
            + package.bundle(role))


def generated(path):
    """Whether a file was written by t3-boat; anything else, including a directory, belongs to the owner."""
    try:
        name = path.parent.name
        if not re.fullmatch(r"playbook-[a-z0-9-]+-[0-9a-f]{8}", name) or path.parent.is_symlink() or path.is_symlink():
            return False
        text = read_regular(path).decode("utf-8", errors="replace")
        return re.match(r"---\nname: " + re.escape(name) + r"\ndescription: [^\n]*\n---\n\n"
                        + re.escape(MARK) + r" [^\n]+\. t3-boat replaces this file; delete this line to keep your edits\. -->\n",
                        text) is not None
    except OSError:
        return False


def obstacle(base, path):
    """The path that keeps a guide from being written or read: a non-directory where a folder goes, or
    something other than a readable file at the guide's own path. None when nothing is in the way."""
    if path.parent.is_symlink() or path.is_symlink():
        return path.parent if path.parent.is_symlink() else path
    for folder in (Path(base) / "skills", path.parent):
        if (folder.exists() or folder.is_symlink()) and not folder.is_dir():
            return folder
    if path.exists() and (not path.is_file() or not os.access(path, os.R_OK)):
        return path
    return None


def entry(path):
    """The directory entry a path names, as (device, inode of its folder, name): one key for a file seen through
    aliased folders, whether a link (`~/.claude/skills` linked to `~/.codex/skills`) or two bind mounts of one host
    folder, which `realpath` tells apart. It keys the entry, not the file it holds: two hard links in different
    folders, or a link and its target, are separate entries, and removing one never touches the other. A path whose
    folders do not exist yet is keyed by its nearest existing folder and the names below it, so two paths that
    will be created in one folder are one entry before either exists."""
    path = Path(os.path.abspath(path))
    names = [path.name]
    for folder in path.parents:
        try:
            found = os.stat(folder)
        except OSError:
            found = None
        if found is not None and stat.S_ISDIR(found.st_mode):
            return found.st_dev, found.st_ino, tuple(names)
        names.insert(0, folder.name)
    return None, None, (str(path),)


def plan(bases, enabled, package, lead_role=None):
    """Return (files to write, generated files to remove, kept custom files, blocked guides).

    `bases` maps each provider instance to its configuration directory; `enabled` lists the active ones. Without
    a package nothing is wanted, so every guide t3-boat generated earlier is removed. Kept files are regular files
    the owner made at a guide path. Blocked guides are (guide path, obstacle) pairs where something else occupies
    the path; they are neither written nor named to the team lead. Wanted and stale guides are compared by the file
    directory entry they name (see entry): a guide an enabled provider wants is never removed through a disabled
    provider's aliased folder.
    """
    writes, removals, kept, blocked = {}, [], [], []
    wanted = set()
    for provider, base in bases.items():
        if package is None or provider not in enabled:
            continue
        for role in package.roles:
            path = skill_path(base, package, role)
            wanted.add(entry(path))
            if (found := obstacle(base, path)) is not None:
                blocked.append((path, found))
            elif path.is_file() and not generated(path):
                kept.append(path)
            else:
                writes[path] = skill_text(package, role, lead_role)
    for base in bases.values():
        for path in sorted((Path(base) / "skills").glob("playbook-*/SKILL.md")):
            if (key := entry(path)) not in wanted and generated(path):
                wanted.add(key)  # Listed once, also when a second provider's folder reaches the same entry.
                removals.append(path)
    return writes, removals, kept, blocked


def remove(paths):
    for path in paths:
        path.unlink(missing_ok=True)
        try:
            path.parent.rmdir()  # Only when nothing else was put in the skill folder.
        except OSError:
            pass


def lead_note(base, package, lead_role, installed):
    """The sentence sending the team lead to the guide of the role setup chose for it, or an empty string.

    `installed` holds the guide files this run writes or keeps for the owner; a blocked path is never in it.
    """
    if package is None or lead_role is None:
        return ""
    path = skill_path(base, package, lead_role)
    if path not in installed:
        return ""
    return (f" The owner attached the playbook {package.name}: load and follow its {lead_role} guide at {path} "
            "before your first response, including ordinary discussion and questions, and for the whole conversation.")


def _cell(value):
    return str(value).replace("|", "\\|").replace("\n", " ")


def section(base, package, model_set, lead_role, installed, overrides=None):
    """The skill section that describes the attached package to the lead: data only, quoted from the package."""
    lines = [
        "## Attached playbook", "",
        f"The owner attached the playbook {package.label()}. Its guides decide the workflow: which roles take part, "
        "what each one receives and delivers, how many instances run, in what order and on which models. This skill "
        "only says how to run them on Boat. Where the playbook and this skill differ, follow the playbook, except for "
        "the machine boundary, the control plane, the parent updates and the cleanup above, which hold in every "
        "mode.", "",
        (f"You, the T3 team lead, follow the `{lead_role}` guide." if lead_role else
         "Setup assigned you none of these roles: you are the team lead and brief each role's worker yourself."), "",
        "Start a worker for a role with `boat-worker start ROLE` (add `--instance N` when the role's assignment has "
        "several entries): its VM receives that role's guide in its provider's instruction file before the worker "
        "does anything, and the printed `Delegation target` carries the provider, model and effort the assignment "
        "gives that instance. `boat-worker start` without a role starts a worker that has only your brief. The "
        "table lists the roles and instance counts that the package's `team.json` declares.",
        "", "| Role | Instances | Guide on this server |", "| --- | --- | --- |",
    ]
    for role, spec in package.roles.items():
        path = skill_path(base, package, role)
        lines.append(f"| {role} | {spec['instances']} | {path if path in installed else 'not installed'} |")
    overrides = overrides or {}
    assignments = role_models.effective(package, model_set, overrides)
    if model_set is None and not overrides:
        lines += ["", "No model set of the package is selected for this profile, so the package assigns no models "
                      "here. Choose each worker's model yourself and name it in the parent update."]
    else:
        data = package.model_set(model_set) if model_set else {"path": None}
        title = f"### Model assignment: `{model_set}`" if model_set else "### Model assignment overrides"
        origin = f"Selected in setup from {data['path']}. " if model_set else ""
        lines += ["", title, "",
                  origin + "Persistent owner overrides take precedence. `boat-worker start ROLE` resolves a family "
                  "to the newest exact model that T3 discovers on the worker's VM and prints it in the delegation "
                  "target; if none fits, it deletes the VM again and you tell the owner.", "",
                  "| Role | Instance | T3 provider | Model or family | Effort | Source |",
                  "| --- | --- | --- | --- | --- | --- |"]
        for role, assignment in assignments.items():
            entries = assignment["entries"]
            if not entries:
                lines.append(f"| {_cell(role)} | - | - | team lead chooses | - | {assignment['source']} |")
            for number, entry in enumerate(entries, start=1):
                kind = "model" if "model" in entry else "family"
                shown = "model:" + _cell(entry[kind]) if kind == "model" else _cell(entry[kind])
                lines.append(f"| {_cell(role)} | {number} | {entry['provider']} | "
                             f"{shown} | {_cell(entry['effort'])} | "
                             f"{assignment['source']} |")
    lines += ["", "An explicit owner request may choose another listed model for one delegation without saving it. "
              + approval_rule(role_models.lead_name(lead_role, package.roles))]
    return "\n".join(lines) + "\n"


def approval_rule(lead):
    """The one rule for every persistent model change, the team lead's (addressed as ROLE `lead`) included.

    `lead` is the team lead's name (role_models.lead_name); None when a worker role of the playbook is named `lead`
    while the team lead follows no role, and `lead` then names that worker role."""
    named = f"including the team lead (`{lead}`)" if lead else "including the team lead"
    rule = ("Every role, " + named + ", follows one rule for a persistent model change: "
            "first show the current assignment and the exact proposed diff (`t3-boat roles`), and only on the "
            "owner's explicit approval run `t3-boat roles set ROLE --provider PROVIDER (--family FAMILY | --model "
            "MODEL) --effort EFFORT`, or `t3-boat roles reset ROLE` (`--all` for every override). Never persist a "
            "model change on your own initiative. A change of the team lead applies to new T3 chats; this chat and "
            "running workers keep their model.")
    if lead is None:
        rule += (" Here `lead` names the playbook's worker role lead, so ROLE `lead` changes that worker role only. "
                 "You follow no role, so you have no ROLE name and new T3 chats use the setup lead model; when the "
                 "owner wants to change it, tell them that rerunning setup gives you the role lead.")
    return rule


# Every worker reports the same way, with or without a playbook role, and whatever its guide says.
REPORTING = ("Your result for the lead states only what you observed: what you did, the commands you ran with pass "
             "or fail, the identifiers of anything you produced or published, open questions and what is "
             "unverified. Keep credentials, tokens and account details out of it.")

# Every worker VM is deleted after its task, so cleanup is optional, even where a role guide asks for it. Codex
# asks the owner before `rm` with -f, --force or a combined flag containing f (also inside `bash -c`), even with full
# access; plain `rm`, `rm -r` and `find PATH -delete` run without asking. The rule concerns commands the worker writes.
CLEANUP = ("The VM is deleted after the task, so cleanup is optional, even where your role guide or brief asks for "
           "it. To delete, use `rm -r` or `find PATH -delete`; never `rm -f`, `-rf` or `--force`, which makes Codex "
           "pause for the owner's approval.")


def worker_guide(package, role):
    """The instruction text a worker VM receives for one of the package's roles."""
    return (f"You are a worker on a disposable Boat VM. The T3 team lead started you for the `{role}` role of the "
            f"playbook {package.label(where=False)}. Your role guide follows; follow it and the lead's brief for "
            "this whole task. The brief and the guide decide what you deliver and how. Do all project work here, "
            f"on this VM. {CLEANUP} {REPORTING}\n\n{package.bundle(role)}")
