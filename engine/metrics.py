"""Benchmark metrics and head-to-head comparisons on the digital twin.

The latency reference for every comparison is static allocation on a host that
never forces it below its allocation (enforce_capacity=False) and never
overflows (capacity at least the sum of allocations), see reference_host().
That is the latency tenants would see if they got all the memory they asked
for, so p99 inflation measures what a strategy costs them.
"""

import dataclasses
import math

import numpy as np

from .baselines import StaticAllocation
from .simulator import simulate
from .types import HISTORY_TICKS

SUMMARY_KEYS = (
    "strategy",
    "mean_reclaimed_mib",
    "peak_committed_mib",
    "effective_density",
    "density_gain_pct",
    "p99_latency_ms",
    "p99_inflation_pct",
    "oom_kills",
    "squeeze_rate",
    "host_overflow_ticks",
    "emergency_deflates",
    "forecast_miss_rate",
    "slo_met",
    "mean_backed_mib",
    "peak_backed_mib",
)


def _latency_samples(result):
    if result.latency_samples is not None:
        return np.asarray(result.latency_samples)
    if result.latency_ms is not None:
        return np.asarray(result.latency_ms).ravel()
    return np.zeros(0)


def p99_latency(result):
    """99th percentile of every VM-tick latency in a SimResult, in ms (NaN if empty)."""
    samples = _latency_samples(result)
    return float(np.percentile(samples, 99)) if samples.size else math.nan


def lowest_free_mib(result, percentile=10.0):
    """Percentile over VMs of each VM's lowest free memory during a run, in MiB.

    Free memory is SimResult.available_mib: what the guest could still use,
    the memory it could see minus its working set (0 while it ran short).
    None when the run kept no per-VM series or has no ticks or VMs.
    """
    available = getattr(result, "available_mib", None)
    if available is None:
        return None
    available = np.asarray(available, dtype=np.float64)
    if available.ndim != 2 or available.size == 0:
        return None
    return float(np.percentile(available.min(axis=0), percentile))


