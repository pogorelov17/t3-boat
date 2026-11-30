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
import contextlib
import fcntl
import json
import os
import re
import secrets
import shlex
import signal
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import boat_profile
import vm_lifetime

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
# T3 0.1.11 builds a scratch folder name from an ISO date, ASCII title words and a thread ID. Keeping the same
# character and size envelope means a provider frame can select only one T3-shaped direct child of the managed
# scratch root; it cannot turn this preparation into a general mkdir facility.
SCRATCH_FOLDER = re.compile(r"[a-z0-9][a-z0-9-]{0,127}", re.ASCII)
CODEX_CWD_METHODS = frozenset(("thread/start", "thread/resume", "thread/fork", "turn/start"))


class RunError(RuntimeError):
    pass


class NoRecord(RunError):
    """This server has no saved record of the run."""


class BadRecord(RunError):
    """The run's saved record exists but cannot be read, or is not a valid record of the run."""


STATES = ("starting", "active", "ended", "deleted")
# The fields of a full run record (new_record) and the types each holds; a start whose very first record could not
# be made rolls back from a provisional record of only PROVISIONAL. An ended or released run's record may also have
# PARTS: when it ended, and what the steps of its release recorded.
FIELDS = {"version": int, "vm": str, "instance": str, "provider": str, "model": (str, type(None)), "effort": str,
          "role": (str, type(None)), "label": str, "workspace": str, "t3_port": int, "remote_port": int,
          "secrets_dir": str, "state": str, "created": str}
PROVISIONAL = ("vm", "instance", "provider", "state")
# Fields a full record has when its start resolved the VM lifetime settings (lib/vm_lifetime.py); records saved
# before they existed have neither: `vm_lifetime` ({setting: seconds}) and `archive_after` (when Boat ends the VM,
# as this server last knows it, in epoch seconds).
LIFETIME = ("vm_lifetime", "archive_after")
# The lifetime in seconds Boat gives a new worker VM (`boat new --ttl`); the run's relay renews it (boat_relay.py).
INITIAL_TTL = 3600
PARTS = ("ended", "retirement", "deletion")
OPERATION_ID = re.compile(r"bdop_[a-zA-Z0-9]+")
DELETION_STATUS = re.compile(r"[A-Za-z0-9 _.:-]{1,40}")
DELETION_FIELDS = {"status", "operation", "at", "previous", "error", "evidence"}
# The statuses a deletion is recorded in before Boat named its operation: requested (its answer never arrived),
# failed (how earlier versions recorded that) and confirmed (Boat reported the VM gone).
WITHOUT_OPERATION = ("requested", "failed", "confirmed")
# The fields of a confirmed deletion: as this server records it (with the evidence that confirmed it), and as
# versions before that recorded it (a completed operation's ID only). No version records a confirmation with an error.
CONFIRMED_FIELDS = {"status", "operation", "at", "previous", "evidence"}
EARLIER_CONFIRMED_FIELDS = {"status", "operation", "at"}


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
        raise NoRecord(f"No Boat worker run {vm} on this server") from None
    except (OSError, ValueError) as error:
        raise BadRecord(f"{path}: cannot be read: {error}") from None
    if not isinstance(record, dict) or record.get("vm") != vm:
        raise BadRecord(f"{path}: not a run record for {vm}")
    return record


def saved(vm, missing_ok=False, base=None):
    """The run's saved record, read now, for a release that decides from it what is left to do. Raises BadRecord
    when the record cannot be read or is not one this server writes (its state, retirement or deletion is not
    what a step records), since it may hold outcomes, such as a confirmed deletion, that a copy would lose. A
    missing record raises NoRecord, or gives None with `missing_ok` (a start whose first record was never saved)."""
    try:
        record = load(vm, base)
    except NoRecord:
        if missing_ok:
            return None
        raise
    problem = record_problem(record)
    if problem:
        raise BadRecord(f"{run_dir(vm, base) / 'run.json'}: not a run record this server writes: {problem}")
    return record


def _typed(value, kind):
    return isinstance(value, kind) and not isinstance(value, bool)


