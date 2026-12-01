# Cgroup lab repeats: noise check, seed repeats, fairness

Reruns of `validation/cgroup_lab/run_lab.py` on the same machine (colima VM, Ubuntu 24.04, kernel 6.8.0-117, cgroup v2,
8 GiB, 6 vCPU), the same image, and the same forecaster file (`var/models/forecaster.joblib`, last written 22:55 on
2026-11-30, before the original run). Runs took place between 23:50 on 2026-11-30 and 00:12 on 2026-12-01, one at a
time. Two unrelated Flink containers (about 1.6 GiB in use) were running on the VM throughout; they had been up for two
weeks, so they also ran during the original run. Nothing in `docs/validation/cgroup-lab/*.csv` or `summary.json` was changed; the original run is read
as is. Every number below is measured; the scripts that produce them are in `analysis/`.

| Folder | Controllers | Seed offset | Inflate cap (MiB per tick) | Purpose |
|---|---|---|---|---|
| `aa_static` | static, static | 0 | 256 | A/A noise check (same seeds as the original) |
| `seed100` | reactive_balloon, memoryos | 100 | 256 | Seed repeat |
| `reactive_rate128` | reactive_balloon | 0 | 128 | Fairness: reactive limited to MemoryOS's 128 MiB step |
| `static_seed100` (extra) | static | 100 | 256 | Static baseline for the seed-100 latencies |
| `seed200` (extra) | static, reactive_balloon, memoryos | 200 | 256 | Second seed repeat with its own static |

The two extra runs were added because the seed-100 runs turned out to be short (see below) and had no static baseline.

## Two problems with the lab itself (read these first)

**1. Runs did not last 300 s and ticks were about 2.0 s, not 3.3 s.** `run_lab.py` stops a run as soon as any
container's cgroup can no longer be read. Measured: the control loop ran 88 to 97 ticks at seed 0 (last workload
operation at 180 to 198 s), 42 to 46 ticks at seed 100 (88 to 96 s), and 67 to 72 ticks at seed 200 (138 to 148 s).
The new runs record 2.04 to 2.08 s per tick (wall time including the 3 s wait at the end). The original README's
"3.4 / 3.1 / 3.3 s per tick" is 300 s divided by the tick count, which assumes the runs lasted 300 s.

**2. Every run ended with an OOM kill that the summaries report as 0.** Docker recorded an `oom` event and exit code
137 for `mos-lab-sandbox` at the end of every run whose events were still in the daemon's buffer: the original
reactive (23:44:39) and MemoryOS (23:47:45) runs, both A/A static runs, both seed-100 runs, the rate-128 run, the
seed-100 static run, and all three seed-200 runs (11 kills, `analysis/docker_oom_events.txt`). The original static run
is older than the buffer, but its sandbox stops at the same point as in the A/A runs (16 tool runs, last one logged at
t = 171.0 s vs 171.1 s). `run_lab.py` sums `oom_kill` only over containers it can still read, and the killed
container is gone, so the kill is never counted. The kill happens at the same seeded tool run under every controller,
static included (completed tool runs: 16/16/16 at seed 0, 9/9/9 at seed 100, 9/9/9 at seed 200): the sandbox's own
1024 MiB `memory.max` is too small for that tool run. It is not caused by a controller, but it cuts every run short.

## A. Run-level results

Allocated total is 6.38 GiB. "Squeezed" means a tick with more than 40 ms of stall (2% of the nominal 2 s tick).

