"""Tests for the twin's fidelity features: Firecracker deflate-on-OOM and guest page cache."""

import unittest

import numpy as np

from engine.baselines import make_baseline
from engine.simulator import simulate
from engine.types import Decision, HostConfig, Strategy, VMSpec


class FloorLimits(Strategy):
    """Unsafe on purpose: squeezes every VM to its floor."""

    name = "floor"

    def decide(self, obs):
        return Decision(target_limit=obs.min_mib.copy())


def fleet(n=4, alloc=4096):
    return [VMSpec(vm_id=f"vm-{i}", family="web", allocated_mib=alloc, min_mib=256) for i in range(n)]


def busy_demand(ticks=120, n=4, level=2000.0):
    return np.full((ticks, n), level)


class DeflateOnOomTests(unittest.TestCase):
    def test_guest_pulls_memory_back_instead_of_being_killed(self):
        specs = fleet()
        result = simulate(specs, busy_demand(), FloorLimits(), HostConfig(capacity_mib=10**6))
        self.assertEqual(result.guest_oom_kills, 0)
        self.assertGreater(result.emergency_deflates, 0)
        # After an emergency the limit covers the working set again (until the strategy squeezes).
        self.assertGreater(result.squeezed_count.sum(), 0)

    def test_switching_it_off_restores_oom_kills(self):
        specs = fleet()
        host = HostConfig(capacity_mib=10**6, deflate_on_oom=False)
        result = simulate(specs, busy_demand(), FloorLimits(), host)
        self.assertGreater(result.guest_oom_kills, 0)
        self.assertEqual(result.emergency_deflates, 0)

    def test_emergency_memory_can_overflow_an_overcommitted_host(self):
        specs = fleet(n=4)
        demand = busy_demand(level=3500.0)
        host = HostConfig(capacity_mib=8000)  # four VMs need 14000 MiB
        result = simulate(specs, demand, make_baseline("reactive_balloon"), host)
        self.assertGreater(result.host_overflow_ticks, 0)

    def test_emergencies_raise_latency(self):
        specs = fleet()
        calm = simulate(specs, busy_demand(), make_baseline("static"), HostConfig(capacity_mib=10**6))
        squeezed = simulate(specs, busy_demand(), FloorLimits(), HostConfig(capacity_mib=10**6))
        self.assertGreater(np.percentile(squeezed.latency_samples, 99), np.percentile(calm.latency_samples, 99))


class PageCacheTests(unittest.TestCase):
    def test_cache_fills_idle_memory_under_static_allocation(self):
        specs = fleet()
        demand = busy_demand(ticks=200, level=1000.0)
        result = simulate(specs, demand, make_baseline("static"), HostConfig(capacity_mib=10**6))
        self.assertGreater(result.used_mib[-1], demand[-1].sum())
        self.assertLessEqual(result.used_mib.max(), 4 * 4096 + 1e-6)

    def test_balloon_caps_the_cache(self):
        specs = fleet()
        demand = busy_demand(ticks=200, level=1000.0)
        result = simulate(specs, demand, make_baseline("reactive_balloon"), HostConfig(capacity_mib=10**6))
        held = result.resident_mib <= result.limit_mib + 1e-6
        self.assertTrue(held[~result.squeezed].all())

    def test_free_page_reporting_cannot_reclaim_cache(self):
        specs = fleet()
        demand = busy_demand(ticks=300, level=1000.0)
        with_cache = simulate(specs, demand, make_baseline("free_page_reporting"), HostConfig(capacity_mib=10**6))
        no_cache = simulate(
            specs, demand, make_baseline("free_page_reporting"), HostConfig(capacity_mib=10**6, page_cache_fill=0.0)
        )
        self.assertLess(with_cache.reclaimed_mib[-1], no_cache.reclaimed_mib[-1])
        balloon = simulate(specs, demand, make_baseline("reactive_balloon"), HostConfig(capacity_mib=10**6))
        self.assertGreater(balloon.reclaimed_mib[-1], with_cache.reclaimed_mib[-1])

    def test_cache_state_resumes(self):
        specs = fleet()
        demand = busy_demand(ticks=100, level=1000.0)
        first = simulate(specs, demand, make_baseline("static"), HostConfig(capacity_mib=10**6))
        self.assertEqual(first.final_cache.shape, (4,))
        resumed = simulate(
            specs, demand, make_baseline("static"), HostConfig(capacity_mib=10**6), initial_cache=first.final_cache
        )
        self.assertGreaterEqual(resumed.used_mib[0], first.used_mib[-1] - 1e-6)
        with self.assertRaises(ValueError):
            simulate(specs, demand, make_baseline("static"), HostConfig(capacity_mib=10**6), initial_cache=[1.0, 2.0])


if __name__ == "__main__":
    unittest.main()
