#!/bin/sh
# Entry of the coordinator container: a T3 Boat profile whose lead is the deterministic stub, then `t3-boat serve`.
set -eu
mkdir -p "$HOME/profiles" "$HOME/.t3/userdata" "$HOME/projects/sample/repo"
if [ ! -f "$HOME/profiles/selection.json" ]; then
  printf '{"profile": "codex+claude"}\n' > "$HOME/profiles/selection.json"
  printf '{"lead": {"provider": "claudeAgent", "model": "stub-lead", "effort": "high"}, "playbook": null}\n' \
    > "$HOME/profiles/codex+claude.json"
  cat > "$HOME/.t3/userdata/settings.json" <<'JSON'
{"providerInstances": {"claudeAgent": {"driver": "claudeAgent", "enabled": true,
  "environment": [{"name": "STUB_LEAD_LOG", "value": "/tmp/nwt-coord/stub-lead.log", "sensitive": false}],
  "config": {"binaryPath": "/opt/nwt/harness/stub_lead.py", "customModels": ["stub-lead"]}}}}
JSON
  cd "$HOME/projects/sample/repo"
  git init -q
  git config remote.origin.url https://github.com/sample/repo.git
  git config boat.environment sim
fi
exec t3-boat serve
