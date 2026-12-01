"""Fleet pages: overview, hosts, microVMs, agent keys, and alerts. Every query is workspace scoped."""

import logging
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, F, Max, Q, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView

from accounts.workspace import WorkspaceMixin, get_current_workspace, require_editor
from common.ratelimit import hit
from engine.catalog import SCENARIOS, WORKLOAD_FAMILIES

from .demo import DEMO_HOST_NAMES, HOST_RESERVED_MIB, create_demo_fleet
from .forms import ADVANCE_CHOICES, AlertFilterForm, HostCreateForm
from .models import AgentKey, Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample
from .twin_service import TwinError, active_policy_for, advance_host

logger = logging.getLogger(__name__)

NEW_KEY_SESSION = "fleet_new_agent_key"
LAST_HOUR_TICKS = 360
TICK_MINUTES = 10 / 60


def gib(mib):
    return round((mib or 0) / 1024.0, 1)


def pressure_badge(psi):
    """(css class, label) for a PSI 'some avg10' value."""
    if psi is None:
        return "badge", "No data"
    if psi < 10:
        return "badge badge-ok", f"Pressure {psi:.1f}"
    if psi < 30:
        return "badge badge-warn", f"Pressure {psi:.1f}"
    return "badge badge-danger", f"Pressure {psi:.1f}"


def _with_totals(queryset):
    return queryset.annotate(
        vm_count=Count("vms", distinct=True),
        allocated_mib=Coalesce(Sum("vms__allocated_mib"), Value(0)),
        limit_mib=Coalesce(Sum("vms__current_limit_mib"), Value(0)),
    ).annotate(reclaimed_mib=F("allocated_mib") - F("limit_mib"))


def _decorate_host(host):
    host.allocated_gib = gib(host.allocated_mib)
    host.limit_gib = gib(host.limit_mib)
    host.reclaimed_gib = gib(host.reclaimed_mib)
    host.reclaimed_pct = round(100.0 * host.reclaimed_mib / host.allocated_mib, 1) if host.allocated_mib else 0.0
    host.scenario_label = SCENARIOS.get(host.scenario, "Real workloads")
    return host


def _line_spec(url, *, y_field, y_title, color_title, height=260, property_name="rows", domain=None):
    color = {"field": "series", "type": "nominal", "title": color_title}
    if domain:
        color["scale"] = {"domain": domain}
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "height": height,
        "data": {"url": url, "format": {"type": "json", "property": property_name}},
        "mark": {"type": "line", "interpolate": "monotone"},
        "encoding": {
            "x": {"field": "minute", "type": "quantitative", "title": "Simulated minutes"},
            "y": {"field": y_field, "type": "quantitative", "title": y_title},
            "color": color,
            "tooltip": [
                {"field": "series", "title": "Series"},
                {"field": "minute", "title": "Minute", "format": ".1f"},
                {"field": y_field, "title": y_title, "format": ",.1f"},
            ],
        },
    }


# ---------------------------------------------------------------------------
# Overview
# ---------------------------------------------------------------------------


