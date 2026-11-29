"""Native worker runs: a T3 child thread on this server whose provider process runs on one Boat VM.

A run belongs to exactly one disposable Boat VM. `boat-worker start` records it in `~/.t3-boat/runs/VM/run.json`
and adds one T3 provider instance for it, `boat-VM`, to this server's settings. That instance uses the run's
provider driver (Codex or Claude) with `bin/boat-provider` as its binary, so T3 keeps the thread, the run, its MCP
server, its secrets and its history here, and only the provider process runs on the VM. The lead's own provider
instances (`codex`, `claudeAgent`) are never changed, so the lead and its probes never run on a worker VM, and a
provider probe of one run only reaches that run's VM.

The VM reaches T3's MCP endpoint only through the run's relay (boat_relay.py): one reverse forward per run, shared
by every provider process and probe of that run, to a proxy that accepts only `/mcp` requests carrying an MCP
session token T3 issued to one of that run's provider processes.
"""
import json
import os
import re
import shlex
import subprocess
from datetime import datetime, timezone
from pathlib import Path

import boat_profile

ROOT = Path(__file__).resolve().parents[1]
WRAPPER = ROOT / "bin/boat-provider"
VM_ID = re.compile(r"bx_[a-zA-Z0-9]+")
RUN_ENV = "T3_BOAT_RUN"
# The command each provider driver runs on the VM, and the T3 option that carries its effort.
CLI = {"codex": "codex", "claudeAgent": "claude"}
# T3 names a request_secret delivery file by a 32-digit hexadecimal reference, in one directory.
SECRET_FILE = re.compile(r"[0-9a-f]{32}")
# Environment T3 sets for a provider process that the VM's process also needs; values are checked before use.
PASSED_ENV = ("T3CODE_THREAD_ID", "CLAUDE_CODE_ENTRYPOINT")
SAFE_VALUE = re.compile(r"[A-Za-z0-9._:/@+-]{1,256}")


class RunError(RuntimeError):
    pass


def home():
    return Path.home()


def runs_dir(base=None):
    return Path(base or home()) / ".t3-boat/runs"


def check_vm(vm):
    if not isinstance(vm, str) or not VM_ID.fullmatch(vm):
        raise RunError(f"{vm!r} is not a Boat VM ID")
    return vm


def run_dir(vm, base=None):
    return runs_dir(base) / check_vm(vm)


def instance_id(vm):
    """The run's T3 provider instance: a slug T3 accepts ([A-Za-z][A-Za-z0-9_-]*, at most 64 characters)."""
    return "boat-" + check_vm(vm)


def t3_port():
    """The loopback port of this server's T3, whose `/mcp` endpoint T3 hands its provider processes."""
    value = os.environ.get("T3_BOAT_T3_PORT", "3773")
    if not value.isdigit() or not 0 < int(value) < 65536:
        raise RunError("T3_BOAT_T3_PORT must be a TCP port")
    return int(value)


def secrets_dir(base=None):
    """Where T3 writes `request_secret` delivery files: `<T3 home>/userdata/secrets/files`."""
    return boat_profile.settings_path(Path(base or home())).parent / "secrets/files"


def load(vm, base=None):
    path = run_dir(vm, base) / "run.json"
    try:
        record = json.loads(path.read_text())
    except FileNotFoundError:
        raise RunError(f"No Boat worker run {vm} on this server") from None
    except (OSError, ValueError) as error:
        raise RunError(f"{path}: cannot be read: {error}") from None
    if not isinstance(record, dict) or record.get("vm") != vm:
        raise RunError(f"{path}: not a run record for {vm}")
    return record


def save(record, base=None):
    folder = run_dir(record["vm"], base)
    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(folder, 0o700)
    boat_profile.write(folder / "run.json", json.dumps(record, indent=2, sort_keys=True) + "\n")


def runs(base=None):
    result = []
    folder = runs_dir(base)
    for path in sorted(folder.glob("bx_*/run.json")) if folder.is_dir() else []:
        try:
            result.append(load(path.parent.name, base))
        except RunError:
            continue
    return result


