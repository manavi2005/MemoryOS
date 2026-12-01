# Run D: paired Firecracker analysis

Verdict: **INVALID**

- In Phase 1 meanM/meanS was 1.2843, 0.2843 away from 1 (the limit is 0.05): the groups were not matched.

Phase 2 reduction in mean summed Firecracker RSS (sample means): 24.8% (static 2,750 MiB, MemoryOS 2,067 MiB).

Phase 1 match: meanM/meanS = 1.2843 (static 1,336 MiB, MemoryOS 1,715 MiB).

Best achievable reduction given the managed group's in-use floor (1 - floorM/meanS): 35.9% (floor 1,762 MiB).

## The rule (fixed before the run)

> reduction = 1 - meanM/meanS over Phase 2 (sample means). VALIDITY first: if in Phase 1 |meanM/meanS - 1| > 0.05 the groups were not matched and the verdict is INVALID (still report everything). If any S VM had an OOM kill or killed step in Phase 2, verdict INVALID (the workload itself broke). Otherwise: SUCCESS if reduction >= 0.15 and M had zero guest OOM kills and zero killed steps in Phase 2; PARTIAL if reduction >= 0.05 (with or without kills in M) and not SUCCESS; FAILURE if reduction < 0.05, or if the Linux VM's host_available_mib fell below 256 MiB at any Phase 2 sample.

How it is applied, in order:

1. INVALID if Phase 1 or Phase 2 has no complete sample, because the means cannot be compared.
2. INVALID if the Phase 1 ratio meanM/meanS is more than 0.05 away from 1.
3. INVALID if any S VM had a guest OOM kill or a killed workload step in Phase 2.
4. FAILURE if the Linux VM's host_available_mib was below 256 MiB in any row recorded in Phase 2, or if reduction < 0.05.
5. SUCCESS if reduction >= 0.15 and the M VMs had no guest OOM kill and no killed step in Phase 2.
6. PARTIAL otherwise (reduction >= 0.05, with or without kills in M).

Ratios are rounded to 9 decimal places before they are compared. A VM's guest OOM kills in a phase are the largest of three counts: the rise of the guest's oom_kill counter (balloon statistics), the rise of the recorder's serial_oom_kills column, and the 'Killed process' lines in its serial log whose guest uptime falls inside the phase. Killed steps are the larger of the rise of the recorder's killed_steps column and the 'result=killed' lines inside the phase.

## Data

- CSV: `docs/validation/firecracker/run-d/run-d.csv`
- First sample 2026-12-01T09:42:16Z, go-live 2026-12-01T10:10:54Z, end of Phase 2 2026-12-01T11:10:54Z.
- Static group S: vm-0005, vm-0006, vm-0007, vm-0008. Managed group M: vm-0001, vm-0002, vm-0003, vm-0004.
- 889 sample times, 889 complete (all 8 VMs with a Firecracker RSS); 0 dropped (0 missing a VM's row, 0 missing a VM's RSS).
- Phase 1: 28.6 minutes, 266 complete samples. Phase 2: complete samples cover 60.0 of 60 minutes, 618 samples.

## Host memory backing each group (summed Firecracker RSS, MiB)

| Phase | Group | Mean (by sample) | Mean (time-weighted) | Peak | Samples |
|---|---|---|---|---|---|
| Phase 1 | S (static) | 1,336 | 1,394 | 2,176 | 266 |
| Phase 1 | M (MemoryOS) | 1,715 | 1,780 | 2,505 | 266 |
| Phase 2 | S (static) | 2,750 | 2,726 | 2,957 | 618 |
| Phase 2 | M (MemoryOS) | 2,067 | 2,068 | 2,639 | 618 |

Mean summed balloon_actual_mib in Phase 2: M 1,040 MiB (time-weighted 1,008); S 0 MiB.

## In-use floor in Phase 2 (MiB)

In use is guest_total - guest_available - balloon_actual, summed over the group. The floor adds each VM's fixed overhead: the median over Phase 1 of fc_rss_mib minus the running maximum of in use.

| Group | Mean in use | Overhead (sum) | Floor mean | Floor time-weighted | Floor peak | Mean RSS above floor |
|---|---|---|---|---|---|---|
| S (static) | 1,804 | 124 | 1,928 | 1,947 | 2,618 | 822 |
| M (MemoryOS) | 1,634 | 128 | 1,762 | 1,759 | 2,482 | 305 |

| VM | Group | Allocated | Overhead | Overhead samples |
|---|---|---|---|---|
| vm-0005 | S | 1,024 | 33 | 265 |
| vm-0006 | S | 1,024 | 30 | 264 |
| vm-0007 | S | 768 | 28 | 264 |
| vm-0008 | S | 1,024 | 33 | 264 |
| vm-0001 | M | 1,024 | 36 | 265 |
| vm-0002 | M | 1,024 | 32 | 265 |
| vm-0003 | M | 768 | 26 | 265 |
| vm-0004 | M | 1,024 | 34 | 265 |

