# How far the control plane scales

Measured by `python manage.py measure_scale` on 2026-12-02. The raw numbers are in [scale.json](scale.json).

## The honest claim

These are control-plane throughput numbers on simulated telemetry. They show how fast MemoryOS decides and how many agent reports one Console process can store; they say nothing about how much memory MemoryOS saves. Storage is the limit, not the algorithm. Memory savings at equal work on real Firecracker hosts are unproven.

## Headline numbers

- In one Python process limited to one thread, MemoryOS decides for 50,000 simulated VMs in 390.0 ms per 10-second tick (3.90% of the interval).
- One Console process on SQLite stores about 3,541 VM reports a second. At one report per VM every 10 seconds that is about 35,410 VMs with the process fully busy (an estimate from the measured per-report time, before headroom).
- The twin replays 1 simulated hour of a 1,000-VM host in 4.9 s, about 740 times real time.

## Engine: one decision per 10-second tick

MemoryOSStrategy.decide alone, measured after 260 ticks, when every VM's residual window is full (warm). Forecaster: Quantile gradient-boosted forecaster.

| VMs | Median ms per tick | p95 ms | Microseconds per VM | Share of the 10 s tick | Residual scores per VM |
|---:|---:|---:|---:|---:|---:|
| 100 | 1.29 | 1.31 | 12.95 | 0.01% | 240 of 240 |
| 1,000 | 13.91 | 14.28 | 13.91 | 0.14% | 240 of 240 |
| 10,000 | 78.59 | 79.72 | 7.86 | 0.79% | 240 of 240 |
| 50,000 | 390.01 | 395.03 | 7.80 | 3.90% | 240 of 240 |

## Console ingest: one agent report

controller_step_from_ingest per report, the median of the last 15 of 260 closed-loop reports per host, on a scratch SQLite database (journal mode wal, IMMEDIATE transactions). HTTP and authentication are not included.

| VMs per report | Median ms | p95 ms | Host reports per second | VM reports per second | Controller state KiB |
|---:|---:|---:|---:|---:|---:|
| 4 | 3.0 | 3.4 | 330 | 1,320 | 22.5 |
| 32 | 9.0 | 10.4 | 110.9 | 3,550 | 176.8 |
| 128 | 33.7 | 36.3 | 29.7 | 3,800 | 706.1 |
| 512 | 144.6 | 189.2 | 6.9 | 3,541 | 2,821.7 |

In a 512-VM report the controller decision itself took 7.1 ms of 144.6 ms (5%). The rest is storage and bookkeeping: the controller state kept as JSON, the telemetry inserts and the per-VM updates. That is where the next speedups are (compact binary state, bulk updates, PostgreSQL with several workers). Those are plans, not measurements.

## Twin speed

engine.simulator.simulate ran 360 ticks (1 simulated hour) of a 1,000-VM host in 4.86 s, with decisions and per-VM series recorded. Generating the demand took another 0.05 s. Through the Console, advancing a twin host is slower because every tick's telemetry is written to the database.

## Caveats

- All telemetry is simulated (the mixed_fleet scenario in engine/workloads.py). No real host, guest or Firecracker VM took part in this measurement.
- Engine times are MemoryOSStrategy.decide alone, the median of the last ticks of each run, measured after 260 ticks, when every VM's residual window is full (warm). They exclude telemetry collection, the database and the network.
- Ingest times are fleet.twin_service.controller_step_from_ingest per report, called directly in one Python process on a scratch SQLite file (WAL, IMMEDIATE transactions). They exclude HTTP parsing, agent-key checks and rate limits.
- At 512 VMs per report, the controller decision took 7.1 ms of a 144.6 ms report (5%). The rest is storage and bookkeeping: checking the report, loading and saving the controller state as JSON, and writing telemetry and limits to the database.
- SQLite allows one writer at a time. With WAL, busy_timeout and IMMEDIATE transactions, a second process waits for the lock instead of failing with 'database is locked', but more processes do not add write throughput. This command measures one process; PostgreSQL and several workers were not measured.
- On real hardware, Runs C and D used 24.9% less host memory, but the guests MemoryOS managed did only about 29% of the work. Run E is invalid. The host never ran short of memory in any real run.
- One run on one machine while other programs were running; the load averages are recorded. Expect differences of several percent between runs.

## Machine and method

- Machine: Apple M4 Pro, 14 cores, 24 GiB RAM, macOS 27.0.1 (arm64).
- Software: Python 3.11.9, numpy 2.4.6, scikit-learn 1.9.1, Django 5.2.19, SQLite 3.45.1.
- Thread pools (numpy, scikit-learn): limited to 1 (openmp: 1). Pass `--threads 0` to use every core; large fleets then decide faster in wall time but use several cores.
- Load average at start and end: [11.6, 18.2, 11.68] and [6.07, 12.89, 10.57].
- Whole run: 153.4 s. Seed 7.
- Reproduce with `python manage.py measure_scale` (add `--help` for the sizes and tick counts). It never opens the configured database.
