"""Turn the cgroup lab's raw measurements into a report.

Reads docs/validation/cgroup-lab/{summary.json, ticks.csv, operations.csv}
written by run_lab.py and writes README.md, results.json, and charts there.

It also replays the real working-set traces recorded under static allocation
through the forecaster and conformal calibration, open loop, to test whether
the risk budget holds on real programs the model never saw.

Usage: python validation/cgroup_lab/analyze.py
"""

import csv
import json
import math
import os
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

import django  # noqa: E402

django.setup()

import matplotlib  # noqa: E402

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

from engine.conformal import AdaptiveConformal  # noqa: E402
from engine.forecasting import HORIZON, RollingMaxForecaster  # noqa: E402
from engine.types import HISTORY_TICKS  # noqa: E402
from intelligence.forecasting_service import get_forecaster  # noqa: E402

OUT = ROOT / "docs" / "validation" / "cgroup-lab"
PRIMARY_OP = {
    "web": "request", "etl": "job", "model": "inference", "build": "compile",
    "sandbox": "tool_run", "parked": "heartbeat", "leaky": "request", "reader": "read",
}
SECONDARY_OPS = {"build": "link", "model": "model_load"}  # rare steps the primary op hides
LABELS = {"static": "Static allocation", "reactive_balloon": "Reactive balloon", "pressure_feedback": "Pressure feedback", "memoryos": "MemoryOS (2% risk)"}
COLORS = {"pressure_feedback": "#c026d3", "static": "#9aa3b2", "reactive_balloon": "#d97706", "memoryos": "#4f46e5", "free_page_reporting": "#0d9488"}
RISK_BUDGETS = (0.01, 0.02, 0.05, 0.10)


def load_csv(path):
    with open(path) as handle:
        return list(csv.DictReader(handle))


def wilson(misses, checks, z=1.96):
    """95% Wilson interval for a miss rate."""
    if checks == 0:
        return (0.0, 0.0)
    p = misses / checks
    denom = 1 + z * z / checks
    centre = (p + z * z / (2 * checks)) / denom
    half = z * math.sqrt(p * (1 - p) / checks + z * z / (4 * checks * checks)) / denom
    return (max(0.0, centre - half), min(1.0, centre + half))


def per_controller_ticks(ticks):
    """{controller: {workload: [rows ordered by tick]}}"""
    grouped = defaultdict(lambda: defaultdict(list))
    for row in ticks:
        grouped[row["controller"]][row["workload"]].append(row)
    for controller in grouped:
        for workload in grouped[controller]:
            grouped[controller][workload].sort(key=lambda r: int(r["tick"]))
    return grouped


def latency_table(ops):
    """Primary-operation latency per workload and controller."""
    samples = defaultdict(list)
    for row in ops:
        if row["op"] in (PRIMARY_OP.get(row["workload"]), SECONDARY_OPS.get(row["workload"])):
            samples[(row["workload"], row["op"], row["controller"])].append(float(row["ms"]))
    table = []
    pairs = list(PRIMARY_OP.items()) + list(SECONDARY_OPS.items())
    for workload, op in pairs:
        base = samples.get((workload, op, "static"), [])
        for controller in sorted({r["controller"] for r in ops}, key=lambda c: list(LABELS).index(c) if c in LABELS else 99):
            values = np.array(samples.get((workload, op, controller), []))
            if not len(values):
                continue
            row = {
                "workload": workload, "operation": op, "controller": controller, "count": int(len(values)),
                "p50_ms": float(np.percentile(values, 50)), "p95_ms": float(np.percentile(values, 95)),
                "p99_ms": float(np.percentile(values, 99)), "max_ms": float(values.max()),
            }
            if len(base):
                row["p95_vs_static"] = row["p95_ms"] / float(np.percentile(base, 95))
                row["p99_vs_static"] = row["p99_ms"] / float(np.percentile(base, 99))
                row["ops_vs_static"] = len(values) / len(base)
            table.append(row)
    return table


