# Real Firecracker microVMs: results

## Protocol, written before any run

Machine: Apple M4 Pro, macOS 27.0.1. A Lima Linux VM (Ubuntu 24.04, 4 vCPUs, 8 GiB,
nested virtualization) runs Firecracker. Setup and scripts:
[firecracker-lab.md](firecracker-lab.md), `validation/firecracker_lab/`.

- **MicroVMs:** 4, from `launch_microvms.sh up 4`: web 1024 MiB, batch 1024 MiB,
  agent_sandbox 768 MiB, ci_build 1024 MiB (3,840 MiB allocated). Each has a balloon with
  `deflate_on_oom: true` and 1-second statistics, and runs `guest_workload.sh` with a fixed
  seed, so every run faces the same schedule.
- **Console:** the MemoryOS Console on the Mac, host `fc-lab` (8,192 MiB, 2,048 reserved).
  The agent runs inside the Linux VM, every 10 seconds, and reaches the Console through an
  SSH reverse tunnel.
- **Run A, static:** fresh microVMs, agent with `--dry-run` (it reports, never moves a
  balloon), 15 minutes, `launch_microvms.sh watch 5` recording every 5 seconds.
- **Policy CI:** certify the default policy (2% risk budget, 10% headroom) on host
  `fc-lab` using Run A's recorded telemetry. If it fails, record why, then certify the same
  policy with 25% headroom; if that fails too, stop and report.
- **Run B, MemoryOS:** fresh microVMs with the same seeds, the certified policy active,
  agent live, 15 minutes, same recording.
- **Success rule (from the lab guide, fixed now):** mean summed Firecracker RSS in Run B
  at least 15% lower than in Run A, with zero guest OOM kills and zero killed workload
  steps. **Partial:** RSS lower, but some kills. **Failure:** no meaningful reduction, or
  the Linux VM itself runs short of memory. Every run is reported, including bad ones.
- **Limits stated in advance:** one machine, one pair of runs (a repeat in the opposite
  order if time allows), 15-minute runs, invented workload schedules (the memory they use
  is real), and nested virtualization, which may change timings.

## Results

