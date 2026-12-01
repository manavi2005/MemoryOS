"""Adversarial tests for the MemoryOS host agent, written by an independent reviewer.

They target the riskiest paths: hostile or malformed Console answers, configs that
look valid but are not, the fail-safe on a balloon that has not caught up with its
target, every VM bursting at once, and the invariants of the local clamp.
Standard library only. From the repository root:
    python -m unittest discover -s agent/tests -t . -v
"""

import json
import os
import random
import unittest

from .test_agent import (
    KEY,
    LOGGER,
    MIB,
    FakeConsole,
    LiveModeBase,
    closed_port_url,
    fc_stats,
    ma,
    make_config,
)


def base_raw(**extra):
    raw = {
        "console_url": "https://memoryos.example.com",
        "host_name": "fc-a1",
        "vms": [{"vm_id": "vm-0001", "api_socket": "/run/fc.sock", "allocated_mib": 4096, "workload": "web"}],
    }
    raw.update(extra)
    return raw


class StubConsole:
    """A Console stand-in that returns a fixed answer or raises a fixed error."""

    def __init__(self, answer=None, error=None):
        self.answer = answer
        self.error = error
        self.payloads = []

    def post_ingest(self, payload):
        self.payloads.append(payload)
        if self.error is not None:
            raise self.error
        return self.answer


class StubFleet:
    """One or more VMs with fixed balloon statistics, recording every resize."""

    def __init__(self, stats_by_vm, host_available_mib=40_000):
        self.stats_by_vm = stats_by_vm
        self.host_available_mib = host_available_mib
        self.resizes = []

    def begin_interval(self):
        pass

    def read_host(self):
        return ma.HostReading(total_mib=65_536, available_mib=self.host_available_mib, psi_some_avg10=0.1)

    def read_vm(self, vm):
        return dict(self.stats_by_vm[vm["vm_id"]]), False

    def set_balloon(self, vm, amount_mib):
        self.resizes.append((vm["vm_id"], amount_mib))


def sim_config(vms=None):
    vms = vms or [{"vm_id": "vm-0001", "allocated_mib": 4096, "workload": "web"}]
    return make_config("http://127.0.0.1:9", vms, simulate=True)


# --------------------------------------------------------------------------
# Config that looks valid but is not
# --------------------------------------------------------------------------


class HostileConfigTests(unittest.TestCase):
    def test_names_with_a_trailing_newline_are_rejected(self):
        # "$" in a Python regex also matches before a final newline. A host_name
        # with one would go into the User-Agent header and crash every request.
        for raw in (
            base_raw(host_name="fc-a1\n"),
            base_raw(vms=[{"vm_id": "vm-0001\n", "api_socket": "/s", "allocated_mib": 4096, "workload": "web"}]),
        ):
            with self.assertRaises(ma.ConfigError, msg=repr(raw)):
                ma.validate_config(raw)

    def test_failsafe_false_is_rejected_not_silently_enabled(self):
        # "failsafe": false reads like "off"; it must not quietly mean "on with defaults".
        for value in (False, 0, "", []):
            with self.assertRaises(ma.ConfigError, msg=repr(value)):
                ma.validate_config(base_raw(failsafe=value))
        with self.assertRaises(ma.ConfigError):
            ma.validate_config(base_raw(simulate=False))
        self.assertFalse(ma.validate_config(base_raw(failsafe={"enabled": False}))["failsafe"]["enabled"])

    def test_huge_numbers_are_a_config_error_not_a_crash(self):
        huge = 10**400
        cases = [
            base_raw(interval_seconds=huge),
            base_raw(request_timeout_seconds=-huge),
            base_raw(failsafe={"after_seconds": huge}),
            base_raw(vms=[{"vm_id": "v", "api_socket": "/s", "allocated_mib": huge, "workload": "web"}]),
        ]
        for raw in cases:
            with self.assertRaises(ma.ConfigError):
                ma.validate_config(raw)


# --------------------------------------------------------------------------
# A hostile or broken Console must never crash the agent
# --------------------------------------------------------------------------


