# Run E: paired Firecracker analysis

Verdict: **INVALID**

- In Phase 1 meanM/meanS was 0.7925, 0.2075 away from 1 (the limit is 0.05): the groups were not matched.

Phase 2 reduction in mean summed Firecracker RSS (sample means): 31.2% (static 2,560 MiB, MemoryOS 1,760 MiB).

Phase 1 match: meanM/meanS = 0.7925 (static 1,294 MiB, MemoryOS 1,025 MiB).

Best achievable reduction given the managed group's in-use floor (1 - floorM/meanS): 39.9% (floor 1,539 MiB).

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

- CSV: `docs/validation/firecracker/run-e/run-e.csv`
- First sample 2026-12-01T13:35:18Z, go-live 2026-12-01T13:55:18Z, end of Phase 2 2026-12-01T14:25:18Z.
- Static group S: vm-0001, vm-0003, vm-0005, vm-0007. Managed group M: vm-0002, vm-0004, vm-0006, vm-0008.
- 519 sample times, 519 complete (all 8 VMs with a Firecracker RSS); 0 dropped (0 missing a VM's row, 0 missing a VM's RSS).
- Phase 1: 20.0 minutes, 195 complete samples. Phase 2: complete samples cover 29.9 of 30 minutes, 322 samples.

## Host memory backing each group (summed Firecracker RSS, MiB)

| Phase | Group | Mean (by sample) | Mean (time-weighted) | Peak | Samples |
|---|---|---|---|---|---|
| Phase 1 | S (static) | 1,294 | 1,295 | 2,123 | 195 |
| Phase 1 | M (MemoryOS) | 1,025 | 1,025 | 1,788 | 195 |
| Phase 2 | S (static) | 2,560 | 2,559 | 2,849 | 322 |
| Phase 2 | M (MemoryOS) | 1,760 | 1,760 | 1,998 | 322 |

Mean summed balloon_actual_mib in Phase 2: M 627 MiB (time-weighted 626); S 0 MiB.

## In-use floor in Phase 2 (MiB)

In use is guest_total - guest_available - balloon_actual, summed over the group. The floor adds each VM's fixed overhead: the median over Phase 1 of fc_rss_mib minus the running maximum of in use.

| Group | Mean in use | Overhead (sum) | Floor mean | Floor time-weighted | Floor peak | Mean RSS above floor |
|---|---|---|---|---|---|---|
| S (static) | 1,942 | 125 | 2,067 | 2,067 | 2,583 | 493 |
| M (MemoryOS) | 1,420 | 119 | 1,539 | 1,536 | 1,948 | 221 |

| VM | Group | Allocated | Overhead | Overhead samples |
|---|---|---|---|---|
| vm-0001 | S | 1,024 | 35 | 195 |
| vm-0003 | S | 1,024 | 32 | 194 |
| vm-0005 | S | 768 | 27 | 194 |
| vm-0007 | S | 1,024 | 31 | 193 |
| vm-0002 | M | 1,024 | 30 | 195 |
| vm-0004 | M | 1,024 | 29 | 194 |
| vm-0006 | M | 768 | 27 | 193 |
| vm-0008 | M | 1,024 | 33 | 193 |

## Pairs in Phase 2 (mean Firecracker RSS, MiB)

| Profile | Static VM | Static RSS | Managed VM | Managed RSS | Reduction |
|---|---|---|---|---|---|
| web | vm-0001 | 753 | vm-0002 | 669 | 11.2% |
| batch | vm-0003 | 748 | vm-0004 | 463 | 38.1% |
| agent_sandbox | vm-0005 | 520 | vm-0006 | 363 | 30.2% |
| ci_build | vm-0007 | 539 | vm-0008 | 266 | 50.7% |

## Guest health

| VM | Group | Min available P1 | Min available P2 | OOM kills P1 | OOM kills P2 | Killed steps P1 | Killed steps P2 | Major faults P1 | Major faults P2 |
|---|---|---|---|---|---|---|---|---|---|
| vm-0001 | S | 270 | 278 | 0 | 0 | 0 | 0 | 495 | 0 |
| vm-0003 | S | 380 | 172 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0005 | S | 358 | 227 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0007 | S | 686 | 315 | 0 | 0 | 0 | 0 | 471 | 0 |
| vm-0002 | M | 321 | 122 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0004 | M | 417 | 179 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0006 | M | 430 | 139 | 0 | 0 | 0 | 0 | 494 | 0 |
| vm-0008 | M | 852 | 498 | 0 | 0 | 0 | 0 | 494 | 0 |

Where each kill count came from (Phase 2):

| VM | oom_kill counter | recorder serial_oom_kills | serial log 'Killed process' | recorder killed_steps | serial log 'result=killed' |
|---|---|---|---|---|---|
| vm-0001 | 0 | 0 | 0 | 0 | 0 |
| vm-0003 | 0 | 0 | 0 | 0 | 0 |
| vm-0005 | 0 | 0 | 0 | 0 | 0 |
| vm-0007 | 0 | 0 | 0 | 0 | 0 |
| vm-0002 | 0 | 0 | 0 | 0 | 0 |
| vm-0004 | 0 | 0 | 0 | 0 | 0 |
| vm-0006 | 0 | 0 | 0 | 0 | 0 |
| vm-0008 | 0 | 0 | 0 | 0 | 0 |

Linux VM, lowest host_available_mib: Phase 1 9,496 MiB, Phase 2 8,723 MiB (every row; complete samples only: 9,496 and 8,723 MiB).

## Step lateness in Phase 2 (late_s from the serial logs, seconds)

