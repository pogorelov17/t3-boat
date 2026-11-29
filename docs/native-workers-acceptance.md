# Native workers: acceptance on a real server and Boat account

This is the owner's check of native worker runs on a real Linux server (for example a Hetzner VPS) with real
Boat VMs and the T3 GUI. The repository's automated tests simulate Boat (`tests/test_native.py`) or simulate the
VMs on one host (`tests/native_e2e/run.sh`); only this procedure exercises Boat's own `boat ssh` and
`boat forward --reverse`. Use a disposable server and volume, never an installation that serves real work.

Record for every step: the command or GUI action, what you observed, and pass or fail. Never paste a token,
pairing link, secret value or account detail into the record.

## 0. Prerequisites

- A Linux server with Docker, a Boat account that can start small VMs, Codex (ChatGPT) and Claude subscriptions,
  and a test GitHub repository that may receive nothing (the workers below only read).
- A Boat environment for private workers whose credential profile connects both subscriptions, with the test
  repository attached (README step 3).

## 1. Build and start the branch image on a fresh volume

```sh
git clone --branch feature/native-worker-threads https://github.com/pogorelov17/t3-boat && cd t3-boat
docker build -t t3-boat:native .
docker run -d --name t3-boat-native --hostname "$(hostname -s)" -p 127.0.0.1:3773:3773 \
  -v t3-boat-native-data:/data t3-boat:native
docker exec t3-boat-native boat forward --help | grep -- --reverse
```

Pass: the last command prints the `--reverse` option. If it does not, the bundled Boat CLI is too old for native
runs: stop and report it. With `--reverse`, Boat's `--local` is the port that listens inside the VM and `--remote`
the port on this server (its help text describes them the other way round); the relay checks the forward event
Boat prints and refuses a forward whose ports differ, so step 4 verifies the real semantics.

## 2. Set up with both providers

Run `docker exec -it t3-boat-native t3-boat setup` (then `setup --owner-approved`), answer `yes` for Codex and
Claude, no playbook, the test repository and the Boat environment, restart when asked, and finish with
**Setup verified**. Connect the GUI with T3 Connect or the SSH route of README step 4.

Choose the lead model in setup. Steps 3 to 7 run once with a **Codex lead** and once with a **Claude lead**
(rerun setup, type `edit` at the lead model and choose the other provider); together with the two workers of
step 3 this covers all four lead/worker combinations.

## 3. Two parallel workers with the same secret request

In a new chat of the test repository, send:

> Start two Boat workers in parallel, one on Codex and one on Claude (you choose each model and say which).
> Give each exactly this brief: "Call request_secret once with label 'Acceptance dummy', delivery 'file' and
> clientRequestId 'acceptance-1'. Then run one command that prints `hostname`, the byte count and the first 16
> hex digits of the SHA-256 of that file, never its content. Reply with that line." Do not release them yet.

Pass when all of these hold:

- The lead ran `boat-worker start` twice and `delegate_task` twice with the printed `Delegation target`s, each
  with `providerInstanceId` `boat-bx_…` and no `environmentId`; its parent update names both VMs and models.
- The chat shows two ordinary subagent rows; each opens the child transcript with one click.
- Each child raises a native secret card. Type a different dummy value into each (for example `dummy-one`,
  `dummy-two`) and save. Each child's printed hash matches `printf %s VALUE | sha256sum | cut -c1-16` of the value
  typed into its own card, and its hostname is a Boat VM, not this server.
- `docker exec t3-boat-native boat-worker list` shows two `active` runs with the expected providers and models.

## 4. Routing, scope and delivery checks (while both runs are active)

