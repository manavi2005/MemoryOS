"""The MemoryOS controller: forecast, calibrate to a risk budget, reclaim.

Each tick, for every VM:

1. Score the bound issued HORIZON ticks ago against the peak demand estimate
   seen since then, and feed the outcome to the conformal calibrator.
2. Forecast the peak working set over the next HORIZON ticks (a trained
   QuantileForecaster, or a rolling-max fallback when none is installed).
3. Turn that point forecast into an upper bound whose long-run miss rate
   tracks the operator's risk budget (adaptive conformal calibration).
4. Set the limit to the bound plus headroom, with guard rails: a per-VM floor,
   latency-critical protection, a back-off after a squeeze, and a cap on how
   much memory one tick may take from a VM.

The controller only sees Observations (noisy estimates), never true demand, so
misses are counted against the observed peak, capped at the allocation (a guest
cannot use more than it was given). Against true demand the miss rate is lower,
because the maximum of noisy estimates overstates the true peak.

Observations from a live host can be incomplete. A missing (NaN or infinite)
estimate is never scored, and for forecasting it is replaced by the VM's last
good value, or by its allocation when there is none, so an unknown VM is not
reclaimed. An empty history is treated as one tick holding the current
estimate. Decisions and saved state never contain NaN.

Pure Python and numpy. No Django imports.
"""

from __future__ import annotations

import math

import numpy as np

from .conformal import AdaptiveConformal
from .forecasting import HORIZON, RollingMaxForecaster
from .types import Decision, Strategy

STATE_VERSION = 1

# Default ACI step size as a multiple of the risk budget (see the class docstring).
ACI_GAMMA_PER_RISK = 0.25

REASON_LATENCY_CRITICAL = "latency-critical: not reclaimed"
REASON_BACKOFF = "squeezed: backing off"

# Back-off end tick meaning "no back-off" (any real tick is larger).
_NO_BACKOFF = -(2**62)

# Used for any VM whose configured forecaster returns a value that is not a finite number.
_FALLBACK_FORECASTER = RollingMaxForecaster(window=12)


def format_mib(mib):
    """Human-readable memory size: '512 MiB' or '1.4 GiB'."""
    mib = float(mib)
    if abs(mib) >= 1024:
        return f"{mib / 1024:.1f} GiB"
    return f"{mib:.0f} MiB"


def _vector(values, n, field, dtype=np.float64):
    """An Observation field as a flat (n,) array; ValueError if its length is wrong."""
    array = np.asarray(values, dtype=dtype).reshape(-1)
    if array.shape[0] != n:
        raise ValueError(f"Observation.{field} has {array.shape[0]} entries, expected {n}")
    return array


def _finite_or(values, fallback):
    """values with every entry that is not a finite number replaced by fallback."""
    return np.where(np.isfinite(values), values, fallback)


def _fill_missing(history, fallback):
    """
    Replace history entries that are not finite numbers.

    Each gap takes the VM's latest good value before it; a gap at the start
    takes the VM's first good value; a VM with no good value at all takes
    `fallback` (n,) in every row.
    """
    good = np.isfinite(history)
    if good.all():
        return history
    k, n = history.shape
    good_rows = np.where(good, np.arange(k)[:, None], -1)
    latest_good = np.maximum.accumulate(good_rows, axis=0)  # -1 until the first good value
    first_good = np.where(good.any(axis=0), good.argmax(axis=0), -1)
    source = np.where(latest_good >= 0, latest_good, first_good[None, :])
    filled = history[np.maximum(source, 0), np.arange(n)[None, :]]
    return np.where(source >= 0, filled, fallback[None, :])


def _json_floats(values):
    """A float array as a JSON-safe list: entries that are not finite become None."""
    array = np.asarray(values, dtype=np.float64)
    if np.isfinite(array).all():
        return array.tolist()
    return [x if math.isfinite(x) else None for x in array.tolist()]


def _state_vector(values, n):
    """A saved per-VM list as an (n,) float array (None becomes NaN); ValueError if its length is wrong."""
    array = np.asarray(values, dtype=np.float64).reshape(-1)
    if array.shape[0] != n:
        raise ValueError(f"saved vector has {array.shape[0]} entries, expected {n}")
    return array


