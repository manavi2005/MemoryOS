"""Measure how far the MemoryOS control plane scales on this machine.

Three measurements, all on simulated telemetry:

1. Engine: MemoryOSStrategy.decide per 10-second tick for large fleets, warm
   (the residual windows of the calibration are full) and with the trained
   forecaster when it is installed.
2. Console ingest: fleet.twin_service.controller_step_from_ingest per agent
   report, on a scratch SQLite database created for the run and deleted after it.
   The configured database is never opened.
3. Twin speed: engine.simulator.simulate for one simulated hour of a large host.

Writes docs/evaluation/scale.json and a short summary, docs/evaluation/scale.md.
The default run takes about two to three minutes on a recent laptop.
"""

import gc
import json
import os
import platform
import resource
import shutil
import subprocess
import sys
import tempfile
import time
from contextlib import contextmanager, nullcontext
from pathlib import Path

import numpy as np
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import DEFAULT_DB_ALIAS, connections
from django.test.utils import override_settings
from django.utils import timezone

SCENARIO = "mixed_fleet"
TICK_SECONDS = 10
ENGINE_SIZES = "100,1000,10000,50000"
INGEST_SIZES = "4,32,128,512"
# The calibration keeps 240 residual scores per VM; they are all in place a few
# ticks after tick 240, so measuring after tick 245 measures the steady state.
DEFAULT_TICKS = 260
DEFAULT_MEASURE_LAST = 15
SCRATCH_FILENAME = "measure_scale.sqlite3"


def _sizes(text):
    try:
        sizes = [int(part) for part in str(text).split(",") if part.strip()]
    except ValueError:
        raise CommandError(f"Sizes must be whole numbers separated by commas, not {text!r}.")
    if any(size < 1 for size in sizes):
        raise CommandError("Every size must be at least 1.")
    return sizes


def _ms(seconds):
    return round(float(seconds) * 1000.0, 3)


def _median_ms(samples):
    return _ms(np.median(samples)) if len(samples) else None


def _p95_ms(samples):
    return _ms(np.percentile(samples, 95)) if len(samples) else None


def _max_rss_mib():
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    # macOS reports bytes, Linux reports KiB.
    return round(rss / 2**20 if sys.platform == "darwin" else rss / 1024, 1)


def _sysctl(name):
    try:
        out = subprocess.run(["sysctl", "-n", name], capture_output=True, text=True, timeout=5, check=False)
        return out.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def describe_machine():
    """(one-line description, details) of the CPU, memory and OS this run used."""
    cpu = None
    memory_bytes = None
    if sys.platform == "darwin":
        cpu = _sysctl("machdep.cpu.brand_string")
        mem = _sysctl("hw.memsize")
        memory_bytes = int(mem) if mem and mem.isdigit() else None
        os_name = f"macOS {platform.mac_ver()[0] or platform.release()}"
    else:
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.lower().startswith("model name"):
                    cpu = line.split(":", 1)[1].strip()
                    break
            for line in Path("/proc/meminfo").read_text().splitlines():
                if line.startswith("MemTotal:"):
                    memory_bytes = int(line.split()[1]) * 1024
                    break
        except OSError:
            pass
        os_name = f"{platform.system()} {platform.release()}"
    cpu = cpu or platform.processor() or platform.machine() or "unknown CPU"
    cores = os.cpu_count() or 0
    memory_gib = round(memory_bytes / 2**30) if memory_bytes else None
    parts = [cpu, f"{cores} cores"]
    if memory_gib:
        parts.append(f"{memory_gib} GiB RAM")
    parts.append(f"{os_name} ({platform.machine()})")
    details = {"cpu": cpu, "cores": cores, "memory_gib": memory_gib, "os": os_name, "arch": platform.machine()}
    return ", ".join(parts), details


def _versions():
    import django
    import sqlite3

    versions = {
        "python": platform.python_version(),
        "numpy": np.__version__,
        "django": django.get_version(),
        "sqlite": sqlite3.sqlite_version,
    }
    try:
        import sklearn

        versions["scikit_learn"] = sklearn.__version__
    except ImportError:  # pragma: no cover - scikit-learn is in requirements.txt
        versions["scikit_learn"] = None
    return versions