def free_page_reporting(static_rows, delay_ticks=3):
    """Counterfactual from the static run: free page reporting never limits the guest,
    so its latency equals static's; the host can reclaim only pages the guest freed
    (memory.current includes page cache), reported with a short delay."""
    reclaimed = []
    names = list(static_rows)
    length = min(len(static_rows[n]) for n in names)
    for t in range(length):
        total = 0.0
        for name in names:
            window = [float(static_rows[name][k]["current_mib"]) for k in range(max(0, t - delay_ticks + 1), t + 1)]
            allocated = float(static_rows[name][t]["allocated_mib"])
            total += max(0.0, allocated - 1.05 * max(window))
        reclaimed.append(total)
    return float(np.mean(reclaimed)) if reclaimed else 0.0


def replay_calibration(static_rows, forecaster):
    """Open-loop: the forecaster plus conformal calibration on real working-set traces."""
    names = list(static_rows)
    length = min(len(static_rows[n]) for n in names)
    traces = np.array([[float(static_rows[n][t]["estimate_mib"]) for n in names] for t in range(length)])
    allocated = np.array([float(static_rows[n][0]["allocated_mib"]) for n in names])
    models = {"trained model": forecaster, "rolling max": RollingMaxForecaster()} if forecaster else {"rolling max": RollingMaxForecaster()}
    results = []
    for model_name, model in models.items():
        for alpha in RISK_BUDGETS:
            for adaptive in (False, True):
                conformal = AdaptiveConformal(len(names), alpha, adaptive=adaptive)
                pending = []
                misses = checks = raw_misses = 0
                reserved = []
                for t in range(1, length - HORIZON):
                    history = traces[max(0, t - HISTORY_TICKS + 1) : t + 1]
                    point = np.asarray(model.predict_mib(history, allocated), dtype=float)
                    upper, _alpha_t = conformal.bound(point, allocated)
                    upper = np.clip(upper, 0, allocated)
                    realized = traces[t + 1 : t + 1 + HORIZON].max(axis=0)
                    pending.append((t + HORIZON, point, upper, realized))
                    while pending and pending[0][0] <= t:
                        _, p, u, r = pending.pop(0)
                        missed = conformal.update(p, u, r, allocated)
                        misses += int(np.sum(missed))
                        raw_misses += int(np.sum(r > p))
                        checks += len(names)
                    reserved.append(float(np.sum(upper) / np.sum(allocated)))
                low, high = wilson(misses, checks)
                results.append({
                    "model": model_name, "risk_budget": alpha, "adaptive": adaptive, "checks": checks,
                    "miss_rate": misses / checks if checks else None, "miss_rate_ci95": [low, high],
                    "raw_point_miss_rate": raw_misses / checks if checks else None,
                    "mean_reserved_share": float(np.mean(reserved)) if reserved else None,
                })
    return results


OBSERVED = {}  # controller -> observed seconds, filled in main() from the data


def observed_seconds(summary, ops):
    """How long the run actually lasted. Newer runs record it; for older runs, the last logged operation."""
    if summary.get("observed_seconds"):
        return float(summary["observed_seconds"])
    times = [float(r["t"]) for r in ops if r["controller"] == summary["controller"] and r.get("t")]
    return max(times) if times else float("nan")


def seconds_per_tick(summaries, controller):
    """Measured tick length from the observed run length."""
    for s in summaries["controllers"]:
        if s["controller"] == controller and s.get("ticks"):
            seconds = OBSERVED.get(controller)
            if seconds and math.isfinite(seconds):
                return seconds / s["ticks"]
    return float(summaries["meta"]["tick_seconds"])


def run_lengths(summaries):
    parts = []
    for s in summaries["controllers"]:
        seconds = OBSERVED.get(s["controller"], float("nan"))
        parts.append(f"{s['controller']} {seconds:.0f} s ({seconds_per_tick(summaries, s['controller']):.2f} s per tick)")
    return ", ".join(parts)


