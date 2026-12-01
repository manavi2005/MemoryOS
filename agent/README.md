# MemoryOS host agent

`memoryos_agent.py` runs on a Linux/KVM server next to Firecracker. Every
interval (10 seconds by default) it:

1. reads host memory use from `/proc/meminfo` and memory pressure from `/proc/pressure/memory`,
2. reads each microVM's balloon statistics over the VM's Firecracker API socket,
3. posts those readings to the MemoryOS Console,
4. applies the memory limits the Console sends back by resizing each VM's balloon,
   through a local safety clamp that the Console cannot override.

It is a single file that uses only the Python standard library. Copy it to a
host with `python3` and it runs. There is nothing to `pip install`.

> **Status: tested in simulate mode only.** The agent has been exercised with
> unit tests and in `--simulate` mode. It has **not** been run on a live
> Firecracker host yet. See [What has been tested](#what-has-been-tested-and-what-has-not).

## Requirements

- Linux with KVM and Firecracker 1.x.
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

What it works out from those numbers:

- **Host used** = `MemTotal - MemAvailable`, in MiB.
- **Demand** (working-set estimate) = `total_memory - available_memory`, in MiB.
- **Resident** = `total_memory - free_memory`, in MiB.
- **Limit** = `allocated_mib - actual_mib`: what the guest may use while the balloon holds the rest.
- **Major faults** = faults since the previous interval. The guest's counter is
  cumulative, so the agent sends the difference (0 on the first reading and after a guest restart).
- **Balloon pages and `deflate_on_oom`.** A Linux guest removes inflated balloon
  pages from `MemTotal` only when the balloon has no `deflate_on_oom`. With
  `deflate_on_oom` the balloon still counts inside `total_memory`, so the agent
  subtracts the balloon's actual size from demand and resident. That way the
  balloon is not reported as guest demand. This follows the Linux
  `virtio_balloon` driver. It has not been measured on a live guest.
- If a guest does not report `available_memory`, the agent uses `free_memory + disk_caches` instead.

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
      "major_faults": 0
    }
  ]
}
```

Every MiB value is a non-negative whole number. The agent sends nothing else.
It sends no guest memory contents, no process names, and no hostnames beyond the
User-Agent header (`memoryos-agent/0.1.0 (host fc-a1)`). The Console works out
which host is posting from the key.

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
| A balloon cannot be resized | Logs it and keeps going |
| Console answers 401 or 403 | Logs a clear message and **stops** with exit code 3 |
| Console answers 429 | Waits for `Retry-After` (seconds or an HTTP date, kept between 1 and 600 s), and never less than one interval |
| Console answers 5xx, times out, or cannot be reached | Backs off: interval, 2x, 4x, up to 60 s, with up to 10% jitter |
| Console answers another 4xx, or a redirect | Logs the reason and backs off the same way |
| `/proc/meminfo` cannot be read | Sends nothing that interval and tries again next interval |

## Permissions

- `/proc/meminfo` and `/proc/pressure/memory` can be read by any user.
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
| `vms[].api_socket` | yes (not in `--simulate`) | Path of the VM's Firecracker API socket. |
| `vms[].allocated_mib` | yes | Memory the VM was booted with. |
| `vms[].workload` | yes | One of `web`, `batch`, `ml_inference`, `ci_build`, `agent_sandbox`, `idle`, `leaky`. |
| `vms[].min_limit_mib` | no (256) | Memory the guest always keeps, whatever the Console asks. |
| `vms[].deflate_on_oom` | no (detected) | Overrides detection. Controls whether the balloon's size is subtracted from the guest's numbers. |
| `failsafe` | no | `enabled`, `after_seconds`, `guest_min_available_mib`, `step_mib`, `host_min_available_mib`. |
| `request_timeout_seconds` | no (10) | Timeout for the Console request. |
| `socket_timeout_seconds` | no (2) | Timeout for each Firecracker API call. |
| `ca_file` | no | PEM bundle to verify the Console's certificate. |
| `proc_root` | no (`/proc`) | Where to read `meminfo` and `pressure/memory`, for example `/host/proc` in a container. |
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
`--simulate` (fake VMs, see below), `--seed N` (for `--simulate` and retry jitter),
`--interval-seconds N` (override the config), `--verbose` (debug logs), `--version`.

It logs one summary line per interval to stderr:

```
tick 42 ok | host used 48211 MiB, psi 0.42 | VMs 12/12 read, limits 30720/49152 MiB (18432 reclaimed) | balloons: 3 changed, 1 clamped, 8 unchanged, 0 skipped | next in 9.8 s
```

Each balloon change gets its own line, with the Console's action and reason.

| Exit code | Meaning |
|---|---|
| 0 | Stopped normally, or `--once` succeeded |
| 1 | `--once` ran, but the interval did not succeed (for example, the Console could not be reached) |
| 2 | Config or key problem: fix it, then start again |
| 3 | The Console rejected the key (401 or 403): issue a new key |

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

`systemctl stop` sends SIGTERM. The agent finishes the current interval and exits with code 0.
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
- `--seed` makes a run repeatable.

To point it at a Console running on your machine, copy `example-config.json`
and set `"console_url": "http://127.0.0.1:8000"`. Then:

```sh
MEMORYOS_AGENT_KEY='mos_...' python3 agent/memoryos_agent.py \
  --config my-agent.json --simulate --interval-seconds 2
```

## What has been tested, and what has not

Tested: 88 unit tests (`agent/tests/test_agent.py` and
`agent/tests/test_agent_adversarial.py`). They take about two seconds and pass
on Python 3.9.6 and 3.11.9:

```sh
python -m unittest discover -s agent/tests -t . -v      # from the repository root
```

They cover:

- PSI and meminfo parsing.
- Converting balloon statistics from bytes to MiB, including the `deflate_on_oom` correction.
- The safety clamp.
- Retry-After parsing and backoff.
- The Console client against a real local `ThreadingHTTPServer`: the bearer header, the payload, and the 401, 403, 429, 5xx, redirect and malformed answers.
- A fake Firecracker API served on a real Unix socket. This exercises the Unix-socket HTTP client, `GET /balloon/statistics`, `GET /balloon` and `PATCH /balloon` for real.
- The fail-safe and config validation.
- Simulate mode end to end through `main()`.
- A check that the file imports only the standard library and runs with `python -I -S`.
- Adversarial cases: names with a trailing newline, `"failsafe": false`, huge
  numbers in the config, deeply nested JSON from the Console, integer limits too
  big for a float, an echoed key, terminal escapes in reasons, a short
  `Retry-After`, the fail-safe on a balloon that is still inflating, every VM
  bursting or idle at once, no VM readable, and a 20,000-case seeded sweep of the clamp.

**Not tested:**

- A live Firecracker host and real guest kernels.
- The exact error texts real Firecracker returns.
- The `deflate_on_oom` accounting, which follows the kernel driver but has not been measured.
- The systemd unit above.
- TLS against a deployed Console.

The agent has been exercised in simulate mode only.

## Known limits

- **Demand above the limit cannot be seen.** A squeezed guest reports demand
  close to its limit and rising `major_faults`. The Console should read that
  combination as a squeeze, not as demand that fits.
- If a post fails, that interval's readings are dropped. They are not buffered.
- VMs are read one after another, with one connection per API call. With many
  VMs whose sockets hang, an interval can take longer than `interval_seconds`.
  The per-call timeout is 2 seconds.
