#!/usr/bin/env python3
"""A deterministic team lead for the end-to-end test (test harness only; NOT an AI).

It is the coordinator's `claudeAgent` binary and speaks just enough Claude Code stream-json for T3. A user turn
holding `SCRIPT:` followed by JSON drives it. `{"launch_scratch": {title, message}}` calls T3's native
`t3_thread_launch` once, so the main E2E scenario can run from a real generated scratch parent. For each worker it
runs `boat-worker start ARGS` from the bound project stub the script names, exactly as a lead does when its own
thread is in a no-project scratch folder, reads the
printed `Delegation target:`, and calls T3's native `delegate_task` with that target over the t3-code MCP endpoint
T3 gave it. `{"delegate": [{title,
target, task}, ...]}` delegates once more to a target a worker printed earlier (a second child of the same
provider instance). `{"stop": [VM, ...]}` runs `boat-worker stop VM`. Other turns (such as T3 waking the lead with a child's result) are acknowledged.
"""
import json
import os
import subprocess
import sys
import threading
import time
import urllib.request
import uuid

LOG = os.environ.get("STUB_LEAD_LOG", "/tmp/nwt-stub-lead.log")


def log(*parts):
    """Append one line in one write, so a reader of the log sees each line whole or not yet at all."""
    line = (time.strftime("%H:%M:%S ") + " ".join(str(p) for p in parts) + "\n").encode()
    fd = os.open(LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def out(value):
    sys.stdout.write(json.dumps(value) + "\n")
    sys.stdout.flush()


def arg(argv, name):
    for index, value in enumerate(argv):
        if value == name and index + 1 < len(argv):
            return argv[index + 1]
        if value.startswith(name + "="):
            return value.split("=", 1)[1]
    return None


class Mcp:
    def __init__(self, url, headers):
        self.url, self.headers, self.session, self.count = url, dict(headers), None, 0
        self.lock = threading.Lock()

    def rpc(self, method, params=None, notify=False):
        with self.lock:
            body = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
            if not notify:
                self.count += 1
                body["id"] = self.count
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream", **self.headers}
        if self.session:
            headers["Mcp-Session-Id"] = self.session
        request = urllib.request.Request(self.url, data=json.dumps(body).encode(), headers=headers, method="POST")
        with urllib.request.urlopen(request, timeout=300) as response:
            self.session = response.headers.get("Mcp-Session-Id") or self.session
            raw = response.read().decode()
        if notify:
            return None
        if raw.lstrip().startswith("{"):
            return json.loads(raw)
        for line in raw.splitlines():
            if line.startswith("data:"):
                message = json.loads(line[5:])
                if message.get("id") == body["id"]:
                    return message
        raise RuntimeError("no MCP response")

    def call(self, name, arguments):
        if self.session is None:
            self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                    "clientInfo": {"name": "stub-lead", "version": "0"}})
            self.rpc("notifications/initialized", notify=True)
        return self.rpc("tools/call", {"name": name, "arguments": arguments})


def start_worker(spec):
    result = subprocess.run(["boat-worker", "start", *spec.get("start", [])], capture_output=True, text=True,
                            timeout=900, cwd=spec.get("cwd"))
    lines = result.stdout.splitlines()
    target = next((json.loads(line[19:]) for line in lines if line.startswith("Delegation target: ")), None)
    vm = next((line.split(": ", 1)[1] for line in lines if line.startswith("Boat ID: ")), None)
    log("boat-worker start", spec.get("title"), "vm", vm, "exit", result.returncode)
    return {"title": spec.get("title"), "vm": vm, "target": target, "exit": result.returncode,
            "stdout": result.stdout[-1500:], "stderr": result.stderr[-1500:]}


def stop_worker(vm):
    result = subprocess.run(["boat-worker", "stop", vm], capture_output=True, text=True, timeout=300)
    warnings = [line for line in result.stderr.splitlines() if line.startswith("Warning:")]
    for line in warnings:
        log("stop-warning", vm, line[:600])
    log("boat-worker stop", vm, "exit", result.returncode, "warnings", len(warnings))
    return {"exit": result.returncode, "stdout": result.stdout[-1500:], "stderr": result.stderr[-1500:]}


