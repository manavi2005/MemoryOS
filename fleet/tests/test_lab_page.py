"""The Real hardware page: live paired hosts, Runs A and B from the recorder CSVs, and Run C's stored result."""

import json
import os
import shutil
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest import mock

from django.core.cache import cache
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from fleet import lab
from fleet.models import Host, MicroVM, VMSample

from .helpers import make_user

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


class RunCTests(LabTestBase):
    def setUp(self):
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp)
        patcher = mock.patch.object(lab, "RUN_C_DIR", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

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
        (self.tmp / "results.json").write_text(json.dumps(results))
        (self.tmp / "paired-run.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")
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
        run_c = response.context["run_c"]
        managed_phase2 = [row for row in run_c["kills"] if row["group"] == "MemoryOS group" and row["phase"] == "Phase 2"]
        self.assertEqual((managed_phase2[0]["oom_kills"], managed_phase2[0]["killed_steps"]), (2, 1))
        self.assertContains(response, reverse("fleet:lab:run_c_chart"))
        image = self.client.get(reverse("fleet:lab:run_c_chart"))
        self.assertEqual(image.status_code, 200)
        self.assertEqual(image["Content-Type"], "image/png")
        self.assertEqual(b"".join(image.streaming_content), b"\x89PNG\r\n\x1a\nfake")

    def test_unreadable_results(self):
        (self.tmp / "results.json").write_text("{not json")
        response = self.client.get(reverse(PAGE))
        self.assertContains(response, "could not be read as JSON")


class CopyTests(LabTestBase):
    def test_no_em_dash_in_page_copy(self):
        response = self.client.get(reverse(PAGE))
        self.assertNotIn(chr(0x2014), response.content.decode("utf-8"))  # no em dash
