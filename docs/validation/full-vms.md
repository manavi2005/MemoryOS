# Full virtual machines and containers: what carries over

> **Status: design notes.** MemoryOS has an adapter for Firecracker microVMs
> (`agent/memoryos_agent.py`, run against real Firecracker 1.18 in Runs A and B on
> 1 December 2026, then in Runs C and D, side by side against static microVMs; results in
> [firecracker-results.md](firecracker-results.md), setup in
> [firecracker-lab.md](firecracker-lab.md)) and a real-kernel adapter for cgroup v2
> containers (`validation/cgroup_lab/`, measured). There is **no adapter yet** for QEMU,
> libvirt, Cloud Hypervisor, Hyper-V, VMware or Proxmox, and nothing on this page has
> been run against them. Interface details below were checked against each project's
> documentation on 2026-11-30 where marked, and checked again on 2026-12-01 (which
> corrected the libvirt `last_update` name, the Proxmox auto-ballooning note and the
> verification notes for Cloud Hypervisor and Hyper-V); the rest is marked as unchecked.

Short answer to "does it scale to actual VMs?": the controller does, with an adapter
per hypervisor. The engine only decides a target memory limit per VM; applying that
limit is a small, platform-specific piece of code. Whether lowering a limit saves host
memory depends on how the hypervisor backs guest memory (point 1 below); the first
real Firecracker pair (Runs A and B) turned on exactly this. Beyond that, what changes for full VMs is
mostly on the actuation side (bigger memory, slower balloons, guests you do not
control), and two parts of the model need work before you trust it there (VM sizes
beyond its training range, and daily patterns it cannot see). Compute is not the
problem.

## The split: engine, Console, adapter

| Layer | What it does | Platform-specific? |
|---|---|---|
| Engine (`engine/`, `intelligence/`) | Every 10-second tick, for each VM: forecast the peak working set over the next 20 seconds, turn it into a calibrated upper bound, add headroom, apply guard rails, and output a **target limit in MiB** with a reason | No. Pure numpy; it never sees a hypervisor |
| Console (`fleet/`, `/api/v1/ingest/`) | Takes one report per host per tick: per VM `vm_id`, `workload`, `allocated_mib`, `demand_mib`, `limit_mib`, `resident_mib`, `major_faults`, plus host `used_mib` and `psi_some_avg10`. Answers with `{"tick", "targets"}`, one `{"vm_id", "limit_mib", "action", "reason"}` per VM | No. Nothing in the contract says Firecracker |
| Adapter (the host agent) | Reads guest memory statistics, converts them to that report, and applies each limit through a local safety clamp | **Yes.** This is the only part to write per platform |

In `agent/memoryos_agent.py` the platform lives in one class, `FirecrackerFleet`, with
four methods: `begin_interval()`, `read_host()` (from `/proc`), `read_vm(vm)` (returns
the balloon statistics in Firecracker's field names and units, plus whether the balloon
has `deflate_on_oom`) and `set_balloon(vm, amount_mib)`. A libvirt or QEMU adapter is a second class with the same four methods
that translates units and signs. The clamp, the fail-safe, the retry logic and the
Console client stay as they are.

## Mechanisms by platform

