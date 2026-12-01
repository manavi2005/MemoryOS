"""Working-set forecasting for MemoryOS.

The controller needs, for every VM, an upper estimate of how much memory the VM
will use over the next HORIZON ticks. This module provides:

* `make_features`: a fixed set of features computed from the recent history of
  working-set estimates, all normalised by the VM's allocation so one model
  serves VMs of every size.
* `QuantileForecaster`: a small gradient-boosted model trained with the pinball
  (quantile) loss. It predicts a high quantile of the next-HORIZON-tick maximum.
* Simple baseline forecasters with the same `predict_mib` interface.
* `train_default_forecaster`: trains on simulated fleets and reports held-out
  metrics for the model and every baseline.

The forecast is only a point estimate. `engine.conformal` turns it into a bound
whose miss rate tracks the operator's risk budget.

Pure numpy and scikit-learn. No Django imports.
"""

from __future__ import annotations

import json
import math
import os
import threading
import time
import warnings
from pathlib import Path

import numpy as np

from .types import HISTORY_TICKS

# A balloon deflate takes effect on the next tick, so a limit chosen now must
# cover demand for this tick's successor and the one after it.
HORIZON = 2

# A rise of more than this fraction of the allocation in one tick counts as a jump.
JUMP_THRESHOLD = 0.08

FEATURE_NAMES = [
    "last",
    "mean_6",
    "max_12",
    "max_36",
    "std_12",
    "last_minus_mean_6",
    "slope_12",
    "max_jump_36",
    "ticks_since_jump",
    "frac_above_median_36",
    "log2_alloc",
]

# Small and fast: about 150 shallow trees predict 80 VMs in well under a millisecond.
DEFAULT_HGB_PARAMS = {
    "max_iter": 150,
    "learning_rate": 0.1,
    "max_leaf_nodes": 15,
    "min_samples_leaf": 60,
    "l2_regularization": 1.0,
    "early_stopping": False,
    "random_state": 0,
}

MODEL_FORMAT = "memoryos-quantile-forecaster"
MODEL_FORMAT_VERSION = 1

_SLOPE_X = np.arange(12, dtype=np.float64) - 5.5
_SLOPE_DENOM = float(np.sum(_SLOPE_X**2))


# ---------------------------------------------------------------------------
# Features
# ---------------------------------------------------------------------------


def _as_history(history):
    """Return history as a float64 (k, n) array; a 1-D input is one tick."""
    h = np.asarray(history, dtype=np.float64)
    if h.ndim == 1:
        h = h[None, :]
    if h.ndim != 2 or h.shape[0] == 0:
        raise ValueError(f"history must have shape (k, n) with k >= 1, got {h.shape}")
    return h


def _as_allocated(allocated, n):
    a = np.asarray(allocated, dtype=np.float64).reshape(-1)
    if a.shape[0] != n:
        raise ValueError(f"allocated has {a.shape[0]} entries but history has {n} VMs")
    return a


def _pad_history(h):
    """Keep the last HISTORY_TICKS rows; pad shorter histories by repeating the oldest row."""
    k = h.shape[0]
    if k >= HISTORY_TICKS:
        return h[-HISTORY_TICKS:]
    pad = np.repeat(h[:1], HISTORY_TICKS - k, axis=0)
    return np.concatenate([pad, h], axis=0)


def _window_features(w, log_alloc):
    """
    Compute FEATURE_NAMES from normalised windows.

    `w` has shape (..., HISTORY_TICKS) with time on the last axis (oldest first),
    already divided by allocation. `log_alloc` broadcasts against w[..., 0].
    Returns an array of shape (..., F).
    """
    last = w[..., -1]
    tail6 = w[..., -6:]
    tail12 = w[..., -12:]
    mean6 = tail6.mean(axis=-1)
    max12 = tail12.max(axis=-1)
    max36 = w.max(axis=-1)
    std12 = tail12.std(axis=-1)
    # Least-squares slope over the last 12 ticks, in allocation fractions per tick.
    slope12 = (tail12 @ _SLOPE_X) / _SLOPE_DENOM

    diffs = np.diff(w, axis=-1)  # diffs[..., j] is the change from tick j to j+1
    max_jump = np.maximum(diffs.max(axis=-1), 0.0)
    # Reverse so index 0 is the jump into the newest tick: its position is the age of the last jump.
    big = diffs[..., ::-1] > JUMP_THRESHOLD
    any_big = big.any(axis=-1)
    age = np.where(any_big, big.argmax(axis=-1), HISTORY_TICKS).astype(np.float64)
    ticks_since_jump = np.minimum(age / HISTORY_TICKS, 1.0)

    median = np.median(w, axis=-1)
    frac_above = (w > 1.2 * median[..., None]).mean(axis=-1)

    log_alloc_b = np.broadcast_to(log_alloc, last.shape)
    return np.stack(
        [
            last,
            mean6,
            max12,
            max36,
            std12,
            last - mean6,
            slope12,
            max_jump,
            ticks_since_jump,
            frac_above,
            log_alloc_b,
        ],
        axis=-1,
    )


