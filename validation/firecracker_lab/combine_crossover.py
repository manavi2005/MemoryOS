"""Pre-registered combination of Run C and Run D (the crossover).

Run D repeats Run C with the groups swapped between the microVM slots: in Run C the
static group S is vm-0001 to vm-0004 and the managed group M is vm-0005 to vm-0008,
in Run D it is the other way round. If one block of slots backs more memory than the
other by the same factor in both runs, that factor counts for MemoryOS in one run
and against it in the other, and the geometric mean of the two ratios cancels it.

Each run is first analysed on its own by analyze_paired_run.py. This script reads
the two results.json files, applies RULE exactly as written (summary.md quotes it)
and writes results.json (every number) and summary.md into --out. When --out already
holds independent-checks.json, summary.md quotes its work and safety numbers under the
verdict; results.json never depends on that file.

Usage:
    python validation/firecracker_lab/combine_crossover.py \\
        --run-c run-c-results/results.json --run-d run-d-results/results.json \\
        --out crossover-results
"""

import argparse
import json
import logging
import math
import sys
from pathlib import Path

log = logging.getLogger("combine_crossover")

# The same thresholds as each run's own verdict (analyze_paired_run.py).
SUCCESS_REDUCTION = 0.15
PARTIAL_REDUCTION = 0.05
HOST_FLOOR_MIB = 256
# Validity (b): a Phase 1 ratio inside [0.95, 1.05] is within 5% of 1.
LABEL_LOW, LABEL_HIGH = 0.95, 1.05
# Validity (c): complete samples must reach this far into Phase 2.
MIN_PHASE2_MINUTES = 55
# Ratios are rounded to this many decimal places before they are compared, as in analyze_paired_run.py.
DECIMALS = 9

RULE = (
    "r_C = mean summed Firecracker RSS of the managed group over Phase 2 divided by that of the static group, "
    "in Run C (sample means, from each results.json); r_D the same for Run D. Combined ratio R = sqrt(r_C * r_D); "
    "combined reduction = 1 - R. Slot effect S = sqrt(r_C / r_D) is reported (how much heavier the slots of Run C's "
    "managed group ran than the slots of its static group in Phase 2; with Run C's managed group on slots 5-8, "
    "below 1 means slots 1-4 ran heavier), and the same is reported from "
    "Phase 1 (p_C and p_D are the Phase 1 ratios managed over static; Phase 1 slot effect sqrt(p_C / p_D)).",
    "VALIDITY: (a) neither run may have an OOM kill or killed workload step in its static group in Phase 2; "
    "(b) the Phase 1 mismatch must follow the microVM slots, not the group labels: p_C and p_D must lie on "
    "opposite sides of 1 (or at least one of them within 5% of 1); if both are below 0.95 or both above 1.05, the "
    "difference follows the group labels rather than the slots and the combined estimate is INVALID; (c) each run "
    "must have its Phase 2 window complete (at least 55 minutes of samples). If invalid, still report every number.",
    "VERDICT on the combined reduction, same thresholds as each run: SUCCESS if at least 15% and no OOM kill or "
    "killed step in the managed group of either run in Phase 2; PARTIAL if at least 5% and not SUCCESS; FAILURE if "
    "below 5%, or if either run's Linux VM MemAvailable fell below 256 MiB in Phase 2 (take that from each "
    "results.json).",
)

APPLIED_ORDER = (
    "INVALID if r_C or r_D cannot be computed (a Phase 2 group mean is missing or not positive), because there is "
    "no combined ratio.",
    "INVALID if either run's static group had a guest OOM kill or a killed workload step in Phase 2 (validity a).",
    "INVALID if p_C and p_D are both below 0.95 or both above 1.05, or if either cannot be computed (validity b).",
    "INVALID if either run's complete samples reach less than 55 minutes into Phase 2 (validity c).",
    "FAILURE if either run's host_available_mib (the Linux VM's MemAvailable) was below 256 MiB in any row recorded "
    "in Phase 2, or if the combined reduction < 0.05.",
    "SUCCESS if the combined reduction >= 0.15 and neither run's managed group had a guest OOM kill or a killed "
    "step in Phase 2.",
    "PARTIAL otherwise (combined reduction >= 0.05, with or without kills in a managed group).",
)

