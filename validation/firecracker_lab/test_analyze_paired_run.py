"""Tests for analyze_paired_run.py on synthetic 8-VM recorder CSVs.

Run from the repository root:
    python -m unittest validation/firecracker_lab/test_analyze_paired_run.py
"""

import contextlib
import csv
import importlib.util
import io
import json
import logging
import math
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_paired_run as apr  # noqa: E402

apr.log.setLevel(logging.ERROR)  # keep the test output quiet

COLUMNS = [
    "time_utc", "epoch_s", "vm_id", "allocated_mib", "fc_rss_mib", "balloon_target_mib", "balloon_actual_mib",
    "guest_total_mib", "guest_available_mib", "guest_free_mib", "major_faults_total", "oom_kill_total",
    "serial_oom_kills", "killed_steps", "host_available_mib",
]
T0 = 1796112000
STEP = 10
LIVE = T0 + 20 * 60
END = LIVE + 60 * 60
TIMES = range(T0, END + 5 * 60, STEP)  # five minutes past the end of Phase 2, which must not count
SIZES = dict(zip(apr.ALL_VMS, (1024, 1024, 768, 1024) * 2))
HAS_MATPLOTLIB = importlib.util.find_spec("matplotlib") is not None


def default_row(t, vm):
    return {
        "allocated_mib": SIZES[vm], "fc_rss_mib": 1000, "balloon_target_mib": 0, "balloon_actual_mib": 0,
        "guest_total_mib": 1000, "guest_available_mib": 700, "guest_free_mib": 650, "major_faults_total": 100,
        "oom_kill_total": 0, "serial_oom_kills": 0, "killed_steps": 0, "host_available_mib": 4000,
    }


def scenario(m_phase1=1000, m_phase2=800, s_rss=1000, change=None):
    """Per-VM RSS: S always s_rss; M m_phase1 before go-live and m_phase2 after. change(t, vm, row) edits a row."""
    def row_for(t, vm):
        row = default_row(t, vm)
        if vm in apr.MANAGED_VMS:
            row["fc_rss_mib"] = m_phase2 if t >= LIVE else m_phase1
        else:
            row["fc_rss_mib"] = s_rss
        if change is not None:
            change(t, vm, row)
        return row
    return row_for


def write_csv(path, row_for, times=TIMES, skip=None):
    with open(path, "w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(COLUMNS)
        for t in times:
            when = datetime.fromtimestamp(t, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            for vm in apr.ALL_VMS:
                if skip is not None and skip(t, vm):
                    continue
                row = row_for(t, vm)
                writer.writerow([when, t, vm] + ["" if row[c] is None else row[c] for c in COLUMNS[3:]])


class TempDirTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def analyze(self, row_for, live=LIVE, times=TIMES, skip=None, **kwargs):
        path = self.dir / "run.csv"
        write_csv(path, row_for, times, skip)
        results, _ = apr.analyze(apr.load_rows(path), live, 60, **kwargs)
        return results


class DecideVerdictTests(unittest.TestCase):
    def verdict(self, reduction, ratio=1.0, s_oom=0, s_killed=0, m_oom=0, m_killed=0, host=4000):
        return apr.decide_verdict(ratio, reduction, s_oom, s_killed, m_oom, m_killed, host)[0]

    def test_success_boundary(self):
        self.assertEqual(self.verdict(1 - 0.85), "SUCCESS")
        self.assertEqual(self.verdict(0.149), "PARTIAL")

    def test_partial_boundary(self):
        self.assertEqual(self.verdict(1 - 0.95), "PARTIAL")
        self.assertEqual(self.verdict(0.049), "FAILURE")
        self.assertEqual(self.verdict(-0.2), "FAILURE")

    def test_match_boundary(self):
        self.assertEqual(self.verdict(0.3, ratio=1.05), "SUCCESS")
        self.assertEqual(self.verdict(0.3, ratio=0.95), "SUCCESS")
        self.assertEqual(self.verdict(0.3, ratio=1.0501), "INVALID")
        self.assertEqual(self.verdict(0.3, ratio=0.9499), "INVALID")

    def test_validity_comes_before_failure(self):
        self.assertEqual(self.verdict(0.01, ratio=1.2, host=100), "INVALID")
        self.assertEqual(self.verdict(0.01, s_oom=1, host=100), "INVALID")

    def test_host_floor_overrides_success(self):
        self.assertEqual(self.verdict(0.3, host=255), "FAILURE")
        self.assertEqual(self.verdict(0.3, host=256), "SUCCESS")

    def test_managed_kills_cap_at_partial(self):
        self.assertEqual(self.verdict(0.3, m_oom=1), "PARTIAL")
        self.assertEqual(self.verdict(0.3, m_killed=2), "PARTIAL")
        self.assertEqual(self.verdict(0.02, m_killed=2), "FAILURE")

    def test_missing_means_are_invalid(self):
        self.assertEqual(apr.decide_verdict(None, 0.3, 0, 0, 0, 0, 4000)[0], "INVALID")
        self.assertEqual(apr.decide_verdict(1.0, None, 0, 0, 0, 0, 4000)[0], "INVALID")


class VerdictFromCsvTests(TempDirTest):
    def test_reduction_boundary_at_15_percent(self):
        r = self.analyze(scenario(m_phase2=851))
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.149)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")
        r = self.analyze(scenario(m_phase2=850))
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.150)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")

    def test_reduction_boundary_at_5_percent(self):
        r = self.analyze(scenario(m_phase2=951))
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.049)
        self.assertEqual(r["verdict"]["verdict"], "FAILURE")
        r = self.analyze(scenario(m_phase2=950))
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.050)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")

    def test_unmatched_phase1_is_invalid(self):
        r = self.analyze(scenario(m_phase1=1060, m_phase2=700))
        self.assertAlmostEqual(r["verdict"]["phase1_ratio"], 1.06)
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertIn("not matched", r["verdict"]["reasons"][0])
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.3)  # still reported
        r = self.analyze(scenario(m_phase1=1050, m_phase2=700))
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")

    def test_static_oom_kill_in_phase2_is_invalid(self):
        def change(t, vm, row):
            if vm == "vm-0002" and t >= LIVE + 600:
                row["oom_kill_total"] = 1
        r = self.analyze(scenario(change=change))
        self.assertEqual(r["vms"]["vm-0002"]["phase2"]["oom_kills_balloon_stats"], 1)
        self.assertEqual(r["groups"]["S"]["phase2"]["oom_kills"], 1)
        self.assertEqual(r["verdict"]["verdict"], "INVALID")

    def test_static_killed_step_in_phase2_is_invalid(self):
        def change(t, vm, row):
            if vm == "vm-0004" and t >= LIVE + 900:
                row["killed_steps"] = 2
        r = self.analyze(scenario(change=change))
        self.assertEqual(r["groups"]["S"]["phase2"]["killed_steps"], 2)
        self.assertEqual(r["verdict"]["verdict"], "INVALID")

    def test_static_kill_in_phase1_only_does_not_count(self):
        def change(t, vm, row):
            if vm == "vm-0001" and t >= T0 + 300:
                row["oom_kill_total"] = 1
                row["serial_oom_kills"] = 1
        r = self.analyze(scenario(change=change))
        self.assertEqual(r["vms"]["vm-0001"]["phase1"]["oom_kills"], 1)
        self.assertEqual(r["vms"]["vm-0001"]["phase2"]["oom_kills"], 0)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")

    def test_managed_kills_give_partial(self):
        def change(t, vm, row):
            if vm == "vm-0007" and t >= LIVE + 1200:
                row["killed_steps"] = 1
            if vm == "vm-0008" and t >= LIVE + 1800:
                row["oom_kill_total"] = 3
        r = self.analyze(scenario(m_phase2=800, change=change))
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.2)
        self.assertEqual(r["groups"]["M"]["phase2"]["killed_steps"], 1)
        self.assertEqual(r["groups"]["M"]["phase2"]["oom_kills"], 3)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")

    def test_host_below_256_in_phase2_is_failure(self):
        def change(t, vm, row):
            if t == LIVE + 1000:
                row["host_available_mib"] = 200
        r = self.analyze(scenario(m_phase2=700, change=change))
        self.assertEqual(r["host"]["phase2"]["min_available_mib_all_rows"], 200)
        self.assertEqual(r["verdict"]["verdict"], "FAILURE")

    def test_host_dip_in_phase1_does_not_fail(self):
        def change(t, vm, row):
            if t == T0 + 100:
                row["host_available_mib"] = 200
        r = self.analyze(scenario(m_phase2=700, change=change))
        self.assertEqual(r["host"]["phase1"]["min_available_mib_all_rows"], 200)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")

    def test_host_dip_in_a_dropped_sample_still_fails(self):
        def change(t, vm, row):
            if t == LIVE + 1000:
                row["host_available_mib"] = 100
        r = self.analyze(scenario(m_phase2=700, change=change), skip=lambda t, vm: t == LIVE + 1000 and vm == "vm-0003")
        self.assertEqual(r["samples"]["dropped_missing_rows"], 1)
        self.assertEqual(r["host"]["phase2"]["min_available_mib_complete_samples"], 4000)
        self.assertEqual(r["host"]["phase2"]["min_available_mib_all_rows"], 100)
        self.assertEqual(r["verdict"]["verdict"], "FAILURE")