Both runs were recorded on 1 December 2026. Run A (static) started at 06:38 UTC and
Run B (MemoryOS) at 06:56 UTC, in the same Linux VM, one after the other. Raw data:
[firecracker/](firecracker/) (both CSVs, both agent logs, every guest's serial log).
The chart and the headline RSS, balloon and in-use figures:
`python validation/firecracker_lab/plot_results.py` (the other figures were computed
from the same files).

### Verdict: failure under the rule written before the runs

| Measure | Run A, static | Run B, MemoryOS | Change |
|---|---:|---:|---:|
| Host memory backing the 4 microVMs, mean (summed Firecracker RSS) | 1,669 MiB | 1,717 MiB | **+2.9%** |
| Same, peak | 2,457 MiB | 2,283 MiB | -7.1% |
| Same, at the last sample (about 15.4 minutes) | 2,457 MiB | 2,063 MiB | -16% |
| Memory held by the balloons, mean | 0 | 1,322 MiB | |
| Lowest guest MemAvailable (web, batch, agent_sandbox, ci_build) | 300, 306, 310, 438 MiB | 32, 48, 15, 51 MiB | |
| Guest OOM kills (serial logs and balloon statistics) | 0 | 0 | |
| Workload steps killed | 0 | 0 | |
| Lowest MemAvailable of the Linux VM | 5,067 MiB | 5,205 MiB | |
| Samples, about every 5 s | 179 over 925 s | 183 over 929 s | |

The rule needed mean host memory at least 15% lower in Run B with no kills. It was
2.9% **higher**. Under the rule, this is a failure. The safety half held: no guest
was OOM-killed and no workload step was lost. On host memory, the thing MemoryOS
exists to save, it saved nothing on average.

Policy CI, as the protocol required: the default policy (2% risk budget, 10% headroom)
passed certification on its first attempt on Run A's recorded telemetry for host
`fc-lab`, with every gate passing (no OOM kills, no emergency deflates, no host
overflow, latency budget, squeeze rate, forecast calibration, reclaim against the
baseline). It was certified at 06:56 UTC, just before Run B.

Notes on the table:

- The verdict does not depend on how the mean is taken. Weighted by time instead of
  by sample, the means are 1,679 and 1,721 MiB (+2.5%).
- The peak and last-sample figures are both measured against one sample: static RSS
  never fell once, so its peak *is* its last sample. Run B's last sample also catches
  one late balloon inflation; one sample earlier the gap was -10.5%, not -16%. Neither
  figure was named in the rule, and neither changes the verdict.
- Lowest guest MemAvailable comes from Firecracker's balloon statistics, every 5 s.
  The guests' own log, every 10 s, gives 74, 60, 62 and 52 MiB for Run B.
- An independent recomputation from the raw files matched every number above.

![Host memory, guest memory in use, and balloon size over both runs](firecracker/rss-over-time.png)

### What the data show

**1. Firecracker only backs memory a guest has touched, and never gives it back on
its own.** In Run A, every microVM's RSS was the highest guest in-use memory seen so
far, plus a fixed 27 to 34 MiB of overhead per VM. That simple model reproduces Run
A's mean to within 1 MiB. Static RSS averaged 43.5% of the 3,840 MiB allocated. The
rest of each allocation cost the host nothing, so there was nothing there to reclaim.

**2. Much of what the balloons held bought the host nothing.** The agent started
inflating on its first tick, about 10 s after boot; within 30 s the balloons held
2,728 MiB in total, while summed RSS was only 310 to 400 MiB, so almost all of that
inflation covered memory the host had never backed. Across Run B, the guests always
had at least 400 MiB (801 MiB on average) of never-backed memory inside their limits,
so the balloons could have been that much smaller with no change in host memory.
"Held by balloons: 1,322 MiB" is not host memory saved.

**3. When the balloon landed on touched memory, the host really got it back.** All 54
drops in RSS larger than 5 MiB in Run B happened in the same 5-second interval as a
balloon inflation; Run A, with no balloon movement, had none. Those drops returned 3,056
MiB in total. For example, vm-0004's balloon went from 26 to 538 MiB at t=503 s and
its RSS fell from 676 to 262 MiB. Over all intervals where a balloon grew, RSS fell
by a net 23% of the growth.

**4. The controller gave most of it straight back.** It forecasts only 20 seconds
ahead, sets each limit to the forecast bound plus 10%, and has no dwell time or
hysteresis. When a workload step ended, the bound collapsed and the balloon inflated;
when the next step began, the bound jumped and the balloon deflated. The agent log
shows 24 to 43 reversals of direction per VM in 15 minutes. vm-0004 alone was
inflated by 4,901 MiB and deflated by 4,660 MiB, on a 1,024 MiB VM. Run B's RSS rose
by 4,923 MiB in total over the run against 2,207 MiB in Run A: about 2.7 GiB of
memory was handed back and then faulted in again. There was no host pressure (PSI 0.00 on every tick) and no
clamping, so the swings came from the forecast itself.

**5. Against this Run A, the 15% bar was out of reach for any balloon policy.** Host
memory cannot fall below what the guests are using plus the fixed overhead. Run A sat
only 5% above that floor (1,678 against 1,591 MiB, over samples with guest
statistics). A perfect controller in Run B, holding RSS at its own floor of 1,608
MiB, would have been about 4% below Run A. The rule was written without accounting
for lazy backing. That is a flaw in the protocol, reported here; it does not change
the verdict.

### Why this pair of runs is not a like-for-like test

The verdict above stands. These are reasons the result cannot say how much MemoryOS
saves either way, and why the next run must be designed differently.

- **Same steps, different timing.** The protocol says every run "faces the same
  schedule". The order and size of steps matched; their timing did not. Each step
  first fills its buffer and then holds it, and filling ran at only about 1 to 4 MiB
  per second inside these nested guests: 0.82 s per MiB in Run A, 0.28 in Run B. Run
  B finished 30 workload steps inside the window, Run A 15. The steps that allocate
  memory added up to 5,319 MiB in Run B and 1,427 MiB in Run A. vm-0002's first batch
  job (nominal 118 s) took 819 s in Run A and 273 s in Run B. The cause is unknown.
  The obvious guess, that Run A had already warmed up the Linux VM's memory for Run B,
  does not fit the data: Run A was slow even when touching pages the host already
  backed, and Run B's late phases of new memory were as slow as Run A's.
- **What that does to the comparison.** Because Run B got further through its
  schedule, its guests reached peaks Run A never reached in the window (vm-0004 754
  against 545 MiB, vm-0002 781 against 677 MiB). Applying Run A's static model (point
  1) to Run B's guest in-use gives an *estimated* 2,205 MiB of static RSS under Run
  B's timing. Run B's mean over the same samples, 1,726 MiB (1,717 over all samples), is about 22%
  below that estimate. This is a model, not
  a measurement, and it is not used to change the verdict; it is the reason the run
  has to be repeated.
- **Run order.** Run B always ran second, in the same Linux VM. The repeat in the
  opposite order, planned "if time allows", was not run.
- **Controller history leaked across runs.** Both runs reused the VM names vm-0001 to
  vm-0004 on the same Console host, and the Console keeps history by name. For about
  the first 35 ticks (6 minutes) of Run B, the forecaster treated Run A's last
  readings as the history of freshly booted guests. Nothing told the Console the
  guests had rebooted. Which way this pushed the result cannot be told from the logs.
- **The window favours static.** A static VM's RSS only rises, and 15 minutes from
  cold boot is mostly the initial climb. By window, Run B against Run A: 0 to 300 s
  +28%, 300 to 600 s +2%, 600 to 925 s -7%. Whether a longer run favours MemoryOS for
  long-lived VMs is a hypothesis, not a finding.

### Safety: no kills, but the guests were squeezed hard

No guest was OOM-killed and no workload step was killed, in either run. But in Run B
the guests' available memory fell to 15 to 51 MiB, and vm-0003 had 159 more major
page faults than in Run A and vm-0001 43 more (re-reading files evicted under pressure; Run A's guests
all ended at 494 or 495). After the run, with the agent stopped and the balloons
frozen at their last size, two guests fell to 10 and 12 MiB available; the balloons
were then deflated by hand. A controller that leaves balloons inflated when it stops
is a hazard. Since then the agent deflates every balloon it moved when it is stopped
(SIGINT, SIGTERM or SIGHUP), unless it is started with `--keep-balloons-on-exit`.

### What this changes

- **Where MemoryOS's value is.** On a hypervisor that backs guest memory lazily
  (Firecracker, or QEMU without preallocation), untouched memory is already free, and
  ballooning it saves nothing. The defensible value is elsewhere: (1) deciding how far
  a host can be overcommitted, by forecasting each VM's touched-memory high point at
  a stated risk, with Policy CI as the check; and (2) returning memory a long-lived
  guest touched and no longer uses, which a static host keeps paying for the life of the VM.
  (2) must be compared with, and probably combined with, free page reporting, which
  this lab never enabled.
