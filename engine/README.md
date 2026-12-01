# MemoryOS engine: the digital twin

`engine/` is pure Python with numpy (and scikit-learn for forecasting). It has no
Django imports, so it can be tested, benchmarked and run offline on its own.
This file covers the digital twin: workloads, simulator, baselines, metrics,
policy CI (replay) and density search. The forecaster, conformal layer and
MemoryOS strategy are described in their own modules.

Every number below is a **modelling assumption**, chosen to be plausible for
Firecracker microVMs on a Linux/KVM host. None of them is a measurement. They
exist so strategies can be compared on identical, reproducible conditions; they
do not predict absolute numbers on a real host.

## Units and time

* Memory is in MiB. One tick is 10 seconds (`catalog.TICK_SECONDS`), so 360
  ticks are one hour and 8640 ticks one day.
* `HISTORY_TICKS = 36`: a strategy sees the last 6 minutes of working-set estimates.
* All randomness comes from numpy Generators seeded by the caller. Same inputs
  and seeds give bit-identical outputs.

## What the twin models

For each VM, per tick, the twin knows the guest's true working set `d` (the
memory it needs right now) and the limit `L` the host enforces through the
balloon. A strategy only ever sees a noisy estimate of `d`, never the future.

### Workloads (`workloads.py`)

`generate_demand(family, allocated_mib, ticks, rng)` returns the working set,
clipped to `[32, 0.97 * allocated]`. Shapes as fractions of the allocation:

| Family | Shape |
|---|---|
| `web` | base 0.25 to 0.45, sine cycle (period 360 to 1440 ticks, amplitude 0.08 to 0.18), AR(1) noise (sd 0.02, phi 0.9), traffic bursts about 1 per 300 ticks adding 0.10 to 0.25 and decaying over 10 to 30 ticks |
| `batch` | idle 0.08 to 0.15; jobs after geometric gaps (mean 120 ticks) ramp to 0.60 to 0.90 over 2 to 6 ticks, hold 30 to 200 ticks, drop back; noise sd 0.01 |
| `ml_inference` | base 0.30 to 0.50, AR(1) noise (sd 0.01); model loads about 1 per 400 ticks add 0.20 to 0.40 for 60 to 300 ticks |
| `ci_build` | sawtooth: ramp from about 0.10 to 0.60 to 0.85 over 40 to 90 ticks, drop, gap 5 to 40 ticks; random start offset |
| `agent_sandbox` | idle 0.05 to 0.12; tool runs at a per-VM rate of 1/200 to 1/60 per tick jump within one tick by a Pareto amount (minimum 0.15, tail index 1.5, capped at 0.60) and last 3 to 20 ticks |
| `idle` | 0.03 to 0.08 with tiny noise; rare blips (about 1 per 1000 ticks) of 0.02 to 0.06 |
| `leaky` | starts at 0.20 to 0.35, grows 0.05 to 0.20 per hour, restarts on reaching 0.85 to 0.95 |

`SCENARIO_MIXES` sets, per scenario, family weights, allocation sizes (from
1024, 2048, 4096 and 8192 MiB) and the latency-critical share (15% of `web`
and `ml_inference` VMs). The `drifting` scenario also applies a regime shift:
at a tick drawn from [90, 900) each VM's demand is multiplied by 1.3 to 1.8 and
clipped again. Pass `scenario=` to `demand_matrix` for the shift to apply.

Stability guarantees:

* `generate_demand` is prefix stable in time: random numbers are drawn in
  fixed blocks of 256 ticks, the AR(1) filter works in fixed 64-tick chunks,
  and event sequences use a fixed number of draws per event. Asking for more
  ticks only appends.
* `make_fleet(scenario, n, seed)`: VM i depends only on `(scenario, seed, i)`.
* `demand_matrix(specs, ticks, seed, start_tick=0, scenario=None)`: column i
  depends only on `(seed, i, spec)`, and windows agree exactly with the full
  run. The twin generates from tick 0 and slices, so the cost grows with
  `start_tick` (about 0.5 ms per VM per 1000 ticks).

### Simulator (`simulator.py`)

`simulate(specs, demand, strategy, host, ...)` steps through the ticks. Per
tick, vectorised over VMs:

