"""Tests for engine.metrics, engine.replay and engine.density."""

import json
import unittest

import numpy as np

from engine.baselines import StaticAllocation, make_baseline
from engine.density import max_density, static_fit_count
from engine.metrics import SUMMARY_KEYS, downsample, run_comparison, summarize
from engine.replay import certify, stress_drift, stress_synchronized_burst
from engine.simulator import simulate
from engine.types import Decision, HostConfig, SimResult, Strategy
from engine.workloads import demand_matrix, make_fleet


class MinLimits(Strategy):
    """Unsafe on purpose: every VM is pushed to its minimum."""

    name = "min_limits"

    def decide(self, obs):
        return Decision(target_limit=np.array(obs.min_mib))


class Forecaster(Strategy):
    """A static strategy that reports fixed forecast misses."""

    name = "forecaster"

    def __init__(self, misses, checks):
        self._stats = (misses, checks)

    def decide(self, obs):
        return Decision(target_limit=np.array(obs.allocated), forecast_upper=np.array(obs.allocated))

    def miss_stats(self):
        return self._stats


def _result(strategy="x", committed=(100.0, 100.0), squeezed=(0, 0), latency=None, n=2, **extra):
    committed = np.asarray(committed, dtype=float)
    ticks = len(committed)
    return SimResult(
        strategy=strategy,
        ticks=ticks,
        n_vms=n,
        start_tick=extra.pop("start_tick", 5),
        allocated_mib=np.full(n, 100.0),
        committed_mib=committed,
        used_mib=committed,
        reclaimed_mib=200.0 - committed,
        host_pressure=np.zeros(ticks),
        squeezed_count=np.asarray(squeezed),
        latency_samples=np.asarray(latency if latency is not None else np.full(ticks * n, 10.0)),
        **extra,
    )


def _fleet(scenario="web_mix", n=10, ticks=300, seed=3):
    specs = make_fleet(scenario, n, seed)
    demand = demand_matrix(specs, ticks, seed, scenario=scenario)
    host = HostConfig(capacity_mib=sum(s.allocated_mib for s in specs))
    return specs, demand, host


class SummarizeTests(unittest.TestCase):
    def test_exact_keys_and_json(self):
        row = summarize(_result(), capacity_mib=1000)
        self.assertEqual(tuple(row), SUMMARY_KEYS)
        json.dumps(row)

    def test_values_and_slo(self):
        result = _result(
            committed=[150.0, 100.0, 50.0, 100.0],
            squeezed=[0, 1, 2, 1],
            latency=np.r_[np.full(7, 10.0), 20.0],
            guest_oom_kills=0,
            forecast_misses=1,
            forecast_checks=8,
        )
        row = summarize(result, capacity_mib=1000, static_p99_ms=10.0, static_peak_committed_mib=200.0,
                        latency_budget_pct=200.0)
        self.assertAlmostEqual(row["mean_reclaimed_mib"], 100.0)
        self.assertAlmostEqual(row["peak_committed_mib"], 150.0)
        self.assertAlmostEqual(row["effective_density"], 2 * 1000 / 150.0)
        self.assertAlmostEqual(row["density_gain_pct"], (200.0 / 150.0 - 1) * 100)
        self.assertAlmostEqual(row["squeeze_rate"], 4 / 8)
        self.assertAlmostEqual(row["forecast_miss_rate"], 1 / 8)
        self.assertAlmostEqual(row["p99_latency_ms"], np.percentile(result.latency_samples, 99))
        self.assertGreater(row["p99_inflation_pct"], 0)
        self.assertTrue(row["slo_met"])

        tight = summarize(result, capacity_mib=1000, static_p99_ms=10.0, latency_budget_pct=5.0)
        self.assertFalse(tight["slo_met"])
        self.assertFalse(summarize(_result(guest_oom_kills=1), capacity_mib=1000)["slo_met"])
        self.assertFalse(summarize(_result(host_overflow_ticks=2), capacity_mib=1000)["slo_met"])

    def test_static_and_missing_references(self):
        row = summarize(_result(strategy="static"), capacity_mib=1000, static_peak_committed_mib=500.0)
        self.assertEqual(row["density_gain_pct"], 0.0)
        row = summarize(_result(), capacity_mib=1000)
        self.assertEqual(row["density_gain_pct"], 0.0)
        self.assertEqual(row["p99_inflation_pct"], 0.0)
        self.assertIsNone(row["forecast_miss_rate"])

    def test_cold_start_ramp_skipped_for_peak(self):
        committed = np.r_[np.full(10, 1000.0), np.full(90, 300.0)]
        cold = _result(committed=committed, squeezed=np.zeros(100), start_tick=0)
        self.assertAlmostEqual(summarize(cold, capacity_mib=1000)["peak_committed_mib"], 300.0)
        self.assertAlmostEqual(summarize(cold, capacity_mib=1000, warmup_ticks=0)["peak_committed_mib"], 1000.0)
        resumed = _result(committed=committed, squeezed=np.zeros(100), start_tick=50)
        self.assertAlmostEqual(summarize(resumed, capacity_mib=1000)["peak_committed_mib"], 1000.0)