- **The digital twin's density claim.** The twin's "57 VMs against 23 static" counts
  static as needing its full allocation in RAM (no overcommit). Firecracker does not
  need that. Inside the twin's own model, a static host charged only for memory its
  VMs have touched fits 25 to 29 VMs, so the twin's fair gain is about 2.0x to 2.3x,
  not 2.5x. Even that assumes a balloon limit turns into host memory, which this test
  did not show. The README and evaluation now say so.
- **The controller.** Three changes follow directly: never inflate a balloon over
  memory the host has not backed (the agent can read Firecracker's RSS and cap growth
  at what is actually resident); add a dwell time or hysteresis so a balloon does not
  reverse direction every tick; and reset a VM's history when its guest reboots.
- **The Console.** Its "Reclaimed" figure is allocation minus limits, which is the
  balloon size, not host memory saved. It is now labelled "Held by balloons". A real
  "host memory backing VMs" figure needs a new agent field (summed Firecracker RSS).

### Next run, proposed

This became Run C, below. The proposal as first written:

1. 8 microVMs in the same Linux VM at the same time: 4 static (balloons configured,
   never moved) and 4 managed, with identical profiles and seeds, so order, warm-up
   and timing drift hit both groups equally.
2. The managed group registered as a fresh Console host, with no stored history.
3. Workload steps anchored to fixed times after the workload starts, with fill time
   and lateness logged (`fill_s`, `late_s`), so step start times match across runs as
   long as fills keep up; when fills are slow, demand still differs and must be read
   with `fill_s` and `late_s` (implemented in `guest_workload.sh`).
4. 60 minutes or more, so the result is not just the first climb.
5. The controller changes above, tested first in the twin.
6. Primary measure, as before: mean summed Firecracker RSS, managed against static.
   Also reported: each group's in-use floor, step lateness, guest minimum
   MemAvailable, major faults and kills. A free-page-reporting group is added if the
   Linux VM has room.

### Files

- [firecracker/static.csv](firecracker/static.csv), [firecracker/memoryos.csv](firecracker/memoryos.csv):
  the recorder's samples, one row per microVM every 5 s.
- [firecracker/agent-static.log](firecracker/agent-static.log),
  [firecracker/agent-memoryos.log](firecracker/agent-memoryos.log): every agent tick,
  with each balloon change and its reason. The agent's key is not in them.
- `firecracker/serial/{static,memoryos}/vm-000N.log`: each guest's serial console,
  with every workload step and a meminfo line every 10 s. They run past the recorded
  window (the microVMs kept running for a few minutes after each recording stopped),
  so ignore lines with t above about 930.
- [firecracker/rss-over-time.png](firecracker/rss-over-time.png), from
  `validation/firecracker_lab/plot_results.py`.

## Run C: the fair rerun

### Protocol, written before the run

Written on 1 December 2026 at about 08:10 UTC, before any Run C microVM booted. The
analysis script that applies the rule below,
`validation/firecracker_lab/analyze_paired_run.py`, is finished before the run's data
is analysed, and the rule is not changed afterwards.

**What changed since Runs A and B.**

- *Controller.* (1) A balloon never grows beyond the memory the host has actually
  backed and the guest is not using: the agent reports each VM's Firecracker RSS, and
  a limit cannot drop by more than RSS minus 32 MiB of fixed overhead minus the
  guest's in-use memory. (2) Slow to take, fast to give: a limit drops only after the
  forecast has stayed at least 64 MiB below it for 3 ticks in a row (30 seconds), and
  then only to the highest forecast seen in that time; smaller drops are ignored;
  rises are applied at once. (3) A VM's history is reset when its guest reboots.
- *Agent.* Reports Firecracker RSS and an instance id per VM; deflates the balloons it
  moved when it stops.
- *Workload.* Steps are anchored to a fixed clock from the workload's start, with fill
  time and lateness logged.
- *Machine.* The Linux VM has 14 GiB and 8 vCPUs (was 8 GiB and 4), so 8 microVMs fit.

**Design.**

- 8 microVMs booted together in the same Linux VM (`PAIRS=4 launch_microvms.sh up 8`).
  Group S (static) is vm-0001 to vm-0004, group M (MemoryOS) is vm-0005 to vm-0008,
  with identical sizes, profiles and seeds in pairs: web 1,024 MiB, batch 1,024 MiB,
  agent_sandbox 768 MiB, ci_build 1,024 MiB. Order, warm-up and timing drift
  therefore hit both groups the same way.
- Each group has its own agent and its own fresh Console host with no stored history:
  `fc-c-static` (agent always `--dry-run`) and `fc-c-managed`.
- **Phase 1, matched check:** from boot until the managed agent goes live, at least 15
  minutes. Both agents in `--dry-run`, so both groups are static. One recorder samples
  all 8 microVMs every 5 seconds into one CSV.
- **Certification:** at the end of Phase 1, certify the default policy "Balanced
  default" (2% risk budget, 10% headroom) on `fc-c-managed` using only its Phase 1
  telemetry. If it fails, record why and certify the same policy with 25% headroom; if
  that fails too, stop and report.
- **Phase 2, live:** the managed agent is restarted live (the microVMs are not
  rebooted) and runs for 60 minutes. The static agent stays in `--dry-run`. Both agents
  run the new agent code from the start of Phase 2.