def _log_alloc(allocated):
    return np.log2(np.maximum(allocated, 1.0)) / 14.0


def make_features(history, allocated):
    """
    Build the feature matrix for one decision.

    history: (k, n) recent working-set estimates in MiB, oldest first. Any k >= 1
        works: only the last HISTORY_TICKS rows are used, and shorter histories
        are padded by repeating the oldest row.
    allocated: (n,) allocation per VM in MiB.

    Returns an (n, len(FEATURE_NAMES)) float64 array. Every memory feature is a
    fraction of the VM's allocation.
    """
    h = _as_history(history)
    n = h.shape[1]
    alloc = _as_allocated(allocated, n)
    safe_alloc = np.maximum(alloc, 1.0)
    w = (_pad_history(h) / safe_alloc).T  # (n, HISTORY_TICKS)
    return _window_features(w, _log_alloc(alloc))


def observe_demand(demand, wss_noise, rng):
    """Noisy working-set estimates like the ones the controller sees (relative Gaussian noise, never negative)."""
    demand = np.asarray(demand, dtype=np.float64)
    if wss_noise <= 0:
        return demand.copy()
    noisy = demand * (1.0 + wss_noise * rng.standard_normal(demand.shape))
    return np.maximum(noisy, 0.0)


def _sliding_windows(series):
    """(T, n) series to (T, n, HISTORY_TICKS) windows ending at each tick, padded at the start."""
    pad = np.repeat(series[:1], HISTORY_TICKS - 1, axis=0)
    padded = np.concatenate([pad, series], axis=0)
    return np.lib.stride_tricks.sliding_window_view(padded, HISTORY_TICKS, axis=0)


def _future_max(demand, horizon):
    """fut[t] = max(demand[t+1 : t+1+horizon]) for t in 0..T-horizon-1."""
    T = demand.shape[0]
    stacked = np.stack([demand[1 + j : T - horizon + 1 + j] for j in range(horizon)], axis=0)
    return stacked.max(axis=0)


def make_training_set(demand, allocated, horizon=HORIZON, stride=1, wss_noise=0.02, rng=None):
    """
    Turn a demand matrix into supervised examples.

    demand: (T, n) true working set in MiB. allocated: (n,) MiB.
    Features come from NOISY history (what the controller would see); the target
    is the true maximum demand over the next `horizon` ticks divided by allocation.
    `rng` is a numpy Generator for the observation noise; None means
    np.random.default_rng(0), so results are reproducible either way.

    Returns (X, y) with X of shape (m * n, F) and y of shape (m * n,), where
    m = len(range(0, T - horizon, stride)). Rows are ordered tick-major.
    """
    demand = np.asarray(demand, dtype=np.float64)
    if demand.ndim != 2:
        raise ValueError(f"demand must be (T, n), got {demand.shape}")
    if int(horizon) < 1:
        raise ValueError("horizon must be >= 1")
    horizon = int(horizon)
    T, n = demand.shape
    if T <= horizon:
        return np.empty((0, len(FEATURE_NAMES))), np.empty(0)
    alloc = _as_allocated(allocated, n)
    safe_alloc = np.maximum(alloc, 1.0)
    rng = rng if rng is not None else np.random.default_rng(0)

    noisy = observe_demand(demand, wss_noise, rng)
    ticks = np.arange(0, T - horizon, max(1, int(stride)))
    windows = _sliding_windows(noisy)[ticks] / safe_alloc[None, :, None]  # (m, n, 36)
    X = _window_features(windows, _log_alloc(alloc)[None, :])
    y = _future_max(demand, horizon)[ticks] / safe_alloc[None, :]
    return X.reshape(-1, len(FEATURE_NAMES)), y.reshape(-1)


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------