class DownsampleTests(unittest.TestCase):
    def test_bucket_means_and_max(self):
        result = _result(committed=np.arange(10, dtype=float), squeezed=[0, 3, 1, 0, 0, 2, 0, 0, 5, 0])
        series = downsample(result, max_points=4)
        self.assertEqual(series["tick"], [5, 8, 11, 14])
        self.assertEqual(series["committed_mib"], [1.0, 4.0, 7.0, 9.0])
        self.assertEqual(series["squeezed_count"], [3, 2, 5, 0])
        self.assertEqual(set(series), {"tick", "committed_mib", "used_mib", "reclaimed_mib", "host_pressure", "squeezed_count"})
        json.dumps(series)

    def test_short_runs_keep_every_tick(self):
        series = downsample(_result(committed=[1.0, 2.0, 3.0], squeezed=[0, 0, 0]), max_points=240)
        self.assertEqual(len(series["tick"]), 3)


class RunComparisonTests(unittest.TestCase):
    def test_static_first_and_added_when_missing(self):
        specs, demand, host = _fleet()
        rows = run_comparison(specs, demand, host, {"reactive_balloon": make_baseline("reactive_balloon"),
                                                    "free_page_reporting": make_baseline("free_page_reporting")})
        self.assertEqual(list(rows), ["static", "reactive_balloon", "free_page_reporting"])
        self.assertEqual(rows["static"]["p99_inflation_pct"], 0.0)
        self.assertEqual(rows["static"]["mean_reclaimed_mib"], 0.0)
        self.assertTrue(rows["static"]["slo_met"])
        for row in rows.values():
            self.assertEqual(set(row), set(SUMMARY_KEYS) | {"timeseries"})
            self.assertLessEqual(len(row["timeseries"]["tick"]), 240)
        self.assertGreater(rows["reactive_balloon"]["mean_reclaimed_mib"], 0)
        self.assertGreater(rows["reactive_balloon"]["density_gain_pct"], 0)
        # Free page reporting never squeezes, so its latency equals static's exactly.
        self.assertEqual(rows["free_page_reporting"]["p99_latency_ms"], rows["static"]["p99_latency_ms"])
        json.dumps(rows)

    def test_static_given_runs_first(self):
        specs, demand, host = _fleet(n=4, ticks=100)
        rows = run_comparison(specs, demand, host, {"pressure_feedback": make_baseline("pressure_feedback"),
                                                    "static": StaticAllocation()})
        self.assertEqual(list(rows), ["static", "pressure_feedback"])

    def test_overcommitted_static_shows_its_own_inflation(self):
        specs, demand, host = _fleet(n=10, ticks=200)
        small = HostConfig(capacity_mib=int(0.4 * host.capacity_mib))
        rows = run_comparison(specs, demand, small, {})
        self.assertGreater(rows["static"]["squeeze_rate"], 0)
        self.assertGreater(rows["static"]["p99_inflation_pct"], 0)


class StressTests(unittest.TestCase):
    def setUp(self):
        self.specs, self.demand, _ = _fleet(n=6, ticks=200)
        self.allocated = np.array([s.allocated_mib for s in self.specs], dtype=float)

    def test_synchronized_burst(self):
        out = stress_synchronized_burst(self.demand, self.allocated, np.random.default_rng(0), at=50)
        self.assertEqual(out.shape, self.demand.shape)
        self.assertTrue(np.all(out <= 0.97 * self.allocated + 1e-9))
        self.assertTrue(np.all(out >= self.demand))
        np.testing.assert_array_equal(out[:50], self.demand[:50])
        np.testing.assert_array_equal(out[56:], self.demand[56:])
        expected = np.minimum(self.demand[50:56] + 0.35 * self.allocated, 0.97 * self.allocated)
        np.testing.assert_allclose(out[50:56], np.maximum(expected, self.demand[50:56]))
        self.assertFalse(np.shares_memory(out, self.demand))
        drawn = stress_synchronized_burst(self.demand, self.allocated, np.random.default_rng(0))
        changed = np.flatnonzero(np.any(drawn != self.demand, axis=1))
        self.assertTrue(50 <= changed.min() and changed.max() < 150)

    def test_drift(self):
        out = stress_drift(self.demand, self.allocated, pct_per_hour=15)
        self.assertTrue(np.all(out <= 0.97 * self.allocated + 1e-9))
        self.assertTrue(np.all(out >= self.demand))
        np.testing.assert_array_equal(out[0], self.demand[0])
        expected = np.minimum(self.demand[180] * 1.075, 0.97 * self.allocated)
        np.testing.assert_allclose(out[180], np.maximum(expected, self.demand[180]))