@contextmanager
def thread_limit(threads):
    """
    Limit the numpy and scikit-learn (OpenMP) thread pools to `threads` inside the
    block (0 leaves the library defaults). Yields what the pools were set to.
    """
    try:
        from threadpoolctl import threadpool_info, threadpool_limits
    except ImportError:  # pragma: no cover - threadpoolctl comes with scikit-learn
        yield "threadpoolctl not installed, thread pools not limited"
        return
    with threadpool_limits(limits=threads) if threads else nullcontext():
        yield sorted({f"{pool.get('internal_api')}: {pool.get('num_threads')}" for pool in threadpool_info()})


# ---------------------------------------------------------------------------
# 1. Engine decide
# ---------------------------------------------------------------------------


def measure_engine_decide(n_vms, ticks, measure_last, seed, forecaster):
    """Time MemoryOSStrategy.decide once per tick for `ticks` ticks of an `n_vms` fleet."""
    from engine.memoryos_strategy import MemoryOSStrategy
    from engine.types import HISTORY_TICKS, HostConfig, Observation
    from engine.workloads import demand_matrix, make_fleet

    specs = make_fleet(SCENARIO, n_vms, seed)
    demand = demand_matrix(specs, ticks, seed, scenario=SCENARIO)
    strategy = MemoryOSStrategy(forecaster=forecaster)
    host = HostConfig(capacity_mib=int(sum(s.allocated_mib for s in specs) * 1.1))
    strategy.reset(specs, host)

    allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
    mins = np.array([min(s.min_mib, s.allocated_mib) for s in specs], dtype=np.float64)
    critical = np.array([s.latency_critical for s in specs], dtype=bool)
    rng = np.random.default_rng(seed + 1)
    estimates = np.maximum(demand * (1.0 + host.wss_noise * rng.standard_normal(demand.shape)), 0.0)
    del demand
    limits = allocated.copy()
    times = []
    cpu_times = []
    for tick in range(ticks):
        estimate = estimates[tick]
        squeezed = estimate > limits
        obs = Observation(
            tick=tick,
            allocated=allocated,
            min_mib=mins,
            latency_critical=critical,
            limit=limits.copy(),
            demand_estimate=estimate,
            history=estimates[max(0, tick - HISTORY_TICKS + 1) : tick + 1],
            squeezed=squeezed,
            shortfall_mib=np.where(squeezed, estimate - limits, 0.0),
            host_pressure=0.0,
            capacity_mib=host.capacity_mib,
            backed_mib=np.minimum(estimate + host.backed_overhead_mib + 200.0, allocated),
            available_mib=np.maximum(limits - estimate, 0.0),
        )
        cpu_started = time.process_time()
        started = time.perf_counter()
        decision = strategy.decide(obs)
        times.append(time.perf_counter() - started)
        cpu_times.append(time.process_time() - cpu_started)
        target = np.clip(np.nan_to_num(decision.target_limit, nan=allocated), mins, allocated)
        limits = np.clip(target, limits - host.inflate_rate_mib, limits + host.deflate_rate_mib)

    warm = np.array(times[-measure_last:])
    conformal = strategy.conformal
    residuals = int(np.median(conformal.score_counts())) if conformal is not None else None
    median_ms = _median_ms(warm)
    return {
        "ticks": ticks,
        "measured_ticks": len(warm),
        "median_ms": median_ms,
        "p95_ms": _p95_ms(warm),
        "first_tick_ms": _ms(times[0]),
        "cpu_ms": _median_ms(np.array(cpu_times[-measure_last:])),
        "cores_busy": round(float(np.sum(cpu_times[-measure_last:]) / max(np.sum(warm), 1e-9)), 2),
        "us_per_vm": round(median_ms * 1000.0 / n_vms, 2),
        "share_of_tick_pct": round(100.0 * median_ms / (TICK_SECONDS * 1000.0), 3),
        "residual_scores_per_vm": residuals,
        "residual_window": int(strategy.residual_window),
        "forecaster": strategy.forecaster_name,
        "max_rss_mib_so_far": _max_rss_mib(),
    }


