"""Shared data types for the MemoryOS engine (no Django imports anywhere in engine/).

Units: memory in MiB, time in ticks (one tick is catalog.TICK_SECONDS = 10 seconds).
Arrays are numpy float64 unless noted; `n` is the number of VMs on a host.
"""

from dataclasses import dataclass, field

import numpy as np

# How much demand history a strategy sees each tick (36 ticks = 6 minutes).
HISTORY_TICKS = 36


@dataclass(frozen=True)
class VMSpec:
    """Static description of one microVM."""

    vm_id: str
    family: str  # key of catalog.WORKLOAD_FAMILIES
    allocated_mib: int
    min_mib: int = 256
    latency_critical: bool = False


@dataclass(frozen=True)
class HostConfig:
    """Physical host plus the constants of the memory and latency model.

    Every constant is documented in engine/README.md. They are modelling
    assumptions, chosen to be plausible for Firecracker on Linux, not measurements.
    """

    capacity_mib: int  # memory available to VMs (total minus host reserve)
    inflate_rate_mib: int = 512  # max memory a balloon can reclaim from one VM per tick
    deflate_rate_mib: int = 4096  # max memory a balloon can return to one VM per tick
    base_latency_ms: float = 20.0
    latency_noise_sigma: float = 0.25  # lognormal sigma of per-request latency noise
    squeeze_latency_factor: float = 4.0  # latency multiplier per unit of shortfall ratio
    overflow_latency_factor: float = 8.0  # latency multiplier per unit of host overflow ratio
    guest_oom_threshold: float = 0.20  # shortfall / demand above this kills a guest process
    host_oom_threshold: float = 0.05  # overflow / capacity above this triggers the host OOM killer
    wss_noise: float = 0.02  # relative noise of the working-set estimate (DAMON / idle page tracking)
    enforce_capacity: bool = True  # scale limits down when their sum exceeds capacity
    # Firecracker's balloon `deflate_on_oom`: a guest about to OOM pulls memory back from
    # the balloon instead of killing a process. The stall still costs latency, and the
    # memory comes back immediately, which can overflow an overcommitted host.
    deflate_on_oom: bool = True
    # Guest page cache fills this fraction of the memory the guest can see but is not
    # using. A balloon evicts it cheaply; free page reporting cannot return it.
    page_cache_fill: float = 0.5
    page_cache_growth: float = 0.01  # cache growth per tick, as a fraction of allocation
    # Lazy host backing, as in Firecracker: the host backs a guest page only once the
    # guest touches it, and keeps it backed until the balloon takes it. When on, the
    # twin tracks backed memory per VM and reports it to the strategy
    # (Observation.backed_mib). Off by default so earlier results are unchanged.
    lazy_backing: bool = False
    backed_overhead_mib: float = 32.0  # fixed host memory per VM in backed_mib (the VMM process itself)


@dataclass
class Observation:
    """What a controller can see at the end of a tick. Never the true future."""

    tick: int
    allocated: np.ndarray  # (n,)
    min_mib: np.ndarray  # (n,)
    latency_critical: np.ndarray  # (n,) bool
    limit: np.ndarray  # (n,) limits in force during this tick
    demand_estimate: np.ndarray  # (n,) noisy working-set estimate for this tick
    history: np.ndarray  # (k, n) last k demand estimates, oldest first, k <= HISTORY_TICKS
    squeezed: np.ndarray  # (n,) bool: demand exceeded the limit this tick
    shortfall_mib: np.ndarray  # (n,) estimated demand minus limit where squeezed, else 0
    host_pressure: float  # 0..100, like Linux PSI "some avg10"
    capacity_mib: int
    resident_mib: np.ndarray | None = None  # (n,) memory the guest holds: working set plus page cache
    # (n,) host memory backing each VM as the hypervisor reports it (for Firecracker
    # the VMM process VmRSS, which includes about 30 MiB of fixed overhead); NaN
    # where unknown. None when the hypervisor reports nothing.
    backed_mib: np.ndarray | None = None
    # (n,) memory the guest can still use, page cache included, like Linux
    # MemAvailable (for Firecracker the balloon statistics' available_memory);
    # NaN where unknown. None when nothing reports it.
    available_mib: np.ndarray | None = None


