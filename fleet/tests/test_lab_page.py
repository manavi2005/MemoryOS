"""The Real hardware page: live paired hosts, Runs A and B from the recorder CSVs, and each run's stored result."""

import json
import math
import os
import shutil
import tempfile
from datetime import timedelta
from html import unescape
from pathlib import Path
from unittest import mock

from django.urls import NoReverseMatch
from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fleet import lab
from fleet.models import ControllerDecision, Host, MicroVM, VMSample
from policies.models import Certification, Policy

from .helpers import make_user, pass_certification

PAGE = "fleet:lab:page"
API = "fleet_api:lab_live"


def agent_host(workspace, name):
    return Host.objects.create(workspace=workspace, name=name, total_memory_mib=7168, source=Host.Source.AGENT)


def add_vm(host, vm_id, allocated=1024):
    return MicroVM.objects.create(host=host, vm_id=vm_id, workload="web", allocated_mib=allocated, last_seen_tick=0)


def add_sample(vm, tick, at, demand, limit, backed):
    return VMSample.objects.create(
        vm=vm, tick=tick, recorded_at=at, demand_mib=demand, limit_mib=limit, resident_mib=demand, backed_mib=backed
    )


class LabTestBase(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("lab-owner")
        self.client.force_login(self.user)


class LoginTests(TestCase):
    def test_page_requires_login(self):
        response = self.client.get(reverse(PAGE))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(response["Location"].startswith("/accounts/login/"))

    def test_api_requires_login(self):
        response = self.client.get(reverse(API))
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error"], "authentication_required")

    def test_chart_image_requires_login(self):
        response = self.client.get(reverse("fleet:lab:run_c_chart"))
        self.assertEqual(response.status_code, 302)


class EmptyStateTests(LabTestBase):
    def test_renders_without_hosts(self):
        response = self.client.get(reverse(PAGE))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Live: static against MemoryOS on real Firecracker")
        self.assertContains(response, "No paired run to show yet")
        self.assertContains(response, "docs/validation/firecracker-lab.md")
        self.assertNotContains(response, 'id="lab-live"')
        self.assertContains(response, "Real hardware")
        self.assertContains(response, "Recorded: Runs A and B")

    def test_nav_link_is_active_only_on_this_page(self):
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, f'<a href="{reverse(PAGE)}" class="active">Real hardware</a>', html=True)
        self.assertNotContains(response, 'class="active">Hosts</a>')

    def test_unknown_host_names_show_the_empty_state(self):
        agent_host(self.ws, "a-host")
        response = self.client.get(reverse(PAGE), {"static": "a-host", "managed": "missing"})
        self.assertContains(response, "no agent host named missing")
        self.assertContains(response, "Choose the hosts and the go-live tick")


