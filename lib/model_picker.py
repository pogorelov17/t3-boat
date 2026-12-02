"""Select the lead model: the model of the T3 chats and the model every Boat worker opens with."""
import role_models
from boat_profile import (ANY_RUN, PARENT, PROVIDERS, ProfileError, StaleCatalog, check_attachment, last_run, lead_of,
                          prepare, read_state)
from model_catalog import catalog
from role_models import resolve, stable_version  # noqa: F401  (also used through this module by boat-worker)


def suggestion(package, model_set, lead_role, available):
    """The model the attached package's model set assigns to the lead's role, resolved to a listed release."""
    entry = package.entry(model_set, lead_role) if package else None
    if entry is None:
        return None, None
    source = (f"{package.name} model set {model_set} for {lead_role}: "
              f"{entry['provider']} {entry['family']} {entry['effort']}")
    return resolve(entry, available), source


def option(value, choices):
    for number, choice in enumerate(choices, start=1):
        if value in (choice, str(number)):
            return choice
    return None


def choose(label, choices, current):
    if len(choices) == 1:
        print(f"{label}: {choices[0]}")
        return choices[0]
    print(label + " choices")
    for number, choice in enumerate(choices, start=1):
        print(f"  {number}. {choice}")
    default = current if current in choices else None
    prompt = f"{label} [{default}]: " if default else f"{label}: "
    while True:
        raw = input(prompt).strip()
        selected = option(raw, choices) if raw else default
        if selected is not None:
            return selected
        print(f"Select a listed {label.lower()} by number or name.")


def assignment(row):
    return " / ".join(row.get(key, "?") for key in ("provider", "model", "effort"))


def usable(row, available):
    return bool(row) and row.get("effort") in available.get(row.get("provider"), {}).get(row.get("model"), [])


def lead_after_accept(profile, state, roles, available):
    """What the owner is told about the lead model while `state` has an owner override of the team lead: the model
    that accepting `state` applies, resolved as prepare() resolves it, in the same catalog."""
    try:
        lead = lead_of(profile, state, roles, available)
    except ProfileError as error:
        return (f"Lead model after you accept: none; {error}. Accepting stops setup and saves nothing; change or "
                "reset the override with `t3-boat roles` first.")
    source = f"{lead['source']} {role_models.choice(lead['selector'])}"
    return (f"Lead model after you accept: {assignment(lead)} ({source}). New T3 chats, workers without a role and "
            "this setup's VM check use it, not the baseline.")


def listed(profile):
    """The selectable models of the profile's providers, with their efforts; at least one provider lists some."""
    discovered = catalog(profile)
    available = {
        provider: {model: efforts for model, efforts in discovered.get(provider, {}).items() if efforts}
        for provider in PROVIDERS[profile]
    }
    if not any(available.values()):
        raise ValueError("No models with supported effort levels were discovered. Check the provider login and rerun setup.")
    return available


def configure(profile, attachment, package=None):
    """Pick the lead model for `profile` and save it together with the playbook `attachment` (or None).

    The owner picks the baseline. While the attachment holds an owner override of the team lead, the baseline is
    not used: every confirmation then says so and shows the lead model that accepting it applies.

    `package` is the attachment's package as setup read it and showed it to the owner. The suggestion below and
    every file generated from this choice come from that one read, even when the configured path names another
    release by now; the path itself is saved, so a later container start or setup reads whatever it names then.
    Without `package` the attachment is read here, once.
    """
    print("OWNER DECISION: use only the owner's explicit lead-model choice. An installation agent must stop and "
          "show the available choices unless the owner already allowed setup's recommendation.")
    if profile not in PROVIDERS:
        raise ValueError(f"Unknown profile {profile!r}")
    loaded = check_attachment(profile, attachment, package)
    package, model_set, lead_role = loaded
    run, available = last_run(profile), listed(profile)
    providers = [provider for provider, models in available.items() if models]
    state = read_state(profile, missing=None)
    row = dict(state[PARENT]) if state else None
    suggested, source = suggestion(package, model_set, lead_role, available)
    if source:
        print(f"Suggested by {source}: " + (assignment(suggested) if suggested else "no listed release supports it"))
    if row is None and suggested:
        row = dict(suggested)
    roles = package.roles if package else ()
    override = role_models.lead_override(attachment, roles)
    overridden = override is not None
    family = overridden and "family" in override
    if overridden:
        label, accept = "lead baseline (not used while the owner override is set)", "accept the baseline"
        print("The team lead has an owner override. Here you choose only its baseline, the model used once "
              f"`t3-boat roles reset {role_models.lead_name(attachment['lead_role'], roles)}` removes the override. "
              "The lead can pick another listed model for each brief.")
    else:
        label, accept = "lead", "accept"
        print("The lead model is the model of your T3 chats and the model every Boat worker opens with. "
              "The lead can pick another listed model for each brief.")
    editing = not usable(row, available)
    while True:
        if editing:
            if row and not usable(row, available):
                print(f"{label}: {assignment(row)} is not available; choose a model and supported effort.")
            current = row or {}
            provider = choose("Provider", providers, current.get("provider"))
            model = choose("Model", list(available[provider]), current.get("model"))
            effort = choose("Effort", available[provider][model], current.get("effort"))
            row, editing = {"provider": provider, "model": model, "effort": effort}, False
        print(f"{label}: {assignment(row)}")
        if overridden:
            print(lead_after_accept(profile, {PARENT: row, "playbook": attachment}, roles, available))
        hint = ", or 'refresh' for the playbook's suggestion" if suggested and suggested != row else ""
        action = input(f"Enter to {accept}, 'edit' to change it{hint}: ").strip().lower()
        if not action:
            chosen = {PARENT: row, "playbook": attachment}
            if state and "vm_lifetime" in state:  # The owner's own setting; setup does not ask for it.
                chosen["vm_lifetime"] = state["vm_lifetime"]
            try:
                # Only a family override takes its model from the list; any other lead is the owner's exact choice.
                prepare(profile, chosen, loaded=loaded, available=available, run=run if family else ANY_RUN)
                return row
            except StaleCatalog:
                print("Another change was applied while you chose, so nothing was saved yet. T3's models are read "
                      "again; check the lead model below.")
            run, available = last_run(profile), listed(profile)
            providers = [provider for provider, models in available.items() if models]
            suggested, _ = suggestion(package, model_set, lead_role, available)
            editing = not usable(row, available)
            continue
        if action == "refresh" and hint:
            row = dict(suggested)
        elif action in ("edit", "1", PARENT):
            editing = True
        else:
            print("Press Enter, or type edit" + (" or refresh." if hint else "."))
