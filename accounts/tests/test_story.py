"""The public 'Why MemoryOS' page at /why/ and the links to it."""

import csv
import json
import shutil
import tempfile
from html import unescape
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse

from accounts import story
from fleet.models import Host
from fleet.tests.helpers import make_twin, make_user

E2B_URL = "https://status.e2b.dev/incidents/01KT4JAXRXFXQF557YYQV8EG5P/write-up"
FLY_URL = (
    "https://community.fly.io/t/virtio-balloon-overcommit-causing-severe-memory-thrashing-on-8-cpu-8gb-"
    "firecracker-vms/27124"
)
SCALE_EXAMPLE = {
    "machine": "Test laptop, 8 cores",
    "engine_decide_ms": {"100": 1.3, "1000": 13.75, "50000": 297.2},
    "ingest_ms_per_report": {"4": 2.9, "32": 10.3},
    "reports_per_second": 3098,
    "twin_speed": {"vms": 1000, "simulated_hours": 1.0, "wall_seconds": 4.879, "times_real_time": 737.9},
    "notes": ["These are control-plane throughput numbers on simulated telemetry.", "Second note."],
}


class WhyPageTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        self.scale_path = self.tmp / "scale.json"
        patcher = mock.patch.object(story, "SCALE_PATH", self.scale_path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def page(self):
        response = self.client.get(reverse("why"))
        self.assertEqual(response.status_code, 200)
        return response, unescape(response.content.decode("utf-8"))


class PublicAccessTests(WhyPageTestBase):
    def test_signed_out_visitor_sees_the_page(self):
        response, html = self.page()
        self.assertEqual(reverse("why"), "/why/")
        self.assertIn("Why MemoryOS", html)
        # Signed out: no workspace nav, but a way in.
        self.assertNotIn(reverse("fleet:host_list"), html)
        self.assertIn(reverse("accounts:login"), html)
        self.assertIn(reverse("accounts:signup"), html)

    def test_other_pages_still_need_a_sign_in(self):
        for url in (reverse("fleet:dashboard"), reverse("fleet:host_list"), "/no-such-page/"):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 302, url)
            self.assertTrue(response["Location"].startswith("/accounts/login/"), url)

    def test_only_get_and_head_are_allowed(self):
        self.assertEqual(self.client.post(reverse("why")).status_code, 405)
        self.assertEqual(self.client.head(reverse("why")).status_code, 200)

    def test_signed_in_user_sees_console_links(self):
        user, _ws = make_user("reader")
        self.client.force_login(user)
        response, html = self.page()
        self.assertIn(reverse("fleet:dashboard"), html)
        self.assertIn(f'<a href="{reverse("why")}" class="active">Why MemoryOS</a>', response.content.decode())

    def test_sign_in_page_links_here(self):
        for name in ("accounts:login", "accounts:signup"):
            response = self.client.get(reverse(name))
            self.assertContains(response, f'href="{reverse("why")}"')


class StoryContentTests(WhyPageTestBase):
    def test_problem_cites_both_failure_modes_with_short_quotes(self):
        _response, html = self.page()
        self.assertIn(E2B_URL, html)
        self.assertIn(FLY_URL, html)
        self.assertIn("2 June 2026", html)
        # The source hedges ("might have"), so the page keeps the hedge inside the quote.
        self.assertIn("<q>might have also been unexpectedly terminated due to memory pressure</q>", html)
        self.assertIn("<q>severe memory thrashing</q>", html)

    def test_four_steps(self):
        _response, html = self.page()
        for step in ("Measure", "Forecast at a risk budget", "Replay before go-live", "Act or advise"):
            self.assertIn(f"<h3>{step}</h3>", html)

    def test_density_picture_matches_the_committed_search_and_carries_its_caveat(self):
        rows = {}
        with open(Path(settings.BASE_DIR) / "docs" / "evaluation" / "density.csv", newline="") as handle:
            for row in csv.DictReader(handle):
                rows[(row["scenario"], row["strategy"])] = int(row["max_vms"])
        self.assertEqual(story.DENSITY["static"], rows[("ai_sandboxes", "static")])
        self.assertEqual(story.DENSITY["memoryos"], rows[("ai_sandboxes", "memoryos")])
        self.assertEqual(rows[("web_mix", "memoryos")], rows[("web_mix", "reactive_balloon")])  # said on the page
        _response, html = self.page()
        section = html[html.index("data-density"):]
        section = section[:section.index("</section>")]
        self.assertEqual(section.count("vm-tile vm-tile-static"), 23 + 1)  # tiles plus the legend swatch
        self.assertEqual(section.count("vm-tile vm-tile-memoryos"), 57 + 1)
        self.assertEqual(section.count("vm-tile vm-tile-maybe"), 29 - 23 + 1)
        self.assertIn(
            "Simulated; if static is charged only memory it touched, 25 to 29; balloon limits counted as host "
            "memory, which real Firecracker only partly confirmed.",
            section,
        )
        self.assertIn("64 GiB host", section)

    def test_every_proof_number_carries_its_evidence_level(self):
        _response, html = self.page()

        def proof(key):
            start = html.index(f'data-proof="{key}"')
            end = html.find("data-proof=", start + 1)
            return html[start:end if end != -1 else html.index("</section>", start)]

        expected = {
            "calibration": ("Simulated, held-out seeds", "1.98<small>%</small>"),
            "slo": ("Simulated, digital twin", "15<small>of 15 runs</small>"),
            "run-e": ("Real Firecracker, thin evidence", "122<small>MiB</small>"),
            "runs-c-d": ("Real Firecracker, with a caveat", "24.9<small>%</small>"),
        }
        for key, (level, number) in expected.items():
            self.assertIn(level, proof(key), key)
            self.assertIn(number, proof(key), key)
        self.assertIn("about 29% of the work", proof("runs-c-d"))
        self.assertIn("Savings at equal work are unproven.", proof("runs-c-d"))
        self.assertIn("invalid as a memory comparison", proof("run-e"))
        self.assertIn("Partly by construction", proof("slo"))

    def test_next_and_unproven_are_on_the_page(self):
        _response, html = self.page()
        self.assertIn("What is next", html)
        self.assertIn("Not proven yet", html)
        self.assertIn("Memory savings at equal work on real hardware.", html)

    def test_house_style(self):
        _response, html = self.page()
        self.assertNotIn(chr(0x2014), html)  # no em dash
        self.assertNotIn("pre-registered", html)
        self.assertNotIn("style=", html)  # one stylesheet, no inline styles