# ---------------------------------------------------------------------------
# 2. Console ingest on a scratch database
# ---------------------------------------------------------------------------


@contextmanager
def scratch_database(directory, alias=DEFAULT_DB_ALIAS):
    """
    Point `alias` at a new SQLite file in `directory`, migrated from scratch, for
    the duration of the block. The file is deleted afterwards and the configured
    database is never opened. Uses Django's own test-database machinery.
    """
    connection = connections[alias]
    if connection.vendor != "sqlite":
        raise CommandError("The ingest measurement needs SQLite (it builds a scratch SQLite database).")
    path = (Path(directory) / SCRATCH_FILENAME).resolve()
    configured = connection.settings_dict.get("NAME")
    if configured and not connection.creation.is_in_memory_db(configured):
        if Path(str(configured)).resolve() == path:
            raise CommandError(f"Refusing to use the configured database {configured} as the scratch database.")
    path.parent.mkdir(parents=True, exist_ok=True)
    test_settings = connection.settings_dict.setdefault("TEST", {})
    had_test_name = "NAME" in test_settings
    old_test_name = test_settings.get("NAME")
    old_name = connection.settings_dict["NAME"]
    test_settings["NAME"] = str(path)
    try:
        connection.creation.create_test_db(verbosity=0, autoclobber=True, serialize=False)
        try:
            yield path
        finally:
            connection.creation.destroy_test_db(old_name, verbosity=0, keepdb=False)
    finally:
        if had_test_name:
            test_settings["NAME"] = old_test_name
        else:
            test_settings.pop("NAME", None)


def database_settings(alias=DEFAULT_DB_ALIAS):
    """Journal mode, busy timeout and transaction mode of the open connection."""
    connection = connections[alias]
    if connection.vendor != "sqlite":
        return {"engine": connection.vendor}
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode")
        journal = cursor.fetchone()[0]
        cursor.execute("PRAGMA busy_timeout")
        busy = cursor.fetchone()[0]
        cursor.execute("PRAGMA synchronous")
        synchronous = {0: "OFF", 1: "NORMAL", 2: "FULL", 3: "EXTRA"}.get(cursor.fetchone()[0])
    return {
        "engine": "sqlite",
        "file": "scratch file, deleted after the run",
        "journal_mode": journal,
        "synchronous": synchronous,
        "busy_timeout_ms": busy,
        "transaction_mode": getattr(connection, "transaction_mode", None) or "DEFERRED",
    }


def _bench_workspace():
    from django.contrib.auth import get_user_model

    from accounts.workspace import ensure_personal_workspace

    user = get_user_model().objects.create_user(username="scale-measurement", password=None)
    return user, ensure_personal_workspace(user).workspace


def measure_ingest(n_vms, reports, measure_last, seed, user, workspace):
    """Time controller_step_from_ingest for `reports` closed-loop reports of an `n_vms` agent host."""
    from engine.workloads import demand_matrix, make_fleet
    from fleet.models import Host
    from fleet.twin_service import controller_step_from_ingest
    from policies.models import Policy

    specs = make_fleet(SCENARIO, n_vms, seed)
    allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
    host = Host.objects.create(
        workspace=workspace,
        name=f"scale-{n_vms}",
        total_memory_mib=int(allocated.sum() * 1.1) + 2048,
        reserved_memory_mib=2048,
        source=Host.Source.AGENT,
    )
    Policy.objects.create(
        workspace=workspace, name=f"scale policy {n_vms}", host=host, status=Policy.Status.ACTIVE, created_by=user
    )
    demand = demand_matrix(specs, reports, seed, scenario=SCENARIO)
    limits = allocated.copy()
    backed = np.zeros(n_vms)
    times = []
    decide_times = []
    with _timing_decide() as spent:
        for tick in range(reports):
            spent[0] = 0.0
            limits, backed, elapsed = _one_report(
                host, specs, allocated, demand[tick], limits, backed, controller_step_from_ingest
            )
            times.append(elapsed)
            decide_times.append(spent[0])

    host.refresh_from_db()
    state = host.controller_state or {}
    warm = np.array(times[-measure_last:])
    median_ms = _median_ms(warm)
    decide_ms = _median_ms(np.array(decide_times[-measure_last:]))
    return {
        "reports": reports,
        "measured_reports": len(warm),
        "median_ms": median_ms,
        "p95_ms": _p95_ms(warm),
        "first_report_ms": _ms(times[0]),
        "ms_per_vm": round(median_ms / n_vms, 4),
        "host_reports_per_second": round(1000.0 / median_ms, 1),
        "vm_reports_per_second": round(1000.0 * n_vms / median_ms),
        "decide_ms": decide_ms,
        "decide_share_pct": round(100.0 * decide_ms / median_ms, 1) if median_ms else None,
        "controller": state.get("strategy"),
        "controller_state_kib": round(len(json.dumps(state)) / 1024.0, 1),
    }