def record_problem(record):
    """What makes `record` differ from every run record this server writes, or wrote in earlier versions; None
    when it is one of them. A release decides from the record what is left to do, so a part that is missing, of
    another type or contradicts the rest is never read as a step not taken (such as a deletion never requested)."""
    fields = FIELDS if "version" in record else PROVISIONAL
    lifetime = set(LIFETIME) if "version" in record and set(LIFETIME) & set(record) else set()
    if set(record) - set(PARTS) - lifetime != set(fields) or (lifetime and not lifetime <= set(record)):
        return f"its fields are {sorted(record)}"
    for key in fields:
        if not _typed(record[key], FIELDS[key]):
            return f"its {key} is not a {getattr(FIELDS[key], '__name__', 'text or null')}"
    if lifetime:
        settings = record["vm_lifetime"]
        if not isinstance(settings, dict) or set(settings) != set(vm_lifetime.DEFAULTS) or not all(
                _typed(value, int) and value > 0 for value in settings.values()):
            return "its vm_lifetime is not one this server records"
        if settings["renew_before_expiry"] >= settings["extend_by"]:  # A start refuses these (vm_lifetime.resolve).
            return "its vm_lifetime renews no earlier than extend_by, which a start refuses"
        if not _typed(record["archive_after"], (int, float)):
            return "its archive_after is not a number"
    if "version" in record and (record["version"] != 1 or not all(
            0 < record[port] < 65536 for port in ("t3_port", "remote_port"))):
        return "its version or ports are not ones this server writes"
    if not VM_ID.fullmatch(record["vm"]) or record["instance"] != instance_id(record["vm"]):
        return f"its instance {record['instance']!r} is not the run's"
    if record["provider"] not in CLI:
        return f"its provider {record['provider']!r} is not one this server runs"
    state = record["state"]
    if state not in STATES:
        return f"its state {state!r} is not one this server records"
    if state in ("starting", "active"):
        if any(part in record for part in PARTS) or "version" not in record:
            return f"a {state} run has a part only a release records"
        return None
    if not _typed(record.get("ended", ""), str):
        return "the time it ended is not text"
    retirement, deletion = record.get("retirement"), record.get("deletion")
    problem = (retirement_problem(retirement) if "retirement" in record else None) or \
        (deletion_problem(deletion) if "deletion" in record else None)
    if problem:
        return problem
    if state == "deleted" and (retirement is not None or deletion is not None) and not (
            retirement is not None and retirement["status"] == "done" and
            deletion is not None and deletion["status"] == "confirmed"):
        return "it is released, but its retirement is not done or its deletion is not confirmed"
    return None


def retirement_problem(retirement):
    if not isinstance(retirement, dict) or set(retirement) != {"status", "at", "problems"}:
        return "its retirement is not a record this server writes"
    problems = retirement["problems"]
    if retirement["status"] not in ("done", "failed") or not _typed(retirement["at"], str) or \
            not isinstance(problems, list) or not all(_typed(item, str) for item in problems) or \
            (retirement["status"] == "done") != (not problems):
        return "its retirement does not hold a status, time and problems that agree"
    return None


def deletion_problem(deletion):
    """What makes `deletion` differ from every deletion record this server writes, or None. Earlier versions wrote
    no `previous` or `evidence`, and recorded Boat's own status for an operation (such as `requested`), which is
    resumed by that operation's ID."""
    if not isinstance(deletion, dict) or not {"status", "operation", "at"} <= set(deletion) <= DELETION_FIELDS:
        return "its deletion does not hold a status, operation and time"
    status, operation = deletion["status"], deletion["operation"]
    if not _typed(status, str) or not DELETION_STATUS.fullmatch(status):
        return "its deletion status is not one this server records"
    if not (operation is None or (_typed(operation, str) and OPERATION_ID.fullmatch(operation))):
        return "its deletion operation is not a Boat deletion operation"
    previous = deletion.get("previous", [])
    if not _typed(deletion["at"], str) or not _typed(deletion.get("error", ""), str) or \
            not isinstance(previous, list) or \
            not all(_typed(op, str) and OPERATION_ID.fullmatch(op) for op in previous):
        return "its deletion time, error or previous operations are not ones this server records"
    if operation is None and status not in WITHOUT_OPERATION:
        return f"its deletion status {status!r} contradicts its operation"
    if status == "confirmed":
        if not (confirmed(deletion) or earlier_confirmation(deletion)):
            return "its deletion's confirmation does not agree with its operation, or lacks its evidence"
    elif "evidence" in deletion:
        return "its deletion holds confirmation evidence but is not confirmed"
    return None


def confirmed(deletion):
    """Whether `deletion` is a confirmation as this server records it: with the evidence that confirmed it, Boat's
    completed operation (by its ID) or Boat reporting that the VM no longer exists (without one)."""
    return isinstance(deletion, dict) and set(deletion) == CONFIRMED_FIELDS and deletion["status"] == "confirmed" \
        and deletion["evidence"] == ("operation" if deletion["operation"] is not None else "absent")


