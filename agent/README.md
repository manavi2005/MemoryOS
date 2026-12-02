# MemoryOS host agent

`memoryos_agent.py` runs on a Linux/KVM server next to Firecracker. Every
interval (10 seconds by default) it:

1. reads host memory use from `/proc/meminfo` and memory pressure from `/proc/pressure/memory`,
2. reads each microVM's balloon statistics over the VM's Firecracker API socket,
   and the resident memory of the Firecracker process behind that socket, which
   is the host memory the VM really costs,
3. posts those readings to the MemoryOS Console,
4. applies the memory limits the Console sends back by resizing each VM's balloon,
   through a local safety clamp that the Console cannot override.

It is a single file that uses only the Python standard library. Copy it to a
host with `python3` and it runs. There is nothing to `pip install`.

With `"backend": "containers"` in its config, the same agent manages Docker
containers on cgroup v2 instead, through `memory.high`, with a second file,
`memoryos_containers.py`, next to it. See [Containers (cgroup v2)](#containers-cgroup-v2).

> **Status: tested with unit tests, in simulate mode, and live in four runs.** On
> 1 December 2026 the agent ran against four real Firecracker 1.18 microVMs for
> two 15-minute runs (Runs A and B): it read their balloon statistics, posted them to the
> Console, and resized their balloons, and no guest was OOM-killed. The controller behind
> it saved no host memory in that pair. The deflate on exit, SIGHUP handling, and the
> `backed_mib` and `instance_id` fields were added after that pair. In Runs C and D the
> same day (one agent per group of four microVMs, 60 minutes live) the agent reported
> `backed_mib` and `instance_id` for every VM, and on SIGTERM at the end of each run it
> deflated every balloon it had moved, with Firecracker accepting each call (the recorder
> had already stopped, so the memory coming back was not recorded). SIGHUP and a guest
> reboot have been tested only against fake Firecracker sockets and a fake `/proc`.
> Results and what they mean:
> [docs/validation/firecracker-results.md](../docs/validation/firecracker-results.md).
> See [What has been tested](#what-has-been-tested-and-what-has-not).

## Requirements

- Linux with KVM and Firecracker 1.x (run live with 1.18).
- Each VM has a **balloon device configured before boot with statistics turned on**.
  Firecracker cannot turn statistics on after boot. For example:

  ```sh
  curl --unix-socket /run/firecracker/vm-0001.sock -X PUT http://localhost/balloon \
    -H 'Content-Type: application/json' \
    -d '{"amount_mib": 0, "deflate_on_oom": true, "stats_polling_interval_s": 1}'
  ```

  The guest kernel needs the virtio balloon driver (`CONFIG_VIRTIO_BALLOON`).
- Python 3.9 or newer. Tested on 3.9.6 and 3.11.9. It avoids newer syntax and
  should run on 3.8, but that was not tested.
- Optional: PSI (Linux 4.20 or newer, `CONFIG_PSI=y`, not booted with `psi=0`).
  Without it the agent reports a pressure of 0.0 and logs one warning.

## What it reads

| Source | Fields | Units |
|---|---|---|
| `/proc/meminfo` | `MemTotal`, `MemAvailable` | kB |
| `/proc/pressure/memory` | the `avg10` value on the `some` line | percent, 0 to 100 |
| `GET /balloon/statistics` on each VM socket | `target_mib`, `actual_mib` | MiB |
| | `total_memory`, `free_memory`, `available_memory`, `disk_caches` | **bytes** |
| | `major_faults` | count since guest boot |
| `GET /balloon` (once per VM, then cached) | `deflate_on_oom` | true or false |
| `/proc/<pid>/cmdline` of each process | the `--api-sock` argument, to find each VM's Firecracker process | |
| `/proc/<pid>/status` of that process | `VmRSS` | kB |
| `/proc/<pid>/stat` of that process | field 22, `starttime` | clock ticks since host boot |

What it works out from those numbers:

- **Host used** = `MemTotal - MemAvailable`, in MiB.
- **Demand** (working-set estimate) = `total_memory - available_memory`, in MiB.
- **Resident** = `total_memory - free_memory`, in MiB.
- **Available** (`available_mib`) = `available_memory`, the guest's own
  `MemAvailable`, in whole MiB (rounded down, and never above `allocated_mib`).
  It is the guest kernel's estimate of how much more it can use without
  swapping, so the Console can see a guest being squeezed even though
  Firecracker guests report a `MemTotal` below their allocation (about 41 MiB
  below it in the 1 December runs). The balloon's pages are already left out
  of it, with or without `deflate_on_oom`, so it needs no correction.
- **Limit** = `allocated_mib - actual_mib`: what the guest may use while the balloon holds the rest.
- **Major faults** = faults since the previous interval. The guest's counter is
  cumulative, so the agent sends the difference (0 on the first reading and after a guest restart).
- **Backed** (`backed_mib`) = the Firecracker process's `VmRSS`, in whole MiB
  (rounded down). Firecracker backs only the guest pages a guest has touched, so
  this is the host memory the VM costs. It includes about 30 MiB of
  Firecracker's own memory per VM (27 to 34 MiB in the 1 December run). A balloon
  over memory the guest never touched does not lower it.
- **Instance** (`instance_id`) = `"<pid>:<starttime>"` of that process. It changes
  whenever the VM's Firecracker process is replaced, for example when a VM is
  stopped and started again under the same name, so the Console can tell a
  rebooted guest from the old one and start its history afresh.
- **Balloon pages and `deflate_on_oom`.** A Linux guest removes inflated balloon
  pages from `MemTotal` only when the balloon has no `deflate_on_oom`. With
  `deflate_on_oom` the balloon still counts inside `total_memory`, so the agent
  subtracts the balloon's actual size from demand and resident. That way the
  balloon is not reported as guest demand. This follows the Linux
  `virtio_balloon` driver, and the 1 December run confirmed it for balloons with
  `deflate_on_oom`: the guests' `MemTotal` stayed at 983, 983, 732 and 983 MiB
  while their balloons reached 735, 739, 512 and 767 MiB. A balloon without
  `deflate_on_oom` has not been measured on a live guest.
- If a guest does not report `available_memory`, the agent uses `free_memory + disk_caches`
  instead for demand and for the fail-safe. That sum is only a stand-in, so
  `available_mib` is then sent as `null`, and the agent logs one warning for that
  VM until the guest reports it again.

### How it finds each VM's Firecracker process

A process belongs to a VM when its command line names the VM's `api_socket`,
as `--api-sock <path>` or `--api-sock=<path>`. A program that only mentions the
path inside one argument (`bash -c "firecracker --api-sock ..."`, `pgrep -f`) is
not a match. When a wrapper and the Firecracker it started both name the socket
(`sudo firecracker --api-sock ...`), the agent picks the program called
`firecracker`. Under the jailer, the path on the command line is inside the VM's
chroot (by default `/run/firecracker.socket`), so a configured socket of the form
`.../<id>/root/run/firecracker.socket`, where `<id>` is the process's `--id`,
matches too.

The pid found for each socket is remembered, and its command line is checked
again every interval. If it no longer names the socket (the VM stopped, or its
pid now belongs to another process), the agent scans `/proc` again, at most once
per interval for all VMs. If no process is found or it cannot be read, that VM's
row is still sent, with `backed_mib` and `instance_id` set to `null`, and the
agent logs one warning for that VM until the process is found again. It logs
one line when it finds a process, and names the old and new instance when a VM's
process has been replaced.

## What it sends

One request per interval:

```
POST {console_url}/api/v1/ingest/
Authorization: Bearer <MEMORYOS_AGENT_KEY>
Content-Type: application/json
```

```json
{
  "host": {"used_mib": 48211, "psi_some_avg10": 0.42},
  "vms": [
    {
      "vm_id": "vm-0001",
      "workload": "web",
      "allocated_mib": 4096,
      "demand_mib": 1310,
      "limit_mib": 3072,
      "resident_mib": 1702,
      "available_mib": 1721,
      "major_faults": 0,
      "backed_mib": 1734,
      "instance_id": "48213:1735802"
    }
  ]
}
```

Every MiB value is a non-negative whole number. `available_mib` is `null` when
the guest's balloon statistics have no `available_memory`. `backed_mib` and
`instance_id` are `null` when the agent could not find or read the VM's
Firecracker process, and always `null` in `--simulate` mode, where there is no
process. The agent sends nothing else. It sends no guest memory contents, no
process names or command lines (`instance_id` is only a pid and a start time),
and no hostnames beyond the User-Agent header (`memoryos-agent/0.1.0 (host fc-a1)`). The Console
works out which host is posting from the key.

The Console answers:

```json
{"tick": 1234, "targets": [{"vm_id": "vm-0001", "limit_mib": 2560, "action": "inflate", "reason": "..."}]}
```

## What it changes

For each target, the agent sends `PATCH /balloon` with
`{"amount_mib": allocated_mib - limit_mib}` over that VM's socket. It skips the
call when the balloon is already at that size. It changes nothing else, and
it never touches a VM that is not listed in its own config file.

## Safety

- **Local clamp** (`plan_balloon_amount`). The Console cannot override it:
  - A balloon target grows by **at most 1024 MiB per step**. The step is measured
    from the smaller of the balloon's current target and its actual size, so a
    balloon that is still catching up is not pushed further ahead.
  - The guest always keeps at least `min_limit_mib` (256 MiB by default, set per VM).
  - The amount is never below 0. A limit above the allocation means the balloon is fully deflated.
  - Deflating, which gives memory back to a guest, is never slowed down.
- **Unknown VMs are ignored.** A target for a `vm_id` that is not in the config
  is logged and skipped.
- **Fail-safe when the Console is unreachable.** After `failsafe.after_seconds`
  (default 60) without a successful answer, the agent deflates the balloon of any
  guest whose available memory is below `guest_min_available_mib` (default 128 MiB).
  It deflates by `step_mib` (default 256 MiB) per interval, and only while the
  host itself keeps `host_min_available_mib` (default 1024 MiB) available. The
  step is taken from what the balloon actually holds, not from its target, so a
  balloon that is still inflating toward an older target stops at once. Stopping
  a balloon that holds nothing yet costs the host no memory, so the agent does
  that even when the host has no room to spare. It never inflates without the
  Console. Set `"failsafe": {"enabled": false}` to turn it off. `"failsafe": false`
  is rejected as a config error rather than read as "on".
- **Deflate on exit.** When the agent stops, it deflates every balloon it
  resized back to 0 MiB, so no guest stays squeezed with nothing watching it.
  See [Stopping](#stopping).
- **`--dry-run`** reads and posts as normal but never resizes a balloon. It logs
  what it would have done. Use it for the first days on a new host.
- **The key** comes only from the `MEMORYOS_AGENT_KEY` environment variable.
  It is never logged and never stored in the config file. A key field found in
  the config file is ignored with a warning. If the Console echoes the key back
  in an error message, the agent replaces it with `[redacted]` before logging.
- **Text from the Console is flattened before it is logged.** Newlines, terminal
  escape sequences and other unprintable characters in a target's `action` or
  `reason` are replaced, so a Console answer cannot forge or hide log lines.
- **Malformed answers cannot crash the agent.** Deeply nested JSON and integers
  too large for a float are treated as a bad answer or a bad target and skipped.
- **No redirects.** The agent does not follow HTTP redirects, so the key is never
  sent to another URL. It refuses plain `http://` to a host that is not local
  unless the config sets `"allow_insecure_http": true`. HTTPS certificates are
  verified, and `ca_file` can name a private CA bundle.

### When something fails

| What happened | What the agent does |
|---|---|
| One VM cannot be read (socket missing, statistics off, bad JSON) | Logs it once, leaves that VM out, keeps going with the others |
| No VM can be read at all (for example, right after boot, before the guests report statistics) | Posts nothing that interval, because the Console rejects a report with no VMs; logs one warning per interval and tries again at the next one. This is not counted as a Console failure, so there is no backoff. A `--once` run exits with code 1 |
| A VM's Firecracker process cannot be found or read | Sends that VM's row with `backed_mib` and `instance_id` as `null`; logs one warning for that VM until the process is found again |
| A guest's balloon statistics have no `available_memory` | Sends that VM's row with `available_mib` as `null`; logs one warning for that VM until the guest reports it again |
| A balloon cannot be resized | Logs it and keeps going |
| Console answers 401 or 403 | Logs a clear message and **stops** with exit code 3 |
| Console answers 429 | Waits for `Retry-After` (seconds or an HTTP date, kept between 1 and 600 s), and never less than one interval |
| Console answers 5xx, times out, or cannot be reached | Backs off: interval, 2x, 4x, up to 60 s, with up to 10% jitter |
| Console answers another 4xx, or a redirect | Logs the reason and backs off the same way |
| `/proc/meminfo` cannot be read | Sends nothing that interval and tries again next interval |
| A balloon cannot be deflated when the agent stops | Logs that VM and the manual fix, tries the others, and exits with code 1 instead of 0 |

## Permissions

- `/proc/meminfo`, `/proc/pressure/memory`, and each process's `cmdline`,
  `status` and `stat` can be read by any user. If `/proc` is mounted with
  `hidepid=1` or `hidepid=2`, the agent cannot see other users' Firecracker
  processes and sends `backed_mib` as `null`; run it as a user that can (the
  `gid=` mount option, or the same user as Firecracker).
- To connect to a Firecracker API socket, the user needs **write permission on
  the socket file**. With the jailer, sockets live inside each VM's chroot, for
  example `/srv/jailer/firecracker/<vm-id>/root/run/firecracker.socket`, owned
  by the jailer's uid and gid. Run the agent as a dedicated user in a group that
  can write to those sockets, or as root if your layout gives no other choice.
- The agent needs no capabilities, opens no listening ports, and writes no files.
  Its only network traffic is outbound HTTPS to the Console.

## Configuration

```json
{
  "console_url": "https://memoryos.example.com",
  "host_name": "fc-a1",
  "interval_seconds": 10,
  "vms": [
    {"vm_id": "vm-0001", "api_socket": "/run/firecracker/vm-0001.sock", "allocated_mib": 4096, "workload": "web"}
  ]
}
```

| Field | Required | Meaning |
|---|---|---|
| `console_url` | yes | Base URL of the Console. `https://`, or `http://` to localhost only. |
| `host_name` | yes | This host's name, used in logs and the User-Agent. |
| `interval_seconds` | no (10) | Seconds between intervals, 1 to 3600. |
| `vms[].vm_id` | yes | The VM's id in the Console. |
| `vms[].api_socket` | yes (not in `--simulate`) | Path of the VM's Firecracker API socket, written the same way as on Firecracker's command line (an absolute path). |
| `vms[].allocated_mib` | yes | Memory the VM was booted with. |
| `vms[].workload` | yes | One of `web`, `batch`, `ml_inference`, `ci_build`, `agent_sandbox`, `idle`, `leaky`. |
| `vms[].min_limit_mib` | no (256) | Memory the guest always keeps, whatever the Console asks. |
| `vms[].deflate_on_oom` | no (detected) | Overrides detection. Controls whether the balloon's size is subtracted from the guest's numbers. |
| `failsafe` | no | `enabled`, `after_seconds`, `guest_min_available_mib`, `step_mib`, `host_min_available_mib`. |
| `request_timeout_seconds` | no (10) | Timeout for the Console request. |
| `socket_timeout_seconds` | no (2) | Timeout for each Firecracker API call. |
| `ca_file` | no | PEM bundle to verify the Console's certificate. |
| `proc_root` | no (`/proc`) | Where to read `meminfo`, `pressure/memory` and the Firecracker processes, for example `/host/proc` in a container (which then needs the host's pid namespace). |
| `allow_insecure_http` | no (false) | Allows plain http to a host that is not local. |

See `example-config.json` for a host with four VMs.

## Running it

```sh
export MEMORYOS_AGENT_KEY='mos_...'        # issued for this host in the Console

# One interval, change nothing: check that readings and the Console look right
python3 memoryos_agent.py --config /etc/memoryos/agent.json --once --dry-run --verbose

# Normal operation
python3 memoryos_agent.py --config /etc/memoryos/agent.json
```

Options: `--once` (one interval, then exit), `--dry-run` (never resize a balloon),
`--keep-balloons-on-exit` (leave balloons at their last size when the agent stops,
instead of deflating them), `--simulate` (fake VMs, see below), `--seed N` (for
`--simulate` and retry jitter), `--interval-seconds N` (override the config),
`--verbose` (debug logs), `--version`.

It logs one summary line per interval to stderr:

```
tick 42 ok | host used 48211 MiB, psi 0.42 | VMs 12/12 read, limits 30720/49152 MiB (18432 held by balloons), backed 21504 MiB | balloons: 3 changed, 1 clamped, 8 unchanged, 0 skipped | next in 9.8 s
```

"Held by balloons" is allocation minus limits: what the balloons hold, which is
not the same as host memory saved. "Backed" is the summed `VmRSS` of the VMs'
Firecracker processes, the host memory they really use; it reads
`backed 9300 MiB (5 of 12 VMs)` when only some processes were found, and is left
out when none were (always, in `--simulate`). Each balloon change gets its own
line, with the Console's action and reason.

| Exit code | Meaning |
|---|---|
| 0 | Stopped normally, or `--once` succeeded, and every balloon the agent resized was deflated (or kept on purpose with `--keep-balloons-on-exit`) |
| 1 | `--once` ran, but the interval did not succeed (for example, the Console could not be reached, or no VM could be read); or the agent stopped normally but at least one balloon could not be deflated on exit |
| 2 | Config or key problem: fix it, then start again |
| 3 | The Console rejected the key (401 or 403): issue a new key |

### Stopping

SIGINT (Ctrl-C), SIGTERM (`systemctl stop`) and SIGHUP (the terminal or SSH
session running the agent went away) all stop the agent the same way:

1. The first signal stops the loop after the current interval. A second one cuts
   that interval short, so a slow Console or VM cannot hold up the stop.
2. The agent then deflates every balloon it resized in this process back to
   0 MiB: one `PATCH /balloon` per VM, each with a 1-second timeout, and at most
   20 seconds for all of them. Each VM is logged. Signals that arrive during this
   step are only logged, because breaking it off would leave guests squeezed.
3. A VM that does not answer is named in the log with the command to deflate it
   by hand, the others are still tried, and the exit code is 1.

The same deflate runs at the end of `--once`, after a rejected key, and when
the loop dies of an unexpected error. SIGKILL cannot be caught, so it still
leaves balloons at their last size. A `--dry-run` or `--simulate` run has no
real balloon to deflate.

Trade-offs to know about:

- A live `--once` (without `--dry-run`) applies one step and then deflates it
  straight away. To look at one interval, use `--once --dry-run`.
- `systemctl restart` deflates every balloon once; the new process inflates them
  again over the next intervals, at most 1024 MiB per VM per step.
- On a host that is overcommitted (VMs allocated more than the host has),
  deflating every balloon at once removes every limit together, and the guests
  may then touch more memory than the host can back. Start the agent with
  `--keep-balloons-on-exit` there, so a stop leaves the limits in place.

## Running it as a systemd service

```sh
sudo useradd --system --user-group --no-create-home --shell /usr/sbin/nologin memoryos
sudo usermod -aG firecracker memoryos            # the group that owns the API sockets
sudo install -d -m 0755 /opt/memoryos
sudo install -m 0755 memoryos_agent.py /opt/memoryos/
sudo install -d -m 0755 /etc/memoryos
sudo install -m 0644 example-config.json /etc/memoryos/agent.json   # then edit it
sudo install -m 0600 /dev/null /etc/memoryos/agent.env
sudoedit /etc/memoryos/agent.env                  # one line: MEMORYOS_AGENT_KEY=mos_...
```

Write the key with an editor, as shown, so it does not end up in shell history.

`/etc/systemd/system/memoryos-agent.service`:

```ini
[Unit]
Description=MemoryOS host agent
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=memoryos
Group=memoryos
EnvironmentFile=/etc/memoryos/agent.env
ExecStart=/usr/bin/python3 /opt/memoryos/memoryos_agent.py --config /etc/memoryos/agent.json
Restart=on-failure
RestartSec=10
# 2 = config or key problem, 3 = key rejected: restarting will not fix either.
RestartPreventExitStatus=2 3
NoNewPrivileges=yes
ProtectSystem=full
ProtectHome=yes
PrivateTmp=yes
ProtectControlGroups=yes
RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
LockPersonality=yes
MemoryMax=64M

[Install]
WantedBy=multi-user.target
```

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now memoryos-agent
journalctl -u memoryos-agent -f
```

`systemctl stop` sends SIGTERM, and the agent stops as described in
[Stopping](#stopping): it finishes the current interval, deflates the balloons it
resized, and exits with code 0, or 1 if a balloon could not be deflated (systemd
then shows the unit as failed, which is the point). The whole stop takes at most
one interval plus about 20 seconds, well inside systemd's default 90-second
stop timeout. Do not lower `TimeoutStopSec` below that, or systemd will SIGKILL
the agent in the middle of the deflate.
`PrivateTmp=yes` gives the agent its own `/tmp`. If your Firecracker API sockets
live under `/tmp` (the Firecracker getting-started guide uses `/tmp/firecracker.socket`),
remove that line, or the agent will report every socket as missing.
This unit has not been run under systemd yet, so check it with
`systemd-analyze verify` on your host first.

## Simulate mode

`--simulate` runs anywhere, including macOS. It builds fake VMs from the
`vms` list in the config and **touches no sockets and no `/proc`**:

- Each VM's working set follows a seeded random walk whose shape depends on its
  `workload`: steady for `web`, bursts for `agent_sandbox` and `batch`, sawtooth
  for `ci_build`, near zero for `idle`, slow growth with occasional restarts for `leaky`.
  The parameters were made up to look plausible. They are not measurements.
- Each fake balloon grows toward its target by at most 512 MiB per interval and
  shrinks by up to 4096 MiB, so the effect of the Console's targets shows up over time.
- A fake guest whose demand does not fit under its limit behaves like a real one.
  Its demand is reported close to the limit, available memory drops to almost
  nothing, and major faults climb. Host pressure rises with the shortfall.
- Each fake guest reports `available_memory` like a real one (its limit minus
  what it uses, or 3% of the limit while squeezed), so `available_mib` is sent
  as a number, never `null`.
- There is no Firecracker process, so `backed_mib` and `instance_id` are sent as `null`.
- `--seed` makes a run repeatable.

To point it at a Console running on your machine, copy `example-config.json`
and set `"console_url": "http://127.0.0.1:8000"`. Then:

```sh
MEMORYOS_AGENT_KEY='mos_...' python3 agent/memoryos_agent.py \
  --config my-agent.json --simulate --interval-seconds 2
```

## Containers (cgroup v2)

With `"backend": "containers"` in the config, the same agent manages Docker
containers on a cgroup v2 node instead of Firecracker microVMs. The loop, the
local clamp, the fail-safe, the release on exit and the Console client are the
same code. The backend is `memoryos_containers.py`, which must sit next to
`memoryos_agent.py`; it also uses only the standard library.

**What it can and cannot do.** On containers MemoryOS is a calibrated sizer.
Lowering `memory.high` makes the kernel reclaim that container's page cache and,
if the container stays above the limit, throttle it. It never kills it. Without
swap or zswap the kernel cannot reclaim anonymous memory, so a lower limit does
not free memory a program holds. The honest gain is how tightly containers can
be sized at a stated risk, plus the cold page cache it takes back, not host
memory handed back the way a balloon can. The agent's log says "below
memory.max" for containers, not "held by balloons".

How the container readings map onto the report:

| Report field | From the container's cgroup |
|---|---|
| `allocated_mib` | `memory.max` (`docker run --memory`), from `docker inspect` |
| `limit_mib` | `memory.high`, or `memory.max` while `memory.high` is `max` |
| `demand_mib` | working set: `anon` + `active_file` from `memory.stat` |
| `resident_mib`, `backed_mib` | `memory.current` (page cache and kernel memory included) |
| `available_mib` | limit minus working set, never below 0 |
| `major_faults` | `pgmajfault` from `memory.stat`, as a change since the last reading |
| `instance_id` | short container id plus its start time, so a recreated container starts fresh |
| `host.used_mib`, `host.psi_some_avg10` | the node's `/proc/meminfo` and `/proc/pressure/memory` |
| `host.platform` | `"containers"` (Firecracker hosts send `"firecracker"`, `--simulate` sends `"simulated"`) |

A new limit from the Console goes through the same clamp (the floor
`min_limit_mib`, at most 1024 MiB lower per step) and is written to
`memory.high`. Asking for the whole allocation writes `max`. `memory.max` is
never changed, so a container can never be pushed into its own OOM killer by
the agent. The fail-safe raises `memory.high` of a container whose available
memory is under 128 MiB while the Console is unreachable. On exit (SIGINT,
SIGTERM, SIGHUP, the end of `--once`) the agent sets `memory.high` back to `max`
on every container it limited, through this backend, not through Firecracker.
A container that is gone by then needs nothing and counts as released.

**Finding containers.** Every interval the agent asks `docker ps` for running
containers with the label `memoryos.managed=1` (change it with
`containers.discover_label`) and reads them with `docker inspect`. Containers
listed in `vms` are added by name or id. These labels set how a container shows
in the Console:

| Label | Meaning | Default |
|---|---|---|
| `memoryos.vm_id` | its name in the Console | the container name |
| `memoryos.workload` | workload family (`web`, `batch`, ...) | `web` |
| `memoryos.allocated_mib` | allocation, for a container without `--memory` | `memory.max` |
| `memoryos.min_limit_mib` | the agent's floor for this container | 256 MiB, or the allocation if smaller |

A container without a memory limit and without `memoryos.allocated_mib` is
skipped with one warning. A container that stops is dropped from the next report.

**Reaching the cgroup files.** Either the agent runs as root on the Docker host
and reads `/sys/fs/cgroup` itself (`"cgroup_root": "/sys/fs/cgroup"`), or it
runs elsewhere and talks to a helper: a privileged container started with
`--cgroupns=host` that runs `memoryos_containers.py serve` and answers one JSON
line per request over `docker exec -i`. The helper writes nothing but
`memory.high`, and only in the cgroup of a full 64-character container id. The
agent starts the `docker exec` in its own session, so the Ctrl-C that stops the
agent does not cut the helper off before the release on exit. If the helper does
not answer at start, the agent exits with code 2 and says so.

`example-config-containers.json` is a config for a Mac next to colima, using the
helper. The fields of the `containers` section:

| Field | Meaning | Default |
|---|---|---|
| `helper_command` | the command that starts the helper's `serve` loop | none; this or `cgroup_root` |
| `cgroup_root`, `proc_root` | read the files directly instead | none, `/proc` |
| `helper_timeout_seconds` | how long one helper request may take | 5 |
| `docker_command` | how to run docker; `null` for no discovery (then each entry in `vms` needs its full container id and `allocated_mib`) | `["docker"]` |
| `discover_label` | the label to look for; `null` to manage only `vms` | `memoryos.managed=1` |
| `min_limit_mib` | floor for containers without their own | 256 |

The runbook for a live demo on colima (workload containers, the helper, the
Console host, Policy CI, go-live and clean-up) is in
[validation/container_lab/README.md](../validation/container_lab/README.md).

Container limits that matter:

- **The Console's floors were set for microVMs.** It gives a new VM a 256 MiB
  minimum and the engine keeps 128 MiB available plus a 64 MiB deadband, so a
  limit stays at least about 192 MiB above the working set. Containers of 512
  MiB or less barely move.
- **The engine caps reclaim by `backed_mib`.** It lowers a limit only by memory
  that is resident beyond the working set, an assumption built for Firecracker.
  With `backed_mib = memory.current`, a container that holds only anonymous
  memory is left at `memory.max`; a container with cold page cache has its limit
  lowered toward its working set plus the free floor. Sizing every container to
  its calibrated bound needs a per-platform engine setting on the Console side,
  which does not exist yet. The calibrated bound itself is stored with every
  sample (`forecast_upper_mib`) either way.
- **The squeeze signals of containers are not sent.** `memory.pressure` stall
  time, `workingset_refault_file` and `memory.events` high are read by the
  helper but the report has no field for them yet.
- Discovery runs `docker ps` and `docker inspect` every interval (about 40 ms on
  colima with 5 containers). Kubernetes pods are not discovered.

## What has been tested, and what has not

Tested: 179 unit tests (`agent/tests/test_agent.py`,
`agent/tests/test_agent_adversarial.py` and `agent/tests/test_containers.py`).
They take about eight seconds and pass on Python 3.11.9 (the Firecracker tests
also on 3.9.6):

```sh
python -m unittest discover -s agent/tests -t . -v      # from the repository root
```

They cover:

- PSI and meminfo parsing.
- Converting balloon statistics from bytes to MiB, including the `deflate_on_oom` correction.
- `available_mib` in every row: the guest's `MemAvailable` rounded down, `null` with
  one warning when the guest does not report it, the fail-safe falling back to free
  memory plus page cache then, and simulate mode, where a squeezed fake guest
  reports less than 128 MiB.
- The safety clamp.
- Retry-After parsing and backoff.
- The Console client against a real local `ThreadingHTTPServer`: the bearer header, the payload, and the 401, 403, 429, 5xx, redirect and malformed answers.
- A fake Firecracker API served on a real Unix socket. This exercises the Unix-socket HTTP client, `GET /balloon/statistics`, `GET /balloon` and `PATCH /balloon` for real.
- Finding each VM's Firecracker process in a fake `/proc` tree: both forms of
  `--api-sock`, a process for another socket, programs that only mention the
  path, a wrapper and its Firecracker child, the jailer layout, the cached pid
  checked again after pid reuse, at most one scan per interval, `VmRSS`, and
  `starttime` behind a command name with spaces and a `)` in it.
- `backed_mib` and `instance_id` in every row, `null` when the process is
  missing (one warning until it is found again) and in simulate mode, and the
  log line when a VM's process is replaced.
- The fail-safe and config validation.
- The deflate on exit: only the VMs the agent moved, a VM that fails or hangs,
  the 20-second deadline, `--keep-balloons-on-exit`, `--dry-run`, and exit code 1
  when a deflate fails.
- Signals: SIGINT, SIGTERM and SIGHUP stop the loop and deflate, a second signal
  cuts a hung interval short, signals during the deflate are only logged, and the
  handler never takes the stop Event's lock.
- Simulate mode end to end through `main()`.
- The container backend against a fake cgroup v2 tree and `/proc` in a temporary
  directory: the field mapping (with `memory.high` at `max`, below and above the
  working set, and above `memory.max`), both cgroup layouts, writing `memory.high`
  in bytes and `max`, a container that is gone, ids that are not full container
  ids, the helper as a real subprocess (restart after it ends, a timeout, a helper
  that cannot start, its own session), discovery through a fake `docker` (labels,
  configured entries, no memory limit, duplicates, a failing `docker`), the loop
  sending `host.platform` "containers", the clamp and the fail-safe on
  `memory.high`, and `main()` releasing through the container backend on exit
  (Firecracker is patched to fail if it is used), with exit code 1 when a release fails.
- A check that the file imports only the standard library and runs with `python -I -S`.
- Adversarial cases: names with a trailing newline, `"failsafe": false`, huge
  numbers in the config, deeply nested JSON from the Console, integer limits too
  big for a float, an echoed key, terminal escapes in reasons, a short
  `Retry-After`, the fail-safe on a balloon that is still inflating, every VM
  bursting or idle at once, no VM readable, and a 20,000-case seeded sweep of the clamp.

Run live on 1 December 2026, first against four Firecracker 1.18 microVMs in a
Lima Linux VM on a Mac (nested virtualization), with Linux 6.18 guests: one
15-minute run with `--dry-run` and one with the agent resizing balloons. In
each run the first interval came before the guests had reported any balloon
statistics, so the agent posted an empty report and the Console rejected it
with HTTP 400; that is why it now posts nothing in that case. Every later
interval succeeded (91 in the first run, 93 in the second, where the agent made
309 balloon changes). Later that day, in Runs C and D, one agent per group ran
against eight microVMs side by side (the static group's in `--dry-run`), reporting
`backed_mib` and `instance_id` for every VM, and the live agent's deflate on exit
ran on SIGTERM at the end of each run, with Firecracker accepting every call.
Details and raw logs:
[docs/validation/firecracker-results.md](../docs/validation/firecracker-results.md).

The container backend ran live on 2 December 2026 against five Docker containers
on colima (cgroup v2, kernel 6.8, no swap), through the helper, posting to a
scratch copy of the Console for 210 s at a 3 s interval: 70 reports, all
accepted, with platform `containers` stored; the Console lowered `memory.high`
on the two containers with cold page cache (about 117 MiB of cache reclaimed in
each), raised one back to `max` when its batch job was squeezed, and on SIGINT
the agent set both back to `max`. One short run with compressed schedules; see
[validation/container_lab/README.md](../validation/container_lab/README.md).

**Not tested:**

- The container backend reading `/sys/fs/cgroup` directly as root on a Docker
  host (only through the helper), Docker's systemd cgroup driver on a real host
  (only in the fake tree), and Kubernetes pods.

- SIGINT and SIGHUP handling, and a guest reboot changing `instance_id`, against
  real Firecracker. (The deflate on exit on SIGTERM, `backed_mib` and `instance_id`
  ran against real Firecracker in Runs C and D.)
- `available_mib` in a live run. The agent has read `available_memory` from real
  Firecracker in every run (demand is worked out from it), but the field was
  added to the report after Runs C and D.
- The jailer layout, and `/proc` mounted with `hidepid`, on a real host.
- A balloon without `deflate_on_oom` on a live guest.
- Every error text real Firecracker can return.
- The systemd unit above.
- TLS against a deployed Console.

## Known limits

- **Demand above the limit cannot be seen.** A squeezed guest reports demand
  close to its limit and rising `major_faults`. The Console should read that
  combination as a squeeze, not as demand that fits.
- **`backed_mib` is the process's resident memory.** It includes about 30 MiB of
  Firecracker's own memory per VM. Guest memory backed by huge pages
  (`hugetlbfs`) is not counted in `VmRSS`, and guest memory the host has swapped
  out is not resident, so on such hosts `backed_mib` is too low.
- If a post fails, that interval's readings are dropped. They are not buffered.
- VMs are read one after another, with one connection per API call. With many
  VMs whose sockets hang, an interval can take longer than `interval_seconds`.
  The per-call timeout is 2 seconds.
