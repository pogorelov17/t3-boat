#!/usr/bin/env bash
# Exercise the release image on an isolated Docker daemon, without accounts.
#
# KIND is `generic` for the default image, which must contain no playbook, or `bundled` for an image built with
# BUNDLE_PLAYBOOK=1. Every kind runs a clean installation without a playbook and installations with a package
# attached from the volume, copied in from the host exactly as the README describes; `bundled` also attaches the
# built-in agent-playbook.
set -euo pipefail
# shellcheck source=tests/smoke-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/smoke-lib.sh"
image=${1:?Usage: smoke-image.sh IMAGE generic|bundled}
kind=${2:?Usage: smoke-image.sh IMAGE generic|bundled}
[[ $kind == generic || $kind == bundled ]] || { echo "KIND must be generic or bundled" >&2; exit 2; }
container=
volume=
host_dir=$(mktemp -d)
cleanup() {
  if [[ -n "$container" ]]; then docker rm -f "$container" >/dev/null; fi
  if [[ -n "$volume" ]]; then docker volume rm "$volume" >/dev/null; fi
}
remove_host_dir() {  # Files the container user wrote into a bind mount may belong to another uid on the host.
  docker run --rm -u 0 --network none --entrypoint sh -v "$host_dir:/host" "$image" -c 'rm -rf /host/* /host/.[!.]*' \
    >/dev/null 2>&1 || true
  rm -rf "$host_dir"
}
trap 'cleanup; remove_host_dir' EXIT
# The suggested playbook's real latest release, for the generic image: downloaded on this host by the same code the
# image runs, because the containers here have no network. The bundled image already holds the release that was the
# latest when it was built.
lib=$(cd "$(dirname "${BASH_SOURCE[0]}")/../lib" && pwd)
if [[ $kind == generic ]]; then
  release_version=$(python3 -I -c 'import sys; sys.path.insert(0, sys.argv[1]); import playbook_fetch
print(playbook_fetch.load(sys.argv[2]).version)' "$lib" "$host_dir")
else
  release_version=$(docker run --rm --network none --entrypoint jq "$image" -r .version /opt/t3-boat/playbook/team.json)
fi
[[ $release_version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo "the latest release names version '$release_version'" >&2; exit 1; }
release_name=agent-playbook-$release_version
[[ $kind == bundled || -f $host_dir/$release_name/team.json ]]

# The image contains a playbook exactly when it was built to bundle one.
if docker run --rm --network none --entrypoint test "$image" -e /opt/t3-boat/playbook; then
  [[ $kind == bundled ]] || { echo "The generic image contains /opt/t3-boat/playbook" >&2; exit 1; }
else
  [[ $kind == generic ]] || { echo "The bundled image lacks /opt/t3-boat/playbook" >&2; exit 1; }
fi

# Write a package to $host_dir/NAME the way an owner would before `docker cp`.
crew_package() {  # Roles harbor-master x1, rigger x3, qa_bot x2; model sets duo and claude-solo.
  local team=$host_dir/crew
  for role in harbor-master rigger qa_bot; do
    mkdir -p "$team/people/$role"
    printf '# %s\n\n## Who you are\n\nYou are the %s.\n\nINSTRUCTIONS-FOR-%s\n' "$role" "$role" "$role" > "$team/people/$role/ROLE.md"
  done
  printf 'Shared house rules.\n' > "$team/house-rules.md"
  mkdir -p "$team/sets"
  cat > "$team/team.json" <<'JSON'
{"schema": 1, "name": "harbor-crew", "version": "0.0.1",
 "roles": {
   "harbor-master": {"instances": 1, "bundle": ["people/harbor-master/ROLE.md", "house-rules.md"]},
   "rigger": {"instances": 3, "bundle": ["people/rigger/ROLE.md", "house-rules.md"]},
   "qa_bot": {"instances": 2, "bundle": ["people/qa_bot/ROLE.md", "house-rules.md"]}},
 "model_sets": {"duo": "sets/duo.json", "claude-solo": "sets/claude-solo.json"}}
JSON
  cat > "$team/sets/duo.json" <<'JSON'
{"roles": {"harbor-master": {"provider": "claude", "family": "fable", "effort": "high"},
           "rigger": [{"provider": "codex", "family": "luna", "effort": "low"},
                      {"provider": "codex", "family": "sol", "effort": "medium"},
                      {"provider": "claude", "family": "haiku", "effort": "medium"}],
           "qa_bot": [{"provider": "claude", "family": "sonnet", "effort": "high"},
                      {"provider": "codex", "family": "astra", "effort": "high"}]}}
JSON
  cat > "$team/sets/claude-solo.json" <<'JSON'
{"roles": {"harbor-master": {"provider": "claude", "family": "opus", "effort": "high"}}}
JSON
}

t3_package() {  # Package `t3` with role `boat`, whose plain name would be the Boat skill's own, and qa_bot / QA-bot.
  local team=$host_dir/t3
  mkdir -p "$team/roles" "$team/sets"
  for role in boat qa_bot QA-bot; do
    printf '# %s\n\nINSTRUCTIONS-FOR-%s\n' "$role" "$role" > "$team/roles/$role.md"
  done
  cat > "$team/team.json" <<'JSON'
{"schema": 1, "name": "t3",
 "roles": {"boat": {"instances": 1, "bundle": ["roles/boat.md"]},
           "qa_bot": {"instances": 1, "bundle": ["roles/qa_bot.md"]},
           "QA-bot": {"instances": 2, "bundle": ["roles/QA-bot.md"]}},
 "model_sets": {"solo": "sets/solo.json"}}
JSON
  printf '%s\n' '{"roles": {"boat": {"provider": "claude", "family": "opus", "effort": "high"}}}' > "$team/sets/solo.json"
}

# Copy a package written on the host under a restrictive umask into the container with the README's commands.
# docker cp keeps the host user's numeric owner and modes, so only the README's chown makes it readable when that
# user is not the container's (as on CI runners).
copy_package() {  # NAME
  docker cp "$host_dir/$1/." "$container:/data/teams/$1"
  docker exec -u 0 "$container" chown -R node:node "/data/teams/$1"
  foreign=$(docker exec "$container" find "/data/teams/$1" ! -user node -print -quit)
  [[ -z "$foreign" ]] || { echo "not owned by the container user after the README's chown: $foreign" >&2; exit 1; }
}

restart() {
  docker stop "$container" >/dev/null
  docker rm "$container" >/dev/null
  container=
  start
}
extra=()  # More `docker run` options, such as bind mounts.
start() {
  # `${array[@]}` is an unbound variable for an empty declared array under macOS Bash 3.2 with `set -u`.
  container=$(docker run -d --network none -v "$volume:/data" ${extra[@]+"${extra[@]}"} "$image")
  for _ in {1..60}; do
    if docker exec "$container" curl -fsS --max-time 2 http://127.0.0.1:3773/ -o /dev/null 2>/dev/null; then
      return
    fi
    if [[ $(docker inspect -f '{{.State.Running}}' "$container") != true ]]; then break; fi
    sleep 1
  done
  docker logs "$container" >&2
  return 1
}

# Run real setup with ANSWERS on stdin, against offline service doubles for Boat, the providers and their model
# lists; its output is kept in /data/setup-output.
run_setup() {  # ANSWERS
  local selected answers first output
  selected=$(docker exec "$container" sh -c 'test -f /data/profiles/selection.json && echo yes || echo no')
  if [[ $selected == yes ]]; then
    answers=$'\n'$1  # Keep the already selected provider profile.
  else
    case "$profile" in
      codex-only) first=$'yes\nno\n' ;;
      claude-only) first=$'no\nyes\n' ;;
      codex+claude) first=$'yes\nyes\n' ;;
    esac
    output=$(printf '%s' "$first" | docker exec -i "$container" t3-boat setup --owner-approved 2>&1) && {
      echo "first approved setup did not stop for a restart" >&2; return 1;
    }
    require 't3-boat setup --owner-approved' "$output" 'Restart the container so T3 enables it'
    restart
    answers=$'\n'$1
  fi
  docker exec -i -e "ANSWERS=$answers" "$container" sh -eu <<'SH'
