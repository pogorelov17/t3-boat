#!/usr/bin/env python3
"""Apply one Docker installation's saved choices before starting T3.

A profile file, `profiles/PROFILE.json`, holds everything setup chose for that provider profile:

    {"lead": {"provider": ..., "model": ..., "effort": ...},
     "playbook": null | {"path": "/absolute/package/dir", "model_set": null | "NAME", "lead_role": null | "ROLE",
                          "role_overrides": {"ROLE": {"provider": ..., "family" | "model": ..., "effort": ...}}},
     "vm_lifetime": {"renew_before_expiry": ..., "extend_by": ..., "max_lifetime": ...}}  (optional, each key too)

`lead` is the setup baseline of the team lead's model. `playbook` is the optional external package attached in
setup: its directory, the model set chosen for this profile, and the package role whose guide the T3 team lead
follows, plus optional owner-approved model overrides (`t3-boat roles set`) for future role workers and for the team
lead, which is addressed by its role, or `lead` without one (lib/role_models.py). The effective lead, the lead's
override or else the baseline, is the model of new T3 chats and the model every Boat worker opens with; a model
family is resolved here, against the live T3 catalog, when the profile is prepared. `vm_lifetime` optionally
overrides how long native worker VMs are renewed (lib/vm_lifetime.py); its values are checked when a worker starts.
Setup writes the file in one atomic step, and every generated file (T3 settings, instructions, skills) is derived
from it, so a container start can always regenerate them.

The package is read once per run, in full, and everything is generated from that one read. The last file written,
`profiles/PROFILE.applied.json`, records the saved choice it was generated from and each role's worker guide, so
`boat-worker` starts workers from exactly what the team lead's skills describe, even after the owner edits the
package directory, and the exact effective lead model it resolved. A container start prepares the profile before T3
serves its catalog: it then keeps the lead model the last applied run resolved for the same override, and resolves a
family override once more after T3 serves its catalog (resolve_after_start). A profile that cannot be applied,
because setup has not run, the package cannot be read or the lead's family override cannot be resolved, leaves T3
starting with a short note in place of the instructions, and no Boat skill, guides or applied record.

`.boat-checks/PROFILE/lead.json`, the VM check ledger, holds the effective lead the last complete run applied and a
generation that grows by one whenever that lead changes; a VM check is recorded for one lead and generation
(lead_check), so any later change of the lead, even back to the checked model, asks for a new check.

`.boat-checks/run` names the last run that applied a saved choice or a model list, or found in a model list that the
lead in use is current. T3's model list is read without the state lock, so a newer change can be applied before the
list arrives. The reader therefore notes the last run, the selected profile and the saved profile before it asks
(last_run), and the list is used only if they are all still the same; otherwise T3 is asked again (StaleCatalog).
Model versions are never compared, so a model that T3 withdrew is replaced, also by an older one.
"""
import fcntl
import json
import os
import re
import stat
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from tempfile import NamedTemporaryFile

import playbook
import playbook_fetch
import playbook_skills
import role_models
import vm_lifetime

ROOT = Path(__file__).resolve().parents[1]
# The provider subscriptions of each profile, as T3 provider instances. These are T3 Boat's own choices; an
# attached package's model sets do not define them.
PROVIDERS = {"codex-only": ("codex",), "claude-only": ("claudeAgent",), "codex+claude": ("codex", "claudeAgent")}
PARENT = "lead"
OPTION = {"codex": "reasoningEffort", "claudeAgent": "effort"}
MISSING = object()  # A saved profile that does not exist, as opposed to one holding JSON null.
BEGIN = "<!-- BEGIN t3-boat -->"
END = "<!-- END t3-boat -->"
# The first line after the front matter of the generated Boat skill. Only a regular file that starts with the Boat
# skill's front matter followed by this line is generated (see generated_skill); t3-boat never replaces or removes
# anything else at the skill's path.
SKILL_MARK = "<!-- t3-boat: generated from the T3 Boat profile. t3-boat replaces and removes this file. -->"
SKILL_HEADER = re.compile(r"---\nname: t3-boat\ndescription: [^\n]*\n---\n\n" + re.escape(SKILL_MARK) + r"\n")
VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:_/-]*")


class ProfileError(ValueError):
    """A problem with a file the user can repair; reported as one line."""


class StaleCatalog(ProfileError):
    """After T3 was asked for the model list, another change was applied or another profile was selected. Nothing was
    written; ask T3 again."""

    def __init__(self):
        super().__init__("another change was applied while T3's model list was read, so nothing was changed; run the "
                         "command again")


def write(target, content):
    """Replace `target` with `content` in one step; a generated file that cannot be read is simply replaced."""
    data = content.encode()
    try:
        if playbook.read_regular(target) == data:
            return
    except OSError:
        pass
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=target.parent, delete=False) as temporary:
            temporary.write(data)
        try:
            os.replace(temporary.name, target)
        finally:
            Path(temporary.name).unlink(missing_ok=True)
    except OSError as error:
        raise ProfileError(f"{target}: cannot be written: {error.strerror or error}") from None


def read_owned(path, default=""):
    """The text of a file the owner may also edit, or `default` when there is none; errors name the file."""
    try:
        return playbook.read_regular(path).decode("utf-8")
    except FileNotFoundError:
        return default
    except (OSError, UnicodeDecodeError) as error:
        raise ProfileError(f"{path}: cannot be read: {getattr(error, 'strerror', None) or error}") from None


def check_profile_name(name):
    if name not in PROVIDERS:
        raise ProfileError("profile must be one of: " + ", ".join(PROVIDERS))


def profile_path(name, home=None):
    return Path(home or Path.home()) / "profiles" / (name + ".json")


