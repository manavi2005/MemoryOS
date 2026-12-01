"""Tests for engine.memoryos_strategy.MemoryOSStrategy."""

import importlib.util
import json
import unittest

import numpy as np

from engine.forecasting import HORIZON, QuantileForecaster, make_training_set
from engine.memoryos_strategy import REASON_BACKOFF, REASON_LATENCY_CRITICAL, MemoryOSStrategy
from engine.strategies import build_strategy
from engine.types import HISTORY_TICKS, Decision, HostConfig, Observation, VMSpec

HAS_TWIN = (
    importlib.util.find_spec("engine.simulator") is not None
    and importlib.util.find_spec("engine.workloads") is not None
)


# The controller before hysteresis: lowers at once, no deadband. Tests of other
# mechanisms use it so they test only that mechanism.
NO_HYSTERESIS = {"inflate_dwell_ticks": 1, "min_reclaim_mib": 0.0}


def make_specs(allocs, critical=()):
    return [
        VMSpec(vm_id=f"vm{i}", family="web", allocated_mib=int(a), latency_critical=i in critical)
        for i, a in enumerate(allocs)
    ]


class FakeHost:
    """
    Minimal stand-in for the simulator, so strategy tests do not depend on it.

    Limits follow the strategy's targets clipped to [min, allocated] with no
    balloon rate limit; the estimate is the true demand (no noise).
    """

    def __init__(self, specs, demand):
        self.specs = specs
        self.demand = np.asarray(demand, dtype=float)
        self.alloc = np.array([s.allocated_mib for s in specs], dtype=float)
        self.mins = np.array([s.min_mib for s in specs], dtype=float)
        self.critical = np.array([s.latency_critical for s in specs], dtype=bool)
        self.limit = self.alloc.copy()

    def observation(self, t, squeezed=None):
        d = self.demand[t]
        if squeezed is None:
            squeezed = d > self.limit + 1.0
        squeezed = np.asarray(squeezed, dtype=bool)
        return Observation(
            tick=t,
            allocated=self.alloc,
            min_mib=self.mins,
            latency_critical=self.critical,
            limit=self.limit.copy(),
            demand_estimate=d.copy(),
            history=self.demand[max(0, t - HISTORY_TICKS + 1) : t + 1],
            squeezed=squeezed,
            shortfall_mib=np.where(squeezed, np.maximum(d - self.limit, 0.0), 0.0),
            host_pressure=0.0,
            capacity_mib=int(self.alloc.sum()),
        )

    def apply(self, decision):
        self.limit = np.clip(decision.target_limit, self.mins, self.alloc)

    def run(self, strategy, ticks, start=0):
        decisions = []
        for t in range(start, start + ticks):
            decision = strategy.decide(self.observation(t))
            self.apply(decision)
            decisions.append(decision)
        return decisions


