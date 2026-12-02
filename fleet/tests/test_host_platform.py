"""Host.platform: what a host runs, as its agent reports it in host.platform."""

import json

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fleet.models import AgentKey, Host, MicroVM, VMSample
from fleet.twin_service import TwinError, validate_ingest_payload

from .helpers import make_active_policy, make_user


def container_row(vm_id, allocated=768, demand=300, limit=768, current=420, available=468):
    """One container as the agent's container backend reports it."""
    return {
        "vm_id": vm_id, "workload": "web", "allocated_mib": allocated, "demand_mib": demand, "limit_mib": limit,
        "resident_mib": current, "available_mib": available, "major_faults": 0, "backed_mib": current,
        "instance_id": "0123456789ab:2026-12-02T14:00:00.000000000Z",
    }


class PlatformValidationTests(TestCase):
    def host_part(self, **host):
        return validate_ingest_payload({"host": host, "vms": [container_row("ct-web")]})[0]

    def test_platform_is_optional(self):
        self.assertIsNone(self.host_part(psi_some_avg10=0.1)["platform"])
        self.assertIsNone(self.host_part(platform=None)["platform"])

    def test_known_platforms_are_kept(self):
        for name in ("firecracker", "containers", "simulated"):
            self.assertEqual(self.host_part(platform=name)["platform"], name)

    def test_unknown_platform_name_is_ignored_not_rejected(self):
        # A newer agent with a platform this Console does not know must still be served.
        self.assertIsNone(self.host_part(platform="cloud-hypervisor")["platform"])

    def test_platform_that_is_not_a_string_is_rejected(self):
        for bad in (1, True, ["containers"], {"name": "containers"}):
            with self.assertRaises(TwinError, msg=repr(bad)) as ctx:
                self.host_part(platform=bad)
            self.assertIn("host.platform", ctx.exception.message)


class PlatformIngestTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("ct-owner")
        self.host = Host.objects.create(
            workspace=self.ws, name="ct-a-managed", total_memory_mib=7923, source=Host.Source.AGENT
        )
        _key, self.raw = AgentKey.issue(self.host, user=self.user)
        self.url = reverse("fleet_api:ingest")

    def post(self, host, rows):
        return self.client.post(
            self.url, data=json.dumps({"host": host, "vms": rows}), content_type="application/json",
            HTTP_AUTHORIZATION=f"Bearer {self.raw}",
        )

    def test_new_hosts_default_to_firecracker(self):
        self.assertEqual(self.host.platform, Host.Platform.FIRECRACKER)

    def test_containers_platform_is_stored_with_vms_and_samples(self):
        make_active_policy(self.ws, host=self.host)
        rows = [container_row("ct-web"), container_row("ct-batch", allocated=1024, limit=1024)]
        response = self.post({"used_mib": 3100, "psi_some_avg10": 0.0, "platform": "containers"}, rows)
        self.assertEqual(response.status_code, 200, response.content)
        self.host.refresh_from_db()
        self.assertEqual(self.host.platform, "containers")
        self.assertEqual(self.host.get_platform_display(), "Containers (cgroup v2)")
        self.assertEqual(MicroVM.objects.filter(host=self.host).count(), 2)
        sample = VMSample.objects.get(vm__vm_id="ct-web", tick=0)
        self.assertEqual((sample.demand_mib, sample.resident_mib, sample.backed_mib), (300, 420, 420))
        self.assertEqual(sample.available_mib, 468)
        self.assertEqual({t["vm_id"] for t in response.json()["targets"]}, {"ct-web", "ct-batch"})

    def test_a_report_without_platform_leaves_the_stored_value(self):
        self.post({"psi_some_avg10": 0.0, "platform": "containers"}, [container_row("ct-web")])
        response = self.post({"psi_some_avg10": 0.0}, [container_row("ct-web")])
        self.assertEqual(response.status_code, 200)
        self.host.refresh_from_db()
        self.assertEqual(self.host.platform, "containers")

    def test_unknown_platform_leaves_the_stored_value_and_the_report_is_served(self):
        response = self.post({"psi_some_avg10": 0.0, "platform": "libvirt"}, [container_row("ct-web")])
        self.assertEqual(response.status_code, 200)
        self.host.refresh_from_db()
        self.assertEqual(self.host.platform, Host.Platform.FIRECRACKER)

    def test_platform_that_is_not_a_string_is_a_400(self):
        response = self.post({"psi_some_avg10": 0.0, "platform": 7}, [container_row("ct-web")])
        self.assertEqual(response.status_code, 400)
        self.host.refresh_from_db()
        self.assertEqual(self.host.platform, Host.Platform.FIRECRACKER)
