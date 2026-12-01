"""Adversarial tests for the forecasting core: forecasting, conformal, and the MemoryOS strategy.

These target edge cases a live host can produce (one VM, idle or bursting
fleets, empty or broken observations, retried ticks, corrupt saved state,
extreme parameters) rather than the normal path covered elsewhere.
"""

import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

import numpy as np

from engine.conformal import COLD_START_FRACTION, AdaptiveConformal
from engine.forecasting import (
    FEATURE_NAMES,
    QuantileForecaster,
    RollingMaxForecaster,
    make_features,
    make_training_set,
)
from engine.memoryos_strategy import REASON_BACKOFF, MemoryOSStrategy
from engine.types import HISTORY_TICKS, HostConfig, Observation, VMSpec

HAS_TWIN = (
    importlib.util.find_spec("engine.simulator") is not None
    and importlib.util.find_spec("engine.workloads") is not None
)


def make_specs(allocs, critical=(), min_mib=256):
    return [
        VMSpec(vm_id=f"vm{i}", family="web", allocated_mib=int(a), min_mib=min_mib, latency_critical=i in critical)
        for i, a in enumerate(allocs)
    ]


class Loop:
    """
    A tiny host loop: limits follow targets clipped to [min, allocated], one
    tick at a time, with relative estimate noise from a seeded Generator.
    """

    def __init__(self, specs, demand, noise=0.02, seed=0):
        self.specs = specs
        self.demand = np.asarray(demand, dtype=float)
        self.alloc = np.array([s.allocated_mib for s in specs], dtype=float)
        self.mins = np.minimum(np.array([s.min_mib for s in specs], dtype=float), self.alloc)
        self.critical = np.array([s.latency_critical for s in specs], dtype=bool)
        self.limit = self.alloc.copy()
        rng = np.random.default_rng(seed)
        self.estimates = np.maximum(self.demand * (1 + noise * rng.standard_normal(self.demand.shape)), 0.0)

    def observation(self, t):
        d = self.demand[t]
        squeezed = d > self.limit + 1.0
        est = self.estimates[t]
        return Observation(
            tick=t,
            allocated=self.alloc,
            min_mib=self.mins,
            latency_critical=self.critical,
            limit=self.limit.copy(),
            demand_estimate=est.copy(),
            history=self.estimates[max(0, t - HISTORY_TICKS + 1) : t + 1],
            squeezed=squeezed,
            shortfall_mib=np.where(squeezed, np.maximum(est - self.limit, 0.0), 0.0),
            host_pressure=0.0,
            capacity_mib=int(self.alloc.sum()),
        )

    def step(self, strategy, t):
        obs = self.observation(t)
        decision = strategy.decide(obs)
        self.limit = np.clip(decision.target_limit, self.mins, self.alloc)
        return obs, decision


def check_invariants(test, strategy, obs, decision):
    """Properties every MemoryOS decision must have, whatever the input."""
    alloc = np.asarray(obs.allocated, dtype=float)
    n = alloc.shape[0]
    target = decision.target_limit
    test.assertEqual(target.shape, (n,))
    test.assertTrue(np.all(np.isfinite(target)), target)
    test.assertTrue(np.all(np.isfinite(decision.forecast_upper)))
    test.assertTrue(np.all(np.isfinite(decision.risk_level)))
    test.assertTrue(np.all(target <= alloc + 1e-9))
    floor = np.minimum(np.maximum(strategy.min_vm_mib, np.nan_to_num(np.asarray(obs.min_mib, float))), alloc)
    test.assertTrue(np.all(target >= floor - 1e-9), (target, floor))
    test.assertTrue(np.all((decision.forecast_upper >= 0) & (decision.forecast_upper <= alloc + 1e-9)))
    test.assertEqual(len(decision.reasons), n)
    json.dumps(strategy.get_state(), allow_nan=False)