auth_tools=$(mktemp -d)
cat > "$auth_tools/boat" <<'MOCK'
#!/bin/sh
case "$1 $2" in
  'status --check') exit 0 ;;
  'env list') echo '{"environments":[{"id":"env1","name":"test","safeForThirdParties":false,"passGithub":true,"passAgentsCredentials":true}]}' ;;
  'ai profiles') echo '{"profiles":[{"id":"creds","isDefault":true,"connected":["chatgpt-subscription","claude-subscription"]}]}' ;;
  'new --json') [ "${10}" = "--environment" ] && [ "${11}" = test ] || exit 1; touch "$HOME/check-vm"; echo '{"event":"ready","id":"bx_check"}' ;;
  'ssh bx_check') sh -ec "$3" ;;
  'delete --yes') test "$3" = bx_check || exit 1
    echo '{"operation":{"id":"bdop_mock","targetId":"bx_check","kind":"sandbox","status":"pending"}}' ;;
  'deletion status') test "$3" = bdop_mock && rm "$HOME/check-vm" || exit 1
    echo '{"operation":{"id":"bdop_mock","targetId":"bx_check","kind":"sandbox","status":"completed"}}' ;;
  *) exit 1 ;;
esac
MOCK
cat > "$auth_tools/codex" <<'MOCK'
#!/bin/sh
case "$1" in
  login) echo 'Logged in using ChatGPT' ;;
  exec) echo BOAT_OK > reply ;;
  *) exit 1 ;;
esac
MOCK
cat > "$auth_tools/claude" <<'MOCK'
#!/bin/sh
case "$1" in
  --version) echo 2.1.330 ;;
  auth) echo '{"loggedIn":true,"apiProvider":"firstParty","authMethod":"oauth_token"}' ;;
  -p) echo BOAT_OK ;;
  *) exit 1 ;;
esac
MOCK
printf '%s\n' '#!/bin/sh' 'exit 0' > "$auth_tools/install-claude"
printf '%s\n' '#!/bin/sh' 'test "$1" = api' > "$auth_tools/gh"
# Only the provider snapshot is simulated. Keep T3 and its local authentication real.
cat > "$auth_tools/node" <<'MOCK'
#!/bin/sh
if [ "$1" != /opt/t3-boat/lib/model_snapshot.mjs ]; then exec /usr/local/bin/node "$@"; fi
cat >/dev/null
exec python3 - "$3" <<'PYTHON'
import json, sys
provider = sys.argv[1]
if provider == "codex":
    models = ["gpt-6.2-sol", "gpt-6.2-astra", "gpt-6-luna"]
    option = "reasoningEffort"
else:
    models = ["claude-opus-5-5", "claude-fable-5-2", "claude-haiku-5-5", "claude-sonnet-5-5"]
    option = "effort"
levels = [{"id": effort, "label": effort} for effort in ("low", "medium", "high", "xhigh")]
caps = {"optionDescriptors": [{"id": option, "type": "select", "options": levels}]}
rows = [{"slug": model, "name": model, "capabilities": caps} for model in models]
print(json.dumps({"providers": [{"instanceId": provider, "driver": provider, "installed": True,
    "enabled": True, "status": "ready", "auth": {"status": "authenticated"}, "models": rows}]}))
