"""Adversarial tests for the digital twin core: edge cases and malformed input.

Written by an independent reviewer. Each test targets a behaviour that failed
or was unguarded before review: zero-length replays, empty and one-VM fleets,
state saved for a different fleet, non-finite input, an overcommitted host
polluting the static reference, unit mix-ups in the risk budget, and
strategies that misbehave.
"""

import functools
import json
import unittest

import numpy as np

from engine.baselines import PressureFeedback, StaticAllocation, make_baseline
from engine.metrics import SUMMARY_KEYS, reference_host, run_comparison, static_reference, summarize
from engine.replay import certify, stress_drift, stress_synchronized_burst
from engine.simulator import prepare_strategy, simulate
from engine.types import Decision, HostConfig, Strategy, VMSpec
from engine.workloads import demand_matrix, make_fleet


# These tests pin the simulator's basic mechanics (residency, rate limits, the
# capacity allocator, guest OOM counting), so they turn off the guest page cache
# and Firecracker's deflate-on-OOM. engine/tests/test_fidelity.py covers both.
HostConfig = functools.partial(HostConfig, deflate_on_oom=False, page_cache_fill=0.0)

BASELINES = ("static", "reactive_balloon", "free_page_reporting", "pressure_feedback")


def _strict_json(value):
    """json.dumps that fails on NaN or Infinity, like a browser's JSON.parse would."""
    return json.dumps(value, allow_nan=False)


def _fleet(scenario="web_mix", n=6, ticks=240, seed=4):
    specs = make_fleet(scenario, n, seed)
    demand = demand_matrix(specs, ticks, seed, scenario=scenario)
    host = HostConfig(capacity_mib=sum(s.allocated_mib for s in specs))
    return specs, demand, host


class HistoryWriter(Strategy):
    """Misbehaves: tries to overwrite the history it was given."""

    name = "history_writer"

    def decide(self, obs):
        obs.history[-1] = 0.0
        return Decision(target_limit=np.array(obs.allocated))


class NanTargets(Strategy):
    """Returns NaN for every target (a broken forecaster)."""

    name = "nan_targets"

    def decide(self, obs):
        return Decision(target_limit=np.full(len(obs.allocated), np.nan))


class ScalarTarget(Strategy):
    """Returns one number instead of one target per VM."""

    name = "scalar_target"

    def decide(self, obs):
        return Decision(target_limit=np.array([512.0]))


class EmptyAndTinyInputTests(unittest.TestCase):
    def test_zero_tick_replay_does_not_crash_and_is_strict_json(self):
        specs, demand, host = _fleet()
        empty = demand[:0]
        rows = run_comparison(specs, empty, host, {name: make_baseline(name) for name in BASELINES})
        self.assertEqual(list(rows), list(BASELINES))
        _strict_json(rows)
        for row in rows.values():
            self.assertEqual(row["p99_latency_ms"], 0.0)
            self.assertEqual(row["oom_kills"], 0)
        report = certify(specs, empty, host, StaticAllocation, StaticAllocation, risk_budget=0.02, latency_budget_pct=5.0)
        self.assertEqual(report["replay_ticks"], 0)
        self.assertTrue(report["passed"])
        _strict_json(report)

    def test_zero_vm_fleet_is_strict_json(self):
        rows = run_comparison([], np.zeros((50, 0)), HostConfig(capacity_mib=4096),
                              {name: make_baseline(name) for name in BASELINES})
        _strict_json(rows)
        for row in rows.values():
            self.assertEqual(tuple(k for k in row if k != "timeseries"), SUMMARY_KEYS)
        result = simulate([], np.zeros((5, 0)), make_baseline("static"), HostConfig(capacity_mib=1), initial_history=[])
        self.assertEqual(result.final_history.shape, (5, 0))

    def test_single_vm_every_baseline_and_certify(self):
        specs, demand, host = _fleet(scenario="ai_sandboxes", n=1, ticks=400, seed=2)
        for name in BASELINES:
            with self.subTest(strategy=name):
                result = simulate(specs, demand, make_baseline(name), host)
                self.assertEqual(result.limit_mib.shape, (400, 1))
                self.assertTrue(np.all(result.limit_mib >= specs[0].min_mib - 1e-9))
                self.assertTrue(np.all(result.limit_mib <= specs[0].allocated_mib + 1e-9))
                _strict_json(summarize(result, capacity_mib=host.capacity_mib))
        report = certify(specs, demand, host, lambda: make_baseline("reactive_balloon"), StaticAllocation,
                         risk_budget=0.02, latency_budget_pct=5.0)
        self.assertEqual(len(report["gates"]), 7)
        _strict_json(report)

    def test_zero_length_window_at_an_offset(self):
        specs = make_fleet("drifting", 3, 1)
        self.assertEqual(demand_matrix(specs, 0, 1, start_tick=777, scenario="drifting").shape, (0, 3))