class SingleVmTests(unittest.TestCase):
    def test_one_vm_cold_start_then_calibrates(self):
        specs = make_specs([4096])
        rng = np.random.default_rng(11)
        demand = np.clip(0.3 + 0.03 * rng.standard_normal((400, 1)), 0.05, 0.97) * 4096
        loop = Loop(specs, demand, seed=11)
        strategy = MemoryOSStrategy(max_step_mib=8192)
        strategy.reset(specs, HostConfig(capacity_mib=4096))
        uppers, points = [], []
        for t in range(400):
            obs, decision = loop.step(strategy, t)
            check_invariants(self, strategy, obs, decision)
            uppers.append(decision.forecast_upper[0])
            points.append(strategy._pending[t][0][0])
        point_first = RollingMaxForecaster().predict_mib(loop.estimates[:1], np.array([4096.0]))[0]
        # Before any score exists the bound is the point plus the cold-start fraction.
        self.assertAlmostEqual(uppers[0], min(point_first + COLD_START_FRACTION * 4096, 4096))
        # With a single VM the pooled scores stay under min_scores for a while, so the
        # bound never drops below the cold-start fraction above the point in that period.
        for t in range(1, 30):
            history = loop.estimates[max(0, t - HISTORY_TICKS + 1) : t + 1]
            point = RollingMaxForecaster().predict_mib(history, np.array([4096.0]))[0]
            self.assertGreaterEqual(uppers[t] + 1e-9, min(point + COLD_START_FRACTION * 4096, 4096))
        # Later the calibrated margin above the point is tighter than the cold-start margin.
        self.assertLess(np.mean(np.array(uppers[-100:]) - np.array(points[-100:])), COLD_START_FRACTION * 4096)
        misses, checks = strategy.miss_stats()
        self.assertEqual(checks, 400 - 2)
        self.assertLess(misses / checks, 0.06)


class FleetExtremesTests(unittest.TestCase):
    def setUp(self):
        self.allocs = [1024, 2048, 4096, 8192]
        self.specs = make_specs(self.allocs, min_mib=300)
        self.host = HostConfig(capacity_mib=sum(self.allocs))

    def test_all_vms_idle_settle_at_the_floor(self):
        demand = np.full((300, 4), 32.0)
        loop = Loop(self.specs, demand, seed=1)
        strategy = MemoryOSStrategy(min_vm_mib=256, max_step_mib=8192)
        strategy.reset(self.specs, self.host)
        for t in range(300):
            obs, decision = loop.step(strategy, t)
            check_invariants(self, strategy, obs, decision)
        # The VM's own min_mib (300) is above min_vm_mib (256), so it wins.
        np.testing.assert_allclose(decision.target_limit, 300.0)
        misses, checks = strategy.miss_stats()
        self.assertEqual(checks, 4 * (300 - 2))
        self.assertLess(misses / checks, 2 * 0.02)  # estimate noise alone causes some misses

    def test_all_vms_burst_at_once(self):
        alloc = np.array(self.allocs, dtype=float)
        demand = np.tile(0.10 * alloc, (400, 1))
        demand[120:140] = 0.95 * alloc  # every VM jumps to 95% at the same tick
        loop = Loop(self.specs, demand, seed=2)
        strategy = MemoryOSStrategy(backoff_ticks=6)
        strategy.reset(self.specs, self.host)
        for t in range(120):
            loop.step(strategy, t)
        self.assertTrue(np.all(loop.limit < 0.6 * alloc))  # memory was reclaimed while idle

        obs, decision = loop.step(strategy, 120)
        check_invariants(self, strategy, obs, decision)
        self.assertTrue(obs.squeezed.all())
        self.assertEqual(decision.reasons, [REASON_BACKOFF] * 4)
        # Room for the observed demand next tick, at once (no step limit on returns).
        expected = np.minimum(np.maximum(obs.demand_estimate, obs.limit + obs.shortfall_mib) * 1.1, alloc)
        np.testing.assert_array_less(expected - 1e-6, decision.target_limit)

        for t in range(121, 126):  # rest of the back-off: limits never fall
            before = loop.limit.copy()
            obs, decision = loop.step(strategy, t)
            check_invariants(self, strategy, obs, decision)
            self.assertTrue(np.all(decision.target_limit >= before - 1e-9))
            self.assertEqual(decision.reasons, [REASON_BACKOFF] * 4)
        for t in range(126, 400):
            obs, decision = loop.step(strategy, t)
            check_invariants(self, strategy, obs, decision)
        # Reclaimed again once the burst residuals stop dominating the calibration window.
        # (This takes a while: right after a burst the bound stays near the allocation.)
        self.assertTrue(np.all(loop.limit < 0.6 * alloc))

    def test_extreme_parameters_keep_invariants(self):
        rng = np.random.default_rng(5)
        alloc = np.array(self.allocs, dtype=float)
        demand = np.clip(rng.uniform(0.05, 0.9, (150, 4)), 0.05, 0.97) * alloc
        variants = [
            {"risk_budget": 0.001},
            {"risk_budget": 0.2, "headroom_pct": 0.0},
            {"risk_budget": 0.9},  # above the alpha_t clip range
            {"headroom_pct": 50.0},
            {"max_step_mib": 1},
            {"min_vm_mib": 100_000},  # above every allocation: the floor becomes the allocation
            {"backoff_ticks": 0},
            {"residual_window": 1},
            {"aci_gamma": 5.0},
            {"adaptive": False, "risk_budget": 0.5},
        ]
        for params in variants:
            with self.subTest(**params):
                loop = Loop(self.specs, demand, seed=5)
                strategy = MemoryOSStrategy(**params)
                strategy.reset(self.specs, self.host)
                for t in range(150):
                    obs, decision = loop.step(strategy, t)
                    check_invariants(self, strategy, obs, decision)
                    self.assertTrue(np.all((decision.risk_level >= 0.001 - 1e-12) & (decision.risk_level <= 0.5)))
                    if "max_step_mib" in params:
                        self.assertTrue(np.all(decision.target_limit >= obs.limit - 1 - 1e-9))
                if "min_vm_mib" in params:
                    np.testing.assert_allclose(decision.target_limit, alloc)

    def test_invalid_parameters_are_rejected(self):
        nan = float("nan")
        for params in (
            {"risk_budget": 0.0},
            {"risk_budget": nan},
            {"headroom_pct": -1},
            {"headroom_pct": nan},
            {"min_vm_mib": nan},
            {"max_step_mib": 0},
            {"max_step_mib": nan},
            {"backoff_ticks": -1},
            {"residual_window": 0},
            {"aci_gamma": 0.0},
            {"aci_gamma": nan},
        ):
            with self.subTest(**params), self.assertRaises(ValueError):
                MemoryOSStrategy(**params)