def selection_path(home=None):
    return Path(home or Path.home()) / "profiles/selection.json"


def read_selection(missing=MISSING, home=None):
    """The provider profile explicitly selected in setup, or `missing` before that choice."""
    target = selection_path(home)
    selection = saved(target, missing=MISSING)
    if selection is MISSING:
        return missing
    if not isinstance(selection, dict) or set(selection) != {"profile"}:
        raise ProfileError(f"{target}: expected an object with only the profile key")
    try:
        check_profile_name(selection["profile"])
    except ProfileError as error:
        raise ProfileError(f"{target}: {error}") from None
    return selection["profile"]


def select_profile(name, home=None):
    """Persist the owner's explicit setup choice atomically."""
    check_profile_name(name)
    home = Path(home or Path.home())
    with state_lock(home):
        write(selection_path(home), json.dumps({"profile": name}, indent=2) + "\n")


def runtime_profile(home=None):
    """The confirmed selection, or the generated active pointer used by provider child processes."""
    home = Path(home or Path.home())
    selected = read_selection(missing=None, home=home)
    if selected is not None:
        return selected
    active = home / "profiles/active"
    try:
        name = playbook.read_regular(active).decode("utf-8").strip()
    except FileNotFoundError:
        raise ProfileError("Select provider subscriptions with t3-boat setup first") from None
    except (OSError, UnicodeDecodeError) as error:
        raise ProfileError(f"{active}: cannot be read: {getattr(error, 'strerror', None) or error}") from None
    try:
        check_profile_name(name)
    except ProfileError as error:
        raise ProfileError(f"{active}: {error}") from None
    return name


def json_kind(value):
    return {type(None): "null", list: "an array", str: "a string", bool: "a boolean"}.get(type(value), "a number")


def check_row(name, row):
    if not isinstance(row, dict) or set(row) != {"provider", "model", "effort"}:
        raise ProfileError("lead must be an object with provider, model and effort")
    if row["provider"] not in PROVIDERS[name]:
        raise ProfileError(f"lead provider must be one of {', '.join(PROVIDERS[name])} for {name}")
    for key in ("model", "effort"):
        if not isinstance(row[key], str) or not VALUE.fullmatch(row[key]):
            raise ProfileError(f"invalid lead {key}")
    return row


def applied_path(name, home=None):
    return Path(home or Path.home()) / "profiles" / (name + ".applied.json")


def check_attachment(name, attachment, package=None):
    """Load the attachment of a profile that passed check_state; return (package, model set, lead role).

    Without an attachment all three are None. A package that is missing or malformed, or no longer has the chosen
    model set or role, raises playbook.PlaybookError, naming the package file. `package` is the copy of the
    attachment's directory that setup already read and showed the owner: the choice is checked against it instead
    of reading the directory again, which may by now name another release (a link the owner switched).
    """
    if attachment is None:
        return None, None, None
    if package is None:
        if (reason := held(name, attachment)) is not None:
            raise playbook.PlaybookError(reason)
        package = playbook.load(attachment["path"])
    elif str(package.root) != attachment["path"]:
        raise ValueError(f"the loaded package {package.root} is not the attached {attachment['path']}")
    lead_role = attachment["lead_role"]
    if lead_role is not None and lead_role not in package.roles:
        raise playbook.PlaybookError(f"{package.manifest_path}: no role {lead_role!r} for the team lead")
    chosen = attachment["model_set"]
    if chosen is not None:
        if chosen not in package.model_set_paths:
            raise playbook.PlaybookError(f"{package.manifest_path}: no model set {chosen!r}")
        if chosen not in package.fitting_sets(PROVIDERS[name]):
            raise playbook.PlaybookError(f"{package.manifest_path}: model set {chosen!r} uses a provider that "
                                         f"{name} does not enable")
    try:
        role_models.check_overrides(package, attachment.get("role_overrides", {}), PROVIDERS[name], lead_role)
    except ValueError as error:
        raise playbook.PlaybookError(f"{package.manifest_path}: {error}") from None
    return package, chosen, lead_role


def held_path(name, home=None):
    """The record of the last applied run of a profile whose bundled release could not be restored after the image
    was replaced (recover_bundled). It is kept until a container start restores that release or setup saves another
    choice."""
    return Path(home or Path.home()) / "profiles" / (name + ".bundled-record.json")


def held(name, attachment, home=None):
    """Why `attachment` must not be applied, or None. An earlier T3 Boat attached the bundled release at the image's
    own folder; when the image is replaced, that folder holds another release, and a container start restores the
    applied one from the volume (recover_bundled). While it could not, the attachment is held: the release the new
    image bundles is never applied in its place."""
    if attachment is None or attachment["path"] != str(playbook.BUNDLED):
        return None
    path = held_path(name, home)
    if not os.path.lexists(path):
        return None
    return (f"{playbook.BUNDLED}: the bundled playbook this profile applied before the image was replaced could not be "
            f"restored, so the release this image bundles is not used in its place; {path} keeps the record of the "
            "release it applied. Restart the container to try again, or rerun t3-boat setup to choose a playbook")


# The version in an applied record's label: `NAME (version X.Y.Z)`, or `NAME (version X.Y.Z, commit ...)` as an earlier
# T3 Boat labelled the release it had pinned.
RECORDED_VERSION = re.compile(r"[^()]* \(version ((?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*))"
                              r"(?:, [^()]*)?\)")


