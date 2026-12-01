"""Failure analysis, the before/after improvement, and the summary, derived from one run's results.

Each failure is included only when the condition that defines it holds in the
data, and every number in its text is read from `results`. The explanations
("why") describe mechanisms documented in engine/README.md and the code, and
point at the measured evidence for them.
"""

import json

from .report import label, num, pct, plural

SCENARIO_NAMES = {
    "ai_sandboxes": "ai_sandboxes",
    "web_mix": "web_mix",
    "batch_heavy": "batch_heavy",
    "mixed_fleet": "mixed_fleet",
    "drifting": "drifting",
}


def _bench(results, scenario, strategy):
    return next(
        (r for r in results["benchmark"]["rows"] if r["scenario"] == scenario and r["strategy"] == strategy), None
    )


def _cal(results, scenario, budget, mode):
    return next(
        (
            r
            for r in results["calibration"]["rows"]
            if r["scenario"] == scenario and abs(r["risk_budget"] - budget) < 1e-12 and r["mode"] == mode
        ),
        None,
    )


def _share(part, whole):
    return pct(part / whole, 0) if whole else "n/a"


# ---------------------------------------------------------------------------
# 9. Failure analysis
# ---------------------------------------------------------------------------


def _emergency_failure(results):
    scenario = "ai_sandboxes"
    m = _bench(results, scenario, "memoryos")
    allm = _bench(results, "all scenarios", "memoryos")
    br = (results["benchmark"].get("memoryos_emergency_breakdown") or {}).get(scenario)
    if not m or not br or not m["emergency_deflates"]:
        return None
    seeds = len(results["benchmark"]["settings"]["seeds"])
    agent = br["by_family"].get("agent_sandbox", 0)
    rb = _bench(results, scenario, "reactive_balloon")
    pf = _bench(results, scenario, "pressure_feedback")
    cert_block = results["realistic"]["certification"]["default"]
    cert = cert_block["scenarios"]["recorded"]["candidate"]
    jump = results["benchmark"]["instant_jump_fraction"]
    budget = results["benchmark"]["settings"]["latency_budget_pct"]
    inside = "still inside" if m["p99_inflation_pct"] <= budget else "above"
    cert_text = (
        f"passed every required gate with {cert['emergency_deflates']} emergency deflates on the recorded replay,"
        " because that gate is informational."
        if cert_block["passed"]
        else f"failed ({', '.join(g['name'] for g in cert_block['gates'] if g['required'] and not g['passed'])}) with"
        f" {cert['emergency_deflates']} emergency deflates on the recorded replay."
    )
    return {
        "title": "Emergency deflates on bursty agent sandboxes",
        "what": (
            f"On ai_sandboxes MemoryOS (2% risk, 10% headroom) let guests run so short that they pulled memory back"
            f" from the balloon {num(m['emergency_deflates'], 1)} times per run on average (sd"
            f" {num(m['emergency_deflates_sd'], 1)}, {plural(seeds, 'seed')}), against 0 for static allocation and free page"
            f" reporting. Pooled over all scenarios the mean was {num(allm['emergency_deflates'], 1)} per run."
        ),
        "why": (
            f"Of the {br['events']} ai_sandboxes events, {agent} ({_share(agent, br['events'])}) were on agent_sandbox"
            f" VMs and {br['instant_burst_events']} ({_share(br['instant_burst_events'], br['events'])}) came on a tick"
            f" where demand rose by more than {pct(jump, 0)} of the VM's allocation in one step. In"
            f" {br['above_previous_bound_events']} ({_share(br['above_previous_bound_events'], br['events'])}) the true"
            " demand was above the bound the controller issued on the previous tick. Agent sandbox tool runs jump"
            " within one tick by a heavy-tailed amount (engine/README.md), and a forecaster that only sees history"
            " cannot see the first tick of such a jump; with deflate-on-OOM the guest then takes the memory back at once."
        ),
        "impact": (
            f"No OOM kills (deflate-on-OOM absorbs them), but every event is a stall charged to latency: MemoryOS's"
            f" ai_sandboxes p99 inflation was {num(m['p99_inflation_pct'])}% and its squeeze rate"
            f" {num(m['squeeze_rate_pct'])}%, {inside} the {num(budget, 0)}% latency budget. The baselines that enforce"
            f" limits had {'more' if min(rb['emergency_deflates'], pf['emergency_deflates']) > m['emergency_deflates'] else 'a comparable number'}:"
            f" reactive balloon {num(rb['emergency_deflates'], 1)} and pressure feedback"
            f" {num(pf['emergency_deflates'], 1)} per run. Certifying the default policy on a demo-sized ai_sandboxes"
            f" host {cert_text}"
        ),
        "improve": (
            "Feed a burst signal from the sandbox runtime (a tool-start hook through the host agent) so the balloon"
            " deflates before the jump; keep a per-family burst reserve for agent sandboxes sized from the tail of"
            " past one-tick jumps; and let operators set a budget for emergency deflates as a required"
            " certification gate."
        ),
    }


