"""Tests for the guest free-memory floor and Observation.available_mib.

On real Firecracker (docs/validation/firecracker-results.md, Runs C and D) the
controller left two guests with 3 and 0 MiB available, because the working-set
estimate alone did not show how close they were to running out. MemoryOS now
keeps min_guest_free_mib of memory the guest can use wherever the guest reports
it, reclaims only while the guest keeps min_reclaim_mib more than that (a
deadband, so a guest is not reclaimed to the floor and handed memory back on
its next small rise), and the twin reports it for every VM from the same noisy
estimate the controller sees. These tests pin all three.
"""

import json
import unittest

import numpy as np

from engine.baselines import StaticAllocation
from engine.memoryos_strategy import (
    DEFAULT_MIN_GUEST_FREE_MIB,
    REASON_BACKOFF,
    REASON_LATENCY_CRITICAL,
    MemoryOSStrategy,
)
from engine.metrics import lowest_free_mib
from engine.simulator import simulate
from engine.types import Decision, HostConfig, Observation, Strategy, VMSpec
from engine.workloads import demand_matrix, make_fleet

NO_HYSTERESIS = {"inflate_dwell_ticks": 1, "min_reclaim_mib": 0.0}
ALLOC = np.array([4096.0, 8192.0])
FLOOR = 128.0
DEADBAND = 64.0  # the default min_reclaim_mib: reclaim stops at FLOOR + DEADBAND
PLENTY = ALLOC.copy()  # every MiB free: the floor never binds
# Limits well above what a steady 400 MiB working set needs (the first bound is
# wide, so the forecast's targets are about 1.1 and 1.8 GiB here).
HIGH = np.array([3000.0, 6000.0])


def make_specs(allocs, critical=()):
    return [
        VMSpec(vm_id=f"vm{i}", family="web", allocated_mib=int(a), latency_critical=i in critical)
        for i, a in enumerate(allocs)
    ]


def vector(value, n):
    return np.broadcast_to(np.asarray(value, dtype=float), (n,)).copy()


def observation(tick, limit, estimate, available=None, backed=None, squeezed=None, shortfall=None, critical=None):
    """An observation with a flat history at `estimate` (so the forecast is steady)."""
    n = ALLOC.shape[0]
    estimate = vector(estimate, n)
    return Observation(
        tick=tick,
        allocated=ALLOC,
        min_mib=np.full(n, 256.0),
        latency_critical=np.zeros(n, dtype=bool) if critical is None else np.asarray(critical, dtype=bool),
        limit=vector(limit, n),
        demand_estimate=estimate,
        history=np.tile(estimate, (12, 1)),
        squeezed=np.zeros(n, dtype=bool) if squeezed is None else np.asarray(squeezed, dtype=bool),
        shortfall_mib=np.zeros(n) if shortfall is None else vector(shortfall, n),
        host_pressure=0.0,
        capacity_mib=int(ALLOC.sum()),
        backed_mib=None if backed is None else vector(backed, n),
        available_mib=None if available is None else vector(available, n),
    )


def fresh(critical=(), **params):
    params.setdefault("max_step_mib", 8192)
    strategy = MemoryOSStrategy(**params)
    strategy.reset(make_specs(ALLOC, critical), HostConfig(capacity_mib=int(ALLOC.sum())))
    return strategy


def assert_console_safe(test, reason):
    # The console reads "back" or "squeez" in a reason as a back-off.
    test.assertNotIn("back", reason)
    test.assertNotIn("squeez", reason)


