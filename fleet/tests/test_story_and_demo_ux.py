"""
The demo-facing parts of the Console: the Overview story band and plain labels, list queries that never load the
controller state, alerts from hosts that went quiet, platform-specific labels, and the Real hardware page order.
"""

import re
from datetime import timedelta
from html import unescape

from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import NoReverseMatch, reverse
from django.utils import timezone

from fleet.models import Alert, Host, HostSample, MicroVM, VMSample
from fleet.twin_service import advance_host
from fleet.views import (
    MIXED_LABELS,
    PLATFORM_LABELS,
    host_is_stale,
    host_platform,
    labels_for_hosts,
    platform_labels,
)

from .helpers import make_active_policy, make_twin, make_user

HAS_PLATFORM = any(field.name == "platform" for field in Host._meta.get_fields())


def visible_text(response):
    """The page's HTML without <script> blocks (chart specs hold field names such as reclaimed_gib)."""
    html = response.content.decode("utf-8")
    return unescape(re.sub(r"<script\b.*?</script>", "", html, flags=re.S))


def agent_host(workspace, name, *, seen_ago=None, platform=None, tick=10):
    host = Host.objects.create(
        workspace=workspace, name=name, total_memory_mib=8192, source=Host.Source.AGENT, sim_tick=tick,
        last_seen_at=(timezone.now() - seen_ago) if seen_ago is not None else None,
    )
    if platform:
        Host.objects.filter(pk=host.pk).update(platform=platform)
        host.refresh_from_db()
    return host


def agent_vm(host, vm_id, *, allocated=1024, limit=768, backed=600, available=300):
    vm = MicroVM.objects.create(host=host, vm_id=vm_id, workload="web", allocated_mib=allocated,
                                current_limit_mib=limit, last_seen_tick=host.sim_tick)
    VMSample.objects.create(vm=vm, tick=host.sim_tick, demand_mib=400, limit_mib=limit, resident_mib=500,
                            backed_mib=backed, available_mib=available)
    HostSample.objects.create(host=host, tick=host.sim_tick, used_mib=3000, committed_mib=limit)
    return vm


