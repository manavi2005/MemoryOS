"""Digital-twin stepping and the live controller step for real host agents.

These are the only functions in the fleet app that call the engine. Views,
the demo builder, and the ingest API go through them.
"""

import math

import numpy as np
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from engine.catalog import WORKLOAD_FAMILIES
from engine.simulator import apply_capacity_allocator, prepare_strategy, simulate
from engine.strategies import build_strategy
from engine.types import HISTORY_TICKS, HostConfig, Observation, VMSpec
from engine.workloads import demand_matrix

from .models import Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample

MAX_DECISIONS_PER_CALL = 1500
MAX_INGEST_VMS = 512
MAX_MIB = 4 * 1024 * 1024  # 4 TiB, far above any real microVM
VM_ID_MAX = 64


class TwinError(Exception):
    """Bad input for a twin or controller step. The message is safe to show to users."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def active_policy_for(host):
    """The active policy for this host, else a workspace-wide active one, else None."""
    from policies.models import Policy

    active = Policy.objects.filter(workspace_id=host.workspace_id, status=Policy.Status.ACTIVE)
    policy = active.filter(host=host).order_by("-updated_at").first()
    if policy is None:
        policy = active.filter(host__isnull=True).order_by("-updated_at").first()
    return policy


def _get_forecaster():
    try:
        from intelligence.forecasting_service import get_forecaster

        return get_forecaster()
    except Exception:  # noqa: BLE001 - the fallback forecast is always available
        return None


def _strategy_for(policy):
    """(strategy name, Strategy, policy or None) for the current active policy."""
    if policy is not None and policy.adaptive_enabled:
        return "memoryos", build_strategy("memoryos", forecaster=_get_forecaster(), **policy.to_engine_params()), policy
    return "static", build_strategy("static"), None


def _spec(vm):
    return VMSpec(
        vm_id=vm.vm_id,
        family=vm.workload if vm.workload in WORKLOAD_FAMILIES else "web",
        allocated_mib=int(vm.allocated_mib),
        min_mib=int(min(vm.min_mib, vm.allocated_mib)),
        latency_critical=bool(vm.latency_critical),
    )


def _opt_int(value):
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value) or value < 0:
        return None
    return int(round(value))


def _opt_float(value):
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _action_for(delta, reason):
    text = (reason or "").lower()
    if delta >= 0 and ("squeez" in text or "back" in text):
        return ControllerDecision.Action.BACKOFF
    if delta <= -1:
        return ControllerDecision.Action.INFLATE
    if delta >= 1:
        return ControllerDecision.Action.DEFLATE
    return ControllerDecision.Action.HOLD


def _clip_reason(reason):
    reason = (reason or "").strip() or "limit changed"
    return reason[:240]


def _resume_matches(saved, name, policy, n):
    return (
        isinstance(saved, dict)
        and saved.get("strategy") == name
        and saved.get("policy_id") == (policy.pk if policy else None)
        and saved.get("n") == n
    )


def advance_host(host, ticks, user=None):
    """Step a digital-twin host forward `ticks` control intervals and store everything it produced."""
    try:
        ticks = int(ticks)
    except (TypeError, ValueError):
        raise TwinError("Ticks must be a whole number.")
    max_ticks = int(getattr(settings, "MEMORYOS_MAX_ADVANCE_TICKS", 720))
    if ticks <= 0 or ticks > max_ticks:
        raise TwinError(f"You can advance between 1 and {max_ticks} ticks at a time.")
    if host.source != Host.Source.SIMULATED:
        raise TwinError("Only digital-twin hosts can be advanced. Real hosts move forward when their agent reports.")
    vms = list(host.vms.order_by("sim_index", "pk"))
    if not vms:
        raise TwinError("This host has no microVMs to simulate.")

    specs = [_spec(vm) for vm in vms]
    n = len(specs)
    demand = demand_matrix(specs, ticks, int(host.sim_seed), start_tick=int(host.sim_tick), scenario=host.scenario or None)
    policy = active_policy_for(host)
    name, strategy, used_policy = _strategy_for(policy)
    host_cfg = HostConfig(capacity_mib=int(host.usable_memory_mib))

    saved = host.controller_state or {}
    resume = False
    initial_history = None
    if _resume_matches(saved, name, used_policy, n):
        prepare_strategy(strategy, specs, host_cfg, saved.get("state") or None)
        resume = True
        history = saved.get("history") or None
        if history:
            try:
                arr = np.asarray(history, dtype=np.float64)
                if arr.ndim == 2 and arr.shape[1] == n and np.all(np.isfinite(arr)):
                    initial_history = arr
            except (TypeError, ValueError):
                initial_history = None

    initial_limits = [float(vm.current_limit_mib or vm.allocated_mib) for vm in vms]
    result = simulate(
        specs,
        demand,
        strategy,
        host_cfg,
        start_tick=int(host.sim_tick),
        initial_limits=initial_limits,
        initial_history=initial_history,
        rng_seed=[int(host.sim_seed), int(host.sim_tick)],
        record_decisions=True,
        record_vm_series=True,
        resume=resume,
    )

    start = int(host.sim_tick)
    now = timezone.now()
    host_samples = [
        HostSample(
            host=host,
            tick=start + i,
            recorded_at=now,
            used_mib=int(round(float(result.used_mib[i]))),
            committed_mib=int(round(float(result.committed_mib[i]))),
            reclaimed_mib=max(0, int(round(float(result.reclaimed_mib[i])))),
            psi_some_avg10=float(result.host_pressure[i]) if math.isfinite(float(result.host_pressure[i])) else 0.0,
            squeezed_vms=int(result.squeezed_count[i]),
        )
        for i in range(ticks)
    ]
    upper = result.forecast_upper_mib
    vm_samples = []
    for i in range(ticks):
        for j, vm in enumerate(vms):
            vm_samples.append(
                VMSample(
                    vm=vm,
                    tick=start + i,
                    recorded_at=now,
                    demand_mib=int(round(float(result.demand_mib[i, j]))),
                    limit_mib=int(round(float(result.limit_mib[i, j]))),
                    resident_mib=int(round(float(result.resident_mib[i, j]))),
                    forecast_upper_mib=_opt_int(upper[i, j]) if upper is not None else None,
                    squeezed=bool(result.squeezed[i, j]),
                    latency_ms=float(result.latency_ms[i, j]) if math.isfinite(float(result.latency_ms[i, j])) else 0.0,
                )
            )

    by_id = {vm.vm_id: vm for vm in vms}
    decisions = []
    for row in result.decisions[-MAX_DECISIONS_PER_CALL:]:
        vm = by_id.get(row.get("vm_id"))
        if vm is None:
            continue
        delta = float(row.get("delta") or 0.0)
        decisions.append(
            ControllerDecision(
                vm=vm,
                policy=used_policy,
                tick=int(row["tick"]),
                action=_action_for(delta, row.get("reason")),
                delta_mib=int(round(delta)),
                new_limit_mib=max(0, int(round(float(row["new_limit"])))),
                forecast_upper_mib=_opt_int(row.get("forecast_upper")),
                risk_level=_opt_float(row.get("risk_level")),
                reason=_clip_reason(row.get("reason")),
            )
        )

    end_tick = start + ticks - 1
    alerts = []
    squeezed_per_vm = result.squeezed.sum(axis=0) if result.squeezed is not None else np.zeros(n)
    for j, vm in enumerate(vms):
        count = int(squeezed_per_vm[j])
        if count > 0:
            alerts.append(
                Alert(
                    host=host,
                    vm=vm,
                    severity=Alert.Severity.WARNING,
                    kind=Alert.Kind.SQUEEZE,
                    message=(
                        f"{vm.vm_id} ran short of memory in {count} of {ticks} intervals "
                        f"(ticks {start} to {end_tick}) in the digital twin."
                    )[:300],
                    tick=end_tick,
                )
            )
    if result.guest_oom_kills:
        alerts.append(
            Alert(
                host=host,
                severity=Alert.Severity.CRITICAL,
                kind=Alert.Kind.OOM,
                message=f"{result.guest_oom_kills} guest out-of-memory kill(s) on {host.name} between ticks {start} and {end_tick}.",
                tick=end_tick,
            )
        )
    if result.host_oom_kills or result.host_overflow_ticks:
        alerts.append(
            Alert(
                host=host,
                severity=Alert.Severity.CRITICAL,
                kind=Alert.Kind.HOST_PRESSURE,
                message=(
                    f"{host.name} ran out of physical memory in {result.host_overflow_ticks} interval(s) "
                    f"with {result.host_oom_kills} host OOM kill(s) between ticks {start} and {end_tick}."
                ),
                tick=end_tick,
            )
        )

    final_limits = np.asarray(result.final_limits, dtype=np.float64)
    for j, vm in enumerate(vms):
        value = float(final_limits[j]) if math.isfinite(float(final_limits[j])) else float(vm.allocated_mib)
        low = min(vm.min_mib, vm.allocated_mib)
        vm.current_limit_mib = int(max(low, min(vm.allocated_mib, round(value)))) or vm.allocated_mib

    final_history = getattr(result, "final_history", None)
    if final_history is None or not np.size(final_history):
        final_history = demand[-HISTORY_TICKS:]
    history_rows = np.round(np.asarray(final_history, dtype=np.float64)[-HISTORY_TICKS:], 1).tolist()

    with transaction.atomic():
        HostSample.objects.bulk_create(host_samples, batch_size=2000)
        VMSample.objects.bulk_create(vm_samples, batch_size=2000)
        if decisions:
            ControllerDecision.objects.bulk_create(decisions, batch_size=1000)
        if alerts:
            Alert.objects.bulk_create(alerts)
        MicroVM.objects.bulk_update(vms, ["current_limit_mib"], batch_size=500)
        host.sim_tick = start + ticks
        host.controller_state = {
            "strategy": name,
            "policy_id": used_policy.pk if used_policy else None,
            "n": n,
            "state": result.strategy_state or {},
            "history": history_rows,
        }
        host.last_seen_at = now
        host.save(update_fields=["sim_tick", "controller_state", "last_seen_at"])

    reclaimed_now = sum(vm.allocated_mib - vm.current_limit_mib for vm in vms)
    return {
        "ticks": ticks,
        "strategy": name,
        "policy": used_policy.name if used_policy else None,
        "reclaimed_gib_now": round(reclaimed_now / 1024.0, 2),
        "squeezed_intervals": int(np.sum(squeezed_per_vm)),
        "oom_kills": int(result.oom_kills),
        "decisions": len(decisions),
    }


# ---------------------------------------------------------------------------
# Real host agents
# ---------------------------------------------------------------------------


def _whole_mib(value, field, vm_id=None, allow_zero=True):
    where = f" for VM {vm_id}" if vm_id else ""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise TwinError(f"'{field}'{where} must be a whole number of MiB.")
    if isinstance(value, float):
        if not math.isfinite(value) or value != int(value):
            raise TwinError(f"'{field}'{where} must be a whole number of MiB.")
        value = int(value)
    if value < 0 or (not allow_zero and value == 0) or value > MAX_MIB:
        raise TwinError(f"'{field}'{where} is out of range.")
    return value


def validate_ingest_payload(payload):
    """Check the agent's JSON and return (host_dict, [vm dicts]). Raises TwinError."""
    if not isinstance(payload, dict):
        raise TwinError("The body must be a JSON object.")
    host_part = payload.get("host") or {}
    if not isinstance(host_part, dict):
        raise TwinError("'host' must be an object.")
    vms = payload.get("vms")
    if not isinstance(vms, list) or not vms:
        raise TwinError("'vms' must be a non-empty list.")
    if len(vms) > MAX_INGEST_VMS:
        raise TwinError(f"At most {MAX_INGEST_VMS} VMs per report.")
    used = host_part.get("used_mib")
    used = None if used is None else _whole_mib(used, "host.used_mib")
    psi = host_part.get("psi_some_avg10", 0.0)
    if isinstance(psi, bool) or not isinstance(psi, (int, float)) or not math.isfinite(float(psi)):
        raise TwinError("'host.psi_some_avg10' must be a number between 0 and 100.")
    psi = float(psi)
    if psi < 0 or psi > 100:
        raise TwinError("'host.psi_some_avg10' must be a number between 0 and 100.")

    seen = set()
    clean = []
    for row in vms:
        if not isinstance(row, dict):
            raise TwinError("Each entry in 'vms' must be an object.")
        vm_id = row.get("vm_id")
        if not isinstance(vm_id, str) or not vm_id.strip() or len(vm_id) > VM_ID_MAX:
            raise TwinError(f"Each VM needs a 'vm_id' string of 1 to {VM_ID_MAX} characters.")
        if not all(ch.isalnum() or ch in "-_.:" for ch in vm_id):
            raise TwinError("'vm_id' may only contain letters, digits, '-', '_', '.' and ':'.")
        if vm_id in seen:
            raise TwinError(f"VM {vm_id} appears twice.")
        seen.add(vm_id)
        allocated = _whole_mib(row.get("allocated_mib"), "allocated_mib", vm_id, allow_zero=False)
        demand = _whole_mib(row.get("demand_mib"), "demand_mib", vm_id)
        limit = _whole_mib(row.get("limit_mib", allocated), "limit_mib", vm_id)
        resident = _whole_mib(row.get("resident_mib", demand), "resident_mib", vm_id)
        workload = row.get("workload")
        workload = workload if isinstance(workload, str) and workload in WORKLOAD_FAMILIES else "web"
        clean.append(
            {
                "vm_id": vm_id,
                "workload": workload,
                "allocated_mib": allocated,
                "demand_mib": demand,
                "limit_mib": min(limit, allocated),
                "resident_mib": resident,
            }
        )
    return {"used_mib": used, "psi_some_avg10": psi}, clean


