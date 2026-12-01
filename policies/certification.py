"""Policy CI: replay a host's recorded telemetry in the digital twin under a candidate policy."""

import math

import numpy as np

from engine import replay
from engine.strategies import build_strategy
from engine.types import HostConfig, VMSpec
from engine.workloads import demand_matrix
from fleet.models import Host, VMSample, reporting_vm_q
from intelligence.forecasting_service import get_forecaster

from .models import Certification, Policy
from .services import active_policy_for

MIN_RECORDED_TICKS = 60
DEFAULT_REPLAY_TICKS = 720

GATE_LABELS = {
    "no_oom_kills": "No OOM kills",
    "no_emergency_deflates": "Emergency deflates",
    "no_host_overflow": "No host overflow",
    "latency_budget": "Latency budget",
    "squeeze_rate": "Squeeze rate",
    "forecast_calibration": "Forecast calibration",
    "reclaim_vs_baseline": "Reclaim versus current setup",
}
SCENARIO_LABELS = {
    "recorded": "Recorded demand",
    "synchronized_burst": "Synchronized burst",
    "drift": "Demand drift",
}


class CertificationError(Exception):
    """Certification could not run; the message is a plain reason for the operator."""


def to_plain(value):
    """Convert numpy scalars/arrays, tuples and NaN/inf to JSON-safe Python values."""
    if isinstance(value, dict):
        return {str(k): to_plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_plain(v) for v in value]
    if isinstance(value, np.ndarray):
        return [to_plain(v) for v in value.tolist()]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        value = float(value)
        return value if math.isfinite(value) else None
    return value


def host_vms(host):
    """
    The VMs a replay covers, in demand-matrix order: every VM of a digital
    twin, and the VMs of an agent host that are still reporting. A VM that
    stopped reporting would otherwise leave no complete interval to replay.
    """
    return list(host.vms.filter(reporting_vm_q()).order_by("sim_index", "pk"))


def specs_for(vms):
    return [
        VMSpec(
            vm_id=vm.vm_id,
            family=vm.workload,
            allocated_mib=int(vm.allocated_mib),
            min_mib=int(vm.min_mib),
            latency_critical=bool(vm.latency_critical),
        )
        for vm in vms
    ]


def recorded_demand(host, vms, replay_ticks):
    """(T, n) matrix of the last up to `replay_ticks` recorded intervals where every VM reported."""
    n = len(vms)
    ticks = list(
        VMSample.objects.filter(vm__host=host)
        .order_by("-tick")
        .values_list("tick", flat=True)
        .distinct()[:replay_ticks]
    )
    if not ticks or n == 0:
        return np.zeros((0, n), dtype=np.float64)
    column = {vm.pk: i for i, vm in enumerate(vms)}
    table = {}
    rows = VMSample.objects.filter(vm__in=vms, tick__gte=min(ticks), tick__lte=max(ticks)).values_list(
        "vm_id", "tick", "demand_mib"
    )
    for vm_pk, tick, demand in rows:
        table.setdefault(tick, {})[column[vm_pk]] = demand
    kept = [t for t in sorted(set(ticks)) if len(table.get(t, {})) == n]
    if not kept:
        return np.zeros((0, n), dtype=np.float64)
    return np.array([[table[t][i] for i in range(n)] for t in kept], dtype=np.float64)


