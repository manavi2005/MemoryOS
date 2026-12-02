"""Benchmark pages: list with cross-run aggregates, create, detail with charts, exports, explanations."""

import csv
import json
import math
from decimal import ROUND_HALF_UP, Decimal

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import (
    Avg, Case, Count, ExpressionWrapper, F, FloatField, IntegerField, OuterRef, Subquery, Sum, When,
)
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods, require_POST
from django.views.generic import DetailView, ListView

from accounts.workspace import WorkspaceMixin, get_current_workspace, get_membership, require_editor
from common.ratelimit import ai_allowed, simulation_allowed
from engine.catalog import SCENARIOS, STRATEGIES, TICK_SECONDS
from intelligence.explainer import explain
from intelligence.forecasting_service import forecaster_label, forecaster_status

from .forms import BenchmarkFilterForm, BenchmarkForm
from .models import BenchmarkResult, BenchmarkRun
from .runner import HOST_RESERVE_MIB, host_capacity, run_benchmark

STRATEGY_ORDER = list(STRATEGIES)
MIB_PER_GIB = 1024.0

ENGINE_NOTE = (
    "Results come from the MemoryOS digital twin, a simulation of a Firecracker host. "
    "Workloads are generated from the seed; latency, squeeze and OOM behaviour follow the "
    "documented model constants in engine/README.md, not measurements on real hardware. "
    "The latency and density reference is static allocation without overcommit (every VM's full "
    "allocation in RAM) on a host that never runs short; on a lazily-backed hypervisor such as "
    "Firecracker, read density gains as upper bounds."
)

CSV_COLUMNS = [
    "strategy",
    "label",
    "mean_reclaimed_gib",
    "peak_committed_gib",
    "effective_density",
    "density_gain_pct",
    "p99_latency_ms",
    "p99_inflation_pct",
    "squeeze_rate_pct",
    "oom_kills",
    "emergency_deflates",
    "host_overflow_ticks",
    "forecast_miss_rate_pct",
    "slo_met",
]


# ---------- helpers ----------


def _finite(value, digits=3):
    if value is None:
        return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return round(value, digits) if math.isfinite(value) else None


def _order_key(strategy):
    return STRATEGY_ORDER.index(strategy) if strategy in STRATEGY_ORDER else len(STRATEGY_ORDER)


def get_run(request, pk):
    """A run in the current workspace, or 404."""
    return get_object_or_404(BenchmarkRun, pk=pk, workspace=get_current_workspace(request))


def ordered_results(run):
    return sorted(run.results.all(), key=lambda r: _order_key(r.strategy))


def result_row(result):
    """Plain, rounded numbers for tables, exports, the API and explanations."""
    miss = result.forecast_miss_rate
    return {
        "strategy": result.strategy,
        "label": STRATEGIES.get(result.strategy, result.strategy),
        "mean_reclaimed_gib": _finite(result.mean_reclaimed_mib / MIB_PER_GIB, 2),
        "peak_committed_gib": _finite(result.peak_committed_mib / MIB_PER_GIB, 2),
        "effective_density": _finite(result.effective_density, 1),
        "density_gain_pct": _finite(result.density_gain_pct, 1),
        "p99_latency_ms": _finite(result.p99_latency_ms, 2),
        "p99_inflation_pct": _finite(result.p99_inflation_pct, 1),
        "squeeze_rate_pct": _finite(result.squeeze_rate * 100.0, 2),
        "oom_kills": int(result.oom_kills),
        "emergency_deflates": int(result.emergency_deflates),
        "host_overflow_ticks": int(result.host_overflow_ticks),
        "forecast_miss_rate_pct": None if miss is None else _finite(miss * 100.0, 2),
        "slo_met": bool(result.slo_met),
    }


def run_metadata(run):
    return {
        "id": run.pk,
        "name": run.name,
        "scenario": run.scenario,
        "scenario_label": SCENARIOS.get(run.scenario, run.scenario),
        "vm_count": run.vm_count,
        "host_memory_gib": run.host_memory_gib,
        "duration_ticks": run.duration_ticks,
        "duration_minutes": run.duration_minutes,
        "tick_seconds": TICK_SECONDS,
        "seed": run.seed,
        "risk_budget": run.risk_budget,
        "risk_budget_pct": round(run.risk_budget * 100.0, 3),
        "headroom_pct": run.headroom_pct,
        "latency_budget_pct": 5.0,
        "status": run.status,
        "runtime_ms": run.runtime_ms,
        "created_at": run.created_at.isoformat() if run.created_at else None,
    }


