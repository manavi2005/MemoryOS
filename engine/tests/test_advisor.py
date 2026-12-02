"""Tests for engine.advisor: synthetic pools where the safe count is known, the two scenarios, the backtest, edge cases."""

import math
import unittest

import numpy as np

from engine import advisor
from engine.advisor import AdvisorError, advise, backtest_verdict, history_needed_ticks


def binomial_tail(n, k, p):
    """P(Binomial(n, p) > k)."""
    return sum(math.comb(n, j) * p**j * (1 - p) ** (n - j) for j in range(k + 1, n + 1))


def bernoulli_pool(vms, ticks, p, alloc=1000.0, seed=0):
    """Each VM uses its whole allocation with chance p in each interval, independently of everything else."""
    rng = np.random.default_rng(seed)
    return [np.where(rng.random(ticks) < p, alloc, 0.0) for _ in range(vms)]


class KnownAnswerTests(unittest.TestCase):
    def test_constant_demand_gives_the_exact_count(self):
        # Every VM uses exactly half of its 1000 MiB; a 10000 MiB host fits 20 such VMs and not 21.
        traces = [np.full(400, 500.0) for _ in range(10)]
        result = advise(traces, [1000] * 10, 10000)
        self.assertEqual(result.static_n, 10)
        for risk, level in result.levels.items():
            with self.subTest(risk=risk):
                self.assertEqual(level.aligned.n, 20)
                self.assertEqual(level.shuffled.n, 20)
                self.assertEqual(level.n, 20)
                self.assertEqual(level.binding, "both")
                self.assertAlmostEqual(level.ratio, 2.0)
                self.assertEqual(level.gain_vms, 10)
                self.assertEqual(level.aligned.mean_rate, 0.0)
                self.assertEqual(level.backtest.n_train, 20)
                self.assertEqual(level.backtest.realised_rate, 0.0)
                self.assertTrue(level.backtest.met)
        # Just past the answer every interval runs short.
        row = result.curve[20]
        self.assertEqual(row["n"], 21)
        self.assertEqual(row["aligned_mean"], 1.0)
        self.assertEqual(row["shuffled_mean"], 1.0)

    def test_mixed_allocations_use_the_mean_allocation(self):
        # Shares of 0.5 everywhere, allocations 1000 and 3000 (mean 2000): 20000 / (2000 x 0.5) = 20 slots.
        traces = [np.full(300, 500.0), np.full(300, 1500.0)] * 3
        result = advise(traces, [1000, 3000] * 3, 20000, risks=(0.01,))
        self.assertAlmostEqual(result.mean_allocation_mib, 2000.0)
        self.assertEqual(result.static_n, 10)
        self.assertAlmostEqual(result.static_ratio, 1.0)
        self.assertEqual(result.levels[0.01].n, 20)
        self.assertAlmostEqual(result.levels[0.01].ratio, 2.0)

    def test_independent_random_matches_the_binomial_answer(self):
        # Sum of N independent 0/1 VMs is Binomial(N, 0.1); the host (5 slots) runs short when it passes 5.
        risk = 0.01
        expected = max(n for n in range(1, 40) if binomial_tail(n, 5, 0.1) <= risk)  # 19
        traces = bernoulli_pool(300, 2000, 0.1)
        result = advise(traces, [1000] * 300, 5000, risks=(risk,))
        level = result.levels[risk]
        # Shuffled assumes independence, which is true here, so it lands on the analytic count
        # (the upper confidence bound can only make it a little stricter).
        self.assertLessEqual(level.shuffled.n, expected)
        self.assertGreaterEqual(level.shuffled.n, expected - 2)
        # Aligned agrees up to duplicate draws, which move in lockstep and make it a little stricter.
        self.assertLessEqual(level.aligned.n, level.shuffled.n + 1)
        self.assertGreaterEqual(level.aligned.n, expected - 3)
        self.assertEqual(level.n, min(level.aligned.n, level.shuffled.n))
        self.assertLessEqual(level.shuffled.upper_rate, risk)
        self.assertLessEqual(level.aligned.upper_rate, risk)

    def test_perfectly_correlated_bursts_bind_the_aligned_scenario(self):
        # Every VM sits at 20% and jumps to 90% in the same 5% of intervals.
        t = np.arange(1000)
        share = np.where(t % 20 == 0, 0.9, 0.2)
        traces = [share * 1000.0 for _ in range(50)]
        result = advise(traces, [1000] * 50, 18000)
        for risk, level in result.levels.items():
            with self.subTest(risk=risk):
                # Aligned: all bursts land together, so 0.9 N must fit in 18 slots: N = 20.
                self.assertEqual(level.aligned.n, 20)
                # Shuffled spreads the bursts out and allows far more.
                self.assertGreater(level.shuffled.n, 40)
                self.assertEqual(level.n, 20)
                self.assertEqual(level.binding, "aligned")
                self.assertEqual(level.gain_vms, 2)