class FloorRuleTests(unittest.TestCase):
    def test_guest_below_the_floor_gets_the_difference_back_at_once(self):
        strategy = fresh()
        limit = HIGH
        for t in range(2):  # two ticks into an inflation streak
            strategy.decide(observation(t, limit, 400.0, available=PLENTY))
        self.assertEqual(strategy.get_state()["inflate_streak"], [2, 2])
        decision = strategy.decide(observation(2, limit, 400.0, available=40.0))
        np.testing.assert_allclose(decision.target_limit, limit + (FLOOR - 40.0))
        for reason in decision.reasons:
            self.assertEqual(reason, "return 88 MiB: guest free memory 40 MiB, below the 128 MiB floor")
            assert_console_safe(self, reason)
        self.assertEqual(strategy.get_state()["inflate_streak"], [0, 0])

    def test_rise_is_not_held_by_the_step_limit(self):
        decision = fresh(max_step_mib=64).decide(observation(0, HIGH, 400.0, available=0.0))
        np.testing.assert_allclose(decision.target_limit, HIGH + FLOOR)

    def test_negative_available_counts_as_none_free(self):
        a = fresh().decide(observation(0, HIGH, 400.0, available=-50.0))
        b = fresh().decide(observation(0, HIGH, 400.0, available=0.0))
        np.testing.assert_allclose(a.target_limit, HIGH + FLOOR)
        np.testing.assert_array_equal(a.target_limit, b.target_limit)
        self.assertEqual(a.reasons, b.reasons)

    def test_a_decision_never_leaves_less_than_the_floor(self):
        rng = np.random.default_rng(11)
        checked = drops = 0
        for trial in range(150):
            params = {
                "inflate_dwell_ticks": int(rng.choice([1, 3])),
                "min_reclaim_mib": float(rng.choice([0.0, 64.0])),
                "max_step_mib": float(rng.choice([64.0, 128.0, 512.0, 8192.0])),
                "min_guest_free_mib": float(rng.choice([0.0, 128.0, 300.0])),
                "backoff_ticks": int(rng.choice([0, 6])),
            }
            critical = np.array([False, trial % 5 == 0])
            strategy = fresh(critical=tuple(np.flatnonzero(critical)), **params)
            floor = params["min_guest_free_mib"]
            for t in range(8):
                limit = rng.uniform(256.0, ALLOC)
                estimate = rng.uniform(50.0, limit)
                available = rng.uniform(0.0, limit)
                available[rng.random(2) < 0.15] = np.nan
                backed = rng.uniform(0.0, ALLOC + 64.0) if rng.random() < 0.5 else None
                squeezed = rng.random(2) < 0.1
                obs = observation(t, limit, estimate, available=available, backed=backed, squeezed=squeezed,
                                  shortfall=np.where(squeezed, 100.0, 0.0), critical=critical)
                decision = strategy.decide(obs)
                target = decision.target_limit
                for i in range(2):
                    if not np.isfinite(available[i]):
                        continue
                    left = available[i] + target[i] - limit[i]  # free memory after the decision
                    most = available[i] + ALLOC[i] - limit[i]  # free memory at the allocation
                    self.assertGreaterEqual(left, min(floor, most) - 1e-6, (trial, t, i, params))
                    if target[i] < limit[i]:  # a drop stops above the deadband
                        self.assertGreaterEqual(left, floor + params["min_reclaim_mib"] - 1e-6, (trial, t, i, params))
                        drops += 1
                    checked += 1
        self.assertGreater(checked, 1500)
        self.assertGreater(drops, 100)

    def test_unknown_available_means_no_floor(self):
        plain = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0))
        for label, available in (("nan", [np.nan, 500.0]), ("inf", [np.inf, 500.0])):
            with self.subTest(label):
                partial = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=available))
                self.assertEqual(partial.target_limit[0], plain.target_limit[0])
                self.assertEqual(partial.reasons[0], plain.reasons[0])
                self.assertEqual(partial.target_limit[1], ALLOC[1] - (500.0 - FLOOR))
        everything = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=[np.nan, np.nan]))
        np.testing.assert_array_equal(everything.target_limit, plain.target_limit)
        self.assertEqual(everything.reasons, plain.reasons)

    def test_plenty_of_free_memory_changes_nothing(self):
        plain = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0))
        roomy = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=ALLOC - 400.0))
        np.testing.assert_array_equal(roomy.target_limit, plain.target_limit)
        self.assertEqual(roomy.reasons, plain.reasons)

    def test_zero_floor_still_never_reclaims_below_what_the_guest_holds(self):
        plain = fresh(min_guest_free_mib=0.0, **NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0))
        self.assertTrue(np.all(plain.target_limit < ALLOC - 1000.0))
        held = fresh(min_guest_free_mib=0.0, **NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=1000.0))
        np.testing.assert_allclose(held.target_limit, ALLOC - 1000.0)

    def test_wrong_length_is_rejected(self):
        obs = observation(0, ALLOC, 400.0)
        obs.available_mib = np.array([1.0, 2.0, 3.0])
        with self.assertRaises(ValueError):
            fresh().decide(obs)


