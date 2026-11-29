#!/usr/bin/env bash
# End-to-end check of native worker runs against the real T3 0.1.11 and real Codex and Claude CLIs.
#
# Simulated: the Boat VMs (folders on this host served by vm_agent.py, reached through fake_boat.py instead of
# Boat's API and SSH) and the team lead (stub_lead.py, deterministic). Real: the coordinator T3 0.1.11 in its own
# container without any provider CLI or login, T3 Boat's boat-worker, boat-provider and relay, T3's provider
# discovery, delegate_task, request_secret and UI, and the codex and claude processes, which run on the host
# with its logins. Requirements: docker, google-chrome, node, a logged-in codex and claude on this host.
#
# Release and log evidence is checked fail-closed by checks.py, and each such check also runs against deliberately
# broken copies of the real evidence (negative controls), which must be rejected.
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
# Fail-closed row checks (evidence.mjs): a positive check must exit 0; a negative control must exit 1 (the evidence
# does not match, not an error) and name the expected reason. Anything else ends the run.
verify() { ui verify "$1" "$E/evidence/$2.png"; log "verified: $2"; }
must_fail() {
  local out rc
  set +e; out=$( (cd "$HERE" && timeout 300 node ui.mjs verify "$1" "$E/evidence/$2.png") 2>&1); rc=$?; set -e
  printf '%s\n' "$out" | tee -a "$E/evidence/ui.log"
  if [[ $rc != 1 ]] || ! grep -qF -- "$3" <<<"$out"; then
    log "NEGATIVE CONTROL $2 DID NOT FAIL AS REQUIRED (exit $rc)"; exit 1
  fi
  log "negative control failed as required: $2 ($3)"
}
# Release and log checks (checks.py) fail closed: a check must exit 0, and each negative control, a deliberately
# broken copy of the real evidence, must exit 1 (not 0, not a usage error).
check() { # what args...
  local what=$1; shift
  python3 "$HERE/checks.py" "$@" | tee -a "$E/evidence/checks.log" || { log "CHECK FAILED: $what"; exit 1; }
  log "checked: $what"
}
must_reject() { # what args...
  local what=$1 rc; shift
  set +e; python3 "$HERE/checks.py" "$@" >>"$E/evidence/checks.log" 2>&1; rc=$?; set -e
  [[ $rc == 1 ]] || { log "NEGATIVE CONTROL $what WAS NOT REJECTED (exit $rc)"; exit 1; }
  log "negative control rejected as required: $what"
}
list_runs() { # file: `boat-worker list` output there; returns its exit status
  local rc=0
  in_coord boat-worker list >"$1" 2>>"$E/evidence/checks.log" || rc=$?
  return "$rc"
}
verify_rows() { # label
  while read -r title child vm; do verify "$E/expect/$title.json" "$1-$title"; done <"$E/children.txt"
}
negative_controls() { # label
  local codex=e2e-codex-worker claude=e2e-claude-worker
  must_fail "$E/expect/swapped-$codex.json" "$1-neg-swapped-digest-$codex" "assistant reported sha256_16="
  must_fail "$E/expect/swapped-$claude.json" "$1-neg-swapped-digest-$claude" "assistant reported sha256_16="
  must_fail "$E/expect/wrong-row-$codex.json" "$1-neg-wrong-row-$codex" "not the child thread"
  must_fail "$E/expect/prompt-only.json" "$1-neg-prompt-only" "no assistant-authored E2E_DONE line"
}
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
python3 - "$E" "$CODEX_MODEL" "$CLAUDE_MODEL" "${NWT_FORCE_DELEGATION_FAILURE:-}" <<'PY'
import json, sys
e, codex, claude, force = sys.argv[1:]
task = open(e + "/task.txt").read()
script = {"workers": [
    {"title": "e2e-codex-worker", "start": ["--provider", "codex", "--model", codex, "--effort", "low"], "task": task},
    {"title": "e2e-claude-worker", "start": ["--provider", "claude", "--model", claude, "--effort", "low"], "task": task}]}
if force:  # Forced failure: the Codex worker is delegated to a provider instance T3 does not have.
    script["workers"][0]["unknown_instance"] = True