**The rule.**

- Primary measure: mean summed Firecracker RSS of group M against group S over the 60
  minutes of Phase 2 (sample means). reduction = 1 - mean(M) / mean(S).
- *Validity first.* If the groups differ by more than 5% in mean summed RSS over Phase
  1, they were not matched and the result is **invalid**. If any static VM has an OOM
  kill or a killed workload step in Phase 2, the workload itself broke and the result
  is **invalid**. Everything is reported either way.
- **Success:** reduction of at least 15%, with zero guest OOM kills and zero killed
  workload steps in group M (unchanged from the first protocol).
- **Partial:** a reduction of at least 5% that is not a success (with or without
  kills in M).
- **Failure:** reduction below 5%, or the Linux VM's MemAvailable below 256 MiB at any
  Phase 2 sample. (The first protocol's "no meaningful reduction" and "runs short" are
  made precise here, before the run.)
- Also reported, without changing the verdict: peaks, time-weighted means, each
  group's in-use floor and the best reduction it allowed, M's mean balloon size,
  balloon reversals, each guest's lowest MemAvailable, major faults, step lateness per
  group (if M's steps run later than S's, the balloon changed the workload, and that is
  said), and the Linux VM's lowest MemAvailable.

**Limits stated in advance.** One machine, one run of 75 minutes or more, nested
virtualization, invented workload schedules (the memory they use is real), and slow
memory fills inside the nested guests (about 1 to 4 MiB per second on 1 December),
which shape the demand both groups see. If time allows, a second run with the groups
swapped (M on vm-0001 to vm-0004) checks for slot effects.

### Run C results

Recorded on 1 December 2026: first sample 08:10:03 UTC, go-live 08:38:41 UTC (the
managed agent restarted live after "Balanced default" passed certification on
`fc-c-managed`'s own 169 Phase 1 ticks, every gate passing), end of Phase 2 09:38:41
UTC. 883 samples of all 8 microVMs, none dropped. Phase 1 lasted 28.6 minutes: the
protocol required at least 15, and go-live waited for the controller build to pass
its tests, not for anything in the data. Analysis:
`analyze_paired_run.py`, as committed before the live phase; output in
[firecracker/run-c/](firecracker/run-c/) ([summary.md](firecracker/run-c/summary.md),
`results.json`, the chart below, the CSV, every agent log and serial log).

**Verdict under the rule written before the run: INVALID.** In Phase 1, with both
groups static, the MemoryOS group's mean host memory was 0.668 times the static
group's (1,136 against 1,701 MiB), far outside the 5% the rule allows. The two groups
were not matched before MemoryOS did anything, so this run cannot say whether
MemoryOS saved memory. The raw Phase 2 numbers are reported below, but the 25% gap in
them is not a result.

| Measure | Static (vm-0001 to 0004) | MemoryOS (vm-0005 to 0008) |
|---|---:|---:|
| Phase 1 mean host memory (summed Firecracker RSS) | 1,701 MiB | 1,136 MiB |
| Phase 2 mean host memory | 2,772 MiB | 2,079 MiB |
| Phase 2 mean guest memory in use | 1,780 MiB | 1,715 MiB |
| Phase 2 mean host memory above the in-use floor | 859 MiB | 240 MiB |
| Phase 2 balloons held, mean | 0 | 523 MiB |
| Guest OOM kills, killed workload steps (both phases) | 0, 0 | 0, 0 |
| Lowest guest MemAvailable in Phase 2 (web, batch, sandbox, build) | 266, 149, 217, 241 MiB | 91, 3, 15, 89 MiB |
| Extra major page faults in Phase 2 | 0 | 42 (batch), 13 (sandbox) |
| Balloon direction reversals per VM in Phase 2 (60 min) | | 9 to 18 |
| Lowest MemAvailable of the Linux VM, Phase 2 | 7,816 MiB (shared) | |

![Run C: host memory, guest memory in use and balloons, both groups](firecracker/run-c/paired-run.png)

**Why the groups were not matched.** In every pair, the static microVM's guest touched memory faster than its
identical twin's from the first minutes, before any balloon moved. The first fill of
each pair, the same step on both sides, took 616 against 992 s (web), 1,761 against
3,041 s (batch), 593 against 969 s (sandbox) and 209 against 1,681 s (build). In
Phase 1 the static web VM finished 12 workload steps against its twin's 3 (the batch
pair was tied). The managed slots' guests also started their workloads later after
boot (95 to 118 s against 74 to 88 s). The two groups differ only in their slots (vm-0001 to
0004 against vm-0005 to 0008), so something about the slots made the second group's
guests slower on this machine. A likely cause is how the Linux VM's virtual CPUs
land on the Mac's performance and efficiency cores under nested virtualization, but
the data cannot show that. Run D swaps the roles to cancel exactly this.

**What the run does show, without a verdict.**

- *The controller behaved as designed on real hardware.* At go-live the managed
  guests had touched almost exactly what they were using, so there was nothing to
  reclaim and the balloons stayed at 0 instead of squeezing them (Run B inflated to
  2.7 GiB in its first 30 seconds). Balloons grew only when guests had touched memory
  they no longer used. Direction reversals were 9 to 18 per VM in Phase 2, over 18 to 34 minutes of balloon
  activity: per active minute, 3 to 6 times fewer than Run B's 24 to 43 per VM in 15
  minutes. Churn was still real: vm-0007's target rose by 1,293 MiB and fell by 856
  MiB in 34 minutes, on a 768 MiB VM.
