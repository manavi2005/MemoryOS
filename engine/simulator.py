"""The digital twin: replays a demand matrix through a strategy on one host.

The simulator owns the physics (limits, residency, latency, OOM, host
overflow) and the actuators (clipping, balloon rate limits, the capacity
allocator). Strategies only see Observations and only return Decisions.

All randomness (per-VM base latency, per-tick latency noise, working-set
estimation noise) comes from one Generator seeded with `rng_seed` and is drawn
up front, independent of the strategy. Two strategies simulated with the same
demand and rng_seed therefore face identical noise (common random numbers),
which makes their latency and squeeze differences attributable to the policy.
"""

import numpy as np

from .types import HISTORY_TICKS, Decision, Observation, SimResult

# A VM counts as squeezed when demand exceeds its limit by more than this.
SQUEEZE_TOLERANCE_MIB = 1.0
# After an OOM kill, the same VM (or the host) cannot be counted again for this many ticks.
OOM_COOLDOWN_TICKS = 30
# A guest OOM kill needs the shortfall ratio above host.guest_oom_threshold for
# GUEST_OOM_GRACE_TICKS + 1 consecutive ticks. 0 (the default) kills on the
# first such tick. 1 models a guest that survives one 10 second interval of
# acute shortfall by dropping caches and stalling, so a controller that
# restores the limit on the next tick avoids the kill (still paying latency).
GUEST_OOM_GRACE_TICKS = 0
# Spread of the per-VM base latency around host.base_latency_ms (lognormal sigma).
BASE_LATENCY_SIGMA = 0.2
# Host pressure model: overflow of this fraction of capacity contributes 70 points.
PRESSURE_OVERFLOW_SCALE = 0.10
PRESSURE_OVERFLOW_WEIGHT = 0.7
# Decision records are written when the limit moves by at least this much.
DECISION_RECORD_MIB = 1.0


def apply_capacity_allocator(limits, mins, capacity_mib):
    """Emergency reclaim: fit limits under capacity.

    If sum(limits) exceeds capacity, every limit's part above its minimum is
    scaled by one common factor so the sum equals capacity. If the minimums
    alone exceed capacity, every limit is set to its minimum. Returns a new
    array and a bool telling whether anything was scaled.
    """
    total = float(limits.sum())
    if total <= capacity_mib:
        return limits, False
    room = float(capacity_mib) - float(mins.sum())
    if room <= 0:
        return mins.copy(), True
    above = limits - mins
    return mins + above * (room / float(above.sum())), True


def prepare_strategy(strategy, specs, host, state=None):
    """Reset a strategy for this fleet and optionally restore saved state.

    Use this before simulate(..., resume=True) when continuing a live twin:
    a fresh strategy object is reset, then given the state returned by an
    earlier run's SimResult.strategy_state.
    """
    strategy.reset(list(specs), host)
    if state:
        strategy.set_state(state)
    return strategy


def _readonly(array):
    array.setflags(write=False)
    return array


def _noise_rng(rng_seed):
    """The Generator for all simulator noise.

    None is rejected because it would draw fresh OS entropy and make runs
    irreproducible. A negative integer (for example a Python hash() of a
    tuple) is mapped into [0, 2**64), which leaves non-negative seeds unchanged.
    """
    if rng_seed is None:
        raise ValueError("rng_seed must be an integer (or a sequence of integers) so runs are reproducible")
    if isinstance(rng_seed, (int, np.integer)):
        rng_seed = int(rng_seed) % (2**64)
    return np.random.default_rng(rng_seed)


def _initial_limits(initial_limits, allocated, mins):
    """Validated starting limits: (n,) clipped to [min, allocated]; missing or non-finite entries start at allocated."""
    n = allocated.shape[0]
    if initial_limits is None:
        return allocated.copy()
    limits = np.asarray(initial_limits, dtype=np.float64).reshape(-1)
    if limits.shape[0] != n:
        raise ValueError(
            f"initial_limits has {limits.shape[0]} entries for {n} VMs; pass None to start a changed fleet fresh"
        )
    limits = np.where(np.isfinite(limits), limits, allocated)
    return np.clip(limits, mins, allocated)