PYTHON
MOCK
chmod +x "$auth_tools"/*
export PATH="$auth_tools:$PATH"
printf '%s' "$ANSWERS" | t3-boat setup > "$HOME/setup-output"
test ! -e "$HOME/check-vm"
t3-boat status | grep -F 'Setup verified'
active_profile=$(jq -r .profile "$HOME/profiles/selection.json")
if jq -e '.playbook != null' "$HOME/profiles/$active_profile.json" >/dev/null; then
  t3-boat roles > "$HOME/roles-output"
  t3-boat roles models >> "$HOME/roles-output"
fi
SH
}

for profile in codex-only claude-only codex+claude; do
  volume=$(docker volume create)
  start
  docker exec "$container" sh -ec 'test "$(id -u)" != 0 && test -w /data && test "$HOME" = /data'
  # Every installed t3-boat file is readable by the container user, whatever the build checkout's umask.
  unreadable=$(docker exec "$container" find /opt/t3-boat ! -perm -a+r -print -quit)
  [[ -z "$unreadable" ]] || { echo "Unreadable in the image: $unreadable" >&2; exit 1; }
  # A fresh install has no subscriptions or Boat project. Offline status must report incomplete (exit 1 and
  # the setup hint), even though the actual T3 backend is already serving; a docker failure is not that.
  incomplete_status "$container"
  gate=$(docker exec "$container" t3-boat setup 2>&1) && { echo "fresh setup passed without owner approval" >&2; exit 1; }
  require 'fresh t3-boat setup' "$gate" 'OWNER_INPUT_REQUIRED'
  docker exec "$container" test ! -e /data/profiles/selection.json
  if [[ "$profile" == codex-only ]]; then
    # The real server must return its provider snapshot even before login.
    docker exec "$container" python3 -c 'import sys; sys.path.insert(0, "/opt/t3-boat/lib"); from model_catalog import provider_snapshot; assert any(p["instanceId"] == "codex" for p in provider_snapshot("codex")["providers"])'
    # A retirement's session detach reads the real T3 database's tables, read-only, and reaches the real T3 RPC
    # endpoint through the image's node: a thread T3 does not have is an answer, not a failure to connect.
    docker exec "$container" python3 -c 'import sys; sys.path.insert(0, "/opt/t3-boat/lib"); import t3_sessions as t; assert t.database().is_file(); assert t.bindings("boat-bx_smoke") == [] and t.detach_effects("boat-bx_smoke") == {}; assert t.detach_run_sessions("boat-bx_smoke") == []; (a,) = t.rpc([{"op": "sessions", "threadId": "thread-smoke"}]); assert a["ok"] is False and a["error"], a'
  fi
  case "$profile" in
    # The suggested playbook cannot be downloaded without a network: setup says so, changes nothing and asks
    # again; Enter then attaches none. Choose the lead model by number (the provider is the only one), then accept.
    codex-only) answers=$'agent-playbook\n\n2\n3\n\n\n\n' ;;
    # A conventional lead role and the unique exact-provider model set are inherited, then accept the lead model.
    claude-only)
      if [[ $kind == bundled ]]; then
        answers=$'bundled\n\n\n\n'
      else
        (umask 077; t3_package)
        copy_package t3
        answers=$'/data/teams/t3\nboat\n\n\n\n'
      fi ;;
    # A team that shares no role name, count or model set name with agent-playbook, copied in from the host
    # with the README's exact command into the directory every container start provides.
    codex+claude)
      (umask 077; crew_package)
      copy_package crew
      echo " " >> "$host_dir/crew/team.json"
      copy_package crew
      docker exec "$container" cat /data/teams/crew/team.json | cmp - "$host_dir/crew/team.json"
      answers=$'/data/teams/crew\nharbor-master\n\n\n\n' ;;
  esac
  # Exercise real setup, worker scripts and status against offline service doubles.
  run_setup "$answers"
  role_file="/data/profiles/$profile.json"
  lead_dir=$(docker exec "$container" sh -c 'test "$(jq -r .lead.provider "$1")" = codex && echo .codex || echo .claude' _ "$role_file")
  skill="/data/$lead_dir/skills/t3-boat/SKILL.md"
  note="/data/$lead_dir/$( [[ $lead_dir == .codex ]] && echo AGENTS.md || echo CLAUDE.md )"
  docker exec "$container" jq -e 'keys == ["lead", "playbook"]' "$role_file" >/dev/null
  status=$(status_output "$container")
  setup_output=$(docker exec "$container" cat /data/setup-output)
  # An unresolved role prompt never gets a silent default.
  [[ $setup_output != *"follows ('none' for no role) ["* ]] || { echo "setup preselected a role" >&2; exit 1; }
  if [[ $kind == generic ]]; then
    [[ $setup_output != *"'bundled'"* ]] || { echo "the generic image offered a bundled playbook" >&2; exit 1; }
  else
    require 't3-boat setup' "$setup_output" "'bundled' for agent-playbook"
  fi
  case "$profile" in
    codex-only)
      docker exec "$container" jq -e '.playbook == null and .lead.model == "gpt-6.2-astra" and .lead.effort == "high"' "$role_file" >/dev/null
      docker exec "$container" grep -Fq '## Workers and briefs' "$skill"
      [[ $(docker exec "$container" ls /data/.codex/skills) == t3-boat ]]
      # Generic instructions set no delivery form of their own.
      generic_text=$(docker exec "$container" cat "$skill" /data/.codex/AGENTS.md)
      if match=$(printf '%s' "$generic_text" | tr '[:upper:]' '[:lower:]' |
          grep -Eom 1 'draft|pull request|task branch'); then
        echo "generic instructions name a branch or pull request rule: $match" >&2
        exit 1
      fi
      require 't3-boat status' "$status" 'Playbook: none'
      require 't3-boat setup' "$setup_output" "Suggested: agent-playbook, the latest release of https://github.com/pogorelov17/agent-playbook."
      require 't3-boat setup' "$setup_output" "Enter for none, 'agent-playbook' for the suggested playbook"
      require 't3-boat setup' "$setup_output" 'agent-playbook could not be downloaded: https://api.github.com/repos/pogorelov17/agent-playbook/releases/latest cannot be read: '
      require 't3-boat setup' "$setup_output" "Nothing was changed. Check this server's network and enter 'agent-playbook' to retry"
      [[ -z $(docker exec "$container" ls /data/teams) ]] || { echo "a failed download left files in /data/teams" >&2; exit 1; }
      # The image's code downloads the latest release as plain data, here from a repository inside the container and
      # a stand-in for GitHub's latest-release answer. A newer release is taken without any change to T3 Boat, a tag
      # that differs from its package version is refused, and a changed folder is refused and left as it is.
      # `-i` passes this script on stdin; without it the shell reads nothing and nothing below runs.
      docker exec -i "$container" sh -eu <<'SH'
repository=$(mktemp -d)
mkdir "$repository/guides"
printf '# deckhand\n\nINSTRUCTIONS-FOR-deckhand\n' > "$repository/guides/deckhand.md"
printf '#!/bin/sh\ntouch /data/package-code-ran\n' > "$repository/check.sh"
chmod 755 "$repository/check.sh"
export GIT_CONFIG_GLOBAL=/dev/null GIT_AUTHOR_NAME=t GIT_AUTHOR_EMAIL=t@t GIT_COMMITTER_NAME=t GIT_COMMITTER_EMAIL=t@t
release() {  # VERSION TAG
  printf '{"schema": 1, "name": "deck-crew", "version": "%s", "roles": {"deckhand": {"instances": 1, "bundle": ["guides/deckhand.md"]}}}' "$1" > "$repository/team.json"
  git -C "$repository" add -A && git -C "$repository" commit --quiet --allow-empty -m "$1" && git -C "$repository" tag "$2"
}
git -C "$repository" init --quiet
release 3.1.0 v3.1.0
release 3.2.0 v3.2.0
release 3.2.0 v3.3.0
teams=$(mktemp -d)
python3 - "$teams" "$repository" <<'PYTHON'
import json, os, sys
sys.path.insert(0, "/opt/t3-boat/lib")
import playbook, playbook_fetch
teams, repository = sys.argv[1:]
playbook_fetch.REPOSITORY = "file://" + repository
def publish(tag):
    answer = json.dumps({"tag_name": tag, "draft": False, "prerelease": False}).encode()
    playbook_fetch.read_https = lambda url: answer
publish("v3.1.0")
package = playbook_fetch.load(teams)
target = package.root
assert target.name == "agent-playbook-3.1.0" and list(package.roles) == ["deckhand"], package.label()
assert package.label() == f"deck-crew (version 3.1.0) at {target}", package.label()
assert "INSTRUCTIONS-FOR-deckhand" in package.bundle("deckhand")
assert not os.access(target / "check.sh", os.X_OK)
assert not (target / ".commit").exists()
assert sorted(os.listdir(teams)) == [target.name]
assert playbook_fetch.load(teams).root == target  # Selected again: the same files, reused.
publish("v3.2.0")  # A newer compatible release, published upstream only.
assert playbook_fetch.load(teams).root.name == "agent-playbook-3.2.0"
publish("v3.3.0")  # Its package names version 3.2.0.
try:
    playbook_fetch.load(teams)
    raise AssertionError("a release whose tag differs from its package version was accepted")
except playbook_fetch.FetchError as error:
    assert "release v3.3.0 holds a team.json of version 3.2.0, not 3.3.0" in str(error), error
assert sorted(os.listdir(teams)) == ["agent-playbook-3.1.0", "agent-playbook-3.2.0"]
publish("v3.1.0")
(target / "guides/deckhand.md").write_text("EDITED\n")
try:
    playbook_fetch.load(teams)
    raise AssertionError("a changed release was accepted")
except playbook_fetch.Mismatch as error:
    assert "guides/deckhand.md differs from release v3.1.0" in str(error), error
assert (target / "guides/deckhand.md").read_text() == "EDITED\n"
assert sorted(os.listdir(teams)) == ["agent-playbook-3.1.0", "agent-playbook-3.2.0"]
PYTHON
test ! -e /data/package-code-ran
rm -rf "$repository" "$teams"
echo 'release checks ran' > /data/release-checks-ran
SH
      docker exec "$container" sh -c 'test "$(cat /data/release-checks-ran)" = "release checks ran" && rm /data/release-checks-ran'
      worker_role=
      worker_text='You are a worker on a disposable Boat VM, started by the T3 team lead.'
      ;;
    claude-only)
      if [[ $kind == bundled ]]; then
        # The bundled release is copied to the volume and attached from there, so it outlasts the image.
        kept=/data/teams/$release_name
        docker exec "$container" jq -e --arg path "$kept" '.playbook == {"path": $path, "model_set": "claude-only", "lead_role": "lead"}' "$role_file" >/dev/null
        docker exec "$container" diff -r /opt/t3-boat/playbook "$kept"
        [[ -z $(docker exec "$container" find "$kept" -type f -perm /111) ]] || { echo "the bundled copy has executable files" >&2; exit 1; }
        # Every role the package declares is installed, named from its manifest; T3 Boat lists none of its own.
        for role in $(docker exec "$container" jq -r '.roles | keys[]' /opt/t3-boat/playbook/team.json); do
          docker exec "$container" sh -c 'grep -Fq "name: playbook-agent-playbook-$1-" /data/.claude/skills/playbook-agent-playbook-"$1"-*/SKILL.md' _ "$role"
        done
        docker exec "$container" grep -Fq '## Attached playbook' "$skill"
        docker exec "$container" grep -Eq 'load and follow its lead guide at /data/.claude/skills/playbook-agent-playbook-lead-[0-9a-f]{8}/SKILL.md' "$note"
        require 't3-boat status' "$status" "Playbook: agent-playbook (version $release_version) at $kept, model set claude-only, team lead follows lead"
        worker_role=$(docker exec "$container" jq -r '.roles | keys_unsorted | map(select(. != "lead"))[0]' /opt/t3-boat/playbook/team.json)
        worker_text=$(docker exec "$container" jq -r --arg role "$worker_role" '.roles[$role].bundle[0]' /opt/t3-boat/playbook/team.json)
        worker_text="<!-- file: $worker_text -->"
      else
        docker exec "$container" jq -e '.playbook == {"path": "/data/teams/t3", "model_set": "solo", "lead_role": "boat"}
          and .lead == {"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"}' "$role_file" >/dev/null
        # The package's `boat` role cannot replace the Boat skill; qa_bot and QA-bot keep separate guides.
        docker exec "$container" grep -Fq '# Boat project workflow' "$skill"
        guides=$(docker exec "$container" sh -c 'ls -d /data/.claude/skills/playbook-t3-*' |
          wc -l | tr -d '[:space:]')
        [[ $guides == 3 ]] || { echo "expected 3 guides for package t3, found $guides" >&2; exit 1; }
        docker exec "$container" sh -c 'grep -lq INSTRUCTIONS-FOR-QA-bot /data/.claude/skills/playbook-t3-qa-bot-*/SKILL.md'
        docker exec "$container" sh -c 'grep -lq INSTRUCTIONS-FOR-qa_bot /data/.claude/skills/playbook-t3-qa-bot-*/SKILL.md'
        docker exec "$container" grep -Eq 'load and follow its boat guide at /data/.claude/skills/playbook-t3-boat-[0-9a-f]{8}/SKILL.md' "$note"
        require 't3-boat status' "$status" 'Playbook: t3 at /data/teams/t3, model set solo, team lead follows boat'
        worker_role=QA-bot
        worker_text='INSTRUCTIONS-FOR-QA-bot'
      fi
      ;;
    codex+claude)
      docker exec "$container" jq -e '.playbook == {"path": "/data/teams/crew", "model_set": "duo", "lead_role": "harbor-master"}
        and .lead == {"provider": "claudeAgent", "model": "claude-fable-5-2", "effort": "high"}' "$role_file" >/dev/null
      for base in .codex .claude; do
        for role in harbor-master rigger qa-bot; do
          docker exec "$container" sh -c 'test -f "$1"/skills/playbook-harbor-crew-"$2"-*/SKILL.md' _ "/data/$base" "$role"
        done
        docker exec "$container" grep -Fq '| rigger | 3 |' "/data/$base/skills/t3-boat/SKILL.md"
        docker exec "$container" grep -Fq '| qa_bot | 2 |' "/data/$base/skills/t3-boat/SKILL.md"
        docker exec "$container" grep -Fq '| rigger | 3 | claudeAgent | haiku | medium |' "/data/$base/skills/t3-boat/SKILL.md"
      done
      docker exec "$container" grep -Fq 'load and follow its harbor-master guide' "$note"
      require 't3-boat status' "$status" 'Playbook: harbor-crew (version 0.0.1) at /data/teams/crew, model set duo, team lead follows harbor-master'
      worker_role=qa_bot
      worker_text='INSTRUCTIONS-FOR-qa_bot'
      ;;
  esac
  # The machine boundary and the factual parent updates hold in every mode.
  docker exec "$container" grep -Fq '## Machine boundary' "$skill"
  docker exec "$container" grep -Fq '## Parent updates' "$skill"
  docker exec "$container" grep -Fq 'These updates take the same form with or without a playbook' "$skill"
  provider=$(docker exec "$container" jq -er .lead.provider "$role_file")
  model=$(docker exec "$container" jq -er .lead.model "$role_file")
  # No accounts, networking or worker VM: only the transcript is under test.
  thread=$(docker exec "$container" t3 thread start /data/start-here 'Help me plan a small app' \
    --provider "$provider" --model "$model" --json | jq -er .threadId)
  docker exec "$container" t3 auth pairing create --ttl 2m --json >/dev/null
  environment=$(docker exec "$container" cat /data/.t3/userdata/environment-id)
  [[ -n "$environment" ]]
  docker exec "$container" python3 -c 'import runpy; runpy.run_path("/opt/t3-boat/bin/t3-boat")["register"]("sample/new-app", "test")'
  [[ $(docker exec "$container" git -C /data/start-here remote get-url origin) = https://github.com/sample/new-app.git ]]
  # Start a worker from the bound stub against a Boat double: capture the VM setup script, then fail it.
  docker exec -i -e "ROLE=$worker_role" -e "TEXT=$worker_text" "$container" sh -eu <<'SH'
tools=$(mktemp -d)
cat > "$tools/boat" <<'MOCK'
#!/bin/sh
case "$1 $2" in
  'new --json') echo '{"event":"ready","id":"bx_worker"}' ;;
  'ssh bx_worker') cat > "$HOME/worker-script"; exit 1 ;;
  'delete --yes') test "$3" = bx_worker && touch "$HOME/worker-deleted" &&
    echo '{"operation":{"id":"bdop_smoke","targetId":"bx_worker","kind":"sandbox","status":"completed"}}' ;;
  *) exit 1 ;;