@contextmanager
def _timing_decide():
    """Add up the time MemoryOSStrategy.decide takes inside the block (into spent[0])."""
    from engine.memoryos_strategy import MemoryOSStrategy

    original = MemoryOSStrategy.decide
    spent = [0.0]

    def timed(self, obs):
        started = time.perf_counter()
        try:
            return original(self, obs)
        finally:
            spent[0] += time.perf_counter() - started

    MemoryOSStrategy.decide = timed
    try:
        yield spent
    finally:
        MemoryOSStrategy.decide = original


def _one_report(host, specs, allocated, demand, limits, backed, step):
    """Build one agent report from the simulated demand, post it to `step`, and apply the targets."""
    working = np.round(demand)
    resident = np.minimum(working + 0.2 * np.maximum(limits - working, 0.0), limits)
    backed = np.minimum(np.maximum(backed, resident), limits)
    available = np.maximum(limits - working, 0.0)
    rows = [
        {
            "vm_id": spec.vm_id,
            "workload": spec.family,
            "allocated_mib": int(allocated[i]),
            "demand_mib": int(working[i]),
            "limit_mib": int(limits[i]),
            "resident_mib": int(resident[i]),
            "backed_mib": int(backed[i]) + 30,
            "available_mib": int(available[i]),
            "instance_id": f"{i}:1",
        }
        for i, spec in enumerate(specs)
    ]
    payload = {"host": {"psi_some_avg10": 0.5}, "vms": rows}
    started = time.perf_counter()
    result = step(host, payload)
    elapsed = time.perf_counter() - started
    targets = {row["vm_id"]: row["limit_mib"] for row in result["targets"]}
    limits = np.array([targets[spec.vm_id] for spec in specs], dtype=np.float64)
    return limits, backed, elapsed


# ---------------------------------------------------------------------------
# 3. Twin speed
# ---------------------------------------------------------------------------


def measure_twin(n_vms, ticks, seed, forecaster):
    """Wall time for engine.simulator.simulate to run `ticks` ticks of an `n_vms` host with MemoryOS."""
    from engine.memoryos_strategy import MemoryOSStrategy
    from engine.simulator import simulate
    from engine.types import HostConfig
    from engine.workloads import demand_matrix, make_fleet

    specs = make_fleet(SCENARIO, n_vms, seed)
    started = time.perf_counter()
    demand = demand_matrix(specs, ticks, seed, scenario=SCENARIO)
    demand_seconds = time.perf_counter() - started
    host = HostConfig(capacity_mib=int(sum(s.allocated_mib for s in specs) * 1.1))
    strategy = MemoryOSStrategy(forecaster=forecaster)
    started = time.perf_counter()
    simulate(specs, demand, strategy, host, rng_seed=[seed, 0], record_decisions=True, record_vm_series=True)
    wall = time.perf_counter() - started
    simulated = ticks * TICK_SECONDS
    return {
        "vms": n_vms,
        "ticks": ticks,
        "simulated_seconds": simulated,
        "simulated_hours": round(simulated / 3600.0, 3),
        "wall_seconds": round(wall, 3),
        "demand_generation_seconds": round(demand_seconds, 3),
        "ms_per_tick": round(wall * 1000.0 / ticks, 2),
        "times_real_time": round(simulated / wall, 1),
        "vm_ticks_per_second": int(n_vms * ticks / wall),
        "recording": "decisions and per-VM series recorded, as advance_host does",
        "forecaster": strategy.forecaster_name,
    }


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------