open(e + "/prompt-start.txt", "w").write("Stub lead: start two native workers in parallel and delegate.\nSCRIPT:\n" + json.dumps(script))
PY
docker cp "$E/prompt-start.txt" nwt-coord:/tmp/nwt-coord/prompt-start.txt
PARENT=$(in_coord sh -c 't3 thread start --provider claudeAgent --model stub-lead --json . - < /tmp/nwt-coord/prompt-start.txt' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["threadId"])')
log "parent thread $PARENT"
# The workers' startup, from the stub lead's log (checks.py startup), which holds each start's exit status and
# T3's whole JSON-RPC response to each delegate_task. Each response is parsed whole: a child thread counts only from
# a result T3 marked isError false, by its structuredContent's childThreadId; the two must differ. The wait ends as
# soon as a start or a delegation failed, since no delegation can follow it. NWT_FORCE_DELEGATION_FAILURE=1
# delegates the Codex worker to a provider instance T3 does not have, to see this failure path end the wait. A failed or timed-out startup records, before the
# coordinator is torn down, only the stage each run reached (stage.py: run state, instance in T3's settings, row in
# T3's provider registry, provider process admitted), redacted, and fails the run. The stage says where a start
# got to, not why.
startup() {
  in_coord cat /tmp/nwt-coord/stub-lead.log >"$E/stub-lead-poll.log" 2>/dev/null || : >"$E/stub-lead-poll.log"
  python3 "$HERE/checks.py" startup "$E/stub-lead-poll.log" e2e-codex-worker e2e-claude-worker >"$E/startup-poll.txt"
}
startup_failed() { # what
  local named
  log "STARTUP $1"
  grep '^problem:' "$E/startup-poll.txt" | tee -a "$E/evidence/run.log" || true
  # A start that failed before Boat made its VM names none; no match must not end the script before the record.
  named=$( { grep -oE ' vm bx_[A-Za-z0-9]+ ' "$E/stub-lead-poll.log" || true; } | awk '{print $2}' | sort -u | tr '\n' ' ')
  # shellcheck disable=SC2086 # One VM ID per word.
  in_coord python3 /opt/nwt/harness/stage.py $named >"$E/evidence/startup-stage.txt" 2>/dev/null ||
    echo "the stage could not be read" >>"$E/evidence/startup-stage.txt"
  log "stage each run reached (redacted):"
  tee -a "$E/evidence/run.log" <"$E/evidence/startup-stage.txt"
  exit 1
}
deadline=$((SECONDS + 600))
while :; do
  rc=0; startup || rc=$?
  case $rc in
    0) break ;;
    3) ((SECONDS < deadline)) || startup_failed "TIMEOUT waiting for two delegations"; sleep 3 ;;
    *) startup_failed "FAILED: a worker cannot be delegated to (checks.py startup exit $rc)" ;;
  esac
done
in_coord cat /tmp/nwt-coord/stub-lead.log >"$E/evidence/stub-lead.log"
cp "$E/evidence/stub-lead.log" "$E/stub-lead-poll.log"  # What startup_failed reads, should this check fail.
# The children come from the same parse as the startup check (checks.py children), never from a text search.
CHILDREN=$(python3 "$HERE/checks.py" children "$E/evidence/stub-lead.log" e2e-codex-worker e2e-claude-worker |
  tee "$E/startup-poll.txt") || startup_failed "FAILED: the delegations' child threads cannot be read"
printf '%s\n' "$CHILDREN" >"$E/children.txt"
log "children: $(tr '\n' ' ' <<<"$CHILDREN")"
in_coord boat-worker list | tee "$E/evidence/runs-after-start.txt"
VMS=$(awk '$2 == "active" {print $1}' "$E/evidence/runs-after-start.txt")
[[ $(wc -w <<<"$VMS") == 2 ]] || { log "expected two active runs"; exit 1; }
ui shot "$(url "$PARENT")" "$E/evidence/01-parent-rows.png" "e2e-claude-worker"
i=0
while read -r title child vm; do
  i=$((i + 1))
  value="FAKE-${title}-$(head -c 6 /dev/urandom | od -An -tx1 | tr -d ' \n')"
  printf '%s' "$value" >"$E/dummy-$title"
  printf '%s %s\n' "$title" "$(printf '%s' "$value" | sha256sum | cut -c1-16)" >>"$E/evidence/expected-sha256_16.txt"
  ui answer "$(url "$child")" "FAKE-ONLY" "$E/dummy-$title" "$E/evidence/02-$i-$title-secret-saved.png"
done <<<"$CHILDREN"
# Output is captured before grep: `cmd | grep -q` under pipefail fails with SIGPIPE when grep stops reading early.
done_child() { local out; out=$(in_coord t3 thread show "$1") && grep -q 'E2E_DONE status=' <<<"$out"; }
while read -r title child vm; do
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
# The expected evidence of each child: its own thread, the VM its run got, and the length and digest of the dummy
# value typed into its own card. Negative controls reuse them wrongly: swapped digests, the other row, and a
# thread that carries a valid line only in its user prompt.
cat >"$E/prompt-only.txt" <<'TEXT'
Negative control for the row check: this user prompt alone carries a valid result line.
TEXT
python3 - "$E" "$PORT" "$ENVIRONMENT" "$PARENT" <<'PY'
import hashlib, json, os, sys, urllib.parse
e, port, environment, parent = sys.argv[1:]
url = lambda thread: f"http://127.0.0.1:{port}/{environment}/" + urllib.parse.quote(thread, safe="")
os.makedirs(e + "/expect", exist_ok=True)
rows = [line.split() for line in open(e + "/children.txt") if line.strip()]
expected = {}
for title, child, vm in rows:
    value = open(f"{e}/dummy-{title}", "rb").read()
    expected[title] = {"label": title, "parentUrl": url(parent), "rowText": title, "childUrl": url(child), "vm": vm,
                       "bytes": len(value), "sha256_16": hashlib.sha256(value).hexdigest()[:16], "status": "saved"}