- *It returned touched memory that static never does.* About 54 minutes after boot
  the managed guests' demand fell; over the next ten minutes their balloons grew from
  160 to about 780 MiB and their host memory fell by about 500 MiB. The static
  group's guests later dropped to about 1,000 MiB in use, and its host memory stayed
  flat at its high-water mark, about 2,960 MiB. That flat line is the memory a static
  Firecracker host keeps paying for.
- *The agent's exit deflate ran on real Firecracker.* When the agent was stopped, it
  set all four balloon targets to 0 and Firecracker accepted each call. The recorder
  had already stopped, so the guests giving the memory back was not recorded.
- *The squeeze was too tight at times.* Two managed guests fell to 3 and 15 MiB
  available and took 42 and 13 extra major page faults, with no OOM kill. vm-0006's available memory (MemAvailable) fell from 61 to 3 MiB over four minutes while its balloon target stayed
  at 525 MiB; the controller gave memory back only when 3 to 4 MiB was left. Deflate-on-OOM was configured as a last safety valve and never fired; the controller
  gave memory back only seconds before the bottom. The cap stops squeezing for no gain; it does not
  make the controller quick enough to give memory back when an idle guest grows.
- *The balloons slowed the managed guests.* Each managed guest stalled for 3 to 6
  minutes (its once-every-10-seconds memory log went silent for 169 to 344 s) within
  about two minutes of its balloon first moving; no static guest was ever silent for
  more than 45 s. Steps that a guest had filled in seconds before its balloon moved
  took many minutes after. Over Phase 2 every static guest caught up with its
  schedule while every managed guest fell further behind: the static group finished
  350 steps and the managed group 102. Part of that is the slot effect, but the
  stalls line up with the balloons. On this nested-virtualization host, balloon
  activity cost the managed guests much of their throughput; whether it does on bare
  metal is untested.

**An exploratory estimate, not part of the rule.** Static host memory follows a
simple model: each VM's RSS is the highest guest in-use seen so far plus a fixed
overhead. It reproduced Run A exactly, and in Run C it predicts the static group's
Phase 2 mean within 0.4% (2,760 against 2,772 MiB). Applied to the MemoryOS group's
own demand, it estimates that those guests would have cost the host about 2,365 MiB
if left static; they cost 2,079 MiB, about 12% less. This is a model estimate, not a measurement, and it does not change the verdict. It
is robust to how the overhead is estimated (12.0% with the mean, 12.7% leaving out
the first 5 minutes) but it is uneven: about 4% before the managed guests' demand
fell at 54 minutes and about 17% after, with more than half of it from vm-0006, the
guest squeezed to 3 MiB, and it was shrinking at the end as returned pages were
touched again. Most importantly, it is host memory saved on the demand the managed
guests actually produced, and the balloons slowed them down. It is not the same
work done with less memory.

## Run D: the same comparison with the groups swapped

### Protocol, written before Run D

Written on 1 December 2026 at about 09:10 UTC, during Run C's live phase, before Run
D boots and before Run C's data is analysed. Why it exists: while Run C was running,
it was already visible that its two groups were **not** matched in Phase 1. In every
pair, the static microVM (slots 1 to 4) ran ahead of its identical managed twin
(slots 5 to 8) before MemoryOS did anything: for example vm-0001 finished 12 workload steps in Phase 1
while vm-0005 finished 3, and at go-live the static group was backed by
2,435 MiB against 1,824 MiB with every balloon at 0. Run C's own rule will most likely
mark it invalid; that verdict will be reported as it falls. Run C's protocol named a
swapped run as the check for slot effects. This is that run, with the rule for
combining the two written now.

*(Corrected on 1 December after an independent check: this paragraph first said vm-0001
finished 74 steps against vm-0005's 8. Those counts were read during Run C's live
phase, not in Phase 1; the Phase 1 counts are 12 and 3. The rule below is unchanged.)*

**Design.** Identical to Run C (same machine, image, controller code, policy, phases
and agents), except the roles are swapped: group M (MemoryOS) is vm-0001 to vm-0004
and group S (static) is vm-0005 to vm-0008, on fresh Console hosts `fc-d-managed` and
`fc-d-static`. Run D is analysed on its own with the same script and rule as Run C
(`analyze_paired_run.py --static-vms vm-0005,vm-0006,vm-0007,vm-0008 --managed-vms
vm-0001,vm-0002,vm-0003,vm-0004`).

**Combining Runs C and D** (`validation/firecracker_lab/combine_crossover.py`).

- r_C is mean summed Firecracker RSS of the managed group over Phase 2 divided by that
  of the static group in Run C (sample means); r_D the same in Run D. The combined
  ratio is R = sqrt(r_C x r_D) and the combined reduction is 1 - R. If the slots make
  one group heavier by the same factor in both runs, that factor cancels.
- *Validity:* (a) no OOM kill or killed workload step in either run's static group in
  Phase 2; (b) the Phase 1 mismatch must follow the slots, not the group labels: the
  Phase 1 ratios (managed over static) of the two runs must lie on opposite sides of 1,
  or at least one must be within 5% of 1; if both are below 0.95 or both above 1.05,
  the combined estimate is **invalid**; (c) each run's Phase 2 must have at least 55
  minutes of samples.
- *Verdict on the combined reduction,* same thresholds as before: **success** at 15% or
  more with no OOM kill or killed step in either managed group; **partial** at 5% or
  more otherwise; **failure** below 5%, or if either run's Linux VM fell below 256 MiB
  available in Phase 2.