class LivePairTests(LabTestBase):
    def setUp(self):
        super().setUp()
        self.static = agent_host(self.ws, lab.DEFAULT_STATIC_HOST)
        self.managed = agent_host(self.ws, lab.DEFAULT_MANAGED_HOST)
        s_vms = [add_vm(self.static, "vm-0001"), add_vm(self.static, "vm-0002")]
        m_vms = [add_vm(self.managed, "vm-0005"), add_vm(self.managed, "vm-0006")]
        t0 = timezone.now() - timedelta(minutes=5)
        # Ticks 0 and 1 come from an agent that does not report backing; tick 2 is mixed; 3 and 4 are complete.
        for tick in range(5):
            at = t0 + timedelta(seconds=10 * tick)
            for vm in s_vms:
                backed = None if tick < 2 or (tick == 2 and vm.vm_id == "vm-0001") else 400 + 10 * tick
                add_sample(vm, tick, at, demand=300, limit=1024, backed=backed)
            for vm in m_vms:
                backed = None if tick < 2 else 300 + 10 * tick
                add_sample(vm, tick, at + timedelta(milliseconds=5), demand=300, limit=800, backed=backed)
        self.other_user, self.other_ws = make_user("lab-stranger")
        agent_host(self.other_ws, "other-static")
        agent_host(self.other_ws, "other-managed")

    def test_page_renders_with_real_series_and_skips_empty_backing(self):
        response = self.client.get(reverse(PAGE))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'id="lab-live"')
        live = response.context["live"]
        static_ticks = [row["tick"] for row in live["series"]["backed"] if row["group"] == "Static"]
        managed_ticks = [row["tick"] for row in live["series"]["backed"] if row["group"] == "MemoryOS"]
        self.assertEqual(static_ticks, [3, 4])  # tick 2 has one empty reading, so it is skipped
        self.assertEqual(managed_ticks, [2, 3, 4])
        self.assertEqual(len([r for r in live["series"]["in_use"] if r["group"] == "Static"]), 5)
        kpi = live["kpi"]
        self.assertEqual(kpi["static"]["backed_now_mib"], 2 * 440)
        self.assertEqual(kpi["managed"]["backed_now_mib"], 2 * 340)
        self.assertEqual(kpi["managed"]["balloons_now_mib"], 2 * (1024 - 800))
        self.assertEqual(kpi["static"]["balloons_now_mib"], 0)
        # No go-live tick: both means start at the first tick both hosts reported backing (tick 3).
        self.assertEqual(kpi["static"]["backed_mean_mib"], (860 + 880) / 2)
        self.assertEqual(kpi["managed"]["backed_mean_mib"], (660 + 680) / 2)
        self.assertContains(response, "880 MiB")
        self.assertContains(response, "fc-c-static reported host memory backing for every microVM from tick 3")
        self.assertContains(response, "fc-c-managed reported host memory backing for every microVM from tick 2")
        self.assertNotContains(response, "Neither host reported host memory backing")
        self.assertNotContains(response, "left out of the host memory chart and the means")
        # The gap at the start of the window (tick 3 on both hosts) sits next to the mean and the current gap.
        self.assertEqual(kpi["static"]["backed_at_start_tick"], 3)
        self.assertEqual(kpi["managed"]["backed_at_start_tick"], 3)
        self.assertEqual(kpi["diff_at_start_pct"], round((660 / 860 - 1) * 100, 2))
        self.assertContains(response, "Gap in host memory, MemoryOS group against static group")
        self.assertContains(response, "Mean since <span data-kpi=\"window_name\">the start of the window</span>")
        self.assertContains(response, "with the MemoryOS group&#x27;s balloons holding 448 MiB, the gap was -23.3%")
        self.assertContains(response, "so a gap here is not by itself memory MemoryOS saved.")
        self.assertContains(response, "This page cannot run the Phase 1 matched check or count kills.")
        self.assertContains(
            response, "the rule written before the run, applied to the recorder data by analyze_paired_run.py"
        )
        self.assertContains(response, "decided by the Phase 1 matched check, a rule written before the run")
        self.assertContains(response, "This page shows host memory backing for both groups only from")
        self.assertNotContains(response, "pre-registered")
        self.assertNotContains(response, "cost the host less")
        self.assertContains(response, "Both groups run the same workload schedule")
        self.assertContains(response, 'resize: true')
        self.assertContains(response, "lab-live-specs")
        self.assertContains(response, lab.STATIC_COLOR)
        self.assertContains(response, lab.MANAGED_COLOR)
        self.assertContains(response, lab.BALLOON_COLOR)

    def test_go_live_tick_sets_the_window_and_marker(self):
        response = self.client.get(reverse(PAGE), {"live_tick": 4})
        live = response.context["live"]
        self.assertEqual(live["kpi"]["static"]["backed_mean_mib"], 880)
        self.assertEqual(live["kpi"]["managed"]["backed_mean_mib"], 680)
        self.assertEqual(live["kpi"]["diff_mean_pct"], round((680 / 880 - 1) * 100, 2))
        self.assertEqual(len(live["series"]["golive"]), 1)
        self.assertContains(response, "since go-live, tick 4")
        self.assertContains(response, "live_tick=4")
        self.assertEqual(live["kpi"]["diff_at_start_pct"], live["kpi"]["diff_mean_pct"])
        self.assertEqual(live["text"]["window_name"], "go-live")

    def test_gap_at_go_live_uses_the_first_complete_tick_at_or_after_it(self):
        # Go-live at tick 2: the static host's tick 2 has an empty reading, so its first complete tick is 3.
        live = self.client.get(reverse(PAGE), {"live_tick": 2}).context["live"]
        kpi = live["kpi"]
        self.assertEqual(kpi["static"]["backed_at_start_tick"], 3)
        self.assertEqual(kpi["static"]["backed_at_start_mib"], 860)
        self.assertEqual(kpi["managed"]["backed_at_start_tick"], 2)
        self.assertEqual(kpi["managed"]["backed_at_start_mib"], 640)
        self.assertEqual(kpi["diff_at_start_pct"], round((640 / 860 - 1) * 100, 2))
        self.assertEqual(kpi["managed"]["balloons_at_start_mib"], 448)
        self.assertEqual(live["text"]["diff_at_start"], "-25.6%")
        self.assertEqual(
            live["text"]["diff_at_start_note"],
            "At go-live, with the MemoryOS group's balloons holding 448 MiB, the gap was -25.6% "
            "(MemoryOS group 640 MiB, static group 860 MiB), so a gap here is not by itself memory MemoryOS saved.",
        )

    def test_tick_with_a_missing_vm_is_left_out(self):
        # The agent drops a VM's row when it cannot read its stats: tick 4 on the static host has 1 of 2 rows.
        VMSample.objects.filter(vm__host=self.static, vm__vm_id="vm-0002", tick=4).delete()
        live = self.client.get(reverse(PAGE)).context["live"]
        static_ticks = [row["tick"] for row in live["series"]["backed"] if row["group"] == "Static"]
        self.assertEqual(static_ticks, [3])
        kpi = live["kpi"]["static"]
        self.assertEqual(kpi["backed_now_mib"], 860)
        self.assertEqual(kpi["backed_now_tick"], 3)
        self.assertEqual(kpi["backed_mean_mib"], 860)
        self.assertEqual(kpi["backed_mean_ticks"], 1)
        self.assertIn(
            "1 tick on fc-c-static after tick 3 is left out of the host memory chart and the means, because at "
            "that tick not every one of its 2 microVMs reported host memory backing.",
            live["notes"],
        )
        # The in-use series still shows the tick, with the one VM that reported.
        self.assertEqual(len([r for r in live["series"]["in_use"] if r["group"] == "Static"]), 5)

    def test_unknown_go_live_tick_is_noted(self):
        response = self.client.get(reverse(PAGE), {"live_tick": 999})
        self.assertContains(response, "has no sample at tick 999")
        self.assertEqual(response.context["live"]["series"]["golive"], [])

    def test_host_without_samples(self):
        empty = agent_host(self.ws, "fc-empty")
        response = self.client.get(reverse(PAGE), {"static": empty.name, "managed": self.managed.name})
        self.assertEqual(response.status_code, 200)
        kpi = response.context["live"]["kpi"]
        self.assertIsNone(kpi["static"]["backed_now_mib"])
        self.assertIsNone(kpi["diff_mean_pct"])
        self.assertContains(response, "No data yet")

    def test_api_shape(self):
        response = self.client.get(reverse(API), {"static": self.static.name, "managed": self.managed.name})
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(set(payload), {"series", "kpi", "text", "notes", "meta"})
        self.assertEqual(set(payload["series"]), {"backed", "in_use", "balloons", "golive"})
        row = payload["series"]["backed"][0]
        self.assertEqual(set(row), {"t", "time", "tick", "group", "mib", "vms"})
        self.assertIsInstance(row["t"], int)
        self.assertEqual({r["group"] for r in payload["series"]["in_use"]}, {"Static", "MemoryOS"})
        self.assertEqual(payload["series"]["balloons"][-1]["mib"], 448)
        self.assertEqual(payload["kpi"]["static"]["host"], self.static.name)
        self.assertEqual(payload["meta"]["refresh_seconds"], 10)
        for key in ("static_backed_now", "managed_backed_now", "diff_mean", "diff_now", "managed_balloons_now",
                    "diff_at_start", "diff_at_start_note", "window_name", "backing_from"):
            self.assertIn(key, payload["text"])
        self.assertIn("diff_at_start_pct", payload["kpi"])
        # The defaults pick fc-c-static and fc-c-managed.
        self.assertEqual(self.client.get(reverse(API)).status_code, 200)

    def test_api_is_scoped_to_the_workspace(self):
        response = self.client.get(reverse(API), {"static": "other-static", "managed": "other-managed"})
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error"], "not_found")
        response = self.client.get(reverse(API), {"static": self.static.name, "managed": "other-managed"})
        self.assertEqual(response.status_code, 404)
        self.client.force_login(self.other_user)
        response = self.client.get(reverse(API))
        self.assertEqual(response.status_code, 404)

    def test_page_is_scoped_to_the_workspace(self):
        response = self.client.get(reverse(PAGE), {"static": "other-static", "managed": "other-managed"})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["live"])
        self.assertContains(response, "No paired run to show yet")
        self.assertContains(response, "This workspace has no agent host named other-static and other-managed.")
        self.assertNotContains(response, 'id="lab-live"')
        self.assertEqual(response.context["agent_hosts"], [lab.DEFAULT_MANAGED_HOST, lab.DEFAULT_STATIC_HOST])
        self.assertNotContains(response, '<option value="other-static"')
        # The other workspace's owner sees only their own hosts and none of this workspace's data.
        self.client.force_login(self.other_user)
        response = self.client.get(reverse(PAGE), {"static": self.static.name, "managed": self.managed.name})
        self.assertEqual(response.status_code, 200)
        self.assertIsNone(response.context["live"])
        self.assertEqual(response.context["agent_hosts"], ["other-managed", "other-static"])
        self.assertNotContains(response, 'id="lab-live"')
        self.assertNotContains(response, f'<option value="{self.static.name}"')
        self.assertNotContains(response, "880 MiB")

    def test_api_rejects_a_bad_tick_and_a_twin_host(self):
        response = self.client.get(reverse(API), {"live_tick": "soon"})
        self.assertEqual(response.status_code, 400)
        Host.objects.create(workspace=self.ws, name="twin", total_memory_mib=65536, source=Host.Source.SIMULATED)
        response = self.client.get(reverse(API), {"static": "twin", "managed": self.managed.name})
        self.assertEqual(response.status_code, 404)

    def test_api_rejects_the_same_host_twice(self):
        response = self.client.get(reverse(API), {"static": self.managed.name, "managed": self.managed.name})
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()["error"], "same_host")