def charts(grouped, summaries):
    fig, axes = plt.subplots(2, 1, figsize=(9, 6.5), sharex=True)
    for controller, rows_by_workload in grouped.items():
        names = list(rows_by_workload)
        length = min(len(rows_by_workload[n]) for n in names)
        minutes = np.arange(length) * seconds_per_tick(summaries, controller) / 60
        reclaimed = [sum(float(rows_by_workload[n][t]["allocated_mib"]) - float(rows_by_workload[n][t]["limit_mib"]) for n in names) / 1024 for t in range(length)]
        stall = [sum(float(rows_by_workload[n][t]["stall_ms"]) for n in names) for t in range(length)]
        axes[0].plot(minutes, reclaimed, label=LABELS.get(controller, controller), color=COLORS.get(controller), linewidth=1.8)
        axes[1].plot(minutes, stall, label=LABELS.get(controller, controller), color=COLORS.get(controller), linewidth=1.2)
    axes[0].set_ylabel("Memory reclaimed (GiB)")
    axes[0].legend(frameon=False)
    axes[0].set_title("Real cgroup v2 lab: same workloads, three controllers")
    axes[1].set_ylabel("Kernel stall time per tick (ms)")
    axes[1].set_xlabel("Minutes")
    for ax in axes:
        ax.grid(alpha=0.25)
    fig.tight_layout()
    fig.savefig(OUT / "reclaim_and_stall.png", dpi=150)
    plt.close(fig)

    if "memoryos" in grouped:
        rows_by_workload = grouped["memoryos"]
        names = list(rows_by_workload)
        fig, axes = plt.subplots(2, 4, figsize=(13, 5.5), sharex=True)
        for ax, name in zip(axes.ravel(), names):
            rows = rows_by_workload[name]
            minutes = np.arange(len(rows)) * seconds_per_tick(summaries, "memoryos") / 60
            ax.plot(minutes, [float(r["estimate_mib"]) for r in rows], color="#0d9488", label="working set (real)")
            ax.plot(minutes, [float(r["limit_mib"]) for r in rows], color="#4f46e5", label="limit set by MemoryOS")
            ax.axhline(float(rows[0]["allocated_mib"]), color="#9aa3b2", linestyle="--", linewidth=1, label="allocation")
            squeezed = [(m, float(r["estimate_mib"])) for m, r in zip(minutes, rows) if r["squeezed"] == "True"]
            if squeezed:
                ax.scatter(*zip(*squeezed), color="#c0352b", s=12, zorder=3, label="stalled tick")
            ax.set_title(name, fontsize=10)
            ax.grid(alpha=0.25)
        axes[0][0].legend(fontsize=7, frameon=False)
        fig.supylabel("MiB")
        fig.supxlabel("Minutes")
        fig.tight_layout()
        fig.savefig(OUT / "memoryos_per_workload.png", dpi=150)
        plt.close(fig)


def fmt(value, digits=1, suffix=""):
    if value is None:
        return "n/a"
    return f"{value:,.{digits}f}{suffix}"


