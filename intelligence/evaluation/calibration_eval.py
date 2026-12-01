"""Analysis 2: calibration before and after adaptive conformal inference (ACI).

The MemoryOS controller runs closed loop in the twin twice per setting:

* before: adaptive=False, plain sliding-window split conformal (the miss level stays at the budget);
* after: adaptive=True, ACI adjusts each VM's miss level online (alpha_t += gamma * (alpha - err_t)).

Everything else (forecaster, headroom, fleet, noise seed) is identical. The
miss rate is the controller's own count: a bound is missed when the peak
observed working-set estimate over the next HORIZON ticks exceeds it (capped at
the allocation). We also score the same bounds against the true demand, and
the worst 240-check window per VM, because ACI only promises the long-run rate.
"""

import numpy as np

from engine.forecasting import HORIZON
from engine.memoryos_strategy import MemoryOSStrategy
from engine.simulator import simulate

from .common import MIB_PER_GIB, fleet, mean_sd, roomy_host


class TracedMemoryOS(MemoryOSStrategy):
    """MemoryOSStrategy that records, per tick and VM, whether a bound was scored and whether it was missed."""

    def reset(self, specs, host):
        super().reset(specs, host)
        self._trace_misses = []
        self._trace_checks = []
        self._prev = (np.zeros(self.n, dtype=np.int64), np.zeros(self.n, dtype=np.int64))

    def decide(self, obs):
        decision = super().decide(obs)
        conformal = self.conformal
        misses, checks = conformal.misses.copy(), conformal.checks.copy()
        prev_m, prev_c = self._prev
        if prev_m.shape != misses.shape:
            prev_m, prev_c = np.zeros_like(misses), np.zeros_like(checks)
        self._trace_misses.append(misses - prev_m)
        self._trace_checks.append(checks - prev_c)
        self._prev = (misses, checks)
        return decision

    def trace(self):
        """(misses, checks) as (ticks, n) int arrays."""
        return np.array(self._trace_misses), np.array(self._trace_checks)


def worst_window_rates(misses, checks, window):
    """Per VM, the highest miss rate over any `window` consecutive scored bounds ((n,) array, NaN if too few)."""
    n = misses.shape[1]
    out = np.full(n, np.nan)
    for i in range(n):
        scored = misses[checks[:, i] > 0, i].astype(np.float64)
        if scored.size < window:
            continue
        csum = np.concatenate([[0.0], np.cumsum(scored)])
        out[i] = float(np.max(csum[window:] - csum[:-window])) / window
    return out


def true_demand_miss_rate(result):
    """Share of bounds exceeded by the TRUE peak demand over the next HORIZON ticks (capped at allocation)."""
    upper = result.forecast_upper_mib
    demand = np.minimum(result.demand_mib, result.allocated_mib[None, :])
    ticks = demand.shape[0]
    if upper is None or ticks <= HORIZON:
        return None
    future = np.max(np.stack([demand[1 + j : ticks - HORIZON + 1 + j] for j in range(HORIZON)]), axis=0)
    bound = upper[: ticks - HORIZON]
    valid = np.isfinite(bound)
    return float(np.mean(future[valid] > bound[valid])) if valid.any() else None