class IdleAndBurstingFleetTests(unittest.TestCase):
    def test_all_idle_fleet_is_reclaimed_without_squeezing(self):
        specs = [VMSpec(f"vm-{i}", "idle", 2048, min_mib=256) for i in range(5)]
        demand = np.full((300, 5), 100.0)  # far below every minimum
        host = HostConfig(capacity_mib=5 * 2048)
        for name in ("reactive_balloon", "free_page_reporting", "pressure_feedback"):
            with self.subTest(strategy=name):
                result = simulate(specs, demand, make_baseline(name), host)
                self.assertEqual(result.squeezed_count.sum(), 0)
                self.assertEqual(result.oom_kills, 0)
                # Every VM ends at (or, for bookkeeping, near) its floor: most memory is reclaimed.
                self.assertGreater(result.reclaimed_mib[-1], 0.85 * 5 * 2048)

    def test_everyone_bursting_on_an_overcommitted_host(self):
        specs, demand, _ = _fleet(scenario="ai_sandboxes", n=12, ticks=300, seed=9)
        allocated = np.array([s.allocated_mib for s in specs], dtype=float)
        burst = stress_synchronized_burst(demand, allocated, np.random.default_rng(0), magnitude=0.9, at=150)
        expected = np.minimum(demand[150:156] + 0.9 * allocated, 0.97 * allocated)
        np.testing.assert_allclose(burst[150:156], np.maximum(expected, demand[150:156]))
        self.assertTrue(np.all(burst[150:156] >= 0.9 * allocated))
        host = HostConfig(capacity_mib=int(0.5 * allocated.sum()))
        for name in ("static", "reactive_balloon", "pressure_feedback"):
            with self.subTest(strategy=name):
                result = simulate(specs, burst, make_baseline(name), host)
                # The allocator holds the line: an enforcing strategy never overflows the host.
                self.assertLessEqual(result.limit_mib.sum(axis=1).max(), host.capacity_mib + 1e-6)
                self.assertEqual(result.host_overflow_ticks, 0)
                self.assertGreater(result.guest_oom_kills, 0)
        fpr = simulate(specs, burst, make_baseline("free_page_reporting"), host)
        self.assertGreater(fpr.host_overflow_ticks, 0)
        self.assertGreater(fpr.host_oom_kills, 0)

    def test_extreme_rate_limits(self):
        specs, demand, host = _fleet(scenario="ai_sandboxes", n=6, ticks=200)
        frozen = HostConfig(capacity_mib=host.capacity_mib, inflate_rate_mib=0, deflate_rate_mib=0)
        result = simulate(specs, demand, make_baseline("reactive_balloon"), frozen)
        np.testing.assert_allclose(result.limit_mib, np.broadcast_to(result.limit_mib[0], result.limit_mib.shape))
        # Emergency reclaim is not rate limited, even when the balloon cannot move.
        tight = HostConfig(capacity_mib=host.capacity_mib // 3, inflate_rate_mib=0, deflate_rate_mib=0)
        result = simulate(specs, demand, make_baseline("static"), tight)
        self.assertLessEqual(result.limit_mib.sum(axis=1).max(), tight.capacity_mib + 1e-6)


class MalformedInputTests(unittest.TestCase):
    def test_state_saved_for_another_fleet_size_is_rejected_not_reshaped(self):
        specs, demand, host = _fleet(n=6, ticks=20)
        # (36, 4) has 144 values, which reshape(-1, 6) would silently accept as (24, 6).
        with self.assertRaises(ValueError):
            simulate(specs, demand, make_baseline("free_page_reporting"), host, initial_history=np.full((36, 4), 500.0))
        with self.assertRaises(ValueError):
            simulate(specs, demand, make_baseline("static"), host, initial_limits=[1000.0] * 4)
        with self.assertRaises(ValueError):
            simulate(specs, demand, make_baseline("static"), host, initial_history=[[np.nan] * 6])

    def test_null_initial_limits_start_at_allocation(self):
        specs, demand, host = _fleet(n=3, ticks=10)
        saved = json.loads(json.dumps([None, 700.0, None]))
        result = simulate(specs, demand, make_baseline("static"), host, initial_limits=saved)
        self.assertTrue(np.all(np.isfinite(result.limit_mib)))
        np.testing.assert_allclose(result.limit_mib[0], [specs[0].allocated_mib, 700.0, specs[2].allocated_mib])

    def test_non_finite_or_negative_demand_is_rejected(self):
        specs, demand, host = _fleet(n=3, ticks=10)
        for bad_value in (np.nan, np.inf, -5.0):
            with self.subTest(value=bad_value):
                bad = demand.copy()
                bad[4, 1] = bad_value
                with self.assertRaises(ValueError):
                    simulate(specs, bad, make_baseline("reactive_balloon"), host)

    def test_seed_none_rejected_negative_seed_deterministic(self):
        specs, demand, host = _fleet(n=3, ticks=30)
        with self.assertRaises(ValueError):
            simulate(specs, demand, make_baseline("static"), host, rng_seed=None)
        a = simulate(specs, demand, make_baseline("static"), host, rng_seed=-12345)
        b = simulate(specs, demand, make_baseline("static"), host, rng_seed=-12345)
        np.testing.assert_array_equal(a.latency_samples, b.latency_samples)
        c = simulate(specs, demand, make_baseline("static"), host, rng_seed=[7, 1000])
        self.assertEqual(c.latency_samples.shape, (90,))

    def test_misbehaving_strategies(self):
        specs, demand, host = _fleet(n=3, ticks=10)
        with self.assertRaises(ValueError):  # read-only history
            simulate(specs, demand, HistoryWriter(), host)
        held = simulate(specs, demand, NanTargets(), host, initial_limits=[600.0, 700.0, 800.0])
        np.testing.assert_allclose(held.limit_mib, np.broadcast_to([600.0, 700.0, 800.0], (10, 3)))
        with self.assertRaises(ValueError):
            simulate(specs, demand, ScalarTarget(), host)

    def test_bad_baseline_params(self):
        for name, params in (
            ("reactive_balloon", {"headroom": float("nan")}),
            ("reactive_balloon", {"deflate_trigger": "high"}),
            ("pressure_feedback", {"step_mib": float("inf")}),
            ("pressure_feedback", {"cooldown_ticks": -1}),
            ("free_page_reporting", {"report_delay_ticks": 0}),
        ):
            with self.subTest(name=name, params=params), self.assertRaises(ValueError):
                make_baseline(name, **params)

    def test_pressure_feedback_state_is_robust(self):
        PressureFeedback().set_state({"cooldown": [1, 2]})  # before reset: ignored, no crash
        self.assertEqual(PressureFeedback().get_state(), {"cooldown": []})
        specs, _, host = _fleet(n=3, ticks=10)
        strategy = prepare_strategy(make_baseline("pressure_feedback"), specs, host, {"cooldown": [10**9, -4, None]})
        np.testing.assert_array_equal(strategy.cooldown, [12, 0, 0])


class ReferenceAndCertifyTests(unittest.TestCase):
    def test_static_reference_ignores_host_overcommit(self):
        specs, demand, host = _fleet(n=10, ticks=200)
        small = HostConfig(capacity_mib=int(0.3 * host.capacity_mib))
        ref_small = static_reference(specs, demand, small, rng_seed=3)
        ref_fits = static_reference(specs, demand, host, rng_seed=3)
        self.assertEqual(ref_small[2].host_overflow_ticks, 0)
        self.assertEqual(ref_small[2].oom_kills, 0)
        self.assertEqual(ref_small[2].squeezed_count.sum(), 0)
        self.assertEqual(ref_small[0], ref_fits[0])
        self.assertEqual(ref_small[1], float(host.capacity_mib))
        self.assertEqual(reference_host(specs, host), HostConfig(capacity_mib=host.capacity_mib, enforce_capacity=False))
        # The static row still reports static on the real (overcommitted) host.
        rows = run_comparison(specs, demand, small, {})
        self.assertGreater(rows["static"]["squeeze_rate"], 0)

    def test_certify_rejects_a_percent_risk_budget(self):
        specs, demand, host = _fleet(n=3, ticks=60)
        for budget in (2.0, -0.01, 1.0):
            with self.subTest(budget=budget), self.assertRaises(ValueError):
                certify(specs, demand, host, StaticAllocation, StaticAllocation, risk_budget=budget, latency_budget_pct=5.0)

    def test_stress_functions_keep_shape_and_reject_bad_params(self):
        series = np.full(50, 100.0)
        self.assertEqual(stress_drift(series, 1000.0).shape, (50,))
        self.assertEqual(stress_synchronized_burst(series, 1000.0, np.random.default_rng(0)).shape, (50,))
        with self.assertRaises(ValueError):
            stress_synchronized_burst(series, 1000.0, np.random.default_rng(0), magnitude=-0.5)
        with self.assertRaises(ValueError):
            stress_drift(series, 1000.0, pct_per_hour=float("nan"))


if __name__ == "__main__":
    unittest.main()