class InteractionTests(unittest.TestCase):
    def test_floor_and_backed_cap_the_higher_one_binds(self):
        backed = 32.0 + 2400.0  # 2000 MiB backed and not in use: the backed cap is ALLOC - 2000
        floor_binds = fresh(**NO_HYSTERESIS).decide(
            observation(0, ALLOC, 400.0, available=FLOOR + 1000.0, backed=backed)
        )
        np.testing.assert_allclose(floor_binds.target_limit, ALLOC - 1000.0)
        for reason in floor_binds.reasons:
            self.assertTrue(reason.startswith("reclaim 1000 MiB (limited to keep 128 MiB free): "), reason)
            self.assertNotIn("unused host memory", reason)
        cap_binds = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=FLOOR + 3000.0, backed=backed))
        np.testing.assert_allclose(cap_binds.target_limit, ALLOC - 2000.0)
        for reason in cap_binds.reasons:
            self.assertIn("limited to unused host memory", reason)
            self.assertNotIn("free", reason)

    def test_hold_at_the_floor_inside_the_deadband_clears_the_streak(self):
        strategy = fresh()
        for t in range(2):
            strategy.decide(observation(t, ALLOC, 400.0, available=PLENTY))
        self.assertEqual(strategy.get_state()["inflate_streak"], [2, 2])
        decision = strategy.decide(observation(2, ALLOC, 400.0, available=FLOOR + 30.0))
        np.testing.assert_array_equal(decision.target_limit, ALLOC)
        for reason in decision.reasons:
            self.assertEqual(reason, "hold: guest free memory 158 MiB, keeping the 128 MiB floor")
            assert_console_safe(self, reason)
        self.assertEqual(strategy.get_state()["inflate_streak"], [0, 0])

    def test_guest_inside_the_deadband_is_held_not_reclaimed(self):
        # Between FLOOR and FLOOR + DEADBAND available: the forecast alone would reclaim, but the limit holds.
        for free in (FLOOR, FLOOR + 1.0, 150.0, FLOOR + DEADBAND - 1.0):
            with self.subTest(free=free):
                decision = fresh(inflate_dwell_ticks=1).decide(observation(0, HIGH, 400.0, available=free))
                np.testing.assert_array_equal(decision.target_limit, HIGH)
                for reason in decision.reasons:
                    self.assertEqual(reason, f"hold: guest free memory {free:.0f} MiB, keeping the 128 MiB floor")
                    assert_console_safe(self, reason)

    def test_guest_below_the_floor_gets_memory_back_with_the_deadband(self):
        for free in (0.0, 40.0, FLOOR - 1.0):
            with self.subTest(free=free):
                decision = fresh(inflate_dwell_ticks=1).decide(observation(0, HIGH, 400.0, available=free))
                np.testing.assert_allclose(decision.target_limit, HIGH + (FLOOR - free))
                for reason in decision.reasons:
                    self.assertTrue(reason.startswith(f"return {FLOOR - free:.0f} MiB: guest free memory"), reason)

    def test_reclaim_above_the_deadband_leaves_floor_plus_deadband(self):
        for spare in (DEADBAND + 1.0, 300.0, 1000.0):
            free = FLOOR + DEADBAND + spare
            with self.subTest(free=free):
                decision = fresh(inflate_dwell_ticks=1).decide(observation(0, HIGH, 400.0, available=free))
                np.testing.assert_allclose(decision.target_limit, HIGH - spare)
                left = free + decision.target_limit - HIGH
                np.testing.assert_allclose(left, FLOOR + DEADBAND)
                expected = f"reclaim {spare:.0f} MiB (limited to keep 192 MiB free): "
                for reason in decision.reasons:
                    self.assertTrue(reason.startswith(expected), reason)
        # Less than DEADBAND above FLOOR + DEADBAND: a reclaim that small is inside the hysteresis deadband.
        small = fresh(inflate_dwell_ticks=1).decide(observation(0, HIGH, 400.0, available=FLOOR + DEADBAND + 40.0))
        np.testing.assert_array_equal(small.target_limit, HIGH)

    def test_a_small_rise_after_a_reclaim_does_not_hand_memory_back(self):
        # Reclaimed to FLOOR + DEADBAND, then the working set drifts up: the limit holds instead of rising,
        # until the guest is really below the floor.
        strategy = fresh(inflate_dwell_ticks=1)
        reclaimed = strategy.decide(observation(0, HIGH, 400.0, available=FLOOR + DEADBAND + 500.0))
        limit = reclaimed.target_limit
        np.testing.assert_allclose(limit, HIGH - 500.0)
        free = FLOOR + DEADBAND
        for t in range(1, 5):
            free -= 15.0  # 15 MiB more working set each tick
            decision = strategy.decide(observation(t, limit, 400.0, available=free))
            np.testing.assert_array_equal(decision.target_limit, limit)
        short = strategy.decide(observation(5, limit, 400.0, available=FLOOR - 10.0))
        np.testing.assert_allclose(short.target_limit, limit + 10.0)

    def test_streak_lowers_only_as_far_as_the_latest_floor(self):
        strategy = fresh()
        first = strategy.decide(observation(0, ALLOC, 400.0, available=FLOOR + 1000.0))
        second = strategy.decide(observation(1, ALLOC, 400.0, available=FLOOR + 1000.0))
        np.testing.assert_array_equal(first.target_limit, ALLOC)
        np.testing.assert_array_equal(second.target_limit, ALLOC)
        self.assertTrue(second.reasons[0].startswith("wait 2/3"), second.reasons[0])
        # The guest's free memory fell while the streak ran: the drop keeps the floor and the deadband.
        third = strategy.decide(observation(2, ALLOC, 400.0, available=FLOOR + DEADBAND + 500.0))
        np.testing.assert_allclose(third.target_limit, ALLOC - 500.0)
        self.assertTrue(
            third.reasons[0].startswith("reclaim 500 MiB (limited to keep 192 MiB free): forecast low for 3 ticks"),
            third.reasons[0],
        )

    def test_step_limit_and_floor_the_higher_one_binds(self):
        step = fresh(max_step_mib=128, **NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=PLENTY))
        np.testing.assert_allclose(step.target_limit, ALLOC - 128.0)
        self.assertTrue(step.reasons[0].startswith("reclaim 128 MiB (step limit): "), step.reasons[0])
        floor = fresh(max_step_mib=128, **NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, available=FLOOR + 72.0))
        np.testing.assert_allclose(floor.target_limit, ALLOC - 72.0)
        self.assertTrue(
            floor.reasons[0].startswith("reclaim 72 MiB (limited to keep 128 MiB free): "), floor.reasons[0]
        )

    def test_backoff_keeps_its_reason_and_the_floor_adds_to_it(self):
        strategy = fresh(backoff_ticks=6)
        squeezed = strategy.decide(
            observation(0, [1000.0, 1000.0], 1200.0, available=0.0, squeezed=[True, True], shortfall=200.0)
        )
        self.assertTrue(np.all(squeezed.target_limit >= 1200.0 * 1.1 - 1e-9))  # room for the observed demand
        self.assertTrue(np.all(squeezed.target_limit >= 1000.0 + FLOOR))
        self.assertEqual(squeezed.reasons, [REASON_BACKOFF] * 2)
        # Still backing off, and short of free memory: the floor raises the limit further.
        limit = squeezed.target_limit
        decision = strategy.decide(observation(1, limit, 1200.0, available=50.0))
        np.testing.assert_allclose(decision.target_limit, limit + (FLOOR - 50.0))
        self.assertEqual(decision.reasons, [REASON_BACKOFF] * 2)

    def test_latency_critical_vms_keep_their_allocation(self):
        strategy = fresh(critical=(0,))
        decision = strategy.decide(
            observation(0, [2000.0, ALLOC[1]], 400.0, available=[0.0, 0.0], critical=[True, False])
        )
        # Without the floor, the forecast alone would reclaim both.
        self.assertTrue(np.all(fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0)).target_limit < ALLOC))
        self.assertEqual(decision.target_limit[0], ALLOC[0])
        self.assertEqual(decision.reasons[0], REASON_LATENCY_CRITICAL)
        # VM 1 is already at its allocation: there is nothing more to give.
        self.assertEqual(decision.target_limit[1], ALLOC[1])
        self.assertEqual(decision.reasons[1], "hold: guest free memory 0 MiB, below the 128 MiB floor")
        roomy = strategy.decide(
            observation(1, [2000.0, ALLOC[1]], 400.0, available=PLENTY, critical=[True, False])
        )
        self.assertEqual(roomy.target_limit[0], ALLOC[0])
        self.assertEqual(roomy.reasons[0], REASON_LATENCY_CRITICAL)

    def test_retry_of_a_floor_decision_gives_the_same_answer(self):
        strategy = fresh()
        strategy.decide(observation(0, ALLOC, 400.0, available=PLENTY))
        first = strategy.decide(observation(1, HIGH, 400.0, available=40.0))
        retry = strategy.decide(observation(1, HIGH, 400.0, available=40.0))
        np.testing.assert_allclose(first.target_limit, HIGH + FLOOR - 40.0)
        np.testing.assert_array_equal(first.target_limit, retry.target_limit)
        self.assertEqual(first.reasons, retry.reasons)


