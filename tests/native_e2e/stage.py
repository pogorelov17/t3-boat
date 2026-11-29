#!/usr/bin/env python3
"""The redacted startup stage of each native run, for a failed or timed-out start (test harness only).

Runs inside the coordinator container, before teardown. For each run of this server, and each VM the stub lead's
log names, it prints one line: the run's state, whether its provider instance is in T3's settings (and enabled),
whether T3's provider registry lists it (from server.getConfig, which starts no provider and no refresh; with its
status, auth status and number of models), and whether a provider process of it was ever admitted (boat-provider
records each admitted process under the run's `procs`). Only fixed words, counts and VM IDs are printed: never a
display name, path, message, environment value or anything else the evidence holds. It says where the start got
to; it does not say why.

  stage.py [VM...]
"""
import json
import os
import re
import subprocess
import sys
from pathlib import Path

VM_ID = re.compile(r"bx_[A-Za-z0-9]+")
STATES = ("starting", "active", "ended", "deleted")
WORD = re.compile(r"[a-z][a-z-]{0,23}")


def word(value):
    return value if isinstance(value, str) and WORD.fullmatch(value) else "other"


def run_state(folder):
    try:
        record = json.loads((folder / "run.json").read_text())
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unreadable"
    state = record.get("state") if isinstance(record, dict) else None
    return state if state in STATES else "other"


def wrapper(folder):
    procs = folder / "procs"
    if not procs.is_dir():
        return "never"
    try:
        live = sum(1 for path in procs.iterdir() if path.name.isdigit())
    except OSError:
        return "admitted(live=unknown)"
    return f"admitted(live={live})"


def in_settings(settings, vm):
    if not isinstance(settings, dict) or not isinstance(settings.get("providerInstances"), dict):
        return "unreadable"
    instance = settings["providerInstances"].get("boat-" + vm)
    if instance is None:
        return "absent"
    return "enabled" if isinstance(instance, dict) and instance.get("enabled") is True else "disabled"


def in_registry(registry, vm):
    if not isinstance(registry, dict) or registry.get("providersListed") is not True:
        return "unreadable"
    rows = [row for row in registry.get("rows") or [] if isinstance(row, dict) and row.get("instanceId") == "boat-" + vm]
    if not rows:
        return "absent"
    row = rows[0]
    models = row.get("models")
    models = str(models) if isinstance(models, int) and not isinstance(models, bool) else "unknown"
    return f"listed(status={word(row.get('status'))} auth={word(row.get('auth'))} models={models})"


def stage(runs, settings, registry, named):
    """One redacted line per run under `runs` and per VM ID in `named` (others are ignored)."""
    vms = {path.name for path in runs.glob("bx_*") if VM_ID.fullmatch(path.name)} if runs.is_dir() else set()
    vms |= {vm for vm in named if VM_ID.fullmatch(vm)}
    if not vms:
        return ["no runs"]
    return [f"{vm}: run={run_state(runs / vm)} settings={in_settings(settings, vm)} "
            f"registry={in_registry(registry, vm)} wrapper={wrapper(runs / vm)}" for vm in sorted(vms)]


def read_settings(home):
    try:
        return json.loads((home / ".t3/userdata/settings.json").read_text())
    except (OSError, ValueError):
        return None


def read_registry():
    try:
        token = subprocess.run(["t3", "auth", "session", "issue", "--scope", "orchestration:read", "--ttl", "2m",
                                "--token-only"], stdin=subprocess.DEVNULL, capture_output=True, check=True,
                               timeout=20).stdout
        result = subprocess.run(["node", str(Path(__file__).with_name("stage.mjs")),
                                 os.environ.get("T3_BOAT_T3_PORT", "3773")], input=token, capture_output=True,
                                check=True, timeout=40)
        return json.loads(result.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None


def main(argv):
    home = Path.home()
    for line in stage(home / ".t3-boat/runs", read_settings(home), read_registry(), argv):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
