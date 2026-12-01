"""Tests for the backed-memory cap, the inflation hysteresis and the twin's lazy backing.

A Firecracker host backs only guest pages that were touched, so ballooning
memory the host never backed frees nothing, and a balloon that follows every
wiggle of the forecast hands memory back and forth for no gain. These tests pin
the controller rules that address both, and the twin model that measures them.
"""

import dataclasses
import json
import unittest

import numpy as np

from engine.baselines import StaticAllocation
from engine.memoryos_strategy import REASON_BACKOFF, REASON_UNBACKED, STATE_VERSION, MemoryOSStrategy
from engine.metrics import summarize
from engine.simulator import simulate
from engine.types import Decision, HostConfig, Observation, Strategy, VMSpec
from engine.workloads import demand_matrix, make_fleet

NO_HYSTERESIS = {"inflate_dwell_ticks": 1, "min_reclaim_mib": 0.0}
ALLOC = np.array([4096.0, 8192.0])


def make_specs(allocs):
    return [VMSpec(vm_id=f"vm{i}", family="web", allocated_mib=int(a)) for i, a in enumerate(allocs)]


def observation(tick, limit, estimate, backed=None, squeezed=None, alloc=ALLOC):
    """An observation with a flat history at `estimate` (so the forecast is steady)."""
    n = alloc.shape[0]
    estimate = np.broadcast_to(np.asarray(estimate, dtype=float), (n,)).copy()
    squeezed = np.zeros(n, dtype=bool) if squeezed is None else np.asarray(squeezed, dtype=bool)
    return Observation(
        tick=tick,
        allocated=alloc,
        min_mib=np.full(n, 256.0),
        latency_critical=np.zeros(n, dtype=bool),
        limit=np.broadcast_to(np.asarray(limit, dtype=float), (n,)).copy(),
        demand_estimate=estimate,
        history=np.tile(estimate, (12, 1)),
        squeezed=squeezed,
        shortfall_mib=np.zeros(n),
        host_pressure=0.0,
        capacity_mib=int(alloc.sum()),
        backed_mib=None if backed is None else np.broadcast_to(np.asarray(backed, dtype=float), (n,)).copy(),
    )


def fresh(**params):
    params.setdefault("max_step_mib", 8192)
    strategy = MemoryOSStrategy(**params)
    strategy.reset(make_specs(ALLOC), HostConfig(capacity_mib=int(ALLOC.sum())))
    return strategy


class Scripted:
    """A forecaster that returns the next row of a script on every call."""

    name = "scripted"

    def __init__(self, rows):
        self.rows = [np.asarray(r, dtype=float) for r in rows]
        self.calls = 0

    def predict_mib(self, history, allocated):
        row = self.rows[min(self.calls, len(self.rows) - 1)]
        self.calls += 1
        return np.broadcast_to(row, allocated.shape).copy()


