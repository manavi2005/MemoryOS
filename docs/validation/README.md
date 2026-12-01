# Is it real? What is proven, simulated, measured, and untested

MemoryOS makes claims about memory, latency, and risk. This page sorts each claim by
how strong its evidence is, so nobody mistakes a simulation for a measurement.

## Levels of evidence

| Level | What it means here | Examples |
|---|---|---|
| **Proven** | Holds by mathematics or by construction, on any data | Adaptive conformal calibration keeps the long-run miss rate near the target for any sequence of forecasts (Gibbs and Candes, 2021). The database rejects out-of-range policies (26 of 26 constraint checks). The compiler never saves without human confirmation. |
| **Simulated** | Measured in the digital twin, whose workloads and latency model are assumptions | Memory reclaimed, density, p99 inflation, emergency deflates in `docs/evaluation/`. The twin's "reclaimed" is allocation minus limits, the memory the balloons hold. On real Firecracker part of that was never host memory to begin with, so it is an upper bound on host memory saved (see [below](#real-firecracker-microvms-first-result)). |
| **Measured on a real kernel** | Real Linux memory management, real programs, real counters | The cgroup lab below. |
| **Measured on a real hypervisor** | Real Firecracker microVMs, real balloons, the real agent and Console, host memory read from each Firecracker process | Runs A and B, one pair of 15-minute runs on 4 microVMs: the agent, Console and Policy CI worked end to end; where a balloon landed on touched memory the host got it back (3,056 MiB over 54 drops); balloons held 1.3 GiB on average, but mean host memory was 2.9% higher than static, a failure under the rule written before the runs; 0 OOM kills; guests squeezed to 15 to 51 MiB available. [Details below](#real-firecracker-microvms-first-result). Runs C and D, 4 static and 4 managed microVMs side by side for 60 minutes live, then the same with the groups swapped between the microVM slots: each invalid on its own (Phase 1 ratios 0.668 and 1.284, so the slots set guest speed); combined under the rule written before Run D, 24.9% less host memory for the MemoryOS groups with 0 OOM kills and 0 killed steps, a success under that rule, but the managed guests finished about 29% of the static guests' workload steps, two of them fell to 3 and 0 MiB available, and at equal work the saving is an estimated 7 to 19%. [Details below](#real-firecracker-microvms-runs-c-and-d). Run E, 8 microVMs in interleaved pairs with a guest free-memory floor and a squeeze guard read from each guest's MemAvailable, 30 minutes live: INVALID under the rule written before it (Phase 1 ratio 0.79, outside 0.90 to 1.10, so the groups were not matched before go-live). Not a result: its Phase 2 showed 31.2% less host memory, with the managed guests at 0.34 times the static guests' schedule progress (0.47 before any balloon moved). The safety changes worked: lowest managed MemAvailable 122 MiB, no extra major page faults, 0 OOM kills and 0 killed steps. [Details below](#real-firecracker-microvms-run-e). |
| **Not tested yet** | Needs hardware, time or setup this project has not run | A host without nested virtualization (bare-metal KVM), where faulting memory back in should be far cheaper, so the throughput cost seen in Runs C and D may be smaller; why identical microVMs run at different speeds on this host (launch order is a suspect, not a proven cause), which left the groups in Runs C, D and E unmatched before go-live; whether MemoryOS saves host memory at equal work (Run E could not say). Also multi-host fleets, real tenant traffic, a comparison with free page reporting; an overcommitted real host (more allocated than RAM, lab step F4), which is what the overcommit-sizing claim rests on; the memory coming back after the agent's exit deflate (the deflate itself ran on real Firecracker in Runs C, D and E). |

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
memory lazily ([below](#real-firecracker-microvms-first-result)); that the changed
controller did return touched memory a static host keeps paying for (24.9% less host
memory in Runs C and D combined, a success under the rule written before Run D); and
that on a nested-virtualization host much of that came from slowing the guests it
squeezed, two of them to 3 and 0 MiB available, which the twin does not model
([below](#real-firecracker-microvms-runs-c-and-d)). In Run E a guest free-memory floor
and a squeeze guard kept every managed guest at 122 MiB available or more, but that
run could not judge memory saved, because its groups were not matched before go-live
([below](#real-firecracker-microvms-run-e)).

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
reason the test had to be repeated with a better design. That repeat is Runs C and D
([below](#real-firecracker-microvms-runs-c-and-d)).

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
  Runs C and D tested them ([below](#real-firecracker-microvms-runs-c-and-d)).
- After Runs C and D: a squeeze guard judged from the guest's MemAvailable reported by
  the agent, a guest free-memory floor (memory back at once below 128 MiB available,
  reclaim only while 192 MiB stays free) and a 128 MiB step. Run E tested them
  ([below](#real-firecracker-microvms-run-e)).

Full write-up, with the protocol written before the runs and every number:
[firecracker-results.md](firecracker-results.md). Raw data:
[firecracker/](firecracker/). Setup, and how to rerun:
[firecracker-lab.md](firecracker-lab.md).

## Real Firecracker microVMs: Runs C and D

**Design.** On 1 December 2026, 8 Firecracker microVMs booted together in the same
Linux VM (8 vCPUs, 14 GiB), with the changed controller: 4 static and 4 managed by
MemoryOS, identical in pairs, each group with its own agent and a fresh Console host.
Phase 1 kept both groups static as a matched check; then "Balanced default" (2% risk
budget, 10% headroom) passed Policy CI on the managed host's own Phase 1 telemetry
and the managed agent went live for 60 minutes. In Run C the MemoryOS group was on
slots vm-0005 to vm-0008; Run D repeated it with the roles swapped (MemoryOS on
vm-0001 to vm-0004). Each run's own rule was written before that run; the rule for
combining the two was written at about 09:10 UTC, during Run C's live phase (when Run
C's Phase 1 mismatch was already visible), before Run D booted and before Run C's data
was analysed.

**Each run on its own: INVALID.** In Phase 1, with every balloon at 0, the MemoryOS
group's mean host memory was 0.668 times the static group's in Run C and 1.284 times
in Run D, far outside the 5% the rule allows. The mismatch flipped when the roles
flipped: the microVM slots, not the groups, set guest speed on this machine.

**Combined, as the rule written before Run D says: SUCCESS.** Over Phase 2 the
MemoryOS groups' mean host memory (summed Firecracker RSS) was 0.7501 of the static
groups' in Run C and 0.7517 in Run D: R = sqrt(0.7501 x 0.7517) = 0.751, 24.9% less
host memory, with no guest OOM kill or killed workload step in either run. All three
validity checks passed. Independent checks recomputed these numbers exactly,
confirmed zero kills four ways, and found that deflate-on-OOM never fired.

**What the checks found, which must be read with the 24.9%.**

1. **Less work, not the same work.** The managed guests finished about 29% of the
   static guests' workload steps (100 against 351 in Run D, 102 against 350 in Run
   C) and filled 12 to 18% as much memory. They were stalled for minutes at a time
   (139 VM-minutes of silence in their memory logs against 1.5 for the static
   guests), each long stall starting within about two minutes of that VM's balloon
   moving. In Run D the managed guests started ahead on the faster slots and still
   ended far behind, so the slowdown follows the balloon. The likely mechanism:
   memory the balloon returned must be faulted in again, which costs about 0.2 to
   0.8 MiB per second in these nested guests.
2. **At equal work the saving is an estimated 7 to 19%.** Two post hoc adjustments
   give about 19%, an upper bound because it is measured on slowed guests; a per-pair
   extrapolation to equal work gives 7 to 12%. Neither was part of the rule.
3. **The crossover leaks.** The same formula applied to Phase 1, with no balloon at
   all, gives a 7.4% apparent saving, because the slot effect differed between the
   two boots.
4. **Safety near misses.** Two managed guests reached 3 and 0 MiB available. The
   managed guests spent 95 VM-minutes below 128 MiB and 24 below 50 MiB; their static
   twins never went below 149 MiB. The controller gave memory back only seconds
   before the bottom. The Linux VM never had less than 7,810 MiB (about 7.6 GiB) free, so the host did
   not need the squeeze.
5. **A controller bug.** The Console's squeeze guard (demand > limit + 1 MiB) cannot
   fire on a real Firecracker host, because a guest's MemTotal is about 41 MiB below
   its allocation, so the back-off after a squeeze never triggered. Fix, not done
   yet: judge a squeeze from the guest's MemAvailable reported by the agent, and do
   not squeeze guests when the host has memory to spare.

**What still holds.** The controller held balloons at 0 when nothing backed was
unused, so it did not squeeze for nothing (Run B inflated to 2.7 GiB in its first 30
seconds). It returned touched memory when demand fell, which static never does:
static host memory stays at its high-water mark. It reversed direction 3 to 6 times
less often per active minute than in Run B. The agent's exit deflate ran on real
Firecracker.

**In one line.** On real Firecracker, MemoryOS cut host memory by about 25% under
the rule written before Run D, but on this nested-virtualization host much of that
came from slowing the managed guests to about 30% of the static guests' work and
squeezing two of them to the edge; at equal work the saving is an estimated 7 to 19%,
and the controller needs a working squeeze guard before production.

Write-up: [Run D results](firecracker-results.md#run-d-results) and
[Runs C and D combined](firecracker-results.md#runs-c-and-d-combined). Data:
[firecracker/run-c/](firecracker/run-c/), [firecracker/run-d/](firecracker/run-d/),
[firecracker/crossover/](firecracker/crossover/).

## Real Firecracker microVMs: Run E

**Design.** On 1 December 2026, 8 Firecracker microVMs ran in interleaved pairs:
vm-0001 and vm-0002 ran identical workloads, as did vm-0003 and vm-0004, and so on.
Static allocation ran on vm-0001, 0003, 0005 and 0007, and MemoryOS on vm-0002, 0004,
0006 and 0008. The controller had three changes since Runs C and D: a guest
free-memory floor (memory back at once below 128 MiB available, reclaim only while
192 MiB stays free), a squeeze guard judged from the guest's MemAvailable reported by
the agent, and a 128 MiB step. The rule, written before Run E, counts work (schedule
progress) as well as memory and safety. Before go-live, because of a hard deadline,
it was amended: Phase 2 cut to 30 minutes, Run F (the same run with the roles
swapped) cancelled, and Run E judged alone by the same rule, with the Phase 2 length
check set to 25 minutes. First sample 13:35:18 UTC, go-live 13:55:18 UTC.

**Verdict: INVALID.** In Phase 1, with every balloon at 0, the MemoryOS group's mean
host memory (summed Firecracker RSS) was 0.7925 times the static group's (1,025
against 1,294 MiB), outside the 0.90 to 1.10 the rule requires. Interleaving did not
match the groups. Run E's own Run C style check is INVALID for the same reason.

**Reported anyway, not a result.** In Phase 2 the MemoryOS group's mean summed RSS was
1,760 MiB against 2,560 MiB static, 31.2% lower; divided by the Phase 1 ratio (post
hoc, not the rule) that leaves about 13%. But the managed guests made 0.34 times the
static guests' schedule progress in Phase 2, and were already at 0.47 in Phase 1,
before any balloon moved: 35 steps finished against 81 in Phase 2 (10 against 30 in
Phase 1), 2,861 against 10,564 MiB filled, and 1,800 against 0 seconds stalled (929
against 308 in Phase 1). Even if the run were valid, a work ratio of 0.34 is below
the 0.75 the rule needs for even a partial result.

**Safety: the clear improvement.** The four managed guests' lowest MemAvailable in
Phase 2 was 122, 179, 139 and 498 MiB (Runs C and D: 3 and 0 MiB). No guest in
either group had an OOM kill or a killed step, and no guest had extra major page
faults in Phase 2 (Runs C and D: 13 to 120 extra on the managed guests). Balloons held 627 MiB in total on average (about 157 MiB per managed VM). The agent's exit deflate ran again (all 4 targets set to
0). Six agent reports (three per agent) hit a transient SQLite "database is locked"
error and each succeeded on the next tick.

**In one line.** The guest floor and squeeze guard did what they were built to do on
real Firecracker (no guest below 122 MiB available, no extra page faults), but Run E
cannot say whether MemoryOS saves memory at equal work: the groups were not matched
before go-live, and the managed guests were already slower before any balloon moved.
Next: find out why identical microVMs run at different speeds on this host (launch order is a suspect: later-launched guests boot more slowly, so each even
microVM started its workload 10 to 31 s after its twin and then stayed slower, which
a short offset alone does not explain), or rerun on a host without nested virtualization.

Write-up: [Run E results](firecracker-results.md#run-e-results). Verdict:
[firecracker/run-e-verdict/summary.md](firecracker/run-e-verdict/summary.md). Data:
[firecracker/run-e/](firecracker/run-e/).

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
