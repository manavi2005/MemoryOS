"""Synthetic guest working sets for the digital twin.

Every function here is deterministic: all randomness comes from numpy Generators
seeded by the caller. Demand is the guest's TRUE working set in MiB, one value
per tick (catalog.TICK_SECONDS = 10 seconds).

Two stability guarantees make the twin usable as a long-running host:

* Prefix stability in time. `generate_demand(f, a, T, rng)` agrees exactly with
  `generate_demand(f, a, T2, rng2)` on the first min(T, T2) ticks when rng and
  rng2 start from the same seed. Random numbers are drawn in fixed-size blocks
  and event sequences are drawn one event at a time with a fixed number of
  draws per event, so asking for more ticks only appends.
* Prefix stability in fleet size. VM i of `make_fleet(scenario, n, seed)`
  depends only on (scenario, seed, i), and column i of `demand_matrix` depends
  only on (seed, i, spec).

The shapes are modelling assumptions chosen to resemble the named workload
classes. They are not fitted to measured traces. See engine/README.md.
"""

import math

import numpy as np

from .catalog import SCENARIOS, WORKLOAD_FAMILIES
from .types import VMSpec

# Demand bounds as used by every family.
MIN_DEMAND_MIB = 32.0
MAX_DEMAND_FRACTION = 0.97

# Random numbers are drawn in blocks of this many ticks (see module docstring).
_BLOCK_TICKS = 256
# Chunk length of the vectorised AR(1) filter. Small enough that phi ** -64
# stays well inside float64 range for the phi values used here.
_AR_CHUNK = 64

FAMILY_ORDER = list(WORKLOAD_FAMILIES)
SCENARIO_ORDER = list(SCENARIOS)
ALLOCATION_SIZES_MIB = (1024, 2048, 4096, 8192)

# Families whose VMs can be latency critical (the rest never are).
LATENCY_CRITICAL_FAMILIES = ("web", "ml_inference")

# Per-scenario fleet composition. Weights are normalised when sampling.
SCENARIO_MIXES = {
    "ai_sandboxes": {
        "families": {"agent_sandbox": 0.60, "ci_build": 0.15, "ml_inference": 0.15, "idle": 0.10},
        "allocation_sizes": {1024: 0.30, 2048: 0.40, 4096: 0.25, 8192: 0.05},
        "latency_critical_share": 0.15,
        "regime_shift": False,
    },
    "web_mix": {
        "families": {"web": 0.60, "ml_inference": 0.10, "batch": 0.10, "leaky": 0.10, "idle": 0.10},
        "allocation_sizes": {1024: 0.20, 2048: 0.40, 4096: 0.30, 8192: 0.10},
        "latency_critical_share": 0.15,
        "regime_shift": False,
    },
    "batch_heavy": {
        "families": {"batch": 0.40, "ci_build": 0.35, "web": 0.15, "idle": 0.10},
        "allocation_sizes": {1024: 0.10, 2048: 0.30, 4096: 0.40, 8192: 0.20},
        "latency_critical_share": 0.15,
        "regime_shift": False,
    },
    "mixed_fleet": {
        "families": {family: 1.0 for family in FAMILY_ORDER},
        "allocation_sizes": {1024: 0.25, 2048: 0.35, 4096: 0.30, 8192: 0.10},
        "latency_critical_share": 0.15,
        "regime_shift": False,
    },
    "drifting": {
        "families": {"leaky": 0.40, "web": 0.20, "agent_sandbox": 0.20, "batch": 0.20},
        "allocation_sizes": {1024: 0.20, 2048: 0.40, 4096: 0.30, 8192: 0.10},
        "latency_critical_share": 0.15,
        "regime_shift": True,
    },
}

# Regime shift for scenarios with "regime_shift": True. At a tick drawn from
# [REGIME_SHIFT_TICKS[0], REGIME_SHIFT_TICKS[1]) each VM's demand is multiplied
# by a factor drawn from REGIME_SHIFT_FACTOR, then clipped again.
REGIME_SHIFT_TICKS = (90, 900)
REGIME_SHIFT_FACTOR = (1.3, 1.8)
# Extra seed word that keeps the regime-shift stream separate from demand.
_REGIME_STREAM = 7919


# ---------------------------------------------------------------------------
# Small prefix-stable building blocks
# ---------------------------------------------------------------------------