RUNS = ("C", "D")

# The rule's verdict counts host memory and kills, not the work the guests finished. summary.md
# says so right under the verdict, with the numbers from the independent checks of the combined
# result when they sit in the same output folder (written by hand, not by this script).
CHECKS_FILE = "independent-checks.json"
WRITE_UP = "docs/validation/firecracker-results.md"
WRITE_UP_SECTION = "Runs C and D combined"


# ---------------------------------------------------------------- small helpers


def dig(data, *keys):
    """data[k1][k2]..., or None where a level is missing or not a dict."""
    for key in keys:
        if not isinstance(data, dict) or key not in data:
            return None
        data = data[key]
    return data


def number(value):
    """A finite float, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def whole(value):
    """A count stored as an int (or a float with no fraction), or None."""
    value = number(value)
    return None if value is None or value != int(value) else int(value)


def ratio(numerator, denominator):
    if numerator is None or denominator is None or denominator <= 0 or numerator < 0:
        return None
    return numerator / denominator


def combined_ratio(r_c, r_d):
    """R = sqrt(r_C * r_D), or None."""
    if r_c is None or r_d is None or r_c <= 0 or r_d <= 0:
        return None
    return math.sqrt(r_c * r_d)


def slot_effect(first, second):
    """sqrt(first / second), or None."""
    if first is None or second is None or first <= 0 or second <= 0:
        return None
    return math.sqrt(first / second)


def rounded(value):
    return None if value is None else round(value, DECIMALS)


def total(values):
    """The sum, or None when any value is unknown."""
    values = list(values)
    return None if not values or any(v is None for v in values) else sum(values)


def phase1_follows_labels(p_c, p_d):
    """'below 0.95' or 'above 1.05' when both Phase 1 ratios lie beyond the band on the same side, else None."""
    a, b = rounded(p_c), rounded(p_d)
    if a < LABEL_LOW and b < LABEL_LOW:
        return f"below {LABEL_LOW}"
    if a > LABEL_HIGH and b > LABEL_HIGH:
        return f"above {LABEL_HIGH}"
    return None


# ---------------------------------------------------------------- reading one run


def run_facts(data, path=None):
    """The numbers the combination needs from one run's results.json, keyed as stored."""
    if not isinstance(data, dict) or not all(isinstance(data.get(key), dict) for key in ("verdict", "groups")):
        raise ValueError(f"{path or 'the input'} does not hold analyze_paired_run.py's results.json")
    inputs = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}
    static_vms = list(dig(data, "groups", "S", "vms") or inputs.get("static_vms") or [])
    managed_vms = list(dig(data, "groups", "M", "vms") or inputs.get("managed_vms") or [])

    means = {
        phase: {
            "static": number(dig(data, "groups", "S", phase, "rss", "mean")),
            "managed": number(dig(data, "groups", "M", phase, "rss", "mean")),
        }
        for phase in ("phase1", "phase2")
    }
    kills = {
        title: {
            "oom_kills": whole(dig(data, "groups", key, "phase2", "oom_kills")),
            "killed_steps": whole(dig(data, "groups", key, "phase2", "killed_steps")),
        }
        for key, title in (("S", "static"), ("M", "managed"))
    }

    vms = data.get("vms") if isinstance(data.get("vms"), dict) else {}
    agent = data.get("agent_log") if isinstance(data.get("agent_log"), dict) else None
    per_vm = {}
    for vm in managed_vms:
        p2 = dig(vms, vm, "phase2")
        agent_p2 = dig(agent, "vms", vm, "phase2") if agent is not None else None
        per_vm[vm] = {
            "target_changes": whole(dig(p2, "balloon_target", "changes")),
            "target_reversals": whole(dig(p2, "balloon_target", "reversals")),
            "actual_reversals": whole(dig(p2, "balloon_actual", "reversals")),
            "agent_log_changes": whole(dig(agent_p2, "changes")),
            "agent_log_reversals": whole(dig(agent_p2, "reversals")),
        }
    reversals = {
        key: total(entry[key] for entry in per_vm.values())
        for key in ("target_changes", "target_reversals", "actual_reversals", "agent_log_changes",
                    "agent_log_reversals")
    }

    def lowest_available(members):
        found = [(number(dig(vms, vm, "phase2", "min_guest_available_mib")), vm) for vm in members]
        found = [(value, vm) for value, vm in found if value is not None]
        if not found:
            return {"mib": None, "vm": None}
        value, vm = min(found)
        return {"mib": value, "vm": vm}

    stored = data["verdict"]
    warnings = data.get("warnings") if isinstance(data.get("warnings"), list) else []
    return {
        "file": None if path is None else str(path),
        "own_verdict": stored.get("verdict") if isinstance(stored.get("verdict"), str) else None,
        "own_reasons": [str(r) for r in stored.get("reasons", [])] if isinstance(stored.get("reasons"), list) else [],
        "own_reduction": number(stored.get("reduction")),
        "own_phase1_ratio": number(stored.get("phase1_ratio")),
        "own_rule": stored.get("rule"),
        "static_vms": static_vms,
        "managed_vms": managed_vms,
        "first_sample_utc": inputs.get("first_sample_utc"),
        "live_start_utc": inputs.get("live_start_utc") or dig(data, "phases", "phase2", "start_utc"),
        "live_end_utc": inputs.get("live_end_utc") or dig(data, "phases", "phase2", "end_utc"),
        "live_minutes": number(inputs.get("live_minutes")),
        "phase2_covered_minutes": number(dig(data, "phases", "phase2", "covered_minutes")),
        "phase2_planned_minutes": number(dig(data, "phases", "phase2", "planned_minutes")),
        "phase2_complete_samples": whole(dig(data, "phases", "phase2", "complete_samples")),
        "mean_rss_mib": means,
        "phase1_ratio": ratio(means["phase1"]["managed"], means["phase1"]["static"]),
        "phase2_ratio": ratio(means["phase2"]["managed"], means["phase2"]["static"]),
        "phase2_kills": kills,
        "host_min_available_mib_phase2": number(dig(data, "host", "phase2", "min_available_mib_all_rows")),
        "managed_balloon_mib_phase2": {
            "mean": number(dig(data, "groups", "M", "phase2", "balloon_actual", "mean")),
            "time_weighted_mean": number(dig(data, "groups", "M", "phase2", "balloon_actual", "time_weighted_mean")),
            "peak": number(dig(data, "groups", "M", "phase2", "balloon_actual", "peak")),
        },
        "managed_reversals_phase2": reversals,
        "managed_reversals_phase2_per_vm": per_vm,
        "agent_log_alignment": dig(agent, "alignment"),
        "lowest_guest_available_mib_phase2": {
            "static": lowest_available(static_vms),
            "managed": lowest_available(managed_vms),
        },
        "warnings": [str(w) for w in warnings],
    }


