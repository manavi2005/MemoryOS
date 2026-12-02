"""Digital-twin stepping and the live controller step for real host agents.

These are the only functions in the fleet app that call the engine. Views,
the demo builder, and the ingest API go through them.
"""

import logging
import math
import re

import numpy as np
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from engine.catalog import WORKLOAD_FAMILIES
from engine.memoryos_strategy import DEFAULT_MIN_GUEST_FREE_MIB
from engine.simulator import apply_capacity_allocator, prepare_strategy, simulate
from engine.strategies import build_strategy
from engine.types import HISTORY_TICKS, HostConfig, Observation, VMSpec
from engine.workloads import demand_matrix

from .models import STALE_VM_TICKS, Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample

logger = logging.getLogger(__name__)

MAX_DECISIONS_PER_CALL = 1500
MAX_INGEST_VMS = 512
# VMs an agent host may keep on record. Room for a full report plus VMs that
# recently stopped; VMs that stopped longest ago make room for new ones.
MAX_VMS_PER_HOST = 2 * MAX_INGEST_VMS
MAX_MIB = 4 * 1024 * 1024  # 4 TiB, far above any real microVM
VM_ID_MAX = 64
VM_ID_RE = re.compile(r"[A-Za-z0-9._:-]+")  # ASCII only, so ids cannot imitate each other
INSTANCE_ID_MAX = 64
PRUNE_EVERY_TICKS = 360  # agent hosts drop old telemetry once an hour of reports
REASON_GUEST_REBOOTED = "guest rebooted: history reset"
# Free memory (MiB) a guest should keep: the engine's default min_guest_free_mib,
# imported so the squeeze that starts a back-off and the floor the controller
# holds cannot drift apart. Where the agent reports the guest's MemAvailable, a
# VM whose balloon holds memory and that has less than this counts as squeezed.
# Kept as an int so the pages show "128", not "128.0".
SQUEEZE_FREE_MIB = int(DEFAULT_MIN_GUEST_FREE_MIB)


class TwinError(Exception):
    """Bad input for a twin or controller step. The message is safe to show to users."""

    def __init__(self, message):
        super().__init__(message)
        self.message = message


def active_policy_for(host):
    """The policy in force on this host (see policies.services.active_policy_for), else None."""
    from policies.services import active_policy_for as policy_in_force

    return policy_in_force(host)


def _get_forecaster():
    try:
        from intelligence.forecasting_service import get_forecaster

        return get_forecaster()
    except Exception:  # noqa: BLE001 - the fallback forecast is always available
        return None


def _strategy_for(policy):
    """
    (strategy name, Strategy, policy or None) for the current active policy.

    Any active policy runs MemoryOS, exactly as policy CI certified it;
    adaptive_enabled only picks adaptive or plain split conformal calibration.
    """
    if policy is not None:
        return "memoryos", build_strategy("memoryos", forecaster=_get_forecaster(), **policy.to_engine_params()), policy
    return "static", build_strategy("static"), None


def _saved_cache(saved, n):
    """Guest page cache saved by the last advance, if it fits this fleet. It is guest state, not controller state."""
    values = saved.get("cache") if isinstance(saved, dict) else None
    if not isinstance(values, list) or len(values) != n:
        return None
    try:
        arr = np.asarray(values, dtype=np.float64)
    except (TypeError, ValueError):
        return None
    if arr.shape != (n,) or not np.all(np.isfinite(arr)) or np.any(arr < 0):
        return None
    return arr


