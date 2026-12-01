# Is it real? What is proven, simulated, measured, and untested

MemoryOS makes claims about memory, latency, and risk. This page sorts each claim by
how strong its evidence is, so nobody mistakes a simulation for a measurement.

## Levels of evidence

| Level | What it means here | Examples |
|---|---|---|
| **Proven** | Holds by mathematics or by construction, on any data | Adaptive conformal calibration keeps the long-run miss rate near the target for any sequence of forecasts (Gibbs and Candes, 2021). The database rejects out-of-range policies (26 of 26 constraint checks). The compiler never saves without human confirmation. |
| **Simulated** | Measured in the digital twin, whose workloads and latency model are assumptions | Memory reclaimed, density, p99 inflation, emergency deflates in `docs/evaluation/`. The twin's "reclaimed" is allocation minus limits, the memory the balloons hold. On real Firecracker part of that was never host memory to begin with, so it is an upper bound on host memory saved (see [below](#real-firecracker-microvms-first-result)). |
| **Measured on a real kernel** | Real Linux memory management, real programs, real counters | The cgroup lab below. |
| **Measured on a real hypervisor** | Real Firecracker microVMs, real balloons, the real agent and Console, host memory read from each Firecracker process | Runs A and B, one pair of 15-minute runs on 4 microVMs: the agent, Console and Policy CI worked end to end; where a balloon landed on touched memory the host got it back (3,056 MiB over 54 drops); balloons held 1.3 GiB on average, but mean host memory was 2.9% higher than static; 0 OOM kills; guests squeezed to 15 to 51 MiB available. [Details below](#real-firecracker-microvms-first-result). Run C, 8 microVMs side by side (4 static, 4 managed) for 60 minutes live, started on 1 December 2026; result pending ([protocol](firecracker-results.md#run-c-the-fair-rerun)). |
| **Not tested yet** | Needs hardware, time or setup this project has not run | Steady-state runs (an hour or more), a repeat of the comparison with static and managed microVMs side by side, and the controller changes on real Firecracker (never lower a limit, in one decision, by more than the memory the host has backed and the guest is not using, from each VM's Firecracker RSS, with hysteresis that is slow to take memory and quick to give it back, and a history reset when a guest reboots; implemented): Run C, in progress, is the first test of all three, result pending. Also multi-host fleets, real tenant traffic, a comparison with free page reporting; an overcommitted real host (more allocated than RAM, lab step F4), which is what the overcommit-sizing claim rests on; the agent's deflate-on-exit against real Firecracker. |

## Why the simulation alone is not enough

The twin's workload generators and its latency model were written by the same
project that wrote MemoryOS. A strategy can look good in a simulator because the
simulator shares its assumptions. Three independent checks address that:

1. **Real traces the model never saw.** Working-set traces recorded from real
   programs on a real kernel are replayed through the forecaster and calibration.
   If the realised miss rate still tracks the risk budget, the guarantee does not
   depend on the twin's generators.
2. **A real closed loop.** MemoryOS sets real kernel memory limits on real
   programs every tick, and the kernel and the programs report what that cost.
3. **A real hypervisor.** The real agent drives real Firecracker balloons on the
   Console's instructions, and the measure is the host memory each Firecracker
   process really uses.

The first two back the forecaster's calibration on real data. The third found that
the twin's memory accounting does not carry over to a hypervisor that backs guest
memory lazily ([below](#real-firecracker-microvms-first-result)).

## Real-kernel lab results

Eight real programs (pandas ETL, numpy model serving, a request handler, a build,
bursty sandbox tool runs, a leak, a file-cache reader) ran in containers on a real
Linux kernel. MemoryOS, with a forecaster trained only on simulated data, set each
container's real soft memory limit (`memory.high`) every 2 seconds. The same
schedule ran under static allocation and a reactive balloon. Then an independent
review audited the measurement code and reran the lab: a static-versus-static noise
check, two more workload seeds, and a fairness run. Its verdict is in
[cgroup-lab/verdict.md](cgroup-lab/verdict.md). This summary uses its wording.

**What held up**

- **Less harm than a reactive balloon, at every seed.** MemoryOS caused 3.5x to 13x
  less kernel memory-stall time and 3x to 10x fewer squeezed container-ticks, while
  lowering memory limits by 86% to 95% as much. The direction repeats; the size
  varies a lot between seeds.
- **The reactive balloon hurts real programs beyond noise.** ETL jobs p95 8x to 14x
  slower, sandbox tool runs 1.1x to 1.4x, build compiles p99 13x to 20x.
- **The risk budget is roughly met on real programs.** Closed-loop forecast misses
  were 1.85%, 3.27%, and 2.24% at three seeds against a 2% budget (pooled 2.28%).
  Replaying five real traces open loop, calibrated bounds stayed within the 2%, 5%,
  and 10% budgets on every trace. The raw forecast, before calibration, missed 12.5%
  to 19.9% at a nominal 10%, which is why the calibration layer exists.

**What did not hold up, or was a measurement error**

- **MemoryOS is not harmless.** At two of three seeds it slowed ETL jobs about 5x at
  p95, and individual forecast misses showed up as single slow operations (one build
  step 25x, one model load 4.5x, two sandbox runs 1.4x and 1.8x).
- **It hurts page-cache-heavy programs.** The file reader's p95 rose 4x to 5x at every
  seed. On this kernel the reader's re-read cache is counted as inactive, so the
  working-set estimate misses it and the limit evicts it. Kernel stall time barely
  registers this harm. A page-cache refault signal has been added to the lab to
  catch it; it has not been rerun yet.
- **Most of the "lowered limit" was headroom nobody used.** Memory actually in use fell
  only about 0.3 GiB under either controller, nearly all of it the reader's cache.
  This lab was not expected to show VM-style savings, because containers do not
  reserve memory up front. Firecracker guests turned out to behave the same way:
  Firecracker backs only guest memory that has been touched, so a balloon over
  untouched memory saved the host nothing there either
  ([below](#real-firecracker-microvms-first-result)).
- **OOM safety was not shown.** Every run, static included, ended early when the
  sandbox container was OOM-killed by an oversized FFT in the lab's own workload, and
  the lab's OOM counter could not see a container that had exited. Both bugs are fixed
  in `validation/cgroup_lab/`; the corrected lab has not been rerun at full length.
- **The baseline was weak.** The reactive balloon has no memory of bursts. The stronger
  pressure-feedback baseline is now in the lab but was not part of these runs.

**The real agent, end to end.** The standalone host agent
(`agent/memoryos_agent.py`, simulate mode for its VMs) posted telemetry to the console
over HTTP with a real key for about 200 intervals. With no certified policy the console
held every VM at its allocation. Policy CI then refused two policies on this host's
recorded data (one over the latency budget, one over its miss-rate limit) and passed a
third. Once that policy was active, the agent received and applied reclaim targets of
2.5 to 3.8 GiB, handed memory back when host pressure spiked, and every decision was
logged with its reason. In Runs A and B on 1 December 2026 the same agent ran against
real Firecracker microVMs, reading real balloon statistics and resizing real balloons
on the Console's instructions ([below](#real-firecracker-microvms-first-result)).

Full tables and charts: [cgroup-lab/README.md](cgroup-lab/README.md). Code:
`validation/cgroup_lab/` (rerun with `python validation/cgroup_lab/run_lab.py`
then `python validation/cgroup_lab/analyze.py`; needs Docker).

## Real Firecracker microVMs: first result

On 1 December 2026, four Firecracker 1.18 microVMs (3,840 MiB allocated in total) ran
in a Lima Linux VM, with nested virtualization, on an Apple M4 Pro Mac. Run A was
static: the agent ran in dry run, so the balloons never moved. Run B was MemoryOS: the
agent live, with a policy (2% risk budget, 10% headroom) that Policy CI had certified
on the host's recorded telemetry. Each run lasted 15 minutes. It is one pair, run in
one order.

**What worked.** The real agent read real balloon statistics, reported to the
Console, and resized real balloons on the Console's instructions throughout Run B.
Policy CI certified the policy on telemetry recorded from real microVMs. No guest was
OOM-killed and no workload step was killed, in either run.

**The verdict: failure under the rule written before the runs.** The rule asked for
mean summed Firecracker RSS (the host memory backing the microVMs) at least 15% lower
in Run B than in Run A, with zero kills. Run A averaged 1,669 MiB and Run B 1,717 MiB:
2.9% higher. The balloons held 1,322 MiB on average, yet on average the host saved
nothing. Peak RSS was 7.1% lower in Run B (2,283 against 2,457 MiB) and the last
sample 16% lower (10.5% one sample earlier), but the rule named neither.

**Why.**

- **Firecracker backs only guest pages that have been touched, and never returns
  them by itself.** Static RSS averaged 43.5% of the allocation. Each microVM's RSS
  equalled the highest guest in-use memory seen so far, plus a fixed 27 to 34 MiB of
  overhead. The rest of each allocation cost the host nothing.
- **Much of what the balloons held was never host memory.** Within 30 seconds of boot
  the balloons held 2,728 MiB while summed RSS was 310 to 400 MiB, so almost all of
  that inflation covered memory the host had never backed. Throughout Run B the
  guests had at least 400 MiB (801 MiB on average) of never-backed memory inside
  their limits. "Held by balloons" is not host memory saved.
- **Where a balloon landed on touched memory, the host really got it back.** All 54
  drops in RSS larger than 5 MiB coincided with a balloon inflation, and together they
  returned 3,056 MiB. Net, RSS fell by 23% of all balloon growth.
- **The controller gave most of it straight back.** It forecasts 20 seconds ahead,
  sets each limit to the forecast bound times 1.10, and has no dwell time or
  hysteresis. That gave 24 to 43 reversals of direction per VM in 15 minutes. Run B's
  RSS rose by 4,923 MiB in total against 2,207 MiB in Run A: about 2.7 GiB handed
  back and then faulted in again.
- **Safety held, with little margin.** Run B's guests were squeezed to between 15 and
  51 MiB of available memory (balloon statistics).

**Limits of this pair.** Against this Run A, even a perfect controller could only have
been about 4% lower, because Run A sat only 5% above its in-use floor, so the 15% bar
was out of reach. That is a flaw in the protocol; it is reported and does not change
the verdict. The two runs were also not like for like: the same step sequence ran with
different timing (Run B finished 30 workload steps in the window, Run A 15), the run
order was fixed (B second), controller history leaked across runs (same VM names on
the same Console host), and static RSS was still rising at 15 minutes. A model-based
estimate puts static RSS under Run B's timing at about 2,205 MiB; Run B's mean was
about 22% below that estimate. That is an estimate, not a measurement, and it is the
reason the test must be repeated with a better design. That repeat is Run C, 4 static
and 4 managed microVMs side by side, in progress; its result is pending.

**What it changes for the product.**

- On hypervisors that back guest memory lazily (Firecracker, QEMU without
  preallocation), untouched memory already costs nothing, so ballooning it saves
  nothing.
- MemoryOS's defensible value is (1) deciding how far a host can be overcommitted, by
  forecasting each VM's touched-memory high point at a stated risk, checked by Policy
  CI before a policy goes live (today's forecaster predicts the peak 20 seconds ahead,
  not the touched-memory high point); and (2) returning memory that a long-lived guest
  touched and no longer uses, which a static host keeps paying for. (2) still has to
  be compared with, and probably combined with, free page reporting, which the lab
  never enabled.
- The twin's density claim needs a fairer baseline. "57 VMs under the SLO against 23
  static" on a 64 GiB `ai_sandboxes` host counts static as needing every allocation to
  fit in RAM (no overcommit). In the twin's own model, with the same fleet and seed,
  static on a lazily-backed hypervisor fits 25 VMs when charged each VM's high-water
  mark of resident memory, or 29 when charged only its working-set high-water mark. So
  the twin's fair gain is about 2.0x to 2.3x, not 2.5x. On `web_mix`: 22 without
  overcommit, 28 to 40 lazily backed, MemoryOS 49. MemoryOS's 57 also assumes a balloon
  limit becomes host memory, which the real test did not show. The twin can now model
  lazy backing (`HostConfig.lazy_backing`, which reports mean and peak backed memory;
  see [engine/README.md](../../engine/README.md)), but the lazy-static baseline in the
  published evaluation is still to do.
- Controller changes, implemented: never lower a limit, in one decision, by more than
  the memory the host has backed and the guest is not using (from each VM's
  Firecracker RSS, which the agent now reports), with hysteresis that is slow to take
  memory and quick to give it back; and reset a VM's history when its guest reboots.
  They are first tested in Run C, 8 microVMs side by side; result pending
  ([Run C](firecracker-results.md#run-c-the-fair-rerun)).

Full write-up, with the protocol written before the runs and every number:
[firecracker-results.md](firecracker-results.md). Raw data:
[firecracker/](firecracker/). Setup, and how to rerun:
[firecracker-lab.md](firecracker-lab.md).

## Does it apply to full VMs?

The controller carries over, with an adapter per hypervisor. The engine outputs one
target limit per VM; how that limit is applied differs (virtio-balloon through QEMU
or libvirt, Cloud Hypervisor's balloon, Hyper-V dynamic memory, cgroups for
containers). The forecaster normalises by allocation and calibration adapts online,
so one model serves VMs of different sizes, with a caveat for sizes beyond its
training range.

Whether applying a limit saves host memory is a separate question, and it depends on
how the hypervisor backs guest memory. On a lazily-backed host (Firecracker, QEMU
without preallocation) only memory a guest touched and no longer needs is worth
reclaiming. On a host that preallocates guest memory, the twin's accounting is closer
to right. Details and caveats: [full-vms.md](full-vms.md).