class CertifyTests(unittest.TestCase):
    def setUp(self):
        self.specs, self.demand, self.host = _fleet(n=8, ticks=240)

    def _certify(self, candidate, **kwargs):
        return certify(self.specs, self.demand, self.host, candidate, StaticAllocation,
                       risk_budget=0.02, latency_budget_pct=5.0, seed=1, **kwargs)

    def test_static_candidate_passes_all_gates(self):
        report = self._certify(StaticAllocation)
        self.assertTrue(report["passed"])
        self.assertEqual(report["reasons"], [])
        self.assertEqual(report["replay_ticks"], 240)
        self.assertEqual(
            [g["name"] for g in report["gates"]],
            ["no_oom_kills",
                "no_emergency_deflates",
                "no_host_overflow", "latency_budget", "squeeze_rate", "forecast_calibration", "reclaim_vs_baseline"],
        )
        self.assertEqual(set(report["scenarios"]), {"recorded", "synchronized_burst", "drift"})
        for rows in report["scenarios"].values():
            self.assertEqual(set(rows), {"candidate", "baseline"})
            self.assertEqual(tuple(rows["candidate"]), SUMMARY_KEYS)
        json.dumps(report)

    def test_unsafe_candidate_fails(self):
        report = self._certify(MinLimits)
        self.assertFalse(report["passed"])
        failed = {g["name"] for g in report["gates"] if not g["passed"]}
        # With deflate-on-OOM the guest is not killed; the policy fails on the
        # emergencies, the latency, and the squeeze rate it causes instead.
        self.assertTrue({"no_emergency_deflates", "latency_budget", "squeeze_rate"} <= failed)
        failed_required = [g for g in report["gates"] if g["required"] and not g["passed"]]
        self.assertEqual(len(report["reasons"]), len(failed_required))
        info = report["gates"][-1]
        self.assertTrue(info["passed"])
        self.assertFalse(info["required"])
        self.assertIn("more", info["detail"])

    def test_forecast_gate_uses_miss_rate(self):
        good = self._certify(lambda: Forecaster(misses=1, checks=100))
        self.assertTrue(good["passed"])
        bad = self._certify(lambda: Forecaster(misses=10, checks=100))
        self.assertFalse(bad["passed"])
        self.assertEqual([g["name"] for g in bad["gates"] if not g["passed"]], ["forecast_calibration"])

    def test_fresh_strategy_per_run(self):
        made = []

        def factory():
            made.append(StaticAllocation())
            return made[-1]

        self._certify(factory)
        self.assertEqual(len(made), 3)
        self.assertEqual(len({id(s) for s in made}), 3)


class DensityTests(unittest.TestCase):
    def test_static_equals_capacity_fit(self):
        specs = make_fleet("web_mix", 60, 2)
        totals = np.cumsum([s.allocated_mib for s in specs])
        capacity = int(totals[20]) + 1
        self.assertEqual(static_fit_count(specs, capacity), 21)
        self.assertEqual(max_density("web_mix", StaticAllocation, capacity, 2, 50, n_high=60), 21)
        self.assertEqual(max_density("web_mix", "static", capacity, 2, 50, n_high=60), 21)

    def test_search_returns_a_fleet_size_meeting_the_slo(self):
        capacity = 32_768
        n = max_density("ai_sandboxes", lambda: make_baseline("free_page_reporting"), capacity, 3, 120,
                        n_low=4, n_high=64)
        self.assertGreaterEqual(n, 4)
        self.assertLessEqual(n, 64)
        specs = make_fleet("ai_sandboxes", n, 3)
        demand = demand_matrix(specs, 120, 3, scenario="ai_sandboxes")
        result = simulate(specs, demand, make_baseline("free_page_reporting"), HostConfig(capacity_mib=capacity),
                          rng_seed=3, record_vm_series=False)
        self.assertEqual(result.host_overflow_ticks, 0)
        # Free page reporting reclaims idle memory, so it beats static's fit count.
        self.assertGreater(n, static_fit_count(make_fleet("ai_sandboxes", 64, 3), capacity))


if __name__ == "__main__":
    unittest.main()
