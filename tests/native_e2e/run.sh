#!/usr/bin/env bash
# End-to-end check of native worker runs against the real T3 0.1.11 and real Codex and Claude CLIs.
#
# Simulated: the Boat VMs (folders on this host served by vm_agent.py, reached through fake_boat.py instead of
# Boat's API and SSH) and the team lead (stub_lead.py, deterministic). Real: the coordinator T3 0.1.11 in its own
# container without any provider CLI or login, T3 Boat's boat-worker, boat-provider and relay, T3's provider
# discovery, delegate_task, request_secret and UI, and the codex and claude processes, which run on the host
# with its logins. Requirements: docker, google-chrome, node, a logged-in codex and claude on this host.
#
# usage: tests/native_e2e/run.sh [EVIDENCE_DIR]
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
REPO=$(cd "$HERE/../.." && pwd)
E=${1:-/tmp/nwt}
T3_RUNTIME=${T3_RUNTIME:-$HOME/.t3/runtime/versions/0.1.11}
PORT=${NWT_PORT:-3892}
CODEX_MODEL=${NWT_CODEX_MODEL:-gpt-6.2-astra}
CLAUDE_MODEL=${NWT_CLAUDE_MODEL:-claude-sonnet-5-5}
STUB=/tmp/nwt-coord/home/projects/sample/repo
export NWT_CHROME_PROFILE=$E/chrome T3_RUNTIME

umask 077
rm -rf /tmp/nwt-coord  # The simulated VMs' copies of coordinator paths, on this host.
rm -rf "$E" && mkdir -p "$E/sock" "$E/vms" "$E/evidence" && chmod 777 "$E/sock"
log() { printf '%s %s\n' "$(date +%T)" "$*" | tee -a "$E/evidence/run.log"; }
in_coord() { docker exec -w "$STUB" nwt-coord "$@"; }
wait_for() { # seconds description command...
  local deadline=$((SECONDS + $1)) what=$2; shift 2
  until "$@" >/dev/null 2>&1; do
    ((SECONDS < deadline)) || { log "TIMEOUT waiting for $what"; return 1; }
    sleep 3
  done
}
ui() { (cd "$HERE" && timeout 300 node ui.mjs "$@") | tee -a "$E/evidence/ui.log"; }
url() { python3 -c 'import sys, urllib.parse; print(f"http://127.0.0.1:{sys.argv[1]}/{sys.argv[2]}/" + urllib.parse.quote(sys.argv[3], safe=""))' "$PORT" "$ENVIRONMENT" "$1"; }
cleanup() {
  docker rm -f nwt-coord >/dev/null 2>&1 || true
  [[ -f $E/agent.pid ]] && kill "$(cat "$E/agent.pid")" 2>/dev/null || true
  rm -f "$E/pair-url" "$E"/dummy-*
}
trap cleanup EXIT

log "build coordinator image"
docker build -q -t nwt-coord:1 "$HERE" >/dev/null
log "start simulated Boat VMs"
python3 "$HERE/vm_agent.py" "$E/sock/agent.sock" "$E/vms" >"$E/agent.out" 2>&1 &
echo $! >"$E/agent.pid"
start_coordinator() {
  docker run -d --name nwt-coord -p "127.0.0.1:$PORT:3773" \
    -v "$T3_RUNTIME:/opt/t3:ro" -v "$(readlink -f "$(command -v node)"):/opt/node/node:ro" \
    -v "$REPO:/opt/t3-boat:ro" -v "$HERE:/opt/nwt/harness:ro" -v "$E/sock:/opt/nwt/sock" \
    nwt-coord:1 >/dev/null
  wait_for 90 "coordinator T3" curl -fs "http://127.0.0.1:$PORT/.well-known/t3/environment"
}
docker rm -f nwt-coord >/dev/null 2>&1 || true
start_coordinator
ENVIRONMENT=$(curl -fs "http://127.0.0.1:$PORT/.well-known/t3/environment" | python3 -c 'import json,sys; print(json.load(sys.stdin)["environmentId"])')
in_coord t3 project add --title repo "$STUB" >/dev/null
in_coord t3 auth pairing create --ttl 10m --base-url "http://127.0.0.1:$PORT" --json |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["pairUrl"], end="")' >"$E/pair-url"
ui pair "$E/pair-url"