def dashboard(request):
    workspace = get_current_workspace(request)
    hosts = list(_with_totals(Host.objects.filter(workspace=workspace)).order_by("name"))
    if not hosts:
        return render(request, "fleet/dashboard.html", {"hosts": [], "empty": True})

    from policies.models import Policy

    active_policies = list(
        Policy.objects.filter(workspace=workspace, status=Policy.Status.ACTIVE).select_related("host")
    )
    total_alloc = sum(h.allocated_mib for h in hosts)
    total_reclaimed = sum(h.reclaimed_mib for h in hosts)
    vm_total = sum(h.vm_count for h in hosts)
    squeezed_recent = 0
    vm_intervals_recent = 0
    oom_recent = 0
    for host in hosts:
        _decorate_host(host)
        since = max(0, host.sim_tick - LAST_HOUR_TICKS)
        agg = HostSample.objects.filter(host=host, tick__gte=since).aggregate(
            squeezed=Coalesce(Sum("squeezed_vms"), Value(0)), samples=Count("id")
        )
        squeezed_recent += agg["squeezed"]
        vm_intervals_recent += agg["samples"] * host.vm_count
        oom_recent += Alert.objects.filter(host=host, kind=Alert.Kind.OOM, tick__gte=since).count()
        latest = HostSample.objects.filter(host=host).order_by("-tick").first()
        host.pressure = latest.psi_some_avg10 if latest else None
        host.pressure_class, host.pressure_label = pressure_badge(host.pressure)
        host.policy = active_policy_for(host)

    summary_url = reverse("fleet_api:fleet_summary")
    reclaim_spec = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "height": 260,
        "data": {"url": summary_url, "format": {"type": "json", "property": "rows"}},
        "mark": {"type": "area", "interpolate": "monotone", "line": True},
        "encoding": {
            "x": {"field": "minute", "type": "quantitative", "title": "Simulated minutes"},
            "y": {"field": "reclaimed_gib", "type": "quantitative", "title": "Reclaimed (GiB)", "stack": "zero"},
            "color": {"field": "host", "type": "nominal", "title": "Host"},
            "tooltip": [
                {"field": "host", "title": "Host"},
                {"field": "minute", "title": "Minute", "format": ".1f"},
                {"field": "reclaimed_gib", "title": "Reclaimed GiB", "format": ".2f"},
                {"field": "used_gib", "title": "Used GiB", "format": ".2f"},
            ],
        },
    }
    context = {
        "empty": False,
        "hosts": hosts,
        "kpi": {
            "reclaimed_gib": gib(total_reclaimed),
            "reclaimed_pct": round(100.0 * total_reclaimed / total_alloc, 1) if total_alloc else 0.0,
            "allocated_gib": gib(total_alloc),
            "vm_total": vm_total,
            "squeezed_recent": squeezed_recent,
            "vm_intervals_recent": vm_intervals_recent,
            "squeeze_rate_pct": round(100.0 * squeezed_recent / vm_intervals_recent, 2) if vm_intervals_recent else 0.0,
            "oom_recent": oom_recent,
        },
        "active_policies": active_policies,
        "primary_policy": active_policies[0] if active_policies else None,
        "primary_risk_pct": round(active_policies[0].risk_budget * 100, 2) if active_policies else None,
        "reclaim_spec": reclaim_spec,
        "alerts": Alert.objects.filter(host__workspace=workspace, resolved=False).select_related("host", "vm")[:6],
    }
    return render(request, "fleet/dashboard.html", context)


@require_POST
def demo_fleet(request):
    require_editor(request)
    workspace = get_current_workspace(request)
    existing = list(Host.objects.filter(workspace=workspace, name__in=DEMO_HOST_NAMES).values_list("name", flat=True))
    if existing:
        messages.warning(
            request,
            f"This workspace already has demo hosts ({', '.join(sorted(existing))}). Rename or remove them first.",
        )
        return redirect("fleet:dashboard")
    try:
        hosts = create_demo_fleet(workspace, request.user)
    except Exception:  # noqa: BLE001 - show a clear message instead of a 500
        logger.exception("Demo fleet creation failed")
        messages.error(request, "The demo fleet could not be built. Please try again.")
        return redirect("fleet:dashboard")
    messages.success(
        request,
        f"Demo fleet ready: {len(hosts)} digital-twin hosts ran 30 simulated minutes on static allocation, "
        "then an hour under a MemoryOS policy.",
    )
    return redirect("fleet:dashboard")


# ---------------------------------------------------------------------------
# Hosts
# ---------------------------------------------------------------------------


class HostListView(WorkspaceMixin, ListView):
    model = Host
    template_name = "fleet/host_list.html"
    context_object_name = "hosts"

    def get_queryset(self):
        return _with_totals(self.scope(Host.objects.all())).order_by("name")

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        for host in context["hosts"]:
            _decorate_host(host)
        totals = {
            "allocated_gib": gib(sum(h.allocated_mib for h in context["hosts"])),
            "reclaimed_gib": gib(sum(h.reclaimed_mib for h in context["hosts"])),
            "vms": sum(h.vm_count for h in context["hosts"]),
        }
        context["totals"] = totals
        return context


