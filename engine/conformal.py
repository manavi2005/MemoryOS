"""Per-VM conformal calibration of forecast upper bounds.

A point forecast says nothing about how often demand will exceed it. This module
learns that from the forecaster's own recent errors. For every VM it keeps a
sliding window of residual scores

    s = (realised - point) / scale

where `scale` is the VM's allocation in MiB when used by the controller (so
scores are fractions of allocation and can be pooled across VM sizes). The
bound is the point forecast plus the finite-sample conformal quantile of those
scores.

With `adaptive=True` the per-VM miss level alpha_t is adjusted online with
adaptive conformal inference (Gibbs and Candes, 2021):

    alpha_t <- alpha_t + gamma * (alpha - err_t)

so a VM that keeps missing gets wider bounds and a VM that never misses gets
tighter ones. Over a long run the miss rate tracks `alpha` even when the
workload drifts. With `adaptive=False` alpha_t stays at alpha, which is plain
split conformal over a sliding window.

Pure numpy. No Django imports.
"""

from __future__ import annotations

import numpy as np

# Bound used when no residual scores exist at all yet, as a fraction of scale.
COLD_START_FRACTION = 0.15


class AdaptiveConformal:
    """
    Sliding-window conformal bounds for n series, with optional adaptive miss levels.

    n: number of VMs. alpha: target miss rate (the risk budget).
    gamma: ACI step size. window: residual scores kept per VM.
    min_scores: below this many own scores a VM borrows the pooled scores of all VMs.
    alpha_bounds: clip range for alpha_t.
    margin: added (in score units) to the largest score when the conformal level
        exceeds 1, that is when the window is too short for the requested risk.
    """

    def __init__(
        self,
        n,
        alpha,
        gamma=0.01,
        window=240,
        adaptive=True,
        min_scores=30,
        alpha_bounds=(0.001, 0.5),
        margin=0.02,
    ):
        if n < 0:
            raise ValueError("n must be >= 0")
        if not 0.0 < alpha < 1.0:
            raise ValueError("alpha must be in (0, 1)")
        if window < 1:
            raise ValueError("window must be >= 1")
        if not 0.0 <= gamma < float("inf"):
            raise ValueError("gamma must be finite and >= 0")
        lo, hi = alpha_bounds
        if not 0.0 < lo <= hi < 1.0:
            raise ValueError("alpha_bounds must satisfy 0 < low <= high < 1")
        self.n = int(n)
        self.alpha = float(alpha)
        self.gamma = float(gamma)
        self.window = int(window)
        self.adaptive = bool(adaptive)
        self.min_scores = int(min_scores)
        self.alpha_bounds = (float(lo), float(hi))
        self.margin = float(margin)

        self.alpha_t = np.full(self.n, self._clip_alpha(self.alpha))
        self._buf = np.full((self.n, self.window), np.nan)  # ring buffer of scores
        self._pos = np.zeros(self.n, dtype=np.int64)  # next write slot per VM
        self._count = np.zeros(self.n, dtype=np.int64)  # valid scores per VM
        self._scale = np.ones(self.n)
        self.misses = np.zeros(self.n, dtype=np.int64)
        self.checks = np.zeros(self.n, dtype=np.int64)

    # -- helpers -----------------------------------------------------------

    def _clip_alpha(self, a):
        return np.clip(a, self.alpha_bounds[0], self.alpha_bounds[1])

    def _resolve_scale(self, scale):
        if scale is None:
            return self._scale
        s = np.broadcast_to(np.asarray(scale, dtype=np.float64), (self.n,)).copy()
        s[~np.isfinite(s) | (s <= 0)] = 1.0
        self._scale = s
        return s

    @staticmethod
    def _order_index(m, alpha_t):
        """1-based order statistic k = ceil((m + 1)(1 - alpha_t)) of the conformal quantile."""
        # The small epsilon stops float error such as 237.0000001 from rounding up a whole rank.
        return np.ceil((m + 1) * (1.0 - alpha_t) - 1e-9).astype(np.int64)

    def _quantiles_from_sorted(self, sorted_scores, m, alpha_t):
        """
        Conformal quantile per row.

        sorted_scores: (r, w) ascending with NaN padding at the end; m: (r,) valid
        counts (>= 1); alpha_t: (r,). Returns (r,) quantiles in score units.
        """
        k = self._order_index(m, alpha_t)
        over = k > m
        idx = np.clip(k - 1, 0, sorted_scores.shape[1] - 1)
        q = np.take_along_axis(sorted_scores, idx[:, None], axis=1)[:, 0]
        if over.any():
            row_max = sorted_scores[np.arange(len(m)), m - 1]
            q = np.where(over, row_max + self.margin, q)
        return q

    def score_counts(self):
        """(n,) number of residual scores currently held per VM."""
        return self._count.copy()

    def quantiles(self, alpha_t=None):
        """(n,) conformal quantile of each VM's scores at its current alpha_t, in score units."""
        alpha_t = self.alpha_t if alpha_t is None else np.asarray(alpha_t, dtype=np.float64)
        q = np.full(self.n, COLD_START_FRACTION)
        if self.n == 0:
            return q
        own = self._count >= max(self.min_scores, 1)
        if own.any():
            sorted_own = np.sort(self._buf[own], axis=1)
            q[own] = self._quantiles_from_sorted(sorted_own, self._count[own], alpha_t[own])
        borrow = ~own
        if borrow.any():
            pooled = self._buf[np.isfinite(self._buf)]
            if pooled.size:
                pooled = np.sort(pooled)
                m = np.full(int(borrow.sum()), pooled.size)
                rows = np.broadcast_to(pooled, (len(m), pooled.size))
                q_pool = self._quantiles_from_sorted(rows, m, alpha_t[borrow])
                if pooled.size < self.min_scores:
                    # Too little evidence anywhere yet: never go below the cold-start bound.
                    q_pool = np.maximum(q_pool, COLD_START_FRACTION)
                q[borrow] = q_pool
        return q

    # -- public API ----------------------------------------------------------

    def bound(self, point, scale=None):
        """
        Calibrated upper bound for each VM.

        point: (n,) point forecasts. scale: (n,) unit of the scores, normally the
        VM allocation in MiB; None reuses the last scale given (initially 1).
        Returns (upper, alpha_t), both (n,). upper = point + q_hat * scale.
        """
        point = np.asarray(point, dtype=np.float64).reshape(self.n)
        scale = self._resolve_scale(scale)
        return point + self.quantiles() * scale, self.alpha_t.copy()

    def update(self, point_at_issue, upper_at_issue, realized, scale=None, mask=None):
        """
        Record the outcome of bounds issued earlier.

        Entries where any input is not finite, or where `mask` is False, are
        skipped. Returns an (n,) bool array: True where realised > upper.
        """
        point = np.asarray(point_at_issue, dtype=np.float64).reshape(self.n)
        upper = np.asarray(upper_at_issue, dtype=np.float64).reshape(self.n)
        real = np.asarray(realized, dtype=np.float64).reshape(self.n)
        scale = self._resolve_scale(scale)
        valid = np.isfinite(point) & np.isfinite(upper) & np.isfinite(real)
        if mask is not None:
            valid &= np.asarray(mask, dtype=bool).reshape(self.n)
        missed = np.zeros(self.n, dtype=bool)
        if not valid.any():
            return missed
        missed[valid] = real[valid] > upper[valid]

        idx = np.flatnonzero(valid)
        self._buf[idx, self._pos[idx]] = (real[idx] - point[idx]) / scale[idx]
        self._pos[idx] = (self._pos[idx] + 1) % self.window
        self._count[idx] = np.minimum(self._count[idx] + 1, self.window)

        self.checks[idx] += 1
        self.misses[idx] += missed[idx]
        if self.adaptive:
            err = missed[idx].astype(np.float64)
            self.alpha_t[idx] = self._clip_alpha(self.alpha_t[idx] + self.gamma * (self.alpha - err))
        return missed

    def miss_rate(self):
        """Overall fraction of checked bounds that were exceeded, or NaN before any check."""
        checks = int(self.checks.sum())
        return int(self.misses.sum()) / checks if checks else float("nan")

    def _ordered_scores(self, i):
        """Scores of VM i, oldest first."""
        c, p = int(self._count[i]), int(self._pos[i])
        if c < self.window:
            return self._buf[i, :c]
        return np.concatenate([self._buf[i, p:], self._buf[i, :p]])

    def get_state(self):
        """JSON-serialisable state (plain lists and numbers, no NaN)."""
        return {
            "n": self.n,
            "alpha": self.alpha,
            "alpha_t": self.alpha_t.tolist(),
            "scores": [self._ordered_scores(i).tolist() for i in range(self.n)],
            "scale": self._scale.tolist(),
            "misses": self.misses.tolist(),
            "checks": self.checks.tolist(),
        }

    def set_state(self, state):
        """
        Restore state from get_state().

        Constructor settings (alpha, gamma, window, adaptive) are kept. If the
        saved target alpha differs, alpha_t is rescaled by the ratio so a changed
        risk budget takes effect at once. Raises ValueError if n differs or any
        per-VM list has the wrong length; in that case this object is unchanged.
        Scores that are not finite numbers are dropped.
        """
        if int(state.get("n", -1)) != self.n:
            raise ValueError(f"State is for {state.get('n')} VMs, this calibrator has {self.n}")
        n = self.n

        def per_vm(key, default, dtype):
            values = np.asarray(state.get(key, default), dtype=dtype)
            if values.shape != (n,):
                raise ValueError(f"State field {key!r} must have {n} entries, got shape {values.shape}")
            return values

        # Validate everything before touching this object.
        saved_alpha = float(state.get("alpha", self.alpha))
        alpha_t = per_vm("alpha_t", [self.alpha] * n, np.float64)
        alpha_t = np.where(np.isfinite(alpha_t), alpha_t, self.alpha)
        scale = per_vm("scale", [1.0] * n, np.float64)
        scale = np.where(np.isfinite(scale) & (scale > 0), scale, 1.0)
        misses = per_vm("misses", [0] * n, np.int64)
        checks = per_vm("checks", [0] * n, np.int64)
        raw_scores = state.get("scores", [[] for _ in range(n)])
        if len(raw_scores) != n:
            raise ValueError(f"State field 'scores' must have {n} entries, got {len(raw_scores)}")
        scores = []
        for row in raw_scores:
            s = np.asarray(row, dtype=np.float64).reshape(-1)
            scores.append(s[np.isfinite(s)][-self.window :])

        if not self.adaptive:
            alpha_t = np.full(n, self.alpha)
        elif saved_alpha > 0 and abs(saved_alpha - self.alpha) > 1e-12:
            alpha_t = alpha_t * (self.alpha / saved_alpha)
        self.alpha_t = self._clip_alpha(alpha_t)

        self._buf.fill(np.nan)
        self._pos.fill(0)
        self._count.fill(0)
        for i, s in enumerate(scores):
            self._buf[i, : len(s)] = s
            self._count[i] = len(s)
            self._pos[i] = len(s) % self.window
        self._scale = scale
        self.misses = misses
        self.checks = checks
