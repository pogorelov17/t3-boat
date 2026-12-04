# Setup

This page walks through installing T3 Boat in full: the container, the playbook choice, every setup question and how to change your choices later.

An AI agent installing T3 Boat must also follow [Installing T3 Boat with an AI agent](ai-install.md).

You need a Linux server with [Docker Engine](https://docs.docker.com/engine/install/) (AMD64 or ARM64), a Boat account that can start a small VM, a GitHub account and the subscriptions for your profile. A repository is optional.

## Start the container

Run this on the server. It starts the latest release from Docker Hub on a new volume. No provider is selected by this command; T3 shows the container hostname as its display name.

```sh
docker run -d --name t3-boat --hostname "$(hostname -s)" --restart unless-stopped \
  -p 127.0.0.1:3773:3773 \
  -v t3-boat-data:/data \
  pogorelov17/t3-boat:latest
```

Use a fresh data volume for a clean install. If another container uses `t3-boat-data`, choose a new volume name to keep your previous chat history. To build the image yourself instead, run `docker build -t t3-boat:custom .` from a checkout of this repository and start that tag.

## Choose a playbook (optional)

Setup asks for a playbook right after sign-in, so decide before you run it. Without one, the lead briefs a generic worker for each task and decides how many to start and in what order. A playbook is an external package, a `team.json` manifest with role guides, that defines the roles, their instructions, their sequence and optionally their models. T3 Boat reads it as data and only launches its workers. It applies to every project of this profile and adds nothing to your repositories.

AI installer: follow [Choose a playbook](ai-install.md#choose-a-playbook) before this prompt.

At the **Playbook** prompt, enter one of these:

- **Enter** for none: a generic worker. This is the default on a fresh install.
- `agent-playbook` to download the [latest release](https://github.com/pogorelov17/agent-playbook/releases/latest) of [agent-playbook](https://github.com/pogorelov17/agent-playbook) into `/data/teams/agent-playbook-VERSION` and attach it. Setup asks GitHub Releases over HTTPS which stable release is the latest (through GitHub's API, or through the repository's [latest-release link](https://github.com/pogorelov17/agent-playbook/releases/latest) while the API rate-limits your server's address), fetches its tag from the official repository, and attaches it only if its `team.json` names the tag's version and it is a valid package (among agent-playbook's own rules: `team.json` names the package, and every model set assigns a model to every role). It is read as data; nothing from it runs on your server. If the download fails, nothing is written and your current choice stays.
- The path of a package inside the container, such as your own package under `/data/teams`.

The release you attach stays attached when agent-playbook publishes a newer one: container starts and **Enter** at this prompt keep it, without the network. To move to the newest release, enter `agent-playbook` again; it lands in its own folder next to the one you had. Entering `agent-playbook` while a folder for the latest version already exists reuses it only if it holds exactly that release's files; a folder you changed is refused and left as it is.

An image built with `BUNDLE_PLAYBOOK=1` also offers `bundled`, the release it was built with; setup copies it into `/data/teams/agent-playbook-VERSION` and attaches that copy, so it stays attached when you replace the image. T3 Boat v1.0.1 and earlier attached it from the image itself (`/opt/t3-boat/playbook`). The first container start of a newer image keeps the release such an installation applied, before you run setup: it finds that version by the record of the last applied start (the version, role instructions and model assignments) in the new image, in `/data/teams/agent-playbook-VERSION`, or else by downloading that version's tag from the official repository, not the latest release, and attaches it from `/data/teams`. Later starts read it offline. If none of them matches, for example because the server cannot reach GitHub, nothing from the new image is applied: the profile stays unapplied, `/data/profiles/PROFILE.bundled-record.json` keeps the record, `t3-boat status` and the container log say why, and the next start tries again; rerun setup to choose a playbook instead.

To use the current [agent-playbook main branch](https://github.com/pogorelov17/agent-playbook/tree/main) instead, run this before setup and enter `/data/teams/agent-playbook-main` at the prompt:

```sh
docker exec t3-boat git clone --depth 1 --branch main https://github.com/pogorelov17/agent-playbook /data/teams/agent-playbook-main
```

When you attach a package, setup uses its `lead` role automatically when present. It also uses the single compatible model set whose providers exactly match the selected provider profile. Setup asks only when either choice is still ambiguous; selecting Codex plus Claude once therefore also selects a unique Codex-plus-Claude playbook set.

## Connect your accounts and verify a worker

Before you start, decide whether to attach a project now. If you do, complete both sides:

- **T3:** give setup the project's GitHub URL so it creates or attaches the project instead of leaving repository access deferred. Do not reuse the T3 Boat installation URL unless this is the project you explicitly chose.
- **Boat:** choose a private worker environment whose credential profile, under **Agents & Proxying**, connects the same subscriptions as your profile. Grant the Boat GitHub App access to this repository with **Contents** and **Pull requests** write permissions. [Boat environments](https://docs.boat.dev/environments/access) · [Worker subscriptions](https://docs.boat.dev/ai-credentials)

If you are not ready to choose a repository, explicitly defer it and use **Start here**.

AI installer: follow [Connect your accounts and verify a worker](ai-install.md#connect-your-accounts-and-verify-a-worker) for every prompt below.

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
3. **Playbook:** press **Enter** for a generic worker, or enter your explicit choice from [Choose a playbook](#choose-a-playbook-optional). Setup reports an inherited `lead` role and exact provider-matching model set; explicitly choose only an unresolved role or model set when offered.
4. **Lead model:** the model and reasoning level of your chats, which every worker also opens with. Press **Enter** to accept the one shown, or type `edit` to choose another. If the team lead has an owner override (see **Change role models without rebuilding** below), this step changes only the saved baseline; setup also shows the model that new chats use and its VM check tests.
5. **GitHub repository URL:** enter the project URL you chose, or press **Enter** only if you explicitly chose to defer it and start with an idea in **Start here**.
6. **Boat:** approve the device login if prompted, select the worker environment you prepared and confirm the repository attachment if prompted.

Setup then checks the connections on a temporary VM, deletes it and finishes with **Setup verified**. For an attached repository, the check must authenticate to GitHub from that VM and read the repository's refs; access only on the T3 server is not enough.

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

`set` validates the enabled subscription and the live model catalog, then atomically updates the profile, generated lead skill and applied worker record. It affects future delegations; already-running workers keep their launch model. No image rebuild or container restart is needed. Setup and role changes run one at a time: a command waits for the one before it, so changes of different roles are all kept.

The team lead's model changes the same way, with the same commands, checks and owner approval: name its playbook role as `ROLE`, or `lead` when the lead follows no role (`t3-boat roles` shows the name). The lead model you chose in setup stays saved as the baseline; an owner override takes its place until `t3-boat roles reset ROLE` (or `--all`) removes it. A family is resolved to its newest stable model in T3's live catalog whenever the profile is prepared: by `set`, `reset` and setup, and once at each container start. The container start prepares the profile before T3 runs, keeping the model resolved last (or, without one, starting T3 with the profile not applied); once T3 serves its catalog, up to five minutes after the start, it resolves the family again and applies the result. Only the models of the override's own provider matter here: another provider that is signed out or lists no model neither holds this back nor supplies the lead's model. If another change is applied, or a container start finds the current lead model confirmed by T3, while t3-boat waits for T3's model list, that list is dropped and T3 is asked again, so a late answer never undoes a newer choice; setup then shows you the lead model again before it saves. T3 reloads its settings file when it changes, so new T3 chats then use that model; nothing watches the catalog after that. The effective lead model applies to new T3 chats, to workers started without a role and to the VM check; chats that are already open keep their model. Every change of the effective lead model, a `reset` or `reset --all` back to the model the last VM check covered included, prints the old and new model, and `t3-boat status` reports the VM check missing until you rerun it with `docker exec -it t3-boat t3-boat setup`. A change of a worker role alone keeps the VM check. If the lead model changes while setup's VM check runs, setup records no check and asks you to rerun it.

When setup moves the team lead to another role of the same playbook, its owner override moves with it, and setup removes, with a notice, a worker override saved for that role.

## Open your first chat

To reach T3 from your devices, see [Remote access](remote-access.md).

If you skipped the repository URL, open **Start here** to plan your idea. When you are ready to delegate project work, rerun setup with the repository URL.

Open a chat in your repository and describe the task. For example:

> Fix the failing date test, explain why it broke and open a pull request with the fix.

The lead turns this into a brief for a worker and posts updates like the example at the top of the [README](../README.md). If you attached a playbook, its roles and sequence already apply; you do not need to mention them.