1. **Residency.** For enforcing strategies `resident = min(d, L)`, the
   shortfall is `max(0, d - L)`, and a VM is squeezed when `d > L + 1 MiB`.
   Non-enforcing strategies (free page reporting) are never squeezed:
   `resident = d`.
2. **Host.** `used = sum(resident)`, `overflow = max(0, used - capacity)`,
   `overflow_ratio = overflow / capacity`. Any overflow counts a host overflow tick.
3. **Latency** per VM:
   `base_i * lognormal(0, latency_noise_sigma) * (1 + squeeze_latency_factor * shortfall / d) * (1 + overflow_latency_factor * overflow_ratio)`,
   where `base_i` is drawn once per VM as `base_latency_ms * lognormal(0, 0.2)`.
   Every VM-tick latency goes into `latency_samples` for percentiles.
4. **Deflate-on-OOM and OOM.** By default (`deflate_on_oom = True`, the setting
   Firecracker recommends for overcommitted hosts) a guest whose shortfall is
   above `guest_oom_threshold` does not lose a process: its balloon driver gives
   memory back. The twin counts an **emergency deflate**, charges the stall
   to that tick's latency, and sets the VM's next limit to cover its working
   set, bypassing rate limits and the capacity allocator. On an overcommitted
   host that returned memory can overflow the host, which is the real risk of
   overcommit. With `deflate_on_oom = False`, a guest OOM kill is counted when
   `shortfall / d > guest_oom_threshold`;
   that VM then cannot be counted again for 30 ticks (`OOM_COOLDOWN_TICKS`).
   A host OOM kill is counted when `overflow_ratio > host_oom_threshold`, with
   the same 30-tick cooldown. `GUEST_OOM_GRACE_TICKS` (default 0) can require
   the shortfall to persist for more ticks before a guest kill; see Limitations.
5. **Guest page cache.** Each tick the cache grows by `page_cache_growth`
   of the allocation toward `page_cache_fill` (0.5) of the memory the guest can
   see but is not using, and is evicted at once when the working set or the
   balloon needs the room. Resident memory is working set plus cache, so a
   balloon reclaims cache cheaply while free page reporting, which only learns
   about pages the guest freed, counts the cache as held.
6. **Host pressure** (0 to 100, read like PSI "some avg10"):
   `min(100, 100 * (overflow_ratio / 0.10) * 0.7 + 100 * mean(shortfall / d))`.
   An overflow of 10% of capacity alone gives 70; the mean relative shortfall
   across VMs adds the rest.
6. **Observation.** `demand_estimate = max(0, d * (1 + N(0, wss_noise)))`
   (DAMON or idle page tracking error), up to 36 ticks of history, and for
   squeezed VMs `shortfall_mib = max(0, estimate - L)`.
7. **Actuation.** `strategy.decide(obs)` returns targets. They are clipped to
   `[min_mib, allocated]`, then rate limited: a limit falls by at most
   `inflate_rate_mib` and rises by at most `deflate_rate_mib` per tick (the
   balloon inflates slowly and deflates fast). Non-finite targets mean "hold".
8. **Capacity allocator** (enforcing strategies, `host.enforce_capacity`): if
   the next limits sum above capacity, every limit's part above its minimum is
   scaled by one common factor so the sum equals capacity; if the minimums
   alone do not fit, every VM gets its minimum. This is emergency reclaim and
   is not rate limited. It also applies to the initial limits.

All simulator noise (base latency, latency noise, estimate noise) is drawn up
front from `rng_seed`, independent of the strategy. Strategies compared with
the same demand and seed see the same noise (common random numbers), so the
differences are caused by the policies. `rng_seed` may be an int or a list of
non-negative ints such as `[seed, start_tick]` (a good per-chunk seed for a
live twin); None is rejected because it would not be
reproducible, and a negative int (for example a Python `hash()`) is mapped
into `[0, 2**64)`.

Input checks (all raise `ValueError` with a plain message): demand must be
`(ticks, n)`, finite and non-negative (fill telemetry gaps before replaying);
`initial_limits` must have one entry per VM and `initial_history` must have
`n` columns and finite values. When a VM is added to or removed from a live
host, pass `initial_limits=None` and `initial_history=None` to start that fleet
fresh. A non-finite entry in `initial_limits` (a JSON null) starts that VM at
its allocation. The history a strategy sees is a read-only view.