| Platform | Apply a limit | Read guest memory | Watch out for |
|---|---|---|---|
| **Firecracker** (today) | `PATCH /balloon {"amount_mib": allocated - limit}` on the VM's API socket | `GET /balloon/statistics`: `target_mib`, `actual_mib`, and in bytes `total_memory`, `free_memory`, `available_memory`, `disk_caches`; counts `major_faults`, and `oom_kill` from Linux 6.12 guests | Balloon and statistics must be configured before boot. Value is the **balloon size**. Checked against Firecracker's docs |
| **QEMU/KVM via QMP** | `{"execute": "balloon", "arguments": {"value": <bytes>}}` where `value` is the **target logical size of the guest** (RAM minus balloon), so the limit itself, in bytes | `query-balloon` returns `actual`, the guest's current logical size in bytes. Guest statistics: `qom-set` the balloon device's `guest-stats-polling-interval` (seconds), then `qom-get` its `guest-stats`, which returns a `stats` map (`stat-free-memory`, `stat-total-memory`, `stat-major-faults` and more; -1 when the guest does not report one) and `last-update` | Opposite sign to Firecracker: QEMU takes the guest size, Firecracker the balloon size. The command only asks the guest; it may not have happened when it returns (`BALLOON_CHANGE` events report progress). The device path depends on how the VM was started: `/machine/peripheral/balloon0` for `-device virtio-balloon,id=balloon0` (QOM's usual path for a device with an id; not checked here), and something like `/machine/peripheral-anon/device[1]` (QEMU's own example) without an id. Checked against QEMU's `qapi/machine.json` and `docs/interop/virtio-balloon-stats.rst` |
| **libvirt** | `virsh setmem DOMAIN SIZE --live` (size in KiB unless a suffix is given; on a running guest it works through the balloon). API: `virDomainSetMemoryFlags` with `VIR_DOMAIN_AFFECT_LIVE` | `virsh dommemstat DOMAIN`: in KiB `actual` (current balloon value, which for QEMU is the guest's current size), `available` (memory the guest sees), `unused`, `usable` (how far the balloon can grow without the guest swapping; MemAvailable), `disk_caches`, `rss` (the QEMU process on the host); counts `major_fault`, `minor_fault`; `last_update` (seconds; the manual's list spells it `last-update`, but `virsh` prints `last_update`). Start polling with `virsh dommemstat DOMAIN --period 10 --live`. API: `virDomainMemoryStats`, `virDomainSetMemoryStatsPeriod` | The names do not match Firecracker's: libvirt `available` is the guest's total, `unused` its free memory, `usable` its available memory. The `virsh` manual's notes say "Most virsh commands act synchronously, except maybe shutdown, setvcpus and setmem". That the domain's maximum memory (`setmaxmem`) caps `setmem` is common practice but is not stated in the `virsh` manual or the `virDomainSetMemoryFlags` docs, so it is **not checked**. Checked against the `virsh` manual, `libvirt-domain.h`, `libvirt-domain.c` and `tools/virsh-domain-monitor.c` |
| **Cloud Hypervisor** | `ch-remote --api-socket=PATH resize --balloon SIZE`, or `PUT /api/v1/vm.resize {"desired_balloon": <bytes>}`: the **balloon size**, like Firecracker | `ch-remote --api-socket=PATH balloon-stats`, or `GET /api/v1/vm.balloon-stats`: `balloon_actual` (bytes), `last_update` (ms), and `stats` (`free_memory`, `total_memory`, `available_memory` and more, from Linux guests also OOM and reclaim counters) | Boot with `--balloon size=0,deflate_on_oom=on`. Statistics lag one request (each call returns the cached sample and asks for a new one). Also supports virtio-mem (`resize --memory`) as an alternative. The REST calls and statistics were checked against its OpenAPI spec (`PUT /api/v1/vm.resize` with `desired_balloon` in bytes; `GET /api/v1/vm.balloon-stats` returning `balloon_actual`, `last_update`, `stats`, with `oom_kills` among the counters) and `docs/balloon.md` (the `--balloon` options, `ch-remote balloon-stats`, the one-request lag). `docs/balloon.md` does not document runtime resizing; `resize --balloon` ("New balloon size in bytes (supports K/M/G suffix)") was checked in `ch-remote.rs` on `main` |
| **Hyper-V** | Dynamic Memory: `Set-VMMemory -DynamicMemoryEnabled $true -MinimumBytes -StartupBytes -MaximumBytes -Buffer -Priority`. Hyper-V's own memory manager then moves memory between VMs with hot-add and ballooning | `Get-VM` reports `MemoryAssigned`, `MemoryDemand` and `MemoryStatus` | On a running VM the maximum can be raised but, per Microsoft's Dynamic Memory overview and third-party guides, not lowered; the minimum can be lowered but not raised. So MemoryOS cannot push a running VM's ceiling down. The realistic fit is advisory: feed forecasts into `-Buffer` (5 to 2000 percent) and `-Priority` (0 to 100), or use runtime memory resize for VMs with static memory. The `Set-VMMemory` parameter names and ranges were checked against its PowerShell reference, which does **not** state the runtime change rules; those rules and the `Get-VM` property names are **not checked** |
| **VMware vSphere** | A per-VM memory **limit** (Resource Allocation, `config.memoryAllocation.limit` through the vSphere API). ESXi enforces it with the VMware Tools balloon driver (`vmmemctl`), then compression, then host swapping | vSphere performance counters such as `mem.active`, `mem.consumed`, `mem.vmmemctl` (ballooned), `mem.swapped` | A limit below what the guest needs leads to host swapping, which hurts latency more than a guest OOM. VMware's own guidance is cautious about limits. Statistics are host estimates, not the guest's MemAvailable. **Not checked** against vSphere documentation for this page |
| **Proxmox VE** (QEMU/KVM underneath) | VM settings `memory` (maximum) and `balloon` (minimum; `balloon: 0` disables the ballooning device). Proxmox's own auto-ballooning keeps the minimum available and adds memory up to the maximum while host RAM use is below a target percentage, which the admin guide says "defaults to 80% and can be configured" in the node options. A direct target can go through the QEMU monitor (`balloon <MiB>`, the guest's target size, via `qm monitor <vmid>`) or QMP | Proxmox's VM status API reports balloon information; underneath it is QEMU's `query-balloon` and guest statistics | Two controllers on one balloon fight: turn Proxmox auto-ballooning off for VMs MemoryOS manages, or have MemoryOS set only the minimum. The memory, balloon and 80% target were checked against the admin guide's VM chapter (`chapter-qm.html`); `qm monitor`, the HMP `balloon` command's unit, the status API fields and how to turn auto-ballooning off per VM are **not checked** |
| **Containers and Kubernetes** (cgroup v2) | `memory.high`: above it the kernel reclaims and throttles, but does not kill. (`memory.max` is the hard limit that OOM-kills.) The repository's real-kernel lab sets `memory.high` (`validation/cgroup_lab/cgroup_agent.py`) | `memory.current`, `memory.stat` (`anon`, `file`), `memory.pressure` (PSI for that cgroup), `memory.events` (`oom_kill`) | On Kubernetes the kubelet owns the cgroups. Options: a node agent that writes `memory.high` (as the lab does), or in-place pod resize of memory limits, whose rules for lowering a limit depend on the Kubernetes version (check yours). The cgroup lab is the one path here that **has** been measured |

