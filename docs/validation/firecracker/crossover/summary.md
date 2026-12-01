# Runs C and D combined: crossover analysis

Verdict: **SUCCESS**

- The combined reduction was 24.9% (at least 15%), and neither run's managed group had a guest OOM kill or a killed step in Phase 2.

This is the verdict of the rule alone. Read it with independent-checks.json in this folder and the section "Runs C and D combined" in docs/validation/firecracker-results.md: the managed guests did much less work than their static twins (about 29% of their workload steps), two managed guests were squeezed to 3 and 0 MiB available, and at equal work the saving is an estimated 7 to 19%.

Combined reduction in mean summed Firecracker RSS over Phase 2 (sample means): 24.9% (R = sqrt(r_C * r_D) = 0.7509, r_C = 0.7501, r_D = 0.7517).

Validity: (a) static groups unbroken in Phase 2: passed; (b) Phase 1 mismatch follows the slots: passed; (c) Phase 2 complete in both runs: passed.

Slot effect: Phase 2 0.9989, Phase 1 0.7211.

## The rule (fixed before Run D)

> r_C = mean summed Firecracker RSS of the managed group over Phase 2 divided by that of the static group, in Run C (sample means, from each results.json); r_D the same for Run D. Combined ratio R = sqrt(r_C * r_D); combined reduction = 1 - R. Slot effect S = sqrt(r_C / r_D) is reported (how much heavier the slots of Run C's managed group ran than the slots of its static group in Phase 2; with Run C's managed group on slots 5-8, below 1 means slots 1-4 ran heavier), and the same is reported from Phase 1 (p_C and p_D are the Phase 1 ratios managed over static; Phase 1 slot effect sqrt(p_C / p_D)).
>
> VALIDITY: (a) neither run may have an OOM kill or killed workload step in its static group in Phase 2; (b) the Phase 1 mismatch must follow the microVM slots, not the group labels: p_C and p_D must lie on opposite sides of 1 (or at least one of them within 5% of 1); if both are below 0.95 or both above 1.05, the difference follows the group labels rather than the slots and the combined estimate is INVALID; (c) each run must have its Phase 2 window complete (at least 55 minutes of samples). If invalid, still report every number.
>
> VERDICT on the combined reduction, same thresholds as each run: SUCCESS if at least 15% and no OOM kill or killed step in the managed group of either run in Phase 2; PARTIAL if at least 5% and not SUCCESS; FAILURE if below 5%, or if either run's Linux VM MemAvailable fell below 256 MiB in Phase 2 (take that from each results.json).

How it is applied, in order:

1. INVALID if r_C or r_D cannot be computed (a Phase 2 group mean is missing or not positive), because there is no combined ratio.
2. INVALID if either run's static group had a guest OOM kill or a killed workload step in Phase 2 (validity a).
3. INVALID if p_C and p_D are both below 0.95 or both above 1.05, or if either cannot be computed (validity b).
4. INVALID if either run's complete samples reach less than 55 minutes into Phase 2 (validity c).
5. FAILURE if either run's host_available_mib (the Linux VM's MemAvailable) was below 256 MiB in any row recorded in Phase 2, or if the combined reduction < 0.05.
6. SUCCESS if the combined reduction >= 0.15 and neither run's managed group had a guest OOM kill or a killed step in Phase 2.
7. PARTIAL otherwise (combined reduction >= 0.05, with or without kills in a managed group).

Ratios are rounded to 9 decimal places before they are compared. Kill counts, Phase 2 coverage and the Linux VM's lowest host_available_mib are taken as each run's results.json stores them.

Reading S: r_C carries the slot effect one way and r_D the other, so S above 1 means the slots that held Run C's managed group backed more memory than the slots that held its static group, and S below 1 the reverse.

## Ratios (managed over static, mean summed Firecracker RSS)

| Quantity | Run C | Run D | Combined |
|---|---|---|---|
| Phase 2 ratio | 0.7501 | 0.7517 | R = 0.7509 |
| Phase 2 reduction (1 - ratio) | 25.0% | 24.8% | 24.9% |
| Phase 1 ratio | 0.6679 | 1.2843 | n/a |
| Slot effect |  |  | Phase 2 0.9989, Phase 1 0.7211 |

- S = 0.9989 in Phase 2: the slots that held Run C's managed group (vm-0005, vm-0006, vm-0007, vm-0008) ran 0.9989 times as heavy as the slots that held Run C's static group (vm-0001, vm-0002, vm-0003, vm-0004), so the static group's slots ran 1.0011 times as heavy as the managed group's, if the slot effect was the same factor in both runs.
- S = 0.7211 in Phase 1: the slots that held Run C's managed group (vm-0005, vm-0006, vm-0007, vm-0008) ran 0.7211 times as heavy as the slots that held Run C's static group (vm-0001, vm-0002, vm-0003, vm-0004), so the static group's slots ran 1.3867 times as heavy as the managed group's, if the slot effect was the same factor in both runs.