def prune_old_samples(host, now_tick):
    """Delete telemetry older than MEMORYOS_SAMPLE_RETENTION_TICKS behind `now_tick` (and old twin decisions)."""
    keep = int(getattr(settings, "MEMORYOS_SAMPLE_RETENTION_TICKS", 4320))
    cutoff = int(now_tick) - keep
    if keep <= 0 or cutoff <= 0:
        return
    HostSample.objects.filter(host=host, tick__lt=cutoff).delete()
    VMSample.objects.filter(vm__host=host, tick__lt=cutoff).delete()
    if host.source == Host.Source.SIMULATED:
        # Agent decisions are the audit trail of real balloon changes and are kept.
        ControllerDecision.objects.filter(vm__host=host, tick__lt=cutoff).delete()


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
    initial_cache = _saved_cache(saved, n)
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
        initial_cache=initial_cache,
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
    # Running short now and then is what a risk budget allows. A VM over the policy's budget in this
    # window gets its own warning; the rest are summed into one note per host, so alerts stay actionable.
    budget = float(used_policy.risk_budget) if used_policy is not None else 0.0
    within_vms, within_count = 0, 0
    for j, vm in enumerate(vms):
        count = int(squeezed_per_vm[j])
        if count <= 0:
            continue
        if count <= budget * ticks:
            within_vms += 1
            within_count += count
            continue
        alerts.append(
            Alert(
                host=host,
                vm=vm,
                severity=Alert.Severity.WARNING,
                kind=Alert.Kind.SQUEEZE,
                message=(
                    f"{vm.vm_id} ran short of memory in {count} of {ticks} intervals "
                    f"(ticks {start} to {end_tick}) in the digital twin"
                    + (f", over the {budget * 100:g}% risk budget." if used_policy is not None else ".")
                )[:300],
                tick=end_tick,
            )
        )
    if within_vms:
        alerts.append(
            Alert(
                host=host,
                severity=Alert.Severity.INFO,
                kind=Alert.Kind.SQUEEZE,
                message=(
                    f"{within_vms} VM(s) on {host.name} ran short of memory in {within_count} of "
                    f"{ticks * len(vms)} VM-intervals (ticks {start} to {end_tick}), each within the "
                    f"{budget * 100:g}% risk budget of {used_policy.name}, in the digital twin."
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
    if result.host_oom_kills:
        alerts.append(
            Alert(
                host=host,
                severity=Alert.Severity.CRITICAL,
                kind=Alert.Kind.OOM,
                message=f"{result.host_oom_kills} host out-of-memory kill(s) on {host.name} between ticks {start} and {end_tick}.",
                tick=end_tick,
            )
        )
    emergency = int(getattr(result, "emergency_deflates", 0) or 0)
    if emergency:
        alerts.append(
            Alert(
                host=host,
                severity=Alert.Severity.WARNING,
                kind=Alert.Kind.EMERGENCY_DEFLATE,
                message=(
                    f"Guests pulled memory back from the balloon {emergency} time(s) on {host.name} between ticks "
                    f"{start} and {end_tick} to avoid an out-of-memory kill. Each one stalled the guest."
                )[:300],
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
    final_cache = getattr(result, "final_cache", None)
    cache_rows = None
    if final_cache is not None:
        cache_arr = np.asarray(final_cache, dtype=np.float64).reshape(-1)
        if cache_arr.shape == (n,) and np.all(np.isfinite(cache_arr)):
            cache_rows = np.round(np.maximum(cache_arr, 0.0), 1).tolist()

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
        if cache_rows is not None:
            host.controller_state["cache"] = cache_rows
        host.last_seen_at = now
        host.save(update_fields=["sim_tick", "controller_state", "last_seen_at"])
        prune_old_samples(host, host.sim_tick)

    reclaimed_now = sum(vm.allocated_mib - vm.current_limit_mib for vm in vms)
    return {
        "ticks": ticks,
        "strategy": name,
        "policy": used_policy.name if used_policy else None,
        "reclaimed_gib_now": round(reclaimed_now / 1024.0, 2),
        "squeezed_intervals": int(np.sum(squeezed_per_vm)),
        "oom_kills": int(result.oom_kills),
        "emergency_deflates": emergency,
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
    if isinstance(psi, bool) or not isinstance(psi, (int, float)):
        raise TwinError("'host.psi_some_avg10' must be a number between 0 and 100.")
    try:
        psi = float(psi)  # a huge JSON integer raises OverflowError here
    except (OverflowError, ValueError):
        raise TwinError("'host.psi_some_avg10' must be a number between 0 and 100.")
    if not math.isfinite(psi) or psi < 0 or psi > 100:
        raise TwinError("'host.psi_some_avg10' must be a number between 0 and 100.")
    # Optional: what the host runs (firecracker, containers, simulated). Agents before
    # this field send nothing, and the stored value is then left alone. A name this
    # Console does not know is ignored, so a newer agent is never turned away for it.
    platform = host_part.get("platform")
    if platform is not None and not isinstance(platform, str):
        raise TwinError("'host.platform' must be a string.")
    if platform is not None and platform not in Host.Platform.values:
        logger.info("Ignored an unknown host.platform %r in an agent report.", platform[:32])
        platform = None

    seen = set()
    clean = []
    for row in vms:
        if not isinstance(row, dict):
            raise TwinError("Each entry in 'vms' must be an object.")
        vm_id = row.get("vm_id")
        if not isinstance(vm_id, str) or not vm_id.strip() or len(vm_id) > VM_ID_MAX:
            raise TwinError(f"Each VM needs a 'vm_id' string of 1 to {VM_ID_MAX} characters.")
        if not VM_ID_RE.fullmatch(vm_id):
            raise TwinError("'vm_id' may only contain letters, digits, '-', '_', '.' and ':'.")
        if vm_id in seen:
            raise TwinError(f"VM {vm_id} appears twice.")
        seen.add(vm_id)
        allocated = _whole_mib(row.get("allocated_mib"), "allocated_mib", vm_id, allow_zero=False)
        demand = _whole_mib(row.get("demand_mib"), "demand_mib", vm_id)
        limit = _whole_mib(row.get("limit_mib", allocated), "limit_mib", vm_id)
        resident = _whole_mib(row.get("resident_mib", demand), "resident_mib", vm_id)
        backed = row.get("backed_mib")
        backed = None if backed is None else _whole_mib(backed, "backed_mib", vm_id)
        available = row.get("available_mib")
        available = None if available is None else _whole_mib(available, "available_mib", vm_id)
        instance_id = row.get("instance_id")
        if instance_id is not None and (
            not isinstance(instance_id, str)
            or not 1 <= len(instance_id) <= INSTANCE_ID_MAX
            or not instance_id.isprintable()
        ):
            raise TwinError(
                f"'instance_id' for VM {vm_id} must be null or a string of 1 to {INSTANCE_ID_MAX} printable characters."
            )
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
                "backed_mib": backed,
                "available_mib": available,
                "instance_id": instance_id,
            }
        )
    return {"used_mib": used, "psi_some_avg10": psi, "platform": platform}, clean


# Per-VM fields of a saved MemoryOS state (engine/memoryos_strategy.py get_state).
_CONFORMAL_PER_VM = ("alpha_t", "scores", "scale", "misses", "checks")
# Optional per-VM lists at the top level of the state, with the value a new VM starts from.
# States saved before a key existed simply do not have it.
_OPTIONAL_PER_VM = (("inflate_streak", 0), ("inflate_streak_max", None))


def remap_strategy_state(state, old_ids, new_ids, fresh=()):
    """
    A saved MemoryOS state for `old_ids`, rearranged for `new_ids` by vm_id.

    VMs that are new start fresh (no residuals, no pending bounds, no back-off,
    no inflate streak), and so do the vm_ids in `fresh` (a guest that rebooted
    under the same name). Returns None when the state cannot be read, so the
    controller just starts learning again instead of failing the report.
    """
    try:
        if not isinstance(state, dict) or not state or not isinstance(old_ids, list):
            return None
        n_old = len(old_ids)
        if int(state.get("n", -1)) != n_old or len(set(old_ids)) != n_old:
            return None
        fresh = set(fresh)
        index = {vm_id: i for i, vm_id in enumerate(old_ids) if vm_id not in fresh}
        pick = [index.get(vm_id) for vm_id in new_ids]

        def take(values, default):
            values = list(values)
            if len(values) != n_old:
                raise ValueError("per-VM list has the wrong length")
            return [values[i] if i is not None else default for i in pick]

        conformal = dict(state["conformal"])
        if int(conformal.get("n", -1)) != n_old:
            return None
        defaults = {"alpha_t": conformal.get("alpha"), "scores": [], "scale": 1.0, "misses": 0, "checks": 0}
        for key in _CONFORMAL_PER_VM:
            conformal[key] = take(conformal[key], defaults[key])
        conformal["n"] = len(new_ids)
        out = dict(state)
        out["n"] = len(new_ids)
        out["conformal"] = conformal
        out["pending"] = [
            {**row, "point": take(row["point"], None), "upper": take(row["upper"], None)}
            for row in state.get("pending", [])
        ]
        out["recent"] = [{**row, "estimate": take(row["estimate"], None)} for row in state.get("recent", [])]
        out["backoff_until"] = take(state["backoff_until"], 0)  # 0: no back-off at any tick
        for key, default in _OPTIONAL_PER_VM:
            if key in state:
                out[key] = take(state[key], default)
        return out
    except (KeyError, TypeError, ValueError, AttributeError, IndexError):
        return None


def _keep_absent_vms(current, current_ids, saved, saved_ids, absent_ids):
    """
    (vm_ids, state) to save: the state after this report, plus the calibration
    of VMs that skipped it, so one missed reading does not wipe their history.
    """
    if not absent_ids:
        return current_ids, current
    ids = list(current_ids) + list(absent_ids)
    merged = remap_strategy_state(current, list(current_ids), ids)
    previous = remap_strategy_state(saved, saved_ids, ids)
    if merged is None or previous is None:
        return current_ids, current
    try:
        ratio = 1.0
        new_alpha = float(merged["conformal"].get("alpha") or 0.0)
        old_alpha = float(previous["conformal"].get("alpha") or 0.0)
        if new_alpha > 0 and old_alpha > 0:
            ratio = new_alpha / old_alpha  # the policy's risk budget changed since they last reported
        for j in range(len(current_ids), len(ids)):
            for key in _CONFORMAL_PER_VM:
                merged["conformal"][key][j] = previous["conformal"][key][j]
            alpha_t = merged["conformal"]["alpha_t"][j]
            if alpha_t is not None:
                merged["conformal"]["alpha_t"][j] = float(alpha_t) * ratio
            merged["backoff_until"][j] = previous["backoff_until"][j]
            for key, _default in _OPTIONAL_PER_VM:
                if key in merged and key in previous:
                    merged[key][j] = previous[key][j]
    except (KeyError, TypeError, ValueError, IndexError):
        return current_ids, current
    return ids, merged


def _make_room(host, existing, rows, tick):
    """
    Check that this report fits under MAX_VMS_PER_HOST. VMs that stopped
    reporting longest ago are deleted to make room for new ones; a report that
    still does not fit is rejected.
    """
    reported = {row["vm_id"] for row in rows}
    new_count = sum(1 for vm_id in reported if vm_id not in existing)
    overflow = len(existing) + new_count - MAX_VMS_PER_HOST
    if overflow <= 0:
        return existing
    stopped = sorted(
        (
            vm
            for vm in existing.values()
            if vm.vm_id not in reported and (vm.last_seen_tick is None or vm.last_seen_tick < tick - STALE_VM_TICKS)
        ),
        key=lambda vm: (vm.last_seen_tick if vm.last_seen_tick is not None else -1, vm.pk),
    )
    if len(stopped) < overflow:
        raise TwinError(
            f"This host already has {len(existing)} microVMs on record and the report adds {new_count} new ones; "
            f"at most {MAX_VMS_PER_HOST} are kept. VMs that stop reporting for {STALE_VM_TICKS} intervals "
            "make room for new ones."
        )
    evicted = stopped[:overflow]
    MicroVM.objects.filter(pk__in=[vm.pk for vm in evicted]).delete()
    gone = {vm.vm_id for vm in evicted}
    return {vm_id: vm for vm_id, vm in existing.items() if vm_id not in gone}


def controller_step_from_ingest(host, payload):
    """One live controller step for a real host: store telemetry, decide, return balloon targets."""
    host_part, rows = validate_ingest_payload(payload)

    with transaction.atomic():
        host = Host.objects.select_for_update().get(pk=host.pk)
        tick = int(host.sim_tick)
        existing = {vm.vm_id: vm for vm in host.vms.all()}
        existing = _make_room(host, existing, rows, tick)
        next_index = max([vm.sim_index for vm in existing.values()], default=-1) + 1
        vms = []
        rebooted = []  # VMs whose guest restarted under the same name since the last report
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
                    last_seen_tick=tick,
                    instance_id=row["instance_id"] or "",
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
                instance_id = row["instance_id"]
                if instance_id is not None and instance_id != vm.instance_id:
                    if vm.instance_id:
                        # Same name, new guest: what the old guest's history taught the controller no longer holds.
                        vm.history_start_tick = tick
                        changed.append("history_start_tick")
                        rebooted.append(vm)
                    vm.instance_id = instance_id
                    changed.append("instance_id")
                if changed:
                    vm.save(update_fields=changed)
            vms.append(vm)
        MicroVM.objects.filter(pk__in=[vm.pk for vm in vms]).update(last_seen_tick=tick)
        for vm in vms:
            vm.last_seen_tick = tick

        n = len(vms)
        specs = [_spec(vm) for vm in vms]
        allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
        mins = np.minimum(np.array([s.min_mib for s in specs], dtype=np.float64), allocated)
        critical = np.array([s.latency_critical for s in specs], dtype=bool)
        demand = np.array([r["demand_mib"] for r in rows], dtype=np.float64)
        limits = np.array([min(r["limit_mib"], vm.allocated_mib) for r, vm in zip(rows, vms)], dtype=np.float64)
        # Host memory backing each VM (Firecracker process RSS); NaN where the agent did not report it.
        backed = np.array(
            [np.nan if r["backed_mib"] is None else float(r["backed_mib"]) for r in rows], dtype=np.float64
        )
        # The guest's MemAvailable (Firecracker balloon statistics); NaN where the agent did not report it.
        available = np.array(
            [np.nan if r["available_mib"] is None else float(r["available_mib"]) for r in rows], dtype=np.float64
        )
        known_available = np.isfinite(available)
        # Where the guest reports its free memory, it is squeezed once that falls below SQUEEZE_FREE_MIB
        # while its limit is below its allocation, short by the difference. A guest that already has its
        # whole allocation is short of memory on its own, not squeezed by a balloon; the floor in the
        # engine still covers it. Elsewhere, demand above the limit. The demand rule does not fire on
        # Firecracker: guest MemTotal sits about 41 MiB under the allocation, so the demand estimate stays
        # under the limit even when the guest has run out of memory.
        squeezed = np.where(
            known_available, (available < SQUEEZE_FREE_MIB) & (limits < allocated), demand > limits + 1.0
        )
        shortfall = np.where(
            squeezed, np.where(known_available, SQUEEZE_FREE_MIB - available, demand - limits), 0.0
        )

        # History: the last HISTORY_TICKS - 1 stored demand values per VM, then this sample.
        # Samples from before a VM's history_start_tick belong to a guest that has since rebooted.
        k = HISTORY_TICKS - 1
        history = np.full((k, n), np.nan)
        if tick > 0:
            index = {vm.pk: j for j, vm in enumerate(vms)}
            starts = {vm.pk: int(vm.history_start_tick or 0) for vm in vms}
            for vm_id, t, value in VMSample.objects.filter(
                vm__in=vms, tick__gte=max(0, tick - k), tick__lt=tick
            ).values_list("vm_id", "tick", "demand_mib"):
                row_i = k - (tick - t)
                if 0 <= row_i < k and t >= starts[vm_id]:
                    history[row_i, index[vm_id]] = float(value)
        history = np.vstack([history, demand[None, :]])
        history = np.where(np.isfinite(history), history, demand[None, :])

        policy = active_policy_for(host)
        targets = []
        # Reboots go first, so the decision log reads the reset before the controller's first call on the new guest.
        decision_rows = [
            ControllerDecision(
                vm=vm,
                policy=policy,
                tick=tick,
                action=ControllerDecision.Action.HOLD,
                delta_mib=0,
                new_limit_mib=int(vm.current_limit_mib),
                reason=REASON_GUEST_REBOOTED,
            )
            for vm in rebooted
        ]
        for vm in rebooted:
            logger.info("Host %s VM %s: %s at tick %d", host.pk, vm.vm_id, REASON_GUEST_REBOOTED, tick)
        forecast = [None] * n
        if policy is None:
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
            saved_ids = saved.get("vm_ids") if isinstance(saved.get("vm_ids"), list) else []
            same_controller = saved.get("strategy") == "memoryos" and saved.get("policy_id") == policy.pk
            state = None
            if same_controller:
                # Keyed by vm_id: a VM that skipped a report or a new order of VMs keeps everyone's calibration.
                # A rebooted guest starts fresh, as if it were a new VM: one that rebooted now, or one that
                # rebooted after the saved state was last updated (while no policy was active, say).
                fresh = {vm.vm_id for vm in rebooted}
                saved_state = saved.get("state") if isinstance(saved.get("state"), dict) else {}
                last_tick = saved_state.get("last_tick")
                if isinstance(last_tick, int) and not isinstance(last_tick, bool):
                    fresh |= {vm.vm_id for vm in vms if vm.history_start_tick > last_tick}
                state = remap_strategy_state(saved.get("state"), saved_ids, vm_ids, fresh=fresh)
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
                backed_mib=backed,
                available_mib=available,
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
            saved_state_ids, saved_state = vm_ids, strategy.get_state()
            if same_controller:
                # VMs still on record and still counted as reporting, that skipped this report.
                reported = set(vm_ids)
                absent = [
                    vm_id
                    for vm_id in saved_ids
                    if vm_id not in reported
                    and vm_id in existing
                    and existing[vm_id].last_seen_tick is not None
                    and existing[vm_id].last_seen_tick >= tick - STALE_VM_TICKS
                ]
                saved_state_ids, saved_state = _keep_absent_vms(
                    saved_state, vm_ids, saved.get("state"), saved_ids, absent
                )
            state_to_save = {
                "strategy": "memoryos",
                "policy_id": policy.pk,
                "n": len(saved_state_ids),
                "vm_ids": saved_state_ids,
                "state": saved_state,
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
                    backed_mib=r["backed_mib"],
                    available_mib=r["available_mib"],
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
        host_fields = ["sim_tick", "last_seen_at", "controller_state"]
        if host_part.get("platform") and host.platform != host_part["platform"]:
            host.platform = host_part["platform"]
            host_fields.append("platform")
        host.save(update_fields=host_fields)
        if host.sim_tick % PRUNE_EVERY_TICKS == 0:
            prune_old_samples(host, host.sim_tick)

    return {"tick": tick, "targets": targets}