| Run | Controller | Seed | Ticks | Last op (s) | Limits lowered (GiB, share) | Memory in use (GiB) | Stall (s) | Stall per tick (s) | Squeezed ticks | Emergency lifts | OOM kills in summary | Sandbox OOM kill seen by Docker |
|---|---|---|---|---|---|---|---|---|---|---|---|---|
| original | static | 0 | 88 | 180 | 0.00 (0%) | 1.68 | 0.0 | 0.000 | 0.00% | 0 | 0 | not in buffer (same stop point) |
| original | reactive | 0 | 97 | 198 | 3.83 (60%) | 1.40 | 59.4 | 0.613 | 9.66% | 45 | 0 | yes |
| original | memoryos | 0 | 90 | 184 | 3.62 (57%) | 1.40 | 4.5 | 0.050 | 0.97% | 4 | 0 | yes |
| aa_static | static | 0 | 88 | 180 | 0.00 (0%) | 1.68 | 0.0 | 0.000 | 0.00% | 0 | 0 | yes |
| aa_static | static#2 | 0 | 88 | 180 | 0.00 (0%) | 1.69 | 0.0 | 0.000 | 0.00% | 0 | 0 | yes |
| reactive_rate128 | reactive (cap 128) | 0 | 97 | 198 | 3.66 (57%) | 1.40 | 48.1 | 0.496 | 8.12% | 33 | 0 | yes |
| static_seed100 | static | 100 | 42 | 88 | 0.00 (0%) | 1.54 | 0.0 | 0.000 | 0.00% | 0 | 0 | yes |
| seed100 | reactive | 100 | 46 | 96 | 4.05 (63%) | 1.24 | 23.4 | 0.508 | 7.88% | 18 | 0 | yes |
| seed100 | memoryos | 100 | 44 | 92 | 3.48 (55%) | 1.27 | 6.6 | 0.150 | 2.56% | 4 | 0 | yes |
| seed200 | static | 200 | 67 | 138 | 0.00 (0%) | 1.59 | 0.0 | 0.000 | 0.00% | 0 | 0 | yes |
| seed200 | reactive | 200 | 72 | 148 | 4.19 (66%) | 1.29 | 35.9 | 0.498 | 9.03% | 24 | 0 | yes |
| seed200 | memoryos | 200 | 69 | 142 | 3.68 (58%) | 1.28 | 7.4 | 0.107 | 1.99% | 5 | 0 | yes |

Reactive balloon against MemoryOS, same seeds:

| Comparison | Stall ratio | Stall-per-tick ratio | Squeezed-share ratio | Same first K ticks: stall ratio, squeezed ratio | MemoryOS reclaim vs reactive |
|---|---|---|---|---|---|
| Seed 0 (original run) | 13.2x | 12.3x | 9.9x | K=88: 52.8 vs 4.4 s (12.0x), 9.52% vs 0.85% (11.2x) | 0.21 GiB less (94.5%) |
| Seed 100 | 3.5x | 3.4x | 3.1x | K=42: 20.7 vs 5.1 s (4.1x), 7.74% vs 2.38% (3.3x) | 0.56 GiB less (86.0%) |
| Seed 200 | 4.9x | 4.7x | 4.5x | K=67: 32.6 vs 5.8 s (5.6x), 9.14% vs 1.68% (5.4x) | 0.50 GiB less (88.0%) |
| Seed 0, reactive capped at 128 MiB vs original MemoryOS | 10.7x | 9.9x | 8.4x | K=88: 38.4 vs 4.4 s (8.7x), 7.24% vs 0.85% (8.5x) | 0.04 GiB less (98.9%) |

Stall seconds and squeezed ticks per workload (controllers that lower limits):

| Run | Controller | web | etl | model | build | sandbox | parked | leaky | reader |
|---|---|---|---|---|---|---|---|---|---|
| original | reactive | 0.0 s / 0 | 20.0 s / 24 | 1.9 s / 3 | 24.1 s / 32 | 12.8 s / 16 | 0.0 s / 0 | 0.0 s / 0 | 0.6 s / 0 |
| original | memoryos | 0.0 s / 0 | 0.0 s / 0 | 0.6 s / 1 | 1.2 s / 2 | 2.3 s / 4 | 0.0 s / 0 | 0.0 s / 0 | 0.4 s / 0 |
| reactive_rate128 | reactive | 0.0 s / 0 | 16.7 s / 18 | 3.0 s / 7 | 16.3 s / 20 | 11.6 s / 18 | 0.0 s / 0 | 0.0 s / 0 | 0.5 s / 0 |
| seed100 | reactive | 0.0 s / 0 | 6.9 s / 6 | 1.6 s / 1 | 8.3 s / 14 | 6.4 s / 8 | 0.0 s / 0 | 0.0 s / 0 | 0.2 s / 0 |
| seed100 | memoryos | 0.0 s / 0 | 1.5 s / 3 | 0.0 s / 0 | 1.5 s / 2 | 3.5 s / 4 | 0.0 s / 0 | 0.0 s / 0 | 0.2 s / 0 |
| seed200 | reactive | 0.0 s / 0 | 10.6 s / 10 | 4.2 s / 7 | 13.8 s / 26 | 6.8 s / 9 | 0.0 s / 0 | 0.0 s / 0 | 0.4 s / 0 |
| seed200 | memoryos | 0.0 s / 0 | 1.3 s / 4 | 1.6 s / 2 | 2.2 s / 2 | 1.8 s / 3 | 0.0 s / 0 | 0.0 s / 0 | 0.4 s / 0 |