class BrokenObservationTests(unittest.TestCase):
    def setUp(self):
        self.alloc = np.array([1024.0, 2048.0, 4096.0])
        self.specs = make_specs(self.alloc)
        self.host = HostConfig(capacity_mib=int(self.alloc.sum()))

    def obs(self, tick, history, estimate=None, limit=None, squeezed=None, shortfall=None):
        n = 3
        history = np.asarray(history, dtype=float)
        if estimate is None:
            estimate = history[-1] if history.ndim == 2 and len(history) else np.full(n, 300.0)
        return Observation(
            tick=tick,
            allocated=self.alloc,
            min_mib=np.full(n, 256.0),
            latency_critical=np.zeros(n, dtype=bool),
            limit=self.alloc.copy() if limit is None else np.asarray(limit, dtype=float),
            demand_estimate=np.asarray(estimate, dtype=float),
            history=history,
            squeezed=np.zeros(n, dtype=bool) if squeezed is None else np.asarray(squeezed),
            shortfall_mib=np.zeros(n) if shortfall is None else np.asarray(shortfall, dtype=float),
            host_pressure=0.0,
            capacity_mib=int(self.alloc.sum()),
        )

    def fresh(self, **params):
        strategy = MemoryOSStrategy(**params)
        strategy.reset(self.specs, self.host)
        return strategy

    def test_zero_length_history_uses_the_current_estimate(self):
        estimate = np.array([300.0, 500.0, 900.0])
        a = self.fresh().decide(self.obs(0, np.zeros((0, 3)), estimate=estimate))
        b = self.fresh().decide(self.obs(0, estimate[None, :], estimate=estimate))
        np.testing.assert_array_equal(a.target_limit, b.target_limit)
        np.testing.assert_array_equal(a.forecast_upper, b.forecast_upper)
        # A 1-D empty history works too.
        c = self.fresh().decide(self.obs(0, np.zeros(0), estimate=estimate))
        np.testing.assert_array_equal(a.target_limit, c.target_limit)

    def test_missing_values_never_produce_nan_or_unsafe_limits(self):
        strategy = self.fresh(max_step_mib=8192)
        rng = np.random.default_rng(9)
        full = np.clip(0.3 + 0.02 * rng.standard_normal((80, 3)), 0, 1) * self.alloc
        for t in range(80):
            history = full[max(0, t - HISTORY_TICKS + 1) : t + 1].copy()
            history[:, 0] = np.nan  # VM 0 never reports
            if t % 7 == 0:
                history[-1, 1] = np.inf  # VM 1 sometimes reports garbage
            history[0, 2] = -50.0  # a negative estimate at the oldest tick
            limit = self.alloc.copy()
            limit[2] = np.nan if t == 40 else limit[2]
            shortfall = np.array([0.0, np.nan, 0.0])
            obs = self.obs(t, history, limit=limit, shortfall=shortfall, squeezed=[False, t == 50, False])
            decision = strategy.decide(obs)
            check_invariants(self, strategy, obs, decision)
        # VM 0 has no good estimate at all: it is not reclaimed and never scored.
        self.assertEqual(decision.target_limit[0], 1024.0)
        self.assertEqual(int(strategy.conformal.checks[0]), 0)
        self.assertGreater(int(strategy.conformal.checks[2]), 0)
        state = json.loads(json.dumps(strategy.get_state(), allow_nan=False))
        restored = self.fresh(max_step_mib=8192)
        self.assertTrue(restored.set_state(state))

    def test_forecaster_returning_nan_or_out_of_range_is_contained(self):
        class Broken:
            name = "broken"

            def predict_mib(self, history, allocated):
                return np.array([np.nan, -500.0, 1e12])

        strategy = self.fresh(forecaster=Broken())
        history = np.full((10, 3), 400.0)
        decision = strategy.decide(self.obs(0, history))
        check_invariants(self, strategy, self.obs(0, history), decision)
        point = strategy._pending[0][0]
        np.testing.assert_allclose(point, [400.0, 0.0, 4096.0])  # NaN falls back to rolling max

        class WrongLength:
            def predict_mib(self, history, allocated):
                return np.zeros(2)

        with self.assertRaises(ValueError):
            self.fresh(forecaster=WrongLength()).decide(self.obs(0, history))

    def test_history_for_the_wrong_number_of_vms_is_rejected(self):
        with self.assertRaises(ValueError):
            self.fresh().decide(self.obs(0, np.full((5, 2), 100.0), estimate=np.full(3, 100.0)))