- Reported alongside: each run's own verdict, the slot effect in Phase 1 and Phase 2,
  balloons held, reversals, lowest guest MemAvailable and kills.

**Limits.** The crossover cancels a slot effect only if it is stable from one boot to
the next; the validity rule (b) is the check for that. Two runs of one machine are
still two runs.

**Run D timing, fixed at boot (09:42 UTC, before any Run D data was looked at).** Run
D's first sample was at 09:42:16 UTC. Its managed agent goes live at the same offset
from the first sample as Run C's did (28 minutes 38 seconds), at 10:10:54 UTC, so
both runs switch at the same stage of the workload schedule; Phase 2 ends at 11:10:54
UTC.

### Run D results

Recorded on 1 December 2026: first sample 09:42:16 UTC, go-live 10:10:54 UTC (after
"Balanced default" passed certification on `fc-d-managed`'s own 169 Phase 1 ticks,
every gate passing), end of Phase 2 11:10:54 UTC. 889 samples of all 8 microVMs, none
dropped. Analysis in [firecracker/run-d/](firecracker/run-d/).

**Verdict on its own: INVALID**, for the same reason as Run C, mirrored. In Phase 1,
with both groups static, the MemoryOS group (now on slots 1 to 4) was the heavier one:
1,715 against 1,336 MiB, a ratio of 1.284. The slots, not the group labels, set the
guests' speed, which is what the crossover below relies on.

Phase 2 as stored, not a saving because the run is invalid on its own: mean host
memory 2,750 MiB static and 2,067 MiB MemoryOS; the MemoryOS balloons held 1,040 MiB
on average (523 in Run C); 19 to 22 balloon target reversals per managed VM; lowest
guest MemAvailable 149 MiB static and 0 MiB managed (vm-0002, with 120 extra major
page faults); no guest OOM kill or killed step in either group; the Linux VM never
below 7,810 MiB available. The agent's exit deflate ran again at the end, and
Firecracker accepted every call.

![Run D: host memory, guest memory in use and balloons, both groups](firecracker/run-d/paired-run.png)

### Runs C and D combined

**Verdict under the rule written before Run D: SUCCESS.** The MemoryOS groups' mean
host memory over Phase 2 was 0.7501 of the static groups' in Run C and 0.7517 in Run
D; combined, R = sqrt(0.7501 x 0.7517) = 0.751, **24.9% less host memory**, with no
guest OOM kill and no killed workload step in either managed group, and the Linux VM
never below 7,810 MiB (about 7.6 GiB) available. All three validity checks passed. Output:
[firecracker/crossover/summary.md](firecracker/crossover/summary.md).

That is the result the rule gives, and it stands. Four independent checks then tried
to break it, recomputing everything from the raw files. Every number above
reproduced exactly. What they found must be read with it:

1. **Less memory, but also much less work.** The managed guests finished about 29%
   as many workload steps as their static twins (100 against 351 in Run D, 102 against
   350 in Run C) and filled 12 to 18% as much memory. They were stalled for minutes at
   a time: their once-every-10-seconds memory log went silent for 139 VM-minutes in
   total, against 1.5 for the static guests, and nearly every long silence started
   within about two minutes of that VM's balloon moving. In Run D the managed guests
   sat on the faster slots and were ahead of schedule at go-live, and still ended far
   behind, so the slowdown follows the balloon, not the slot. The likely mechanism:
   memory the balloon hands back to the host must be faulted in again when the guest
   needs it, and a first touch costs about 0.2 to 0.8 MiB per second in these nested
   guests. Per workload step finished, the managed guests used about 2.6 times as much
   host memory.
2. **At equal work, the saving is an estimated 7 to 19%.** Two post hoc adjustments
   (dividing by the Phase 1 placebo, and comparing each managed group with the static
   model applied to its own demand) both give about 19%, which is an upper bound
   because it is measured on slowed guests. Extrapolating the per-pair relation
   between work lost and memory saved to equal work gives 7 to 12%. Neither was part
   of the rule.
3. **The crossover leaks.** The same formula applied to Phase 1, when no balloon
   existed, gives a 7.4% "saving", because the slot effect was not the same size in
   the two boots (0.668 against 1 / 1.284 = 0.779). Validity check (b) only checked
   that the two Phase 1 ratios fell on opposite sides of 1, not that they matched.
4. **Zero kills, but near misses.** No guest process was OOM-killed, no workload step
   failed and deflate-on-OOM never fired (checked four ways). But two managed batch
   guests reached 3 and 0 MiB available, the managed guests spent 95 VM-minutes below
   128 MiB and 24 below 50 MiB, while their static twins never went below 149 MiB. In
   both bottoms the controller gave memory back only seconds before the guest ran
   out, after more than three and a half minutes below 50 MiB with the balloon
   unchanged. Two squeezes were still under way when the window closed. The host
   never needed this: the Linux VM had at least 7,810 MiB (about 7.6 GiB) free throughout.

**A controller bug, found by the safety check.** The Console marks a VM as squeezed,
and backs off for 6 ticks, when demand > limit + 1 MiB. On a real Firecracker host the
agent reports demand = MemTotal - MemAvailable - balloon and limit = allocation -
balloon, and a guest's MemTotal is about 41 MiB below its allocation, so demand -
limit is at most about -41 MiB and the guard can never fire. The back-off that the
twin relies on never triggered on real hardware. Fix (not done yet): judge a squeeze
from the guest's MemAvailable, which the agent already reads, and do not squeeze
guests when the host has memory to spare.

