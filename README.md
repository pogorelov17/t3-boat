<h1 align="center">⛵ T3 Boat</h1>

<p align="center"><strong>Run a team of coding agents on disposable Boat VMs from T3 Code.</strong></p>

<p align="center">
  <a href="https://github.com/pogorelov17/t3-boat/actions/workflows/release.yml"><img alt="CI" src="https://github.com/pogorelov17/t3-boat/actions/workflows/release.yml/badge.svg?branch=main"></a>
  <a href="https://hub.docker.com/r/pogorelov17/t3-boat"><img alt="amd64 + arm64" src="https://img.shields.io/badge/docker-amd64%20%2B%20arm64-0284c7?logo=docker&amp;logoColor=white"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> · <a href="https://github.com/pogorelov17/t3-boat/releases/latest">Latest release ↗</a> · <a href="https://hub.docker.com/r/pogorelov17/t3-boat">Docker Hub ↗</a> · <a href="https://github.com/pogorelov17/agent-playbook">Agent Playbook ↗</a>
</p>

T3 Boat runs T3 Code in a Docker container on your Linux server. You discuss a task with a team lead in T3, using Codex, Claude or both. When the work touches a repository, the lead writes an explicit brief for an agent on a fresh Boat VM and reports the outcome back in your chat. The agent is an ordinary T3 subagent of your chat: its row, questions, secret requests and transcript stay on your server, while its Codex or Claude process runs on the VM.

```mermaid
%%{init: {"flowchart": {"curve": "basis", "rankSpacing": 30, "nodeSpacing": 26}}}%%
flowchart TB
    U(["You · ask in a T3 chat"]):::endpoint

    subgraph SERVER["Your server · T3"]
        direction LR
        L["Team lead<br/>writes an explicit brief"]:::lead
        P["Playbook · optional<br/>defines roles and sequence"]:::optional
        P -. guides .-> L
    end

    subgraph VM["Disposable Boat VM"]
        W["Worker's Codex or Claude process<br/>does the work in the brief"]:::work
    end

    R["Team lead<br/>posts the update, then deletes the VM"]:::lead
    S(["You · see the update in your chat"]):::endpoint

    U --> SERVER
    SERVER -->|brief| VM
    VM -->|result| R
    R --> S

    classDef lead fill:#e0f2fe,stroke:#0284c7,color:#0c4a6e
    classDef work fill:#f0fdfa,stroke:#0d9488,color:#134e4a
    classDef endpoint fill:#f5f3ff,stroke:#8b5cf6,color:#4c1d95
    classDef optional fill:#fffbeb,stroke:#d97706,color:#78350f,stroke-dasharray:4 3
    style SERVER fill:#f8fafc,stroke:#cbd5e1,color:#64748b
    style VM fill:#f8fafc,stroke:#cbd5e1,stroke-dasharray:5 5,color:#64748b
```

## How workers run

The lead starts each worker with `boat-worker start` from the project's stub on your server. It creates one Boat VM, prepares the worker's provider (Codex or Claude) and instructions there, and adds one T3 provider instance named `boat-VM_ID` on your server for that VM only. The lead then delegates with T3's own `delegate_task` to that instance. The result is a normal subagent row in your chat that you can open, answer and reread; only the provider process runs on the VM.