def write_readme(summaries, latency, fpr_reclaimed, calibration):
    meta = summaries["meta"]
    by = {s["controller"]: s for s in summaries["controllers"]}
    total_alloc = next(iter(by.values()))["total_allocated_mib"] / 1024
    old_format = not all("observed_seconds" in s for s in summaries["controllers"])
    lines = [
        "# Real-kernel validation: the cgroup lab",
        "",
        "Generated by `python validation/cgroup_lab/analyze.py` from measurements written by",
        "`python validation/cgroup_lab/run_lab.py`. Nothing in this file is simulated.",
        "",
    ]
    if old_format:
        lines += [
            "> **Corrections after independent review (see [verdict.md](verdict.md)).** This run was made with an earlier",
            "> version of the lab that had three bugs, fixed since: (1) every run stopped early, when the sandbox container was",
            "> OOM-killed at its own 1024 MiB `memory.max` by an oversized FFT in the workload (static included), so the runs",
            "> lasted the observed times below, not the planned 300 s; (2) the OOM counter could not see a container that had",
            "> exited, so its 0 was blind, not a measurement; (3) tick length was reported as planned time divided by ticks.",
            "> Repeat runs at two more seeds, a static-versus-static noise check, and the verdict on each claim are in",
            "> [repeats/README.md](repeats/README.md) and [verdict.md](verdict.md). Read the claims there, not here.",
            "",
        ]
    lines += [
        "## What was real and what was not",
        "",
        "| Real | Not real (yet) |",
        "|---|---|",
        "| A Linux 6.x kernel (Ubuntu 24.04 in the Docker VM), cgroup v2 memory accounting, page cache, reclaim, and pressure-stall (PSI) counters | Firecracker microVMs: the limit is a cgroup's `memory.high`, not a balloon |",
        "| Real programs: pandas ETL, numpy model serving, a request handler with a session cache, a build that compiles code, bursty sandbox tool runs (sorts, CSV parsing, FFTs), a leak, a file-cache reader | The programs' schedules come from seeded random generators so every controller faces the same sequence |",
        "| The MemoryOS engine and the trained forecaster, unchanged, deciding every tick from real counters | Ticks are 2 seconds instead of the product's 10, so dynamics are faster than the model was trained on |",
        "| Latency measured by the programs themselves, stall time measured by the kernel | One machine, one run per controller (no repetitions yet) |",
        "",
        f"Setup: {len(meta['workloads'])} containers, {fmt(total_alloc)} GiB allocated in total (each container's `memory.max` is its VM size), "
        f"planned {meta['duration_seconds']:.0f} seconds per controller with {meta['tick_seconds']:.0f}-second ticks; observed run lengths: "
        f"{run_lengths(summaries)}. Forecaster: {meta['forecaster']}. "
        "A tick with more than 2% of its time stalled on memory counts as squeezed; more than 30% lifts the limit at once (the deflate-on-OOM analogue).",
        "",
        "## Results",
        "",
        "\"Limits lowered by\" is how far the controller pulled `memory.high` below the allocation: memory the host could",
        "promise elsewhere. Containers, unlike VM guests, do not hold their whole allocation, so most of that was headroom the",
        "programs never used. \"Real memory in use\" is what the kernel says the containers actually held.",
        "",
        "| Controller | Limits lowered by | Real memory in use | Kernel stall time (all workloads) | Page cache refaulted | Squeezed ticks | Emergency lifts | OOM kills | Forecast miss rate |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for controller, s in by.items():
        lowered = s.get("limits_lowered_mib", s.get("mean_reclaimed_mib", 0.0)) / 1024
        ooms = f"{s['oom_kills']}" if "exits" in s else "not measured"
        refaults = f"{fmt(s['refault_mib_total'], 0)} MiB" if "refault_mib_total" in s else "not measured"
        lines.append(
            f"| {LABELS.get(controller.split('#')[0], controller)} | {fmt(lowered, 2)} GiB ({fmt(100 * lowered / total_alloc, 0)}%) | {fmt(s['mean_used_mib'] / 1024, 2)} GiB | "
            f"{fmt(s['stall_seconds_total'], 1)} s | {refaults} | {fmt(100 * s['squeezed_share'], 2)}% | {s['emergency_deflates']} | {ooms} | "
            f"{fmt(100 * s['forecast_miss_rate'], 2, '%') if s.get('forecast_miss_rate') is not None else 'n/a'} |"
        )
    exits = {c: s["exits"] for c, s in by.items() if s.get("exits")}
    if exits:
        lines += ["", "Containers that ended abnormally:", ""]
        for controller, records in exits.items():
            for name, record in records.items():
                ending = "OOM-killed" if record["oom_killed"] else f"exit code {record['exit_code']}"
                lines.append(f"* {controller}: `{name}` at {record['seconds']} s, {ending}")
    lines += [
        f"| Free page reporting (counterfactual from the static run) | {fmt(fpr_reclaimed / 1024, 2)} GiB ({fmt(100 * fpr_reclaimed / 1024 / total_alloc, 0)}%) | same as static | same as static | same as static | 0% | 0 | same as static | n/a |",
        "",
        "Free page reporting never limits a guest, so its latency is the static run's, and the host can only take back pages the",
        "guest freed. `memory.current` counts page cache as held, so cache is not reclaimable that way.",
        "",
        "![Reclaim and stall](reclaim_and_stall.png)",
        "",
        "![MemoryOS per workload](memoryos_per_workload.png)",
        "",
        "## Latency the programs measured",
        "",
        "Each workload's main operation. Ratios compare with the static run (1.00 means no change). Operations that happen",
        "rarely (ETL jobs, sandbox tool runs) have few samples, so their tail percentiles are noisy.",
        "",
        "| Workload | Operation | Controller | Count | p50 ms | p95 ms | p99 ms | p95 vs static | p99 vs static |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for row in latency:
        lines.append(
            f"| {row['workload']} | {row['operation']} | {LABELS.get(row['controller'], row['controller'])} | {row['count']} | {fmt(row['p50_ms'], 2)} | "
            f"{fmt(row['p95_ms'], 2)} | {fmt(row['p99_ms'], 2)} | {fmt(row.get('p95_vs_static'), 2)} | {fmt(row.get('p99_vs_static'), 2)} |"
        )
    lines += [
        "",
        "## Does the risk budget hold on real traces?",
        "",
        "The working set recorded under static allocation (anonymous memory plus active page cache, per container per tick) is",
        "replayed open loop: forecast the next two ticks, add the calibrated margin, and count how often reality exceeded the bound.",
        "The forecaster never saw these programs. \"Raw\" is the model's own 90th-percentile forecast before calibration.",
        "",
        "| Forecaster | Risk budget | Calibration | Checks | Realised miss rate (95% CI) | Raw forecast miss rate | Memory reserved (share of allocation) |",
        "|---|---|---|---|---|---|---|",
    ]
    for row in calibration:
        low, high = row["miss_rate_ci95"]
        lines.append(
            f"| {row['model']} | {fmt(100 * row['risk_budget'], 0)}% | {'adaptive (ACI)' if row['adaptive'] else 'fixed window'} | {row['checks']} | "
            f"{fmt(100 * row['miss_rate'], 2)}% ({fmt(100 * low, 1)} to {fmt(100 * high, 1)}) | {fmt(100 * row['raw_point_miss_rate'], 1)}% | {fmt(row['mean_reserved_share'], 3)} |"
        )
    lines += ["", "## Reading these results", "", "See the summary in `docs/validation/README.md`.", ""]
    (OUT / "README.md").write_text("\n".join(lines))


def main():
    summaries = json.loads((OUT / "summary.json").read_text())
    ticks = load_csv(OUT / "ticks.csv")
    ops = load_csv(OUT / "operations.csv")
    grouped = per_controller_ticks(ticks)
    for summary in summaries["controllers"]:
        OBSERVED[summary["controller"]] = observed_seconds(summary, ops)
    latency = latency_table(ops)
    fpr = free_page_reporting(grouped["static"])
    calibration = replay_calibration(grouped["static"], get_forecaster())
    charts(grouped, summaries)
    write_readme(summaries, latency, fpr, calibration)
    (OUT / "results.json").write_text(json.dumps(
        {"controllers": summaries["controllers"], "free_page_reporting_reclaimed_mib": fpr, "latency": latency, "calibration": calibration},
        indent=2, default=float) + "\n")
    print(f"wrote {OUT / 'README.md'}")


if __name__ == "__main__":
    main()
