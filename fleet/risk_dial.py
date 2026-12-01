"""The risk dial: what each risk budget would have bought on a host's own traffic.

For one host, replay its recorded demand (the same window certification uses)
under MemoryOS at several risk budgets, next to the reactive balloon and free
page reporting, and report memory reclaimed against latency cost. Operators see
the trade-off on their own data before they pick a policy.
"""

import math

from django.core.cache import cache
from django.http import JsonResponse
from django.urls import reverse
from django.views.decorators.http import require_GET

from accounts.workspace import get_current_workspace
from common.api_auth import api_login_required, json_error
from common.ratelimit import hit, rate_limited_response
from engine.metrics import run_comparison
from engine.strategies import build_strategy
from engine.types import HostConfig
from engine.workloads import demand_matrix
from intelligence.forecasting_service import get_forecaster

from .models import Host

RISK_BUDGETS = (0.005, 0.01, 0.02, 0.05, 0.10)
REPLAY_TICKS = 720
MIN_TICKS = 60
DEFAULT_LATENCY_BUDGET_PCT = 5.0
CACHE_SECONDS = 600
RATE_LIMIT = (30, 60)  # replays are CPU heavy: 30 per user per minute

BASELINES = {
    "reactive_balloon": "Reactive balloon",
    "free_page_reporting": "Free page reporting",
}


class RiskDialError(Exception):
    """A plain-language reason the dial cannot run for this host."""


def _number(value, digits=2):
    value = float(value)
    return round(value, digits) if math.isfinite(value) else 0.0


def _policy_settings(host):
    from policies.services import active_policy_for

    policy = active_policy_for(host)
    if policy is None:
        return None, {"headroom_pct": 10.0}, DEFAULT_LATENCY_BUDGET_PCT
    params = policy.to_engine_params()
    params.pop("risk_budget", None)
    return policy, params, float(policy.latency_budget_pct)


def _demand(host, vms, specs):
    from policies.certification import recorded_demand

    demand = recorded_demand(host, vms, REPLAY_TICKS)
    if demand.shape[0] >= MIN_TICKS:
        return demand, "telemetry"
    if host.source == Host.Source.SIMULATED:
        return demand_matrix(specs, REPLAY_TICKS, host.sim_seed, start_tick=0, scenario=host.scenario or None), "twin"
    raise RiskDialError(f"Not enough telemetry yet: need {MIN_TICKS} intervals, have {demand.shape[0]}.")


def risk_dial(host, budgets=RISK_BUDGETS):
    """Rows of reclaim versus latency cost per risk budget, plus reference baselines. Cached."""
    from policies.certification import host_vms, specs_for

    vms = host_vms(host)
    if not vms:
        raise RiskDialError(f"Host {host.name} has no microVMs yet.")
    policy, params, latency_budget = _policy_settings(host)
    key = f"riskdial:{host.pk}:{host.sim_tick}:{len(vms)}:{policy.pk if policy else 0}:{policy.updated_at.timestamp() if policy else 0}"
    cached = cache.get(key)
    if cached is not None:
        return cached

    specs = specs_for(vms)
    demand, source = _demand(host, vms, specs)
    forecaster = get_forecaster()
    strategies = {"static": build_strategy("static")}
    for name in BASELINES:
        strategies[name] = build_strategy(name)
    for budget in budgets:
        strategies[f"memoryos@{budget}"] = build_strategy("memoryos", forecaster=forecaster, risk_budget=budget, **params)

    results = run_comparison(
        specs,
        demand,
        HostConfig(capacity_mib=host.usable_memory_mib),
        strategies,
        latency_budget_pct=latency_budget,
        rng_seed=int(host.sim_seed),
    )

    current_budget = float(policy.risk_budget) if policy else None
    rows = []
    for key_name, summary in results.items():
        if key_name == "static":
            continue
        is_memoryos = key_name.startswith("memoryos@")
        budget = float(key_name.split("@", 1)[1]) if is_memoryos else None
        miss = summary.get("forecast_miss_rate")
        rows.append(
            {
                "label": "MemoryOS" if is_memoryos else BASELINES[key_name],
                "kind": "memoryos" if is_memoryos else "baseline",
                "risk_budget_pct": _number(budget * 100, 3) if budget is not None else None,
                "reclaimed_gib": _number(summary["mean_reclaimed_mib"] / 1024),
                "density_gain_pct": _number(summary["density_gain_pct"], 1),
                "p99_inflation_pct": _number(summary["p99_inflation_pct"]),
                "squeeze_rate_pct": _number(summary["squeeze_rate"] * 100, 3),
                "emergency_deflates": int(summary.get("emergency_deflates", 0)),
                "miss_rate_pct": _number(miss * 100, 3) if miss is not None else None,
                "slo_met": bool(summary["slo_met"]),
                "current": bool(is_memoryos and current_budget is not None and abs(budget - current_budget) < 1e-9),
            }
        )
    payload = {
        "rows": rows,
        "meta": {
            "host": host.name,
            "replay_ticks": int(demand.shape[0]),
            "replay_minutes": int(demand.shape[0]) * 10 // 60,
            "demand_source": source,
            "latency_budget_pct": latency_budget,
            "policy": policy.name if policy else None,
            "simulated": True,
        },
    }
    cache.set(key, payload, CACHE_SECONDS)
    return payload