def _renders(name, attachment, package, recorded):
    """Whether `package` gives `attachment` what an applied record's `playbook` section holds: the same package name,
    version, roles, role instructions and model assignments, and a valid choice. A worker guide is compared by the
    role's instructions that end it, since T3 Boat's own lines before them name the label and may change."""
    try:
        check_attachment(name, dict(attachment, path=str(package.root)), package)
        assignments = role_models.effective(package, attachment["model_set"], attachment.get("role_overrides", {}))
    except playbook.PlaybookError:
        return False
    match = RECORDED_VERSION.fullmatch(recorded.get("label") or "")
    roles = recorded.get("roles")
    return (match is not None and match[1] == package.version and recorded.get("name") == package.name
            and isinstance(roles, dict) and set(roles) == set(package.roles)
            and all(isinstance(roles[role], str) and roles[role].endswith("\n\n" + package.bundle(role))
                    for role in package.roles)
            and recorded.get("assignments") == json.loads(json.dumps(assignments)))


def _restore(name, attachment, recorded, version, home):
    """The release an applied record names, in its own folder on the volume, loaded: (package, None), or (None, the
    reasons it was not found). It is the saved copy of that version when there is one; otherwise the image's release
    when it is still that one, copied offline; otherwise the official repository's tag of that version."""
    teams = home / "teams"
    saved_copy = teams / f"{playbook_fetch.NAME}-{version}"
    differ = "does not hold the instructions and model assignments the profile applied"
    if os.path.lexists(saved_copy):  # Any other source would have to be checked against this folder anyway.
        try:
            package = playbook.load(str(saved_copy))
        except playbook.PlaybookError as error:
            return None, [str(error)]
        return (package, None) if _renders(name, attachment, package, recorded) else (None, [f"{saved_copy} {differ}"])
    reasons = []
    try:
        image = playbook.load(str(playbook.BUNDLED))
    except playbook.PlaybookError:
        image = None
    if image is not None and _renders(name, attachment, image, recorded):
        try:
            package = playbook_fetch.keep_bundled(teams, playbook.BUNDLED)
        except playbook_fetch.FetchError as error:
            reasons.append(f"the image's copy could not be kept: {error}")
        else:
            if _renders(name, attachment, package, recorded):
                return package, None
            reasons.append(f"{package.root} {differ}")
    else:
        reasons.append(f"this image bundles {image.label(where=False) if image else 'no readable playbook'}")
    try:
        package = playbook_fetch.load_release(teams, version)
    except playbook_fetch.FetchError as error:
        reasons.append(f"release v{version} of {playbook_fetch.URL} could not be downloaded: {error}")
    else:
        if _renders(name, attachment, package, recorded):
            return package, None
        reasons.append(f"release v{version} of {playbook_fetch.URL} {differ}")
    return None, reasons


def recover_bundled(name, home):
    """At a container start, before anything overwrites the applied record: keep the bundled release an earlier
    T3 Boat attached at the image's own folder (playbook.BUNDLED), which a replaced image fills with another release.

    The record of the last applied run that matches the saved choice names that release: its version, worker guides
    and model assignments. The release is found by that record (_restore), the saved choice is moved to its folder on
    the volume, and the start applies it from there; later starts read it offline. The record is first saved to
    held_path, which keeps it while no matching release is found: the attachment is then held (held), so nothing from
    the new image is applied, and the next start tries again. Call it under state_lock."""
    state = read_state(name, missing=None)
    attachment = state.get("playbook") if state else None
    if attachment is None or attachment["path"] != str(playbook.BUNDLED):
        return
    kept = held_path(name, home)
    if not os.path.lexists(kept):
        try:
            evidence = playbook.read_regular(applied_path(name, home)).decode("utf-8")
        except (OSError, UnicodeDecodeError):
            evidence = json.dumps({"profile": state, "lead": None, "playbook": None}, indent=2) + "\n"
        write(kept, evidence)
    try:
        record = saved(kept)
    except ProfileError as error:
        record = None
        reasons = [str(error)]
    else:
        reasons = ["no record of the release it applied matches the saved choice"]
    recorded = record.get("playbook") if isinstance(record, dict) and record.get("profile") == state else None
    package = None
    label = recorded.get("label") if isinstance(recorded, dict) else None
    if isinstance(recorded, dict):
        match = RECORDED_VERSION.fullmatch(label or "")
        if match is None:
            reasons = [f"its record names no release version ({label!r})"]
        else:
            package, reasons = _restore(name, attachment, recorded, match[1], home)
    what = f"the bundled playbook the {name} profile applied" + (f", {label}," if isinstance(label, str) else "")
    if package is None:
        print(f"T3 Boat: {what} could not be restored after the image was replaced: {'; '.join(reasons)}. The release "
              f"this image bundles is not used in its place, and {kept} keeps the record of the release it applied; "
              "the next container start tries again, or rerun t3-boat setup to choose a playbook.", file=sys.stderr)
        return
    write(profile_path(name, home), json.dumps(dict(state, playbook=dict(attachment, path=str(package.root))),
                                               indent=2) + "\n")
    write(run_path(home), uuid.uuid4().hex + "\n")  # The saved choice changed, as when setup saves one.
    kept.unlink()
    print(f"T3 Boat: {what} is kept at {package.root}, so the release this image bundles does not replace it.",
          file=sys.stderr)