log "scenario 1: the lead starts a Codex and a Claude worker in parallel and delegates to each"
cat >"$E/task.txt" <<'TASK'
Automated T3 Boat end-to-end test with a FAKE dummy value only. Do exactly the steps below and nothing else. Do not start, spawn or delegate to any agent.
1. Call the T3 Code MCP tool `request_secret` exactly once with label='E2E dummy value (not a real secret)', reason='End-to-end test: a human types a dummy value; it is not used for anything', placeholder='FAKE-ONLY', delivery='file', clientRequestId='e2e-secret', timeoutMs=1800000.
2. If the result gives a file path, run exactly one shell command that never prints the value, with PATH replaced by that path: f='PATH'; printf 'vm=%s pwd=%s bytes=%s sha256_16=%s\n' "$BOAT_SIM_VM" "$PWD" "$(wc -c < "$f")" "$(sha256sum < "$f" | cut -c1-16)"
3. Reply with exactly one line: E2E_DONE status=<returned status> <the printed vm=... line, or the shell error>. Never print the secret value.
TASK
python3 - "$E" "$CODEX_MODEL" "$CLAUDE_MODEL" <<'PY'
import json, sys
e, codex, claude = sys.argv[1:]
task = open(e + "/task.txt").read()
script = {"workers": [
    {"title": "e2e-codex-worker", "start": ["--provider", "codex", "--model", codex, "--effort", "low"], "task": task},
    {"title": "e2e-claude-worker", "start": ["--provider", "claude", "--model", claude, "--effort", "low"], "task": task}]}
open(e + "/prompt-start.txt", "w").write("Stub lead: start two native workers in parallel and delegate.\nSCRIPT:\n" + json.dumps(script))
PY
docker cp "$E/prompt-start.txt" nwt-coord:/tmp/nwt-coord/prompt-start.txt
PARENT=$(in_coord sh -c 't3 thread start --provider claudeAgent --model stub-lead --json . - < /tmp/nwt-coord/prompt-start.txt' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["threadId"])')
log "parent thread $PARENT"
two_delegations() { [[ $(in_coord grep -c '^.* delegate_task ' /tmp/nwt-coord/stub-lead.log) == 2 ]]; }
wait_for 600 "two delegations" two_delegations
in_coord cat /tmp/nwt-coord/stub-lead.log >"$E/evidence/stub-lead.log"
CHILDREN=$(python3 - "$E/evidence/stub-lead.log" <<'PY'
import re, sys
text = open(sys.argv[1]).read()
for title in ("e2e-codex-worker", "e2e-claude-worker"):
    line = next(l for l in text.splitlines() if f"delegate_task {title} " in l)
    print(title, re.search(r'childThreadId\\"?:\\"?([^"\\]+)', line).group(1))
PY
)
log "children: $(tr '\n' ' ' <<<"$CHILDREN")"
in_coord boat-worker list | tee "$E/evidence/runs-after-start.txt"
VMS=$(awk '$2 == "active" {print $1}' "$E/evidence/runs-after-start.txt")
[[ $(wc -w <<<"$VMS") == 2 ]] || { log "expected two active runs"; exit 1; }
ui shot "$(url "$PARENT")" "$E/evidence/01-parent-rows.png" "e2e-claude-worker"
i=0
while read -r title child; do
  i=$((i + 1))
  value="FAKE-${title}-$(head -c 6 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  printf '%s' "$value" >"$E/dummy-$title"
  printf '%s %s\n' "$title" "$(printf '%s' "$value" | sha256sum | cut -c1-16)" >>"$E/evidence/expected-sha256_16.txt"
  ui answer "$(url "$child")" "FAKE-ONLY" "$E/dummy-$title" "$E/evidence/02-$i-$title-secret-saved.png"