The same `deflate_on_oom` question applies to every virtio-balloon platform: a Linux
guest removes balloon pages from MemTotal only when the device does not have
deflate-on-OOM, so an adapter must know which mode the device is in before it computes
demand. Runs A and B of the Firecracker lab (1 December 2026) confirmed it for Linux
6.18 guests with `deflate_on_oom`: in Run B, MemTotal did not change while balloons
held up to 767 MiB (it stayed at 983, 983, 732 and 983 MiB while the four balloons
reached 735, 739, 512 and 767 MiB; [firecracker/memoryos.csv](firecracker/memoryos.csv)). Guests without
deflate-on-OOM were not run.

## What changes for full VMs

1. **Lazy or preallocated backing decides whether reclaim saves anything.**
   Firecracker, and QEMU without preallocation, back a guest page with host memory
   only when the guest first touches it, and do not give it back by themselves. On
   such a host, memory a guest never touched already costs nothing, so a balloon over
   it saves nothing. In Run B on real Firecracker the balloons held 1,322 MiB on
   average while mean host memory was 2.9% higher than in the static Run A
   ([firecracker-results.md](firecracker-results.md)). On a lazily-backed host, only
   memory the guest touched and no longer needs is worth reclaiming, and free page
   reporting competes for that job. On a host that preallocates guest memory, every
   allocated MiB is held from boot, so the twin's accounting (allocation minus limit
   counted as reclaimed) is closer to right, as long as the balloon can actually free
   those pages (see point 5 on huge pages). An adapter should know which case it is
   in, and on a lazily-backed host it should never grow a balloon beyond memory the
   host has backed and the guest is not using. For Firecracker this is implemented:
   the agent reports each VM's Firecracker RSS, and the controller never lowers a
   limit, in one decision, by more than the memory the host has backed and the guest
   is not using. In Runs C and D it held balloons at 0 when nothing backed was
   unused. Combined under the rule written before Run D, the managed microVMs used
   24.9% less host memory than static ones with no OOM kill, but on that
   nested-virtualization host the balloons slowed the managed guests to about 30% of
   the static guests' work and squeezed two of them to 3 and 0 MiB available; at
   equal work the saving is an estimated 7 to 19%
   ([firecracker-results.md](firecracker-results.md#runs-c-and-d-combined)). On a
   lazily-backed host, memory a balloon returns costs the guest a page fault when it
   is needed again, so an adapter has to weigh that cost, not only the memory freed.
2. **Bigger memory, slower balloons.** Full VMs have 4 GiB to hundreds of GiB. The
   per-tick caps in MemoryOS are absolute numbers tuned for microVMs: the Console takes
   at most 512 MiB from a VM per 10-second interval (`HostConfig.inflate_rate_mib`, which
   `fleet/twin_service.py` applies to every agent report), the agent lets a balloon grow
   by at most 1024 MiB per step, and a policy's "Largest reclaim step" (128 MiB in a new
   policy) can be set from 64 to 8192 MiB but only lowers that: on the ingest path the
   smaller of the policy step and 512 MiB applies. At 512 MiB per interval, reclaiming
   64 GiB takes 128 intervals, about 21 minutes; at 128 MiB it takes 512 intervals,
   about 85 minutes. Guest balloon drivers also move memory in small
   batches (a Linux virtio-balloon request carries 256 pages, 1 MiB), so a large
   inflation or an emergency deflation takes real time. The caps should scale with the
   VM's size, and the controller should treat balloon lag (target ahead of actual) as a
   signal.
3. **Longer lives, more history, but the model looks back 6 minutes.** The forecaster
   uses the last 36 ticks (6 minutes, `engine/types.py` `HISTORY_TICKS`) and predicts
   2 ticks (20 seconds) ahead (`engine/forecasting.py` `HORIZON`). Full VMs run for
   months with daily and weekly cycles, so there is far more history to learn from, but
   today's features cannot see a 9 a.m. peak coming. Using that history needs new
   features (time of day, day of week, longer windows) and retraining.
4. **Sizes outside the training range.** Memory features are fractions of the VM's
   allocation, which is why one model serves all sizes. One feature, though, is the
   VM's size itself (`log2(allocation) / 14`), and the training fleets used 1 to 8 GiB
   (`engine/workloads.py` `ALLOCATION_SIZES_MIB`). A 256 GiB VM is outside that range.
   Retrain on fleets that include large VMs before relying on the forecasts. Adaptive
   calibration pulls the miss rate back toward the risk budget over time, but not
   instantly.
5. **Huge pages and transparent huge pages (THP).** If guest memory is backed by
   hugetlbfs on the host, a traditional balloon frees nothing; Firecracker's documentation
   warns it can even increase host memory use, and recommends free page reporting or
   hinting instead. With THP on the host, discarding 4 KiB pages inside a 2 MiB page
   splits it: the memory comes back, but the guest loses some TLB efficiency. virtio-mem
   (QEMU, Cloud Hypervisor) unplugs memory in large blocks and suits huge pages better.
6. **Windows guests.** They need a balloon driver: the virtio-win balloon driver and its
   statistics service on KVM, Hyper-V's integration services, or VMware Tools. Their
   statistics mean different things (Windows' standby list is not Linux's page cache),
   so the demand estimate needs a per-OS mapping, and the forecaster has only seen
   Linux-shaped demand from the twin.
7. **Guest page cache and application caches.** Linux page cache counts as available
   memory, so MemoryOS will reclaim it, and the guest pays later in disk reads. Database
   buffer pools and JVM heaps are the opposite: anonymous memory that looks like demand
   even when cold. The controller sees demand, not how valuable the memory is.
8. **How a squeeze shows up.** Many full-VM hosts have swap. Reclaiming too much then
   shows up as host swapping and latency rather than a guest OOM kill. Host PSI and
   per-VM major faults are the signals to watch; MemoryOS already reads both.
9. **Live migration and NUMA.** A limit must follow a VM when it migrates, and on large
   hosts capacity is per NUMA node, not one number.
10. **Guests you do not own.** Customers can remove or stop balloon drivers. An adapter
    must detect a guest whose statistics never update or whose balloon never moves, and
    leave it at full allocation.

## What does not change

- **The contract.** Per VM: allocation, demand estimate, current limit, squeeze signal;
  per host: pressure and capacity. Output: a target limit in MiB with a reason.
- **The guard rails.** A per-VM floor, a per-tick reclaim cap, back-off after a squeeze,
  the host capacity allocator, and the agent's local clamp that the Console cannot
  override. The squeeze check needs care per platform: on real Firecracker a guest's
  MemTotal is about 41 MiB below its allocation, so the Console's check (demand >
  limit + 1 MiB) never fired in Runs C and D and the back-off never triggered. The
  fix, not done yet, is to judge a squeeze from the guest's MemAvailable.
