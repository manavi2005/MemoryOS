"""Tests for engine.conformal.AdaptiveConformal."""

import json
import unittest

import numpy as np

from engine.conformal import COLD_START_FRACTION, AdaptiveConformal


def run_stream(adaptive, seed, alpha=0.05, steps=3000, shift=None, gamma=0.01, window=240):
    """Bound-then-update on a Gaussian stream; optional mean shift halfway. Returns the miss rate."""
    rng = np.random.default_rng(seed)
    conf = AdaptiveConformal(1, alpha, gamma=gamma, window=window, adaptive=adaptive)
    point = np.zeros(1)
    misses = 0
    for t in range(steps):
        mean = shift if (shift is not None and t >= steps // 2) else 0.0
        realized = mean + rng.standard_normal(1)
        upper, _ = conf.bound(point)
        misses += int(conf.update(point, upper, realized)[0])
    return misses / steps


class CoverageTests(unittest.TestCase):
    def test_iid_miss_rate_matches_alpha(self):
        for adaptive in (True, False):
            for seed in (0, 1):
                rate = run_stream(adaptive, seed)
                self.assertLess(abs(rate - 0.05), 0.02, f"adaptive={adaptive} seed={seed} rate={rate}")

    def test_adaptive_holds_alpha_through_a_mean_shift(self):
        seeds = range(3)
        adaptive = np.mean([run_stream(True, s, shift=2.5) for s in seeds])
        plain = np.mean([run_stream(False, s, shift=2.5) for s in seeds])
        self.assertGreater(plain, 0.05)  # plain split conformal overshoots after the shift
        self.assertLess(abs(adaptive - 0.05), abs(plain - 0.05))
        self.assertLess(abs(adaptive - 0.05), 0.01)


class BoundTests(unittest.TestCase):
    def test_cold_start_uses_conservative_fraction_of_scale(self):
        conf = AdaptiveConformal(3, 0.02)
        upper, alpha_t = conf.bound(np.array([100.0, 200.0, 300.0]), scale=np.array([1000.0, 2000.0, 4000.0]))
        np.testing.assert_allclose(upper, [100 + 150, 200 + 300, 300 + 600])
        np.testing.assert_allclose(alpha_t, 0.02)
        self.assertEqual(COLD_START_FRACTION, 0.15)

    def test_finite_sample_quantile(self):
        conf = AdaptiveConformal(1, 0.1, window=500, min_scores=10, adaptive=False)
        for s in np.random.default_rng(0).permutation(np.arange(1, 101)):
            conf.update([0.0], [1e9], [float(s)])
        # k = ceil(101 * 0.9) = 91, so the 91st smallest score of 1..100.
        upper, _ = conf.bound([0.0])
        self.assertEqual(upper[0], 91.0)

    def test_level_above_one_uses_max_plus_margin(self):
        conf = AdaptiveConformal(1, 0.01, window=40, min_scores=10, adaptive=False, margin=0.5)
        for s in range(1, 41):
            conf.update([0.0], [1e9], [float(s)])
        # k = ceil(41 * 0.99) = 41 > 40 scores.
        upper, _ = conf.bound([0.0])
        self.assertEqual(upper[0], 40.5)

    def test_vm_with_few_scores_borrows_pooled_scores(self):
        conf = AdaptiveConformal(2, 0.1, min_scores=30, adaptive=False)
        for s in range(1, 101):
            conf.update([0.0, 0.0], [1e9, 1e9], [float(s), np.nan])  # VM 1 is never scored
        self.assertEqual(conf.score_counts().tolist(), [100, 0])
        upper, _ = conf.bound([0.0, 10.0])
        self.assertEqual(upper[0], 91.0)
        self.assertEqual(upper[1], 10.0 + 91.0)

    def test_scores_are_in_units_of_scale(self):
        conf = AdaptiveConformal(1, 0.1, min_scores=1, adaptive=False)
        for _ in range(50):
            conf.update([1000.0], [1e9], [1100.0], scale=[2000.0])  # score 0.05 of scale
        upper, _ = conf.bound([500.0], scale=[4000.0])
        self.assertAlmostEqual(upper[0], 500.0 + 0.05 * 4000.0)


class UpdateTests(unittest.TestCase):
    def test_aci_step_direction(self):
        conf = AdaptiveConformal(2, 0.1, gamma=0.01)
        missed = conf.update([0.0, 0.0], [1.0, 1.0], [2.0, 0.5])
        self.assertEqual(missed.tolist(), [True, False])
        np.testing.assert_allclose(conf.alpha_t, [0.1 + 0.01 * (0.1 - 1), 0.1 + 0.01 * 0.1])
        self.assertEqual(conf.misses.tolist(), [1, 0])
        self.assertEqual(conf.checks.tolist(), [1, 1])

    def test_alpha_t_is_clipped(self):
        conf = AdaptiveConformal(1, 0.1, gamma=0.5, alpha_bounds=(0.01, 0.3))
        for _ in range(10):
            conf.update([0.0], [0.0], [1.0])
        self.assertAlmostEqual(conf.alpha_t[0], 0.01)
        for _ in range(10):
            conf.update([0.0], [10.0], [1.0])
        self.assertAlmostEqual(conf.alpha_t[0], 0.3)

    def test_non_adaptive_keeps_alpha(self):
        conf = AdaptiveConformal(1, 0.05, adaptive=False)
        for _ in range(20):
            conf.update([0.0], [0.0], [1.0])
        self.assertEqual(conf.alpha_t[0], 0.05)

    def test_masked_and_missing_entries_are_skipped(self):
        conf = AdaptiveConformal(3, 0.1)
        missed = conf.update([0.0, 0.0, 0.0], [1.0, 1.0, np.nan], [5.0, 5.0, 5.0], mask=[True, False, True])
        self.assertEqual(missed.tolist(), [True, False, False])
        self.assertEqual(conf.checks.tolist(), [1, 0, 0])
        self.assertEqual(conf.score_counts().tolist(), [1, 0, 0])

    def test_window_keeps_latest_scores(self):
        conf = AdaptiveConformal(1, 0.1, window=5, min_scores=1, adaptive=False)
        for s in range(10):
            conf.update([0.0], [1e9], [float(s)])
        self.assertEqual(conf.get_state()["scores"], [[5.0, 6.0, 7.0, 8.0, 9.0]])


class StateTests(unittest.TestCase):
    def test_round_trip_through_json(self):
        rng = np.random.default_rng(0)
        a = AdaptiveConformal(4, 0.05, window=50, min_scores=10)
        scale = np.array([1024.0, 2048.0, 4096.0, 8192.0])
        for _ in range(120):
            point = rng.uniform(0, 500, 4)
            upper, _ = a.bound(point, scale)
            a.update(point, upper, point + rng.normal(0, 50, 4), scale=scale)

        b = AdaptiveConformal(4, 0.05, window=50, min_scores=10)
        b.set_state(json.loads(json.dumps(a.get_state())))
        for _ in range(60):
            point = rng.uniform(0, 500, 4)
            ua, ra = a.bound(point, scale)
            ub, rb = b.bound(point, scale)
            np.testing.assert_array_equal(ua, ub)
            np.testing.assert_array_equal(ra, rb)
            realized = point + rng.normal(0, 80, 4)
            np.testing.assert_array_equal(a.update(point, ua, realized, scale), b.update(point, ub, realized, scale))
        np.testing.assert_array_equal(a.misses, b.misses)

    def test_state_has_no_nan_and_checks_size(self):
        conf = AdaptiveConformal(2, 0.05)
        state = conf.get_state()
        json.dumps(state, allow_nan=False)
        with self.assertRaises(ValueError):
            AdaptiveConformal(3, 0.05).set_state(state)

    def test_changed_alpha_rescales_alpha_t(self):
        old = AdaptiveConformal(1, 0.02)
        old.alpha_t[:] = 0.01
        new = AdaptiveConformal(1, 0.04)
        new.set_state(old.get_state())
        self.assertAlmostEqual(new.alpha_t[0], 0.02)


if __name__ == "__main__":
    unittest.main()