def host_create(request):
    workspace = get_current_workspace(request)
    if request.method == "POST":
        require_editor(request)
        form = HostCreateForm(request.POST, workspace=workspace)
        if form.is_valid():
            data = form.cleaned_data
            if data["kind"] == HostCreateForm.KIND_TWIN:
                from .demo import create_twin_host

                try:
                    host = create_twin_host(
                        workspace, data["name"], data["scenario"], data["vm_count"], data["seed"],
                        total_memory_mib=data["total_memory_mib"],
                    )
                except Exception:  # noqa: BLE001
                    logger.exception("Twin host creation failed")
                    messages.error(request, "The digital twin could not be created. Please try again.")
                    return redirect("fleet:host_create")
                messages.success(
                    request,
                    f"Digital twin {host.name} created with {data['vm_count']} microVMs. "
                    "Use the advance buttons to run it forward.",
                )
                return redirect(host.get_absolute_url())
            host = Host.objects.create(
                workspace=workspace,
                name=data["name"],
                total_memory_mib=data["total_memory_mib"],
                reserved_memory_mib=HOST_RESERVED_MIB,
                source=Host.Source.AGENT,
                scenario="",
            )
            _key, raw = AgentKey.issue(host, user=request.user)
            request.session[NEW_KEY_SESSION] = {"host": host.pk, "key": raw}
            messages.success(request, f"Host {host.name} added. Copy its agent key now: it is shown only once.")
            return redirect("fleet:agent_keys", pk=host.pk)
    else:
        form = HostCreateForm(workspace=workspace)
    return render(request, "fleet/host_form.html", {"form": form})


class HostDetailView(WorkspaceMixin, DetailView):
    model = Host
    template_name = "fleet/host_detail.html"
    context_object_name = "host"

    def get_queryset(self):
        return _with_totals(self.scope(Host.objects.all()))

    def get_context_data(self, **kwargs):
        from intelligence.forecasting_service import forecaster_label

        context = super().get_context_data(**kwargs)
        host = _decorate_host(self.object)
        latest = host.samples.order_by("-tick").first()
        host.pressure = latest.psi_some_avg10 if latest else None
        pressure_class, pressure_label = pressure_badge(host.pressure)
        vms = list(
            host.vms.annotate(
                last_squeeze=Max("samples__tick", filter=Q(samples__squeezed=True))
            ).order_by("sim_index", "vm_id")
        )
        for vm in vms:
            vm.reclaimed = vm.allocated_mib - vm.current_limit_mib
            vm.limit_pct = round(100.0 * vm.current_limit_mib / vm.allocated_mib, 1) if vm.allocated_mib else 100.0
            vm.workload_label = WORKLOAD_FAMILIES.get(vm.workload, vm.workload)
        series_url = reverse("fleet_api:host_timeseries", args=[host.pk])
        memory_spec = _line_spec(
            series_url, y_field="gib", y_title="GiB", color_title="Series",
            domain=["Allocated", "Committed limits", "Used by guests"],
        )
        squeeze_spec = {
            "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
            "height": 120,
            "data": {"url": series_url, "format": {"type": "json", "property": "meta.squeezed"}},
            "mark": {"type": "bar", "color": "#e5484d"},
            "encoding": {
                "x": {"field": "minute", "type": "quantitative", "title": "Simulated minutes"},
                "y": {"field": "squeezed_vms", "type": "quantitative", "title": "Squeezed VMs"},
                "tooltip": [
                    {"field": "minute", "title": "Minute", "format": ".1f"},
                    {"field": "squeezed_vms", "title": "Squeezed VMs"},
                ],
            },
        }
        policy = active_policy_for(host)
        context.update(
            {
                "latest": latest,
                "pressure_class": pressure_class,
                "pressure_label": pressure_label,
                "committed_gib": gib(latest.committed_mib) if latest else host.limit_gib,
                "used_gib": gib(latest.used_mib) if latest else None,
                "capacity_gib": gib(host.usable_memory_mib),
                "vms": vms,
                "policy": policy,
                "controller_label": forecaster_label() if policy and policy.adaptive_enabled else "Static allocation",
                "memory_spec": memory_spec,
                "squeeze_spec": squeeze_spec,
                "decisions": ControllerDecision.objects.filter(vm__host=host).select_related("vm")[:12],
                "alerts": host.alerts.filter(resolved=False).select_related("vm")[:8],
                "advance_choices": list(ADVANCE_CHOICES.items()),
                "is_twin": host.source == Host.Source.SIMULATED,
                "simulated_minutes": round(host.sim_tick * TICK_MINUTES),
            }
        )
        if host.source == Host.Source.AGENT:
            context["agent_script_url"] = self.request.build_absolute_uri(reverse("fleet:agent_script"))
            context["console_url"] = self.request.build_absolute_uri("/").rstrip("/")
        return context


