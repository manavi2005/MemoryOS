"""Fleet JSON API: agent ingest, chart data, and one public aggregate endpoint.

Chart endpoints return {"rows": [...], "meta": {...}} with plain floats and ints
(never NaN) and are scoped to the signed-in user's current workspace.
"""

import json
import math
import statistics

from django.conf import settings
from django.core.cache import cache
from django.db.models import Count, F, Q, Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt

from accounts.workspace import get_current_workspace
from common.api_auth import api_login_required, bearer_token, json_error
from common.ratelimit import client_ip, hit, rate_limited_response

from .models import AgentKey, Host, HostSample, MicroVM, VMSample, reporting_vm_q
from .twin_service import TwinError, controller_step_from_ingest

MAX_INGEST_BYTES = 512 * 1024
DEFAULT_WINDOW = 720
MAX_WINDOW = 4320
MAX_POINTS = 720
PUBLIC_STATS_CACHE_KEY = "fleet:public-stats"
PUBLIC_STATS_CACHE_SECONDS = 30


def _minute(tick):
    return round(tick * 10 / 60.0, 3)


def _gib(mib):
    value = float(mib or 0) / 1024.0
    return round(value, 3) if math.isfinite(value) else 0.0


def _window(request):
    try:
        last = int(request.GET.get("last", DEFAULT_WINDOW))
    except (TypeError, ValueError):
        last = DEFAULT_WINDOW
    return max(1, min(MAX_WINDOW, last))


def _stride(count):
    return max(1, math.ceil(count / MAX_POINTS))


@csrf_exempt
def ingest(request):
    if request.method != "POST":
        response = json_error(405, "method_not_allowed", "Use POST.")
        response["Allow"] = "POST"
        return response
    key = AgentKey.authenticate(bearer_token(request))
    if key is None:
        return json_error(401, "invalid_key", "Send a valid agent key as 'Authorization: Bearer <key>'.")
    allowed, retry_after = hit(f"ingest:key:{key.pk}", *settings.MEMORYOS_INGEST_RATE_LIMIT)
    if not allowed:
        return rate_limited_response(retry_after)
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_INGEST_BYTES:
        return json_error(400, "payload_too_large", "The report must be at most 512 KB.")
    try:
        body = request.body
    except Exception:  # noqa: BLE001 - RequestDataTooBig and friends
        return json_error(400, "payload_too_large", "The report must be at most 512 KB.")
    if len(body) > MAX_INGEST_BYTES:
        return json_error(400, "payload_too_large", "The report must be at most 512 KB.")
    try:
        payload = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):  # RecursionError: deeply nested JSON
        return json_error(400, "invalid_json", "The body must be valid UTF-8 JSON.")
    host = key.host
    if host.source != Host.Source.AGENT:
        return json_error(400, "not_an_agent_host", "This key belongs to a digital-twin host, which does not take reports.")
    try:
        result = controller_step_from_ingest(host, payload)
    except TwinError as exc:
        return json_error(400, "invalid_payload", exc.message)
    return JsonResponse(result)


# The fleet chart draws this many hosts on their own. The rest are added up into
# one "N other hosts" series. Four hosts plus that series use the chart palette's
# five colors without repeating one.
FLEET_SUMMARY_TOP_HOSTS = 4
FLEET_SUMMARY_MAX_TOP_HOSTS = 20


def _top_hosts(request):
    try:
        top = int(request.GET.get("top", FLEET_SUMMARY_TOP_HOSTS))
    except (TypeError, ValueError):
        top = FLEET_SUMMARY_TOP_HOSTS
    return max(0, min(FLEET_SUMMARY_MAX_TOP_HOSTS, top))


def _summary_row(tick, label, reclaimed, used, committed):
    return {
        "minute": _minute(tick),
        "host": label,
        "reclaimed_gib": _gib(reclaimed),
        "used_gib": _gib(used),
        "committed_gib": _gib(committed),
    }