## B. Noise floor (A/A)

Three static runs share seed 0: the original static run and the two A/A runs. All three had 0.0 s stall, 0%
squeezed ticks and 0 GiB lowered, so A/A gives no noise floor for stall or reclaim (static is zero by construction);
memory in use was 1.68, 1.68 and 1.69 GiB. For latency, the A/A column is static#2 / static; the worst-pair column is
the largest ratio (either direction) between any two of the three static runs, and is used as the noise band.

| Workload | Op | Count (3 runs) | A/A p50 | A/A p95 | A/A p99 | Worst pair p50 | Worst pair p95 | Worst pair p99 |
|---|---|---|---|---|---|---|---|---|
| web | request | 123130/123808/124208 | 1.03 | 1.05 | 1.04 | 1.14 | 1.23 | 1.23 |
| etl | job | 13/13/13 | 0.97 | 1.01 | 1.05 | 1.09 | 1.01 | 1.11 |
| model | inference | 1719/1692/1666 | 1.01 | 1.01 | 1.02 | 1.01 | 1.01 | 1.02 |
| build | compile | 187/187/187 | 0.93 | 0.97 | 1.02 | 1.13 | 1.12 | 1.07 |
| sandbox | tool_run | 16/16/16 | 1.01 | 1.00 | 1.00 | 1.01 | 1.00 | 1.01 |
| parked | heartbeat | 180/180/180 | 0.99 | 1.00 | 1.01 | 1.06 | 1.11 | 1.04 |
| leaky | request | 713/713/713 | 1.08 | 1.20 | 1.40 | 1.11 | 1.20 | 1.40 |
| reader | read | 8127/8128/8138 | 1.03 | 1.15 | 1.14 | 1.03 | 1.15 | 1.14 |

The band is tight for etl, sandbox and model because their schedules are deterministic and they do not contend. It
measures repeatability of the static runs only; how much a controller's own result moves between runs is shown by the
seed repeats, and it is large (section A).

## C. Latency vs static, seed 0

Ratio of each controller's percentile to the static percentile, given as the range over the three seed-0 static
runs. `**` marks slower beyond the noise band (the whole range is above the worst-pair factor); "(faster)" marks
faster beyond it.

| Workload | Op | Reactive p50 | p95 | p99 | MemoryOS p50 | p95 | p99 | Reactive cap 128 p50 | p95 | p99 |
|---|---|---|---|---|---|---|---|---|---|---|
| web | request | 1.07 to 1.22 | 0.74 to 0.91 | 0.75 to 0.92 | 0.95 to 1.08 | 0.83 to 1.02 | 0.83 to 1.02 | 0.92 to 1.04 | 0.86 to 1.06 | 0.90 to 1.11 |
| etl | job | 8.98 to 9.81 ** | 8.38 to 8.50 ** | 7.55 to 8.35 ** | 0.94 to 1.03 | 0.94 to 0.95 (faster) | 0.95 to 1.05 | 10.63 to 11.62 ** | 9.74 to 9.87 ** | 8.83 to 9.77 ** |
| model | inference | 1.00 | 0.98 to 0.99 (faster) | 0.97 to 1.00 | 0.98 to 0.99 (faster) | 0.99 | 0.98 to 1.01 | 1.00 | 1.00 | 0.99 to 1.01 |
| build | compile | 0.97 to 1.10 | 1.00 to 1.12 | 19.93 to 21.24 ** | 1.01 to 1.15 | 0.95 to 1.07 | 0.90 to 0.95 | 0.86 to 0.98 | 0.92 to 1.03 | 3.20 to 3.41 ** |
| sandbox | tool_run | 1.16 to 1.17 ** | 1.37 ** | 1.35 to 1.36 ** | 1.03 to 1.04 ** | 1.00 ** | 1.00 to 1.01 | 1.19 to 1.20 ** | 1.27 ** | 1.28 to 1.29 ** |
| parked | heartbeat | 1.00 to 1.06 | 0.79 to 0.88 (faster) | 2.15 to 2.24 ** | 1.03 to 1.09 | 0.89 to 0.99 | 1.00 to 1.04 | 0.95 to 1.00 | 1.04 to 1.15 | 0.88 to 0.91 (faster) |
| leaky | request | 0.98 to 1.09 | 1.03 to 1.23 | 0.81 to 1.13 | 1.00 to 1.11 | 0.99 to 1.19 | 1.10 to 1.53 | 0.96 to 1.07 | 0.94 to 1.12 | 0.86 to 1.21 |
| reader | read | 2.26 to 2.33 ** | 7.31 to 8.40 ** | 8.36 to 9.51 ** | 1.45 to 1.50 ** | 3.99 to 4.58 ** | 8.05 to 9.14 ** | 2.25 to 2.33 ** | 5.39 to 6.20 ** | 8.37 to 9.52 ** |

