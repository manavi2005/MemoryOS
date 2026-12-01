"""Run a benchmark on the digital twin: one seeded workload, every strategy.

run_benchmark(run) is the only place the benchmarks app calls the engine for a
full head-to-head. It never raises: a failure is stored on the run.
"""

import logging
import math
import time

from django.db import transaction

from engine.baselines import BASELINE_DEFAULTS
from engine.metrics import run_comparison
from engine.strategies import build_strategy
from engine.types import HostConfig
from engine.workloads import demand_matrix, make_fleet
from intelligence.forecasting_service import get_forecaster

from .models import BenchmarkResult, BenchmarkRun

logger = logging.getLogger(__name__)

HOST_RESERVE_MIB = 2048
BASELINE_ORDER = ("static", "reactive_balloon", "free_page_reporting", "pressure_feedback")


def fleet_for(run):
    return make_fleet(run.scenario, run.vm_count, run.seed)


def host_capacity(run, specs=None):
    """(capacity_mib, enlarged): memory for VMs, raised so static allocation always fits."""
    specs = fleet_for(run) if specs is None else specs
    requested = int(run.host_memory_gib) * 1024 - HOST_RESERVE_MIB
    allocated = int(sum(s.allocated_mib for s in specs))
    return max(requested, allocated), allocated > requested


def _float(value, default=0.0):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return value if math.isfinite(value) else default


def _int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _clean_series(series):
    clean = {}
    for key, values in (series or {}).items():
        clean[key] = [_float(v) if not isinstance(v, int) else int(v) for v in values]
    return clean


def build_strategies(run):
    strategies = {name: build_strategy(name, **BASELINE_DEFAULTS.get(name, {})) for name in BASELINE_ORDER}
    strategies["memoryos"] = build_strategy(
        "memoryos",
        forecaster=get_forecaster(),
        risk_budget=float(run.risk_budget),
        headroom_pct=float(run.headroom_pct),
    )
    return strategies


def run_benchmark(run):
    """Simulate every strategy on the run's workload and store one result each. Returns the run."""
    started = time.monotonic()
    run.status = BenchmarkRun.Status.RUNNING
    run.error = ""
    run.save(update_fields=["status", "error"])
    try:
        specs = fleet_for(run)
        demand = demand_matrix(specs, run.duration_ticks, run.seed, scenario=run.scenario)
        capacity, _enlarged = host_capacity(run, specs)
        host = HostConfig(capacity_mib=int(capacity))
        summaries = run_comparison(
            specs, demand, host, build_strategies(run), latency_budget_pct=5.0, rng_seed=run.seed
        )
        with transaction.atomic():
            run.results.all().delete()
            for name, row in summaries.items():
                miss = row.get("forecast_miss_rate")
                BenchmarkResult.objects.create(
                    run=run,
                    strategy=name,
                    mean_reclaimed_mib=_float(row.get("mean_reclaimed_mib")),
                    peak_committed_mib=_float(row.get("peak_committed_mib")),
                    effective_density=_float(row.get("effective_density")),
                    density_gain_pct=_float(row.get("density_gain_pct")),
                    p99_latency_ms=_float(row.get("p99_latency_ms")),
                    p99_inflation_pct=_float(row.get("p99_inflation_pct")),
                    oom_kills=_int(row.get("oom_kills")),
                    squeeze_rate=_float(row.get("squeeze_rate")),
                    host_overflow_ticks=_int(row.get("host_overflow_ticks")),
                    emergency_deflates=_int(row.get("emergency_deflates", 0)),
                    forecast_miss_rate=None if miss is None else _float(miss, None),
                    slo_met=bool(row.get("slo_met")),
                    timeseries=_clean_series(row.get("timeseries")),
                )
            run.status = BenchmarkRun.Status.DONE
            run.runtime_ms = int((time.monotonic() - started) * 1000)
            run.save(update_fields=["status", "runtime_ms"])
    except Exception as exc:  # noqa: BLE001 - a failed simulation is stored, never a 500
        logger.exception("Benchmark %s failed", run.pk)
        run.status = BenchmarkRun.Status.FAILED
        run.error = (str(exc) or exc.__class__.__name__)[:300]
        run.runtime_ms = int((time.monotonic() - started) * 1000)
        run.save(update_fields=["status", "error", "runtime_ms"])
    return run