- **Normalisation by allocation.** Every memory feature is a fraction of the VM's
  allocation (with the size caveat in point 4 above).
- **Calibration.** Adaptive conformal calibration adjusts each VM's bound online from
  that VM's own forecast errors, measured as fractions of its allocation, so the
  long-run miss rate tracks the risk budget for any sequence of forecasts. That is
  a mathematical property (Gibbs and Candes, 2021), not a simulation result; see
  [README.md](README.md).
- **Policy CI and the risk dial.** They replay a host's recorded telemetry, so they work
  for any adapter that posts the same report.
- **Compute.** The forecaster predicts 80 VMs in 0.68 ms and 500 VMs in 4.1 ms per
  10-second control tick, measured in this repository on Apple silicon
  ([docs/cost-and-scaling.md](../cost-and-scaling.md)). A full-VM host usually runs fewer
  VMs than a microVM host, so the controller's arithmetic is not the bottleneck. Those
  figures cover the forecaster only, not the database writes an ingest request makes;
  at fleet scale the ingest path (PostgreSQL, one row per VM per tick) and the speed of
  the balloons matter more.

## A way to test on full VMs without new hardware

The Lima VM from the Firecracker lab has `/dev/kvm`, so it can also run QEMU and
libvirt guests. A libvirt adapter would be the natural second one, because libvirt
covers QEMU/KVM, Proxmox-style setups and many private clouds:

| Agent method | libvirt call | Conversion |
|---|---|---|
| `read_vm(vm)` | `virDomainMemoryStats` (what `virsh dommemstat` shows) | `total_memory = available x 1024`, `free_memory = unused x 1024`, `available_memory = usable x 1024`, `disk_caches x 1024`, `major_faults = major_fault`; balloon size `= allocated - actual / 1024` MiB |
| `set_balloon(vm, amount_mib)` | `virDomainSetMemoryFlags(dom, (allocated - amount) x 1024 KiB, VIR_DOMAIN_AFFECT_LIVE)` | libvirt takes the guest's size, not the balloon's |
| one-time setup | `virDomainSetMemoryStatsPeriod(dom, 1 or 10, VIR_DOMAIN_AFFECT_LIVE)` | statistics are off until a period is set |

That lab would need more downloads (QEMU and libvirt packages, and a guest image of
about 600 MB) and has not been written or run.

## Sources checked on 2026-11-30 and 2026-12-01

- Firecracker: `docs/ballooning.md`, `docs/getting-started.md`, `docs/kernel-policy.md`, `src/firecracker/swagger/firecracker.yaml` (github.com/firecracker-microvm/firecracker)
- QEMU: `qapi/machine.json` (`balloon`, `query-balloon`, `BALLOON_CHANGE`), `docs/interop/virtio-balloon-stats.rst`
- libvirt: the `virsh` manual (`setmem`, `dommemstat`, notes), libvirt.org/manpages/virsh.html; `include/libvirt/libvirt-domain.h` (memory stat meanings), `src/libvirt-domain.c` (`virDomainSetMemoryFlags`, `virDomainSetMemoryStatsPeriod`), `tools/virsh-domain-monitor.c` (printed names)
- Cloud Hypervisor: `docs/balloon.md`, `vmm/src/api/openapi/cloud-hypervisor.yaml`, `cloud-hypervisor/src/bin/ch-remote.rs`
- Linux: `drivers/virtio/virtio_balloon.c` (managed page count adjusted only without deflate-on-OOM, 256 PFNs per request, `VIRTIO_BALLOON_S_OOM_KILL`)
- Hyper-V: the `Set-VMMemory` PowerShell reference (parameter names and ranges); the runtime change rules come from Microsoft's Dynamic Memory documentation and third-party guides and were not checked
- Proxmox VE: the admin guide's VM chapter (memory, balloon, auto-ballooning target); `qm monitor` and the status API were not checked
- VMware vSphere and Kubernetes in-place resize: not checked for this page
- This repository: `engine/forecasting.py`, `engine/types.py`, `engine/workloads.py`, `fleet/twin_service.py`, `agent/memoryos_agent.py`, `validation/cgroup_lab/`, `docs/cost-and-scaling.md`