def pinball_loss(y_true, y_pred, q):
    """Mean pinball (quantile) loss of predictions `y_pred` for quantile `q`."""
    diff = np.asarray(y_true, dtype=np.float64) - np.asarray(y_pred, dtype=np.float64)
    return float(np.mean(np.maximum(q * diff, (q - 1.0) * diff)))


def coverage(y_true, upper):
    """Fraction of entries where the realised value is at or below the bound."""
    y_true = np.asarray(y_true, dtype=np.float64)
    if y_true.size == 0:
        return float("nan")
    return float(np.mean(y_true <= np.asarray(upper, dtype=np.float64)))


# ---------------------------------------------------------------------------
# Forecasters
# ---------------------------------------------------------------------------


class _FlatEnsemble:
    """
    All trees of a fitted HistGradientBoostingRegressor flattened into numpy arrays.

    scikit-learn predicts tree by tree in a Python loop, which costs about 80
    microseconds per tree regardless of batch size (12 ms for 150 trees and 80
    VMs). Here every tree advances one level per numpy step, so the cost is a
    few vectorised gathers per level. Leaves point to themselves, so a fixed
    number of steps (the deepest leaf) reaches every leaf.

    This reads private scikit-learn attributes. `build` checks its output
    against model.predict and returns None on any mismatch or missing
    attribute, in which case the caller keeps using model.predict.
    """

    def __init__(self, feature, threshold, missing_left, left, right, value, roots, depth, baseline):
        self.feature = feature
        self.threshold = threshold
        self.missing_left = missing_left
        self.left = left
        self.right = right
        self.value = value
        self.roots = roots
        self.depth = depth
        self.baseline = baseline

    @classmethod
    def build(cls, model, n_features):
        try:
            predictors = [p for it in model._predictors for p in it]
            if any(len(it) != 1 for it in model._predictors):
                return None
            baseline = float(np.asarray(model._baseline_prediction).reshape(-1)[0])
            feats, thrs, miss, lefts, rights, vals, roots = [], [], [], [], [], [], []
            depth = 0
            offset = 0
            for p in predictors:
                nodes = p.nodes
                if np.any(nodes["is_categorical"]):
                    return None
                k = len(nodes)
                is_leaf = nodes["is_leaf"].astype(bool)
                own = np.arange(k) + offset
                lefts.append(np.where(is_leaf, own, nodes["left"].astype(np.int64) + offset))
                rights.append(np.where(is_leaf, own, nodes["right"].astype(np.int64) + offset))
                feats.append(np.where(is_leaf, 0, nodes["feature_idx"]).astype(np.int64))
                thrs.append(nodes["num_threshold"].astype(np.float64))
                miss.append(nodes["missing_go_to_left"].astype(bool))
                vals.append(np.where(is_leaf, nodes["value"], 0.0).astype(np.float64))
                roots.append(offset)
                depth = max(depth, int(nodes["depth"].max()))
                offset += k
            flat = cls(
                np.concatenate(feats),
                np.concatenate(thrs),
                np.concatenate(miss),
                np.concatenate(lefts),
                np.concatenate(rights),
                np.concatenate(vals),
                np.asarray(roots, dtype=np.int64),
                depth,
                baseline,
            )
            check_rng = np.random.default_rng(0)
            check = check_rng.uniform(-0.2, 1.2, size=(64, n_features))
            check[32:][check_rng.random((32, n_features)) < 0.2] = np.nan  # missing-value routing too
            if not np.allclose(flat.predict(check), model.predict(check), rtol=1e-9, atol=1e-9):
                return None
            return flat
        except (AttributeError, KeyError, TypeError, ValueError, IndexError):
            return None

    def predict(self, X):
        X = np.asarray(X, dtype=np.float64)
        rows = np.arange(X.shape[0])[None, :]
        node = np.repeat(self.roots[:, None], X.shape[0], axis=1)  # (trees, samples)
        has_nan = bool(np.isnan(X).any())
        for _ in range(self.depth):
            x = X[rows, self.feature[node]]
            go_left = x <= self.threshold[node]
            if has_nan:
                go_left |= np.isnan(x) & self.missing_left[node]
            node = np.where(go_left, self.left[node], self.right[node])
        return self.value[node].sum(axis=0) + self.baseline