class TickOrderTests(unittest.TestCase):
    def setUp(self):
        self.allocs = [1024, 2048, 4096]
        self.specs = make_specs(self.allocs)
        self.host = HostConfig(capacity_mib=sum(self.allocs))
        rng = np.random.default_rng(4)
        self.demand = np.clip(0.3 + 0.05 * rng.standard_normal((120, 3)), 0.05, 0.97) * np.array(self.allocs)

    def test_retried_tick_gives_the_same_decision_and_keeps_learning(self):
        loop = Loop(self.specs, self.demand, seed=4)
        strategy = MemoryOSStrategy()
        strategy.reset(self.specs, self.host)
        for t in range(60):
            loop.step(strategy, t)
        squeezed_obs = loop.observation(60)
        squeezed_obs.squeezed = np.array([False, True, False])
        first = strategy.decide(squeezed_obs)
        stats, counts = strategy.miss_stats(), strategy.conformal.score_counts().tolist()
        retry = strategy.decide(squeezed_obs)  # the same request delivered twice
        np.testing.assert_array_equal(first.target_limit, retry.target_limit)
        self.assertEqual(first.reasons, retry.reasons)
        self.assertEqual(strategy.miss_stats(), stats)  # not wiped, not double counted
        self.assertEqual(strategy.conformal.score_counts().tolist(), counts)
        # The back-off still lasts its full 6 ticks (60 .. 65) despite the retry.
        loop.limit = np.clip(first.target_limit, loop.mins, loop.alloc)
        for t in range(61, 66):
            _, decision = loop.step(strategy, t)
            self.assertEqual(decision.reasons[1], REASON_BACKOFF, t)
        _, decision = loop.step(strategy, 66)
        self.assertNotEqual(decision.reasons[1], REASON_BACKOFF)

    def test_backoff_counts_ticks_of_time_across_gaps(self):
        loop = Loop(self.specs, self.demand, seed=4)
        strategy = MemoryOSStrategy(backoff_ticks=6)
        strategy.reset(self.specs, self.host)
        for t in range(40):
            loop.step(strategy, t)
        obs = loop.observation(40)
        obs.squeezed = np.array([True, False, False])
        strategy.decide(obs)
        self.assertEqual(strategy.decide(loop.observation(45)).reasons[0], REASON_BACKOFF)
        self.assertNotEqual(strategy.decide(loop.observation(46)).reasons[0], REASON_BACKOFF)

    def test_time_going_backwards_starts_fresh(self):
        loop = Loop(self.specs, self.demand, seed=4)
        strategy = MemoryOSStrategy()
        strategy.reset(self.specs, self.host)
        for t in range(50):
            loop.step(strategy, t)
        self.assertGreater(strategy.miss_stats()[1], 0)
        strategy.decide(loop.observation(10))
        self.assertEqual(strategy.miss_stats(), (0, 0))