- **Models.** An attached playbook's role assignment decides each worker's provider, model and effort (`boat-worker start ROLE`, with `--instance N` for a role with several entries); a family is resolved to the newest model T3 discovers on that VM. Without a role, a worker runs the lead model unless the lead chooses another for the brief. You never select a provider for a worker; the lead's own model and instances are never changed.
- **Connection.** Each run has one relay on your server: a single reverse forward from the VM, shared by all of its provider processes and T3's provider checks, to a proxy that passes only T3's `/mcp` endpoint. No other port of your server is reachable from the VM.
- **Workspace.** A Codex thread whose T3 workspace is a managed scratch folder keeps that exact absolute path on its Boat VM, including as the provider's initial/default working directory. Bootstrap prepares only the fixed scratch root; it does not change the ownership or permissions of that root's ancestors. The unprivileged worker then creates or verifies only a validated direct child before Codex starts there or receives a `thread/start`, `thread/resume`, `thread/fork` or `turn/start` request. Every existing component is opened without following symlinks before any creation, an existing child's contents are kept, and no coordinator files are copied. The checked and credential-scrubbed request is forwarded only after its exact cwd is ready; a symlink, mismatch or creation failure ends that provider's input instead. Project folders and every other path keep their existing behaviour.
- **Authority.** T3's MCP credential never leaves your server: the VM gets an opaque credential per provider process, valid only while that process runs (the relay checks on every request), and MCP session IDs that only that credential can use. The VM receives the project's repository only as `https://github.com/OWNER/REPO.git`; a stub origin with credentials, a query or a fragment is refused before any VM is created. A worker can call only `request_secret` and `send_to_user` for its own thread; every other T3 tool and method (other threads, projects, environments, delegation) is refused on your server before T3 sees it, and T3's tool list shows the worker only those two. Every frame and argument T3 sends a worker's provider, T3's own MCP URL included, and the whole command that starts it on the VM pass a final check on your server before they are sent: a frame that would still hold a known T3 token, as bytes or anywhere in its decoded JSON, is never sent, and that provider's input ends; an argument or command that would is refused before anything starts on the VM. A provider process is admitted to its run, and its identity recorded, before it starts anything; it starts nothing once the run has been stopped, and the stop finds and ends every provider admitted before it.
- **Secrets.** When a worker asks for a secret as a file, T3 writes that one file on your server; the relay copies exactly that file to the same path on that worker's VM, atomically (each copy stages in a private file of its own and is published with one rename), before the worker receives the path. Nothing else is copied, and simultaneous requests never receive each other's file.
- **Cleanup.** After copying the result into the chat, the lead runs `boat-worker stop VM_ID`. It retires the run on your server (the instance is kept disabled, so the row keeps its name and history; the worker's provider processes end and the relay stops, and the run counts as retired only once both are verified to have stopped), deletes the VM and waits for Boat to confirm the deletion. Both parts are recorded separately and each is attempted even if the other fails. The deletion is recorded before Boat is asked, and a step counts as done only once its outcome is saved on your server; until both parts are done and saved the command exits non-zero, and running it again finishes only what is left. A retry resumes the recorded deletion operation by its ID, also one Boat completed whose confirmation was not saved, and requests a new deletion only when Boat reports exactly `failed` for that operation of that VM; any other status (blank, missing, spelled otherwise, or one T3 Boat does not know) leaves the outcome unknown (`deletion-unknown`), keeps the operation ID and is resumed by it, never replaced by a new request. A deletion that an earlier version recorded with Boat's own status and its operation ID (such as `requested`) is resumed by that ID the same way, and a confirmation an earlier version recorded without its evidence counts only once `boat deletion status` reports that operation `completed` for that VM; any other answer leaves the record as it is, requests nothing and exits non-zero. Until then `boat-worker list` shows it as `deletion-unverified:OPERATION`, never as a deletion. If a deletion was requested but its operation ID is unknown (Boat never answered, or the ID could not be saved), stop asks Boat about the VM: when Boat reports it gone, the deletion is confirmed (`deleted:vm-absent` in `boat-worker list`); otherwise the command exits non-zero, names the VM and the unknown outcome, and requests nothing until Boat shows the VM gone (deleted, or ended by Boat once its lifetime runs out; see [Worker VM lifetime](#worker-vm-lifetime)). A start that fails deletes its VM the same way, including a VM that Boat created before its creation failed. If a stop released the run meanwhile, the failed start's rollback counts that release only on the same proof as a stop. Without that proof, it leaves the record and the provider instance as they are, requests no deletion and warns that the start was not rolled back. One release of a run happens at a time, decided from the run's saved record: a second `boat-worker stop`, or a stop during a failed start's rollback, waits for the first (at most four minutes, then it exits non-zero having changed nothing) and then finishes only what is left, so the VM is never deleted twice and a recorded deletion is never overwritten. A release never works from a copy of the run's saved record: if that record cannot be read, is not a record T3 Boat writes for the run (a field missing or of another type, or parts that contradict each other or its state, such as a deletion without its status, or one marked confirmed without the evidence that confirmed it or with an error), or is gone after the start saved it, `boat-worker stop` (and a failed start's rollback, which then says it was not rolled back) changes nothing, requests no deletion and exits non-zero; once the record reads again, `boat-worker stop VM_ID` finishes the release. Before the instance is disabled and its provider processes end, stop detaches the run's live T3 sessions from their threads with T3's own `provider-session.detach` and waits until T3 reports each detach done, so a child whose turn completed shows no provider error once its VM is gone. All of it (reading T3's database, T3's session token, the RPC calls, retries and waits) takes at most 30 seconds in total; nothing new starts after that. Only sessions of the run's own instance are detached, every thread of each, whatever the length of the child's thread ID; a session T3 already marked failed, such as one whose provider exited unexpectedly, keeps its error. Stop finds them in T3's database, read-only, and never writes to it. If T3 cannot be reached, a detach fails or does not finish in time (also one an interrupted earlier stop dispatched), stop warns and goes on with the release; T3 may then show a provider error on that child, and its transcript is unaffected. If T3's settings cannot be read to verify that the instance is the run's (for example, the state lock cannot be taken), stop detaches nothing and warns; the rest of the release runs as before and reports the problem. `boat-worker list` shows each readable run with its retirement and deletion state. If the record fails the same validation used by `stop`, the row shows `invalid-record` and leaves the outcome fields blank (`-`).
- **Linked workers.** `boat-worker start --linked [ROLE]` keeps the earlier mode, in which the VM runs its own T3 linked as an environment; the lead uses it only when you ask for it.

### Worker VM lifetime

Boat gives every new worker VM a lifetime of one hour (`boat new --ttl 3600`). A native worker's VM does not end while its child is still working: the run's relay on your server renews it. At most once a minute it checks the run, and it renews the VM only while all of these hold:

- the run is starting or active (not stopped);
- a T3 thread bound to the run's provider instance (`boat-VM_ID`) is `running`; if T3 cannot tell (its database is missing or cannot be read, a thread's status cannot be read or is empty, or asking takes more than 30 seconds in all), the relay logs that and counts the turn as running;
- the VM is younger than `max_lifetime`.

When at most `renew_before_expiry` is left, the relay runs `boat extend VM_ID --ttl EXTEND_BY --json`, which gives the VM `extend_by` from now, and saves the new expiry in the run's record. A renewal that fails is logged to the run's `relay.log` (`/data/.t3-boat/runs/VM_ID/relay.log`) and tried again a minute later, until the VM expires. Once the child's turn has ended, the VM is no longer renewed and Boat ends it when its time runs out, unless `boat-worker stop` deletes it first. The parent chat is not messaged about renewals. Linked workers (`--linked`) are never renewed. The relay decides from the run's record and the time read again just before it asks Boat, so a run that `boat-worker stop` has ended, or a VM that has reached `max_lifetime` meanwhile, is not renewed; and `boat-worker stop` ends a renewal still waiting for T3 or Boat at once instead of waiting for it.

| Setting | Default | Meaning |
| --- | --- | --- |
| `renew_before_expiry` | `15m` | Renew once at most this much lifetime is left. |
| `extend_by` | `1h` | The lifetime a renewal gives the VM from now. |
| `max_lifetime` | `12h` | No renewal once the VM is this old; it bounds what one run can cost. |

A value is a positive whole number of seconds, or one followed by `s`, `m` or `h` (`900`, `15m`, `1h`), with nothing around it (` 2h ` is invalid). `renew_before_expiry` must be shorter than `extend_by`. Each setting is resolved on its own: the default, then the `vm_lifetime` section of the profile file (`/data/profiles/PROFILE.json`, for example `codex+claude.json`), then the project stub's local git config. An invalid value makes `boat-worker start` fail before it creates a VM, with a message that names the key. Each run keeps the settings it started with.

```json
{"lead": {"...": "..."}, "playbook": null,
 "vm_lifetime": {"renew_before_expiry": "10m", "extend_by": "2h", "max_lifetime": "8h"}}
```

After you edit the profile file, restart the container or rerun `t3-boat setup` so the change is applied; setup keeps the section. For one project, set it in that project's stub (`/data/projects/OWNER/REPO`):

```sh
docker exec -w /data/projects/OWNER/REPO t3-boat git config --local boat.vm.extend-by 2h
# likewise boat.vm.renew-before-expiry and boat.vm.max-lifetime; --unset returns to the profile or default
```

## Quick start

### AI agent installation contract

**Installing with an AI agent?** A request to install T3 Boat authorizes infrastructure work, not setup decisions. On a fresh volume, the first `t3-boat setup` prints `OWNER_INPUT_REQUIRED` and exits without reading answers. The agent must show that block to the owner, stop its turn and wait. It must not rerun setup with `--owner-approved` until the owner replies.

The agent must obtain explicit choices of provider profile, playbook, project and whether it may accept setup's recommended lead model. It must not infer them from the installing agent, this repository URL or an omitted answer. If a playbook is selected, setup inherits a role literally named `lead` and the one model set whose providers exactly match the chosen provider profile. The agent must show and wait only for choices that remain unresolved. It must never press **Enter**, choose `none`, defer the project or select a model on the owner's behalf.

- **Provider profile:** setup asks separately whether to connect Codex with ChatGPT and Claude Code with Claude. Codex only uses `codex-only`; Claude only uses `claude-only`; both use `codex+claude`; neither stops the installation without changing the saved choice.
- **Playbook:** choose no playbook, the suggested `agent-playbook`, or a custom package path. The agent must not download or attach one until you choose it. If setup cannot inherit a unique lead role or provider-matching model set, the agent must show the remaining choices and wait.
- **Project:** provide the GitHub repository you want workers to use, or explicitly defer it and start with an idea. The T3 Boat repository named in an install request is only the installation source unless you explicitly select it as your project.

You need a Linux server with curl and [Docker Engine](https://docs.docker.com/engine/install/) (AMD64 or ARM64), a Boat account that can start a small VM, a GitHub account and the subscriptions for your profile. A repository is optional.

### 1. Start the container

Run this on the server. It looks up the [latest release](https://github.com/pogorelov17/t3-boat/releases/latest) and pulls its image from Docker Hub:

```sh
VERSION=$(curl -fsSLo /dev/null -w '%{url_effective}' https://github.com/pogorelov17/t3-boat/releases/latest |
  sed -n 's|.*/releases/tag/v\([0-9][0-9.]*\)$|\1|p')
echo "T3 Boat ${VERSION:?could not resolve the latest release}" &&
  docker pull "pogorelov17/t3-boat:$VERSION"
```

Start it on a new volume. No provider is selected by this command; T3 shows the container hostname as its display name.

```sh
docker run -d --name t3-boat --hostname "$(hostname -s)" --restart unless-stopped \
  -p 127.0.0.1:3773:3773 \
  -v t3-boat-data:/data \
  "pogorelov17/t3-boat:${VERSION:?run the commands above first}"
```

Use a fresh data volume for a clean install. If another container uses `t3-boat-data`, choose a new volume name to keep your previous chat history. To build the image yourself instead, run `docker build -t t3-boat:custom .` from a checkout of this repository and start that tag.

### 2. Choose a playbook (optional)

Setup asks for a playbook right after sign-in, so decide before you run it. Without one, the lead briefs a generic worker for each task and decides how many to start and in what order. A playbook is an external package, a `team.json` manifest with role guides, that defines the roles, their instructions, their sequence and optionally their models. T3 Boat reads it as data and only launches its workers. It applies to every project of this profile and adds nothing to your repositories.

An AI installer must stop before the **Playbook** prompt, present the choices below and wait for the owner. It must not press **Enter**, enter `agent-playbook` or answer any unresolved role or model-set prompt on the owner's behalf. It may recommend a choice and explain it.

At the **Playbook** prompt, enter one of these:

- **Enter** for none: a generic worker. This is the default on a fresh install.
- `agent-playbook` to download [agent-playbook](https://github.com/pogorelov17/agent-playbook) in the version selected for this T3 Boat release.
- The path of a package inside the container, such as your own package under `/data/teams`.

To use the current [agent-playbook main branch](https://github.com/pogorelov17/agent-playbook/tree/main) instead, run this before setup and enter `/data/teams/agent-playbook-main` at the prompt:

```sh
docker exec t3-boat git clone --depth 1 --branch main https://github.com/pogorelov17/agent-playbook /data/teams/agent-playbook-main
```

When you attach a package, setup uses its `lead` role automatically when present. It also uses the single compatible model set whose providers exactly match the selected provider profile. Setup asks only when either choice is still ambiguous; selecting Codex plus Claude once therefore also selects a unique Codex-plus-Claude playbook set.

### 3. Connect your accounts and verify a worker

Before you start, decide whether to attach a project now. If you do, complete both sides:

- **T3:** give setup the project's GitHub URL so it creates or attaches the project instead of leaving repository access deferred. Do not reuse the T3 Boat installation URL unless this is the project you explicitly chose.
- **Boat:** choose a private worker environment whose credential profile, under **Agents & Proxying**, connects the same subscriptions as your profile. Grant the Boat GitHub App access to this repository with **Contents** and **Pull requests** write permissions. [Boat environments](https://docs.boat.dev/environments/access) · [Worker subscriptions](https://docs.boat.dev/ai-credentials)

If you are not ready to choose a repository, explicitly defer it and use **Start here**. An AI installer must ask which path you want and wait; it must not silently defer the repository or substitute the installation repository.

```sh
docker exec -it t3-boat t3-boat setup
```

On a fresh volume this command only prints the owner questions and stops. After the owner answers them, continue with:

```sh
docker exec -it t3-boat t3-boat setup --owner-approved
```

Saving a new provider profile deliberately stops setup once and asks for a container restart. Restart it and rerun the ordinary setup command; this makes the already-running T3 process load the selected providers before model discovery.

Setup asks, in this order:

1. **Provider subscriptions:** answer `yes` or `no` separately for Codex with ChatGPT and Claude Code with Claude. A fresh setup accepts no default and stops if both answers are `no`.
2. **Sign in** to each selected provider. Valid sessions are reused.
3. **Playbook:** press **Enter** for a generic worker, or enter your explicit choice from [step 2](#2-choose-a-playbook-optional). Setup reports an inherited `lead` role and exact provider-matching model set; explicitly choose only an unresolved role or model set when offered.
4. **Lead model:** the model and reasoning level of your chats, which every worker also opens with. Press **Enter** to accept the one shown, or type `edit` to choose another.
5. **GitHub repository URL:** enter the project URL you chose, or press **Enter** only if you explicitly chose to defer it and start with an idea in **Start here**.
6. **Boat:** approve the device login if prompted, select the worker environment you prepared and confirm the repository attachment if prompted.

Setup then checks the connections on a temporary VM, deletes it and finishes with **Setup verified**. For an attached repository, the check must authenticate to GitHub from that VM and read the repository's refs; access only on the T3 server is not enough.

An AI installer must not answer the playbook, unresolved lead role, unresolved model set, lead model or repository prompts for the owner. It must pause at each undecided choice and must not ask again for a choice setup reports as inherited. After setup, it must run `docker exec t3-boat t3-boat status` and report the exact profile; playbook name, version and commit or `none`; lead role and model set when present; lead model; repository URL or an explicit defer; Boat environment and credential profile; providers and models that replied; the temporary VM ID and confirmed deletion; and whether that VM read the selected repository's refs. It must not report repository setup as complete while status says access is deferred.

**Change it later.** Run the same setup command again. Keep the saved provider profile or explicitly choose to change its subscriptions, change the lead model (type `edit`), attach another playbook or detach it with `none`, or add a repository by entering its URL. Where setup shows a saved default, press **Enter** to keep it. To check the installation without starting a VM, run `docker exec t3-boat t3-boat status`.

**Change role models without rebuilding.** With a playbook attached, inspect the effective assignment and its source, then inspect the models currently selectable by T3:

```sh
docker exec t3-boat t3-boat roles
docker exec t3-boat t3-boat roles models
```

An explicit owner request may use another available model for one delegation without saving it. To persist a change for future workers, name either a model family or an exact model:

```sh
docker exec t3-boat t3-boat roles set ROLE --provider PROVIDER --family FAMILY --effort EFFORT
docker exec t3-boat t3-boat roles set ROLE --provider PROVIDER --model MODEL --effort EFFORT
docker exec t3-boat t3-boat roles reset ROLE
docker exec t3-boat t3-boat roles reset --all
```

`set` validates the enabled subscription and the live model catalog, then atomically updates the profile, generated lead skill and applied worker record. It affects future delegations; already-running workers keep their launch model. No image rebuild or container restart is needed. The lead model itself remains a setup choice.

### 4. Connect your devices and open your first chat

For a remote server, use T3 Connect. Link the container to the T3 Connect account you want to use on every device:

```sh
docker exec -it t3-boat t3 connect --headless
```

Open the browser URL it prints, sign in and approve the displayed code. Between tasks, restart the container to apply the link, then check it:

```sh
docker restart t3-boat
docker exec t3-boat t3 connect status --base-dir /data/.t3
```

On each Mac, phone or browser, sign in to the same T3 Connect account and select this environment. The server and container must stay running. This route needs no public port, SSH tunnel or localhost pairing link.

**Installing with an AI agent?** It must offer T3 Connect first for a remote server. It must not create or ask the owner to paste a `127.0.0.1` pairing link unless the owner chooses the direct SSH route below. Creating a pairing link does not open an SSH tunnel.

<details>
<summary><strong>Use a direct SSH route instead of T3 Connect</strong></summary>

On the client computer, start the port forward and keep this command running:

```sh
ssh -N -L 127.0.0.1:3773:127.0.0.1:3773 -o ExitOnForwardFailure=yes USER@SERVER
```

Only after that command remains running without an error, create a pairing link on the server:

```sh
docker exec -it t3-boat t3 auth pairing create --ttl 5m --base-url http://127.0.0.1:3773
```

Open the URL on that client, or paste it into **Settings → Environments → Add environment → Remote link**. Issue a fresh link for each client. An installer must never say the tunnel is open unless it started and verified the `ssh -L` command.

</details>

If you skipped the repository URL, open **Start here** to plan your idea. When you are ready to delegate project work, rerun setup with the repository URL.

Open a chat in your repository and describe the task. For example:

> Fix the failing date test, explain why it broke and open a pull request with the fix.

The lead turns this into a brief for a worker and posts updates like the example at the top of this page. If you attached a playbook, its roles and sequence already apply; you do not need to mention them.