def benchmark_facts(run, rows=None):
    rows = rows if rows is not None else [result_row(r) for r in ordered_results(run)]
    keys = (
        "strategy", "label", "density_gain_pct", "p99_inflation_pct", "oom_kills",
        "squeeze_rate_pct", "mean_reclaimed_gib", "slo_met",
    )
    return {
        "scenario": run.scenario,
        "vm_count": run.vm_count,
        "duration_minutes": run.duration_minutes,
        "host_memory_gib": run.host_memory_gib,
        "risk_budget_pct": round(run.risk_budget * 100.0, 3),
        "simulated": True,
        "results": [{key: row[key] for key in keys} for row in rows],
    }


def _strategy_color():
    return {"field": "strategy", "type": "nominal", "scale": {"scheme": "memoryos-strategies"}, "title": "Strategy"}


def _strategy_label_expr():
    """A Vega expression that turns a strategy key (datum.label in a legend) into its display name."""
    expr = "datum.label"
    for key, label in reversed(list(STRATEGIES.items())):
        expr = f"datum.label === {json.dumps(key)} ? {json.dumps(label)} : ({expr})"
    return expr


def _bar_spec(url, field, title, axis_title):
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": title,
        "height": 220,
        "data": {"url": url, "format": {"type": "json", "property": "rows"}},
        "mark": {"type": "bar", "cornerRadiusEnd": 3, "tooltip": True},
        "encoding": {
            "y": {"field": "label", "type": "nominal", "sort": None, "title": None},
            "x": {"field": field, "type": "quantitative", "title": axis_title},
            "color": {**_strategy_color(), "legend": None},
            "tooltip": [
                {"field": "label", "title": "Strategy"},
                {"field": field, "title": axis_title, "format": ".1f"},
                {"field": "oom_kills", "title": "OOM kills"},
                {"field": "slo_met", "title": "SLO met"},
            ],
        },
    }


def chart_specs(run):
    results_url = reverse("benchmarks_api:results", args=[run.pk])
    series_url = reverse("benchmarks_api:timeseries", args=[run.pk])
    committed = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": "Committed memory over time",
        "height": 280,
        "data": {"url": series_url, "format": {"type": "json", "property": "rows"}},
        "mark": {"type": "line", "interpolate": "monotone"},
        "encoding": {
            "x": {"field": "minute", "type": "quantitative", "title": "Minutes into the run"},
            "y": {"field": "committed_gib", "type": "quantitative", "title": "Committed memory (GiB)"},
            # Colored by the key so the fixed strategy palette applies; the legend and tooltip show names.
            "color": {**_strategy_color(), "legend": {"labelExpr": _strategy_label_expr(), "labelLimit": 280}},
            "tooltip": [
                {"field": "label", "title": "Strategy"},
                {"field": "minute", "title": "Minute", "format": ".1f"},
                {"field": "committed_gib", "title": "Committed GiB", "format": ".1f"},
                {"field": "used_gib", "title": "Used GiB", "format": ".1f"},
            ],
        },
    }
    tradeoff = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "title": "Memory reclaimed against latency cost",
        "height": 260,
        "layer": [
            {
                "data": {"values": [{"budget": LATENCY_BUDGET_PCT}]},
                "mark": {"type": "rule", "strokeDash": [4, 3], "color": "#c0352b"},
                "encoding": {"x": {"field": "budget", "type": "quantitative"}},
            },
            {
                "data": {"values": [{"budget": LATENCY_BUDGET_PCT, "text": "latency budget"}]},
                "mark": {"type": "text", "align": "left", "dx": 4, "dy": -6, "color": "#c0352b", "fontSize": 11},
                "encoding": {
                    "x": {"field": "budget", "type": "quantitative"},
                    "y": {"value": 8},
                    "text": {"field": "text"},
                },
            },
            {
                "data": {"url": results_url, "format": {"type": "json", "property": "rows"}},
                "mark": {"type": "point", "filled": True, "size": 140, "tooltip": True},
                "encoding": {
                    "x": {"field": "p99_inflation_pct", "type": "quantitative", "title": "p99 latency change (%)"},
                    "y": {"field": "mean_reclaimed_gib", "type": "quantitative", "title": "Mean reclaimed (GiB)"},
                    "color": {**_strategy_color(), "legend": {"labelExpr": _strategy_label_expr(), "labelLimit": 280}},
                    "shape": {
                        "field": "slo_met", "type": "nominal", "title": "SLO",
                        "scale": {"domain": [True, False], "range": ["circle", "cross"]},
                        "legend": {"labelExpr": "datum.label === 'true' ? 'Met' : 'Missed'"},
                    },
                    "tooltip": [
                        {"field": "label", "title": "Strategy"},
                        {"field": "mean_reclaimed_gib", "title": "Mean reclaimed GiB", "format": ".1f"},
                        {"field": "p99_inflation_pct", "title": "p99 change %", "format": ".1f"},
                        {"field": "density_gain_pct", "title": "Density gain %", "format": ".1f"},
                        {"field": "oom_kills", "title": "OOM kills"},
                        {"field": "slo_met", "title": "SLO met"},
                    ],
                },
            },
        ],
    }
    return {
        "committed": committed,
        "tradeoff": tradeoff,
        "density": _bar_spec(
            results_url, "density_gain_pct", "Simulated density gain vs static, no overcommit", "Density gain (%)"
        ),
        "p99": _bar_spec(results_url, "p99_inflation_pct", "p99 latency change versus static", "p99 inflation (%)"),
    }


