"""CSV tables and the README for docs/evaluation, generated from the results dict of one run.

Every number is formatted from `results`, with one exception: LAZY_STATIC_CITATION, a dated
one-off result quoted in the density caveat until this command computes a lazy-static baseline.
"""

import json
from pathlib import Path

from .common import write_csv

STRATEGY_LABELS = {
    "static": "Static",
    "reactive_balloon": "Reactive balloon",
    "free_page_reporting": "Free page reporting",
    "pressure_feedback": "Pressure feedback",
    "memoryos": "MemoryOS",
}

# Typed in by hand, so it survives a rerun: a one-off check with the twin, run outside this command
# (see docs/validation/README.md). Remove it once the density analysis computes a lazy-static baseline.
LAZY_STATIC_CITATION = (
    "a one-off check with the twin on 1 December 2026 gave 25 to 29 VMs on ai_sandboxes and 28 to 40 on"
    " web_mix; not computed by this command yet"
)


# ---------------------------------------------------------------------------
# Formatting
# ---------------------------------------------------------------------------


def num(x, digits=2):
    if x is None:
        return "n/a"
    if isinstance(x, bool):
        return "yes" if x else "no"
    if isinstance(x, int):
        return f"{x:,}"
    return f"{x:,.{digits}f}"


def pct(fraction, digits=2):
    """A fraction shown as a percent."""
    return "n/a" if fraction is None else f"{fraction * 100:.{digits}f}%"


def pm(mean, sd, digits=2):
    if mean is None:
        return "n/a"
    return f"{mean:,.{digits}f} ± {(sd or 0.0):,.{digits}f}"


def duration(ticks):
    """Ticks (10 s each) as plain words: '40 minutes', '4 hours', '6 hours'."""
    minutes = ticks * 10 / 60
    if minutes < 120:
        return f"{minutes:g} minutes"
    return f"{minutes / 60:g} hours"


def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")


def table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "|".join("---" for _ in headers) + "|"]
    for row in rows:
        lines.append("| " + " | ".join(str(c).replace("|", "/").replace("\n", " ") for c in row) + " |")
    return "\n".join(lines)


def label(strategy):
    return STRATEGY_LABELS.get(strategy, strategy)


# ---------------------------------------------------------------------------
# CSV tables
# ---------------------------------------------------------------------------