def check_state(name, state):
    """Check the shape of a saved profile; the attached package itself is read by check_attachment."""
    check_profile_name(name)
    if not isinstance(state, dict):
        raise ProfileError(f"expected a JSON object, found {json_kind(state)}")
    unknown = sorted(set(state) - {PARENT, "playbook", "vm_lifetime"})
    if unknown or PARENT not in state:
        raise ProfileError("expected the keys lead and playbook, and optionally vm_lifetime"
                           + (f"; unknown {', '.join(unknown)}" if unknown else ""))
    check_row(name, state[PARENT])
    if "vm_lifetime" in state:
        # Its values are checked when a worker starts (vm_lifetime.resolve), which names an invalid one.
        section = state["vm_lifetime"]
        if not isinstance(section, dict):
            raise ProfileError(f"vm_lifetime must be an object, found {json_kind(section)}")
        extra = sorted(set(section) - set(vm_lifetime.DEFAULTS))
        if extra:
            raise ProfileError(f"unknown vm_lifetime key {', '.join(extra)}; the keys are "
                               + ", ".join(vm_lifetime.DEFAULTS))
    attachment = state.get("playbook")
    required = {"path", "model_set", "lead_role"}
    if attachment is not None and (not isinstance(attachment, dict)
                                   or not required <= set(attachment)
                                   or set(attachment) - required - {"role_overrides"}
                                   or not isinstance(attachment["path"], str)
                                   or not all(isinstance(attachment[k], (str, type(None)))
                                              for k in ("model_set", "lead_role"))
                                   or not isinstance(attachment.get("role_overrides", {}), dict)):
        raise ProfileError('playbook must be null or {"path": DIRECTORY, "model_set": NAME or null, '
                           '"lead_role": ROLE or null, optional "role_overrides": object}')
    return state


