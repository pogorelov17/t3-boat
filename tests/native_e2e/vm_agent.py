#!/usr/bin/env python3
"""Simulated Boat VMs for the native worker end-to-end test (test harness only, never shipped).

Runs on the test host, outside the coordinator container, from the shell that holds the provider logins. Each
simulated VM is a folder with its own HOME, CODEX_HOME and CLAUDE_CONFIG_DIR, so the host's own instruction files
are never read or changed by a worker. The coordinator's double of the Boat CLI (fake_boat.py) reaches it through
one Unix socket shared with the container:

- exec: the client passes its stdin, stdout and stderr descriptors (SCM_RIGHTS); the command runs with them as a
  provider process would over `boat ssh`, and its exit status is returned. A closed client kills the command.
- forward: listens on the VM's (here: the host's) loopback port and passes each accepted connection back to the
  client, which connects it to the coordinator-side port, as `boat forward --reverse` does.
- new / delete / list: VM lifecycle. A deleted VM refuses every later operation and its processes are killed.
- crash: the VM's processes are killed while the VM stays (an unexpected provider exit, not a release); sent by
  run.sh directly, never by the Boat CLI double.

Provider authentication: Codex uses the host login through a link to its auth.json (no copy); Claude uses the
CLAUDE_CODE_OAUTH_TOKEN of the shell that started this agent. Nothing here logs a value or a command line.
"""
import array
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

ROOT = Path(sys.argv[2] if len(sys.argv) > 2 else "/tmp/nwt-vms")
LOG = ROOT / "agent.log"
lock = threading.Lock()
processes = {}  # vm -> set of Popen


def log(message):
    with lock, open(LOG, "a") as handle:
        handle.write(time.strftime("%H:%M:%S ") + message + "\n")


def vm_home(vm):
    return ROOT / vm / "home"


def prepare(vm):
    home = vm_home(vm)
    (home / ".codex").mkdir(parents=True, exist_ok=True)
    (home / ".claude").mkdir(parents=True, exist_ok=True)
    auth = Path.home() / ".codex/auth.json"
    link = home / ".codex/auth.json"
    if auth.exists() and not link.exists():
        link.symlink_to(auth)
    (ROOT / vm / "alive").touch()


def alive(vm):
    return (ROOT / vm / "alive").exists() and not (ROOT / vm / "gone").exists()


def environment(vm):
    home = vm_home(vm)
    env = {"HOME": str(home), "CODEX_HOME": str(home / ".codex"), "CLAUDE_CONFIG_DIR": str(home / ".claude"),
           "PATH": f"{home}/.local/bin:/usr/local/bin:/usr/bin:/bin", "LANG": "C.UTF-8", "USER": os.environ["USER"],
           "BOAT_SIM_VM": vm}
    if os.environ.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env["CLAUDE_CODE_OAUTH_TOKEN"] = os.environ["CLAUDE_CODE_OAUTH_TOKEN"]
    return env


def receive(conn):
    fds = array.array("i")
    message, ancillary, _, _ = conn.recvmsg(65536, socket.CMSG_SPACE(3 * fds.itemsize))
    for level, kind, data in ancillary:
        if level == socket.SOL_SOCKET and kind == socket.SCM_RIGHTS:
            fds.frombytes(data[:len(data) - (len(data) % fds.itemsize)])
    return json.loads(message.split(b"\n", 1)[0]), list(fds)


def reply(conn, value):
    conn.sendall(json.dumps(value).encode() + b"\n")


def do_exec(conn, request, fds):
    vm = request["vm"]
    if not alive(vm):
        reply(conn, {"status": 255})
        return
    process = subprocess.Popen(["sh", "-c", request["command"]], stdin=fds[0], stdout=fds[1], stderr=fds[2],
                               env=environment(vm), cwd=str(vm_home(vm)), start_new_session=True)
    for fd in fds:
        os.close(fd)
    with lock:
        processes.setdefault(vm, set()).add(process)
    log(f"{vm} exec pid={process.pid}")

    def watch():  # The client went away (T3 stopped the provider): stop the command too.
        try:
            conn.recv(1)
        except OSError:
            pass
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGTERM)

    threading.Thread(target=watch, daemon=True).start()
    status = process.wait()
    with lock:
        processes[vm].discard(process)
    log(f"{vm} exec pid={process.pid} exit={status}")
    try:
        reply(conn, {"status": status if status >= 0 else 128 - status})
    except OSError:
        pass


def do_forward(conn, request):
    vm, port = request["vm"], int(request["remote"])
    if not alive(vm):
        reply(conn, {"ok": False})
        return
    server = socket.socket()
    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    try:
        server.bind(("127.0.0.1", port))
    except OSError:
        reply(conn, {"ok": False, "error": "address in use"})
        log(f"{vm} forward {port} refused: address in use")
        return
    server.listen(64)
    server.settimeout(1)
    reply(conn, {"ok": True})
    log(f"{vm} reverse forward on host 127.0.0.1:{port}")
    try:
        while alive(vm):
            try:
                client, _ = server.accept()
            except socket.timeout:
                continue
            conn.sendmsg([b"c"], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", [client.fileno()]))])
            client.close()
    except OSError:
        pass
    finally:
        server.close()
        log(f"{vm} reverse forward on {port} closed")


def handle(conn):
    with conn:
        request, fds = receive(conn)
        op = request.get("op")
        if op == "exec":
            do_exec(conn, request, fds)
        elif op == "forward":
            do_forward(conn, request)
        elif op == "new":
            vm = "bx_sim" + os.urandom(4).hex()
            prepare(vm)
            log(f"{vm} created")
            reply(conn, {"id": vm})
        elif op == "crash":
            vm = request["vm"]
            with lock:
                running = list(processes.get(vm, ()))
            for process in running:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            log(f"{vm} crashed ({len(running)} processes killed)")
            reply(conn, {"killed": len(running)})
        elif op == "delete":
            vm = request["vm"]
            (ROOT / vm).mkdir(parents=True, exist_ok=True)
            (ROOT / vm / "gone").touch()
            with lock:
                running = list(processes.get(vm, ()))
            for process in running:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            log(f"{vm} deleted ({len(running)} processes killed)")
            reply(conn, {"ok": True})
        elif op == "list":
            reply(conn, {"vms": sorted(p.name for p in ROOT.glob("bx_*") if alive(p.name))})


def main():
    socket_path = sys.argv[1]
    ROOT.mkdir(parents=True, exist_ok=True)
    Path(socket_path).unlink(missing_ok=True)
    server = socket.socket(socket.AF_UNIX)
    server.bind(socket_path)
    os.chmod(socket_path, 0o666)  # The container's user differs from the host's; the folder is private to the test.
    server.listen(64)
    log("agent ready")
    while True:
        conn, _ = server.accept()
        threading.Thread(target=handle, args=(conn,), daemon=True).start()


if __name__ == "__main__":
    main()