def chart_specs(host, latency_budget_pct=DEFAULT_LATENCY_BUDGET_PCT):
    """Two Vega-Lite specs that load the dial from its JSON endpoint."""
    data = {"url": reverse("fleet_api:host_risk_dial", args=[host.pk]), "format": {"type": "json", "property": "rows"}}
    x = {
        "field": "risk_budget_pct",
        "type": "quantitative",
        "scale": {"type": "log"},
        "axis": {"values": [0.5, 1, 2, 5, 10]},
        "title": "Risk budget (% of intervals a VM may run short)",
    }
    color = {"field": "label", "type": "nominal", "title": None}
    tooltip = [
        {"field": "label", "title": "Strategy"},
        {"field": "risk_budget_pct", "title": "Risk budget %"},
        {"field": "reclaimed_gib", "title": "Reclaimed GiB (simulated)"},
        {"field": "p99_inflation_pct", "title": "p99 inflation %"},
        {"field": "squeeze_rate_pct", "title": "Squeeze rate %"},
        {"field": "emergency_deflates", "title": "Emergency deflates"},
        {"field": "miss_rate_pct", "title": "Forecast miss rate %"},
    ]

    def spec(field, title, extra_layers=()):
        return {
            "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
            "data": data,
            "height": 240,
            "layer": [
                {
                    "transform": [{"filter": "datum.kind == 'memoryos'"}],
                    "mark": {"type": "line", "point": {"size": 70}},
                    "encoding": {"x": x, "y": {"field": field, "type": "quantitative", "title": title}, "color": color, "tooltip": tooltip},
                },
                {
                    "transform": [{"filter": "datum.kind == 'baseline'"}],
                    "mark": {"type": "rule", "strokeDash": [5, 4], "strokeWidth": 2},
                    "encoding": {"y": {"field": field, "type": "quantitative"}, "color": color, "tooltip": tooltip},
                },
                *extra_layers,
            ],
        }

    budget_rule = {
        "data": {"values": [{"budget": latency_budget_pct, "label": f"Latency budget {latency_budget_pct:g}%"}]},
        "mark": {"type": "rule", "color": "#c0352b", "strokeWidth": 1.5},
        "encoding": {"y": {"field": "budget", "type": "quantitative"}, "tooltip": [{"field": "label"}]},
    }
    return {
        "reclaim": spec("reclaimed_gib", "Simulated memory reclaimed (GiB)"),
        "latency": spec("p99_inflation_pct", "p99 latency increase (%)", extra_layers=(budget_rule,)),
    }


@require_GET
@api_login_required
def risk_dial_api(request, pk):
    """GET /api/v1/hosts/<pk>/risk-dial/: replay rows for the risk dial charts."""
    workspace = get_current_workspace(request)
    host = Host.objects.filter(pk=pk, workspace=workspace).first()
    if host is None:
        return json_error(404, "not_found", "No host with that id in your workspace.")
    allowed, retry_after = hit(f"riskdial:user:{request.user.pk}", *RATE_LIMIT)
    if not allowed:
        return rate_limited_response(retry_after)
    try:
        payload = risk_dial(host)
    except RiskDialError as exc:
        return json_error(400, "not_enough_data", str(exc))
    except Exception:  # noqa: BLE001 - a failed replay must not 500 the dashboard
        import logging

        logging.getLogger("memoryos.risk_dial").exception("Risk dial failed for host %s", host.pk)
        return json_error(500, "replay_failed", "The replay failed. Try again after advancing the host.")
    return JsonResponse(payload)


def replay_window(host):
    """
    What the dial will replay, for the page copy, without running it:
    {"source": "telemetry" | "twin", "minutes": int or None}.

    A digital twin records every VM at every tick, so its window is exact. An
    agent host's window depends on which intervals every VM reported, so it is
    given as "up to" two hours (minutes None).
    """
    if host.source == Host.Source.SIMULATED:
        recorded = min(int(host.sim_tick), REPLAY_TICKS)
        if recorded >= MIN_TICKS:
            return {"source": "telemetry", "minutes": recorded * 10 // 60}
        return {"source": "twin", "minutes": REPLAY_TICKS * 10 // 60}
    return {"source": "telemetry", "minutes": None}


def latency_budget_for(host):
    """The latency budget the dial draws as a red line: the active policy's, else 5%."""
    return _policy_settings(host)[2]