# ---------------------------------------------------------------- the verdict


def decide_verdict(ratios, static_kills, managed_kills, covered_minutes, host_min):
    """Apply RULE in the order of APPLIED_ORDER. Returns (verdict, reasons, validity).

    ratios: {"r_C", "r_D", "p_C", "p_D"}, None where unknown. static_kills and
    managed_kills: {"C": (oom_kills, killed_steps), "D": (...)}. covered_minutes
    and host_min: {"C": value, "D": value}. validity maps each check to True
    (passed), False (failed) or None (could not be checked).
    """
    r_c, r_d, p_c, p_d = (ratios.get(name) for name in ("r_C", "r_D", "p_C", "p_D"))
    combined = combined_ratio(r_c, r_d)
    invalid = []
    validity = {}

    validity["ratios_computable"] = combined is not None
    if combined is None:
        missing = [name for name, value in (("r_C", r_c), ("r_D", r_d)) if value is None or value <= 0]
        invalid.append(
            f"{' and '.join(missing)} cannot be computed (a Phase 2 group mean is missing or not positive), "
            "so there is no combined ratio."
        )

    checks = []
    for run in RUNS:
        oom, killed = static_kills.get(run, (None, None))
        if oom is None or killed is None:
            checks.append(None)
            invalid.append(
                f"Run {run}'s results.json does not record the static group's kills in Phase 2, so validity (a) "
                "cannot be checked."
            )
        elif oom or killed:
            checks.append(False)
            invalid.append(
                f"Run {run}'s static group had {oom} guest OOM kills and {killed} killed steps in Phase 2: the "
                "workload itself broke (validity a)."
            )
        else:
            checks.append(True)
    validity["a_static_groups_unbroken"] = False if False in checks else (None if None in checks else True)

    if p_c is None or p_d is None:
        validity["b_phase1_follows_slots"] = None
        missing = [name for name, value in (("p_C", p_c), ("p_D", p_d)) if value is None]
        invalid.append(
            f"{' and '.join(missing)} cannot be computed (a Phase 1 group mean is missing or not positive), so "
            "validity (b) cannot be checked."
        )
    else:
        side = phase1_follows_labels(p_c, p_d)
        validity["b_phase1_follows_slots"] = side is None
        if side:
            invalid.append(
                f"In Phase 1 meanM/meanS was {p_c:.4f} in Run C and {p_d:.4f} in Run D, both {side}: the "
                "difference follows the group labels rather than the microVM slots (validity b)."
            )

    checks = []
    for run in RUNS:
        minutes = covered_minutes.get(run)
        if minutes is None:
            checks.append(None)
            invalid.append(
                f"Run {run}'s results.json does not record how far its samples reach into Phase 2, so validity (c) "
                "cannot be checked."
            )
        elif rounded(minutes) < MIN_PHASE2_MINUTES:
            checks.append(False)
            invalid.append(
                f"Run {run}'s complete samples reach {minutes:.1f} minutes into Phase 2, less than "
                f"{MIN_PHASE2_MINUTES} (validity c)."
            )
        else:
            checks.append(True)
    validity["c_phase2_complete"] = False if False in checks else (None if None in checks else True)
    validity["valid"] = not invalid
    if invalid:
        return "INVALID", invalid, validity

    reduction = 1 - combined
    level = rounded(reduction)
    failures = []
    for run in RUNS:
        lowest = host_min.get(run)
        if lowest is not None and lowest < HOST_FLOOR_MIB:
            failures.append(
                f"Run {run}'s Linux VM host_available_mib fell to {lowest:.0f} MiB in Phase 2 "
                f"(the limit is {HOST_FLOOR_MIB} MiB)."
            )
    if level < PARTIAL_REDUCTION:
        failures.append(f"The combined reduction was {reduction:.1%}, below 5%.")
    if failures:
        return "FAILURE", failures, validity

    kills = {run: managed_kills.get(run, (None, None)) for run in RUNS}
    unknown = [run for run in RUNS if None in kills[run]]
    killed = [run for run in RUNS if run not in unknown and any(kills[run])]
    if level >= SUCCESS_REDUCTION and not unknown and not killed:
        return "SUCCESS", [
            f"The combined reduction was {reduction:.1%} (at least 15%), and neither run's managed group had a "
            "guest OOM kill or a killed step in Phase 2."
        ], validity
    if level >= SUCCESS_REDUCTION:
        detail = [
            f"Run {run}: {kills[run][0]} guest OOM kills and {kills[run][1]} killed steps" for run in killed
        ] + [f"Run {run}: kills not recorded" for run in unknown]
        return "PARTIAL", [
            f"The combined reduction was {reduction:.1%}, but a managed group had kills in Phase 2 "
            f"({'; '.join(detail)})."
        ], validity
    return "PARTIAL", [f"The combined reduction was {reduction:.1%}: at least 5% but below 15%."], validity