class ParameterAndStateTests(unittest.TestCase):
    def test_defaults(self):
        strategy = MemoryOSStrategy()
        self.assertEqual(DEFAULT_MIN_GUEST_FREE_MIB, 128.0)
        self.assertEqual(strategy.min_guest_free_mib, 128.0)
        self.assertEqual(strategy.max_step_mib, 128.0)
        params = strategy.params()
        self.assertEqual((params["min_guest_free_mib"], params["max_step_mib"]), (128.0, 128.0))
        self.assertEqual(MemoryOSStrategy(min_guest_free_mib=0).min_guest_free_mib, 0.0)

    def test_invalid_floor_is_rejected(self):
        for value in (-1.0, float("nan"), float("inf")):
            with self.subTest(value=value), self.assertRaises(ValueError):
                MemoryOSStrategy(min_guest_free_mib=value)

    def test_state_round_trip_is_unaffected(self):
        def run(strategy, ticks, available):
            for t in ticks:
                limit = ALLOC if t < 4 else np.array([1500.0, 3000.0])
                strategy.decide(observation(t, limit, 400.0, available=available(t)))

        free = lambda t: [FLOOR + 900.0, 40.0] if t % 3 else [np.nan, 2000.0]  # noqa: E731
        original = fresh()
        run(original, range(6), free)
        state = json.loads(json.dumps(original.get_state(), allow_nan=False))
        without = fresh()
        run(without, range(6), lambda t: None)
        self.assertEqual(set(state), set(without.get_state()))  # the floor adds nothing to the state
        restored = fresh()
        self.assertTrue(restored.set_state(state))
        for t in range(6, 20):
            obs = observation(t, [1500.0, 3000.0], 400.0 if t < 14 else 2000.0, available=free(t))
            a, b = original.decide(obs), restored.decide(obs)
            np.testing.assert_array_equal(a.target_limit, b.target_limit)
            self.assertEqual(a.reasons, b.reasons)
        self.assertEqual(restored.get_state(), original.get_state())