def earlier_confirmation(deletion):
    """Whether `deletion` is a confirmation as versions before evidence recorded it: status, a Boat operation ID and
    the time, nothing else. Those versions recorded a pending operation in the very same fields, so this shape is
    also what such a record becomes when only its status is changed: it is not proof until Boat reports that
    operation completed (see boat-worker's confirm_deletion)."""
    return isinstance(deletion, dict) and set(deletion) == EARLIER_CONFIRMED_FIELDS and \
        deletion["status"] == "confirmed" and _typed(deletion["operation"], str) and \
        bool(OPERATION_ID.fullmatch(deletion["operation"]))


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


LOCK_TIMEOUT = 10.0  # Seconds a step waits for the run lock before it gives up and says what it did not do.


def _holder(fd):
    try:
        holder = json.loads(os.pread(fd, 4096, 0) or b"null")
        return f"PID {int(holder['pid'])} ({str(holder['purpose'])[:120]})"
    except (OSError, ValueError, TypeError, KeyError):
        return "another process"


@contextlib.contextmanager
def _held(vm, name, what, purpose, base, timeout):
    folder = run_dir(vm, base)
    if not folder.is_dir():
        raise RunError(f"No Boat worker run {vm} on this server")
    fd = os.open(folder / name, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise RunError(f"{purpose} did not happen: {_holder(fd)} has held {what} for "
                                   f"more than {timeout:g} s, so nothing was changed. Retry once it has finished"
                                   ) from None
                time.sleep(0.05)
        try:
            os.ftruncate(fd, 0)
            os.pwrite(fd, json.dumps({"pid": os.getpid(), "purpose": purpose}).encode(), 0)
            yield
        finally:
            os.ftruncate(fd, 0)
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


@contextlib.contextmanager
def run_lock(vm, purpose, base=None, timeout=None):
    """The run's one synchronization point, shared by provider admission and launch, relay start, activation and
    retirement. Whoever holds it sees and changes the run's state without a race: a retirement that has set the
    run's state to ended is seen by every later admission, and every provider admitted earlier has recorded its
    identity, so the retirement finds it. It is held only for short local steps (reading and writing the run's
    files, spawning a process), never across a wait or a remote call. A step that cannot get it within `timeout`
    seconds raises RunError naming the step (`purpose`, which names the run), the holder and that nothing was
    changed."""
    with _held(vm, "run.lock", "the run's lock", purpose, base, LOCK_TIMEOUT if timeout is None else timeout):
        yield


@contextlib.contextmanager
def release_lock(vm, purpose, timeout, base=None):
    """Held by whoever releases the run (`boat-worker stop`, or the rollback of a start that failed) for the whole
    release: its retirement, its VM deletion request and the wait for Boat's answer, and the saving of each outcome.
    So one release at a time decides, from the run's saved record read under this lock, what is left to do, and a
    second release that waits for it then sees its outcome instead of a copy read before it. Unlike the run lock it
    is held across waits and remote calls, so a release waits for it at most `timeout` seconds and then raises
    RunError naming the holder and that nothing was changed. A holder that dies releases it with its process."""
    with _held(vm, "release.lock", "the run's release lock", purpose, base, timeout):
        yield


def ended(vm):
    return f"the Boat worker run {vm} has ended and its VM was released; nothing runs for this provider"


def admit(vm, pid, base=None):
    """Admit provider process `pid` to the run, before it starts anything: under the run lock, the run must be
    active, and the process's identity is recorded, so a retirement that begins afterwards finds it and ends it.
    Returns the run record. Raises RunError, with nothing recorded, when the run is not active or the identity
    cannot be recorded."""
    with run_lock(vm, f"admission of provider process {pid} to run {vm}", base):
        record = load(vm, base)
        if record.get("state") != "active":
            raise RunError(ended(vm))
        try:
            track(vm, pid, base=base)
        except (OSError, RunError) as error:
            track(vm, pid, live=False, base=base)
            raise RunError(f"provider process {pid} of run {vm} could not be recorded, so it starts nothing: "
                           f"{getattr(error, 'strerror', None) or error}") from None
    return record


def track(vm, pid, live=True, base=None):
    """Record (or forget) one provider process of the run, by its incarnation, so ending the run can end it."""
    path = run_dir(vm, base) / "procs" / str(pid)
    if live:
        process = identity(pid)
        if process is None:
            raise RunError(f"process {pid} is not running")
        path.parent.mkdir(mode=0o700, exist_ok=True)
        boat_profile.write(path, json.dumps(process) + "\n")
    else:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def _provider_records(vm, base):
    folder = run_dir(vm, base) / "procs"
    for path in sorted(folder.iterdir()) if folder.is_dir() else []:
        if not path.name.isdigit():
            continue
        try:
            record = json.loads(path.read_text() or "null")
        except (OSError, ValueError):
            record = None
        yield path, record if isinstance(record, dict) and record.get("pid") == int(path.name) else None


def providers(vm, base=None):
    """The run's provider processes still running here, as identities. A record whose process has exited, or whose
    PID another process now holds, is removed. A bare PID is never trusted: see unverified_providers."""
    alive = []
    for path, record in _provider_records(vm, base):
        if record is None:
            continue
        if same_process(record):
            alive.append(record)
        else:
            path.unlink(missing_ok=True)
    return alive


def unverified_providers(vm, base=None):
    """PIDs of bare process records (a PID without its identity) whose PID is in use. Nothing can tell whether that is
    still the provider, so they are reported and never signalled; records of unused PIDs are removed."""
    found = []
    for path, record in _provider_records(vm, base):
        if record is None:
            if identity(int(path.name)) is None:
                path.unlink(missing_ok=True)
            else:
                found.append(int(path.name))
    return found


def signal_process(record, signum):
    """Send `signum` to exactly the incarnation `record` names, through a pidfd: the process is pinned first, then
    checked, so a PID that was reused in between is never signalled. False when that process no longer runs, the
    record is not an identity (a bare PID), or this system has no pidfds."""
    if not isinstance(record, dict) or not isinstance(record.get("pid"), int) or isinstance(record["pid"], bool) \
            or not hasattr(os, "pidfd_open") or not hasattr(signal, "pidfd_send_signal"):
        return False
    try:
        pidfd = os.pidfd_open(record["pid"])
    except OSError:
        return False
    try:
        if not same_process(record):
            return False
        signal.pidfd_send_signal(pidfd, signum)
        return True
    except ProcessLookupError:
        return False
    finally:
        os.close(pidfd)


def boot_id():
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip() or None
    except OSError:
        return None


def identity(pid):
    """One process incarnation: its PID, its start time (clock ticks after boot) and the boot it belongs to. None
    when no such process runs. A PID can be reused; an identity cannot, so only an identity is ever trusted."""
    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 0:
        return None
    try:
        fields = Path(f"/proc/{pid}/stat").read_text()
        fields = fields[fields.rindex(")") + 2:].split()
        start = int(fields[19])
    except (OSError, ValueError, IndexError):
        return None
    if fields[0] in ("Z", "X"):
        return None  # Exited; only its parent has not collected it yet.
    boot = boot_id()
    return {"pid": pid, "start": start, "boot": boot} if boot else None


def same_process(record):
    """Whether the incarnation `record` names (an identity dict) is still running. A bare PID never matches."""
    return (isinstance(record, dict) and isinstance(record.get("pid"), int)
            and identity(record["pid"]) == {"pid": record["pid"], "start": record.get("start"),
                                            "boot": record.get("boot")})


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def timestamp(text):
    """Epoch seconds of a time this server recorded with now()."""
    return datetime.fromisoformat(text).timestamp()


def new_record(vm, provider, model, effort, label, workspace, role=None, base=None, lifetime=None):
    """A starting run's record. With `lifetime` (vm_lifetime.resolve's settings), it also holds them and the VM's
    initial expiry, INITIAL_TTL seconds after `created`, which the run's relay renews."""
    if provider not in CLI:
        raise RunError(f"provider must be one of {', '.join(CLI)}")
    record = {
        "version": 1, "vm": check_vm(vm), "instance": instance_id(vm), "provider": provider, "model": model,
        "effort": effort, "role": role, "label": label, "workspace": str(workspace), "t3_port": t3_port(),
        # The VM port the run's provider processes reach the relay on. One VM serves one run, so a fixed port is
        # free there; it differs from T3's own port so nothing on the VM can mistake it for a T3 server.
        "remote_port": 47000 + int.from_bytes(os.urandom(2), "big") % 10000,
        "secrets_dir": str(secrets_dir(base)), "state": "starting", "created": now(),
    }
    if lifetime is not None:
        record["vm_lifetime"] = dict(lifetime)
        record["archive_after"] = timestamp(record["created"]) + INITIAL_TTL
    return record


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


def instance_owned(record, base=None):
    """Whether this server's T3 settings hold the run's provider instance as boat-worker created it for this run.
    False when there is no instance of that name; raises RunError when there is one that boat-worker did not create
    for this run, which is then never acted on."""
    with boat_profile.state_lock(base):
        path, settings = _settings(base)
        current = settings["providerInstances"].get(record["instance"])
    if current is None:
        return False
    _owned(path, current, record)
    return True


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
    """The VM command that writes standard input to `path` atomically, readable only by the VM user.

    Each copy stages into a staging file of its own (`mktemp`, in the same folder) and publishes it with one
    rename, so concurrent or retried copies of the same file never write into each other's file, and `path` is
    always either its previous content or one whole copy. A copy that fails removes only its own staging file.
    """
    folder, name = os.path.split(path)
    staging = shlex.quote(os.path.join(folder, f".{name}.XXXXXXXXXX"))
    return (f"umask 077; mkdir -p {shlex.quote(folder)} && chmod 700 {shlex.quote(folder)} || exit 1; "
            f"staged=$(mktemp {staging}) || exit 1; "
            """trap 'rm -f "$staged"; exit 1' HUP INT TERM; """
            f'if cat > "$staged" && mv -f "$staged" {shlex.quote(path)}; then staged=; exit 0; fi; '
            'rm -f "$staged"; exit 1')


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


# The GitHub repository forms T3 Boat setup accepts (bin/t3-boat repo_slug): HTTPS or SSH, no credentials.
GITHUB_REPOSITORY = re.compile(r"(?:https://github\.com/|git@github\.com:)([a-z0-9][a-z0-9-]*)/([a-z0-9_.-]+?)(?:\.git)?/?",
                               re.IGNORECASE | re.ASCII)


def canonical_origin(value):
    """The repository identity a worker VM receives: `https://github.com/OWNER/REPO.git`, from a stub origin in
    one of the forms setup accepts. Anything else, such as a URL that carries a user, token, query or fragment, is
    refused, and the refusal never repeats the value, since it may hold a credential."""
    match = GITHUB_REPOSITORY.fullmatch(value) if isinstance(value, str) else None
    if match is None or match[2].lower() in (".", "..", ".git"):
        raise RunError("The project stub's origin is not a GitHub repository URL of the form "
                       "https://github.com/OWNER/REPO.git without credentials, query or fragment (its value is not "
                       "shown, since it may hold a credential). Register the repository again with t3-boat setup")
    return f"https://github.com/{match[1]}/{match[2]}.git"


def mcp_urls(port):
    return {f"http://{host}:{port}/mcp" for host in ("127.0.0.1", "localhost", "[::1]")}


# The credential a provider process on the VM presents to the relay instead of T3's own MCP token. The relay keeps
# the mapping; T3's token never leaves this server.
OPAQUE = re.compile(r"t3b_[A-Za-z0-9_-]{43}")
BEARER = re.compile(r"Bearer ([\x21-\x7e]{1,4096})")


def new_credential():
    return "t3b_" + secrets.token_urlsafe(32)


def rewrite(value, record, credentials):
    """Point every T3 MCP URL in a decoded JSON value at the run's relay on the VM, and swap T3's credential.

    T3 hands a provider process its MCP endpoint and bearer token in a JSON frame (Codex `thread/start`, the
    Claude `mcp_set_servers` request) or an argument. Only a string equal to T3's own `/mcp` URL is changed; other
    shapes of a `url` field are kept. The `Authorization` header of such an MCP server becomes an opaque credential
    of this provider process (`credentials` maps T3's token to it, and the relay maps it back), and any other
    occurrence of a known T3 token is replaced by its opaque credential too, so T3's token never reaches the VM. A
    header that is not a plain `Bearer` token is removed, so the VM gets no T3 credential it cannot use.
    """
    sources = mcp_urls(record["t3_port"])
    relay = f"http://127.0.0.1:{record['remote_port']}/mcp"
    changed = False

    def is_source(item):
        return isinstance(item, str) and item in sources

    def swap_headers(server):
        nonlocal changed
        for key in ("headers", "http_headers"):
            headers = server.get(key)
            if not isinstance(headers, dict):
                continue
            for name in [name for name in headers if isinstance(name, str) and name.lower() == "authorization"]:
                header = headers[name]
                match = BEARER.fullmatch(header) if isinstance(header, str) else None
                if match is None:
                    del headers[name]
                else:
                    token = match.group(1)
                    if not OPAQUE.fullmatch(token):
                        token = credentials.setdefault(token, new_credential())
                    headers[name] = "Bearer " + token
                changed = True

    def walk(node):
        nonlocal changed
        if isinstance(node, dict):
            if is_source(node.get("url")):
                node["url"] = relay
                changed = True
                swap_headers(node)
            for key, item in node.items():
                if is_source(item):
                    node[key] = relay
                    changed = True
                else:
                    walk(item)
        elif isinstance(node, list):
            for index, item in enumerate(node):
                if is_source(item):
                    node[index] = relay
                    changed = True
                else:
                    walk(item)

    def scrub(node):
        """Replace every remaining occurrence of a known T3 token, in any string, key or value, by its opaque
        credential. A key that would then equal another key of the same object fails closed: merging the two would
        change what the frame says, so the frame is refused instead."""
        nonlocal changed
        if isinstance(node, list):
            for index, item in enumerate(node):
                if isinstance(item, str):
                    clean = scrub_text(item, credentials)
                    if clean != item:
                        node[index] = clean
                        changed = True
                else:
                    scrub(item)
        elif isinstance(node, dict):
            items = list(node.items())
            if not any(scrub_text(key, credentials) != key for key, _ in items):
                for key, item in items:
                    if isinstance(item, str):
                        clean = scrub_text(item, credentials)
                        if clean != item:
                            node[key] = clean
                            changed = True
                    else:
                        scrub(item)
                return
            node.clear()
            for key, item in items:
                clean_key = scrub_text(key, credentials)
                if clean_key in node:
                    raise RunError("a frame from T3 holds a T3 credential in an object key that would collide with "
                                   "another key once replaced; it was not passed to the VM")
                if isinstance(item, str):
                    item = scrub_text(item, credentials)
                else:
                    scrub(item)
                node[clean_key] = item
            changed = True

    walk(value)
    if credentials:
        scrub(value)
    return changed


def scrub_text(text, credentials):
    for token, opaque in credentials.items():
        if token in text:
            text = text.replace(token, opaque)
    return text


def scrub_bytes(data, credentials):
    """Replace each known T3 token in raw bytes; every other byte, UTF-8 or not, is kept."""
    for token, opaque in credentials.items():
        data = data.replace(token.encode(), opaque.encode())
    return data


def rewrite_value(value, record, credentials):
    """Rewrite one decoded JSON value, the root included: returns (value, changed). A root string (a frame or
    argument that is one JSON string) is rewritten like any string inside an object or list."""
    if isinstance(value, str):
        out = f"http://127.0.0.1:{record['remote_port']}/mcp" if value in mcp_urls(record["t3_port"]) else value
        out = scrub_text(out, credentials)
        return out, out != value
    return value, rewrite(value, record, credentials)


NOT_JSON = object()


def decode(data):
    """`data` (bytes or text) decoded as JSON, in any encoding JSON allows (UTF-8, -16 or -32), else NOT_JSON."""
    try:
        return json.loads(data)
    except ValueError:  # Includes UnicodeDecodeError.
        return NOT_JSON


def managed_scratch_cwd(cwd):
    """`cwd` when it is exactly one T3-shaped child of this coordinator's managed scratch root, else None.

    T3's root is `<baseDir>/scratch`; in the production image baseDir is `$HOME/.t3`. This is deliberately lexical:
    the VM-side preparation separately proves that the fixed root and selected child do not resolve through a
    symlink. Other paths keep their existing behaviour and are never created here.
    """
    if not isinstance(cwd, str):
        return None
    root = os.path.abspath(os.path.join(home(), ".t3", "scratch"))
    name = os.path.basename(cwd)
    if (not os.path.isabs(cwd) or os.path.normpath(cwd) != cwd or os.path.dirname(cwd) != root
            or not SCRATCH_FOLDER.fullmatch(name) or os.path.join(root, name) != cwd):
        return None
    return cwd


def codex_scratch_cwd(record, line):
    """The managed scratch cwd a Codex workspace-setting request names, or None for every other frame."""
    if record.get("provider") != "codex":
        return None
    value = decode(line)
    if not isinstance(value, dict):
        return None
    method = value.get("method")
    if not isinstance(method, str) or method not in CODEX_CWD_METHODS:
        return None
    params = value.get("params")
    return managed_scratch_cwd(params.get("cwd")) if isinstance(params, dict) else None


_OPEN_SCRATCH_PARENT = r'''import os, sys
root = sys.argv[1]
parts = root.split("/")
if not root.startswith("/") or not parts[1:] or any(p in ("", ".", "..") for p in parts[1:]):
    raise SystemExit(2)
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
if hasattr(os, "O_CLOEXEC"):
    flags |= os.O_CLOEXEC
fd = os.open("/", flags)
try:
    for part in parts[1:]:
        next_fd = os.open(part, flags, dir_fd=fd)
        os.close(fd)
        fd = next_fd
'''

_CREATE_SCRATCH_CHILD = _OPEN_SCRATCH_PARENT + r'''    name = sys.argv[2]
    if "/" in name or name in ("", ".", ".."):
        raise SystemExit(2)
    try:
        os.mkdir(name, 0o700, dir_fd=fd)
    except FileExistsError:
        pass
    child = os.open(name, flags, dir_fd=fd)
    os.close(child)
finally:
    os.close(fd)
'''

_BOOTSTRAP_SCRATCH_ROOT = r'''import os, sys
root = sys.argv[1]
parent, name = os.path.split(root)
parts = parent.split("/")
if not root.startswith("/") or not name or not parts[1:] or any(p in ("", ".", "..") for p in parts[1:]):
    raise SystemExit(2)
flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
if hasattr(os, "O_CLOEXEC"):
    flags |= os.O_CLOEXEC
os.umask(0o022)  # Fixed ancestors created here must be traversable by the worker.
fd = os.open("/", flags)
try:
    for part in parts[1:]:
        try:
            next_fd = os.open(part, flags, dir_fd=fd)
        except FileNotFoundError:
            try:
                os.mkdir(part, 0o755, dir_fd=fd)
            except FileExistsError:
                pass
            next_fd = os.open(part, flags, dir_fd=fd)
        os.close(fd)
        fd = next_fd
    try:
        os.mkdir(name, 0o700, dir_fd=fd)
    except FileExistsError:
        pass
    child = os.open(name, flags, dir_fd=fd)
    try:
        os.fchown(child, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))
        os.fchmod(child, 0o700)
    finally:
        os.close(child)
finally:
    os.close(fd)
'''


def scratch_bootstrap_command():
    """The one privileged bootstrap operation for scratch: prepare the fixed root, never a frame-selected path.

    The helper traverses the fixed path through no-follow directory handles, creating missing ancestors as
    root-owned directories. Only the final scratch directory is assigned to the worker. Existing children and other contents are untouched.
    """
    root = os.path.abspath(os.path.join(home(), ".t3", "scratch"))
    return f"sudo -n python3 -c {shlex.quote(_BOOTSTRAP_SCRATCH_ROOT)} {shlex.quote(root)}"


def scratch_prepare_command(cwd):
    """An unprivileged VM command that creates one already-validated direct scratch child.

    The absolute path is kept: Codex sees the same T3-selected workspace identity on the coordinator and VM. The
    helper opens every existing component with no-follow directory handles before any mutation, then uses mkdirat
    for only the selected direct child. An existing directory and all of its contents are kept; a symlink or any
    non-directory component is refused. It uses no sudo and copies nothing.
    """
    if managed_scratch_cwd(cwd) is None:
        raise RunError("a provider frame did not name one managed T3 scratch workspace")
    root = os.path.dirname(cwd)
    return (f"umask 077; python3 -c {shlex.quote(_CREATE_SCRATCH_CHILD)} {shlex.quote(root)} "
            f"{shlex.quote(os.path.basename(cwd))}")


def prepare_scratch(record, cwd, credentials=None):
    """Synchronously prove `cwd` ready on this run's VM, before its Codex request may be forwarded."""
    try:
        command = scratch_prepare_command(cwd)
        check_clean(command.encode("utf-8", "surrogateescape"), credentials or {},
                    "the scratch preparation command")
        remote(record["vm"], command, timeout=20)
    except (KeyError, OSError, subprocess.SubprocessError, RunError):
        # Do not repeat a provider-supplied path or a Boat answer: either could contain terminal control text or a
        # credential. The caller ends the provider input, so the refused frame and every later one stay local.
        raise RunError("the worker VM could not prepare its T3 scratch workspace; the frame was not passed to "
                       "the provider") from None


def holds_token(value, credentials):
    """Whether a decoded JSON value contains a known T3 token in any string: key, value or the root itself."""
    stack = [value]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            if leaks(node, credentials):
                return True
        elif isinstance(node, dict):
            stack.extend(node.keys())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return False


def check_clean(data, credentials, what):
    """The final check every frame and argument passes before it may reach the VM, whatever the rewriting did:
    `data` (bytes) must hold no known T3 token, neither as bytes nor anywhere once decoded as JSON (escaped
    characters and other JSON encodings included). Raises RunError otherwise; the message never holds the token."""
    if not credentials:
        return
    if any(token.encode() in data for token in credentials):
        clean = False
    else:
        value = decode(data)
        clean = value is NOT_JSON or not holds_token(value, credentials)
    if not clean:
        raise RunError(f"{what} from T3 still held a T3 credential after rewriting; it was not passed to the VM")


def leaks(text, credentials):
    return any(token in text for token in credentials)


def carries(data, credentials):
    """Whether `data` (bytes) may name T3's MCP endpoint or contain a known T3 token, so it must be decoded. Any
    JSON escape counts too, since an escaped character can spell either in a form no byte search finds."""
    return b"mcp" in data or b"\\" in data or any(token.encode() in data for token in credentials)


def rewrite_line(line, record, credentials):
    """One newline-delimited frame from T3 to the provider, rewritten when it names T3's MCP endpoint or holds a
    known T3 token, else returned as the very same bytes. Every frame, rewritten or not, then passes check_clean.
    Raises RunError, so the frame is never sent, when a T3 token would still reach the VM."""
    out = line
    try:
        if carries(line, credentials):
            value = decode(line)
            if value is NOT_JSON:
                out = scrub_bytes(line, credentials)  # Not JSON: never pass a known token on as it is.
            else:
                value, changed = rewrite_value(value, record, credentials)
                if changed:
                    out = json.dumps(value, separators=(",", ":")).encode() + (b"\n" if line.endswith(b"\n") else b"")
        check_clean(out, credentials, "a frame")
    except RecursionError:
        raise RunError("a frame from T3 is nested too deeply to be checked; it was not passed to the VM") from None
    return out


def rewrite_arg(arg, record, credentials):
    """One provider argument, rewritten like a frame and passed through the same final check; raises RunError
    rather than pass a T3 token to the VM. There is no shortcut: every argument, T3's own MCP URL included, leaves
    only through the final check, and exactly what was checked is returned."""
    out = arg
    try:
        if carries(arg.encode("utf-8", "surrogateescape"), credentials):
            value = decode(arg)
            if value is NOT_JSON:
                out, _ = rewrite_value(arg, record, credentials)  # Plain text: T3's URL, or text holding a token.
            else:
                value, changed = rewrite_value(value, record, credentials)
                if changed:
                    out = json.dumps(value, separators=(",", ":"))
        out = scrub_text(out, credentials)
        check_clean(out.encode("utf-8", "surrogateescape"), credentials, "an argument")
    except RecursionError:
        raise RunError("an argument from T3 is nested too deeply to be checked; it was not passed to the VM") from None
    return out


def forward_frames(lines, write, record, credentials, before_write=None, before_frame=None):
    """Pass T3's frames (`lines`, bytes each) to the VM process through `write`. Each frame is rewritten and passes
    the final check before either callback; `before_frame()` may prepare exactly the cwd in those checked bytes,
    and `before_write()` registers new credentials with the relay before the same bytes are written. A frame that
    cannot be made credential-free raises RunError before either side effect or any write, and nothing after it is
    read or written."""
    for line in lines:
        out = rewrite_line(line, record, credentials)
        if before_frame is not None:
            before_frame(out)
        if before_write is not None:
            before_write()
        write(out)


def provider_command(record, args, cwd, environ):
    """The VM command for one provider process: same working folder as here, same arguments."""
    passed = " ".join(f"{name}={shlex.quote(environ[name])}" for name in PASSED_ENV
                      if SAFE_VALUE.fullmatch(environ.get(name, "")))
    folder = shlex.quote(cwd)
    if managed_scratch_cwd(cwd) is not None:
        location = f"cd {folder} 2>/dev/null || exit 1; "
    else:
        location = f'mkdir -p {folder} 2>/dev/null; cd {folder} 2>/dev/null || cd "$HOME"; '
    return (f'export PATH="$HOME/.local/bin:$PATH"; umask 077; {location}'
            f'exec {"env " + passed + " " if passed else ""}'
            f"{CLI[record['provider']]} {shlex.join(args)}")
