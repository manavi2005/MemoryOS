# Run E (1) and Run E (2) combined: crossover analysis (rule ef)

Verdict: **INVALID**

- P = sqrt(p_E x p_F) = 0.7925 (p_E = 0.7925, p_F = 0.7925) is outside 0.90 to 1.10: the groups were not matched before go-live (validity b).

Memory: reduction in mean summed Firecracker RSS over Phase 2 (sample means) 31.2% (R_mem = sqrt(r_E x r_F) = 0.6876, r_E = 0.6876, r_F = 0.6876).

Work: R_work = sqrt(w_E x w_F) = 0.3395 (w_E = 0.3395, w_F = 0.3395), the managed groups' schedule progress over Phase 2 against the static groups'.

Placebo: P = sqrt(p_E x p_F) = 0.7925 (p_E = 0.7925, p_F = 0.7925).

Validity: R_mem and R_work computable: passed; (a) static groups unbroken in Phase 2: passed; (b) 0.90 <= P <= 1.10: failed; (c) Phase 2 complete in both runs: passed; (d) both static groups made schedule progress in Phase 2: passed.

E is Run E (1) (`docs/validation/firecracker/run-e/results.json`) and F is Run E (2) (`docs/validation/firecracker/run-e/results.json`).

## The rule (fixed before Run E)

> MEMORY: r_E and r_F are the managed/static ratios of mean summed Firecracker RSS over Phase 2 (sample means); R_mem = sqrt(r_E x r_F); reduction = 1 - R_mem. WORK: w_E and w_F are the managed/static ratios of schedule progress over Phase 2; R_work = sqrt(w_E x w_F). PLACEBO: P = sqrt(p_E x p_F) where p are the Phase 1 managed/static ratios of mean summed Firecracker RSS. VALIDITY: (a) no OOM kill or killed workload step in either static group in Phase 2; (b) 0.90 <= P <= 1.10; (c) both Phase 2 windows have at least 55 minutes of samples; (d) both static groups made schedule progress in Phase 2. VERDICT: SUCCESS if reduction >= 0.15 and R_work >= 0.90 and no managed guest had an OOM kill or killed step in Phase 2 and no managed guest's MemAvailable fell below 32 MiB in Phase 2 and the Linux VM stayed at or above 256 MiB available; PARTIAL if not SUCCESS and reduction >= 0.05 and R_work >= 0.75 and the Linux VM stayed at or above 256 MiB; FAILURE otherwise. If invalid, still report every number.

How it is applied, in order:

1. INVALID if R_mem or R_work cannot be computed: a Phase 2 group mean of Firecracker RSS is missing or not positive, or a group's Phase 2 schedule progress is missing (or the static group's is 0, which validity d also catches).
2. INVALID if either run's static group had a guest OOM kill or a killed workload step in Phase 2 (validity a).
3. INVALID if P is below 0.90 or above 1.10, or cannot be computed (validity b).
4. INVALID if either run's complete samples reach less than 55 minutes into Phase 2 (validity c).
5. INVALID if either run's static group made no schedule progress in Phase 2, or its progress is unknown (validity d).
6. SUCCESS if reduction >= 0.15, R_work >= 0.90, neither run's managed group had a guest OOM kill or a killed step in Phase 2, no managed guest's lowest guest_available_mib over the rows of Phase 2 was below 32 MiB, and both runs' lowest host_available_mib (the Linux VM's MemAvailable) in Phase 2 was at least 256 MiB.
7. PARTIAL if not SUCCESS, reduction >= 0.05, R_work >= 0.75, and both runs' lowest host_available_mib in Phase 2 was at least 256 MiB.
8. FAILURE otherwise. A condition that cannot be checked, because a number is missing from a results.json, counts as not met.

Ratios are rounded to 9 decimal places before they are compared. Kill counts, Phase 2 coverage, schedule progress, each managed guest's lowest guest_available_mib and the Linux VM's lowest host_available_mib are taken as each run's results.json stores them.

## Ratios (managed over static)