## Pairs in Phase 2 (mean Firecracker RSS, MiB)

| Profile | Static VM | Static RSS | Managed VM | Managed RSS | Reduction |
|---|---|---|---|---|---|
| web | vm-0005 | 745 | vm-0001 | 666 | 10.6% |
| batch | vm-0006 | 778 | vm-0002 | 445 | 42.7% |
| agent_sandbox | vm-0007 | 540 | vm-0003 | 402 | 25.7% |
| ci_build | vm-0008 | 686 | vm-0004 | 554 | 19.3% |

## Guest health

| VM | Group | Min available P1 | Min available P2 | OOM kills P1 | OOM kills P2 | Killed steps P1 | Killed steps P2 | Major faults P1 | Major faults P2 |
|---|---|---|---|---|---|---|---|---|---|
| vm-0005 | S | 411 | 267 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0006 | S | 361 | 149 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0007 | S | 267 | 220 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0008 | S | 599 | 247 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0001 | M | 268 | 20 | 0 | 0 | 0 | 0 | 494 | 4 |
| vm-0002 | M | 303 | 0 | 0 | 0 | 0 | 0 | 494 | 120 |
| vm-0003 | M | 255 | 11 | 0 | 0 | 0 | 0 | 494 | 39 |
| vm-0004 | M | 485 | 32 | 0 | 0 | 0 | 0 | 494 | 0 |

Where each kill count came from (Phase 2):

| VM | oom_kill counter | recorder serial_oom_kills | serial log 'Killed process' | recorder killed_steps | serial log 'result=killed' |
|---|---|---|---|---|---|
| vm-0005 | 0 | 0 | 0 | 0 | 0 |
| vm-0006 | 0 | 0 | 0 | 0 | 0 |
| vm-0007 | 0 | 0 | 0 | 0 | 0 |
| vm-0008 | 0 | 0 | 0 | 0 | 0 |
| vm-0001 | 0 | 0 | 0 | 0 | 0 |
| vm-0002 | 0 | 0 | 0 | 0 | 0 |
| vm-0003 | 0 | 0 | 0 | 0 | 0 |
| vm-0004 | 0 | 0 | 0 | 0 | 0 |

Linux VM, lowest host_available_mib: Phase 1 8,755 MiB, Phase 2 7,810 MiB (every row; complete samples only: 8,755 and 7,810 MiB).

## Step lateness in Phase 2 (late_s from the serial logs, seconds)

| Group | Steps | Mean | p95 | Max |
|---|---|---|---|---|
| S (static) | 351 | 1037.10 | 3199.18 | 3627.81 |
| M (MemoryOS) | 100 | 1656.04 | 2987.25 | 4511.45 |

Serial log time mapping per VM:

- vm-0005: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0006: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0007: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0008: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0001: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0002: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0003: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0004: mapped: wall time = first sample's epoch + guest uptime (one workload start line)

## Balloon direction reversals in Phase 2

| VM | Target changes | Target reversals | Actual reversals | Inflated (MiB) | Deflated (MiB) | Agent log changes | Agent log reversals | Agent log reversals (whole log) |
|---|---|---|---|---|---|---|---|---|
| vm-0001 | 73 | 20 | 8 | 1,095 | 807 | 73 | 20 | 21 |
| vm-0002 | 63 | 22 | 2 | 1,225 | 457 | 63 | 22 | 23 |
| vm-0003 | 68 | 21 | 9 | 1,164 | 1,110 | 68 | 21 | 21 |
| vm-0004 | 40 | 19 | 3 | 1,132 | 971 | 40 | 19 | 19 |

Target and actual come from the CSV's balloon_target_mib and balloon_actual_mib. A reversal is a move in the opposite direction to the move before it.

Agent log times: converted with the given offset (log clock = UTC-6 h).

## Warnings

- None.

## How the numbers are computed

- Sums and means use complete samples only: sample times where all 8 VMs have a row with a Firecracker RSS. Cumulative counters (OOM kills, killed steps, major faults) and the host memory check use every row.
- Phase 1 runs from the first sample to go-live; Phase 2 from go-live for the given minutes. A sample belongs to a phase when start <= epoch_s < end.
- The time-weighted mean uses the trapezoid rule over the time the samples span.
- Counter rises start from the counter's last reading before the phase (0 before the first sample). A drop is read as a restart, so the new value counts in full.
- Serial log lines are placed in time with the guest uptime they carry (the workload's t= field, else the kernel's [uptime] stamp): wall time = first sample's epoch + uptime.
- p95 uses linear interpolation between closest ranks.