class QuantileForecaster:
    """
    Gradient-boosted quantile regression of the next-HORIZON-tick peak working set.

    Wraps scikit-learn's HistGradientBoostingRegressor with loss="quantile". The
    model works in allocation fractions; predict_mib converts back to MiB.
    """

    name = "quantile_gbm"

    def __init__(self, quantile=0.90, **hgb_params):
        if not 0.0 < quantile < 1.0:
            raise ValueError("quantile must be in (0, 1)")
        self.quantile = float(quantile)
        self.hgb_params = {**DEFAULT_HGB_PARAMS, **hgb_params}
        self.model = None
        self.metadata = {}
        self._flat = None
        self._flat_checked = False

    def fit(self, X, y):
        """Fit on features X (m, F) and normalised targets y (m,). Returns self."""
        from sklearn.ensemble import HistGradientBoostingRegressor

        X = np.asarray(X, dtype=np.float64)
        y = np.asarray(y, dtype=np.float64)
        if X.ndim != 2 or X.shape[1] != len(FEATURE_NAMES):
            raise ValueError(f"X must be (m, {len(FEATURE_NAMES)}), got {X.shape}")
        self.model = HistGradientBoostingRegressor(
            loss="quantile", quantile=self.quantile, **self.hgb_params
        )
        self.model.fit(X, y)
        self._flat = None
        self._flat_checked = False
        return self

    @property
    def is_fitted(self):
        return self.model is not None

    @property
    def uses_fast_path(self):
        """True when predictions use the flattened numpy ensemble instead of model.predict."""
        return self._fast() is not None

    def _fast(self):
        if not getattr(self, "_flat_checked", False):
            self._flat = _FlatEnsemble.build(self.model, len(FEATURE_NAMES)) if self.model else None
            self._flat_checked = True
        return self._flat

    def predict_normalized(self, features):
        """Predicted quantile of the next-HORIZON peak, as a fraction of allocation, per row."""
        if self.model is None:
            raise RuntimeError("QuantileForecaster is not fitted")
        X = np.asarray(features, dtype=np.float64)
        # The fast path indexes columns directly and would not notice a wrong width.
        if X.ndim != 2 or X.shape[1] != len(FEATURE_NAMES):
            raise ValueError(f"features must be (rows, {len(FEATURE_NAMES)}), got {X.shape}")
        flat = self._fast()
        # For large batches scikit-learn's threaded predictor is faster than the numpy walk.
        if flat is not None and X.shape[0] <= 4096:
            return flat.predict(X)
        return self.model.predict(X)

    def predict_mib(self, history, allocated):
        """(n,) predicted peak working set in MiB for each VM, clipped to [0, allocated]."""
        h = _as_history(history)
        alloc = _as_allocated(allocated, h.shape[1])
        pred = self.predict_normalized(make_features(h, alloc)) * alloc
        return np.clip(pred, 0.0, alloc)

    @staticmethod
    def sidecar_path(path):
        """The JSON metadata file stored next to a model file (same name, .json suffix)."""
        path = Path(path)
        return path.with_suffix(".json") if path.suffix != ".json" else path.with_suffix(".meta.json")

    def describe(self):
        """JSON-friendly description written to the sidecar."""
        import sklearn

        return {
            "format": MODEL_FORMAT,
            "format_version": MODEL_FORMAT_VERSION,
            "feature_names": list(FEATURE_NAMES),
            "quantile": self.quantile,
            "horizon": HORIZON,
            "history_ticks": HISTORY_TICKS,
            "hgb_params": dict(self.hgb_params),
            "sklearn_version": sklearn.__version__,
            "numpy_version": np.__version__,
            "training": self.metadata,
        }

    def save(self, path):
        """
        Write the fitted estimator with joblib plus a JSON sidecar describing it.

        Both files are written to a temporary name and renamed into place, the
        sidecar first. A web process that reloads the model when the model
        file changes therefore never reads a half-written file, and always
        finds the matching sidecar already in place.
        """
        import joblib

        if self.model is None:
            raise RuntimeError("Cannot save an unfitted QuantileForecaster")
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        sidecar_text = json.dumps(self.describe(), indent=2, sort_keys=True, default=_json_default) + "\n"
        _atomic_write(self.sidecar_path(path), lambda tmp: tmp.write_text(sidecar_text))
        _atomic_write(path, lambda tmp: joblib.dump(self.model, tmp))
        return path

    @classmethod
    def load(cls, path):
        """
        Load a model written by save().

        The joblib file is a pickle: only load files this deployment produced.
        Raises ValueError if the sidecar says the model uses different features.
        """
        import joblib
        import sklearn
        from sklearn.ensemble import HistGradientBoostingRegressor

        path = Path(path)
        meta = {}
        sidecar = cls.sidecar_path(path)
        if sidecar.exists():
            meta = json.loads(sidecar.read_text())
            if meta.get("feature_names") != list(FEATURE_NAMES):
                raise ValueError("Model was trained with a different feature set; retrain it.")
            if meta.get("sklearn_version") != sklearn.__version__:
                warnings.warn(
                    f"Forecaster was saved with scikit-learn {meta.get('sklearn_version')}, "
                    f"running {sklearn.__version__}",
                    RuntimeWarning,
                    stacklevel=2,
                )
        model = joblib.load(path)
        if not isinstance(model, HistGradientBoostingRegressor):
            raise ValueError(f"{path} does not contain a HistGradientBoostingRegressor")
        quantile = meta.get("quantile", getattr(model, "quantile", 0.9))
        obj = cls(quantile=quantile, **meta.get("hgb_params", {}))
        obj.model = model
        obj.metadata = meta.get("training", {})
        return obj