`committed_mib` is the sum of limits in force for enforcing strategies, and the
sum of the current decision's clipped targets for non-enforcing ones (host
bookkeeping). `reclaimed_mib = sum(allocated) - committed_mib`.

Resuming a live twin: call `prepare_strategy(strategy, specs, host, state)`
(reset plus `set_state`), then `simulate(..., start_tick=..., initial_limits=...,
initial_history=..., resume=True)`. The result carries `final_limits`,
`strategy_state` and an extra attribute `final_history` (last 36 estimates)
to feed into the next call. With `resume=False` (default) simulate calls
`strategy.reset(specs, host)` itself.

### Host constants (`types.HostConfig` defaults)

| Constant | Default | Meaning |
|---|---|---|
| `capacity_mib` | (required) | memory available to VMs after the host reserve |
| `inflate_rate_mib` | 512 | most a balloon can reclaim from one VM per tick |
| `deflate_rate_mib` | 4096 | most a balloon can return to one VM per tick |
| `base_latency_ms` | 20 | median request latency of an unconstrained VM |
| `latency_noise_sigma` | 0.25 | lognormal sigma of per-request noise |
| `squeeze_latency_factor` | 4.0 | latency multiplier per unit of shortfall ratio |
| `overflow_latency_factor` | 8.0 | latency multiplier per unit of host overflow ratio |
| `guest_oom_threshold` | 0.20 | shortfall / demand above this kills a guest process |
| `host_oom_threshold` | 0.05 | overflow / capacity above this triggers the host OOM killer |
| `wss_noise` | 0.02 | relative error of the working-set estimate |
| `enforce_capacity` | True | run the capacity allocator |

Simulator constants: `SQUEEZE_TOLERANCE_MIB = 1`, `OOM_COOLDOWN_TICKS = 30`,
`GUEST_OOM_GRACE_TICKS = 0`, `BASE_LATENCY_SIGMA = 0.2`, pressure scale 0.10
and weight 0.7.

## Strategies

A strategy subclasses `engine.types.Strategy`, sets `name` (a key of
`catalog.STRATEGIES`) and implements `decide(obs) -> Decision`. Optional:
`reset(specs, host)`, `get_state()` / `set_state(state)` (JSON-serialisable,
for resuming), `miss_stats()` (forecast misses and checks), and
`enforces_limits = False` for host-bookkeeping strategies. Build any of them
with `engine.strategies.build_strategy(name, ...)`.

Baselines (`baselines.py`, defaults in `BASELINE_DEFAULTS`):

* `static`: every VM keeps its allocation.
* `reactive_balloon` (headroom 0.25, deflate_trigger 0.90): target is
  `estimate * 1.25`; inflate only when that is below 95% of the limit
  (hysteresis); deflate as soon as the estimate passes 90% of the limit.
  Latency-critical VMs keep their allocation.
* `free_page_reporting` (report_delay_ticks 6): not enforced. The host books
  each VM at the peak of its last 6 estimates plus 5%.
* `pressure_feedback` (step 128 MiB, backoff 1.5, cooldown 12 ticks): Senpai
  style. Probe down by 128 MiB per tick (never below `1.02 * estimate`); when
  squeezed, raise by `1.5 * (shortfall + 128)` and pause for 12 ticks.
  Latency-critical VMs keep their allocation.

## Metrics (`metrics.py`)

`summarize(result, capacity_mib=..., static_p99_ms=..., static_peak_committed_mib=...)`
returns exactly the fields of `benchmarks.BenchmarkResult` (without
`timeseries`): `strategy, mean_reclaimed_mib, peak_committed_mib,
effective_density, density_gain_pct, p99_latency_ms, p99_inflation_pct,
oom_kills, squeeze_rate, host_overflow_ticks, forecast_miss_rate, slo_met`.

* `effective_density = n_vms * capacity / peak_committed`, and
  `density_gain_pct` compares it with static allocation.