**What this means.** Under the rule written before Run D, MemoryOS lowered real
Firecracker host memory by about 25%, the first pre-registered success in this lab.
But on this nested-virtualization host, much of that came with slowing the managed
guests to about 30% of the static guests' work and squeezing two of them to the edge;
at equal work the saving is an estimated 7 to 19%. Two things are clearly real: the
controller returned touched memory that a static host keeps paying for (static host
memory stays at its high-water mark), and it no longer squeezes guests when there is
nothing backed to take. Before this is a product claim, the controller needs a
working squeeze guard, it should leave guests alone when the host is not short of
memory, the rule needs throughput (steps finished, memory filled) as a co-primary
measure, and the test should run on a host without nested virtualization, where
faulting memory back in is far cheaper.

## Runs E and F: the guest floor, with throughput as a co-primary measure

### Protocol, written before Run E boots

Written on 1 December 2026, after Runs C and D were analysed and before Run E boots.
Runs C and D met their memory rule but showed that memory alone can mislead: the
managed guests saved memory partly by doing far less work, two were squeezed to 3 and
0 MiB available, and the Console's squeeze guard could not fire on Firecracker. Runs E
and F test the fixed controller and count work as well as memory.

**What changed since Runs C and D.**

- *Guest free-memory floor.* The agent reports each guest's MemAvailable. When a guest falls below 128 MiB available, the controller gives memory back at
  once. It reclaims only while the guest keeps at least 192 MiB available (the 128
  MiB floor plus the 64 MiB deadband), so it does not take a guest down to the floor
  and then immediately hand memory back.
- *A squeeze guard that works on Firecracker.* A guest below 128 MiB available whose limit is below its allocation counts as
  squeezed, which starts the existing back-off.
- *Smaller balloon steps.* A limit drops by at most 128 MiB per decision (was 512), including under the
  stored policy, whose step setting is now 128 too.
- Everything else is as in Runs C and D: the backed-memory cap, the hysteresis, the
  policy "Balanced default" (2% risk budget, 10% headroom), the machine (Linux VM with
  8 vCPUs and 14 GiB, nested virtualization on the M4 Pro), the guest image and
  workloads, and one agent per group.

**Design.**

- *Interleaved pairs* (`PAIRS=4 PAIR_LAYOUT=interleaved launch_microvms.sh up 8`):
  microVMs 2k-1 and 2k run identical workloads (web, batch, agent_sandbox, ci_build,
  seeds 11 to 14), so each group holds one VM from every adjacent pair of slots and the
  slot effect seen in Runs C and D falls on both groups.
- *Run E:* static on vm-0001, 0003, 0005, 0007; MemoryOS on vm-0002, 0004, 0006, 0008.
  *Run F:* the roles swapped. Fresh Console hosts per run (`fc-e-static`,
  `fc-e-managed`, `fc-f-static`, `fc-f-managed`).
- *Before Phase 1:* a new default does not change a stored policy, so set "Largest
  reclaim step" to 128 MiB on "Balanced default" and on its 25% headroom fallback through
  the policy edit page. An edit turns a policy back into a draft, so the one used is
  certified and activated again as below.
- *Phase 1:* both agents in `--dry-run` for exactly 20 minutes from the first sample;
  then "Balanced default" is certified on the managed host's own Phase 1 telemetry
  (if it fails, the same policy with 25% headroom; if that fails, stop and report).
  *Phase 2:* the managed agent live for 60 minutes; the static agent stays in
  `--dry-run`. Then the recorder stops first, then the agents.
- *Analysis:* `analyze_paired_run.py` on each run, and
  `combine_crossover.py --rule ef` on the pair, both committed with this protocol.

**The rule** (implemented verbatim as `--rule ef`).

- *Memory:* r_E and r_F are the managed/static ratios of mean summed Firecracker RSS
  over Phase 2 (sample means); R_mem = sqrt(r_E x r_F); reduction = 1 - R_mem.
- *Work:* w_E and w_F are the managed/static ratios of schedule progress over Phase 2
  (for each VM, the planned end of the last workload step finished by the end of the
  phase minus that by its start, summed over the group); R_work = sqrt(w_E x w_F).
- *Placebo:* P = sqrt(p_E x p_F), where p are the Phase 1 managed/static ratios of
  mean summed Firecracker RSS, when nothing differs between the groups.
- *Validity:* (a) no OOM kill or killed workload step in either static group in
  Phase 2; (b) 0.90 <= P <= 1.10; (c) both Phase 2 windows have at least 55 minutes of
  samples; (d) both static groups made schedule progress in Phase 2. If invalid,
  every number is still reported.
- **Success:** reduction of at least 15%, and R_work of at least 0.90, and no OOM kill
  or killed step in a managed guest in Phase 2, and no managed guest below 32 MiB
  MemAvailable in Phase 2, and the Linux VM at or above 256 MiB available.
- **Partial:** not a success, with a reduction of at least 5%, R_work of at least
  0.75, and the Linux VM at or above 256 MiB available.
- **Failure:** anything else.
- Reported alongside, not part of the verdict: each run's own numbers and its Run C
  style verdict, R_mem / P, steps finished and memory filled combined the same way,
  stall time per group, the lowest managed MemAvailable, balloons held, reversals and
  kills.

