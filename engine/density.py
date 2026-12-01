"""Maximum density search: how many VMs of a scenario fit on a host under the SLO.

Used by the offline evaluation, not by web requests (one search runs up to
about 2 * log2(n_high) simulations).

The search uses prefix fleets from make_fleet, so fleet N + 1 is fleet N plus
one VM. It assumes monotonicity: if the strategy meets the SLO with N VMs, it
also meets it with fewer. That holds in expectation (fewer VMs means more
memory per VM) but not for every seed, because adding a VM changes the shared
noise draws and the strategy's behaviour; the result is a binary-search
estimate, not an exhaustive scan.
"""

import dataclasses

import numpy as np

from .metrics import static_reference, summarize
from .simulator import simulate
from .types import HostConfig
from .workloads import demand_matrix, make_fleet


def _factory(strategy_factory):
    if isinstance(strategy_factory, str):
        from .strategies import build_strategy

        name = strategy_factory
        return lambda: build_strategy(name)
    return strategy_factory


def static_fit_count(specs, capacity_mib):
    """Largest N such that the first N VMs' allocations fit in capacity_mib."""
    totals = np.cumsum([s.allocated_mib for s in specs])
    return int(np.searchsorted(totals, capacity_mib, side="right"))


def max_density(
    scenario,
    strategy_factory,
    capacity_mib,
    seed,
    ticks,
    latency_budget_pct=5.0,
    n_low=4,
    n_high=200,
    host_template=None,
):
    """Largest fleet size N in [0, n_high] for which the strategy meets the SLO.

    strategy_factory is a zero-argument callable returning a fresh Strategy (or a
    catalog strategy key). The SLO is summarize()'s slo_met: no OOM kills, no
    host overflow ticks, and p99 latency within latency_budget_pct of static
    allocation at the same N on a host that never squeezes or overflows static
    (metrics.reference_host). For "static" the answer is the largest N whose
    total allocation fits capacity. host_template (optional HostConfig)
    supplies the model constants; its capacity is replaced by capacity_mib.
    """
    factory = _factory(strategy_factory)
    specs_all = make_fleet(scenario, n_high, seed)
    if factory().name == "static":
        return static_fit_count(specs_all, capacity_mib)

    base = host_template or HostConfig(capacity_mib=int(capacity_mib))
    host = dataclasses.replace(base, capacity_mib=int(capacity_mib))
    demand_all = demand_matrix(specs_all, ticks, seed, scenario=scenario)
    cache = {0: True}

    def meets_slo(n):
        if n not in cache:
            specs = specs_all[:n]
            demand = demand_all[:, :n]
            ref_p99, ref_peak, _ = static_reference(specs, demand, host, rng_seed=seed)
            result = simulate(specs, demand, factory(), host, rng_seed=seed, record_vm_series=False)
            row = summarize(
                result,
                capacity_mib=capacity_mib,
                static_p99_ms=ref_p99,
                static_peak_committed_mib=ref_peak,
                latency_budget_pct=latency_budget_pct,
            )
            cache[n] = row["slo_met"]
        return cache[n]

    def search(good, bad):
        # Invariant: meets_slo(good) is True, meets_slo(bad) is False.
        while bad - good > 1:
            mid = (good + bad) // 2
            if meets_slo(mid):
                good = mid
            else:
                bad = mid
        return good

    n_low = max(1, min(int(n_low), int(n_high)))
    if meets_slo(n_high):
        return int(n_high)
    if meets_slo(n_low):
        return search(n_low, n_high)
    return search(0, n_low)