| Quantity | Run E (1) | Run E (2) | Combined |
|---|---|---|---|
| Phase 2 memory ratio r (mean summed Firecracker RSS) | 0.6876 | 0.6876 | R_mem = 0.6876 |
| Phase 2 reduction (1 - r) | 31.2% | 31.2% | 31.2% |
| Phase 2 schedule progress ratio w | 0.3395 | 0.3395 | R_work = 0.3395 |
| Phase 1 memory ratio p (placebo) | 0.7925 | 0.7925 | P = 0.7925 |

## Reported alongside, not part of the verdict

| Quantity | Run E (1) | Run E (2) | Combined |
|---|---|---|---|
| Placebo-adjusted memory ratio R_mem / P |  |  | 0.8676 (reduction 13.2%) |
| Lowest managed MemAvailable, Phase 2, every row | 122 MiB (vm-0002) | 122 MiB (vm-0002) |  |

Work, from each run's results.json (counted by analyze_paired_run.py from the serial logs); Combined is sqrt(E x F), as for R_mem and R_work:

| Quantity | Run E (1) | Run E (2) | Combined |
|---|---|---|---|
| Steps finished, Phase 2, S / M | 81 / 35 | 81 / 35 |  |
| Steps finished ratio, Phase 2 | 0.4321 | 0.4321 | 0.4321 |
| Memory steps, Phase 2, S / M | 60 / 29 | 60 / 29 |  |
| Memory steps ratio, Phase 2 | 0.4833 | 0.4833 | 0.4833 |
| MiB filled, Phase 2, S / M | 10,564 / 2,861 | 10,564 / 2,861 |  |
| MiB filled ratio, Phase 2 | 0.2708 | 0.2708 | 0.2708 |
| Schedule progress, Phase 2, S / M (s) | 6,392 / 2,170 | 6,392 / 2,170 |  |
| Schedule progress ratio, Phase 2 | 0.3395 | 0.3395 | 0.3395 |
| Schedule progress ratio, Phase 1 (both groups static) | 0.4656 | 0.4656 | 0.4656 |
| Steps finished ratio, Phase 1 (both groups static) | 0.3333 | 0.3333 | 0.3333 |
| Stall, Phase 2, S / M (s) | 0 / 1,800 | 0 / 1,800 |  |
| Stalls, Phase 2, S / M | 0 / 17 | 0 / 17 |  |
| Longest gap between meminfo lines, Phase 2, S / M (s) | n/a / 281 | n/a / 281 |  |
| Lowest MemAvailable in the serial logs, Phase 2, S / M (MiB) | 172 / 126 | 172 / 126 |  |

Balloons held, reversals and kills for each run are in the next section.

## Each run

|  | Run E (1) | Run E (2) |
|---|---|---|
| results.json | `docs/validation/firecracker/run-e/results.json` | `docs/validation/firecracker/run-e/results.json` |
| Own verdict (as stored) | INVALID | INVALID |
| Own reduction (as stored) | 31.2% | 31.2% |
| Own Phase 1 ratio (as stored) | 0.7925 | 0.7925 |
| Static group S | vm-0001, vm-0003, vm-0005, vm-0007 | vm-0001, vm-0003, vm-0005, vm-0007 |
| Managed group M | vm-0002, vm-0004, vm-0006, vm-0008 | vm-0002, vm-0004, vm-0006, vm-0008 |
| First sample | 2026-12-01T13:35:18Z | 2026-12-01T13:35:18Z |
| Go-live | 2026-12-01T13:55:18Z | 2026-12-01T13:55:18Z |
| End of Phase 2 | 2026-12-01T14:25:18Z | 2026-12-01T14:25:18Z |
| Phase 2 reached by complete samples (minutes) | 29.9 of 30 | 29.9 of 30 |
| Phase 2 complete samples | 322 | 322 |
| Mean summed RSS, Phase 1, S / M (MiB) | 1,294 / 1,025 | 1,294 / 1,025 |
| Mean summed RSS, Phase 2, S / M (MiB) | 2,560 / 1,760 | 2,560 / 1,760 |
| Managed balloons held, Phase 2 mean (MiB) | 627 | 627 |
| Managed balloons held, Phase 2 time-weighted (MiB) | 626 | 626 |
| Managed balloon target changes / reversals, Phase 2 | 60 / 11 | 60 / 11 |
| Managed balloon actual reversals, Phase 2 | 4 | 4 |
| Agent log reversals, Phase 2 | 11 | 11 |
| Lowest guest MemAvailable, Phase 2, S | 172 MiB (vm-0003) | 172 MiB (vm-0003) |
| Lowest guest MemAvailable, Phase 2, M | 122 MiB (vm-0002) | 122 MiB (vm-0002) |
| Kills, Phase 2, S | 0 OOM kills, 0 killed steps | 0 OOM kills, 0 killed steps |
| Kills, Phase 2, M | 0 OOM kills, 0 killed steps | 0 OOM kills, 0 killed steps |
| Linux VM lowest host_available_mib, Phase 2 (MiB) | 8,723 | 8,723 |

