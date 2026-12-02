"""Fleet pages: overview, hosts, microVMs, agent keys, and alerts. Every query is workspace scoped."""

import logging
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.core.paginator import Paginator
from django.db.models import Count, F, IntegerField, Max, OuterRef, Q, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views import View
from django.views.decorators.http import require_POST
from django.views.generic import DetailView, ListView

from accounts.workspace import WorkspaceMixin, get_current_workspace, require_editor
from common.ratelimit import ai_allowed, simulation_allowed
from engine.catalog import SCENARIOS, WORKLOAD_FAMILIES
from engine.forecasting import HORIZON

from .demo import DEMO_HOST_NAMES, HOST_RESERVED_MIB, create_demo_fleet
from .forms import ADVANCE_CHOICES, AlertFilterForm, HostCreateForm
from .models import (
    STALE_VM_TICKS,
    AgentKey,
    Alert,
    ControllerDecision,
    Host,
    HostSample,
    MicroVM,
    VMSample,
    reporting_vm_q,
)
from .twin_service import SQUEEZE_FREE_MIB, TwinError, active_policy_for, advance_host

logger = logging.getLogger(__name__)

NEW_KEY_SESSION = "fleet_new_agent_key"
LAST_HOUR_TICKS = 360
TICK_MINUTES = 10 / 60

# An agent host silent for longer than this is left off the overview and out of the default alert list.
# Digital twins never "report": they move only when someone advances them, so they always count.
STALE_HOST_AFTER = timedelta(days=1)

# Host.platform values the pages know. A host without the field, or with an unknown value, reads as Firecracker.
PLATFORM_FIRECRACKER = "firecracker"
PLATFORM_CONTAINERS = "containers"
PLATFORM_SIMULATED = "simulated"

# Short labels that depend on what a host's limit is. Firecracker (and the twin, which models it) uses balloons;
# containers use cgroup v2 memory.high, where a lower limit takes page cache and headroom, not freed host RAM,
# so their labels never say "held by balloons" or "reclaimed".
PLATFORM_LABELS = {
    PLATFORM_FIRECRACKER: {
        "taken_back": "Held by balloons",
        "kpi_taken_back": "Memory taken back by balloons",
        "taken_back_vm": "Held by balloon",
        "taken_back_col": "Ballooned",
        "taken_back_share": "Share ballooned",
        "taken_back_aria": "Share of allocation held by balloons",
        "taken_back_note": "Allocation minus limits. On a lazily-backed host such as Firecracker, only memory the "
        "guest had touched frees host RAM.",
        "limits": "Committed limits",
        "limit_vm": "Current limit",
        "backed": "Host memory backing VMs",
        "backed_note": "Firecracker process RSS: what the host really spends on these VMs.",
        "backed_col": "Backed",
        "backed_col_title": "Host memory backing this VM: Firecracker process RSS",
        "backed_vm": "Backed by host",
        "unbacked": "Allocated but not backed",
        "unbacked_note": "Allocation the host is not spending right now: pages a guest never touched or a balloon "
        "already freed. Reclaiming it again saves the host nothing.",
        "actuator": "resizing balloons",
        "inflate": "Inflate",
        "deflate": "Deflate",
    },
    PLATFORM_CONTAINERS: {
        "taken_back": "Limits lowered by",
        "kpi_taken_back": "Container limits lowered by",
        "taken_back_vm": "Limit lowered by",
        "taken_back_col": "Below allocation",
        "taken_back_share": "Share below allocation",
        "taken_back_aria": "Share of allocation below the memory.high limit",
        "taken_back_note": "Allocation minus limits (memory.high). On containers this is headroom and page cache the "
        "programs did not need, not host memory set free.",
        "limits": "Limits (memory.high)",
        "limit_vm": "Limit (memory.high)",
        "backed": "Container memory in use",
        "backed_note": "Container memory in use (memory.current), summed over the containers. It counts page cache.",
        "backed_col": "In use",
        "backed_col_title": "Container memory in use (memory.current)",
        "backed_vm": "Container memory in use",
        "unbacked": "Allocated but not in use",
        "unbacked_note": "Allocation the containers are not using right now (allocation minus memory.current). "
        "Containers never hold their whole allocation, so this is headroom, not memory a limit set free.",
        "actuator": "setting memory.high limits",
        "inflate": "Lower limit",
        "deflate": "Raise limit",
    },
}
# Labels for a page that mixes platforms: plain words that are true for every kind of limit.
MIXED_LABELS = dict(
    PLATFORM_LABELS[PLATFORM_FIRECRACKER],
    taken_back="Limits below allocation",
    kpi_taken_back="Limits below allocation",
    taken_back_col="Below allocation",
    taken_back_share="Share below allocation",
    taken_back_aria="Share of allocation below the current limit",
    taken_back_note="Allocation minus current limits, over every host. On Firecracker only memory a guest had "
    "touched frees host RAM; on containers it is headroom and page cache.",
)