for title, value in expected.items():
    json.dump(value, open(f"{e}/expect/{title}.json", "w"))
(a, b) = list(expected)
for one, other in ((a, b), (b, a)):
    json.dump(dict(expected[one], label="swapped digest", sha256_16=expected[other]["sha256_16"]),
              open(f"{e}/expect/swapped-{one}.json", "w"))
    json.dump(dict(expected[one], label="wrong row", rowText=other), open(f"{e}/expect/wrong-row-{one}.json", "w"))
codex = expected["e2e-codex-worker"]
line = (f"E2E_DONE status=saved vm={codex['vm']} pwd=/tmp/nwt-coord/home/projects/sample/repo "
        f"bytes={codex['bytes']} sha256_16={codex['sha256_16']}")
with open(e + "/prompt-only.txt", "a") as handle:
    handle.write(line + "\n")
json.dump(dict(codex, label="prompt only", parentUrl=None, rowText=None), open(e + "/expect/prompt-only.json", "w"))
PY
docker cp "$E/prompt-only.txt" nwt-coord:/tmp/nwt-coord/prompt-only.txt
PROMPT_ONLY=$(in_coord sh -c 't3 thread start --provider claudeAgent --model stub-lead --json . - < /tmp/nwt-coord/prompt-only.txt' |
  python3 -c 'import json,sys; print(json.load(sys.stdin)["threadId"])')
stub_replied() { local out; out=$(in_coord t3 thread show "$PROMPT_ONLY") && grep -q 'received turn' <<<"$out"; }
wait_for 120 "the prompt-only control thread" stub_replied
grep -qF -- "$(tail -1 "$E/prompt-only.txt")" <<<"$(in_coord t3 thread show "$PROMPT_ONLY")"  # The line is in its prompt.
python3 - "$E/expect/prompt-only.json" "$(url "$PROMPT_ONLY")" <<'PY'
import json, sys
value = json.load(open(sys.argv[1])); value["childUrl"] = sys.argv[2]; json.dump(value, open(sys.argv[1], "w"))
PY
log "row checks right after the run"
verify_rows 03-after-run
negative_controls 03-after-run

log "scenario 2: the lead releases both workers; rows and transcripts stay"
python3 -c 'import json, sys; print("Stub lead: release both workers.\nSCRIPT:\n" + json.dumps({"stop": sys.argv[2].split()}), end="")' \
  "$E" "$VMS" >"$E/prompt-stop.txt"
docker cp "$E/prompt-stop.txt" nwt-coord:/tmp/nwt-coord/prompt-stop.txt
in_coord sh -c "t3 thread send '$PARENT' - < /tmp/nwt-coord/prompt-stop.txt" >/dev/null
released() { local rc=0; list_runs "$E/runs-poll.txt" || rc=$?; python3 "$HERE/checks.py" released "$E/runs-poll.txt" "$rc" $VMS; }
wait_for 300 "both runs released" released
rc=0; list_runs "$E/evidence/runs-after-stop.txt" || rc=$?
cat "$E/evidence/runs-after-stop.txt"
# Every run has exactly one row, deleted, retired and with a confirmed deletion, and the list command succeeded.
check "both runs released" released "$E/evidence/runs-after-stop.txt" "$rc" $VMS
N=$E/negative && mkdir -p "$N"
read -r first second _ <<<"$(tr '\n' ' ' <<<"$VMS")"  # VMS holds one VM ID per line.
[[ $first =~ ^bx_[A-Za-z0-9]+$ && $second =~ ^bx_[A-Za-z0-9]+$ && $first != "$second" ]] || {
  log "not two distinct VM IDs"; exit 1; }