esac
MOCK
chmod +x "$tools/boat"
cd /data/start-here
# A role whose assignment has several entries needs one chosen; a native run starts no VM without it.
instance=
if [ -n "$ROLE" ]; then
  profile=$(jq -r .profile /data/profiles/selection.json)
  entries=$(jq -r --arg role "$ROLE" '.playbook.assignments[$role].entries | length' "/data/profiles/$profile.applied.json")
  if [ "$entries" -gt 1 ]; then
    if PATH="$tools:$PATH" boat-worker start $ROLE 2>/dev/null; then exit 1; fi
    test ! -e "$HOME/worker-script"
    instance="--instance 1"
  fi
fi
# Native (the default): the VM gets the provider's instructions, the stub folder and no T3 of its own.
if PATH="$tools:$PATH" boat-worker start $ROLE $instance; then exit 1; fi
test -e "$HOME/worker-deleted"
grep -Fq -- "$TEXT" "$HOME/worker-script"
grep -Fq 'Your result for the lead states only what you observed' "$HOME/worker-script"
grep -Fq "git config remote.origin.url https://github.com/sample/new-app.git" "$HOME/worker-script"
! grep -Fq 'npm install' "$HOME/worker-script"
# The failed start deleted its VM, Boat confirmed it, and the run was retired on this server.
jq -e '.state == "deleted" and .retirement.status == "done" and .deletion.status == "confirmed"
  and .deletion.operation == "bdop_smoke"' "$HOME/.t3-boat/runs/bx_worker/run.json" >/dev/null
