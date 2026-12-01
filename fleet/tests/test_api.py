import json

from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from fleet.models import AgentKey, Host, HostSample
from fleet.twin_service import advance_host

from .helpers import make_twin, make_user


class ChartApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("api-owner")
        self.host = make_twin(self.ws)
        advance_host(self.host, 20)
        self.vm = self.host.vms.first()
        _u, other_ws = make_user("api-other")
        self.other_host = make_twin(other_ws, name="other")
        self.other_vm = self.other_host.vms.first()

    def test_anonymous_gets_401_json(self):
        for url in [reverse("fleet_api:fleet_summary"), reverse("fleet_api:host_timeseries", args=[self.host.pk]),
                    reverse("fleet_api:vm_timeseries", args=[self.vm.pk])]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 401, url)
            self.assertEqual(response.json()["error"], "authentication_required")

    def test_fleet_summary_shape(self):
        self.client.force_login(self.user)
        data = self.client.get(reverse("fleet_api:fleet_summary")).json()
        self.assertEqual(len(data["rows"]), 20)
        self.assertEqual(set(data["rows"][0]), {"minute", "host", "reclaimed_gib", "used_gib", "committed_gib"})
        self.assertIn("meta", data)

    def test_host_timeseries_shape(self):
        self.client.force_login(self.user)
        data = self.client.get(reverse("fleet_api:host_timeseries", args=[self.host.pk]), {"last": 10}).json()
        self.assertEqual(len(data["rows"]), 30)
        self.assertEqual({r["series"] for r in data["rows"]}, {"Allocated", "Committed limits", "Used by guests"})
        self.assertIsInstance(data["meta"]["squeezed"], list)
        bad = self.client.get(reverse("fleet_api:host_timeseries", args=[self.host.pk]), {"last": "abc"})
        self.assertEqual(bad.status_code, 200)

    def test_vm_timeseries_shape(self):
        self.client.force_login(self.user)
        data = self.client.get(reverse("fleet_api:vm_timeseries", args=[self.vm.pk])).json()
        self.assertGreaterEqual(len(data["rows"]), 40)
        self.assertTrue({"Working set", "Limit"} <= {r["series"] for r in data["rows"]})
        self.assertIn("squeezed", data["meta"])

    def test_other_workspace_404_json(self):
        self.client.force_login(self.user)
        for url in [reverse("fleet_api:host_timeseries", args=[self.other_host.pk]),
                    reverse("fleet_api:vm_timeseries", args=[self.other_vm.pk])]:
            response = self.client.get(url)
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["error"], "not_found")


class PublicStatsTests(TestCase):
    def setUp(self):
        cache.clear()

    def test_public_aggregates_only(self):
        _u, ws = make_user("pub")
        make_twin(ws, name="secret-host-name")
        response = self.client.get(reverse("fleet_api:public_stats"))
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["hosts"], 1)
        self.assertEqual(data["vms"], 4)
        self.assertNotIn("secret-host-name", response.content.decode())
        self.assertIn("generated_at", data)

    @override_settings(MEMORYOS_PUBLIC_API_RATE_LIMIT=(2, 60))
    def test_public_rate_limited(self):
        url = reverse("fleet_api:public_stats")
        self.client.get(url)
        self.client.get(url)
        self.assertEqual(self.client.get(url).status_code, 429)


class IngestApiTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("agent-owner")
        self.host = Host.objects.create(workspace=self.ws, name="real", total_memory_mib=65536, source=Host.Source.AGENT)
        _key, self.raw = AgentKey.issue(self.host, user=self.user)
        self.url = reverse("fleet_api:ingest")
        self.body = {"host": {"used_mib": 3000, "psi_some_avg10": 0.1},
                     "vms": [{"vm_id": "vm-0001", "workload": "web", "allocated_mib": 2048, "demand_mib": 700,
                              "limit_mib": 2048, "resident_mib": 800, "major_faults": 0}]}

    def post(self, body, key=None, **extra):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {key or self.raw}"}
        headers.update(extra)
        return self.client.post(self.url, data=body if isinstance(body, str) else json.dumps(body),
                                content_type="application/json", **headers)

    def test_ingest_ok(self):
        response = self.post(self.body)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(data["tick"], 0)
        self.assertEqual(data["targets"][0]["vm_id"], "vm-0001")
        self.assertEqual(HostSample.objects.filter(host=self.host).count(), 1)

    def test_bad_key_401(self):
        response = self.post(self.body, key="mos_nottherightkeyatall")
        self.assertEqual(response.status_code, 401)
        self.assertEqual(self.client.post(self.url, data="{}", content_type="application/json").status_code, 401)

    def test_revoked_key_401(self):
        AgentKey.objects.update(revoked=True)
        self.assertEqual(self.post(self.body).status_code, 401)

    def test_invalid_payload_400(self):
        self.assertEqual(self.post("not json").status_code, 400)
        response = self.post({"vms": "nope"})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_payload")

    def test_too_large_400(self):
        response = self.post("x" * (512 * 1024 + 10))
        self.assertEqual(response.status_code, 400)

    def test_get_405(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)

    @override_settings(MEMORYOS_INGEST_RATE_LIMIT=(1, 60))
    def test_rate_limited_429(self):
        self.assertEqual(self.post(self.body).status_code, 200)
        self.assertEqual(self.post(self.body).status_code, 429)
