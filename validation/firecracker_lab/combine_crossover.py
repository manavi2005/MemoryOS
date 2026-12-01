"""Pre-registered combination of two paired runs (the crossover).

--rule cd (the default) is the rule written before Run D, for Runs C and D. Run D
repeats Run C with the groups swapped between the microVM slots: in Run C the
static group S is vm-0001 to vm-0004 and the managed group M is vm-0005 to vm-0008,
in Run D it is the other way round. If one block of slots backs more memory than the
other by the same factor in both runs, that factor counts for MemoryOS in one run
and against it in the other, and the geometric mean of the two ratios cancels it.

--rule ef is the rule written before Run E, for Runs E and F. It counts work as well
as memory: R_work combines the two runs' managed/static ratios of schedule progress
the same way, a placebo P from Phase 1 must lie within 0.90 to 1.10, and a managed
guest must not go below 32 MiB MemAvailable (RULE_EF has the whole rule).

Each run is first analysed on its own by analyze_paired_run.py. This script reads
the two results.json files, applies the chosen rule exactly as written (summary.md
quotes it) and writes results.json (every number) and summary.md into --out. Runs
are given as --run-1 and --run-2 (or --run-c and --run-d); under --rule ef they are
labelled by the run_name in their results.json. Under --rule cd, when --out already
holds independent-checks.json, summary.md quotes its work and safety numbers under the
verdict; results.json never depends on that file. Both rules also report the work
each group got done (steps, MiB filled, schedule progress, stall time); under --rule
cd that is not part of the verdict.

Usage:
    python validation/firecracker_lab/combine_crossover.py \\
        --run-c run-c-results/results.json --run-d run-d-results/results.json \\
        --out crossover-results
    python validation/firecracker_lab/combine_crossover.py --rule ef \\
        --run-1 run-e-results/results.json --run-2 run-f-results/results.json \\
        --out crossover-ef-results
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
# --rule cd names its runs by their role in RULE, whatever run_name their results.json holds.
CD_LABELS = {"C": "Run C", "D": "Run D"}
RULES = ("cd", "ef")

# --rule ef, written before Run E boots. RULE_EF is quoted verbatim in summary.md and results.json.
RUNS_EF = ("E", "F")
WORK_SUCCESS_RATIO = 0.90
WORK_PARTIAL_RATIO = 0.75
PLACEBO_LOW, PLACEBO_HIGH = 0.90, 1.10
MANAGED_FLOOR_MIB = 32

RULE_EF = (
    "MEMORY: r_E and r_F are the managed/static ratios of mean summed Firecracker RSS over Phase 2 (sample means); "
    "R_mem = sqrt(r_E x r_F); reduction = 1 - R_mem. WORK: w_E and w_F are the managed/static ratios of schedule "
    "progress over Phase 2; R_work = sqrt(w_E x w_F). PLACEBO: P = sqrt(p_E x p_F) where p are the Phase 1 "
    "managed/static ratios of mean summed Firecracker RSS. VALIDITY: (a) no OOM kill or killed workload step in "
    "either static group in Phase 2; (b) 0.90 <= P <= 1.10; (c) both Phase 2 windows have at least 55 minutes of "
    "samples; (d) both static groups made schedule progress in Phase 2. VERDICT: SUCCESS if reduction >= 0.15 and "
    "R_work >= 0.90 and no managed guest had an OOM kill or killed step in Phase 2 and no managed guest's "
    "MemAvailable fell below 32 MiB in Phase 2 and the Linux VM stayed at or above 256 MiB available; PARTIAL if not "
    "SUCCESS and reduction >= 0.05 and R_work >= 0.75 and the Linux VM stayed at or above 256 MiB; FAILURE "
    "otherwise. If invalid, still report every number."
)

APPLIED_ORDER_EF = (
    "INVALID if R_mem or R_work cannot be computed: a Phase 2 group mean of Firecracker RSS is missing or not "
    "positive, or a group's Phase 2 schedule progress is missing (or the static group's is 0, which validity d "
    "also catches).",
    "INVALID if either run's static group had a guest OOM kill or a killed workload step in Phase 2 (validity a).",
    "INVALID if P is below 0.90 or above 1.10, or cannot be computed (validity b).",
    "INVALID if either run's complete samples reach less than 55 minutes into Phase 2 (validity c).",
    "INVALID if either run's static group made no schedule progress in Phase 2, or its progress is unknown "
    "(validity d).",
    "SUCCESS if reduction >= 0.15, R_work >= 0.90, neither run's managed group had a guest OOM kill or a killed "
    "step in Phase 2, no managed guest's lowest guest_available_mib over the rows of Phase 2 was below 32 MiB, and "
    "both runs' lowest host_available_mib (the Linux VM's MemAvailable) in Phase 2 was at least 256 MiB.",
    "PARTIAL if not SUCCESS, reduction >= 0.05, R_work >= 0.75, and both runs' lowest host_available_mib in Phase 2 "
    "was at least 256 MiB.",
    "FAILURE otherwise. A condition that cannot be checked, because a number is missing from a results.json, "
    "counts as not met.",
)

# Work numbers read from each results.json (groups.<S|M>.<phase>.work); the first four get ratios.
WORK_RATIO_KEYS = ("steps", "memory_steps", "mib_filled", "schedule_progress_s")
WORK_COUNT_KEYS = ("steps", "memory_steps", "stalls")
WORK_KEYS = WORK_RATIO_KEYS + ("stall_s", "stalls", "longest_gap_s", "lowest_meminfo_available_mib")
PHASES = ("phase1", "phase2")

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


def geometric_mean(first, second):
    """sqrt(first * second) for ratios that may be 0 (a group that got nothing done), or None."""
    if first is None or second is None or first < 0 or second < 0:
        return None
    return math.sqrt(first * second)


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

    def lowest_available_every_row(members):
        """Over every row of Phase 2; a results.json written before that key existed gives the complete samples."""
        found, without = [], []
        for vm in members:
            value = number(dig(vms, vm, "phase2", "min_guest_available_mib_all_rows"))
            if value is None:
                value = number(dig(vms, vm, "phase2", "min_guest_available_mib"))
            if value is None:
                without.append(vm)
            else:
                found.append((value, vm))
        value, vm = min(found) if found else (None, None)
        return {"mib": value, "vm": vm, "vms_without_reading": without}

    def group_work(key, phase):
        stored_work = dig(data, "groups", key, phase, "work")
        return {
            name: (whole if name in WORK_COUNT_KEYS else number)(dig(stored_work, name)) for name in WORK_KEYS
        }

    work = {phase: {"static": group_work("S", phase), "managed": group_work("M", phase)} for phase in PHASES}
    stored = data["verdict"]
    warnings = data.get("warnings") if isinstance(data.get("warnings"), list) else []
    run_name = inputs.get("run_name")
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
        "run_name": run_name.strip() if isinstance(run_name, str) and run_name.strip() else None,
        "lowest_guest_available_mib_phase2_all_rows": {
            "static": lowest_available_every_row(static_vms),
            "managed": lowest_available_every_row(managed_vms),
        },
        "work": work,
        "work_ratios": {
            phase: {key: ratio(work[phase]["managed"][key], work[phase]["static"][key]) for key in WORK_RATIO_KEYS}
            for phase in PHASES
        },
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


def decide_verdict_ef(ratios, static_kills, managed_kills, covered_minutes, static_progress, managed_lowest,
                      host_min, labels=None):
    """Apply RULE_EF in the order of APPLIED_ORDER_EF. Returns (verdict, reasons, validity).

    ratios: {"r_E", "r_F", "w_E", "w_F", "p_E", "p_F"}, None where unknown. The rest map
    "E" and "F" to: (oom_kills, killed_steps) for static_kills and managed_kills; minutes
    for covered_minutes; seconds for static_progress; {"mib", "vm"} (the lowest managed
    MemAvailable) for managed_lowest; MiB for host_min. labels names each run in the
    reasons (default "Run E" and "Run F"). validity maps each check to True (passed),
    False (failed) or None (could not be checked).
    """
    labels = labels or {run: f"Run {run}" for run in RUNS_EF}
    r_e, r_f, w_e, w_f, p_e, p_f = (ratios.get(name) for name in ("r_E", "r_F", "w_E", "w_F", "p_E", "p_F"))
    r_mem, r_work, placebo = combined_ratio(r_e, r_f), geometric_mean(w_e, w_f), combined_ratio(p_e, p_f)
    invalid, validity = [], {}

    validity["ratios_computable"] = r_mem is not None and r_work is not None
    missing = [name for name, value in (("r_E", r_e), ("r_F", r_f)) if value is None or value <= 0]
    missing += [name for name, value in (("w_E", w_e), ("w_F", w_f)) if value is None or value < 0]
    if missing:
        invalid.append(
            f"{_and_list(missing)} cannot be computed (a Phase 2 group mean is missing or not positive, or a group's "
            "schedule progress is missing or the static group's is 0), so there is no combined ratio."
        )

    checks = []
    for run in RUNS_EF:
        oom, killed = static_kills.get(run, (None, None))
        if oom is None or killed is None:
            checks.append(None)
            invalid.append(
                f"{labels[run]}'s results.json does not record the static group's kills in Phase 2, so validity (a) "
                "cannot be checked."
            )
        elif oom or killed:
            checks.append(False)
            invalid.append(
                f"{labels[run]}'s static group had {oom} guest OOM kills and {killed} killed steps in Phase 2: the "
                "workload itself broke (validity a)."
            )
        else:
            checks.append(True)
    validity["a_static_groups_unbroken"] = False if False in checks else (None if None in checks else True)

    if placebo is None:
        validity["b_placebo_within_band"] = None
        gone = [name for name, value in (("p_E", p_e), ("p_F", p_f)) if value is None or value <= 0]
        invalid.append(
            f"{_and_list(gone)} cannot be computed (a Phase 1 group mean is missing or not positive), so P and "
            "validity (b) cannot be checked."
        )
    else:
        inside = PLACEBO_LOW <= rounded(placebo) <= PLACEBO_HIGH
        validity["b_placebo_within_band"] = inside
        if not inside:
            invalid.append(
                f"P = sqrt(p_E x p_F) = {placebo:.4f} (p_E = {p_e:.4f}, p_F = {p_f:.4f}) is outside 0.90 to 1.10: "
                "the groups were not matched before go-live (validity b)."
            )

    checks = []
    for run in RUNS_EF:
        minutes = covered_minutes.get(run)
        if minutes is None:
            checks.append(None)
            invalid.append(
                f"{labels[run]}'s results.json does not record how far its samples reach into Phase 2, so validity "
                "(c) cannot be checked."
            )
        elif rounded(minutes) < MIN_PHASE2_MINUTES:
            checks.append(False)
            invalid.append(
                f"{labels[run]}'s complete samples reach {minutes:.1f} minutes into Phase 2, less than "
                f"{MIN_PHASE2_MINUTES} (validity c)."
            )
        else:
            checks.append(True)
    validity["c_phase2_complete"] = False if False in checks else (None if None in checks else True)

    checks = []
    for run in RUNS_EF:
        progress = static_progress.get(run)
        if progress is None:
            checks.append(None)
            invalid.append(
                f"{labels[run]}'s results.json does not record the static group's schedule progress in Phase 2, so "
                "validity (d) cannot be checked."
            )
        elif progress <= 0:
            checks.append(False)
            invalid.append(f"{labels[run]}'s static group made no schedule progress in Phase 2 (validity d).")
        else:
            checks.append(True)
    validity["d_static_progress"] = False if False in checks else (None if None in checks else True)
    validity["valid"] = not invalid
    if invalid:
        return "INVALID", invalid, validity

    reduction = 1 - r_mem
    level, work = rounded(reduction), rounded(r_work)

    host_misses = []
    for run in RUNS_EF:
        lowest = host_min.get(run)
        if lowest is None:
            host_misses.append(
                f"{labels[run]} has no host_available_mib reading in Phase 2, so the {HOST_FLOOR_MIB} MiB check "
                "could not be made."
            )
        elif lowest < HOST_FLOOR_MIB:
            host_misses.append(
                f"{labels[run]}'s Linux VM host_available_mib fell to {lowest:.0f} MiB in Phase 2 "
                f"(the limit is {HOST_FLOOR_MIB} MiB)."
            )
    guest_misses = []
    for run in RUNS_EF:
        oom, killed = managed_kills.get(run, (None, None))
        if oom is None or killed is None:
            guest_misses.append(f"{labels[run]}'s results.json does not record the managed group's kills in Phase 2.")
        elif oom or killed:
            guest_misses.append(
                f"{labels[run]}'s managed group had {oom} guest OOM kills and {killed} killed steps in Phase 2."
            )
        low = managed_lowest.get(run) or {}
        if low.get("mib") is None or low.get("vms_without_reading"):
            guest_misses.append(
                f"{labels[run]}'s results.json lacks a Phase 2 MemAvailable reading for "
                f"{_and_list(low.get('vms_without_reading') or ['its managed guests'])}, so the "
                f"{MANAGED_FLOOR_MIB} MiB check could not be made."
            )
        if low.get("mib") is not None and low["mib"] < MANAGED_FLOOR_MIB:
            guest_misses.append(
                f"{labels[run]}'s managed guest {low['vm']} went down to {_plain(low['mib'])} MiB MemAvailable in "
                f"Phase 2, below {MANAGED_FLOOR_MIB} MiB."
            )

    # Each miss is (what, sentence); a FAILURE lists the PARTIAL misses first, then the other SUCCESS misses.
    success_misses = []
    if level < SUCCESS_REDUCTION:
        success_misses.append(("reduction", f"The reduction was {reduction:.1%}, below 15%."))
    if work < WORK_SUCCESS_RATIO:
        success_misses.append(("work", f"R_work was {r_work:.4f}, below 0.90: the managed guests got through less "
                                       "of their schedule."))
    success_misses += [("guest", miss) for miss in guest_misses] + [("host", miss) for miss in host_misses]
    if not success_misses:
        return "SUCCESS", [
            f"The reduction was {reduction:.1%} (at least 15%) and R_work was {r_work:.4f} (at least 0.90); no "
            f"managed guest had a guest OOM kill or a killed step or went below {MANAGED_FLOOR_MIB} MiB MemAvailable "
            f"in Phase 2, and the Linux VM stayed at or above {HOST_FLOOR_MIB} MiB available in both runs."
        ], validity

    partial_misses = []
    if level < PARTIAL_REDUCTION:
        partial_misses.append(("reduction", f"The reduction was {reduction:.1%}, below 5%."))
    if work < WORK_PARTIAL_RATIO:
        partial_misses.append(("work", f"R_work was {r_work:.4f}, below 0.75."))
    partial_misses += [("host", miss) for miss in host_misses]
    if partial_misses:
        decided = {what for what, _ in partial_misses}
        return "FAILURE", [miss for _, miss in partial_misses] + [
            miss for what, miss in success_misses if what not in decided
        ], validity
    return "PARTIAL", [miss for _, miss in success_misses], validity


def slot_reading(value, heavy_vms, light_vms, phase):
    if value is None:
        return f"The {phase} slot effect cannot be computed."
    return (
        f"S = {value:.4f} in {phase}: the slots that held Run C's managed group ({', '.join(heavy_vms) or 'n/a'}) "
        f"ran {value:.4f} times as heavy as the slots that held Run C's static group "
        f"({', '.join(light_vms) or 'n/a'}), so the static group's slots ran {1 / value:.4f} times as heavy as the "
        "managed group's, if the slot effect was the same factor in both runs."
    )


def combined_work(runs, keys):
    """Each run's managed/static work ratios per phase and their geometric mean, as R combines the memory ratios."""
    first, second = keys
    out = {}
    for phase in PHASES:
        out[phase] = {}
        for key in WORK_RATIO_KEYS:
            a, b = runs[first]["work_ratios"][phase][key], runs[second]["work_ratios"][phase][key]
            out[phase][key] = {first: a, second: b, "combined": geometric_mean(a, b)}
    return out