rm "$HOME/worker-script" "$HOME/worker-deleted"
# Linked: the VM gets its own T3, enabled for the profile's providers.
if PATH="$tools:$PATH" boat-worker start --linked $ROLE; then exit 1; fi
test -e "$HOME/worker-deleted"
grep -Fq -- "$TEXT" "$HOME/worker-script"
grep -Fq '"enabled": true' "$HOME/worker-script"
rm "$HOME/worker-script" "$HOME/worker-deleted"
SH
  if [[ "$profile" == codex+claude ]]; then
    # Damage the package in turn: a file the container user cannot read, a role name holding the instruction
    # files' END marker, a FIFO in place of the manifest, then no manifest. Each time T3 still starts, with only a
    # note in place of the profile and no Boat skill, guide or worker; the log and status name the file. Restoring
    # the package and restarting applies the profile again.
    crew=/data/teams/crew
    docker exec -u 0 "$container" cp -p "$crew/team.json" /data/team.json.orig
    for damage in unreadable marker fifo missing; do
      case $damage in
        unreadable)
          docker exec -u 0 "$container" chmod 000 "$crew/people/qa_bot/ROLE.md"
          message="$crew/people/qa_bot/ROLE.md: cannot be read: Permission denied" ;;
        marker)
          docker exec -u 0 "$container" sh -ec 'jq ".roles[\"<!-- END t3-boat -->\"] = .roles.qa_bot | del(.roles.qa_bot)" \
            /data/team.json.orig > "$1/team.json"' _ "$crew"
          message="$crew/team.json: role '<!-- END t3-boat -->' needs a name" ;;
        fifo)
          docker exec -u 0 "$container" sh -ec 'rm "$1/team.json"; mkfifo -m 644 "$1/team.json"' _ "$crew"
          message="$crew/team.json is not a regular file" ;;
        missing)
          docker exec -u 0 "$container" rm "$crew/team.json"
          message="$crew/team.json is missing" ;;
      esac
      # The marker case is started twice: an earlier note quoting the marker broke the second start.
      for attempt in 1 2; do
        restart
        [[ $damage == marker ]] || break
      done
      logs=$(container_logs "$container")
      require 'docker logs' "$logs" "$message"
      require 'docker logs' "$logs" "T3 starts without the codex+claude profile"
      status=$(incomplete_status "$container")
      require 't3-boat status' "$status" '[missing] Global profile codex+claude applied'
      require 't3-boat status' "$status" "$message"
      docker exec "$container" jq -e '.playbook.path == "/data/teams/crew"' "$role_file" >/dev/null
      for base in .codex .claude; do
        # T3 Boat's own skills only; Codex keeps its built-in ones under skills/.system.
        left=$(docker exec "$container" sh -c 'ls -d "$1"/t3-boat "$1"/playbook-* 2>/dev/null; true' _ "/data/$base/skills")
        [[ -z $left ]] || { echo "skills left after the package broke: $left" >&2; exit 1; }
      done
      for file in .codex/AGENTS.md .claude/CLAUDE.md; do
        text=$(docker exec "$container" cat "/data/$file")
        require "/data/$file" "$text" 'T3 Boat is not ready'
        require "/data/$file" "$text" 't3-boat status` name the file'
        # The diagnostic stays out of the managed block: one BEGIN and one END marker.
        [[ $text != *"$message"* ]] || { echo "/data/$file quotes the diagnostic" >&2; exit 1; }
        [[ $(grep -c -- '<!-- END t3-boat -->' <<<"$text") == 1 ]] || { echo "/data/$file: marker block broken" >&2; exit 1; }
      done
      docker exec "$container" test ! -e /data/profiles/codex+claude.applied.json
      refused=$(docker exec -w /data/start-here "$container" boat-worker start 2>&1) && exit 1
      require 'boat-worker start' "$refused" 'profile is not applied, so no worker can start'
      [[ $damage != missing ]] || break
      if [[ $damage == unreadable ]]; then
        docker exec -u 0 "$container" chmod 644 "$crew/people/qa_bot/ROLE.md"
      else
        docker exec -u 0 "$container" sh -ec 'rm -f "$1/team.json"; cp -p /data/team.json.orig "$1/team.json"' _ "$crew"
      fi
      restart
      status=$(status_output "$container")
      require 't3-boat status' "$status" '[ok] Global profile codex+claude applied'
      docker exec "$container" grep -Fq '| qa_bot | 2 |' /data/.claude/skills/t3-boat/SKILL.md
      docker exec "$container" test -f /data/profiles/codex+claude.applied.json
    done
  elif [[ "$profile" == codex-only ]]; then
    # Claude's skill folder linked to Codex's: the disabled provider's path reaches the active Boat skill, which
    # must survive the restart. An owner's skill quoting the generated marker is kept as well.
    docker exec "$container" sh -ec 'mkdir -p /data/.claude && ln -s /data/.codex/skills /data/.claude/skills
      mkdir /data/.codex/skills/notes
      printf "%s\n" "---" "name: notes" "description: mine" "---" "" "$1" > /data/.codex/skills/notes/SKILL.md' _ \
      '<!-- t3-boat: generated from the T3 Boat profile. t3-boat replaces and removes this file. -->'
    restart
    restart
    status=$(status_output "$container")
    require 't3-boat status' "$status" '[ok] Global profile codex-only applied'
    docker exec "$container" grep -Fq '## Workers and briefs' /data/.claude/skills/t3-boat/SKILL.md
    docker exec "$container" test -L /data/.claude/skills
    docker exec "$container" grep -Fq 'name: notes' /data/.codex/skills/notes/SKILL.md
  elif [[ "$profile" == claude-only ]]; then
    # An owner's Boat skill for the provider this profile does not enable stays, even quoting the marker.
    docker exec "$container" sh -ec 'mkdir -p /data/.codex/skills/t3-boat
      printf "%s\n" "---" "name: t3-boat" "description: mine" "---" "" "Mine. $1" > /data/.codex/skills/t3-boat/SKILL.md' _ \
      '<!-- t3-boat: generated from the T3 Boat profile. t3-boat replaces and removes this file. -->'
    restart
    docker exec "$container" grep -Fq 'description: mine' /data/.codex/skills/t3-boat/SKILL.md
    status=$(status_output "$container")
    require 't3-boat status' "$status" '[ok] Global profile claude-only applied'
  fi
  [[ $(docker exec "$container" cat /data/.t3/userdata/environment-id) = "$environment" ]]
  docker exec "$container" t3 thread list --project /data/start-here --json |
    jq -e --arg id "$thread" 'any(.[]; .threadId == $id)' >/dev/null
  cleanup
  container=
  volume=