HONEST_CLAIM = (
    "These are control-plane throughput numbers on simulated telemetry. They show how fast "
    "MemoryOS decides and how many agent reports one Console process can store; they say "
    "nothing about how much memory MemoryOS saves. Storage is the limit, not the algorithm. "
    "Memory savings at equal work on real Firecracker hosts are unproven."
)


def build_notes(result):
    detail = result.get("ingest_detail") or {}
    notes = [
        HONEST_CLAIM,
        f"All telemetry is simulated (the {SCENARIO} scenario in engine/workloads.py). No real host, guest "
        "or Firecracker VM took part in this measurement.",
        f"Engine times are MemoryOSStrategy.decide alone, the median of the last ticks of each run, measured "
        f"{_warmth(result)} They exclude telemetry collection, the database and the network.",
        "Ingest times are fleet.twin_service.controller_step_from_ingest per report, called directly in one "
        "Python process on a scratch SQLite file (WAL, IMMEDIATE transactions). They exclude HTTP parsing, "
        "agent-key checks and rate limits.",
    ]
    if detail:
        largest = max(detail, key=int)
        row = detail[largest]
        if row.get("decide_ms") is not None and row.get("decide_share_pct") is not None:
            notes.append(
                f"At {int(largest):,} VMs per report, the controller decision took {row['decide_ms']:.1f} ms of a "
                f"{row['median_ms']:.1f} ms report ({row['decide_share_pct']:.0f}%). The rest is storage and "
                "bookkeeping: checking the report, loading and saving the controller state as JSON, and writing "
                "telemetry and limits to the database."
            )
    notes += [
        "SQLite allows one writer at a time. With WAL, busy_timeout and IMMEDIATE transactions, a second "
        "process waits for the lock instead of failing with 'database is locked', but more processes do not "
        "add write throughput. This command measures one process; PostgreSQL and several workers were not "
        "measured.",
        "On real hardware, Runs C and D used 24.9% less host memory, but the guests MemoryOS managed did only "
        "about 29% of the work. Run E is invalid. The host never ran short of memory in any real run.",
        "One run on one machine while other programs were running; the load averages are recorded. Expect "
        "differences of several percent between runs.",
    ]
    if not str(result.get("environment", {}).get("forecaster", "")).lower().startswith("quantile"):
        notes.append(
            "The trained forecaster was not installed, so the rolling-max fallback forecast was used. Run "
            "'python manage.py train_forecaster' first to measure the trained model."
        )
    return notes


def _warmth(result):
    """How warm the engine measurement was, in one sentence."""
    engine = result.get("engine_decide_detail") or {}
    rows = list(engine.values())
    if not rows:
        return ""
    ticks = min(row["ticks"] for row in rows)
    full = all(
        row.get("residual_scores_per_vm") is not None and row["residual_scores_per_vm"] >= row.get("residual_window", 0)
        for row in rows
    )
    if full:
        return f"after {ticks} ticks, when every VM's residual window is full (warm)."
    return f"after {ticks} ticks, before the residual windows are full (a shorter run than the default)."


def _where(result):
    if result.get("environment", {}).get("thread_limit") == 1:
        return "In one Python process limited to one thread"
    return "In one Python process"


def _measured(detail):
    return min(row["measured_reports"] for row in detail.values())


def _reports(detail):
    return min(row["reports"] for row in detail.values())


def _number(value, digits=1):
    if value is None:
        return "n/a"
    if isinstance(value, int) or float(value).is_integer() and abs(value) >= 100:
        return f"{int(round(value)):,}"
    return f"{value:,.{digits}f}"