@api_login_required
def fleet_summary(request):
    """
    Memory held by balloons, used and committed across the fleet, over each host's last ticks.

    The number of queries does not grow with the fleet: one for host counts, one for
    fleet totals per tick, one to rank hosts, and one for the top hosts' own series.
    `rows` keeps the shape the dashboard's stacked chart reads (one row per series per
    tick, keyed by "host"). The `top` hosts that held the most memory in the window
    get their own series; the others are added up into one "N other hosts" series,
    so each stack still adds up to the fleet total. `totals` has the fleet sums per tick.
    """
    workspace = get_current_workspace(request)
    last = _window(request)
    top = _top_hosts(request)

    counts = Host.objects.filter(workspace=workspace).defer("controller_state").aggregate(
        hosts=Count("pk"), agent_hosts=Count("pk", filter=Q(source=Host.Source.AGENT))
    )
    # Each host's own last `last` ticks (hosts keep their own tick counters).
    window = HostSample.objects.filter(host__workspace=workspace, tick__gte=F("host__sim_tick") - last).order_by()

    per_tick = list(
        window.values("tick")
        .annotate(
            hosts=Count("host_id"),
            reclaimed=Sum("reclaimed_mib"),
            used=Sum("used_mib"),
            committed=Sum("committed_mib"),
        )
        .order_by("tick")
    )
    ranked = list(
        window.values("host_id", "host__name").annotate(held=Sum("reclaimed_mib")).order_by("-held", "host__name")
    )
    # Folding a single host into "1 other host" would only hide its name.
    chosen = ranked if len(ranked) <= top + 1 else ranked[:top]
    chosen_ids = {row["host_id"] for row in chosen}
    names = {row["host_id"]: row["host__name"] for row in chosen}
    others = len(ranked) - len(chosen)

    stride = _stride(len(per_tick))
    kept = {row["tick"] for index, row in enumerate(per_tick) if index % stride == 0}

    series = (
        window.filter(host_id__in=chosen_ids)
        .order_by("host__name", "tick")
        .values_list("host_id", "tick", "reclaimed_mib", "used_mib", "committed_mib")
        if chosen_ids
        else []
    )
    rows = []
    chosen_at = {}  # tick -> [hosts, reclaimed, used, committed] of the chosen hosts
    for host_id, tick, reclaimed, used, committed in series:
        if tick not in kept:
            continue
        rows.append(_summary_row(tick, names[host_id], reclaimed, used, committed))
        acc = chosen_at.setdefault(tick, [0, 0, 0, 0])
        acc[0] += 1
        acc[1] += reclaimed or 0
        acc[2] += used or 0
        acc[3] += committed or 0

    other_label = None
    if others:
        other_label = f"{others} other host" + ("" if others == 1 else "s")
        if other_label in names.values():
            other_label += " (combined)"
    totals = []
    for row in per_tick:
        tick = row["tick"]
        if tick not in kept:
            continue
        reclaimed, used, committed = row["reclaimed"] or 0, row["used"] or 0, row["committed"] or 0
        totals.append(
            {
                "tick": tick,
                "minute": _minute(tick),
                "hosts": row["hosts"],
                "reclaimed_gib": _gib(reclaimed),
                "used_gib": _gib(used),
                "committed_gib": _gib(committed),
            }
        )
        if other_label is not None:
            seen, c_reclaimed, c_used, c_committed = chosen_at.get(tick, (0, 0, 0, 0))
            if row["hosts"] > seen:
                rows.append(
                    _summary_row(
                        tick, other_label, reclaimed - c_reclaimed, used - c_used, committed - c_committed
                    )
                )

    return JsonResponse(
        {
            "rows": rows,
            "totals": totals,
            "meta": {
                "hosts": counts["hosts"],
                "agent_hosts": counts["agent_hosts"],
                "simulated": counts["agent_hosts"] == 0,
                "window_ticks": last,
                "stride": stride,
                "top_hosts": [row["host__name"] for row in chosen],
                "other_hosts": others,
                "other_label": other_label,
            },
        }
    )


