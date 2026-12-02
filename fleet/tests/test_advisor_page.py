"""The capacity advisor page: renders, is workspace scoped, changes nothing, caches, and its helpers add up."""

from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from fleet import advisor
from fleet.models import ControllerDecision, Host, HostSample, MicroVM, VMSample
from fleet.twin_service import advance_host

from .helpers import make_twin, make_user, make_viewer

URL = "/fleet/advisor/"


def make_agent_host(workspace, name, rows, allocated=1024, backed=True, vms=4, reserved=1024, total=7168):
    """An agent host whose VMs reported `rows` ticks of samples (RSS optional)."""
    host = Host.objects.create(
        workspace=workspace, name=name, total_memory_mib=total, reserved_memory_mib=reserved,
        source=Host.Source.AGENT, scenario="", sim_tick=rows,
    )
    samples = []
    for i in range(vms):
        vm = MicroVM.objects.create(host=host, vm_id=f"vm-{i:04d}", workload="web", allocated_mib=allocated, last_seen_tick=rows - 1)
        for tick in range(rows):
            demand = 300 + (tick % 7) * 10
            samples.append(
                VMSample(
                    vm=vm, tick=tick, demand_mib=demand, limit_mib=allocated, resident_mib=demand,
                    backed_mib=(demand + 200) if backed else None,
                )
            )
    VMSample.objects.bulk_create(samples)
    return host


class AdvisorPageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.user, cls.workspace = make_user("advisor-owner")
        cls.twin = make_twin(cls.workspace, name="tw-1", vms=6, seed=3)
        advance_host(cls.twin, 400)

    def setUp(self):
        cache.clear()
        self.client.force_login(self.user)

    def test_url_name_and_login_required(self):
        self.assertEqual(reverse("fleet:advisor"), URL)
        self.client.logout()
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 302)
        self.assertIn("/accounts/login/", response["Location"])

    def test_default_pool_is_the_twin_hosts_and_the_page_shows_every_part(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["option"]["value"], advisor.POOL_TWINS)
        self.assertEqual(response.context["risk_key"], advisor.DEFAULT_RISK)
        for text in (
            "Observe only: this changes nothing on your hosts.",
            "Overcommit ratio at this risk",
            "VMs per host",
            "Backtest: target against realised",
            "Aligned and shuffled",
            "Data used",
            "Arithmetic on your inputs, not a measurement",
            "https://instances.vantage.sh/aws/ec2/m7i.metal-48xl",
            "https://fly.io/learn/ai-sandbox-pricing/",
            "simulated demand",
            "advisor-curve-spec",
        ):
            self.assertContains(response, text)
        advice = response.context["advice"]
        self.assertEqual(advice["pool_vms"], 6)
        self.assertEqual(advice["capacity_mib"], self.twin.usable_memory_mib)
        level = response.context["level"]
        self.assertGreaterEqual(level["n"], 0)
        self.assertIn(level["backtest"]["verdict"], ("met", "near", "missed"))
        self.assertTrue(response.context["simulated"])

    def test_risk_levels_and_bad_risk_falls_back(self):
        response = self.client.get(URL, {"risk": "100"})
        self.assertEqual(response.context["risk"], 1e-2)
        self.assertContains(response, "1 in 100")
        response = self.client.get(URL, {"risk": "7"})
        self.assertEqual(response.context["risk_key"], advisor.DEFAULT_RISK)
        # Lower risk never allows more VMs.
        levels = {row["key"]: row["n"] for row in response.context["levels_all"]}
        self.assertGreaterEqual(levels["100"], levels["1000"])
        self.assertGreaterEqual(levels["1000"], levels["10000"])

    def test_the_page_changes_nothing(self):
        before = (
            VMSample.objects.count(),
            HostSample.objects.count(),
            ControllerDecision.objects.count(),
            list(MicroVM.objects.order_by("pk").values_list("current_limit_mib", flat=True)),
            list(Host.objects.order_by("pk").values_list("sim_tick", "controller_state")),
        )
        self.client.get(URL)
        self.client.get(URL, {"pool": f"host-{self.twin.pk}", "risk": "10000"})
        after = (
            VMSample.objects.count(),
            HostSample.objects.count(),
            ControllerDecision.objects.count(),
            list(MicroVM.objects.order_by("pk").values_list("current_limit_mib", flat=True)),
            list(Host.objects.order_by("pk").values_list("sim_tick", "controller_state")),
        )
        self.assertEqual(before, after)

    def test_post_is_not_allowed(self):
        self.assertEqual(self.client.post(URL).status_code, 405)

    def test_never_loads_controller_state(self):
        from django.db import connection
        from django.test.utils import CaptureQueriesContext

        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.client.get(URL).status_code, 200)
        self.assertFalse([q["sql"] for q in queries.captured_queries if "controller_state" in q["sql"]])

    def test_big_pools_load_a_shorter_window_and_say_so(self):
        self.assertEqual(advisor.history_ticks_for(10), advisor.MAX_HISTORY_TICKS)
        self.assertEqual(advisor.history_ticks_for(1000, budget=2_000_000), 2000)
        self.assertEqual(advisor.history_ticks_for(10**6, budget=2_000_000), advisor.MIN_HISTORY_TICKS)
        with mock.patch.object(advisor, "MAX_POOL_VM_INTERVALS", 6 * 360):
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertIn("big pool: limited to the last", response.content.decode())

    def test_cached_by_host_and_tick(self):
        first = self.client.get(URL)
        self.assertFalse(first.context["from_cache"])
        second = self.client.get(URL, {"risk": "100"})
        self.assertTrue(second.context["from_cache"])
        advance_host(Host.objects.get(pk=self.twin.pk), 6)
        third = self.client.get(URL)
        self.assertFalse(third.context["from_cache"])

    def test_fresh_calculations_are_rate_limited(self):
        with mock.patch.object(advisor, "RATE_LIMIT", (0, 60)):
            response = self.client.get(URL)
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, "Too many fresh calculations", status_code=429)

    def test_viewer_can_read_it(self):
        owner_ws = self.workspace
        self.client.logout()
        make_viewer(self.client, owner_ws, username="advisor-viewer")
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["advice"]["pool_vms"], 6)


class AdvisorScopingTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.workspace = make_user("scope-a")
        self.other_user, self.other_ws = make_user("scope-b")
        self.mine = make_agent_host(self.workspace, "fc-x-static", 400)
        self.theirs = make_agent_host(self.other_ws, "their-secret-host", 400)
        self.client.force_login(self.user)

    def test_other_workspaces_hosts_are_invisible(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertNotContains(response, "their-secret-host")
        values = [o["value"] for o in response.context["options"]]
        self.assertNotIn(f"host-{self.theirs.pk}", values)
        self.assertEqual(self.client.get(URL, {"pool": f"host-{self.theirs.pk}"}).status_code, 404)

    def test_lab_static_groups_use_rss(self):
        response = self.client.get(URL)
        self.assertEqual(response.context["option"]["value"], advisor.POOL_LAB)  # no twin hosts here
        self.assertTrue(response.context["measured"])
        self.assertContains(response, "Firecracker RSS")
        traces, allocations, info = advisor.load_traces([self.mine])
        self.assertEqual(len(traces), 4)
        self.assertEqual(info[0]["measure"], "Firecracker RSS")
        self.assertEqual(traces[0][0], 500.0)  # backed_mib (demand 300 + 200), not demand

    def test_agent_without_rss_uses_demand(self):
        host = make_agent_host(self.workspace, "plain-agent", 120, backed=False, vms=2)
        traces, _allocations, info = advisor.load_traces([host])
        self.assertEqual(info[0]["measure"], "guest demand (no backing reported)")
        self.assertEqual(traces[0][0], 300.0)

    def test_unknown_pool_value_falls_back(self):
        response = self.client.get(URL, {"pool": "nonsense"})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["option"]["value"], advisor.POOL_LAB)


class AdvisorEmptyStateTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.workspace = make_user("empty-owner")
        self.client.force_login(self.user)

    def test_no_hosts(self):
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "no hosts yet")
        self.assertContains(response, "Observe only: this changes nothing on your hosts.")

    def test_twin_without_enough_history(self):
        make_twin(self.workspace, name="tw-new", vms=4)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["advice"])
        self.assertContains(response, "No advice for this pool yet")

    def test_short_history_is_shown_as_weak(self):
        host = make_twin(self.workspace, name="tw-short", vms=4)
        advance_host(host, 120)
        response = self.client.get(URL)
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Weak estimate")
        self.assertContains(response, "Weak at this risk")


class EconomicsTests(TestCase):
    DEFAULTS = {"host_price": 4.389, "host_gib": 768.0, "gib_price": 0.0162}

    def test_ten_points_of_overcommit(self):
        money = advisor.economics(1.1, self.DEFAULTS)
        self.assertTrue(money["gain"])
        self.assertAlmostEqual(money["hosts_saved_per_100"], 100 * (1 - 1 / 1.1))  # about 9.1
        self.assertAlmostEqual(money["host_saving_per_100_year"], 100 * (1 - 1 / 1.1) * 4.389 * 8760)  # about $350k
        self.assertAlmostEqual(money["extra_gib_per_host"], 76.8)
        self.assertAlmostEqual(money["sellable_per_host_year"], 76.8 * 0.0162 * 8760)  # about $10.9k

    def test_no_gain_prices_nothing(self):
        money = advisor.economics(0.95, self.DEFAULTS)
        self.assertFalse(money["gain"])
        self.assertEqual(money["host_saving_per_host_year"], 0.0)
        self.assertEqual(money["sellable_per_host_year"], 0.0)

    def test_parse_inputs(self):
        values, errors = advisor.parse_economics({"host_price": "9.677", "host_gib": "", "gib_price": "abc"})
        self.assertEqual(values["host_price"], 9.677)
        self.assertEqual(values["host_gib"], 768.0)
        self.assertEqual(values["gib_price"], 0.0162)
        self.assertEqual(len(errors), 1)
        _values, errors = advisor.parse_economics({"host_price": "-1", "host_gib": "inf", "gib_price": "1e9"})
        self.assertEqual(len(errors), 3)

    def test_page_uses_the_inputs(self):
        cache.clear()
        user, workspace = make_user("econ-owner")
        host = make_twin(workspace, name="tw-econ", vms=6, seed=4)
        advance_host(host, 400)
        self.client.force_login(user)
        response = self.client.get(URL, {"host_price": "9.677", "gib_price": "oops"})
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "9.677")
        self.assertContains(response, "List price of memory must be a number")
        ratio = response.context["level"]["ratio"]
        expected = advisor.economics(ratio, {"host_price": 9.677, "host_gib": 768.0, "gib_price": 0.0162})
        self.assertEqual(response.context["economics"], expected)


class HelperTests(TestCase):
    def test_rate_text(self):
        self.assertEqual(advisor.rate_text(0.0), "0%")
        self.assertEqual(advisor.rate_text(0.01), "1% (about 1 in 100)")
        self.assertEqual(advisor.rate_text(float("nan")), "n/a")

    def test_replicates_shrink_for_long_histories(self):
        self.assertEqual(advisor.replicates_for(540), 200)
        self.assertEqual(advisor.replicates_for(8640), 50)
        self.assertEqual(advisor.replicates_for(100000), advisor.MIN_REPLICATES)

    def test_per_day_text(self):
        self.assertEqual(advisor.per_day_text(1e-2), "14.4 minutes")
        self.assertEqual(advisor.per_day_text(1e-4), "9 seconds")