class ScaleCardTests(WhyPageTestBase):
    def write(self, data):
        self.scale_path.write_text(data if isinstance(data, str) else json.dumps(data))

    def card(self):
        _response, html = self.page()
        card = html[html.index("data-scale-card"):]
        return card[:card.index("</section>")]

    def test_missing_file_says_not_measured_yet(self):
        card = self.card()
        self.assertIn("Not measured yet.", card)
        self.assertNotIn("data-scale-decide", card)

    def test_measured_file_shows_the_50000_vm_decision_and_ingest(self):
        self.write(SCALE_EXAMPLE)
        card = self.card()
        self.assertIn("Engine decision, 50,000 VMs", card)
        self.assertNotIn("one CPU core", card)
        self.assertIn('<div class="kpi-value">297 ms</div>', card)
        self.assertIn("per 10-second interval, 3.0% of it", card)
        self.assertIn("3,098 VM reports/s", card)
        self.assertIn("One VM's telemetry for one 10-second tick counts as one report.", card)
        self.assertIn("1 simulated hour of 1,000 VMs in 4.9 s, about 738x real time", card)
        self.assertIn("100 VMs 1.3 ms; 1,000 VMs 14 ms", card)
        self.assertIn("4 VMs 2.9 ms; 32 VMs 10 ms", card)
        self.assertIn("Test laptop, 8 cores", card)
        self.assertIn("Control-plane timing on simulated telemetry", card)
        self.assertIn("These are control-plane throughput numbers on simulated telemetry.", card)
        self.assertNotIn("Second note.", card)

    def test_one_thread_run_says_one_cpu_core(self):
        self.write(dict(SCALE_EXAMPLE, environment={"thread_limit": 1}))
        self.assertIn("Engine decision, 50,000 VMs, one CPU core", self.card())

    def test_largest_size_is_used_when_50000_was_not_measured(self):
        self.write(dict(SCALE_EXAMPLE, engine_decide_ms={"10000": 67.1, "1000": 13.7}))
        card = self.card()
        self.assertIn("Engine decision, 10,000 VMs", card)
        self.assertIn('<div class="kpi-value">67 ms</div>', card)

    def test_unreadable_or_empty_files_say_so(self):
        self.write("{not json")
        self.assertIn("docs/evaluation/scale.json is not valid JSON.", self.card())
        self.write({"machine": "x"})
        self.assertIn("holds no engine or ingest timing yet", self.card())
        self.write(["a", "list"])
        self.assertIn("does not hold the expected fields", self.card())

    def test_live_file_in_the_repo_renders(self):
        """The committed scale.json, if the scale benchmark has written it, renders without errors."""
        real = Path(settings.BASE_DIR) / "docs" / "evaluation" / "scale.json"
        if not real.exists():
            self.skipTest("docs/evaluation/scale.json has not been written yet")
        shutil.copy(real, self.scale_path)
        card = self.card()
        self.assertIn("data-scale-decide", card)
        self.assertIn("simulated telemetry", card)


class BeyondFirecrackerTests(WhyPageTestBase):
    def test_signed_out_points_to_the_lab(self):
        _response, html = self.page()
        card = html[html.index("data-beyond-card"):]
        card = card[:card.index("</section>")]
        self.assertIn("validation/container_lab/README.md", card)
        self.assertIn("Built", card)
        self.assertIn("it reclaimed page cache only", card)
        self.assertIn("Cloud Hypervisor and QEMU/KVM", card)
        self.assertNotIn("Live in your Console", card)

    def test_signed_in_with_a_containers_host_links_to_it(self):
        if not any(field.name == "platform" for field in Host._meta.get_fields()):
            self.skipTest("Host.platform is not in this build")
        user, ws = make_user("box-owner")
        self.client.force_login(user)
        _response, html = self.page()
        self.assertNotIn("Live in your Console", html)
        host = make_twin(ws, name="ctr-1")
        Host.objects.filter(pk=host.pk).update(platform="containers")
        _response, html = self.page()
        self.assertIn("Live in your Console", html)
        self.assertIn(host.get_absolute_url(), html)
        self.assertIn("Open ctr-1", html)


class ScaleParsingTests(TestCase):
    def test_sizes_parse_loosely(self):
        self.assertEqual(story._by_size({"50,000": 1, "1_000": "x", "bad": 2, "100": {"median": 3}}),
                         {100: 3.0, 50000: 1.0})
        self.assertEqual(story._by_size(None), {})
        self.assertEqual(story._number(True), None)
        self.assertEqual(story._number(float("nan")), None)