def run_labels(runs, keys):
    """Each run's run_name from its results.json, else "Run 1" and "Run 2"; made distinct if they clash."""
    labels = {run: runs[run]["run_name"] or f"Run {index}" for index, run in enumerate(keys, start=1)}
    if len(set(labels.values())) < len(keys):
        labels = {run: f"{labels[run]} ({index})" for index, run in enumerate(keys, start=1)}
    return labels


def group_warnings(runs, keys, labels):
    """Warnings shared by both rules: the groups must be swapped, and the runs comparable."""
    first, second = keys
    a, b = runs[first], runs[second]
    warnings = []
    if a["static_vms"] != b["managed_vms"] or a["managed_vms"] != b["static_vms"]:
        if set(a["static_vms"]) == set(b["managed_vms"]) and set(a["managed_vms"]) == set(b["static_vms"]):
            warnings.append(
                f"{labels[second]} swaps {labels[first]}'s groups but pairs the VMs in a different order, so its "
                f"per-pair numbers do not line up with {labels[first]}'s."
            )
        else:
            warnings.append(
                f"{labels[second]}'s groups are not {labels[first]}'s swapped ({labels[first]}: S "
                f"{', '.join(a['static_vms']) or 'n/a'}, M {', '.join(a['managed_vms']) or 'n/a'}; {labels[second]}: "
                f"S {', '.join(b['static_vms']) or 'n/a'}, M {', '.join(b['managed_vms']) or 'n/a'}), so a slot "
                "effect does not cancel in R."
            )
    for run in keys:
        if runs[run]["host_min_available_mib_phase2"] is None:
            warnings.append(
                f"{labels[run]} has no host_available_mib reading in Phase 2, so the 256 MiB check could not be made "
                "for it."
            )
    if a["live_minutes"] is not None and b["live_minutes"] is not None and a["live_minutes"] != b["live_minutes"]:
        warnings.append(
            f"Phase 2 was {a['live_minutes']:g} minutes in {labels[first]} and {b['live_minutes']:g} in "
            f"{labels[second]}."
        )
    if a["own_rule"] != b["own_rule"]:
        warnings.append("The two runs were analysed with different verdict rule texts.")
    return warnings