def render_markdown(result):
    env = result["environment"]
    lines = [
        "# How far the control plane scales",
        "",
        "Measured by `python manage.py measure_scale` on "
        f"{result['generated_at'][:10]}. The raw numbers are in [scale.json](scale.json).",
        "",
        "## The honest claim",
        "",
        HONEST_CLAIM,
        "",
    ]
    engine = result.get("engine_decide_detail") or {}
    ingest = result.get("ingest_detail") or {}
    twin = result.get("twin_speed") or {}
    headline = []
    if engine:
        largest = max(engine, key=int)
        row = engine[largest]
        headline.append(
            f"- {_where(result)}, MemoryOS decides for {int(largest):,} simulated VMs in {_number(row['median_ms'])} ms "
            f"per 10-second tick ({_number(row['share_of_tick_pct'], 2)}% of the interval)."
        )
    if ingest and result.get("reports_per_second"):
        capacity = int(result["reports_per_second"]) * TICK_SECONDS
        headline.append(
            f"- One Console process on SQLite stores about {int(result['reports_per_second']):,} VM reports a "
            f"second. At one report per VM every 10 seconds that is about {capacity:,} VMs with the process "
            "fully busy (an estimate from the measured per-report time, before headroom)."
        )
    if twin:
        headline.append(
            f"- The twin replays {twin['simulated_hours']:g} simulated hour of a {twin['vms']:,}-VM host in "
            f"{_number(twin['wall_seconds'])} s, about {_number(twin['times_real_time'], 0)} times real time."
        )
    if headline:
        lines += ["## Headline numbers", ""] + headline + [""]

    if engine:
        lines += [
            "## Engine: one decision per 10-second tick",
            "",
            f"MemoryOSStrategy.decide alone, measured {_warmth(result)} Forecaster: {env.get('forecaster')}.",
            "",
            "| VMs | Median ms per tick | p95 ms | Microseconds per VM | Share of the 10 s tick | "
            "Residual scores per VM |",
            "|---:|---:|---:|---:|---:|---:|",
        ]
        for size in sorted(engine, key=int):
            row = engine[size]
            lines.append(
                f"| {int(size):,} | {_number(row['median_ms'], 2)} | {_number(row['p95_ms'], 2)} | "
                f"{_number(row['us_per_vm'], 2)} | {_number(row['share_of_tick_pct'], 2)}% | "
                f"{row.get('residual_scores_per_vm')} of {row.get('residual_window')} |"
            )
        lines.append("")
    if ingest:
        db = result.get("database") or {}
        lines += [
            "## Console ingest: one agent report",
            "",
            f"controller_step_from_ingest per report, the median of the last {_measured(ingest)} of "
            f"{_reports(ingest)} closed-loop reports per host, on a scratch SQLite database "
            f"(journal mode {db.get('journal_mode')}, {db.get('transaction_mode')} transactions). "
            "HTTP and authentication are not included.",
            "",
            "| VMs per report | Median ms | p95 ms | Host reports per second | VM reports per second | "
            "Controller state KiB |",
            "|---:|---:|---:|---:|---:|---:|",
        ]
        for size in sorted(ingest, key=int):
            row = ingest[size]
            lines.append(
                f"| {int(size):,} | {_number(row['median_ms'])} | {_number(row['p95_ms'])} | "
                f"{_number(row['host_reports_per_second'])} | {_number(row['vm_reports_per_second'])} | "
                f"{_number(row['controller_state_kib'])} |"
            )
        largest = max(ingest, key=int)
        row = ingest[largest]
        lines.append("")
        if row.get("decide_ms") is not None:
            lines += [
                f"In a {int(largest):,}-VM report the controller decision itself took {_number(row['decide_ms'])} ms "
                f"of {_number(row['median_ms'])} ms ({_number(row['decide_share_pct'], 0)}%). The rest is storage "
                "and bookkeeping: the controller state kept as JSON, the telemetry inserts and the per-VM updates. "
                "That is where the next speedups are (compact binary state, bulk updates, PostgreSQL with several "
                "workers). Those are plans, not measurements.",
                "",
            ]
    if twin:
        lines += [
            "## Twin speed",
            "",
            f"engine.simulator.simulate ran {twin['ticks']} ticks ({twin['simulated_hours']:g} simulated hour) "
            f"of a {twin['vms']:,}-VM host in {_number(twin['wall_seconds'], 2)} s, with decisions and per-VM "
            f"series recorded. Generating the demand took another {_number(twin['demand_generation_seconds'], 2)} s. "
            "Through the Console, advancing a twin host is slower because every tick's telemetry is written "
            "to the database.",
            "",
        ]
    lines += ["## Caveats", ""] + [f"- {note}" for note in result.get("notes", [])[1:]] + [""]
    lines += [
        "## Machine and method",
        "",
        f"- Machine: {result['machine']}.",
        f"- Software: Python {env.get('python')}, numpy {env.get('numpy')}, scikit-learn "
        f"{env.get('scikit_learn')}, Django {env.get('django')}, SQLite {env.get('sqlite')}.",
        f"- Thread pools (numpy, scikit-learn): limited to {env.get('thread_limit')} "
        f"({', '.join(env.get('thread_pools') or []) or 'none found'}). Pass `--threads 0` to use every core; "
        "large fleets then decide faster in wall time but use several cores.",
        f"- Load average at start and end: {env.get('load_average_at_start')} and "
        f"{env.get('load_average_at_end')}.",
        f"- Whole run: {_number(env.get('duration_seconds'))} s. Seed {env.get('seed')}.",
        "- Reproduce with `python manage.py measure_scale` (add `--help` for the sizes and tick counts). "
        "It never opens the configured database.",
        "",
    ]
    return "\n".join(lines)