class MemoryOSStrategy(Strategy):
    """
    Forecast-driven memory reclaim under a risk budget.

    forecaster: anything with predict_mib(history, allocated); None means a
        RollingMaxForecaster(12) fallback, still conformally calibrated.
    risk_budget: target fraction of intervals in which a VM's demand may exceed
        its forecast bound.
    headroom_pct: extra room above the bound, in percent of the bound.
    min_vm_mib: never set a limit below this (or below the VM's own minimum).
    max_step_mib: most memory reclaimed from one VM in one decision. Returning
        memory is not limited here.
    protect_latency_critical: keep latency-critical VMs at their allocation.
    adaptive: True for adaptive conformal inference; False for plain
        sliding-window split conformal (the "before" in an improvement study).
    aci_gamma: ACI step size. None (the default) means risk_budget / 4, which
        held the miss rate within a few percent of the budget at budgets from
        1% to 5% in the twin; a fixed 0.01 overshoots small budgets.
    residual_window: residual scores kept per VM.
    backoff_ticks: after a squeeze, ticks during which the VM's limit may not fall.
        The back-off is counted in ticks of time, so a VM squeezed at tick t is
        held at ticks t .. t + backoff_ticks - 1 even if some ticks are skipped.

    decide() calls must have increasing ticks. A call for the same tick as the
    previous one is treated as a retry of that decision: nothing is scored
    twice and the back-off is unchanged. A call for an earlier tick means a new
    run on this object without reset(), so the controller starts fresh.
    """

    name = "memoryos"

    def __init__(
        self,
        forecaster=None,
        risk_budget=0.02,
        headroom_pct=10.0,
        min_vm_mib=256,
        max_step_mib=512,
        protect_latency_critical=True,
        adaptive=True,
        aci_gamma=None,
        residual_window=240,
        backoff_ticks=6,
    ):
        # Written as "not (valid)" so NaN is rejected too.
        if not 0.0 < risk_budget < 1.0:
            raise ValueError("risk_budget must be in (0, 1)")
        if not 0.0 <= headroom_pct < math.inf:
            raise ValueError("headroom_pct must be finite and >= 0")
        if not 0.0 <= min_vm_mib < math.inf:
            raise ValueError("min_vm_mib must be finite and >= 0")
        if not max_step_mib > 0:
            raise ValueError("max_step_mib must be > 0")
        if not backoff_ticks >= 0:
            raise ValueError("backoff_ticks must be >= 0")
        if not residual_window >= 1:
            raise ValueError("residual_window must be >= 1")
        self.uses_fallback_forecaster = forecaster is None
        self.forecaster = forecaster if forecaster is not None else RollingMaxForecaster(window=12)
        self.risk_budget = float(risk_budget)
        self.headroom_pct = float(headroom_pct)
        self.min_vm_mib = float(min_vm_mib)
        self.max_step_mib = float(max_step_mib)
        self.protect_latency_critical = bool(protect_latency_critical)
        self.adaptive = bool(adaptive)
        if aci_gamma is None:
            aci_gamma = ACI_GAMMA_PER_RISK * self.risk_budget
        if not 0.0 < aci_gamma < math.inf:
            raise ValueError("aci_gamma must be finite and > 0")
        self.aci_gamma = float(aci_gamma)
        self.residual_window = int(residual_window)
        self.backoff_ticks = int(backoff_ticks)
        self.n = None
        self._conformal = None
        self._pending = {}  # issue tick -> (point (n,), upper (n,)) in MiB
        self._recent = {}  # tick -> demand estimate (n,) in MiB, NaN where unknown
        self._backoff_until = np.zeros(0, dtype=np.int64)  # back-off holds while tick < this
        self._last_tick = None

    # -- lifecycle -----------------------------------------------------------

    @property
    def forecaster_name(self):
        """Short name of the point forecaster in use."""
        return getattr(self.forecaster, "name", type(self.forecaster).__name__)

    @property
    def conformal(self):
        """The AdaptiveConformal calibrator, or None before the first reset or decision."""
        return self._conformal

    def params(self):
        """The constructor parameters, JSON-friendly (the forecaster is named, not embedded)."""
        return {
            "forecaster": self.forecaster_name,
            "risk_budget": self.risk_budget,
            "headroom_pct": self.headroom_pct,
            "min_vm_mib": self.min_vm_mib,
            "max_step_mib": self.max_step_mib,
            "protect_latency_critical": self.protect_latency_critical,
            "adaptive": self.adaptive,
            "aci_gamma": self.aci_gamma,
            "residual_window": self.residual_window,
            "backoff_ticks": self.backoff_ticks,
        }

    def _new_conformal(self, n):
        return AdaptiveConformal(
            n,
            alpha=self.risk_budget,
            gamma=self.aci_gamma,
            window=self.residual_window,
            adaptive=self.adaptive,
        )

    def _init_runtime(self, n):
        self.n = int(n)
        self._conformal = self._new_conformal(self.n)
        self._pending = {}
        self._recent = {}
        self._backoff_until = np.full(self.n, _NO_BACKOFF, dtype=np.int64)
        self._last_tick = None

    def reset(self, specs, host):
        """Start fresh for a fleet: no residual history, no pending bounds, no back-offs."""
        super().reset(specs, host)
        self._init_runtime(len(self.specs))

    # -- the control loop ----------------------------------------------------

    def _score_due(self, tick, allocated):
        """
        Score every pending bound whose HORIZON window has closed.

        Only ticks the controller actually saw count (after a gap, fewer than
        HORIZON). A VM with an unknown estimate in the window is not scored.
        """
        for issued in sorted(s for s in self._pending if s + HORIZON <= tick):
            point, upper = self._pending.pop(issued)
            seen = [self._recent[u] for u in range(issued + 1, issued + HORIZON + 1) if u in self._recent]
            if not seen:
                continue  # the controller missed every tick of this window; nothing to learn
            # A guest cannot use more than its allocation; an estimate above it is
            # measurement noise, and a bound at the allocation cannot be beaten.
            realized = np.minimum(np.max(np.stack(seen), axis=0), allocated)
            self._conformal.update(point, upper, realized, scale=allocated)

    @staticmethod
    def _clean_history(history, estimate, allocated):
        """(k, n) history with k >= 1 and only finite, non-negative values (see the module docstring)."""
        n = allocated.shape[0]
        h = np.asarray(history, dtype=np.float64)
        if h.ndim == 1 and h.shape[0] == n:
            h = h[None, :]  # a single tick given as a flat array
        if h.ndim != 2 or h.shape[0] == 0:
            h = estimate[None, :]
        elif h.shape[1] != n:
            raise ValueError(f"Observation.history has {h.shape[1]} VMs, expected {n}")
        return np.maximum(_fill_missing(h, allocated), 0.0)

    def _forecast(self, history, allocated):
        """(n,) point forecast in MiB, finite and within [0, allocated]."""
        n = allocated.shape[0]
        point = np.asarray(self.forecaster.predict_mib(history, allocated), dtype=np.float64).reshape(-1)
        if point.shape[0] != n:
            raise ValueError(f"{self.forecaster_name} returned {point.shape[0]} forecasts for {n} VMs")
        bad = ~np.isfinite(point)
        if bad.any():
            point = np.where(bad, _FALLBACK_FORECASTER.predict_mib(history, allocated), point)
        return np.clip(point, 0.0, allocated)

    def decide(self, obs):
        """Return a Decision for the next tick (see the module docstring for the steps)."""
        allocated = np.asarray(obs.allocated, dtype=np.float64).reshape(-1)
        n = allocated.shape[0]
        tick = int(obs.tick)
        if self._conformal is None or self._conformal.n != n:
            self._init_runtime(n)
        elif self._last_tick is not None and tick < self._last_tick:
            # Time went backwards: a new run on this object without reset(). Start clean.
            self._init_runtime(n)
        # tick == self._last_tick is a retry of the last decision: the bounds due at this
        # tick were already scored, so nothing is scored twice.

        raw_estimate = _vector(obs.demand_estimate, n, "demand_estimate")
        known = np.isfinite(raw_estimate)
        history = self._clean_history(obs.history, raw_estimate, allocated)
        estimate = np.where(known, np.maximum(raw_estimate, 0.0), history[-1])
        limit = _finite_or(_vector(obs.limit, n, "limit"), allocated)
        squeezed = _vector(obs.squeezed, n, "squeezed", dtype=bool)
        min_mib = _finite_or(_vector(obs.min_mib, n, "min_mib"), 0.0)

        # 1. Learn from bounds whose window just closed. Unknown estimates stay NaN and are not scored.
        self._recent[tick] = np.where(known, estimate, np.nan)
        self._score_due(tick, allocated)

        # 2-3. Forecast and calibrate.
        point = self._forecast(history, allocated)
        upper, alpha_t = self._conformal.bound(point, allocated)
        upper = np.clip(upper, 0.0, allocated)
        self._pending[tick] = (point.copy(), upper.copy())
        for old in [u for u in self._recent if u <= tick - HORIZON]:
            del self._recent[old]
        self._last_tick = tick

        # 4. Limits with guard rails.
        headroom = 1.0 + self.headroom_pct / 100.0
        floor = np.minimum(np.maximum(self.min_vm_mib, min_mib), allocated)
        target = np.minimum(np.maximum(upper * headroom, floor), allocated)

        critical = np.zeros(n, dtype=bool)
        if self.protect_latency_critical:
            critical = _vector(obs.latency_critical, n, "latency_critical", dtype=bool)

        if self.backoff_ticks > 0:
            self._backoff_until = np.where(
                squeezed, np.maximum(self._backoff_until, tick + self.backoff_ticks), self._backoff_until
            )
        backing_off = (tick < self._backoff_until) & ~critical
        if backing_off.any():
            shortfall = np.maximum(_finite_or(_vector(obs.shortfall_mib, n, "shortfall_mib"), 0.0), 0.0)
            need = np.where(squeezed, np.maximum(estimate, limit + shortfall) * headroom, 0.0)
            target = np.where(backing_off, np.maximum(target, np.maximum(limit, need)), target)

        step_floor = limit - self.max_step_mib
        step_limited = target < step_floor
        target = np.maximum(target, step_floor)
        target = np.where(critical, allocated, target)
        target = np.minimum(target, allocated)

        reasons = self._reasons(target, limit, upper, alpha_t, critical, backing_off, step_limited)
        return Decision(target_limit=target, forecast_upper=upper, risk_level=alpha_t, reasons=reasons)

    @staticmethod
    def _reasons(target, limit, upper, alpha_t, critical, backing_off, step_limited):
        reasons = []
        for i in range(target.shape[0]):
            if critical[i]:
                reasons.append(REASON_LATENCY_CRITICAL)
                continue
            if backing_off[i]:
                reasons.append(REASON_BACKOFF)
                continue
            basis = f"bound {format_mib(upper[i])} at {alpha_t[i] * 100:.1f}% risk"
            delta = target[i] - limit[i]
            if delta <= -1.0:
                step = " (step limit)" if step_limited[i] else ""
                reasons.append(f"reclaim {format_mib(-delta)}{step}: {basis}")
            elif delta >= 1.0:
                reasons.append(f"return {format_mib(delta)}: {basis}")
            else:
                reasons.append(f"hold: {basis}")
        return reasons

    # -- persistence -----------------------------------------------------------

    def miss_stats(self):
        """(misses, checks): bounds exceeded by the observed peak, and bounds scored."""
        if self._conformal is None:
            return (0, 0)
        return (int(self._conformal.misses.sum()), int(self._conformal.checks.sum()))

    def get_state(self):
        """
        Everything needed to continue on the next tick, as JSON-friendly lists and numbers.

        Never contains NaN (an unknown estimate is saved as None), so it can go
        into a JSONField or Postgres jsonb as is.
        """
        if self._conformal is None:
            return {}
        return {
            "version": STATE_VERSION,
            "strategy": self.name,
            "n": self.n,
            "risk_budget": self.risk_budget,
            "adaptive": self.adaptive,
            "last_tick": self._last_tick,
            "conformal": self._conformal.get_state(),
            "pending": [
                {"tick": int(s), "point": _json_floats(p), "upper": _json_floats(u)}
                for s, (p, u) in sorted(self._pending.items())
            ],
            "recent": [{"tick": int(s), "estimate": _json_floats(e)} for s, e in sorted(self._recent.items())],
            "backoff_until": self._backoff_until.tolist(),
        }

    def set_state(self, state):
        """
        Restore get_state() output. Returns True when restored, False when ignored.

        State is ignored, and this object left exactly as it was (fresh after
        reset()), when it is empty, from another STATE_VERSION, for a different
        number of VMs than the fleet given to reset() (a VM was added or
        removed), or malformed in any way (missing fields, wrong lengths, values
        that are not numbers). A bad saved state therefore never fails a request;
        the controller just starts learning again.
        """
        if not isinstance(state, dict) or not state or state.get("version") != STATE_VERSION:
            return False
        try:
            n = int(state["n"])
            if n < 0 or (self.n is not None and self.n != n):
                return False
            conformal = self._new_conformal(n)
            conformal.set_state(state["conformal"])
            pending = {
                int(row["tick"]): (_state_vector(row["point"], n), _state_vector(row["upper"], n))
                for row in state.get("pending", [])
            }
            recent = {int(row["tick"]): _state_vector(row["estimate"], n) for row in state.get("recent", [])}
            last = state.get("last_tick")
            last_tick = None if last is None else int(last)
            if "backoff_until" in state:
                backoff_until = np.asarray(state["backoff_until"], dtype=np.int64).reshape(-1)
            else:
                # Older states stored a countdown of decisions left after last_tick.
                remaining = np.asarray(state.get("backoff", [0] * n), dtype=np.int64).reshape(-1)
                start = (last_tick if last_tick is not None else 0) + 1
                backoff_until = np.where(remaining > 0, start + remaining, _NO_BACKOFF)
            if backoff_until.shape != (n,):
                raise ValueError("saved back-off has the wrong length")
        except (KeyError, TypeError, ValueError, IndexError, AttributeError, OverflowError):
            return False

        self.n = n
        self._conformal = conformal
        self._pending = pending
        self._recent = recent
        self._backoff_until = backoff_until
        self._last_tick = last_tick
        return True
