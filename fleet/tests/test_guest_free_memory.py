"""Guest free memory (MemAvailable from Firecracker balloon statistics): ingest, the squeeze guard, and the pages."""

import json
import math
from io import StringIO

from django.core.cache import cache
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from engine.memoryos_strategy import DEFAULT_MIN_GUEST_FREE_MIB, MemoryOSStrategy
from fleet.models import AgentKey, ControllerDecision, HostSample, MicroVM, VMSample
from fleet.twin_service import (
    MAX_MIB,
    SQUEEZE_FREE_MIB,
    TwinError,
    controller_step_from_ingest,
    validate_ingest_payload,
)

from .helpers import make_active_policy, make_twin, make_user
from .test_backing_and_reboots import CaptureDecide, agent_host, body, vm_row

# Guest MemTotal sits this far under the allocation on Firecracker (Runs C and D).
GUEST_TOTAL_GAP_MIB = 41


# A limit below the 4096 MiB allocation that vm_row uses: the balloon holds memory.
BALLOONED = 3072


class FloorTests(SimpleTestCase):
    def test_squeeze_floor_matches_the_engine_default(self):
        self.assertEqual(SQUEEZE_FREE_MIB, 128)
        self.assertIsInstance(SQUEEZE_FREE_MIB, int)
        self.assertEqual(SQUEEZE_FREE_MIB, DEFAULT_MIN_GUEST_FREE_MIB)
        self.assertEqual(SQUEEZE_FREE_MIB, MemoryOSStrategy().min_guest_free_mib)


class AvailableValidationTests(SimpleTestCase):
    def check(self, **extra):
        return validate_ingest_payload(body(vm_row("vm-a", **extra)))[1][0]

    def test_optional_and_range_checked(self):
        self.assertIsNone(self.check()["available_mib"])
        self.assertIsNone(self.check(available_mib=None)["available_mib"])
        self.assertEqual(self.check(available_mib=0)["available_mib"], 0)
        self.assertEqual(self.check(available_mib=128)["available_mib"], 128)
        self.assertEqual(self.check(available_mib=MAX_MIB)["available_mib"], 4194304)
        for bad in ("40", -1, MAX_MIB + 1, True, False, 1.5, float("nan"), float("inf"), [40], {"mib": 40}):
            with self.assertRaises(TwinError, msg=repr(bad)) as ctx:
                self.check(available_mib=bad)
            self.assertIn("available_mib", ctx.exception.message)
            self.assertIn("vm-a", ctx.exception.message)


class AvailableIngestApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("free-agent")
        self.host = agent_host(self.ws)
        _key, self.raw = AgentKey.issue(self.host, user=self.user)

    def post(self, payload):
        return self.client.post(reverse("fleet_api:ingest"), data=json.dumps(payload),
                                content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_wrong_types_are_a_400_like_other_fields(self):
        for bad in ("512", -5, MAX_MIB + 1, True, 12.5, [1]):
            response = self.post(body(vm_row("vm-a", available_mib=bad)))
            self.assertEqual(response.status_code, 400, bad)
            self.assertEqual(response.json()["error"], "invalid_payload")
            self.assertIn("available_mib", response.json()["detail"])
        self.assertFalse(MicroVM.objects.filter(host=self.host).exists())

    def test_old_agent_payload_still_accepted(self):
        response = self.post(body(vm_row("vm-a"), vm_row("vm-b", demand=400)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["targets"]), 2)
        stored = set(VMSample.objects.filter(vm__host=self.host).values_list("available_mib", flat=True))
        self.assertEqual(stored, {None})

    def test_available_is_stored(self):
        response = self.post(body(vm_row("vm-a", available_mib=2900), vm_row("vm-b", available_mib=None),
                                  vm_row("vm-c", available_mib=0)))
        self.assertEqual(response.status_code, 200)
        stored = dict(VMSample.objects.filter(vm__host=self.host).values_list("vm__vm_id", "available_mib"))
        self.assertEqual(stored, {"vm-a": 2900, "vm-b": None, "vm-c": 0})


class SqueezeGuardTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("squeeze-guard")
        self.host = agent_host(self.ws)

    def squeezed_by_vm(self, tick):
        return dict(VMSample.objects.filter(vm__host=self.host, tick=tick).values_list("vm__vm_id", "squeezed"))

    def test_squeezed_below_the_floor_and_not_at_it(self):
        out = controller_step_from_ingest(self.host, body(*[
            vm_row(f"vm-{free}", limit_mib=BALLOONED, available_mib=free) for free in (127, 40, 0, 128, 129, 3000)
        ]))
        self.assertEqual(self.squeezed_by_vm(out["tick"]), {
            "vm-127": True, "vm-40": True, "vm-0": True, "vm-128": False, "vm-129": False, "vm-3000": False,
        })
        self.assertEqual(HostSample.objects.get(host=self.host, tick=out["tick"]).squeezed_vms, 3)

    def test_free_memory_decides_where_it_is_reported(self):
        # Demand above the limit, but the guest still has 500 MiB free: not squeezed. Demand far under the
        # limit (the Firecracker case: MemTotal is under the allocation), but 40 MiB free: squeezed.
        out = controller_step_from_ingest(self.host, body(
            vm_row("vm-roomy", demand=3000, limit_mib=2048, available_mib=500),
            vm_row("vm-starved", demand=100, limit_mib=BALLOONED, available_mib=40),
        ))
        self.assertEqual(self.squeezed_by_vm(out["tick"]), {"vm-roomy": False, "vm-starved": True})

    def test_guest_at_its_full_allocation_is_not_squeezed(self):
        # Short of memory with no balloon taking any: the guest's own use, not a squeeze. The engine's
        # floor still covers it, and no back-off is logged.
        make_active_policy(self.ws, user=self.user)
        capture = CaptureDecide()
        with capture.patch():
            out = controller_step_from_ingest(self.host, body(
                vm_row("vm-full", available_mib=40),
                vm_row("vm-ballooned", limit_mib=BALLOONED, available_mib=40),
                vm_row("vm-full-old-rule", demand=4200),
            ))
        tick = out["tick"]
        self.assertEqual(self.squeezed_by_vm(tick), {"vm-full": False, "vm-ballooned": True, "vm-full-old-rule": True})
        self.assertEqual(HostSample.objects.get(host=self.host, tick=tick).squeezed_vms, 2)
        obs = capture.observations[-1]
        self.assertEqual(obs.squeezed.tolist(), [False, True, True])
        self.assertEqual(obs.shortfall_mib.tolist(), [0.0, 88.0, 104.0])
        targets = {t["vm_id"]: t for t in out["targets"]}
        self.assertEqual(targets["vm-full"]["limit_mib"], 4096)
        self.assertNotEqual(targets["vm-full"]["action"], "backoff")
        self.assertEqual(targets["vm-ballooned"]["action"], "backoff")
        self.assertFalse(ControllerDecision.objects.filter(vm__vm_id="vm-full", action="backoff").exists())

    def test_old_rule_when_free_memory_is_absent(self):
        out = controller_step_from_ingest(self.host, body(
            vm_row("vm-over", demand=2100, limit_mib=2048),
            vm_row("vm-edge", demand=2049, limit_mib=2048, available_mib=None),
            vm_row("vm-under", demand=900, limit_mib=2048),
        ))
        self.assertEqual(self.squeezed_by_vm(out["tick"]), {"vm-over": True, "vm-edge": False, "vm-under": False})
        self.assertEqual(HostSample.objects.get(host=self.host, tick=out["tick"]).squeezed_vms, 1)

    def test_squeeze_and_shortfall_reach_the_strategy(self):
        make_active_policy(self.ws, user=self.user)
        capture = CaptureDecide()
        with capture.patch():
            controller_step_from_ingest(self.host, body(
                vm_row("vm-a", limit_mib=BALLOONED, available_mib=40),
                vm_row("vm-b", limit_mib=BALLOONED, available_mib=0),
                vm_row("vm-c", limit_mib=BALLOONED, available_mib=128),
                vm_row("vm-d", demand=2100, limit_mib=2048), vm_row("vm-e", demand=900),
            ))
        obs = capture.observations[-1]
        self.assertEqual(obs.squeezed.tolist(), [True, True, False, True, False])
        self.assertEqual(obs.shortfall_mib.tolist(), [88.0, 128.0, 0.0, 52.0, 0.0])


class AvailableReachesStrategyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("free-reader")
        self.host = agent_host(self.ws)
        make_active_policy(self.ws, user=self.user)

    def test_observation_carries_available_with_nan_where_unknown(self):
        capture = CaptureDecide()
        with capture.patch():
            controller_step_from_ingest(
                self.host, body(vm_row("vm-a", available_mib=2900), vm_row("vm-b"), vm_row("vm-c", available_mib=None),
                                vm_row("vm-d", available_mib=0))
            )
        available = capture.observations[-1].available_mib.tolist()
        self.assertEqual(available[0], 2900.0)
        self.assertTrue(math.isnan(available[1]))
        self.assertTrue(math.isnan(available[2]))
        self.assertEqual(available[3], 0.0)


class SqueezeStartsBackoffTests(TestCase):
    """End to end through the ingest service, with an active certified policy, the agent applying each target."""

    ALLOCATED = 4096
    WORKING_SET = 600

    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("backoff-e2e")
        self.host = agent_host(self.ws)
        make_active_policy(self.ws, user=self.user)  # certified on this host
        self.limits = {"vm-free": self.ALLOCATED, "vm-old": self.ALLOCATED}

    def report(self, free_vm_available=None):
        """
        One report. Both guests run the same workload; vm-free's agent reports MemAvailable and vm-old's does
        not. As on Firecracker, the working set is MemTotal (allocation minus 41 MiB, less the balloon) minus
        MemAvailable, so it stays under the limit even when the guest runs out of memory.
        """
        rows = []
        for vm_id, limit in self.limits.items():
            healthy = limit - GUEST_TOTAL_GAP_MIB - self.WORKING_SET
            available = healthy if free_vm_available is None else free_vm_available
            row = vm_row(vm_id, demand=limit - GUEST_TOTAL_GAP_MIB - available, allocated=self.ALLOCATED,
                         limit_mib=limit)
            if vm_id == "vm-free":
                row["available_mib"] = available
            rows.append(row)
        self.host.refresh_from_db()
        out = controller_step_from_ingest(self.host, body(*rows))
        targets = {t["vm_id"]: t for t in out["targets"]}
        before = dict(self.limits)
        for vm_id, target in targets.items():
            self.limits[vm_id] = target["limit_mib"]  # the agent sets the balloon to the target
        return out["tick"], targets, before

    def backoff_until(self):
        self.host.refresh_from_db()
        saved = self.host.controller_state
        return dict(zip(saved["vm_ids"], saved["state"]["backoff_until"]))

    def test_squeeze_starts_the_backoff_on_the_next_decision(self):
        backoff_ticks = MemoryOSStrategy().backoff_ticks
        self.assertGreater(backoff_ticks, 1)
        for _ in range(12):
            tick, targets, _before = self.report()
            self.assertEqual({t["action"] for t in targets.values()} & {"backoff"}, set())
            self.assertTrue(all(until <= tick for until in self.backoff_until().values()))
        # The controller has been reclaiming from both quiet guests.
        self.assertLess(self.limits["vm-free"], self.ALLOCATED)
        self.assertEqual(self.limits["vm-free"], self.limits["vm-old"])

        # The guest suddenly runs short: 40 MiB available.
        tick, targets, before = self.report(free_vm_available=40)
        free = targets["vm-free"]
        self.assertTrue(VMSample.objects.get(vm__vm_id="vm-free", tick=tick).squeezed)
        self.assertFalse(VMSample.objects.get(vm__vm_id="vm-old", tick=tick).squeezed)  # the old rule misses it
        self.assertEqual(HostSample.objects.get(host=self.host, tick=tick).squeezed_vms, 1)
        self.assertEqual(free["action"], "backoff")
        self.assertGreaterEqual(free["limit_mib"], before["vm-free"] + (SQUEEZE_FREE_MIB - 40))
        self.assertTrue(ControllerDecision.objects.filter(vm__vm_id="vm-free", tick=tick, action="backoff").exists())
        until = self.backoff_until()
        self.assertEqual(until["vm-free"], tick + backoff_ticks)
        self.assertLessEqual(until["vm-old"], tick)

        # The guest recovers, but the limit does not fall again until the back-off is over.
        for _ in range(backoff_ticks - 1):
            _tick, targets, before = self.report()
            self.assertEqual(targets["vm-free"]["action"], "backoff")
            self.assertGreaterEqual(targets["vm-free"]["limit_mib"], before["vm-free"])


class GuestFreePageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("free-viewer")
        self.client.force_login(self.user)
        self.host = agent_host(self.ws)

    def test_host_page_shows_guest_free_column(self):
        controller_step_from_ingest(
            self.host, body(vm_row("vm-a", available_mib=2900), vm_row("vm-b", available_mib=40), vm_row("vm-c"))
        )
        response = self.client.get(self.host.get_absolute_url())
        self.assertContains(response, ">Guest free</th>")
        self.assertContains(response, '<td class="num ">2900 MiB</td>', html=True)
        self.assertContains(response, '<td class="num text-warn">40 MiB</td>', html=True)
        vms = {vm.vm_id: vm for vm in response.context["vms"]}
        self.assertIsNone(vms["vm-c"].available_mib)
        self.assertFalse(vms["vm-a"].low_free)
        self.assertTrue(vms["vm-b"].low_free)

    def test_vm_page_shows_guest_free_kpi(self):
        out = controller_step_from_ingest(self.host, body(vm_row("vm-a", available_mib=40)))
        response = self.client.get(MicroVM.objects.get(host=self.host, vm_id="vm-a").get_absolute_url())
        self.assertContains(response, "Guest free memory")
        self.assertContains(response, f"MemAvailable the guest reported at tick {out['tick']}.")
        self.assertContains(response, f"Below {SQUEEZE_FREE_MIB} MiB the controller counts the VM as squeezed")
        self.assertEqual(response.context["available_mib"], 40)
        self.assertTrue(response.context["available_low"])

        self.host.refresh_from_db()
        controller_step_from_ingest(self.host, body(vm_row("vm-a", available_mib=SQUEEZE_FREE_MIB)))
        response = self.client.get(MicroVM.objects.get(host=self.host, vm_id="vm-a").get_absolute_url())
        self.assertEqual(response.context["available_mib"], SQUEEZE_FREE_MIB)
        self.assertFalse(response.context["available_low"])

    def test_hidden_without_free_memory(self):
        controller_step_from_ingest(self.host, body(vm_row("vm-a")))
        response = self.client.get(self.host.get_absolute_url())
        self.assertNotContains(response, ">Guest free</th>")
        response = self.client.get(MicroVM.objects.get(host=self.host).get_absolute_url())
        self.assertNotContains(response, "Guest free memory")
        twin = make_twin(self.ws)
        self.assertNotContains(self.client.get(twin.get_absolute_url()), ">Guest free</th>")


class MigrationTests(TestCase):
    def test_models_have_no_missing_migrations(self):
        out = StringIO()
        try:
            call_command("makemigrations", "--check", "--dry-run", stdout=out, stderr=StringIO())
        except SystemExit:
            self.fail("Model changes have no migration:\n" + out.getvalue())