def write_tables(out, results):
    out = Path(out)
    files = []
    f = results["forecasting"]
    files.append(write_csv(out / "forecasting.csv", f["rows"], [
        "scenario", "forecaster", "label", "fleets", "points", "pinball_q90", "raw_coverage",
        "calibrated_miss_rate", "calibrated_mean_bound_frac", "mean_realised_peak_frac", "bound_vs_best_pct",
    ]))
    files.append(write_csv(out / "forecasting_by_fleet.csv", f["per_fleet"], [
        "scenario", "seed", "forecaster", "points", "pinball_q90", "raw_coverage", "calibrated_miss_rate",
        "calibrated_mean_bound_frac", "mean_prediction_frac", "mean_realised_peak_frac",
    ]))
    c = results["calibration"]
    files.append(write_csv(out / "calibration.csv", c["rows"], [
        "scenario", "risk_budget", "mode", "seeds", "miss_rate", "miss_rate_sd", "miss_rate_over_target",
        "abs_calibration_error", "true_demand_miss_rate", "worst_window_miss_rate", "median_vm_worst_window",
        "vms_worst_window_over_2x", "vm_runs", "mean_reclaimed_gib", "mean_reclaimed_gib_sd", "squeeze_rate",
        "emergency_deflates", "oom_kills",
    ]))
    files.append(write_csv(out / "calibration_by_seed.csv", c["per_seed"], [
        "scenario", "seed", "risk_budget", "mode", "misses", "checks", "miss_rate", "true_demand_miss_rate",
        "worst_window_miss_rate", "median_vm_worst_window", "vms_worst_window_over_2x", "mean_reclaimed_gib",
        "squeeze_rate", "emergency_deflates", "oom_kills",
    ]))
    b = results["benchmark"]
    agg_cols = ["scenario", "strategy", "label", "runs"]
    for metric in ("mean_reclaimed_gib", "density_gain_pct", "p99_inflation_pct", "squeeze_rate_pct",
                   "emergency_deflates", "oom_kills", "host_overflow_ticks", "forecast_miss_rate_pct",
                   "peak_minus_mean_committed_gib"):
        agg_cols += [metric, metric + "_sd"]
    agg_cols.append("slo_met_count")
    files.append(write_csv(out / "benchmark.csv", b["rows"], agg_cols))
    files.append(write_csv(out / "benchmark_runs.csv", b["runs"], [
        "scenario", "seed", "strategy", "vm_count", "ticks", "capacity_mib", "allocated_gib", "mean_reclaimed_gib",
        "peak_committed_gib", "peak_minus_mean_committed_gib", "density_gain_pct", "p99_latency_ms", "p99_inflation_pct", "squeeze_rate_pct",
        "emergency_deflates", "oom_kills", "host_overflow_ticks", "forecast_miss_rate_pct", "slo_met",
    ]))
    fr = results["frontier"]
    files.append(write_csv(out / "frontier.csv", fr["points"], [
        "scenario", "family", "setting", "seeds", "mean_reclaimed_gib", "p99_inflation_pct", "squeeze_rate_pct",
        "emergency_deflates", "oom_kills", "host_overflow_ticks", "slo_met_count", "within_latency_budget",
        "dominated_by_memoryos", "dominating_setting",
    ]))
    files.append(write_csv(out / "frontier_best.csv", fr["best"], [
        "scenario", "family", "knob", "settings_tried", "settings_within_budget", "best_setting",
        "max_reclaimed_gib_within_budget", "p99_inflation_pct_at_best", "squeeze_rate_pct_at_best",
        "oom_kills_at_best", "host_overflow_ticks_at_best", "points_dominated_by_memoryos",
    ]))
    files.append(write_csv(out / "density.csv", results["density"]["rows"], [
        "scenario", "strategy", "max_vms", "hit_search_cap", "gain_vs_static_pct", "slo_met_at_static_count",
        "p99_inflation_pct_at_static_count", "search_seconds",
    ]))
    pol = results["language"]["policy"]
    rows = []
    llm_rows = {r["id"]: r for r in pol["llm"]["rows"]}
    for r in pol["rules"]["rows"]:
        row = {
            "id": r["id"], "category": r["category"], "text": r["text"], "route": r["route"], "outcome": r["outcome"],
            "passed": r["passed"], "fields_expected": r["fields_expected"], "fields_correct": r["fields_correct"],
            "expected": json.dumps(r["expected"], sort_keys=True), "got": json.dumps(r["got"], sort_keys=True),
            "expect_errors": r["expect_errors"], "errors": " / ".join(r["errors"]),
            "expect_unsupported": r["expect_unsupported"], "unsupported_requests": " / ".join(r["unsupported_requests"]),
            "warnings": len(r["warnings"]), "changed_fields": " ".join(r["changed_fields"]),
        }
        lr = llm_rows.get(r["id"])
        row["llm_route"] = lr["route"] if lr else "not run"
        row["llm_passed"] = lr["passed"] if lr else None
        row["llm_input_tokens"] = lr["input_tokens"] if lr else None
        row["llm_output_tokens"] = lr["output_tokens"] if lr else None
        row["llm_latency_ms"] = lr["latency_ms"] if lr else None
        rows.append(row)
    files.append(write_csv(out / "policy_compiler.csv", rows, list(rows[0]) if rows else ["id"]))
    ex = results["language"]["explanations"]
    files.append(write_csv(out / "explanations.csv", ex["injections"], [
        "scenario", "style", "injected", "absent_from_facts", "caught",
    ]))
    files.append(write_csv(out / "realistic_tests.csv", results["realistic"]["tests"], [
        "test", "input", "expected", "actual", "as_expected",
    ]))
    files.append(write_csv(out / "improvement.csv", results["improvement"]["rows"], [
        "scenario", "risk_budget", "before_miss_rate", "after_miss_rate", "before_abs_error", "after_abs_error",
        "closer_to_target", "before_worst_window", "after_worst_window", "before_reclaimed_gib",
        "after_reclaimed_gib", "before_squeeze_rate", "after_squeeze_rate",
    ]))
    return files


# ---------------------------------------------------------------------------
# README sections
# ---------------------------------------------------------------------------


