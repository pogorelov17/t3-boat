<h1 align="center">⛵ T3 Boat</h1>

<p align="center"><strong>Run a team of coding agents on disposable Boat VMs from T3 Code.</strong></p>

<p align="center">
  <a href="https://github.com/pogorelov17/t3-boat/actions/workflows/release.yml"><img alt="CI" src="https://github.com/pogorelov17/t3-boat/actions/workflows/release.yml/badge.svg?branch=main"></a>
  <a href="https://hub.docker.com/r/pogorelov17/t3-boat"><img alt="amd64 + arm64" src="https://img.shields.io/badge/docker-amd64%20%2B%20arm64-0284c7?logo=docker&amp;logoColor=white"></a>
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> · <a href="https://github.com/pogorelov17/t3-boat/releases/latest">Latest release ↗</a> · <a href="https://hub.docker.com/r/pogorelov17/t3-boat">Docker Hub ↗</a> · <a href="https://github.com/pogorelov17/agent-playbook">Agent Playbook ↗</a>
</p>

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

T3 Boat runs T3 Code on your own Linux server, where you plan work with an AI team lead in an ordinary chat. When a task needs code, the lead briefs a coding agent on a fresh, disposable VM and brings the result back to your chat. You talk to one lead; the agents work on machines that are deleted once they finish.

## Why T3 Boat

- **Isolated work.** Every worker runs on its own disposable VM, never on your server.
- **Your data stays home.** Chats, questions and history stay on your server.
- **Credentials stay home too.** T3 credentials never leave your server; a worker can only ask you for a secret.
- **Nothing left running.** A VM lives while its agent works and is deleted after.
- **Your choice of model.** Use Codex, Claude or both.
- **Optional playbook.** Attach a playbook to give your team roles and models, or start without one.
- **Any device.** Follow and answer your agents from a Mac, phone or browser through T3 Connect.

## Quick start

**Installing with an AI agent? It must follow [docs/ai-install.md](docs/ai-install.md) before running anything.**

You need: a Linux server with curl and [Docker Engine](https://docs.docker.com/engine/install/) (AMD64 or ARM64) · a Boat account that can start a small VM · a GitHub account · the subscriptions for your profile (Codex, Claude or both) · a repository, optionally.

**1. Start the container.** Run this on your server to pull the latest release and start it on a new volume. No provider is selected by this command; you choose them in setup.

```sh
VERSION=$(curl -fsSLo /dev/null -w '%{url_effective}' https://github.com/pogorelov17/t3-boat/releases/latest |
  sed -n 's|.*/releases/tag/v\([0-9][0-9.]*\)$|\1|p')
echo "T3 Boat ${VERSION:?could not resolve the latest release}" &&
  docker pull "pogorelov17/t3-boat:$VERSION"
```

```sh
docker run -d --name t3-boat --hostname "$(hostname -s)" --restart unless-stopped \
  -p 127.0.0.1:3773:3773 \
  -v t3-boat-data:/data \
  "pogorelov17/t3-boat:${VERSION:?run the commands above first}"
```

**2. Run setup.** On a fresh volume, run the first command to see the questions, run the second once you have your answers, then follow its instruction to restart the container and rerun the first command. Setup asks for your provider subscriptions and sign-in, an optional playbook, the lead model, a GitHub repository (or to defer it) and a Boat worker environment, then verifies a worker on a temporary VM; see [docs/setup.md](docs/setup.md).

```sh
docker exec -it t3-boat t3-boat setup
```

```sh
docker exec -it t3-boat t3-boat setup --owner-approved
```

**3. Connect your devices.** Link the container to your T3 Connect account, open the URL it prints and approve the code, then restart the container and check the link. On each Mac, phone or browser, sign in to the same T3 Connect account and select this environment; for a direct SSH route instead, see [docs/remote-access.md](docs/remote-access.md).

```sh
docker exec -it t3-boat t3 connect --headless
```

```sh
docker restart t3-boat
docker exec t3-boat t3 connect status --base-dir /data/.t3
```

**4. Open your first chat.** Open a chat in your repository and describe the task, such as “Fix the failing date test, explain why it broke and open a pull request with the fix”; the lead turns it into a brief for a worker on a fresh VM and posts the result in your chat. If you deferred the repository, open **Start here** to plan your idea, then rerun setup with the repository URL to enable workers.

## Learn more

- [How it works](docs/how-it-works.md): how a worker runs: its model, connection, workspace, authority, secrets and cleanup.
- [Worker VM lifetime](docs/vm-lifetime.md): how long a worker VM lives, when it is renewed and the settings that bound it.
- [Setup](docs/setup.md): every step and question of setup, choosing a playbook, changing your choices later and role models.
- [Remote access](docs/remote-access.md): T3 Connect in detail, and the direct SSH route.
- [Installing with an AI agent](docs/ai-install.md): the rules an AI agent follows when it installs T3 Boat for you.