class SharedStartTests(LabTestBase):
    """Both agents start reporting backing on the same tick, at go-live, as in Run C."""

    def setUp(self):
        super().setUp()
        self.static = agent_host(self.ws, lab.DEFAULT_STATIC_HOST)
        self.managed = agent_host(self.ws, lab.DEFAULT_MANAGED_HOST)
        s_vms = [add_vm(self.static, "vm-0001"), add_vm(self.static, "vm-0002")]
        m_vms = [add_vm(self.managed, "vm-0005"), add_vm(self.managed, "vm-0006")]
        t0 = timezone.now() - timedelta(minutes=5)
        for tick in range(4):
            at = t0 + timedelta(seconds=10 * tick)
            for vm in s_vms:
                add_sample(vm, tick, at, demand=500, limit=1024, backed=None if tick < 2 else 400)
            for vm in m_vms:
                # Balloons stay empty until tick 3.
                add_sample(vm, tick, at + timedelta(milliseconds=5), demand=400, limit=1024 if tick < 3 else 900,
                           backed=None if tick < 2 else 300)

    def test_one_note_and_the_gap_at_go_live(self):
        response = self.client.get(reverse(PAGE), {"live_tick": 2})
        live = response.context["live"]
        merged = [note for note in live["notes"] if note.startswith("Neither host reported host memory backing")]
        self.assertEqual(len(merged), 1)
        self.assertIn("(tick 2 on fc-c-static, tick 2 on fc-c-managed)", merged[0])
        self.assertIn("so this page cannot compare host memory in Phase 1 or run the Phase 1 matched check; "
                      "that check is in the recorder data.", merged[0])
        self.assertFalse([note for note in live["notes"] if "reported host memory backing for every microVM from" in note])
        self.assertEqual(live["kpi"]["diff_at_start_pct"], -25.0)
        self.assertEqual(
            live["text"]["diff_at_start_note"],
            "At go-live, before any balloon moved, the gap was already -25.0% "
            "(MemoryOS group 600 MiB, static group 800 MiB), so a gap here is not by itself memory MemoryOS saved.",
        )
        self.assertEqual(
            live["text"]["backing_from"],
            "This page shows host memory backing only from go-live, because the agents reported Firecracker RSS "
            "only from then.",
        )
        self.assertContains(response, "before any balloon moved, the gap was already -25.0%")
        self.assertContains(response, "only from go-live, because the agents reported Firecracker RSS only from then.")

    def test_without_a_go_live_tick(self):
        live = self.client.get(reverse(API)).json()
        merged = [note for note in live["notes"] if note.startswith("Neither host reported host memory backing")]
        self.assertEqual(len(merged), 1)
        self.assertIn("so this page cannot compare the groups' host memory before then", merged[0])
        self.assertTrue(live["text"]["diff_at_start_note"].startswith("At the start of the window ("))
        self.assertIn("with the MemoryOS group's balloons empty, the gap was already -25.0%",
                      live["text"]["diff_at_start_note"])
        self.assertTrue(live["text"]["backing_from"].startswith("This page shows host memory backing for both groups only from"))
        self.assertEqual(live["text"]["window_name"], "the start of the window")


class RecordedRunTests(LabTestBase):
    def test_means_match_the_committed_csvs(self):
        a = lab.recorded_run("static.csv")
        b = lab.recorded_run("memoryos.csv")
        self.assertIsNotNone(a)
        self.assertIsNotNone(b)
        self.assertEqual(round(a["mean_rss_mib"]), 1669)
        self.assertEqual(round(b["mean_rss_mib"]), 1717)
        self.assertEqual(a["peak_rss_mib"], 2457)
        self.assertEqual(b["peak_rss_mib"], 2283)
        self.assertEqual(round(b["mean_balloon_mib"]), 1322)
        self.assertEqual((a["oom_kills"], b["oom_kills"]), (0, 0))
        self.assertEqual((a["samples"], b["samples"]), (179, 183))

    def test_section_shows_the_verdict_and_numbers(self):
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, "Recorded: Runs A and B")
        self.assertContains(
            response,
            "Failure under the rule written before the run: MemoryOS used 2.9% more host memory on average.",
        )
        self.assertContains(response, "1,669 MiB")
        self.assertContains(response, "1,717 MiB")
        self.assertContains(response, "out of 3,840 MiB allocated")
        self.assertContains(response, "+2.9%")
        self.assertContains(response, "docs/validation/firecracker-results.md")
        self.assertContains(response, "lab-recorded-rss")

    def test_cache_follows_the_file(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp)
        header = "time_utc,epoch_s,vm_id,allocated_mib,fc_rss_mib,balloon_actual_mib,oom_kill_total,serial_oom_kills,killed_steps\n"
        path = tmp / "static.csv"
        path.write_text(header + "t,1,vm-1,1024,100,0,,0,0\nt,1,vm-2,1024,50,0,0,1,0\n")
        with mock.patch.object(lab, "DATA_DIR", tmp):
            first = lab.recorded_run("static.csv")
            self.assertEqual(first["mean_rss_mib"], 150)
            self.assertEqual(first["oom_kills"], 1)
            path.write_text(header + "t,1,vm-1,1024,200,0,2,0,0\nt,1,vm-2,1024,50,0,0,0,1\n")
            stat = path.stat()
            os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
            second = lab.recorded_run("static.csv")
            self.assertEqual(second["mean_rss_mib"], 250)
            self.assertEqual((second["oom_kills"], second["killed_steps"]), (2, 1))
            self.assertIsNone(lab.recorded_run("missing.csv"))


class StoredResultsBase(LabTestBase):
    """Points the page at an empty results folder; tests write run-<letter>/ into it."""

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(lab, "RUNS_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write_results(self, letter, results, summary=False):
        folder = self.tmp / f"run-{letter}"
        folder.mkdir(exist_ok=True)
        (folder / "results.json").write_text(json.dumps(results))
        if summary:
            (folder / "summary.md").write_text("# summary\n")
        return folder


class RunCTests(StoredResultsBase):
    def setUp(self):
        super().setUp()
        self.run_c = self.tmp / "run-c"
        self.run_c.mkdir()

    def test_in_progress_without_results(self):
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, "Run C is in progress or not yet analysed.")
        self.assertContains(
            response,
            "once the rule written before the run has been applied to the recorder data by "
            "validation/firecracker_lab/analyze_paired_run.py",
        )
        self.assertEqual(self.client.get(reverse("fleet:lab:run_c_chart")).status_code, 404)

    def test_shows_the_stored_verdict(self):
        results = {
            "verdict": {"verdict": "PARTIAL", "reasons": ["The reduction was 7.3%: at least 5% but below 15%."],
                        "reduction": 0.0731, "phase1_ratio": 1.012},
            "inputs": {"live_start_utc": "2026-12-01T08:38:41Z", "live_minutes": 60},
            "groups": {
                "S": {"phase1": {"oom_kills": 0, "killed_steps": 0}, "phase2": {"oom_kills": 0, "killed_steps": 0}},
                "M": {"phase1": {"oom_kills": 0, "killed_steps": 0}, "phase2": {"oom_kills": 2, "killed_steps": 1}},
            },
        }
        (self.run_c / "results.json").write_text(json.dumps(results))
        (self.run_c / "paired-run.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
        response = self.client.get(reverse(PAGE))
        self.assertNotContains(response, "Run C is in progress")
        self.assertContains(response, "PARTIAL")
        self.assertContains(response, "7.3%")
        self.assertContains(response, "stored value 0.0731")
        self.assertContains(
            response, "(1 minus MemoryOS mean over static mean; negative means MemoryOS used more)"
        )
        self.assertContains(response, "+1.2%")
        self.assertContains(response, "The reduction was 7.3%: at least 5% but below 15%.")
        run_c = response.context["result"]
        self.assertIsNone(run_c["meaning"])  # only an INVALID verdict gets the sentence on what it means
        managed_phase2 = [row for row in run_c["kills"] if row["group"] == "MemoryOS group" and row["phase"] == "Phase 2"]
        self.assertEqual((managed_phase2[0]["oom_kills"], managed_phase2[0]["killed_steps"]), (2, 1))
        self.assertContains(response, reverse("fleet:lab:run_c_chart"))
        image = self.client.get(reverse("fleet:lab:run_c_chart"))
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertEqual(b"".join(image.streaming_content), b"\x89PNG\r\n\x1a\nfake")

    def test_unreadable_results(self):
        (self.run_c / "results.json").write_text("{not json")
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, "could not be read as JSON")


INVALID_RUN = {
    "verdict": {
        "verdict": "INVALID",
        "reasons": ["In Phase 1 meanM/meanS was 0.6679, 0.3321 away from 1 (the limit is 0.05): the groups were not matched."],
        "reduction": 0.2499, "phase1_ratio": 0.6679,
    },
    "inputs": {"live_start_utc": "2026-12-01T08:38:41Z", "live_minutes": 60},
    "groups": {
        "S": {"phase1": {"oom_kills": 0, "killed_steps": 0}, "phase2": {"oom_kills": 0, "killed_steps": 0}},
        "M": {"phase1": {"oom_kills": 0, "killed_steps": 0, "balloon_actual": {"mean": 0.0, "peak": 0.0}},
              "phase2": {"oom_kills": 0, "killed_steps": 0}},
    },
}


