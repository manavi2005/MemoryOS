"""Tests for engine.forecasting: features, training data, the quantile model, baselines."""

import importlib.util
import json
import tempfile
import time
import unittest
from pathlib import Path

import numpy as np

from engine.forecasting import (
    FEATURE_NAMES,
    HORIZON,
    EwmaForecaster,
    LastValueForecaster,
    QuantileForecaster,
    RollingMaxForecaster,
    coverage,
    make_features,
    make_training_set,
    pinball_loss,
)
from engine.types import HISTORY_TICKS

F = {name: i for i, name in enumerate(FEATURE_NAMES)}
HAS_WORKLOADS = importlib.util.find_spec("engine.workloads") is not None


def synthetic_demand(ticks, allocated, seed=0):
    """Bursty, drifting synthetic working sets in MiB (no dependency on engine.workloads)."""
    rng = np.random.default_rng(seed)
    allocated = np.asarray(allocated, dtype=float)
    n = allocated.shape[0]
    base = rng.uniform(0.15, 0.5, n)
    walk = np.cumsum(rng.normal(0, 0.004, (ticks, n)), axis=0)
    bursts = np.zeros((ticks, n))
    for i in range(n):
        t = 0
        while t < ticks:
            t += int(rng.geometric(1 / 60))
            length = int(rng.integers(3, 20))
            bursts[t : t + length, i] += rng.uniform(0.1, 0.35)
            t += length
    frac = np.clip(base + walk + bursts, 0.05, 0.97)
    return frac * allocated


class FeatureTests(unittest.TestCase):
    def setUp(self):
        self.alloc = np.array([1024.0, 2048.0, 4096.0, 8192.0])
        self.demand = synthetic_demand(200, self.alloc, seed=1)

    def test_shape_and_finite(self):
        X = make_features(self.demand[-HISTORY_TICKS:], self.alloc)
        self.assertEqual(X.shape, (4, len(FEATURE_NAMES)))
        self.assertEqual(X.dtype, np.float64)
        self.assertTrue(np.all(np.isfinite(X)))

    def test_short_history_is_padded_with_oldest_value(self):
        short = self.demand[50:60]
        padded = np.concatenate([np.repeat(short[:1], HISTORY_TICKS - len(short), axis=0), short])
        np.testing.assert_allclose(make_features(short, self.alloc), make_features(padded, self.alloc))

    def test_single_tick_history(self):
        X = make_features(self.demand[:1], self.alloc)
        frac = self.demand[0] / self.alloc
        for name in ("last", "mean_6", "max_12", "max_36"):
            np.testing.assert_allclose(X[:, F[name]], frac)
        for name in ("std_12", "last_minus_mean_6", "slope_12", "max_jump_36", "frac_above_median_36"):
            np.testing.assert_allclose(X[:, F[name]], 0.0, atol=1e-12)
        np.testing.assert_allclose(X[:, F["ticks_since_jump"]], 1.0)
        np.testing.assert_allclose(X[:, F["log2_alloc"]], np.log2(self.alloc) / 14)
        # A 1-D array counts as one tick of history.
        np.testing.assert_allclose(make_features(self.demand[0], self.alloc), X)

    def test_longer_history_uses_last_36_ticks(self):
        np.testing.assert_allclose(
            make_features(self.demand, self.alloc), make_features(self.demand[-HISTORY_TICKS:], self.alloc)
        )

    def test_slope_jump_and_age_features(self):
        alloc = np.array([1000.0])
        ramp = (100.0 + 5.0 * np.arange(36))[:, None]
        X = make_features(ramp, alloc)[0]
        self.assertAlmostEqual(X[F["slope_12"]], 0.005, places=12)
        self.assertAlmostEqual(X[F["max_jump_36"]], 0.005, places=12)
        self.assertEqual(X[F["ticks_since_jump"]], 1.0)  # no rise above 8% of allocation

        step = np.full((36, 1), 200.0)
        step[-4:] = 400.0  # a 20% jump into the fourth-newest tick, three ticks ago
        X = make_features(step, alloc)[0]
        self.assertAlmostEqual(X[F["max_jump_36"]], 0.2)
        self.assertAlmostEqual(X[F["ticks_since_jump"]], 3 / 36)
        self.assertAlmostEqual(X[F["frac_above_median_36"]], 4 / 36)
        self.assertAlmostEqual(X[F["max_36"]], 0.4)

    def test_rejects_mismatched_allocation(self):
        with self.assertRaises(ValueError):
            make_features(self.demand[:10], self.alloc[:3])