class BackedCapTests(unittest.TestCase):
    def test_no_inflation_at_boot_when_the_host_backed_almost_nothing(self):
        # A guest that just booted has touched only its working set: RSS is the
        # VMM overhead plus 400 MiB, so every lower limit would squeeze it for nothing.
        strategy = fresh(**NO_HYSTERESIS)
        for t in range(40):
            decision = strategy.decide(observation(t, ALLOC, 400.0, backed=32.0 + 400.0))
            np.testing.assert_array_equal(decision.target_limit, ALLOC)
            for reason in decision.reasons:
                self.assertTrue(reason.startswith(REASON_UNBACKED), reason)
                self.assertIn("host RSS 432 MiB", reason)
                # The console reads "back" in a reason as a back-off.
                self.assertNotIn("back", reason)

    def test_inflation_allowed_up_to_backed_memory_the_guest_does_not_use(self):
        # The host backs 2400 MiB of guest memory (plus overhead) and the guest uses 400:
        # 2000 MiB can come back, so the limit may fall by that much and no further.
        strategy = fresh(**NO_HYSTERESIS)
        decision = strategy.decide(observation(0, ALLOC, 400.0, backed=32.0 + 2400.0))
        np.testing.assert_allclose(decision.target_limit, ALLOC - 2000.0)
        self.assertIn("limited to unused host memory", decision.reasons[0])
        uncapped = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0))
        self.assertTrue(np.all(uncapped.target_limit < ALLOC - 2000.0))

    def test_cap_does_not_bind_when_the_host_backed_plenty(self):
        uncapped = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0))
        capped = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, backed=ALLOC + 32.0))
        np.testing.assert_array_equal(capped.target_limit, uncapped.target_limit)
        self.assertEqual(capped.reasons, uncapped.reasons)

    def test_unknown_backed_memory_means_no_cap(self):
        plain = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0))
        unknown = fresh(**NO_HYSTERESIS).decide(observation(0, ALLOC, 400.0, backed=[np.nan, 432.0]))
        self.assertEqual(unknown.target_limit[0], plain.target_limit[0])
        self.assertEqual(unknown.target_limit[1], ALLOC[1])

    def test_cap_holds_a_limit_but_never_raises_one(self):
        limit = np.array([3000.0, 3000.0])
        capped = fresh(**NO_HYSTERESIS).decide(observation(0, limit, 400.0, backed=32.0 + 400.0))
        np.testing.assert_array_equal(capped.target_limit, limit)
        # Below the forecast's target the limit rises as it would without the cap.
        low = np.array([1000.0, 1000.0])
        capped = fresh(**NO_HYSTERESIS).decide(observation(0, low, 400.0, backed=32.0 + 400.0))
        plain = fresh(**NO_HYSTERESIS).decide(observation(0, low, 400.0))
        np.testing.assert_array_equal(capped.target_limit, plain.target_limit)
        self.assertTrue(np.all(plain.target_limit > low))

    def test_backed_for_the_wrong_number_of_vms_is_rejected(self):
        obs = observation(0, ALLOC, 400.0)
        obs.backed_mib = np.array([1.0, 2.0, 3.0])
        with self.assertRaises(ValueError):
            fresh().decide(obs)


