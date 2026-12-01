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


if __name__ == "__main__":
    unittest.main()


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