done

# The real latest release in a fresh codex-only volume, offline: the container has no network, so setup's
# `agent-playbook` choice fails and changes nothing; the release copied in attaches by its path, and restarts keep it.
profile=codex-only
volume=$(docker volume create)
start
release=/data/teams/$release_name
if [[ $kind == generic ]]; then
  copy_package "$release_name"
else
  docker exec "$container" cp -R /opt/t3-boat/playbook "$release"
fi
run_setup $'agent-playbook\n'"$release"$'\n\n\n\n'
setup_output=$(docker exec "$container" cat /data/setup-output)
require 't3-boat setup' "$setup_output" 'agent-playbook could not be downloaded: '
require 't3-boat setup' "$setup_output" "Attaching agent-playbook (version $release_version) at $release"
status=$(status_output "$container")
require 't3-boat status' "$status" '[ok] Global profile codex-only applied'
require 't3-boat status' "$status" "Playbook: agent-playbook (version $release_version) at $release, model set codex-only, team lead follows lead"
restart
status=$(status_output "$container")
require 't3-boat status' "$status" '[ok] Global profile codex-only applied'
require 't3-boat status' "$status" "Playbook: agent-playbook (version $release_version) at $release, model set codex-only, team lead follows lead"
docker exec "$container" grep -Fq "agent-playbook (version $release_version)" /data/.codex/skills/t3-boat/SKILL.md
cleanup
container=
volume=