def track(vm, pid, live=True, base=None):
    """Record (or forget) one provider process of the run, so ending the run can wait for it."""
    path = run_dir(vm, base) / "procs" / str(pid)
    if live:
        path.parent.mkdir(mode=0o700, exist_ok=True)
        path.touch()
    else:
        path.unlink(missing_ok=True)


def providers(vm, base=None):
    """The run's provider processes still running here; records of exited ones are removed."""
    alive = []
    folder = run_dir(vm, base) / "procs"
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        try:
            os.kill(int(path.name), 0)
            alive.append(int(path.name))
        except ValueError:
            continue
        except ProcessLookupError:
            path.unlink(missing_ok=True)
        except PermissionError:
            alive.append(int(path.name))
    return alive


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_record(vm, provider, model, effort, label, workspace, role=None, base=None):
    if provider not in CLI:
        raise RunError(f"provider must be one of {', '.join(CLI)}")
    return {
        "version": 1, "vm": check_vm(vm), "instance": instance_id(vm), "provider": provider, "model": model,
        "effort": effort, "role": role, "label": label, "workspace": str(workspace), "t3_port": t3_port(),
        # The VM port the run's provider processes reach the relay on. One VM serves one run, so a fixed port is
        # free there; it differs from T3's own port so nothing on the VM can mistake it for a T3 server.
        "remote_port": 47000 + int.from_bytes(os.urandom(2), "big") % 10000,
        "secrets_dir": str(secrets_dir(base)), "state": "starting", "created": now(),
    }


def target(record):
    """The `delegate_task` target that runs a child of this run: no environmentId, no projectId."""
    return {"providerInstanceId": record["instance"], "model": record["model"],
            "options": [{"id": boat_profile.OPTION[record["provider"]], "value": record["effort"]}]}


def _settings(base):
    path = boat_profile.settings_path(Path(base or home()))
    try:
        settings = json.loads(boat_profile.read_owned(path, "{}"))
    except ValueError as error:
        raise RunError(f"{path}: {error}") from None
    if not isinstance(settings, dict) or not isinstance(settings.setdefault("providerInstances", {}), dict):
        raise RunError(f"{path}: providerInstances must be an object")
    return path, settings


def _owned(path, current, record):
    if current is not None and (not isinstance(current, dict) or not any(
            isinstance(row, dict) and row.get("name") == RUN_ENV and row.get("value") == record["vm"]
            for row in current.get("environment", []))):
        raise RunError(f"{path}: provider instance {record['instance']} was not created by boat-worker; "
                       "it was left as it is")


def remove_instance(record, base=None):
    """Remove the instance of a run that never ran a thread (a start that failed)."""
    with boat_profile.state_lock(base):
        path, settings = _settings(base)
        current = settings["providerInstances"].get(record["instance"])
        if current is None:
            return
        _owned(path, current, record)
        del settings["providerInstances"][record["instance"]]
        boat_profile.write(path, json.dumps(settings, indent=2) + "\n")


def set_instance(record, enabled, base=None):
    """Add, update or retire the run's provider instance. T3 watches its settings file and applies it live.

    A retired run keeps its instance, disabled, so the child thread it ran keeps its provider's name, row and
    history in T3; its wrapper refuses to start anything for an ended run, and T3 no longer probes it.
    """
    with boat_profile.state_lock(base):
        path, settings = _settings(base)
        instances = settings["providerInstances"]
        name = record["instance"]
        if name in boat_profile.OPTION:
            raise RunError(f"{name} is a T3 Boat lead instance")
        _owned(path, instances.get(name), record)
        role = f" · {record['role']}" if record.get("role") else ""
        instances[name] = {
            "driver": record["provider"],
            "displayName": f"Boat {record['vm']}{role}",
            "enabled": bool(enabled),
            "environment": [{"name": RUN_ENV, "value": record["vm"], "sensitive": False}],
            "config": {"binaryPath": str(WRAPPER)},
        }
        boat_profile.write(path, json.dumps(settings, indent=2) + "\n")


def remote(vm, command, stdin=None, timeout=None, capture=True):
    """Run `command` on the VM with `boat ssh`; stdin may be bytes or an open file."""
    options = {"input": stdin} if isinstance(stdin, bytes) else {"stdin": stdin or subprocess.DEVNULL}
    return subprocess.run(["boat", "ssh", check_vm(vm), command], capture_output=capture, timeout=timeout,
                          check=True, **options)


