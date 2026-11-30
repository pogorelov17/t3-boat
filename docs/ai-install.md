# Installing T3 Boat with an AI agent

An AI agent that installs T3 Boat must follow every rule on this page before it runs any command; the owner makes every setup choice.

## Installation contract

**Installing with an AI agent?** A request to install T3 Boat authorizes infrastructure work, not setup decisions. On a fresh volume, the first `t3-boat setup` prints `OWNER_INPUT_REQUIRED` and exits without reading answers. The agent must show that block to the owner, stop its turn and wait. It must not rerun setup with `--owner-approved` until the owner replies.

The agent must obtain explicit choices of provider profile, playbook, project and whether it may accept setup's recommended lead model. It must not infer them from the installing agent, this repository URL or an omitted answer. If a playbook is selected, setup inherits a role literally named `lead` and the one model set whose providers exactly match the chosen provider profile. The agent must show and wait only for choices that remain unresolved. It must never press **Enter**, choose `none`, defer the project or select a model on the owner's behalf.

- **Provider profile:** setup asks separately whether to connect Codex with ChatGPT and Claude Code with Claude. Codex only uses `codex-only`; Claude only uses `claude-only`; both use `codex+claude`; neither stops the installation without changing the saved choice.
- **Playbook:** choose no playbook, the suggested `agent-playbook`, or a custom package path. The agent must not download or attach one until you choose it. If setup cannot inherit a unique lead role or provider-matching model set, the agent must show the remaining choices and wait.
- **Project:** provide the GitHub repository you want workers to use, or explicitly defer it and start with an idea. The T3 Boat repository named in an install request is only the installation source unless you explicitly select it as your project.

## Choose a playbook

These rules apply at the **Playbook** prompt of [Choose a playbook](setup.md#choose-a-playbook-optional).

An AI installer must stop before the **Playbook** prompt, present the [choices](setup.md#choose-a-playbook-optional) and wait for the owner. It must not press **Enter**, enter `agent-playbook` or answer any unresolved role or model-set prompt on the owner's behalf. It may recommend a choice and explain it.

## Connect your accounts and verify a worker

These rules apply to [Connect your accounts and verify a worker](setup.md#connect-your-accounts-and-verify-a-worker).

An AI installer must ask which path you want and wait; it must not silently defer the repository or substitute the installation repository.

An AI installer must not answer the playbook, unresolved lead role, unresolved model set, lead model or repository prompts for the owner. It must pause at each undecided choice and must not ask again for a choice setup reports as inherited. After setup, it must run `docker exec t3-boat t3-boat status` and report the exact profile; playbook name, version and commit or `none`; lead role and model set when present; lead model; repository URL or an explicit defer; Boat environment and credential profile; providers and models that replied; the temporary VM ID and confirmed deletion; and whether that VM read the selected repository's refs. It must not report repository setup as complete while status says access is deferred.

## Connect your devices

These rules apply to [Remote access](remote-access.md).

**Installing with an AI agent?** It must offer T3 Connect first for a remote server. It must not create or ask the owner to paste a `127.0.0.1` pairing link unless the owner chooses the [direct SSH route](remote-access.md#use-a-direct-ssh-route-instead-of-t3-connect). Creating a pairing link does not open an SSH tunnel.

An installer must never say the tunnel is open unless it started and verified the `ssh -L` command.
