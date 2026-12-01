import json
import math
from unittest import mock

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase, override_settings
from django.urls import reverse

from accounts.models import Membership
from accounts.workspace import SESSION_KEY, ensure_personal_workspace
from benchmarks.forms import BenchmarkFilterForm, BenchmarkForm
from benchmarks.models import BenchmarkResult, BenchmarkRun
from benchmarks.runner import run_benchmark
from engine.catalog import SCENARIOS, STRATEGIES

User = get_user_model()

TINY = {"vm_count": 4, "duration_ticks": 90, "host_memory_gib": 32, "seed": 3}


def make_run(workspace, name="Tiny run", scenario="web_mix", execute=True, **overrides):
    params = {**TINY, **overrides}
    run = BenchmarkRun.objects.create(workspace=workspace, name=name, scenario=scenario, **params)
    if execute:
        run_benchmark(run)
        run.refresh_from_db()
    return run


class BenchmarkTestBase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("owner", password="pw-owner-123")
        cls.workspace = ensure_personal_workspace(cls.owner).workspace
        cls.other = User.objects.create_user("other", password="pw-other-123")
        cls.other_workspace = ensure_personal_workspace(cls.other).workspace
        cls.bench = make_run(cls.workspace, name="Web mix tiny")
        cls.other_run = make_run(cls.other_workspace, name="Someone else", execute=False)

    def setUp(self):
        cache.clear()
        self.client.force_login(self.owner)


class RunnerTests(BenchmarkTestBase):
    def test_tiny_run_creates_five_finite_results(self):
        self.assertEqual(self.bench.status, BenchmarkRun.Status.DONE, self.bench.error)
        self.assertIsNotNone(self.bench.runtime_ms)
        results = list(self.bench.results.all())
        self.assertEqual(sorted(r.strategy for r in results), sorted(STRATEGIES))
        for result in results:
            for field in ("mean_reclaimed_mib", "peak_committed_mib", "effective_density", "density_gain_pct",
                          "p99_latency_ms", "p99_inflation_pct", "squeeze_rate"):
                self.assertTrue(math.isfinite(getattr(result, field)), (result.strategy, field))
            self.assertIn("committed_mib", result.timeseries)
            self.assertTrue(result.timeseries["tick"])
        memoryos = self.bench.results.get(strategy="memoryos")
        self.assertIsNotNone(memoryos.forecast_miss_rate)

    def test_failure_sets_status_failed(self):
        run = make_run(self.workspace, name="Broken", execute=False)
        with mock.patch("benchmarks.runner.run_comparison", side_effect=RuntimeError("engine exploded")), \
                self.assertLogs("benchmarks.runner", "ERROR"):
            returned = run_benchmark(run)
        run.refresh_from_db()
        self.assertIs(returned, run)
        self.assertEqual(run.status, BenchmarkRun.Status.FAILED)
        self.assertIn("engine exploded", run.error)
        self.assertFalse(run.results.exists())


class FormTests(TestCase):
    def valid_data(self, **overrides):
        data = {
            "name": "Form run", "scenario": "ai_sandboxes", "vm_count": 8, "host_memory_gib": 64,
            "duration_ticks": 360, "seed": 1, "risk_budget_pct": 2.5, "headroom_pct": 10,
        }
        data.update(overrides)
        return data

    def test_valid_form_converts_percent_to_fraction(self):
        form = BenchmarkForm(self.valid_data())
        self.assertTrue(form.is_valid(), form.errors)
        run = form.save(commit=False)
        self.assertAlmostEqual(run.risk_budget, 0.025)
        self.assertEqual(run.duration_ticks, 360)

    def test_out_of_range_values_rejected(self):
        for field, value in (("vm_count", 2), ("vm_count", 81), ("host_memory_gib", 8), ("risk_budget_pct", 25),
                             ("risk_budget_pct", 0.01), ("headroom_pct", 60), ("duration_ticks", 999)):
            form = BenchmarkForm(self.valid_data(**{field: value}))
            self.assertFalse(form.is_valid(), (field, value))
            self.assertIn(field, form.errors)

    def test_filter_form(self):
        form = BenchmarkFilterForm({"q": "web", "scenario": "web_mix", "status": "done"})
        self.assertTrue(form.is_valid())
        self.assertFalse(BenchmarkFilterForm({"scenario": "nope"}).is_valid())