class Fixed(Strategy):
    """Holds every VM at a fixed fraction of its allocation and records what it saw."""

    name = "static"

    def __init__(self, fraction, enforcing=True):
        self.fraction = fraction
        self.enforces_limits = enforcing

    def reset(self, specs, host):
        super().reset(specs, host)
        self.alloc = np.array([s.allocated_mib for s in specs], dtype=float)
        self.seen = []
        self.estimates = []

    def decide(self, obs):
        self.seen.append(np.array(obs.available_mib))
        self.estimates.append(np.array(obs.demand_estimate))
        return Decision(target_limit=self.alloc * self.fraction)


class TwinAvailableTests(unittest.TestCase):
    def setUp(self):
        self.specs = make_fleet("web_mix", 6, 4)
        self.demand = demand_matrix(self.specs, 200, 4)
        self.alloc = np.array([s.allocated_mib for s in self.specs], dtype=float)
        self.host = HostConfig(capacity_mib=int(self.alloc.sum()))

    def test_available_is_the_limit_minus_the_working_set(self):
        strategy = Fixed(0.4)
        result = simulate(self.specs, self.demand, strategy, self.host, rng_seed=4)
        # The series keeps the true value.
        expected = np.maximum(result.limit_mib - result.demand_mib, 0.0)
        np.testing.assert_allclose(result.available_mib, expected)
        # The controller sees the memory the guest can see minus the noisy estimate, never the true working set.
        seen, estimate = np.stack(strategy.seen), np.stack(strategy.estimates)
        demand, limit = result.demand_mib, result.limit_mib
        emergency = np.maximum(demand - limit, 0.0) / np.maximum(demand, 1.0) > self.host.guest_oom_threshold
        self.assertTrue(emergency.any())
        visible = np.where(emergency, demand, limit)  # a guest deflating on OOM sees its whole working set
        np.testing.assert_allclose(seen, np.maximum(visible - np.minimum(estimate, visible), 0.0))
        self.assertFalse(np.allclose(seen, result.available_mib))
        self.assertTrue(result.squeezed.any())  # squeezed and deflating VMs have nothing free
        self.assertTrue(np.all(result.available_mib[result.squeezed] == 0.0))
        # Page cache counts as available, as in Linux MemAvailable.
        working = np.minimum(result.demand_mib, result.limit_mib)
        self.assertGreater(float((result.resident_mib - working).max()), 0.0)

    def test_static_and_free_page_reporting_see_their_allocation(self):
        static = simulate(self.specs, self.demand, StaticAllocation(), self.host, rng_seed=4)
        np.testing.assert_allclose(static.available_mib, np.maximum(self.alloc - self.demand, 0.0))
        bookkeeping = Fixed(0.4, enforcing=False)
        result = simulate(self.specs, self.demand, bookkeeping, self.host, rng_seed=4)
        np.testing.assert_allclose(result.available_mib, np.maximum(self.alloc - self.demand, 0.0))
        estimate = np.stack(bookkeeping.estimates)
        np.testing.assert_allclose(
            np.stack(bookkeeping.seen), np.maximum(self.alloc - np.minimum(estimate, self.alloc), 0.0)
        )

    def test_series_and_lowest_free_mib(self):
        result = simulate(self.specs, self.demand, Fixed(0.6), self.host, rng_seed=4)
        expected = float(np.percentile(result.available_mib.min(axis=0), 10))
        self.assertEqual(lowest_free_mib(result), expected)
        self.assertEqual(lowest_free_mib(result, 50), float(np.median(result.available_mib.min(axis=0))))
        lean = simulate(self.specs, self.demand, Fixed(0.6), self.host, rng_seed=4, record_vm_series=False)
        self.assertIsNone(lean.available_mib)
        self.assertIsNone(lowest_free_mib(lean))


