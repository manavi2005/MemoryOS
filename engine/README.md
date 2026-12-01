# MemoryOS engine: the digital twin

`engine/` is pure Python with numpy (and scikit-learn for forecasting). It has no
Django imports, so it can be tested, benchmarked and run offline on its own.
This file covers the digital twin: workloads, simulator, baselines, metrics,
policy CI (replay) and density search, plus the reclaim rules of the MemoryOS
strategy. The forecaster and conformal layer are described in their own modules.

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
6. **Lazy backing** (only with `host.lazy_backing`): the host memory backing each
   VM is updated from resident memory; see [Lazy host backing](#lazy-host-backing).
7. **Host pressure** (0 to 100, read like PSI "some avg10"):
   `min(100, 100 * (overflow_ratio / 0.10) * 0.7 + 100 * mean(shortfall / d))`.
   An overflow of 10% of capacity alone gives 70; the mean relative shortfall
   across VMs adds the rest.
8. **Observation.** `demand_estimate = max(0, d * (1 + N(0, wss_noise)))`
   (DAMON or idle page tracking error), up to 36 ticks of history, and for
   squeezed VMs `shortfall_mib = max(0, estimate - L)`. `available_mib =
   max(0, visible - min(estimate, visible))`, where `visible` is the limit in
   force (the demand during a deflate-on-OOM tick, the allocation for
   non-enforcing strategies), so the controller's free-memory reading carries the
   estimate's noise; `SimResult.available_mib` keeps the true value, `visible`
   minus the working set held. With `host.lazy_backing`,
   `backed_mib` is each VM's backed memory plus `host.backed_overhead_mib`, the way
   Firecracker's VmRSS includes the VMM process itself; otherwise it is None.
9. **Actuation.** `strategy.decide(obs)` returns targets. They are clipped to
   `[min_mib, allocated]`, then rate limited: a limit falls by at most
   `inflate_rate_mib` and rises by at most `deflate_rate_mib` per tick (the
   balloon inflates slowly and deflates fast). Non-finite targets mean "hold".
10. **Capacity allocator** (enforcing strategies, `host.enforce_capacity`): if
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

### Lazy host backing

`HostConfig.lazy_backing` (off by default, so earlier results are unchanged)
makes the twin track, per VM, the guest memory the host has backed, the way
Firecracker does: the host backs a page the first time the guest touches it and
keeps it backed until the balloon takes it. Every `simulate()` call starts from a
fresh boot, with nothing backed; backing is not carried across resumed chunks.
Each tick, per VM:

```
backed = max(min(max(previous, resident), visible), resident)
```

`resident` is working set plus page cache. `visible` is the memory the guest can
see: the limit in force for balloon strategies (the guest's working set when it
deflates its balloon on OOM that tick), and the bookkeeping limit for free page
reporting, whose reported pages the host also takes back. So backing follows the
most the guest has held, a limit lowered below the backed memory takes the backing
down to the limit, and backing never drops below what the guest holds now. Static's
limit is its allocation, so its backed memory is the running maximum of its
resident memory: the lazy-static cost.

The model is pessimistic for ballooning: an inflating balloon is assumed to take
never-backed free pages first, so lowering a limit that is still above everything
the guest ever touched frees no host memory at all. A Linux guest tends to hand
the balloon recently freed (backed) pages first, so on a real host backing falls
sooner after an inflation. For the same reason the MemoryOS backed-memory cap
(below) is weaker in the twin than on a real host: here it slows the descent of a
limit over never-backed memory but does not stop it.

What it reports:

* `Observation.backed_mib` (n,): backed memory plus `backed_overhead_mib` (default
  32 MiB, the VMM process itself; Firecracker's VmRSS includes about 30 MiB of
  fixed overhead). On a live host it is the agent's Firecracker RSS per VM, NaN
  where unknown; None when the hypervisor reports nothing (and always None in the
  twin with `lazy_backing` off).
* `SimResult.backed_mib` (ticks,): backed memory summed over VMs, without the
  per-VM overhead; `SimResult.vm_backed_mib` (ticks, n) per VM when
  `record_vm_series` is on. Both are None with `lazy_backing` off.
* `mean_backed_mib` and `peak_backed_mib` in the summary (see [Metrics](#metrics-metricspy)).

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
| `deflate_on_oom` | True | a guest about to OOM takes memory back from its balloon instead of losing a process |
| `page_cache_fill` | 0.5 | page cache fills this fraction of memory the guest can see but is not using |
| `page_cache_growth` | 0.01 | page cache growth per tick, as a fraction of the allocation |
| `lazy_backing` | False | track the host memory backing each VM and report it (`Observation.backed_mib`, `SimResult.backed_mib`) |
| `backed_overhead_mib` | 32 | fixed host memory per VM added to `Observation.backed_mib` (the VMM process) |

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

### MemoryOS strategy: reclaim rules (`memoryos_strategy.py`)

`MemoryOSStrategy` forecasts each VM's peak working set over the next 2 ticks
(20 seconds), calibrates that forecast to the risk budget with adaptive conformal
inference, and turns the bound into a balloon limit. Its other defaults:
`risk_budget=0.02`, `headroom_pct=10`, `min_vm_mib=256`, `max_step_mib=128`,
`backoff_ticks=6`, latency-critical VMs protected. Four parameters control how
it takes memory:

| Parameter | Default | Rule |
|---|---|---|
| `inflate_dwell_ticks` | 3 | a lower target must persist for this many decisions in a row before the limit falls (3 ticks is 30 seconds). 1 lowers at once |
| `min_reclaim_mib` | 64 | deadband: a target less than this far below the limit holds the limit. Raising is never delayed. Also the margin above `min_guest_free_mib` at which reclaim stops |
| `backed_overhead_mib` | 32 | fixed host memory in `Observation.backed_mib` that is not guest memory (about 30 MiB for Firecracker), subtracted before the backed-memory cap |
| `min_guest_free_mib` | 128 | memory each guest keeps available (Linux MemAvailable, page cache included) where `Observation.available_mib` reports it. Below it the guest gets memory back; reclaim stops `min_reclaim_mib` above it. Finite and >= 0 |

Each decision, per VM, in this order (`limit` is the limit in force, `estimate`
the working-set estimate, `available` the guest's `Observation.available_mib`):

1. **Bound.** `target = min(max(upper * (1 + headroom_pct / 100), floor), allocated)`,
   where `upper` is the calibrated bound and `floor = min(max(min_vm_mib, VM
   minimum), allocated)`.
2. **Back-off.** For `backoff_ticks` ticks after a squeeze the target is at least
   the limit, and for a VM squeezed this tick at least
   `max(estimate, limit + shortfall) * (1 + headroom_pct / 100)`.
3. **Backed-memory cap.** Where `Observation.backed_mib` is given and finite:
   `reclaimable = max(0, max(backed_mib, 0) - backed_overhead_mib - estimate)` and
   `target = max(target, limit - reclaimable)`. One decision never lowers a limit
   by more than the memory the host has backed and the guest is not using (page
   cache counts as not in use). Where `backed_mib` is None or NaN there is no cap;
   in the twin the cap is therefore active only with `host.lazy_backing` on.
4. **Guest free-memory floor, with a deadband.** Where `available` is given and
   finite (a negative value counts as 0):
   * `available < min_guest_free_mib`: `target = max(target, limit + (min_guest_free_mib - available))`.
     The guest gets the difference back: the target is a rise, so the next step
     applies it at once and clears the VM's streak.
   * otherwise, with `spare = available - (min_guest_free_mib + min_reclaim_mib)`:
     `target = max(target, min(limit, limit - spare))`. One decision never lowers
     a limit by more than would leave the guest `min_guest_free_mib +
     min_reclaim_mib` available (192 MiB with the defaults), and a guest with
     128 to 192 MiB available is held. Without the deadband the controller
     reclaimed guests to exactly 128 MiB, so the next 1 MiB rise in the working
     set put them below the floor, which on a live host also counts as a squeeze
     and starts a back-off, and the balloon cycled.

   Either way `target >= limit - (available - min_guest_free_mib)`. The rule
   works on differences, so it does not depend on how the guest's MemTotal
   relates to its allocation (on Firecracker MemTotal is about 41 MiB below it).
   Where `available` is None or NaN there is no floor. On a live host
   `available` is the guest's MemAvailable from Firecracker's balloon
   statistics. The twin reports the memory the guest can see (the limit in
   force for enforcing strategies, the allocation otherwise) minus the noisy
   working-set estimate, so the controller never sees the true working set;
   page cache counts as available.
5. **Hysteresis**, slow to take and fast to give, on the capped target:
   * `target > limit`: applied at once, and the VM's streak is cleared.
   * `limit - min_reclaim_mib <= target <= limit`: the limit holds, and the
     streak is cleared.
   * `target < limit - min_reclaim_mib`: the decision is counted in the VM's
     streak, which also remembers the highest target seen in it. On the
     `inflate_dwell_ticks`-th such decision in a row the limit falls to that
     highest target and the streak is cleared; before that the limit holds.
     Each target in the streak passed steps 3 and 4, so the drop still keeps the
     latest floor.
   * Protected latency-critical VMs never build a streak.
6. **Step cap.** `target = max(target, limit - max_step_mib)`. Because the streak
   restarts after every drop, a reclaim larger than `max_step_mib` proceeds one
   step every `inflate_dwell_ticks` decisions (128 MiB every 30 seconds with the
   defaults). Returning memory, including a rise from step 4, is not capped.
7. **Protection.** Latency-critical VMs get their allocation (when
   `protect_latency_critical` is on), and no target exceeds the allocation.

The simulator's balloon rate limits then apply as usual. A `decide()` call for
the same tick as the previous one is a retry: the streaks are restored to where
they were before that decision, so nothing is counted twice. `get_state()` saves
the streaks (`inflate_streak`, `inflate_streak_max`); a state saved before they
existed restores with every streak at zero. The floor keeps no state.
`inflate_dwell_ticks=1` with `min_reclaim_mib=0` reproduces the behaviour before
hysteresis. `min_guest_free_mib=0` with `max_step_mib=512` is not quite the
controller before the floor, because reclaim still stops `min_reclaim_mib` above
the floor; in the twin runs below it reclaimed within 0.01 GiB of it. Each
decision's reason says which rule applied, for example `wait 2/3: forecast low, ...`,
`reclaim 512 MiB (limited to unused host memory): ...`,
`reclaim 72 MiB (limited to keep 192 MiB free): ...`,
`return 88 MiB: guest free memory 40 MiB, below the 128 MiB floor`,
`hold: guest free memory 158 MiB, keeping the 128 MiB floor` or
`hold: host never allocated this memory (host RSS ...)`. A back-off keeps its own
reason while it lasts, even when the floor raises the limit further. No other
reason contains "back" or "squeez", which the Console reads as a back-off.
Resetting a VM's history when its guest reboots is done by the Console
(`fleet/twin_service.py`, from the instance id the agent reports), not by the
engine.

Effect in the twin, from runs on seeds 101 to 103 with 32 VMs, 720 ticks, the
trained forecaster and a host of 1.1 times the fleet's allocation. These are the
twin's numbers, not measurements. "Before" is the controller before the floor,
with 512 MiB steps (run with `Observation.available_mib` hidden from it); "now"
is the current defaults, with the controller reading free memory from the noisy
estimate (step 4). Values are means over the three seeds; emergency deflates are
summed. "Under 128 MiB free" is the share of VM-ticks with less than 128 MiB of
free memory (the memory the guest can see minus its true working set). "Drops
under 128 MiB" is the share of the controller's limit drops that left a guest
less than 128 MiB above the true working set it held when the controller decided.
Host memory saved is measured with `lazy_backing` on, against static's backed
memory (static's mean backed memory: 64.19 GiB on `ai_sandboxes`, 67.15 GiB on
`web_mix`).

| Scenario | Defaults | Lazy backing | Mean reclaimed (limits) | p99 inflation | Squeeze rate | Emergency deflates | Balloon reversals per VM | Under 128 MiB free | Drops under 128 MiB | Mean backed (saved) |
|---|---|---|---|---|---|---|---|---|---|---|
| `ai_sandboxes` | before | off | 44.21 GiB | 2.52% | 0.350% | 189 | 25.2 | 19.5% | 6.0% | |
| `ai_sandboxes` | now | off | 38.47 GiB | 1.82% | 0.299% | 148 | 18.9 | 2.9% | 0% | |
| `ai_sandboxes` | before | on | 43.64 GiB | 2.46% | 0.344% | 184 | 23.6 | 19.3% | 5.2% | 34.96 GiB (29.2 GiB) |
| `ai_sandboxes` | now | on | 38.24 GiB | 1.81% | 0.299% | 147 | 18.6 | 2.9% | 0% | 39.39 GiB (24.8 GiB) |
| `web_mix` | before | off | 45.18 GiB | 0.89% | 0.179% | 64 | 35.9 | 18.0% | 6.2% | |
| `web_mix` | now | off | 41.83 GiB | 0.54% | 0.139% | 41 | 26.2 | 1.3% | 0% | |
| `web_mix` | before | on | 44.60 GiB | 0.92% | 0.177% | 63 | 35.5 | 17.4% | 5.5% | 41.69 GiB (25.5 GiB) |
| `web_mix` | now | on | 41.63 GiB | 0.54% | 0.136% | 41 | 26.0 | 1.3% | 0% | 43.92 GiB (23.2 GiB) |

Every row had 0 OOM kills and met the SLO at 3 of 3 seeds. Before, the lowest
drop left a guest 36 MiB above its working set. Now none of the 6,006 drops on
`ai_sandboxes` and 4,225 on `web_mix` (three seeds, lazy backing off) left less
than 160 MiB, even though the controller saw only the noisy estimate, and the
largest one-tick drop is 128 MiB instead of 512 MiB. The deadband is part of
this: with the floor and the noisy reading but no deadband, 0.4% to 0.9% of
drops left less than 128 MiB (the lowest 111 MiB) and reversals were 20.0 and
32.0 per VM; the deadband cost 0.31 to 0.35 GiB of mean reclaimed memory. The
lowest per-VM free memory (the 10th percentile over VMs of each VM's minimum)
is 0 MiB in every row: 59% to 74% of VMs run short at least once, mostly from
bursts that arrive within one tick (an agent sandbox's tool run adds 15% to 60%
of its allocation), which a 128 MiB floor cannot cover. The cost is reclaimed
memory: 13.0% less on `ai_sandboxes` and 7.4% less on `web_mix`, and 15.2% and
8.8% less host memory saved under lazy backing. Most of it comes from the
smaller step, not the floor: with `max_step_mib=512` the floor and its deadband
alone cost 0.7 GiB of mean reclaimed memory on either scenario and cut the
VM-ticks under 128 MiB free to 3.2% (`ai_sandboxes`) and 1.4% (`web_mix`). With
128 MiB steps the balloons take 59 to 66 ticks instead of 14 to 20 to reach 95%
of their steady reclaim after boot (lazy backing off), and steady reclaim (the mean over ticks 240
to 719) is 9.5% lower on `ai_sandboxes` and 2.2% lower on `web_mix` from the
smaller step alone, and 10.9% and 3.8% lower with the floor as well. The twin
cannot show the gain that motivated the change, because its demand does not
slow down when a guest runs short (see Limitations).

Before these defaults, the inflation hysteresis (`inflate_dwell_ticks=3`,
`min_reclaim_mib=64`) cut balloon reversals about ninefold on the same runs
(236.6 to 25.2 per VM on `ai_sandboxes`, 324.0 to 35.9 on `web_mix`) for 3.6% to
5.0% less reclaimed memory.

## Metrics (`metrics.py`)

`summarize(result, capacity_mib=..., static_p99_ms=..., static_peak_committed_mib=...)`
returns a dict with the keys of `metrics.SUMMARY_KEYS`: `strategy,
mean_reclaimed_mib, peak_committed_mib, effective_density, density_gain_pct,
p99_latency_ms, p99_inflation_pct, oom_kills, squeeze_rate, host_overflow_ticks,
emergency_deflates, forecast_miss_rate, slo_met, mean_backed_mib,
peak_backed_mib`. All but the last two are fields of `benchmarks.BenchmarkResult`
(which also has `timeseries`); the benchmark model does not store backed memory.

* `effective_density = n_vms * capacity / peak_committed`, and
  `density_gain_pct` compares it with static allocation.
* The peak skips the cold-start ramp of runs that start at tick 0
  (`min(36, ticks // 4)` ticks), because every limit starts at its allocation
  and the balloon needs a few ticks to come down. Without this, every
  enforcing strategy would report static's peak. The mean reclaimed memory
  still includes the ramp.
* `squeeze_rate` is the fraction of VM-ticks with demand above the limit.
* `mean_backed_mib` and `peak_backed_mib` are the mean and the maximum over
  every tick (the cold-start ramp included) of `SimResult.backed_mib`: host
  memory backing the guests, summed over VMs, without the per-VM overhead. They
  are None unless the run used `host.lazy_backing`. Static's `mean_backed_mib`
  is the lazy-static cost of the fleet.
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
  demand or slow down; the twin only counts the damage. On real Firecracker in Runs C
  and D, squeezed guests did slow down: memory a balloon returned had to be faulted in
  again at about 0.2 to 0.8 MiB per second in nested guests, and the managed guests
  finished about 29% of the static guests' workload steps
  (`docs/validation/firecracker-results.md`, Runs C and D combined). The twin does not
  show this cost.
* **The working-set estimate sees true demand**, even for a squeezed guest
  (real estimators under-read when the guest is constrained).
* **Deflate-on-OOM is instant.** The guest gets its memory back within the
  tick in which it ran short. Real deflation takes longer under heavy load, so
  the twin may understate the stall.
* **The capacity allocator is instant** and not rate limited.
* **Latency is synthetic**: a lognormal per-request model with multiplicative
  penalties. It ranks strategies; it does not predict a real service's p99.
* **Resuming in chunks is not identical to one long run**: simulator noise is
  drawn per call from `rng_seed`, OOM cooldowns are not carried over, and with
  `lazy_backing` each call starts with nothing backed.
* **Host memory is modelled as limits unless `lazy_backing` is on.** By
  default static is charged its full allocation and a balloon limit counts as
  freed host memory (`reclaimed_mib = sum(allocated) - committed_mib`), and
  effective density is computed from committed memory. Firecracker (and QEMU
  without preallocation) backs only pages a guest has touched, so on such hosts
  static costs less and ballooning untouched memory saves nothing
  (`docs/validation/firecracker-results.md`). With `lazy_backing` on, the twin
  reports backed memory (see [Lazy host backing](#lazy-host-backing)), whose
  model is pessimistic for ballooning, but the published evaluation does not yet
  use it: the lazy-static baseline there is still to do.
* No NUMA, huge pages, swap, KSM, memory bandwidth or CPU contention.