def steady_demand(ticks, allocs, seed=0):
    rng = np.random.default_rng(seed)
    allocs = np.asarray(allocs, dtype=float)
    frac = 0.25 + 0.02 * rng.standard_normal((ticks, len(allocs)))
    return np.clip(frac, 0.05, 0.97) * allocs


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.allocs = [1024, 2048, 4096, 8192]
        self.specs = make_specs(self.allocs, critical={1})
        self.host = HostConfig(capacity_mib=sum(self.allocs))

    def fresh(self, **params):
        strategy = MemoryOSStrategy(**params)
        strategy.reset(self.specs, self.host)
        return strategy

    def test_registry_and_defaults(self):
        strategy = build_strategy("memoryos")
        self.assertIsInstance(strategy, MemoryOSStrategy)
        self.assertEqual(strategy.name, "memoryos")
        self.assertTrue(strategy.uses_fallback_forecaster)
        self.assertEqual(strategy.forecaster_name, "rolling_max")
        self.assertAlmostEqual(strategy.aci_gamma, 0.02 / 4)
        self.assertEqual(MemoryOSStrategy(aci_gamma=0.01).aci_gamma, 0.01)

    def test_decision_shapes_and_bounds(self):
        fake = FakeHost(self.specs, steady_demand(80, self.allocs))
        strategy = self.fresh()
        for decision in fake.run(strategy, 80):
            self.assertIsInstance(decision, Decision)
            alloc = fake.alloc
            self.assertEqual(decision.target_limit.shape, (4,))
            self.assertTrue(np.all(decision.target_limit <= alloc))
            self.assertTrue(np.all(decision.target_limit >= 256))
            self.assertTrue(np.all((decision.forecast_upper >= 0) & (decision.forecast_upper <= alloc)))
            self.assertEqual(decision.risk_level.shape, (4,))
            self.assertEqual(len(decision.reasons), 4)
            self.assertTrue(all(isinstance(r, str) and r for r in decision.reasons))

    def test_latency_critical_vms_are_not_reclaimed(self):
        fake = FakeHost(self.specs, steady_demand(40, self.allocs))
        decisions = fake.run(self.fresh(), 40)
        for decision in decisions:
            self.assertEqual(decision.target_limit[1], 2048)
            self.assertEqual(decision.reasons[1], REASON_LATENCY_CRITICAL)
        self.assertLess(decisions[-1].target_limit[3], 8192)  # others are reclaimed

        fake = FakeHost(self.specs, steady_demand(40, self.allocs))
        unprotected = fake.run(self.fresh(protect_latency_critical=False), 40)
        self.assertLess(unprotected[-1].target_limit[1], 2048)

    def test_reclaim_is_rate_limited(self):
        fake = FakeHost(self.specs, steady_demand(30, self.allocs))
        strategy = self.fresh(max_step_mib=300, **NO_HYSTERESIS)
        for t in range(30):
            obs = fake.observation(t)
            decision = strategy.decide(obs)
            self.assertTrue(np.all(decision.target_limit >= obs.limit - 300 - 1e-9))
            fake.apply(decision)
        first = MemoryOSStrategy(max_step_mib=300, **NO_HYSTERESIS)
        first.reset(self.specs, self.host)
        d0 = first.decide(FakeHost(self.specs, steady_demand(1, self.allocs)).observation(0))
        self.assertEqual(d0.target_limit[3], 8192 - 300)
        self.assertIn("reclaim 300 MiB (step limit)", d0.reasons[3])

    def test_returning_memory_is_not_rate_limited(self):
        allocs = [8192]
        specs = make_specs(allocs)
        demand = np.full((60, 1), 1000.0)
        demand[50:] = 6000.0
        fake = FakeHost(specs, demand)
        strategy = MemoryOSStrategy(max_step_mib=256, backoff_ticks=0)
        strategy.reset(specs, self.host)
        fake.run(strategy, 50)
        before = fake.limit[0]
        decision = strategy.decide(fake.observation(50))
        self.assertGreater(decision.target_limit[0] - before, 4000)
        self.assertTrue(decision.reasons[0].startswith("return"))

    def test_squeeze_starts_a_backoff(self):
        fake = FakeHost(self.specs, steady_demand(60, self.allocs))
        strategy = self.fresh(backoff_ticks=6, **NO_HYSTERESIS)
        fake.run(strategy, 40)
        squeezed = np.array([False, False, False, True])
        decision = strategy.decide(fake.observation(40, squeezed=squeezed))
        self.assertEqual(decision.reasons[3], REASON_BACKOFF)
        self.assertGreaterEqual(decision.target_limit[3], fake.limit[3])
        fake.apply(decision)
        for t in range(41, 46):  # five more ticks of back-off
            # A generous limit the controller would normally start reclaiming at once.
            fake.limit[3] = 6000.0
            obs = fake.observation(t, squeezed=np.zeros(4, dtype=bool))
            decision = strategy.decide(obs)
            self.assertEqual(decision.reasons[3], REASON_BACKOFF)
            self.assertGreaterEqual(decision.target_limit[3], 6000.0)
        fake.limit[3] = 6000.0
        decision = strategy.decide(fake.observation(46, squeezed=np.zeros(4, dtype=bool)))
        self.assertNotEqual(decision.reasons[3], REASON_BACKOFF)
        self.assertLess(decision.target_limit[3], 6000.0)

    def test_squeezed_vm_gets_room_for_observed_demand(self):
        specs = make_specs([4096])
        demand = np.full((30, 1), 800.0)
        fake = FakeHost(specs, demand)
        strategy = MemoryOSStrategy(headroom_pct=10.0)
        strategy.reset(specs, self.host)
        fake.run(strategy, 29)
        obs = fake.observation(29)
        obs.demand_estimate = np.array([3000.0])
        obs.squeezed = np.array([True])
        decision = strategy.decide(obs)
        self.assertGreaterEqual(decision.target_limit[0], 3000.0 * 1.1 - 1e-6)

    def test_floor_respects_min_vm_mib(self):
        specs = make_specs([2048])
        fake = FakeHost(specs, np.full((200, 1), 40.0))
        strategy = MemoryOSStrategy(min_vm_mib=512, max_step_mib=8192)
        strategy.reset(specs, self.host)
        decisions = fake.run(strategy, 200)
        self.assertEqual(decisions[-1].target_limit[0], 512)

    def test_bounds_are_scored_after_the_horizon(self):
        fake = FakeHost(self.specs, steady_demand(50, self.allocs))
        strategy = self.fresh()
        self.assertEqual(strategy.miss_stats(), (0, 0))
        fake.run(strategy, 50)
        misses, checks = strategy.miss_stats()
        self.assertEqual(checks, (50 - HORIZON) * 4)
        self.assertLessEqual(misses, checks)

    def test_non_adaptive_keeps_risk_level_at_budget(self):
        rng = np.random.default_rng(3)
        demand = np.clip(rng.uniform(0.05, 0.9, (120, 4)), 0, 0.97) * np.array(self.allocs)
        fake = FakeHost(self.specs, demand)
        plain = fake.run(self.fresh(adaptive=False), 120)
        np.testing.assert_allclose(plain[-1].risk_level, 0.02)
        fake = FakeHost(self.specs, demand)
        adaptive = fake.run(self.fresh(adaptive=True), 120)
        self.assertFalse(np.allclose(adaptive[-1].risk_level, 0.02))

    def test_decide_without_reset_initialises_itself(self):
        fake = FakeHost(self.specs, steady_demand(5, self.allocs))
        decisions = fake.run(MemoryOSStrategy(), 5)
        self.assertEqual(decisions[-1].target_limit.shape, (4,))