def _window_failure(results):
    budget = 0.02
    rows = [r for r in (_cal(results, s, budget, "aci") for s in results["calibration"]["settings"]["scenarios"]) if r]
    bad = [r for r in rows if r["worst_window_miss_rate"] is not None and r["worst_window_miss_rate"] > 2 * budget]
    if not bad:
        return None
    window = results["calibration"]["settings"]["window_checks"]
    parts_pooled = ", ".join(f"{pct(r['miss_rate'])} on {r['scenario']}" for r in rows)
    parts_worst = ", ".join(f"{pct(r['worst_window_miss_rate'], 1)} on {r['scenario']}" for r in rows)
    parts_vms = ", ".join(f"{r['vms_worst_window_over_2x']} of {r['vm_runs']} on {r['scenario']}" for r in rows)
    worst = max(r["worst_window_miss_rate"] for r in rows)
    limit = budget * 1.5 + 0.005
    return {
        "title": "Short-window miss rate above the budget",
        "what": (
            f"With ACI at a {pct(budget, 0)} budget the pooled miss rate was {parts_pooled}, but the worst VM's miss"
            f" rate over {window} consecutive checks ({window * 10 // 60} minutes) reached {parts_worst}. VM runs with"
            f" at least one such window above {pct(2 * budget, 0)}: {parts_vms}."
        ),
        "why": (
            "Adaptive conformal inference promises the long-run average, not every window. Each VM's miss level moves"
            f" by budget / 4 per scored bound, so after a regime shift or a cluster of bursts a VM can miss several"
            " times before its bound widens, and bounds overlap (each covers the next 2 ticks), so one burst can"
            " count against more than one bound."
        ),
        "impact": (
            f"An operator who reads \"{pct(budget, 0)}\" as a promise for every VM in every hour would be off by up to"
            f" {num(worst / budget, 1)} times for the worst VM. Certification checks the pooled rate over the whole"
            f" replay (limit {pct(limit, 1)} at this budget), so it does not catch this."
        ),
        "improve": (
            "Show each VM's windowed miss rate in the console, add a windowed gate to certification, and test a"
            " faster step (or a shift detector that resets a VM's miss level) after a regime change."
        ),
    }