class HysteresisTests(unittest.TestCase):
    def raw_targets(self, script, ticks):
        """The targets of the controller without hysteresis on the same inputs (with the limit at the allocation)."""
        reference = fresh(forecaster=Scripted(script), **NO_HYSTERESIS)
        return [reference.decide(observation(t, ALLOC, 400.0)).target_limit for t in range(ticks)]

    def test_lower_target_waits_two_ticks_then_lowers_to_the_streak_max(self):
        script = [[1500.0, 3000.0], [1000.0, 2000.0], [1200.0, 2500.0]]
        raw = self.raw_targets(script, 3)
        self.assertTrue(np.all(raw[0] > raw[1]))  # the first target of the streak is the highest
        strategy = fresh(forecaster=Scripted(script))
        first = strategy.decide(observation(0, ALLOC, 400.0))
        second = strategy.decide(observation(1, ALLOC, 400.0))
        np.testing.assert_array_equal(first.target_limit, ALLOC)
        np.testing.assert_array_equal(second.target_limit, ALLOC)
        self.assertTrue(first.reasons[0].startswith("wait 1/3: forecast low"), first.reasons[0])
        self.assertTrue(second.reasons[0].startswith("wait 2/3: forecast low"), second.reasons[0])
        third = strategy.decide(observation(2, ALLOC, 400.0))
        np.testing.assert_allclose(third.target_limit, np.maximum.reduce(raw))
        np.testing.assert_allclose(third.target_limit, raw[0])
        self.assertIn("forecast low for 3 ticks", third.reasons[0])
        self.assertTrue(third.reasons[0].startswith("reclaim"))
        self.assertEqual(strategy.get_state()["inflate_streak"], [0, 0])  # the streak starts over

    def test_deadband_holds_small_decreases_and_clears_the_streak(self):
        strategy = fresh(min_reclaim_mib=64.0)
        reference = fresh(**NO_HYSTERESIS)
        for t in range(6):
            raw = reference.decide(observation(t, ALLOC, 400.0)).target_limit
            limit = raw + 30.0  # less than 64 MiB above the target: not worth a balloon move
            decision = strategy.decide(observation(t, limit, 400.0))
            np.testing.assert_allclose(decision.target_limit, limit)
            self.assertTrue(decision.reasons[0].startswith("hold:"), decision.reasons[0])
            self.assertEqual(strategy.get_state()["inflate_streak"], [0, 0])
        # A real decrease now starts a fresh streak at 1.
        raw = reference.decide(observation(6, ALLOC, 400.0)).target_limit
        decision = strategy.decide(observation(6, raw + 500.0, 400.0))
        self.assertTrue(decision.reasons[0].startswith("wait 1/3"), decision.reasons[0])

    def test_increases_apply_at_once_and_clear_the_streak(self):
        strategy = fresh()
        reference = fresh(**NO_HYSTERESIS)
        for t in range(2):  # two ticks into a streak
            reference.decide(observation(t, ALLOC, 400.0))
            strategy.decide(observation(t, ALLOC, 400.0))
        self.assertEqual(strategy.get_state()["inflate_streak"], [2, 2])
        raw = reference.decide(observation(2, ALLOC, 400.0)).target_limit
        low = np.array([500.0, 500.0])  # the limit is far below what the forecast needs
        decision = strategy.decide(observation(2, low, 400.0))
        np.testing.assert_allclose(decision.target_limit, raw)
        self.assertTrue(decision.reasons[0].startswith("return"), decision.reasons[0])
        self.assertIn("forecast rose", decision.reasons[0])
        self.assertEqual(strategy.get_state()["inflate_streak"], [0, 0])

    def test_backoff_still_overrides(self):
        strategy = fresh(backoff_ticks=6)
        decision = strategy.decide(observation(0, [1000.0, 1000.0], 1200.0, squeezed=[True, True]))
        self.assertEqual(decision.reasons, [REASON_BACKOFF] * 2)
        self.assertTrue(np.all(decision.target_limit >= 1200.0 * 1.1 - 1e-6))
        self.assertEqual(strategy.get_state()["inflate_streak"], [0, 0])

    def test_dwell_of_one_and_no_deadband_matches_the_controller_before_hysteresis(self):
        class Before(MemoryOSStrategy):
            """The controller with the hysteresis step taken out."""

            def _hysteresis(self, raw, limit, critical):
                return raw, np.zeros(raw.shape[0], dtype=np.int64), raw < limit

        specs = make_fleet("web_mix", 8, 3)
        demand = demand_matrix(specs, 300, 3)
        host = HostConfig(capacity_mib=int(sum(s.allocated_mib for s in specs)))
        a = simulate(specs, demand, Before(**NO_HYSTERESIS), host, rng_seed=3)
        b = simulate(specs, demand, MemoryOSStrategy(**NO_HYSTERESIS), host, rng_seed=3)
        np.testing.assert_array_equal(a.limit_mib, b.limit_mib)
        c = simulate(specs, demand, MemoryOSStrategy(), host, rng_seed=3)
        self.assertFalse(np.array_equal(a.limit_mib, c.limit_mib))

    def test_retried_tick_does_not_count_twice(self):
        strategy = fresh()
        strategy.decide(observation(0, ALLOC, 400.0))
        first = strategy.decide(observation(1, ALLOC, 400.0))
        retry = strategy.decide(observation(1, ALLOC, 400.0))
        np.testing.assert_array_equal(first.target_limit, retry.target_limit)
        self.assertEqual(first.reasons, retry.reasons)
        self.assertEqual(strategy.get_state()["inflate_streak"], [2, 2])

    def test_invalid_parameters_are_rejected(self):
        nan = float("nan")
        for params in (
            {"inflate_dwell_ticks": 0},
            {"inflate_dwell_ticks": 2.5},
            {"inflate_dwell_ticks": nan},
            {"inflate_dwell_ticks": True},
            {"inflate_dwell_ticks": "3"},
            {"min_reclaim_mib": -1.0},
            {"min_reclaim_mib": nan},
            {"min_reclaim_mib": float("inf")},
            {"backed_overhead_mib": -1.0},
            {"backed_overhead_mib": nan},
        ):
            with self.subTest(**{k: repr(v) for k, v in params.items()}), self.assertRaises(ValueError):
                MemoryOSStrategy(**params)
        strategy = MemoryOSStrategy(inflate_dwell_ticks=4.0, min_reclaim_mib=0, backed_overhead_mib=0)
        self.assertEqual(strategy.inflate_dwell_ticks, 4)
        params = MemoryOSStrategy().params()
        self.assertEqual(
            (params["inflate_dwell_ticks"], params["min_reclaim_mib"], params["backed_overhead_mib"]), (3, 64.0, 32.0)
        )


