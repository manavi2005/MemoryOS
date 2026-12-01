"""Tests for engine.simulator: physics, actuation, OOM accounting, resume, speed."""

import functools
import json
import time
import unittest
from unittest import mock

import numpy as np

from engine import simulator
from engine.baselines import make_baseline
from engine.simulator import apply_capacity_allocator, prepare_strategy, simulate
from engine.types import HISTORY_TICKS, Decision, HostConfig, Strategy, VMSpec
from engine.workloads import demand_matrix, make_fleet


# These tests pin the simulator's basic mechanics (residency, rate limits, the
# capacity allocator, guest OOM counting), so they turn off the guest page cache
# and Firecracker's deflate-on-OOM. engine/tests/test_fidelity.py covers both.
HostConfig = functools.partial(HostConfig, deflate_on_oom=False, page_cache_fill=0.0)


class FixedTargets(Strategy):
    """Always asks for the same per-VM targets, and records what it saw."""

    name = "fixed"

    def __init__(self, targets, enforces=True):
        self.targets = np.asarray(targets, dtype=float)
        self.enforces_limits = enforces
        self.observations = []
        self.resets = 0

    def reset(self, specs, host):
        super().reset(specs, host)
        self.resets += 1

    def decide(self, obs):
        self.observations.append(obs)
        return Decision(target_limit=self.targets.copy(), reasons=["fixed"] * len(self.targets))


class MinLimits(Strategy):
    """Unsafe on purpose: every VM is pushed to its minimum."""

    name = "min_limits"

    def decide(self, obs):
        return Decision(target_limit=np.array(obs.min_mib))


def _fleet(n=10, scenario="web_mix", seed=3, ticks=400):
    specs = make_fleet(scenario, n, seed)
    return specs, demand_matrix(specs, ticks, seed, scenario=scenario)


def _fits(specs, factor=1.0):
    return HostConfig(capacity_mib=int(factor * sum(s.allocated_mib for s in specs)))


class SimulatorBasicsTests(unittest.TestCase):
    def test_static_never_squeezes_and_reclaims_nothing(self):
        specs, demand = _fleet()
        result = simulate(specs, demand, make_baseline("static"), _fits(specs))
        total = sum(s.allocated_mib for s in specs)
        self.assertEqual(result.squeezed_count.sum(), 0)
        self.assertEqual(result.oom_kills, 0)
        self.assertEqual(result.host_overflow_ticks, 0)
        np.testing.assert_allclose(result.reclaimed_mib, 0.0)
        np.testing.assert_allclose(result.committed_mib, total)
        np.testing.assert_allclose(result.used_mib, demand.sum(axis=1))
        self.assertEqual(result.strategy, "static")
        self.assertIsNone(result.forecast_misses)

    def test_result_shapes(self):
        specs, demand = _fleet(n=7, ticks=120)
        result = simulate(specs, demand, make_baseline("reactive_balloon"), _fits(specs), start_tick=50)
        self.assertEqual((result.ticks, result.n_vms, result.start_tick), (120, 7, 50))
        for name in ("committed_mib", "used_mib", "reclaimed_mib", "host_pressure", "squeezed_count"):
            self.assertEqual(getattr(result, name).shape, (120,))
        for name in ("demand_mib", "limit_mib", "resident_mib", "latency_ms", "squeezed", "forecast_upper_mib"):
            self.assertEqual(getattr(result, name).shape, (120, 7))
        self.assertEqual(result.latency_samples.shape, (840,))
        self.assertEqual(result.final_limits.shape, (7,))
        self.assertTrue(np.all(np.isnan(result.forecast_upper_mib)))
        self.assertTrue(np.all((result.host_pressure >= 0) & (result.host_pressure <= 100)))
        self.assertEqual(result.final_history.shape, (HISTORY_TICKS, 7))

    def test_without_vm_series(self):
        specs, demand = _fleet(n=4, ticks=50)
        result = simulate(specs, demand, make_baseline("static"), _fits(specs), record_vm_series=False)
        self.assertIsNone(result.limit_mib)
        self.assertEqual(result.latency_samples.shape, (200,))

    def test_rejects_bad_demand_shape(self):
        specs, demand = _fleet(n=4, ticks=10)
        with self.assertRaises(ValueError):
            simulate(specs, demand[:, :3], make_baseline("static"), _fits(specs))

    def test_deterministic_and_seed_sensitive(self):
        specs, demand = _fleet(n=6, ticks=200)
        host = _fits(specs)
        a = simulate(specs, demand, make_baseline("pressure_feedback"), host, rng_seed=4)
        b = simulate(specs, demand, make_baseline("pressure_feedback"), host, rng_seed=4)
        c = simulate(specs, demand, make_baseline("pressure_feedback"), host, rng_seed=5)
        np.testing.assert_array_equal(a.limit_mib, b.limit_mib)
        np.testing.assert_array_equal(a.latency_samples, b.latency_samples)
        self.assertFalse(np.array_equal(a.latency_samples, c.latency_samples))

    def test_common_random_numbers_across_strategies(self):
        # Unsqueezed VM-ticks see identical latency under two different strategies.
        specs, demand = _fleet(n=6, ticks=200)
        host = _fits(specs)
        static = simulate(specs, demand, make_baseline("static"), host, rng_seed=2)
        fpr = simulate(specs, demand, make_baseline("free_page_reporting"), host, rng_seed=2)
        np.testing.assert_array_equal(static.latency_samples, fpr.latency_samples)


