"""PNG charts for the evaluation README (matplotlib, Agg backend, no display needed).

Colors follow the app's fixed strategy palette (static/css/app.css), with a
darker neutral for static so it stays readable on white. Every chart has a
legend and the same numbers are in the CSV files next to it.
"""

from pathlib import Path

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt  # noqa: E402
import numpy as np  # noqa: E402

STRATEGY_COLORS = {
    "static": "#6b7280",
    "reactive_balloon": "#d97706",
    "free_page_reporting": "#0d9488",
    "pressure_feedback": "#c026d3",
    "memoryos": "#4f46e5",
}
STRATEGY_LABELS = {
    "static": "Static",
    "reactive_balloon": "Reactive balloon",
    "free_page_reporting": "Free page reporting",
    "pressure_feedback": "Pressure feedback",
    "memoryos": "MemoryOS",
}
FORECASTER_COLORS = {
    "quantile_model": "#4f46e5",
    "last_value": "#d97706",
    "rolling_max": "#0d9488",
    "ewma": "#c026d3",
}
TEXT = "#1f2937"
MUTED = "#6b7280"
GRID = "#e5e7eb"


def _style(ax):
    ax.spines["top"].set_visible(False)
    ax.spines["right"].set_visible(False)
    ax.spines["left"].set_color("#9ca3af")
    ax.spines["bottom"].set_color("#9ca3af")
    ax.tick_params(colors=MUTED, labelsize=8)
    ax.yaxis.grid(True, color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    ax.xaxis.label.set_color(MUTED)
    ax.yaxis.label.set_color(MUTED)
    ax.title.set_color(TEXT)


def _save(fig, out_dir, name):
    path = Path(out_dir) / name
    fig.savefig(path, dpi=140, bbox_inches="tight", facecolor="white")
    plt.close(fig)
    return name


def _grouped_bars(ax, groups, series, values, errors, colors, labels):
    """values[s][g] heights; errors[s][g] or None."""
    width = 0.8 / max(1, len(series))
    x = np.arange(len(groups))
    for i, s in enumerate(series):
        heights = [values[s].get(g) or 0.0 for g in groups]
        err = None
        if errors is not None:
            err = [errors[s].get(g) or 0.0 for g in groups]
        ax.bar(
            x - 0.4 + width * (i + 0.5),
            heights,
            width * 0.9,
            yerr=err,
            color=colors[s],
            label=labels[s],
            error_kw={"elinewidth": 0.8, "ecolor": "#374151", "capsize": 2},
        )
    ax.set_xticks(x)
    ax.set_xticklabels([g.replace("_", " ") for g in groups], fontsize=8)


def forecasting_chart(out_dir, forecasting):
    rows = forecasting["rows"]
    groups = list(dict.fromkeys(r["scenario"] for r in rows))
    series = list(dict.fromkeys(r["forecaster"] for r in rows))
    values = {s: {} for s in series}
    for r in rows:
        values[r["forecaster"]][r["scenario"]] = (r["calibrated_mean_bound_frac"] or 0.0) * 100.0
    labels = {r["forecaster"]: r["label"] for r in rows}
    fig, ax = plt.subplots(figsize=(8.5, 3.6))
    _grouped_bars(ax, groups, series, values, None, FORECASTER_COLORS, labels)
    realised = {r["scenario"]: (r["mean_realised_peak_frac"] or 0.0) * 100.0 for r in rows}
    for i, g in enumerate(groups):
        ax.hlines(realised[g], i - 0.42, i + 0.42, colors=TEXT, linestyles="dotted", linewidth=1.2,
                  label="Mean realised peak" if i == 0 else None)
    ax.set_ylabel("% of allocation")
    ax.set_title(
        f"Memory reserved to hold a {forecasting['settings']['risk_budget'] * 100:g}% risk budget "
        "(mean calibrated bound; lower is better)",
        fontsize=10, loc="left",
    )
    _style(ax)
    ax.legend(fontsize=8, frameon=False, ncol=5, loc="upper center", bbox_to_anchor=(0.5, -0.12))
    return _save(fig, out_dir, "forecasting_bound.png")


def calibration_chart(out_dir, calibration):
    """Top row: realised vs target miss rate. Bottom row: realised / target, so small gaps are visible."""
    scenarios = calibration["settings"]["scenarios"]
    budgets = calibration["settings"]["risk_budgets"]
    fig, axes = plt.subplots(2, len(scenarios), figsize=(4.4 * len(scenarios), 6.4), squeeze=False,
                             gridspec_kw={"height_ratios": [3, 2]})
    modes = (("split", "Before: split conformal", "#d97706", "s", "--"), ("aci", "After: ACI", "#4f46e5", "o", "-"))
    for col, scenario in enumerate(scenarios):
        ax, ax_ratio = axes[0][col], axes[1][col]
        top = max(budgets) * 100 * 1.25
        ax.plot([0, top], [0, top], color="#9ca3af", linestyle=":", linewidth=1, label="Target")
        ax_ratio.axhline(1.0, color="#9ca3af", linestyle=":", linewidth=1)
        for mode, label, color, marker, line in modes:
            rows = sorted(
                (r for r in calibration["rows"] if r["scenario"] == scenario and r["mode"] == mode),
                key=lambda r: r["risk_budget"],
            )
            xs = [r["risk_budget"] * 100 for r in rows]
            ys = [(r["miss_rate"] or 0.0) * 100 for r in rows]
            sd = [(r["miss_rate_sd"] or 0.0) * 100 for r in rows]
            ax.errorbar(xs, ys, yerr=sd, color=color, marker=marker, markersize=6, linestyle=line, linewidth=1.6,
                        capsize=2, label=label)
            ax_ratio.plot(xs, [r["miss_rate_over_target"] or 0.0 for r in rows], color=color, marker=marker,
                          markersize=6, linestyle=line, linewidth=1.6)
            top = max(top, max(ys) * 1.15 if ys else top)
        for a in (ax, ax_ratio):
            a.set_xlim(0, max(budgets) * 100 * 1.15)
            _style(a)
            a.xaxis.grid(True, color=GRID, linewidth=0.8)
        ax.set_ylim(0, top)
        ax.set_ylabel("Realised miss rate (%)")
        ax.set_title(scenario.replace("_", " "), fontsize=10, loc="left")
        ratios = [r["miss_rate_over_target"] or 1.0 for r in calibration["rows"]]
        spread = max(0.2, max(abs(x - 1.0) for x in ratios) * 1.3)
        ax_ratio.set_ylim(1.0 - spread, 1.0 + spread)
        ax_ratio.set_ylabel("Realised / target")
        ax_ratio.set_xlabel("Risk budget (target miss rate, %)")
    axes[0][0].legend(fontsize=8, frameon=False, loc="upper left")
    fig.tight_layout()
    return _save(fig, out_dir, "calibration_target_vs_realised.png")


def _benchmark_chart(out_dir, benchmark, metric, ylabel, title, name, budget_line=None):
    rows = [r for r in benchmark["rows"] if r["scenario"] != "all scenarios"]
    groups = list(dict.fromkeys(r["scenario"] for r in rows))
    # Static is the zero reference for both measures, so it gets no bar.
    series = [s for s in STRATEGY_COLORS if s != "static" and any(r["strategy"] == s for r in rows)]
    values = {s: {} for s in series}
    errors = {s: {} for s in series}
    for r in rows:
        if r["strategy"] in values:
            values[r["strategy"]][r["scenario"]] = r[metric]
            errors[r["strategy"]][r["scenario"]] = r[metric + "_sd"]
    fig, ax = plt.subplots(figsize=(8.5, 3.6))
    _grouped_bars(ax, groups, series, values, errors, STRATEGY_COLORS, STRATEGY_LABELS)
    if budget_line is not None:
        ax.axhline(budget_line, color=TEXT, linestyle="--", linewidth=1, label=f"{budget_line:g}% latency budget")
    ax.set_ylabel(ylabel)
    ax.set_title(title, fontsize=10, loc="left")
    _style(ax)
    ax.legend(fontsize=8, frameon=False, ncol=6, loc="upper center", bbox_to_anchor=(0.5, -0.12))
    return _save(fig, out_dir, name)


def benchmark_charts(out_dir, benchmark):
    n = len(benchmark["settings"]["seeds"])
    seeds = f"{n} seed" + ("" if n == 1 else "s")
    return [
        _benchmark_chart(
            out_dir, benchmark, "mean_reclaimed_gib", "GiB",
            f"Mean reclaimed memory per scenario (mean and sd over {seeds}; static reclaims 0)", "benchmark_reclaim.png",
        ),
        _benchmark_chart(
            out_dir, benchmark, "p99_inflation_pct", "% vs static",
            f"p99 latency inflation vs static per scenario (mean and sd over {seeds})", "benchmark_p99.png",
            budget_line=benchmark["settings"]["latency_budget_pct"],
        ),
    ]


def frontier_chart(out_dir, frontier):
    scenarios = frontier["settings"]["scenarios"]
    budget = frontier["settings"]["latency_budget_pct"]
    fig, axes = plt.subplots(1, len(scenarios), figsize=(5.6 * len(scenarios), 4.2), squeeze=False)
    for ax, scenario in zip(axes[0], scenarios):
        pts = [p for p in frontier["points"] if p["scenario"] == scenario]
        ymax = max([p["p99_inflation_pct"] for p in pts] + [budget * 2])
        for family in ("reactive_balloon", "pressure_feedback", "free_page_reporting"):
            fam = sorted((p for p in pts if p["family"] == family), key=lambda p: p["mean_reclaimed_gib"])
            if fam:
                ax.plot([p["mean_reclaimed_gib"] for p in fam], [p["p99_inflation_pct"] for p in fam],
                        color=STRATEGY_COLORS[family], marker="o", markersize=5, linewidth=1.4,
                        label=STRATEGY_LABELS[family])
        headrooms = sorted({p["params"]["headroom_pct"] for p in pts if p["family"] == "memoryos"})
        markers = ["o", "s", "^", "D"]
        styles = ["-", "--", ":", "-."]
        for i, h in enumerate(headrooms):
            fam = sorted(
                (p for p in pts if p["family"] == "memoryos" and p["params"]["headroom_pct"] == h),
                key=lambda p: p["params"]["risk_budget"],
            )
            ax.plot([p["mean_reclaimed_gib"] for p in fam], [p["p99_inflation_pct"] for p in fam],
                    color=STRATEGY_COLORS["memoryos"], marker=markers[i % 4], markersize=5,
                    linestyle=styles[i % 4], linewidth=1.4, label=f"MemoryOS, headroom {h:g}%")
        ax.axhline(budget, color=TEXT, linestyle="--", linewidth=1, label=f"{budget:g}% latency budget")
        if ymax > 60:
            ax.set_yscale("symlog", linthresh=10)
        ax.set_xlabel("Mean reclaimed memory (GiB)")
        ax.set_ylabel("p99 latency inflation vs static (%)")
        ax.set_title(f"{scenario.replace('_', ' ')}: reclaim vs tail latency (seeds averaged)", fontsize=10, loc="left")
        _style(ax)
        ax.xaxis.grid(True, color=GRID, linewidth=0.8)
    handles, labels = axes[0][0].get_legend_handles_labels()
    fig.legend(handles, labels, fontsize=8, frameon=False, loc="lower center", ncol=4, bbox_to_anchor=(0.5, 0.0))
    fig.tight_layout(rect=(0, 0.1, 1, 1))
    return _save(fig, out_dir, "frontier.png")


def density_chart(out_dir, density):
    rows = density["rows"]
    groups = list(dict.fromkeys(r["scenario"] for r in rows))
    series = [s for s in STRATEGY_COLORS if any(r["strategy"] == s for r in rows)]
    values = {s: {} for s in series}
    for r in rows:
        values[r["strategy"]][r["scenario"]] = r["max_vms"]
    fig, ax = plt.subplots(figsize=(7.0, 3.4))
    _grouped_bars(ax, groups, series, values, None, STRATEGY_COLORS, STRATEGY_LABELS)
    for container in ax.containers:
        ax.bar_label(container, fontsize=7, color=TEXT, padding=2)
    ax.set_ylabel("VMs that meet the SLO")
    ax.set_title(
        f"Maximum density on a {density['settings']['host_gib']} GiB host (seed {density['settings']['seed']})",
        fontsize=10, loc="left",
    )
    _style(ax)
    ax.legend(fontsize=8, frameon=False, ncol=5, loc="upper center", bbox_to_anchor=(0.5, -0.12))
    return _save(fig, out_dir, "density.png")


def make_all(out_dir, results):
    files = [
        forecasting_chart(out_dir, results["forecasting"]),
        calibration_chart(out_dir, results["calibration"]),
        *benchmark_charts(out_dir, results["benchmark"]),
        frontier_chart(out_dir, results["frontier"]),
        density_chart(out_dir, results["density"]),
    ]
    return files
