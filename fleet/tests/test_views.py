from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from accounts.workspace import SESSION_KEY
from fleet.models import AgentKey, Alert, Host, MicroVM
from fleet.twin_service import advance_host
from fleet.views import NEW_KEY_SESSION

from .helpers import make_active_policy, make_twin, make_user, make_viewer


class FleetViewTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("owner")
        self.client.force_login(self.user)
        self.host = make_twin(self.ws)
        self.policy = make_active_policy(self.ws, user=self.user)
        advance_host(self.host, 30)
        self.vm = self.host.vms.order_by("sim_index").first()
        self.alert = Alert.objects.create(host=self.host, vm=self.vm, severity="warning", kind="squeeze",
                                          message="vm squeezed in 3 intervals", tick=10)
        self.other_user, self.other_ws = make_user("stranger")
        self.other_host = make_twin(self.other_ws, name="other")
        self.other_vm = self.other_host.vms.first()
        self.other_alert = Alert.objects.create(host=self.other_host, severity="critical", kind="oom", message="x")


class LoginRequiredTests(TestCase):
    def test_anonymous_redirected(self):
        for name, args in [("fleet:dashboard", []), ("fleet:host_list", []), ("fleet:host_create", []),
                           ("fleet:host_detail", [1]), ("fleet:agent_keys", [1]), ("fleet:vm_detail", [1]),
                           ("fleet:alert_list", []), ("fleet:agent_script", [])]:
            response = self.client.get(reverse(name, args=args))
            self.assertEqual(response.status_code, 302, name)
            self.assertTrue(response["Location"].startswith("/accounts/login/"), name)