class LastValueForecaster:
    """Predicts that the next peak equals the latest estimate."""

    name = "last_value"

    def predict_mib(self, history, allocated):
        h = _as_history(history)
        alloc = _as_allocated(allocated, h.shape[1])
        return np.clip(h[-1], 0.0, alloc)


class RollingMaxForecaster:
    """Predicts the maximum of the last `window` estimates. The fallback when no model is installed."""

    name = "rolling_max"

    def __init__(self, window=12):
        if window < 1:
            raise ValueError("window must be >= 1")
        self.window = int(window)

    def predict_mib(self, history, allocated):
        h = _as_history(history)
        alloc = _as_allocated(allocated, h.shape[1])
        return np.clip(h[-self.window :].max(axis=0), 0.0, alloc)


class EwmaForecaster:
    """Exponentially weighted mean plus k_sigma exponentially weighted standard deviations."""

    name = "ewma"

    def __init__(self, alpha=0.3, k_sigma=2.0):
        if not 0.0 < alpha <= 1.0:
            raise ValueError("alpha must be in (0, 1]")
        self.alpha = float(alpha)
        self.k_sigma = float(k_sigma)

    def predict_mib(self, history, allocated):
        h = _as_history(history)
        alloc = _as_allocated(allocated, h.shape[1])
        mean = h[0].copy()
        var = np.zeros_like(mean)
        a = self.alpha
        for row in h[1:]:
            delta = row - mean
            mean += a * delta
            var = (1.0 - a) * (var + a * delta * delta)
        return np.clip(mean + self.k_sigma * np.sqrt(var), 0.0, alloc)


BASELINE_FORECASTERS = {
    "last_value": LastValueForecaster,
    "rolling_max": RollingMaxForecaster,
    "ewma": EwmaForecaster,
}


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


