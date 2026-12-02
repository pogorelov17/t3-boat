"""Resolve and validate a playbook's role model assignments and owner overrides, the team lead's included.

The owner overrides of a profile live in its attachment's `role_overrides`, one row per role:
{"provider", "family" | "model", "effort"}. A worker role's override is saved under the role's name. The T3 team
lead's is always saved under TEAM_LEAD, which no role can be named, so neither becomes the other when setup gives the
team lead another role or a playbook release adds or removes a role named `lead`.

Roles commands address the team lead by lead_name: the playbook role setup chose for it; else `lead`; else, when the
playbook has a worker role `lead`, TEAM_LEAD. The team lead's saved setup choice, the profile's `lead` row, is the
baseline: the effective lead is its override when there is one, else that baseline (effective_lead). A worker override
saved for the role that the team lead now follows stays saved but unused (unused_override).
"""
import re


VALUE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.:_/-]*")
OVERRIDE = "owner override"
BASELINE = "profile lead model"
EXACT = ("provider", "model", "effort")
TEAM_LEAD = "@lead"  # The team lead's key in role_overrides; never a role name (playbook.NAME).


def lead_name(lead_role, roles):
    """The name that addresses the T3 team lead in roles commands: the playbook role setup chose for it, else `lead`,
    or TEAM_LEAD when `roles`, the playbook's roles, include a worker role `lead`."""
    return lead_role or (TEAM_LEAD if "lead" in roles else "lead")


def override_key(package, role, lead_role):
    """The role_overrides key of the override that `role`, a name given to a roles command, addresses."""
    name = lead_name(lead_role, package.roles)
    if role == name:
        return TEAM_LEAD
    if role not in package.roles:
        raise ValueError(f"{role!r} is not a role of {package.name} or the T3 team lead {name!r}")
    return role


def override_label(package, key, lead_role):
    """How the saved override under `key` is named to the owner."""
    if key == TEAM_LEAD:
        return lead_name(lead_role, package.roles)
    return f"{key} (unused worker override)" if key == lead_role else key


def describe_override(key, row):
    """A saved override in a sentence, by whose it is."""
    return (f"the team lead's owner override {selector(row)}" if key == TEAM_LEAD else
            f"the owner override {selector(row)} of the worker role {key!r}")


def unused_override(overrides, lead_role):
    """What to tell the owner about a worker override saved for the role the team lead follows, or None."""
    row = overrides.get(lead_role)
    return row and (f"{describe_override(lead_role, row)} stays saved but is not used while the T3 team lead follows "
                    f"{lead_role!r}; t3-boat roles reset --all removes it")


def check_overrides(package, overrides, enabled, lead_role=None):
    """Validate persistent owner overrides without consulting a live model catalog."""
    if not isinstance(overrides, dict):
        raise ValueError("role_overrides must be an object")
    for role, row in overrides.items():
        if role != TEAM_LEAD and role not in package.roles:
            raise ValueError(f"role override {role!r} is not a role of {package.name}")
        if role == TEAM_LEAD:
            role = lead_name(lead_role, package.roles)  # As the owner addresses it.
        if not isinstance(row, dict):
            raise ValueError(f"role override {role!r} must be an object")
        selector = {"provider", "family", "effort"} if "family" in row else {"provider", "model", "effort"}
        if set(row) != selector:
            raise ValueError(f"role override {role!r} must have provider, effort and exactly one of family or model")
        if row["provider"] not in enabled:
            raise ValueError(f"role override {role!r} provider must be one of {', '.join(enabled)}")
        for key, value in row.items():
            if not isinstance(value, str) or not VALUE.fullmatch(value):
                raise ValueError(f"role override {role!r} has an invalid {key}")
    return overrides


def effective(package, model_set, overrides=None, lead_role=None):
    """Return each role's effective entries and their source, without resolving model families. The role the team
    lead follows takes the team lead's override; every other role its own."""
    overrides = overrides or {}
    base = package.model_set(model_set)["roles"] if model_set else {}
    result = {}
    for role in package.roles:
        key = TEAM_LEAD if role == lead_role else role
        if key in overrides:
            result[role] = {"entries": [dict(overrides[key])], "source": OVERRIDE}
        elif role in base:
            result[role] = {"entries": [dict(row) for row in base[role]], "source": f"model set {model_set}"}
        else:
            result[role] = {"entries": [], "source": "team lead choice"}
    return result


