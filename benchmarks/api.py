"""JSON chart data for benchmark runs. Session auth, workspace scoped, {"rows": [...], "meta": {...}}."""

import math

from django.http import JsonResponse
from django.views.decorators.http import require_GET

from accounts.workspace import get_current_workspace
from common.api_auth import api_login_required, json_error
from common.ratelimit import rate_limit
from engine.catalog import STRATEGIES, TICK_SECONDS

from .models import BenchmarkRun
from .views import ordered_results, result_row

API_LIMITS = [(240, 60)]


def _run_or_none(request, pk):
    return BenchmarkRun.objects.filter(pk=pk, workspace=get_current_workspace(request)).first()


def _meta(run, **extra):
    meta = {"run": run.pk, "name": run.name, "scenario": run.scenario, "status": run.status, "simulated": True}
    meta.update(extra)
    return meta


def _num(value, digits=3):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return round(value, digits) if math.isfinite(value) else None


@api_login_required
@rate_limit("api:benchmarks", API_LIMITS)
@require_GET
def benchmark_results(request, pk):
    run = _run_or_none(request, pk)
    if run is None:
        return json_error(404, "not_found", "No benchmark with that id in this workspace.")
    keys = (
        "strategy", "label", "density_gain_pct", "p99_inflation_pct", "squeeze_rate_pct",
        "mean_reclaimed_gib", "oom_kills", "slo_met",
    )
    rows = []
    for result in ordered_results(run):
        row = result_row(result)
        rows.append({key: row[key] for key in keys})
    return JsonResponse({"rows": rows, "meta": _meta(run, count=len(rows))})


@api_login_required
@rate_limit("api:benchmarks", API_LIMITS)
@require_GET
def benchmark_timeseries(request, pk):
    run = _run_or_none(request, pk)
    if run is None:
        return json_error(404, "not_found", "No benchmark with that id in this workspace.")
    rows = []
    for result in ordered_results(run):
        series = result.timeseries or {}
        ticks = series.get("tick") or []
        committed = series.get("committed_mib") or []
        used = series.get("used_mib") or []
        for i, tick in enumerate(ticks):
            committed_mib = _num(committed[i]) if i < len(committed) else None
            used_mib = _num(used[i]) if i < len(used) else None
            rows.append(
                {
                    "minute": round(int(tick) * TICK_SECONDS / 60.0, 2),
                    "strategy": result.strategy,
                    "label": STRATEGIES.get(result.strategy, result.strategy),
                    "committed_gib": None if committed_mib is None else round(committed_mib / 1024.0, 3),
                    "used_gib": None if used_mib is None else round(used_mib / 1024.0, 3),
                }
            )
    return JsonResponse({"rows": rows, "meta": _meta(run, count=len(rows), tick_seconds=TICK_SECONDS)})