def slot_reading(value, heavy_vms, light_vms, phase):
    if value is None:
        return f"The {phase} slot effect cannot be computed."
    return (
        f"S = {value:.4f} in {phase}: the slots that held Run C's managed group ({', '.join(heavy_vms) or 'n/a'}) "
        f"ran {value:.4f} times as heavy as the slots that held Run C's static group "
        f"({', '.join(light_vms) or 'n/a'}), so the static group's slots ran {1 / value:.4f} times as heavy as the "
        "managed group's, if the slot effect was the same factor in both runs."
    )


def combine(run_c, run_d, run_c_path=None, run_d_path=None):
    """Every number of the pre-registered combination. run_c and run_d are parsed results.json files."""
    runs = {"C": run_facts(run_c, run_c_path), "D": run_facts(run_d, run_d_path)}
    c, d = runs["C"], runs["D"]
    ratios = {"r_C": c["phase2_ratio"], "r_D": d["phase2_ratio"], "p_C": c["phase1_ratio"], "p_D": d["phase1_ratio"]}
    combined = combined_ratio(ratios["r_C"], ratios["r_D"])
    verdict, reasons, validity = decide_verdict(
        ratios,
        {run: (runs[run]["phase2_kills"]["static"]["oom_kills"], runs[run]["phase2_kills"]["static"]["killed_steps"])
         for run in RUNS},
        {run: (runs[run]["phase2_kills"]["managed"]["oom_kills"],
               runs[run]["phase2_kills"]["managed"]["killed_steps"]) for run in RUNS},
        {run: runs[run]["phase2_covered_minutes"] for run in RUNS},
        {run: runs[run]["host_min_available_mib_phase2"] for run in RUNS},
    )
    slot2 = slot_effect(ratios["r_C"], ratios["r_D"])
    slot1 = slot_effect(ratios["p_C"], ratios["p_D"])

    warnings = []
    if c["static_vms"] != d["managed_vms"] or c["managed_vms"] != d["static_vms"]:
        if set(c["static_vms"]) == set(d["managed_vms"]) and set(c["managed_vms"]) == set(d["static_vms"]):
            warnings.append(
                "Run D swaps Run C's groups but pairs the VMs in a different order, so its per-pair numbers do not "
                "line up with Run C's."
            )
        else:
            warnings.append(
                f"Run D's groups are not Run C's swapped (Run C: S {', '.join(c['static_vms']) or 'n/a'}, M "
                f"{', '.join(c['managed_vms']) or 'n/a'}; Run D: S {', '.join(d['static_vms']) or 'n/a'}, M "
                f"{', '.join(d['managed_vms']) or 'n/a'}), so a slot effect does not cancel in R."
            )
    for run in RUNS:
        if runs[run]["host_min_available_mib_phase2"] is None:
            warnings.append(
                f"Run {run} has no host_available_mib reading in Phase 2, so the 256 MiB check could not be made "
                "for it."
            )
    if c["live_minutes"] is not None and d["live_minutes"] is not None and c["live_minutes"] != d["live_minutes"]:
        warnings.append(f"Phase 2 was {c['live_minutes']:g} minutes in Run C and {d['live_minutes']:g} in Run D.")
    if c["own_rule"] != d["own_rule"]:
        warnings.append("The two runs were analysed with different verdict rule texts.")

    return {
        "verdict": {
            "verdict": verdict,
            "reasons": reasons,
            "valid": validity["valid"],
            "validity": validity,
            "combined_ratio": combined,
            "combined_reduction": None if combined is None else 1 - combined,
            "slot_effect_phase2": slot2,
            "slot_effect_phase1": slot1,
            "rule": list(RULE),
            "applied_order": list(APPLIED_ORDER),
        },
        "ratios": ratios,
        "slot_effect": {
            "phase2": slot2,
            "phase1": slot1,
            "run_c_managed_slots": c["managed_vms"],
            "run_c_static_slots": c["static_vms"],
            "reading_phase2": slot_reading(slot2, c["managed_vms"], c["static_vms"], "Phase 2"),
            "reading_phase1": slot_reading(slot1, c["managed_vms"], c["static_vms"], "Phase 1"),
        },
        "runs": runs,
        "inputs": {"run_c": c["file"], "run_d": d["file"]},
        "warnings": warnings,
    }