def lab_pair(workspace, letter, start=None, ticks=3):
    """fc-<letter>-static and fc-<letter>-managed, with `ticks` samples from `start` on each (none without a start)."""
    static = agent_host(workspace, f"fc-{letter}-static")
    managed = agent_host(workspace, f"fc-{letter}-managed")
    if start is not None:
        for host, vm_id in ((static, "vm-0005"), (managed, "vm-0001")):
            vm = add_vm(host, vm_id)
            for tick in range(ticks):
                add_sample(vm, tick, start + timedelta(seconds=10 * tick), demand=300, limit=1024, backed=400)
    return static, managed


class RunPickerTests(StoredResultsBase):
    """Lettered pairs of agent hosts are listed as runs; the newest one with samples opens by default."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        lab_pair(self.ws, "c", start=now - timedelta(hours=3))
        lab_pair(self.ws, "d", start=now - timedelta(minutes=30))
        agent_host(self.ws, "fc-lab")  # not named as a lab pair
        agent_host(self.ws, "fc-e-static")  # half a pair is not a run

    def test_lists_the_pairs_and_opens_the_newest_run(self):
        response = self.client.get(reverse(PAGE))
        runs = response.context["runs"]
        self.assertEqual([run["label"] for run in runs], ["Run C", "Run D"])
        self.assertEqual([run["active"] for run in runs], [False, True])
        self.assertEqual((response.context["static_name"], response.context["managed_name"]),
                         ("fc-d-static", "fc-d-managed"))
        self.assertEqual(response.context["live"]["meta"]["managed_host"], "fc-d-managed")
        self.assertContains(response, 'aria-label="Lab runs"')
        self.assertContains(response, "?static=fc-c-static&amp;managed=fc-c-managed")
        self.assertContains(response, 'aria-current="page" title="fc-d-static against fc-d-managed">Run D</a>')
        self.assertContains(response, "<strong>Run D.</strong>")
        self.assertEqual(response.context["result"]["label"], "Run D")

    def test_explicit_hosts_still_choose_the_pair(self):
        response = self.client.get(reverse(PAGE), {"static": "fc-c-static", "managed": "fc-c-managed"})
        self.assertEqual(response.context["live"]["meta"]["static_host"], "fc-c-static")
        self.assertEqual([run["active"] for run in response.context["runs"]], [True, False])
        self.assertEqual(response.context["result"]["label"], "Run C")
        self.assertContains(response, "Run C result")
        # Any two agent hosts still work; they are not a lettered run, so no tab is active and no result is shown.
        response = self.client.get(reverse(PAGE), {"static": "fc-lab", "managed": "fc-d-managed"})
        self.assertEqual(response.context["live"]["meta"]["static_host"], "fc-lab")
        self.assertFalse(any(run["active"] for run in response.context["runs"]))
        self.assertIsNone(response.context["result"])
        self.assertContains(response, "These two hosts are not such a pair")

    def test_default_is_the_newest_run_with_samples(self):
        # A pair with no samples is listed but not opened; neither is an older run with a later letter.
        lab_pair(self.ws, "f")
        lab_pair(self.ws, "g", start=timezone.now() - timedelta(hours=5))
        response = self.client.get(reverse(PAGE))
        # Run F has no samples, so it is left off the tabs unless someone opens it.
        self.assertEqual([run["label"] for run in response.context["runs"]], ["Run C", "Run D", "Run G"])
        self.assertEqual(response.context["managed_name"], "fc-d-managed")
        self.assertNotContains(response, "(no samples yet)")
        opened = self.client.get(reverse(PAGE), {"static": "fc-f-static", "managed": "fc-f-managed"})
        self.assertContains(opened, "Run F <span class=\"small\">(no samples yet)</span>")
        self.assertEqual(lab.default_pair([]), (lab.DEFAULT_STATIC_HOST, lab.DEFAULT_MANAGED_HOST))

    def test_api_without_hosts_uses_the_same_pair(self):
        payload = self.client.get(reverse(API)).json()
        self.assertEqual((payload["meta"]["static_host"], payload["meta"]["managed_host"]),
                         ("fc-d-static", "fc-d-managed"))
        payload = self.client.get(reverse(API), {"static": "fc-c-static", "managed": "fc-c-managed"}).json()
        self.assertEqual(payload["meta"]["managed_host"], "fc-c-managed")

    def test_run_without_results_is_in_progress_and_links_the_stored_ones(self):
        self.write_results("c", INVALID_RUN)
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, "Run D is in progress or not yet analysed.")
        self.assertContains(response, "<code>docs/validation/firecracker/run-d/</code>")
        self.assertNotContains(response, "INVALID here means")
        self.assertContains(response, "Stored results of other runs: ")
        self.assertContains(response, '?static=fc-c-static&amp;managed=fc-c-managed#run-result">Run C</a>')


class StoredResultTests(StoredResultsBase):
    def test_invalid_run_says_what_invalid_means_next_to_the_reasons(self):
        lab_pair(self.ws, "c", start=timezone.now() - timedelta(hours=3))
        self.write_results("c", INVALID_RUN, summary=True)
        response = self.client.get(reverse(PAGE))
        result = response.context["result"]
        self.assertEqual(result["verdict"], "INVALID")
        self.assertEqual(
            result["meaning"],
            "INVALID here means the two groups were not matched before MemoryOS did anything (in Phase 1, with every "
            "balloon empty, the MemoryOS group's host memory was 33.2% below the static group's), so this run cannot "
            "say whether MemoryOS saved memory, and the Phase 2 reduction below does not count as a saving.",
        )
        self.assertContains(response, "INVALID here means the two groups were not matched before MemoryOS did anything")
        self.assertContains(response, "so this run cannot say whether MemoryOS saved memory")
        self.assertContains(response, "Stored reasons:")
        self.assertContains(response, "the groups were not matched.</li>")
        self.assertContains(response, "firecracker-results.md#run-c-the-fair-rerun")
        self.assertContains(response, "docs/validation/firecracker/run-c/summary.md")
        self.assertContains(response, "-33.2%")
        self.assertContains(response, 'badge badge-warn">INVALID')
        # The meaning sits in the same callout as the stored reasons.
        html = response.content.decode("utf-8")
        callout = html[html.index("data-run-meaning"):]
        callout = callout[:callout.index("</div>")]
        self.assertIn("INVALID here means", callout)
        self.assertIn("the groups were not matched.</li>", callout)

    def test_invalid_for_another_reason_says_so_without_the_matching_story(self):
        results = json.loads(json.dumps(INVALID_RUN))
        results["verdict"].update(phase1_ratio=1.01, reasons=["Static vm-0005 had 1 guest OOM kill in Phase 2."])
        self.write_results("c", results)
        result = self.client.get(reverse(PAGE)).context["result"]
        self.assertTrue(result["meaning"].startswith("INVALID here means the run failed a validity check"))
        self.assertNotIn("not matched", result["meaning"])

    def test_the_committed_run_c_result(self):
        with mock.patch.object(lab, "RUNS_DIR", lab.DATA_DIR):
            result = lab.run_results_context("c")
        self.assertTrue(result["present"])
        self.assertEqual(result["verdict"], "INVALID")
        self.assertAlmostEqual(result["phase1_ratio"], 0.668, places=3)
        self.assertIn("the groups were not matched", result["reasons"][0])
        self.assertIn("33.2% below the static group's", result["meaning"])

    def test_invalid_with_the_managed_group_heavier_says_so(self):
        # Run D mirrors Run C: the MemoryOS group was the heavier one in Phase 1, before MemoryOS did anything.
        lab_pair(self.ws, "d", start=timezone.now() - timedelta(hours=1))
        results = json.loads(json.dumps(INVALID_RUN))
        results["verdict"].update(
            phase1_ratio=1.2843, reduction=0.2483,
            reasons=["In Phase 1 meanM/meanS was 1.2843, 0.2843 away from 1 (the limit is 0.05): the groups were not matched."],
        )
        self.write_results("d", results)
        response = self.client.get(reverse(PAGE))
        result = response.context["result"]
        self.assertEqual(result["label"], "Run D")
        self.assertEqual(
            result["meaning"],
            "INVALID here means the two groups were not matched before MemoryOS did anything (in Phase 1, with every "
            "balloon empty, the MemoryOS group was the heavier one: its host memory was 28.4% above the static "
            "group's), so this run cannot say whether MemoryOS saved memory. Starting heavier does not mean the "
            "Phase 2 reduction below understates a saving, because the gap between unmatched groups can change on "
            "its own; that reduction does not count as a saving either way.",
        )
        self.assertNotIn("below the static group's", result["meaning"])
        self.assertContains(response, "the MemoryOS group was the heavier one")
        self.assertContains(response, "+28.4%")
        self.assertContains(response, "firecracker-results.md#run-d-results")
        # Either run of the crossover points to the combined section.
        self.assertContains(response, 'data-run-crossover-link')
        self.assertContains(response, '<a href="#runs-c-and-d-combined">Runs C and D combined</a>')

    def test_the_committed_run_d_result(self):
        with mock.patch.object(lab, "RUNS_DIR", lab.DATA_DIR):
            result = lab.run_results_context("d")
        self.assertTrue(result["present"])
        self.assertEqual(result["verdict"], "INVALID")
        self.assertAlmostEqual(result["phase1_ratio"], 1.284, places=3)
        self.assertIn("the MemoryOS group was the heavier one: its host memory was 28.4% above", result["meaning"])
        self.assertTrue(result["in_crossover"])


# ---------------------------------------------------------------------------
# Runs C and D combined
# ---------------------------------------------------------------------------

COMBINED_SECTION = 'id="runs-c-and-d-combined"'
WORK_CAVEAT = "Less work, not the same work."


def combined_section(response):
    """The combined section's HTML, unescaped, from its id to the end of the section."""
    html = response.content.decode("utf-8")
    start = html.index(COMBINED_SECTION)
    return unescape(html[start:html.index("</section>", start)])