class StreakStateTests(unittest.TestCase):
    def run_into_a_streak(self):
        strategy = fresh()
        reference = fresh(**NO_HYSTERESIS)
        limit = ALLOC.copy()
        for t in range(2):
            reference.decide(observation(t, ALLOC, 400.0))
            strategy.decide(observation(t, limit, 400.0))
        return strategy

    def test_round_trip_keeps_the_streaks(self):
        original = self.run_into_a_streak()
        state = json.loads(json.dumps(original.get_state(), allow_nan=False))
        self.assertEqual(state["version"], STATE_VERSION)
        self.assertEqual(state["inflate_streak"], [2, 2])
        self.assertEqual(len(state["inflate_streak_max"]), 2)
        self.assertTrue(all(isinstance(x, float) for x in state["inflate_streak_max"]))
        restored = fresh()
        self.assertTrue(restored.set_state(state))
        for t in range(2, 30):
            obs = observation(t, ALLOC if t < 10 else ALLOC / 2, 400.0 if t < 20 else 3000.0)
            a, b = original.decide(obs), restored.decide(obs)
            np.testing.assert_array_equal(a.target_limit, b.target_limit)
            self.assertEqual(a.reasons, b.reasons)
        # A VM with no streak is saved as None.
        idle = fresh()
        idle.decide(observation(0, ALLOC, 4000.0))
        self.assertIn(None, idle.get_state()["inflate_streak_max"])

    def test_state_saved_before_the_streak_existed_still_loads(self):
        original = self.run_into_a_streak()
        state = original.get_state()
        del state["inflate_streak"], state["inflate_streak_max"]
        restored = fresh()
        self.assertTrue(restored.set_state(state))
        self.assertEqual(restored.get_state()["inflate_streak"], [0, 0])
        self.assertEqual(restored.get_state()["inflate_streak_max"], [None, None])
        self.assertEqual(restored.miss_stats(), original.miss_stats())
        decision = restored.decide(observation(2, ALLOC, 400.0))
        self.assertTrue(decision.reasons[0].startswith("wait 1/3"), decision.reasons[0])

    def test_unreadable_streaks_restart_instead_of_rejecting_the_state(self):
        original = self.run_into_a_streak()
        base = original.get_state()
        for label, change in (
            ("wrong length", {"inflate_streak": [1, 2, 3]}),
            ("text", {"inflate_streak": ["x", 1]}),
            ("max not numbers", {"inflate_streak_max": ["x", None]}),
            ("max wrong length", {"inflate_streak_max": [1.0]}),
        ):
            with self.subTest(label):
                restored = fresh()
                self.assertTrue(restored.set_state({**base, **change}))
                self.assertEqual(restored.get_state()["inflate_streak"], [0, 0])
                self.assertEqual(restored.miss_stats(), original.miss_stats())


class Recorder(Strategy):
    """Static allocation that keeps every observation's backed_mib."""

    name = "static"

    def reset(self, specs, host):
        super().reset(specs, host)
        self.alloc = np.array([s.allocated_mib for s in specs], dtype=float)
        self.seen = []

    def decide(self, obs):
        self.seen.append(None if obs.backed_mib is None else np.array(obs.backed_mib))
        return Decision(target_limit=self.alloc.copy())