REAL=$E/evidence/runs-after-stop.txt
must_reject "list command failed" released "$REAL" 1 $VMS
# Each broken copy must be, byte for byte, the real evidence with exactly the intended change to the first run's
# row: checks.py computes the expected bytes and compares them whole (no diff pipeline, whose status pipefail
# would decide). The comparison itself must reject the same change to the other run's row, the unchanged
# evidence, and the intended change plus an unrelated edit.
grep -v "^$first"$'\t' "$REAL" >"$N/runs-missing-row.txt" || true
check "negative control input: only $first's row is missing" mutation missing-row "$REAL" "$N/runs-missing-row.txt" "$first"
sed "s/^\($first\t.*\t\)retired\t/\1retirement-failed\t/" "$REAL" >"$N/runs-unretired.txt"
check "negative control input: only $first's row is unretired" mutation unretired "$REAL" "$N/runs-unretired.txt" "$first"
grep -v "^$second"$'\t' "$REAL" >"$N/runs-missing-other-row.txt" || true
sed "s/^\($second\t.*\t\)retired\t/\1retirement-failed\t/" "$REAL" >"$N/runs-unretired-other.txt"
{ cat "$N/runs-missing-row.txt"; printf 'bx_extra\tdeleted\n'; } >"$N/runs-missing-row-plus-edit.txt"
sed 's/\tretired\t/\tretirement-failed\t/' "$REAL" >"$N/runs-unretired-both.txt"
must_reject "a mutation input that changes the other run's row" mutation missing-row "$REAL" \
  "$N/runs-missing-other-row.txt" "$first"
must_reject "a mutation input that unretires the other run" mutation unretired "$REAL" "$N/runs-unretired-other.txt" \
  "$first"
must_reject "a mutation input identical to the real evidence" mutation missing-row "$REAL" "$REAL" "$first"
must_reject "a mutation input with an unrelated edit" mutation missing-row "$REAL" \
  "$N/runs-missing-row-plus-edit.txt" "$first"
must_reject "a mutation input that unretires both runs" mutation unretired "$REAL" "$N/runs-unretired-both.txt" "$first"
must_reject "a run's row is missing" released "$N/runs-missing-row.txt" 0 $VMS
must_reject "a deleted run that is not retired" released "$N/runs-unretired.txt" 0 $VMS
: >"$N/runs-empty.txt"
must_reject "no rows" released "$N/runs-empty.txt" 0 $VMS
must_reject "a missing list" released "$N/no-such-file" 0 $VMS
for vm in $VMS; do test -e "$E/vms/$vm/gone" || { log "$vm: the simulated VM was not deleted"; exit 1; }; done
# Each run used exactly one reverse forward, which Boat's forward event confirmed (the real CLI's --local/--remote
# semantics), none was refused, and no credential reached the relay log.
for vm in $VMS; do
  in_coord sh -c "cat \$HOME/.t3-boat/runs/$vm/relay.log" >"$E/evidence/relay-$vm-after-stop.log"
  check "$vm relay log" relay-log "$E/evidence/relay-$vm-after-stop.log"
  log "$vm: MCP requests refused by the relay: $(grep -c 'refused an MCP request' "$E/evidence/relay-$vm-after-stop.log" || true)"
done
cp "$E/evidence/relay-$first-after-stop.log" "$N/relay-refused.log"
echo "$(date +%FT%T) reverse forward refused: Boat reported other ports than the run's; relay stops" >>"$N/relay-refused.log"
must_reject "a refused forward in a relay log" relay-log "$N/relay-refused.log"
must_reject "a missing relay log" relay-log "$N/no-such-file"
cp "$E/vms/agent.log" "$E/evidence/vm-agent-after-stop.log"
check "no VM port was already in use" absent "$E/evidence/vm-agent-after-stop.log" "address in use"
{ cat "$E/evidence/vm-agent-after-stop.log"; echo "bx_x forward 1 refused: address in use"; } >"$N/agent-in-use.log"
must_reject "a VM port in use" absent "$N/agent-in-use.log" "address in use"
must_reject "a missing VM agent log" absent "$N/no-such-file" "address in use"
# Releasing a run ends its provider processes before the VM goes: T3 records no provider crash.
docker logs nwt-coord 2>&1 | grep -c 'ProcessExitedError' >"$E/evidence/provider-crashes-after-stop.txt" || true
log "provider crash records after stop: $(cat "$E/evidence/provider-crashes-after-stop.txt")"
in_coord sh -c 'cat $HOME/.t3/userdata/settings.json' >"$E/evidence/settings-after-stop.json"
log "row checks after the VMs were deleted"
verify_rows 04-after-deletion

log "scenario 3: restart the coordinator; rows and transcripts stay"
docker restart nwt-coord >/dev/null
wait_for 90 "coordinator T3 after restart" curl -fs "http://127.0.0.1:$PORT/.well-known/t3/environment"
sleep 10
log "row checks after the coordinator restart"
verify_rows 05-after-restart
negative_controls 05-after-restart
while read -r title child vm; do
  in_coord t3 thread show "$child" >"$E/evidence/thread-$title-after-restart.txt"
done <"$E/children.txt"
docker logs nwt-coord >"$E/evidence/coordinator.log" 2>&1
log "done; evidence in $E/evidence"