def _run_one(cfg, forecaster, scenario, seed, budget, adaptive):
    specs, demand, _ = fleet(scenario, cfg.cal_vms, seed, cfg.cal_ticks)
    host = roomy_host(specs, cfg.capacity_factor)
    strat = TracedMemoryOS(
        forecaster=forecaster, risk_budget=budget, headroom_pct=cfg.cal_headroom_pct, adaptive=adaptive
    )
    result = simulate(specs, demand, strat, host, rng_seed=int(seed), record_vm_series=True)
    misses, checks = strat.trace()
    worst = worst_window_rates(misses, checks, cfg.cal_window)
    finite_worst = worst[np.isfinite(worst)]
    vm_ticks = result.ticks * result.n_vms
    return {
        "scenario": scenario,
        "seed": int(seed),
        "risk_budget": float(budget),
        "mode": "aci" if adaptive else "split",
        "misses": int(result.forecast_misses or 0),
        "checks": int(result.forecast_checks or 0),
        "miss_rate": (result.forecast_misses / result.forecast_checks) if result.forecast_checks else None,
        "true_demand_miss_rate": true_demand_miss_rate(result),
        "worst_window_miss_rate": float(finite_worst.max()) if finite_worst.size else None,
        "median_vm_worst_window": float(np.median(finite_worst)) if finite_worst.size else None,
        "vms_worst_window_over_2x": int(np.sum(finite_worst > 2 * budget)),
        "mean_reclaimed_gib": float(np.mean(result.reclaimed_mib)) / MIB_PER_GIB,
        "squeeze_rate": float(np.sum(result.squeezed_count)) / vm_ticks if vm_ticks else 0.0,
        "emergency_deflates": int(result.emergency_deflates),
        "oom_kills": int(result.oom_kills),
    }


def run(cfg, forecaster):
    per_seed = []
    for scenario in cfg.cal_scenarios:
        for budget in cfg.cal_budgets:
            for adaptive in (False, True):
                for seed in cfg.seeds:
                    per_seed.append(_run_one(cfg, forecaster, scenario, seed, budget, adaptive))

    rows = []
    for scenario in cfg.cal_scenarios:
        for budget in cfg.cal_budgets:
            for mode in ("split", "aci"):
                mine = [r for r in per_seed if r["scenario"] == scenario and r["risk_budget"] == budget and r["mode"] == mode]
                misses = sum(r["misses"] for r in mine)
                checks = sum(r["checks"] for r in mine)
                pooled = misses / checks if checks else None
                rate_mean, rate_sd = mean_sd(r["miss_rate"] for r in mine)
                reclaim, reclaim_sd = mean_sd(r["mean_reclaimed_gib"] for r in mine)
                squeeze, _ = mean_sd(r["squeeze_rate"] for r in mine)
                true_rate, _ = mean_sd(r["true_demand_miss_rate"] for r in mine)
                worst_values = [r["worst_window_miss_rate"] for r in mine if r["worst_window_miss_rate"] is not None]
                median_worst, _ = mean_sd(r["median_vm_worst_window"] for r in mine)
                rows.append(
                    {
                        "scenario": scenario,
                        "risk_budget": budget,
                        "mode": mode,
                        "seeds": len(mine),
                        "miss_rate": pooled,
                        "miss_rate_sd": rate_sd,
                        "miss_rate_over_target": None if pooled is None else pooled / budget,
                        "abs_calibration_error": None if pooled is None else abs(pooled - budget),
                        "true_demand_miss_rate": true_rate,
                        "worst_window_miss_rate": max(worst_values) if worst_values else None,
                        "median_vm_worst_window": median_worst,
                        "vms_worst_window_over_2x": int(sum(r["vms_worst_window_over_2x"] for r in mine)),
                        "vm_runs": int(cfg.cal_vms * len(mine)),
                        "mean_reclaimed_gib": reclaim,
                        "mean_reclaimed_gib_sd": reclaim_sd,
                        "squeeze_rate": squeeze,
                        "emergency_deflates": int(sum(r["emergency_deflates"] for r in mine)),
                        "oom_kills": int(sum(r["oom_kills"] for r in mine)),
                    }
                )
    return {
        "settings": {
            "scenarios": list(cfg.cal_scenarios),
            "seeds": list(cfg.seeds),
            "vms": cfg.cal_vms,
            "ticks": cfg.cal_ticks,
            "risk_budgets": list(cfg.cal_budgets),
            "window_checks": cfg.cal_window,
            "headroom_pct": cfg.cal_headroom_pct,
            "capacity_factor": cfg.capacity_factor,
        },
        "rows": rows,
        "per_seed": per_seed,
    }
