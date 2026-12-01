"""Host memory backing (Firecracker RSS) and guest reboot detection on the ingest path."""

import json
import math
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from engine.memoryos_strategy import REASON_UNBACKED, MemoryOSStrategy
from fleet.models import AgentKey, ControllerDecision, Host, MicroVM, VMSample
from fleet.twin_service import (
    MAX_MIB,
    REASON_GUEST_REBOOTED,
    TwinError,
    _keep_absent_vms,
    controller_step_from_ingest,
    remap_strategy_state,
    validate_ingest_payload,
)

from .helpers import make_active_policy, make_twin, make_user


def agent_host(workspace, name="fc-host"):
    return Host.objects.create(workspace=workspace, name=name, total_memory_mib=262144, source=Host.Source.AGENT)


def vm_row(vm_id, demand=900, allocated=4096, **extra):
    row = {"vm_id": vm_id, "workload": "web", "allocated_mib": allocated, "demand_mib": demand,
           "limit_mib": allocated, "resident_mib": demand}
    row.update(extra)
    return row


def body(*rows, psi=0.5):
    return {"host": {"psi_some_avg10": psi}, "vms": list(rows)}


class CaptureDecide:
    """Wrap MemoryOSStrategy.decide and keep every Observation it was given."""

    def __init__(self):
        self.observations = []
        self._real = MemoryOSStrategy.decide

    def __call__(self, strategy, obs):
        self.observations.append(obs)
        return self._real(strategy, obs)

    def patch(self):
        return mock.patch.object(MemoryOSStrategy, "decide", autospec=True, side_effect=self)


class NewFieldValidationTests(TestCase):
    def check(self, **extra):
        return validate_ingest_payload(body(vm_row("vm-a", **extra)))[1][0]

    def test_backed_mib_is_optional_and_range_checked(self):
        self.assertIsNone(self.check()["backed_mib"])
        self.assertIsNone(self.check(backed_mib=None)["backed_mib"])
        self.assertEqual(self.check(backed_mib=0)["backed_mib"], 0)
        self.assertEqual(self.check(backed_mib=1536)["backed_mib"], 1536)
        self.assertEqual(self.check(backed_mib=MAX_MIB)["backed_mib"], 4194304)
        for bad in ("1536", -1, MAX_MIB + 1, True, 1.5, float("nan"), [512], {"mib": 1}):
            with self.assertRaises(TwinError, msg=repr(bad)) as ctx:
                self.check(backed_mib=bad)
            self.assertIn("backed_mib", ctx.exception.message)

    def test_instance_id_is_optional_and_checked(self):
        self.assertIsNone(self.check()["instance_id"])
        self.assertIsNone(self.check(instance_id=None)["instance_id"])
        self.assertEqual(self.check(instance_id="4242:1234567")["instance_id"], "4242:1234567")
        self.assertEqual(self.check(instance_id="x" * 64)["instance_id"], "x" * 64)
        for bad in ("", "x" * 65, "12\n34", "12\x0034", 4242, True, ["4242"]):
            with self.assertRaises(TwinError, msg=repr(bad)) as ctx:
                self.check(instance_id=bad)
            self.assertIn("instance_id", ctx.exception.message)


class IngestApiNewFieldTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("fc-agent")
        self.host = agent_host(self.ws)
        _key, self.raw = AgentKey.issue(self.host, user=self.user)

    def post(self, payload):
        return self.client.post(reverse("fleet_api:ingest"), data=json.dumps(payload),
                                content_type="application/json", HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_wrong_types_are_a_400_like_other_fields(self):
        for extra in ({"backed_mib": "512"}, {"backed_mib": -5}, {"instance_id": 99}, {"instance_id": ""}):
            response = self.post(body(vm_row("vm-a", **extra)))
            self.assertEqual(response.status_code, 400, extra)
            self.assertEqual(response.json()["error"], "invalid_payload")
        self.assertFalse(MicroVM.objects.filter(host=self.host).exists())

    def test_old_agent_payload_still_accepted(self):
        response = self.post(body(vm_row("vm-a"), vm_row("vm-b", demand=400)))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.json()["targets"]), 2)
        self.assertEqual(set(VMSample.objects.filter(vm__host=self.host).values_list("backed_mib", flat=True)), {None})
        self.assertEqual(set(MicroVM.objects.filter(host=self.host).values_list("instance_id", flat=True)), {""})

    def test_backed_mib_and_instance_id_are_stored(self):
        response = self.post(body(vm_row("vm-a", backed_mib=1234, instance_id="101:5000"),
                                  vm_row("vm-b", backed_mib=None, instance_id=None)))
        self.assertEqual(response.status_code, 200)
        samples = dict(VMSample.objects.filter(vm__host=self.host).values_list("vm__vm_id", "backed_mib"))
        self.assertEqual(samples, {"vm-a": 1234, "vm-b": None})
        self.assertEqual(MicroVM.objects.get(host=self.host, vm_id="vm-a").instance_id, "101:5000")
        self.assertEqual(MicroVM.objects.get(host=self.host, vm_id="vm-b").instance_id, "")


class RebootDetectionTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("rebooter")
        self.host = agent_host(self.ws)

    def step(self, *rows):
        self.host.refresh_from_db()
        return controller_step_from_ingest(self.host, body(*rows))

    def warm_up(self, ticks=40, b_instance="200:7000"):
        for i in range(ticks):
            self.step(vm_row("vm-a", demand=900 + (i % 5) * 40, instance_id="100:5000"),
                      vm_row("vm-b", demand=2000 + (i % 5) * 40, instance_id=b_instance))

    def checks_by_vm(self):
        self.host.refresh_from_db()
        state = self.host.controller_state
        return dict(zip(state["vm_ids"], state["state"]["conformal"]["checks"]))

    def test_first_instance_id_and_missing_ones_do_not_reset(self):
        self.step(vm_row("vm-a"))  # an old agent registered the VM without an instance id
        self.step(vm_row("vm-a", instance_id="100:5000"))  # the upgraded agent sends one: not a reboot
        self.step(vm_row("vm-a"))  # a report that could not read it: not a reboot either
        vm = MicroVM.objects.get(host=self.host, vm_id="vm-a")
        self.assertEqual(vm.instance_id, "100:5000")
        self.assertEqual(vm.history_start_tick, 0)
        self.assertFalse(ControllerDecision.objects.filter(reason=REASON_GUEST_REBOOTED).exists())

    def test_reboot_resets_history_and_state_for_that_vm_only(self):
        make_active_policy(self.ws, user=self.user)
        self.warm_up()
        before = self.checks_by_vm()
        self.assertGreater(min(before.values()), 30)

        capture = CaptureDecide()
        with capture.patch():
            out = self.step(vm_row("vm-a", demand=950, instance_id="100:5000"),
                            vm_row("vm-b", demand=300, instance_id="201:9000"))  # same name, new Firecracker process
        reboot_tick = out["tick"]
        vm_a = MicroVM.objects.get(host=self.host, vm_id="vm-a")
        vm_b = MicroVM.objects.get(host=self.host, vm_id="vm-b")
        self.assertEqual(vm_b.history_start_tick, reboot_tick)
        self.assertEqual(vm_b.instance_id, "201:9000")
        self.assertEqual(vm_a.history_start_tick, 0)

        # The controller saw no history from the old guest: every row is the new guest's first reading.
        history = capture.observations[-1].history
        self.assertEqual(set(history[:, 1].tolist()), {300.0})
        self.assertGreater(len(set(history[:, 0].tolist())), 1)  # vm-a keeps its varied history

        # vm-b's calibration starts again; vm-a's carries on.
        after = self.checks_by_vm()
        self.assertEqual(after["vm-b"], 0)
        self.assertGreaterEqual(after["vm-a"], before["vm-a"])

        logged = ControllerDecision.objects.filter(reason=REASON_GUEST_REBOOTED)
        self.assertEqual([(d.vm.vm_id, d.tick, d.action) for d in logged], [("vm-b", reboot_tick, "hold")])

        # The next report keeps the reset: history holds only post-reboot samples for vm-b.
        capture = CaptureDecide()
        with capture.patch():
            self.step(vm_row("vm-a", demand=950, instance_id="100:5000"),
                      vm_row("vm-b", demand=320, instance_id="201:9000"))
        history = capture.observations[-1].history
        self.assertEqual(set(history[:, 1].tolist()), {300.0, 320.0})
        self.assertEqual(ControllerDecision.objects.filter(reason=REASON_GUEST_REBOOTED).count(), 1)

    def test_reboot_while_no_policy_is_active_still_resets_state(self):
        from policies.models import Policy

        policy = make_active_policy(self.ws, user=self.user)
        self.warm_up()
        before = self.checks_by_vm()
        Policy.objects.filter(pk=policy.pk).update(status=Policy.Status.RETIRED)
        self.step(vm_row("vm-a", instance_id="100:5000"), vm_row("vm-b", instance_id="201:9000"))  # static
        self.step(vm_row("vm-a", instance_id="100:5000"), vm_row("vm-b", instance_id="201:9000"))
        Policy.objects.filter(pk=policy.pk).update(status=Policy.Status.ACTIVE)
        self.step(vm_row("vm-a", instance_id="100:5000"), vm_row("vm-b", instance_id="201:9000"))
        after = self.checks_by_vm()
        self.assertEqual(after["vm-b"], 0)
        self.assertGreaterEqual(after["vm-a"], before["vm-a"])
        # Once the state has seen the new guest, its calibration carries on as usual.
        for _ in range(6):
            self.step(vm_row("vm-a", instance_id="100:5000"), vm_row("vm-b", instance_id="201:9000"))
        self.assertGreater(self.checks_by_vm()["vm-b"], 0)

    def test_reboot_shows_on_the_vm_page(self):
        self.warm_up(ticks=3)
        self.step(vm_row("vm-a", instance_id="100:5000"), vm_row("vm-b", instance_id="999:1"))
        self.client.force_login(self.user)
        vm_b = MicroVM.objects.get(host=self.host, vm_id="vm-b")
        response = self.client.get(vm_b.get_absolute_url())
        self.assertContains(response, f"The guest rebooted at tick {vm_b.history_start_tick}.")
        self.assertContains(response, REASON_GUEST_REBOOTED)
        response = self.client.get(MicroVM.objects.get(host=self.host, vm_id="vm-a").get_absolute_url())
        self.assertNotContains(response, "The guest rebooted")


class BackedReachesStrategyTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("backer")
        self.host = agent_host(self.ws)
        make_active_policy(self.ws, user=self.user)

    def test_observation_carries_backed_mib_with_nan_where_unknown(self):
        capture = CaptureDecide()
        with capture.patch():
            controller_step_from_ingest(
                self.host, body(vm_row("vm-a", backed_mib=1500), vm_row("vm-b"), vm_row("vm-c", backed_mib=None))
            )
        backed = capture.observations[-1].backed_mib.tolist()
        self.assertEqual(backed[0], 1500.0)
        self.assertTrue(math.isnan(backed[1]))
        self.assertTrue(math.isnan(backed[2]))

    def test_unbacked_memory_is_not_reclaimed(self):
        # Two identical quiet guests. The host backs only what vm-lazy touched (its working set plus VMM
        # overhead), so a balloon over the rest would free nothing; vm-full is fully backed.
        seen = {"vm-lazy": [], "vm-full": []}
        for _ in range(20):
            self.host.refresh_from_db()
            out = controller_step_from_ingest(
                self.host,
                body(vm_row("vm-lazy", demand=600, backed_mib=630), vm_row("vm-full", demand=600, backed_mib=4096)),
            )
            for target in out["targets"]:
                seen[target["vm_id"]].append(target)
        # The fully backed guest is reclaimed (after the dwell); the lazily backed one is held by the cap.
        self.assertTrue(any(t["action"] == "inflate" and t["limit_mib"] < 4096 for t in seen["vm-full"]))
        self.assertEqual({(t["action"], t["limit_mib"]) for t in seen["vm-lazy"]}, {("hold", 4096)})
        for target in seen["vm-lazy"]:
            self.assertTrue(target["reason"].startswith(REASON_UNBACKED), target["reason"])
            self.assertIn("630 MiB", target["reason"])
        self.assertFalse(ControllerDecision.objects.filter(vm__vm_id="vm-lazy").exists())
        self.assertTrue(ControllerDecision.objects.filter(vm__vm_id="vm-full", action="inflate").exists())