* The peak skips the cold-start ramp of runs that start at tick 0
  (`min(36, ticks // 4)` ticks), because every limit starts at its allocation
  and the balloon needs a few ticks to come down. Without this, every
  enforcing strategy would report static's peak. The mean reclaimed memory
  still includes the ramp.
* `squeeze_rate` is the fraction of VM-ticks with demand above the limit.
* `slo_met` means no OOM kills, no host overflow ticks and p99 latency within
  the latency budget (default 5%) of the reference.

The latency and density reference is `static_reference()`: static allocation
on the same demand and noise, on `reference_host()`, which is the same host
with `enforce_capacity=False` and capacity raised to at least the sum of
allocations. So the reference is never squeezed and never overflows: it is
what tenants see with their full allocation on an uncongested host. (Keeping
the real capacity would let an overcommitted host add overflow latency to the
reference itself; on 90 web_mix VMs on 64 GiB that inflated the reference p99
from 42 ms to 165 ms and hid the candidate's real latency cost.)
`run_comparison()` runs static first, gives every strategy the same demand and
noise seed, and adds a `timeseries` (from `downsample()`, at most 240 buckets)
to every row. `p99_latency_ms` is 0.0 when there are no samples (zero ticks or
zero VMs), so summaries stay valid JSON.

## Policy CI (`replay.py`)

`certify(specs, recorded_demand, host, candidate_factory, baseline_factory,
risk_budget=..., latency_budget_pct=..., seed=...)` replays three scenarios:

* `recorded`: the host's recorded demand.
* `synchronized_burst`: every VM jumps by 35% of its allocation at the same
  tick for 6 ticks (clipped to 0.97 of the allocation).
* `drift`: demand grows by 15% of its level per hour, linearly.

Gates: no OOM kills in any scenario; no host overflow on recorded demand;
recorded p99 inflation within the latency
budget; recorded squeeze rate within `max(risk_budget, 0.002)`; recorded
forecast miss rate within `risk_budget * 1.5 + 0.005` when the candidate
forecasts; and two information gates (never fail certification): the
number of emergency deflates on recorded demand (the squeeze-rate and latency
gates bound their cost) and reclaimed memory compared with the baseline. Each gate is `{name, passed, detail, required}`.
`risk_budget` is a fraction (0.02 means 2%); a value outside `[0, 1)` raises
`ValueError`, so passing a percent by mistake cannot loosen the gates.

## Density (`density.py`)

`max_density(scenario, strategy_factory, capacity_mib, seed, ticks)` finds the
largest prefix fleet that meets the SLO by binary search between `n_low` and
`n_high`. It assumes that meeting the SLO with N VMs implies meeting it with
fewer. That holds in expectation but not for every seed, so treat the answer
as an estimate. For `static` the answer is exact: the largest N whose total
allocation fits.

## Limitations

These are known simplifications. They matter when reading results.

* **Page cache is simplified**: one fill fraction and growth rate for every
  workload, and evicting cache is free of latency. Real cache refaults cost
  some I/O.
* **Demand is exogenous.** A squeezed or OOM-killed guest does not reduce its
  demand or slow down; the twin only counts the damage.
* **The working-set estimate sees true demand**, even for a squeezed guest
  (real estimators under-read when the guest is constrained).
* **Deflate-on-OOM is instant.** The guest gets its memory back within the
  tick in which it ran short. Real deflation takes longer under heavy load, so
  the twin may understate the stall.
* **The capacity allocator is instant** and not rate limited.
* **Latency is synthetic**: a lognormal per-request model with multiplicative
  penalties. It ranks strategies; it does not predict a real service's p99.
* **Resuming in chunks is not identical to one long run**: simulator noise is
  drawn per call from `rng_seed`, and OOM cooldowns are not carried over.
* **Host memory is modelled as limits, not touched pages.** Static is charged
  its full allocation and a balloon limit counts as freed host memory
  (`reclaimed_mib = sum(allocated) - committed_mib`). Firecracker (and QEMU
  without preallocation) backs only pages a guest has touched, so on such hosts
  static costs less and ballooning untouched memory saves nothing
  (`docs/validation/firecracker-results.md`). A lazy-static baseline is planned.
* No NUMA, huge pages, swap, KSM, memory bandwidth or CPU contention.