def certify_policy(policy, host, user=None, replay_ticks=DEFAULT_REPLAY_TICKS):
    """Replay `host` under `policy` in the digital twin and save a Certification."""
    if host.workspace_id != policy.workspace_id:
        raise CertificationError("That host belongs to a different workspace.")
    if policy.host_id and policy.host_id != host.pk:
        raise CertificationError(f"This policy only applies to host {policy.host.name}.")
    vms = host_vms(host)
    if not vms:
        raise CertificationError(f"Host {host.name} has no microVMs to replay yet.")
    specs = specs_for(vms)
    replay_ticks = max(int(replay_ticks), MIN_RECORDED_TICKS)

    demand = recorded_demand(host, vms, replay_ticks)
    demand_source = "telemetry"
    if demand.shape[0] < MIN_RECORDED_TICKS:
        if host.source == Host.Source.SIMULATED:
            demand_source = "twin"
            demand = demand_matrix(specs, replay_ticks, host.sim_seed, start_tick=0, scenario=host.scenario or None)
        else:
            raise CertificationError(
                f"Not enough telemetry yet: need {MIN_RECORDED_TICKS} intervals, have {demand.shape[0]}."
            )

    forecaster = get_forecaster()
    params = policy.to_engine_params()

    def candidate_factory():
        return build_strategy("memoryos", forecaster=forecaster, **params)

    current = active_policy_for(host)
    if current is not None and current.pk != policy.pk:
        current_params = current.to_engine_params()

        def baseline_factory():
            return build_strategy("memoryos", forecaster=forecaster, **current_params)

        baseline_label = f"Active policy {current.name}"
    else:

        def baseline_factory():
            return build_strategy("static")

        baseline_label = "Static allocation"

    host_cfg = HostConfig(capacity_mib=int(host.usable_memory_mib))
    result = replay.certify(
        specs,
        demand,
        host_cfg,
        candidate_factory,
        baseline_factory,
        risk_budget=float(policy.risk_budget),
        latency_budget_pct=float(policy.latency_budget_pct),
        seed=int(host.sim_seed),
    )
    report = to_plain(result)
    report["baseline_label"] = baseline_label
    report["recorded_source"] = demand_source
    candidate = report["scenarios"]["recorded"]["candidate"]
    baseline = report["scenarios"]["recorded"]["baseline"]
    passed = bool(report["passed"])

    cert = Certification.objects.create(
        policy=policy,
        host=host,
        passed=passed,
        replay_ticks=int(report.get("replay_ticks") or demand.shape[0]),
        reclaimed_mib=float(candidate.get("mean_reclaimed_mib") or 0.0),
        baseline_reclaimed_mib=float(baseline.get("mean_reclaimed_mib") or 0.0),
        oom_kills=int(candidate.get("oom_kills") or 0),
        squeeze_rate=float(candidate.get("squeeze_rate") or 0.0),
        p99_inflation_pct=float(candidate.get("p99_inflation_pct") or 0.0),
        miss_rate=candidate.get("forecast_miss_rate"),
        report=report,
        reasons=list(report.get("reasons") or []),
        created_by=user if user is not None and getattr(user, "is_authenticated", False) else None,
    )
    if policy.status != Policy.Status.ACTIVE:
        new_status = Policy.Status.CERTIFIED if passed else Policy.Status.REJECTED
        Policy.objects.filter(pk=policy.pk).update(status=new_status)
        policy.status = new_status
    return cert


def scenario_rows(cert):
    """Candidate numbers per scenario, in display units."""
    rows = []
    scenarios = (cert.report or {}).get("scenarios") or {}
    for name in replay.SCENARIO_NAMES:
        entry = scenarios.get(name) or {}
        cand = entry.get("candidate") or {}
        base = entry.get("baseline") or {}
        miss = cand.get("forecast_miss_rate")
        rows.append(
            {
                "name": name,
                "label": SCENARIO_LABELS.get(name, name),
                "reclaimed_gib": round((cand.get("mean_reclaimed_mib") or 0.0) / 1024, 2),
                "baseline_reclaimed_gib": round((base.get("mean_reclaimed_mib") or 0.0) / 1024, 2),
                "squeeze_rate_pct": round((cand.get("squeeze_rate") or 0.0) * 100, 3),
                "p99_inflation_pct": round(cand.get("p99_inflation_pct") or 0.0, 2),
                "oom_kills": int(cand.get("oom_kills") or 0),
                "miss_rate_pct": None if miss is None else round(miss * 100, 3),
            }
        )
    return rows


def gate_rows(cert):
    return [
        {
            "name": gate.get("name"),
            "label": GATE_LABELS.get(gate.get("name"), gate.get("name")),
            "passed": bool(gate.get("passed")),
            "required": bool(gate.get("required", True)),
            "detail": gate.get("detail", ""),
        }
        for gate in (cert.report or {}).get("gates") or []
    ]


def certification_facts(cert):
    """Facts for intelligence.explainer.explain("certification", ...)."""
    return {
        "policy": cert.policy.name,
        "host": cert.host.name,
        "passed": bool(cert.passed),
        "simulated": True,
        "risk_budget_pct": round(cert.policy.risk_budget * 100, 3),
        "reasons": list(cert.reasons or []),
        "gates": [{"name": g["label"], "passed": g["passed"], "detail": g["detail"]} for g in gate_rows(cert)],
        "scenarios": [
            {
                "name": row["name"],
                "reclaimed_gib": row["reclaimed_gib"],
                "squeeze_rate_pct": row["squeeze_rate_pct"],
                "p99_inflation_pct": row["p99_inflation_pct"],
                "oom_kills": row["oom_kills"],
                "miss_rate_pct": row["miss_rate_pct"],
            }
            for row in scenario_rows(cert)
        ],
    }


def timeseries_rows(cert):
    """Chart rows: reclaimed memory over the replay for candidate and baseline, per scenario."""
    rows = []
    series = (cert.report or {}).get("timeseries") or {}
    role_labels = {"candidate": "This policy", "baseline": (cert.report or {}).get("baseline_label", "Current setup")}
    for scenario, roles in series.items():
        for role, data in (roles or {}).items():
            ticks = data.get("tick") or []
            reclaimed = data.get("reclaimed_mib") or []
            for tick, value in zip(ticks, reclaimed):
                if value is None:
                    continue
                rows.append(
                    {
                        "scenario": scenario,
                        "scenario_label": SCENARIO_LABELS.get(scenario, scenario),
                        "role": role_labels.get(role, role),
                        "minutes": round(int(tick) * 10 / 60, 2),
                        "reclaimed_gib": round(float(value) / 1024, 3),
                    }
                )
    return rows