class SampleTests(TempDirTest):
    def test_incomplete_samples_are_dropped(self):
        def change(t, vm, row):
            if t == LIVE + 600 and vm in apr.STATIC_VMS:
                row["fc_rss_mib"] = 99999  # would move the mean if this sample were kept
            if t == LIVE + 700 and vm == "vm-0003":
                row["fc_rss_mib"] = None  # the VM was not running
            if t == LIVE + 700 and vm in apr.MANAGED_VMS:
                row["fc_rss_mib"] = 1
        r = self.analyze(scenario(change=change), skip=lambda t, vm: t == LIVE + 600 and vm == "vm-0006")
        self.assertEqual(r["samples"]["sample_times"], len(TIMES))
        self.assertEqual(r["samples"]["dropped_missing_rows"], 1)
        self.assertEqual(r["samples"]["dropped_missing_rss"], 1)
        self.assertEqual(r["samples"]["complete"], len(TIMES) - 2)
        self.assertEqual(r["groups"]["S"]["phase2"]["rss"]["mean"], 4000)
        self.assertEqual(r["groups"]["M"]["phase2"]["rss"]["mean"], 3200)
        self.assertEqual(r["groups"]["S"]["phase2"]["rss"]["peak"], 4000)
        self.assertEqual(r["vms"]["vm-0003"]["phase2"]["rows_without_rss"], 1)
        self.assertTrue(any("dropped as incomplete" in w for w in r["warnings"]))

    def test_phases_split_at_go_live_and_end(self):
        r = self.analyze(scenario())
        self.assertEqual(r["phases"]["phase1"]["complete_samples"], 120)
        self.assertEqual(r["phases"]["phase2"]["complete_samples"], 360)
        self.assertAlmostEqual(r["phases"]["phase2"]["covered_minutes"], 59 + 50 / 60)
        self.assertFalse(any("Phase 1 lasted" in w for w in r["warnings"]))

    def test_short_phase1_warns(self):
        r = self.analyze(scenario(), live=T0 + 5 * 60)
        self.assertTrue(any("Phase 1 lasted 5.0 minutes" in w for w in r["warnings"]))

    def test_time_weighted_mean_on_uneven_spacing(self):
        times = list(range(T0, LIVE, STEP)) + [LIVE, LIVE + 10, LIVE + 40]
        per_vm = {LIVE: 100, LIVE + 10: 200, LIVE + 40: 200}

        def change(t, vm, row):
            if t >= LIVE and vm in apr.STATIC_VMS:
                row["fc_rss_mib"] = per_vm[t]
        r = self.analyze(scenario(change=change), times=times)
        rss = r["groups"]["S"]["phase2"]["rss"]
        self.assertAlmostEqual(rss["mean"], (400 + 800 + 800) / 3)
        self.assertAlmostEqual(rss["time_weighted_mean"], (10 * 600 + 30 * 800) / 40)
        self.assertEqual(rss["peak"], 800)
        self.assertTrue(any("cover only" in w for w in r["warnings"]))


class HelperTests(unittest.TestCase):
    def test_time_weighted_mean(self):
        self.assertAlmostEqual(apr.time_weighted_mean([0, 10, 40], [100, 200, 200]), 187.5)
        self.assertAlmostEqual(apr.time_weighted_mean([0, 10, 20, 40], [100, math.nan, 200, 200]), 175.0)  # bridges the gap
        self.assertEqual(apr.time_weighted_mean([5], [7.0]), 7.0)
        self.assertIsNone(apr.time_weighted_mean([], []))

    def test_percentile(self):
        self.assertAlmostEqual(apr.percentile(list(range(11)), 95), 9.5)
        self.assertAlmostEqual(apr.percentile([1.0, 3.0], 95), 2.9)
        self.assertEqual(apr.percentile([4.0], 95), 4.0)
        self.assertIsNone(apr.percentile([], 95))

    def test_counter_increase(self):
        self.assertEqual(apr.counter_increase(0, [math.nan, 2, 2, 5]), 5)
        self.assertEqual(apr.counter_increase(3, [3, 4]), 1)
        self.assertEqual(apr.counter_increase(0, [2, 0, 1]), 3)  # a restart in the middle
        self.assertIsNone(apr.counter_increase(0, [math.nan]))

    def test_reversals(self):
        stats = apr.count_reversals([512, 735, 726, 718, 800, 800, 700], baseline=0)
        self.assertEqual(stats["changes"], 6)
        self.assertEqual(stats["reversals"], 3)
        self.assertEqual(stats["inflated_mib"], 512 + 223 + 82)
        self.assertEqual(stats["deflated_mib"], 9 + 8 + 100)
        self.assertEqual(apr.count_reversals([0, 100, 200, 300])["reversals"], 0)
        self.assertEqual(apr.count_reversals([math.nan, 100, math.nan, 50])["reversals"], 0)

    def test_parse_live_start(self):
        self.assertEqual(apr.parse_live_start("2026-12-01T09:10:00Z"),
                         datetime(2026, 12, 1, 9, 10, tzinfo=timezone.utc).timestamp())
        self.assertEqual(apr.parse_live_start("2026-12-01T03:10:00-06:00"), apr.parse_live_start("2026-12-01T09:10:00Z"))
        self.assertEqual(apr.parse_live_start("1796107097"), 1796107097.0)