# ---------------------------------------------------------------- writing results


def clean_for_json(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: clean_for_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_for_json(item) for item in value]
    return value


def mib(value):
    return "n/a" if value is None else f"{value:,.0f}"


def pct(value):
    return "n/a" if value is None else f"{value:.1%}"


def four(value):
    return "n/a" if value is None else f"{value:.4f}"


def count(value):
    return "n/a" if value is None else str(value)


def text(value):
    return "n/a" if value in (None, "") else str(value)


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return lines


def check_text(value):
    return {True: "passed", False: "failed", None: "could not be checked"}[value]


def load_checks(out_dir):
    """The independent checks in out_dir as a dict, or None when the file is missing or unreadable."""
    path = Path(out_dir) / CHECKS_FILE
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        log.warning("%s could not be read (%s); summary.md points to the write-up instead", path, err)
        return None
    return data if isinstance(data, dict) else None


def _number(value):
    """A finite int or float (not a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value if math.isfinite(value) else None


def _numbers(value):
    """A non-empty list of finite numbers, else None."""
    if not isinstance(value, list) or not value:
        return None
    numbers = [_number(item) for item in value]
    return None if any(n is None for n in numbers) else numbers


def _plain(value):
    """7 for 7.0, 7.4 for 7.4: how the write-up prints a percentage or MiB figure."""
    return f"{value:,.0f}" if float(value).is_integer() else f"{value:,.1f}"


def _and_list(items):
    """'a', 'a and b', 'a, b, and c'."""
    if len(items) < 3:
        return " and ".join(items)
    return ", ".join(items[:-1]) + ", and " + items[-1]


COUNT_WORDS = {1: "one", 2: "two", 3: "three", 4: "four", 5: "five", 6: "six", 7: "seven", 8: "eight"}


def caveat_paragraph(checks):
    """The paragraph under the verdict: what the rule leaves out, from the independent checks when given."""
    lead = "This is the verdict of the rule alone."
    if checks is None:
        return (
            f"{lead} The rule counts host memory and kills, not the work the guests finished; read it with the "
            f"section \"{WRITE_UP_SECTION}\" in {WRITE_UP}."
        )
    findings = []
    steps = _number(checks.get("work_steps_ratio"))
    if steps is not None:
        findings.append(
            f"the managed guests did much less work than their static twins (about {steps:.0%} of their "
            "workload steps)"
        )
    lows = _numbers(checks.get("min_guest_available_mib"))
    if lows is not None:
        many = len(lows) > 1
        findings.append(
            f"{COUNT_WORDS.get(len(lows), str(len(lows)))} managed guest{'s' if many else ''} "
            f"{'were' if many else 'was'} squeezed to {_and_list([_plain(low) for low in lows])} MiB available"
        )
    equal = _numbers(checks.get("equal_work_saving_estimate_pct"))
    if equal is not None:
        low, high = min(equal), max(equal)
        estimate = f"{_plain(low)}%" if low == high else f"{_plain(low)} to {_plain(high)}%"
        findings.append(f"at equal work the saving is an estimated {estimate}")
    where = f"Read it with {CHECKS_FILE} in this folder and the section \"{WRITE_UP_SECTION}\" in {WRITE_UP}"
    return f"{lead} {where}" + (f": {_and_list(findings)}." if findings else ".")


def render_summary(results, checks=None):
    """summary.md as text. checks is independent-checks.json as a dict (see load_checks), or None."""
    v, ratios, runs, slot = results["verdict"], results["ratios"], results["runs"], results["slot_effect"]
    validity = v["validity"]
    out = ["# Runs C and D combined: crossover analysis", "", f"Verdict: **{v['verdict']}**", ""]
    out += [f"- {reason}" for reason in v["reasons"]]
    out += [
        "",
        caveat_paragraph(checks),
        "",
        "Combined reduction in mean summed Firecracker RSS over Phase 2 (sample means): "
        f"{pct(v['combined_reduction'])} (R = sqrt(r_C * r_D) = {four(v['combined_ratio'])}, "
        f"r_C = {four(ratios['r_C'])}, r_D = {four(ratios['r_D'])}).",
        "",
        f"Validity: (a) static groups unbroken in Phase 2: {check_text(validity['a_static_groups_unbroken'])}; "
        f"(b) Phase 1 mismatch follows the slots: {check_text(validity['b_phase1_follows_slots'])}; "
        f"(c) Phase 2 complete in both runs: {check_text(validity['c_phase2_complete'])}.",
        "",
        f"Slot effect: Phase 2 {four(slot['phase2'])}, Phase 1 {four(slot['phase1'])}.",
        "",
        "## The rule (fixed before Run D)",
        "",
    ]
    for index, paragraph in enumerate(v["rule"]):
        out += ([">"] if index else []) + [f"> {paragraph}"]
    out += [
        "",
        "How it is applied, in order:",
        "",
    ]
    out += [f"{i}. {step}" for i, step in enumerate(v["applied_order"], start=1)]
    out += [
        "",
        f"Ratios are rounded to {DECIMALS} decimal places before they are compared. Kill counts, Phase 2 coverage "
        "and the Linux VM's lowest host_available_mib are taken as each run's results.json stores them.",
        "",
        "Reading S: r_C carries the slot effect one way and r_D the other, so S above 1 means the slots that held "
        "Run C's managed group backed more memory than the slots that held its static group, and S below 1 the "
        "reverse.",
        "",
        "## Ratios (managed over static, mean summed Firecracker RSS)",
        "",
    ]
    out += table(
        ["Quantity", "Run C", "Run D", "Combined"],
        [
            ["Phase 2 ratio", four(ratios["r_C"]), four(ratios["r_D"]), f"R = {four(v['combined_ratio'])}"],
            ["Phase 2 reduction (1 - ratio)",
             pct(None if ratios["r_C"] is None else 1 - ratios["r_C"]),
             pct(None if ratios["r_D"] is None else 1 - ratios["r_D"]), pct(v["combined_reduction"])],
            ["Phase 1 ratio", four(ratios["p_C"]), four(ratios["p_D"]), "n/a"],
            ["Slot effect", "", "", f"Phase 2 {four(slot['phase2'])}, Phase 1 {four(slot['phase1'])}"],
        ],
    )
    out += ["", f"- {slot['reading_phase2']}", f"- {slot['reading_phase1']}", "", "## Each run", ""]

    def both(get):
        return [get(runs["C"]), get(runs["D"])]

    def kills(run, group):
        k = run["phase2_kills"][group]
        return f"{count(k['oom_kills'])} OOM kills, {count(k['killed_steps'])} killed steps"

    def lowest(run, group):
        low = run["lowest_guest_available_mib_phase2"][group]
        return "n/a" if low["mib"] is None else f"{mib(low['mib'])} MiB ({low['vm']})"

    def means(run, phase):
        m = run["mean_rss_mib"][phase]
        return f"{mib(m['static'])} / {mib(m['managed'])}"

    def coverage(run):
        covered, planned = run["phase2_covered_minutes"], run["phase2_planned_minutes"]
        return "n/a" if covered is None else f"{covered:.1f} of {'n/a' if planned is None else f'{planned:.0f}'}"

    moves = {run: runs[run]["managed_reversals_phase2"] for run in RUNS}

    rows = [
        ["results.json", *both(lambda r: f"`{text(r['file'])}`")],
        ["Own verdict (as stored)", *both(lambda r: text(r["own_verdict"]))],
        ["Own reduction (as stored)", *both(lambda r: pct(r["own_reduction"]))],
        ["Own Phase 1 ratio (as stored)", *both(lambda r: four(r["own_phase1_ratio"]))],
        ["Static group S", *both(lambda r: ", ".join(r["static_vms"]) or "n/a")],
        ["Managed group M", *both(lambda r: ", ".join(r["managed_vms"]) or "n/a")],
        ["First sample", *both(lambda r: text(r["first_sample_utc"]))],
        ["Go-live", *both(lambda r: text(r["live_start_utc"]))],
        ["End of Phase 2", *both(lambda r: text(r["live_end_utc"]))],
        ["Phase 2 reached by complete samples (minutes)", *both(coverage)],
        ["Phase 2 complete samples", *both(lambda r: count(r["phase2_complete_samples"]))],
        ["Mean summed RSS, Phase 1, S / M (MiB)", *both(lambda r: means(r, "phase1"))],
        ["Mean summed RSS, Phase 2, S / M (MiB)", *both(lambda r: means(r, "phase2"))],
        ["Managed balloons held, Phase 2 mean (MiB)", *both(lambda r: mib(r["managed_balloon_mib_phase2"]["mean"]))],
        ["Managed balloons held, Phase 2 time-weighted (MiB)",
         *both(lambda r: mib(r["managed_balloon_mib_phase2"]["time_weighted_mean"]))],
        ["Managed balloon target changes / reversals, Phase 2",
         *[f"{count(moves[run]['target_changes'])} / {count(moves[run]['target_reversals'])}" for run in RUNS]],
        ["Managed balloon actual reversals, Phase 2", *[count(moves[run]["actual_reversals"]) for run in RUNS]],
        ["Agent log reversals, Phase 2", *[count(moves[run]["agent_log_reversals"]) for run in RUNS]],
        ["Lowest guest MemAvailable, Phase 2, S", *both(lambda r: lowest(r, "static"))],
        ["Lowest guest MemAvailable, Phase 2, M", *both(lambda r: lowest(r, "managed"))],
        ["Kills, Phase 2, S", *both(lambda r: kills(r, "static"))],
        ["Kills, Phase 2, M", *both(lambda r: kills(r, "managed"))],
        ["Linux VM lowest host_available_mib, Phase 2 (MiB)", *both(lambda r: mib(r["host_min_available_mib_phase2"]))],
    ]
    out += table(["", "Run C", "Run D"], rows)
    for run in RUNS:
        reasons = runs[run]["own_reasons"]
        out += ["", f"Run {run}'s own verdict reasons:", ""]
        out += [f"- {reason}" for reason in reasons] or ["- None recorded."]

    out += ["", "## Balloon moves per managed VM in Phase 2", ""]
    for run in RUNS:
        per_vm = runs[run]["managed_reversals_phase2_per_vm"]
        out += [f"Run {run}:", ""]
        out += table(
            ["VM", "Target changes", "Target reversals", "Actual reversals", "Agent log changes",
             "Agent log reversals"],
            [[vm, count(e["target_changes"]), count(e["target_reversals"]), count(e["actual_reversals"]),
              count(e["agent_log_changes"]), count(e["agent_log_reversals"])] for vm, e in per_vm.items()]
            or [["n/a"] * 6],
        )
        out += [""]
    out += [
        "A reversal is a move in the opposite direction to the move before it. Target and actual come from each "
        "run's CSV columns; the agent log counts are n/a when that run was analysed without its agent log.",
        "",
        "## Warnings",
        "",
    ]
    out += [f"- {w}" for w in results["warnings"]] or ["- None."]
    for run in RUNS:
        own = runs[run]["warnings"]
        out += ["", f"Run {run}'s own analysis warnings ({len(own)}):", ""]
        out += [f"- {w}" for w in own] or ["- None."]
    out += [
        "",
        "## How the numbers are computed",
        "",
        "- r and p are groups.M.<phase>.rss.mean divided by groups.S.<phase>.rss.mean from each results.json: the "
        "mean over complete samples of the group's summed Firecracker RSS.",
        "- Kills are groups.<S or M>.phase2.oom_kills and killed_steps; Phase 2 coverage is "
        "phases.phase2.covered_minutes (how far after go-live the last complete sample came); the Linux VM check "
        "uses host.phase2.min_available_mib_all_rows.",
        "- Balloons held are groups.M.phase2.balloon_actual; reversals are summed over the managed VMs; the lowest "
        "guest MemAvailable is the smallest vms.<vm>.phase2.min_guest_available_mib in each group.",
        "",
    ]
    return "\n".join(out)


def load_results(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold analyze_paired_run.py's results.json")
    return data


def run(run_c_path, run_d_path, out_dir):
    """Read both results.json files, combine them, and write results.json and summary.md. Returns the results.

    summary.md quotes the independent checks' numbers under the verdict when out_dir already holds
    independent-checks.json; results.json never reads that file.
    """
    results = combine(load_results(run_c_path), load_results(run_d_path), run_c_path, run_d_path)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(clean_for_json(results), indent=2, allow_nan=False) + "\n")
    (out / "summary.md").write_text(render_summary(results, load_checks(out)))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pre-registered combination of Run C and Run D (the crossover).")
    parser.add_argument("--run-c", required=True, help="Run C's results.json from analyze_paired_run.py")
    parser.add_argument("--run-d", required=True, help="Run D's results.json from analyze_paired_run.py")
    parser.add_argument("--out", required=True, help="folder for results.json and summary.md")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        results = run(args.run_c, args.run_d, args.out)
    except (OSError, ValueError) as err:
        log.error("%s", err)
        return 1
    verdict = results["verdict"]
    print(f"verdict: {verdict['verdict']}")
    for reason in verdict["reasons"]:
        print(f"  {reason}")
    print(f"wrote {Path(args.out) / 'summary.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