def combine(run_c, run_d, run_c_path=None, run_d_path=None, rule="cd"):
    """Every number of the pre-registered combination. run_c and run_d are parsed results.json files.

    rule "cd" (the default) applies RULE to Runs C and D; rule "ef" applies RULE_EF, with
    run_c as Run E and run_d as Run F (see combine_ef).
    """
    if rule == "ef":
        return combine_ef(run_c, run_d, run_c_path, run_d_path)
    if rule != "cd":
        raise ValueError(f"unknown rule {rule!r}; use one of {', '.join(RULES)}")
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

    warnings = group_warnings(runs, RUNS, CD_LABELS)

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
        "rule_name": "cd",
        "work": {
            "note": "Not part of this rule's verdict. Counted by analyze_paired_run.py from the serial logs.",
            "ratios_managed_over_static": combined_work(runs, RUNS),
        },
    }


def combine_ef(run_e, run_f, run_e_path=None, run_f_path=None):
    """Every number of RULE_EF. run_e and run_f are parsed results.json files (--run-1 and --run-2)."""
    runs = {"E": run_facts(run_e, run_e_path), "F": run_facts(run_f, run_f_path)}
    labels = run_labels(runs, RUNS_EF)
    e, f = runs["E"], runs["F"]
    work = combined_work(runs, RUNS_EF)
    ratios = {
        "r_E": e["phase2_ratio"], "r_F": f["phase2_ratio"],
        "w_E": e["work_ratios"]["phase2"]["schedule_progress_s"],
        "w_F": f["work_ratios"]["phase2"]["schedule_progress_s"],
        "p_E": e["phase1_ratio"], "p_F": f["phase1_ratio"],
    }
    r_mem = combined_ratio(ratios["r_E"], ratios["r_F"])
    r_work = geometric_mean(ratios["w_E"], ratios["w_F"])
    placebo = combined_ratio(ratios["p_E"], ratios["p_F"])

    def kills(run, group):
        k = runs[run]["phase2_kills"][group]
        return k["oom_kills"], k["killed_steps"]

    verdict, reasons, validity = decide_verdict_ef(
        ratios,
        {run: kills(run, "static") for run in RUNS_EF},
        {run: kills(run, "managed") for run in RUNS_EF},
        {run: runs[run]["phase2_covered_minutes"] for run in RUNS_EF},
        {run: runs[run]["work"]["phase2"]["static"]["schedule_progress_s"] for run in RUNS_EF},
        {run: runs[run]["lowest_guest_available_mib_phase2_all_rows"]["managed"] for run in RUNS_EF},
        {run: runs[run]["host_min_available_mib_phase2"] for run in RUNS_EF},
        labels,
    )
    adjusted = None if r_mem is None or placebo is None else r_mem / placebo

    warnings = group_warnings(runs, RUNS_EF, labels)
    for run in RUNS_EF:
        if runs[run]["run_name"] is None:
            warnings.append(f"{labels[run]}'s results.json has no run_name, so it is labelled by its position.")

    alongside = {
        "note": "Reported alongside, not part of the verdict.",
        "placebo_adjusted_memory_ratio": adjusted,
        "placebo_adjusted_reduction": None if adjusted is None else 1 - adjusted,
        "steps_ratio": work["phase2"]["steps"],
        "memory_steps_ratio": work["phase2"]["memory_steps"],
        "mib_filled_ratio": work["phase2"]["mib_filled"],
        "stall_s_phase2": {
            run: {group: runs[run]["work"]["phase2"][group]["stall_s"] for group in ("static", "managed")}
            for run in RUNS_EF
        },
        "lowest_managed_available_mib_phase2": {
            run: runs[run]["lowest_guest_available_mib_phase2_all_rows"]["managed"] for run in RUNS_EF
        },
        "managed_balloon_mib_phase2": {run: runs[run]["managed_balloon_mib_phase2"] for run in RUNS_EF},
        "managed_reversals_phase2": {run: runs[run]["managed_reversals_phase2"] for run in RUNS_EF},
        "kills_phase2": {run: runs[run]["phase2_kills"] for run in RUNS_EF},
    }
    return {
        "verdict": {
            "verdict": verdict,
            "reasons": reasons,
            "valid": validity["valid"],
            "validity": validity,
            "R_mem": r_mem,
            "reduction": None if r_mem is None else 1 - r_mem,
            "R_work": r_work,
            "P": placebo,
            "rule": RULE_EF,
            "applied_order": list(APPLIED_ORDER_EF),
        },
        "rule_name": "ef",
        "labels": labels,
        "ratios": ratios,
        "alongside": alongside,
        "work": {
            "note": "Phase 2 schedule progress is R_work; the other work ratios are reported alongside.",
            "ratios_managed_over_static": work,
        },
        "runs": runs,
        "inputs": {"run_e": e["file"], "run_f": f["file"]},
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
    """summary.md as text. checks is independent-checks.json as a dict (see load_checks), or None.

    The checks are quoted only under --rule cd; --rule ef results go to render_summary_ef.
    """
    if results.get("rule_name") == "ef":
        return render_summary_ef(results)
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
    out += each_run_lines(runs, RUNS, CD_LABELS)
    out += balloon_lines(runs, RUNS, CD_LABELS)
    out += [
        "",
        "## Work done (not part of this rule's verdict)",
        "",
        "The rule above counts host memory and kills, not the work the guests got done. These numbers come from each "
        "run's results.json (groups.<S|M>.<phase>.work, counted by analyze_paired_run.py from the serial logs). "
        "Ratios are managed over static; Combined is sqrt(Run C x Run D), as R combines the memory ratios.",
        "",
    ]
    out += work_table(results, RUNS, CD_LABELS)
    out += ["", WORK_COMPUTED, "", "## Warnings", ""]
    out += warning_lines(results, RUNS, CD_LABELS)
    out += ["", "## How the numbers are computed", ""]
    out += COMPUTED_MEMORY
    out += [""]
    return "\n".join(out)


# The bullets under "How the numbers are computed" that both rules share.
COMPUTED_MEMORY = [
    "- r and p are groups.M.<phase>.rss.mean divided by groups.S.<phase>.rss.mean from each results.json: the "
    "mean over complete samples of the group's summed Firecracker RSS.",
    "- Kills are groups.<S or M>.phase2.oom_kills and killed_steps; Phase 2 coverage is "
    "phases.phase2.covered_minutes (how far after go-live the last complete sample came); the Linux VM check "
    "uses host.phase2.min_available_mib_all_rows.",
    "- Balloons held are groups.M.phase2.balloon_actual; reversals are summed over the managed VMs; the lowest "
    "guest MemAvailable is the smallest vms.<vm>.phase2.min_guest_available_mib in each group.",
]
WORK_COMPUTED = (
    "Work numbers are groups.<S or M>.<phase>.work from each results.json: steps finished (result=ok), memory steps "
    "and MiB filled, schedule progress (the planned end of the last step finished by the end of the phase minus that "
    "by its start, summed over the group) and stall time (gaps longer than 45 s between the guest's "
    "memoryos-meminfo lines, each counting gap - 10 s). A combined work ratio is the geometric mean of the two "
    "runs' managed/static ratios."
)


def each_run_lines(runs, keys, labels):
    """The "Each run" table and each run's own verdict reasons, one column per run in `keys`."""

    def both(get):
        return [get(runs[run]) for run in keys]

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

    moves = {run: runs[run]["managed_reversals_phase2"] for run in keys}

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
         *[f"{count(moves[run]['target_changes'])} / {count(moves[run]['target_reversals'])}" for run in keys]],
        ["Managed balloon actual reversals, Phase 2", *[count(moves[run]["actual_reversals"]) for run in keys]],
        ["Agent log reversals, Phase 2", *[count(moves[run]["agent_log_reversals"]) for run in keys]],
        ["Lowest guest MemAvailable, Phase 2, S", *both(lambda r: lowest(r, "static"))],
        ["Lowest guest MemAvailable, Phase 2, M", *both(lambda r: lowest(r, "managed"))],
        ["Kills, Phase 2, S", *both(lambda r: kills(r, "static"))],
        ["Kills, Phase 2, M", *both(lambda r: kills(r, "managed"))],
        ["Linux VM lowest host_available_mib, Phase 2 (MiB)", *both(lambda r: mib(r["host_min_available_mib_phase2"]))],
    ]
    out = table(["", *(labels[run] for run in keys)], rows)
    for run in keys:
        reasons = runs[run]["own_reasons"]
        out += ["", f"{labels[run]}'s own verdict reasons:", ""]
        out += [f"- {reason}" for reason in reasons] or ["- None recorded."]
    return out