class OverheadAndFloorTests(TempDirTest):
    def test_overhead_and_floor(self):
        live = T0 + 40
        times = [T0, T0 + 10, T0 + 20, T0 + 30, live, live + 10]
        vm5_available = {T0: 900, T0 + 10: 700, T0 + 20: 800, T0 + 30: 750}
        vm5_rss = {T0: 140, T0 + 10: 335, T0 + 20: 345, T0 + 30: 350}

        def row_for(t, vm):
            row = default_row(t, vm)
            row["fc_rss_mib"] = 350  # in use 300, so overhead 50
            if vm == "vm-0005" and t < live:
                row["guest_available_mib"] = vm5_available[t]
                row["fc_rss_mib"] = vm5_rss[t]
            if vm in apr.MANAGED_VMS and t >= live:
                row["balloon_target_mib"] = row["balloon_actual_mib"] = 300
                row["guest_available_mib"] = 400
                row["fc_rss_mib"] = 600
            return row
        r = self.analyze(row_for, live=live, times=times)
        # vm-0005: in use 100, 300, 200, 250; running max 100, 300, 300, 300; RSS minus that 40, 35, 45, 50.
        self.assertAlmostEqual(r["vms"]["vm-0005"]["overhead_mib"], 42.5)
        self.assertEqual(r["vms"]["vm-0005"]["overhead_samples"], 4)
        self.assertAlmostEqual(r["vms"]["vm-0001"]["overhead_mib"], 50)
        self.assertAlmostEqual(r["groups"]["M"]["overhead_sum_mib"], 192.5)
        self.assertAlmostEqual(r["groups"]["M"]["phase2"]["in_use"]["mean"], 1200)
        self.assertAlmostEqual(r["groups"]["M"]["phase2"]["floor"]["mean"], 1392.5)
        self.assertAlmostEqual(r["groups"]["S"]["phase2"]["floor"]["mean"], 1400)
        self.assertAlmostEqual(r["groups"]["M"]["phase2"]["balloon_actual"]["mean"], 1200)
        self.assertAlmostEqual(r["verdict"]["best_achievable_reduction"], 1 - 1392.5 / 1400)
        self.assertAlmostEqual(r["vms"]["vm-0005"]["phase1"]["min_guest_available_mib"], 700)
        self.assertAlmostEqual(r["vms"]["vm-0005"]["phase2"]["min_guest_available_mib"], 400)

    def test_major_fault_deltas(self):
        def change(t, vm, row):
            row["major_faults_total"] = 100 + (t - T0) // 60 if vm == "vm-0006" else 100
        r = self.analyze(scenario(change=change))
        self.assertEqual(r["vms"]["vm-0006"]["phase1"]["major_faults"], 100 + 19)
        self.assertEqual(r["vms"]["vm-0006"]["phase2"]["major_faults"], 60)
        self.assertEqual(r["vms"]["vm-0001"]["phase2"]["major_faults"], 0)


def workload(vm, t, rest):
    return f"[{t:>12.6f}] memoryos-workload[208]: memoryos-workload vm={vm} t={int(t)} profile=web {rest}"