def host_platform(host):
    """The host's platform, 'firecracker' when the field is missing or empty."""
    value = getattr(host, "platform", "") or PLATFORM_FIRECRACKER
    return value if isinstance(value, str) else PLATFORM_FIRECRACKER


def is_simulated_agent(host):
    """An agent host fed by `memoryos_agent.py --simulate`: real agent, made-up VMs."""
    return host.source == Host.Source.AGENT and host_platform(host) == PLATFORM_SIMULATED


def platform_labels(host):
    return PLATFORM_LABELS.get(host_platform(host), PLATFORM_LABELS[PLATFORM_FIRECRACKER])


def labels_for_hosts(hosts):
    """One label set for a page that lists many hosts."""
    platforms = {PLATFORM_CONTAINERS if host_platform(h) == PLATFORM_CONTAINERS else PLATFORM_FIRECRACKER
                 for h in hosts}
    if platforms == {PLATFORM_CONTAINERS}:
        return PLATFORM_LABELS[PLATFORM_CONTAINERS]
    if PLATFORM_CONTAINERS in platforms:
        return MIXED_LABELS
    return PLATFORM_LABELS[PLATFORM_FIRECRACKER]


def host_is_stale(host, now=None):
    """An agent host that has not reported for STALE_HOST_AFTER (or never reported). Twins are never stale."""
    if host.source != Host.Source.AGENT:
        return False
    if host.last_seen_at is None:
        return True
    return host.last_seen_at < (now or timezone.now()) - STALE_HOST_AFTER


def fresh_alert_q(now=None):
    """Alerts on hosts that still count: digital twins, and agent hosts that reported within STALE_HOST_AFTER."""
    cutoff = (now or timezone.now()) - STALE_HOST_AFTER
    return ~Q(host__source=Host.Source.AGENT) | Q(host__last_seen_at__gte=cutoff)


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
    """Host totals over the VMs that count as present (agent VMs that stopped reporting are left out)."""
    live = reporting_vm_q("vms__")
    return queryset.annotate(
        vm_count=Count("vms", filter=live, distinct=True),
        allocated_mib=Coalesce(Sum("vms__allocated_mib", filter=live), Value(0)),
        limit_mib=Coalesce(Sum("vms__current_limit_mib", filter=live), Value(0)),
    ).annotate(reclaimed_mib=F("allocated_mib") - F("limit_mib"))


# Alerts the overview counts as out-of-memory trouble: kills, and guests that stalled to avoid one.
OOM_ALERT_KINDS = (Alert.Kind.OOM, Alert.Kind.EMERGENCY_DEFLATE)


def _with_recent_activity(queryset):
    """Annotate last-hour squeezes, sample count, OOM alerts and the latest pressure, one query for every host."""
    recent = HostSample.objects.filter(host=OuterRef("pk"), tick__gte=OuterRef("sim_tick") - LAST_HOUR_TICKS)
    squeezed = recent.order_by().values("host").annotate(total=Sum("squeezed_vms")).values("total")[:1]
    samples = recent.order_by().values("host").annotate(total=Count("id")).values("total")[:1]
    ooms = (
        Alert.objects.filter(host=OuterRef("pk"), kind__in=OOM_ALERT_KINDS, tick__gte=OuterRef("sim_tick") - LAST_HOUR_TICKS)
        .order_by()
        .values("host")
        .annotate(total=Count("id"))
        .values("total")[:1]
    )
    kills = (
        Alert.objects.filter(host=OuterRef("pk"), kind=Alert.Kind.OOM, tick__gte=OuterRef("sim_tick") - LAST_HOUR_TICKS)
        .order_by()
        .values("host")
        .annotate(total=Count("id"))
        .values("total")[:1]
    )
    latest_psi = HostSample.objects.filter(host=OuterRef("pk")).order_by("-tick").values("psi_some_avg10")[:1]
    return queryset.annotate(
        squeezed_recent=Coalesce(Subquery(squeezed, output_field=IntegerField()), Value(0)),
        samples_recent=Coalesce(Subquery(samples, output_field=IntegerField()), Value(0)),
        oom_recent=Coalesce(Subquery(ooms, output_field=IntegerField()), Value(0)),
        oom_kills_recent=Coalesce(Subquery(kills, output_field=IntegerField()), Value(0)),
        latest_psi=Subquery(latest_psi),
    )