def choice(entry):
    """An entry's model selector: `model:NAME` or `family:NAME`."""
    key = "model" if "model" in entry else "family"
    return f"{key}:{entry[key]}"


def selector(entry):
    """A compact human-readable provider/model selector."""
    return f"{entry['provider']} / {choice(entry)} / {entry['effort']}"


def exact(row):
    """The provider, exact model and effort of a resolved row."""
    return {key: row[key] for key in EXACT}


def stable_version(provider, family, model):
    """Order stable family members by release version, then by snapshot date."""
    date = re.search(r"-(\d{8}|\d{4}-\d{2}-\d{2})$", model)
    release = model[:date.start()] if date else model
    family = re.escape(family)
    if provider == "codex":
        match = re.fullmatch(r"gpt-(\d+(?:\.\d+)*)-" + family, release)
    else:
        version = r"(\d+(?:[.-]\d+)*)"
        match = re.fullmatch("claude-" + family + "-" + version, release)
        if not match:
            match = re.fullmatch("claude-" + version + "-" + family, release)
    if match:
        return tuple(map(int, re.split("[.-]", match[1]))), date[1].replace("-", "") if date else ""
    return None


def resolve(entry, available):
    """The newest stable release of a package entry's family that supports its effort, or None."""
    matches = []
    for model, efforts in available.get(entry["provider"], {}).items():
        version = stable_version(entry["provider"], entry["family"], model)
        if version is not None and entry["effort"] in efforts:
            matches.append((version, model))
    if not matches:
        return None
    return {"provider": entry["provider"], "model": max(matches)[1], "effort": entry["effort"]}


def resolve_row(row, available):
    """The exact provider, model and effort an override row selects in the live catalog `available`, or None."""
    if "model" in row:
        return exact(row) if row["effort"] in available.get(row["provider"], {}).get(row["model"], []) else None
    return resolve(row, available)


def unresolved(row):
    return f"{selector(row)} does not resolve to a currently selectable model and effort"


def lead_override(attachment):
    """The owner override of the T3 team lead in a profile's attachment, or None."""
    return (attachment or {}).get("role_overrides", {}).get(TEAM_LEAD)


def carry_overrides(overrides, package, same):
    """The owner overrides to keep when setup attaches `package`, and a notice for each one it removes: (overrides,
    notices). They are kept for another release of the playbook they were set for (`same`), except those of worker
    roles it no longer has; another playbook, or none (`package` is None), keeps no override."""
    kept, notices = {}, []
    for key, row in overrides.items():
        if same and (key == TEAM_LEAD or key in package.roles):
            kept[key] = dict(row)
        else:
            why = (f"{package.name} has no such role" if same else f"it is not known to be set for {package.name}" if package else
                   "no playbook is attached")
            notices.append(f"{describe_override(key, row)} is removed: {why}")
    return kept, notices


def effective_lead(baseline, override, available=None, recorded=None):
    """The model of new T3 chats: {provider, model, effort, source, selector}.

    Without an override it is the setup baseline. An exact model override is used as saved. A family override is
    resolved to the newest stable release in the live catalog `available`; without a catalog, the resolution
    `recorded` by the last applied run is kept when it was made for the same override. Raises ValueError when a
    family cannot be resolved.
    """
    if override is None:
        return dict(exact(baseline), source=BASELINE, selector=None)
    if "model" in override:
        row = exact(override)
    elif available is not None:
        row = resolve(override, available)
        if row is None:
            raise ValueError(unresolved(override))
    elif isinstance(recorded, dict) and recorded.get("selector") == override:
        row = exact(recorded)
    else:
        raise ValueError(f"{selector(override)} cannot be resolved until T3 serves its live model catalog")
    return dict(row, source=OVERRIDE, selector=dict(override))
