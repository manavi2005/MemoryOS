import json
import math

from django.test import TestCase

from fleet.models import Alert, Host, MicroVM, VMSample
from policies.certification import CertificationError, certify_policy, recorded_demand
from policies.models import Certification, Policy
from policies.services import ActivationError, activate_policy, active_policy_for, adopt_default_policy

from .helpers import fake_certification, make_host, make_policy, make_user


class ActivationTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("alice")
        self.host = make_host(self.ws)

    def test_activation_requires_passing_certification(self):
        policy = make_policy(self.ws)
        with self.assertRaises(ActivationError):
            activate_policy(policy, self.host)
        fake_certification(policy, self.host, passed=False)
        with self.assertRaises(ActivationError):
            activate_policy(policy, self.host)
        fake_certification(policy, self.host, passed=True)
        activate_policy(policy, self.host)
        policy.refresh_from_db()
        self.assertEqual(policy.status, Policy.Status.ACTIVE)
        self.assertEqual(active_policy_for(self.host), policy)
        self.assertTrue(Alert.objects.filter(host=self.host, kind="policy", severity="info").exists())

    def test_edit_invalidates_certification(self):
        policy = make_policy(self.ws)
        fake_certification(policy, self.host, passed=True)
        policy.headroom_pct = 20
        policy.save()  # updated_at moves past the certification
        with self.assertRaises(ActivationError):
            activate_policy(policy, self.host)

    def test_activation_retires_previous_policy_with_same_scope(self):
        old = make_policy(self.ws, name="Old")
        fake_certification(old, self.host)
        activate_policy(old, self.host)
        new = make_policy(self.ws, name="New")
        fake_certification(new, self.host)
        activate_policy(new, self.host)
        old.refresh_from_db()
        new.refresh_from_db()
        self.assertEqual(old.status, Policy.Status.RETIRED)
        self.assertEqual(new.status, Policy.Status.ACTIVE)

    def test_host_scoped_policy_wins_and_scopes_do_not_retire_each_other(self):
        wide = make_policy(self.ws, name="Wide")
        fake_certification(wide, self.host)
        activate_policy(wide, self.host)
        scoped = make_policy(self.ws, name="Scoped", host=self.host)
        fake_certification(scoped, self.host)
        activate_policy(scoped, self.host)
        wide.refresh_from_db()
        self.assertEqual(wide.status, Policy.Status.ACTIVE)
        self.assertEqual(active_policy_for(self.host), scoped)

    def test_host_scoped_policy_cannot_activate_on_other_host(self):
        other = make_host(self.ws, name="fc-t2", seed=4)
        policy = make_policy(self.ws, host=self.host)
        fake_certification(policy, other)
        with self.assertRaises(ActivationError):
            activate_policy(policy, other)

    def test_activation_keeps_certification_fresh(self):
        policy = make_policy(self.ws)
        cert = fake_certification(policy, self.host)
        activate_policy(policy, self.host)
        policy.refresh_from_db()
        self.assertLess(policy.updated_at, cert.created_at)


class CertifyPolicyTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("bob")
        self.host = make_host(self.ws)

    def test_certify_simulated_host_saves_json_report(self):
        policy = make_policy(self.ws)
        cert = certify_policy(policy, self.host, user=self.user, replay_ticks=120)
        self.assertIsInstance(cert, Certification)
        self.assertIsNotNone(cert.pk)
        self.assertEqual(cert.replay_ticks, 120)
        self.assertEqual(set(cert.report["scenarios"]), {"recorded", "synchronized_burst", "drift"})
        text = json.dumps(cert.report, allow_nan=False)  # raises on NaN or numpy types
        self.assertIn("gates", text)
        self.assertEqual(cert.reasons, cert.report["reasons"])
        self.assertEqual(cert.report["recorded_source"], "twin")
        for value in (cert.reclaimed_mib, cert.squeeze_rate, cert.p99_inflation_pct):
            self.assertTrue(math.isfinite(value))
        policy.refresh_from_db()
        self.assertEqual(policy.status, "certified" if cert.passed else "rejected")
        self.assertGreater(cert.created_at, policy.updated_at)

    def test_agent_host_without_telemetry_raises(self):
        self.host.source = Host.Source.AGENT
        self.host.save()
        with self.assertRaisesMessage(CertificationError, "need 60 intervals, have 0"):
            certify_policy(make_policy(self.ws), self.host, replay_ticks=120)

    def test_recorded_demand_pivots_and_drops_incomplete_ticks(self):
        vms = list(MicroVM.objects.filter(host=self.host).order_by("sim_index"))
        for tick in range(5):
            for i, vm in enumerate(vms):
                if tick == 2 and i == 0:
                    continue  # missing sample: tick 2 is dropped
                VMSample.objects.create(vm=vm, tick=tick, demand_mib=100 + tick * 10 + i, limit_mib=1000, resident_mib=100)
        matrix = recorded_demand(self.host, vms, replay_ticks=10)
        self.assertEqual(matrix.shape, (4, len(vms)))
        self.assertEqual(matrix[0, 1], 101)
        self.assertEqual(matrix[2, 0], 130)

    def test_adopt_default_policy_never_raises(self):
        empty = Host.objects.create(workspace=self.ws, name="empty", total_memory_mib=8192, scenario="web_mix")
        policy = adopt_default_policy(self.ws, self.user, [empty])
        self.assertEqual(policy.name, "Balanced default")
        self.assertIsNone(policy.host)
        self.assertAlmostEqual(policy.risk_budget, 0.02)
        self.assertEqual(policy.compiled_by, "form")