def _header(results):
    meta = results["meta"]
    fc = results["forecaster"]
    mode = "quick (tiny sizes, for tests only)" if meta["quick"] else "full"
    lines = [
        "# MemoryOS evaluation",
        "",
        "Generated by `python manage.py evaluate_ai` from `results.json` in the same run. Do not edit by hand:"
        " rerun the command instead.",
        "",
        "**All results below come from the MemoryOS digital twin (`engine/`), a simulator of Firecracker microVM"
        " hosts. None of them is a measurement on a real host.** The first real Firecracker test did not reproduce"
        " the simulated reclaim: mean host memory was 2.9% higher than under static allocation, with no guest OOM"
        " kills (see [docs/validation/firecracker-results.md](../validation/firecracker-results.md))."
        " The twin's constants are modelling assumptions"
        " (see `engine/README.md`); deflate-on-OOM and the guest page cache are on, as in the twin's defaults,"
        " so a guest that runs short takes memory back from the balloon (an emergency deflate) instead of losing"
        " a process, and free page reporting counts page cache as held.",
        "",
        f"Run mode: {mode}. Total runtime: {num(results.get('runtime_seconds'), 1)} s"
        f" (compute {num(results.get('compute_seconds'), 1)} s).",
        "",
    ]
    if not fc["available"]:
        lines += [
            "**The trained forecaster was not installed** (`" + fc["model_path"] + "`), so every MemoryOS run here"
            " used the rolling-max fallback forecast (still conformally calibrated). Run"
            " `python manage.py train_forecaster` and rerun this command for the trained model's numbers.",
            "",
        ]
    return lines


def _method(results):
    meta = results["meta"]
    fc = results["forecaster"]
    b = results["benchmark"]["settings"]
    seeds = ", ".join(str(s) for s in meta["held_out_seeds"])
    train = ", ".join(str(s) for s in (fc.get("train_seeds") or [])) or "unknown"
    lines = [
        "## Method and seeds",
        "",
        f"* Held-out seeds: {seeds}. The forecaster in use is `{fc['model_path']}` ({fc['label']}, status"
        f" {fc['status']}); its metadata, read in this run, lists training fleet seeds {train}, so no evaluation"
        " fleet or demand trace was seen in training. The training run's own held-out metrics are kept in"
        f" `{fc['training_metrics_file']}` (written by `train_forecaster`); this README does not quote them.",
        f"* Hosts in analyses 2 to 4 hold {num(b['capacity_factor'], 1)} times the fleet's total allocation, so"
        " static allocation always fits and the capacity allocator never forces a squeeze.",
        "* Every strategy compared on a fleet sees the same demand and the same simulator noise (common random"
        " numbers), so differences come from the policies.",
        f"* Baselines use `engine.baselines.BASELINE_DEFAULTS`. MemoryOS uses risk budget"
        f" {pct(b['memoryos_params']['risk_budget'], 0)} and headroom {num(b['memoryos_params']['headroom_pct'], 0)}%"
        " with the trained forecaster unless a section says otherwise.",
        "* One tick is 10 seconds. A forecast bound covers the next 2 ticks.",
        f"* The language model was {'requested' if meta['llm_requested'] else 'not requested'} (`--llm`) and"
        f" {'is' if meta['llm_configured'] else 'is not'} configured on this machine.",
        "",
        "## Metric definitions",
        "",
        "* **Pinball loss (q=0.9)**: mean quantile loss of the predicted next-2-tick peak, in fractions of the"
        " allocation. Lower is better.",
        "* **Raw coverage**: share of intervals where the realised peak was at or below the raw prediction.",
        "* **Calibrated miss rate**: after adaptive conformal calibration at the risk budget, the share of"
        " intervals where the realised peak exceeded the bound. The target is the risk budget.",
        "* **Mean bound (memory reserved)**: the mean calibrated bound as a share of the VM's allocation. Lower"
        " means a tighter bound at the same risk, which leaves more room to overcommit.",
        "* **Forecast miss rate (closed loop)**: the controller's own count. A bound is missed when the peak"
        " observed working-set estimate over the next 2 ticks exceeds it (capped at the allocation). The"
        " true-demand miss rate scores the same bounds against the true demand.",
        "* **Worst 240-check window**: for each VM, the highest miss rate over any 240 consecutive scored bounds"
        " (40 minutes); the worst VM is reported.",
        "* **Reclaimed GiB**: mean over all ticks of the sum of allocations minus the sum of limits in force (for"
        " free page reporting, the host's bookkeeping of held memory). On a hypervisor that backs guest memory"
        " lazily (Firecracker, or QEMU without preallocation), this includes memory that static allocation never"
        " cost the host, so it is an upper bound on host memory saved, not a measurement of it.",
        "* **Density gain %**: how many more VMs of the mix the host could hold, packing by peak committed memory,"
        " compared with static allocation, whose committed memory is every VM's full allocation (no overcommit).",
        "* **p99 inflation %**: p99 of every VM-tick latency compared with static allocation on a host that never"
        " squeezes or overflows it.",
        "* **Squeeze rate %**: share of VM-ticks where demand exceeded the limit.",
        "* **Emergency deflates**: VM-ticks where a guest's shortfall passed 20% of its demand and it pulled memory"
        " back from the balloon (deflate-on-OOM). Each one is a latency stall.",
        "* **OOM kills**, **host overflow ticks**: guest or host out-of-memory kills, and ticks where resident"
        " memory exceeded host capacity.",
        f"* **SLO met**: no OOM kills, no host overflow ticks, and p99 inflation within"
        f" {num(meta['latency_budget_pct'], 0)}%.",
        "",
    ]
    return lines