The reactive build p99 of about 20x rests on 4 of 183 compiles that took 109 to 958 ms (static never exceeded 100 ms).

## D. Latency vs static, seeds 100 and 200

Each seed has one static run; `**` uses the seed-0 noise band. Seed-100 runs are short (4 to 5 ETL jobs, 9 tool runs).

| Workload | Op | S100 reactive p50 | p95 | p99 | S100 MemoryOS p50 | p95 | p99 | S200 reactive p50 | p95 | p99 | S200 MemoryOS p50 | p95 | p99 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| web | request | 0.76 (faster) | 1.06 | 1.13 | 0.76 (faster) | 1.01 | 1.10 | 1.14 | 0.81 | 0.75 (faster) | 1.15 ** | 0.78 (faster) | 0.73 (faster) |
| etl | job | 12.59 ** | 11.06 ** | 10.93 ** | 1.43 ** | 4.68 ** | 5.23 ** | 16.47 ** | 14.03 ** | 13.60 ** | 1.28 ** | 5.47 ** | 5.32 ** |
| model | inference | 1.00 | 1.01 ** | 1.03 ** | 0.99 (faster) | 1.00 | 1.02 | 0.99 (faster) | 0.99 | 0.99 | 0.99 | 0.99 (faster) | 0.99 |
| build | compile | 0.78 (faster) | 1.01 | 12.61 ** | 0.82 (faster) | 0.85 (faster) | 0.92 (faster) | 1.06 | 1.02 | 18.45 ** | 1.11 | 0.96 | 0.89 (faster) |
| sandbox | tool_run | 1.83 ** | 1.30 ** | 1.38 ** | 1.73 ** | 1.00 (faster) | 1.00 | 1.21 ** | 1.12 ** | 1.12 ** | 1.06 ** | 1.00 | 1.00 |
| parked | heartbeat | 0.86 (faster) | 0.80 (faster) | 0.72 (faster) | 0.94 (faster) | 0.89 (faster) | 1.04 | 1.22 ** | 0.90 | 0.87 (faster) | 1.28 ** | 0.94 | 0.96 |
| leaky | request | 0.76 (faster) | 0.77 (faster) | 0.76 | 0.77 (faster) | 0.80 (faster) | 0.88 | 1.04 | 0.83 (faster) | 0.64 (faster) | 1.02 | 0.89 | 0.67 (faster) |
| reader | read | 2.31 ** | 6.46 ** | 9.37 ** | 1.50 ** | 5.38 ** | 9.40 ** | 2.25 ** | 5.57 ** | 5.88 ** | 2.02 ** | 5.20 ** | 5.79 ** |

Raw ETL job and sandbox tool-run percentiles (ms):

| Run | ETL n | ETL p50 / p95 / p99 | Sandbox n | Sandbox p50 / p95 / p99 |
|---|---|---|---|---|
| seed100 static | 4 | 208.62 / 300.24 / 310.59 | 9 | 2144.33 / 5313.42 / 5401.23 |
| seed100 reactive | 4 | 2627.03 / 3321.55 / 3395.42 | 9 | 3934.57 / 6917.79 / 7453.12 |
| seed100 memoryos | 5 | 298.56 / 1406.63 / 1625.05 | 9 | 3702.62 / 5290.38 / 5380.85 |
| seed200 static | 6 | 190.44 / 251.52 / 265.13 | 9 | 4181.03 / 5746.54 / 5842.27 |
| seed200 reactive | 6 | 3137.04 / 3528.48 / 3604.93 | 9 | 5077.55 / 6411.95 / 6532.78 |
| seed200 memoryos | 6 | 242.97 / 1375.31 / 1409.77 | 9 | 4424.11 / 5751.86 / 5866.22 |