def _initial_history(initial_history, n):
    """Validated seed history of shape (k, n), k <= HISTORY_TICKS, oldest first."""
    if initial_history is None:
        return np.zeros((0, n))
    history = np.asarray(initial_history, dtype=np.float64)
    if history.size == 0:
        return np.zeros((0, n))
    if history.ndim == 1:
        history = history[None, :]
    if history.ndim != 2 or history.shape[1] != n:
        raise ValueError(
            f"initial_history must have shape (k, {n}), got {history.shape}; pass None to start a changed fleet fresh"
        )
    if not np.all(np.isfinite(history)):
        raise ValueError("initial_history contains non-finite values")
    return history[-HISTORY_TICKS:]


def simulate(
    specs,
    demand,
    strategy,
    host,
    *,
    start_tick=0,
    initial_limits=None,
    initial_history=None,
    rng_seed=0,
    record_decisions=False,
    record_vm_series=True,
    resume=False,
    initial_cache=None,
):
    """Run `strategy` on `host` for every tick of `demand` (shape (ticks, n)).

    Per tick, vectorised over VMs:
      1. Limits in force: the working set that fits is min(demand, limit) for
         enforcing strategies. A guest whose shortfall would trigger an OOM kill
         instead deflates its balloon (deflate_on_oom, the default): it takes its
         whole working set back this tick, after stalling.
      2. Page cache fills part of the memory the guest can see but is not using.
         Resident memory = working set held + page cache.
         Host: used = sum(resident); overflow above capacity.
         With host.lazy_backing, backed memory per VM: the most the guest has
         held so far, never above what it can see (see _lazy_backing).
      3. Latency, guest OOM (only when deflate_on_oom is off) and host OOM
         (with OOM_COOLDOWN_TICKS), host pressure.
      4. Observation with a noisy working-set estimate, up to HISTORY_TICKS of
         history, and the memory each guest can still use (available_mib: the
         memory it can see minus the noisy estimate, capped to what it can see,
         page cache counted as available, like Linux MemAvailable). The
         controller never sees the true working set; SimResult.available_mib
         keeps the true value (the memory it can see minus its working set).
      5. strategy.decide; targets clipped to [min, allocated]; balloon rate limits
         (limits fall by at most host.inflate_rate_mib and rise by at most
         host.deflate_rate_mib per tick); then the capacity allocator.

    Arguments:
      start_tick: tick number of the first row of `demand` (shown to the strategy).
      initial_limits: limits in force at the first tick (default: allocated).
        Must have one entry per VM; a non-finite entry (for example a JSON
        null) starts that VM at its allocation.
      initial_history: (k, n) earlier demand estimates, oldest first, to seed
        history. Must have n columns and finite values.
      initial_cache: (n,) page cache at the first tick (default: none yet).
      rng_seed: seed of all simulator noise. Use the same seed to compare
        strategies. None is rejected (it would not be reproducible).

    Raises ValueError when demand is not (ticks, n) or holds non-finite or
    negative values, and when initial_limits or initial_history were saved for
    a different number of VMs (pass None to start a changed fleet fresh).
      record_decisions: keep a list of decision dicts (limit moves of at least
        1 MiB, and every squeezed VM).
      record_vm_series: keep per-VM (ticks, n) series in the result.
      resume: when False (default) simulate calls strategy.reset(specs, host)
        first. When True the strategy is used as is; the caller must already
        have reset it and restored its state (see prepare_strategy).

    Non-enforcing strategies (enforces_limits = False, e.g. free page reporting)
    never squeeze a guest. Their limits are host bookkeeping: committed memory
    is the clipped target of the current tick's decision, not rate limited and
    not passed through the capacity allocator.

    Returns a SimResult. It also carries one extra attribute, `final_history`,
    the last HISTORY_TICKS demand estimates (oldest first), so a live twin can
    pass it back as initial_history.
    """
    specs = list(specs)
    n = len(specs)
    demand = np.asarray(demand, dtype=np.float64)
    if demand.ndim != 2 or demand.shape[1] != n:
        raise ValueError(f"demand must have shape (ticks, {n}), got {demand.shape}")
    if not np.all(np.isfinite(demand)) or (demand.size and demand.min() < 0):
        raise ValueError("demand must be finite and non-negative; fill gaps in telemetry before replaying it")
    ticks = demand.shape[0]

    allocated = _readonly(np.array([s.allocated_mib for s in specs], dtype=np.float64))
    mins = _readonly(np.minimum(np.array([s.min_mib for s in specs], dtype=np.float64), allocated))
    critical = _readonly(np.array([s.latency_critical for s in specs], dtype=bool))
    capacity = float(host.capacity_mib)
    enforcing = bool(getattr(strategy, "enforces_limits", True))
    use_allocator = enforcing and bool(host.enforce_capacity)
    inflate_rate = float(host.inflate_rate_mib)
    deflate_rate = float(host.deflate_rate_mib)

    if not resume:
        strategy.reset(specs, host)

    limits = _initial_limits(initial_limits, allocated, mins)
    cache = np.zeros(n)
    if initial_cache is not None:
        given = np.asarray(initial_cache, dtype=np.float64).reshape(-1)
        if given.shape != (n,):
            raise ValueError(f"initial_cache must have {n} entries, got {given.shape[0]}")
        cache = np.clip(np.where(np.isfinite(given), given, 0.0), 0.0, allocated)
    deflate_on_oom = enforcing and bool(host.deflate_on_oom)
    lazy = bool(getattr(host, "lazy_backing", False))
    backed_overhead = float(getattr(host, "backed_overhead_mib", 0.0))
    backed = np.zeros(n)  # a fresh boot: the host has backed nothing yet
    cache_fill = float(host.page_cache_fill)
    cache_growth = float(host.page_cache_growth) * allocated
    emergency_deflates = 0
    if use_allocator:
        limits, _ = apply_capacity_allocator(limits, mins, capacity)

    # All simulator noise, drawn once and independent of the strategy.
    rng = _noise_rng(rng_seed)
    base_latency = host.base_latency_ms * rng.lognormal(0.0, BASE_LATENCY_SIGMA, size=n)
    latency_noise = rng.lognormal(0.0, host.latency_noise_sigma, size=(ticks, n))
    estimate_noise = rng.standard_normal(size=(ticks, n)) * host.wss_noise

    # History buffer: earlier estimates followed by this run's estimates.
    seed_history = _initial_history(initial_history, n)
    history_buffer = np.empty((len(seed_history) + ticks, n))
    history_buffer[: len(seed_history)] = seed_history
    history_pos = len(seed_history)

    committed = np.empty(ticks)
    used_series = np.empty(ticks)
    pressure_series = np.empty(ticks)
    squeezed_count = np.zeros(ticks, dtype=np.int64)
    latency = np.empty((ticks, n))
    if record_vm_series:
        limit_series = np.empty((ticks, n))
        resident_series = np.empty((ticks, n))
        squeezed_series = np.zeros((ticks, n), dtype=bool)
        upper_series = np.full((ticks, n), np.nan)
        risk_series = np.full((ticks, n), np.nan)
        available_series = np.empty((ticks, n))
    if lazy:
        backed_series = np.empty(ticks)
        if record_vm_series:
            vm_backed_series = np.empty((ticks, n))

    zeros = np.zeros(n)
    no_squeeze = np.zeros(n, dtype=bool)
    last_guest_kill = np.full(n, -OOM_COOLDOWN_TICKS, dtype=np.int64)
    oom_streak = np.zeros(n, dtype=np.int64)
    grace = int(GUEST_OOM_GRACE_TICKS)
    last_host_kill = -OOM_COOLDOWN_TICKS
    guest_kills = 0
    host_kills = 0
    overflow_ticks = 0
    decisions = []

    for t in range(ticks):
        d = demand[t]
        current = limits

        # 1. Working set held, squeeze, and deflate-on-OOM.
        if enforcing:
            working = np.minimum(d, current)
            shortfall = np.maximum(d - current, 0.0)
            squeezed = d > current + SQUEEZE_TOLERANCE_MIB
        else:
            working = d
            shortfall = zeros
            squeezed = no_squeeze
        shortfall_ratio = shortfall / np.maximum(d, 1.0)
        emergency = no_squeeze
        if deflate_on_oom:
            emergency = shortfall_ratio > host.guest_oom_threshold
            if emergency.any():
                emergency_deflates += int(emergency.sum())
                # The guest takes its whole working set back from the balloon now.
                working = np.where(emergency, d, working)

        # 2. Page cache: grows into memory the guest can see but is not using;
        # evicted at once when the working set or the balloon needs the room.
        visible = np.where(emergency, d, current) if enforcing else allocated
        cache_target = cache_fill * np.maximum(visible - working, 0.0)
        cache = np.where(cache < cache_target, np.minimum(cache_target, cache + cache_growth), cache_target)
        resident = working + cache
        # What the guest can still use: what it can see minus its working set.
        available = np.maximum(visible - working, 0.0)
        if lazy:
            backed = _lazy_backing(backed, resident, visible if enforcing else current)

        # Host overflow.
        used = float(resident.sum())
        overflow = max(0.0, used - capacity)
        overflow_ratio = overflow / capacity if capacity > 0 else 0.0
        if overflow > 0:
            overflow_ticks += 1

        # 3. Latency, OOM, pressure.
        latency[t] = (
            base_latency
            * latency_noise[t]
            * (1.0 + host.squeeze_latency_factor * shortfall_ratio)
            * (1.0 + host.overflow_latency_factor * overflow_ratio)
        )
        over_threshold = (shortfall_ratio > host.guest_oom_threshold) & (not deflate_on_oom)
        oom_streak = np.where(over_threshold, oom_streak + 1, 0)
        killed = (oom_streak > grace) & (t - last_guest_kill >= OOM_COOLDOWN_TICKS)
        if killed.any():
            guest_kills += int(killed.sum())
            last_guest_kill[killed] = t
        if overflow_ratio > host.host_oom_threshold and t - last_host_kill >= OOM_COOLDOWN_TICKS:
            host_kills += 1
            last_host_kill = t
        pressure = min(
            100.0,
            100.0 * (overflow_ratio / PRESSURE_OVERFLOW_SCALE) * PRESSURE_OVERFLOW_WEIGHT
            + 100.0 * float(shortfall_ratio.mean() if n else 0.0),
        )

        # 4. Observation.
        estimate = np.maximum(d * (1.0 + estimate_noise[t]), 0.0)
        # The controller sees free memory derived from the same noisy estimate, as on a real host where
        # the agent reads demand and MemAvailable together. The true value is kept for the series.
        observed_available = np.maximum(visible - np.minimum(estimate, visible), 0.0)
        history_buffer[history_pos] = estimate
        history_pos += 1
        # A read-only view: a strategy that wrote into it would corrupt later history.
        history = _readonly(history_buffer[max(0, history_pos - HISTORY_TICKS) : history_pos])
        observed_shortfall = np.where(squeezed, np.maximum(estimate - current, 0.0), 0.0)
        obs = Observation(
            tick=int(start_tick) + t,
            allocated=allocated,
            min_mib=mins,
            latency_critical=critical,
            limit=current.copy(),
            demand_estimate=estimate,
            resident_mib=resident.copy(),
            history=history,
            squeezed=squeezed.copy(),
            shortfall_mib=observed_shortfall,
            host_pressure=pressure,
            capacity_mib=host.capacity_mib,
            backed_mib=backed + backed_overhead if lazy else None,
            available_mib=observed_available,
        )

        # 5. Decide, clip, rate-limit, allocate.
        decision = strategy.decide(obs)
        if not isinstance(decision, Decision):
            raise TypeError(f"{type(strategy).__name__}.decide must return a Decision")
        target = np.asarray(decision.target_limit, dtype=np.float64).reshape(n)
        target = np.where(np.isfinite(target), target, current)
        target = np.clip(target, mins, allocated)
        scaled_down = no_squeeze
        if enforcing:
            proposed = current + np.clip(target - current, -inflate_rate, deflate_rate)
            next_limits = proposed
            if use_allocator:
                next_limits, scaled = apply_capacity_allocator(proposed, mins, capacity)
                if scaled:
                    scaled_down = next_limits < proposed - 1e-9
            if emergency.any():
                # Memory a guest pulled back is not subject to rate limits or the allocator.
                next_limits = np.where(emergency, np.maximum(next_limits, np.minimum(d, allocated)), next_limits)
            committed[t] = float(current.sum())
        else:
            next_limits = target
            committed[t] = float(target.sum())

        # Record.
        used_series[t] = used
        pressure_series[t] = pressure
        squeezed_count[t] = int(squeezed.sum())
        if lazy:
            backed_series[t] = float(backed.sum())
            if record_vm_series:
                vm_backed_series[t] = backed
        if record_vm_series:
            limit_series[t] = current
            resident_series[t] = resident
            squeezed_series[t] = squeezed
            available_series[t] = available
            if decision.forecast_upper is not None:
                upper_series[t] = decision.forecast_upper
            if decision.risk_level is not None:
                risk_series[t] = decision.risk_level
        if record_decisions:
            delta = next_limits - current
            for i in np.flatnonzero((np.abs(delta) >= DECISION_RECORD_MIB) | squeezed):
                decisions.append(_decision_record(start_tick + t, i, specs, current, next_limits, decision, squeezed, scaled_down))

        limits = next_limits

    reclaimed = float(allocated.sum()) - committed
    miss_stats = strategy.miss_stats()
    result = SimResult(
        strategy=getattr(strategy, "name", type(strategy).__name__),
        ticks=ticks,
        n_vms=n,
        start_tick=int(start_tick),
        allocated_mib=np.array(allocated),
        committed_mib=committed,
        used_mib=used_series,
        reclaimed_mib=reclaimed,
        host_pressure=pressure_series,
        squeezed_count=squeezed_count,
        guest_oom_kills=guest_kills,
        host_oom_kills=host_kills,
        host_overflow_ticks=overflow_ticks,
        forecast_misses=None if miss_stats is None else int(miss_stats[0]),
        forecast_checks=None if miss_stats is None else int(miss_stats[1]),
        decisions=decisions,
        final_limits=np.array(limits),
        strategy_state=strategy.get_state(),
        latency_samples=latency.ravel(),
        emergency_deflates=emergency_deflates,
        final_cache=np.array(cache),
    )
    if record_vm_series:
        result.demand_mib = demand
        result.limit_mib = limit_series
        result.resident_mib = resident_series
        result.latency_ms = latency
        result.squeezed = squeezed_series
        result.forecast_upper_mib = upper_series
        result.risk_level = risk_series
        result.available_mib = available_series
    if lazy:
        result.backed_mib = backed_series
        if record_vm_series:
            result.vm_backed_mib = vm_backed_series
    result.final_history = np.array(history_buffer[max(0, history_pos - HISTORY_TICKS) : history_pos])
    return result