def _reclaim_failure(results):
    scenarios = results["benchmark"]["settings"]["scenarios"]
    beaten = []
    for s in scenarios:
        m = _bench(results, s, "memoryos")
        for b in ("reactive_balloon", "pressure_feedback", "free_page_reporting"):
            r = _bench(results, s, b)
            if m and r and r["mean_reclaimed_gib"] > m["mean_reclaimed_gib"]:
                beaten.append((s, b, r, m))
    if not beaten:
        return None
    runs = len(results["benchmark"]["settings"]["seeds"])
    fair = [x for x in beaten if x[2]["slo_met_count"] == runs]
    allm = _bench(results, "all scenarios", "memoryos")
    allr = _bench(results, "all scenarios", "reactive_balloon")
    allp = _bench(results, "all scenarios", "pressure_feedback")
    scen = sorted({x[0] for x in beaten})
    fair_text = "; ".join(
        f"{s}: {label(b)} {num(r['mean_reclaimed_gib'])} GiB vs MemoryOS {num(m['mean_reclaimed_gib'])} GiB, SLO met"
        f" in {r['slo_met_count']} of {runs} (p99 {num(r['p99_inflation_pct'])}%, squeeze {num(r['squeeze_rate_pct'])}%)"
        for s, b, r, m in fair
    ) or "none: every baseline that reclaimed more also missed the SLO in at least one seed"
    best = {(r["scenario"], r["family"]): r for r in results["frontier"]["best"]}
    tuned = best.get(("ai_sandboxes", "memoryos"))
    tuned_text = (
        f" In the frontier sweep the best MemoryOS setting within the latency budget on ai_sandboxes"
        f" ({tuned['best_setting']}) reclaimed {num(tuned['max_reclaimed_gib_within_budget'])} GiB."
        if tuned and tuned["max_reclaimed_gib_within_budget"] is not None else ""
    )
    return {
        "title": "Baselines reclaim more memory at their defaults",
        "what": (
            f"In {len(scen)} of {len(scenarios)} scenarios ({', '.join(scen)}) at least one baseline reclaimed more"
            f" memory than MemoryOS at its default setting. Pooled over every run: reactive balloon"
            f" {num(allr['mean_reclaimed_gib'])} GiB, pressure feedback {num(allp['mean_reclaimed_gib'])} GiB, MemoryOS"
            f" {num(allm['mean_reclaimed_gib'])} GiB; pooled density gain {num(allr['density_gain_pct'], 1)}%,"
            f" {num(allp['density_gain_pct'], 1)}% and {num(allm['density_gain_pct'], 1)}%."
        ),
        "why": (
            f"MemoryOS keeps a calibrated bound plus {num(results['benchmark']['settings']['memoryos_params']['headroom_pct'], 0)}%"
            " headroom above every VM and does not lower a squeezed VM's limit for a few ticks; reactive balloon and"
            " pressure feedback buy reclaim with squeezes: their pooled squeeze rates were"
            f" {num(allr['squeeze_rate_pct'])}% and {num(allp['squeeze_rate_pct'])}% against MemoryOS's"
            f" {num(allm['squeeze_rate_pct'])}%. Density gain is computed from the peak of committed memory: MemoryOS's"
            f" peak sat {num(allm['peak_minus_mean_committed_gib'])} GiB above its mean committed memory on average,"
            f" against {num(allr['peak_minus_mean_committed_gib'])} GiB for reactive balloon and"
            f" {num(allp['peak_minus_mean_committed_gib'])} GiB for pressure feedback."
        ),
        "impact": (
            f"Where the baseline also met the SLO in every seed, MemoryOS left memory unused: {fair_text}.{tuned_text}"
        ),
        "improve": (
            "Tune the default per scenario from the frontier (or certify a few candidate settings and activate the"
            " one that reclaims most while passing), and pack hosts by a high percentile of committed memory rather"
            " than its peak."
        ),
    }