class AccessTests(BenchmarkTestBase):
    def test_anonymous_redirected_to_login(self):
        self.client.logout()
        for url in (
            reverse("benchmarks:list"),
            reverse("benchmarks:create"),
            reverse("benchmarks:detail", args=[self.bench.pk]),
            reverse("benchmarks:export_csv", args=[self.bench.pk]),
            reverse("benchmarks:export_json", args=[self.bench.pk]),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertTrue(response["Location"].startswith("/accounts/login/"), url)

    def test_other_workspace_is_404(self):
        for name in ("benchmarks:detail", "benchmarks:export_csv", "benchmarks:export_json"):
            self.assertEqual(self.client.get(reverse(name, args=[self.other_run.pk])).status_code, 404, name)
        response = self.client.post(reverse("benchmarks:explain", args=[self.other_run.pk]))
        self.assertEqual(response.status_code, 404)
        for name in ("benchmarks_api:results", "benchmarks_api:timeseries"):
            response = self.client.get(reverse(name, args=[self.other_run.pk]))
            self.assertEqual(response.status_code, 404)
            self.assertEqual(response.json()["error"], "not_found")

    def test_other_workspace_runs_not_listed(self):
        response = self.client.get(reverse("benchmarks:list"))
        self.assertContains(response, "Web mix tiny")
        self.assertNotContains(response, "Someone else")

    def _as_viewer(self):
        viewer = User.objects.create_user("viewer", password="pw-viewer-123")
        Membership.objects.create(user=viewer, workspace=self.workspace, role=Membership.Role.VIEWER)
        self.client.force_login(viewer)
        self.client.post(reverse("accounts:switch_workspace"), {"workspace_id": self.workspace.pk})
        self.assertEqual(self.client.session[SESSION_KEY], self.workspace.pk)

    def test_viewer_post_is_403(self):
        self._as_viewer()
        count = BenchmarkRun.objects.count()
        response = self.client.post(reverse("benchmarks:create"), {"name": "x", "scenario": "web_mix"})
        self.assertEqual(response.status_code, 403)
        self.assertEqual(BenchmarkRun.objects.count(), count)
        response = self.client.post(reverse("benchmarks:explain", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 403)
        # Viewers can still read.
        self.assertEqual(self.client.get(reverse("benchmarks:detail", args=[self.bench.pk])).status_code, 200)
        self.assertEqual(self.client.get(reverse("benchmarks:list")).status_code, 200)


class PageTests(BenchmarkTestBase):
    def test_list_renders_with_aggregation(self):
        response = self.client.get(reverse("benchmarks:list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Across your benchmarks")
        aggregates = response.context["aggregates"]
        self.assertEqual([row["strategy"] for row in aggregates], list(STRATEGIES))
        self.assertTrue(all(row["runs"] == 1 for row in aggregates))
        static = aggregates[0]
        self.assertAlmostEqual(static["avg_gain"], 0.0)
        self.assertContains(response, "Run a benchmark")

    def test_list_filters(self):
        make_run(self.workspace, name="Batch thing", scenario="batch_heavy", execute=False)
        response = self.client.get(reverse("benchmarks:list"), {"q": "batch"})
        self.assertContains(response, "Batch thing")
        self.assertNotContains(response, "Web mix tiny")
        response = self.client.get(reverse("benchmarks:list"), {"scenario": "web_mix", "status": "done"})
        self.assertContains(response, "Web mix tiny")
        self.assertNotContains(response, "Batch thing")
        response = self.client.get(reverse("benchmarks:list"), {"status": "pending"})
        self.assertContains(response, "Batch thing")
        self.assertNotContains(response, "Web mix tiny")

    def test_create_get_has_defaults(self):
        response = self.client.get(reverse("benchmarks:create"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "AI sandboxes, 32 VMs")
        self.assertEqual(response.context["form"].initial["vm_count"], 32)

    def test_create_post_runs_and_redirects(self):
        data = {
            "name": "Posted run", "scenario": "batch_heavy", "vm_count": 4, "host_memory_gib": 16,
            "duration_ticks": 360, "seed": 2, "risk_budget_pct": 2, "headroom_pct": 10,
        }
        response = self.client.post(reverse("benchmarks:create"), data)
        run = BenchmarkRun.objects.get(name="Posted run")
        self.assertRedirects(response, run.get_absolute_url())
        self.assertEqual(run.workspace, self.workspace)
        self.assertEqual(run.created_by, self.owner)
        self.assertEqual(run.status, BenchmarkRun.Status.DONE)
        self.assertEqual(run.results.count(), 5)
        self.assertAlmostEqual(run.risk_budget, 0.02)

    def test_create_post_invalid_shows_errors(self):
        response = self.client.post(reverse("benchmarks:create"), {"name": "", "vm_count": 500})
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.context["form"].errors)
        self.assertFalse(BenchmarkRun.objects.filter(vm_count=500).exists())

    def test_detail_renders_results_and_charts(self):
        response = self.client.get(reverse("benchmarks:detail", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "MemoryOS against the best baseline")
        self.assertContains(response, "row-highlight")
        self.assertContains(response, 'data-vega-spec="spec-committed"')
        self.assertContains(response, reverse("benchmarks_api:timeseries", args=[self.bench.pk]))
        self.assertContains(response, "Explain these results")
        self.assertContains(response, "digital twin")
        self.assertEqual(len(response.context["rows"]), 5)

    def test_detail_of_failed_run(self):
        run = make_run(self.workspace, name="Failed one", execute=False)
        run.status = BenchmarkRun.Status.FAILED
        run.error = "Boom"
        run.save()
        response = self.client.get(reverse("benchmarks:detail", args=[run.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "The simulation failed")


class ExportTests(BenchmarkTestBase):
    def test_csv_export(self):
        response = self.client.get(reverse("benchmarks:export_csv", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response["Content-Type"].startswith("text/csv"))
        self.assertIn(f"memoryos-benchmark-{self.bench.pk}.csv", response["Content-Disposition"])
        self.assertIn("attachment", response["Content-Disposition"])
        lines = response.content.decode().strip().splitlines()
        comments = [line for line in lines if line.startswith("#")]
        data = [line for line in lines if not line.startswith("#")]
        self.assertTrue(any("seed: 3" in line for line in comments))
        self.assertTrue(data[0].startswith("strategy,label"))
        self.assertEqual(len(data), 6)

    def test_json_export(self):
        response = self.client.get(reverse("benchmarks:export_json", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertIn("attachment", response["Content-Disposition"])
        payload = json.loads(response.content)
        self.assertTrue(payload["metadata"]["simulated"])
        self.assertEqual(payload["metadata"]["seed"], 3)
        self.assertIn("generated_at", payload["metadata"])
        self.assertEqual(len(payload["results"]), 5)
        self.assertNotIn("timeseries", payload["results"][0])
        response = self.client.get(reverse("benchmarks:export_json", args=[self.bench.pk]), {"include": "timeseries"})
        self.assertIn("timeseries", json.loads(response.content)["results"][0])


class ApiTests(BenchmarkTestBase):
    def test_anonymous_gets_401_json(self):
        self.client.logout()
        for name in ("benchmarks_api:results", "benchmarks_api:timeseries"):
            response = self.client.get(reverse(name, args=[self.bench.pk]))
            self.assertEqual(response.status_code, 401)
            self.assertEqual(response.json()["error"], "authentication_required")

    def test_results_shape(self):
        response = self.client.get(reverse("benchmarks_api:results", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["meta"]["run"], self.bench.pk)
        self.assertEqual(len(payload["rows"]), 5)
        expected = {"strategy", "label", "density_gain_pct", "p99_inflation_pct", "squeeze_rate_pct",
                    "mean_reclaimed_gib", "oom_kills", "slo_met"}
        for row in payload["rows"]:
            self.assertEqual(set(row), expected)
        self.assertEqual(payload["rows"][-1]["strategy"], "memoryos")

    def test_timeseries_shape(self):
        response = self.client.get(reverse("benchmarks_api:timeseries", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 200)
        rows = response.json()["rows"]
        self.assertTrue(rows)
        self.assertEqual({"minute", "strategy", "label", "committed_gib", "used_gib"}, set(rows[0]))
        self.assertEqual({row["strategy"] for row in rows}, set(STRATEGIES))
        self.assertNotIn(b"NaN", response.content)


class ExplainTests(BenchmarkTestBase):
    def test_explain_stores_summary_via_template(self):
        with mock.patch("intelligence.llm.llm_configured", return_value=False):
            response = self.client.post(reverse("benchmarks:explain", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 302)
        self.bench.refresh_from_db()
        summary = self.bench.ai_summary
        self.assertTrue(summary["text"])
        self.assertEqual(summary["route"], "template")
        self.assertTrue(summary["verified"])
        detail = self.client.get(reverse("benchmarks:detail", args=[self.bench.pk]))
        self.assertContains(detail, "Numbers verified")

    def test_explain_requires_post(self):
        response = self.client.get(reverse("benchmarks:explain", args=[self.bench.pk]))
        self.assertEqual(response.status_code, 405)

    def test_explain_rate_limited(self):
        with mock.patch("benchmarks.views.ai_allowed", return_value=(False, 30)), \
                mock.patch("benchmarks.views.explain") as explain:
            response = self.client.post(reverse("benchmarks:explain", args=[self.bench.pk]), follow=True)
        explain.assert_not_called()
        self.assertContains(response, "limit for AI requests")


class ReviewFixTests(BenchmarkTestBase):
    def test_committed_chart_legend_and_tooltip_use_display_names(self):
        from benchmarks.views import chart_specs

        committed = chart_specs(self.bench)["committed"]
        color = committed["encoding"]["color"]
        self.assertEqual(color["field"], "strategy")  # the fixed strategy palette is keyed by strategy
        expr = color["legend"]["labelExpr"]
        for key, label in STRATEGIES.items():
            self.assertIn(json.dumps(key), expr)
            self.assertIn(json.dumps(label), expr)
        self.assertEqual(committed["encoding"]["tooltip"][0]["field"], "label")

    def test_reproduce_box_uses_the_form_units(self):
        response = self.client.get(reverse("benchmarks:detail", args=[self.bench.pk]))
        self.assertContains(response, "<dt>Risk budget</dt><dd>2%</dd>", html=True)
        self.assertNotContains(response, "<dd>0.02</dd>", html=True)
        self.assertContains(response, SCENARIOS["web_mix"])

    @override_settings(MEMORYOS_SIMULATION_RATE_LIMITS={"user": [(1, 60)], "workspace": [(100, 60)]})
    def test_benchmark_create_is_rate_limited(self):
        data = {"name": "Quick", "scenario": "web_mix", "vm_count": 4, "host_memory_gib": 32,
                "duration_ticks": 360, "seed": 1, "risk_budget_pct": 2.0, "headroom_pct": 10.0}
        self.assertEqual(self.client.post(reverse("benchmarks:create"), data).status_code, 302)
        count = BenchmarkRun.objects.count()
        response = self.client.post(reverse("benchmarks:create"), data)
        self.assertEqual(response.status_code, 429)
        self.assertContains(response, "Too many simulations", status_code=429)
        self.assertEqual(BenchmarkRun.objects.count(), count)