def _forecasting(results):
    f = results["forecasting"]
    s = f["settings"]
    lines = [
        "## 1. Forecasting on held-out fleets",
        "",
        f"{len(s['scenarios'])} scenarios x seeds {', '.join(str(x) for x in s['seeds'])}, {s['vms_per_fleet']} VMs"
        f" x {s['ticks']} ticks per fleet, working-set noise {pct(s['wss_noise'], 0)}. Calibration replays"
        f" adaptive conformal at a {pct(s['risk_budget'], 0)} risk budget per fleet, as the controller does."
        " Table: `forecasting.csv` (per fleet: `forecasting_by_fleet.csv`).",
        "",
    ]
    if not s["model_available"]:
        lines += ["The trained model was not installed, so only the baseline forecasters are shown.", ""]
    rows = []
    for r in f["rows"]:
        rows.append([
            r["scenario"].replace("_", " "), r["label"], num(r["pinball_q90"], 4), pct(r["raw_coverage"], 1),
            pct(r["calibrated_miss_rate"], 2), pct(r["calibrated_mean_bound_frac"], 1),
            pct(r["mean_realised_peak_frac"], 1), ("+" if (r["bound_vs_best_pct"] or 0) > 0 else "") + num(r["bound_vs_best_pct"], 1) + "%",
        ])
    lines += [
        table(["Scenario", "Forecaster", "Pinball q0.9", "Raw coverage", "Calibrated miss rate",
               "Mean bound (of allocation)", "Mean realised peak", "Bound vs best"], rows),
        "",
        "![Memory reserved at the risk budget](forecasting_bound.png)",
        "",
    ]
    return lines


def _calibration(results):
    c = results["calibration"]
    s = c["settings"]
    rows = []
    for r in c["rows"]:
        rows.append([
            r["scenario"].replace("_", " "), pct(r["risk_budget"], 0),
            "after (ACI)" if r["mode"] == "aci" else "before (split)",
            f"{pct(r['miss_rate'])} ± {pct(r['miss_rate_sd'])}", num(r["miss_rate_over_target"], 2) + "x",
            pct(r["true_demand_miss_rate"]), pct(r["worst_window_miss_rate"], 1),
            f"{r['vms_worst_window_over_2x']} of {r['vm_runs']}",
            pm(r["mean_reclaimed_gib"], r["mean_reclaimed_gib_sd"]), pct(r["squeeze_rate"]),
        ])
    return [
        "## 2. Calibration before and after adaptive conformal inference",
        "",
        f"MemoryOS closed loop, {s['vms']} VMs x {s['ticks']} ticks ({duration(s['ticks'])}), seeds"
        f" {', '.join(str(x) for x in s['seeds'])}, headroom {num(s['headroom_pct'], 0)}%. Before: `adaptive=False`"
        " (sliding-window split conformal). After: `adaptive=True` (ACI). Miss rates are pooled over seeds; ±"
        " is the sd across seeds. Table: `calibration.csv` (per seed: `calibration_by_seed.csv`).",
        "",
        table(["Scenario", "Budget", "Mode", "Miss rate", "Realised / target", "True-demand miss",
               "Worst 240-check VM window", "VMs with a window over 2x budget", "Reclaimed GiB", "Squeeze rate"], rows),
        "",
        f"A {s['window_checks']}-check window at a 1% budget expects only {s['window_checks'] * 0.01:g} misses, so"
        f" {int(s['window_checks'] * 0.02) + 1} misses already exceed 2x the budget; the window columns are noisy at"
        " small budgets.",
        "",
        "![Target vs realised miss rate](calibration_target_vs_realised.png)",
        "",
    ]