class StateTests(unittest.TestCase):
    def setUp(self):
        self.allocs = [1024, 2048, 4096, 8192, 2048]
        self.specs = make_specs(self.allocs, critical={4})
        self.host = HostConfig(capacity_mib=sum(self.allocs))
        rng = np.random.default_rng(7)
        frac = np.clip(0.3 + np.cumsum(rng.normal(0, 0.01, (140, 5)), axis=0), 0.05, 0.95)
        frac[60:66, 2] += 0.4  # a burst that squeezes VM 2
        self.demand = np.clip(frac, 0.05, 0.97) * np.array(self.allocs)

    def test_round_trip_gives_identical_decisions(self):
        original = MemoryOSStrategy()
        original.reset(self.specs, self.host)
        fake = FakeHost(self.specs, self.demand)
        fake.run(original, 64)  # stop inside the back-off window

        state = json.loads(json.dumps(original.get_state(), allow_nan=False))
        restored = MemoryOSStrategy()
        restored.reset(self.specs, self.host)
        self.assertTrue(restored.set_state(state))
        self.assertEqual(restored.miss_stats(), original.miss_stats())

        for t in range(64, 140):
            obs = fake.observation(t)
            a = original.decide(obs)
            b = restored.decide(obs)
            np.testing.assert_array_equal(a.target_limit, b.target_limit)
            np.testing.assert_array_equal(a.forecast_upper, b.forecast_upper)
            np.testing.assert_array_equal(a.risk_level, b.risk_level)
            self.assertEqual(a.reasons, b.reasons)
            fake.apply(a)
        self.assertEqual(restored.miss_stats(), original.miss_stats())

    def test_state_for_a_different_fleet_is_ignored(self):
        original = MemoryOSStrategy()
        original.reset(self.specs, self.host)
        FakeHost(self.specs, self.demand).run(original, 10)
        other = MemoryOSStrategy()
        other.reset(self.specs[:3], self.host)
        self.assertFalse(other.set_state(original.get_state()))
        self.assertEqual(other.miss_stats(), (0, 0))
        self.assertFalse(other.set_state({}))

    def test_empty_state_before_first_decision(self):
        self.assertEqual(MemoryOSStrategy().get_state(), {})


class TrainedForecasterTests(unittest.TestCase):
    def test_strategy_uses_a_quantile_forecaster(self):
        allocs = np.array([1024.0, 2048.0, 4096.0])
        rng = np.random.default_rng(0)
        demand = np.clip(0.3 + 0.05 * rng.standard_normal((400, 3)), 0.05, 0.97) * allocs
        X, y = make_training_set(demand, allocs, rng=np.random.default_rng(1))
        model = QuantileForecaster(max_iter=30).fit(X, y)
        specs = make_specs(allocs)
        strategy = MemoryOSStrategy(forecaster=model)
        strategy.reset(specs, HostConfig(capacity_mib=int(allocs.sum())))
        self.assertEqual(strategy.forecaster_name, "quantile_gbm")
        decisions = FakeHost(specs, demand).run(strategy, 100)
        self.assertTrue(np.all(decisions[-1].target_limit < allocs))


@unittest.skipUnless(HAS_TWIN, "engine.simulator / engine.workloads are not available yet")
class DigitalTwinIntegrationTests(unittest.TestCase):
    def test_ai_sandboxes_holds_risk_budget_and_reclaims(self):
        from engine.simulator import simulate
        from engine.workloads import demand_matrix, make_fleet

        specs = make_fleet("ai_sandboxes", 24, 0)
        demand = demand_matrix(specs, 720, 0)
        alloc = np.array([s.allocated_mib for s in specs], dtype=float)
        host = HostConfig(capacity_mib=int(alloc.sum()))
        strategy = MemoryOSStrategy(risk_budget=0.02)
        result = simulate(specs, demand, strategy, host, rng_seed=0)
        self.assertGreater(result.forecast_checks, 0)
        miss_rate = result.forecast_misses / result.forecast_checks
        self.assertLess(miss_rate, 2 * 0.02)
        self.assertGreater(float(result.reclaimed_mib.mean()), 0.0)
        json.dumps(result.strategy_state, allow_nan=False)


if __name__ == "__main__":
    unittest.main()
