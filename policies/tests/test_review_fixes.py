"""Regression tests for review findings in the policies app."""

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fleet import twin_service
from fleet.models import Alert, ControllerDecision
from fleet.twin_service import advance_host
from policies import services
from policies.certification import GATE_LABELS, certify_policy, gate_rows
from policies.models import Policy
from policies.services import ActivationError, activate_policy

from .helpers import fake_certification, make_host, make_policy, make_user

User = get_user_model()


def in_force(host):
    """Both lookups must agree on what runs on a host."""
    first = services.active_policy_for(host)
    second = twin_service.active_policy_for(host)
    assert first == second, (first, second)
    return first


class PerHostActivationTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("alice")
        self.a = make_host(self.ws, name="host-a", seed=3)
        self.b = make_host(self.ws, name="host-b", seed=4)

    def test_workspace_wide_policy_does_not_reach_a_host_where_it_failed(self):
        wide = make_policy(self.ws, name="Wide")
        fake_certification(wide, self.a, passed=True)
        fake_certification(wide, self.b, passed=False)
        activate_policy(wide, self.a)
        self.assertEqual(in_force(self.a), wide)
        self.assertIsNone(in_force(self.b))
        summary = advance_host(self.b, 30)
        self.assertEqual(summary["strategy"], "static")
        self.assertFalse(ControllerDecision.objects.filter(vm__host=self.b, policy=wide).exists())

    def test_never_certified_host_stays_static_and_a_pass_there_brings_it_in(self):
        wide = make_policy(self.ws, name="Wide")
        fake_certification(wide, self.a, passed=True)
        activate_policy(wide, self.a)
        self.assertIsNone(in_force(self.b))
        fake_certification(wide, self.b, passed=True)
        self.assertEqual(in_force(self.b), wide)

    def test_a_newer_failing_run_withdraws_the_policy_from_that_host(self):
        wide = make_policy(self.ws, name="Wide")
        fake_certification(wide, self.a, passed=True)
        fake_certification(wide, self.b, passed=True)
        activate_policy(wide, self.a)
        self.assertEqual(in_force(self.b), wide)
        fake_certification(wide, self.b, passed=False)
        self.assertIsNone(in_force(self.b))
        self.assertEqual(in_force(self.a), wide)
        with self.assertRaises(ActivationError):
            activate_policy(wide, self.b)

    def test_workspace_activation_on_a_host_with_its_own_policy_is_reported_honestly(self):
        scoped = make_policy(self.ws, name="ScopedA", host=self.a)
        fake_certification(scoped, self.a)
        activate_policy(scoped, self.a)
        wide = make_policy(self.ws, name="Wide2")
        fake_certification(wide, self.a)
        self.client.force_login(self.user)
        response = self.client.post(reverse("policies:activate", args=[wide.pk]), {"host_id": self.a.pk}, follow=True)
        self.assertContains(response, "keeps its own policy ScopedA")
        self.assertNotContains(response, "Wide2 is now active on host-a.")
        alert = Alert.objects.filter(host=self.a, kind="policy").order_by("-pk").first()
        self.assertIn("keeps its own policy ScopedA", alert.message)
        self.assertEqual(in_force(self.a), scoped)
        self.assertIsNone(in_force(self.b))

    def test_policy_detail_marks_only_hosts_where_it_runs(self):
        wide = make_policy(self.ws, name="Wide")
        fake_certification(wide, self.a, passed=True)
        activate_policy(wide, self.a)
        self.client.force_login(self.user)
        response = self.client.get(wide.get_absolute_url())
        rows = {row["host"].name: row for row in response.context["host_rows"]}
        self.assertTrue(rows["host-a"]["active_here"])
        self.assertFalse(rows["host-b"]["active_here"])
        self.assertIsNone(rows["host-b"]["current"])


class HostDeletionTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("bob")
        self.a = make_host(self.ws, name="a", seed=3)
        self.b = make_host(self.ws, name="b", seed=4)

    def test_deleting_a_host_retires_its_scoped_policies(self):
        only_a = make_policy(self.ws, name="only-a", host=self.a, risk_budget=0.2, headroom_pct=0)
        fake_certification(only_a, self.a)
        activate_policy(only_a, self.a)
        draft = make_policy(self.ws, name="draft-a", host=self.a)
        self.assertIsNone(in_force(self.b))
        self.a.delete()
        only_a.refresh_from_db()
        draft.refresh_from_db()
        self.assertIsNone(only_a.host_id)
        self.assertEqual(only_a.status, Policy.Status.RETIRED)
        self.assertEqual(draft.status, Policy.Status.RETIRED)
        self.assertIsNone(in_force(self.b))
        self.assertEqual(advance_host(self.b, 5)["strategy"], "static")


class ActivateViewInputTests(TestCase):
    def setUp(self):
        self.user, self.ws = make_user("carol")
        self.host = make_host(self.ws)
        self.policy = make_policy(self.ws)
        self.client.force_login(self.user)

    def test_non_numeric_host_id_is_a_404(self):
        url = reverse("policies:activate", args=[self.policy.pk])
        for value in ("abc", "1.5", ""):
            self.assertEqual(self.client.post(url, {"host_id": value}).status_code, 404, value)


class GateLabelTests(TestCase):
    def test_every_gate_from_a_real_run_has_a_label(self):
        _user, ws = make_user("dave")
        host = make_host(ws)
        cert = certify_policy(make_policy(ws), host, replay_ticks=120)
        names = {gate["name"] for gate in cert.report["gates"]}
        self.assertIn("no_host_overflow", names)
        self.assertEqual(names - set(GATE_LABELS), set())
        for row in gate_rows(cert):
            self.assertNotIn("_", row["label"], row)