@require_POST
def host_advance(request, pk):
    require_editor(request)
    workspace = get_current_workspace(request)
    host = get_object_or_404(Host, pk=pk, workspace=workspace)
    try:
        ticks = int(request.POST.get("ticks", ""))
    except ValueError:
        ticks = None
    if ticks not in ADVANCE_CHOICES:
        messages.error(request, "Choose one of the advance buttons: 10 minutes, 1 hour, or 2 hours.")
        return redirect(host.get_absolute_url())
    try:
        summary = advance_host(host, ticks, user=request.user)
    except TwinError as exc:
        messages.error(request, exc.message)
        return redirect(host.get_absolute_url())
    except Exception:  # noqa: BLE001
        logger.exception("Advancing host %s failed", host.pk)
        messages.error(request, "The digital twin could not run that step. Nothing was saved.")
        return redirect(host.get_absolute_url())
    controller = f"policy {summary['policy']}" if summary["policy"] else "static allocation"
    messages.success(
        request,
        f"Simulated {ADVANCE_CHOICES[ticks].lstrip('+')} under {controller}: {summary['reclaimed_gib_now']} GiB "
        f"reclaimed now, {summary['squeezed_intervals']} squeezed VM intervals, {summary['oom_kills']} OOM kills, "
        f"{summary['decisions']} controller decisions.",
    )
    return redirect(host.get_absolute_url())


class AgentKeyView(WorkspaceMixin, View):
    template_name = "fleet/agent_keys.html"

    def get_host(self):
        return get_object_or_404(Host, pk=self.kwargs["pk"], workspace=self.workspace)

    def get(self, request, pk):
        host = self.get_host()
        new_key = None
        pending = request.session.get(NEW_KEY_SESSION)
        if pending and pending.get("host") == host.pk:
            new_key = pending.get("key")
            del request.session[NEW_KEY_SESSION]
        context = {
            "host": host,
            "keys": host.agent_keys.select_related("created_by").all(),
            "new_key": new_key,
            "agent_script_url": request.build_absolute_uri(reverse("fleet:agent_script")),
            "console_url": request.build_absolute_uri("/").rstrip("/"),
        }
        return render(request, self.template_name, context)

    def post(self, request, pk):
        require_editor(request)
        host = self.get_host()
        action = request.POST.get("action")
        if action == "issue":
            _key, raw = AgentKey.issue(host, user=request.user)
            request.session[NEW_KEY_SESSION] = {"host": host.pk, "key": raw}
            messages.success(request, "New agent key issued. Copy it now: it is shown only once.")
        elif action == "revoke":
            try:
                key_id = int(request.POST.get("key_id", ""))
            except ValueError:
                raise Http404("No such key.")
            key = get_object_or_404(AgentKey, pk=key_id, host=host)
            if key.revoked:
                messages.info(request, f"Key {key.prefix} was already revoked.")
            else:
                key.revoked = True
                key.save(update_fields=["revoked"])
                messages.success(request, f"Key {key.prefix} revoked. Agents using it can no longer post.")
        else:
            messages.error(request, "Unknown action.")
        return redirect("fleet:agent_keys", pk=host.pk)


# ---------------------------------------------------------------------------
# MicroVMs
# ---------------------------------------------------------------------------

RECENT_VM_TICKS = 720


def _vm_for_request(request, pk):
    workspace = get_current_workspace(request)
    return get_object_or_404(MicroVM.objects.select_related("host"), pk=pk, host__workspace=workspace)