class RemapNewPerVmKeysTests(TestCase):
    def state(self, n, streak=True):
        out = {
            "version": 1,
            "n": n,
            "conformal": {"n": n, "alpha": 0.02, "alpha_t": [0.02] * n, "scores": [[0.1]] * n,
                          "scale": [1.0] * n, "misses": [1] * n, "checks": [10 + i for i in range(n)]},
            "pending": [{"tick": 5, "point": [100.0 + i for i in range(n)], "upper": [200.0 + i for i in range(n)]}],
            "recent": [{"tick": 5, "estimate": [90.0 + i for i in range(n)]}],
            "backoff_until": [7 + i for i in range(n)],
        }
        if streak:
            out["inflate_streak"] = [i + 1 for i in range(n)]
            out["inflate_streak_max"] = [1000.0 + i for i in range(n)]
        return out

    def test_carries_streak_keys_by_vm_id(self):
        out = remap_strategy_state(self.state(2), ["a", "b"], ["b", "new", "a"])
        self.assertEqual(out["inflate_streak"], [2, 0, 1])
        self.assertEqual(out["inflate_streak_max"], [1001.0, None, 1000.0])
        self.assertEqual(out["backoff_until"], [8, 0, 7])

    def test_states_without_streak_keys_still_remap(self):
        out = remap_strategy_state(self.state(2, streak=False), ["a", "b"], ["b", "a"])
        self.assertIsNotNone(out)
        self.assertNotIn("inflate_streak", out)
        self.assertEqual(out["conformal"]["checks"], [11, 10])

    def test_fresh_vm_starts_from_defaults(self):
        out = remap_strategy_state(self.state(2), ["a", "b"], ["a", "b"], fresh={"b"})
        self.assertEqual(out["conformal"]["checks"], [10, 0])
        self.assertEqual(out["conformal"]["scores"], [[0.1], []])
        self.assertEqual(out["pending"][0]["upper"], [200.0, None])
        self.assertEqual(out["recent"][0]["estimate"], [90.0, None])
        self.assertEqual(out["backoff_until"], [7, 0])
        self.assertEqual(out["inflate_streak"], [1, 0])
        self.assertEqual(out["inflate_streak_max"], [1000.0, None])

    def test_absent_vms_keep_their_streak(self):
        current = remap_strategy_state(self.state(2), ["a", "b"], ["a"])
        current["inflate_streak"] = [9]
        ids, merged = _keep_absent_vms(current, ["a"], self.state(2), ["a", "b"], ["b"])
        self.assertEqual(ids, ["a", "b"])
        self.assertEqual(merged["inflate_streak"], [9, 2])
        self.assertEqual(merged["inflate_streak_max"], [1000.0, 1001.0])
        # Mixed old and new saved states merge without failing.
        ids, merged = _keep_absent_vms(current, ["a"], self.state(2, streak=False), ["a", "b"], ["b"])
        self.assertEqual(ids, ["a", "b"])
        self.assertEqual(merged["inflate_streak"], [9, 0])


class BackedKpiPageTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("kpi-viewer")
        self.client.force_login(self.user)
        self.host = agent_host(self.ws)

    def test_host_page_shows_backing_kpi_and_column(self):
        controller_step_from_ingest(self.host, body(vm_row("vm-a", backed_mib=1024), vm_row("vm-b", backed_mib=2048),
                                                    vm_row("vm-c")))
        response = self.client.get(self.host.get_absolute_url())
        self.assertContains(response, "Host memory backing VMs")
        self.assertContains(response, "Firecracker process RSS: what the host really spends on these VMs.")
        self.assertEqual(response.context["backed_gib"], 3.0)
        self.assertContains(response, "Reported for 2 of 3 VMs.")
        # Allocation not backed: (4096 - 1024) + (4096 - 2048) MiB = 5 GiB.
        self.assertEqual(response.context["unbacked_gib"], 5.0)
        self.assertContains(response, ">Backed</th>")
        self.assertContains(response, '<td class="num">1024 MiB</td>', html=True)

        vm_a = MicroVM.objects.get(host=self.host, vm_id="vm-a")
        response = self.client.get(vm_a.get_absolute_url())
        self.assertContains(response, "Backed by host")
        self.assertEqual(response.context["backed_mib"], 1024)

    def test_latest_backed_value_is_used(self):
        controller_step_from_ingest(self.host, body(vm_row("vm-a", backed_mib=1024)))
        self.host.refresh_from_db()
        controller_step_from_ingest(self.host, body(vm_row("vm-a", backed_mib=3072)))
        response = self.client.get(self.host.get_absolute_url())
        self.assertEqual(response.context["backed_gib"], 3.0)

    def test_hidden_without_backing_data(self):
        controller_step_from_ingest(self.host, body(vm_row("vm-a")))
        response = self.client.get(self.host.get_absolute_url())
        self.assertNotContains(response, "Host memory backing VMs")
        self.assertNotContains(response, ">Backed</th>")
        response = self.client.get(MicroVM.objects.get(host=self.host).get_absolute_url())
        self.assertNotContains(response, "Backed by host")
        twin = make_twin(self.ws)
        self.assertNotContains(self.client.get(twin.get_absolute_url()), "Host memory backing VMs")