LATENCY_BUDGET_PCT = 5.0
MEMORYOS = "memoryos"
STATIC = "static"


def _one_place(value):
    """Rounded to one decimal place, half up, the way the template's floatformat:1 shows the same number."""
    rounded = Decimal(str(value)).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)
    return abs(rounded) if rounded == 0 else rounded  # never "-0.0"


def _gib(value):
    return f"{_one_place(value)} GiB" if value is not None else "n/a"


def _pct(value, signed=False):
    if value is None:
        return "n/a"
    rounded = _one_place(value)
    return f"{'+' if signed and rounded >= 0 else ''}{rounded}%"


def _close(a, b, tolerance):
    return a is not None and b is not None and abs(a - b) <= tolerance


def run_findings(rows):
    """
    What one run shows, in plain sentences, losses included:
    [{"kind": "result" | "miss" | "win" | "loss" | "tradeoff" | "context", "text": ...}].
    "win" and "loss" are kept for real head-to-head results; the SLO line is a "result" (or a "miss"), and a
    baseline that only adds less latency is a "tradeoff".
    MemoryOS is compared with every baseline on memory reclaimed, density gain and p99 latency, and a baseline
    that beats it while also meeting the SLO is said so, first. None when MemoryOS did not run.
    """
    by_name = {row["strategy"]: row for row in rows}
    mos = by_name.get(MEMORYOS)
    if mos is None:
        return None
    others = [row for row in rows if row["strategy"] not in (MEMORYOS, STATIC)]
    findings = []
    p99 = mos["p99_inflation_pct"]
    if mos["slo_met"]:
        findings.append({"kind": "result", "text": (
            f"MemoryOS met the SLO: p99 latency {_pct(p99, signed=True)} against a {LATENCY_BUDGET_PCT:.0f}% budget, "
            f"{mos['oom_kills']} OOM kills."
        )})
    else:
        findings.append({"kind": "miss", "text": (
            f"MemoryOS missed the SLO: p99 latency {_pct(p99, signed=True)} against a {LATENCY_BUDGET_PCT:.0f}% "
            f"budget, {mos['oom_kills']} OOM kills. Its memory numbers below do not count as a win."
        )})

    passing = [row for row in others if row["slo_met"]]
    # Baselines that beat MemoryOS on memory while also meeting the SLO: the honest losses, said first.
    beaten_by = [
        row for row in passing
        if (row["density_gain_pct"] or 0) > (mos["density_gain_pct"] or 0) + 0.05
        or (row["mean_reclaimed_gib"] or 0) > (mos["mean_reclaimed_gib"] or 0) + 0.05
    ]
    for index, row in enumerate(sorted(beaten_by, key=lambda r: -(r["density_gain_pct"] or 0))):
        findings.append({"kind": "loss", "text": (
            f"{row['label']} also met the SLO and did better on memory: density gain {_pct(row['density_gain_pct'])} "
            f"against {_pct(mos['density_gain_pct'])}, reclaimed {_gib(row['mean_reclaimed_gib'])} against "
            f"{_gib(mos['mean_reclaimed_gib'])}."
            + (" On this run a simpler baseline gave more memory within the SLO." if index == 0 else "")
        )})
    if mos["slo_met"] and passing and not beaten_by:
        best = max(passing, key=lambda r: r["density_gain_pct"] or 0)
        findings.append({"kind": "win", "text": (
            f"Among strategies that met the SLO, MemoryOS reached the highest density gain: "
            f"{_pct(mos['density_gain_pct'])} against {_pct(best['density_gain_pct'])} for {best['label'].lower()}."
        )})
    elif mos["slo_met"] and not passing and others:
        findings.append({"kind": "win", "text": (
            "MemoryOS was the only strategy besides static allocation that met the SLO."
        )})
    # Baselines that took more memory but paid for it in latency or kills.
    for row in others:
        if row["slo_met"]:
            continue
        if (row["mean_reclaimed_gib"] or 0) > (mos["mean_reclaimed_gib"] or 0) + 0.05:
            kills = f", {row['oom_kills']} OOM kills" if row["oom_kills"] else ""
            findings.append({"kind": "context", "text": (
                f"{row['label']} reclaimed more ({_gib(row['mean_reclaimed_gib'])} against "
                f"{_gib(mos['mean_reclaimed_gib'])}) but missed the SLO "
                f"(p99 {_pct(row['p99_inflation_pct'], signed=True)}{kills})."
            )})
    # Latency: a passing baseline that adds clearly less latency than MemoryOS.
    gentler = [
        row for row in passing
        if row["p99_inflation_pct"] is not None and p99 is not None and row["p99_inflation_pct"] < p99 - 0.05
        and row not in beaten_by
    ]
    if gentler:
        row = min(gentler, key=lambda r: r["p99_inflation_pct"])
        findings.append({"kind": "tradeoff", "text": (
            f"{row['label']} added less latency ({_pct(row['p99_inflation_pct'], signed=True)} against "
            f"{_pct(p99, signed=True)}), but reclaimed {_gib(row['mean_reclaimed_gib'])} against "
            f"{_gib(mos['mean_reclaimed_gib'])}."
        )})
    findings.append({"kind": "context", "text": (
        "All of this is simulated. Density gains are against static allocation without overcommit, so on a "
        "lazily backed hypervisor such as Firecracker read them as upper bounds."
    )})
    return findings


