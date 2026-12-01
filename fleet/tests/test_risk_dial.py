import json
import math
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fleet.models import Host
from fleet.risk_dial import RISK_BUDGETS, RiskDialError, risk_dial

from .helpers import make_active_policy, make_twin, make_user


class RiskDialServiceTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.workspace = make_user("dial-owner")
        self.host = make_twin(self.workspace, vms=4)

    def test_rows_cover_every_budget_and_both_baselines(self):
        payload = risk_dial(self.host)
        memoryos = [r for r in payload["rows"] if r["kind"] == "memoryos"]
        baselines = {r["label"] for r in payload["rows"] if r["kind"] == "baseline"}
        self.assertEqual(sorted(r["risk_budget_pct"] for r in memoryos), sorted(b * 100 for b in RISK_BUDGETS))
        self.assertEqual(baselines, {"Reactive balloon", "Free page reporting"})
        for row in payload["rows"]:
            for value in row.values():
                if isinstance(value, float):
                    self.assertTrue(math.isfinite(value))
        json.dumps(payload, allow_nan=False)
        self.assertEqual(payload["meta"]["demand_source"], "twin")

    def test_marks_the_active_policy_budget(self):
        make_active_policy(self.workspace, host=self.host, user=self.user, risk_budget=0.02)
        rows = risk_dial(self.host)["rows"]
        current = [r for r in rows if r["current"]]
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]["risk_budget_pct"], 2.0)

    def test_results_are_cached(self):
        risk_dial(self.host)
        with mock.patch("fleet.risk_dial.run_comparison") as replay:
            risk_dial(self.host)
        replay.assert_not_called()

    def test_real_host_without_telemetry_is_refused(self):
        agent_host = Host.objects.create(
            workspace=self.workspace, name="real-1", total_memory_mib=65536, source=Host.Source.AGENT
        )
        agent_host.vms.create(vm_id="vm-1", workload="web", allocated_mib=2048)
        with self.assertRaises(RiskDialError):
            risk_dial(agent_host)


class RiskDialApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.workspace = make_user("dial-api")
        self.host = make_twin(self.workspace, vms=4)
        self.url = reverse("fleet_api:host_risk_dial", args=[self.host.pk])

    def test_anonymous_gets_401_json(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "authentication_required")

    def test_other_workspace_gets_404(self):
        intruder, _ = make_user("intruder")
        self.client.force_login(intruder)
        self.assertEqual(self.client.get(self.url).status_code, 404)

    def test_owner_gets_rows(self):
        self.client.force_login(self.user)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200)
        self.assertGreaterEqual(len(response.json()["rows"]), len(RISK_BUDGETS) + 2)

    def test_host_page_embeds_the_dial(self):
        self.client.force_login(self.user)
        response = self.client.get(self.host.get_absolute_url())
        self.assertContains(response, 'id="risk-dial"')
        self.assertContains(response, self.url)