def _vm_stats(vm):
    host = vm.host
    since = max(0, host.sim_tick - RECENT_VM_TICKS)
    recent = VMSample.objects.filter(vm=vm, tick__gte=since)
    agg = recent.aggregate(
        total=Count("id"),
        squeezed=Count("id", filter=Q(squeezed=True)),
        forecast_checks=Count("id", filter=Q(forecast_upper_mib__isnull=False)),
        forecast_misses=Count("id", filter=Q(forecast_upper_mib__isnull=False, demand_mib__gt=F("forecast_upper_mib"))),
    )
    latest_decision = vm.decisions.filter(risk_level__isnull=False).order_by("-tick", "-id").first()
    return {
        "window_ticks": agg["total"],
        "squeezed": agg["squeezed"],
        "squeeze_rate_pct": round(100.0 * agg["squeezed"] / agg["total"], 2) if agg["total"] else 0.0,
        "forecast_checks": agg["forecast_checks"],
        "miss_rate_pct": (
            round(100.0 * agg["forecast_misses"] / agg["forecast_checks"], 2) if agg["forecast_checks"] else None
        ),
        "risk_level_pct": round(100.0 * latest_decision.risk_level, 2) if latest_decision else None,
        "latest_decision": latest_decision,
    }


def _decision_facts(vm, stats):
    latest_sample = vm.samples.order_by("-tick").first()
    upper = None
    if stats["latest_decision"] and stats["latest_decision"].forecast_upper_mib is not None:
        upper = stats["latest_decision"].forecast_upper_mib
    elif latest_sample and latest_sample.forecast_upper_mib is not None:
        upper = latest_sample.forecast_upper_mib
    recent = [
        {"tick": d.tick, "action": d.action, "delta_mib": d.delta_mib, "reason": d.reason}
        for d in vm.decisions.order_by("-tick", "-id")[:5]
    ]
    return {
        "vm": vm.vm_id,
        "workload": vm.workload,
        "allocated_mib": vm.allocated_mib,
        "limit_mib": vm.current_limit_mib,
        "forecast_upper_mib": upper,
        "risk_level_pct": stats["risk_level_pct"],
        "squeeze_rate_pct": stats["squeeze_rate_pct"],
        "latency_critical": vm.latency_critical,
        "simulated": vm.host.source == Host.Source.SIMULATED,
        "recent": recent,
    }


def _explain_session_key(pk):
    return f"fleet_vm_explain_{pk}"


class VMDetailView(WorkspaceMixin, DetailView):
    model = MicroVM
    template_name = "fleet/vm_detail.html"
    context_object_name = "vm"

    def get_queryset(self):
        return MicroVM.objects.select_related("host").filter(host__workspace=self.workspace)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        vm = self.object
        stats = _vm_stats(vm)
        url = reverse("fleet_api:vm_timeseries", args=[vm.pk])
        chart_spec = {
            "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
            "height": 280,
            "layer": [
                {
                    "data": {"url": url, "format": {"type": "json", "property": "rows"}},
                    "mark": {"type": "line", "interpolate": "step-after"},
                    "encoding": {
                        "x": {"field": "minute", "type": "quantitative", "title": "Simulated minutes"},
                        "y": {"field": "mib", "type": "quantitative", "title": "MiB"},
                        "color": {
                            "field": "series", "type": "nominal", "title": "Series",
                            "scale": {"domain": ["Working set", "Limit", "Forecast bound"]},
                        },
                        "strokeDash": {
                            "field": "series", "type": "nominal", "legend": None,
                            "scale": {"domain": ["Working set", "Limit", "Forecast bound"],
                                      "range": [[1, 0], [1, 0], [4, 3]]},
                        },
                        "tooltip": [
                            {"field": "series", "title": "Series"},
                            {"field": "minute", "title": "Minute", "format": ".1f"},
                            {"field": "mib", "title": "MiB", "format": ",.0f"},
                        ],
                    },
                },
                {
                    "data": {"url": url, "format": {"type": "json", "property": "meta.squeezed"}},
                    "mark": {"type": "point", "filled": True, "color": "#e5484d", "size": 40},
                    "encoding": {
                        "x": {"field": "minute", "type": "quantitative"},
                        "y": {"field": "mib", "type": "quantitative"},
                        "tooltip": [
                            {"field": "minute", "title": "Squeezed at minute", "format": ".1f"},
                            {"field": "mib", "title": "Working set MiB", "format": ",.0f"},
                        ],
                    },
                },
            ],
        }
        context.update(
            {
                "host": vm.host,
                "stats": stats,
                "reclaimed": vm.allocated_mib - vm.current_limit_mib,
                "limit_pct": round(100.0 * vm.current_limit_mib / vm.allocated_mib, 1) if vm.allocated_mib else 100.0,
                "workload_label": WORKLOAD_FAMILIES.get(vm.workload, vm.workload),
                "chart_spec": chart_spec,
                "decisions": vm.decisions.select_related("policy").order_by("-tick", "-id")[:30],
                "explanation": self.request.session.get(_explain_session_key(vm.pk)),
                "is_twin": vm.host.source == Host.Source.SIMULATED,
            }
        )
        return context


