# Run C: paired Firecracker analysis

Verdict: **INVALID**

- In Phase 1 meanM/meanS was 0.6679, 0.3321 away from 1 (the limit is 0.05): the groups were not matched.

Phase 2 reduction in mean summed Firecracker RSS (sample means): 25.0% (static 2,772 MiB, MemoryOS 2,079 MiB).

Phase 1 match: meanM/meanS = 0.6679 (static 1,701 MiB, MemoryOS 1,136 MiB).

Best achievable reduction given the managed group's in-use floor (1 - floorM/meanS): 33.7% (floor 1,839 MiB).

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

- CSV: `docs/validation/firecracker/run-c/run-c.csv`
- First sample 2026-12-01T08:10:03Z, go-live 2026-12-01T08:38:41Z, end of Phase 2 2026-12-01T09:38:41Z.
- Static group S: vm-0001, vm-0002, vm-0003, vm-0004. Managed group M: vm-0005, vm-0006, vm-0007, vm-0008.
- 883 sample times, 883 complete (all 8 VMs with a Firecracker RSS); 0 dropped (0 missing a VM's row, 0 missing a VM's RSS).
- Phase 1: 28.6 minutes, 260 complete samples. Phase 2: complete samples cover 59.9 of 60 minutes, 618 samples.

## Host memory backing each group (summed Firecracker RSS, MiB)

| Phase | Group | Mean (by sample) | Mean (time-weighted) | Peak | Samples |
|---|---|---|---|---|---|
| Phase 1 | S (static) | 1,701 | 1,768 | 2,435 | 260 |
| Phase 1 | M (MemoryOS) | 1,136 | 1,189 | 1,824 | 260 |
| Phase 2 | S (static) | 2,772 | 2,759 | 2,961 | 618 |
| Phase 2 | M (MemoryOS) | 2,079 | 2,070 | 2,622 | 618 |

Mean summed balloon_actual_mib in Phase 2: M 523 MiB (time-weighted 493); S 0 MiB.

## In-use floor in Phase 2 (MiB)

In use is guest_total - guest_available - balloon_actual, summed over the group. The floor adds each VM's fixed overhead: the median over Phase 1 of fc_rss_mib minus the running maximum of in use.

| Group | Mean in use | Overhead (sum) | Floor mean | Floor time-weighted | Floor peak | Mean RSS above floor |
|---|---|---|---|---|---|---|
| S (static) | 1,780 | 133 | 1,913 | 1,938 | 2,778 | 859 |
| M (MemoryOS) | 1,715 | 124 | 1,839 | 1,826 | 2,347 | 240 |

| VM | Group | Allocated | Overhead | Overhead samples |
|---|---|---|---|---|
| vm-0001 | S | 1,024 | 33 | 260 |
| vm-0002 | S | 1,024 | 31 | 260 |
| vm-0003 | S | 768 | 27 | 260 |
| vm-0004 | S | 1,024 | 42 | 260 |
| vm-0005 | M | 1,024 | 32 | 260 |
| vm-0006 | M | 1,024 | 31 | 260 |
| vm-0007 | M | 768 | 28 | 260 |
| vm-0008 | M | 1,024 | 33 | 260 |

## Pairs in Phase 2 (mean Firecracker RSS, MiB)

| Profile | Static VM | Static RSS | Managed VM | Managed RSS | Reduction |
|---|---|---|---|---|---|
| web | vm-0001 | 758 | vm-0005 | 680 | 10.2% |
| batch | vm-0002 | 774 | vm-0006 | 533 | 31.1% |
| agent_sandbox | vm-0003 | 540 | vm-0007 | 448 | 17.1% |
| ci_build | vm-0004 | 700 | vm-0008 | 418 | 40.3% |

## Guest health

| VM | Group | Min available P1 | Min available P2 | OOM kills P1 | OOM kills P2 | Killed steps P1 | Killed steps P2 | Major faults P1 | Major faults P2 |
|---|---|---|---|---|---|---|---|---|---|
| vm-0001 | S | 264 | 266 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0002 | S | 337 | 149 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0003 | S | 273 | 217 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0004 | S | 513 | 241 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0005 | M | 436 | 91 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0006 | M | 470 | 3 | 0 | 0 | 0 | 0 | 494 | 42 |
| vm-0007 | M | 389 | 15 | 0 | 0 | 0 | 0 | 494 | 13 |
| vm-0008 | M | 695 | 89 | 0 | 0 | 0 | 0 | 494 | 0 |

Where each kill count came from (Phase 2):

| VM | oom_kill counter | recorder serial_oom_kills | serial log 'Killed process' | recorder killed_steps | serial log 'result=killed' |
|---|---|---|---|---|---|
| vm-0001 | 0 | 0 | 0 | 0 | 0 |
| vm-0002 | 0 | 0 | 0 | 0 | 0 |
| vm-0003 | 0 | 0 | 0 | 0 | 0 |
| vm-0004 | 0 | 0 | 0 | 0 | 0 |
| vm-0005 | 0 | 0 | 0 | 0 | 0 |
| vm-0006 | 0 | 0 | 0 | 0 | 0 |
| vm-0007 | 0 | 0 | 0 | 0 | 0 |
| vm-0008 | 0 | 0 | 0 | 0 | 0 |

Linux VM, lowest host_available_mib: Phase 1 9,167 MiB, Phase 2 7,816 MiB (every row; complete samples only: 9,167 and 7,816 MiB).

## Step lateness in Phase 2 (late_s from the serial logs, seconds)

| Group | Steps | Mean | p95 | Max |
|---|---|---|---|---|
| S (static) | 350 | 930.41 | 3272.41 | 3747.31 |
| M (MemoryOS) | 102 | 2957.73 | 4655.51 | 4833.19 |

Serial log time mapping per VM:

- vm-0001: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0002: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0003: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0004: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0005: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0006: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0007: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0008: mapped: wall time = first sample's epoch + guest uptime (one workload start line)

## Balloon direction reversals in Phase 2

| VM | Target changes | Target reversals | Actual reversals | Inflated (MiB) | Deflated (MiB) | Agent log changes | Agent log reversals | Agent log reversals (whole log) |
|---|---|---|---|---|---|---|---|---|
| vm-0005 | 43 | 18 | 8 | 999 | 711 | 43 | 18 | 19 |
| vm-0006 | 39 | 17 | 1 | 559 | 146 | 39 | 17 | 17 |
| vm-0007 | 76 | 16 | 6 | 1,293 | 856 | 76 | 16 | 17 |
| vm-0008 | 18 | 9 | 3 | 318 | 318 | 18 | 9 | 9 |

Target and actual come from the CSV's balloon_target_mib and balloon_actual_mib. A reversal is a move in the opposite direction to the move before it.

Agent log times: converted with the given offset (log clock = UTC-6 h).

## Warnings

- vm-0001: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0002: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0003: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0004: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0005: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0006: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0007: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0008: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.

## How the numbers are computed

- Sums and means use complete samples only: sample times where all 8 VMs have a row with a Firecracker RSS. Cumulative counters (OOM kills, killed steps, major faults) and the host memory check use every row.
- Phase 1 runs from the first sample to go-live; Phase 2 from go-live for the given minutes. A sample belongs to a phase when start <= epoch_s < end.
- The time-weighted mean uses the trapezoid rule over the time the samples span.
- Counter rises start from the counter's last reading before the phase (0 before the first sample). A drop is read as a restart, so the new value counts in full.
- Serial log lines are placed in time with the guest uptime they carry (the workload's t= field, else the kernel's [uptime] stamp): wall time = first sample's epoch + uptime.
- p95 uses linear interpolation between closest ranks.