def balloon_lines(runs, keys, labels):
    """The "Balloon moves per managed VM in Phase 2" section."""
    out = ["", "## Balloon moves per managed VM in Phase 2", ""]
    for run in keys:
        per_vm = runs[run]["managed_reversals_phase2_per_vm"]
        out += [f"{labels[run]}:", ""]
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
    ]
    return out


def warning_lines(results, keys, labels):
    """The combination's warnings, then each run's own analysis warnings."""
    runs = results["runs"]
    out = [f"- {w}" for w in results["warnings"]] or ["- None."]
    for run in keys:
        own = runs[run]["warnings"]
        out += ["", f"{labels[run]}'s own analysis warnings ({len(own)}):", ""]
        out += [f"- {w}" for w in own] or ["- None."]
    return out


def work_table(results, keys, labels):
    """The work table: each run's groups in Phase 2, their managed/static ratios, and the combined ratios."""
    runs, combined = results["runs"], results["work"]["ratios_managed_over_static"]

    def groups(key, fmt, phase="phase2"):
        return [
            f"{fmt(runs[run]['work'][phase]['static'][key])} / {fmt(runs[run]['work'][phase]['managed'][key])}"
            for run in keys
        ]

    def ratios(key, phase="phase2"):
        entry = combined[phase][key]
        return [*(four(entry[run]) for run in keys), four(entry["combined"])]

    rows = [
        ["Steps finished, Phase 2, S / M", *groups("steps", count), ""],
        ["Steps finished ratio, Phase 2", *ratios("steps")],
        ["Memory steps, Phase 2, S / M", *groups("memory_steps", count), ""],
        ["Memory steps ratio, Phase 2", *ratios("memory_steps")],
        ["MiB filled, Phase 2, S / M", *groups("mib_filled", mib), ""],
        ["MiB filled ratio, Phase 2", *ratios("mib_filled")],
        ["Schedule progress, Phase 2, S / M (s)", *groups("schedule_progress_s", mib), ""],
        ["Schedule progress ratio, Phase 2", *ratios("schedule_progress_s")],
        ["Schedule progress ratio, Phase 1 (both groups static)", *ratios("schedule_progress_s", "phase1")],
        ["Steps finished ratio, Phase 1 (both groups static)", *ratios("steps", "phase1")],
        ["Stall, Phase 2, S / M (s)", *groups("stall_s", mib), ""],
        ["Stalls, Phase 2, S / M", *groups("stalls", count), ""],
        ["Longest gap between meminfo lines, Phase 2, S / M (s)", *groups("longest_gap_s", mib), ""],
        ["Lowest MemAvailable in the serial logs, Phase 2, S / M (MiB)",
         *groups("lowest_meminfo_available_mib", mib), ""],
    ]
    return table(["Quantity", *(labels[run] for run in keys), "Combined"], rows)