def _block_normal(rng, ticks):
    """Standard normal draws for `ticks` ticks, drawn in fixed blocks."""
    if ticks <= 0:
        return np.zeros(0)
    n_blocks = -(-ticks // _BLOCK_TICKS)
    draws = np.concatenate([rng.standard_normal(_BLOCK_TICKS) for _ in range(n_blocks)])
    return draws[:ticks]


def _ar1(innovations, phi, x0):
    """Causal AR(1) filter x_t = phi * x_(t-1) + e_t with x_(-1) = x0.

    Vectorised in chunks: inside a chunk x_j = phi**j * (phi * prev + cumsum(e_i * phi**-i)).
    Chunk boundaries sit at fixed offsets from tick 0, so the result is prefix stable.
    """
    out = np.empty_like(innovations)
    k = np.arange(_AR_CHUNK)
    powers = phi**k
    inverse = phi ** (-k)
    prev = float(x0)
    for start in range(0, len(innovations), _AR_CHUNK):
        e = innovations[start : start + _AR_CHUNK]
        m = len(e)
        out[start : start + m] = powers[:m] * (phi * prev + np.cumsum(e * inverse[:m]))
        prev = out[start + m - 1]
    return out


def _ar_noise(noise_rng, ticks, sd, phi, x0_standard):
    """Stationary AR(1) noise with marginal standard deviation `sd`."""
    innovations = _block_normal(noise_rng, ticks) * sd * math.sqrt(1.0 - phi * phi)
    return _ar1(innovations, phi, x0_standard * sd)


def _geometric_gap(u, mean_ticks):
    """Geometric gap of at least one tick with the given mean, from one uniform draw."""
    p = 1.0 / max(mean_ticks, 1.0)
    if p >= 1.0:
        return 1
    return int(math.ceil(math.log1p(-u) / math.log1p(-p))) if u > 0 else 1


def _int_between(u, low, high):
    """Integer in [low, high] (inclusive) from one uniform draw."""
    return low + min(int(u * (high - low + 1)), high - low)


def _add_segment(level, start, values):
    """Add `values` to `level` starting at `start`, truncated at the end of the array."""
    end = min(start + len(values), len(level))
    if end > start:
        level[start:end] += values[: end - start]


def _set_segment(level, start, values):
    """Overwrite `level` with `values` starting at `start`, truncated at the end."""
    end = min(start + len(values), len(level))
    if end > start:
        level[start:end] = values[: end - start]


# ---------------------------------------------------------------------------
# Families. Each returns demand as a fraction of allocation, before clipping.
# p: parameter stream, z: noise stream, ev: event stream.
# ---------------------------------------------------------------------------


def _web(p, z, ev, ticks):
    base = p.uniform(0.25, 0.45)
    period = p.uniform(360.0, 1440.0)
    amplitude = p.uniform(0.08, 0.18)
    phase = p.uniform(0.0, 2.0 * math.pi)
    x0 = p.standard_normal()
    t = np.arange(ticks)
    level = base + amplitude * np.sin(2.0 * math.pi * t / period + phase)
    level += _ar_noise(z, ticks, sd=0.02, phi=0.9, x0_standard=x0)
    # Traffic bursts: Poisson arrivals, instant rise, exponential decay.
    tick = 0
    while True:
        u = ev.random(3)
        tick += _geometric_gap(u[0], 300.0)
        if tick >= ticks:
            break
        height = 0.10 + 0.15 * u[1]
        duration = _int_between(u[2], 10, 30)
        k = np.arange(duration)
        _add_segment(level, tick, height * np.exp(-3.0 * k / duration))
    return level


def _batch(p, z, ev, ticks):
    idle = p.uniform(0.08, 0.15)
    level = np.full(ticks, idle)
    tick = 0
    while True:
        u = ev.random(4)
        start = tick + _geometric_gap(u[0], 120.0)
        if start >= ticks:
            break
        ramp = _int_between(u[1], 2, 6)
        peak = 0.60 + 0.30 * u[2]
        hold = _int_between(u[3], 30, 200)
        rising = idle + (peak - idle) * (np.arange(1, ramp + 1) / ramp)
        _set_segment(level, start, np.concatenate([rising, np.full(hold, peak)]))
        tick = start + ramp + hold
    return level + 0.01 * _block_normal(z, ticks)


def _ml_inference(p, z, ev, ticks):
    base = p.uniform(0.30, 0.50)
    x0 = p.standard_normal()
    level = np.full(ticks, base)
    level += _ar_noise(z, ticks, sd=0.01, phi=0.8, x0_standard=x0)
    # Model loads: Poisson arrivals, each holds an extra step for a while.
    tick = 0
    while True:
        u = ev.random(3)
        tick += _geometric_gap(u[0], 400.0)
        if tick >= ticks:
            break
        step = 0.20 + 0.20 * u[1]
        duration = _int_between(u[2], 60, 300)
        _add_segment(level, tick, np.full(duration, step))
    return level


def _ci_build(p, z, ev, ticks):
    low = p.uniform(0.08, 0.12)
    level = np.full(ticks, low)
    tick = _int_between(p.random(), 0, 90)  # desynchronise runners
    while tick < ticks:
        u = ev.random(3)
        ramp = _int_between(u[0], 40, 90)
        peak = 0.60 + 0.25 * u[1]
        gap = _int_between(u[2], 5, 40)
        rising = low + (peak - low) * (np.arange(1, ramp + 1) / ramp)
        _set_segment(level, tick, rising)
        tick += ramp + gap
    return level + 0.01 * _block_normal(z, ticks)


def _agent_sandbox(p, z, ev, ticks):
    idle = p.uniform(0.05, 0.12)
    rate = p.uniform(1.0 / 200.0, 1.0 / 60.0)
    level = np.full(ticks, idle)
    # Tool runs: the working set jumps within one tick by a heavy-tailed amount.
    tick = 0
    while True:
        u = ev.random(3)
        tick += _geometric_gap(u[0], 1.0 / rate)
        if tick >= ticks:
            break
        # Pareto with x_min 0.15 and tail index 1.5, capped at 0.60.
        jump = min(0.60, 0.15 * (1.0 - u[1]) ** (-1.0 / 1.5))
        duration = _int_between(u[2], 3, 20)
        _add_segment(level, tick, np.full(duration, jump))
    return level + 0.005 * _block_normal(z, ticks)


def _idle(p, z, ev, ticks):
    level = np.full(ticks, p.uniform(0.03, 0.08))
    tick = 0
    while True:
        u = ev.random(3)
        tick += _geometric_gap(u[0], 1000.0)
        if tick >= ticks:
            break
        blip = 0.02 + 0.04 * u[1]
        duration = _int_between(u[2], 2, 10)
        _add_segment(level, tick, np.full(duration, blip))
    return level + 0.003 * _block_normal(z, ticks)


def _leaky(p, z, ev, ticks):
    start = p.uniform(0.20, 0.35)
    growth_per_tick = p.uniform(0.05, 0.20) / 360.0
    restart_at = p.uniform(0.85, 0.95)
    x0 = p.standard_normal()
    cycle = max(1, int(math.ceil((restart_at - start) / growth_per_tick)))
    t = np.arange(ticks)
    level = start + growth_per_tick * (t % cycle)
    return level + _ar_noise(z, ticks, sd=0.01, phi=0.9, x0_standard=x0)


_FAMILY_GENERATORS = {
    "web": _web,
    "batch": _batch,
    "ml_inference": _ml_inference,
    "ci_build": _ci_build,
    "agent_sandbox": _agent_sandbox,
    "idle": _idle,
    "leaky": _leaky,
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def clip_demand(demand, allocated_mib):
    """Clip demand in MiB to the twin's bounds [32, 0.97 * allocated]."""
    upper = MAX_DEMAND_FRACTION * np.asarray(allocated_mib, dtype=float)
    return np.clip(demand, MIN_DEMAND_MIB, np.maximum(upper, MIN_DEMAND_MIB))


def generate_demand(family, allocated_mib, ticks, rng):
    """True working set of one guest, in MiB, for `ticks` ticks.

    `family` is a key of catalog.WORKLOAD_FAMILIES and `rng` a numpy Generator.
    Returns a float64 array of shape (ticks,) clipped to [32, 0.97 * allocated_mib].
    Prefix stable: a longer request from an identically seeded rng extends a shorter one.
    """
    if family not in _FAMILY_GENERATORS:
        raise ValueError(f"Unknown workload family {family!r}. Expected one of {FAMILY_ORDER}.")
    ticks = int(ticks)
    if ticks < 0:
        raise ValueError("ticks must be non-negative")
    # Three independent streams, so the number of ticks never shifts parameter draws.
    stream_seeds = rng.integers(0, 2**63 - 1, size=3)
    params, noise, events = (np.random.default_rng(int(s)) for s in stream_seeds)
    fraction = _FAMILY_GENERATORS[family](params, noise, events, ticks)
    return clip_demand(fraction * float(allocated_mib), allocated_mib).astype(np.float64)


def apply_regime_shift(demand, allocated_mib, rng):
    """Multiply demand from a random tick onward by 1.3 to 1.8, then clip again.

    The shift tick and factor are drawn before looking at the length of `demand`,
    so the result is prefix stable like the demand itself.
    """
    shift_tick = int(rng.integers(*REGIME_SHIFT_TICKS))
    factor = float(rng.uniform(*REGIME_SHIFT_FACTOR))
    shifted = np.array(demand, dtype=np.float64, copy=True)
    shifted[shift_tick:] *= factor
    return clip_demand(shifted, allocated_mib)


def _weighted_pick(u, mapping):
    """Pick a key of `mapping` using one uniform draw and the mapping's weights."""
    keys = list(mapping)
    weights = np.array([mapping[k] for k in keys], dtype=float)
    cumulative = np.cumsum(weights / weights.sum())
    index = int(np.searchsorted(cumulative, u, side="right"))
    return keys[min(index, len(keys) - 1)]


def make_fleet(scenario, n_vms, seed):
    """Build `n_vms` VMSpecs for a scenario.

    Prefix stable: VM i depends only on (scenario, seed, i), so the first k VMs
    of a larger fleet equal a k-VM fleet. Latency-critical VMs are drawn only
    from LATENCY_CRITICAL_FAMILIES, with the scenario's latency_critical_share.
    """
    if scenario not in SCENARIO_MIXES:
        raise ValueError(f"Unknown scenario {scenario!r}. Expected one of {SCENARIO_ORDER}.")
    if seed < 0:
        raise ValueError("seed must be non-negative")
    mix = SCENARIO_MIXES[scenario]
    scenario_index = SCENARIO_ORDER.index(scenario)
    specs = []
    for i in range(int(n_vms)):
        rng = np.random.default_rng([int(seed), i, scenario_index])
        u_family, u_size, u_critical = rng.random(3)
        family = _weighted_pick(u_family, mix["families"])
        allocated = int(_weighted_pick(u_size, mix["allocation_sizes"]))
        critical = family in LATENCY_CRITICAL_FAMILIES and u_critical < mix["latency_critical_share"]
        specs.append(
            VMSpec(
                vm_id=f"vm-{i + 1:04d}",
                family=family,
                allocated_mib=allocated,
                min_mib=min(256, allocated // 4),
                latency_critical=bool(critical),
            )
        )
    return specs


def vm_rng(seed, index, spec):
    """The Generator that drives demand for VM `index` of a fleet with this seed."""
    return np.random.default_rng(
        [int(seed), int(index), FAMILY_ORDER.index(spec.family), int(spec.allocated_mib)]
    )


def demand_matrix(specs, ticks, seed, start_tick=0, scenario=None):
    """True demand for a fleet: array of shape (ticks, n) in MiB.

    Column i depends only on (seed, i, spec). Window stable:
    demand_matrix(s, T, seed)[a:b] equals demand_matrix(s, b - a, seed, start_tick=a).
    This is done by generating from tick 0 to start_tick + ticks and slicing, so
    the cost grows with start_tick (about 0.5 ms per VM per 1000 ticks).

    Pass `scenario` so scenario-level effects apply; today that is the regime
    shift of the "drifting" scenario. With scenario=None no regime shift is applied.
    """
    if seed < 0 or start_tick < 0 or ticks < 0:
        raise ValueError("seed, start_tick and ticks must be non-negative")
    if scenario is not None and scenario not in SCENARIO_MIXES:
        raise ValueError(f"Unknown scenario {scenario!r}. Expected one of {SCENARIO_ORDER}.")
    shift = scenario is not None and SCENARIO_MIXES[scenario]["regime_shift"]
    total = int(start_tick) + int(ticks)
    out = np.empty((int(ticks), len(specs)), dtype=np.float64)
    for i, spec in enumerate(specs):
        column = generate_demand(spec.family, spec.allocated_mib, total, vm_rng(seed, i, spec))
        if shift:
            shift_rng = np.random.default_rng([int(seed), i, _REGIME_STREAM])
            column = apply_regime_shift(column, spec.allocated_mib, shift_rng)
        out[:, i] = column[int(start_tick) :]
    return out