class LazyBackingTests(unittest.TestCase):
    def setUp(self):
        self.specs = make_fleet("ai_sandboxes", 6, 2)
        self.demand = demand_matrix(self.specs, 240, 2)
        self.host = HostConfig(capacity_mib=int(sum(s.allocated_mib for s in self.specs)))
        self.lazy = dataclasses.replace(self.host, lazy_backing=True)

    def test_static_backing_is_the_running_max_of_resident_memory(self):
        result = simulate(self.specs, self.demand, StaticAllocation(), self.lazy, rng_seed=2)
        np.testing.assert_allclose(result.vm_backed_mib, np.maximum.accumulate(result.resident_mib, axis=0))
        np.testing.assert_allclose(result.backed_mib, result.vm_backed_mib.sum(axis=1))
        row = summarize(result, capacity_mib=self.lazy.capacity_mib)
        self.assertAlmostEqual(row["peak_backed_mib"], float(result.backed_mib.max()))
        self.assertAlmostEqual(row["mean_backed_mib"], float(result.backed_mib.mean()))

    def test_lazy_backing_changes_nothing_else_for_static(self):
        off = simulate(self.specs, self.demand, StaticAllocation(), self.host, rng_seed=2)
        on = simulate(self.specs, self.demand, StaticAllocation(), self.lazy, rng_seed=2)
        for key in ("committed_mib", "used_mib", "reclaimed_mib", "host_pressure", "squeezed_count",
                    "limit_mib", "resident_mib", "latency_samples", "final_limits", "final_cache"):
            np.testing.assert_array_equal(getattr(off, key), getattr(on, key), key)
        self.assertEqual(
            (off.oom_kills, off.emergency_deflates, off.host_overflow_ticks),
            (on.oom_kills, on.emergency_deflates, on.host_overflow_ticks),
        )
        self.assertIsNone(off.backed_mib)
        self.assertIsNone(off.vm_backed_mib)
        row_off = summarize(off, capacity_mib=self.host.capacity_mib)
        row_on = summarize(on, capacity_mib=self.host.capacity_mib)
        self.assertIsNone(row_off["mean_backed_mib"])
        self.assertIsNone(row_off["peak_backed_mib"])
        self.assertEqual({k: v for k, v in row_off.items() if "backed" not in k},
                         {k: v for k, v in row_on.items() if "backed" not in k})
        json.dumps(row_on, allow_nan=False)

    def test_strategy_sees_backed_memory_plus_overhead(self):
        recorder = Recorder()
        result = simulate(self.specs, self.demand, recorder, self.lazy, rng_seed=2)
        seen = np.stack(recorder.seen)
        np.testing.assert_allclose(seen - self.lazy.backed_overhead_mib, result.vm_backed_mib)
        recorder = Recorder()
        simulate(self.specs, self.demand, recorder, self.host, rng_seed=2)
        self.assertTrue(all(x is None for x in recorder.seen))

    def test_without_vm_series_only_the_total_is_kept(self):
        result = simulate(self.specs, self.demand, StaticAllocation(), self.lazy, rng_seed=2, record_vm_series=False)
        self.assertEqual(result.backed_mib.shape, (240,))
        self.assertIsNone(result.vm_backed_mib)

    def test_memoryos_backs_less_than_static_and_never_squeezes_at_boot(self):
        static = simulate(self.specs, self.demand, StaticAllocation(), self.lazy, rng_seed=2)
        memoryos = simulate(self.specs, self.demand, MemoryOSStrategy(), self.lazy, rng_seed=2)
        self.assertLess(float(memoryos.backed_mib.mean()), float(static.backed_mib.mean()))
        self.assertEqual(int(memoryos.squeezed_count[:30].sum()), 0)
        # Backing never exceeds what the guest could see: its limit, or its demand
        # when it pulled memory back from the balloon to avoid an OOM kill.
        visible = np.maximum(memoryos.limit_mib, memoryos.demand_mib)
        self.assertTrue(np.all(memoryos.vm_backed_mib <= visible + 1e-6))


class ReversalTests(unittest.TestCase):
    def test_hysteresis_cuts_balloon_reversals_in_the_twin(self):
        specs = make_fleet("ai_sandboxes", 16, 5)
        demand = demand_matrix(specs, 720, 5)
        host = HostConfig(capacity_mib=int(sum(s.allocated_mib for s in specs)))

        def reversals(result):
            step = np.diff(result.limit_mib, axis=0)
            moves = np.where(np.abs(step) >= 1.0, np.sign(step), 0.0)
            count = 0
            for i in range(moves.shape[1]):
                signs = moves[:, i][moves[:, i] != 0]
                count += int(np.sum(signs[1:] != signs[:-1]))
            return count

        before = simulate(specs, demand, MemoryOSStrategy(**NO_HYSTERESIS), host, rng_seed=5)
        after = simulate(specs, demand, MemoryOSStrategy(), host, rng_seed=5)
        self.assertLess(reversals(after), 0.5 * reversals(before))
        self.assertEqual(after.oom_kills, 0)


if __name__ == "__main__":
    unittest.main()