def render_summary_ef(results):
    """summary.md for --rule ef."""
    v, ratios, runs, labels = results["verdict"], results["ratios"], results["runs"], results["labels"]
    validity, along = v["validity"], results["alongside"]
    e, f = labels["E"], labels["F"]
    out = [f"# {e} and {f} combined: crossover analysis (rule ef)", "", f"Verdict: **{v['verdict']}**", ""]
    out += [f"- {reason}" for reason in v["reasons"]]
    out += [
        "",
        "Memory: reduction in mean summed Firecracker RSS over Phase 2 (sample means) "
        f"{pct(v['reduction'])} (R_mem = sqrt(r_E x r_F) = {four(v['R_mem'])}, r_E = {four(ratios['r_E'])}, "
        f"r_F = {four(ratios['r_F'])}).",
        "",
        f"Work: R_work = sqrt(w_E x w_F) = {four(v['R_work'])} (w_E = {four(ratios['w_E'])}, "
        f"w_F = {four(ratios['w_F'])}), the managed groups' schedule progress over Phase 2 against the static groups'.",
        "",
        f"Placebo: P = sqrt(p_E x p_F) = {four(v['P'])} (p_E = {four(ratios['p_E'])}, p_F = {four(ratios['p_F'])}).",
        "",
        f"Validity: R_mem and R_work computable: {check_text(validity['ratios_computable'])}; "
        f"(a) static groups unbroken in Phase 2: {check_text(validity['a_static_groups_unbroken'])}; "
        f"(b) 0.90 <= P <= 1.10: {check_text(validity['b_placebo_within_band'])}; "
        f"(c) Phase 2 complete in both runs: {check_text(validity['c_phase2_complete'])}; "
        f"(d) both static groups made schedule progress in Phase 2: {check_text(validity['d_static_progress'])}.",
        "",
        f"E is {e} (`{text(runs['E']['file'])}`) and F is {f} (`{text(runs['F']['file'])}`).",
        "",
        "## The rule (fixed before Run E)",
        "",
        f"> {v['rule']}",
        "",
        "How it is applied, in order:",
        "",
    ]
    out += [f"{i}. {step}" for i, step in enumerate(v["applied_order"], start=1)]
    out += [
        "",
        f"Ratios are rounded to {DECIMALS} decimal places before they are compared. Kill counts, Phase 2 coverage, "
        "schedule progress, each managed guest's lowest guest_available_mib and the Linux VM's lowest "
        "host_available_mib are taken as each run's results.json stores them.",
        "",
        "## Ratios (managed over static)",
        "",
    ]
    out += table(
        ["Quantity", e, f, "Combined"],
        [
            ["Phase 2 memory ratio r (mean summed Firecracker RSS)", four(ratios["r_E"]), four(ratios["r_F"]),
             f"R_mem = {four(v['R_mem'])}"],
            ["Phase 2 reduction (1 - r)", pct(None if ratios["r_E"] is None else 1 - ratios["r_E"]),
             pct(None if ratios["r_F"] is None else 1 - ratios["r_F"]), pct(v["reduction"])],
            ["Phase 2 schedule progress ratio w", four(ratios["w_E"]), four(ratios["w_F"]),
             f"R_work = {four(v['R_work'])}"],
            ["Phase 1 memory ratio p (placebo)", four(ratios["p_E"]), four(ratios["p_F"]), f"P = {four(v['P'])}"],
        ],
    )

    def lowest(run):
        low = along["lowest_managed_available_mib_phase2"][run]
        return "n/a" if low["mib"] is None else f"{mib(low['mib'])} MiB ({low['vm']})"

    adjusted = along["placebo_adjusted_memory_ratio"]
    out += [
        "",
        "## Reported alongside, not part of the verdict",
        "",
    ]
    out += table(
        ["Quantity", e, f, "Combined"],
        [
            ["Placebo-adjusted memory ratio R_mem / P", "", "",
             "n/a" if adjusted is None else f"{four(adjusted)} (reduction {pct(along['placebo_adjusted_reduction'])})"],
            ["Lowest managed MemAvailable, Phase 2, every row", lowest("E"), lowest("F"), ""],
        ],
    )
    out += [
        "",
        "Work, from each run's results.json (counted by analyze_paired_run.py from the serial logs); Combined is "
        "sqrt(E x F), as for R_mem and R_work:",
        "",
    ]
    out += work_table(results, RUNS_EF, labels)
    out += ["", "Balloons held, reversals and kills for each run are in the next section.", "", "## Each run", ""]
    out += each_run_lines(runs, RUNS_EF, labels)
    out += balloon_lines(runs, RUNS_EF, labels)
    out += ["", "## Warnings", ""]
    out += warning_lines(results, RUNS_EF, labels)
    out += ["", "## How the numbers are computed", ""]
    out += COMPUTED_MEMORY
    out += [
        "- w is groups.M.phase2.work.schedule_progress_s divided by groups.S.phase2.work.schedule_progress_s from "
        "each results.json.",
        "- The lowest managed MemAvailable for the verdict is the smallest vms.<vm>.phase2."
        "min_guest_available_mib_all_rows over the managed VMs: the recorder's guest_available_mib over every row of "
        "Phase 2 (min_guest_available_mib, over complete samples, for a results.json written before that key "
        "existed). The serial logs' own MemAvailable is shown with the work numbers.",
        "- " + WORK_COMPUTED,
        "",
    ]
    return "\n".join(out)


