"""Regression tests for review findings in the fleet app."""

import json
import re
from unittest import mock

from django.core.cache import cache
from django.db import connection
from django.test import TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from fleet import twin_service
from fleet.models import STALE_VM_TICKS, AgentKey, Alert, ControllerDecision, Host, HostSample, MicroVM, VMSample
from fleet.twin_service import TwinError, active_policy_for, advance_host, controller_step_from_ingest
from fleet.views import _vm_stats, forecast_misses

from .helpers import make_active_policy, make_twin, make_user


def agent_host(workspace, name="real"):
    return Host.objects.create(workspace=workspace, name=name, total_memory_mib=262144, source=Host.Source.AGENT)


def report(vm_ids, demand=900, psi=0.5):
    return {
        "host": {"psi_some_avg10": psi},
        "vms": [
            {"vm_id": vm_id, "workload": "web", "allocated_mib": 4096, "demand_mib": demand + 10 * i,
             "limit_mib": 4096, "resident_mib": demand + 10 * i}
            for i, vm_id in enumerate(vm_ids)
        ],
    }


class IngestApiHardeningTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("agent-owner")
        self.host = agent_host(self.ws)
        _key, self.raw = AgentKey.issue(self.host, user=self.user)

    def post(self, body):
        return self.client.post(reverse("fleet_api:ingest"), data=body, content_type="application/json",
                                HTTP_AUTHORIZATION=f"Bearer {self.raw}")

    def test_huge_integer_psi_is_a_400_not_a_500(self):
        body = '{"host": {"psi_some_avg10": 1' + "0" * 400 + '}, "vms": [{"vm_id": "a", "allocated_mib": 1024, "demand_mib": 100}]}'
        response = self.post(body)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_payload")

    def test_deeply_nested_json_is_a_400_not_a_500(self):
        response = self.post("[" * 100000 + "]" * 100000)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "invalid_json")

    def test_vm_ids_must_be_ascii(self):
        for vm_id in ("vmм-1", "١٢", "ｖｍ-1"):
            response = self.post(json.dumps(report([vm_id])))
            self.assertEqual(response.status_code, 400, vm_id)
        self.assertFalse(MicroVM.objects.filter(host=self.host).exists())
        self.assertEqual(self.post(json.dumps(report(["vm-1.a:b_c"]))).status_code, 200)


class PublicStatsSpoofTests(TestCase):
    def setUp(self):
        cache.clear()

    @override_settings(MEMORYOS_PUBLIC_API_RATE_LIMIT=(2, 60))
    def test_rotating_forwarded_for_does_not_bypass_the_limit(self):
        url = reverse("fleet_api:public_stats")
        codes = [self.client.get(url, HTTP_X_FORWARDED_FOR=f"10.0.0.{i}").status_code for i in range(4)]
        self.assertEqual(codes, [200, 200, 429, 429])


class AgentVmLifecycleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("ops")
        self.host = agent_host(self.ws)

    def step(self, vm_ids, **kwargs):
        self.host.refresh_from_db()
        return controller_step_from_ingest(self.host, report(vm_ids, **kwargs))

    def test_vm_records_per_host_are_capped(self):
        with mock.patch.object(twin_service, "MAX_VMS_PER_HOST", 4):
            self.step(["a", "b", "c"])
            with self.assertRaises(TwinError):
                self.step(["d", "e"])  # 5 VMs on record and none has stopped reporting
            self.assertEqual(MicroVM.objects.filter(host=self.host).count(), 3)
            for _ in range(STALE_VM_TICKS + 1):
                self.step(["a"])
            self.step(["a", "d", "e", "f"])  # b and c stopped long enough ago to make room
            self.assertEqual(
                sorted(MicroVM.objects.filter(host=self.host).values_list("vm_id", flat=True)), ["a", "d", "e", "f"]
            )
            with self.assertRaises(TwinError):
                self.step(["g"])

    def test_a_vm_that_stops_reporting_does_not_block_policy_ci(self):
        from policies.certification import certify_policy, host_vms, recorded_demand
        from policies.models import Policy

        for _ in range(10):
            self.step(["vm-a", "vm-b"])
        for _ in range(100):
            self.step(["vm-a"])
        self.host.refresh_from_db()
        self.assertEqual([vm.vm_id for vm in host_vms(self.host)], ["vm-a"])
        self.assertEqual(recorded_demand(self.host, host_vms(self.host), 720).shape, (110, 1))
        policy = Policy.objects.create(workspace=self.ws, name="P")
        cert = certify_policy(policy, self.host, replay_ticks=120)
        self.assertEqual(cert.report["recorded_source"], "telemetry")
        # The stopped VM is left out of the host totals as well.
        response = self.client_for_owner().get(reverse("fleet:host_list"))
        row = next(h for h in response.context["hosts"] if h.pk == self.host.pk)
        self.assertEqual(row.vm_count, 1)
        self.assertEqual(row.allocated_mib, 4096)

    def client_for_owner(self):
        self.client.force_login(self.user)
        return self.client

    def conformal(self):
        self.host.refresh_from_db()
        state = self.host.controller_state
        return state["vm_ids"], state["state"]["conformal"]["checks"]

    def test_a_skipped_reading_or_a_new_order_keeps_calibration(self):
        make_active_policy(self.ws, user=self.user)
        for i in range(40):
            self.step(["vm-a", "vm-b"], demand=900 + (i % 5) * 40)
        ids, checks = self.conformal()
        self.assertEqual(ids, ["vm-a", "vm-b"])
        before = dict(zip(ids, checks))
        self.assertGreater(min(before.values()), 30)

        self.step(["vm-a"])  # vm-b's reading failed this interval
        ids, checks = self.conformal()
        after_skip = dict(zip(ids, checks))
        self.assertEqual(after_skip["vm-b"], before["vm-b"])
        self.assertGreaterEqual(after_skip["vm-a"], before["vm-a"])

        self.step(["vm-a", "vm-b"])
        ids, checks = self.conformal()
        back = dict(zip(ids, checks))
        self.assertGreaterEqual(back["vm-b"], before["vm-b"])

        self.step(["vm-b", "vm-a"])  # same VMs, another order
        ids, checks = self.conformal()
        self.assertEqual(ids, ["vm-b", "vm-a"])
        reordered = dict(zip(ids, checks))
        self.assertGreaterEqual(reordered["vm-a"], back["vm-a"])
        self.assertGreaterEqual(reordered["vm-b"], back["vm-b"])


class TwinPhysicsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("twin")

    def test_split_conformal_policy_runs_memoryos_not_static(self):
        host = make_twin(self.ws, vms=8)
        real = agent_host(self.ws)
        policy = make_active_policy(self.ws, user=self.user, adaptive_enabled=False, name="Split conformal")
        self.assertEqual(active_policy_for(host), policy)
        summary = advance_host(host, 60)
        self.assertEqual(summary["strategy"], "memoryos")
        self.assertEqual(summary["policy"], "Split conformal")
        self.assertTrue(ControllerDecision.objects.filter(vm__host=host, policy=policy).exists())
        self.client.force_login(self.user)
        page = self.client.get(host.get_absolute_url())
        self.assertNotEqual(page.context["controller_label"], "Static allocation")
        targets = controller_step_from_ingest(real, report(["x"]))["targets"]
        self.assertNotIn("No active policy", targets[0]["reason"])

    def test_page_cache_carries_over_between_advances(self):
        one = make_twin(self.ws, name="one-step")
        two = make_twin(self.ws, name="two-steps")
        advance_host(one, 40)
        advance_host(two, 20)
        two.refresh_from_db()
        self.assertEqual(len(two.controller_state["cache"]), 4)
        advance_host(two, 20)
        used_one = dict(HostSample.objects.filter(host=one).values_list("tick", "used_mib"))
        used_two = dict(HostSample.objects.filter(host=two).values_list("tick", "used_mib"))
        for tick in range(20, 40):
            self.assertLessEqual(abs(used_one[tick] - used_two[tick]), 2, tick)

    def test_emergency_deflates_are_reported_and_alerted(self):
        from fleet.demo import create_twin_host

        host = create_twin_host(self.ws, "tight", "ai_sandboxes", 16, 4)
        make_active_policy(self.ws, risk_budget=0.2, headroom_pct=0, max_step_mib=8192)
        summary = advance_host(host, 360)
        self.assertGreater(summary["emergency_deflates"], 0)
        alert = Alert.objects.get(host=host, kind=Alert.Kind.EMERGENCY_DEFLATE)
        self.assertIn(str(summary["emergency_deflates"]), alert.message)
        self.client.force_login(self.user)
        self.assertGreaterEqual(self.client.get(reverse("fleet:dashboard")).context["kpi"]["oom_recent"], 1)

    @override_settings(MEMORYOS_SAMPLE_RETENTION_TICKS=30)
    def test_old_samples_are_pruned(self):
        host = make_twin(self.ws)
        advance_host(host, 60)
        self.assertEqual(HostSample.objects.filter(host=host).order_by("tick").first().tick, 30)
        self.assertFalse(VMSample.objects.filter(vm__host=host, tick__lt=30).exists())