class CorruptStateTests(unittest.TestCase):
    def setUp(self):
        self.allocs = [1024, 2048]
        self.specs = make_specs(self.allocs)
        self.host = HostConfig(capacity_mib=sum(self.allocs))
        rng = np.random.default_rng(8)
        self.demand = np.clip(0.3 + 0.05 * rng.standard_normal((80, 2)), 0.05, 0.97) * np.array(self.allocs)

    def trained(self, ticks=40):
        loop = Loop(self.specs, self.demand, seed=8)
        strategy = MemoryOSStrategy()
        strategy.reset(self.specs, self.host)
        for t in range(ticks):
            loop.step(strategy, t)
        return strategy, loop

    def test_corrupt_state_is_ignored_and_never_raises(self):
        good, loop = self.trained()
        base = json.loads(json.dumps(good.get_state()))
        corruptions = {
            "not a dict": ["version", 1],
            "missing conformal": {k: v for k, v in base.items() if k != "conformal"},
            "n is text": {**base, "n": "two"},
            "n is None": {**base, "n": None},
            "negative n": {**base, "n": -1},
            "short alpha_t": {**base, "conformal": {**base["conformal"], "alpha_t": [0.02]}},
            "extra score rows": {**base, "conformal": {**base["conformal"], "scores": [[0.1]] * 3}},
            "text score": {**base, "conformal": {**base["conformal"], "scores": [["x"], []]}},
            "short pending": {**base, "pending": [{"tick": 39, "point": [1.0], "upper": [2.0, 3.0]}]},
            "pending not rows": {**base, "pending": {"39": [1, 2]}},
            "recent missing estimate": {**base, "recent": [{"tick": 39}]},
            "backoff text": {**base, "backoff_until": ["x", 0]},
            "backoff short": {**base, "backoff_until": [0]},
            "last_tick text": {**base, "last_tick": "yesterday"},
            "conformal not dict": {**base, "conformal": [1, 2, 3]},
        }
        for label, state in corruptions.items():
            with self.subTest(label):
                strategy = MemoryOSStrategy()
                strategy.reset(self.specs, self.host)
                self.assertFalse(strategy.set_state(state))
                # Left exactly as reset() made it: decides like a brand-new controller.
                reference = MemoryOSStrategy()
                reference.reset(self.specs, self.host)
                obs = loop.observation(40)
                a, b = strategy.decide(obs), reference.decide(obs)
                np.testing.assert_array_equal(a.target_limit, b.target_limit)
                self.assertEqual(strategy.miss_stats(), (0, 0))

    def test_failed_restore_keeps_a_live_controller_unchanged(self):
        strategy, loop = self.trained()
        twin, _ = self.trained()
        self.assertFalse(strategy.set_state({"version": 1, "n": 2, "conformal": {"n": 2, "alpha_t": [1]}}))
        a, b = strategy.decide(loop.observation(40)), twin.decide(loop.observation(40))
        np.testing.assert_array_equal(a.target_limit, b.target_limit)
        self.assertEqual(strategy.miss_stats(), twin.miss_stats())

    def test_state_with_unknown_estimates_round_trips(self):
        strategy, loop = self.trained()
        obs = loop.observation(40)
        obs.demand_estimate = np.array([np.nan, obs.demand_estimate[1]])
        strategy.decide(obs)
        state = strategy.get_state()
        text = json.dumps(state, allow_nan=False)
        self.assertIn("null", text)
        restored = MemoryOSStrategy()
        restored.reset(self.specs, self.host)
        self.assertTrue(restored.set_state(json.loads(text)))
        for t in range(41, 80):
            a = strategy.decide(loop.observation(t))
            b = restored.decide(loop.observation(t))
            np.testing.assert_array_equal(a.target_limit, b.target_limit)
        self.assertEqual(strategy.miss_stats(), restored.miss_stats())

    def test_legacy_countdown_backoff_is_understood(self):
        strategy, loop = self.trained()
        state = strategy.get_state()
        del state["backoff_until"]
        state["backoff"] = [3, 0]  # three more decisions of back-off for VM 0 after tick 39
        restored = MemoryOSStrategy()
        restored.reset(self.specs, self.host)
        self.assertTrue(restored.set_state(state))
        reasons = [restored.decide(loop.observation(t)).reasons[0] for t in range(40, 44)]
        self.assertEqual(reasons[:3], [REASON_BACKOFF] * 3)
        self.assertNotEqual(reasons[3], REASON_BACKOFF)


