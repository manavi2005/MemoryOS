"""Policy CI: certify a candidate strategy against recorded demand and stress.

A policy may only be activated on a host after it passes this replay. The
candidate and the current setup (baseline) are each run on three scenarios:

* recorded: the host's recorded demand as is.
* synchronized_burst: every VM jumps by the same share of its allocation at
  the same tick (the case reactive controllers and free page reporting handle worst).
* drift: demand grows linearly over the replay (leaks, traffic growth).

Fresh strategy instances come from zero-argument factories for every run, and
every run uses the same noise seed, so differences come from the policy.
"""

import numpy as np

from .metrics import downsample, static_reference, summarize
from .simulator import simulate
from .workloads import MAX_DEMAND_FRACTION

SCENARIO_NAMES = ("recorded", "synchronized_burst", "drift")
TICKS_PER_HOUR = 360
# Smallest squeeze-rate allowance, so very small risk budgets are not impossible to meet.
MIN_SQUEEZE_ALLOWANCE = 0.002
# Forecast calibration slack: miss rate may reach risk_budget * 1.5 + 0.005.
MISS_RATE_MULTIPLIER = 1.5
MISS_RATE_SLACK = 0.005


def _upper(allocated):
    return MAX_DEMAND_FRACTION * np.asarray(allocated, dtype=np.float64)


def stress_synchronized_burst(demand, allocated, rng, magnitude=0.35, duration_ticks=6, at=None):
    """Return a copy of demand where every VM jumps by magnitude * allocated at the same tick.

    The burst lasts duration_ticks. `at` is the first burst tick; when None it is
    drawn from rng in the middle half of the replay. Values stay within 0.97 * allocated.
    """
    if not magnitude >= 0 or int(duration_ticks) < 0:
        raise ValueError("magnitude must be >= 0 and duration_ticks >= 0")
    demand = np.asarray(demand, dtype=np.float64)
    ticks = demand.shape[0]
    out = demand.copy()
    if ticks == 0:
        return out
    if at is None:
        low, high = ticks // 4, max(ticks // 4 + 1, (3 * ticks) // 4 - int(duration_ticks))
        at = int(rng.integers(low, high))
    at = int(min(max(at, 0), ticks - 1))
    out[at : at + int(duration_ticks)] += magnitude * np.asarray(allocated, dtype=np.float64)
    return np.minimum(out, np.maximum(_upper(allocated), demand))


def stress_drift(demand, allocated, pct_per_hour=15):
    """Return a copy of demand that grows linearly: pct_per_hour percent of its level per hour.

    At tick t the demand is multiplied by 1 + pct_per_hour / 100 * t / 360, then
    clipped to 0.97 * allocated (never below the original demand). Time is
    the first axis, so a (ticks,) or (ticks, n) array keeps its shape.
    """
    if not pct_per_hour >= 0:
        raise ValueError("pct_per_hour must be >= 0")
    demand = np.asarray(demand, dtype=np.float64)
    t = np.arange(demand.shape[0], dtype=np.float64).reshape((-1,) + (1,) * (demand.ndim - 1))
    grown = demand * (1.0 + pct_per_hour / 100.0 * t / TICKS_PER_HOUR)
    return np.minimum(grown, np.maximum(_upper(allocated), demand))


def _gate(name, passed, detail, required=True):
    return {"name": name, "passed": bool(passed), "detail": detail, "required": required}


