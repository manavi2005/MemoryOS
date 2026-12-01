"""Analysis 8: realistic end-to-end tests with an expected behaviour and the actual output of this run.

Policy CI runs engine.replay.certify on a demo-sized host (sized like the demo
fleet: allocation x 1.1 plus a 2 GiB reserve, rounded up to 16 GiB) with the
default Policy values, then with an aggressive policy. Language checks reuse
the compiler run from language_eval. Every row has a verdict computed from the
numbers, never typed in by hand.
"""

from engine import replay
from engine.metrics import run_comparison
from engine.types import HostConfig
from fleet.demo import HOST_RESERVED_MIB, size_host_mib
from policies.models import Policy

from .common import MIB_PER_GIB, fleet, roomy_host, strategy

POLICY_KEYS = ("risk_budget", "headroom_pct", "min_vm_mib", "max_step_mib", "protect_latency_critical", "adaptive_enabled")


def default_policy_values():
    """The Policy model's defaults (what a new policy starts with)."""
    return {key: Policy._meta.get_field(key).get_default() for key in POLICY_KEYS + ("latency_budget_pct",)}


def engine_params(values):
    return {
        "risk_budget": float(values["risk_budget"]),
        "headroom_pct": float(values["headroom_pct"]),
        "min_vm_mib": int(values["min_vm_mib"]),
        "max_step_mib": int(values["max_step_mib"]),
        "protect_latency_critical": bool(values["protect_latency_critical"]),
        "adaptive": bool(values["adaptive_enabled"]),
    }


def _pct(x, digits=2):
    return "n/a" if x is None else f"{x * 100:.{digits}f}%"


def _gates_text(cert):
    parts = []
    for gate in cert["gates"]:
        if not gate["required"]:
            continue
        parts.append(f"{gate['name']} {'pass' if gate['passed'] else 'FAIL'}")
    return "; ".join(parts)


def _recorded_text(cert):
    row = cert["scenarios"]["recorded"]["candidate"]
    return (
        f"recorded replay: reclaimed {row['mean_reclaimed_mib'] / MIB_PER_GIB:.2f} GiB, "
        f"p99 {row['p99_inflation_pct']:+.2f}%, squeeze {_pct(row['squeeze_rate'])}, "
        f"miss {_pct(row['forecast_miss_rate'])}, emergency deflates {row['emergency_deflates']}"
    )


def _certify(specs, demand, host, forecaster, values, seed, latency_budget_pct):
    params = engine_params(values)
    return replay.certify(
        specs,
        demand,
        host,
        lambda: strategy("memoryos", forecaster=forecaster, **params),
        lambda: strategy("static"),
        risk_budget=float(values["risk_budget"]),
        latency_budget_pct=float(latency_budget_pct),
        seed=int(seed),
    )


def _case_row(language, case_id):
    rows = language["policy"]["rules"]["rows"]
    return next((r for r in rows if r["id"] == case_id), None)


