from django.test import TestCase

from fleet.models import Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample
from fleet.twin_service import TwinError, active_policy_for, advance_host, controller_step_from_ingest

from .helpers import make_active_policy, make_twin, make_user


class AdvanceHostTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("alice")
        self.host = make_twin(self.ws)

    def test_static_advance_writes_samples(self):
        summary = advance_host(self.host, 12, user=self.user)
        self.assertEqual(summary["strategy"], "static")
        self.assertEqual(summary["ticks"], 12)
        self.host.refresh_from_db()
        self.assertEqual(self.host.sim_tick, 12)
        self.assertEqual(HostSample.objects.filter(host=self.host).count(), 12)
        self.assertEqual(VMSample.objects.filter(vm__host=self.host).count(), 48)
        self.assertEqual(self.host.controller_state["strategy"], "static")
        for vm in self.host.vms.all():
            self.assertEqual(vm.current_limit_mib, vm.allocated_mib)

    def test_memoryos_reclaims_and_resumes(self):
        policy = make_active_policy(self.ws, user=self.user)
        self.assertEqual(active_policy_for(self.host), policy)
        first = advance_host(self.host, 40)
        self.assertEqual(first["strategy"], "memoryos")
        self.host.refresh_from_db()
        self.assertEqual(self.host.controller_state["policy_id"], policy.pk)
        self.assertTrue(ControllerDecision.objects.filter(vm__host=self.host, policy=policy).exists())
        self.assertGreater(first["reclaimed_gib_now"], 0)
        second = advance_host(self.host, 10)
        self.assertEqual(second["ticks"], 10)
        self.host.refresh_from_db()
        self.assertEqual(self.host.sim_tick, 50)
        for vm in MicroVM.objects.filter(host=self.host):
            self.assertLessEqual(vm.current_limit_mib, vm.allocated_mib)
            self.assertGreaterEqual(vm.current_limit_mib, vm.min_mib)

    def test_host_policy_beats_workspace_policy(self):
        make_active_policy(self.ws, name="Fleet wide")
        own = make_active_policy(self.ws, host=self.host, name="Host only")
        self.assertEqual(active_policy_for(self.host), own)

    def test_bad_ticks_rejected(self):
        with self.assertRaises(TwinError):
            advance_host(self.host, 0)
        with self.assertRaises(TwinError):
            advance_host(self.host, 100000)

    def test_agent_host_cannot_advance(self):
        host = Host.objects.create(workspace=self.ws, name="real", total_memory_mib=65536, source=Host.Source.AGENT)
        with self.assertRaises(TwinError):
            advance_host(host, 10)


class IngestStepTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("bob")
        self.host = Host.objects.create(workspace=self.ws, name="real", total_memory_mib=65536, source=Host.Source.AGENT)

    def payload(self, demand=1000):
        return {
            "host": {"used_mib": 4000, "psi_some_avg10": 0.5},
            "vms": [
                {"vm_id": "vm-0001", "workload": "web", "allocated_mib": 4096, "demand_mib": demand,
                 "limit_mib": 4096, "resident_mib": demand + 100, "major_faults": 0},
                {"vm_id": "vm-0002", "workload": "mystery", "allocated_mib": 2048, "demand_mib": 300,
                 "limit_mib": 2048, "resident_mib": 400},
            ],
        }

    def test_no_policy_holds_and_registers(self):
        out = controller_step_from_ingest(self.host, self.payload())
        self.assertEqual(out["tick"], 0)
        self.assertEqual({t["action"] for t in out["targets"]}, {"hold"})
        self.assertEqual(MicroVM.objects.filter(host=self.host).count(), 2)
        self.assertEqual(MicroVM.objects.get(vm_id="vm-0002").workload, "web")
        self.assertEqual(HostSample.objects.filter(host=self.host).count(), 1)

    def test_policy_produces_targets(self):
        make_active_policy(self.ws, user=self.user)
        for i in range(5):
            out = controller_step_from_ingest(self.host, self.payload(1000 + i))
        self.assertEqual(out["tick"], 4)
        self.assertEqual(len(out["targets"]), 2)
        for target in out["targets"]:
            self.assertIn(target["action"], {"inflate", "deflate", "hold", "backoff"})
            self.assertIsInstance(target["limit_mib"], int)
        self.host.refresh_from_db()
        self.assertEqual(self.host.sim_tick, 5)

    def test_invalid_payload(self):
        for bad in [[], {"vms": []}, {"vms": [{"vm_id": "x"}]},
                    {"vms": [{"vm_id": "a b", "allocated_mib": 10, "demand_mib": 1}]},
                    {"vms": [{"vm_id": "a", "allocated_mib": -1, "demand_mib": 1}]},
                    {"vms": [{"vm_id": "a", "allocated_mib": True, "demand_mib": 1}]}]:
            with self.assertRaises(TwinError):
                controller_step_from_ingest(self.host, bad)


class AlertCreationTests(TestCase):
    def test_squeeze_alerts_when_policy_is_tight(self):
        user, ws = make_user("carol")
        host = make_twin(ws, vms=6, scenario="ai_sandboxes", seed=5)
        make_active_policy(ws, risk_budget=0.2, headroom_pct=0)
        advance_host(host, 120)
        for alert in Alert.objects.filter(host=host, kind=Alert.Kind.SQUEEZE):
            self.assertIn("intervals", alert.message)
            if alert.vm_id:
                self.assertEqual(alert.severity, Alert.Severity.WARNING)
                self.assertIn("over the 20% risk budget", alert.message)
            else:
                self.assertEqual(alert.severity, Alert.Severity.INFO)
                self.assertIn("within the 20% risk budget", alert.message)

    def test_squeezes_within_the_budget_are_one_note_per_host(self):
        user, ws = make_user("dave")
        host = make_twin(ws, vms=8, scenario="ai_sandboxes", seed=5)
        make_active_policy(ws, risk_budget=0.2, headroom_pct=0)
        advance_host(host, 360)
        per_vm = Alert.objects.filter(host=host, kind=Alert.Kind.SQUEEZE, vm__isnull=False)
        notes = Alert.objects.filter(host=host, kind=Alert.Kind.SQUEEZE, vm__isnull=True)
        self.assertLessEqual(notes.count(), 1)
        for alert in per_vm:
            count = int(alert.message.split(" ran short of memory in ")[1].split(" of ")[0])
            self.assertGreater(count, 0.2 * 360)
