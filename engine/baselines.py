"""Baseline memory strategies that MemoryOS is compared against.

Each one is a simple, honest version of an approach used in practice:

* static: keep every VM at its full allocation (what most hosts do today).
* reactive_balloon: a fixed-headroom balloon controller with hysteresis.
* free_page_reporting: the host only gets back pages the guest has freed;
  nothing is enforced on the guest, so it is never squeezed.
* pressure_feedback: a Senpai-style prober that lowers limits until it sees
  pressure, then backs off.

All strategies keep their per-VM state in numpy arrays and expose it through
get_state/set_state as plain lists so a live controller can resume.
"""

import math

import numpy as np

from .types import Decision, Strategy

BASELINE_DEFAULTS = {
    "static": {},
    "reactive_balloon": {"headroom": 0.25, "deflate_trigger": 0.90},
    "free_page_reporting": {"report_delay_ticks": 6},
    "pressure_feedback": {"step_mib": 128, "backoff_factor": 1.5, "cooldown_ticks": 12},
}

PROTECTED_REASON = "kept at allocation: latency critical"


def _number(value, name):
    """A finite float parameter, or ValueError (NaN would silently turn every target into 'hold')."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number, got {value!r}") from None
    if not math.isfinite(number):
        raise ValueError(f"{name} must be finite, got {value!r}")
    return number


def _arrays(specs):
    allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
    critical = np.array([s.latency_critical for s in specs], dtype=bool)
    return allocated, critical


class StaticAllocation(Strategy):
    """Every VM keeps its full allocation. Never reclaims, never squeezes."""

    name = "static"

    def reset(self, specs, host):
        super().reset(specs, host)
        self.allocated, _ = _arrays(self.specs)
        self._reasons = ["static: full allocation"] * self.n

    def decide(self, obs):
        return Decision(target_limit=self.allocated.copy(), reasons=list(self._reasons))


class ReactiveBalloon(Strategy):
    """Fixed headroom over the current working-set estimate, with hysteresis.

    target = estimate * (1 + headroom). The balloon inflates (limit goes down)
    only when that target is below 95% of the current limit, and deflates
    (limit goes up) as soon as the estimate passes deflate_trigger * limit.
    Latency-critical VMs keep their allocation.
    """

    name = "reactive_balloon"
    _REASONS = (
        "hold: within the hysteresis band",
        "inflate: idle memory above the headroom",
        "deflate: demand near the limit",
        PROTECTED_REASON,
    )

    def __init__(self, headroom=0.25, deflate_trigger=0.90):
        headroom = _number(headroom, "headroom")
        deflate_trigger = _number(deflate_trigger, "deflate_trigger")
        if headroom < 0 or not 0 < deflate_trigger <= 1:
            raise ValueError("headroom must be >= 0 and deflate_trigger in (0, 1]")
        self.headroom = headroom
        self.deflate_trigger = deflate_trigger

    def reset(self, specs, host):
        super().reset(specs, host)
        self.allocated, self.critical = _arrays(self.specs)

    def decide(self, obs):
        estimate = obs.demand_estimate
        limit = obs.limit
        wanted = estimate * (1.0 + self.headroom)
        deflate = estimate > self.deflate_trigger * limit
        inflate = ~deflate & (wanted < 0.95 * limit)
        target = np.where(deflate, np.maximum(wanted, limit), np.where(inflate, wanted, limit))
        target = np.where(self.critical, self.allocated, target)
        code = np.where(self.critical, 3, np.where(deflate, 2, np.where(inflate, 1, 0)))
        return Decision(target_limit=target, reasons=[self._REASONS[c] for c in code])


class FreePageReporting(Strategy):
    """Host-side bookkeeping of pages the guest still holds.

    The guest reports freed pages with a delay, so the host believes each VM
    holds the peak of its last `report_delay_ticks` working-set estimates plus
    5% slack. Nothing is enforced on the guest (it is never squeezed), so when
    many VMs grow at once the host itself can run out of memory.
    """

    name = "free_page_reporting"
    enforces_limits = False

    def __init__(self, report_delay_ticks=6):
        delay = _number(report_delay_ticks, "report_delay_ticks")
        if delay < 1:
            raise ValueError("report_delay_ticks must be at least 1")
        self.report_delay_ticks = int(delay)

    def reset(self, specs, host):
        super().reset(specs, host)
        self._held = []
        self._reasons = [f"reported: peak resident memory of the last {self.report_delay_ticks} ticks plus 5%"] * self.n

    def decide(self, obs):
        # Only pages the guest has freed get reported, so page cache still counts as held.
        if obs.resident_mib is None:
            recent = obs.history[-self.report_delay_ticks :]
            held = recent.max(axis=0) if len(recent) else obs.demand_estimate
        else:
            self._held.append(np.asarray(obs.resident_mib, dtype=np.float64))
            self._held = self._held[-self.report_delay_ticks :]
            held = np.max(np.vstack(self._held), axis=0)
        return Decision(target_limit=held * 1.05, reasons=list(self._reasons))


class PressureFeedback(Strategy):
    """Senpai-like probing driven by squeeze signals.

    While a VM is not squeezed and not cooling down, its limit is lowered by
    step_mib per tick, but never below 1.02 * the working-set estimate. When it
    is squeezed, the limit is raised by backoff_factor * (shortfall + step_mib)
    and probing pauses for cooldown_ticks. Latency-critical VMs keep their allocation.
    """

    name = "pressure_feedback"
    _REASONS = (
        "probe: lowering the limit to find the working set",
        "cooldown: holding after pressure",
        "back off: squeezed, raising the limit",
        PROTECTED_REASON,
    )

    def __init__(self, step_mib=128, backoff_factor=1.5, cooldown_ticks=12):
        step_mib = _number(step_mib, "step_mib")
        backoff_factor = _number(backoff_factor, "backoff_factor")
        cooldown_ticks = _number(cooldown_ticks, "cooldown_ticks")
        if step_mib <= 0 or backoff_factor <= 0 or cooldown_ticks < 0:
            raise ValueError("step_mib and backoff_factor must be positive, cooldown_ticks >= 0")
        self.step_mib = step_mib
        self.backoff_factor = backoff_factor
        self.cooldown_ticks = int(cooldown_ticks)
        self.n = None
        self.cooldown = np.zeros(0, dtype=np.int64)

    def reset(self, specs, host):
        super().reset(specs, host)
        self.allocated, self.critical = _arrays(self.specs)
        self.cooldown = np.zeros(self.n, dtype=np.int64)

    def decide(self, obs):
        limit = obs.limit
        squeezed = obs.squeezed
        cooling = ~squeezed & (self.cooldown > 0)
        probing = ~squeezed & ~cooling
        target = limit.copy()
        target[probing] = np.maximum(limit - self.step_mib, obs.demand_estimate * 1.02)[probing]
        target[squeezed] = (limit + self.backoff_factor * (obs.shortfall_mib + self.step_mib))[squeezed]
        self.cooldown[cooling] -= 1
        self.cooldown[squeezed] = self.cooldown_ticks
        target = np.where(self.critical, self.allocated, target)
        code = np.where(self.critical, 3, np.where(squeezed, 2, np.where(cooling, 1, 0)))
        return Decision(target_limit=target, reasons=[self._REASONS[c] for c in code])

    def get_state(self):
        """Per-VM cooldown ticks left, as a JSON list (empty before reset)."""
        return {"cooldown": [int(c) for c in self.cooldown]}

    def set_state(self, state):
        """Restore get_state() output after reset(). State for a different fleet size is ignored.

        Values are clipped to [0, cooldown_ticks] so a corrupted saved state
        cannot freeze a VM's probing for an arbitrary time.
        """
        cooldown = (state or {}).get("cooldown")
        if cooldown is None or self.n is None or len(cooldown) != self.n:
            return
        values = np.asarray(cooldown, dtype=np.float64)
        values = np.where(np.isfinite(values), values, 0.0)
        self.cooldown = np.clip(values, 0, self.cooldown_ticks).astype(np.int64)


BASELINE_CLASSES = {
    "static": StaticAllocation,
    "reactive_balloon": ReactiveBalloon,
    "free_page_reporting": FreePageReporting,
    "pressure_feedback": PressureFeedback,
}


def make_baseline(name, **params):
    """Build a baseline strategy by its catalog key, with BASELINE_DEFAULTS overridden by params."""
    if name not in BASELINE_CLASSES:
        raise ValueError(f"Unknown baseline {name!r}. Expected one of {sorted(BASELINE_CLASSES)}.")
    unknown = set(params) - set(BASELINE_DEFAULTS[name])
    if unknown:
        raise ValueError(f"Unknown parameters for {name}: {sorted(unknown)}")
    return BASELINE_CLASSES[name](**{**BASELINE_DEFAULTS[name], **params})
