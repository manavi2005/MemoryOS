"""Fleet JSON API: agent ingest, chart data, and one public aggregate endpoint.

Chart endpoints return {"rows": [...], "meta": {...}} with plain floats and ints
(never NaN) and are scoped to the signed-in user's current workspace.
"""

import json
import math
import statistics

from django.conf import settings
from django.core.cache import cache
from django.db.models import F, Sum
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


@api_login_required
def fleet_summary(request):
    workspace = get_current_workspace(request)
    rows = []
    hosts = list(Host.objects.filter(workspace=workspace).order_by("name"))
    for host in hosts:
        samples = list(
            HostSample.objects.filter(host=host)
            .order_by("-tick")
            .values_list("tick", "reclaimed_mib", "used_mib", "committed_mib")[:DEFAULT_WINDOW]
        )
        samples.reverse()
        for tick, reclaimed, used, committed in samples:
            rows.append(
                {
                    "minute": _minute(tick),
                    "host": host.name,
                    "reclaimed_gib": _gib(reclaimed),
                    "used_gib": _gib(used),
                    "committed_gib": _gib(committed),
                }
            )
    return JsonResponse({"rows": rows, "meta": {"hosts": len(hosts), "simulated": True, "window_ticks": DEFAULT_WINDOW}})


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