class SerialAndReversalTests(TempDirTest):
    def write_serial(self):
        serial = self.dir / "serial"
        (serial / "vm-0005").mkdir(parents=True)
        lines = [
            "2026-12-01T00:56:14.154880136 [vm-0005:main] Running Firecracker v1.18.0",
            "[    0.000000] Booting Linux on physical CPU 0x0000000000",
            workload("vm-0005", 35.2, "start seed=11 total_mib=985 plan=0 start_uptime_s=34.87"),
            workload("vm-0005", 600, "step=spike mib=180 secs=30 base_mib=410 result=ok planned_start=560 fill_s=2.0 late_s=9.00"),
            workload("vm-0005", 1500, "step=spike mib=180 secs=30 base_mib=410 result=ok planned_start=1460 fill_s=2.0 late_s=1.00"),
            "\x1b[0;32m  OK  \x1b[0m] ignored console noise\r",
            workload("vm-0005", 1600, "step=spike mib=180 secs=30 base_mib=410 result=killed planned_start=1560 fill_s=- late_s=3.00"),
            "[ 1700.500000] Out of memory: Killed process 345 (python3) total-vm:1000kB",
            "[ 1700.500000] Out of memory: Killed process 345 (python3) total-vm:1000kB",
            workload("vm-0005", 5000, "step=spike mib=180 secs=30 base_mib=410 result=ok planned_start=4960 fill_s=2.0 late_s=50.00"),
        ]
        (serial / "vm-0005" / "serial.log").write_text("\n".join(lines) + "\n")
        # vm-0001: no start line, and a kill line without an uptime.
        (serial / "vm-0001.log").write_text(
            workload("vm-0001", 1300, "step=spike mib=10 secs=30 base_mib=10 result=ok planned_start=1290 fill_s=1.0 late_s=0.50")
            + "\nOut of memory: Killed process 99 (python3)\n"
        )
        return serial

    def test_serial_kills_lateness_and_mapping(self):
        serial = self.write_serial()
        def no_recorder_kill_columns(t, vm, row):
            # This recorder build had no kill columns for vm-0005, so the serial log is the only source.
            if vm == "vm-0005":
                row["serial_oom_kills"] = ""
                row["killed_steps"] = ""

        r = self.analyze(scenario(m_phase2=800, change=no_recorder_kill_columns), serial_logs=apr.load_serial_logs(serial))
        vm5 = r["vms"]["vm-0005"]
        self.assertEqual(vm5["phase1"]["oom_kills_serial_log"], 0)
        self.assertEqual(vm5["phase2"]["oom_kills_serial_log"], 1)  # the repeated line counts once
        self.assertEqual(vm5["phase2"]["killed_steps_serial_log"], 1)
        self.assertEqual(vm5["phase2"]["oom_kills"], 1)  # no recorder reading, so the serial log counts
        self.assertTrue(vm5["serial"]["mapping"].startswith("mapped"))
        lateness = r["groups"]["M"]["phase2"]["lateness"]
        self.assertEqual(lateness["steps"], 2)  # 600 s is Phase 1, 5000 s is past the end
        self.assertAlmostEqual(lateness["mean_s"], 2.0)
        self.assertAlmostEqual(lateness["p95_s"], 2.9)
        self.assertAlmostEqual(lateness["max_s"], 3.0)
        self.assertEqual(r["groups"]["M"]["phase1"]["lateness"]["steps"], 1)
        # vm-0001: untimed kill line, reported as a whole-file count; the CSV shows no kill in Phase 2.
        vm1 = r["vms"]["vm-0001"]
        self.assertIsNone(vm1["phase2"]["oom_kills_serial_log"])
        self.assertEqual(vm1["phase2"]["oom_kills_serial_log_whole_file"], 1)
        self.assertEqual(vm1["phase2"]["oom_kills"], 0)
        self.assertTrue(vm1["serial"]["mapping"].startswith("fallback"))
        self.assertEqual(r["groups"]["S"]["phase2"]["lateness"]["steps"], 1)
        self.assertTrue(any("whole-file" in w for w in r["warnings"]))
        self.assertEqual(r["vms"]["vm-0002"]["serial"]["mapping"], "no serial log")
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")  # M had a kill

    def test_reversals_from_csv(self):
        def target(t):
            if t < LIVE + 100:
                return 0
            if t < LIVE + 200:
                return 500
            if t < LIVE + 300:
                return 400
            return 600

        def change(t, vm, row):
            if vm == "vm-0006":
                row["balloon_target_mib"] = row["balloon_actual_mib"] = target(t)
        r = self.analyze(scenario(change=change))
        moves = r["vms"]["vm-0006"]["phase2"]["balloon_target"]
        self.assertEqual(moves["changes"], 3)
        self.assertEqual(moves["reversals"], 2)
        self.assertEqual(moves["inflated_mib"], 700)
        self.assertEqual(moves["deflated_mib"], 100)
        self.assertEqual(r["vms"]["vm-0006"]["phase2"]["balloon_actual"]["reversals"], 2)
        self.assertEqual(r["vms"]["vm-0005"]["phase2"]["balloon_target"]["changes"], 0)

    def test_reversals_from_agent_log(self):
        offset = -6 * 3600

        def stamp(epoch):
            local = datetime.fromtimestamp(epoch + offset, tz=timezone.utc)
            return local.strftime("%Y-%m-%d %H:%M:%S") + ",100 memoryos-agent INFO"

        lines = [
            f"{stamp(LIVE - 5)} memoryos-agent 0.1.0 starting: host fc-lab, 4 VMs",
            f"{stamp(LIVE + 10)} vm-0005: balloon 0 -> 512 MiB (limit 512 MiB) inflate: reclaim 512 MiB",
            f"{stamp(LIVE + 20)} vm-0005: balloon 512 -> 735 MiB (limit 289 MiB) inflate: reclaim 223 MiB",
            f"{stamp(LIVE + 20)} vm-0006: balloon 0 -> 100 MiB (limit 900 MiB) inflate: reclaim 100 MiB",
            f"{stamp(LIVE + 30)} vm-0005: balloon 735 -> 726 MiB (limit 298 MiB) deflate: return 9 MiB",
            f"{stamp(LIVE + 40)} vm-0005: dry run, would set balloon 726 -> 0 MiB (limit 1024 MiB) deflate",
            f"{stamp(LIVE + 50)} vm-0005: balloon 726 -> 800 MiB (limit 224 MiB) inflate: reclaim 74 MiB",
            f"{stamp(LIVE + 60)} fail-safe: Console unreachable, deflated vm-0005 balloon 800 -> 0 MiB (guest had 50 MiB available)",
            f"{stamp(END + 100)} vm-0005: balloon 0 -> 100 MiB (limit 924 MiB) inflate: reclaim 100 MiB",
            f"{stamp(END + 110)} vm-0005: balloon 100 -> 50 MiB (limit 974 MiB) deflate: return 50 MiB",
            f"{stamp(END + 120)} vm-0005: balloon deflated to 0 MiB on exit",
        ]
        r = self.analyze(scenario(), agent_log_text="\n".join(lines))
        agent = r["agent_log"]
        self.assertEqual(agent["utc_offset_hours"], -6)
        vm5 = agent["vms"]["vm-0005"]
        self.assertEqual(vm5["phase2"]["changes"], 5)
        self.assertEqual(vm5["phase2"]["reversals"], 3)
        self.assertEqual(vm5["whole_log"]["changes"], 8)
        self.assertEqual(vm5["whole_log"]["reversals"], 5)
        self.assertEqual(agent["vms"]["vm-0006"]["phase2"]["changes"], 1)
        self.assertEqual(agent["vms"]["vm-0007"]["phase2"]["changes"], 0)
        # A given offset gives the same answer.
        r = self.analyze(scenario(), agent_log_text="\n".join(lines), agent_log_utc_offset=-6)
        self.assertEqual(r["agent_log"]["vms"]["vm-0005"]["phase2"]["reversals"], 3)


class OutputTests(TempDirTest):
    def test_main_writes_results_summary_and_chart(self):
        path = self.dir / "run.csv"

        def change(t, vm, row):
            if vm in apr.MANAGED_VMS and t >= LIVE:
                row["balloon_target_mib"] = row["balloon_actual_mib"] = 200
        write_csv(path, scenario(m_phase2=780, change=change))
        out = self.dir / "out"
        args = ["--csv", str(path), "--live-start", apr.utc_text(LIVE), "--out", str(out)]
        if not HAS_MATPLOTLIB:
            args.append("--no-chart")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(apr.main(args), 0)
        results = json.loads((out / "results.json").read_text())
        self.assertEqual(results["verdict"]["verdict"], "SUCCESS")
        self.assertAlmostEqual(results["verdict"]["reduction"], 0.22)
        self.assertEqual(results["verdict"]["rule"], apr.VERDICT_RULE)
        summary = (out / "summary.md").read_text()
        self.assertIn(apr.VERDICT_RULE, summary)
        self.assertIn("Verdict: **SUCCESS**", summary)
        self.assertNotIn("\u2014", summary)
        if HAS_MATPLOTLIB:
            self.assertGreater((out / "paired-run.png").stat().st_size, 10_000)

    def test_rule_text_has_no_em_dash(self):
        self.assertNotIn("\u2014", apr.VERDICT_RULE)
        source = Path(apr.__file__).read_text()
        self.assertNotIn("\u2014", source)


# vm-0001 <-> vm-0005, vm-0002 <-> vm-0006, ...: each VM and its twin in the other slot block.
SWAP = {**dict(zip(apr.STATIC_VMS, apr.MANAGED_VMS)), **dict(zip(apr.MANAGED_VMS, apr.STATIC_VMS))}
SWAPPED = {"static_vms": apr.MANAGED_VMS, "managed_vms": apr.STATIC_VMS}


def mirrored(row_for):
    """The same run with every VM's rows moved to its twin's slot (Run D's layout)."""
    return lambda t, vm: row_for(t, SWAP[vm])


