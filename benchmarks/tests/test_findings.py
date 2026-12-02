"""Benchmark pages lead with what a run shows: where MemoryOS wins, and where a baseline does."""

from html import unescape

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from accounts.workspace import ensure_personal_workspace
from benchmarks.models import BenchmarkResult, BenchmarkRun
from benchmarks.views import chart_specs, list_findings, run_findings

User = get_user_model()


def row(strategy, label, reclaimed, gain, p99, slo, ooms=0):
    return {
        "strategy": strategy, "label": label, "mean_reclaimed_gib": reclaimed, "density_gain_pct": gain,
        "p99_inflation_pct": p99, "slo_met": slo, "oom_kills": ooms,
    }


# Shaped like the committed AI sandboxes run: MemoryOS is densest among strategies that meet the SLO.
SANDBOXES = [
    row("static", "Static allocation", 0.0, 0.0, 0.0, True),
    row("reactive_balloon", "Reactive balloon (fixed headroom)", 50.6, 100.9, 6.0, False),
    row("free_page_reporting", "Free page reporting", 20.0, 40.4, 0.0, True),
    row("pressure_feedback", "Pressure feedback (PSI driven)", 49.4, 93.1, 5.7, False),
    row("memoryos", "MemoryOS (forecast + risk budget)", 38.2, 75.9, 1.0, True),
]
# Shaped like the web and API run: a baseline that meets the SLO beats MemoryOS on both memory numbers.
WEB = [
    row("static", "Static allocation", 0.0, 0.0, 0.0, True),
    row("reactive_balloon", "Reactive balloon (fixed headroom)", 28.0, 80.0, 2.0, True),
    row("free_page_reporting", "Free page reporting", 15.0, 30.0, 0.0, True),
    row("pressure_feedback", "Pressure feedback (PSI driven)", 29.2, 86.5, 2.5, True),
    row("memoryos", "MemoryOS (forecast + risk budget)", 27.5, 71.3, 0.4, True),
]


def kinds(findings):
    return [item["kind"] for item in findings]


class RunFindingsTests(SimpleTestCase):
    def test_a_win_says_so_and_names_the_baselines_that_paid_in_latency(self):
        findings = run_findings(SANDBOXES)
        texts = " ".join(item["text"] for item in findings)
        self.assertEqual(findings[0]["kind"], "result")
        self.assertIn("MemoryOS met the SLO: p99 latency +1.0% against a 5% budget", texts)
        self.assertIn("Among strategies that met the SLO, MemoryOS reached the highest density gain: 75.9% against "
                      "40.4% for free page reporting.", texts)
        self.assertIn("Reactive balloon (fixed headroom) reclaimed more (50.6 GiB against 38.2 GiB) but missed the "
                      "SLO (p99 +6.0%).", texts)
        # Free page reporting added less latency: that is said too.
        self.assertIn("Free page reporting added less latency (+0.0% against +1.0%)", texts)
        self.assertIn("tradeoff", kinds(findings))
        self.assertIn("win", kinds(findings))
        self.assertIn("All of this is simulated.", findings[-1]["text"])

    def test_a_loss_is_said_first_after_the_slo_line(self):
        findings = run_findings(WEB)
        self.assertEqual(kinds(findings)[:3], ["result", "loss", "loss"])
        self.assertNotIn("win", kinds(findings))
        self.assertIn("Pressure feedback (PSI driven) also met the SLO and did better on memory: density gain 86.5% "
                      "against 71.3%, reclaimed 29.2 GiB against 27.5 GiB.", findings[1]["text"])
        self.assertIn("Reactive balloon", findings[2]["text"])
        self.assertNotIn("highest density gain", " ".join(item["text"] for item in findings))

    def test_memoryos_missing_the_slo_is_a_loss(self):
        rows = [dict(r) for r in SANDBOXES]
        rows[-1].update(p99_inflation_pct=7.5, slo_met=False)
        findings = run_findings(rows)
        self.assertEqual(findings[0]["kind"], "miss")
        self.assertIn("MemoryOS missed the SLO", findings[0]["text"])

    def test_no_memoryos_row(self):
        self.assertIsNone(run_findings(SANDBOXES[:-1]))

    def test_list_findings_read_averages_with_the_slo_record(self):
        aggregates = [
            {"strategy": "memoryos", "label": "MemoryOS", "runs": 2, "avg_gain": 73.6, "slo_runs": 2},
            {"strategy": "reactive_balloon", "label": "Reactive balloon", "runs": 2, "avg_gain": 100.9, "slo_runs": 1},
            {"strategy": "pressure_feedback", "label": "Pressure feedback", "runs": 2, "avg_gain": 93.1,
             "slo_runs": 2},
            {"strategy": "static", "label": "Static", "runs": 2, "avg_gain": 0.0, "slo_runs": 2},
        ]
        lines = list_findings(aggregates)
        texts = [line["text"] for line in lines]
        self.assertEqual(texts[0], "MemoryOS met the SLO in 2 of 2 runs, with an average density gain of 73.6%.")
        self.assertIn("Reactive balloon averaged a higher density gain (100.9%) but met the SLO in only 1 of 2.",
                      texts)
        self.assertIn("Pressure feedback averaged a higher density gain (93.1%) and met the SLO in every run, so it "
                      "beats MemoryOS here.", texts)
        self.assertEqual(kinds(lines)[1:3], ["context", "loss"])
        self.assertEqual(list_findings([]), [])


class PageTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.owner = User.objects.create_user("bench-owner", password="pw-owner-123")
        cls.workspace = ensure_personal_workspace(cls.owner).workspace
        cls.web_run = BenchmarkRun.objects.create(
            workspace=cls.workspace, name="Web shaped", scenario="web_mix", vm_count=4, duration_ticks=90,
            host_memory_gib=32, seed=3, status=BenchmarkRun.Status.DONE,
        )
        for item in WEB:
            BenchmarkResult.objects.create(
                run=cls.web_run, strategy=item["strategy"], mean_reclaimed_mib=item["mean_reclaimed_gib"] * 1024,
                peak_committed_mib=10_000, effective_density=1.0, density_gain_pct=item["density_gain_pct"],
                p99_latency_ms=10.0, p99_inflation_pct=item["p99_inflation_pct"], squeeze_rate=0.001,
                oom_kills=0, emergency_deflates=0, host_overflow_ticks=0, slo_met=item["slo_met"],
            )

    def setUp(self):
        cache.clear()
        self.client.force_login(self.owner)

    def test_detail_leads_with_the_findings_and_shows_the_loss(self):
        response = self.client.get(reverse("benchmarks:detail", args=[self.web_run.pk]))
        html = unescape(response.content.decode("utf-8"))
        findings = html.index("data-run-findings")
        self.assertLess(findings, html.index("MemoryOS against the best baseline that meets the SLO"))
        self.assertLess(findings, html.index("data-results-table"))
        self.assertIn("Baseline ahead", html)
        self.assertIn("On this run a simpler baseline gave more memory within the SLO.", html)
        self.assertIn('class="table table-fit"', html)
        self.assertIn('data-vega-spec="spec-tradeoff"', html)
        self.assertNotIn(chr(0x2014), html)

    def test_tradeoff_chart_draws_the_latency_budget(self):
        spec = chart_specs(self.web_run)["tradeoff"]
        rule = spec["layer"][0]
        self.assertEqual(rule["mark"]["type"], "rule")
        self.assertEqual(rule["data"]["values"][0]["budget"], 5.0)
        points = spec["layer"][2]
        self.assertEqual(points["encoding"]["x"]["field"], "p99_inflation_pct")
        self.assertEqual(points["encoding"]["y"]["field"], "mean_reclaimed_gib")

    def test_list_page_summarises_wins_and_losses(self):
        response = self.client.get(reverse("benchmarks:list"))
        html = unescape(response.content.decode("utf-8"))
        self.assertLess(html.index("data-list-findings"), html.index("Across your benchmarks"))
        self.assertIn("MemoryOS met the SLO in 1 of 1 run, with an average density gain of 71.3%.", html)
        self.assertIn("Pressure feedback (PSI driven) averaged a higher density gain (86.5%) and met the SLO in every "
                      "run, so it beats MemoryOS here.", html)