| Group | Steps | Mean | p95 | Max |
|---|---|---|---|---|
| S (static) | 81 | 323.29 | 1643.63 | 2075.18 |
| M (MemoryOS) | 35 | 1054.12 | 1809.50 | 2022.32 |

Serial log time mapping per VM:

- vm-0001: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0003: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0005: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0007: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0002: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0004: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0006: mapped: wall time = first sample's epoch + guest uptime (one workload start line)
- vm-0008: mapped: wall time = first sample's epoch + guest uptime (one workload start line)

## Work done (from the serial logs, not part of the verdict)

Memory alone can mislead: a guest that gets less done needs less memory. These numbers count what each group got done in each phase.

| Phase | Group | Steps finished | Memory steps | MiB filled | Schedule progress (s) | Stall (s) | Stalls | Longest gap (s) |
|---|---|---|---|---|---|---|---|---|
| Phase 1 | S (static) | 30 | 25 | 2,157 | 1,684 | 308 | 6 | 99 |
| Phase 1 | M (MemoryOS) | 10 | 7 | 478 | 784 | 929 | 15 | 141 |
| Phase 2 | S (static) | 81 | 60 | 10,564 | 6,392 | 0 | 0 | n/a |
| Phase 2 | M (MemoryOS) | 35 | 29 | 2,861 | 2,170 | 1,800 | 17 | 281 |

Managed over static (M/S):

| Phase | Steps finished | Memory steps | MiB filled | Schedule progress |
|---|---|---|---|---|
| Phase 1 | 0.3333 | 0.2800 | 0.2216 | 0.4656 |
| Phase 2 | 0.4321 | 0.4833 | 0.2708 | 0.3395 |

Per VM in Phase 2:

| VM | Group | Steps finished | MiB filled | Schedule progress (s) | Stall (s) | Longest gap (s) | Lowest MemAvailable in the serial log (MiB) |
|---|---|---|---|---|---|---|---|
| vm-0001 | S | 42 | 2,099 | 1,836 | 0 | n/a | 278 |
| vm-0003 | S | 14 | 3,633 | 2,111 | 0 | n/a | 172 |
| vm-0005 | S | 21 | 3,281 | 2,372 | 0 | n/a | 227 |
| vm-0007 | S | 4 | 1,551 | 73 | 0 | n/a | 311 |
| vm-0002 | M | 26 | 1,521 | 1,123 | 415 | 178 | 126 |
| vm-0004 | M | 2 | 530 | 288 | 833 | 281 | 179 |
| vm-0006 | M | 6 | 643 | 741 | 177 | 187 | 139 |
| vm-0008 | M | 1 | 167 | 18 | 375 | 142 | 494 |

Times: wall time = first sample's epoch (2026-12-01T13:35:18Z) + guest uptime, as for the kill and lateness counts; Phase 1 is guest uptime 0 to 1200 s and Phase 2 is 1200 to 3000 s. Each VM's mapping is in vms.<vm>.serial.mapping.

How they are counted:

- Steps finished: workload step lines with result=ok whose guest uptime (t=) falls inside the phase.
- Memory steps and MiB filled: the finished steps with mib > 0, and the sum of their mib.
- Schedule progress: for each VM, the planned end (planned_start + secs) of the last step finished (result=ok) by the end of the phase minus that by the start of the phase (0 before its first finished step), summed over the group. It counts the seconds of the planned schedule the guests got through.
- Stall time: the guest writes a memoryos-meminfo line every 10 s. Every gap longer than 45 s between consecutive lines counts gap - 10 s, the time from 10 s after the line before the gap to the line after it; a gap that spans a phase boundary is split at the boundary.
- Ratios are managed over static (M/S), n/a when the static value is 0 or unknown. A group's sums are n/a when one of its VMs has no serial log (or, for stall time, no meminfo line).
- None of these numbers is part of the verdict.

Notes:

- None.

## Balloon direction reversals in Phase 2

| VM | Target changes | Target reversals | Actual reversals | Inflated (MiB) | Deflated (MiB) | Agent log changes | Agent log reversals | Agent log reversals (whole log) |
|---|---|---|---|---|---|---|---|---|
| vm-0002 | 17 | 5 | 3 | 367 | 209 | 17 | 5 | 5 |
| vm-0004 | 26 | 1 | 0 | 513 | 10 | 26 | 1 | 1 |
| vm-0006 | 9 | 3 | 1 | 171 | 171 | 9 | 3 | 3 |
| vm-0008 | 8 | 2 | 0 | 171 | 2 | 8 | 2 | 3 |

Target and actual come from the CSV's balloon_target_mib and balloon_actual_mib. A reversal is a move in the opposite direction to the move before it.

Agent log times: converted with the given offset (log clock = UTC-6 h).

## Warnings

- vm-0001: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0002: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.

## How the numbers are computed

- Sums and means use complete samples only: sample times where all 8 VMs have a row with a Firecracker RSS. Cumulative counters (OOM kills, killed steps, major faults) and the host memory check use every row.
- Phase 1 runs from the first sample to go-live; Phase 2 from go-live for the given minutes. A sample belongs to a phase when start <= epoch_s < end.
- The time-weighted mean uses the trapezoid rule over the time the samples span.
- Counter rises start from the counter's last reading before the phase (0 before the first sample). A drop is read as a restart, so the new value counts in full.
- Serial log lines are placed in time with the guest uptime they carry (the workload's t= field, else the kernel's [uptime] stamp): wall time = first sample's epoch + uptime.
- p95 uses linear interpolation between closest ranks.
