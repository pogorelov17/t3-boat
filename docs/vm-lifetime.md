# Worker VM lifetime

This page explains how long a worker's Boat VM lives, when T3 Boat renews it and which settings bound it.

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