class HostileConsoleTests(unittest.TestCase):
    PAYLOAD = {"host": {"used_mib": 1, "psi_some_avg10": 0.0}, "vms": []}

    def client_for(self, responder):
        console = FakeConsole(responder)
        self.addCleanup(console.close)
        return console, ma.ConsoleClient(console.url, KEY, timeout=5)

    def test_deeply_nested_json_is_unavailable_not_a_crash(self):
        deep = b"[" * 20_000  # far deeper than the recursion limit
        for status, expected in ((200, ma.ConsoleUnavailable), (500, ma.ConsoleUnavailable), (401, ma.AuthError)):
            _, client = self.client_for(lambda p, s=status: (s, {}, deep))
            with self.assertRaises(expected, msg=status):
                client.post_ingest(self.PAYLOAD)

    def test_huge_integer_limits_do_not_crash_the_loop(self):
        stats = {"vm-0001": fc_stats(4096, available_mib=3000, free_mib=2500)}
        targets = [
            {"vm_id": "vm-0001", "limit_mib": -(10**400), "action": "inflate", "reason": "hostile"},
        ]
        fleet = StubFleet(stats)
        agent = ma.Agent(sim_config(), StubConsole({"tick": 1, "targets": targets}), fleet, jitter_fraction=0)
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual(report.status, "ok")
        # A limit of minus infinity still only moves the balloon one clamped step.
        self.assertEqual(fleet.resizes, [("vm-0001", ma.MAX_INFLATE_STEP_MIB)])

        fleet = StubFleet(stats)
        targets = [{"vm_id": "vm-0001", "limit_mib": 10**400, "action": "deflate", "reason": "hostile"}]
        agent = ma.Agent(sim_config(), StubConsole({"tick": 2, "targets": targets}), fleet, jitter_fraction=0)
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual((report.status, report.unchanged), ("ok", 1))  # balloon already empty
        self.assertEqual(fleet.resizes, [])

    def test_a_huge_bad_limit_is_not_copied_into_the_log(self):
        stats = {"vm-0001": fc_stats(4096, available_mib=3000, free_mib=2500)}
        targets = [{"vm_id": "vm-0001", "limit_mib": "x" * 100_000}]
        agent = ma.Agent(sim_config(), StubConsole({"tick": 1, "targets": targets}), StubFleet(stats))
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertLess(max(len(line) for line in logs.output), 1_000)

    def test_terminal_escapes_in_reasons_never_reach_the_log(self):
        stats = {"vm-0001": fc_stats(4096, available_mib=3000, free_mib=2500)}
        reason = "fine \x1b[2J\x1b[31mFAKE ALERT\x1b[0m ‮evil\x00"
        targets = [{"vm_id": "vm-0001", "limit_mib": 3072, "action": "inflate\x1b[8m", "reason": reason}]
        fleet = StubFleet(stats)
        agent = ma.Agent(sim_config(), StubConsole({"tick": 1, "targets": targets}), fleet)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertEqual(fleet.resizes, [("vm-0001", 1024)])
        output = "\n".join(logs.output)
        for bad in ("\x1b", "‮", "\x00"):
            self.assertNotIn(bad, output)
        self.assertIn("FAKE ALERT", output)  # the text is kept, only the control characters go

    def test_key_echoed_back_by_the_console_is_redacted(self):
        # A misconfigured Console or proxy that echoes the Authorization header
        # in an error must not get the key written to the journal.
        echo = {"error": "invalid_key", "detail": f"rejected Authorization: Bearer {KEY}"}
        console = FakeConsole(lambda p: (401, {}, echo))
        self.addCleanup(console.close)
        config = make_config(console.url, [{"vm_id": "vm-0001", "allocated_mib": 4096, "workload": "web"}], simulate=True)
        agent = ma.Agent(config, ma.ConsoleClient(console.url, KEY), ma.SimulatedFleet(config["vms"]))
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            code = agent.run(max_iterations=3)
        self.assertEqual(code, ma.EXIT_AUTH)
        output = "\n".join(logs.output)
        self.assertNotIn(KEY, output)
        self.assertIn("[redacted]", output)

    def test_short_retry_after_never_speeds_up_posting(self):
        answers = [(429, {"Retry-After": "1"}, {"error": "rate_limited", "retry_after": 1})]
        console = FakeConsole(lambda p: answers[0])
        self.addCleanup(console.close)
        config = make_config(console.url, [{"vm_id": "vm-0001", "allocated_mib": 4096, "workload": "web"}], simulate=True)
        sleeps = []
        agent = ma.Agent(
            config, ma.ConsoleClient(console.url, KEY), ma.SimulatedFleet(config["vms"]),
            sleep=sleeps.append, jitter_fraction=0,
        )
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run(max_iterations=3)
        self.assertEqual(sleeps, [10.0, 10.0])


