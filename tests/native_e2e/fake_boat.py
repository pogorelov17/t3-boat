#!/usr/bin/env python3
"""The Boat CLI double inside the coordinator container (test harness only). See vm_agent.py."""
import array
import json
import os
import socket
import sys
import threading

AGENT = os.environ.get("BOAT_SIM_SOCKET", "/opt/nwt/sock/agent.sock")


def connect(request, fds=()):
    sock = socket.socket(socket.AF_UNIX)
    sock.connect(AGENT)
    data = json.dumps(request).encode() + b"\n"
    if fds:
        sock.sendmsg([data], [(socket.SOL_SOCKET, socket.SCM_RIGHTS, array.array("i", fds))])
    else:
        sock.sendall(data)
    return sock


def answer(sock):
    return json.loads(sock.makefile("rb").readline() or b"{}")


def pipe(a, b):
    try:
        while data := a.recv(65536):
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s in (a, b):
            try:
                s.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


def option(args, name):
    return args[args.index(name) + 1] if name in args else None


def main(args):
    with open(os.environ.get("BOAT_SIM_CALLS", "/tmp/nwt-boat-calls"), "a") as log:
        log.write(json.dumps(args[:2]) + "\n")
    command = args[0]
    if command == "new":
        vm = answer(connect({"op": "new"}))["id"]
        print(json.dumps({"event": "created", "id": vm}))
        print(json.dumps({"event": "ready", "id": vm}), flush=True)
        return 0
    if command == "ssh":
        sock = connect({"op": "exec", "vm": args[1], "command": args[2]}, [0, 1, 2])
        return answer(sock).get("status", 255)
    if command == "forward":
        # The real Boat CLI with --reverse: --local listens inside the sandbox, --remote is this machine's port.
        if "--reverse" not in args:
            return 2
        vm, vm_port, local = args[1], option(args, "--local"), int(option(args, "--remote"))
        sock = connect({"op": "forward", "vm": vm, "remote": vm_port})
        line = b""
        while not line.endswith(b"\n"):
            byte = sock.recv(1)
            if not byte:
                return 1
            line += byte
        if not json.loads(line).get("ok"):
            return 1
        print(json.dumps({"direction": "reverse", "event": "forward", "id": vm, "localAddress": "127.0.0.1",
                          "localPort": local, "sandboxAddress": "127.0.0.1", "sandboxPort": int(vm_port)}), flush=True)
        while True:
            fds = array.array("i")
            message, ancillary, _, _ = sock.recvmsg(1, socket.CMSG_SPACE(fds.itemsize))
            if not message:
                return 1
            for level, kind, data in ancillary:
                fds.frombytes(data[:fds.itemsize])
            client = socket.socket(fileno=fds[0])
            upstream = socket.create_connection(("127.0.0.1", local))
            threading.Thread(target=pipe, args=(client, upstream), daemon=True).start()
            threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
    if command == "delete":
        vm = args[2]
        answer(connect({"op": "delete", "vm": vm}))
        if "--json" in args:
            print(json.dumps({"operation": {"id": "bdop_sim" + vm[6:], "targetId": vm, "kind": "sandbox",
                                            "status": "completed"}}))
        return 0
    if command == "deletion":
        print(json.dumps({"operation": {"id": args[2], "targetId": "bx_sim" + args[2][8:], "kind": "sandbox",
                                        "status": "completed"}}))
        return 0
    if command == "list":
        vms = answer(connect({"op": "list"}))["vms"]
        print(json.dumps({"sandboxes": [{"id": vm, "name": vm} for vm in vms]}))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