@dataclass
class Decision:
    """A strategy's output for the next tick."""

    target_limit: np.ndarray  # (n,) desired limits; the simulator clips and rate-limits them
    forecast_upper: np.ndarray | None = None  # (n,) calibrated demand upper bound, if the strategy forecasts
    risk_level: np.ndarray | None = None  # (n,) miss-rate target currently in use per VM
    reasons: list | None = None  # (n,) short human-readable reason per VM


class Strategy:
    """Base class for memory-management strategies.

    Subclasses set `name` (a key of catalog.STRATEGIES) and implement decide().
    Strategies whose limits are host bookkeeping rather than guest-enforced
    (free page reporting) set enforces_limits = False.
    """

    name = "base"
    enforces_limits = True

    def reset(self, specs, host):
        self.specs = list(specs)
        self.host = host
        self.n = len(self.specs)

    def decide(self, obs):
        raise NotImplementedError

    def get_state(self):
        """JSON-serialisable state so a live controller can resume across requests."""
        return {}

    def set_state(self, state):
        return None

    def miss_stats(self):
        """(misses, checks) of forecast upper bounds, or None if the strategy does not forecast."""
        return None


@dataclass
class SimResult:
    """Everything a simulation produced. Per-tick arrays have length `ticks`."""

    strategy: str
    ticks: int
    n_vms: int
    start_tick: int
    allocated_mib: np.ndarray  # (n,)
    committed_mib: np.ndarray  # (ticks,) sum of limits (or host bookkeeping for non-enforcing strategies)
    used_mib: np.ndarray  # (ticks,) sum of resident memory
    reclaimed_mib: np.ndarray  # (ticks,) sum(allocated) - committed
    host_pressure: np.ndarray  # (ticks,) 0..100
    squeezed_count: np.ndarray  # (ticks,) int
    demand_mib: np.ndarray | None = None  # (ticks, n) true demand
    limit_mib: np.ndarray | None = None  # (ticks, n)
    resident_mib: np.ndarray | None = None  # (ticks, n)
    latency_ms: np.ndarray | None = None  # (ticks, n)
    squeezed: np.ndarray | None = None  # (ticks, n) bool
    forecast_upper_mib: np.ndarray | None = None  # (ticks, n), NaN where the strategy gave none
    risk_level: np.ndarray | None = None  # (ticks, n), NaN where none
    guest_oom_kills: int = 0
    host_oom_kills: int = 0
    host_overflow_ticks: int = 0
    forecast_misses: int | None = None
    forecast_checks: int | None = None
    decisions: list = field(default_factory=list)  # dicts, only when record_decisions=True
    final_limits: np.ndarray | None = None  # (n,)
    strategy_state: dict = field(default_factory=dict)
    latency_samples: np.ndarray | None = None  # flat array of every VM-tick latency, for percentiles
    emergency_deflates: int = 0  # deflate-on-OOM events (a guest took memory back to avoid an OOM kill)
    final_cache: np.ndarray | None = None  # (n,) page cache at the end, for resuming
    # Only with host.lazy_backing: guest memory the host has backed, without the
    # fixed per-VM overhead. (ticks,) summed over VMs, and (ticks, n) per VM when
    # record_vm_series is on.
    backed_mib: np.ndarray | None = None
    vm_backed_mib: np.ndarray | None = None
    # (ticks, n) memory each guest could still use, the true value (memory it can
    # see minus its working set), when record_vm_series is on. The controller's
    # Observation.available_mib is derived from the noisy estimate instead.
    available_mib: np.ndarray | None = None

    @property
    def oom_kills(self):
        return self.guest_oom_kills + self.host_oom_kills