# --------------------------------------------------------------------------
# The fail-safe on balloons that have not caught up
# --------------------------------------------------------------------------


class FailsafeEdgeTests(unittest.TestCase):
    def run_quiet_console(self, stats_by_vm, vms, host_available_mib=40_000):
        now = [0.0]
        fleet = StubFleet(stats_by_vm, host_available_mib=host_available_mib)
        config = sim_config(vms)
        agent = ma.Agent(
            config, StubConsole(error=ma.ConsoleUnavailable("down")), fleet,
            clock=lambda: now[0], jitter_fraction=0,
        )
        now[0] = 3600.0
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            report = agent.run_once()
        return report, fleet, "\n".join(logs.output)

    def test_failsafe_stops_a_balloon_that_is_still_inflating(self):
        # The balloon was asked for 2048 MiB but holds only 512 so far, and the
        # guest is starving. "Deflating" the target to 1792 would keep inflating it.
        stats = {"vm-0001": fc_stats(3584, available_mib=40, free_mib=10, target_mib=2048, actual_mib=512)}
        report, fleet, _ = self.run_quiet_console(stats, None)
        self.assertEqual(report.failsafe_deflated, 1)
        ((vm_id, amount),) = fleet.resizes
        self.assertLessEqual(amount, 512 - 256)
        self.assertEqual(amount, 256)

    def test_failsafe_never_raises_a_balloon_and_skips_guests_that_are_fine(self):
        vms = [
            {"vm_id": f"vm-{i}", "allocated_mib": 4096, "workload": "web"} for i in range(4)
        ]
        stats = {
            "vm-0": fc_stats(3072, available_mib=10, free_mib=5, target_mib=1024, actual_mib=1024),
            "vm-1": fc_stats(4096, available_mib=50, free_mib=5, target_mib=900, actual_mib=0),
            "vm-2": fc_stats(3072, available_mib=2000, free_mib=1000, target_mib=1024, actual_mib=1024),
            "vm-3": fc_stats(4096, available_mib=20, free_mib=5, target_mib=0, actual_mib=0),
        }
        report, fleet, _ = self.run_quiet_console(stats, vms)
        resized = dict(fleet.resizes)
        self.assertEqual(resized, {"vm-0": 768, "vm-1": 0})
        for vm_id, amount in fleet.resizes:
            self.assertLessEqual(amount, stats[vm_id]["actual_mib"])
            self.assertLessEqual(amount, stats[vm_id]["target_mib"])
        self.assertEqual(report.failsafe_deflated, 2)

    def test_failsafe_without_host_room_still_stops_inflation(self):
        # The host is below its reserve, so no memory may go back to guests, but
        # stopping a balloon that has not inflated yet costs the host nothing.
        vms = [{"vm_id": f"vm-{i}", "allocated_mib": 4096, "workload": "web"} for i in range(2)]
        stats = {
            "vm-0": fc_stats(3072, available_mib=10, free_mib=5, target_mib=1024, actual_mib=1024),
            "vm-1": fc_stats(4096, available_mib=50, free_mib=5, target_mib=900, actual_mib=0),
        }
        report, fleet, output = self.run_quiet_console(stats, vms, host_available_mib=500)
        self.assertEqual(fleet.resizes, [("vm-1", 0)])
        self.assertEqual(output.count("to spare"), 1)


# --------------------------------------------------------------------------
# Every VM bursting, every VM idle, one VM, none readable
# --------------------------------------------------------------------------


