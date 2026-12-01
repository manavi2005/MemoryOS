# Firecracker lab: MemoryOS against real microVMs on this Mac

> **Status: Runs A, B, C, D and E done on 1 December 2026.** Runs A and B
> were one pair of 15-minute runs, static then MemoryOS, on four microVMs with
> Firecracker 1.18 in this lab's Lima VM. The agent worked end to end against real
> Firecracker and no guest was OOM-killed, but the MemoryOS run did not lower mean host
> memory, so it failed the rule written before the runs. Results, and what they mean:
> [firecracker-results.md](firecracker-results.md); raw data: [firecracker/](firecracker/).
> **Runs C and D**, 8 microVMs side by side (4 static, 4 managed) with the changed
> controller and 60 minutes live, in a Linux VM with 8 vCPUs and 14 GiB, Run D with the
> groups swapped between the microVM slots, each under a protocol written before it.
> Each was invalid on its own (the slots, not the groups, set guest speed). Combined as
> the rule written before Run D says, the MemoryOS groups used 24.9% less host memory
> with no guest OOM kill or killed step, a success under that rule, but the managed
> guests finished only about 29% of the static guests' workload steps, two of them
> were squeezed to 3 and 0 MiB available, and at equal work the saving is an estimated
> 7 to 19% ([Runs C and D combined](firecracker-results.md#runs-c-and-d-combined)).
> **Run E**, 8 microVMs in interleaved pairs with a guest free-memory floor and a
> squeeze guard read from each guest's MemAvailable, 30 minutes live, judged alone
> after Run F was cancelled: INVALID under the rule written before it, because the
> groups were not matched before go-live (Phase 1 ratio 0.79, outside 0.90 to 1.10).
> Its Phase 2 showed 31.2% less host memory, which is not a result: the managed
> guests made 0.34 times the static guests' schedule progress. The safety changes
> worked: no managed guest fell below 122 MiB available, no extra major page faults,
> no OOM kills or killed steps ([Run E](firecracker-results.md#run-e-results)).
> The agent's deflate on exit ([E8](#e8-go-live)) ran on real Firecracker at the end
> of Runs C and D (Firecracker accepted each call; the recorder had already stopped),
> and again at the end of Run E.
> **Not yet run:** the sequential pair repeated in the opposite order (Runs C and D
> use the side-by-side design instead); Run F, Run E with the roles swapped
> (cancelled before Run E's go-live); a run on a host without nested
> virtualization; and [F4](#f4-optional-an-overcommitted-host), an overcommitted host. Where this guide
> says what you should see and the results page does not report it, that is what the
> code and the upstream documentation lead us to expect.
> The download links, file names and sizes were checked against the live sources on
> 2026-11-30 and checked again, independently, on 2026-12-01 (see
> [What was checked](#what-was-checked-for-this-guide)). That second check corrected
> three statements in this guide: whether a workspace-wide policy covers a new host,
> the agent's log text for a missing VM socket, and a Lima port forwarding clash (now
> prevented in the template).

Before this lab, MemoryOS had been tested in the digital twin and in the real-kernel
cgroup lab (see [README.md](README.md)), and its host agent, `agent/memoryos_agent.py`,
had never talked to a real Firecracker process. This lab closes that gap on one
Mac: a Linux VM with nested virtualization runs real Firecracker microVMs, real
Linux guests use memory on a schedule, and the real agent reads their balloon
statistics and resizes their balloons on the Console's instructions.

Files used by this guide, all in [`validation/firecracker_lab/`](../../validation/firecracker_lab/):

| File | Runs where | What it does |
|---|---|---|
| `lima-firecracker.yaml` | Mac (`limactl`) | Lima template: Ubuntu 24.04 arm64, `vmType: vz`, nested virtualization, 4 CPUs, 8 GiB (Runs C and D used 8 CPUs and 14 GiB) |
| `setup_firecracker.sh` | Linux VM | Installs Firecracker, gets a guest kernel and root file system, adds the workload |
| `launch_microvms.sh` | Linux VM | Boots N microVMs with a balloon through the Firecracker API; status, measurements, cleanup |
| `guest_workload.sh` | inside each guest | Uses memory on a repeatable schedule and logs the guest's own memory view |
| `agent-config.example.json` | Linux VM | Agent config for the four default microVMs |

## Contents

1. [What this proves and what it does not](#what-this-proves-and-what-it-does-not)
2. [Before you start](#before-you-start)
3. [What was checked for this guide](#what-was-checked-for-this-guide)
4. [A. Create the Linux VM](#a-create-the-linux-vm)
5. [B. Install Firecracker, a guest kernel and a root file system](#b-install-firecracker-a-guest-kernel-and-a-root-file-system)
6. [C. Boot the microVMs](#c-boot-the-microvms)
7. [D. The workloads inside the guests](#d-the-workloads-inside-the-guests)
8. [E. Connect the MemoryOS Console and agent](#e-connect-the-memoryos-console-and-agent)
9. [F. What to measure, and the static versus MemoryOS comparison](#f-what-to-measure-and-the-static-versus-memoryos-comparison)
10. [G. Troubleshooting](#g-troubleshooting)
11. [Cleaning up](#cleaning-up)

## What this proves and what it does not

A run gives first-hand evidence for these claims, which before 1 December 2026 rested
on unit tests and simulation only. What Runs A and B showed for each is in
[firecracker-results.md](firecracker-results.md); in short, the agent and the closed
loop worked, and a balloon gave memory back to the host where it landed on memory the
guest had touched, and saved nothing where it did not:

- **The agent works against real Firecracker.** Real `GET /balloon/statistics`
  answers from a real Linux balloon driver, and real `PATCH /balloon` calls.
- **A balloon really gives memory back to the host.** Firecracker's documentation
  says it discards inflated memory with `madvise(MADV_DONTNEED)`. The lab measures
  each Firecracker process's resident memory (RSS) before and after.
- **The closed loop works end to end:** Console target, agent safety clamp,
  balloon, guest, statistics, Console, with real timing (how many seconds a balloon
  takes to inflate and deflate).
- **The agent's `deflate_on_oom` accounting**, which before this lab followed the
  kernel driver's source but had not been measured, can be compared with the guest's
  own `/proc/meminfo` (Run B on 1 December 2026 agreed with it; see
  [C2](#c2-check-the-mechanism-by-hand-before-memoryos-touches-anything)).
- **What a squeezed guest really does:** OOM kills, deflate-on-OOM, major faults.

It does **not** prove:

- **Production performance.** The microVMs run inside a Linux VM inside macOS
  (nested virtualization). Firecracker's getting-started guide recommends bare-metal
  hosts (for example an EC2 `c5.metal`); a nested Apple-silicon setup is not a
  platform the Firecracker project tests. Its `docs/kernel-policy.md` also validates
  only host kernels 5.10, 6.1 and 6.18 with 4K pages and says other versions "might
  work"; the Ubuntu 24.04 kernel in the Linux VM is probably not one of them
  (`setup_firecracker.sh` prints the version). Timings here will differ from a real host.
- **Latency.** The workloads only hold memory; they serve no requests, so no p99
  latency is measured. The latency numbers in the Console (policy CI, risk dial) come
  from replays in the digital twin, which models latency.
- **Fleet scale.** One host with 4 to 8 microVMs.
- **Realistic demand.** The memory is real; the schedule (`guest_workload.sh`) was
  written for this lab, just as the twin's generators were. It tests the mechanism and
  the loop, not how MemoryOS does on real tenants' traffic.
- **TLS, the systemd unit, the jailer.** The lab uses plain http over a local tunnel,
  runs the agent by hand, and runs Firecracker without the jailer.

## Before you start

**Hardware and software.** Nested virtualization in Lima needs `vmType: vz`, an Apple
M3 or later, and macOS 15 or later. This Mac has an Apple M4 Pro, macOS 27.0.1, and
Lima 2.2.1 (checked with `limactl --version` and `sw_vers`). Colima's Docker VM is not
used: it was created without nested virtualization, so it has no `/dev/kvm`. The lab
makes its own Lima VM, `fc-lab`.

**Resources.** The Linux VM takes 4 of the 14 CPU cores and 8 of the 24 GiB of memory.
Its disk is a sparse 40 GiB file that should grow to a few GB. If Colima or Docker is
running, stop it during the lab if memory gets tight.

**Time.** About 30 minutes to set up, then at least 2 hours for the comparison runs
(two runs of 60 minutes or more; the first pair, at 15 minutes each, was too short).

**The agent key.** The Console issues an agent key at the moment you add a "real host"
in step [E3](#e3-add-the-host-in-the-console-this-issues-the-key). Nothing before that
step needs a key, and no script in this lab creates one. Do E3 only when you are ready
to connect the agent.

### Downloads

Every download happens inside the Lima VM except the Ubuntu image, which Lima fetches
on the Mac. Sizes are from the live sources on 2026-11-30 and were the same on
2026-12-01. The scripts fetch the newest
versions at run time, so later runs may get slightly different files.

| What | Source | Size | Downloaded by |
|---|---|---|---|
| Ubuntu 24.04 server cloud image, arm64 | `https://cloud-images.ubuntu.com/releases/24.04/release/ubuntu-24.04-server-cloudimg-arm64.img` | about 588 MB | `limactl start` (first time) |
| Ubuntu packages: acl, jq, squashfs-tools, e2fsprogs, curl, python3 (most are already in the image), plus package lists | Ubuntu archive via `apt-get` | a few tens of MB (estimate, not measured) | Lima provisioning script |
| Firecracker v1.18.0 for aarch64 (released 2026-11-09) and its checksum file | `https://github.com/firecracker-microvm/firecracker/releases/download/v1.18.0/firecracker-v1.18.0-aarch64.tgz` and `.tgz.sha256.txt` | 7,438,783 bytes (about 7.1 MiB) and 98 bytes | `setup_firecracker.sh` |
| Guest kernel `vmlinux-6.18.62` (aarch64) | `https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/20261125-454a9e84e707-0/aarch64/vmlinux-6.18.62` | 19,597,824 bytes (about 18.7 MiB) | `setup_firecracker.sh` |
| Guest root file system `ubuntu-24.04.squashfs` | `https://s3.amazonaws.com/spec.ccfc.min/firecracker-ci/20261125-454a9e84e707-0/aarch64/ubuntu-24.04.squashfs` | 96,088,064 bytes (about 91.6 MiB) | `setup_firecracker.sh` |

Total: roughly 0.7 GB. Nothing is installed on the Mac itself. The Firecracker tarball
is checked against its published SHA-256. The CI bucket publishes no checksums, so the
setup script prints the SHA-256 of the kernel and root file system for your records.

To repeat a run with exactly these files, pin them:

```sh
FC_VERSION=v1.18.0 CI_PREFIX=firecracker-ci/20261125-454a9e84e707-0/ \
  bash validation/firecracker_lab/setup_firecracker.sh
```

## What was checked for this guide

The user's question was a fair one: a guide can sound right and still be wrong. This
table separates what was checked, and how, from what was not. The rows were checked
on 2026-11-30, and a second reviewer checked them again on 2026-12-01 except where a
row says otherwise; rows marked "(2026-12-01)" were added by that second check.

| Claim | How it was checked | Result |
|---|---|---|
| Lima's `nestedVirtualization` works with `vmType: vz` on M3 or later with macOS 15 or later | `default.yaml` shipped with the installed Lima 2.2.1, and Lima's current `templates/default.yaml` on GitHub | Documented. 2.2.1 says "Only supported on Apple M3 or later with `vmType: vz` or `vmType: krunkit`"; the current template adds "macOS 15 or later". Worked here on 1 December 2026 (M4 Pro, macOS 27.0.1); see the nested Firecracker row below. |
| The template in this lab is valid for the installed Lima | `limactl validate` (with a throwaway `LIMA_HOME`, nothing created) | "OK", no unknown-field warnings; the filled config shows `vmType: vz`, `nestedVirtualization: true`, and the port 8000 ignore rule |
| `host.lima.internal` is 192.168.5.2 and reaches services that listen only on the Mac's 127.0.0.1 | Lima's user-mode network docs | Documented. Since Lima 2.3 this can be turned off with `networkOpts.hostLoopback: false` (default true). Not run here. |
| (2026-12-01) `limactl shell` opens in the Mac's current folder | Lima v2.2.1 source, `cmd/limactl/shell.go` | It runs `cd` to the Mac's current folder when that folder is inside a mount, and falls back to the home folder |
| (2026-12-01) Lima forwards VM ports back to the Mac | The installed Lima 2.2.1 `default.yaml` | Its built-in fallback rule forwards every port the VM listens on at 127.0.0.1 to the same port on the Mac. The template now ignores port 8000 so the SSH tunnel's port is not forwarded back |
| (2026-12-01) Host kernels Firecracker validates | Firecracker `docs/kernel-policy.md` and `README.md` ("Tested platforms") | Host kernels 5.10, 6.1 and 6.18 with 4K pages, on bare-metal EC2 instances. Other versions "might work". Nested virtualization is not mentioned |
| (2026-12-01) The checksum file works with `sha256sum --check` | Read the 98-byte `firecracker-v1.18.0-aarch64.tgz.sha256.txt` | One line: the hash, two spaces, `firecracker-v1.18.0-aarch64.tgz` |
| (2026-12-01) The Ubuntu image size | The `releases/24.04/release/` folder listing | 588M, release 20261017, with a `SHA256SUMS` file |
| Latest Firecracker release and its aarch64 asset | GitHub releases API | v1.18.0, 2026-11-09, `firecracker-v1.18.0-aarch64.tgz` 7,438,783 bytes, checksum file 98 bytes |
| Where the getting-started guide gets a guest kernel and root file system | Firecracker `docs/getting-started.md` | Newest dated prefix `firecracker-ci/YYYYMMDD-.../` in the `spec.ccfc.min` bucket; kernel `vmlinux-X.Y.Z`, root file system `ubuntu-X.Y.squashfs`; boot args `console=ttyS0 reboot=k panic=1`, plus `keep_bootcon` on aarch64 |
| Those artifacts exist for aarch64 right now | Listing of the S3 bucket | Prefix `firecracker-ci/20261125-454a9e84e707-0/` (still the newest of 62 dated prefixes on 2026-12-01; the listing is not truncated, so `sort \| tail -1` sees them all): kernels 5.10.271, 6.1.188, 6.18.62; `ubuntu-24.04.squashfs` 96,088,064 bytes; `vmlinux-6.18.62` 19,597,824 bytes |
| What is inside that root file system | Its `ubuntu-24.04.manifest` (209 packages) | systemd 255, bash 5.2, coreutils, procps, python3 3.12. **No stress-ng**, so the workload uses python3 |
| Balloon API: fields, units, pre-boot rule | Firecracker `docs/ballooning.md` and its OpenAPI spec (`src/firecracker/swagger/firecracker.yaml`, version 1.19.0-dev on `main`) | `PUT /balloon` needs `amount_mib` and `deflate_on_oom`; `stats_polling_interval_s` 0 turns statistics off; the device must be set up before boot; statistics cannot be turned on after boot, and `GET /balloon/statistics` then answers 400; memory fields are in bytes; inflated anonymous memory (what these microVMs use) is discarded with `MADV_DONTNEED` (memfd-backed memory with `MADV_REMOVE`); statistics are "an indication rather than a guarantee"; guests on Linux 6.12 or later also report `oom_kill` |
| (2026-12-01) The other API calls the lab makes | The same OpenAPI spec | `PUT /logger` (`log_path`, `level` one of Error, Warning, Info, Debug, Trace, Off, `show_level`, `show_log_origin`); `PUT /boot-source` needs `kernel_image_path`; `PUT /drives/{id}` needs `drive_id` and `is_root_device`; `PUT /machine-config` needs `vcpu_count` and `mem_size_mib`; `PUT /actions` with `InstanceStart`; `PATCH /balloon` needs `amount_mib`. The `--api-sock` and `--id` flags exist in `src/firecracker/src/main.rs` |
| (2026-12-01) What the Console does for a new host when a workspace-wide policy is active | `policies/services.py`, `active_policies_by_host` | A workspace-wide policy is in force only on hosts where its latest policy CI run since its last edit passed. A new host has no run, so it starts **Static** |
| The agent refuses plain http to a non-local host | `agent/memoryos_agent.py`, `_validate_console_url` and `_is_local_host` | Only `localhost`, `*.localhost` and loopback IPs are local. Anything else needs `"allow_insecure_http": true` |
| The example agent config is valid | Loaded with the agent's own `load_config` | Accepted; the same file with `host.lima.internal` and no `allow_insecure_http` is refused, as expected |
| The Console accepts only some host names | `config/settings/development.py` | `ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", "testserver"]`, fixed in code, no environment variable |
| Policy CI and the risk dial need 60 recorded intervals | `policies/certification.py` (`MIN_RECORDED_TICKS = 60`), `fleet/risk_dial.py` (`MIN_TICKS = 60`) | 60 intervals of 10 s: 10 minutes of agent reports |
| The lab scripts' logic | `bash -n` on all scripts; `guest_workload.sh --plan` for every profile; `launch_microvms.sh agent-config` and `summary` on test data; its Firecracker API helper against a fake API on a Unix socket | All behaved as intended on macOS. The second check reran `bash -n`, `--plan` for two profiles, and `agent-config` (its output matches `agent-config.example.json` apart from the socket folder); it did not rerun `summary` or the fake-API test. In Runs A and B on 1 December 2026 the scripts ran against real Firecracker; the `/dev/kvm` access problem those runs hit is in [G](#g-troubleshooting) |
| **Firecracker boots microVMs under nested virtualization on an M4 Pro** | Runs A to D on 1 December 2026 | **Verified on 1 December 2026, in four boots.** Four microVMs (Firecracker 1.18.0, guest kernel 6.18.62) booted in the Lima VM on this Mac for each of Runs A and B, and eight at once for each of Runs C and D (in a Linux VM with 8 vCPUs and 14 GiB). This is still not a platform the Firecracker project tests, and timings here may differ from a bare-metal host |

## A. Create the Linux VM

On the Mac, from the repository root:

```sh
cd ~/Desktop/memoryos/MemoryOS
limactl create --name=fc-lab --tty=false validation/firecracker_lab/lima-firecracker.yaml
limactl start fc-lab          # first start downloads the Ubuntu image (about 588 MB)
limactl shell fc-lab          # opens a shell in the Linux VM
```

`limactl shell` opens in the same folder you were in on the Mac, because your home
folder is mounted (read-only) at the same path. If it opens somewhere else, `cd` to the
repository's full path.

Inside the VM, confirm KVM exists:

```sh
uname -m             # should print aarch64
ls -l /dev/kvm       # should print a character device, for example: crw-rw---- 1 root kvm ... /dev/kvm
```

If `/dev/kvm` is missing, stop here and see [G. Troubleshooting](#g-troubleshooting).
Nothing else in the lab can work without it.

## B. Install Firecracker, a guest kernel and a root file system

Inside the VM, from the repository folder:

```sh
bash validation/firecracker_lab/setup_firecracker.sh
```

It prints six steps. In order, it:

1. checks for Linux, `/dev/kvm` and the tools it needs, and prints the host kernel
   version and page size with a note if Firecracker does not validate that kernel,
2. gives your user access to `/dev/kvm` (`sudo setfacl -m u:$USER:rw /dev/kvm`) and asks KVM for its API version (the answer should be 12),
3. downloads Firecracker, checks the SHA-256, and installs it as `/srv/fc-lab/bin/firecracker`,
4. downloads the newest guest kernel and the Ubuntu 24.04 root file system from Firecracker's CI bucket,
5. unpacks the root file system, adds `guest_workload.sh` as `/usr/local/bin/memoryos-workload` with a systemd service that starts it at boot, and builds `/srv/fc-lab/images/rootfs.ext4` (1 GiB, sparse),
6. writes `/srv/fc-lab/lab.env`.

Everything goes under `/srv/fc-lab`, on the VM's own disk. Nothing is written to the
repository. Rerunning is safe: downloads are reused and the disk image is rebuilt,
which is how you pick up edits to `guest_workload.sh`. To use the 6.1 kernel series
instead of the newest, run with `KERNEL_SERIES=6.1`.

## C. Boot the microVMs

```sh
bash validation/firecracker_lab/launch_microvms.sh up 4
```

For each microVM, the script starts one Firecracker process with its own API socket
(`/srv/fc-lab/run/vm-000N/api.sock`) and configures it with `curl --unix-socket`. For
`vm-0001` the calls are equivalent to:

```sh
S=/srv/fc-lab/run/vm-0001/api.sock
curl --unix-socket $S -X PUT http://localhost/logger \
  -d '{"log_path": "/srv/fc-lab/run/vm-0001/firecracker.log", "level": "Info", "show_level": true, "show_log_origin": false}'
curl --unix-socket $S -X PUT http://localhost/boot-source \
  -d '{"kernel_image_path": "/srv/fc-lab/images/vmlinux-6.18.62", "boot_args": "keep_bootcon console=ttyS0 reboot=k panic=1 memoryos.vm=vm-0001 memoryos.profile=web memoryos.seed=11"}'
curl --unix-socket $S -X PUT http://localhost/drives/rootfs \
  -d '{"drive_id": "rootfs", "path_on_host": "/srv/fc-lab/run/vm-0001/rootfs.ext4", "is_root_device": true, "is_read_only": false}'
curl --unix-socket $S -X PUT http://localhost/machine-config -d '{"vcpu_count": 1, "mem_size_mib": 1024}'
curl --unix-socket $S -X PUT http://localhost/balloon \
  -d '{"amount_mib": 0, "deflate_on_oom": true, "stats_polling_interval_s": 1}'
curl --unix-socket $S -X PUT http://localhost/actions -d '{"action_type": "InstanceStart"}'
```

(The script also sends `Content-Type: application/json` and stops with Firecracker's
own error text if any call fails.) The balloon must be configured before
`InstanceStart`: Firecracker does not accept a balloon device, or turn its statistics
on, after boot. `deflate_on_oom: true` lets a guest take pages back from the balloon
rather than kill a process. Each guest gets its own copy of the disk image. The guests
have no network; none is needed.

The default microVMs:

| VM | Memory | Workload profile (also its MemoryOS workload family) | Seed |
|---|---|---|---|
| vm-0001 | 1024 MiB | web | 11 |
| vm-0002 | 1024 MiB | batch | 12 |
| vm-0003 | 768 MiB | agent_sandbox | 13 |
| vm-0004 | 1024 MiB | ci_build | 14 |
| vm-0005 | 512 MiB | idle | 15 |
| vm-0006 | 768 MiB | leaky | 16 |

`up N` boots the first N rows (after row 6 the table repeats). Then:

```sh
bash validation/firecracker_lab/launch_microvms.sh status
tail -f /srv/fc-lab/run/vm-0001/serial.log     # the guest's console: kernel messages and the workload log
```

`status` prints, per microVM: the Firecracker process's RSS, the balloon's target and
actual size, the guest's MemTotal and MemAvailable as its balloon driver reports them,
OOM kills in the serial log, and killed workload steps. Below the table it prints the
latest `memoryos-meminfo` line each guest wrote itself.

A note on sizes: the forecaster was trained on simulated VMs of 1 to 8 GiB
(`engine/workloads.py`, `ALLOCATION_SIZES_MIB`). The 768 MiB and 512 MiB microVMs are a
little below that range. Calibration adapts online, but it is an extrapolation.

### C2. Check the mechanism by hand, before MemoryOS touches anything

This is the most direct answer to "is it real?". It needs no Console and no key.

1. Boot the VMs and wait about a minute, so `vm-0001` (web) holds its base memory.
2. Note `vm-0001`'s `FC_RSS`, `G_TOTAL` and `G_AVAIL` in `status`.
3. Inflate its balloon by 256 MiB and watch it move, second by second:

   ```sh
   bash validation/firecracker_lab/launch_microvms.sh balloon vm-0001 256
   ```

4. Read the guest's own view: `grep memoryos-meminfo /srv/fc-lab/run/vm-0001/serial.log | tail -n 3`.
5. Give the memory back: `bash validation/firecracker_lab/launch_microvms.sh balloon vm-0001 0`.

Write down what you see. If Firecracker and the Linux driver behave as their
documentation says, you should see:

- `actual_mib` climb to 256 within a few seconds. If it stays below the target, the
  guest is refusing or is slow, which is itself a finding.
- The guest's `available_mib` drop by about 256, in both the balloon statistics and the
  guest's own `memoryos-meminfo` line.
- The guest's `total_mib` **not** change, because the balloon has `deflate_on_oom`. The
  agent's README says a Linux guest keeps balloon pages inside MemTotal in that case and
  subtracts the balloon itself. Run B on 1 December 2026 confirmed this for Linux 6.18.62
  guests: MemTotal stayed at 983, 983, 732 and 983 MiB (vm-0001 to vm-0004),
  in the balloon statistics and in the guests' own `memoryos-meminfo` lines, while the
  balloons reached 735, 739, 512 and 767 MiB
  ([firecracker/memoryos.csv](firecracker/memoryos.csv); vm-0004 read 981 MiB once, at
  its first report, before its balloon moved). A guest whose balloon has no
  `deflate_on_oom` has not been measured.
- `fc_rss_mib` drop by up to 256 MiB. Only pages the guest had touched since boot were
  ever backed by host memory, so the drop can be smaller than 256 when the balloon takes
  pages that were never used. Run the step again after `vm-0002` (batch) has finished
  a job, with `balloon vm-0002 512`, to see the case MemoryOS is built for: memory a
  guest used once and then left idle.

If the balloon reaches its target but RSS never drops, even for memory the guest had
used, that contradicts Firecracker's documentation and should be investigated before
anything else.

## D. The workloads inside the guests

Each guest runs `memoryos-workload` (`guest_workload.sh`) from boot. It reads its
profile and seed from the kernel command line and uses memory on a repeatable schedule.
Sizes are percentages of the guest's MemTotal at start. Each step starts a python3
process that fills a buffer of that size, so every page is really written and really in
use. When the step ends, the process exits and frees it. Each step is planned to
start at a fixed time after the workload starts and holds its memory until its planned
end, not for a fixed time after the fill, so lateness does not build up across the
schedule; a fill that overruns its step still delays the next steps until an idle step
absorbs it (`late_s` in the log shows by how much). The base memory and the leaky
profile's growth are not on this planned clock. See cross-check 5 in
[F2](#f2-cross-checks-is-each-number-real).

| Profile | Schedule | Approximate peak |
|---|---|---|
| web | Base 35 to 45%. Steps of 30 to 60 s adding 0 to 8%; one step in six is a spike of 15 to 22% for 20 to 40 s | about 67% |
| ml_inference | Base 50 to 60%. 60 s steps adding 0 to 4%; one in ten is a spike of 10 to 15% | about 75% |
| batch | Base 5%. Idle 2 to 5 min, then a job of 45 to 70% for 1 to 3 min, repeated | about 75% |
| ci_build | Base 3%. Six build steps of 15 to 25 s climbing from 17% to 62%, then idle 1 to 2 min | about 65% |
| agent_sandbox | Base 8%. Idle 1 to 5 min, then a burst of 25 to 50% for 20 to 90 s | about 58% |
| idle | Base 5%, nothing else | 5% |
| leaky | Starts at 20%, adds 1% every 30 s up to 75% (about 30 minutes), then "restarts" | about 75% |

The guest's own operating system uses memory on top of these (systemd, journald; not
measured yet). With its full allocation, no guest should need the OOM killer. Every
step writes a line to the serial log, and every 10 seconds the guest writes its own
`/proc/meminfo` view. These three lines (the workload's start line, a step line and a
meminfo line) show the format only; the numbers are made up, not output from a run:

```
memoryos-workload vm=vm-0002 t=34 profile=batch start seed=12 total_mib=985 plan=0 start_uptime_s=34.87
memoryos-workload vm=vm-0002 t=262 profile=batch step=job mib=534 secs=121 base_mib=49 result=ok planned_start=107 fill_s=21.40 late_s=0.03
memoryos-meminfo vm=vm-0002 t=270 total_mib=985 available_mib=402 free_mib=371
```

`t` is the guest's uptime in whole seconds when the line was written; a step's line is
written when the step ends. `start_uptime_s` is the uptime the planned clock counts
from, `planned_start` is the step's planned start on that clock in seconds, `fill_s`
is how long the buffer took to fill (`-` if the process died first), and `late_s` is
how late the step started against plan. Logs written before this change, including
those of Runs A and B on 1 December 2026, end at `result=` and have no `start_uptime_s`.

`result=killed` means the step's process got SIGKILL, which inside the guest is almost
always the kernel's OOM killer. To preview a schedule without allocating anything:

```sh
MEMORYOS_PROFILE=batch MEMORYOS_SEED=12 MEMORYOS_TOTAL_MIB=985 \
  bash validation/firecracker_lab/guest_workload.sh --plan 20
```

The same seed gives the same schedule with the same bash version (the guest has bash
5.2; macOS has 3.2, whose random numbers differ). To change a schedule, edit
`guest_workload.sh`, rerun `setup_firecracker.sh` (it reuses the downloads and rebuilds
the disk image), then `launch_microvms.sh down` and `up` again.

## E. Connect the MemoryOS Console and agent

### E1. Start the Console on the Mac

In a Mac terminal, as the repository README describes:

```sh
cd ~/Desktop/memoryos/MemoryOS
source .venv/bin/activate
python manage.py migrate
python manage.py runserver 127.0.0.1:8000
```

Keep it on 127.0.0.1. The next step explains why that is enough.

### E2. Make the Console reachable from the Linux VM

Two things stand in the way, and the two options below handle them differently:

- **The agent's own rule.** `memoryos_agent.py` refuses a plain `http://` Console URL
  unless the host is local (`localhost`, a `*.localhost` name, or a loopback IP such as
  127.0.0.1). For anything else it requires `"allow_insecure_http": true` in its config,
  because the key would otherwise cross the network unencrypted. It never follows
  redirects.
- **Django's host check.** `config/settings/development.py` sets
  `ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", "testserver"]` in code, with no
  environment variable. A request whose `Host` header is anything else (for example
  `host.lima.internal:8000`) gets HTTP 400.

**Option 1 (recommended): an SSH tunnel. No settings change, no insecure flag.**
Lima writes an SSH config for each VM. In a second Mac terminal:

```sh
ssh -F ~/.lima/fc-lab/ssh.config -o ControlMaster=no -o ControlPath=none \
    -o ExitOnForwardFailure=yes -N -R 8000:127.0.0.1:8000 lima-fc-lab
```

This makes port 8000 on the VM's own loopback forward to port 8000 on the Mac's
loopback. The `ControlMaster`/`ControlPath` options make it a separate connection, so it
does not hand the forward to a shared `limactl shell` connection and exit;
`ExitOnForwardFailure` makes it fail loudly if port 8000 in the VM is taken. Inside the VM the Console is then `http://127.0.0.1:8000`: the agent treats it
as local, and Django sees `Host: 127.0.0.1:8000`, which is allowed. Keep this terminal
open while the agent runs.

Start the Console (E1) before the tunnel. One Lima behaviour matters here: by default
Lima forwards every port that the VM listens on at 127.0.0.1 to the same port on the
Mac. The tunnel makes the VM listen on 127.0.0.1:8000, so without a rule Lima would try
to forward that port back to the Mac's port 8000, where the Console runs, or take that
port first if you restart the Console later. `lima-firecracker.yaml` has a
`portForwards` rule that ignores port 8000 to prevent this. If you created the VM from
an older copy of the template, add the rule with `limactl edit fc-lab` (or use another
port in the VM, for example `-R 18000:127.0.0.1:8000` and `http://127.0.0.1:18000`;
Django ignores the port when it checks `ALLOWED_HOSTS`). This clash follows from Lima's
documented default rule; it has not been observed here.

**Option 2: `host.lima.internal`. Needs a small code change.** Lima's documentation says
`host.lima.internal` (192.168.5.2) reaches services that listen only on the Mac's
127.0.0.1, so the dev server does not need to listen on 0.0.0.0. (Lima 2.3 and later can
turn this off with `networkOpts.hostLoopback: false`; it is on by default, and the
installed Lima 2.2.1 has no such option.) (Binding 0.0.0.0 would
also expose a `DEBUG = True` dev server to your local network, so avoid it.) You would
need to:

1. allow the name in `config/settings/development.py`, for example by making the list
   extendable from the environment (this is a suggestion; it has not been applied):

   ```python
   ALLOWED_HOSTS = ["localhost", "127.0.0.1", "[::1]", "testserver", *env_list("DJANGO_DEV_EXTRA_HOSTS")]
   ```

   then start the Console with `DJANGO_DEV_EXTRA_HOSTS=host.lima.internal python manage.py runserver 127.0.0.1:8000`
   (`env_list` comes from `base.py` through `from .base import *`);
2. use `http://host.lima.internal:8000` as the agent's `console_url` and add
   `"allow_insecure_http": true` (`launch_microvms.sh agent-config` adds it for you and
   says so).

**Check the connection without a key.** Inside the VM:

```sh
curl -s http://127.0.0.1:8000/healthz/                  # expect {"status": "ok", ...}
curl -s -X POST http://127.0.0.1:8000/api/v1/ingest/     # expect {"error": "invalid_key", "detail": ...} (HTTP 401)
```

The second answer proves the agent's endpoint is reachable. It needs no key and stores
nothing. With Option 2, use `http://host.lima.internal:8000` instead; an HTTP 400 page
there means `ALLOWED_HOSTS` does not include the name yet.

### E3. Add the host in the Console (this issues the key)

Do this only when you are ready to connect the agent. In the Console (open
http://127.0.0.1:8000 on the Mac and sign in):

1. **Hosts**, then **Add host**.
2. Host type: **Real host (runs the MemoryOS agent)**. Name: `fc-lab`. Total memory
   (GiB): `8`, the Linux VM's memory. The Console keeps a 2 GiB reserve, so it plans
   with 6 GiB.
3. The Console creates the host, issues its agent key, and opens **Agent keys for
   fc-lab**. The key starts with `mos_` and is shown **once**, inside a line of the form
   `export MEMORYOS_AGENT_KEY="mos_..."`. In E5 paste only the key, the part between the
   quotes. Keep the page open until E5. If you lose it, **Issue new key** on the same
   page, and **Revoke** the old one.

On the host page, the **Controller** card says **Static** when no policy is in force
for this host, and a new host always starts that way. Even a workspace-wide active
policy (one with "Applies to: All hosts") is in force only on hosts where its latest
policy CI run since its last edit passed (`policies/services.py`), and a new host has
no run yet. Once you certify such a policy on `fc-lab` and it passes, it takes effect
on `fc-lab` at once, without an **Activate** click.

### E4. Write the agent config

Inside the VM, with the microVMs running:

```sh
bash validation/firecracker_lab/launch_microvms.sh agent-config http://127.0.0.1:8000 fc-lab > /srv/fc-lab/agent.json
cat /srv/fc-lab/agent.json
```

It lists each running microVM with its `vm_id`, `api_socket` and `allocated_mib`, and
its profile as the `workload`. For the default four it produces exactly
`validation/firecracker_lab/agent-config.example.json`, which you can copy instead.
`deflate_on_oom` is left out on purpose: the agent reads it from `GET /balloon`.
`min_limit_mib` is left at the agent's default, 256 MiB, which matches the Console's floor.

### E5. Give the agent its key without saving it anywhere

```sh
read -rs -p 'Agent key: ' MEMORYOS_AGENT_KEY && echo && export MEMORYOS_AGENT_KEY
```

Paste only the key (it starts with `mos_`; no `export`, no quotes) and press Enter. It is
not echoed and not stored in shell history. Pasting the whole `export ...` line makes the
agent stop with exit code 2 (a key with spaces); pasting the quotes too gets the key
rejected (exit code 3). The agent reads the key only from this environment variable,
never from the config file.

### E6. Dry run: one interval, then continuous

```sh
python3 agent/memoryos_agent.py --config /srv/fc-lab/agent.json --once --dry-run --verbose
echo "exit code $?"
```

A good run logs one summary line (after the timestamp and `memoryos-agent INFO`) that
starts `tick 0 ok`, with `VMs 4/4 read`, and exits with code 0. The number is the
Console's interval counter for this host: 0 on its first accepted report, higher on
later runs. A dry run reads and posts as normal but never
resizes a balloon; it logs what it would have done. Other exit codes: 1 means the
interval failed (usually the Console could not be reached), 2 means a config or key
problem, 3 means the Console rejected the key. See [G](#g-troubleshooting).

Then leave it running. This is also the **static** half of the comparison in
[F3](#f3-the-static-versus-memoryos-comparison), and it records the history that
policy CI needs:

```sh
python3 agent/memoryos_agent.py --config /srv/fc-lab/agent.json --dry-run
```

Use a second VM shell (another `limactl shell fc-lab` from the repository folder on the
Mac, or `tmux` if the VM has it) for the commands that follow.

### E7. Certify and activate a policy

The Console sends real targets only when a policy is active for the host. With none,
it answers every report with `"action": "hold"` at the full allocation. Activation
needs a passing policy CI run on this host, and policy CI needs at least 60 recorded
intervals: 10 minutes of the agent running at its 10-second interval.

After 10 minutes or more:

1. **Policies**, then **New policy**. Name it, for example `fc-lab lab`. Set **Applies
   to** to `fc-lab` so it affects no other host. The other defaults are a reasonable
   start (Minimum VM memory 256 MiB, adaptive calibration on).
2. On the policy's page, under **Run policy CI**, pick `fc-lab` and click **Certify**.
   It replays up to two hours of this host's recorded demand in the digital twin, plus
   a synchronized burst and a demand drift. Its gates are no OOM kills, no host
   overflow, p99 within the latency budget, squeeze rate within the risk budget, and a
   calibrated forecast. These are simulated results on real recorded demand.
3. If it passes, click **Activate** next to `fc-lab`. The host page's Controller card
   should now say **Reclaiming**.

If it fails, the page says which gate failed. Read it before loosening anything.

### E8. Go live

Stop the dry-run agent (Ctrl-C) and start it without `--dry-run`:

```sh
python3 agent/memoryos_agent.py --config /srv/fc-lab/agent.json
```

Each balloon change gets its own log line, for example
`vm-0002: balloon 0 -> 512 MiB (limit 512 MiB) inflate: ...`, and the local clamp is
logged when it trims a request. Two separate limits slow reclaim: the Console takes at
most the policy's largest reclaim step from a VM per interval (128 MiB in a new
policy; a policy saved before that default keeps its own value until it is edited),
and the agent lets a balloon grow by at most 1024 MiB per step. Giving memory back is never slowed by the agent.

**Stopping the live agent.** On Ctrl-C (SIGINT), SIGTERM or SIGHUP (which a closed
terminal or a dropped SSH connection sends), the agent deflates every balloon it moved
before it exits, so no guest is left squeezed by a controller that is no longer
watching it. If that deflate fails, the agent exits with a non-zero code. An agent
started under `nohup` keeps ignoring hangups, so closing its terminal does not stop it.
This is covered by the agent's unit tests against fake Firecracker sockets, and the
SIGTERM path ran against real Firecracker at the end of Runs C and D: the agent deflated
every balloon it had moved and Firecracker accepted each call (the recorder had already
stopped, so the memory coming back was not recorded). SIGINT and SIGHUP have not been
tried against real Firecracker. SIGKILL cannot be caught and always leaves the
balloons where they are. `--keep-balloons-on-exit` turns the deflate off (see
[F4](#f4-optional-an-overcommitted-host) for when that matters).
Runs A and B on 1 December 2026 predate this: with the agent stopped and
the balloons frozen at their last size, two guests fell to 10 and 12 MiB available,
and the balloons were deflated by hand. A dry-run agent never moves a balloon, so it
has none to deflate. To deflate one by hand:
`bash validation/firecracker_lab/launch_microvms.sh balloon vm-0001 0`.

## F. What to measure, and the static versus MemoryOS comparison

### F1. Measurements

| What | Why it matters | Where |
|---|---|---|
| Balloon target and actual size | Did a command take effect, and how fast | `status`; `watch` columns `balloon_target_mib`, `balloon_actual_mib`; `curl --unix-socket /srv/fc-lab/run/vm-0001/api.sock http://localhost/balloon/statistics` |
| Firecracker RSS per microVM | The host memory each guest really costs. This is the number density depends on | `status` column `FC_RSS`; `watch` column `fc_rss_mib`; `grep VmRSS /proc/<pid>/status` |
| Guest available memory, two ways | Is the guest short of memory | Balloon statistics `available_memory` (bytes); the guest's own `memoryos-meminfo` lines in `serial.log` |
| Guest OOM kills | The price of reclaiming too much | `grep -a 'Killed process' /srv/fc-lab/run/vm-*/serial.log`; balloon statistics `oom_kill` (guests on Linux 6.12 or later; the default kernel is 6.18.62); `result=killed` lines |
| Major faults | A squeezed guest pages in from disk | Balloon statistics `major_faults` (cumulative); the agent sends the per-interval difference |
| Linux VM memory and pressure | Host-level headroom and stalls | `grep MemAvailable /proc/meminfo`; `cat /proc/pressure/memory`; the agent's per-interval line |
| What the Console decided and why | The controller's view | Host page: Controller card, Memory chart, Squeezed VMs per interval, MicroVMs table, Recent controller decisions; each VM's page |
| Risk dial | What other risk budgets would have reclaimed on this host's recorded demand | Host page, once 60 intervals are recorded. It replays the recorded demand in the twin, so it is a simulation on real data, not a measurement |
| Agent log | What was applied and what the clamp trimmed | The agent's terminal |

To record everything to a CSV file every 5 seconds:

```sh
bash validation/firecracker_lab/launch_microvms.sh watch 5    # writes /srv/fc-lab/results/watch-<UTC time>.csv
```

`watch` prints the file name when it starts. To summarise a file, pass that name, for
example `bash validation/firecracker_lab/launch_microvms.sh summary /srv/fc-lab/results/watch-20261202T090000Z.csv`.
`watch` refuses to write to a CSV that already has data (an existing empty file is
accepted), so give each run its own file name, or leave the name out to get a
time-stamped one. One file then always holds one run.

### F2. Cross-checks: is each number real?

1. **The mechanism**, by hand: [C2](#c2-check-the-mechanism-by-hand-before-memoryos-touches-anything).
2. **The agent against the guest.** For a VM at one moment, the Console's demand should
   be close to the guest's own `total_mib - available_mib` minus the balloon's
   `actual_mib`, taken from `serial.log` and `status`. A large, persistent gap means the
   agent's `deflate_on_oom` correction is wrong for this kernel.
3. **The Console against the agent.** The VM page's numbers at a tick should match what
   the agent read at that interval (`--verbose` shows the readings).
4. **The host against the sum of guests.** The sum of `FC_RSS` should account for most
   of the Linux VM's used memory beyond its own baseline.
5. **Seeds and timing.** Two runs with the same seeds should produce the same
   `memoryos-workload` step lines: the same steps, in the same order, of the same size,
   at the same planned times. Runs A and B on 1 December 2026 matched in step order and
   size but not in timing: filling buffers ran at a different speed in each run, and Run B finished 30
   workload steps inside the window against Run A's 15, so the pair was not like for
   like ([firecracker-results.md](firecracker-results.md)). `guest_workload.sh` now
   plans each step at a fixed time after the workload starts, and logs
   `planned_start=`, `fill_s=` and `late_s=` on each step line and `start_uptime_s=` on
   its start line ([D](#d-the-workloads-inside-the-guests)). Guests pick this up only
   from a rebuilt guest image: rerun `setup_firecracker.sh`, then `launch_microvms.sh
   down` and `up`. After that, compare `planned_start` and `late_s` across runs (or `t`
   minus `start_uptime_s`; `t` alone is guest uptime, and each guest's workload starts
   at a slightly different uptime). If `late_s` differs a lot between runs, demand over
   time differed and the comparison below is not like for like. With fills as slow as
   in Runs A and B (0.28 to 0.82 s per MiB), expect some lateness.

### F3. The static versus MemoryOS comparison

Decide what counts as success before you look at the numbers, and report every run,
including bad ones. A suggested rule:

- **Success:** the MemoryOS run's mean summed Firecracker RSS is clearly lower than the
  static run's (say by 15% or more), with zero guest OOM kills and zero killed workload
  steps.
- **Partial:** RSS is lower but some steps were killed or guests hit OOM. Report how many,
  and in which profiles.
- **Failure:** no meaningful RSS reduction, or the Linux VM itself ran short of memory.

Runs A and B on 1 December 2026 used this rule with 15-minute runs and failed it
([firecracker-results.md](firecracker-results.md)). Two lessons for later runs.
First, Firecracker backs only memory a guest has touched, so a static run can sit close
to its guests' in-use floor (Run A was only 5% above it), and a fixed 15% bar can be out
of reach for any balloon policy: report each run's in-use floor next to its mean RSS. Second, 15 minutes from
cold boot is mostly the first climb, so run for 60 minutes or more.

**Run A, static (60 minutes or more).** Fresh microVMs, agent in `--dry-run` (E6), so balloons
never move:

```sh
bash validation/firecracker_lab/launch_microvms.sh down
bash validation/firecracker_lab/launch_microvms.sh up 4
# terminal 1: python3 agent/memoryos_agent.py --config /srv/fc-lab/agent.json --dry-run
# terminal 2:
STATIC_CSV=/srv/fc-lab/results/static-$(date -u +%Y%m%dT%H%M%SZ).csv
bash validation/firecracker_lab/launch_microvms.sh watch 5 "$STATIC_CSV"
```

Run A also provides the 60 or more intervals policy CI needs (E7).

**Run B, MemoryOS (the same length as Run A).** Same seeds, fresh guests, policy active, agent live:

```sh
bash validation/firecracker_lab/launch_microvms.sh down
bash validation/firecracker_lab/launch_microvms.sh up 4
# terminal 1: python3 agent/memoryos_agent.py --config /srv/fc-lab/agent.json
# terminal 2:
MEMORYOS_CSV=/srv/fc-lab/results/memoryos-$(date -u +%Y%m%dT%H%M%SZ).csv
bash validation/firecracker_lab/launch_microvms.sh watch 5 "$MEMORYOS_CSV"
```

The time-stamped names matter: the files of Runs A and B are `static.csv` and
`memoryos.csv`, and on a Linux VM that still holds them `watch` refuses those names.
Stop each run after the same length of time, recorder first: Ctrl-C `watch` in
terminal 2, then stop the agent in terminal 1. In that order the live agent's deflate
on exit ([E8](#e8-go-live)) is not in the recorded window. Then, in the same terminal 2
shell (so both names are still set; `ls /srv/fc-lab/results/` lists them otherwise):

```sh
bash validation/firecracker_lab/launch_microvms.sh summary "$STATIC_CSV"
bash validation/firecracker_lab/launch_microvms.sh summary "$MEMORYOS_CSV"
```

The summary gives mean and peak summed Firecracker RSS, mean memory held by balloons,
the Linux VM's lowest MemAvailable, the lowest MemAvailable each guest reported, and
the number of OOM kills and killed workload steps during the run. Repeat both runs at
least once, and once in the opposite order (B then A), because the second run of a
session can differ from the first; the time-stamped names keep each repeat in its own
file. Two more things
Runs A and B taught: the Console kept a VM's history by name, so runs that reused
the names vm-0001 to vm-0004 on the same Console host handed one run's history to the
next (the Console now resets a VM's history when its guest reboots, which it detects
from the instance id the agent reports); and order and timing effects are easier to remove by running both groups at
once. Runs C and D use that design: 4 static and 4 managed microVMs side by side, each
group on a fresh Console host, and Run D with the groups swapped between the microVM
slots. Results: [Run C](firecracker-results.md#run-c-results),
[Run D](firecracker-results.md#run-d-results) and
[Runs C and D combined](firecracker-results.md#runs-c-and-d-combined) (summarised in
the status note at the top of this guide). For the next run, record throughput
(workload steps finished, MiB filled) per group next to mean RSS: in Runs C and D the
managed guests saved host memory partly by doing much less work.

To copy results to the Mac (from a Mac terminal):

```sh
mkdir -p var/firecracker-lab
limactl shell fc-lab ls /srv/fc-lab/results/        # find each run's file name
f=static-20261202T090000Z.csv                       # an example; use a name from the list
limactl shell fc-lab cat "/srv/fc-lab/results/$f" > "var/firecracker-lab/$f"
```

Repeat the last two lines for the MemoryOS run's file.

**Reading the results.** Each `up` moves the previous run's guest logs (`serial.log`
and `firecracker.log` per microVM) to `/srv/fc-lab/results/run-started-<time>/`, where
`<time>` is the UTC time that run's own `up` started (from its `started_utc` file), not
the time it was archived, so the folder is easy to match to the run's CSV. A run with
no recorded start time goes to `run-archived-<time>/` instead. `down` leaves the logs
in place until the next `up`. The serial logs run past the recorded window, because
the microVMs keep running after `watch` stops, so compare only lines whose `t=` falls
inside it. Because `watch` never writes to a file that already has data, each CSV
holds exactly one run. For Runs A and B, `python validation/firecracker_lab/plot_results.py`
reads the CSVs copied to `docs/validation/firecracker/`, draws the chart and prints the
headline RSS and balloon figures the results page quotes (the page's other figures were
computed from the same files).

### F4. Optional: an overcommitted host

A host that does not overcommit packs only microVMs whose allocations fit in its
memory. That is a planning rule, not a Firecracker limit: Firecracker backs only memory
a guest has touched, so a static host can boot more microVMs than fit, and stays safe
only as long as their touched memory never adds up to more than the host has. How far a
host can be overcommitted at a stated risk is the question MemoryOS's forecasts, checked
by Policy CI, are meant to answer. To test it, boot eight (7,168 MiB allocated in total)
on the 8 GiB Linux VM, which the Console plans as 6 GiB usable, once static (agent in
dry run) and once with MemoryOS:

```sh
bash validation/firecracker_lab/launch_microvms.sh down
bash validation/firecracker_lab/launch_microvms.sh up 8
bash validation/firecracker_lab/launch_microvms.sh agent-config http://127.0.0.1:8000 fc-lab > /srv/fc-lab/agent.json
```

All eight boot, because nothing is backed until a guest touches it. If their peaks line up,
the Linux VM can run out of memory and its own OOM killer may kill a Firecracker process,
which ends that microVM. That outcome is a result too; write it down. Policy CI was
certified on four VMs, so certify again after the new VMs have reported for 10 minutes.

With more allocated than the host has, stopping the live agent deflates every balloon
it moved ([E8](#e8-go-live)); if the guests then grow together, the Linux VM can run
short. End the run with `launch_microvms.sh down` before you stop the agent (the agent
then logs that the VMs no longer answer), or run the agent with
`--keep-balloons-on-exit` for this step, which leaves the guests squeezed with nothing
watching them until you deflate the balloons by hand.

## G. Troubleshooting

**`/dev/kvm` does not exist in the Linux VM.**
- Check the VM was created from this template: `grep -E 'vmType|nestedVirtualization' ~/.lima/fc-lab/lima.yaml`
  on the Mac should show `vz` and `true`. `vmType` cannot be changed after creation;
  delete and recreate the VM.
- Inside the VM, `sudo dmesg | grep -i kvm` says why KVM did not start.
- If none of this helps, nested virtualization may not work with this combination of
  Lima, macOS and the Ubuntu kernel. Write down the versions. There is no workaround on
  this Mac; the fallback is a Linux machine with KVM (for example an EC2 `.metal`
  instance, as the Firecracker guide recommends).

**The repository folder is empty or unreadable inside the VM.** The repository lives
under `~/Desktop`, which macOS protects. macOS may ask whether Lima may access the
Desktop folder; allow it (System Settings, Privacy & Security, Files and Folders) and
restart the VM. This is an expected macOS behaviour for protected folders, not something
observed with Lima on this Mac. The other fix is to keep a copy of the repository
outside `~/Desktop`.

**"Permission denied" on `/dev/kvm`, usually for the second microVM onward.** Seen on
the first real run (2026-12-01): vm-0001 booted and vm-0002 failed with `Error creating
KVM object: Permission denied`. On Ubuntu, systemd-logind rewrites `/dev/kvm`'s access
list whenever a login session starts or ends, and every `sudo` call and every
`limactl shell` is one, so a `setfacl` entry disappears between microVMs. The fix that
lasts is the `kvm` group, which `setup_firecracker.sh` now adds:
`sudo usermod -aG kvm $USER`. It applies only to new sessions, and Lima reuses one SSH
connection, so on the Mac close it first:
`ssh -F ~/.lima/fc-lab/ssh.config -O exit lima-fc-lab`. Then `id` inside the VM lists
`kvm`, and `launch_microvms.sh up` refuses to start without it.

**Firecracker exits right away, or `InstanceStart` fails.** Read
`/srv/fc-lab/run/vm-0001/firecracker.log` and `serial.log`. Under nested virtualization,
an error creating the interrupt controller (GIC) or a vCPU is a platform limit, not a
lab bug. Try the 6.1 kernel series (`KERNEL_SERIES=6.1`, then rerun setup), and the
previous Firecracker release (`FC_VERSION=...`). Inside the Linux VM,
`sudo dmesg | grep -i -E 'kvm|gic'` may show whether KVM started with a working
virtual interrupt controller. An error about the API socket (for example "Address in
use") most likely means a stale socket or a Firecracker still running from an earlier
`up`: run `down`, then `up`. (The exact error texts are not checked; Firecracker's
FAQ says to read the response of the `InstanceStart` request, which the script prints.)

**The guest boots but the workload log never appears.** Look for `memoryos-workload` in
`serial.log`. If systemd started it but nothing prints, the console may not be ttyS0;
check the kernel messages at the top of `serial.log`. Rerun setup if you edited files
in the root file system by hand.

**`GET /balloon/statistics` answers 400.** Statistics are off for that VM. They can be
turned on only before boot. `launch_microvms.sh` always turns them on; a VM booted by
hand without `stats_polling_interval_s` needs a reboot.

**`G_TOTAL` and `G_AVAIL` show `-`.** The guest has not reported yet. The first report
arrives about one polling interval (1 s) after the driver loads.

**Agent: `config error: console_url uses plain http to a host that is not local`.** Use
the tunnel (Option 1) and `http://127.0.0.1:8000`, or add `"allow_insecure_http": true`
(Option 2).

**Agent: `console unavailable (attempt N): cannot reach the Console: [Errno 111] Connection refused`.** Nothing
listens on port 8000 in the VM: the tunnel is not running. If the tunnel runs but the dev
server on the Mac does not, the connection is accepted and then closed, so the message
after "cannot reach the Console:" is different (for example "Remote end closed connection
without response"; not checked). Check with `curl -s http://127.0.0.1:8000/healthz/`
inside the VM.

**Agent: `console rejected (attempt N): HTTP 400 ...` with HTML in the detail.** Django
rejected the `Host` header: Option 2 without the `ALLOWED_HOSTS` change.

**Agent exits with code 3.** The Console rejected the key (401 or 403). Issue a new key
on the host's Agent keys page and repeat E5.

**Agent exits with code 2.** A config problem, or `MEMORYOS_AGENT_KEY` is not set in
this shell (E5 must be repeated in each new shell).

**Agent: `vm-0001: skipped this interval: /srv/fc-lab/run/vm-0001/api.sock does not exist`,
or `... nothing is listening on /srv/fc-lab/run/vm-0001/api.sock (is the VM running?)`.**
(These are the texts `_describe_error` in `agent/memoryos_agent.py` produces for a missing
socket file and for a socket with no process behind it.) That microVM is not running
(`status`), or the config lists more VMs than were booted (regenerate it with
`agent-config`). `no permission to open .../api.sock` means the agent runs as a different
user: run it as the same user that ran `up`, so it can open the sockets.

**The agent runs live but never changes a balloon** (its summary line keeps saying
`0 changed`). Check the host page's Controller card. With no active policy for `fc-lab`
the Console answers every VM with `"action": "hold"` and the full allocation, so there is
nothing to change (E7). Its reason, "No active policy: static allocation.", appears in
the Console, not in the agent log, because the agent logs reasons only for changes.

**Policy CI: `Not enough telemetry yet: need 60 intervals`.** Keep the agent running and
try again.

**Agent warns that memory pressure (PSI) is not available.** The Linux VM's kernel has
no `/proc/pressure/memory`; the agent reports 0.0. The lab still works, but the Console
sees no host pressure.

**The Linux VM itself runs out of memory.** Firecracker's FAQ says a Firecracker
process that exits with code 12 ran out of host memory; `sudo dmesg | grep -i 'killed process'`
in the Linux VM shows whether its OOM killer took one. Boot fewer microVMs, or stop the VM
(`limactl stop fc-lab`), raise `memory` in `~/.lima/fc-lab/lima.yaml`, and start it again.

## Cleaning up

```sh
# inside the VM
bash validation/firecracker_lab/launch_microvms.sh down
# on the Mac
limactl stop fc-lab
limactl delete fc-lab      # permanently deletes the VM's disk, including /srv/fc-lab and its results
```

Copy any results you want to keep before `limactl delete`. Stop the SSH tunnel with
Ctrl-C. Revoke the lab's agent key on the host's Agent keys page when you are done.

For how the same controller would drive full virtual machines (QEMU and libvirt,
Cloud Hypervisor, Hyper-V, VMware, Proxmox) and containers, see [full-vms.md](full-vms.md).