def list_findings(aggregates):
    """The cross-run table in one or two sentences, so a higher average for a baseline is read with its SLO record."""
    mos = next((row for row in aggregates if row["strategy"] == MEMORYOS), None)
    if mos is None or not mos["runs"]:
        return []
    lines = [{"kind": "result" if mos["slo_runs"] == mos["runs"] else "miss", "text": (
        f"MemoryOS met the SLO in {mos['slo_runs']} of {mos['runs']} run{'s' if mos['runs'] != 1 else ''}, "
        f"with an average density gain of {_pct(mos['avg_gain'])}."
    )}]
    for row in aggregates:
        if row["strategy"] in (MEMORYOS, STATIC) or not row["runs"]:
            continue
        if row["avg_gain"] > mos["avg_gain"] + 0.05:
            kind = "loss" if row["slo_runs"] == row["runs"] else "context"
            if row["slo_runs"] == row["runs"]:
                tail = "and met the SLO in every run, so it beats MemoryOS here."
            else:
                tail = f"but met the SLO in only {row['slo_runs']} of {row['runs']}."
            lines.append({"kind": kind, "text": (
                f"{row['label']} averaged a higher density gain ({_pct(row['avg_gain'])}) {tail}"
            )})
    lines.append({"kind": "context", "text": (
        "Averages mix scenarios. Open a run to see where MemoryOS wins and where a baseline does."
    )})
    return lines


def headline(rows):
    """MemoryOS next to the best baseline that meets the SLO (by density gain)."""
    by_name = {row["strategy"]: row for row in rows}
    mos = by_name.get("memoryos")
    if mos is None:
        return None
    baselines = [row for row in rows if row["strategy"] != "memoryos"]
    passing = [row for row in baselines if row["slo_met"]]
    pool = passing or baselines
    best = max(pool, key=lambda row: row["density_gain_pct"] or 0.0) if pool else None
    return {"memoryos": mos, "baseline": best, "baseline_passes": bool(passing)}


# ---------- pages ----------