class CommittedCrossoverTests(LabTestBase):
    """The committed crossover/results.json and independent-checks.json, as the page shows them."""

    def test_verdict_and_reduction_sit_in_one_card_with_the_caveats(self):
        response = self.client.get(reverse(PAGE))
        crossover = response.context["crossover"]
        self.assertTrue(crossover["available"], crossover["reason"])
        self.assertEqual(crossover["verdict"], "SUCCESS")
        section = combined_section(response)
        self.assertIn("<h2>Runs C and D combined</h2>", section)
        card = section[section.index("data-crossover-card"):]
        for text in (
            "Verdict under the rule written before Run D", "SUCCESS", "24.9%", "R = sqrt(0.7501 x 0.7517) = 0.751",
            # Less work, not the same work
            WORK_CAVEAT, "about 29%", "of the static guests' workload steps",
            "100 against 351 in Run D, 102 against 350 in Run C", "filled 12 to 18% as much memory",
            "139 VM-minutes of silence against 1.5 for the static guests",
            "0.2 to 0.8 MiB per second in these nested guests",
            # Equal work and the placebo
            "At equal work the saving is an estimated 7 to 19%.", "a per-pair extrapolation to equal work gives 7 to 12%",
            "The crossover leaks.", "gives a 7.4% apparent saving",
            # Safety near misses
            "two managed guests reached 3 and 0 MiB available", "95 VM-minutes below 128 MiB available and 24 below 50 MiB",
            "their static twins never went below 149 MiB", "The Linux VM never had less than 7,810 MiB available",
            # The bug and its fix
            "squeeze guard (demand > limit + 1) cannot fire on real Firecracker hosts", "Fix (done after these runs). Judge a squeeze", "In Run E no managed guest went below 122 MiB available",
            # Each run alone, the honest summary and the links
            "Run D's Phase 1 ratio mirrors Run C's", "1.284", "0.668",
            "slowing the managed guests to about 30% of the static guests' work",
            "firecracker-results.md#runs-c-and-d-combined", "docs/validation/firecracker/crossover/independent-checks.json",
            "The agent's exit deflate ran on real Firecracker.",
        ):
            self.assertIn(text, card)
        # SUCCESS and 24.9% appear nowhere on the page outside this card.
        html = unescape(response.content.decode("utf-8"))
        for text in ("SUCCESS", "24.9%"):
            self.assertEqual(html.count(text), card.count(text), text)
        self.assertNotIn("pre-registered", html)
        self.assertNotIn(chr(0x2014), html)

    def test_checks_file_agrees_with_the_stored_results(self):
        results = json.loads((lab.CROSSOVER_DIR / "results.json").read_text())
        checks = json.loads((lab.CROSSOVER_DIR / "independent-checks.json").read_text())
        ratios, runs = results["ratios"], results["runs"]
        self.assertEqual(checks["source"], "docs/validation/firecracker-results.md#runs-c-and-d-combined")
        self.assertEqual(checks["combined"]["verdict"], results["verdict"]["verdict"])
        self.assertEqual(checks["combined"]["reduction_pct"], round(results["verdict"]["combined_reduction"] * 100, 1))
        self.assertEqual(checks["combined"]["combined_ratio"], round(results["verdict"]["combined_ratio"], 3))
        # The placebo is the same formula on the Phase 1 ratios.
        self.assertEqual(checks["placebo_phase1_reduction_pct"],
                         round((1 - math.sqrt(ratios["p_C"] * ratios["p_D"])) * 100, 1))
        self.assertEqual(checks["run_d_alone"]["phase1_ratio"], round(ratios["p_D"], 3))
        self.assertEqual(checks["run_d_alone"]["run_c_phase1_ratio"], round(ratios["p_C"], 3))
        lows = runs["C"]["lowest_guest_available_mib_phase2"], runs["D"]["lowest_guest_available_mib_phase2"]
        self.assertEqual(checks["min_guest_available_mib"], [low["managed"]["mib"] for low in lows])
        self.assertEqual(checks["static_min_available_mib"], min(low["static"]["mib"] for low in lows))
        # Workload steps match each run's own analysis.
        steps = {}
        for letter in "cd":
            run = json.loads((lab.DATA_DIR / f"run-{letter}" / "results.json").read_text())
            steps[letter] = {group: run["groups"][key]["phase2"]["lateness"]["steps"]
                             for key, group in (("M", "managed"), ("S", "static"))}
            self.assertEqual(checks["work_steps"][f"run_{letter}"], steps[letter])
        pooled = sum(s["managed"] for s in steps.values()) / sum(s["static"] for s in steps.values())
        self.assertAlmostEqual(checks["work_steps_ratio"], pooled, delta=0.005)
        self.assertEqual(round(checks["work_steps_ratio"] * 100), 29)
        self.assertNotIn(chr(0x2014), json.dumps(checks, ensure_ascii=False))