@api_login_required
def host_timeseries(request, pk):
    workspace = get_current_workspace(request)
    host = Host.objects.filter(pk=pk, workspace=workspace).first()
    if host is None:
        return json_error(404, "not_found", "No such host in this workspace.")
    last = _window(request)
    allocated = (
        MicroVM.objects.filter(host=host).filter(reporting_vm_q()).aggregate(total=Sum("allocated_mib"))["total"] or 0
    )
    samples = list(
        HostSample.objects.filter(host=host)
        .order_by("-tick")
        .values_list("tick", "committed_mib", "used_mib", "squeezed_vms")[:last]
    )
    samples.reverse()
    stride = _stride(len(samples))
    rows = []
    squeezed = []
    for index, (tick, committed, used, squeezed_vms) in enumerate(samples):
        minute = _minute(tick)
        if squeezed_vms:
            squeezed.append({"minute": minute, "squeezed_vms": int(squeezed_vms)})
        if index % stride:
            continue
        rows.append({"tick": tick, "minute": minute, "series": "Allocated", "gib": _gib(allocated)})
        rows.append({"tick": tick, "minute": minute, "series": "Committed limits", "gib": _gib(committed)})
        rows.append({"tick": tick, "minute": minute, "series": "Used by guests", "gib": _gib(used)})
    return JsonResponse(
        {
            "rows": rows,
            "meta": {
                "host": host.name,
                "ticks": len(samples),
                "capacity_gib": _gib(host.usable_memory_mib),
                "simulated": host.source == Host.Source.SIMULATED,
                "squeezed": squeezed,
            },
        }
    )


@api_login_required
def vm_timeseries(request, pk):
    workspace = get_current_workspace(request)
    vm = MicroVM.objects.select_related("host").filter(pk=pk, host__workspace=workspace).first()
    if vm is None:
        return json_error(404, "not_found", "No such microVM in this workspace.")
    last = _window(request)
    samples = list(
        VMSample.objects.filter(vm=vm)
        .order_by("-tick")
        .values_list("tick", "demand_mib", "limit_mib", "forecast_upper_mib", "squeezed")[:last]
    )
    samples.reverse()
    stride = _stride(len(samples))
    rows = []
    squeezed = []
    for index, (tick, demand, limit, upper, was_squeezed) in enumerate(samples):
        minute = _minute(tick)
        if was_squeezed:
            squeezed.append({"minute": minute, "mib": int(demand)})
        if index % stride:
            continue
        rows.append({"tick": tick, "minute": minute, "series": "Working set", "mib": int(demand)})
        rows.append({"tick": tick, "minute": minute, "series": "Limit", "mib": int(limit)})
        if upper is not None:
            # The bound issued at a tick covers the next ticks, so it is drawn from the next tick on.
            rows.append({"tick": tick + 1, "minute": _minute(tick + 1), "series": "Forecast bound", "mib": int(upper)})
    return JsonResponse(
        {
            "rows": rows,
            "meta": {
                "vm": vm.vm_id,
                "host": vm.host.name,
                "allocated_mib": int(vm.allocated_mib),
                "ticks": len(samples),
                "simulated": vm.host.source == Host.Source.SIMULATED,
                "squeezed": squeezed,
            },
        }
    )


def public_stats(request):
    allowed, retry_after = hit(f"public:ip:{client_ip(request)}", *settings.MEMORYOS_PUBLIC_API_RATE_LIMIT)
    if not allowed:
        return rate_limited_response(retry_after)
    payload = cache.get(PUBLIC_STATS_CACHE_KEY)
    if payload is None:
        payload = _public_stats_payload()
        cache.set(PUBLIC_STATS_CACHE_KEY, payload, PUBLIC_STATS_CACHE_SECONDS)
    return JsonResponse(payload)


def _public_stats_payload():
    """Whole-deployment aggregates, cached briefly because they read every tenant's rows."""
    vms = MicroVM.objects.filter(reporting_vm_q())
    reclaimed = vms.aggregate(total=Sum(F("allocated_mib") - F("current_limit_mib")))["total"] or 0
    benchmark_runs = 0
    median_gain = None
    try:
        from benchmarks.models import BenchmarkResult, BenchmarkRun

        benchmark_runs = BenchmarkRun.objects.count()
        gains = [
            float(g)
            for g in BenchmarkResult.objects.filter(strategy="memoryos").values_list("density_gain_pct", flat=True)
            if g is not None and math.isfinite(float(g))
        ]
        if gains:
            median_gain = round(statistics.median(gains), 1)
    except Exception:  # noqa: BLE001 - the public endpoint never fails on a missing app
        pass
    return {
        "hosts": Host.objects.count(),
        "vms": vms.count(),
        "reclaimed_gib_now": _gib(reclaimed),
        "benchmark_runs": benchmark_runs,
        "median_memoryos_density_gain_pct": median_gain,
        "simulated": True,
        "generated_at": timezone.now().isoformat(),
    }