def _benchmark(results):
    b = results["benchmark"]
    s = b["settings"]
    n = len(s["seeds"])
    rows = []
    for r in b["rows"]:
        rows.append([
            r["scenario"].replace("_", " "), label(r["strategy"]), pm(r["mean_reclaimed_gib"], r["mean_reclaimed_gib_sd"]),
            pm(r["density_gain_pct"], r["density_gain_pct_sd"], 1), pm(r["p99_inflation_pct"], r["p99_inflation_pct_sd"], 1),
            pm(r["squeeze_rate_pct"], r["squeeze_rate_pct_sd"], 2), pm(r["emergency_deflates"], r["emergency_deflates_sd"], 1),
            pm(r["oom_kills"], r["oom_kills_sd"], 1), pm(r["host_overflow_ticks"], r["host_overflow_ticks_sd"], 1),
            "n/a" if r["forecast_miss_rate_pct"] is None else pm(r["forecast_miss_rate_pct"], r["forecast_miss_rate_pct_sd"], 2) + "%",
            f"{r['slo_met_count']} of {r['runs']}",
        ])
    lines = [
        "## 3. Closed-loop benchmark",
        "",
        f"{len(s['scenarios'])} scenarios x seeds {', '.join(str(x) for x in s['seeds'])}, {s['vms']} VMs x"
        f" {s['ticks']} ticks ({duration(s['ticks'])}), host capacity {num(s['capacity_factor'], 1)} x the sum"
        f" of allocations. Values are mean ± sd over {plural(n, 'seed')}; the last block pools all"
        f" {len(s['scenarios']) * n} runs. Tables: `benchmark.csv`, `benchmark_runs.csv`.",
        "",
        table(["Scenario", "Strategy", "Reclaimed GiB", "Density gain %", "p99 inflation %", "Squeeze rate %",
               "Emergency deflates", "OOM kills", "Host overflow ticks", "Forecast miss rate", "SLO met"], rows),
        "",
        "![Reclaimed memory](benchmark_reclaim.png)",
        "",
        "![p99 inflation](benchmark_p99.png)",
        "",
    ]
    br = b.get("memoryos_emergency_breakdown") or {}
    if br:
        rows = []
        for scenario, v in br.items():
            fam = ", ".join(f"{k} {c}" for k, c in sorted(v["by_family"].items(), key=lambda kv: -kv[1])) or "none"
            rows.append([
                scenario.replace("_", " "), num(v["events"]), fam,
                f"{v['instant_burst_events']} ({pct(v['instant_burst_events'] / v['events'], 0) if v['events'] else 'n/a'})",
                f"{v['above_previous_bound_events']} ({pct(v['above_previous_bound_events'] / v['events'], 0) if v['events'] else 'n/a'})",
            ])
        lines += [
            "Where MemoryOS's emergency deflates happen (all seeds summed; the run is repeated with per-VM series to"
            f" attribute them). An instant burst is a one-tick rise of more than {pct(b['instant_jump_fraction'], 0)}"
            " of the VM's allocation.",
            "",
            table(["Scenario", "Emergency deflates", "By workload family", "After an instant burst",
                   "Demand above the previous tick's bound"], rows),
            "",
        ]
    return lines


def _frontier(results):
    fr = results["frontier"]
    s = fr["settings"]
    rows = []
    for r in fr["best"]:
        dom = "n/a" if r["family"] == "memoryos" else f"{r['points_dominated_by_memoryos']} of {r['settings_tried']}"
        rows.append([
            r["scenario"].replace("_", " "), label(r["family"]), r["knob"],
            f"{r['settings_within_budget']} of {r['settings_tried']}", r["best_setting"],
            num(r["max_reclaimed_gib_within_budget"]), num(r["p99_inflation_pct_at_best"], 2),
            num(r["squeeze_rate_pct_at_best"], 2), dom,
        ])
    return [
        "## 4. Reclaim versus latency frontier",
        "",
        f"Each family's own knob swept on {', '.join(x.replace('_', ' ') for x in s['scenarios'])}, seeds"
        f" {', '.join(str(x) for x in s['seeds'])} averaged, {s['vms']} VMs x {s['ticks']} ticks. \"Best within"
        f" budget\" is the most memory reclaimed with mean p99 inflation at or below {num(s['latency_budget_pct'], 0)}%."
        " \"Dominated by MemoryOS\" counts the family's settings for which some MemoryOS setting reclaims at least as"
        " much with p99 inflation no higher. Every point: `frontier.csv`; this table: `frontier_best.csv`.",
        "",
        table(["Scenario", "Family", "Knob", "Settings within budget", "Best within budget", "Reclaimed GiB",
               "p99 inflation %", "Squeeze rate %", "Points dominated by MemoryOS"], rows),
        "",
        "![Frontier](frontier.png)",
        "",
    ]