def _ai_allowed(request):
    allowed, _ = hit(f"ai:user:{request.user.pk}", *settings.MEMORYOS_AI_RATE_LIMIT)
    if not allowed:
        return False
    allowed, _ = hit(f"ai:user-daily:{request.user.pk}", *settings.MEMORYOS_AI_DAILY_LIMIT)
    return allowed


@require_POST
def vm_explain(request, pk):
    # Any member may ask for an explanation: it reads data and changes nothing in the workspace.
    vm = _vm_for_request(request, pk)
    if not _ai_allowed(request):
        messages.error(request, "You have asked for many explanations recently. Please wait a minute and try again.")
        return redirect(vm.get_absolute_url())
    from intelligence.explainer import explain

    facts = _decision_facts(vm, _vm_stats(vm))
    try:
        result = explain("decision", facts, workspace=vm.host.workspace, user=request.user)
    except Exception:  # noqa: BLE001
        logger.exception("Explaining VM %s failed", vm.pk)
        messages.error(request, "The explanation could not be produced right now. Please try again.")
        return redirect(vm.get_absolute_url())
    request.session[_explain_session_key(vm.pk)] = {
        "text": result.text,
        "route": result.route,
        "verified": bool(result.verified),
        "model": result.model_name or "",
    }
    messages.success(request, "Explanation ready. Every number in it was checked against this VM's data.")
    return redirect(vm.get_absolute_url() + "#explanation")


# ---------------------------------------------------------------------------
# Alerts
# ---------------------------------------------------------------------------


def alert_list(request):
    workspace = get_current_workspace(request)
    form = AlertFilterForm(request.GET or None, workspace=workspace)
    alerts = Alert.objects.filter(host__workspace=workspace).select_related("host", "vm")
    include_resolved = False
    if form.is_valid():
        data = form.cleaned_data
        if data.get("q"):
            alerts = alerts.filter(message__icontains=data["q"])
        if data.get("severity"):
            alerts = alerts.filter(severity=data["severity"])
        if data.get("kind"):
            alerts = alerts.filter(kind=data["kind"])
        if data.get("host"):
            alerts = alerts.filter(host=data["host"])
        include_resolved = bool(data.get("include_resolved"))
    if not include_resolved:
        alerts = alerts.filter(resolved=False)
    counts = Alert.objects.filter(host__workspace=workspace, resolved=False).aggregate(
        open=Count("id"),
        critical=Count("id", filter=Q(severity=Alert.Severity.CRITICAL)),
        warning=Count("id", filter=Q(severity=Alert.Severity.WARNING)),
    )
    paginator = Paginator(alerts, 25)
    page = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    return render(
        request,
        "fleet/alert_list.html",
        {"form": form, "page_obj": page, "alerts": page.object_list, "counts": counts,
         "querystring": params.urlencode()},
    )


@require_POST
def alert_resolve(request, pk):
    require_editor(request)
    workspace = get_current_workspace(request)
    alert = get_object_or_404(Alert, pk=pk, host__workspace=workspace)
    if not alert.resolved:
        alert.resolved = True
        alert.save(update_fields=["resolved"])
        messages.success(request, "Alert marked as resolved.")
    next_url = request.POST.get("next", "")
    if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()},
                                                    require_https=request.is_secure()):
        return redirect(next_url)
    return redirect("fleet:alert_list")


# ---------------------------------------------------------------------------
# Agent script
# ---------------------------------------------------------------------------


def agent_script(request):
    path = Path(settings.BASE_DIR) / "agent" / "memoryos_agent.py"
    try:
        body = path.read_text(encoding="utf-8")
    except OSError:
        raise Http404("The agent script is not installed on this server.")
    response = HttpResponse(body, content_type="text/x-python; charset=utf-8")
    response["Content-Disposition"] = 'inline; filename="memoryos_agent.py"'
    return response