class Recording(MemoryOSStrategy):
    """MemoryOSStrategy that keeps the free memory each decision saw."""

    def reset(self, specs, host):
        super().reset(specs, host)
        self.seen = []

    def decide(self, obs):
        self.seen.append(np.array(obs.available_mib))
        return super().decide(obs)


class TwinFloorTests(unittest.TestCase):
    def test_floor_keeps_guests_free_memory_in_the_twin(self):
        specs = make_fleet("ai_sandboxes", 12, 5)
        demand = demand_matrix(specs, 480, 5)
        host = HostConfig(capacity_mib=int(sum(s.allocated_mib for s in specs)))
        before = simulate(specs, demand, MemoryOSStrategy(min_guest_free_mib=0, max_step_mib=512), host, rng_seed=5)
        strategy = Recording()
        after = simulate(specs, demand, strategy, host, rng_seed=5)
        self.assertLess(np.mean(after.available_mib < FLOOR), 0.5 * np.mean(before.available_mib < FLOOR))
        self.assertEqual(after.oom_kills, 0)
        # Whenever a limit fell, the drop left the guest at least the floor plus
        # the deadband of the free memory the controller saw when it decided.
        fell = np.diff(after.limit_mib, axis=0) < -1e-9
        self.assertTrue(fell.any())
        seen = np.stack(strategy.seen)[:-1]
        drop = after.limit_mib[:-1] - after.limit_mib[1:]
        self.assertGreaterEqual(float((seen - drop)[fell].min()), FLOOR + DEADBAND - 1e-6)
        # Against the true working set the margin is smaller only by the estimate's noise.
        working = np.minimum(after.demand_mib[:-1], after.limit_mib[:-1])
        left = after.limit_mib[1:] - working
        self.assertGreaterEqual(float(left[fell].min()), FLOOR)


if __name__ == "__main__":
    unittest.main()
