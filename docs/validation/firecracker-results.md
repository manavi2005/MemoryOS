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

## Run D: the same comparison with the groups swapped

### Protocol, written before Run D

Written on 1 December 2026 at about 09:10 UTC, during Run C's live phase, before Run
D boots and before Run C's data is analysed. Why it exists: while Run C was running,
it was already visible that its two groups were **not** matched in Phase 1. In every
pair, the static microVM (slots 1 to 4) ran ahead of its identical managed twin
(slots 5 to 8) before MemoryOS did anything: for example vm-0001 finished 74
workload steps while vm-0005 finished 8, and at go-live the static group was backed by
2,435 MiB against 1,824 MiB with every balloon at 0. Run C's own rule will most likely
mark it invalid; that verdict will be reported as it falls. Run C's protocol named a
swapped run as the check for slot effects. This is that run, with the rule for
combining the two written now.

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