## E. Paired per-operation comparison (ETL jobs and sandbox tool runs)

With the same seed, the k-th ETL job and the k-th tool run have the same size and the same built-in sleep in every
run, so each operation is compared with the same operation under static (median of the static runs at seed 0). Among
the seed-0 static runs no ETL job differs from the median by more than 1.29x and no tool run by more than 1.02x.

| Seed | Controller | Workload | Ops compared | Median ratio | Max ratio | Ops over 1.2x | Ops over 2x | Per-op ratios |
|---|---|---|---|---|---|---|---|---|
| 0 | MemoryOS | etl | 13 | 0.96 | 1.30 | 2 | 0 | |
| 0 | MemoryOS | sandbox | 16 | 1.00 | 1.80 | 2 | 0 | 5th run 1.80, 14th run 1.41 |
| 0 | Reactive | etl | 12 | 9.94 | 14.92 | 12 | 12 | |
| 0 | Reactive | sandbox | 16 | 1.32 | 2.53 | 9 | 1 | |
| 0 | Reactive cap 128 | etl | 12 | 7.45 | 21.23 | 10 | 9 | |
| 0 | Reactive cap 128 | sandbox | 16 | 1.12 | 2.57 | 8 | 1 | |
| 100 | MemoryOS | etl | 4 | 1.26 | 8.83 | 2 | 1 | 0.95, 1.14, 1.39, 8.83 |
| 100 | MemoryOS | sandbox | 9 | 1.00 | 1.88 | 1 | 0 | 4th run 1.88 |
| 100 | Reactive | etl | 4 | 10.92 | 15.04 | 4 | 3 | 8.94, 1.43, 15.04, 12.91 |
| 100 | Reactive | sandbox | 9 | 1.03 | 2.02 | 3 | 1 | |
| 200 | MemoryOS | etl | 6 | 1.08 | 7.07 | 3 | 2 | 0.78, 0.62, 7.07, 6.50, 1.37, 0.66 |
| 200 | MemoryOS | sandbox | 9 | 1.00 | 1.46 | 1 | 0 | 3rd run 1.46 |
| 200 | Reactive | etl | 6 | 14.66 | 16.90 | 4 | 4 | 1.03, 16.39, 15.83, 16.90, 13.50, 0.54 |
| 200 | Reactive | sandbox | 9 | 1.12 | 1.74 | 2 | 0 | |

## F. Closed-loop forecast misses (MemoryOS, 2% budget)

Recomputed from `ticks.csv` (bound at tick t against the peak working set over t+1 and t+2, capped at the
allocation); the seed-0 count matches the summary exactly. Misses come in adjacent pairs because the two-tick windows
overlap, so the Wilson interval, which assumes independent checks, is if anything too narrow.

| Seed | Misses / checks | Miss rate | Wilson 95% |
|---|---|---|---|
| 0 (original) | 13 / 704 | 1.85% | 1.1 to 3.1% |
| 100 | 11 / 336 | 3.27% | 1.8 to 5.8% |
| 200 | 12 / 536 | 2.24% | 1.3 to 3.9% |
| Pooled | 36 / 1576 | 2.28% | 1.7 to 3.1% |

## G. Open-loop replay of static working-set traces (calibration)

`analyze.replay_calibration` run unchanged on every static trace. The trained model is a 0.90-quantile forecaster.
Calibrated rates are trained model, fixed window / adaptive (ACI).

| Static trace | Checks | Raw q90 miss (Wilson 95%) | Raw miss without build | 1% budget | 2% budget | 5% budget | 10% budget |
|---|---|---|---|---|---|---|---|
| original, seed 0 | 664 | 13.40% (11.0 to 16.2) | 40/581 = 6.9% | 0.30 / 0.60% | 0.60 / 0.75% | 2.11 / 2.26% | 3.77 / 4.37% |
| aa static, seed 0 | 664 | 13.55% (11.2 to 16.4) | 42/581 = 7.2% | 0.30 / 0.30% | 0.30 / 0.45% | 1.81 / 2.11% | 4.07 / 4.37% |
| aa static#2, seed 0 | 664 | 14.01% (11.6 to 16.9) | 44/581 = 7.6% | 0.30 / 0.30% | 0.30 / 0.45% | 1.96 / 2.56% | 4.52 / 4.82% |
| static, seed 100 | 296 | 19.93% (15.8 to 24.9) | 36/259 = 13.9% | **1.35 / 1.35%** | 1.35 / 1.35% | 1.69 / 2.36% | 4.73 / 4.39% |
| static, seed 200 | 496 | 12.50% (9.9 to 15.7) | 36/434 = 8.3% | **1.21 / 1.21%** | 1.61 / 1.61% | 2.82 / 3.02% | 5.04 / 5.04% |