class TrainingSetTests(unittest.TestCase):
    def setUp(self):
        self.alloc = np.array([1024.0, 2048.0, 4096.0])
        self.demand = synthetic_demand(100, self.alloc, seed=2)

    def test_shapes_and_stride(self):
        X, y = make_training_set(self.demand, self.alloc)
        m = 100 - HORIZON
        self.assertEqual(X.shape, (m * 3, len(FEATURE_NAMES)))
        self.assertEqual(y.shape, (m * 3,))
        X2, y2 = make_training_set(self.demand, self.alloc, stride=2)
        self.assertEqual(X2.shape[0], len(range(0, m, 2)) * 3)
        self.assertEqual(y2.shape[0], X2.shape[0])

    def test_target_is_future_peak_over_allocation(self):
        _, y = make_training_set(self.demand, self.alloc, wss_noise=0.0)
        y = y.reshape(-1, 3)
        for t in (0, 10, 50, 97):
            expected = self.demand[t + 1 : t + 1 + HORIZON].max(axis=0) / self.alloc
            np.testing.assert_allclose(y[t], expected)

    def test_features_match_runtime_features(self):
        X, _ = make_training_set(self.demand, self.alloc, wss_noise=0.0)
        X = X.reshape(-1, 3, len(FEATURE_NAMES))
        for t in (0, 5, 35, 60, 97):
            history = self.demand[max(0, t - HISTORY_TICKS + 1) : t + 1]
            np.testing.assert_allclose(X[t], make_features(history, self.alloc), atol=1e-12)

    def test_noise_is_seeded_and_target_at_or_above_last_is_common(self):
        X1, y1 = make_training_set(self.demand, self.alloc, rng=np.random.default_rng(5))
        X2, y2 = make_training_set(self.demand, self.alloc, rng=np.random.default_rng(5))
        np.testing.assert_array_equal(X1, X2)
        np.testing.assert_array_equal(y1, y2)
        X0, _ = make_training_set(self.demand, self.alloc, wss_noise=0.0)
        self.assertFalse(np.allclose(X0, X1))  # features really come from noisy history
        self.assertGreater(np.mean(y1 >= X1[:, F["last"]]), 0.5)


class MetricHelperTests(unittest.TestCase):
    def test_pinball_loss(self):
        self.assertAlmostEqual(pinball_loss([1.0], [0.0], 0.9), 0.9)
        self.assertAlmostEqual(pinball_loss([0.0], [1.0], 0.9), 0.1)
        self.assertAlmostEqual(pinball_loss([1.0, 0.0], [0.0, 1.0], 0.5), 0.5)

    def test_coverage(self):
        self.assertAlmostEqual(coverage([1, 2, 3, 4], [1, 1, 3, 5]), 0.75)


class QuantileForecasterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        alloc = np.array([1024.0, 2048.0, 4096.0, 8192.0] * 5)
        X, y = make_training_set(synthetic_demand(1500, alloc, seed=3), alloc, rng=np.random.default_rng(3))
        cls.X, cls.y = X, y
        cls.model = QuantileForecaster(quantile=0.9, max_iter=80).fit(X, y)

    def test_in_sample_coverage_near_quantile(self):
        cov = coverage(self.y, self.model.predict_normalized(self.X))
        self.assertGreater(cov, 0.85)
        self.assertLess(cov, 0.95)

    def test_fast_path_matches_sklearn(self):
        self.assertTrue(self.model.uses_fast_path)
        rows = self.X[:500]
        np.testing.assert_allclose(self.model.predict_normalized(rows), self.model.model.predict(rows), atol=1e-9)

    def test_predict_mib_shape_and_clipping(self):
        alloc = np.array([1024.0, 2048.0, 512.0])
        history = np.tile(np.array([1000.0, 10.0, 500.0]), (20, 1))
        pred = self.model.predict_mib(history, alloc)
        self.assertEqual(pred.shape, (3,))
        self.assertTrue(np.all(pred >= 0))
        self.assertTrue(np.all(pred <= alloc))

    def test_predicting_80_vms_is_fast(self):
        rng = np.random.default_rng(0)
        alloc = rng.choice([1024.0, 2048.0, 4096.0], 80)
        history = alloc * rng.uniform(0.1, 0.9, (HISTORY_TICKS, 80))
        self.model.predict_mib(history, alloc)  # warm up
        timings = []
        for _ in range(30):
            started = time.perf_counter()
            self.model.predict_mib(history, alloc)
            timings.append(time.perf_counter() - started)
        self.assertLess(float(np.median(timings)), 0.005)

    def test_save_load_round_trip(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "forecaster.joblib"
            self.model.metadata = {"note": "test"}
            self.model.save(path)
            sidecar = json.loads(path.with_suffix(".json").read_text())
            self.assertEqual(sidecar["feature_names"], FEATURE_NAMES)
            self.assertEqual(sidecar["quantile"], 0.9)
            self.assertIn("sklearn_version", sidecar)
            self.assertEqual(sidecar["training"], {"note": "test"})

            loaded = QuantileForecaster.load(path)
            np.testing.assert_array_equal(
                loaded.predict_normalized(self.X[:200]), self.model.predict_normalized(self.X[:200])
            )
            self.assertEqual(loaded.quantile, 0.9)
            self.assertEqual(loaded.metadata, {"note": "test"})

            sidecar["feature_names"] = ["something_else"]
            path.with_suffix(".json").write_text(json.dumps(sidecar))
            with self.assertRaises(ValueError):
                QuantileForecaster.load(path)

    def test_unfitted_model_refuses_to_predict(self):
        with self.assertRaises(RuntimeError):
            QuantileForecaster().predict_normalized(self.X[:2])


class BaselineForecasterTests(unittest.TestCase):
    def setUp(self):
        self.alloc = np.array([1024.0, 2048.0, 4096.0])
        self.history = synthetic_demand(40, self.alloc, seed=4)[-30:]

    def test_interface(self):
        for forecaster in (LastValueForecaster(), RollingMaxForecaster(), EwmaForecaster()):
            pred = forecaster.predict_mib(self.history, self.alloc)
            self.assertEqual(pred.shape, (3,), forecaster.name)
            self.assertTrue(np.all((pred >= 0) & (pred <= self.alloc)), forecaster.name)
            pred1 = forecaster.predict_mib(self.history[:1], self.alloc)
            np.testing.assert_allclose(pred1, self.history[0], err_msg=forecaster.name)

    def test_values(self):
        np.testing.assert_allclose(LastValueForecaster().predict_mib(self.history, self.alloc), self.history[-1])
        np.testing.assert_allclose(
            RollingMaxForecaster(window=12).predict_mib(self.history, self.alloc), self.history[-12:].max(axis=0)
        )
        constant = np.full((10, 3), 300.0)
        np.testing.assert_allclose(EwmaForecaster().predict_mib(constant, self.alloc), 300.0)
        wide = EwmaForecaster(k_sigma=3.0).predict_mib(self.history, self.alloc)
        narrow = EwmaForecaster(k_sigma=0.0).predict_mib(self.history, self.alloc)
        self.assertTrue(np.all(wide >= narrow))


@unittest.skipUnless(HAS_WORKLOADS, "engine.workloads is not available yet")
class TrainDefaultForecasterTests(unittest.TestCase):
    def test_small_training_run(self):
        from engine.forecasting import train_default_forecaster

        model, metrics = train_default_forecaster(
            seed=1, n_vms_per_scenario=6, ticks=240, scenarios=["ai_sandboxes", "web_mix"], n_train_seeds=1
        )
        self.assertTrue(model.is_fitted)
        self.assertEqual(metrics["train_seeds"], [1000])
        self.assertEqual(metrics["test_seeds"], [1500])
        for name in ("model", "last_value", "rolling_max", "ewma"):
            row = metrics["held_out"][name]
            self.assertTrue(np.isfinite(row["pinball"]))
            self.assertTrue(0.0 <= row["coverage"] <= 1.0)
            self.assertIn("mean_bound", row["calibrated_at_risk"])
        self.assertEqual(set(metrics["per_scenario"]), {"ai_sandboxes", "web_mix"})
        json.dumps(metrics)  # the management command writes this as JSON
        json.dumps(model.metadata)


if __name__ == "__main__":
    unittest.main()
