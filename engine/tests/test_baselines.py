"""Tests for engine.baselines: construction, per-tick behaviour and state."""

import functools
import json
import unittest

import numpy as np

from engine import catalog
from engine.baselines import (
    BASELINE_DEFAULTS,
    FreePageReporting,
    PressureFeedback,
    ReactiveBalloon,
    StaticAllocation,
    make_baseline,
)
from engine.simulator import simulate
from engine.types import Decision, HostConfig, Observation, VMSpec
from engine.workloads import demand_matrix, make_fleet


# These tests pin the simulator's basic mechanics (residency, rate limits, the
# capacity allocator, guest OOM counting), so they turn off the guest page cache
# and Firecracker's deflate-on-OOM. engine/tests/test_fidelity.py covers both.
HostConfig = functools.partial(HostConfig, deflate_on_oom=False, page_cache_fill=0.0)

HOST = HostConfig(capacity_mib=100_000)


def _specs(critical_last=False):
    return [
        VMSpec("a", "web", 4096, min_mib=256),
        VMSpec("b", "web", 4096, min_mib=256),
        VMSpec("c", "web", 4096, min_mib=256, latency_critical=critical_last),
    ]


def _obs(limit, estimate, squeezed=None, shortfall=None, history=None):
    n = len(limit)
    estimate = np.asarray(estimate, dtype=float)
    return Observation(
        tick=0,
        allocated=np.full(n, 4096.0),
        min_mib=np.full(n, 256.0),
        latency_critical=np.zeros(n, dtype=bool),
        limit=np.asarray(limit, dtype=float),
        demand_estimate=estimate,
        history=estimate[None, :] if history is None else np.asarray(history, dtype=float),
        squeezed=np.zeros(n, dtype=bool) if squeezed is None else np.asarray(squeezed),
        shortfall_mib=np.zeros(n) if shortfall is None else np.asarray(shortfall, dtype=float),
        host_pressure=0.0,
        capacity_mib=100_000,
    )


class FactoryTests(unittest.TestCase):
    def test_every_baseline_builds_with_catalog_name(self):
        self.assertTrue(set(BASELINE_DEFAULTS) <= set(catalog.STRATEGIES))
        for name in BASELINE_DEFAULTS:
            strategy = make_baseline(name)
            self.assertEqual(strategy.name, name)
        self.assertIsInstance(make_baseline("static"), StaticAllocation)
        self.assertFalse(make_baseline("free_page_reporting").enforces_limits)
        self.assertTrue(make_baseline("reactive_balloon").enforces_limits)

    def test_defaults_and_overrides(self):
        self.assertEqual(make_baseline("reactive_balloon").headroom, 0.25)
        self.assertEqual(make_baseline("reactive_balloon", headroom=0.4).headroom, 0.4)
        self.assertEqual(make_baseline("pressure_feedback").cooldown_ticks, 12)
        self.assertEqual(make_baseline("free_page_reporting").report_delay_ticks, 6)

    def test_unknown_name_or_param(self):
        with self.assertRaises(ValueError):
            make_baseline("memoryos")
        with self.assertRaises(ValueError):
            make_baseline("reactive_balloon", bogus=1)

    def test_strategies_registry_builds_baselines(self):
        from engine.strategies import build_strategy

        self.assertIsInstance(build_strategy("pressure_feedback"), PressureFeedback)


class ReactiveBalloonTests(unittest.TestCase):
    def test_inflate_hold_deflate_and_protect(self):
        strategy = ReactiveBalloon()
        strategy.reset(_specs(critical_last=True), HOST)
        decision = strategy.decide(_obs(limit=[4000, 1300, 1000], estimate=[1000, 1000, 950]))
        self.assertIsInstance(decision, Decision)
        # a: wants 1250 < 0.95 * 4000, inflate. b: wants 1250 >= 0.95 * 1300, hold. c: protected.
        np.testing.assert_allclose(decision.target_limit, [1250, 1300, 4096])
        self.assertEqual(len(decision.reasons), 3)
        self.assertIn("inflate", decision.reasons[0])
        self.assertIn("hold", decision.reasons[1])
        self.assertIn("latency critical", decision.reasons[2])

    def test_deflates_when_demand_nears_limit(self):
        strategy = ReactiveBalloon()
        strategy.reset(_specs(), HOST)
        decision = strategy.decide(_obs(limit=[1000, 1000, 1000], estimate=[950, 500, 899]))
        self.assertAlmostEqual(decision.target_limit[0], 950 * 1.25)
        self.assertIn("deflate", decision.reasons[0])
        self.assertAlmostEqual(decision.target_limit[1], 625)
        self.assertAlmostEqual(decision.target_limit[2], 1000)