Raw misses per workload are dominated by build (49, 48, 49 of 83 checks at seed 0; 23 of 37 at seed 100; 26 of 62 at
seed 200). Web (5), leaky (7) and reader (2) miss the same number of times in every trace; in the two traces checked tick by
tick (original static, seed-200 static) all of those misses fall in the first 7 ticks (program start-up). Bold: above the budget.

## H. The page-cache reader

Means over the last two thirds of each run. `active_file` is what the working-set estimate (anon + active_file) counts
of the page cache. This kernel has MGLRU enabled (`/sys/kernel/mm/lru_gen/enabled` = 0x0001).

| Run | Controller | File cache (MiB) | active_file (MiB) | anon (MiB) | Estimate (MiB) | Limit (MiB) | Read p95 vs static |
|---|---|---|---|---|---|---|---|
| every static run (5) | static | 420 | 0 | 52 | 52 | 768 | 1.00 |
| original | reactive | 74 | 15 | 52 | 67 | 128 | 7.31 to 8.40 |
| original | memoryos | 91 | 23 | 52 | 75 | 145 | 3.99 to 4.58 |
| reactive_rate128 | reactive | 74 | 17 | 52 | 69 | 128 | 5.39 to 6.20 |
| seed100 | memoryos | 113 | 27 | 52 | 79 | 167 | 5.38 |
| seed100 | reactive | 74 | 12 | 52 | 64 | 128 | 6.46 |
| seed200 | memoryos | 82 | 30 | 52 | 82 | 136 | 5.20 |
| seed200 | reactive | 74 | 12 | 52 | 64 | 128 | 5.57 |

The reader writes a 420 MiB file, then reads 1 MiB chunks about 45 times a second, 90% of them from a 252 MiB hot
region. Under static, all of it
stays cached but `active_file` is 0 MiB for the whole run, so the estimate is the 52 MiB of anonymous memory.

## Verdicts

**C1 (same reclaim, about 13x less stall, about 10x fewer squeezed ticks): weakened.** The direction holds at all
three seeds and survives the fairness check: capped at 128 MiB per tick, the reactive balloon lowered limits by
3.66 GiB (MemoryOS 3.62) and still stalled 48.1 s against 4.5 s (10.7x) with 8.12% against 0.97% squeezed ticks.
The size does not replicate: at seeds 100 and 200 the stall ratio was 3.5x and 4.9x and the squeezed ratio 3.1x and
4.5x, and MemoryOS lowered limits by 0.50 to 0.56 GiB less than the reactive balloon (86 to 88% of it), not 5% less.
Also, the runs lasted 88 to 198 s with 2.0 s ticks, not 300 s with 3.3 s ticks, and real memory in use fell by only
0.28 to 0.30 GiB under either controller; most of the 3.5 to 4.2 GiB of lowered limits was memory the programs never
used.

**C2 (no OOM kill under either controller): weakened.** The summaries' "0 OOM kills" is an artifact. Docker recorded
an OOM kill of the sandbox container (exit 137) at the end of every run I could check, 11 of 11, including both
static A/A runs and the original reactive and MemoryOS runs, and the original static run stops at the same point.
`run_lab.py` skips containers it can no longer read when it counts OOM kills, so these never appear. The kill happens
at the same seeded tool run under static, so neither controller caused it. But the controllers only write
`memory.high`, which never invokes the OOM killer, so "no controller-caused OOM kill" holds by construction and says
nothing about OOM safety with a real balloon.