def _density(results):
    d = results["density"]
    s = d["settings"]
    rows = []
    for r in d["rows"]:
        shown = f"at least {r['max_vms']}" if r["hit_search_cap"] else str(r["max_vms"])
        at = r.get("at_static_count")
        at_text = "n/a" if not at else (
            f"{'met' if at['slo_met'] else 'missed'} (p99 {at['p99_inflation_pct']:+.2f}%, OOM {at['oom_kills']},"
            f" overflow ticks {at['host_overflow_ticks']}, emergency deflates {at['emergency_deflates']})"
        )
        rows.append([
            r["scenario"].replace("_", " "), label(r["strategy"]), shown,
            "n/a" if r["strategy"] == "static" else num(r["gain_vs_static_pct"], 0) + "%", at_text,
            num(r["search_seconds"], 1),
        ])
    capped = [r for r in d["rows"] if r["hit_search_cap"]]
    note = (
        f" The search cap was n_high = {s['n_high']}; {len(capped)} search(es) reached it."
        if capped else f" The search cap was n_high = {s['n_high']} VMs and no search reached it."
    )
    return [
        "## 5. Density",
        "",
        f"`engine.density.max_density` on a {s['host_gib']} GiB host minus a {num(s['host_reserve_mib'])} MiB host"
        f" reserve ({num(s['capacity_mib'])} MiB for VMs), seed {s['seed']}, {s['ticks']} ticks, binary search over"
        " prefix fleets. The search assumes that meeting the SLO with N VMs implies meeting it with fewer, so each"
        f" answer is an estimate.{note} Static means every VM's full allocation must fit in RAM (no overcommit),"
        " so its count is the largest prefix fleet whose allocations fit the host. The SLO column repeats the"
        " search's check at the fleet size static allocation fits, to show why an answer is below or above it."
        " Table: `density.csv`.",
        "",
        "Caveat: a hypervisor that backs guest memory lazily (Firecracker, or QEMU without preallocation) charges"
        " static VMs only for memory they have touched, so static fits more VMs there than this table shows"
        f" ({LAZY_STATIC_CITATION}) and the gains over static here overstate the gain on such a host. The"
        " balloon-based counts also assume that"
        " a balloon limit becomes host memory, which the first real Firecracker test did not show;"
        " Runs C and D showed it only partly, and much of their saving came from slowing the guests"
        " (see [docs/validation/firecracker-results.md](../validation/firecracker-results.md)).",
        "",
        table(["Scenario", "Strategy", "Max VMs under the SLO", "Gain vs static",
               "SLO at static's fleet size", "Search seconds"], rows),
        "",
        "![Density](density.png)",
        "",
    ]