def certify(
    specs,
    recorded_demand,
    host,
    candidate_factory,
    baseline_factory,
    *,
    risk_budget,
    latency_budget_pct,
    seed=0,
    burst_magnitude=0.35,
    drift_pct_per_hour=15,
):
    """Replay recorded demand plus stress scenarios and decide whether the candidate may go live.

    Required gates: no OOM kills in any scenario; recorded p99 inflation within
    latency_budget_pct; recorded squeeze rate within max(risk_budget, 0.002);
    recorded forecast miss rate within risk_budget * 1.5 + 0.005 when the
    candidate forecasts. One information gate compares reclaimed memory with the
    baseline and never fails. burst_magnitude and drift_pct_per_hour set the
    strength of the two stress scenarios.

    risk_budget is a fraction of intervals (0.02 means 2%), not a percent;
    values outside [0, 1) raise ValueError so a unit mix-up cannot loosen the
    gates. latency_budget_pct is a percent.

    Returns {"passed", "reasons" (one sentence per failed gate), "gates",
    "scenarios": {name: {"candidate": summary, "baseline": summary}},
    "replay_ticks", "timeseries": {name: {"candidate": ..., "baseline": ...}}}.
    """
    if not 0.0 <= float(risk_budget) < 1.0:
        raise ValueError(f"risk_budget is a fraction in [0, 1) (0.02 means 2%), got {risk_budget!r}")
    recorded = np.asarray(recorded_demand, dtype=np.float64)
    allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
    burst_rng = np.random.default_rng([int(seed), 1])
    scenario_demand = {
        "recorded": recorded,
        "synchronized_burst": stress_synchronized_burst(recorded, allocated, burst_rng, magnitude=burst_magnitude),
        "drift": stress_drift(recorded, allocated, pct_per_hour=drift_pct_per_hour),
    }

    scenarios = {}
    timeseries = {}
    for name in SCENARIO_NAMES:
        demand = scenario_demand[name]
        ref_p99, ref_peak, _ = static_reference(specs, demand, host, rng_seed=seed)
        rows, series = {}, {}
        for role, factory in (("candidate", candidate_factory), ("baseline", baseline_factory)):
            result = simulate(specs, demand, factory(), host, rng_seed=seed, record_vm_series=False)
            rows[role] = summarize(
                result,
                capacity_mib=host.capacity_mib,
                static_p99_ms=ref_p99,
                static_peak_committed_mib=ref_peak,
                latency_budget_pct=latency_budget_pct,
            )
            series[role] = downsample(result, max_points=120)
        scenarios[name] = rows
        timeseries[name] = series

    gates = []
    kills = {name: scenarios[name]["candidate"]["oom_kills"] for name in SCENARIO_NAMES}
    total_kills = sum(kills.values())
    kill_text = ", ".join(f"{name.replace('_', ' ')}: {count}" for name, count in kills.items())
    gates.append(
        _gate(
            "no_oom_kills",
            total_kills == 0,
            f"{total_kills} OOM kills across all scenarios ({kill_text}).",
        )
    )

    recorded_row = scenarios["recorded"]["candidate"]
    emergencies = int(recorded_row.get("emergency_deflates", 0))
    gates.append(
        _gate(
            "no_emergency_deflates",
            emergencies == 0,
            f"On recorded demand, guests had to pull memory back from the balloon {emergencies} times "
            "to avoid an out-of-memory kill. Informational: the squeeze-rate and latency gates bound their cost.",
            required=False,
        )
    )
    overflow_ticks = int(recorded_row["host_overflow_ticks"])
    gates.append(
        _gate(
            "no_host_overflow",
            overflow_ticks == 0,
            f"The host ran out of physical memory in {overflow_ticks} recorded intervals.",
        )
    )

    inflation = recorded_row["p99_inflation_pct"]
    gates.append(
        _gate(
            "latency_budget",
            inflation <= latency_budget_pct,
            f"Recorded p99 latency is {inflation:.1f}% above static allocation; the budget is {latency_budget_pct:.1f}%.",
        )
    )

    squeeze = recorded_row["squeeze_rate"]
    allowance = max(float(risk_budget), MIN_SQUEEZE_ALLOWANCE)
    gates.append(
        _gate(
            "squeeze_rate",
            squeeze <= allowance,
            f"VMs were below their working set in {squeeze:.2%} of recorded intervals; the allowance is {allowance:.2%}.",
        )
    )

    miss = recorded_row["forecast_miss_rate"]
    if miss is None:
        gates.append(
            _gate(
                "forecast_calibration",
                True,
                "The candidate scored no forecasts on recorded demand, so there is nothing to calibrate.",
            )
        )
    else:
        limit = float(risk_budget) * MISS_RATE_MULTIPLIER + MISS_RATE_SLACK
        gates.append(
            _gate(
                "forecast_calibration",
                miss <= limit,
                f"Demand exceeded the forecast bound in {miss:.2%} of recorded checks; the limit is {limit:.2%} "
                f"for a risk budget of {float(risk_budget):.2%}.",
            )
        )

    cand_reclaim = recorded_row["mean_reclaimed_mib"]
    base_reclaim = scenarios["recorded"]["baseline"]["mean_reclaimed_mib"]
    difference = cand_reclaim - base_reclaim
    direction = "more" if difference >= 0 else "less"
    gates.append(
        _gate(
            "reclaim_vs_baseline",
            True,
            f"On recorded demand the candidate reclaims {cand_reclaim:,.0f} MiB on average, "
            f"{abs(difference):,.0f} MiB {direction} than the baseline ({base_reclaim:,.0f} MiB).",
            required=False,
        )
    )

    reasons = [gate["detail"] for gate in gates if gate["required"] and not gate["passed"]]
    return {
        "passed": not reasons,
        "reasons": reasons,
        "gates": gates,
        "scenarios": scenarios,
        "replay_ticks": int(recorded.shape[0]),
        "timeseries": timeseries,
    }