class ForecastMissRateTests(TestCase):
    def test_bound_is_checked_against_the_ticks_it_covers(self):
        rows = [
            (0, 150, 100),  # same-tick demand above the bound is not a miss: the bound covers ticks 1 and 2
            (1, 90, 200),
            (2, 120, None),
            (3, 250, None),
        ]
        # Tick 0 bound 100 vs peak of ticks 1-2 (120): a miss. Tick 1 bound 200 vs peak of ticks 2-3 (250): a miss.
        self.assertEqual(forecast_misses(rows), (2, 2))
        self.assertEqual(forecast_misses([(0, 50, 100), (1, 60, None)]), (0, 0))  # window not complete

    def test_vm_stats_uses_the_offset(self):
        user, ws = make_user("miss")
        host = make_twin(ws)
        host.sim_tick = 3
        host.save()
        vm = host.vms.first()
        for tick, demand, upper in [(0, 500, 400), (1, 300, None), (2, 350, None)]:
            VMSample.objects.create(vm=vm, tick=tick, demand_mib=demand, limit_mib=1000, resident_mib=demand,
                                    forecast_upper_mib=upper)
        stats = _vm_stats(vm)
        self.assertEqual(stats["forecast_checks"], 1)
        self.assertEqual(stats["miss_rate_pct"], 0.0)


class PageCopyAndChartTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("viewer-of-pages")
        self.client.force_login(self.user)
        self.host = make_twin(self.ws)
        self.policy = make_active_policy(self.ws, user=self.user, risk_budget=0.02)
        advance_host(self.host, 30)
        self.vm = self.host.vms.order_by("sim_index").first()

    def test_vm_chart_has_a_legend(self):
        response = self.client.get(self.vm.get_absolute_url())
        layer = response.context["chart_spec"]["layer"][0]["encoding"]
        self.assertNotIn("legend", layer["strokeDash"])
        self.assertEqual(layer["strokeDash"]["title"], layer["color"]["title"])

    def test_decision_risk_column_keeps_decimals(self):
        ControllerDecision.objects.create(vm=self.vm, policy=self.policy, tick=999, action="inflate", delta_mib=-64,
                                          new_limit_mib=1000, risk_level=0.0057, reason="bound 347 MiB at 0.6% risk")
        response = self.client.get(self.vm.get_absolute_url())
        self.assertContains(response, '<td class="num">0.57%</td>', html=True)

    def test_dashboard_meter_fills_by_reclaimed(self):
        response = self.client.get(reverse("fleet:dashboard"))
        host = response.context["hosts"][0]
        self.assertContains(response, f'value="{host.reclaimed_mib}"')
        self.assertContains(response, 'aria-label="Share of allocation held by balloons"')

    def test_host_page_shows_risk_budget_as_percent(self):
        response = self.client.get(self.host.get_absolute_url())
        self.assertContains(response, "2% of intervals may run short")
        self.assertNotContains(response, "0.02 of intervals")

    def test_filtered_alert_search_says_no_match(self):
        Alert.objects.create(host=self.host, severity="warning", kind="squeeze", message="real alert", tick=1)
        response = self.client.get(reverse("fleet:alert_list") + "?q=zzzz")
        self.assertContains(response, "No alerts match these filters")
        self.assertNotContains(response, "No open alerts.")

    def test_help_text_ids_match_aria_describedby(self):
        response = self.client.get(reverse("fleet:host_create"))
        html = response.content.decode()
        described = set(re.findall(r'aria-describedby="([^"]+)"', html))
        ids = set(re.findall(r'id="([^"]+)"', html))
        self.assertTrue(described)
        self.assertEqual(described - ids, set())

    def test_risk_dial_copy_matches_the_replay(self):
        fresh = make_twin(self.ws, name="fresh-twin")
        response = self.client.get(fresh.get_absolute_url())
        self.assertContains(response, "Replays generated demand")
        self.assertNotContains(response, "last two recorded hours")
        response = self.client.get(self.host.get_absolute_url())
        self.assertContains(response, "Replays generated demand")  # 30 ticks recorded, fewer than the 60 needed
        advance_host(self.host, 60)
        response = self.client.get(self.host.get_absolute_url())
        self.assertContains(response, "over its last 15 recorded minutes")


class QueryCountTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("many-hosts")
        self.client.force_login(self.user)

    def count_queries(self, url):
        self.client.get(url)  # warm the session and caches
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        return len(ctx.captured_queries)

    def test_dashboard_and_policy_detail_do_not_grow_with_hosts(self):
        first = make_twin(self.ws, name="h0")
        advance_host(first, 5)
        policy = make_active_policy(self.ws, user=self.user)
        dashboard_one = self.count_queries(reverse("fleet:dashboard"))
        detail_one = self.count_queries(policy.get_absolute_url())
        for i in range(1, 5):
            host = make_twin(self.ws, name=f"h{i}")
            advance_host(host, 5)
        dashboard_many = self.count_queries(reverse("fleet:dashboard"))
        detail_many = self.count_queries(policy.get_absolute_url())
        self.assertEqual(dashboard_one, dashboard_many)
        self.assertEqual(detail_one, detail_many)


class SimulationLimitTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, self.ws = make_user("busy")
        self.client.force_login(self.user)
        self.host = make_twin(self.ws)

    @override_settings(MEMORYOS_SIMULATION_RATE_LIMITS={"user": [(1, 60)], "workspace": [(100, 60)]})
    def test_advance_is_rate_limited(self):
        url = reverse("fleet:host_advance", args=[self.host.pk])
        self.client.post(url, {"ticks": 60})
        response = self.client.post(url, {"ticks": 60}, follow=True)
        self.assertContains(response, "Too many simulations")
        self.host.refresh_from_db()
        self.assertEqual(self.host.sim_tick, 60)

    @override_settings(MEMORYOS_SIMULATION_RATE_LIMITS={"user": [(100, 60)], "workspace": [(1, 60)]})
    def test_workspace_limit_applies_across_members(self):
        url = reverse("fleet:host_advance", args=[self.host.pk])
        self.client.post(url, {"ticks": 60})
        from accounts.models import Membership

        teammate, _own = make_user("teammate")
        Membership.objects.create(user=teammate, workspace=self.ws, role=Membership.Role.OPERATOR)
        self.client.force_login(teammate)
        self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": self.ws.pk})
        response = self.client.post(url, {"ticks": 60}, follow=True)
        self.assertContains(response, "Too many simulations")

    @override_settings(MEMORYOS_MAX_HOSTS_PER_WORKSPACE=1)
    def test_host_count_is_capped(self):
        response = self.client.post(reverse("fleet:host_create"), {
            "name": "second", "kind": "simulated", "scenario": "web_mix", "vm_count": 4, "seed": 1,
        })
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "maximum of 1 hosts")
        self.assertEqual(Host.objects.filter(workspace=self.ws).count(), 1)
        response = self.client.post(reverse("fleet:demo_fleet"), follow=True)
        self.assertContains(response, "host limit")


class SharedAiBudgetAcrossAppsTests(TestCase):
    def setUp(self):
        cache.clear()
        self.addCleanup(cache.clear)
        self.user, self.ws = make_user("asker")
        self.client.force_login(self.user)
        self.host = make_twin(self.ws)
        advance_host(self.host, 12)
        self.vm = self.host.vms.first()

    @override_settings(MEMORYOS_AI_RATE_LIMIT=(10**6, 60), MEMORYOS_AI_DAILY_LIMIT=(2, 86400))
    def test_vm_explanations_and_the_policy_compiler_share_one_daily_cap(self):
        for _ in range(2):
            response = self.client.post(reverse("fleet:vm_explain", args=[self.vm.pk]), follow=True)
            self.assertContains(response, "Why MemoryOS set this limit")
        with mock.patch("policies.views.compile_policy") as compile_policy:
            response = self.client.post(
                reverse("policies:compile"), {"action": "compile", "text": "Allow 3% risk on all hosts."}, follow=True
            )
        compile_policy.assert_not_called()
        self.assertContains(response, "AI request limit")