def _policy(results):
    pol = results["language"]["policy"]
    s = pol["rules"]["summary"]
    saved = pol["saved_check"]
    routes = ", ".join(f"{k} {v}" for k, v in sorted(s["routes"].items()))
    outcomes = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in sorted(s["outcomes"].items()))
    lines = [
        "## 6. Policy compiler",
        "",
        f"{s['cases']} labelled cases in `intelligence/evaluation/policy_cases.json`, compiled in a throwaway"
        f" workspace with hosts {', '.join(pol['hosts'])} inside a database transaction that is rolled back."
        " Rule route: the language model is switched off (`llm_configured` patched to False), so requests the rule"
        " parser cannot settle take the fallback route. An expected error counts as caught when the compiler shows"
        " an error or asks a clarification question. Per case: `policy_compiler.csv`.",
        "",
        table(["Measure", "Rule parser and fallback (no model)"], [
            ["Cases passed (all checks)", f"{s['passed']} of {s['cases']}"],
            ["Routes", routes],
            ["Passed by route", ", ".join(
                f"{route} {sum(1 for r in pol['rules']['rows'] if r['route'] == route and r['passed'])} of {count}"
                for route, count in sorted(s["routes"].items())
            )],
            ["Outcomes", outcomes],
            ["Exact match of expected fields", f"{s['exact_match']} of {s['exact_match_cases']} ({pct(s['exact_match_rate'], 1)})"],
            ["Field-level accuracy", f"{s['fields_correct']} of {s['fields_expected']} ({pct(s['field_accuracy'], 1)})"],
            ["Errors caught", f"{s['errors_caught']} of {s['errors_expected']}"],
            ["Errors where none was expected (safe refusals)", str(s["unexpected_errors"])],
            ["Unsupported requests flagged", f"{s['unsupported_flagged']} of {s['unsupported_expected']}"],
            ["Unsupported flagged where none was expected", str(s["unsupported_false_flags"])],
            ["Warnings or questions where expected", f"{s['flags_raised']} of {s['flags_expected']}"],
        ]),
        "",
        "Outcome meanings: correct (every check passed); refused (an error blocks saving, so nothing wrong can be"
        " saved, but the operator must use the form); misread with warning (a wrong or missing value, with some"
        " warning shown); silent misread (a wrong or missing value with no error, warning or question); missed flag"
        " (values right, but an expected warning was not shown).",
        "",
    ]
    rows = [[k.replace("_", " "), f"{v['passed']} of {v['cases']}"] for k, v in s["by_category"].items()]
    lines += [table(["Category", "Passed"], rows), ""]
    failing = [r for r in pol["rules"]["rows"] if not r["passed"]]
    if failing:
        rows = []
        for r in failing:
            rows.append([
                r["id"], f"\"{r['text']}\"", r["route"], r["outcome"].replace("_", " "),
                json.dumps(r["expected"], sort_keys=True), json.dumps(r["got"], sort_keys=True),
                (r["errors"][0][:90] + ("..." if len(r["errors"][0]) > 90 else "")) if r["errors"] else "none",
            ])
        lines += [
            "Cases that did not pass:",
            "",
            table(["Case", "Text", "Route", "Outcome", "Expected", "Got", "First error"], rows),
            "",
        ]
    lines += [
        f"Nothing saved: {'confirmed' if saved['nothing_saved'] else 'NOT confirmed'}. Policies in the throwaway"
        f" workspace before rollback: {saved['policies_in_workspace_before_rollback']}; policies in the database"
        f" before and after: {saved['policies_total_before']} and {saved['policies_total_after']}; audit rows written"
        f" during the run and rolled back: {saved['audit_rows_written_then_rolled_back']}; audit rows left behind:"
        f" {saved['audit_rows_left_behind']}; workspace still present after rollback:"
        f" {'yes' if saved['workspace_exists_after_rollback'] else 'no'}.",
        "",
    ]
    llm_block = pol["llm"]
    if llm_block["summary"]:
        ls = llm_block["summary"]
        lines += [
            f"Language model route ({llm_block['status']}; models {', '.join(llm_block.get('models') or []) or 'unknown'}):"
            f" {ls['passed']} of {ls['cases']} passed, exact match {ls['exact_match']} of {ls['exact_match_cases']},"
            f" field accuracy {pct(ls['field_accuracy'], 1)}, errors caught {ls['errors_caught']} of"
            f" {ls['errors_expected']}, unsupported flagged {ls['unsupported_flagged']} of {ls['unsupported_expected']},"
            f" routes {', '.join(f'{k} {v}' for k, v in sorted(ls['routes'].items()))}, tokens"
            f" {num(ls['input_tokens'])} in and {num(ls['output_tokens'])} out, mean latency"
            f" {num(ls['mean_latency_ms'], 0)} ms.",
            "",
        ]
    else:
        lines += [f"Language model route: {llm_block['status']}.", ""]
    return lines


def _explanations(results):
    ex = results["language"]["explanations"]
    rows = []
    names = {
        "perturb_existing": "An existing number changed to an invented value",
        "append_percent": "An invented percentage appended",
        "append_gib": "An invented GiB amount appended",
        "append_word": "An invented count written as a word appended",
        "swap_from_facts": "A number from another row of the facts swapped in (misattribution)",
    }
    for style, v in ex["by_style"].items():
        rows.append([names.get(style, style), v["injections"], v["absent_from_facts"], v["caught"],
                     pct(v["caught"] / v["injections"], 0) if v["injections"] else "n/a"])
    lines = [
        "## 7. Explanations",
        "",
        f"Facts in the explainer's \"benchmark\" shape were built from each of the {ex['facts_sets']} benchmark runs"
        f" (one per scenario and seed). Template explanations passing `verify_numbers`: {ex['template_verified']} of"
        f" {ex['facts_sets']} ({pct(ex['template_pass_rate'], 0)}).",
        "",
        "Detector test: each template text gets one injected number per style. \"Absent from facts\" is an"
        " independent check (3% relative and 0.06 absolute margin in every unit view) that the injected number is"
        " not a fact. Per injection: `explanations.csv`.",
        "",
        table(["Injection", "Injections", "Absent from facts", "Caught by verify_numbers", "Catch rate"], rows),
        "",
        f"Invented numbers caught: {ex['invented_caught']} of {ex['invented_injections']}"
        f" ({pct(ex['invented_catch_rate'], 0)}). Misattributed real numbers caught: {ex['swap_caught']} of"
        f" {ex['swap_injections']} ({pct(ex['swap_catch_rate'], 0)}).",
        "",
        "Example template text from this run:",
        "",
        "> " + ex["example_text"],
        "",
    ]
    if ex["template_failures"]:
        lines += ["Template texts that failed verification:", ""]
        for t in ex["template_failures"]:
            lines.append(f"* {t['scenario']}: unverified {', '.join(t['unverified'])}")
        lines.append("")
    return lines