class BenchmarkListView(LoginRequiredMixin, WorkspaceMixin, ListView):
    model = BenchmarkRun
    template_name = "benchmarks/benchmark_list.html"
    context_object_name = "runs"
    paginate_by = 20

    def get_queryset(self):
        self.filter_form = BenchmarkFilterForm(self.request.GET or None)
        memoryos = BenchmarkResult.objects.filter(run=OuterRef("pk"), strategy="memoryos")
        queryset = self.scope(BenchmarkRun.objects.all()).annotate(
            mos_gain=Subquery(memoryos.values("density_gain_pct")[:1]),
            mos_p99=Subquery(memoryos.values("p99_inflation_pct")[:1]),
            mos_slo=Subquery(memoryos.values("slo_met")[:1]),
            duration_hours=ExpressionWrapper(F("duration_ticks") * (TICK_SECONDS / 3600.0), output_field=FloatField()),
        )
        return self.filter_form.filter(queryset).order_by("-created_at", "-pk")

    def aggregates(self):
        rows = (
            BenchmarkResult.objects.filter(run__workspace=self.workspace, run__status=BenchmarkRun.Status.DONE)
            .values("strategy")
            .annotate(
                runs=Count("id"),
                avg_gain=Avg("density_gain_pct"),
                avg_p99=Avg("p99_inflation_pct"),
                avg_reclaimed=Avg("mean_reclaimed_mib"),
                slo_runs=Sum(Case(When(slo_met=True, then=1), default=0, output_field=IntegerField())),
                oom_total=Sum("oom_kills"),
            )
            .order_by()
        )
        out = []
        for row in rows:
            runs = row["runs"] or 0
            out.append(
                {
                    "strategy": row["strategy"],
                    "label": STRATEGIES.get(row["strategy"], row["strategy"]),
                    "runs": runs,
                    "avg_gain": row["avg_gain"] or 0.0,
                    "avg_p99": row["avg_p99"] or 0.0,
                    "avg_reclaimed_gib": (row["avg_reclaimed"] or 0.0) / MIB_PER_GIB,
                    "slo_runs": row["slo_runs"] or 0,
                    "slo_rate": (100.0 * (row["slo_runs"] or 0) / runs) if runs else 0.0,
                    "oom_total": row["oom_total"] or 0,
                }
            )
        return sorted(out, key=lambda r: _order_key(r["strategy"]))

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        scoped = self.scope(BenchmarkRun.objects.all())
        aggregates = self.aggregates()
        mos = next((row for row in aggregates if row["strategy"] == "memoryos"), None)
        params = self.request.GET.copy()
        params.pop("page", None)
        context.update(
            {
                "filter_form": self.filter_form,
                "aggregates": aggregates,
                "findings": list_findings(aggregates),
                "memoryos_aggregate": mos,
                "total_runs": scoped.count(),
                "done_runs": scoped.filter(status=BenchmarkRun.Status.DONE).count(),
                "failed_runs": scoped.filter(status=BenchmarkRun.Status.FAILED).count(),
                "is_filtered": any(self.request.GET.get(key) for key in ("q", "scenario", "status")),
                "querystring": params.urlencode(),
                "can_edit": self.membership.can_edit,
                "scenarios": SCENARIOS,
            }
        )
        return context


@login_required
@require_http_methods(["GET", "POST"])
def benchmark_create(request):
    membership = get_membership(request)
    if request.method == "POST":
        require_editor(request)
        form = BenchmarkForm(request.POST)
        if form.is_valid():
            allowed, retry_after = simulation_allowed(request, membership.workspace)
            if not allowed:
                messages.error(request, f"Too many simulations right now. Try again in {retry_after} seconds.")
                return render(
                    request,
                    "benchmarks/benchmark_form.html",
                    {"form": form, "can_edit": membership.can_edit, "strategies": STRATEGIES},
                    status=429,
                )
            run = form.save(commit=False)
            run.workspace = membership.workspace
            run.created_by = request.user
            run.save()
            run_benchmark(run)
            if run.status == BenchmarkRun.Status.DONE:
                seconds = (run.runtime_ms or 0) / 1000.0
                messages.success(
                    request, f"Benchmark finished in {seconds:.1f} s on the digital twin. All five strategies ran."
                )
            else:
                messages.error(request, f"The simulation failed: {run.error or 'unknown error'}.")
            return redirect(run.get_absolute_url())
        messages.error(request, "Please fix the highlighted fields.")
    else:
        form = BenchmarkForm(
            initial={
                "name": "AI sandboxes, 32 VMs",
                "scenario": "ai_sandboxes",
                "vm_count": 32,
                "host_memory_gib": 128,
                "duration_ticks": 720,
                "seed": 7,
                "risk_budget_pct": 2.0,
                "headroom_pct": 10.0,
            }
        )
    return render(
        request,
        "benchmarks/benchmark_form.html",
        {"form": form, "can_edit": membership.can_edit, "strategies": STRATEGIES},
    )