class FleetExtremesTests(LiveModeBase):
    def test_all_vms_bursting_deflate_fully_in_one_step(self):
        fakes = {}
        vms = []
        for i, (allocated, balloon) in enumerate(((4096, 3000), (8192, 7000), (2048, 1792))):
            vm_id = f"vm-{i:04d}"
            stats = fc_stats(allocated - balloon, available_mib=5, free_mib=1, target_mib=balloon, actual_mib=balloon)
            fakes[vm_id] = self.start_vm(vm_id, stats)
            vms.append(self.vm(vm_id, allocated=allocated))
        self.console.limits = {vm["vm_id"]: vm["allocated_mib"] for vm in vms}
        agent = self.make_agent(vms)
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual((report.status, report.changed, report.clamped), ("ok", 3, 0))
        for vm_id, fake in fakes.items():
            self.assertEqual(fake.patches, [{"amount_mib": 0}], vm_id)

    def test_all_vms_idle_never_go_below_the_floor_or_step(self):
        vms = [self.vm(f"vm-{i:04d}", allocated=a) for i, a in enumerate((4096, 512, 300))]
        fakes = {
            vm["vm_id"]: self.start_vm(vm["vm_id"], fc_stats(vm["allocated_mib"], available_mib=200, free_mib=100))
            for vm in vms
        }
        self.console.limits = {vm["vm_id"]: 0 for vm in vms}
        agent = self.make_agent(vms)
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual(report.status, "ok")
        expected = {"vm-0000": 1024, "vm-0001": 256, "vm-0002": 44}
        for vm_id, fake in fakes.items():
            self.assertEqual(fake.patches, [{"amount_mib": expected[vm_id]}], vm_id)

    def test_no_vm_readable_posts_nothing_and_changes_nothing(self):
        # The Console rejects an empty "vms" list with HTTP 400, so nothing is sent.
        vms = [self.vm("vm-0001"), self.vm("vm-0002")]  # no sockets at all
        self.console.limits = {"vm-0001": 1024, "vm-0002": 1024}
        agent = self.make_agent(vms)
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual((report.status, report.vms_read, report.changed), ("nothing_to_post", 0, 0))
        self.assertEqual(self.console.requests, [])
        self.assertEqual(agent.moved_vms(), [])

    def test_garbage_balloon_statistics_skip_only_that_vm(self):
        good = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        bad = self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        bad.stats["total_memory"] = 10**400  # parses as a Python int, too big for a float or a u64
        self.console.limits = {"vm-0001": 3072, "vm-0002": 3072}
        agent = self.make_agent([self.vm("vm-0001"), self.vm("vm-0002")])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.status, report.vms_read, report.changed), ("ok", 1, 1))
        self.assertEqual(good.patches, [{"amount_mib": 1024}])
        self.assertEqual(bad.patches, [])
        self.assertFalse(any("unexpected error" in line for line in logs.output))


# --------------------------------------------------------------------------
# The clamp, swept over seeded random inputs
# --------------------------------------------------------------------------


class ClampPropertyTests(unittest.TestCase):
    def test_clamp_invariants_hold_for_random_inputs(self):
        rng = random.Random(20261130)
        for _ in range(20_000):
            allocated = rng.choice([1, 64, 256, 300, 1024, 4096, 65_536, rng.randint(1, 1 << 20)])
            min_limit = rng.randint(0, allocated)
            target = rng.randint(0, allocated)
            actual = rng.randint(0, allocated)
            limit = rng.choice([
                rng.uniform(-2 * allocated, 2 * allocated),
                rng.randint(-(10**30), 10**30),
                float(rng.randint(0, allocated)),
                0,
                allocated,
            ])
            amount, note = ma.plan_balloon_amount(allocated, limit, target, actual, min_limit_mib=min_limit)
            requested = allocated - int(round(limit))
            self.assertIsInstance(amount, int)
            self.assertGreaterEqual(amount, 0)
            self.assertGreaterEqual(allocated - amount, min_limit)  # the guest keeps its floor
            self.assertLessEqual(amount, min(target, actual) + ma.MAX_INFLATE_STEP_MIB)
            if 0 <= requested:
                self.assertLessEqual(amount, requested)  # deflation is never slowed
            if 0 <= requested <= min(allocated - min_limit, min(target, actual) + ma.MAX_INFLATE_STEP_MIB):
                self.assertEqual((amount, note), (requested, ""))


if __name__ == "__main__":
    unittest.main()