def saved(target, missing=None):
    """Return a saved profile's parsed JSON, or `missing` when there is none; errors name the file."""
    try:
        mode = os.stat(target).st_mode
    except FileNotFoundError:
        return missing
    except OSError as error:
        raise ProfileError(f"{target}: {error.strerror or error}") from None
    if not stat.S_ISREG(mode):
        kind = "a directory" if stat.S_ISDIR(mode) else "not a regular file"
        raise ProfileError(f"{target}: is {kind}; expected a JSON profile")
    try:
        original = playbook.read_regular(target)  # Checked again on the open file: a FIFO never blocks here.
    except playbook.NotRegularFile:
        raise ProfileError(f"{target}: is not a regular file; expected a JSON profile") from None
    except OSError as error:  # For example, a file the container user may not read.
        raise ProfileError(f"{target}: cannot be read: {error.strerror or error}") from None
    try:
        return json.loads(original.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ProfileError(f"{target}: {exc}") from None


def read_state(name, missing=MISSING):
    """The saved profile, checked; `missing` when setup has not saved one. Errors name the file."""
    check_profile_name(name)
    target = profile_path(name)
    state = saved(target, missing=MISSING)
    if state is MISSING:
        return missing
    try:
        return check_state(name, state)
    except ProfileError as exc:
        raise ProfileError(f"{target}: {exc}") from None


def read_profile(name):
    """The saved profile with its attached package loaded: (state, package, model set, lead role)."""
    state = read_state(name)
    if state is MISSING:
        raise ProfileError("Select a model with t3-boat setup first")
    return (state, *check_attachment(name, state.get("playbook")))


def applied_record(name):
    """The saved profile and the record of the last complete run generated from it: (state, record). Call it under
    state_lock. A profile whose generated files are missing or from another choice is refused."""
    state = read_state(name)
    if state is MISSING:
        raise ProfileError("Select a model with t3-boat setup first")
    record = saved(applied_path(name), missing=None)
    if (not isinstance(record, dict) or record.get("profile") != state or "playbook" not in record
            or not isinstance(record.get("lead"), dict) or not set(role_models.EXACT) <= set(record["lead"])):
        raise ProfileError(f"the {name} profile is not applied, so no worker can start. The container log and "
                           "t3-boat status name the reason; fix it, then restart the container or rerun t3-boat setup")
    return state, record


def read_applied(name):
    """The saved profile and what the last complete run generated from it, without reading the package again.

    Returns (state, playbook), where playbook is None or {"name", "label", "roles": {role: worker guide}}. Call
    it under state_lock. A profile whose generated files are missing or from another choice is refused.
    """
    state, record = applied_record(name)
    return state, record["playbook"]


def applied_lead(name):
    """The exact effective lead {provider, model, effort} that the last complete run applied: the model of new T3
    chats, of role-less workers and of the VM check. Call it under state_lock."""
    return role_models.exact(applied_record(name)[1]["lead"])


def ledger_path(name, home=None):
    return Path(home or Path.home()) / ".boat-checks" / name / "lead.json"


def read_ledger(name, home=None):
    """{"lead": exact lead, "generation": N}: the effective lead the last complete run applied and how often it has
    changed, or None before the first such run. Kept while the profile is unapplied."""
    try:
        ledger = saved(ledger_path(name, home), missing=None)
    except ProfileError:
        return None
    if (isinstance(ledger, dict) and isinstance(ledger.get("lead"), dict)
            and set(ledger["lead"]) == set(role_models.EXACT) and type(ledger.get("generation")) is int):
        return ledger
    return None


def next_ledger(ledger, lead, previous=None):
    """The ledger after a complete run applied the exact `lead`. The generation grows by one whenever the effective
    lead differs from the one applied before (`previous`, the earlier record's lead, stands in before the first
    ledger), so a VM check of an earlier lead never matches again, even after a change back to it."""
    if ledger is None:
        return {"lead": lead, "generation": 0 if previous in (None, lead) else 1}
    return ledger if ledger["lead"] == lead else {"lead": lead, "generation": ledger["generation"] + 1}


def lead_check(name, home=None):
    """What a VM check of profile `name` covers now: {"lead": the applied exact lead, "generation": N}. Call it under
    state_lock. Raises ProfileError while the profile is not applied, which no VM check covers."""
    lead = applied_lead(name)
    ledger = read_ledger(name, home)
    if ledger is None:  # Applied by a version without the ledger: the check covers the lead alone, as it did then.
        return {"lead": lead, "generation": 0}
    if ledger["lead"] != lead:
        raise ProfileError(f"{ledger_path(name, home)} does not match the applied lead model; restart the container "
                           "or rerun t3-boat setup")
    return ledger


def run_path(home=None):
    return Path(home or Path.home()) / ".boat-checks/run"


def last_run(name, home=None):
    """What a model list that T3 is asked for now depends on: the last run, the selected profile and the saved profile
    `name`, each as bytes or None. Read it before asking T3 for a list that prepare() will use."""
    found = []
    for path in (run_path(home), selection_path(home), profile_path(name, home)):
        try:
            found.append(playbook.read_regular(path))
        except OSError:
            found.append(None)
    return tuple(found)


def check_digest(check):
    """A short, stable name of a lead_check result, which setup hands boat-worker verify."""
    import hashlib
    return hashlib.sha256(json.dumps(check, sort_keys=True).encode()).hexdigest()[:32]


def live_catalog(provider):
    """The live model catalog of `provider` in the local T3, {provider: models}, or None while T3 does not serve it,
    as at a container start, which prepares the profile before T3 starts. No other provider is asked."""
    import urllib.request
    from boat_run import t3_port  # These modules read this one's constants.
    from model_catalog import provider_catalog
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{t3_port()}/.well-known/t3/environment", timeout=3):
            pass
        return {provider: provider_catalog(provider)}
    except (OSError, ValueError, RuntimeError):
        return None


def recorded_lead(name, home=None):
    """The effective lead the last applied run recorded, or None."""
    try:
        record = saved(applied_path(name, home), missing=None)
    except ProfileError:
        return None
    return record.get("lead") if isinstance(record, dict) else None


def lead_of(name, state, roles, available=None, home=None):
    """The effective lead of a checked profile `state`, whose attached playbook has `roles`:
    {provider, model, effort, source, selector}.

    A family override is resolved in `available`, the live catalog; without one, the resolution the last applied run
    recorded for the same override is kept. Raises ProfileError when the lead's family cannot be resolved.
    """
    try:
        return role_models.effective_lead(state[PARENT], role_models.lead_override(state.get("playbook"), roles),
                                          available, None if available is not None else recorded_lead(name, home))
    except ValueError as error:
        raise ProfileError(f"the team lead's owner override {error}") from None


def lead_cell(lead):
    """How the effective lead is shown: provider / model / option=effort."""
    return f"{lead['provider']} / {lead['model']} / {OPTION[lead['provider']]}={lead['effort']}"


def instructions(path, content):
    previous = read_owned(path)
    if previous.count(BEGIN) != previous.count(END) or previous.count(BEGIN) > 1:
        raise ProfileError(f"Repair the t3-boat marker block in {path}")
    block = f"{BEGIN}\n{content}\n{END}" if content else ""
    if BEGIN in previous:
        start, rest = previous.split(BEGIN, 1)
        _, end = rest.split(END, 1)
        return start + block + end
    if not block:
        return previous
    return previous + ("\n\n" if previous else "") + block + "\n"


@contextmanager
def state_lock(home=None):
    """Serialize every change to the saved state and the files generated from it."""
    with (Path(home or Path.home()) / ".t3-boat-state.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def targets(home):
    return [
        ("codex", Path(os.environ.get("CODEX_HOME") or home / ".codex"), "AGENTS.md"),
        ("claudeAgent", Path(os.environ.get("CLAUDE_CONFIG_DIR") or home / ".claude"), "CLAUDE.md"),
    ]


def settings_path(home):
    return Path(os.environ.get("T3CODE_HOME") or home / ".t3") / "userdata/settings.json"


def boat_skill_path(base):
    return base / "skills/t3-boat/SKILL.md"


def generated_skill(path):
    """Whether `path` holds a Boat skill t3-boat generated: a regular file, reached through no link at its own
    folder or name, that starts with the generated header. A file that only quotes the marker belongs to the owner."""
    try:
        if path.parent.is_symlink() or path.is_symlink():
            return False
        return SKILL_HEADER.match(playbook.read_regular(path).decode("utf-8", errors="replace")) is not None
    except OSError:
        return False


def skill_occupant(base, path):
    """What keeps t3-boat from writing the Boat skill at `path`, or None: a link, a non-directory where a folder
    goes, anything that is not a readable regular file, or a file the owner wrote."""
    found = playbook_skills.obstacle(base, path)
    if found is None and (path.exists() or path.is_symlink()) and not generated_skill(path):
        found = path
    return found


def reconcile(writes, removals):
    """Plan each directory entry once (playbook_skills.entry). Providers whose configuration folders are aliased
    (`~/.claude/skills` linked to `~/.codex/skills`, or both bind mounts of one host folder) reach one entry through
    two paths: the first provider that writes it decides its content, and nothing that any provider writes is
    removed through another provider's path."""
    unique, written = {}, set()
    for path, data in writes.items():
        if (key := playbook_skills.entry(path)) not in written:
            written.add(key)
            unique[path] = data
    stale, seen = [], set(written)
    for path in removals:
        if (key := playbook_skills.entry(path)) not in seen:
            seen.add(key)
            stale.append(path)
    return unique, stale


def disabled_note(name, reason):
    """The instructions of a profile that cannot be applied: no workflow, only what to tell the owner."""
    return (f"T3 Boat is not ready: the `{name}` profile cannot be applied because {reason}. No T3 Boat workflow, "
            "skill or playbook is active. Do not inspect, edit, build, test, install or run any project on this "
            "server, and do not start Boat workers. Tell the owner this note, and that "
            "`docker exec -it t3-boat t3-boat setup` (or restoring the named file and restarting the container) "
            "fixes it. Planning conversation is fine.")


def plan(name=None, state=None, warn=None, loaded=None, catalog=None):
    """Compute every file generated for profile `name` from `state` (by default, the saved one).

    Returns (writes, removals, notices). Nothing is written. `loaded` is the (package, model set, lead role) that
    check_attachment already returned for `state`, so the package is read only once. A saved package that cannot be
    read is reported through `warn` and leaves the profile unapplied, so T3 still starts and setup can attach it
    again; so does a team lead's family override that cannot be resolved. `catalog` returns the live model catalog
    of a provider (or None) and is called only for a family override of the lead, with that override's provider;
    without it, the last applied resolution is kept.
    """
    if name is not None:
        check_profile_name(name)
    home = Path.home()
    notices = []
    package = model_set = lead_role = None
    overrides = {}
    reason = "setup has not saved it yet"
    if state is None and name is not None:
        state = read_state(name, missing=None)
    if state is not None:
        check_state(name, state)
        try:
            package, model_set, lead_role = loaded or check_attachment(name, state.get("playbook"))
            overrides = state.get("playbook", {}).get("role_overrides", {}) if package else {}
        except playbook.PlaybookError as error:
            if warn is None:
                raise
            warn(f"{error}. T3 starts without the {name} profile until the playbook is restored or setup "
                 "attaches another one")
            # The diagnostic goes to the log and t3-boat status only: package text, such as a role name, could
            # otherwise put a marker line inside the managed block and break the next start.
            state, reason = None, ("its attached playbook cannot be read; the container log and "
                                   "`docker exec t3-boat t3-boat status` name the file")
    lead = None
    if state is not None:
        roles = package.roles if package else ()
        override = role_models.lead_override(state.get("playbook"), roles)
        available = (catalog(override["provider"])
                     if catalog is not None and override is not None and "family" in override else None)
        try:
            lead = lead_of(name, state, roles, available, home)
        except ProfileError as error:
            if warn is None:
                raise
            warn(f"{error}. T3 starts without the {name} profile until T3 serves that model or the owner changes "
                 "or resets the override (`t3-boat roles`)")
            state, reason = None, ("the team lead's model override cannot be resolved; the container log and "
                                   "`docker exec t3-boat t3-boat status` name it")
    enabled = PROVIDERS[name] if name is not None else ()
    if state is not None:
        # The Boat skill holds the workflow the lead is told to follow; a file the owner put at its path is kept,
        # and the profile stays unapplied until it is moved, so the lead is never sent to text t3-boat did not write.
        for provider, base, _ in targets(home):
            path = boat_skill_path(base)
            if provider in enabled and (found := skill_occupant(base, path)) is not None:
                message = (f"{found} is not a Boat skill t3-boat generated, so it is kept and the {name} profile is "
                           f"not applied; move it away from {path}, then restart the container or rerun setup")
                if warn is None:
                    raise ProfileError(message)
                warn(message)
                state, reason = None, ("a file t3-boat did not generate occupies the path of its Boat skill; the "
                                       "container log and `docker exec t3-boat t3-boat status` name the file")
                break
    path = settings_path(home)
    try:
        settings = json.loads(read_owned(path, "{}"))
    except (json.JSONDecodeError, RecursionError) as exc:
        raise ProfileError(f"{path}: {exc}") from None
    if not isinstance(settings, dict):
        raise ProfileError(f"{path}: expected a JSON object")
    instances = settings.setdefault("providerInstances", {})
    if not isinstance(instances, dict) or not all(isinstance(instances.get(p, {}), dict) for p in OPTION):
        raise ProfileError(f"{path}: providerInstances must be an object of objects")
    if state is None:
        settings.pop("defaultModelSelection", None)
    else:
        settings["defaultModelSelection"] = {
            "instanceId": lead["provider"], "model": lead["model"],
            "options": [{"id": OPTION[lead["provider"]], "value": lead["effort"]}],
        }
    settings["linkedEnvironmentsEnabled"] = True
    for provider in OPTION:
        instances.setdefault(provider, {}).update(driver=provider, enabled=provider in enabled)

    skill_files, removals, kept, blocked = playbook_skills.plan(
        {p: base for p, base, _ in targets(home)}, enabled, package, lead_role)
    writes = dict(skill_files)
    installed = set(skill_files) | set(kept)  # Only guide files that will exist; a blocked path is never named.
    front, body = (ROOT / "skills/t3-boat/SKILL.md").read_text().rstrip().split("\n---\n", 1)
    base_skill = f"{front}\n---\n\n{SKILL_MARK}\n{body}"
    generic = (ROOT / "skills/t3-boat/generic.md").read_text().rstrip()
    # Enabled providers first: where two providers' files are one file through a link, the enabled one's text wins.
    for provider, base, filename in sorted(targets(home), key=lambda row: row[0] not in enabled):
        target = base / filename
        skill_path = boat_skill_path(base)
        if (state is None or provider not in enabled) and generated_skill(skill_path):
            removals.append(skill_path)
        if state is None and provider in enabled:
            writes[target] = instructions(target, disabled_note(name, reason))
        elif state is not None and provider in enabled:
            override = base / "AGENTS.override.md"
            if provider == "codex" and override.is_file() and override.stat().st_size:
                raise ProfileError(f"{override} masks the required global profile")
            source = lead["source"] + (f" ({role_models.choice(lead['selector'])})" if lead["selector"] else "")
            sections = [base_skill,
                        playbook_skills.section(base, package, model_set, lead_role, installed, overrides).rstrip()
                        if package else generic,
                        "\n".join(["## Lead model", "",
                                   "The model of new T3 chats and the model every Boat worker opens with:", "",
                                   "| Row | Provider | Model | Option | Source |", "| --- | --- | --- | --- | --- |",
                                   f"| {role_models.lead_label(lead_role, roles)} | {lead['provider']} | "
                                   f"{lead['model']} | "
                                   f"{OPTION[lead['provider']]}={lead['effort']} | {source} |"])]
            writes[skill_path] = "\n\n".join(sections) + "\n"
            note = (
                f"The active T3 Boat profile is `{name}`. You are the T3 team lead. "
                "Respond to the user's opening message in their language. If they ask where to begin, suggest a "
                "starting point based on their interests. Discuss ideas and plan new projects in this chat without "
                "starting a VM; targeted web fact checks are fine here. Before any project source inspection, edits, "
                "project commands, tests, installs, clones or extended research, load and follow "
                f"{skill_path} automatically. Keep source on Boat. Post compact, factual updates in the parent. "
                "Never change models silently. The lead model of new T3 chats is "
                f"{lead_cell(lead)} ({lead['source']})."
            )
            writes[target] = instructions(target, note + playbook_skills.lead_note(base, package, lead_role, installed))
        elif target.exists():
            writes[target] = instructions(target, "")
    writes[path] = json.dumps(settings, indent=2) + "\n"
    # A provider's child shell may omit custom environment variables.
    active = home / "profiles/active"
    record = applied_path(name, home) if name is not None else None
    if name is None:
        if active.exists() or active.is_symlink():
            removals.insert(0, active)
    else:
        writes[active] = name + "\n"
    if state is None and record is not None:
        if record.exists() or record.is_symlink():
            removals.insert(0, record)  # Removed first, so no worker starts from the earlier choice.
    elif state is not None:
        roles = {role: playbook_skills.worker_guide(package, role) for role in package.roles} if package else None
        writes[record] = json.dumps({"profile": state, "lead": lead, "playbook": package and {
            "name": package.name, "label": package.label(where=False), "roles": roles,
            "assignments": role_models.effective(package, model_set, overrides)}}, indent=2) + "\n"
    writes, removals = reconcile(writes, removals)
    for found in kept:
        notices.append(f"kept your own {found}; it has no t3-boat marker, so it is used in place of the "
                       "playbook's guide")
    for found, obstacle in blocked:
        notices.append(f"{obstacle} is not a directory or a file t3-boat can replace; the playbook guide "
                       f"{found} is not installed")
    return writes, removals, notices


def applied(name):
    """Whether every generated file matches the saved profile (for t3-boat status)."""
    writes, removals, _ = plan(name)
    return not removals and all(p.is_file() and p.read_bytes() == data.encode() for p, data in writes.items())


ANY_RUN = object()  # Use the given model list, whatever was applied since it was read.


def prepare(name=None, state=None, loaded=None, available=None, run=ANY_RUN, start=False):
    """Write the saved choices (when setup passes `state`) and regenerate every file derived from them.

    The applied record is removed before anything changes. The profile file is then written in one atomic step:
    it is the whole choice. The generated files follow, and a new applied record is written only once all of them
    are in place. If that is interrupted, even when the saved choice did not change, no record is left, so
    boat-worker refuses to start a worker and t3-boat status reports the profile as not applied until the next
    container start or setup regenerates every file.
    `loaded` is what check_attachment returned for `state`, when the caller already read the package.
    `available` is the live model catalog the caller already read, of some or all providers; the catalog of a
    provider it lacks is read from the running T3, and only for a family override of the team lead.
    `run` is what last_run returned before T3 was asked for `available`. If it has changed since, nothing is written
    and StaleCatalog is raised.
    `start` is a container start: before anything else, it keeps a bundled release that an earlier T3 Boat attached at
    the image's own folder (recover_bundled). A saved choice (`state`) ends a hold of that release (held).

    Returns (before, after, known): `before` and `after` are what a VM check covered just before and just after this
    run, a lead_check, or None for a profile that is not applied. `known` is `before`, or for a profile that was not
    applied the ledger it kept, if any: this run ended an earlier VM check only if `after` differs from it. All are
    read under the state lock this run holds, so they describe this run's own change of the lead and no other's.
    """
    if name is not None:
        check_profile_name(name)
    elif state is not None:
        raise ProfileError("an unconfigured installation cannot have profile state")
    home = Path.home()

    def covered():
        try:
            return lead_check(name, home) if name is not None else None
        except ProfileError:
            return None

    with state_lock(home):
        if run is not ANY_RUN and last_run(name, home) != run:
            raise StaleCatalog
        if start and state is None and name is not None:
            recover_bundled(name, home)
        check_before = covered()
        known_before = check_before or (read_ledger(name, home) if name is not None else None)
        if state is not None:
            check_state(name, state)
            loaded = loaded or check_attachment(name, state.get("playbook"))
        used = []

        def catalog(provider):
            used.append(available if provider in (available or {}) else live_catalog(provider))
            return used[-1]

        writes, removals, notices = plan(name, state, loaded=loaded, warn=None if state else
                                         lambda message: print(f"T3 Boat: {message}.", file=sys.stderr),
                                         catalog=catalog)
        record = applied_path(name, home) if name is not None else None
        if record is not None and record in removals:
            removals.remove(record)
        last = writes.pop(record, None) if record is not None else None
        previous = recorded_lead(name, home) if last is not None else None
        # Invalidate the record before the first change: the saved choice can be unchanged while the package's
        # contents changed, so an interrupted run must not leave the earlier record describing new lead files.
        if record is not None:
            try:
                record.unlink(missing_ok=True)
            except OSError as error:
                raise ProfileError(f"{record}: cannot be removed: {error.strerror or error}") from None
        if state is not None:
            write(profile_path(name, home), json.dumps(state, indent=2) + "\n")
            try:  # The owner chose again; a held bundled release is no longer the choice (held).
                held_path(name, home).unlink(missing_ok=True)
            except OSError as error:
                raise ProfileError(f"{held_path(name, home)}: cannot be removed: {error.strerror or error}") from None
        if state is not None or any(found is not None for found in used):
            # Before the generated files, so an interrupted run also outdates the lists that were asked for before it.
            # A container start that reads no list changes no choice, and repeating it changes no file.
            write(run_path(home), uuid.uuid4().hex + "\n")
        for path, data in writes.items():
            write(path, data)
        playbook_skills.remove(removals)
        if last is not None:
            # Published only after every other file is in place: checked again after the removals, so a removal
            # that reached a written file through a path the plan did not recognize never leaves a record behind.
            for path, data in writes.items():
                try:
                    intact = playbook.read_regular(path) == data.encode()
                except OSError:
                    intact = False
                if not intact:
                    raise ProfileError(f"{path} does not hold what this run wrote, so the {name} profile is not "
                                       "applied; check whether another folder is mounted or linked over it, then "
                                       "restart the container or rerun setup")
            # The ledger is written before the record that it must match (lead_check).
            lead = role_models.exact(json.loads(last)["lead"])
            ledger = read_ledger(name, home)
            known = isinstance(previous, dict) and set(role_models.EXACT) <= set(previous)
            updated = next_ledger(ledger, lead, role_models.exact(previous) if known else None)
            if updated != ledger:
                write(ledger_path(name, home), json.dumps(updated) + "\n")
            write(record, last)
        check_after = covered()
    for notice in notices:
        print(f"T3 Boat: {notice}.", file=sys.stderr)
    return check_before, check_after, known_before


START_WAIT = 300  # Seconds a container start waits for the T3 it started to serve its live catalog.


def resolve_after_start(name, wait=START_WAIT, poll=1.0):
    """Resolve the team lead's family override once, in the live catalog of the T3 that this container start runs.

    A container start prepares the profile before T3 runs, so a family override then keeps the model the last
    applied run resolved, or leaves the profile unapplied when no run recorded one. `t3-boat serve` therefore starts
    this once, detached, before it execs T3. It waits up to `wait` seconds for T3 to serve the catalog of the
    override's provider (no other provider matters), then prepares the saved profile with that catalog, under the
    state lock like set, reset and setup: the T3 settings (which T3 reloads when the file changes), the skill, the
    instructions, the applied record and the VM check ledger then all name the same model, which new T3 chats use.
    If another change was applied before T3's answer arrived, the answer is dropped and T3 is asked again, for the
    profile and override that are saved by then. Nothing watches the catalog afterwards. Returns a line for the
    container log, or None when the profile is no longer selected or has no family override of the team lead to
    resolve.
    """
    deadline = time.monotonic() + wait
    while True:
        run = last_run(name)  # Before everything that is read here: a change after this makes prepare refuse.
        if read_selection(missing=None) != name:
            return None  # Setup selected another profile, which the restart it asks for applies.
        state = read_state(name, missing=None)
        if state is None:
            return None
        try:
            package, _, _ = check_attachment(name, state.get("playbook"))
        except playbook.PlaybookError:
            return None  # The profile is not applied; the container start logged why.
        roles = package.roles if package else ()
        override = role_models.lead_override(state.get("playbook"), roles)
        if override is None or "family" not in override:
            return None
        available = live_catalog(override["provider"])
        if available is None:
            if time.monotonic() >= deadline:
                return (f"T3 served no selectable {override['provider']} models within {wait:g} seconds of the "
                        f"container start, so the team lead's owner override {role_models.selector(override)} was not "
                        "resolved again; new T3 chats keep the model the last applied run resolved, if any (t3-boat "
                        "status shows it)")
            time.sleep(poll)
            continue
        try:
            resolved = role_models.exact(lead_of(name, state, roles, available))
            with state_lock():
                unchanged = last_run(name) == run and applied_lead(name) == resolved
                if unchanged:  # Outdates the lists that were asked for before this one, as prepare does.
                    write(run_path(), uuid.uuid4().hex + "\n")
            if unchanged:
                return f"the team lead's model {lead_cell(resolved)} is current in the live T3 catalog"
        except ProfileError:
            pass  # Not applied yet, or not resolvable: prepare applies it, or logs why it cannot.
        try:
            prepare(name, available=available, run=run)
        except StaleCatalog:
            continue
        try:
            with state_lock():
                lead = applied_lead(name)
        except ProfileError:
            return "the team lead's model was not applied after T3 started; the line above names the reason"
        return f"the team lead's model of new T3 chats is now {lead_cell(lead)}, resolved in the live T3 catalog"


if __name__ == "__main__":
    after_start = sys.argv[1:2] == ["--after-start"]
    arguments = sys.argv[2:] if after_start else sys.argv[1:]
    if len(arguments) > 1 or (after_start and not arguments):
        sys.exit("usage: boat_profile.py [PROFILE] | boat_profile.py --after-start PROFILE")
    try:
        if after_start:
            if (line := resolve_after_start(arguments[0])) is not None:
                print(f"T3 Boat: {line}.", file=sys.stderr)
        else:
            prepare(arguments[0] if arguments else None, start=True)
    except (ProfileError, playbook.PlaybookError) as exc:  # Anything else is a defect and keeps its traceback.
        sys.exit(f"T3 Boat profile: {exc}")