def headline(r):
    v = r["verdict"]
    return {
        "verdict": v["verdict"], "reasons": v["reasons"],
        "reduction": round(v["reduction"], 9), "phase1_ratio": round(v["phase1_ratio"], 9),
        "means": {(g, p): r["groups"][g][p]["rss"]["mean"] for g in ("S", "M") for p in apr.PHASES},
        "kills": {(g, k): r["groups"][g]["phase2"][k] for g in ("S", "M") for k in ("oom_kills", "killed_steps")},
    }


class GroupOptionTests(TempDirTest):
    def test_swapped_groups_give_the_mirrored_verdict(self):
        def static_kill(t, vm, row):
            if vm == "vm-0002" and t >= LIVE + 600:
                row["oom_kill_total"] = 1

        def managed_kill(t, vm, row):
            if vm == "vm-0007" and t >= LIVE + 1200:
                row["killed_steps"] = 1

        cases = {
            "SUCCESS": scenario(m_phase2=800),
            "PARTIAL": scenario(m_phase2=900),
            "FAILURE": scenario(m_phase2=960),
            "INVALID": scenario(m_phase1=1060, m_phase2=700),
            "INVALID static kill": scenario(change=static_kill),
            "PARTIAL managed kill": scenario(m_phase2=800, change=managed_kill),
        }
        for expected, row_for in cases.items():
            with self.subTest(expected):
                original = self.analyze(row_for)
                swapped = self.analyze(mirrored(row_for), **SWAPPED)
                self.assertEqual(original["verdict"]["verdict"], expected.split()[0])
                self.assertEqual(headline(swapped), headline(original))

    def test_swapped_groups_label_everything_by_the_given_ids(self):
        r = self.analyze(mirrored(scenario(m_phase2=800)), **SWAPPED)
        self.assertEqual(r["inputs"]["static_vms"], list(apr.MANAGED_VMS))
        self.assertEqual(r["inputs"]["managed_vms"], list(apr.STATIC_VMS))
        self.assertEqual(r["groups"]["M"]["vms"], list(apr.STATIC_VMS))
        self.assertEqual(r["vms"]["vm-0001"]["group"], "M")
        self.assertEqual(r["vms"]["vm-0005"]["group"], "S")
        self.assertEqual(
            [(p["profile"], p["static_vm"], p["managed_vm"]) for p in r["pairs"]],
            [("web", "vm-0005", "vm-0001"), ("batch", "vm-0006", "vm-0002"),
             ("agent_sandbox", "vm-0007", "vm-0003"), ("ci_build", "vm-0008", "vm-0004")],
        )
        self.assertAlmostEqual(r["pairs"][0]["reduction"], 0.2)
        # The same data read with Run C's groups shows the managed slots heavier, which is the point of the option.
        default = self.analyze(mirrored(scenario(m_phase2=800)))
        self.assertAlmostEqual(default["verdict"]["reduction"], -0.25)
        self.assertEqual(default["verdict"]["verdict"], "FAILURE")

    def test_swapped_groups_move_the_balloon_warnings_and_agent_log(self):
        def change(t, vm, row):
            if vm == "vm-0002" and t >= LIVE + 100:
                row["balloon_target_mib"] = row["balloon_actual_mib"] = 300  # managed in the swapped layout
            if vm == "vm-0006" and t >= LIVE + 100:
                row["balloon_target_mib"] = row["balloon_actual_mib"] = 300  # static in the swapped layout

        def stamp(epoch):  # the agent's log clock, here UTC
            return apr.utc_text(epoch).replace("T", " ")[:-1] + ",100 memoryos-agent INFO"

        lines = [
            f"{stamp(LIVE + 10)} vm-0002: balloon 0 -> 300 MiB (limit 700 MiB) inflate: reclaim 300 MiB",
            f"{stamp(LIVE + 20)} vm-0006: balloon 0 -> 300 MiB (limit 700 MiB) inflate: reclaim 300 MiB",
        ]
        r = self.analyze(scenario(change=change), agent_log_text="\n".join(lines), agent_log_utc_offset=0, **SWAPPED)
        self.assertTrue(any(w.startswith("vm-0006 (S): its balloon target changed") for w in r["warnings"]))
        self.assertFalse(any(w.startswith("vm-0002 (M)") for w in r["warnings"]))
        self.assertEqual(sorted(r["agent_log"]["vms"]), list(apr.STATIC_VMS))
        self.assertEqual(r["agent_log"]["vms"]["vm-0002"]["phase2"]["changes"], 1)
        self.assertTrue(any("outside the managed group: vm-0006" in w for w in r["warnings"]))

    def run_main(self, csv_path, out, extra=()):
        args = ["--csv", str(csv_path), "--live-start", apr.utc_text(LIVE), "--out", str(out), "--no-chart", *extra]
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(apr.main(args), 0)
        return json.loads((out / "results.json").read_text()), (out / "summary.md").read_text()

    def test_defaults_unchanged(self):
        path = self.dir / "run.csv"
        write_csv(path, scenario(m_phase2=820))
        plain = self.run_main(path, self.dir / "plain")
        explicit = self.run_main(path, self.dir / "explicit", [
            "--static-vms", ",".join(apr.STATIC_VMS), "--managed-vms", " vm-0005, vm-0006,vm-0007 ,vm-0008",
        ])
        self.assertEqual(plain, explicit)
        results, summary = plain
        self.assertEqual(results["inputs"]["static_vms"], ["vm-0001", "vm-0002", "vm-0003", "vm-0004"])
        self.assertEqual(results["inputs"]["managed_vms"], ["vm-0005", "vm-0006", "vm-0007", "vm-0008"])
        self.assertEqual(results["inputs"]["live_start_epoch"], LIVE)
        self.assertEqual(results["inputs"]["live_end_epoch"], END)
        self.assertEqual(results["inputs"]["live_end_utc"], apr.utc_text(END))
        self.assertEqual(results["inputs"]["live_minutes"], 60)
        self.assertEqual(results["verdict"]["verdict"], "SUCCESS")
        self.assertAlmostEqual(results["verdict"]["reduction"], 0.18)
        self.assertIn("- Static group S: vm-0001, vm-0002, vm-0003, vm-0004. Managed group M: vm-0005, vm-0006, "
                      "vm-0007, vm-0008.", summary)
        self.assertIn("complete (all 8 VMs with a Firecracker RSS)", summary)
        self.assertIn("| vm-0005 | 0 | 0 | 0 |", summary)  # the reversal table lists the managed VMs
        self.assertEqual(apr.vm_span(apr.STATIC_VMS), "vm-0001 to vm-0004")
        self.assertEqual(apr.vm_span(apr.MANAGED_VMS), "vm-0005 to vm-0008")

    def test_main_with_swapped_groups(self):
        path = self.dir / "run.csv"
        write_csv(path, mirrored(scenario(m_phase2=820)))
        results, summary = self.run_main(path, self.dir / "out", [
            "--static-vms", "vm-0005,vm-0006,vm-0007,vm-0008", "--managed-vms", "vm-0001,vm-0002,vm-0003,vm-0004",
        ])
        self.assertEqual(results["inputs"]["static_vms"], list(apr.MANAGED_VMS))
        self.assertEqual(results["inputs"]["managed_vms"], list(apr.STATIC_VMS))
        self.assertEqual(results["verdict"]["verdict"], "SUCCESS")
        self.assertAlmostEqual(results["verdict"]["reduction"], 0.18)
        self.assertEqual(results["verdict"]["rule"], apr.VERDICT_RULE)
        self.assertIn(apr.VERDICT_RULE, summary)
        self.assertIn("- Static group S: vm-0005, vm-0006, vm-0007, vm-0008. Managed group M: vm-0001, vm-0002, "
                      "vm-0003, vm-0004.", summary)
        self.assertIn("| vm-0001 | 0 | 0 | 0 |", summary)
        self.assertNotIn("| vm-0005 | 0 | 0 | 0 |", summary)
        self.assertNotIn("\u2014", summary)

    def test_bad_groups_are_refused(self):
        for static, managed in (
            (("vm-0001", "vm-0002", "vm-0003"), apr.MANAGED_VMS),
            (apr.STATIC_VMS, ("vm-0004", "vm-0005", "vm-0006", "vm-0007")),
            (("vm-0001", "vm-0001", "vm-0002", "vm-0003"), apr.MANAGED_VMS),
        ):
            with self.subTest(static=static, managed=managed), self.assertRaises(ValueError):
                apr.check_groups(static, managed)
        with self.assertRaises(apr.argparse.ArgumentTypeError):
            apr.parse_vm_list("vm-0001,,vm-0003,vm-0004")
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            apr.main(["--csv", "x.csv", "--live-start", "0", "--out", str(self.dir),
                      "--managed-vms", "vm-0001,vm-0006,vm-0007,vm-0008"])
        self.assertEqual(apr.vm_span(("vm-0002", "vm-0001")), "vm-0002, vm-0001")

    def test_run_name_changes_only_the_heading_and_inputs_run_name(self):
        path = self.dir / "run.csv"
        write_csv(path, mirrored(scenario(m_phase2=820)))
        groups = ["--static-vms", "vm-0005,vm-0006,vm-0007,vm-0008", "--managed-vms", "vm-0001,vm-0002,vm-0003,vm-0004"]
        plain_results, plain_summary = self.run_main(path, self.dir / "plain", groups)
        named_results, named_summary = self.run_main(path, self.dir / "named", [*groups, "--run-name", "  Run D "])
        # Without the option the output is what the script wrote before it existed.
        self.assertNotIn("run_name", plain_results["inputs"])
        self.assertTrue(plain_summary.startswith("# Run C: paired Firecracker analysis\n"))
        # With it, the heading and inputs.run_name change and nothing else does.
        self.assertEqual(named_results["inputs"].pop("run_name"), "Run D")
        self.assertEqual(named_results, plain_results)
        first, rest = named_summary.split("\n", 1)
        self.assertEqual(first, "# Run D: paired Firecracker analysis")
        self.assertEqual(rest, plain_summary.split("\n", 1)[1])
        self.assertEqual(named_summary.count("Run D"), 1)
        for bad in ("", "   ", "Run\nD", "Run\tD"):
            with self.subTest(bad=bad), contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                apr.main(["--csv", str(path), "--live-start", apr.utc_text(LIVE), "--out", str(self.dir / "bad"),
                          "--no-chart", "--run-name", bad])
        self.assertFalse((self.dir / "bad").exists())