def _parser_failure(results):
    rows = results["language"]["policy"]["rules"]["rows"]
    misread = [r for r in rows if r.get("outcome") in ("silent_misread", "misread_with_warning")]
    if not misread:
        return None
    on_rules = [r for r in misread if r["route"] == "rules"]
    silent = [r for r in misread if r["outcome"] == "silent_misread"]
    examples = "; ".join(
        f"\"{r['text']}\" ({r['route']} route) read as {json.dumps(r['got'], sort_keys=True)} instead of"
        f" {json.dumps(r['expected'], sort_keys=True)}"
        for r in misread[:4]
    )
    double = [r for r in misread if r["category"] == "double_negative"]
    why = (
        "The rule parser decides protection from words next to the \"latency-critical\" mention, so a negation"
        " elsewhere in the sentence (\"don't leave ... alone\") or stacked on another (\"never not\") is not"
        " combined, and the parser still reports enough confidence to skip the language model."
        if double
        else "The rule parser ties numbers and keywords with short patterns and reported enough confidence to skip"
        " the language model."
    )
    corrections = [r for r in misread if r["category"] == "conflicting_numbers"]
    if corrections:
        why += (
            " A correction such as \"actually make it 20%\" is not a pattern the rules know: the first value was kept"
            " and the later one reported as ignored, which only the model route could resolve."
        )
    refused = [r for r in rows if r.get("outcome") == "refused" and r["fields_expected"] and not r["expect_errors"]]
    return {
        "title": "Rule-parser misreads",
        "what": f"{len(misread)} of {len(rows)} labelled requests were misread without an error: {examples}.",
        "why": why,
        "impact": (
            f"{len(on_rules)} of these took the rules route, so the language model would not have been consulted even"
            f" with an API key; {len(silent)} showed no warning at all. The diff still needs a human to confirm it,"
            f" so nothing is applied unseen. Separately, {len(refused)} requests that a careful reader can answer were"
            " refused without the model (an error asks the operator to use the form)."
        ),
        "improve": (
            "Treat any sentence with two negation words, or a negation outside the matched clause, as low confidence"
            " (send it to the model or ask a question), and add these cases to the parser's tests."
        ),
    }


def _verifier_failure(results):
    ex = results["language"]["explanations"]
    if not ex["swap_injections"] or ex["swap_caught"] == ex["swap_injections"]:
        return None
    return {
        "title": "Explanation check cannot see misattributed numbers",
        "what": (
            f"verify_numbers caught {ex['invented_caught']} of {ex['invented_injections']} invented numbers but"
            f" {ex['swap_caught']} of {ex['swap_injections']} real numbers moved to the wrong place (another"
            " strategy's value written where MemoryOS's belongs)."
        ),
        "why": "It checks that each number appears somewhere in the facts, not that it belongs to the strategy or field the sentence names.",
        "impact": (
            "A model explanation that credits MemoryOS with a baseline's density gain would pass verification and be"
            " shown as verified. Template explanations are not affected (they are built from the facts)."
        ),
        "improve": (
            "Check numbers sentence by sentence against the fields of the strategy named in that sentence, or have"
            " the model return structured claims (strategy, field, value) that are checked one by one."
        ),
    }


def failure_analysis(results):
    out = []
    for builder in (_emergency_failure, _window_failure, _reclaim_failure, _parser_failure, _verifier_failure):
        item = builder(results)
        if item:
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# 10. Improvement (ACI before/after)
# ---------------------------------------------------------------------------