**Limits stated in advance.** One machine, two runs, nested virtualization (where
faulting memory back in is unusually slow, so the work criterion is harsh on any
balloon), invented workload schedules, and slot effects that may still differ between
boots; the placebo check (b) is there to catch the last one.

**Run E timing, fixed at boot.** First sample 13:35:18 UTC; go-live (after certifying
and activating "Balanced default" on `fc-e-managed`) at 13:55:18 UTC, exactly 20
minutes later; end of Phase 2 at 14:55:18 UTC. Static on vm-0001, 0003, 0005, 0007;
MemoryOS on vm-0002, 0004, 0006, 0008.

**Amendment, written at 13:37 UTC, before Run E's go-live and before any of its data
was looked at.** A hard deadline (all work finished by 14:55 UTC) leaves no time for
Run F or for a 60-minute Phase 2. So: Run F is cancelled; Run E's Phase 2 is 30
minutes (go-live 13:55:18 UTC, end 14:25:18 UTC); and Run E is judged alone by the
same rule, which with one run reads r = r_E, w = w_E and P = p_E (computed by
`combine_crossover.py --rule ef` with Run E given as both runs), with validity (c) at
25 minutes of Phase 2 samples (`--min-phase2-minutes 25`). Every threshold is
unchanged. Run E's interleaved layout puts one microVM of every adjacent pair of
slots in each group, so the slot effect of Runs C and D falls on both groups; the
placebo check (b) on Run E's own Phase 1 is what tests that. Without Run F, nothing
cancels a slot effect that the interleaving leaves behind, and 30 minutes is half the
planned window; both are limits of this result.

### Run E results

Recorded on 1 December 2026: first sample 13:35:18 UTC, go-live 13:55:18 UTC (after
"Balanced default", edited to the 128 MiB step, passed certification on
`fc-e-managed`'s own 115 Phase 1 ticks with every gate passing, and was activated),
end of the 30-minute Phase 2 at 14:25:18 UTC. Analysis and verdict, from the scripts
committed before the run: [firecracker/run-e/](firecracker/run-e/) and
[firecracker/run-e-verdict/](firecracker/run-e-verdict/).

**Verdict under the rule written before Run E, as amended before its go-live:
INVALID.** The placebo check failed: in Phase 1, with both groups static, the
MemoryOS group's mean host memory was 0.79 times the static group's (1,025 against
1,294 MiB), outside the 0.90 to 1.10 the rule allows. Interleaving the slots did not
balance the groups: in this run the second microVM of each identical pair (the even slots) ran slower.
Its Firecracker process started less than a second after its twin's, but guests
booted more slowly the later they were launched, so each even VM started its workload
10 to 31 seconds after its twin, and it then stayed slower throughout, which a short
start offset alone does not explain (contention on the nested host is likely). So the run cannot say
whether MemoryOS saves memory at equal work.

| Measure | Static (vm-0001, 3, 5, 7) | MemoryOS (vm-0002, 4, 6, 8) |
|---|---:|---:|
| Phase 1 mean host memory (summed Firecracker RSS) | 1,294 MiB | 1,025 MiB |
| Phase 2 mean host memory | 2,560 MiB | 1,760 MiB |
| Schedule progress, Phase 1 (before any balloon) | 1,684 s | 784 s (0.47) |
| Schedule progress, Phase 2 | 6,392 s | 2,170 s (0.34) |
| Workload steps finished, Phase 1 / Phase 2 | 30 / 81 | 10 / 35 |
| Stall time (guest log silent), Phase 1 / Phase 2 | 308 / 0 s | 929 / 1,800 s |
| Lowest guest MemAvailable in Phase 2 | 172 to 315 MiB | **122, 179, 139, 498 MiB** |
| Guest OOM kills, killed steps | 0, 0 | 0, 0 |
| Extra major page faults in Phase 2 | 0 | **0** |
| Balloons held, Phase 2 mean (total over the group) | 0 | 627 MiB |

What the run does show, without a verdict:

- **The guest floor and the squeeze guard worked on real Firecracker.** No managed
  guest fell below 122 MiB available, against 3 and 0 MiB in Runs C and D, and no
  guest took a single extra major page fault, against 13 to 120 on the managed guests
  of Runs C and D. That is the safety fix doing what it was built to do.
- **The memory and work gaps are mostly the mismatch.** Raw Phase 2 numbers show 31.2%
  less host memory but only 0.34 of the static group's schedule progress; the managed
  VMs were already at 0.79 of the memory and 0.47 of the progress in Phase 1, before
  any balloon moved. Dividing by the Phase 1 ratios (post hoc, not the rule) leaves
  about 13% less memory and about 0.73 of the work. Even taken at face value, a work
  ratio of 0.34 is far below the 0.75 the rule needs for a partial result.
- **The managed guests still stalled more in Phase 2** (1,800 s against 0), but they
  had also stalled more in Phase 1 (929 against 308 s), so this run cannot separate
  the balloon's cost from the slower VMs' own.
- The agent's exit deflate ran again and set all four targets to 0. Six agent reports (three per agent, over the whole run) hit a transient SQLite
  "database is locked" error, and each succeeded on the next tick.

**What this means.** The safety problem found in Runs C and D is fixed: with the
floor, the controller kept every guest above 122 MiB free on real hardware. Whether
MemoryOS saves host memory at equal work on Firecracker is still unproven, because
three runs in a row could not produce two matched groups of identical microVMs on this
nested-virtualization host. The next step is to find why identical microVMs run at
different speeds here (launch order is a suspect, not a proven cause), or to run on a host without
nested virtualization.