def meminfo_line(vm, t, available=500):
    return (f"[{t:>12.6f}] memoryos-workload[300]: memoryos-meminfo vm={vm} t={int(t)} total_mib=983 "
            f"available_mib={available} free_mib={available}")


def step_line(vm, t, planned_start, secs, mib, result="ok"):
    return workload(vm, t, f"step=spike mib={mib} secs={secs} base_mib=400 result={result} "
                           f"planned_start={planned_start} fill_s=1.00 late_s=0.00")


# Guest uptimes: Phase 1 is [0, 1200) and Phase 2 is [1200, 4800) (LIVE = T0 + 20 min, END = LIVE + 60 min).
P1_END, P2_END = LIVE - T0, END - T0


def static_log(vm):
    """Four 600 s steps of 300 MiB (the third idle); meminfo every 10 s with no gap."""
    lines = [workload(vm, 30, "start seed=11 total_mib=983 plan=0 start_uptime_s=30.00")]
    lines += [meminfo_line(vm, t, 400) for t in range(40, 1200, 10)]
    lines.append(step_line(vm, 700, 0, 600, 300))  # Phase 1
    lines += [meminfo_line(vm, t, 300) for t in range(1200, 5000, 10)]
    lines += [
        step_line(vm, 1250, 600, 600, 300),  # Phase 2
        step_line(vm, 1900, 1200, 600, 0),  # Phase 2, idle
        step_line(vm, 2500, 1800, 600, 300),  # Phase 2
    ]
    return "\n".join(lines) + "\n"


def managed_log(vm):
    """Steps that finish late or are killed, and meminfo gaps: one across go-live, one of exactly 45 s, one of 46 s."""
    lines = [workload(vm, 30, "start seed=11 total_mib=983 plan=0 start_uptime_s=30.00")]
    lines += [meminfo_line(vm, t) for t in range(40, 1160, 10)]  # last line at 1150, then 80 s of silence
    lines += [
        step_line(vm, 400, 0, 100, 200),  # Phase 1
        step_line(vm, 1100, 100, 50, 0),  # Phase 1, idle; planned end 150
        step_line(vm, 1300, 150, 60, 100, result="killed"),  # Phase 2, killed: not finished
        step_line(vm, 1500, 210, 40, 150),  # Phase 2
        step_line(vm, 2000, 250, 30, 0),  # Phase 2, idle; planned end 280
        step_line(vm, 5000, 280, 20, 80),  # after Phase 2
    ]
    lines += [meminfo_line(vm, t, 20 if t == 1500 else 500) for t in range(1230, 2010, 10)]
    lines.append(meminfo_line(vm, 2045))  # 45 s after 2000: not a stall
    lines += [meminfo_line(vm, t) for t in range(2091, 5000, 10)]  # 46 s after 2045: a stall of 36 s
    return "\n".join(lines) + "\n"


def work_logs(static_vms=apr.STATIC_VMS, managed_vms=apr.MANAGED_VMS, skip=()):
    """{vm: (path, text)} as load_serial_logs() returns it; `skip` VMs get no log."""
    logs = {vm: (f"{vm}.log", static_log(vm)) for vm in static_vms}
    logs.update({vm: (f"{vm}.log", managed_log(vm)) for vm in managed_vms})
    return {vm: entry for vm, entry in logs.items() if vm not in skip}