class ActuationTests(unittest.TestCase):
    def test_rate_limits_respected(self):
        specs, demand = _fleet(n=12, scenario="ai_sandboxes", ticks=500)
        host = HostConfig(capacity_mib=10**7, inflate_rate_mib=300, deflate_rate_mib=1000)
        for name in ("reactive_balloon", "pressure_feedback"):
            with self.subTest(strategy=name):
                result = simulate(specs, demand, make_baseline(name), host)
                limits = np.vstack([result.limit_mib, result.final_limits])
                steps = np.diff(limits, axis=0)
                self.assertGreaterEqual(steps.min(), -300 - 1e-6)
                self.assertLessEqual(steps.max(), 1000 + 1e-6)

    def test_targets_clipped_to_min_and_allocation(self):
        specs = [VMSpec("a", "idle", 1024, min_mib=256), VMSpec("b", "idle", 2048, min_mib=256)]
        demand = np.full((5, 2), 100.0)
        result = simulate(specs, demand, FixedTargets([10.0, 10**6]), HostConfig(capacity_mib=10**6),
                          initial_limits=[300.0, 2000.0])
        np.testing.assert_allclose(result.final_limits, [256.0, 2048.0])

    def test_capacity_allocator_keeps_limits_under_capacity(self):
        specs, demand = _fleet(n=16, scenario="mixed_fleet", ticks=300)
        host = _fits(specs, factor=0.5)
        for name in ("static", "reactive_balloon", "pressure_feedback"):
            with self.subTest(strategy=name):
                result = simulate(specs, demand, make_baseline(name), host)
                self.assertLessEqual(result.limit_mib.sum(axis=1).max(), host.capacity_mib + 1e-6)
                self.assertLessEqual(result.final_limits.sum(), host.capacity_mib + 1e-6)
                self.assertEqual(result.host_overflow_ticks, 0)

    def test_overcommitted_static_is_squeezed(self):
        specs, demand = _fleet(n=16, scenario="web_mix", ticks=200)
        result = simulate(specs, demand, make_baseline("static"), _fits(specs, factor=0.3))
        self.assertGreater(result.squeezed_count.sum(), 0)

    def test_allocator_unit(self):
        mins = np.array([100.0, 100.0])
        scaled, changed = apply_capacity_allocator(np.array([500.0, 300.0]), mins, 600)
        self.assertTrue(changed)
        np.testing.assert_allclose(scaled, [100 + 400 * 400 / 600, 100 + 200 * 400 / 600])
        self.assertAlmostEqual(scaled.sum(), 600)
        same, changed = apply_capacity_allocator(np.array([200.0, 300.0]), mins, 600)
        self.assertFalse(changed)
        np.testing.assert_allclose(same, [200, 300])
        floor, changed = apply_capacity_allocator(np.array([500.0, 300.0]), mins, 150)
        self.assertTrue(changed)
        np.testing.assert_allclose(floor, mins)

    def test_non_enforcing_strategy_never_squeezes(self):
        specs, demand = _fleet(n=10, scenario="ai_sandboxes", ticks=300)
        strategy = make_baseline("free_page_reporting")
        result = simulate(specs, demand, strategy, _fits(specs, factor=0.2))
        self.assertEqual(result.squeezed_count.sum(), 0)
        self.assertEqual(result.guest_oom_kills, 0)
        np.testing.assert_allclose(result.resident_mib, demand)
        self.assertGreater(result.host_overflow_ticks, 0)

    def test_non_enforcing_committed_is_target_sum(self):
        specs = [VMSpec("a", "idle", 1024, min_mib=128), VMSpec("b", "idle", 1024, min_mib=128)]
        demand = np.full((4, 2), 500.0)
        result = simulate(specs, demand, FixedTargets([300.0, 400.0], enforces=False), HostConfig(capacity_mib=4096))
        np.testing.assert_allclose(result.committed_mib, 700.0)
        np.testing.assert_allclose(result.reclaimed_mib, 2048.0 - 700.0)
        self.assertEqual(result.squeezed_count.sum(), 0)

    def test_decision_records(self):
        specs, demand = _fleet(n=5, ticks=100)
        result = simulate(specs, demand, make_baseline("reactive_balloon"), _fits(specs), record_decisions=True)
        self.assertGreater(len(result.decisions), 0)
        json.dumps(result.decisions)
        row = result.decisions[0]
        self.assertEqual(
            set(row),
            {"tick", "vm_index", "vm_id", "old_limit", "new_limit", "delta", "forecast_upper", "risk_level", "reason"},
        )
        for row in result.decisions:
            self.assertTrue(abs(row["delta"]) >= 1.0 or result.squeezed[row["tick"], row["vm_index"]])
        quiet = simulate(specs, demand, make_baseline("static"), _fits(specs), record_decisions=True)
        self.assertEqual(quiet.decisions, [])