def deliver_command(path):
    """The VM command that writes standard input to `path` atomically, readable only by the VM user."""
    folder, name = os.path.split(path)
    partial = os.path.join(folder, f".{name}.partial")
    return (f"umask 077; mkdir -p {shlex.quote(folder)} && chmod 700 {shlex.quote(folder)} && "
            f"cat > {shlex.quote(partial)} && mv -f {shlex.quote(partial)} {shlex.quote(path)}")


def secret_file(record, value):
    """`value` when it names a delivery file T3 wrote for this server, else None. Nothing else is ever sent."""
    if not isinstance(value, str):
        return None
    folder = os.path.realpath(record["secrets_dir"])
    path = value
    if (not os.path.isabs(path) or os.path.normpath(path) != path or os.path.dirname(path) != folder
            or not SECRET_FILE.fullmatch(os.path.basename(path))):
        return None
    try:
        if os.path.islink(path) or not os.path.isfile(path) or os.path.realpath(path) != path:
            return None
    except OSError:
        return None
    return path


def mcp_urls(port):
    return {f"http://{host}:{port}/mcp" for host in ("127.0.0.1", "localhost", "[::1]")}


def rewrite(value, record, tokens):
    """Point every T3 MCP URL in a decoded JSON value at the run's relay on the VM; collect their tokens.

    T3 hands a provider process its MCP endpoint and bearer token in a JSON frame (Codex `thread/start`, the
    Claude `mcp_set_servers` request) or an argument. Only a string equal to T3's own `/mcp` URL is changed.
    """
    sources = mcp_urls(record["t3_port"])
    relay = f"http://127.0.0.1:{record['remote_port']}/mcp"
    changed = False

    def walk(node):
        nonlocal changed
        if isinstance(node, dict):
            if isinstance(node.get("url"), str) and node["url"] in sources:
                node["url"] = relay
                changed = True
                for key in ("headers", "http_headers"):
                    headers = node.get(key)
                    if isinstance(headers, dict):
                        for name, header in headers.items():
                            if name.lower() == "authorization" and isinstance(header, str) \
                                    and header.startswith("Bearer ") and len(header) > 7:
                                tokens.add(header[7:])
            for key, item in node.items():
                if isinstance(item, str) and item in sources:
                    node[key] = relay
                    changed = True
                else:
                    walk(item)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, str) and item in sources:
                    node[index] = relay
                    changed = True
                else:
                    walk(item)

    walk(value)
    return changed


def rewrite_line(line, record, tokens):
    """One newline-delimited frame from T3 to the provider, rewritten when it names T3's MCP endpoint."""
    if b"/mcp" not in line:
        return line
    try:
        value = json.loads(line)
    except ValueError:
        return line
    if not rewrite(value, record, tokens):
        return line
    return json.dumps(value, separators=(",", ":")).encode() + (b"\n" if line.endswith(b"\n") else b"")


def rewrite_arg(arg, record, tokens):
    if arg in mcp_urls(record["t3_port"]):
        return f"http://127.0.0.1:{record['remote_port']}/mcp"
    if "/mcp" not in arg or not arg.lstrip().startswith(("{", "[")):
        return arg
    try:
        value = json.loads(arg)
    except ValueError:
        return arg
    return json.dumps(value, separators=(",", ":")) if rewrite(value, record, tokens) else arg


def provider_command(record, args, cwd, environ):
    """The VM command for one provider process: same working folder as here, same arguments."""
    passed = " ".join(f"{name}={shlex.quote(environ[name])}" for name in PASSED_ENV
                      if SAFE_VALUE.fullmatch(environ.get(name, "")))
    folder = shlex.quote(cwd)
    return (f'export PATH="$HOME/.local/bin:$PATH"; umask 077; mkdir -p {folder} 2>/dev/null; '
            f'cd {folder} 2>/dev/null || cd "$HOME"; exec {"env " + passed + " " if passed else ""}'
            f"{CLI[record['provider']]} {shlex.join(args)}")