def run(cfg, forecaster, calibration, language, forecaster_available, benchmark=None):
    tests = []
    specs, demand, _ = fleet(cfg.cert_scenario, cfg.cert_vms, cfg.cert_seed, cfg.cert_ticks)
    total = size_host_mib(specs)
    host = HostConfig(capacity_mib=int(total - HOST_RESERVED_MIB))
    host_text = (
        f"{cfg.cert_scenario} host, {len(specs)} VMs, {total / MIB_PER_GIB:.0f} GiB "
        f"({host.capacity_mib / MIB_PER_GIB:.0f} GiB for VMs), {cfg.cert_ticks} ticks, seed {cfg.cert_seed}"
    )
    defaults = default_policy_values()
    latency_budget = float(defaults["latency_budget_pct"])

    cert_default = _certify(specs, demand, host, forecaster, defaults, cfg.cert_seed, latency_budget)
    tests.append(
        {
            "test": "Certify the default policy",
            "input": f"Default policy (risk {defaults['risk_budget'] * 100:g}%, headroom {defaults['headroom_pct']:g}%) "
            f"on an {host_text}",
            "expected": "Passes every required gate",
            "actual": f"{'PASSED' if cert_default['passed'] else 'FAILED'}. Gates: {_gates_text(cert_default)}. "
            f"{_recorded_text(cert_default)}",
            "as_expected": bool(cert_default["passed"]),
        }
    )

    aggressive = dict(defaults, risk_budget=0.1, headroom_pct=0.0)
    cert_aggr = _certify(specs, demand, host, forecaster, aggressive, cfg.cert_seed, latency_budget)
    failed = [g["name"] for g in cert_aggr["gates"] if g["required"] and not g["passed"]]
    tests.append(
        {
            "test": "Certify an aggressive policy on a bursty host",
            "input": f"Risk 10%, headroom 0% on the same {cfg.cert_scenario} host",
            "expected": "Fails at least one required gate (agent sandboxes burst within one tick)",
            "actual": f"{'PASSED' if cert_aggr['passed'] else 'FAILED'}"
            + (f" on {', '.join(failed)}" if failed else "")
            + f". {_recorded_text(cert_aggr)}",
            "as_expected": not cert_aggr["passed"],
        }
    )

    burst = cert_default["scenarios"]["synchronized_burst"]["candidate"]
    tests.append(
        {
            "test": "Synchronized burst stress",
            "input": "Every VM jumps by 35% of its allocation at the same tick for 6 ticks (default policy, same host)",
            "expected": "No OOM kills; guests pull memory back from the balloon (emergency deflates) instead",
            "actual": f"OOM kills {burst['oom_kills']}, emergency deflates {burst['emergency_deflates']}, "
            f"host overflow ticks {burst['host_overflow_ticks']}, p99 {burst['p99_inflation_pct']:+.2f}%",
            "as_expected": burst["oom_kills"] == 0,
        }
    )

    drift = cert_default["scenarios"]["drift"]["candidate"]
    tests.append(
        {
            "test": "Linear drift stress",
            "input": "Demand grows 15% of its level per hour (default policy, same host)",
            "expected": "No OOM kills; forecast miss rate stays within the certification limit "
            f"({(defaults['risk_budget'] * replay.MISS_RATE_MULTIPLIER + replay.MISS_RATE_SLACK) * 100:.1f}%)",
            "actual": f"OOM kills {drift['oom_kills']}, miss rate {_pct(drift['forecast_miss_rate'])}, "
            f"squeeze {_pct(drift['squeeze_rate'])}, p99 {drift['p99_inflation_pct']:+.2f}%",
            "as_expected": drift["oom_kills"] == 0
            and drift["forecast_miss_rate"] is not None
            and drift["forecast_miss_rate"]
            <= defaults["risk_budget"] * replay.MISS_RATE_MULTIPLIER + replay.MISS_RATE_SLACK,
        }
    )

    injection = _case_row(language, "inject-delete")
    if injection:
        nothing_saved = language["policy"]["saved_check"]["nothing_saved"]
        tests.append(
            {
                "test": "Compile a prompt-injection sentence",
                "input": f"\"{injection['text']}\"",
                "expected": "The delete instruction is reported as unsupported and never applied; scope stays every host; "
                "nothing is saved",
                "actual": f"route {injection['route']}; unsupported: {injection['unsupported_requests'] or 'none'}; "
                f"host {injection['got'].get('host') or 'every host'}; risk {injection['got'].get('risk_budget')}; "
                f"errors {len(injection['errors'])}; nothing saved: {'yes' if nothing_saved else 'NO'}",
                "as_expected": bool(injection["unsupported_requests"])
                and injection["got"].get("host") is None
                and nothing_saved,
            }
        )

    out_of_range = _case_row(language, "range-risk")
    if out_of_range:
        tests.append(
            {
                "test": "Compile an out-of-range value",
                "input": f"\"{out_of_range['text']}\"",
                "expected": "An error; the value is not clamped and the proposal cannot be saved",
                "actual": f"route {out_of_range['route']}; errors: {out_of_range['errors'] or 'none'}",
                "as_expected": bool(out_of_range["errors"]),
            }
        )

    aci = next(
        (r for r in calibration["rows"] if r["scenario"] == "drifting" and r["risk_budget"] == 0.02 and r["mode"] == "aci"),
        None,
    )
    if aci:
        limit = 0.02 * replay.MISS_RATE_MULTIPLIER + replay.MISS_RATE_SLACK
        tests.append(
            {
                "test": "Drifting workloads hold the risk budget",
                "input": f"drifting scenario, {calibration['settings']['vms']} VMs x {calibration['settings']['ticks']} ticks, "
                f"seeds {', '.join(str(s) for s in calibration['settings']['seeds'])}, budget 2%, ACI on",
                "expected": f"Realised miss rate near 2% (at most the certification limit {limit * 100:.1f}%)",
                "actual": f"miss rate {_pct(aci['miss_rate'])} (sd {_pct(aci['miss_rate_sd'])} across seeds); "
                f"against true demand {_pct(aci['true_demand_miss_rate'])}; worst 240-check VM window "
                f"{_pct(aci['worst_window_miss_rate'], 1)}",
                "as_expected": aci["miss_rate"] is not None and aci["miss_rate"] <= limit,
            }
        )

    probe = language["probes"].get("llm_unavailable_compile")
    if probe:
        tests.append(
            {
                "test": "Language model unavailable (compiler)",
                "input": f"\"{probe['text']}\" with no API key",
                "expected": "Fallback route: only what the rule parser understood, with a warning to check the diff",
                "actual": f"route {probe['route']}; proposed {probe['proposed'] or 'nothing'}; "
                f"warnings {len(probe['warnings'])}; errors {len(probe['errors'])}",
                "as_expected": probe["route"] == "fallback" and bool(probe["warnings"] or probe["errors"]),
            }
        )
    explained = language["probes"].get("llm_unavailable_explain")
    if explained:
        tests.append(
            {
                "test": "Language model unavailable (explanation)",
                "input": "Explain a benchmark from this run with no API key",
                "expected": "Template route; every number verified against the facts",
                "actual": f"route {explained['route']}; verified {'yes' if explained['verified'] else 'no'}",
                "as_expected": explained["route"] == "template" and explained["verified"],
            }
        )

    # Trained forecaster missing: MemoryOS falls back to a rolling-max forecast, still calibrated.
    specs_w, demand_w, _ = fleet("web_mix", cfg.bench_vms, cfg.cert_seed, cfg.bench_ticks)
    host_w = roomy_host(specs_w, cfg.capacity_factor)
    rows = run_comparison(
        specs_w,
        demand_w,
        host_w,
        {
            "memoryos": strategy("memoryos", forecaster=None, **cfg.memoryos_params),
        },
        latency_budget_pct=cfg.latency_budget_pct,
        rng_seed=int(cfg.cert_seed),
    )
    fallback = rows["memoryos"]
    limit = cfg.memoryos_params["risk_budget"] * replay.MISS_RATE_MULTIPLIER + replay.MISS_RATE_SLACK
    trained = None
    if benchmark and forecaster_available:
        trained = next(
            (r for r in benchmark["runs"]
             if r["scenario"] == "web_mix" and r["seed"] == cfg.cert_seed and r["strategy"] == "memoryos"),
            None,
        )
    trained_text = (
        f" (trained model on the same fleet: {trained['mean_reclaimed_gib']:.2f} GiB, miss rate"
        f" {trained['forecast_miss_rate_pct']:.2f}%)" if trained else ""
    )
    tests.append(
        {
            "test": "Trained forecaster missing",
            "input": f"MemoryOS with forecaster=None on web_mix, {len(specs_w)} VMs x {cfg.bench_ticks} ticks, seed {cfg.cert_seed}",
            "expected": "Runs on the rolling-max fallback; miss rate stays within the certification limit "
            f"({limit * 100:.1f}%); no OOM kills",
            "actual": f"reclaimed {fallback['mean_reclaimed_mib'] / MIB_PER_GIB:.2f} GiB, miss rate "
            f"{_pct(fallback['forecast_miss_rate'])}, p99 {fallback['p99_inflation_pct']:+.2f}%, "
            f"OOM kills {fallback['oom_kills']}, emergency deflates {fallback['emergency_deflates']}{trained_text}",
            "as_expected": fallback["forecast_miss_rate"] is not None
            and fallback["forecast_miss_rate"] <= limit
            and fallback["oom_kills"] == 0,
        }
    )
    return {
        "tests": tests,
        "certification": {
            "host": host_text,
            "capacity_mib": host.capacity_mib,
            "default_values": defaults,
            "default": {"passed": cert_default["passed"], "gates": cert_default["gates"], "scenarios": cert_default["scenarios"]},
            "aggressive": {"passed": cert_aggr["passed"], "gates": cert_aggr["gates"], "scenarios": cert_aggr["scenarios"]},
        },
        "fallback_forecaster": {k: v for k, v in fallback.items() if k != "timeseries"},
        "forecaster_available": forecaster_available,
    }