def _latest_reported(field, vm, since_tick):
    """
    Newest non-empty VMSample `field` (backed_mib or available_mib) a VM's agent
    reported from `since_tick` on (its current guest), as a values() queryset.
    """
    return (
        VMSample.objects.filter(vm=vm, tick__gte=since_tick, **{f"{field}__isnull": False})
        .order_by("-tick")
        .values(field)[:1]
    )


def _decorate_host(host):
    host.allocated_gib = gib(host.allocated_mib)
    host.limit_gib = gib(host.limit_mib)
    host.reclaimed_gib = gib(host.reclaimed_mib)
    host.reclaimed_pct = round(100.0 * host.reclaimed_mib / host.allocated_mib, 1) if host.allocated_mib else 0.0
    host.scenario_label = SCENARIOS.get(host.scenario, "Real workloads")
    host.platform_name = host_platform(host)
    host.is_containers = host.platform_name == PLATFORM_CONTAINERS
    # An agent run with --simulate reports platform "simulated": its VMs are made up, not real.
    host.is_simulated_agent = is_simulated_agent(host)
    host.labels = platform_labels(host)
    host.is_stale = host_is_stale(host)
    return host


def minutes_title(simulated):
    return "Simulated minutes" if simulated else "Minutes"


def _line_spec(url, *, y_field, y_title, color_title, height=260, property_name="rows", domain=None,
               x_title="Simulated minutes"):
    color = {"field": "series", "type": "nominal", "title": color_title}
    if domain:
        color["scale"] = {"domain": domain}
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "height": height,
        "data": {"url": url, "format": {"type": "json", "property": property_name}},
        "mark": {"type": "line", "interpolate": "monotone"},
        "encoding": {
            "x": {"field": "minute", "type": "quantitative", "title": x_title},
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
    # controller_state can be megabytes per host; list pages never read it, so it is never loaded here.
    hosts = list(
        _with_recent_activity(_with_totals(Host.objects.filter(workspace=workspace).defer("controller_state")))
        .order_by("name")
    )
    if not hosts:
        return render(request, "fleet/dashboard.html", {"hosts": [], "empty": True})

    from policies.models import Policy
    from policies.services import active_policies_by_host

    active_policies = list(
        Policy.objects.filter(workspace=workspace, status=Policy.Status.ACTIVE)
        .select_related("host")
        .defer("host__controller_state")
    )
    in_force = active_policies_by_host(workspace, hosts)
    for host in hosts:
        _decorate_host(host)
        host.pressure = host.latest_psi
        host.pressure_class, host.pressure_label = pressure_badge(host.pressure)
        host.policy = in_force.get(host.pk)
    # Agent hosts that stopped reporting a day ago or more are listed by name only, below the cards,
    # and left out of every KPI: their "last hour" is their own last hour, which may be days old.
    current_hosts = [h for h in hosts if not h.is_stale]
    quiet_hosts = [h for h in hosts if h.is_stale]
    total_alloc = sum(h.allocated_mib for h in current_hosts)
    total_reclaimed = sum(h.reclaimed_mib for h in current_hosts)
    vm_total = sum(h.vm_count for h in current_hosts)
    squeezed_recent = sum(h.squeezed_recent for h in current_hosts)
    vm_intervals_recent = sum(h.samples_recent * h.vm_count for h in current_hosts)
    oom_recent = sum(h.oom_recent for h in current_hosts)
    oom_kills_recent = sum(h.oom_kills_recent for h in current_hosts)
    labels = labels_for_hosts(hosts)
    all_twins = all(h.source == Host.Source.SIMULATED for h in hosts)
    any_twin = any(h.source == Host.Source.SIMULATED for h in hosts)

    summary_url = reverse("fleet_api:fleet_summary")
    reclaim_spec = {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "height": 260,
        "data": {"url": summary_url, "format": {"type": "json", "property": "rows"}},
        "mark": {"type": "area", "interpolate": "monotone", "line": True},
        "encoding": {
            "x": {"field": "minute", "type": "quantitative",
                  "title": "Simulated minutes" if all_twins else "Minutes (simulated for digital twins)"},
            "y": {"field": "reclaimed_gib", "type": "quantitative", "title": f"{labels['taken_back']} (GiB)",
                  "stack": "zero"},
            "color": {"field": "host", "type": "nominal", "title": "Host"},
            "tooltip": [
                {"field": "host", "title": "Host"},
                {"field": "minute", "title": "Minute", "format": ".1f"},
                {"field": "reclaimed_gib", "title": f"{labels['taken_back']} (GiB)", "format": ".2f"},
                {"field": "used_gib", "title": "Used GiB", "format": ".2f"},
            ],
        },
    }
    primary = active_policies[0] if active_policies else None
    primary_risk_pct = round(primary.risk_budget * 100, 2) if primary else None
    squeeze_rate_pct = round(100.0 * squeezed_recent / vm_intervals_recent, 2) if vm_intervals_recent else 0.0
    # Running short now and then is what a risk budget allows; the card turns red above the budget (with no
    # policy, any shortfall is over budget) or on an OOM kill, and amber on a near miss (an emergency deflate).
    if oom_kills_recent or (squeezed_recent and (primary_risk_pct is None or squeeze_rate_pct > primary_risk_pct)):
        squeeze_state = "over"
    elif oom_recent:
        squeeze_state = "near_miss"
    else:
        squeeze_state = "within"

    open_alerts = Alert.objects.filter(host__workspace=workspace, resolved=False)
    fresh = fresh_alert_q()
    alert_counts = open_alerts.aggregate(total=Count("id"), current=Count("id", filter=fresh))
    alerts = (
        open_alerts.filter(fresh)
        .select_related("host", "vm")
        .defer("host__controller_state")[:6]
    )
    context = {
        "empty": False,
        "hosts": current_hosts,
        "quiet_hosts": quiet_hosts,
        "host_count": len(current_hosts),
        "all_twins": all_twins,
        "any_twin": any_twin,
        "labels": labels,
        "kpi": {
            "reclaimed_gib": gib(total_reclaimed),
            "reclaimed_pct": round(100.0 * total_reclaimed / total_alloc, 1) if total_alloc else 0.0,
            "allocated_gib": gib(total_alloc),
            "vm_total": vm_total,
            "squeezed_recent": squeezed_recent,
            "vm_intervals_recent": vm_intervals_recent,
            "squeeze_rate_pct": squeeze_rate_pct,
            "squeeze_state": squeeze_state,
            "oom_recent": oom_recent,
            "oom_kills_recent": oom_kills_recent,
        },
        "active_policies": active_policies,
        "primary_policy": primary,
        "primary_risk_pct": primary_risk_pct,
        "reclaim_spec": reclaim_spec,
        "alerts": alerts,
        "alerts_open": alert_counts["total"],
        "alerts_hidden": alert_counts["total"] - alert_counts["current"],
    }
    return render(request, "fleet/dashboard.html", context)


def _host_room(workspace):
    """How many more hosts this workspace may create."""
    cap = int(getattr(settings, "MEMORYOS_MAX_HOSTS_PER_WORKSPACE", 50))
    return cap - Host.objects.filter(workspace=workspace).count()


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
    if _host_room(workspace) < len(DEMO_HOST_NAMES):
        messages.error(request, "This workspace has reached its host limit, so the demo fleet cannot be added.")
        return redirect("fleet:dashboard")
    allowed, retry_after = simulation_allowed(request, workspace)
    if not allowed:
        messages.error(request, f"Too many simulations right now. Try again in {retry_after} seconds.")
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
        return _with_totals(self.scope(Host.objects.defer("controller_state"))).order_by("name")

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
        context["labels"] = labels_for_hosts(context["hosts"])
        context["quiet_count"] = sum(1 for h in context["hosts"] if h.is_stale)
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

                allowed, retry_after = simulation_allowed(request, workspace)
                if not allowed:
                    messages.error(request, f"Too many simulations right now. Try again in {retry_after} seconds.")
                    return render(request, "fleet/host_form.html", {"form": form}, status=429)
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
        return _with_totals(self.scope(Host.objects.defer("controller_state")))

    def get_context_data(self, **kwargs):
        from intelligence.forecasting_service import forecaster_label

        context = super().get_context_data(**kwargs)
        host = _decorate_host(self.object)
        latest = host.samples.order_by("-tick").first()
        host.pressure = latest.psi_some_avg10 if latest else None
        pressure_class, pressure_label = pressure_badge(host.pressure)
        vms = list(
            host.vms.filter(reporting_vm_q())
            .annotate(
                last_squeeze=Max("samples__tick", filter=Q(samples__squeezed=True)),
                backed_mib=Subquery(_latest_reported("backed_mib", OuterRef("pk"), OuterRef("history_start_tick"))),
                available_mib=Subquery(
                    _latest_reported("available_mib", OuterRef("pk"), OuterRef("history_start_tick"))
                ),
            )
            .order_by("sim_index", "vm_id")
        )
        stopped_vms = host.vms.count() - len(vms)
        for vm in vms:
            vm.reclaimed = vm.allocated_mib - vm.current_limit_mib
            vm.limit_pct = round(100.0 * vm.current_limit_mib / vm.allocated_mib, 1) if vm.allocated_mib else 100.0
            vm.workload_label = WORKLOAD_FAMILIES.get(vm.workload, vm.workload)
            vm.low_free = vm.available_mib is not None and vm.available_mib < SQUEEZE_FREE_MIB
        backed_vms = [vm for vm in vms if vm.backed_mib is not None]
        backed_mib = sum(vm.backed_mib for vm in backed_vms)
        # Allocation the host is not spending: what a guest never touched, or what a balloon already freed.
        unbacked_mib = sum(max(0, vm.allocated_mib - vm.backed_mib) for vm in backed_vms)
        series_url = reverse("fleet_api:host_timeseries", args=[host.pk])
        is_twin = host.source == Host.Source.SIMULATED
        x_title = minutes_title(is_twin)
        memory_spec = _line_spec(
            series_url, y_field="gib", y_title="GiB", color_title="Series",
            domain=["Allocated", "Committed limits", "Used by guests"], x_title=x_title,
        )
        squeeze_spec = {
            "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
            "height": 120,
            "data": {"url": series_url, "format": {"type": "json", "property": "meta.squeezed"}},
            "mark": {"type": "bar", "color": "#e5484d"},
            "encoding": {
                "x": {"field": "minute", "type": "quantitative", "title": x_title},
                # A count of VMs: whole-number ticks only.
                "y": {"field": "squeezed_vms", "type": "quantitative", "title": "Squeezed VMs",
                      "axis": {"tickMinStep": 1, "format": "d"}},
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
                "show_backed": bool(backed_vms),
                "backed_vm_count": len(backed_vms),
                "backed_gib": gib(backed_mib),
                "unbacked_gib": gib(unbacked_mib),
                "show_available": any(vm.available_mib is not None for vm in vms),
                "guest_free_floor_mib": SQUEEZE_FREE_MIB,
                "policy": policy,
                "controller_label": _controller_label(policy, forecaster_label),
                "stopped_vms": stopped_vms,
                "stale_vm_minutes": round(STALE_VM_TICKS * TICK_MINUTES),
                "memory_spec": memory_spec,
                "squeeze_spec": squeeze_spec,
                "decisions": ControllerDecision.objects.filter(vm__host=host).select_related("vm")[:12],
                "alerts": host.alerts.filter(resolved=False).select_related("vm")[:8],
                "advance_choices": list(ADVANCE_CHOICES.items()),
                "is_twin": is_twin,
                "simulated_minutes": round(host.sim_tick * TICK_MINUTES),
                "labels": host.labels,
            }
        )
        if host.source == Host.Source.AGENT:
            context["agent_script_url"] = self.request.build_absolute_uri(reverse("fleet:agent_script"))
            context["containers_script_url"] = self.request.build_absolute_uri(
                reverse("fleet:agent_containers_script")
            )
            context["console_url"] = self.request.build_absolute_uri("/").rstrip("/")
        return context


def _controller_label(policy, forecaster_label):
    if policy is None:
        return "Static allocation"
    if policy.adaptive_enabled:
        return forecaster_label()
    return f"{forecaster_label()}, split conformal calibration (not adaptive)"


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
    allowed, retry_after = simulation_allowed(request, workspace)
    if not allowed:
        messages.error(request, f"Too many simulations right now. Try again in {retry_after} seconds.")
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
        f"held by balloons now, {summary['squeezed_intervals']} squeezed VM intervals, "
        f"{summary['oom_kills']} OOM kills, {summary.get('emergency_deflates', 0)} emergency deflates (guests that "
        f"pulled memory back to avoid an OOM kill), {summary['decisions']} controller decisions.",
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
    return get_object_or_404(
        MicroVM.objects.select_related("host").defer("host__controller_state"), pk=pk, host__workspace=workspace
    )


def forecast_misses(samples, horizon=HORIZON):
    """
    (misses, checks) for bounds stored on (tick, demand_mib, forecast_upper_mib) rows.

    The bound saved on the row for tick t was issued at t and covers ticks
    t+1 .. t+horizon, the way the controller scores it: a miss is the peak
    working set over that window going above the bound. A bound is checked
    only when every tick of its window was recorded.
    """
    demand = {tick: value for tick, value, _upper in samples}
    misses = checks = 0
    for tick, _value, upper in samples:
        if upper is None:
            continue
        window = [demand.get(tick + step) for step in range(1, horizon + 1)]
        if any(value is None for value in window):
            continue
        checks += 1
        if max(window) > upper:
            misses += 1
    return misses, checks


def _vm_stats(vm):
    host = vm.host
    since = max(0, host.sim_tick - RECENT_VM_TICKS)
    recent = VMSample.objects.filter(vm=vm, tick__gte=since)
    agg = recent.aggregate(total=Count("id"), squeezed=Count("id", filter=Q(squeezed=True)))
    misses, checks = forecast_misses(list(recent.values_list("tick", "demand_mib", "forecast_upper_mib")))
    latest_decision = vm.decisions.filter(risk_level__isnull=False).order_by("-tick", "-id").first()
    return {
        "window_ticks": agg["total"],
        "squeezed": agg["squeezed"],
        "squeeze_rate_pct": round(100.0 * agg["squeezed"] / agg["total"], 2) if agg["total"] else 0.0,
        "forecast_checks": checks,
        "miss_rate_pct": round(100.0 * misses / checks, 2) if checks else None,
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
        return (
            MicroVM.objects.select_related("host")
            .defer("host__controller_state")
            .filter(host__workspace=self.workspace)
        )

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        vm = self.object
        stats = _vm_stats(vm)
        is_twin = vm.host.source == Host.Source.SIMULATED
        url = reverse("fleet_api:vm_timeseries", args=[vm.pk])
        chart_spec = {
            "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
            "height": 280,
            "layer": [
                {
                    "data": {"url": url, "format": {"type": "json", "property": "rows"}},
                    "mark": {"type": "line", "interpolate": "step-after"},
                    "encoding": {
                        "x": {"field": "minute", "type": "quantitative", "title": minutes_title(is_twin)},
                        "y": {"field": "mib", "type": "quantitative", "title": "MiB"},
                        "color": {
                            "field": "series", "type": "nominal", "title": "Series",
                            "scale": {"domain": ["Working set", "Limit", "Forecast bound"]},
                        },
                        # Same field and title as color, so Vega-Lite merges them into one legend
                        # that shows both the color and the dash of each series.
                        "strokeDash": {
                            "field": "series", "type": "nominal", "title": "Series",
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
        backed = (
            VMSample.objects.filter(vm=vm, tick__gte=vm.history_start_tick, backed_mib__isnull=False)
            .order_by("-tick")
            .values_list("tick", "backed_mib")
            .first()
        )
        available = (
            VMSample.objects.filter(vm=vm, tick__gte=vm.history_start_tick, available_mib__isnull=False)
            .order_by("-tick")
            .values_list("tick", "available_mib")
            .first()
        )
        context.update(
            {
                "host": vm.host,
                "backed_tick": backed[0] if backed else None,
                "backed_mib": backed[1] if backed else None,
                "available_tick": available[0] if available else None,
                "available_mib": available[1] if available else None,
                "available_low": bool(available) and available[1] < SQUEEZE_FREE_MIB,
                "guest_free_floor_mib": SQUEEZE_FREE_MIB,
                "stats": stats,
                "reclaimed": vm.allocated_mib - vm.current_limit_mib,
                "limit_pct": round(100.0 * vm.current_limit_mib / vm.allocated_mib, 1) if vm.allocated_mib else 100.0,
                "workload_label": WORKLOAD_FAMILIES.get(vm.workload, vm.workload),
                "chart_spec": chart_spec,
                "decisions": vm.decisions.select_related("policy").order_by("-tick", "-id")[:30],
                "explanation": self.request.session.get(_explain_session_key(vm.pk)),
                "is_twin": is_twin,
                "labels": platform_labels(vm.host),
                "is_containers": host_platform(vm.host) == PLATFORM_CONTAINERS,
                "is_simulated_agent": is_simulated_agent(vm.host),
            }
        )
        return context


@require_POST
def vm_explain(request, pk):
    # Any member may ask for an explanation: it reads data and changes nothing in the workspace.
    vm = _vm_for_request(request, pk)
    allowed, _retry_after = ai_allowed(request, vm.host.workspace)
    if not allowed:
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
    """
    Open alerts from hosts that still count (digital twins, and agent hosts that reported within a day), by default.
    ?all=1 shows every alert: resolved ones and those from hosts that went quiet too.
    """
    workspace = get_current_workspace(request)
    form = AlertFilterForm(request.GET or None, workspace=workspace)
    # The host filter lists every host; it never needs the controller state.
    form.fields["host"].queryset = form.fields["host"].queryset.defer("controller_state")
    show_all = request.GET.get("all") == "1"
    base = Alert.objects.filter(host__workspace=workspace)
    alerts = base.select_related("host", "vm").defer("host__controller_state")
    include_resolved = show_all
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
        include_resolved = include_resolved or bool(data.get("include_resolved"))
    if not include_resolved:
        alerts = alerts.filter(resolved=False)
    fresh = fresh_alert_q()
    if not show_all:
        alerts = alerts.filter(fresh)
    # The cards count what the default view shows: open alerts from hosts that still report.
    open_q = Q(resolved=False)
    counts = base.aggregate(
        open=Count("id", filter=open_q & fresh),
        critical=Count("id", filter=open_q & fresh & Q(severity=Alert.Severity.CRITICAL)),
        warning=Count("id", filter=open_q & fresh & Q(severity=Alert.Severity.WARNING)),
        quiet=Count("id", filter=open_q & ~fresh),
        resolved=Count("id", filter=Q(resolved=True)),
    )
    paginator = Paginator(alerts, 25)
    page = paginator.get_page(request.GET.get("page"))
    params = request.GET.copy()
    params.pop("page", None)
    toggle = request.GET.copy()
    toggle.pop("page", None)
    if show_all:
        toggle.pop("all", None)
    else:
        toggle["all"] = "1"
    filter_keys = ("q", "severity", "kind", "host", "include_resolved")
    return render(
        request,
        "fleet/alert_list.html",
        {"form": form, "page_obj": page, "alerts": page.object_list, "counts": counts,
         "querystring": params.urlencode(),
         "toggle_querystring": toggle.urlencode(),
         "show_all": show_all,
         "include_resolved": include_resolved,
         "quiet_days": STALE_HOST_AFTER.days,
         "filtered": any(request.GET.get(key) for key in filter_keys)},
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


def _agent_file(filename):
    path = Path(settings.BASE_DIR) / "agent" / filename
    try:
        body = path.read_text(encoding="utf-8")
    except OSError:
        raise Http404("The agent script is not installed on this server.")
    response = HttpResponse(body, content_type="text/x-python; charset=utf-8")
    response["Content-Disposition"] = f'inline; filename="{filename}"'
    return response


def agent_script(request):
    return _agent_file("memoryos_agent.py")


def agent_containers_script(request):
    """The containers backend; it must sit next to memoryos_agent.py on a containers host."""
    return _agent_file("memoryos_containers.py")