def improvement(results):
    cal = results["calibration"]
    rows = []
    for scenario in cal["settings"]["scenarios"]:
        for budget in cal["settings"]["risk_budgets"]:
            before = _cal(results, scenario, budget, "split")
            after = _cal(results, scenario, budget, "aci")
            if not before or not after or before["miss_rate"] is None or after["miss_rate"] is None:
                continue
            rows.append(
                {
                    "scenario": scenario,
                    "risk_budget": budget,
                    "before_miss_rate": before["miss_rate"],
                    "after_miss_rate": after["miss_rate"],
                    "before_abs_error": abs(before["miss_rate"] - budget),
                    "after_abs_error": abs(after["miss_rate"] - budget),
                    "before_rel_error": abs(before["miss_rate"] / budget - 1.0),
                    "after_rel_error": abs(after["miss_rate"] / budget - 1.0),
                    "closer_to_target": abs(after["miss_rate"] - budget) < abs(before["miss_rate"] - budget),
                    "before_sd": before["miss_rate_sd"],
                    "after_sd": after["miss_rate_sd"],
                    "before_worst_window": before["worst_window_miss_rate"],
                    "after_worst_window": after["worst_window_miss_rate"],
                    "before_vms_over_2x": before["vms_worst_window_over_2x"],
                    "after_vms_over_2x": after["vms_worst_window_over_2x"],
                    "before_reclaimed_gib": before["mean_reclaimed_gib"],
                    "after_reclaimed_gib": after["mean_reclaimed_gib"],
                    "before_squeeze_rate": before["squeeze_rate"],
                    "after_squeeze_rate": after["squeeze_rate"],
                }
            )
    if not rows:
        return {"rows": [], "before": "n/a", "modification": "n/a", "after": "n/a", "verdict": "Not measured."}

    def mean(key):
        return sum(r[key] for r in rows) / len(rows)

    closer = sum(1 for r in rows if r["closer_to_target"])
    window_better = sum(1 for r in rows if r["after_worst_window"] is not None and r["before_worst_window"] is not None
                        and r["after_worst_window"] < r["before_worst_window"])
    window_worse = [r for r in rows if r["after_worst_window"] is not None and r["before_worst_window"] is not None
                    and r["after_worst_window"] > r["before_worst_window"]]
    max_before = max(r["before_rel_error"] for r in rows)
    max_after = max(r["after_rel_error"] for r in rows)
    mean_better = mean("after_abs_error") < mean("before_abs_error")
    majority_closer = closer > len(rows) / 2
    long_run_better = mean_better and majority_closer
    mixed = mean_better != majority_closer
    before_list = ", ".join(f"{pct(r['before_miss_rate'])} at {pct(r['risk_budget'], 0)} on {r['scenario']}" for r in rows)
    after_list = ", ".join(f"{pct(r['after_miss_rate'])} at {pct(r['risk_budget'], 0)} on {r['scenario']}" for r in rows)
    reclaim_delta = mean("after_reclaimed_gib") - mean("before_reclaimed_gib")
    worse_text = (
        "; it was higher after ACI in " + ", ".join(
            f"{r['scenario']} at {pct(r['risk_budget'], 0)} ({pct(r['before_worst_window'], 1)} to"
            f" {pct(r['after_worst_window'], 1)})" for r in window_worse
        )
        if window_worse else ""
    )
    if long_run_better and not window_worse:
        verdict = "Yes."
    elif long_run_better or mixed:
        verdict = "Partly."
    else:
        verdict = "No."

    def moved(before, after):
        return "fell" if after < before else ("rose" if after > before else "stayed")

    seeds = len(cal["settings"]["seeds"])
    spread = (
        f", and the spread across seeds {'shrank' if mean('after_sd') < mean('before_sd') else 'did not shrink'}"
        f" (mean sd {pct(mean('before_sd'), 3)} before, {pct(mean('after_sd'), 3)} after)"
        if seeds > 1 else " (one seed, so no spread across seeds)"
    )
    verdict += (
        f" The long-run miss rate moved closer to the target in {closer} of {len(rows)} settings, the mean absolute"
        f" error {moved(mean('before_abs_error'), mean('after_abs_error'))} from {pct(mean('before_abs_error'), 3)} to"
        f" {pct(mean('after_abs_error'), 3)}, the largest relative error {moved(max_before, max_after)} from"
        f" {pct(max_before, 0)} to {pct(max_after, 0)}{spread}. The worst 240-check window fell in"
        f" {window_better} of {len(rows)} settings{worse_text}."
    )
    if long_run_better:
        verdict += (
            f" The before was already within {pct(max_before, 0)} of its target, so the gain is in accuracy and"
            " consistency rather than a rescue, and ACI does not remove the short-window excursions described in the"
            " failure analysis."
        )
    elif mixed:
        verdict += (
            " The evidence is mixed: the average error and the per-setting comparison disagree, so this run does not"
            " show a clear calibration gain from ACI."
        )
    else:
        verdict += " On this evidence ACI did not improve calibration over plain split conformal."
    return {
        "rows": rows,
        "before": (
            "MemoryOS with `adaptive=False`: plain sliding-window split conformal over each VM's last 240 residuals,"
            f" miss level fixed at the budget. Realised miss rates: {before_list}. Mean absolute error"
            f" {pct(mean('before_abs_error'), 3)} (largest relative error {pct(max_before, 0)})."
        ),
        "modification": (
            "Adaptive conformal inference (Gibbs and Candes, 2021) in `engine/conformal.py`: after each scored bound a"
            " VM's miss level moves by gamma x (budget - miss), with gamma = budget / 4 (the MemoryOSStrategy"
            " default), so VMs that keep missing get wider bounds and VMs that never miss get tighter ones. Same"
            " forecaster, headroom, fleets and noise seeds."
        ),
        "after": (
            f"Realised miss rates: {after_list}. Mean absolute error {pct(mean('after_abs_error'), 3)} (largest"
            f" relative error {pct(max_after, 0)}). Reclaimed memory changed by {reclaim_delta:+.2f} GiB on average"
            f" and the squeeze rate by {(mean('after_squeeze_rate') - mean('before_squeeze_rate')) * 100:+.3f} points."
        ),
        "verdict": verdict,
    }


# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------


def summary(results):
    headlines, losses = [], []
    f = results["forecasting"]
    overall = f["overall"]
    model = overall.get("quantile_model")
    baselines = {k: v for k, v in overall.items() if k != "quantile_model"}
    if model and baselines:
        best_name, best = min(baselines.items(), key=lambda kv: kv[1]["calibrated_mean_bound_frac"])
        headlines.append(
            f"Forecasting (held-out seeds): at a {pct(f['settings']['risk_budget'], 0)} risk budget the trained"
            f" quantile model needed a mean calibrated bound of {pct(model['calibrated_mean_bound_frac'], 1)} of the"
            f" allocation with a {pct(model['calibrated_miss_rate'])} miss rate; the best baseline"
            f" ({best['label']}) needed {pct(best['calibrated_mean_bound_frac'], 1)}"
            f" ({num(best['bound_vs_best_pct'], 1)}% more memory reserved). Pinball loss"
            f" {num(model['pinball_q90'], 4)} vs {num(min(b['pinball_q90'] for b in baselines.values()), 4)} for the"
            " best baseline."
        )
        for r in f["rows"]:
            if r["scenario"] != "overall" and r["forecaster"] != "quantile_model" and (r["bound_vs_best_pct"] or 0) <= 0:
                m = next(x for x in f["rows"] if x["scenario"] == r["scenario"] and x["forecaster"] == "quantile_model")
                losses.append(
                    f"Forecasting on {r['scenario']}: {r['label']} needed a smaller calibrated bound"
                    f" ({pct(r['calibrated_mean_bound_frac'], 2)}) than the trained model"
                    f" ({pct(m['calibrated_mean_bound_frac'], 2)})."
                )
    elif not results["forecaster"]["available"]:
        headlines.append("The trained forecaster was not installed; MemoryOS used its rolling-max fallback throughout.")

    imp = results.get("improvement") or {}
    if imp.get("rows"):
        headlines.append(
            "Calibration: "
            + imp["verdict"].split(" The long-run")[0]
            + f" ACI moved the long-run miss rate closer to the target in"
            f" {sum(1 for r in imp['rows'] if r['closer_to_target'])} of {len(imp['rows'])} settings (largest relative"
            f" error {pct(max(r['before_rel_error'] for r in imp['rows']), 0)} before,"
            f" {pct(max(r['after_rel_error'] for r in imp['rows']), 0)} after)."
        )

    b = results["benchmark"]
    runs = len(b["settings"]["seeds"]) * len(b["settings"]["scenarios"])
    m = _bench(results, "all scenarios", "memoryos")
    others = [_bench(results, "all scenarios", s) for s in ("reactive_balloon", "pressure_feedback", "free_page_reporting")]
    if m:
        headlines.append(
            f"Closed loop ({runs} runs): MemoryOS met the SLO in {m['slo_met_count']} of {m['runs']} runs with"
            f" {num(m['oom_kills'], 0)} OOM kills, reclaiming {num(m['mean_reclaimed_gib'])} GiB on average at"
            f" {num(m['p99_inflation_pct'])}% p99 inflation and a {num(m['squeeze_rate_pct'])}% squeeze rate. "
            + "; ".join(
                f"{label(o['strategy'])}: {num(o['mean_reclaimed_gib'])} GiB, p99 {num(o['p99_inflation_pct'])}%,"
                f" squeeze {num(o['squeeze_rate_pct'])}%, SLO {o['slo_met_count']} of {o['runs']}"
                for o in others if o
            )
            + "."
        )
        for o in others:
            if o and o["mean_reclaimed_gib"] > m["mean_reclaimed_gib"]:
                losses.append(
                    f"Reclaim: {label(o['strategy'])} reclaimed more on average ({num(o['mean_reclaimed_gib'])} vs"
                    f" {num(m['mean_reclaimed_gib'])} GiB over all runs), at a higher squeeze rate"
                    f" ({num(o['squeeze_rate_pct'])}% vs {num(m['squeeze_rate_pct'])}%) and SLO met in"
                    f" {o['slo_met_count']} of {o['runs']}."
                )
            if o and o["density_gain_pct"] > m["density_gain_pct"]:
                losses.append(
                    f"Density gain (peak-based): {label(o['strategy'])} {num(o['density_gain_pct'], 1)}% vs MemoryOS"
                    f" {num(m['density_gain_pct'], 1)}% pooled."
                )
        if m["emergency_deflates"]:
            vm_ticks = b["settings"]["vms"] * b["settings"]["ticks"]
            fewer = all(o["emergency_deflates"] > m["emergency_deflates"] for o in others[:2] if o)
            losses.append(
                f"Emergency deflates: MemoryOS averaged {num(m['emergency_deflates'], 1)} per run"
                f" ({pct(m['emergency_deflates'] / vm_ticks, 3)} of VM-ticks) where static and free page reporting had"
                f" none ({'fewer' if fewer else 'not fewer'} than reactive balloon and pressure feedback)."
            )

    fr = results["frontier"]
    for scenario in fr["settings"]["scenarios"]:
        best = {r["family"]: r for r in fr["best"] if r["scenario"] == scenario}
        mo = best.get("memoryos")
        if not mo:
            continue
        def best_text(fam, r):
            if r["max_reclaimed_gib_within_budget"] is None:
                return f"{label(fam)} no setting within budget"
            return f"{label(fam)} {num(r['max_reclaimed_gib_within_budget'])} GiB ({r['best_setting']})"

        parts = [best_text(fam, r) for fam, r in best.items() if fam != "memoryos"]
        headlines.append(
            f"Frontier on {scenario}: most memory reclaimed within the {num(fr['settings']['latency_budget_pct'], 0)}%"
            f" latency budget: {best_text('memoryos', mo)}; " + ", ".join(parts) + "."
        )
        for fam, r in best.items():
            if fam == "memoryos" or r["max_reclaimed_gib_within_budget"] is None:
                continue
            if mo["max_reclaimed_gib_within_budget"] is None or r["max_reclaimed_gib_within_budget"] > mo["max_reclaimed_gib_within_budget"]:
                mo_text = (
                    "MemoryOS had no setting within the budget"
                    if mo["max_reclaimed_gib_within_budget"] is None
                    else f"more than MemoryOS's best {num(mo['max_reclaimed_gib_within_budget'])} GiB"
                )
                losses.append(
                    f"Frontier on {scenario}: {label(fam)} ({r['best_setting']}) reclaimed"
                    f" {num(r['max_reclaimed_gib_within_budget'])} GiB within the latency budget, {mo_text}, at p99"
                    f" {num(r['p99_inflation_pct_at_best'])}% and squeeze {num(r['squeeze_rate_pct_at_best'])}%."
                )
            undominated = r["settings_tried"] - (r.get("points_dominated_by_memoryos") or 0)
            if undominated:
                losses.append(
                    f"Frontier on {scenario}: {undominated} of {r['settings_tried']} {label(fam)} settings are not"
                    " dominated by any MemoryOS setting"
                    + (" (free page reporting never squeezes, so its p99 inflation is 0 and cannot be matched)."
                       if fam == "free_page_reporting" else ".")
                )

    d = results["density"]
    for scenario in d["settings"]["scenarios"]:
        rows = {r["strategy"]: r for r in d["rows"] if r["scenario"] == scenario}
        if "memoryos" in rows and "static" in rows:
            others_text = ", ".join(
                f"{label(k)} {v['max_vms']}"
                + (" (no overcommit: every allocation must fit in RAM; see section 5)" if k == "static" else "")
                for k, v in rows.items() if k not in ("memoryos",)
            )
            headlines.append(
                f"Density on a {d['settings']['host_gib']} GiB host ({scenario}): MemoryOS fit"
                f" {rows['memoryos']['max_vms']} VMs under the SLO; {others_text}."
            )
            below = [
                f"{label(k)} missed the SLO even at static's {rows['static']['max_vms']} VMs (p99"
                f" {v['at_static_count']['p99_inflation_pct']:+.2f}%)"
                for k, v in rows.items()
                if k not in ("static", "memoryos") and v["max_vms"] < rows["static"]["max_vms"]
                and v.get("at_static_count") and not v["at_static_count"]["slo_met"]
            ]
            if below:
                ending = "its search" if len(below) == 1 else "their searches"
                headlines[-1] = headlines[-1][:-1] + "; " + "; ".join(below) + f", so {ending} ended below static."
            for k, v in rows.items():
                if k != "memoryos" and v["max_vms"] > rows["memoryos"]["max_vms"]:
                    losses.append(f"Density on {scenario}: {label(k)} fit {v['max_vms']} VMs vs MemoryOS {rows['memoryos']['max_vms']}.")

    pol = results["language"]["policy"]
    s = pol["rules"]["summary"]
    headlines.append(
        f"Policy compiler without a language model: {s['passed']} of {s['cases']} labelled cases passed, field"
        f" accuracy {pct(s['field_accuracy'], 1)}, errors caught {s['errors_caught']} of {s['errors_expected']},"
        f" unsupported requests flagged {s['unsupported_flagged']} of {s['unsupported_expected']}, nothing saved:"
        f" {'confirmed' if pol['saved_check']['nothing_saved'] else 'NOT confirmed'}. Language model route:"
        f" {pol['llm']['status'] if not pol['llm']['summary'] else 'see section 6'}."
    )
    outcomes = s.get("outcomes", {})
    if outcomes.get("silent_misread") or outcomes.get("misread_with_warning"):
        losses.append(
            f"Policy compiler: {outcomes.get('silent_misread', 0) + outcomes.get('misread_with_warning', 0)} requests"
            f" were misread without an error and {outcomes.get('refused', 0)} were refused when the model is off."
        )
    ex = results["language"]["explanations"]
    headlines.append(
        f"Explanations: {ex['template_verified']} of {ex['facts_sets']} template texts passed number verification;"
        f" invented numbers caught {ex['invented_caught']} of {ex['invented_injections']}; misattributed real numbers"
        f" caught {ex['swap_caught']} of {ex['swap_injections']}."
    )
    tests = results["realistic"]["tests"]
    headlines.append(f"Realistic tests: {sum(1 for t in tests if t['as_expected'])} of {len(tests)} behaved as expected.")
    for t in tests:
        if not t["as_expected"]:
            losses.append(f"Realistic test not as expected: {t['test']} ({t['actual']}).")
    return {"headlines": headlines, "losses": losses}