class OomTests(unittest.TestCase):
    def setUp(self):
        self.specs = [VMSpec("a", "batch", 4096, min_mib=256), VMSpec("b", "batch", 4096, min_mib=256)]

    def test_guest_oom_counted_with_cooldown(self):
        demand = np.full((100, 2), 3000.0)
        demand[:, 1] = 200.0  # VM b fits under its minimum and is never squeezed
        result = simulate(self.specs, demand, MinLimits(), HostConfig(capacity_mib=10**6),
                          initial_limits=[256.0, 256.0])
        # Kills at ticks 0, 30, 60, 90 for VM a only.
        self.assertEqual(result.guest_oom_kills, 4)
        self.assertEqual(result.host_oom_kills, 0)

    def test_small_shortfall_is_not_a_kill(self):
        demand = np.full((50, 2), 300.0)  # 300 vs limit 256: shortfall ratio 0.15 < 0.20
        result = simulate(self.specs, demand, MinLimits(), HostConfig(capacity_mib=10**6),
                          initial_limits=[256.0, 256.0])
        self.assertEqual(result.guest_oom_kills, 0)
        self.assertEqual(result.squeezed_count.sum(), 100)

    def test_host_oom_counted_with_cooldown(self):
        demand = np.full((65, 2), 3000.0)
        host = HostConfig(capacity_mib=5000)  # 6000 used: overflow ratio 0.2 > 0.05
        result = simulate(self.specs, demand, make_baseline("free_page_reporting"), host)
        self.assertEqual(result.host_overflow_ticks, 65)
        self.assertEqual(result.host_oom_kills, 3)  # ticks 0, 30, 60
        self.assertGreater(result.host_pressure.min(), 0)

    def test_grace_ticks_spare_a_one_tick_spike(self):
        demand = np.full((10, 2), 200.0)
        demand[3, 0] = 3000.0  # one-tick spike far above the 256 MiB limit
        kwargs = dict(initial_limits=[256.0, 256.0])
        host = HostConfig(capacity_mib=10**6)
        self.assertEqual(simulate(self.specs, demand, MinLimits(), host, **kwargs).guest_oom_kills, 1)
        with mock.patch.object(simulator, "GUEST_OOM_GRACE_TICKS", 1):
            self.assertEqual(simulate(self.specs, demand, MinLimits(), host, **kwargs).guest_oom_kills, 0)