class FreePageReportingTests(unittest.TestCase):
    def test_books_recent_peak_plus_five_percent(self):
        strategy = FreePageReporting(report_delay_ticks=3)
        strategy.reset(_specs(), HOST)
        history = np.array([[9000, 1, 1], [100, 200, 300], [400, 100, 100], [50, 50, 600]], dtype=float)
        decision = strategy.decide(_obs(limit=[4096] * 3, estimate=history[-1], history=history))
        np.testing.assert_allclose(decision.target_limit, [420, 210, 630])


class PressureFeedbackTests(unittest.TestCase):
    def test_probe_backoff_and_cooldown(self):
        strategy = PressureFeedback(step_mib=100, backoff_factor=2.0, cooldown_ticks=3)
        strategy.reset(_specs(), HOST)
        d = strategy.decide(_obs(limit=[2000, 2000, 2000], estimate=[500, 1990, 2100],
                                 squeezed=[False, False, True], shortfall=[0, 0, 100]))
        # a probes down by a step; b cannot go below 1.02 * estimate; c backs off by 2 * (100 + 100).
        np.testing.assert_allclose(d.target_limit, [1900, 1990 * 1.02, 2400])
        self.assertEqual(list(strategy.cooldown), [0, 0, 3])
        for expected in (2, 1, 0):
            d = strategy.decide(_obs(limit=[1900, 2030, 2400], estimate=[500, 1990, 600]))
            self.assertAlmostEqual(d.target_limit[2], 2400)
            self.assertIn("cooldown", d.reasons[2])
            self.assertEqual(strategy.cooldown[2], expected)
        d = strategy.decide(_obs(limit=[1800, 2030, 2400], estimate=[500, 1990, 600]))
        self.assertAlmostEqual(d.target_limit[2], 2300)

    def test_state_round_trip(self):
        strategy = PressureFeedback()
        strategy.reset(_specs(), HOST)
        strategy.cooldown[:] = [0, 5, 7]
        state = json.loads(json.dumps(strategy.get_state()))
        fresh = PressureFeedback()
        fresh.reset(_specs(), HOST)
        fresh.set_state(state)
        np.testing.assert_array_equal(fresh.cooldown, [0, 5, 7])
        fresh.set_state({"cooldown": [1]})  # wrong length is ignored
        np.testing.assert_array_equal(fresh.cooldown, [0, 5, 7])


class BaselinesInTheTwinTests(unittest.TestCase):
    def test_state_is_json_and_reclaim_ordering(self):
        specs = make_fleet("ai_sandboxes", 12, 7)
        demand = demand_matrix(specs, 400, 7)
        host = HostConfig(capacity_mib=sum(s.allocated_mib for s in specs))
        reclaimed = {}
        for name in BASELINE_DEFAULTS:
            result = simulate(specs, demand, make_baseline(name), host, rng_seed=7)
            json.dumps(result.strategy_state)
            reclaimed[name] = result.reclaimed_mib.mean()
        self.assertEqual(reclaimed["static"], 0.0)
        for name in ("reactive_balloon", "free_page_reporting", "pressure_feedback"):
            self.assertGreater(reclaimed[name], 0.3 * sum(s.allocated_mib for s in specs))

    def test_latency_critical_vms_keep_allocation(self):
        specs = [VMSpec("a", "web", 2048, latency_critical=True), VMSpec("b", "web", 2048)]
        demand = demand_matrix(specs, 100, 1)
        for name in ("reactive_balloon", "pressure_feedback"):
            result = simulate(specs, demand, make_baseline(name), HOST)
            np.testing.assert_allclose(result.limit_mib[:, 0], 2048)
            self.assertLess(result.final_limits[1], 2048)


if __name__ == "__main__":
    unittest.main()