class ScenarioOrderingTests(unittest.TestCase):
    def test_aligned_is_at_least_as_risky_as_shuffled_when_vms_burst_together(self):
        t = np.arange(600)
        traces = [np.where((t + k) % 30 < 3, 0.95, 0.3) * 1000.0 for k in range(3)] * 8
        result = advise(traces, [1000] * 24, 12000, risks=(0.01,))
        for row in result.curve:
            if row["n"] <= 30:
                self.assertGreaterEqual(row["aligned_mean"] + 1e-12, row["shuffled_mean"], row)
        level = result.levels[0.01]
        self.assertLessEqual(level.aligned.n, level.shuffled.n)

    def test_rates_never_fall_as_vms_are_added(self):
        traces = bernoulli_pool(60, 500, 0.2, seed=3)
        result = advise(traces, [1000] * 60, 8000, risks=(0.01,))
        shuffled = [row["shuffled_mean"] for row in result.curve]
        self.assertEqual(shuffled, sorted(shuffled))
        self.assertEqual(result.curve[0]["n"], 1)
        self.assertEqual([row["n"] for row in result.curve], list(range(1, len(result.curve) + 1)))

    def test_upper_bound_is_never_below_the_estimate(self):
        traces = bernoulli_pool(40, 400, 0.3, seed=4)
        result = advise(traces, [1000] * 40, 8000)
        for row in result.curve:
            for scenario in advisor.SCENARIOS:
                self.assertGreaterEqual(row[f"{scenario}_upper"], row[f"{scenario}_mean"])

    def test_same_seed_same_answer(self):
        traces = bernoulli_pool(30, 300, 0.2, seed=5)
        first = advise(traces, [1000] * 30, 6000, seed=7).to_dict()
        second = advise(traces, [1000] * 30, 6000, seed=7).to_dict()
        self.assertEqual(first, second)


class BacktestTests(unittest.TestCase):
    def test_stationary_pool_hits_its_target_within_tolerance(self):
        risk = 0.01
        traces = bernoulli_pool(300, 2000, 0.1, seed=11)
        level = advise(traces, [1000] * 300, 5000, risks=(risk,)).levels[risk]
        backtest = level.backtest
        self.assertIsNotNone(backtest)
        self.assertEqual(backtest.target, risk)
        self.assertEqual(backtest.train_ticks, 1000)
        self.assertEqual(backtest.test_ticks, 1000)
        self.assertLessEqual(backtest.realised_rate, advisor.NEAR_FACTOR * risk)
        self.assertIn(backtest.verdict, ("met", "near"))
        self.assertLessEqual(abs(backtest.n_train - level.n), 2)
        for scenario in advisor.SCENARIOS:
            self.assertGreater(backtest.realised[scenario]["intervals"], 0)

    def test_heavier_second_half_is_reported_as_a_miss(self):
        rng = np.random.default_rng(1)
        traces = []
        for _ in range(100):
            x = np.where(rng.random(2000) < 0.1, 1000.0, 0.0)
            x[1000:] = np.where(rng.random(1000) < 0.25, 1000.0, 0.0)
            traces.append(x)
        level = advise(traces, [1000] * 100, 5000, risks=(0.01,)).levels[0.01]
        self.assertEqual(level.backtest.verdict, "missed")
        self.assertFalse(level.backtest.met)
        self.assertGreater(level.backtest.realised_rate, 0.1)
        # The full-history answer already includes the heavier half, so it is lower than the first half's.
        self.assertLess(level.n, level.backtest.n_train)

    def test_verdict_bands(self):
        self.assertEqual(backtest_verdict(0.0, 0.01), "met")
        self.assertEqual(backtest_verdict(0.01, 0.01), "met")
        self.assertEqual(backtest_verdict(0.014, 0.01), "near")
        self.assertEqual(backtest_verdict(0.02, 0.01), "missed")

    def test_backtest_can_be_skipped(self):
        result = advise([np.full(200, 100.0)] * 4, [1000] * 4, 4000, backtest=False)
        self.assertTrue(all(level.backtest is None for level in result.levels.values()))
        self.assertEqual(result.backtest_note, "Backtest not run.")