def default_warmup_ticks(result):
    """Ticks excluded from peak committed memory: the balloon ramp after a cold start.

    A run that starts at tick 0 begins with every limit at its allocation, so
    for enforcing strategies the first ticks are always at static's level. The
    peak used for density skips min(HISTORY_TICKS, ticks // 4) ticks in that
    case. Runs that resume a live twin (start_tick > 0) skip nothing.
    """
    if result.start_tick != 0:
        return 0
    return min(HISTORY_TICKS, result.ticks // 4)


def summarize(
    result,
    *,
    capacity_mib,
    static_p99_ms=None,
    static_peak_committed_mib=None,
    latency_budget_pct=5.0,
    warmup_ticks=None,
):
    """Reduce a SimResult to the fields of benchmarks.BenchmarkResult (except timeseries).

    effective_density = n_vms * capacity_mib / peak_committed_mib: how many VMs
    of this mix the host could hold if it packed them by peak committed memory.
    The peak skips the cold-start ramp (see default_warmup_ticks; pass
    warmup_ticks=0 to include it). density_gain_pct compares effective density
    with static allocation's (static_peak_committed_mib) and is 0.0 for static
    itself or when no reference is given. mean_reclaimed_mib covers every tick,
    ramp included. p99_latency_ms is 0.0 when there are no latency samples
    (zero ticks or zero VMs). p99_inflation_pct is relative to static_p99_ms
    (0.0 when missing). slo_met requires no OOM kills, no host overflow ticks and p99
    inflation within latency_budget_pct. mean_backed_mib and peak_backed_mib
    are the host memory actually backing guests (summed over VMs, every tick)
    when the run used host.lazy_backing, and None otherwise.
    """
    committed = np.asarray(result.committed_mib, dtype=np.float64)
    skip = default_warmup_ticks(result) if warmup_ticks is None else int(warmup_ticks)
    steady = committed[skip:] if committed.size > skip else committed
    peak = float(steady.max()) if steady.size else 0.0
    density = result.n_vms * float(capacity_mib) / peak if peak > 0 else 0.0
    is_static = result.strategy == "static"
    if is_static or not static_peak_committed_mib or peak <= 0:
        density_gain = 0.0
    else:
        density_gain = (float(static_peak_committed_mib) / peak - 1.0) * 100.0
    p99 = p99_latency(result)
    if not math.isfinite(p99):
        # No latency samples (zero ticks or zero VMs). NaN is not valid JSON
        # and cannot be stored in a non-null float column, so report 0.0.
        p99 = 0.0
    if static_p99_ms and static_p99_ms > 0 and math.isfinite(static_p99_ms) and p99 > 0:
        inflation = (p99 / float(static_p99_ms) - 1.0) * 100.0
    else:
        inflation = 0.0
    vm_ticks = result.ticks * result.n_vms
    squeeze_rate = float(np.sum(result.squeezed_count)) / vm_ticks if vm_ticks else 0.0
    if result.forecast_checks:
        miss_rate = float(result.forecast_misses) / float(result.forecast_checks)
    else:
        miss_rate = None
    oom = int(result.oom_kills)
    overflow = int(result.host_overflow_ticks)
    backed = getattr(result, "backed_mib", None)
    backed = None if backed is None else np.asarray(backed, dtype=np.float64)
    has_backed = backed is not None and backed.size > 0
    return {
        "strategy": result.strategy,
        "mean_reclaimed_mib": float(np.mean(result.reclaimed_mib)) if result.ticks else 0.0,
        "peak_committed_mib": peak,
        "effective_density": float(density),
        "density_gain_pct": float(density_gain),
        "p99_latency_ms": p99,
        "p99_inflation_pct": float(inflation),
        "oom_kills": oom,
        "squeeze_rate": squeeze_rate,
        "host_overflow_ticks": overflow,
        "emergency_deflates": int(getattr(result, "emergency_deflates", 0)),
        "forecast_miss_rate": miss_rate,
        "slo_met": bool(oom == 0 and inflation <= latency_budget_pct and overflow == 0),
        "mean_backed_mib": float(np.mean(backed)) if has_backed else None,
        "peak_backed_mib": float(np.max(backed)) if has_backed else None,
    }


def reference_host(specs, host):
    """The host used for the static reference: same model constants, never constrained.

    enforce_capacity is off, so static is never squeezed by the allocator, and
    capacity is raised to at least the sum of allocations, so static never
    overflows the host either. Without the second part an overcommitted host
    would add overflow latency (and host OOM) to the reference itself, which
    inflates the reference p99 and hides a candidate's real latency cost.
    When the fleet already fits, the reference host equals `host` with
    enforce_capacity=False.
    """
    total = int(math.ceil(float(np.sum([s.allocated_mib for s in specs])))) if specs else 0
    return dataclasses.replace(host, enforce_capacity=False, capacity_mib=max(int(host.capacity_mib), total))


def static_reference(specs, demand, host, rng_seed=0):
    """Reference numbers from static allocation on a host that never constrains it.

    Returns (p99_latency_ms, peak_committed_mib, SimResult). The run uses
    reference_host(), so the reference is what tenants see with their full
    allocation on an uncongested host, even when the real host is overcommitted.
    The peak is the sum of allocations (static's committed memory at every tick).
    """
    specs = list(specs)
    result = simulate(
        specs, demand, StaticAllocation(), reference_host(specs, host), rng_seed=rng_seed, record_vm_series=False
    )
    peak = float(np.max(result.committed_mib)) if result.ticks else float(np.sum(result.allocated_mib))
    return p99_latency(result), peak, result


def _bucket(values, starts, total, how):
    values = np.asarray(values, dtype=np.float64)
    if how == "max":
        return np.maximum.reduceat(values, starts)
    counts = np.diff(np.append(starts, total))
    return np.add.reduceat(values, starts) / counts


def downsample(result, max_points=240):
    """Chart series of a SimResult reduced to at most max_points buckets.

    Returns lists: tick (first tick of each bucket), committed_mib, used_mib,
    reclaimed_mib and host_pressure (bucket means) and squeezed_count (bucket max).
    """
    ticks = result.ticks
    keys = ("tick", "committed_mib", "used_mib", "reclaimed_mib", "host_pressure", "squeezed_count")
    if ticks == 0:
        return {key: [] for key in keys}
    size = max(1, math.ceil(ticks / max(1, int(max_points))))
    starts = np.arange(0, ticks, size)
    series = {"tick": [int(result.start_tick + s) for s in starts]}
    for key in ("committed_mib", "used_mib", "reclaimed_mib", "host_pressure"):
        series[key] = [round(float(v), 3) for v in _bucket(getattr(result, key), starts, ticks, "mean")]
    series["squeezed_count"] = [int(v) for v in _bucket(result.squeezed_count, starts, ticks, "max")]
    return series


def run_comparison(specs, demand, host, strategies, latency_budget_pct=5.0, rng_seed=0, max_points=240):
    """Run several strategies on identical demand and noise; return {name: summary}.

    "static" always runs first (a StaticAllocation is added when absent) and its
    row reports static on this host as configured. The latency and density
    reference is static_reference(), i.e. static that is never squeezed and
    never overflows, so a static row on an overcommitted host shows its own
    inflation honestly. Every summary also carries "timeseries" from downsample().
    """
    specs = list(specs)
    order = ["static"] + [name for name in strategies if name != "static"]
    ref_p99, ref_peak, ref_result = static_reference(specs, demand, host, rng_seed=rng_seed)
    fits = float(np.sum([s.allocated_mib for s in specs])) <= host.capacity_mib
    rows = {}
    for name in order:
        strategy = strategies.get(name) if name in strategies else StaticAllocation()
        if name == "static" and type(strategy) is StaticAllocation and fits:
            # On a host that fits the fleet the reference run is the same run.
            result = ref_result
        else:
            result = simulate(specs, demand, strategy, host, rng_seed=rng_seed, record_vm_series=False)
        row = summarize(
            result,
            capacity_mib=host.capacity_mib,
            static_p99_ms=ref_p99,
            static_peak_committed_mib=ref_peak,
            latency_budget_pct=latency_budget_pct,
        )
        row["timeseries"] = downsample(result, max_points=max_points)
        rows[name] = row
    return rows