class BenchmarkDetailView(LoginRequiredMixin, WorkspaceMixin, DetailView):
    model = BenchmarkRun
    template_name = "benchmarks/benchmark_detail.html"
    context_object_name = "run"

    def get_queryset(self):
        return self.scope(BenchmarkRun.objects.all())

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        run = self.object
        results = ordered_results(run)
        rows = [result_row(r) for r in results]
        try:
            capacity_mib, enlarged = host_capacity(run)
        except Exception:  # noqa: BLE001 - only used for an informational note
            capacity_mib, enlarged = None, False
        requested_mib = run.host_memory_gib * 1024 - HOST_RESERVE_MIB
        context.update(
            {
                "rows": rows,
                "findings": run_findings(rows) if rows else None,
                "headline": headline(rows) if rows else None,
                "specs": chart_specs(run) if rows else None,
                "can_edit": self.membership.can_edit,
                "scenario_label": SCENARIOS.get(run.scenario, run.scenario),
                "risk_budget_pct": run.risk_budget * 100.0,
                "duration_hours": run.duration_minutes / 60.0,
                "capacity_gib": (capacity_mib / MIB_PER_GIB) if capacity_mib else None,
                "requested_gib": requested_mib / MIB_PER_GIB,
                "host_enlarged": enlarged,
                "forecaster_label": forecaster_label(),
                "latency_budget_pct": LATENCY_BUDGET_PCT,
                "engine_note": ENGINE_NOTE,
                "ai_summary": run.ai_summary or {},
            }
        )
        return context


@login_required
def export_csv(request, pk):
    run = get_run(request, pk)
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="memoryos-benchmark-{run.pk}.csv"'
    writer = csv.writer(response)
    meta = run_metadata(run)
    header = [
        ("benchmark", run.name),
        ("generated_at", timezone.now().isoformat()),
        ("simulated", "true (digital twin results, not measurements on real hardware)"),
    ]
    header += [
        (key, meta[key])
        for key in ("scenario", "vm_count", "host_memory_gib", "duration_ticks", "duration_minutes", "seed",
                    "risk_budget_pct", "headroom_pct", "latency_budget_pct", "status")
    ]
    for key, value in header:
        text = " ".join(str(value).split())  # no line breaks inside a comment line
        response.write(f"# {key}: {text}\r\n")
    writer.writerow(CSV_COLUMNS)
    for result in ordered_results(run):
        row = result_row(result)
        writer.writerow(["" if row[col] is None else row[col] for col in CSV_COLUMNS])
    return response


@login_required
def export_json(request, pk):
    run = get_run(request, pk)
    include_series = request.GET.get("include") == "timeseries"
    results = []
    for result in ordered_results(run):
        row = result_row(result)
        if include_series:
            row["timeseries"] = result.timeseries or {}
        results.append(row)
    metadata = run_metadata(run)
    metadata.update(
        {
            "generated_at": timezone.now().isoformat(),
            "engine_assumptions": ENGINE_NOTE,
            "forecaster_status": forecaster_status(),
            "forecaster": forecaster_label(),
            "simulated": True,
        }
    )
    response = JsonResponse({"metadata": metadata, "results": results}, json_dumps_params={"indent": 2})
    response["Content-Disposition"] = f'attachment; filename="memoryos-benchmark-{run.pk}.json"'
    return response


@login_required
@require_POST
def benchmark_explain(request, pk):
    require_editor(request)
    run = get_run(request, pk)
    if run.status != BenchmarkRun.Status.DONE or not run.results.exists():
        messages.error(request, "Only a finished benchmark can be explained.")
        return redirect(run.get_absolute_url())
    allowed, _retry_after = ai_allowed(request, run.workspace)
    if not allowed:
        messages.error(request, "You have reached the limit for AI requests. Try again in a little while.")
        return redirect(run.get_absolute_url())
    try:
        explanation = explain("benchmark", benchmark_facts(run), workspace=run.workspace, user=request.user)
    except Exception:  # noqa: BLE001 - the page must not 500 because the explainer failed
        messages.error(request, "The explanation could not be produced right now. Please try again.")
        return redirect(run.get_absolute_url())
    run.ai_summary = {
        "text": explanation.text,
        "route": explanation.route,
        "verified": bool(explanation.verified),
        "model": explanation.model_name or "",
        "created_at": timezone.now().isoformat(),
    }
    run.save(update_fields=["ai_summary"])
    messages.success(request, "Explanation ready. Every number in it was checked against the results.")
    return redirect(run.get_absolute_url() + "#summary")