class ObservationAndResumeTests(unittest.TestCase):
    def test_observation_history_and_fields(self):
        specs, demand = _fleet(n=3, ticks=60)
        strategy = FixedTargets([s.allocated_mib for s in specs])
        seed_history = np.full((50, 3), 77.0)
        simulate(specs, demand, strategy, _fits(specs), start_tick=1000, initial_history=seed_history)
        first, last = strategy.observations[0], strategy.observations[-1]
        self.assertEqual(first.tick, 1000)
        self.assertEqual(last.tick, 1059)
        self.assertEqual(first.history.shape, (HISTORY_TICKS, 3))
        np.testing.assert_allclose(first.history[:-1], 77.0)
        np.testing.assert_array_equal(first.history[-1], first.demand_estimate)
        self.assertEqual(last.history.shape, (HISTORY_TICKS, 3))
        self.assertTrue(np.all(first.demand_estimate >= 0))
        self.assertEqual(first.capacity_mib, _fits(specs).capacity_mib)

    def test_history_grows_from_empty(self):
        specs, demand = _fleet(n=2, ticks=40)
        strategy = FixedTargets([s.allocated_mib for s in specs])
        simulate(specs, demand, strategy, _fits(specs))
        self.assertEqual(strategy.observations[0].history.shape, (1, 2))
        self.assertEqual(strategy.observations[39].history.shape, (HISTORY_TICKS, 2))

    def test_reset_unless_resume(self):
        specs, demand = _fleet(n=2, ticks=10)
        strategy = FixedTargets([s.allocated_mib for s in specs])
        simulate(specs, demand, strategy, _fits(specs))
        self.assertEqual(strategy.resets, 1)
        simulate(specs, demand, strategy, _fits(specs), resume=True)
        self.assertEqual(strategy.resets, 1)

    def test_resume_carries_limits_and_state(self):
        specs, demand = _fleet(n=8, scenario="ai_sandboxes", ticks=300)
        host = _fits(specs)
        first = simulate(specs, demand[:150], make_baseline("pressure_feedback"), host, rng_seed=1)
        state = json.loads(json.dumps(first.strategy_state))
        strategy = prepare_strategy(make_baseline("pressure_feedback"), specs, host, state)
        np.testing.assert_array_equal(strategy.cooldown, state["cooldown"])
        second = simulate(
            specs, demand[150:], strategy, host, start_tick=150, initial_limits=first.final_limits,
            initial_history=first.final_history, rng_seed=2, resume=True,
        )
        np.testing.assert_allclose(second.limit_mib[0], first.final_limits)
        self.assertEqual(second.start_tick, 150)


class PerformanceTests(unittest.TestCase):
    def test_sixty_vms_for_six_hours_is_fast(self):
        specs = make_fleet("mixed_fleet", 60, 0)
        demand = demand_matrix(specs, 2160, 0)
        host = _fits(specs)
        start = time.perf_counter()
        simulate(specs, demand, make_baseline("reactive_balloon"), host)
        elapsed = time.perf_counter() - start
        self.assertLess(elapsed, 3.0, f"60 VMs x 2160 ticks took {elapsed:.2f} s")


if __name__ == "__main__":
    unittest.main()