def _atomic_write(path, write):
    """Call write(tmp_path) on a temporary file next to `path`, then rename it over `path`."""
    path = Path(path)
    # A plain open (not mkstemp) so the file gets the usual umask permissions, not 0600:
    # the web process that loads the model may run as a different user than the trainer.
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        write(tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _json_default(value):
    if isinstance(value, (np.floating, np.integer)):
        return value.item()
    if isinstance(value, np.ndarray):
        return value.tolist()
    raise TypeError(f"Not JSON serialisable: {type(value).__name__}")


def _baseline_predictions(forecaster, noisy, alloc, ticks):
    """Normalised predictions (len(ticks), n) of a history-based forecaster at each tick."""
    safe_alloc = np.maximum(alloc, 1.0)
    out = np.empty((len(ticks), noisy.shape[1]))
    for i, t in enumerate(ticks):
        lo = max(0, t - HISTORY_TICKS + 1)
        out[i] = forecaster.predict_mib(noisy[lo : t + 1], alloc) / safe_alloc
    return out


def calibrated_bound_stats(point, target, alpha, horizon=HORIZON, gamma=None, window=240):
    """
    Replay adaptive conformal calibration over normalised predictions.

    point, target: (T, n) normalised point forecasts and realised next-horizon
    peaks. The bound issued at tick t is scored once tick t + horizon is
    observed, exactly as in the controller. Returns the miss rate and the mean
    calibrated bound (fraction of allocation): the memory a forecaster needs to
    hold the risk budget. Lower mean bound at the same miss rate is better.
    gamma None means alpha / 4, the controller's default.
    """
    from .conformal import AdaptiveConformal

    gamma = alpha / 4.0 if gamma is None else gamma
    T, n = point.shape
    conf = AdaptiveConformal(n, alpha=alpha, gamma=gamma, window=window, adaptive=True)
    uppers = np.empty((T, n))
    misses = 0
    checks = 0
    for t in range(T):
        if t >= horizon:
            s = t - horizon
            missed = conf.update(point[s], uppers[s], np.minimum(target[s], 1.0))
            misses += int(missed.sum())
            checks += n
        upper, _ = conf.bound(point[t])
        uppers[t] = np.minimum(upper, 1.0)
    scored = slice(0, max(T - horizon, 0))
    return {
        "miss_rate": misses / checks if checks else float("nan"),
        "mean_bound": float(uppers[scored].mean()) if T > horizon else float("nan"),
    }


def _fleet_demand(scenario, n_vms, ticks, fleet_seed):
    """Specs, true demand, and allocations for one simulated fleet (scenario effects included)."""
    import inspect

    from .workloads import demand_matrix, make_fleet

    specs = make_fleet(scenario, n_vms, fleet_seed)
    # demand_matrix takes `scenario` for scenario-level effects such as regime shifts.
    extra = {"scenario": scenario} if "scenario" in inspect.signature(demand_matrix).parameters else {}
    demand = demand_matrix(specs, ticks, fleet_seed, **extra)
    alloc = np.array([s.allocated_mib for s in specs], dtype=np.float64)
    return specs, demand, alloc


def _forecaster_metrics(pred, target, quantile, risk_alpha):
    return {
        "pinball": pinball_loss(target, pred, quantile),
        "coverage": coverage(target, pred),
        "mean_prediction": float(np.mean(pred)),
        "calibrated_at_risk": calibrated_bound_stats(pred, target, risk_alpha),
    }


def train_default_forecaster(
    seed=0,
    n_vms_per_scenario=40,
    ticks=1440,
    scenarios=None,
    quantile=0.90,
    n_train_seeds=2,
    n_test_seeds=1,
    stride=2,
    wss_noise=0.02,
    risk_alpha=0.02,
    hgb_params=None,
):
    """
    Train the default QuantileForecaster on simulated fleets.

    Training fleets use seeds seed*1000 + 0..n_train_seeds-1; held-out fleets use
    seeds seed*1000 + 500 + 0..n_test_seeds-1, so no VM or demand trace is shared.
    Returns (forecaster, metrics). Metrics hold, on held-out data, the pinball
    loss and raw coverage of the model and of each baseline forecaster, and the
    mean bound each needs after adaptive conformal calibration at `risk_alpha`.
    """
    from .catalog import SCENARIOS

    # Held-out seeds start at seed*1000 + 500, so more than 500 training fleets would overlap them.
    if not 1 <= int(n_train_seeds) <= 500 or int(n_test_seeds) < 1:
        raise ValueError("need 1..500 training fleets and at least 1 held-out fleet")
    if int(ticks) <= 2 * HORIZON or int(n_vms_per_scenario) < 1:
        raise ValueError(f"ticks must exceed {2 * HORIZON} and n_vms_per_scenario must be >= 1")
    started = time.perf_counter()
    scenarios = list(scenarios) if scenarios is not None else list(SCENARIOS)
    if not scenarios:
        raise ValueError("scenarios must not be empty")
    train_seeds = [seed * 1000 + i for i in range(n_train_seeds)]
    test_seeds = [seed * 1000 + 500 + i for i in range(n_test_seeds)]

    xs, ys = [], []
    for si, scenario in enumerate(scenarios):
        for fs in train_seeds:
            _, demand, alloc = _fleet_demand(scenario, n_vms_per_scenario, ticks, fs)
            rng = np.random.default_rng([seed, si, fs, 1])
            X, y = make_training_set(demand, alloc, stride=stride, wss_noise=wss_noise, rng=rng)
            xs.append(X)
            ys.append(y)
    X_train = np.concatenate(xs)
    y_train = np.concatenate(ys)
    data_seconds = time.perf_counter() - started

    fit_started = time.perf_counter()
    forecaster = QuantileForecaster(quantile=quantile, **(hgb_params or {}))
    forecaster.fit(X_train, y_train)
    fit_seconds = time.perf_counter() - fit_started

    # Held-out evaluation, tick by tick so the conformal replay sees real sequences.
    eval_started = time.perf_counter()
    names = ["model", *BASELINE_FORECASTERS]
    pooled = {name: [] for name in names}
    pooled_target = []
    per_scenario = {}
    for si, scenario in enumerate(scenarios):
        scen_preds = {name: [] for name in names}
        scen_target = []
        for fs in test_seeds:
            _, demand, alloc = _fleet_demand(scenario, n_vms_per_scenario, ticks, fs)
            safe_alloc = np.maximum(alloc, 1.0)
            rng = np.random.default_rng([seed, si, fs, 2])
            noisy = observe_demand(demand, wss_noise, rng)
            eval_ticks = np.arange(0, ticks - HORIZON)
            windows = _sliding_windows(noisy)[eval_ticks] / safe_alloc[None, :, None]
            feats = _window_features(windows, _log_alloc(alloc)[None, :])
            m, n = feats.shape[:2]
            model_pred = forecaster.predict_normalized(feats.reshape(-1, len(FEATURE_NAMES)))
            scen_preds["model"].append(np.clip(model_pred.reshape(m, n), 0.0, 1.0))
            for name, cls in BASELINE_FORECASTERS.items():
                scen_preds[name].append(_baseline_predictions(cls(), noisy, alloc, eval_ticks))
            scen_target.append(_future_max(demand, HORIZON)[eval_ticks] / safe_alloc[None, :])
        target = np.concatenate(scen_target, axis=1)
        per_scenario[scenario] = {}
        for name in names:
            pred = np.concatenate(scen_preds[name], axis=1)
            per_scenario[scenario][name] = _forecaster_metrics(pred, target, quantile, risk_alpha)
            pooled[name].append(pred)
        pooled_target.append(target)

    target_all = np.concatenate(pooled_target, axis=1)
    held_out = {
        name: _forecaster_metrics(np.concatenate(pooled[name], axis=1), target_all, quantile, risk_alpha)
        for name in names
    }
    eval_seconds = time.perf_counter() - eval_started

    import sklearn

    metrics = {
        "quantile": quantile,
        "horizon": HORIZON,
        "risk_alpha": risk_alpha,
        "scenarios": scenarios,
        "n_vms_per_scenario": n_vms_per_scenario,
        "ticks": ticks,
        "train_seeds": train_seeds,
        "test_seeds": test_seeds,
        "train_rows": int(X_train.shape[0]),
        "test_rows": int(target_all.size),
        "feature_names": list(FEATURE_NAMES),
        "sklearn_version": sklearn.__version__,
        "data_seconds": round(data_seconds, 3),
        "fit_seconds": round(fit_seconds, 3),
        "eval_seconds": round(eval_seconds, 3),
        "held_out": held_out,
        "per_scenario": per_scenario,
    }
    forecaster.metadata = {
        k: metrics[k]
        for k in (
            "quantile",
            "horizon",
            "scenarios",
            "n_vms_per_scenario",
            "ticks",
            "train_seeds",
            "test_seeds",
            "train_rows",
            "fit_seconds",
        )
    }
    forecaster.metadata["held_out"] = {
        name: {"pinball": v["pinball"], "coverage": v["coverage"]} for name, v in held_out.items()
    }
    forecaster.metadata["seed"] = seed
    if not math.isfinite(held_out["model"]["pinball"]):
        warnings.warn("Held-out pinball loss is not finite", RuntimeWarning, stacklevel=2)
    return forecaster, metrics