class CrossoverFileTests(LabTestBase):
    """A temporary copy of the committed crossover files, which each test changes or removes."""

    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        for name in ("results.json", "independent-checks.json"):
            shutil.copy(lab.CROSSOVER_DIR / name, self.tmp / name)
        self.checks = json.loads((self.tmp / "independent-checks.json").read_text())
        patcher = mock.patch.object(lab, "CROSSOVER_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def write(self, name, text):
        path = self.tmp / name
        path.write_text(text)
        stat = path.stat()  # a new mtime, so the cached copy is not reused
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    def assert_not_available(self, response, why):
        html = unescape(response.content.decode("utf-8"))
        section = combined_section(response)
        self.assertFalse(response.context["crossover"]["available"])
        self.assertIn("The combined analysis of Runs C and D is not available on this server.", section)
        self.assertIn(why, section)
        self.assertIn("firecracker-results.md#runs-c-and-d-combined", section)
        self.assertNotIn("SUCCESS", html)
        self.assertNotIn("24.9%", html)
        self.assertNotIn("data-crossover-card", html)

    def test_the_copy_renders_the_card(self):
        section = combined_section(self.client.get(reverse(PAGE)))
        self.assertIn("SUCCESS", section)
        self.assertIn(WORK_CAVEAT, section)

    def test_missing_checks_file_hides_the_verdict(self):
        (self.tmp / "independent-checks.json").unlink()
        self.assert_not_available(
            self.client.get(reverse(PAGE)),
            "docs/validation/firecracker/crossover/independent-checks.json is not on this server",
        )

    def test_missing_results_file_says_not_available(self):
        (self.tmp / "results.json").unlink()
        self.assert_not_available(
            self.client.get(reverse(PAGE)), "docs/validation/firecracker/crossover/results.json is not on this server"
        )

    def test_unreadable_files_say_not_available(self):
        self.write("independent-checks.json", "{not json")
        self.assert_not_available(self.client.get(reverse(PAGE)), "independent-checks.json could not be read as JSON")
        self.write("independent-checks.json", json.dumps(self.checks))
        self.write("results.json", json.dumps({"verdict": {"verdict": "SUCCESS"}}))
        self.assert_not_available(
            self.client.get(reverse(PAGE)), "results.json does not hold the combined verdict and ratios"
        )

    def test_success_is_never_shown_without_every_caveat(self):
        # Take away any one caveat field and the verdict is not shown at all.
        for field in lab.CHECK_FIELDS:
            with self.subTest(field=field):
                checks = {key: value for key, value in self.checks.items() if key != field}
                self.write("independent-checks.json", json.dumps(checks))
                self.assert_not_available(self.client.get(reverse(PAGE)), f"lacks {field}")
        # A caveat field of the wrong kind counts as missing.
        self.write("independent-checks.json", json.dumps(dict(self.checks, work_steps_ratio="about 29%")))
        self.assert_not_available(self.client.get(reverse(PAGE)), "lacks work_steps_ratio")
        # Whenever SUCCESS is shown, the work caveat is in the same card.
        self.write("independent-checks.json", json.dumps(self.checks))
        section = combined_section(self.client.get(reverse(PAGE)))
        card = section[section.index("data-crossover-card"):]
        self.assertIn("SUCCESS", card)
        self.assertIn(WORK_CAVEAT, card)
        self.assertIn("about 29%", card)

    def test_kills_and_the_bug_follow_the_files(self):
        results = json.loads((self.tmp / "results.json").read_text())
        results["runs"]["D"]["phase2_kills"]["managed"] = {"oom_kills": 1, "killed_steps": 2}
        self.write("results.json", json.dumps(results))
        checks = dict(self.checks, squeeze_guard_bug=False)
        self.write("independent-checks.json", json.dumps(checks))
        response = self.client.get(reverse(PAGE))
        section = combined_section(response)
        self.assertIn("The MemoryOS groups had 1 guest OOM kill and 2 killed steps in Phase 2", section)
        self.assertNotIn("No guest OOM kill", section)
        self.assertNotIn("data-crossover-bug", section)
        self.assertIn(WORK_CAVEAT, section)


class CertifiedGoLiveTests(LabTestBase):
    """With no ?live_tick=, go-live is the first tick the managed host recorded after its latest passed certification."""

    def setUp(self):
        super().setUp()
        self.static = agent_host(self.ws, "fc-d-static")
        self.managed = agent_host(self.ws, "fc-d-managed")
        s_vm = add_vm(self.static, "vm-0005")
        self.m_vm = add_vm(self.managed, "vm-0001")
        self.t0 = timezone.now() - timedelta(minutes=10)
        for tick in range(10):
            at = self.t0 + timedelta(seconds=10 * tick)
            add_sample(s_vm, tick, at, demand=300, limit=1024, backed=400)
            # The balloon first moves at tick 7, three ticks after the certification-based go-live (tick 4).
            add_sample(self.m_vm, tick, at + timedelta(milliseconds=5), demand=300,
                       limit=1024 if tick < 7 else 768, backed=400 if tick < 7 else 300)
        self.policy = Policy.objects.create(
            workspace=self.ws, name="fc-d lab", host=self.managed, status=Policy.Status.ACTIVE
        )

    def certify(self, seconds, passed=True):
        cert = pass_certification(self.policy, self.managed)
        Certification.objects.filter(pk=cert.pk).update(created_at=self.t0 + timedelta(seconds=seconds), passed=passed)
        return cert

    def test_go_live_is_read_from_the_latest_passed_certification(self):
        self.certify(5)  # an older pass
        self.certify(35)  # the latest pass: between tick 3 (30 s) and tick 4 (40 s)
        self.certify(65, passed=False)  # a later failure does not count
        response = self.client.get(reverse(PAGE))
        live = response.context["live"]
        self.assertEqual(live["kpi"]["live"]["tick"], 4)
        self.assertEqual(live["kpi"]["live"]["source"], "certification")
        note = next(n for n in live["notes"] if n.startswith("No go-live tick was given"))
        self.assertIn("so go-live is tick 4 (", note)
        self.assertIn("the first tick fc-d-managed recorded after its latest passed certification (fc-d lab, ", note)
        self.assertIn("The first tick a balloon moved is not used", note)
        self.assertIn("read from the certification time", live["text"]["window"])
        self.assertTrue(live["series"]["golive"][0]["label"].endswith("from the certification time"))
        # Means start at tick 4, not at tick 7 where the balloon moved.
        self.assertEqual(live["kpi"]["managed"]["backed_mean_ticks"], 6)
        self.assertEqual(live["kpi"]["managed"]["backed_mean_mib"], (3 * 400 + 3 * 300) / 6)
        self.assertTrue(live["text"]["diff_at_start_note"].startswith("At go-live, before any balloon moved, the gap"))
        self.assertContains(response, 'placeholder="4 (from certification)"')
        # The page refreshes without a tick, so the endpoint reads the same go-live.
        self.assertNotIn("live_tick", response.context["live_url"])
        payload = self.client.get(reverse(API), {"static": "fc-d-static", "managed": "fc-d-managed"}).json()
        self.assertEqual((payload["kpi"]["live"]["tick"], payload["kpi"]["live"]["source"]), (4, "certification"))

    def test_an_explicit_tick_wins(self):
        self.certify(35)
        live = self.client.get(reverse(PAGE), {"live_tick": 7}).context["live"]
        self.assertEqual((live["kpi"]["live"]["tick"], live["kpi"]["live"]["source"]), (7, "request"))
        self.assertFalse([n for n in live["notes"] if n.startswith("No go-live tick was given")])
        self.assertTrue(live["text"]["window"].startswith("since go-live, tick 7 at "))
        self.assertNotIn("certification", live["text"]["window"])

    def test_a_controller_decision_alone_counts_as_acting(self):
        VMSample.objects.filter(vm=self.m_vm).update(limit_mib=1024)
        self.certify(35)
        live = self.client.get(reverse(PAGE)).context["live"]
        self.assertIsNone(live["kpi"]["live"]["tick"])
        self.assertIn("MemoryOS has not acted on fc-d-managed yet", " ".join(live["notes"]))
        ControllerDecision.objects.create(
            vm=self.m_vm, policy=self.policy, tick=5, action=ControllerDecision.Action.HOLD, delta_mib=0,
            new_limit_mib=1024, reason="Holding",
        )
        live = self.client.get(reverse(PAGE)).context["live"]
        self.assertEqual((live["kpi"]["live"]["tick"], live["kpi"]["live"]["source"]), (4, "certification"))

    def test_no_passed_certification_sets_no_go_live(self):
        self.certify(35, passed=False)
        live = self.client.get(reverse(PAGE)).context["live"]
        self.assertIsNone(live["kpi"]["live"]["tick"])
        self.assertEqual(live["series"]["golive"], [])
        self.assertIn("fc-d-managed has no passed certification to read go-live from", " ".join(live["notes"]))
        self.assertEqual(live["text"]["window_name"], "the start of the window")

    def test_certification_after_the_last_tick_sets_no_go_live_yet(self):
        self.certify(500)
        live = self.client.get(reverse(PAGE)).context["live"]
        self.assertIsNone(live["kpi"]["live"]["tick"])
        self.assertIn("fc-d-managed has recorded no tick since its latest passed certification", " ".join(live["notes"]))


# Run E judged alone under the rule written before it: the keys combine_crossover.py --rule ef writes, with Run E
# given as both runs and --min-phase2-minutes 25. Generated from a synthetic interleaved 8-VM recorder CSV (30-minute
# Phase 2) and serial logs run through analyze_paired_run.py and then combine_crossover.py, trimmed to what the page reads.
RUN_E_AMENDMENT = (
    "Amendment: validity (c) was applied with at least 25 minutes of Phase 2 samples instead of 55, as recorded in "
    "the protocol before the run went live."
)
RUN_E_VALIDITY = {"ratios_computable": True, "a_static_groups_unbroken": True, "b_placebo_within_band": True,
                  "c_phase2_complete": True, "d_static_progress": True, "valid": True}
RUN_E_LOW = {"mib": 700.0, "vm": "vm-0002", "vms_without_reading": []}
RUN_E_KILLS = {"static": {"oom_kills": 0, "killed_steps": 0}, "managed": {"oom_kills": 0, "killed_steps": 0}}
RUN_E_FACTS = {"run_name": "Run E", "live_minutes": 30.0, "phase2_covered_minutes": 29.833333333333332,
               "host_min_available_mib_phase2": 4000.0}
RUN_E_VERDICT = {
    "verdict": {
        "verdict": "PARTIAL",
        "reasons": ["The reduction was 13.0%, below 15%.",
                    "R_work was 0.8929, below 0.90: the managed guests got through less of their schedule."],
        "valid": True, "validity": RUN_E_VALIDITY,
        "R_mem": 0.87, "reduction": 0.13, "R_work": 0.8928571428571429, "P": 1.01,
    },
    "rule_name": "ef",
    "labels": {"E": "Run E (1)", "F": "Run E (2)"},
    "ratios": {"r_E": 0.87, "r_F": 0.87, "w_E": 0.8928571428571429, "w_F": 0.8928571428571429, "p_E": 1.01,
               "p_F": 1.01},
    "alongside": {
        "steps_ratio": {"E": 0.8928571428571429, "F": 0.8928571428571429, "combined": 0.8928571428571429},
        "mib_filled_ratio": {"E": 0.7142857142857143, "F": 0.7142857142857143, "combined": 0.7142857142857143},
        "stall_s_phase2": {"E": {"static": 0.0, "managed": 440.0}, "F": {"static": 0.0, "managed": 440.0}},
        "lowest_managed_available_mib_phase2": {"E": RUN_E_LOW, "F": RUN_E_LOW},
        "kills_phase2": {"E": RUN_E_KILLS, "F": RUN_E_KILLS},
    },
    "runs": {"E": RUN_E_FACTS, "F": RUN_E_FACTS},
    "inputs": {"run_e": "docs/validation/firecracker/run-e/results.json",
               "run_f": "docs/validation/firecracker/run-e/results.json"},
    "warnings": ["Run E (2)'s groups are not Run E (1)'s swapped (Run E (1): S vm-0001, vm-0003, vm-0005, vm-0007, M "
                 "vm-0002, vm-0004, vm-0006, vm-0008; Run E (2): S vm-0001, vm-0003, vm-0005, vm-0007, M vm-0002, "
                 "vm-0004, vm-0006, vm-0008), so a slot effect does not cancel in R."],
    "amendment": {"min_phase2_minutes": 25.0, "note": RUN_E_AMENDMENT},
}

# Each verdict the rule can give, with numbers and reasons in the form combine_crossover.py writes them.
RUN_E_CASES = {
    "SUCCESS": {
        "verdict": {"R_mem": 0.786, "reduction": 0.214, "R_work": 0.947, "P": 1.012, "reasons": [
            "The reduction was 21.4% (at least 15%) and R_work was 0.9470 (at least 0.90); no managed guest had a "
            "guest OOM kill or a killed step or went below 32 MiB MemAvailable in Phase 2, and the Linux VM stayed at "
            "or above 256 MiB available in both runs."]},
        "texts": ("21.4%", "94.7%", "R_work = 0.9470", "1.0120", "700 MiB", "badge-ok"),
    },
    "PARTIAL": {
        "verdict": {},
        "texts": ("13.0%", "89.3%", "R_work = 0.8929", "1.0100", "700 MiB", "badge-warn"),
    },
    "FAILURE": {
        "verdict": {"R_mem": 0.969, "reduction": 0.031, "R_work": 0.7, "P": 0.985, "reasons": [
            "The reduction was 3.1%, below 5%.", "R_work was 0.7000, below 0.75.",
            "Run E (1)'s managed guest vm-0006 went down to 12 MiB MemAvailable in Phase 2, below 32 MiB.",
            "Run E (2)'s managed guest vm-0006 went down to 12 MiB MemAvailable in Phase 2, below 32 MiB."]},
        "low": {"mib": 12.0, "vm": "vm-0006", "vms_without_reading": []},
        "texts": ("3.1%", "70.0%", "R_work = 0.7000", "0.9850", "12 MiB", "badge-danger"),
    },
    "INVALID": {
        "verdict": {"R_mem": 0.82, "reduction": 0.18, "R_work": 0.91, "P": 0.874, "valid": False, "reasons": [
            "P = sqrt(p_E x p_F) = 0.8740 (p_E = 0.8740, p_F = 0.8740) is outside 0.90 to 1.10: the groups were not "
            "matched before go-live (validity b)."],
            "validity": dict(RUN_E_VALIDITY, b_placebo_within_band=False, valid=False)},
        "texts": ("18.0%", "91.0%", "R_work = 0.9100", "0.8740", "700 MiB", "badge-warn",
                  "P within 0.90 to 1.10: failed", "INVALID means Run E failed a validity check"),
    },
}

RUN_E_SECTION = 'id="run-e-verdict"'


def run_e_verdict(name="PARTIAL"):
    """RUN_E_VERDICT with the verdict, numbers and reasons of RUN_E_CASES[name]."""
    data = json.loads(json.dumps(RUN_E_VERDICT))
    case = RUN_E_CASES[name]
    data["verdict"].update(json.loads(json.dumps(case["verdict"])), verdict=name)
    if "low" in case:
        for run in ("E", "F"):
            data["alongside"]["lowest_managed_available_mib_phase2"][run] = case["low"]
    return data


class RunEVerdictTests(StoredResultsBase):
    """When Run E is the chosen run, its verdict under the rule written before it, read from run-e-verdict/."""

    def setUp(self):
        super().setUp()
        now = timezone.now()
        lab_pair(self.ws, "c", start=now - timedelta(hours=3))
        lab_pair(self.ws, "e", start=now - timedelta(minutes=40))  # the newest pair, so it opens by default

    def write_verdict(self, data):
        folder = self.tmp / "run-e-verdict"
        folder.mkdir(exist_ok=True)
        path = folder / "results.json"
        path.write_text(data if isinstance(data, str) else json.dumps(data))
        stat = path.stat()  # a new mtime each time, so the cached copy is not reused
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))

    def section(self, response):
        html = unescape(response.content.decode("utf-8"))
        start = html.index(RUN_E_SECTION)
        return html, html[start:html.index("</section>", start)]

    def test_card_renders_each_verdict_with_work_and_safety_beside_the_memory_number(self):
        for name, case in RUN_E_CASES.items():
            with self.subTest(verdict=name):
                self.write_verdict(run_e_verdict(name))
                response = self.client.get(reverse(PAGE))
                self.assertEqual(response.context["result"]["label"], "Run E")
                html, section = self.section(response)
                self.assertIn("data-run-e-card", section)
                card = section[section.index("data-run-e-card"):]
                self.assertIn("Verdict under the rule written before Run E, as amended before its go-live", card)
                self.assertIn(f'<div class="kpi-value">{name}</div>', card)
                badge, texts = case["texts"][5], case["texts"][:5] + case["texts"][6:]
                self.assertIn(f'<span class="badge {badge}">{name}</span>', section)
                for text in texts:
                    self.assertIn(text, card)
                self.assertIn("of the static group's schedule progress in Phase 2", card)
                self.assertIn("Placebo P", card)
                self.assertIn("Lowest MemAvailable in a managed guest", card)
                self.assertIn("Kills: MemoryOS group 0 guest OOM kills and 0 killed steps; static group 0 guest OOM "
                              "kills and 0 killed steps.", card)
                self.assertIn("Lowest MemAvailable in the Linux VM: 4,000 MiB", card)
                self.assertIn(RUN_E_AMENDMENT, card)
                self.assertIn("firecracker-results.md#run-e-results", card)
                self.assertIn("docs/validation/firecracker/run-e-verdict/results.json", card)
                self.assertNotIn(chr(0x2014), html)

    def test_memory_reduction_never_appears_without_r_work_in_the_same_card(self):
        for name, case in RUN_E_CASES.items():
            with self.subTest(verdict=name):
                self.write_verdict(run_e_verdict(name))
                html, section = self.section(self.client.get(reverse(PAGE)))
                card = section[section.index("data-run-e-card"):]
                reduction, work = case["texts"][0], case["texts"][1]
                # Every place the page gives the reduction is inside this card, next to R_work.
                self.assertEqual(html.count(reduction), card.count(reduction), reduction)
                self.assertIn(work, card)
                self.assertIn(case["texts"][2], card)
        # When R_work could not be computed (no serial logs), the memory number is not shown at all.
        data = run_e_verdict("INVALID")
        data["verdict"].update(R_work=None, reasons=["w_E and w_F cannot be computed (a Phase 2 group mean is "
                                                     "missing or not positive, or a group's schedule progress is "
                                                     "missing or the static group's is 0), so there is no combined "
                                                     "ratio."])
        self.write_verdict(data)
        response = self.client.get(reverse(PAGE))
        html, section = self.section(response)
        self.assertFalse(response.context["run_e"]["reduction_shown"])
        self.assertNotIn("18.0%", html)
        self.assertIn("not shown here", section)
        self.assertIn("this page does not show the memory figure without the work figure", section)
        self.assertIn("R_work could not be computed.", section)

    def test_missing_or_unreadable_file_says_not_available_yet(self):
        response = self.client.get(reverse(PAGE))
        self.assertFalse(response.context["run_e"]["available"])
        html, section = self.section(response)
        self.assertIn("The Run E verdict is not available yet.", section)
        self.assertIn("firecracker-results.md#run-e-results", section)
        self.assertNotIn("data-run-e-card", html)
        self.assertNotIn("as amended before its go-live", html)
        self.write_verdict("{not json")
        html, section = self.section(self.client.get(reverse(PAGE)))
        self.assertIn("The Run E verdict is not available yet.", section)
        self.assertIn("run-e-verdict/results.json could not be read as JSON", section)
        # A --rule cd output in that folder is not the verdict under the rule written before Run E.
        self.write_verdict(dict(run_e_verdict("SUCCESS"), rule_name="cd"))
        html, section = self.section(self.client.get(reverse(PAGE)))
        self.assertIn("does not hold a verdict under the rule written before Run E", section)
        self.assertNotIn("21.4%", html)

    def test_amendment_is_shown_and_its_absence_is_said(self):
        self.write_verdict(run_e_verdict())
        _, section = self.section(self.client.get(reverse(PAGE)))
        amendment = section[section.index("data-run-e-amendment"):]
        self.assertIn(RUN_E_AMENDMENT, amendment)
        self.assertIn("Run F was cancelled, so Run E is judged alone by the same rule", amendment)
        self.assertIn("a 30-minute Phase 2", amendment)
        data = run_e_verdict()
        del data["amendment"]
        self.write_verdict(data)
        _, section = self.section(self.client.get(reverse(PAGE)))
        self.assertIn("results.json records no amendment.", section)
        self.assertNotIn(RUN_E_AMENDMENT, section)

    def test_reasons_given_twice_for_run_e_are_listed_once(self):
        self.write_verdict(run_e_verdict("FAILURE"))
        response = self.client.get(reverse(PAGE))
        reasons = response.context["run_e"]["reasons"]
        self.assertEqual(reasons, [
            "The reduction was 3.1%, below 5%.", "R_work was 0.7000, below 0.75.",
            "Run E's managed guest vm-0006 went down to 12 MiB MemAvailable in Phase 2, below 32 MiB.",
        ])
        _, section = self.section(response)
        self.assertNotIn("Run E (1)", section)  # the stored warning about the unswapped groups is not repeated
        self.assertIn("(vm-0006)", section)

    def test_only_shown_when_run_e_is_the_chosen_run(self):
        self.write_verdict(run_e_verdict("SUCCESS"))
        response = self.client.get(reverse(PAGE), {"static": "fc-c-static", "managed": "fc-c-managed"})
        self.assertIsNone(response.context["run_e"])
        self.assertNotContains(response, RUN_E_SECTION)
        self.assertNotContains(response, "21.4%")

    def test_run_e_own_result_points_to_the_verdict_and_shows_its_work(self):
        self.write_verdict(run_e_verdict())
        own = {
            "verdict": {"verdict": "SUCCESS", "reasons": ["The reduction was 16.0% (at least 15%), and the managed "
                                                          "group had no guest OOM kill and no killed step in Phase 2."],
                        "reduction": 0.16, "phase1_ratio": 1.01},
            "inputs": {"live_start_utc": "2026-12-01T13:55:18Z", "live_minutes": 30, "run_name": "Run E"},
            "groups": {
                "S": {"phase1": {"oom_kills": 0, "killed_steps": 0},
                      "phase2": {"oom_kills": 0, "killed_steps": 0, "work": {"schedule_progress_s": 6720.0}}},
                "M": {"phase1": {"oom_kills": 0, "killed_steps": 0},
                      "phase2": {"oom_kills": 0, "killed_steps": 0, "work": {"schedule_progress_s": 6000.0}}},
            },
        }
        self.write_results("e", own)
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, "The verdict above is Run E's Run C style check, reported alongside.")
        self.assertContains(response, '<a href="#run-e-verdict">Run E verdict</a>')
        self.assertIn("89.3% of the static group's schedule progress (6,000 s against 6,720 s)",
                      unescape(response.content.decode("utf-8")))
        self.assertIn("firecracker-results.md#run-e-results", response.context["result"]["writeup_url"])


class CopyTests(LabTestBase):
    def test_no_em_dash_in_page_copy(self):
        response = self.client.get(reverse(PAGE))
        self.assertNotIn(chr(0x2014), response.content.decode("utf-8"))  # no em dash


class RunChartRouteTests(TestCase):
    def setUp(self):
        user = get_user_model().objects.create_user(username="chart-viewer", password="not-used-chart-1")
        self.client.force_login(user)

    def test_a_run_without_a_chart_is_a_404(self):
        self.assertEqual(self.client.get(reverse("fleet:lab:run_chart", args=["z"])).status_code, 404)

    def test_only_single_letter_runs_route(self):
        with self.assertRaises(NoReverseMatch):
            reverse("fleet:lab:run_chart", args=["cd"])