# The bundled release stays selected when the image is replaced by one that bundles a newer release: setup copied it
# to the volume, and a container of the newer image still applies that copy. The newer image is this one with a
# changed version in its bundled team.json, as a later BUNDLE_PLAYBOOK=1 build would hold a later release.
if [[ $kind == bundled ]]; then
  profile=claude-only
  volume=$(docker volume create)
  start
  run_setup $'bundled\n\n\n\n'
  kept=/data/teams/$release_name
  status=$(status_output "$container")
  require 't3-boat status' "$status" "Playbook: agent-playbook (version $release_version) at $kept, model set claude-only, team lead follows lead"
  original_image=$image
  image=$(printf 'FROM %s\nUSER 0\nRUN jq ".version = \\"99.0.0\\"" /opt/t3-boat/playbook/team.json > /tmp/team.json && cat /tmp/team.json > /opt/t3-boat/playbook/team.json && rm /tmp/team.json\nUSER node:node\n' "$original_image" |
    docker build -q --network none -)
  restart
  [[ $(docker exec "$container" jq -r .version /opt/t3-boat/playbook/team.json) == 99.0.0 ]]
  status=$(status_output "$container")
  require 't3-boat status' "$status" '[ok] Global profile claude-only applied'
  require 't3-boat status' "$status" "Playbook: agent-playbook (version $release_version) at $kept, model set claude-only, team lead follows lead"
  docker exec "$container" grep -Fq "agent-playbook (version $release_version)" /data/.claude/skills/t3-boat/SKILL.md
  offered=$(printf '\n' | docker exec -i "$container" python3 -c \
    'import runpy; print(runpy.run_path("/opt/t3-boat/bin/t3-boat")["choose_playbook"]("claude-only", None))')
  require 'choose_playbook' "$offered" "'bundled' for agent-playbook (version 99.0.0) at /opt/t3-boat/playbook"
  newer_image=$image
  cleanup
  container=
  volume=

  # A bundled choice that T3 Boat v1.0.1 and earlier saved: the image's own folder, applied from there, with a record
  # whose label names the commit that version pinned, and no copy on the volume. A start of the newer image, offline,
  # finds neither that release in its image nor a saved copy, and cannot fetch the tag: nothing from the newer image
  # is applied and the record is kept. A start of an image that still bundles the release copies it to the volume, and
  # later starts of the newer image keep it, offline.
  image=$original_image
  volume=$(docker volume create)
  start
  run_setup $'bundled\n\n\n\n'
  docker exec -i "$container" python3 - <<'PYTHON'
import json, shutil, sys
sys.path.insert(0, "/opt/t3-boat/lib")
import boat_profile
state = boat_profile.read_state("claude-only")
shutil.rmtree(state["playbook"]["path"])
state["playbook"]["path"] = "/opt/t3-boat/playbook"
boat_profile.prepare("claude-only", state)
path = boat_profile.applied_path("claude-only")
record = json.loads(path.read_text())
label = record["playbook"]["label"]
earlier = label[:-1] + ", commit 4fec124cb74f)"
record["playbook"]["label"] = earlier
record["playbook"]["roles"] = {role: text.replace(label, earlier, 1) for role, text in record["playbook"]["roles"].items()}
path.write_text(json.dumps(record, indent=2) + "\n")
shutil.copy(path, "/data/earlier-record.json")
PYTHON
  docker exec "$container" test ! -e "$kept"
  image=$newer_image
  restart
  status=$(status_output "$container")
  require 't3-boat status' "$status" '[missing] Global profile claude-only applied'
  require 't3-boat status' "$status" 'Playbook: cannot be read: /opt/t3-boat/playbook: the bundled playbook this profile applied before the image was replaced could not be restored'
  require 'docker logs' "$(container_logs "$container")" "could not be restored after the image was replaced"
  docker exec "$container" cmp /data/profiles/claude-only.bundled-record.json /data/earlier-record.json
  docker exec "$container" test ! -e /data/profiles/claude-only.applied.json
  docker exec "$container" jq -e '.playbook.path == "/opt/t3-boat/playbook"' /data/profiles/claude-only.json >/dev/null
  if docker exec "$container" grep -rqs -e "version 99.0.0" /data/.claude/skills /data/.claude/CLAUDE.md; then echo "the newer image's release was applied" >&2; exit 1; fi
  image=$original_image
  restart
  require 'docker logs' "$(container_logs "$container")" "is kept at $kept"
  kept_status() {
    status=$(status_output "$container")
    require 't3-boat status' "$status" '[ok] Global profile claude-only applied'
    require 't3-boat status' "$status" "Playbook: agent-playbook (version $release_version) at $kept, model set claude-only, team lead follows lead"
    docker exec "$container" test ! -e /data/profiles/claude-only.bundled-record.json
    docker exec -i "$container" python3 - "$release_version" <<'PYTHON'
import json, sys
earlier = json.load(open("/data/earlier-record.json"))["playbook"]
applied = json.load(open("/data/profiles/claude-only.applied.json"))["playbook"]
label = f"agent-playbook (version {sys.argv[1]})"
assert applied["label"] == label, applied["label"]
assert applied["assignments"] == earlier["assignments"], "model assignments changed"
assert {role: text.replace(label, earlier["label"], 1) for role, text in applied["roles"].items()} == earlier["roles"]
PYTHON
  }
  kept_status
  image=$newer_image
  restart
  kept_status
  if docker exec "$container" grep -rqs -e "version 99.0.0" /data/.claude/skills /data/.claude/CLAUDE.md; then echo "the newer image's release was applied" >&2; exit 1; fi
  cleanup
  container=
  volume=
  docker rmi "$newer_image" >/dev/null
  image=$original_image