def _lazy_backing(backed, resident, visible):
    """Host memory backing each VM after this tick, under lazy backing.

    The host backs a page the first time the guest touches it and keeps it
    backed after the guest frees it, so backing follows the most the guest has
    held. Pages the guest cannot see are never backed: a balloon hands its pages
    back to the host, so lowering a limit lowers backing with it. `visible` is
    the limit in force for balloon strategies (the bookkeeping for free page
    reporting, whose reported pages the host also takes back), so static ends
    up at the running maximum of resident memory. Backing never drops below
    what the guest holds right now.

    This is pessimistic for ballooning: an inflating balloon is assumed to take
    never-backed free pages first, so lowering a limit that is still above what
    the guest ever touched frees no host memory at all. The same assumption
    makes MemoryOS's backed-memory cap weaker here than on a real host: a Linux
    guest tends to hand the balloon recently freed (backed) pages first, so
    backing falls after an inflation and the cap then stops; here backing only
    falls once the limit is below it, so the cap slows the descent of a limit
    over never-backed memory but does not stop it.
    """
    return np.maximum(np.minimum(np.maximum(backed, resident), visible), resident)


def _optional_float(values, i):
    if values is None:
        return None
    value = float(np.asarray(values)[i])
    return value if np.isfinite(value) else None


def _decision_record(tick, i, specs, current, next_limits, decision, squeezed, scaled_down):
    """One JSON-serialisable decision row for VM i."""
    reason = ""
    if decision.reasons is not None and i < len(decision.reasons):
        reason = str(decision.reasons[i])
    if scaled_down[i]:
        reason = (reason + "; " if reason else "") + "capacity allocator lowered this limit to fit the host"
    if squeezed[i] and not reason:
        reason = "squeezed"
    return {
        "tick": int(tick),
        "vm_index": int(i),
        "vm_id": specs[i].vm_id,
        "old_limit": float(current[i]),
        "new_limit": float(next_limits[i]),
        "delta": float(next_limits[i] - current[i]),
        "forecast_upper": _optional_float(decision.forecast_upper, i),
        "risk_level": _optional_float(decision.risk_level, i),
        "reason": reason,
    }
