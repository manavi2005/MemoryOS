"""Analysis 3: closed-loop head-to-head of every strategy on every scenario.

Each (scenario, seed) runs engine.metrics.run_comparison: identical demand and
noise for all five strategies, latency and density measured against static
allocation on a host that never squeezes or overflows it. Baselines use
BASELINE_DEFAULTS; MemoryOS uses risk budget 2% and headroom 10% with the
trained forecaster. The host holds 1.1 times the fleet's total allocation.
"""

import numpy as np

from engine.baselines import BASELINE_DEFAULTS
from engine.catalog import STRATEGIES
from engine.metrics import run_comparison
from engine.simulator import simulate

from .common import MIB_PER_GIB, fleet, mean_sd, roomy_host, strategy

STRATEGY_ORDER = ("static", "reactive_balloon", "free_page_reporting", "pressure_feedback", "memoryos")


def build_all(forecaster, memoryos_params):
    strategies = {name: strategy(name, **BASELINE_DEFAULTS[name]) for name in STRATEGY_ORDER if name != "memoryos"}
    strategies["memoryos"] = strategy("memoryos", forecaster=forecaster, **memoryos_params)
    return strategies


def _run_row(scenario, seed, name, summary, ticks, n_vms, capacity_mib, allocated_mib):
    miss = summary.get("forecast_miss_rate")
    mean_committed = allocated_mib - summary["mean_reclaimed_mib"]
    return {
        "scenario": scenario,
        "seed": int(seed),
        "strategy": name,
        "label": STRATEGIES.get(name, name),
        "vm_count": n_vms,
        "ticks": ticks,
        "capacity_mib": capacity_mib,
        "mean_reclaimed_gib": summary["mean_reclaimed_mib"] / MIB_PER_GIB,
        "allocated_gib": allocated_mib / MIB_PER_GIB,
        "peak_committed_gib": summary["peak_committed_mib"] / MIB_PER_GIB,
        "peak_minus_mean_committed_gib": (summary["peak_committed_mib"] - mean_committed) / MIB_PER_GIB,
        "density_gain_pct": summary["density_gain_pct"],
        "p99_latency_ms": summary["p99_latency_ms"],
        "p99_inflation_pct": summary["p99_inflation_pct"],
        "squeeze_rate_pct": summary["squeeze_rate"] * 100.0,
        "emergency_deflates": int(summary["emergency_deflates"]),
        "oom_kills": int(summary["oom_kills"]),
        "host_overflow_ticks": int(summary["host_overflow_ticks"]),
        "forecast_miss_rate_pct": None if miss is None else miss * 100.0,
        "slo_met": bool(summary["slo_met"]),
    }


AGG_METRICS = (
    "mean_reclaimed_gib",
    "density_gain_pct",
    "p99_inflation_pct",
    "squeeze_rate_pct",
    "emergency_deflates",
    "oom_kills",
    "host_overflow_ticks",
    "forecast_miss_rate_pct",
    "peak_minus_mean_committed_gib",
)


def aggregate(runs, group_label):
    rows = []
    for name in STRATEGY_ORDER:
        mine = [r for r in runs if r["strategy"] == name]
        if not mine:
            continue
        row = {"scenario": group_label, "strategy": name, "label": STRATEGIES.get(name, name), "runs": len(mine)}
        for metric in AGG_METRICS:
            row[metric], row[metric + "_sd"] = mean_sd(r[metric] for r in mine)
        row["slo_met_count"] = int(sum(1 for r in mine if r["slo_met"]))
        rows.append(row)
    return rows


INSTANT_JUMP_FRACTION = 0.15  # a one-tick rise above this share of the allocation counts as an instant burst


def emergency_breakdown(specs, demand, host, forecaster, memoryos_params, seed):
    """Where MemoryOS's emergency deflates happen: per workload family, and how many follow an instant burst.

    Re-runs the same MemoryOS configuration with per-VM series (same demand and
    noise seed, so the run is identical) and finds the VM-ticks where the
    shortfall exceeded the guest OOM threshold, exactly as the simulator does.
    """
    result = simulate(
        specs, demand, strategy("memoryos", forecaster=forecaster, **memoryos_params), host,
        rng_seed=int(seed), record_vm_series=True,
    )
    d = result.demand_mib
    limit = result.limit_mib
    allocated = result.allocated_mib
    shortfall = np.maximum(d - limit, 0.0) / np.maximum(d, 1.0)
    events = shortfall > host.guest_oom_threshold
    jump = np.zeros_like(d)
    jump[1:] = (d[1:] - d[:-1]) / allocated[None, :]
    instant = events & (jump > INSTANT_JUMP_FRACTION)
    uncovered = np.zeros_like(events)
    upper = result.forecast_upper_mib
    uncovered[1:] = events[1:] & (d[1:] > np.nan_to_num(upper[:-1], nan=np.inf))
    families = {}
    for i, spec in enumerate(specs):
        count = int(events[:, i].sum())
        if count:
            families[spec.family] = families.get(spec.family, 0) + count
    return {
        "events": int(events.sum()),
        "simulator_count": int(result.emergency_deflates),
        "instant_burst_events": int(instant.sum()),
        "above_previous_bound_events": int(uncovered.sum()),
        "by_family": families,
        "mean_jump_frac_at_event": float(jump[events].mean()) if events.any() else None,
    }


def run(cfg, forecaster):
    runs = []
    breakdown = {}
    for scenario in cfg.scenarios:
        for seed in cfg.seeds:
            specs, demand, _ = fleet(scenario, cfg.bench_vms, seed, cfg.bench_ticks)
            host = roomy_host(specs, cfg.capacity_factor)
            summaries = run_comparison(
                specs,
                demand,
                host,
                build_all(forecaster, cfg.memoryos_params),
                latency_budget_pct=cfg.latency_budget_pct,
                rng_seed=int(seed),
            )
            for name in STRATEGY_ORDER:
                runs.append(
                    _run_row(scenario, seed, name, summaries[name], cfg.bench_ticks, len(specs), host.capacity_mib,
                             float(sum(spec.allocated_mib for spec in specs)))
                )
            one = emergency_breakdown(specs, demand, host, forecaster, cfg.memoryos_params, seed)
            total = breakdown.setdefault(
                scenario,
                {"events": 0, "simulator_count": 0, "instant_burst_events": 0, "above_previous_bound_events": 0,
                 "by_family": {}},
            )
            for key in ("events", "simulator_count", "instant_burst_events", "above_previous_bound_events"):
                total[key] += one[key]
            for family, count in one["by_family"].items():
                total["by_family"][family] = total["by_family"].get(family, 0) + count
    table = []
    for scenario in cfg.scenarios:
        table.extend(aggregate([r for r in runs if r["scenario"] == scenario], scenario))
    overall = aggregate(runs, "all scenarios")
    table.extend(overall)
    return {
        "settings": {
            "scenarios": list(cfg.scenarios),
            "seeds": list(cfg.seeds),
            "vms": cfg.bench_vms,
            "ticks": cfg.bench_ticks,
            "capacity_factor": cfg.capacity_factor,
            "memoryos_params": dict(cfg.memoryos_params),
            "baseline_params": {k: dict(v) for k, v in BASELINE_DEFAULTS.items()},
            "latency_budget_pct": cfg.latency_budget_pct,
        },
        "rows": table,
        "runs": runs,
        "memoryos_emergency_breakdown": breakdown,
        "instant_jump_fraction": INSTANT_JUMP_FRACTION,
    }