**C3 (reactive slowed ETL p95 about 8.5x, build p99 about 20x, sandbox about 1.4x; MemoryOS within about 5% of
static): weakened.** The reactive half replicates and is beyond the noise floor at every seed: ETL p95 8.4 to 8.5x
(seed 0), 11.1x (seed 100), 14.0x (seed 200), 9.7 to 9.9x with the 128 MiB cap; sandbox p95 1.37x, 1.30x, 1.12x, 1.27x;
build p99 about 20x, 12.6x, 18.5x, but only 3.2 to 3.4x with the cap, and it rests on a handful of compiles (4 of 183
at seed 0). The MemoryOS half holds only at seed 0 and only for percentiles: at seeds 100 and 200 MemoryOS slowed ETL
p95 4.7x and 5.5x (one job 8.8x at seed 100, two jobs 7.1x and 6.5x at seed 200), with matching stall on the ETL
container, and sandbox p50 was 1.73x at seed 100. Even at seed 0, two of 16 sandbox tool runs were 1.80x and 1.41x
slower than the same runs under static (static repeats differ by at most 1.02x).

**C4 (MemoryOS slowed the page-cache reader, read p95 about 4.1x, because only active page cache counts): holds
with caveats.** The slowdown is beyond noise at every seed: p95 3.99 to 4.58x at seed 0, 5.38x and 5.20x at seeds 100
and 200 (somewhat worse than reported). The data fit the stated cause: under static the reader keeps 420 MiB cached
and re-reads 252 MiB of it, yet `active_file` stays at 0 MiB, so the estimate is 52 MiB and MemoryOS sets limits of
136 to 167 MiB, leaving 82 to 113 MiB cached. The cause is inferred, not isolated by a run that counts all page
cache. The reactive balloon, which uses the same estimate, hurts the reader as much or more.

**C5 (closed-loop miss rate 1.85% against a 2% budget): weakened.** The seed-0 figure recomputes exactly from the
original ticks (13/704; MemoryOS was not rerun at seed 0), but the new seeds gave 3.27% (11/336) and 2.24% (12/536). Pooled over three seeds it is 2.28% (36/1576, Wilson 1.7 to
3.1%): about on budget, not reliably under it. Runs were 44 to 90 ticks of 2.0 s, far shorter than the 240-score
calibration window, and misses are scored against a working set that MemoryOS's own limits shape.

**C6 (calibrated bounds at or below every budget; raw forecast 13.4% at nominal 10%): weakened.** The raw
miscalibration replicates on all five static traces (12.5% to 19.9%), but it is mostly one workload: without build
the raw rate is 6.9% to 8.3% on four traces and 13.9% on the short seed-100 trace. The calibrated bounds held the 2%,
5% and 10% budgets on all five traces and were conservative there (for example 3.8 to 5.0% at a 10% budget). They did
not hold the 1% budget on either new seed: 1.35% (4/296) at seed 100 and 1.21% (6/496) at seed 200, both fixed and
adaptive, although the intervals include 1%.

## Not tested here

- The Senpai-style `pressure_feedback` baseline in `engine/baselines.py`, a stronger comparison than the reactive
  balloon, was not run.
- Three seeds, one run each per controller, all cut short by the sandbox OOM kill. Seed-100 runs saw 4 to 5 ETL
  jobs and 9 tool runs, so their tail percentiles rest on one or two operations.
- No run with the sandbox's allocation raised so that runs reach 300 s.

## Reproduce

```
python validation/cgroup_lab/run_lab.py --controllers static,static --duration 300 --out docs/validation/cgroup-lab/repeats/aa_static
python validation/cgroup_lab/run_lab.py --controllers reactive_balloon,memoryos --seed-offset 100 --duration 300 --out docs/validation/cgroup-lab/repeats/seed100
python validation/cgroup_lab/run_lab.py --controllers reactive_balloon --inflate-rate 128 --duration 300 --out docs/validation/cgroup-lab/repeats/reactive_rate128
python validation/cgroup_lab/run_lab.py --controllers static --seed-offset 100 --duration 300 --out docs/validation/cgroup-lab/repeats/static_seed100
python validation/cgroup_lab/run_lab.py --controllers static,reactive_balloon,memoryos --seed-offset 200 --duration 300 --out docs/validation/cgroup-lab/repeats/seed200
python docs/validation/cgroup-lab/repeats/analysis/tables.py      # sections A to D and H
python docs/validation/cgroup-lab/repeats/analysis/paired.py      # section E
python docs/validation/cgroup-lab/repeats/analysis/replay_c6.py out.json   # section G
```

`analysis/docker_oom_events.txt` holds the Docker `oom` and `die` events; `analysis/run_logs.txt` the runner output.