fi

# One host folder bind-mounted at both providers' skill folders, as `docker run -v DIR:/data/.codex/skills -v
# DIR:/data/.claude/skills` does: two paths with different realpaths that are one folder. For each profile, and so
# with either provider's path disabled, attach a package, refresh it unchanged and edited, then detach it; every
# start must leave the profile applied with its Boat skill and guides in place and the owner's own skill kept.
shared=$host_dir/shared-skills
mkdir "$shared"
docker run --rm -u 0 --network none --entrypoint chown -v "$shared:/skills" "$image" node:node /skills
mounts=(--mount "type=bind,src=$shared,dst=/data/.codex/skills" --mount "type=bind,src=$shared,dst=/data/.claude/skills")
bind_check() {  # PROFILE MODE: playbook or generic
  local status base guides
  status=$(status_output "$container")
  require 't3-boat status' "$status" "[ok] Global profile $1 applied"
  docker exec "$container" test -f "/data/profiles/$1.applied.json"
  docker exec "$container" sh -ec '[ "$(stat -c %d:%i /data/.codex/skills)" = "$(stat -c %d:%i /data/.claude/skills)" ]
    [ "$(realpath /data/.codex/skills)" != "$(realpath /data/.claude/skills)" ]'
  for base in .codex .claude; do
    docker exec "$container" grep -Fq '# Boat project workflow' "/data/$base/skills/t3-boat/SKILL.md"
    guides=$(docker exec "$container" sh -c 'ls -d "$1"/playbook-harbor-crew-* 2>/dev/null | wc -l' _ "/data/$base/skills")
    if [[ $2 == playbook ]]; then
      [[ $guides == 3 ]] || { echo "$1: expected 3 guides under /data/$base/skills, found $guides" >&2; exit 1; }
      docker exec "$container" sh -c 'grep -Fq INSTRUCTIONS-FOR-rigger "$1"/playbook-harbor-crew-rigger-*/SKILL.md' _ "/data/$base/skills"
    else
      [[ $guides == 0 ]] || { echo "$1: $guides guides left under /data/$base/skills after detaching" >&2; exit 1; }
    fi
  done
  docker exec "$container" grep -Fq 'my notes' /data/.claude/skills/team-notes/SKILL.md
}
for profile in codex-only claude-only codex+claude; do
  docker run --rm -u 0 --network none --entrypoint sh -v "$shared:/skills" "$image" -c 'rm -rf /skills/* && mkdir /skills/team-notes && printf "%s\n" --- "name: team-notes" "description: mine" --- "" "my notes" > /skills/team-notes/SKILL.md && chown -R node:node /skills'
  volume=$(docker volume create)
  # The mount points are made in the volume first, by the container user, as an owner's earlier start would.
  docker run --rm --network none --entrypoint mkdir -v "$volume:/data" "$image" -p /data/.codex/skills /data/.claude/skills
  extra=("${mounts[@]}")
  start
  (umask 077; crew_package)
  copy_package crew
  case $profile in
    claude-only) lead='{"provider": "claudeAgent", "model": "claude-opus-5-5", "effort": "high"}' ;;
    *) lead='{"provider": "codex", "model": "gpt-6.2-astra", "effort": "high"}' ;;
  esac
  attached='{"path": "/data/teams/crew", "model_set": null, "lead_role": "rigger"}'
  docker exec "$container" sh -c 'mkdir -p /data/profiles && printf "%s\n" "$1" > "/data/profiles/$2.json"' _ \
    "{\"lead\": $lead, \"playbook\": $attached}" "$profile"
  docker exec "$container" sh -c 'printf "{\"profile\": \"%s\"}\n" "$1" > /data/profiles/selection.json' _ "$profile"
  for step in attach refresh; do restart; bind_check "$profile" playbook; done
  docker exec "$container" sh -c 'printf "EDITED-RIGGER\n" >> /data/teams/crew/people/rigger/ROLE.md'
  restart
  bind_check "$profile" playbook
  docker exec "$container" sh -c 'grep -lq EDITED-RIGGER /data/.claude/skills/playbook-harbor-crew-rigger-*/SKILL.md'
  docker exec "$container" sh -c 'printf "%s\n" "$1" > "/data/profiles/$2.json"' _ "{\"lead\": $lead, \"playbook\": null}" "$profile"
  for step in detach refresh; do restart; bind_check "$profile" generic; done
  [[ $(docker exec "$container" ls /data/.codex/skills | sort | tr '\n' ' ') == "t3-boat team-notes " ]] ||
    { echo "unexpected entries in the shared skills folder" >&2; exit 1; }
  cleanup
  container=
  volume=
  extra=()
done