class WorkTests(TempDirTest):
    def test_per_vm_work(self):
        r = self.analyze(scenario(), serial_logs=work_logs())
        s1, s2 = r["vms"]["vm-0001"]["phase1"]["work"], r["vms"]["vm-0001"]["phase2"]["work"]
        self.assertEqual((s1["steps"], s1["memory_steps"], s1["mib_filled"]), (1, 1, 300))
        self.assertEqual((s1["planned_end_at_start_s"], s1["planned_end_at_end_s"], s1["schedule_progress_s"]),
                         (0, 600, 600))
        self.assertEqual((s2["steps"], s2["memory_steps"], s2["mib_filled"]), (3, 2, 600))
        self.assertEqual((s2["planned_end_at_start_s"], s2["planned_end_at_end_s"], s2["schedule_progress_s"]),
                         (600, 2400, 1800))
        self.assertEqual((s2["stall_s"], s2["stalls"], s2["longest_gap_s"]), (0, 0, None))
        self.assertEqual(s2["lowest_meminfo_available_mib"], 300)
        self.assertEqual(s2["meminfo_lines"], 360)  # 1200 to 4790 every 10 s
        self.assertEqual(s2["uptime_window_s"], [P1_END, P2_END])

        m1, m2 = r["vms"]["vm-0005"]["phase1"]["work"], r["vms"]["vm-0005"]["phase2"]["work"]
        self.assertEqual((m1["steps"], m1["memory_steps"], m1["mib_filled"], m1["schedule_progress_s"]),
                         (2, 1, 200, 150))
        # The killed step does not count; the step at uptime 5000 is past the end of Phase 2.
        self.assertEqual((m2["steps"], m2["memory_steps"], m2["mib_filled"]), (2, 1, 150))
        self.assertEqual((m2["planned_end_at_start_s"], m2["planned_end_at_end_s"], m2["schedule_progress_s"]),
                         (150, 280, 130))
        # The 80 s gap from 1150 to 1230 stalls 1160 to 1230: 40 s in Phase 1 and 30 s in Phase 2.
        self.assertEqual((m1["stall_s"], m1["stalls"], m1["longest_gap_s"]), (40, 1, 80))
        # Phase 2 adds the 46 s gap (36 s); the gap of exactly 45 s is not a stall.
        self.assertEqual((m2["stall_s"], m2["stalls"], m2["longest_gap_s"]), (66, 2, 80))
        self.assertEqual(m2["lowest_meminfo_available_mib"], 20)
        self.assertEqual(m1["meminfo_lines"], 112)  # 40 to 1150

    def test_group_sums_and_ratios(self):
        r = self.analyze(scenario(), serial_logs=work_logs())
        s2, m2 = r["groups"]["S"]["phase2"]["work"], r["groups"]["M"]["phase2"]["work"]
        self.assertEqual((s2["steps"], s2["memory_steps"], s2["mib_filled"], s2["schedule_progress_s"]),
                         (12, 8, 2400, 7200))
        self.assertEqual((m2["steps"], m2["memory_steps"], m2["mib_filled"], m2["schedule_progress_s"]),
                         (8, 4, 600, 520))
        self.assertEqual((s2["stall_s"], s2["stalls"], m2["stall_s"], m2["stalls"]), (0, 0, 264, 8))
        self.assertEqual((m2["longest_gap_s"], m2["lowest_meminfo_available_mib"]), (80, 20))
        self.assertEqual(m2["vms_without_serial_log"], [])
        ratios = r["work"]["ratios_managed_over_static"]
        self.assertAlmostEqual(ratios["phase2"]["steps"], 8 / 12)
        self.assertAlmostEqual(ratios["phase2"]["memory_steps"], 0.5)
        self.assertAlmostEqual(ratios["phase2"]["mib_filled"], 0.25)
        self.assertAlmostEqual(ratios["phase2"]["schedule_progress_s"], 520 / 7200)
        self.assertAlmostEqual(ratios["phase1"]["steps"], 2.0)
        self.assertAlmostEqual(ratios["phase1"]["schedule_progress_s"], 600 / 2400)
        self.assertEqual(r["groups"]["M"]["phase1"]["work"]["stall_s"], 160)
        self.assertIn("wall time = first sample's epoch", r["work"]["time_mapping"])
        self.assertIn("Phase 2 is 1200 to 4800 s", r["work"]["time_mapping"])
        self.assertEqual(r["work"]["notes"], [])

    def test_work_does_not_change_the_verdict(self):
        without = self.analyze(scenario(m_phase2=800))
        with_logs = self.analyze(scenario(m_phase2=800), serial_logs=work_logs())
        self.assertEqual(with_logs["verdict"], without["verdict"])
        self.assertEqual(with_logs["groups"]["M"]["phase2"]["rss"], without["groups"]["M"]["phase2"]["rss"])

    def test_missing_log_leaves_the_group_sums_unknown(self):
        r = self.analyze(scenario(), serial_logs=work_logs(skip=("vm-0003",)))
        self.assertIsNone(r["vms"]["vm-0003"]["phase2"]["work"])
        s2 = r["groups"]["S"]["phase2"]["work"]
        self.assertIsNone(s2["steps"])
        self.assertIsNone(s2["schedule_progress_s"])
        self.assertEqual(s2["vms_without_serial_log"], ["vm-0003"])
        self.assertIsNone(r["work"]["ratios_managed_over_static"]["phase2"]["steps"])
        self.assertEqual(r["groups"]["M"]["phase2"]["work"]["steps"], 8)  # the other group is complete
        self.assertIn("vm-0003: no serial log, so its work and its group's sums are unknown.", r["work"]["notes"])

    def test_no_meminfo_lines_or_an_early_end(self):
        logs = work_logs()
        text = logs["vm-0006"][1]
        logs["vm-0006"] = ("vm-0006.log", "\n".join(l for l in text.splitlines() if "meminfo" not in l))
        def before_4000(line):  # meminfo lines stop at uptime 3991; the step lines stay
            return "meminfo" not in line or int(line.split(" t=")[1].split()[0]) < 4000

        logs["vm-0007"] = ("vm-0007.log", "\n".join(filter(before_4000, logs["vm-0007"][1].splitlines())))
        r = self.analyze(scenario(), serial_logs=logs)
        self.assertIsNone(r["vms"]["vm-0006"]["phase2"]["work"]["stall_s"])
        self.assertEqual(r["vms"]["vm-0006"]["phase2"]["work"]["steps"], 2)
        self.assertIsNone(r["groups"]["M"]["phase2"]["work"]["stall_s"])
        self.assertEqual(r["groups"]["M"]["phase2"]["work"]["steps"], 8)
        notes = r["work"]["notes"]
        self.assertIn("vm-0006: no memoryos-meminfo line, so its stall time is unknown.", notes)
        self.assertTrue(any(n.startswith("vm-0007: its last memoryos-meminfo line is at guest uptime 3991 s, 809 s")
                            for n in notes))

    def test_static_zero_gives_no_ratio(self):
        logs = work_logs()
        for vm in apr.STATIC_VMS:  # the static guests finish nothing
            logs[vm] = (f"{vm}.log", "\n".join(l for l in logs[vm][1].splitlines() if "result=" not in l))
        r = self.analyze(scenario(), serial_logs=logs)
        self.assertEqual(r["groups"]["S"]["phase2"]["work"]["schedule_progress_s"], 0)
        self.assertIsNone(r["work"]["ratios_managed_over_static"]["phase2"]["schedule_progress_s"])
        self.assertEqual(apr.work_ratio(0, 10), 0)
        self.assertIsNone(apr.work_ratio(5, 0))
        self.assertIsNone(apr.work_ratio(None, 10))

    def test_mirrored_layout_gives_the_same_work(self):
        original = self.analyze(scenario(), serial_logs=work_logs())
        mirrored_logs = work_logs(static_vms=apr.MANAGED_VMS, managed_vms=apr.STATIC_VMS)
        swapped = self.analyze(mirrored(scenario()), serial_logs=mirrored_logs, **SWAPPED)
        for phase in apr.PHASES:
            for group in ("S", "M"):
                self.assertEqual(swapped["groups"][group][phase]["work"], original["groups"][group][phase]["work"])
        self.assertEqual(swapped["work"]["ratios_managed_over_static"], original["work"]["ratios_managed_over_static"])
        self.assertEqual(swapped["vms"]["vm-0001"]["phase2"]["work"], original["vms"]["vm-0005"]["phase2"]["work"])

    def test_helpers(self):
        steps = [
            {"result": "ok", "uptime": 10, "planned_start": 0, "secs": 30},
            {"result": "killed", "uptime": 20, "planned_start": 30, "secs": 30},
            {"result": "ok", "uptime": 40, "planned_start": math.nan, "secs": 30},  # no planned clock: skipped
            {"result": "ok", "uptime": math.nan, "planned_start": 60, "secs": 30},  # untimed: skipped
            {"result": "ok", "uptime": 50, "planned_start": 90, "secs": 10},
        ]
        self.assertEqual(apr.planned_end_by(steps, 10), 0)
        self.assertEqual(apr.planned_end_by(steps, 11), 30)
        self.assertEqual(apr.planned_end_by(steps, 45), 30)
        self.assertEqual(apr.planned_end_by(steps, 51), 100)
        lines = [{"uptime": t} for t in (0, 10, 100, 110, 156, 202)]  # gaps 90 (stall 80), 46 (stall 36), 46
        self.assertEqual(apr.stall_time(lines, 0, 1000), (80 + 36 + 36, 3, 90))
        self.assertEqual(apr.stall_time(lines, 50, 60), (10, 1, 90))  # the slice of one stall
        self.assertEqual(apr.stall_time(lines, 0, 20), (0, 0, None))  # the stall starts at 20
        self.assertEqual(apr.stall_time(lines, 100, 166), (36, 1, 46))  # 120 to 156; 166 to 202 is outside
        self.assertEqual(apr.stall_time([{"uptime": 0}, {"uptime": 45}], 0, 100), (0, 0, None))

    def test_parse_keeps_step_fields_and_meminfo(self):
        parsed = apr.parse_serial_log(managed_log("vm-0005"))
        first = parsed["steps"][0]
        self.assertEqual((first["mib"], first["secs"], first["planned_start"], first["result"]), (200, 100, 0, "ok"))
        self.assertEqual(parsed["meminfo"][0], {"uptime": 40, "available_mib": 500})
        self.assertEqual(len(parsed["killed_steps"]), 1)
        self.assertEqual(parsed["oom_kills"], [])

    def test_min_available_over_every_row(self):
        def change(t, vm, row):
            if vm == "vm-0006" and t == LIVE + 600:
                row["guest_available_mib"] = 12
        # The dip falls in a sample dropped because vm-0002 has no row then.
        r = self.analyze(scenario(change=change), skip=lambda t, vm: t == LIVE + 600 and vm == "vm-0002")
        self.assertEqual(r["vms"]["vm-0006"]["phase2"]["min_guest_available_mib"], 700)
        self.assertEqual(r["vms"]["vm-0006"]["phase2"]["min_guest_available_mib_all_rows"], 12)

    def test_summary_work_section(self):
        serial = self.dir / "serial"
        serial.mkdir()
        for vm, (name, text) in work_logs().items():
            (serial / name).write_text(text)
        path = self.dir / "run.csv"
        write_csv(path, scenario(m_phase2=800))
        out = self.dir / "out"
        apr.run(path, LIVE, out, 60, serial_dir=serial, chart=False)
        summary = (out / "summary.md").read_text()
        heading = "## Work done (from the serial logs, not part of the verdict)"
        self.assertLess(summary.index("Serial log time mapping per VM:"), summary.index(heading))
        self.assertLess(summary.index(heading), summary.index("## Balloon direction reversals in Phase 2"))
        self.assertIn("| Phase 2 | S (static) | 12 | 8 | 2,400 | 7,200 | 0 | 0 | n/a |", summary)
        self.assertIn("| Phase 2 | M (MemoryOS) | 8 | 4 | 600 | 520 | 264 | 8 | 80 |", summary)
        self.assertIn("| Phase 2 | 0.6667 | 0.5000 | 0.2500 | 0.0722 |", summary)
        self.assertIn("| vm-0005 | M | 2 | 150 | 130 | 66 | 80 | 20 |", summary)
        for line in apr.WORK_DEFINITIONS:
            self.assertIn(f"- {line}\n", summary)
        self.assertNotIn("\u2014", summary)
        results = json.loads((out / "results.json").read_text())
        self.assertEqual(results["groups"]["M"]["phase2"]["work"]["schedule_progress_s"], 520)
        self.assertEqual(results["work"]["definitions"], list(apr.WORK_DEFINITIONS))
        self.assertEqual(results["verdict"]["verdict"], "SUCCESS")


class RecorderBeatsLateSerialTimesTests(TempDirTest):
    def test_a_kill_the_recorder_saw_in_phase1_is_not_moved_into_phase2(self):
        # The recorder column is 0 throughout Phase 2 for vm-0005; a serial line mapped late by the
        # boot gap must not turn into a Phase 2 kill.
        serial = self.dir / "serial"
        (serial / "vm-0005").mkdir(parents=True)
        (serial / "vm-0005" / "serial.log").write_text(
            workload("vm-0005", 35.2, "start seed=11 total_mib=985 plan=0 start_uptime_s=34.87") + "\n"
            + "[ 1700.500000] Out of memory: Killed process 345 (python3) total-vm:1000kB\n"
        )
        r = self.analyze(scenario(m_phase2=800), serial_logs=apr.load_serial_logs(serial))
        self.assertEqual(r["vms"]["vm-0005"]["phase2"]["oom_kills"], 0)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")


if __name__ == "__main__":
    unittest.main()