class Command(BaseCommand):
    help = (
        "Measure engine decide time, Console ingest time and twin speed on this machine, on simulated "
        "telemetry, and write docs/evaluation/scale.json and scale.md."
    )

    def add_arguments(self, parser):
        docs = Path(settings.BASE_DIR) / "docs" / "evaluation"
        parser.add_argument("--engine-sizes", default=ENGINE_SIZES, help="Fleet sizes for the engine decide timing.")
        parser.add_argument("--engine-ticks", type=int, default=DEFAULT_TICKS)
        parser.add_argument("--ingest-sizes", default=INGEST_SIZES, help="VMs per agent report for the ingest timing.")
        parser.add_argument("--ingest-reports", type=int, default=DEFAULT_TICKS)
        parser.add_argument("--measure-last", type=int, default=DEFAULT_MEASURE_LAST,
                            help="Ticks or reports at the end of each run that are timed.")
        parser.add_argument("--twin-vms", type=int, default=1000)
        parser.add_argument("--twin-ticks", type=int, default=360, help="360 ticks is one simulated hour.")
        parser.add_argument("--seed", type=int, default=7)
        parser.add_argument("--threads", type=int, default=1,
                            help="Limit numpy and scikit-learn thread pools to this many threads (0: library default).")
        parser.add_argument("--skip-ingest", action="store_true", help="Leave out the database measurement.")
        parser.add_argument("--scratch-dir", default=None,
                            help="Where to put the scratch SQLite file (a new temporary folder by default).")
        parser.add_argument("--render-only", action="store_true",
                            help="Measure nothing: rebuild the notes and scale.md from an existing scale.json.")
        parser.add_argument("--json-out", default=str(docs / "scale.json"))
        parser.add_argument("--md-out", default=str(docs / "scale.md"))

    def handle(self, *args, **options):
        if options["render_only"]:
            self._write(json.loads(Path(options["json_out"]).read_text()), options)
            return
        engine_sizes = _sizes(options["engine_sizes"])
        ingest_sizes = [] if options["skip_ingest"] else _sizes(options["ingest_sizes"])
        measure_last = max(1, int(options["measure_last"]))
        engine_ticks = max(measure_last + 1, int(options["engine_ticks"]))
        ingest_reports = max(measure_last + 1, int(options["ingest_reports"]))
        seed = int(options["seed"])
        if max(ingest_sizes, default=0) > 512:
            raise CommandError("An agent report carries at most 512 VMs.")

        from intelligence.forecasting_service import forecaster_label, get_forecaster

        started = time.perf_counter()
        load_start = [round(x, 2) for x in os.getloadavg()]
        forecaster = get_forecaster()
        machine, machine_details = describe_machine()
        self.stdout.write(f"Machine: {machine}")
        self.stdout.write(f"Forecaster: {forecaster_label()}")

        threads = max(0, int(options["threads"]))
        with thread_limit(threads) as pools:
            engine = {}
            for size in engine_sizes:
                row = measure_engine_decide(size, engine_ticks, measure_last, seed, forecaster)
                engine[str(size)] = row
                self.stdout.write(f"engine decide, {size:,} VMs: {row['median_ms']:.2f} ms per tick")
                gc.collect()

            ingest = {}
            database = None
            if ingest_sizes:
                scratch_root = options["scratch_dir"]
                made_root = scratch_root is None
                if made_root:
                    scratch_root = tempfile.mkdtemp(prefix="memoryos-scale-")
                try:
                    with scratch_database(scratch_root), override_settings(DEBUG=False):
                        database = database_settings()
                        user, workspace = _bench_workspace()
                        for size in ingest_sizes:
                            row = measure_ingest(size, ingest_reports, measure_last, seed, user, workspace)
                            ingest[str(size)] = row
                            self.stdout.write(f"ingest, {size} VMs per report: {row['median_ms']:.1f} ms per report")
                finally:
                    if made_root:
                        shutil.rmtree(scratch_root, ignore_errors=True)

            twin = measure_twin(int(options["twin_vms"]), int(options["twin_ticks"]), seed, forecaster)
            self.stdout.write(
                f"twin: {twin['vms']:,} VMs for {twin['simulated_hours']:g} h in {twin['wall_seconds']:.1f} s"
            )

        # The conservative single figure: the slowest VM-report rate among reports of 32 VMs or more
        # (smaller reports are dominated by fixed per-report overhead).
        rates = [row["vm_reports_per_second"] for size, row in ingest.items() if int(size) >= 32]
        rates = rates or [row["vm_reports_per_second"] for row in ingest.values()]
        result = {
            "schema": 1,
            "generated_at": timezone.now().isoformat(timespec="seconds"),
            "command": "python manage.py measure_scale",
            "simulated_telemetry": True,
            "machine": machine,
            "machine_details": machine_details,
            "engine_decide_ms": {size: row["median_ms"] for size, row in engine.items()},
            "engine_decide_detail": engine,
            "ingest_ms_per_report": {size: row["median_ms"] for size, row in ingest.items()},
            "ingest_detail": ingest,
            "reports_per_second": min(rates) if rates else None,
            "reports_per_second_meaning": (
                "VM reports per second that one Console process stores (one VM's telemetry for one tick is "
                "one VM report), the lowest rate among reports of 32 VMs or more, from the median time per "
                "report. One process, SQLite, no HTTP or authentication."
            ),
            "twin_speed": twin,
            "database": database,
            "environment": {
                **_versions(),
                "forecaster": forecaster_label(),
                "scenario": SCENARIO,
                "seed": seed,
                "tick_seconds": TICK_SECONDS,
                "thread_limit": threads or "library default",
                "thread_pools": pools,
                "load_average_at_start": load_start,
                "load_average_at_end": [round(x, 2) for x in os.getloadavg()],
                "max_rss_mib": _max_rss_mib(),
                "duration_seconds": round(time.perf_counter() - started, 1),
            },
        }
        self._write(result, options)
        self.stdout.write(f"Measured in {result['environment']['duration_seconds']} s")

    def _write(self, result, options):
        result["notes"] = build_notes(result)
        json_out = Path(options["json_out"])
        json_out.parent.mkdir(parents=True, exist_ok=True)
        json_out.write_text(json.dumps(result, indent=2) + "\n")
        md_out = Path(options["md_out"])
        md_out.parent.mkdir(parents=True, exist_ok=True)
        md_out.write_text(render_markdown(result))
        self.stdout.write(self.style.SUCCESS(f"Wrote {json_out} and {md_out}"))