class ConformalEdgeTests(unittest.TestCase):
    def test_set_state_rejects_wrong_lengths_without_changing_anything(self):
        conf = AdaptiveConformal(2, 0.05, min_scores=1)
        for _ in range(10):
            conf.update([0.0, 0.0], [1.0, 1.0], [0.5, 2.0])
        before = conf.get_state()
        for field, value in (("alpha_t", [0.1]), ("scores", [[0.1]]), ("misses", [1, 2, 3]), ("scale", [])):
            with self.subTest(field), self.assertRaises(ValueError):
                conf.set_state({**before, field: value})
            self.assertEqual(conf.get_state(), before)

    def test_set_state_drops_scores_that_are_not_numbers(self):
        conf = AdaptiveConformal(1, 0.1, min_scores=1, adaptive=False)
        conf.set_state({"n": 1, "alpha": 0.1, "alpha_t": [None], "scores": [[0.1, None, 0.2, float("nan")]]})
        self.assertEqual(conf.score_counts().tolist(), [2])
        self.assertEqual(conf.alpha_t.tolist(), [0.1])
        upper, _ = conf.bound([0.0])
        self.assertTrue(np.isfinite(upper).all())

    def test_window_of_one_and_negative_gamma(self):
        conf = AdaptiveConformal(1, 0.05, window=1, min_scores=1)
        for s in (0.3, 0.1):
            conf.update([0.0], [9.0], [s])
        upper, _ = conf.bound([0.0])
        self.assertAlmostEqual(upper[0], 0.1 + conf.margin)  # one score, level above 1
        with self.assertRaises(ValueError):
            AdaptiveConformal(1, 0.05, gamma=-0.01)

    def test_zero_vms(self):
        conf = AdaptiveConformal(0, 0.05)
        upper, alpha_t = conf.bound(np.zeros(0), np.zeros(0))
        self.assertEqual(upper.shape, (0,))
        self.assertEqual(conf.update(np.zeros(0), np.zeros(0), np.zeros(0)).shape, (0,))
        json.dumps(conf.get_state(), allow_nan=False)


class ForecasterEdgeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        rng = np.random.default_rng(2)
        alloc = np.array([1024.0, 2048.0, 4096.0, 8192.0])
        demand = np.clip(0.3 + 0.1 * rng.standard_normal((600, 4)), 0.05, 0.97) * alloc
        X, y = make_training_set(demand, alloc, rng=np.random.default_rng(2))
        cls.X = X
        cls.model = QuantileForecaster(max_iter=40).fit(X, y)

    def test_wrong_feature_width_is_rejected_on_the_fast_path(self):
        self.assertTrue(self.model.uses_fast_path)
        for width in (len(FEATURE_NAMES) - 1, len(FEATURE_NAMES) + 1):
            with self.subTest(width=width), self.assertRaises(ValueError):
                self.model.predict_normalized(np.zeros((3, width)))

    def test_missing_features_match_scikit_learn(self):
        X = self.X[:400].copy()
        X[np.random.default_rng(0).random(X.shape) < 0.25] = np.nan
        np.testing.assert_allclose(self.model.predict_normalized(X), self.model.model.predict(X), atol=1e-9)

    def test_zero_vms_and_zero_allocation(self):
        self.assertEqual(self.model.predict_mib(np.zeros((5, 0)), np.zeros(0)).shape, (0,))
        pred = self.model.predict_mib(np.full((5, 2), 10.0), np.array([0.0, 1024.0]))
        self.assertEqual(pred[0], 0.0)
        self.assertTrue(np.all(np.isfinite(make_features(np.full((5, 2), 10.0), np.array([0.0, 1024.0])))))

    def test_training_set_edge_cases(self):
        alloc = np.array([1024.0])
        X, y = make_training_set(np.full((2, 1), 100.0), alloc)  # T <= horizon
        self.assertEqual(X.shape, (0, len(FEATURE_NAMES)))
        self.assertEqual(y.shape, (0,))
        with self.assertRaises(ValueError):
            make_training_set(np.full((10, 1), 100.0), alloc, horizon=0)
        X, y = make_training_set(np.full((10, 1), 100.0), alloc, horizon=1)
        self.assertEqual(X.shape[0], 9)

    def test_save_is_atomic_and_overwrites_cleanly(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "models" / "forecaster.joblib"
            self.model.save(path)
            self.model.save(path)  # overwrite an existing model
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()), ["forecaster.joblib", "forecaster.json"])
            loaded = QuantileForecaster.load(path)
            np.testing.assert_array_equal(loaded.predict_normalized(self.X[:50]), self.model.predict_normalized(self.X[:50]))

    def test_train_default_forecaster_rejects_bad_sizes_before_working(self):
        from engine.forecasting import train_default_forecaster

        for kwargs in ({"n_test_seeds": 0}, {"n_train_seeds": 0}, {"n_train_seeds": 501}, {"ticks": 4}, {"scenarios": []}):
            with self.subTest(**{k: str(v) for k, v in kwargs.items()}), self.assertRaises(ValueError):
                train_default_forecaster(**kwargs)


@unittest.skipUnless(HAS_TWIN, "engine.simulator / engine.workloads are not available yet")
class TwinEdgeTests(unittest.TestCase):
    def test_single_vm_fleet_in_the_twin_and_resume(self):
        from engine.simulator import prepare_strategy, simulate
        from engine.workloads import demand_matrix, make_fleet

        specs = make_fleet("ai_sandboxes", 1, 4)
        demand = demand_matrix(specs, 600, 4)
        host = HostConfig(capacity_mib=specs[0].allocated_mib)
        whole = simulate(specs, demand, MemoryOSStrategy(), host, rng_seed=4)
        self.assertEqual(whole.forecast_checks, 600 - 2)
        self.assertLess(whole.forecast_misses / whole.forecast_checks, 0.08)
        json.dumps(whole.strategy_state, allow_nan=False)

        # Two halves with saved state give the same limits as one run (same noise seed per half
        # differs from the whole run, so compare the halves with a second pair of halves).
        def halves():
            first = simulate(specs, demand[:300], MemoryOSStrategy(), host, rng_seed=1)
            state = json.loads(json.dumps(first.strategy_state, allow_nan=False))
            strategy = prepare_strategy(MemoryOSStrategy(), specs, host, state)
            second = simulate(
                specs,
                demand[300:],
                strategy,
                host,
                start_tick=300,
                initial_limits=first.final_limits,
                initial_history=first.final_history,
                rng_seed=2,
                resume=True,
            )
            return second

        a, b = halves(), halves()
        np.testing.assert_array_equal(a.limit_mib, b.limit_mib)
        self.assertEqual(a.forecast_checks, 600 - 2)  # cumulative across the resume


if __name__ == "__main__":
    unittest.main()
