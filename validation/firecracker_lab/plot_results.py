"""Chart the Firecracker lab's two recorded runs side by side.

Reads the CSVs written by `launch_microvms.sh watch` (copied out of the Linux VM
into docs/validation/firecracker/) and writes rss-over-time.png next to them.
It also prints the numbers the results page quotes, so they can be checked.

Usage: python validation/firecracker_lab/plot_results.py
"""

import csv
from collections import defaultdict
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent.parent
DATA = ROOT / "docs" / "validation" / "firecracker"
RUNS = (("static", "Static (balloons never move)"), ("memoryos", "MemoryOS (agent live)"))
# Same colours as the other lab charts: static is the grey baseline.
COLORS = {"static": "#9aa3b2", "memoryos": "#4f46e5"}
BALLOON_COLOR = "#0d9488"
INK, MUTED, GRID = "#1f2328", "#59636e", "#e6e8eb"


def number(text):
    return int(text) if text not in ("", None) else None


def load(name):
    """One entry per sample time where all microVMs reported: summed values."""
    by_time = defaultdict(list)
    with open(DATA / f"{name}.csv") as handle:
        for row in csv.DictReader(handle):
            by_time[int(row["epoch_s"])].append(row)
    start = min(by_time)
    vm_count = max(len(rows) for rows in by_time.values())
    series = []
    for epoch in sorted(by_time):
        rows = by_time[epoch]
        if len(rows) != vm_count:
            continue
        balloon = sum(number(r["balloon_actual_mib"]) or 0 for r in rows)
        sample = {
            "seconds": epoch - start,
            "rss": sum(number(r["fc_rss_mib"]) or 0 for r in rows),
            "balloon": balloon,
            "allocated": sum(number(r["allocated_mib"]) or 0 for r in rows),
            "in_use": None,
        }
        if all(number(r["guest_available_mib"]) is not None for r in rows):
            # Guest memory in use: not the balloon's pages, not reclaimable cache.
            sample["in_use"] = (
                sum(number(r["guest_total_mib"]) - number(r["guest_available_mib"]) for r in rows) - balloon
            )
        series.append(sample)
    return series


def mean(values):
    values = [v for v in values if v is not None]
    return sum(values) / len(values) if values else 0.0


def style(ax, title):
    ax.set_title(title, loc="left", fontsize=10.5, color=INK, pad=6)
    ax.grid(axis="y", color=GRID, linewidth=0.8)
    ax.set_axisbelow(True)
    for side in ("top", "right"):
        ax.spines[side].set_visible(False)
    for side in ("left", "bottom"):
        ax.spines[side].set_color(GRID)
    ax.tick_params(colors=MUTED, labelsize=8.5, length=0)
    ax.set_ylabel("MiB", color=MUTED, fontsize=8.5)


def end_label(ax, series, key, text, color):
    last = [s for s in series if s[key] is not None][-1]
    ax.annotate(
        text, (last["seconds"] / 60, last[key]), xytext=(6, 0), textcoords="offset points",
        va="center", fontsize=8.5, color=INK,
    )
    ax.plot([last["seconds"] / 60], [last[key]], marker="o", markersize=4, color=color)


def main():
    data = {name: load(name) for name, _ in RUNS}
    for name, label in RUNS:
        series = data[name]
        print(
            f"{label}: {len(series)} samples, mean RSS {mean(s['rss'] for s in series):.0f} MiB, "
            f"peak {max(s['rss'] for s in series)}, final {series[-1]['rss']}, "
            f"mean balloon {mean(s['balloon'] for s in series):.0f}, "
            f"mean guest in use {mean(s['in_use'] for s in series):.0f}, "
            f"mean RSS above guest in use "
            f"{mean(s['rss'] - s['in_use'] for s in series if s['in_use'] is not None):.0f}"
        )

    fig, axes = plt.subplots(3, 1, figsize=(9, 9.2), sharex=True, gridspec_kw={"height_ratios": [1.3, 1, 0.8]})
    fig.patch.set_facecolor("white")

    ax = axes[0]
    style(ax, "Host memory backing the 4 microVMs (summed Firecracker RSS)")
    allocated = data["static"][0]["allocated"]
    ax.axhline(allocated, color=MUTED, linestyle="--", linewidth=1)
    ax.annotate(f"allocated: {allocated:,} MiB", (0.2, allocated), xytext=(0, 4), textcoords="offset points",
                fontsize=8.5, color=MUTED)
    for name, label in RUNS:
        series = data[name]
        ax.plot([s["seconds"] / 60 for s in series], [s["rss"] for s in series], color=COLORS[name],
                linewidth=1.8, label=label)
        end_label(ax, series, "rss", f"{series[-1]['rss']:,}", COLORS[name])
    ax.set_ylim(0, allocated * 1.08)
    ax.legend(loc="lower right", frameon=False, fontsize=8.5)

    ax = axes[1]
    style(ax, "Memory the guests were using (excluding balloon pages and reclaimable cache)")
    for name, label in RUNS:
        series = [s for s in data[name] if s["in_use"] is not None]
        ax.plot([s["seconds"] / 60 for s in series], [s["in_use"] for s in series], color=COLORS[name],
                linewidth=1.8, label=label)
    ax.set_ylim(bottom=0)
    ax.legend(loc="lower right", frameon=False, fontsize=8.5)

    ax = axes[2]
    style(ax, "Memory held by the balloons (MemoryOS run; the static run held none)")
    series = data["memoryos"]
    ax.plot([s["seconds"] / 60 for s in series], [s["balloon"] for s in series], color=BALLOON_COLOR, linewidth=1.8)
    ax.set_ylim(bottom=0)
    ax.set_xlabel("minutes since the microVMs booted", color=MUTED, fontsize=8.5)

    fig.tight_layout()
    out = DATA / "rss-over-time.png"
    fig.savefig(out, dpi=150)
    print(f"wrote {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