def main():
    argv = sys.argv[1:]
    if "--version" in argv or "-v" in argv:
        print("2.1.332 (Claude Code)")
        return
    if "stream-json" not in argv:
        if argv[:2] == ["auth", "status"]:
            print(json.dumps({"loggedIn": True, "authMethod": "stub"}))
        return
    session = arg(argv, "--session-id") or arg(argv, "--resume") or str(uuid.uuid4())
    model = arg(argv, "--model") or "stub-lead"
    mcp = None
    turns = 0

    def assistant(content):
        out({"type": "assistant", "message": {"id": "msg_" + uuid.uuid4().hex[:20], "type": "message",
             "role": "assistant", "model": model, "content": content, "stop_reason": None, "stop_sequence": None,
             "usage": {"input_tokens": 1, "output_tokens": 1}}, "parent_tool_use_id": None, "session_id": session,
             "uuid": str(uuid.uuid4())})

    def tool(name, arguments, run):
        tool_id = "toolu_" + uuid.uuid4().hex[:20]
        assistant([{"type": "tool_use", "id": tool_id, "name": name, "input": arguments}])
        try:
            payload = run()
        except Exception as error:  # Reported, not hidden.
            payload = {"error": repr(error)}
        out({"type": "user", "message": {"role": "user", "content": [{"type": "tool_result", "tool_use_id": tool_id,
             "content": json.dumps(payload)[:6000]}]}, "parent_tool_use_id": None, "session_id": session,
             "uuid": str(uuid.uuid4())})
        return payload

    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        kind = message.get("type")
        if kind == "control_request":
            subtype = message.get("request", {}).get("subtype")
            response = {}
            if subtype == "initialize":
                response = {"commands": [], "agents": [], "output_style": "default",
                            "available_output_styles": ["default"],
                            "models": [{"value": model, "displayName": "Stub lead", "description": "stub"}],
                            "account": {"tokenSource": "none", "apiKeySource": "none"}, "pid": os.getpid()}
            elif subtype == "mcp_set_servers":
                server = (message["request"].get("servers") or {}).get("t3-code")
                if server and server.get("url"):
                    mcp = Mcp(server["url"], server.get("headers", {}))
                response = {"added": list((message["request"].get("servers") or {})), "removed": [], "errors": {}}
            elif subtype == "mcp_status":
                response = {"mcpServers": [{"name": "t3-code", "status": "connected"}]}
            out({"type": "control_response", "response": {"subtype": "success", "request_id": message.get("request_id"),
                 "response": response}})
            continue
        if kind != "user":
            continue
        started = time.time()
        content = message.get("message", {}).get("content")
        text = content if isinstance(content, str) else "\n".join(
            c.get("text", "") for c in (content or []) if isinstance(c, dict) and c.get("type") == "text")
        out({"type": "system", "subtype": "init", "cwd": os.getcwd(), "session_id": session,
             "tools": ["Bash", "mcp__t3-code__delegate_task", "mcp__t3-code__t3_thread_launch"],
             "mcp_servers": [{"name": "t3-code", "status": "connected"}],
             "model": model, "permissionMode": "default", "slash_commands": [], "apiKeySource": "none",
             "claude_code_version": "2.1.332", "output_style": "default", "agents": [], "skills": [], "plugins": [],
             "uuid": str(uuid.uuid4())})
        summary = []
        if "SCRIPT:" in text and mcp is not None:
            script = json.loads(text.split("SCRIPT:", 1)[1].strip())
            launch = script.get("launch_scratch")
            if launch is not None:
                arguments = {"scratch": True, "title": launch["title"], "message": launch["message"],
                             "clientRequestId": launch.get("clientRequestId", "stub-scratch-parent")}
                response = {}

                def launch_thread(a=arguments):
                    response["message"] = mcp.call("t3_thread_launch", a)
                    return response["message"].get("result")

                payload = tool("mcp__t3-code__t3_thread_launch", arguments, launch_thread)
                logged = response.get("message", {"stubException": (payload or {}).get("error")})
                log("t3_thread_launch", json.dumps(logged, separators=(",", ":"), sort_keys=True))
                summary.append("scratch parent launched")
            for vm in script.get("stop", []):
                result = tool("Bash", {"command": f"boat-worker stop {vm}"}, lambda vm=vm: stop_worker(vm))
                summary.append(f"boat-worker stop {vm}: exit {result.get('exit')}")
            workers = script.get("workers", [])
            started_workers = [None] * len(workers)

            def launch(index):
                started_workers[index] = start_worker(workers[index])

            threads = [threading.Thread(target=launch, args=(i,)) for i in range(len(workers))]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join()
            for spec, run in zip(workers, started_workers):
                tool("Bash", {"command": "boat-worker start " + " ".join(spec.get("start", []))}, lambda run=run: run)
                if not run["target"]:
                    summary.append(f"{spec['title']}: start failed")
                    continue
                target = dict(run["target"])
                if spec.get("unknown_instance"):  # Forced-failure mode: an instance T3 does not have.
                    target["providerInstanceId"] = "boat-bx_nwtunknown"
                arguments = {"task": spec["task"], "title": spec["title"], "mode": "async", "target": target,
                             "clientRequestId": "stub-" + spec["title"]}
                response = {}

                def delegate(a=arguments):
                    response["message"] = mcp.call("delegate_task", a)
                    return response["message"].get("result")

                payload = tool("mcp__t3-code__delegate_task", arguments, delegate)
                # T3's whole JSON-RPC response, on one line, for checks.py to parse (never cut short).
                logged = response.get("message", {"stubException": (payload or {}).get("error")})
                log("delegate_task", spec["title"], json.dumps(logged, separators=(",", ":"), sort_keys=True))
                summary.append(f"{spec['title']}: VM {run['vm']} target {json.dumps(run['target'])}")
            for spec in script.get("delegate", []):
                arguments = {"task": spec["task"], "title": spec["title"], "mode": "async", "target": spec["target"],
                             "clientRequestId": "stub-" + spec["title"]}
                response = {}

                def delegate(a=arguments):
                    response["message"] = mcp.call("delegate_task", a)
                    return response["message"].get("result")

                payload = tool("mcp__t3-code__delegate_task", arguments, delegate)
                logged = response.get("message", {"stubException": (payload or {}).get("error")})
                log("delegate_task", spec["title"], json.dumps(logged, separators=(",", ":"), sort_keys=True))
                summary.append(f"{spec['title']}: delegated to {spec['target'].get('providerInstanceId')}")
        else:
            # Never echo the turn: the row check must see only what an assistant itself wrote.
            summary.append("received turn %d" % turns)
        reply = "[stub lead] " + "; ".join(summary)
        assistant([{"type": "text", "text": reply}])
        out({"type": "result", "subtype": "success", "is_error": False, "duration_ms": int((time.time() - started) * 1000),
             "duration_api_ms": 0, "num_turns": 1, "result": reply, "stop_reason": "end_turn", "session_id": session,
             "total_cost_usd": 0, "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0,
             "cache_creation_input_tokens": 0}, "modelUsage": {}, "permission_denials": [], "uuid": str(uuid.uuid4())})
        turns += 1


if __name__ == "__main__":
    main()