def _tests(results):
    rows = [[t["test"], t["input"], t["expected"], t["actual"], "yes" if t["as_expected"] else "NO"]
            for t in results["realistic"]["tests"]]
    passed = sum(1 for t in results["realistic"]["tests"] if t["as_expected"])
    return [
        "## 8. Realistic tests",
        "",
        f"{passed} of {len(rows)} behaved as expected. Certification uses `engine.replay.certify` with the Policy"
        f" model's defaults on: {results['realistic']['certification']['host']}. Table: `realistic_tests.csv`.",
        "",
        table(["Test", "Input", "Expected behaviour", "Actual output (this run)", "As expected"], rows),
        "",
    ]


def _failures(results):
    lines = ["## 9. Failure analysis", ""]
    for i, f in enumerate(results["failures"], 1):
        lines += [
            f"### 9.{i} {f['title']}",
            "",
            f"* **What failed**: {f['what']}",
            f"* **Why**: {f['why']}",
            f"* **Impact**: {f['impact']}",
            f"* **What could be improved**: {f['improve']}",
            "",
        ]
    return lines


def _improvement(results):
    imp = results["improvement"]
    rows = []
    for r in imp["rows"]:
        rows.append([
            r["scenario"].replace("_", " "), pct(r["risk_budget"], 0), pct(r["before_miss_rate"]), pct(r["after_miss_rate"]),
            "after" if r["closer_to_target"] else "before", pct(r["before_worst_window"], 1), pct(r["after_worst_window"], 1),
            num(r["before_reclaimed_gib"]), num(r["after_reclaimed_gib"]),
        ])
    return [
        "## 10. Improvement: adaptive conformal inference",
        "",
        f"* **Before**: {imp['before']}",
        f"* **Modification**: {imp['modification']}",
        f"* **After**: {imp['after']}",
        f"* **Did it work?** {imp['verdict']}",
        "",
        table(["Scenario", "Budget", "Before miss rate", "After miss rate", "Closer to target",
               "Before worst window", "After worst window", "Before reclaimed GiB", "After reclaimed GiB"], rows),
        "",
        "Evidence: `improvement.csv`, `calibration.csv`, `calibration_target_vs_realised.png`.",
        "",
    ]


def _summary(results):
    s = results["summary"]
    lines = ["## Summary", ""]
    lines += [f"* {item}" for item in s["headlines"]]
    lines += ["", "### Where MemoryOS loses", ""]
    lines += [f"* {item}" for item in s["losses"]] or ["* No loss found in this run."]
    lines += ["", "All of the above is from the digital twin; a real host will differ.", ""]
    return lines


def _files(results):
    files = results["files"]
    return [
        "## Reproduce",
        "",
        "```",
        "python manage.py evaluate_ai            # full run, writes docs/evaluation/",
        "python manage.py evaluate_ai --quick    # tiny sizes, seconds (used by the tests)",
        "python manage.py evaluate_ai --llm      # also runs the language model route when an API key is set",
        "python manage.py test intelligence.tests.test_evaluation",
        "```",
        "",
        "Files written by this run: " + ", ".join(f"`{name}`" for name in files["csv"] + files["png"] + [files["json"]])
        + f". Also kept: `{results['forecaster']['training_metrics_file']}` from `train_forecaster`.",
        "",
    ]


def render_readme(results):
    sections = [
        _header(results), _summary(results), _method(results), _forecasting(results), _calibration(results),
        _benchmark(results), _frontier(results), _density(results), _policy(results), _explanations(results),
        _tests(results), _failures(results), _improvement(results), _files(results),
    ]
    text = "\n".join(line for section in sections for line in section)
    return text.replace(chr(0x2014), ", ").rstrip() + "\n"


def write_readme(out, results):
    path = Path(out) / "README.md"
    path.write_text(render_readme(results))
    return path.name