def controller_step_from_ingest(host, payload):
    """One live controller step for a real host: store telemetry, decide, return balloon targets."""
    host_part, rows = validate_ingest_payload(payload)

    with transaction.atomic():
        host = Host.objects.select_for_update().get(pk=host.pk)
        tick = int(host.sim_tick)
        existing = {vm.vm_id: vm for vm in host.vms.all()}
        next_index = max([vm.sim_index for vm in existing.values()], default=-1) + 1
        vms = []
        for row in rows:
            vm = existing.get(row["vm_id"])
            if vm is None:
                vm = MicroVM(
                    host=host,
                    vm_id=row["vm_id"],
                    workload=row["workload"],
                    allocated_mib=row["allocated_mib"],
                    min_mib=min(256, row["allocated_mib"]),
                    current_limit_mib=max(min(256, row["allocated_mib"]), row["limit_mib"]) or row["allocated_mib"],
                    sim_index=next_index,
                )
                next_index += 1
                vm.save()
            else:
                changed = []
                if vm.allocated_mib != row["allocated_mib"]:
                    vm.allocated_mib = row["allocated_mib"]
                    vm.min_mib = min(vm.min_mib, vm.allocated_mib)
                    changed += ["allocated_mib", "min_mib"]
                limit = max(min(vm.min_mib, vm.allocated_mib), min(row["limit_mib"], vm.allocated_mib))
                if vm.current_limit_mib != limit:
                    vm.current_limit_mib = limit or vm.allocated_mib
                    changed.append("current_limit_mib")
                if changed:
                    vm.save(update_fields=changed)
            vms.append(vm)

        n = len(vms)
        specs = [_spec(vm) for vm in vms]
        allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
        mins = np.minimum(np.array([s.min_mib for s in specs], dtype=np.float64), allocated)
        critical = np.array([s.latency_critical for s in specs], dtype=bool)
        demand = np.array([r["demand_mib"] for r in rows], dtype=np.float64)
        limits = np.array([min(r["limit_mib"], vm.allocated_mib) for r, vm in zip(rows, vms)], dtype=np.float64)
        squeezed = demand > limits + 1.0
        shortfall = np.where(squeezed, demand - limits, 0.0)

        # History: the last HISTORY_TICKS - 1 stored demand values per VM, then this sample.
        k = HISTORY_TICKS - 1
        history = np.full((k, n), np.nan)
        if tick > 0:
            index = {vm.pk: j for j, vm in enumerate(vms)}
            for vm_id, t, value in VMSample.objects.filter(
                vm__in=vms, tick__gte=max(0, tick - k), tick__lt=tick
            ).values_list("vm_id", "tick", "demand_mib"):
                row_i = k - (tick - t)
                if 0 <= row_i < k:
                    history[row_i, index[vm_id]] = float(value)
        history = np.vstack([history, demand[None, :]])
        history = np.where(np.isfinite(history), history, demand[None, :])

        policy = active_policy_for(host)
        targets = []
        decision_rows = []
        forecast = [None] * n
        if policy is None or not policy.adaptive_enabled:
            for vm in vms:
                targets.append(
                    {
                        "vm_id": vm.vm_id,
                        "limit_mib": int(vm.allocated_mib),
                        "action": "hold",
                        "reason": "No active policy: static allocation.",
                    }
                )
            state_to_save = host.controller_state or {}
        else:
            capacity = int(host.usable_memory_mib)
            host_cfg = HostConfig(capacity_mib=capacity)
            strategy = build_strategy("memoryos", forecaster=_get_forecaster(), **policy.to_engine_params())
            saved = host.controller_state or {}
            vm_ids = [vm.vm_id for vm in vms]
            state = None
            if saved.get("strategy") == "memoryos" and saved.get("policy_id") == policy.pk and saved.get("vm_ids") == vm_ids:
                state = saved.get("state") or None
            prepare_strategy(strategy, specs, host_cfg, state)
            obs = Observation(
                tick=tick,
                allocated=allocated,
                min_mib=mins,
                latency_critical=critical,
                limit=limits,
                demand_estimate=demand,
                history=history,
                squeezed=squeezed,
                shortfall_mib=shortfall,
                host_pressure=float(host_part["psi_some_avg10"]),
                capacity_mib=capacity,
            )
            decision = strategy.decide(obs)
            target = np.asarray(decision.target_limit, dtype=np.float64).reshape(-1)
            target = np.where(np.isfinite(target), target, allocated)
            target = np.clip(target, mins, allocated)
            target = np.maximum(target, limits - host_cfg.inflate_rate_mib)
            target, scaled = apply_capacity_allocator(target, mins, capacity)
            target = np.clip(np.round(target), mins, allocated)
            reasons = decision.reasons or [""] * n
            for j, vm in enumerate(vms):
                delta = float(target[j] - limits[j])
                reason = _clip_reason(str(reasons[j]) if j < len(reasons) else "")
                if scaled:
                    reason = _clip_reason(reason + "; host capacity allocator applied")
                action = _action_for(delta, reason)
                upper = _opt_int(decision.forecast_upper[j]) if decision.forecast_upper is not None else None
                forecast[j] = upper
                targets.append(
                    {"vm_id": vm.vm_id, "limit_mib": int(target[j]), "action": str(action), "reason": reason}
                )
                if action != ControllerDecision.Action.HOLD:
                    decision_rows.append(
                        ControllerDecision(
                            vm=vm,
                            policy=policy,
                            tick=tick,
                            action=action,
                            delta_mib=int(round(delta)),
                            new_limit_mib=int(target[j]),
                            forecast_upper_mib=upper,
                            risk_level=_opt_float(decision.risk_level[j]) if decision.risk_level is not None else None,
                            reason=reason,
                        )
                    )
            state_to_save = {
                "strategy": "memoryos",
                "policy_id": policy.pk,
                "n": n,
                "vm_ids": vm_ids,
                "state": strategy.get_state(),
            }

        now = timezone.now()
        HostSample.objects.update_or_create(
            host=host,
            tick=tick,
            defaults={
                "recorded_at": now,
                "used_mib": host_part["used_mib"] if host_part["used_mib"] is not None else int(sum(r["resident_mib"] for r in rows)),
                "committed_mib": int(limits.sum()),
                "reclaimed_mib": int(max(0.0, float((allocated - limits).sum()))),
                "psi_some_avg10": float(host_part["psi_some_avg10"]),
                "squeezed_vms": int(squeezed.sum()),
            },
        )
        VMSample.objects.filter(vm__in=vms, tick=tick).delete()
        VMSample.objects.bulk_create(
            [
                VMSample(
                    vm=vm,
                    tick=tick,
                    recorded_at=now,
                    demand_mib=r["demand_mib"],
                    limit_mib=int(limits[j]),
                    resident_mib=r["resident_mib"],
                    forecast_upper_mib=forecast[j],
                    squeezed=bool(squeezed[j]),
                )
                for j, (vm, r) in enumerate(zip(vms, rows))
            ]
        )
        if decision_rows:
            ControllerDecision.objects.bulk_create(decision_rows)
        host.sim_tick = tick + 1
        host.last_seen_at = now
        host.controller_state = state_to_save
        host.save(update_fields=["sim_tick", "last_seen_at", "controller_state"])

    return {"tick": tick, "targets": targets}