class EdgeCaseTests(unittest.TestCase):
    def test_short_history_is_flagged_weak(self):
        result = advise([np.full(100, 300.0)] * 6, [1000] * 6, 4000)
        self.assertTrue(any("Weak estimate" in w for w in result.warnings))
        for level in result.levels.values():
            self.assertTrue(level.weak)
        self.assertEqual(result.median_trace_ticks, 100)

    def test_history_needed_grows_with_lower_risk(self):
        self.assertEqual(history_needed_ticks(0.01), 300)
        self.assertEqual(history_needed_ticks(0.001), 3000)
        self.assertEqual(history_needed_ticks(0.0001), 30000)
        result = advise([np.full(400, 300.0)] * 6, [1000] * 6, 4000)
        self.assertFalse(result.levels[0.01].weak)
        self.assertTrue(result.levels[0.001].weak)

    def test_too_little_history_is_refused(self):
        with self.assertRaises(AdvisorError):
            advise([np.full(50, 300.0)] * 6, [1000] * 6, 4000)

    def test_missing_samples_are_filled_and_sparse_vms_left_out(self):
        rng = np.random.default_rng(2)
        patchy = np.full(400, 500.0)
        patchy[rng.choice(400, 120, replace=False)] = np.nan  # 30% missing: kept and filled
        sparse = np.full(400, np.nan)
        sparse[:100] = 500.0  # 75% missing: left out
        steady = [np.full(400, 500.0) for _ in range(4)]
        result = advise([patchy, sparse, *steady], [1000] * 6, 10000)
        self.assertEqual(result.pool_vms, 5)
        self.assertEqual(result.dropped_vms, 1)
        self.assertEqual(result.filled_readings, 120)
        self.assertTrue(any("left out" in w for w in result.warnings))
        self.assertEqual(result.levels[0.01].n, 20)  # filling with the previous reading keeps the constant

    def test_leading_gap_takes_the_first_reading(self):
        trace = np.full(300, np.nan)
        trace[60:] = 400.0
        result = advise([trace] * 4, [1000] * 4, 4000)
        self.assertEqual(result.filled_readings, 4 * 60)
        self.assertEqual(result.levels[0.01].n, 10)

    def test_empty_and_all_dropped_pools_are_refused(self):
        with self.assertRaises(AdvisorError):
            advise([], [], 4000)
        with self.assertRaises(AdvisorError):
            advise([np.full(300, np.nan)] * 3, [1000] * 3, 4000)
        with self.assertRaises(AdvisorError):
            advise([np.full(300, 100.0)], [1000, 2000], 4000)

    def test_tiny_pool_warns(self):
        result = advise([np.full(300, 300.0), np.full(300, 400.0)], [1000, 1000], 4000)
        self.assertTrue(any("Only 2 VMs" in w for w in result.warnings))

    def test_host_smaller_than_one_vm(self):
        result = advise([np.full(300, 900.0)] * 4, [1000] * 4, 800)
        self.assertEqual(result.static_n, 0)
        self.assertEqual(result.levels[0.01].n, 0)
        self.assertEqual(result.levels[0.01].ratio, 0.0)
        self.assertTrue(any("not even one VM fits" in w for w in result.warnings))

    def test_idle_pool_stops_at_the_ratio_cap(self):
        result = advise([np.zeros(300)] * 4, [1000] * 4, 4000)
        level = result.levels[0.01]
        self.assertTrue(level.capped)
        self.assertEqual(level.n, int(advisor.MAX_RATIO * 4))
        self.assertAlmostEqual(level.ratio, advisor.MAX_RATIO)
        self.assertTrue(any("lower bounds" in w for w in result.warnings))

    def test_bad_inputs_are_refused(self):
        traces = [np.full(300, 100.0)] * 4
        with self.assertRaises(AdvisorError):
            advise(traces, [1000] * 4, 0)
        with self.assertRaises(AdvisorError):
            advise(traces, [1000] * 4, 4000, risks=(1.5,))
        with self.assertRaises(AdvisorError):
            advise(traces, [1000] * 4, 4000, replicates=5)

    def test_histories_of_different_lengths(self):
        # A short host history limits the aligned scenario to the intervals every drawn VM covers;
        # shuffled wraps each VM around its own history.
        long_traces = [np.full(600, 300.0)] * 4
        short_traces = [np.full(120, 300.0)] * 4
        result = advise(long_traces + short_traces, [1000] * 8, 4000, risks=(0.01,))
        self.assertEqual(result.window_ticks, 600)
        level = result.levels[0.01]
        self.assertEqual(level.n, 13)  # 13 x 0.3 = 3.9 slots fit in 4, 14 x 0.3 = 4.2 do not
        self.assertLess(level.aligned.intervals, level.shuffled.intervals)

    def test_to_dict_has_hours(self):
        result = advise([np.full(720, 300.0)] * 4, [1000] * 4, 4000).to_dict()
        self.assertAlmostEqual(result["window_hours"], 2.0)
        self.assertAlmostEqual(result["median_trace_hours"], 2.0)
        self.assertIn(0.01, result["levels"])
        self.assertIn("verdict", result["levels"][0.01]["backtest"])


if __name__ == "__main__":
    unittest.main()