class PageRenderTests(FleetViewTestBase):
    def test_dashboard_with_hosts(self):
        response = self.client.get(reverse("fleet:dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Fleet overview")
        self.assertContains(response, self.host.name)
        self.assertContains(response, "data-vega-spec")
        self.assertContains(response, self.policy.name)

    def test_dashboard_empty_shows_hero(self):
        user, _ws = make_user("newbie")
        self.client.force_login(user)
        response = self.client.get(reverse("fleet:dashboard"))
        self.assertContains(response, "Start a demo fleet")
        self.assertContains(response, reverse("fleet:host_create"))

    def test_static_warning_when_no_policy(self):
        self.policy.status = "draft"
        self.policy.save()
        response = self.client.get(reverse("fleet:dashboard"))
        self.assertContains(response, "Hosts are running static allocation")

    def test_host_list(self):
        response = self.client.get(reverse("fleet:host_list"))
        self.assertContains(response, self.host.name)
        self.assertNotContains(response, ">other<")

    def test_host_detail(self):
        response = self.client.get(self.host.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, self.vm.vm_id)
        self.assertContains(response, "+1 hour")
        self.assertContains(response, "host-memory-spec")

    def test_vm_detail(self):
        response = self.client.get(self.vm.get_absolute_url())
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Explain this VM")
        self.assertContains(response, "vm-chart-spec")

    def test_alert_list_filters(self):
        response = self.client.get(reverse("fleet:alert_list"), {"q": "squeezed", "severity": "warning"})
        self.assertContains(response, "vm squeezed in 3 intervals")
        response = self.client.get(reverse("fleet:alert_list"), {"severity": "critical"})
        self.assertNotContains(response, "vm squeezed in 3 intervals")
        response = self.client.get(reverse("fleet:alert_list"), {"severity": "bogus"})
        self.assertEqual(response.status_code, 200)

    def test_containers_backend_script(self):
        response = self.client.get(reverse("fleet:agent_containers_script"))
        self.assertEqual(response.status_code, 200)
        self.assertIn('filename="memoryos_containers.py"', response["Content-Disposition"])
        self.assertIn(b"memory.high", response.content)

    def test_agent_script(self):
        response = self.client.get(reverse("fleet:agent_script"))
        self.assertEqual(response.status_code, 200)
        self.assertIn("text/x-python", response["Content-Type"])
        self.assertIn("inline", response["Content-Disposition"])

    def test_agent_keys_page(self):
        response = self.client.get(reverse("fleet:agent_keys", args=[self.host.pk]))
        self.assertContains(response, "Agent keys for")


class IsolationTests(FleetViewTestBase):
    def test_other_workspace_objects_404(self):
        self.assertEqual(self.client.get(self.other_host.get_absolute_url()).status_code, 404)
        self.assertEqual(self.client.get(self.other_vm.get_absolute_url()).status_code, 404)
        self.assertEqual(self.client.get(reverse("fleet:agent_keys", args=[self.other_host.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("fleet:host_advance", args=[self.other_host.pk]),
                                          {"ticks": 60}).status_code, 404)
        self.assertEqual(self.client.post(reverse("fleet:alert_resolve", args=[self.other_alert.pk])).status_code, 404)
        self.assertEqual(self.client.post(reverse("fleet:vm_explain", args=[self.other_vm.pk])).status_code, 404)

    def test_alert_list_hides_other_workspace(self):
        response = self.client.get(reverse("fleet:alert_list"))
        self.assertNotContains(response, "other")


class ViewerTests(FleetViewTestBase):
    def setUp(self):
        super().setUp()
        self.client.logout()
        make_viewer(self.client, self.ws)

    def test_viewer_can_read(self):
        self.assertEqual(self.client.get(self.host.get_absolute_url()).status_code, 200)

    def test_viewer_posts_forbidden(self):
        posts = [
            (reverse("fleet:host_advance", args=[self.host.pk]), {"ticks": 60}),
            (reverse("fleet:alert_resolve", args=[self.alert.pk]), {}),
            (reverse("fleet:demo_fleet"), {}),
            (reverse("fleet:agent_keys", args=[self.host.pk]), {"action": "issue"}),
            (reverse("fleet:host_create"), {"name": "x1", "kind": "simulated", "scenario": "web_mix", "vm_count": 4}),
        ]
        for url, data in posts:
            self.assertEqual(self.client.post(url, data).status_code, 403, url)
        self.alert.refresh_from_db()
        self.assertFalse(self.alert.resolved)


class MutationTests(FleetViewTestBase):
    def test_advance(self):
        before = Host.objects.get(pk=self.host.pk).sim_tick
        response = self.client.post(reverse("fleet:host_advance", args=[self.host.pk]), {"ticks": 60}, follow=True)
        self.assertContains(response, "Simulated")
        self.assertEqual(Host.objects.get(pk=self.host.pk).sim_tick, before + 60)

    def test_advance_rejects_odd_ticks(self):
        before = Host.objects.get(pk=self.host.pk).sim_tick
        response = self.client.post(reverse("fleet:host_advance", args=[self.host.pk]), {"ticks": 7}, follow=True)
        self.assertContains(response, "Choose one of the advance buttons")
        self.assertEqual(Host.objects.get(pk=self.host.pk).sim_tick, before)

    def test_advance_get_not_allowed(self):
        self.assertEqual(self.client.get(reverse("fleet:host_advance", args=[self.host.pk])).status_code, 405)

    def test_resolve_alert(self):
        response = self.client.post(reverse("fleet:alert_resolve", args=[self.alert.pk]))
        self.assertRedirects(response, reverse("fleet:alert_list"))
        self.alert.refresh_from_db()
        self.assertTrue(self.alert.resolved)

    def test_create_twin_host(self):
        response = self.client.post(reverse("fleet:host_create"),
                                    {"name": "fc-new", "kind": "simulated", "scenario": "web_mix", "vm_count": 5, "seed": 1})
        host = Host.objects.get(workspace=self.ws, name="fc-new")
        self.assertRedirects(response, host.get_absolute_url())
        self.assertEqual(host.vms.count(), 5)
        self.assertGreater(host.usable_memory_mib, sum(host.vms.values_list("allocated_mib", flat=True)))

    def test_create_twin_too_small(self):
        response = self.client.post(reverse("fleet:host_create"),
                                    {"name": "fc-tiny", "kind": "simulated", "scenario": "web_mix", "vm_count": 10,
                                     "seed": 1, "total_memory_gib": 4})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Too small")
        self.assertFalse(Host.objects.filter(name="fc-tiny").exists())

    def test_create_form_validation(self):
        response = self.client.post(reverse("fleet:host_create"), {"name": self.host.name, "kind": "simulated",
                                                                   "scenario": "web_mix", "vm_count": 99})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "already exists")
        self.assertContains(response, "less than or equal to 60")

    def test_create_real_host_shows_key_once(self):
        response = self.client.post(reverse("fleet:host_create"), {"name": "real-1", "kind": "agent", "total_memory_gib": 128})
        host = Host.objects.get(workspace=self.ws, name="real-1")
        self.assertRedirects(response, reverse("fleet:agent_keys", args=[host.pk]), fetch_redirect_response=False)
        self.assertEqual(host.source, Host.Source.AGENT)
        self.assertEqual(host.agent_keys.count(), 1)
        first = self.client.get(reverse("fleet:agent_keys", args=[host.pk]))
        self.assertContains(first, "Shown once")
        self.assertContains(first, "mos_")
        second = self.client.get(reverse("fleet:agent_keys", args=[host.pk]))
        self.assertNotContains(second, "Shown once")
        self.assertNotIn(NEW_KEY_SESSION, self.client.session)

    def test_issue_and_revoke_key(self):
        self.client.post(reverse("fleet:agent_keys", args=[self.host.pk]), {"action": "issue"})
        key = AgentKey.objects.get(host=self.host)
        self.client.post(reverse("fleet:agent_keys", args=[self.host.pk]), {"action": "revoke", "key_id": key.pk})
        key.refresh_from_db()
        self.assertTrue(key.revoked)

    def test_demo_refused_when_names_taken(self):
        Host.objects.create(workspace=self.ws, name="fc-a1", total_memory_mib=65536)
        with mock.patch("fleet.views.create_demo_fleet") as builder:
            response = self.client.post(reverse("fleet:demo_fleet"), follow=True)
        builder.assert_not_called()
        self.assertContains(response, "already has demo hosts")

    def test_demo_fleet_calls_builder(self):
        with mock.patch("fleet.views.create_demo_fleet", return_value=[]) as builder:
            response = self.client.post(reverse("fleet:demo_fleet"))
        builder.assert_called_once()
        self.assertRedirects(response, reverse("fleet:dashboard"))

    def test_vm_explain(self):
        response = self.client.post(reverse("fleet:vm_explain", args=[self.vm.pk]), follow=True)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Why MemoryOS set this limit")

    def test_vm_explain_rate_limited(self):
        with mock.patch("fleet.views.ai_allowed", return_value=(False, 30)):
            response = self.client.post(reverse("fleet:vm_explain", args=[self.vm.pk]), follow=True)
        self.assertContains(response, "Please wait")
        self.assertNotContains(response, "Why MemoryOS set this limit")


class DemoFleetTests(TestCase):
    def test_create_demo_fleet_small(self):
        from fleet import demo

        user, ws = make_user("demo-user")
        rows = [{"name": "fc-a1", "scenario": "web_mix", "vm_count": 4, "seed": 11}]
        with mock.patch.object(demo, "DEMO_HOSTS", rows):
            hosts = demo.create_demo_fleet(ws, user, warmup_ticks=6, policy_ticks=6)
            self.assertEqual(len(hosts), 1)
            self.assertEqual(hosts[0].sim_tick, 12)
            self.assertEqual(demo.create_demo_fleet(ws, user, warmup_ticks=6, policy_ticks=6), [])
        self.assertEqual(MicroVM.objects.filter(host__workspace=ws).count(), 4)