Run E (1)'s own verdict reasons:

- In Phase 1 meanM/meanS was 0.7925, 0.2075 away from 1 (the limit is 0.05): the groups were not matched.

Run E (2)'s own verdict reasons:

- In Phase 1 meanM/meanS was 0.7925, 0.2075 away from 1 (the limit is 0.05): the groups were not matched.

## Balloon moves per managed VM in Phase 2

Run E (1):

| VM | Target changes | Target reversals | Actual reversals | Agent log changes | Agent log reversals |
|---|---|---|---|---|---|
| vm-0002 | 17 | 5 | 3 | 17 | 5 |
| vm-0004 | 26 | 1 | 0 | 26 | 1 |
| vm-0006 | 9 | 3 | 1 | 9 | 3 |
| vm-0008 | 8 | 2 | 0 | 8 | 2 |

Run E (2):

| VM | Target changes | Target reversals | Actual reversals | Agent log changes | Agent log reversals |
|---|---|---|---|---|---|
| vm-0002 | 17 | 5 | 3 | 17 | 5 |
| vm-0004 | 26 | 1 | 0 | 26 | 1 |
| vm-0006 | 9 | 3 | 1 | 9 | 3 |
| vm-0008 | 8 | 2 | 0 | 8 | 2 |

A reversal is a move in the opposite direction to the move before it. Target and actual come from each run's CSV columns; the agent log counts are n/a when that run was analysed without its agent log.

## Warnings

- Run E (2)'s groups are not Run E (1)'s swapped (Run E (1): S vm-0001, vm-0003, vm-0005, vm-0007, M vm-0002, vm-0004, vm-0006, vm-0008; Run E (2): S vm-0001, vm-0003, vm-0005, vm-0007, M vm-0002, vm-0004, vm-0006, vm-0008), so a slot effect does not cancel in R.

Run E (1)'s own analysis warnings (2):

- vm-0001: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0002: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.

Run E (2)'s own analysis warnings (2):

- vm-0001: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0002: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.

## How the numbers are computed

- r and p are groups.M.<phase>.rss.mean divided by groups.S.<phase>.rss.mean from each results.json: the mean over complete samples of the group's summed Firecracker RSS.
- Kills are groups.<S or M>.phase2.oom_kills and killed_steps; Phase 2 coverage is phases.phase2.covered_minutes (how far after go-live the last complete sample came); the Linux VM check uses host.phase2.min_available_mib_all_rows.
- Balloons held are groups.M.phase2.balloon_actual; reversals are summed over the managed VMs; the lowest guest MemAvailable is the smallest vms.<vm>.phase2.min_guest_available_mib in each group.
- w is groups.M.phase2.work.schedule_progress_s divided by groups.S.phase2.work.schedule_progress_s from each results.json.
- The lowest managed MemAvailable for the verdict is the smallest vms.<vm>.phase2.min_guest_available_mib_all_rows over the managed VMs: the recorder's guest_available_mib over every row of Phase 2 (min_guest_available_mib, over complete samples, for a results.json written before that key existed). The serial logs' own MemAvailable is shown with the work numbers.
- Work numbers are groups.<S or M>.<phase>.work from each results.json: steps finished (result=ok), memory steps and MiB filled, schedule progress (the planned end of the last step finished by the end of the phase minus that by its start, summed over the group) and stall time (gaps longer than 45 s between the guest's memoryos-meminfo lines, each counting gap - 10 s). A combined work ratio is the geometric mean of the two runs' managed/static ratios.

## Amendment

Amendment: validity (c) was applied with at least 25 minutes of Phase 2 samples instead of 55, as recorded in the protocol before the run went live.