## Each run

|  | Run C | Run D |
|---|---|---|
| results.json | `docs/validation/firecracker/run-c/results.json` | `docs/validation/firecracker/run-d/results.json` |
| Own verdict (as stored) | INVALID | INVALID |
| Own reduction (as stored) | 25.0% | 24.8% |
| Own Phase 1 ratio (as stored) | 0.6679 | 1.2843 |
| Static group S | vm-0001, vm-0002, vm-0003, vm-0004 | vm-0005, vm-0006, vm-0007, vm-0008 |
| Managed group M | vm-0005, vm-0006, vm-0007, vm-0008 | vm-0001, vm-0002, vm-0003, vm-0004 |
| First sample | 2026-12-01T08:10:03Z | 2026-12-01T09:42:16Z |
| Go-live | 2026-12-01T08:38:41Z | 2026-12-01T10:10:54Z |
| End of Phase 2 | 2026-12-01T09:38:41Z | 2026-12-01T11:10:54Z |
| Phase 2 reached by complete samples (minutes) | 59.9 of 60 | 60.0 of 60 |
| Phase 2 complete samples | 618 | 618 |
| Mean summed RSS, Phase 1, S / M (MiB) | 1,701 / 1,136 | 1,336 / 1,715 |
| Mean summed RSS, Phase 2, S / M (MiB) | 2,772 / 2,079 | 2,750 / 2,067 |
| Managed balloons held, Phase 2 mean (MiB) | 523 | 1,040 |
| Managed balloons held, Phase 2 time-weighted (MiB) | 493 | 1,008 |
| Managed balloon target changes / reversals, Phase 2 | 176 / 60 | 244 / 82 |
| Managed balloon actual reversals, Phase 2 | 18 | 22 |
| Agent log reversals, Phase 2 | 60 | 82 |
| Lowest guest MemAvailable, Phase 2, S | 149 MiB (vm-0002) | 149 MiB (vm-0006) |
| Lowest guest MemAvailable, Phase 2, M | 3 MiB (vm-0006) | 0 MiB (vm-0002) |
| Kills, Phase 2, S | 0 OOM kills, 0 killed steps | 0 OOM kills, 0 killed steps |
| Kills, Phase 2, M | 0 OOM kills, 0 killed steps | 0 OOM kills, 0 killed steps |
| Linux VM lowest host_available_mib, Phase 2 (MiB) | 7,816 | 7,810 |

Run C's own verdict reasons:

- In Phase 1 meanM/meanS was 0.6679, 0.3321 away from 1 (the limit is 0.05): the groups were not matched.

Run D's own verdict reasons:

- In Phase 1 meanM/meanS was 1.2843, 0.2843 away from 1 (the limit is 0.05): the groups were not matched.

## Balloon moves per managed VM in Phase 2

Run C:

| VM | Target changes | Target reversals | Actual reversals | Agent log changes | Agent log reversals |
|---|---|---|---|---|---|
| vm-0005 | 43 | 18 | 8 | 43 | 18 |
| vm-0006 | 39 | 17 | 1 | 39 | 17 |
| vm-0007 | 76 | 16 | 6 | 76 | 16 |
| vm-0008 | 18 | 9 | 3 | 18 | 9 |

Run D:

| VM | Target changes | Target reversals | Actual reversals | Agent log changes | Agent log reversals |
|---|---|---|---|---|---|
| vm-0001 | 73 | 20 | 8 | 73 | 20 |
| vm-0002 | 63 | 22 | 2 | 63 | 22 |
| vm-0003 | 68 | 21 | 9 | 68 | 21 |
| vm-0004 | 40 | 19 | 3 | 40 | 19 |

A reversal is a move in the opposite direction to the move before it. Target and actual come from each run's CSV columns; the agent log counts are n/a when that run was analysed without its agent log.

## Warnings

- None.

Run C's own analysis warnings (8):

- vm-0001: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0002: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0003: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0004: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0005: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0006: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0007: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.
- vm-0008: the first CSV row already had guest readings, so recording may have started after boot, so the uptime mapping places serial lines late by up to the time between boot and the first sample; the verdict uses the recorder columns when they have readings.

Run D's own analysis warnings (0):

- None.

## How the numbers are computed

- r and p are groups.M.<phase>.rss.mean divided by groups.S.<phase>.rss.mean from each results.json: the mean over complete samples of the group's summed Firecracker RSS.
- Kills are groups.<S or M>.phase2.oom_kills and killed_steps; Phase 2 coverage is phases.phase2.covered_minutes (how far after go-live the last complete sample came); the Linux VM check uses host.phase2.min_available_mib_all_rows.
- Balloons held are groups.M.phase2.balloon_actual; reversals are summed over the managed VMs; the lowest guest MemAvailable is the smallest vms.<vm>.phase2.min_guest_available_mib in each group.
