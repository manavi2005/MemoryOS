"""Tests for engine.workloads: shapes, bounds, determinism and stability."""

import unittest

import numpy as np

from engine import catalog
from engine.workloads import (
    FAMILY_ORDER,
    LATENCY_CRITICAL_FAMILIES,
    SCENARIO_MIXES,
    demand_matrix,
    generate_demand,
    make_fleet,
)


class GenerateDemandTests(unittest.TestCase):
    def test_every_family_has_shape_and_bounds(self):
        for family in catalog.WORKLOAD_FAMILIES:
            for allocated in (1024, 2048, 4096, 8192):
                with self.subTest(family=family, allocated=allocated):
                    demand = generate_demand(family, allocated, 1500, np.random.default_rng(1))
                    self.assertEqual(demand.shape, (1500,))
                    self.assertEqual(demand.dtype, np.float64)
                    self.assertTrue(np.all(np.isfinite(demand)))
                    self.assertGreaterEqual(demand.min(), 32.0)
                    self.assertLessEqual(demand.max(), 0.97 * allocated + 1e-9)

    def test_same_seed_same_output_different_seed_differs(self):
        for family in FAMILY_ORDER:
            with self.subTest(family=family):
                a = generate_demand(family, 4096, 800, np.random.default_rng(5))
                b = generate_demand(family, 4096, 800, np.random.default_rng(5))
                c = generate_demand(family, 4096, 800, np.random.default_rng(6))
                np.testing.assert_array_equal(a, b)
                self.assertFalse(np.array_equal(a, c))

    def test_prefix_stable_in_time(self):
        for family in FAMILY_ORDER:
            with self.subTest(family=family):
                long = generate_demand(family, 2048, 2000, np.random.default_rng(9))
                for short_len in (1, 63, 64, 65, 255, 256, 257, 999):
                    short = generate_demand(family, 2048, short_len, np.random.default_rng(9))
                    np.testing.assert_array_equal(long[:short_len], short)

    def test_zero_ticks_and_unknown_family(self):
        self.assertEqual(generate_demand("web", 1024, 0, np.random.default_rng(0)).shape, (0,))
        with self.assertRaises(ValueError):
            generate_demand("nope", 1024, 10, np.random.default_rng(0))

    def test_family_levels_match_their_description(self):
        allocated = 4096
        rng_seed = 11
        means = {
            f: generate_demand(f, allocated, 3000, np.random.default_rng(rng_seed)).mean() / allocated
            for f in FAMILY_ORDER
        }
        self.assertLess(means["idle"], 0.10)
        self.assertLess(means["agent_sandbox"], 0.35)
        self.assertGreater(means["ml_inference"], 0.30)
        self.assertTrue(0.15 < means["web"] < 0.70)

    def test_agent_sandbox_jumps_within_one_tick(self):
        jumps = []
        for seed in range(10):
            demand = generate_demand("agent_sandbox", 4096, 2000, np.random.default_rng(seed)) / 4096
            jumps.append(np.diff(demand).max())
        self.assertGreater(max(jumps), 0.15)


class FleetTests(unittest.TestCase):
    def test_scenario_mixes_cover_catalog(self):
        self.assertEqual(set(SCENARIO_MIXES), set(catalog.SCENARIOS))
        for mix in SCENARIO_MIXES.values():
            self.assertTrue(set(mix["families"]) <= set(catalog.WORKLOAD_FAMILIES))
            self.assertTrue(set(mix["allocation_sizes"]) <= {1024, 2048, 4096, 8192})
        self.assertTrue(SCENARIO_MIXES["drifting"]["regime_shift"])

    def test_make_fleet_prefix_stable_and_deterministic(self):
        for scenario in catalog.SCENARIOS:
            with self.subTest(scenario=scenario):
                big = make_fleet(scenario, 50, 3)
                small = make_fleet(scenario, 12, 3)
                self.assertEqual(big[:12], small)
                self.assertEqual(make_fleet(scenario, 50, 3), big)
                self.assertNotEqual(make_fleet(scenario, 50, 4), big)

    def test_spec_fields(self):
        specs = make_fleet("mixed_fleet", 200, 1)
        self.assertEqual(specs[0].vm_id, "vm-0001")
        self.assertEqual(specs[199].vm_id, "vm-0200")
        for spec in specs:
            self.assertIn(spec.allocated_mib, (1024, 2048, 4096, 8192))
            self.assertEqual(spec.min_mib, min(256, spec.allocated_mib // 4))
            if spec.latency_critical:
                self.assertIn(spec.family, LATENCY_CRITICAL_FAMILIES)
        families = {s.family for s in specs}
        self.assertEqual(families, set(catalog.WORKLOAD_FAMILIES))

    def test_family_weights_roughly_respected(self):
        specs = make_fleet("ai_sandboxes", 400, 2)
        share = sum(s.family == "agent_sandbox" for s in specs) / len(specs)
        self.assertTrue(0.5 < share < 0.7)

    def test_unknown_scenario(self):
        with self.assertRaises(ValueError):
            make_fleet("nope", 3, 0)


class DemandMatrixTests(unittest.TestCase):
    def test_shape_and_bounds(self):
        specs = make_fleet("web_mix", 8, 1)
        demand = demand_matrix(specs, 300, 1)
        self.assertEqual(demand.shape, (300, 8))
        allocated = np.array([s.allocated_mib for s in specs])
        self.assertTrue(np.all(demand >= 32.0))
        self.assertTrue(np.all(demand <= 0.97 * allocated + 1e-9))

    def test_window_stable(self):
        for scenario in ("ai_sandboxes", "drifting"):
            with self.subTest(scenario=scenario):
                specs = make_fleet(scenario, 6, 2)
                full = demand_matrix(specs, 1200, 2, scenario=scenario)
                for a, b in ((0, 100), (250, 260), (700, 1200), (899, 901)):
                    window = demand_matrix(specs, b - a, 2, start_tick=a, scenario=scenario)
                    np.testing.assert_array_equal(full[a:b], window)

    def test_columns_are_prefix_stable_across_fleet_sizes(self):
        big = make_fleet("mixed_fleet", 20, 4)
        np.testing.assert_array_equal(
            demand_matrix(big, 200, 4)[:, :7], demand_matrix(big[:7], 200, 4)
        )

    def test_seed_changes_demand(self):
        specs = make_fleet("batch_heavy", 5, 0)
        self.assertFalse(np.array_equal(demand_matrix(specs, 200, 0), demand_matrix(specs, 200, 1)))

    def test_drifting_regime_shift_raises_demand(self):
        specs = make_fleet("drifting", 30, 5)
        plain = demand_matrix(specs, 1200, 5)
        shifted = demand_matrix(specs, 1200, 5, scenario="drifting")
        np.testing.assert_array_equal(plain[:90], shifted[:90])
        self.assertTrue(np.all(shifted >= plain - 1e-9))
        self.assertGreater(shifted[900:].mean(), 1.1 * plain[900:].mean())
        allocated = np.array([s.allocated_mib for s in specs])
        self.assertTrue(np.all(shifted <= 0.97 * allocated + 1e-9))

    def test_other_scenarios_have_no_shift(self):
        specs = make_fleet("web_mix", 5, 5)
        np.testing.assert_array_equal(demand_matrix(specs, 300, 5), demand_matrix(specs, 300, 5, scenario="web_mix"))


if __name__ == "__main__":
    unittest.main()