class Base(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("presenter")
        self.client.force_login(self.user)


class OverviewStoryTests(Base):
    def setUp(self):
        super().setUp()
        self.twin = make_twin(self.ws, name="tw-a")
        self.policy = make_active_policy(self.ws, user=self.user, risk_budget=0.02)
        advance_host(self.twin, 30)

    def test_story_band_links_to_the_story_and_the_advisor(self):
        response = self.client.get(reverse("fleet:dashboard"))
        html = visible_text(response)
        band = html[html.index('class="story-band"'):]
        band = band[:band.index("</section>")]
        self.assertIn("The problem.", band)
        self.assertIn("What MemoryOS does.", band)
        self.assertIn(f'href="{reverse("why")}"', band)
        try:
            advisor = reverse("fleet:advisor")
        except NoReverseMatch:
            self.assertNotIn("Capacity advisor", band)
        else:
            self.assertIn(f'href="{advisor}"', band)

    def test_kpi_labels_are_plain_english(self):
        html = visible_text(self.client.get(reverse("fleet:dashboard")))
        for label in ("Memory taken back by balloons", "VMs on these hosts", "Times a VM ran short, last hour",
                      "Policy in charge", "against a 2.0% risk budget"):
            self.assertIn(label, html)
        for jargon in ("Squeezed intervals", "VMs under management"):
            self.assertNotIn(jargon, html)

    def test_shortfall_card_is_green_while_under_the_risk_budget(self):
        response = self.client.get(reverse("fleet:dashboard"))
        kpi = response.context["kpi"]
        if kpi["oom_kills_recent"] or kpi["squeeze_rate_pct"] > 2.0:
            expected = "over"
        elif kpi["oom_recent"]:
            expected = "near_miss"
        else:
            expected = "within"
        self.assertEqual(kpi["squeeze_state"], expected)

    def test_near_miss_is_amber_and_a_kill_is_red(self):
        host = Host.objects.filter(workspace=self.ws).first()
        Alert.objects.create(host=host, severity="warning", kind="emergency_deflate", message="near", tick=host.sim_tick)
        response = self.client.get(reverse("fleet:dashboard"))
        if response.context["kpi"]["squeeze_state"] != "over":
            self.assertEqual(response.context["kpi"]["squeeze_state"], "near_miss")
            self.assertIn("kpi-warn", response.content.decode())
        Alert.objects.create(host=host, severity="critical", kind="oom", message="kill", tick=host.sim_tick)
        self.assertEqual(self.client.get(reverse("fleet:dashboard")).context["kpi"]["squeeze_state"], "over")

    def test_twin_charts_say_simulated_minutes_and_agent_charts_do_not(self):
        twin_page = self.client.get(self.twin.get_absolute_url())
        self.assertEqual(twin_page.context["memory_spec"]["encoding"]["x"]["title"], "Simulated minutes")
        agent = agent_host(self.ws, "real-1", seen_ago=timedelta(minutes=1))
        agent_vm(agent, "vm-0001")
        agent_page = self.client.get(agent.get_absolute_url())
        self.assertEqual(agent_page.context["memory_spec"]["encoding"]["x"]["title"], "Minutes")
        self.assertEqual(agent_page.context["squeeze_spec"]["encoding"]["x"]["title"], "Minutes")
        self.assertIn("in use on the whole host", visible_text(agent_page))


class DashboardQueryTests(Base):
    """List pages must never load Host.controller_state, which can be megabytes per host."""

    def capture(self, url):
        self.client.get(url)  # warm the session
        with CaptureQueriesContext(connection) as ctx:
            self.assertEqual(self.client.get(url).status_code, 200)
        return [query["sql"] for query in ctx.captured_queries]

    def build_fleet(self, hosts):
        for i in range(hosts):
            host = make_twin(self.ws, name=f"q{i}")
            advance_host(host, 5)
            Host.objects.filter(pk=host.pk).update(controller_state={"padding": "x" * 50_000})
            for n in range(3):
                Alert.objects.create(host=host, severity="warning", kind="squeeze", message=f"q{i} alert {n}", tick=n)
        stale = agent_host(self.ws, "quiet-1", seen_ago=timedelta(days=3))
        Alert.objects.create(host=stale, severity="warning", kind="agent_stale", message="quiet alert", tick=1)
        make_active_policy(self.ws, user=self.user)

    def test_dashboard_query_count_stays_small_and_skips_controller_state(self):
        self.build_fleet(6)
        queries = self.capture(reverse("fleet:dashboard"))
        self.assertLessEqual(len(queries), 14, "\n".join(queries))
        for sql in queries:
            self.assertNotIn("controller_state", sql)

    def test_dashboard_query_count_does_not_grow_with_hosts_or_alerts(self):
        self.build_fleet(2)
        few = len(self.capture(reverse("fleet:dashboard")))
        for i in range(2, 6):
            host = make_twin(self.ws, name=f"q{i}")
            advance_host(host, 5)
            Alert.objects.create(host=host, severity="critical", kind="oom", message="more", tick=1)
        many = len(self.capture(reverse("fleet:dashboard")))
        self.assertEqual(few, many)

    def test_host_list_and_alert_list_skip_controller_state(self):
        self.build_fleet(3)
        for url in (reverse("fleet:host_list"), reverse("fleet:alert_list"), reverse("fleet:alert_list") + "?all=1"):
            for sql in self.capture(url):
                self.assertNotIn("controller_state", sql, url)


class QuietHostAlertTests(Base):
    def setUp(self):
        super().setUp()
        self.twin = make_twin(self.ws, name="tw-b")
        advance_host(self.twin, 5)
        self.fresh = agent_host(self.ws, "fc-x-managed", seen_ago=timedelta(minutes=5))
        self.quiet = agent_host(self.ws, "fc-c-static", seen_ago=timedelta(days=2))
        self.never = agent_host(self.ws, "fc-f-static")
        Alert.objects.create(host=self.twin, severity="warning", kind="squeeze", message="msg-twin", tick=1)
        Alert.objects.create(host=self.fresh, severity="critical", kind="oom", message="msg-fresh", tick=1)
        Alert.objects.create(host=self.quiet, severity="warning", kind="squeeze", message="msg-quiet", tick=1)
        Alert.objects.create(host=self.never, severity="warning", kind="agent_stale", message="msg-never", tick=1)
        Alert.objects.create(host=self.twin, severity="warning", kind="squeeze", message="msg-resolved", tick=2,
                             resolved=True)

    def test_staleness_rule(self):
        self.assertFalse(host_is_stale(self.twin))
        self.assertFalse(host_is_stale(self.fresh))
        self.assertTrue(host_is_stale(self.quiet))
        self.assertTrue(host_is_stale(self.never))

    def test_dashboard_leaves_out_quiet_hosts_and_their_alerts(self):
        response = self.client.get(reverse("fleet:dashboard"))
        html = visible_text(response)
        self.assertIn("msg-twin", html)
        self.assertIn("msg-fresh", html)
        self.assertNotIn("msg-quiet", html)
        self.assertNotIn("msg-never", html)
        self.assertNotIn("msg-resolved", html)
        self.assertEqual(response.context["alerts_hidden"], 2)
        self.assertIn("2 more open alerts from hosts that have not reported for a day are hidden.", html)
        cards = [host.name for host in response.context["hosts"]]
        self.assertEqual(cards, ["fc-x-managed", "tw-b"])
        quiet = html[html.index("data-quiet-hosts"):]
        quiet = quiet[:quiet.index("</p>")]
        self.assertIn("fc-c-static", quiet)
        self.assertIn("fc-f-static", quiet)
        # The KPI cards count only the hosts shown: a quiet host's "last hour" may be days old.
        self.assertEqual(response.context["host_count"], 2)

    def test_quiet_host_squeezes_and_vms_stay_out_of_the_kpis(self):
        agent_vm(self.quiet, "vm-q1")
        second = MicroVM.objects.create(host=self.quiet, vm_id="vm-q2", workload="web", allocated_mib=1024,
                                        current_limit_mib=768, last_seen_tick=self.quiet.sim_tick)
        VMSample.objects.create(vm=second, tick=self.quiet.sim_tick, demand_mib=400, limit_mib=768,
                                resident_mib=500, backed_mib=600, available_mib=300)
        VMSample.objects.filter(vm__host=self.quiet).update(squeezed=True)
        Alert.objects.create(host=self.quiet, severity="critical", kind="oom", message="msg-quiet-oom", tick=1)
        kpi = self.client.get(reverse("fleet:dashboard")).context["kpi"]
        shown = Host.objects.filter(pk__in=[self.twin.pk, self.fresh.pk])
        self.assertEqual(kpi["vm_total"], MicroVM.objects.filter(host__in=shown).count())
        self.assertEqual(kpi["squeezed_recent"], VMSample.objects.filter(vm__host__in=shown, squeezed=True).count())
        self.assertEqual(kpi["oom_recent"], 1)  # the fresh host's OOM only

    def test_only_quiet_hosts_means_no_kpi_numbers(self):
        Host.objects.filter(workspace=self.ws).delete()
        quiet = agent_host(self.ws, "fc-old", seen_ago=timedelta(days=3))
        agent_vm(quiet, "vm-old")
        response = self.client.get(reverse("fleet:dashboard"))
        self.assertIn("data-no-current-hosts", response.content.decode())
        self.assertNotIn("Times a VM ran short, last hour", visible_text(response))

    def test_alert_list_hides_quiet_and_resolved_by_default(self):
        response = self.client.get(reverse("fleet:alert_list"))
        html = visible_text(response)
        for text in ("msg-twin", "msg-fresh"):
            self.assertIn(text, html)
        for text in ("msg-quiet", "msg-never", "msg-resolved"):
            self.assertNotIn(text, html)
        self.assertEqual(response.context["counts"]["open"], 2)
        self.assertEqual(response.context["counts"]["critical"], 1)
        self.assertEqual(response.context["counts"]["quiet"], 2)
        self.assertEqual(response.context["counts"]["resolved"], 1)
        self.assertIn("Hidden: 2 open from quiet hosts, 1 resolved.", html)
        self.assertIn('href="?all=1"', response.content.decode())

    def test_show_all_toggle_brings_everything_back(self):
        response = self.client.get(reverse("fleet:alert_list"), {"all": "1"})
        html = visible_text(response)
        for text in ("msg-twin", "msg-fresh", "msg-quiet", "msg-never", "msg-resolved"):
            self.assertIn(text, html)
        self.assertIn("Show open alerts only", html)
        self.assertIn('<input type="hidden" name="all" value="1">', response.content.decode())

    def test_filters_still_apply_and_keep_the_toggle(self):
        response = self.client.get(reverse("fleet:alert_list"), {"all": "1", "q": "msg-quiet"})
        html = visible_text(response)
        self.assertIn("msg-quiet", html)
        self.assertNotIn("msg-twin", html)
        response = self.client.get(reverse("fleet:alert_list"), {"include_resolved": "on"})
        html = visible_text(response)
        self.assertIn("msg-resolved", html)
        self.assertNotIn("msg-quiet", html)

    def test_host_list_marks_quiet_hosts(self):
        response = self.client.get(reverse("fleet:host_list"))
        self.assertEqual(response.context["quiet_count"], 2)
        self.assertIn("2 agent hosts have not reported for over a day.", visible_text(response))


class PlatformLabelTests(Base):
    def test_label_sets(self):
        class Stub:
            pass

        stub = Stub()
        self.assertEqual(host_platform(stub), "firecracker")  # no field: today's text
        self.assertIs(platform_labels(stub), PLATFORM_LABELS["firecracker"])
        stub.platform = "containers"
        self.assertIs(platform_labels(stub), PLATFORM_LABELS["containers"])
        stub.platform = "simulated"
        self.assertIs(platform_labels(stub), PLATFORM_LABELS["firecracker"])
        other = Stub()
        other.platform = "firecracker"
        self.assertIs(labels_for_hosts([stub, other]), PLATFORM_LABELS["firecracker"])
        mixed = Stub()
        mixed.platform = "containers"
        self.assertIs(labels_for_hosts([mixed, other]), MIXED_LABELS)
        self.assertIs(labels_for_hosts([mixed]), PLATFORM_LABELS["containers"])
        for text in PLATFORM_LABELS["containers"].values():
            self.assertNotIn("balloon", text.lower())
            self.assertNotIn("reclaimed", text.lower())

    def test_firecracker_host_keeps_todays_text(self):
        host = agent_host(self.ws, "fc-real", seen_ago=timedelta(minutes=1))
        agent_vm(host, "vm-0001")
        html = visible_text(self.client.get(host.get_absolute_url()))
        for text in ("Held by balloons", "Firecracker process RSS", ">Backed</th>", "Ballooned"):
            self.assertIn(text, html)

    def test_containers_host_never_talks_about_balloons(self):
        if not HAS_PLATFORM:
            self.skipTest("Host.platform is not in this build")
        host = agent_host(self.ws, "ctr-real", seen_ago=timedelta(minutes=1), platform="containers")
        vm = agent_vm(host, "web-1")
        for url in (host.get_absolute_url(), vm.get_absolute_url(), reverse("fleet:host_list"),
                    reverse("fleet:dashboard")):
            html = visible_text(self.client.get(url))
            self.assertNotIn("held by balloon", html.lower(), url)
            self.assertNotIn("reclaimed", html.lower(), url)
            self.assertNotIn("Firecracker process RSS", html, url)
        detail = visible_text(self.client.get(host.get_absolute_url()))
        self.assertIn("Container memory in use (memory.current)", detail)
        self.assertIn("Limits (memory.high)", detail)
        self.assertIn("Limits lowered by", detail)
        vm_page = visible_text(self.client.get(vm.get_absolute_url()))
        self.assertIn("Limit (memory.high)", vm_page)
        self.assertIn("Container memory in use (memory.current) at tick", vm_page)
        self.assertIn("Real container", vm_page)

    def test_agent_vm_page_says_it_is_real(self):
        host = agent_host(self.ws, "fc-real-2", seen_ago=timedelta(minutes=1))
        vm = agent_vm(host, "vm-0002")
        html = visible_text(self.client.get(vm.get_absolute_url()))
        self.assertIn("Real microVM", html)
        self.assertIn("over the last two hours of reports", html)
        self.assertNotIn("simulated hours", html)


class SimulatedAgentLabelTests(Base):
    def test_simulate_mode_agent_is_never_called_real(self):
        if not HAS_PLATFORM:
            self.skipTest("Host.platform not present")
        host = agent_host(self.ws, "sim-agent", seen_ago=timedelta(minutes=1), platform="simulated")
        vm = agent_vm(host, "vm-0009")
        vm_page = visible_text(self.client.get(vm.get_absolute_url()))
        self.assertIn("Simulated by the agent", vm_page)
        self.assertNotIn("Real microVM", vm_page)
        host_page = visible_text(self.client.get(host.get_absolute_url()))
        self.assertIn("running in --simulate mode", host_page)
        self.assertNotIn("A real host whose agent", host_page)


class LabPageOrderTests(Base):
    def test_summary_comes_first_then_the_runs_then_the_live_hosts(self):
        response = self.client.get(reverse("fleet:lab:page"))
        html = response.content.decode("utf-8")
        order = ['id="lab-summary"', 'id="runs-c-and-d-combined"', 'id="run-result"', 'id="recorded"', 'id="live"']
        positions = [html.index(marker) for marker in order]
        self.assertEqual(positions, sorted(positions))
        summary = unescape(html[positions[0]:html.index("</section>", positions[0])])
        self.assertIn("What the runs showed, and what they did not", summary)
        self.assertIn("Not shown.", summary)
        self.assertIn("A memory saving at equal work", summary)
        if response.context["crossover"]["available"]:
            self.assertIn("about a quarter less host memory", summary)
            self.assertIn("about 29%", summary)
        # The combined verdict and its exact number stay in their own card, next to the caveats.
        self.assertNotIn("24.9%", summary)
        self.assertNotIn("SUCCESS", summary)
        self.assertNotIn(chr(0x2014), html)

    def test_run_e_card_follows_the_summary_when_run_e_is_chosen(self):
        for name in ("fc-e-static", "fc-e-managed"):
            Host.objects.create(workspace=self.ws, name=name, total_memory_mib=7168, source=Host.Source.AGENT)
        response = self.client.get(reverse("fleet:lab:page"), {"static": "fc-e-static", "managed": "fc-e-managed"})
        html = response.content.decode("utf-8")
        self.assertIsNotNone(response.context["run_e"])
        self.assertLess(html.index('id="lab-summary"'), html.index('id="run-e-verdict"'))
        self.assertLess(html.index('id="run-e-verdict"'), html.index('id="runs-c-and-d-combined"'))
        if response.context["run_e"]["available"]:
            summary = unescape(html[html.index('id="lab-summary"'):html.index('id="run-e-verdict"')])
            self.assertIn(response.context["run_e"]["lowest_text"], summary)