done <<<"$CHILDREN"
done_child() { in_coord t3 thread show "$1" | grep -q 'E2E_DONE'; }
while read -r title child; do
  wait_for 600 "$title result" done_child "$child"
  in_coord t3 thread show "$child" >"$E/evidence/thread-$title.txt"
  grep -h 'E2E_DONE' "$E/evidence/thread-$title.txt" | tail -1 | tee -a "$E/evidence/results.txt"
done <<<"$CHILDREN"
for vm in $VMS; do in_coord sh -c "cat \$HOME/.t3-boat/runs/$vm/relay.log" >"$E/evidence/relay-$vm.log"; done
cp "$E/vms/agent.log" "$E/evidence/vm-agent.log"
in_coord sh -c 'cat $HOME/.t3/userdata/settings.json' | python3 -c '
import json, sys
s = json.load(sys.stdin)
print(json.dumps({"defaultModelSelection": s.get("defaultModelSelection"), "providerInstances": {
    k: {f: v.get(f) for f in ("driver", "enabled", "displayName", "config")} for k, v in s["providerInstances"].items()}}, indent=1))
' >"$E/evidence/settings-while-running.json"
ui row "$(url "$PARENT")" "e2e-codex-worker" "$E/evidence/03-row-codex-running.png" "E2E_DONE"

log "scenario 2: the lead releases both workers; rows and transcripts stay"
python3 -c 'import json, sys; print("Stub lead: release both workers.\nSCRIPT:\n" + json.dumps({"stop": sys.argv[2].split()}), end="")' \
  "$E" "$VMS" >"$E/prompt-stop.txt"
docker cp "$E/prompt-stop.txt" nwt-coord:/tmp/nwt-coord/prompt-stop.txt
in_coord sh -c "t3 thread send '$PARENT' - < /tmp/nwt-coord/prompt-stop.txt" >/dev/null
released() { [[ -z $(in_coord boat-worker list | awk '$2 != "deleted"') ]]; }
wait_for 300 "both runs released" released
in_coord boat-worker list | tee "$E/evidence/runs-after-stop.txt"
for vm in $VMS; do test -e "$E/vms/$vm/gone"; done
# Each run used exactly one reverse forward, never a second one competing for its VM port.
for vm in $VMS; do
  [[ $(in_coord sh -c "grep -c 'reverse forward started' \$HOME/.t3-boat/runs/$vm/relay.log") == 1 ]]
done
! grep -q 'address in use' "$E/vms/agent.log"
# Releasing a run ends its provider processes before the VM goes: T3 records no provider crash.
docker logs nwt-coord 2>&1 | grep -c 'ProcessExitedError' >"$E/evidence/provider-crashes-after-stop.txt" || true
log "provider crash records after stop: $(cat "$E/evidence/provider-crashes-after-stop.txt")"
in_coord sh -c 'cat $HOME/.t3/userdata/settings.json' >"$E/evidence/settings-after-stop.json"
while read -r title child; do
  ui row "$(url "$PARENT")" "$title" "$E/evidence/04-row-$title-after-teardown.png" "E2E_DONE"
done <<<"$CHILDREN"

log "scenario 3: restart the coordinator; rows and transcripts stay"
docker restart nwt-coord >/dev/null
wait_for 90 "coordinator T3 after restart" curl -fs "http://127.0.0.1:$PORT/.well-known/t3/environment"
sleep 10
while read -r title child; do
  ui row "$(url "$PARENT")" "$title" "$E/evidence/05-row-$title-after-restart.png" "E2E_DONE"
  in_coord t3 thread show "$child" >"$E/evidence/thread-$title-after-restart.txt"
done <<<"$CHILDREN"
docker logs nwt-coord >"$E/evidence/coordinator.log" 2>&1
log "done; evidence in $E/evidence"