```sh
docker exec t3-boat-native sh -c 'cat ~/.t3-boat/runs/*/relay.log'
docker exec t3-boat-native jq '.defaultModelSelection, (.providerInstances | map_values({driver, enabled, displayName}))' \
  /data/.t3/userdata/settings.json
VM=bx_...    # one Boat ID from boat-worker list
PORT=$(docker exec t3-boat-native jq -r .remote_port /data/.t3-boat/runs/$VM/run.json)
docker exec t3-boat-native boat ssh $VM "curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:$PORT/mcp"
docker exec t3-boat-native boat ssh $VM "curl -s -o /dev/null -w '%{http_code}\n' http://127.0.0.1:$PORT/api/auth/websocket-ticket/rpc"
docker exec t3-boat-native boat ssh $VM 'curl -s -m 5 -o /dev/null -w "%{http_code}\n" http://127.0.0.1:3773/ || echo unreachable'
docker exec t3-boat-native boat ssh $VM 'ls -l /data/.t3/userdata/secrets/files'
```

Pass: each relay log shows one `reverse forward started` and one `reverse forward ready` (no restarts while
healthy, no `reverse forward refused`) and one `delivered secret file` line naming a different file; the lead's `defaultModelSelection` and its `codex`/`claudeAgent` instances
are unchanged (no `config.binaryPath`); the probes print `403`, `404`, and `000` or `unreachable` (nothing on the VM answers on T3's own port); each VM lists only its own
delivery file, mode `-rw-------`.

## 5. Release, then reopen

Ask the lead: "Copy both results into this chat, then release both workers." Pass when the lead ran
`boat-worker stop` for both VMs, `boat-worker list` shows both `deleted`, `retired` and `deleted:bdop_…`, `boat list`
no longer lists them, the two instances remain in settings with `"enabled": false`, and both rows still open
their full transcripts, including the secret cards. Expected with T3 0.1.11: the released Codex child can show
"The provider event stream closed unexpectedly: the provider process exited with code 0". T3 keeps a Codex app
server open after its turns and reports any exit of it, including the clean one `boat-worker stop` causes; the
transcript is not affected. A code other than 0 there is a failure.

## 6. Restart

`docker restart t3-boat-native`, reload the GUI and open both rows again. Pass: rows and transcripts are intact;
`docker logs t3-boat-native` shows no repeated provider errors for the retired instances.

## 7. Failure paths (optional)

- Delete one VM in the Boat dashboard while its child waits on a secret card: the child fails, and
  `boat-worker stop VM` still retires the run; `boat-worker list` shows `retired` and the deletion state Boat
  reported. If the deletion is not confirmed, the command exits non-zero; running it again resumes the same
  deletion operation by its ID and never requests the retirement or a confirmed deletion twice. A new deletion is
  requested only when Boat reports exactly `failed` for the recorded operation of that VM; any other status leaves
  the outcome unknown (`deletion-unknown` in `boat-worker list`) and is resumed by the same operation ID. A record an earlier version saved with Boat's own status and its operation ID (such as `requested`) is resumed by that ID; an earlier confirmation without its evidence counts only once Boat reports that operation `completed` for that VM, and otherwise stop exits non-zero, changing and requesting nothing. Until then `boat-worker list` shows it as `deletion-unverified:bdop_…`, which the release check rejects, and a failed start's rollback leaves such a run and its instance as they are. Running
  `boat-worker stop VM` twice at once deletes the VM once: the second waits for the first and reports it released. A deletion whose operation ID is unknown is
  confirmed only when `boat info VM` reports the VM gone (404); otherwise stop exits non-zero, names the VM and the
  unknown outcome, and requests no second deletion. A run is shown `retired`
  only once its provider processes and relay are verified to have stopped; otherwise the command names what still
  runs and exits non-zero.
- Set the stub's origin to a URL with a user and token (`git config remote.origin.url
  https://user:TOKEN@github.com/OWNER/REPO.git`, with a dummy token) and ask for a worker: `boat-worker start` refuses
  before creating a VM, and its message does not contain the URL. Restore the origin with `t3-boat setup`.
- Ask the lead to start a worker whose brief asks it to call `t3_thread_list` or `t3_project_list` (read-only
  tools of T3): the child receives a "not available to a Boat worker" tool error, its relay log shows `refused an
  MCP request`, and no other thread or project appears in its transcript.
- `boat-worker start --linked` from the stub still prints a linked environment ID and worker project folder.

Clean up with `docker rm -f t3-boat-native && docker volume rm t3-boat-native-data`, and check `boat list`.
