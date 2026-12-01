"""Analysis 4: reclaim versus latency frontier, sweeping each strategy's own knob.

Every setting runs on the same fleets, demand and noise as the others
(benchmark sizes, seeds averaged). A point is (mean reclaimed GiB, p99
inflation %). For each family we report the most memory it reclaims while
keeping p99 inflation within the 5% latency budget, and whether MemoryOS
dominates each baseline point: some MemoryOS setting reclaims at least as much
with p99 inflation no higher.
"""

from engine.metrics import static_reference, summarize
from engine.simulator import simulate

from .common import MIB_PER_GIB, fleet, mean_sd, roomy_host, strategy

FAMILY_KNOBS = {
    "reactive_balloon": "headroom",
    "pressure_feedback": "step_mib",
    "free_page_reporting": "report_delay_ticks",
    "memoryos": "risk_budget x headroom_pct",
}


def settings_for(cfg):
    out = []
    for h in cfg.frontier_reactive_headroom:
        out.append(("reactive_balloon", {"headroom": h}, f"headroom {h:g}"))
    for s in cfg.frontier_pressure_step:
        out.append(("pressure_feedback", {"step_mib": s}, f"step {s:g} MiB"))
    for d in cfg.frontier_fpr_delay:
        out.append(("free_page_reporting", {"report_delay_ticks": d}, f"delay {d:g} ticks"))
    for h in cfg.frontier_memoryos_headroom:
        for r in cfg.frontier_memoryos_risk:
            out.append(("memoryos", {"risk_budget": r, "headroom_pct": h}, f"risk {r * 100:g}%, headroom {h:g}%"))
    return out


def run(cfg, forecaster):
    settings = settings_for(cfg)
    per_seed = []
    for scenario in cfg.frontier_scenarios:
        for seed in cfg.frontier_seeds:
            specs, demand, _ = fleet(scenario, cfg.bench_vms, seed, cfg.bench_ticks)
            host = roomy_host(specs, cfg.capacity_factor)
            ref_p99, ref_peak, _ = static_reference(specs, demand, host, rng_seed=int(seed))
            for family, params, label in settings:
                strat = strategy(family, forecaster=forecaster, **params)
                result = simulate(specs, demand, strat, host, rng_seed=int(seed), record_vm_series=False)
                s = summarize(
                    result,
                    capacity_mib=host.capacity_mib,
                    static_p99_ms=ref_p99,
                    static_peak_committed_mib=ref_peak,
                    latency_budget_pct=cfg.latency_budget_pct,
                )
                per_seed.append(
                    {
                        "scenario": scenario,
                        "seed": int(seed),
                        "family": family,
                        "setting": label,
                        "params": dict(params),
                        "mean_reclaimed_gib": s["mean_reclaimed_mib"] / MIB_PER_GIB,
                        "p99_inflation_pct": s["p99_inflation_pct"],
                        "squeeze_rate_pct": s["squeeze_rate"] * 100.0,
                        "emergency_deflates": int(s["emergency_deflates"]),
                        "oom_kills": int(s["oom_kills"]),
                        "host_overflow_ticks": int(s["host_overflow_ticks"]),
                        "slo_met": bool(s["slo_met"]),
                    }
                )

    points = []
    for scenario in cfg.frontier_scenarios:
        for family, params, label in settings:
            mine = [r for r in per_seed if r["scenario"] == scenario and r["setting"] == label and r["family"] == family]
            point = {"scenario": scenario, "family": family, "setting": label, "params": dict(params), "seeds": len(mine)}
            for metric in ("mean_reclaimed_gib", "p99_inflation_pct", "squeeze_rate_pct", "emergency_deflates"):
                point[metric], _ = mean_sd(r[metric] for r in mine)
            point["oom_kills"] = int(sum(r["oom_kills"] for r in mine))
            point["host_overflow_ticks"] = int(sum(r["host_overflow_ticks"] for r in mine))
            point["slo_met_count"] = int(sum(1 for r in mine if r["slo_met"]))
            point["within_latency_budget"] = point["p99_inflation_pct"] <= cfg.latency_budget_pct
            points.append(point)

    # Dominance: is there a MemoryOS point with >= reclaim and <= p99 for each baseline point?
    for p in points:
        if p["family"] == "memoryos":
            p["dominated_by_memoryos"] = None
            p["dominating_setting"] = None
            continue
        rivals = [
            m
            for m in points
            if m["family"] == "memoryos"
            and m["scenario"] == p["scenario"]
            and m["mean_reclaimed_gib"] >= p["mean_reclaimed_gib"]
            and m["p99_inflation_pct"] <= p["p99_inflation_pct"]
        ]
        p["dominated_by_memoryos"] = bool(rivals)
        p["dominating_setting"] = max(rivals, key=lambda m: m["mean_reclaimed_gib"])["setting"] if rivals else None

    best = []
    for scenario in cfg.frontier_scenarios:
        for family in FAMILY_KNOBS:
            fam = [p for p in points if p["scenario"] == scenario and p["family"] == family]
            ok = [p for p in fam if p["within_latency_budget"]]
            top = max(ok, key=lambda p: p["mean_reclaimed_gib"]) if ok else None
            row = {
                "scenario": scenario,
                "family": family,
                "knob": FAMILY_KNOBS[family],
                "settings_tried": len(fam),
                "settings_within_budget": len(ok),
                "best_setting": top["setting"] if top else "none",
                "max_reclaimed_gib_within_budget": top["mean_reclaimed_gib"] if top else None,
                "p99_inflation_pct_at_best": top["p99_inflation_pct"] if top else None,
                "squeeze_rate_pct_at_best": top["squeeze_rate_pct"] if top else None,
                "oom_kills_at_best": top["oom_kills"] if top else None,
                "host_overflow_ticks_at_best": top["host_overflow_ticks"] if top else None,
            }
            if family != "memoryos":
                row["points_dominated_by_memoryos"] = int(sum(1 for p in fam if p["dominated_by_memoryos"]))
            best.append(row)
    return {
        "settings": {
            "scenarios": list(cfg.frontier_scenarios),
            "seeds": list(cfg.frontier_seeds),
            "vms": cfg.bench_vms,
            "ticks": cfg.bench_ticks,
            "capacity_factor": cfg.capacity_factor,
            "latency_budget_pct": cfg.latency_budget_pct,
            "knobs": FAMILY_KNOBS,
        },
        "points": points,
        "best": best,
        "per_seed": per_seed,
    }
