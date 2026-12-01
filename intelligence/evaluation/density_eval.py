"""Analysis 5: how many VMs of a scenario fit on one host under the SLO (engine.density.max_density).

The host has `density_host_gib` GiB of memory minus the same 2 GiB host reserve
the benchmark runner uses. The search is a binary search over prefix fleets
that assumes meeting the SLO with N VMs implies meeting it with fewer, so each
answer is an estimate. A result equal to the search cap means "at least that many".
"""

import time

from engine.baselines import BASELINE_DEFAULTS
from engine.density import max_density
from engine.metrics import static_reference, summarize
from engine.simulator import simulate
from engine.types import HostConfig
from engine.workloads import demand_matrix, make_fleet

from .benchmark_eval import STRATEGY_ORDER
from .common import strategy
from .config import HOST_RESERVE_MIB


def slo_at(scenario, factory, n, capacity, seed, ticks, latency_budget_pct):
    """The SLO check max_density makes, at one fleet size n (for explaining an answer)."""
    if n < 1:
        return None
    specs = make_fleet(scenario, n, seed)
    demand = demand_matrix(specs, ticks, seed, scenario=scenario)
    host = HostConfig(capacity_mib=int(capacity))
    ref_p99, ref_peak, _ = static_reference(specs, demand, host, rng_seed=seed)
    result = simulate(specs, demand, factory(), host, rng_seed=seed, record_vm_series=False)
    row = summarize(result, capacity_mib=capacity, static_p99_ms=ref_p99, static_peak_committed_mib=ref_peak,
                    latency_budget_pct=latency_budget_pct)
    return {
        "n": int(n),
        "slo_met": bool(row["slo_met"]),
        "p99_inflation_pct": row["p99_inflation_pct"],
        "oom_kills": int(row["oom_kills"]),
        "host_overflow_ticks": int(row["host_overflow_ticks"]),
        "emergency_deflates": int(row["emergency_deflates"]),
    }


def run(cfg, forecaster):
    capacity = int(cfg.density_host_gib * 1024 - HOST_RESERVE_MIB)
    rows = []
    for scenario in cfg.density_scenarios:
        static_n = None
        for name in STRATEGY_ORDER:
            if name == "memoryos":
                params = dict(cfg.memoryos_params)

                def factory(params=params):
                    return strategy("memoryos", forecaster=forecaster, **params)
            else:
                params = dict(BASELINE_DEFAULTS[name])

                def factory(name=name, params=params):
                    return strategy(name, **params)

            started = time.perf_counter()
            n = max_density(
                scenario,
                factory,
                capacity,
                cfg.density_seed,
                cfg.density_ticks,
                latency_budget_pct=cfg.latency_budget_pct,
                n_low=4,
                n_high=cfg.density_n_high,
            )
            seconds = time.perf_counter() - started
            if name == "static":
                static_n = n
            at_static = None
            if name != "static" and static_n:
                at_static = slo_at(scenario, factory, static_n, capacity, cfg.density_seed, cfg.density_ticks,
                                   cfg.latency_budget_pct)
            rows.append(
                {
                    "scenario": scenario,
                    "strategy": name,
                    "max_vms": int(n),
                    "hit_search_cap": bool(n >= cfg.density_n_high),
                    "gain_vs_static_pct": None if not static_n else (n / static_n - 1.0) * 100.0,
                    "search_seconds": seconds,
                    "at_static_count": at_static,
                    "slo_met_at_static_count": None if not at_static else at_static["slo_met"],
                    "p99_inflation_pct_at_static_count": None if not at_static else at_static["p99_inflation_pct"],
                }
            )
    return {
        "settings": {
            "scenarios": list(cfg.density_scenarios),
            "seed": cfg.density_seed,
            "ticks": cfg.density_ticks,
            "host_gib": cfg.density_host_gib,
            "host_reserve_mib": HOST_RESERVE_MIB,
            "capacity_mib": capacity,
            "n_high": cfg.density_n_high,
            "latency_budget_pct": cfg.latency_budget_pct,
            "memoryos_params": dict(cfg.memoryos_params),
        },
        "rows": rows,
    }