def load_results(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path} does not hold analyze_paired_run.py's results.json")
    return data


def run(run_c_path, run_d_path, out_dir, rule="cd"):
    """Read both results.json files, combine them, and write results.json and summary.md. Returns the results.

    rule "cd" (the default) or "ef"; under "ef" the first file is Run E and the second Run F. Under "cd",
    summary.md quotes the independent checks' numbers under the verdict when out_dir already holds
    independent-checks.json; results.json never reads that file.
    """
    if rule not in RULES:
        raise ValueError(f"unknown rule {rule!r}; use one of {', '.join(RULES)}")
    results = combine(load_results(run_c_path), load_results(run_d_path), run_c_path, run_d_path, rule=rule)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(clean_for_json(results), indent=2, allow_nan=False) + "\n")
    (out / "summary.md").write_text(render_summary(results, load_checks(out) if rule == "cd" else None))
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pre-registered combination of two paired runs (the crossover).")
    parser.add_argument("--rule", choices=RULES, default="cd",
                        help="cd: the rule written before Run D (default); ef: the rule written before Run E, "
                             "with work as well as memory")
    parser.add_argument("--run-1", "--run-c", dest="run_1", required=True,
                        help="the first run's results.json from analyze_paired_run.py (Run C under --rule cd, "
                             "Run E under --rule ef)")
    parser.add_argument("--run-2", "--run-d", dest="run_2", required=True,
                        help="the second run's results.json, with the groups swapped (Run D under --rule cd, "
                             "Run F under --rule ef)")
    parser.add_argument("--out", required=True, help="folder for results.json and summary.md")
    parser.add_argument("--min-phase2-minutes", type=float, default=55.0,
                        help="validity (c) threshold in minutes (default 55, as written in both rules); a different "
                             "value is recorded as an amendment in results.json and summary.md")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    global MIN_PHASE2_MINUTES
    default_minutes = MIN_PHASE2_MINUTES
    if not args.min_phase2_minutes > 0:
        parser.error("--min-phase2-minutes must be above 0")
    MIN_PHASE2_MINUTES = args.min_phase2_minutes
    try:
        results = run(args.run_1, args.run_2, args.out, rule=args.rule)
    except (OSError, ValueError) as err:
        log.error("%s", err)
        return 1
    finally:
        MIN_PHASE2_MINUTES = default_minutes
    if args.min_phase2_minutes != default_minutes:
        note = (
            f"Amendment: validity (c) was applied with at least {args.min_phase2_minutes:g} minutes of Phase 2 "
            f"samples instead of {default_minutes:g}, as recorded in the protocol before the run went live."
        )
        out = Path(args.out)
        data = json.loads((out / "results.json").read_text())
        data["amendment"] = {"min_phase2_minutes": args.min_phase2_minutes, "note": note}
        (out / "results.json").write_text(json.dumps(data, indent=2, allow_nan=False) + "\n")
        summary = (out / "summary.md").read_text()
        (out / "summary.md").write_text(summary.rstrip("\n") + "\n\n## Amendment\n\n" + note + "\n")
    verdict = results["verdict"]
    print(f"verdict: {verdict['verdict']}")
    for reason in verdict["reasons"]:
        print(f"  {reason}")
    print(f"wrote {Path(args.out) / 'summary.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
