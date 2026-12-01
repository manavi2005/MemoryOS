"""Tests for combine_crossover.py on results.json files written by analyze_paired_run.py.

Each run is a synthetic 8-VM recorder CSV analysed by analyze_paired_run.py, so the
combination reads the keys that script really writes.

Run from the repository root:
    python -m unittest validation/firecracker_lab/test_combine_crossover.py
"""

import contextlib
import io
import json
import logging
import math
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import analyze_paired_run as apr  # noqa: E402
import combine_crossover as cc  # noqa: E402
import test_analyze_paired_run as tapr  # noqa: E402  (CSV helpers)

apr.log.setLevel(logging.ERROR)
cc.log.setLevel(logging.ERROR)

STEP = 60  # one sample a minute is enough here: the combination reads group means and counts
LIVE, END = tapr.LIVE, tapr.END
GROUPS = {
    "C": {"static_vms": apr.STATIC_VMS, "managed_vms": apr.MANAGED_VMS},
    "D": {"static_vms": apr.MANAGED_VMS, "managed_vms": apr.STATIC_VMS},
}


def decide(r_c=0.8, r_d=0.8, p_c=1.0, p_d=1.0, static_kills=None, managed_kills=None, covered=None, host=None):
    """combine_crossover.decide_verdict with every check passing unless a value says otherwise."""
    return cc.decide_verdict(
        {"r_C": r_c, "r_D": r_d, "p_C": p_c, "p_D": p_d},
        static_kills or {"C": (0, 0), "D": (0, 0)},
        managed_kills or {"C": (0, 0), "D": (0, 0)},
        covered or {"C": 59.0, "D": 59.0},
        host or {"C": 4000.0, "D": 4000.0},
    )


class CrossoverTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def row_maker(self, run, static=1000, managed1=1000, managed2=800, change=None):
        """Every static VM backs `static` MiB; every managed VM managed1 before go-live and managed2 after."""
        managed_vms = GROUPS[run]["managed_vms"]

        def row_for(t, vm):
            row = tapr.default_row(t, vm)
            if vm in managed_vms:
                row["fc_rss_mib"] = managed2 if t >= LIVE else managed1
            else:
                row["fc_rss_mib"] = static
            if change is not None:
                change(t, vm, row)
            return row
        return row_for

    def write_run_csv(self, run, end=None, **kwargs):
        path = self.dir / f"run-{run}.csv"
        tapr.write_csv(path, self.row_maker(run, **kwargs), range(tapr.T0, end or END + 300, STEP))
        return path

    def results(self, run, end=None, groups=None, serial_logs=None, **kwargs):
        """One run's results.json as analyze_paired_run.py writes it, parsed back."""
        path = self.write_run_csv(run, end=end, **kwargs)
        results, _ = apr.analyze(apr.load_rows(path), LIVE, 60, serial_logs=serial_logs, **(groups or GROUPS[run]))
        return json.loads(json.dumps(apr.clean_for_json(results)))

    def combine(self, c=None, d=None):
        return cc.combine(self.results("C", **(c or {})), self.results("D", **(d or {})))


class MathTests(CrossoverTest):
    def test_r_and_s_on_hand_computed_numbers(self):
        # Run C: managed (slots 5-8) 1080 then 900 per VM against 1000, so p_C = 1.08 and r_C = 0.9.
        # Run D: managed (slots 1-4) 750 then 625 per VM against 1000, so p_D = 0.75 and r_D = 0.625.
        # R = sqrt(0.9 * 0.625) = sqrt(0.5625) = 0.75; reduction 0.25.
        # S = sqrt(0.9 / 0.625) = sqrt(1.44) = 1.2; Phase 1 S = sqrt(1.08 / 0.75) = sqrt(1.44) = 1.2.
        r = self.combine(c={"managed1": 1080, "managed2": 900}, d={"managed1": 750, "managed2": 625})
        self.assertAlmostEqual(r["ratios"]["r_C"], 0.9)
        self.assertAlmostEqual(r["ratios"]["r_D"], 0.625)
        self.assertAlmostEqual(r["ratios"]["p_C"], 1.08)
        self.assertAlmostEqual(r["ratios"]["p_D"], 0.75)
        self.assertAlmostEqual(r["verdict"]["combined_ratio"], 0.75)
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.25)
        self.assertAlmostEqual(r["verdict"]["slot_effect_phase2"], 1.2)
        self.assertAlmostEqual(r["verdict"]["slot_effect_phase1"], 1.2)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")
        reading = r["slot_effect"]["reading_phase2"]
        self.assertIn("(vm-0005, vm-0006, vm-0007, vm-0008) ran 1.2000 times as heavy", reading)
        self.assertIn("static group's slots ran 0.8333 times as heavy", reading)
        # Each run's own verdict is reported as stored: both fail their own Phase 1 match.
        self.assertEqual(r["runs"]["C"]["own_verdict"], "INVALID")
        self.assertEqual(r["runs"]["D"]["own_verdict"], "INVALID")
        self.assertAlmostEqual(r["runs"]["C"]["own_reduction"], 0.1)
        self.assertAlmostEqual(r["runs"]["D"]["own_reduction"], 0.375)
        self.assertEqual(r["warnings"], [])

    def test_formulas(self):
        self.assertAlmostEqual(cc.combined_ratio(0.81, 0.64), 0.72)  # sqrt(0.5184)
        self.assertAlmostEqual(cc.slot_effect(0.81, 0.64), 1.125)  # sqrt(1.265625)
        self.assertAlmostEqual(cc.slot_effect(0.64, 0.81), 1 / 1.125)
        self.assertIsNone(cc.combined_ratio(None, 0.8))
        self.assertIsNone(cc.slot_effect(0.8, 0))


class ValidityTests(CrossoverTest):
    def test_invalid_when_both_phase1_ratios_below_0_95(self):
        r = self.combine(c={"managed1": 940, "managed2": 700}, d={"managed1": 900, "managed2": 700})
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertFalse(r["verdict"]["validity"]["b_phase1_follows_slots"])
        self.assertTrue(r["verdict"]["validity"]["a_static_groups_unbroken"])
        self.assertTrue(r["verdict"]["validity"]["c_phase2_complete"])
        self.assertIn("follows the group labels", r["verdict"]["reasons"][0])
        self.assertIn("both below 0.95", r["verdict"]["reasons"][0])
        # Every number is still reported.
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.3)
        self.assertAlmostEqual(r["verdict"]["slot_effect_phase1"], math.sqrt(0.94 / 0.9))

    def test_invalid_when_both_phase1_ratios_above_1_05(self):
        verdict, reasons, validity = decide(p_c=1.06, p_d=1.2)
        self.assertEqual(verdict, "INVALID")
        self.assertIn("both above 1.05", reasons[0])
        self.assertFalse(validity["b_phase1_follows_slots"])

    def test_valid_when_opposite_sides(self):
        r = self.combine(c={"managed1": 800, "managed2": 700}, d={"managed1": 1200, "managed2": 700})
        self.assertAlmostEqual(r["ratios"]["p_C"], 0.8)
        self.assertAlmostEqual(r["ratios"]["p_D"], 1.2)
        self.assertTrue(r["verdict"]["valid"])
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")

    def test_phase1_band_edges(self):
        self.assertEqual(decide(p_c=0.96, p_d=0.80)[0], "SUCCESS")  # one within 5% of 1
        self.assertEqual(decide(p_c=0.95, p_d=0.80)[0], "SUCCESS")  # 0.95 is not below 0.95
        self.assertEqual(decide(p_c=0.9499, p_d=0.80)[0], "INVALID")
        self.assertEqual(decide(p_c=1.05, p_d=1.30)[0], "SUCCESS")
        self.assertEqual(decide(p_c=1.0501, p_d=1.30)[0], "INVALID")
        self.assertEqual(decide(p_c=0.90, p_d=1.10)[0], "SUCCESS")

    def test_static_kills_make_it_invalid(self):
        def static_oom(t, vm, row):  # vm-0006 is static in Run D
            if vm == "vm-0006" and t >= LIVE + 600:
                row["oom_kill_total"] = 1

        def static_killed_step(t, vm, row):  # vm-0004 is static in Run C
            if vm == "vm-0004" and t >= LIVE + 900:
                row["killed_steps"] = 2

        r = self.combine(c={"managed2": 600}, d={"managed2": 600, "change": static_oom})
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertFalse(r["verdict"]["validity"]["a_static_groups_unbroken"])
        self.assertEqual(r["runs"]["D"]["phase2_kills"]["static"], {"oom_kills": 1, "killed_steps": 0})
        self.assertIn("Run D's static group had 1 guest OOM kills", r["verdict"]["reasons"][0])
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.4)

        r = self.combine(c={"managed2": 600, "change": static_killed_step}, d={"managed2": 600})
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertIn("Run C's static group had 0 guest OOM kills and 2 killed steps", r["verdict"]["reasons"][0])

    def test_incomplete_phase2_is_invalid(self):
        # Run D stops 50 minutes into Phase 2.
        r = self.combine(d={"end": LIVE + 50 * 60 + 1})
        self.assertAlmostEqual(r["runs"]["D"]["phase2_covered_minutes"], 50)
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertFalse(r["verdict"]["validity"]["c_phase2_complete"])
        self.assertIn("Run D's complete samples reach 50.0 minutes", r["verdict"]["reasons"][0])
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.2)
        # Exactly 55 minutes is enough.
        r = self.combine(c={"end": LIVE + 55 * 60 + 1})
        self.assertAlmostEqual(r["runs"]["C"]["phase2_covered_minutes"], 55)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")

    def test_every_failed_check_is_listed(self):
        verdict, reasons, validity = decide(p_c=0.9, p_d=0.9, static_kills={"C": (1, 0), "D": (0, 0)},
                                            covered={"C": 59.0, "D": 10.0})
        self.assertEqual(verdict, "INVALID")
        self.assertEqual(len(reasons), 3)
        self.assertFalse(validity["valid"])

    def test_missing_numbers_are_invalid(self):
        self.assertEqual(decide(r_c=None)[0], "INVALID")
        self.assertEqual(decide(p_d=None)[0], "INVALID")
        self.assertIsNone(decide(p_d=None)[2]["b_phase1_follows_slots"])
        self.assertEqual(decide(static_kills={"C": (None, None), "D": (0, 0)})[0], "INVALID")
        self.assertEqual(decide(covered={"C": None, "D": 59.0})[0], "INVALID")


class VerdictTests(CrossoverTest):
    def test_boundary_at_15_percent(self):
        # r_C = 0.68, r_D = 1.0625: R = sqrt(0.7225) = 0.85, a reduction of exactly 15%.
        r = self.combine(c={"managed2": 680}, d={"managed2": 1062.5})
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.15)
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")
        r = self.combine(c={"managed2": 680}, d={"managed2": 1063})
        self.assertLess(r["verdict"]["combined_reduction"], 0.15)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")
        self.assertEqual(decide(r_c=0.85, r_d=0.85)[0], "SUCCESS")
        self.assertEqual(decide(r_c=0.851, r_d=0.851)[0], "PARTIAL")

    def test_boundary_at_5_percent(self):
        # r_C = 0.76, r_D = 1.1875: R = sqrt(0.9025) = 0.95, a reduction of exactly 5%.
        r = self.combine(c={"managed2": 760}, d={"managed2": 1187.5})
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.05)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")
        r = self.combine(c={"managed2": 760}, d={"managed2": 1188})
        self.assertLess(r["verdict"]["combined_reduction"], 0.05)
        self.assertEqual(r["verdict"]["verdict"], "FAILURE")
        self.assertEqual(decide(r_c=0.95, r_d=0.95)[0], "PARTIAL")
        self.assertEqual(decide(r_c=0.951, r_d=0.951)[0], "FAILURE")

    def test_managed_kills_downgrade_success_to_partial(self):
        def managed_killed_step(t, vm, row):  # vm-0007 is managed in Run C
            if vm == "vm-0007" and t >= LIVE + 1200:
                row["killed_steps"] = 1

        def managed_oom(t, vm, row):  # vm-0001 is managed in Run D
            if vm == "vm-0001" and t >= LIVE + 1800:
                row["oom_kill_total"] = 3

        r = self.combine(c={"managed2": 700, "change": managed_killed_step}, d={"managed2": 700})
        self.assertAlmostEqual(r["verdict"]["combined_reduction"], 0.3)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")
        self.assertIn("Run C: 0 guest OOM kills and 1 killed steps", r["verdict"]["reasons"][0])

        r = self.combine(c={"managed2": 700}, d={"managed2": 700, "change": managed_oom})
        self.assertEqual(r["runs"]["D"]["phase2_kills"]["managed"], {"oom_kills": 3, "killed_steps": 0})
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")
        # Kills in a managed group do not make a small reduction any better.
        self.assertEqual(decide(r_c=0.97, r_d=0.97, managed_kills={"C": (1, 0), "D": (0, 0)})[0], "FAILURE")

    def test_host_floor_is_failure(self):
        def host_dip(t, vm, row):
            if t == LIVE + 1200:
                row["host_available_mib"] = 200
        r = self.combine(c={"managed2": 700}, d={"managed2": 700, "change": host_dip})
        self.assertEqual(r["runs"]["D"]["host_min_available_mib_phase2"], 200)
        self.assertEqual(r["verdict"]["verdict"], "FAILURE")
        self.assertIn("Run D's Linux VM host_available_mib fell to 200 MiB", r["verdict"]["reasons"][0])
        self.assertEqual(decide(host={"C": 256.0, "D": 4000.0})[0], "SUCCESS")
        self.assertEqual(decide(host={"C": 255.0, "D": 4000.0})[0], "FAILURE")


class OutputTests(CrossoverTest):
    def write_results(self, run, **kwargs):
        out = self.dir / f"run-{run.lower()}-results"
        csv_path = self.write_run_csv(run, **kwargs)
        apr.run(csv_path, LIVE, out, 60, chart=False, **GROUPS[run])
        return out / "results.json"

    def test_main_writes_results_and_summary(self):
        def run_d_extras(t, vm, row):
            # Managed balloons: vm-0001 goes 200, 300, 250 MiB (one reversal); vm-0002 to vm-0004 hold 200 MiB.
            if vm in apr.STATIC_VMS and t >= LIVE:
                held = 200
                if vm == "vm-0001":
                    held = 200 if t < LIVE + 600 else 300 if t < LIVE + 1200 else 250
                row["balloon_target_mib"] = row["balloon_actual_mib"] = held
            if vm == "vm-0003" and t == LIVE + 900:
                row["guest_available_mib"] = 150

        run_c = self.write_results("C", managed2=900)
        run_d = self.write_results("D", managed2=625, change=run_d_extras)
        out = self.dir / "crossover"
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(cc.main(["--run-c", str(run_c), "--run-d", str(run_d), "--out", str(out)]), 0)
        self.assertIn("verdict: SUCCESS", printed.getvalue())

        results = json.loads((out / "results.json").read_text())
        v = results["verdict"]
        self.assertEqual(v["verdict"], "SUCCESS")
        self.assertAlmostEqual(v["combined_reduction"], 0.25)
        self.assertEqual(v["rule"], list(cc.RULE))
        self.assertEqual(results["inputs"], {"run_c": str(run_c), "run_d": str(run_d)})
        self.assertEqual(results["warnings"], [])
        c, d = results["runs"]["C"], results["runs"]["D"]
        self.assertEqual(c["own_verdict"], "PARTIAL")  # 10% on its own
        self.assertEqual(d["own_verdict"], "SUCCESS")  # 37.5% on its own
        self.assertEqual(d["static_vms"], list(apr.MANAGED_VMS))
        self.assertEqual(d["managed_vms"], list(apr.STATIC_VMS))
        self.assertEqual(d["live_start_utc"], apr.utc_text(LIVE))
        self.assertEqual(d["live_end_utc"], apr.utc_text(END))
        # 60 Phase 2 samples; vm-0001 holds 200 for 10, 300 for 10 and 250 for 40 (mean 250), the others 200.
        self.assertAlmostEqual(d["managed_balloon_mib_phase2"]["mean"], 850)
        self.assertEqual(c["managed_balloon_mib_phase2"]["mean"], 0)
        self.assertEqual(d["managed_reversals_phase2"]["target_changes"], 6)
        self.assertEqual(d["managed_reversals_phase2"]["target_reversals"], 1)
        self.assertEqual(d["managed_reversals_phase2_per_vm"]["vm-0001"]["target_reversals"], 1)
        self.assertIsNone(d["managed_reversals_phase2"]["agent_log_reversals"])  # analysed without an agent log
        self.assertEqual(d["lowest_guest_available_mib_phase2"]["managed"], {"mib": 150, "vm": "vm-0003"})
        self.assertEqual(d["lowest_guest_available_mib_phase2"]["static"], {"mib": 700, "vm": "vm-0005"})
        self.assertEqual(c["phase2_kills"]["managed"], {"oom_kills": 0, "killed_steps": 0})
        self.assertEqual(c["host_min_available_mib_phase2"], 4000)

        summary = (out / "summary.md").read_text()
        self.assertIn("Verdict: **SUCCESS**", summary)
        for paragraph in cc.RULE:
            self.assertIn(f"> {paragraph}\n", summary)
        self.assertIn("| Own verdict (as stored) | PARTIAL | SUCCESS |", summary)
        self.assertIn("| Lowest guest MemAvailable, Phase 2, M | 700 MiB (vm-0005) | 150 MiB (vm-0003) |", summary)
        self.assertIn("| Managed balloons held, Phase 2 mean (MiB) | 0 | 850 |", summary)
        self.assertIn("| vm-0001 | 3 | 1 | 1 | n/a | n/a |", summary)
        self.assertNotIn("\u2014", summary)
        # No independent-checks.json in --out: the generic pointer to the write-up, right after the reasons.
        self.assertIn(
            "in Phase 2.\n\nThis is the verdict of the rule alone. The rule counts host memory and kills, not the "
            "work the guests finished; read it with the section \"Runs C and D combined\" in "
            "docs/validation/firecracker-results.md.\n\nCombined reduction",
            summary,
        )

    def test_summary_caveat_reads_the_independent_checks(self):
        run_c = self.write_results("C", managed2=900)
        run_d = self.write_results("D", managed2=625)
        plain, checked = self.dir / "plain", self.dir / "checked"
        checked.mkdir()
        checks = {
            "work_steps_ratio": 0.287,
            "min_guest_available_mib": [3, 0],
            "equal_work_saving_estimate_pct": [7, 19],
            "summary": "not quoted",
        }
        (checked / cc.CHECKS_FILE).write_text(json.dumps(checks))
        for out in (plain, checked):
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cc.main(["--run-c", str(run_c), "--run-d", str(run_d), "--out", str(out)]), 0)

        # results.json does not depend on the checks file.
        self.assertEqual((plain / "results.json").read_text(), (checked / "results.json").read_text())
        caveat = (
            "This is the verdict of the rule alone. Read it with independent-checks.json in this folder and the "
            "section \"Runs C and D combined\" in docs/validation/firecracker-results.md: the managed guests did "
            "much less work than their static twins (about 29% of their workload steps), two managed guests were "
            "squeezed to 3 and 0 MiB available, and at equal work the saving is an estimated 7 to 19%."
        )
        summary = (checked / "summary.md").read_text()
        reasons = "".join(f"- {r}\n" for r in json.loads((checked / "results.json").read_text())["verdict"]["reasons"])
        self.assertIn(f"Verdict: **SUCCESS**\n\n{reasons}\n{caveat}\n\nCombined reduction", summary)
        # Only that paragraph differs from the summary written without the checks file.
        without = (plain / "summary.md").read_text().split("\n")
        with_checks = summary.split("\n")
        self.assertEqual(len(without), len(with_checks))
        differing = [(a, b) for a, b in zip(without, with_checks) if a != b]
        self.assertEqual(len(differing), 1)
        self.assertEqual(differing[0][1], caveat)

    def test_caveat_paragraph_with_partial_or_bad_checks(self):
        self.assertEqual(
            cc.caveat_paragraph({"work_steps_ratio": 0.5, "min_guest_available_mib": [12.5]}),
            "This is the verdict of the rule alone. Read it with independent-checks.json in this folder and the "
            "section \"Runs C and D combined\" in docs/validation/firecracker-results.md: the managed guests did "
            "much less work than their static twins (about 50% of their workload steps) and one managed guest was "
            "squeezed to 12.5 MiB available.",
        )
        self.assertIn("an estimated 9%.", cc.caveat_paragraph({"equal_work_saving_estimate_pct": [9, 9]}))
        # Fields of the wrong type are left out rather than printed.
        bad = {"work_steps_ratio": "29%", "min_guest_available_mib": [], "equal_work_saving_estimate_pct": [7, None]}
        self.assertEqual(
            cc.caveat_paragraph(bad),
            "This is the verdict of the rule alone. Read it with independent-checks.json in this folder and the "
            "section \"Runs C and D combined\" in docs/validation/firecracker-results.md.",
        )
        # A missing, unreadable or non-object file gives the generic sentence.
        self.assertIsNone(cc.load_checks(self.dir))
        (self.dir / cc.CHECKS_FILE).write_text("[1, 2]")
        self.assertIsNone(cc.load_checks(self.dir))
        (self.dir / cc.CHECKS_FILE).write_text("{not json")
        with self.assertLogs(cc.log, "WARNING"):
            self.assertIsNone(cc.load_checks(self.dir))
        self.assertIn("The rule counts host memory and kills", cc.caveat_paragraph(None))

    def test_groups_not_swapped_warn(self):
        r = cc.combine(self.results("C"), self.results("D", groups=GROUPS["C"]))
        self.assertTrue(any("not Run C's swapped" in w for w in r["warnings"]))

    def test_unreadable_input_is_an_error(self):
        bad = self.dir / "bad.json"
        bad.write_text("[1, 2]")
        with contextlib.redirect_stdout(io.StringIO()), self.assertLogs(cc.log, "ERROR") as logged:
            self.assertEqual(cc.main(["--run-c", str(bad), "--run-d", str(bad), "--out", str(self.dir / "o")]), 1)
        self.assertIn("does not hold analyze_paired_run.py's results.json", logged.output[0])
        self.assertFalse((self.dir / "o").exists())

    def test_rule_matches_the_run_thresholds_and_has_no_em_dash(self):
        self.assertEqual(cc.SUCCESS_REDUCTION, apr.SUCCESS_REDUCTION)
        self.assertEqual(cc.PARTIAL_REDUCTION, apr.PARTIAL_REDUCTION)
        self.assertEqual(cc.HOST_FLOOR_MIB, apr.HOST_FLOOR_MIB)
        self.assertEqual(cc.DECIMALS, apr.DECIMALS)
        for paragraph in cc.RULE:
            self.assertNotIn("\u2014", paragraph)
        self.assertNotIn("\u2014", Path(cc.__file__).read_text())
        self.assertNotIn("\u2014", cc.RULE_EF)

    def test_run_aliases_give_the_same_output(self):
        run_c = self.write_results("C", managed2=900)
        run_d = self.write_results("D", managed2=625)
        outputs = []
        for flags in (("--run-c", "--run-d"), ("--run-1", "--run-2")):
            out = self.dir / flags[0].lstrip("-")
            args = [flags[0], str(run_c), flags[1], str(run_d), "--out", str(out)]
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(cc.main(args), 0)
            outputs.append(((out / "results.json").read_text(), (out / "summary.md").read_text()))
        self.assertEqual(outputs[0], outputs[1])
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cc.main(["--rule", "xy", "--run-1", str(run_c), "--run-2", str(run_d), "--out", str(self.dir / "x")])
        with self.assertRaises(ValueError):
            cc.run(run_c, run_d, self.dir / "y", rule="xy")

    def test_cd_work_section_is_new_and_outside_the_verdict(self):
        logs_c = work_logs(GROUPS["C"], static_steps=50, managed_steps=20)
        logs_d = work_logs(GROUPS["D"], static_steps=50, managed_steps=10)
        r = cc.combine(self.results("C", serial_logs=logs_c), self.results("D", serial_logs=logs_d))
        plain = cc.combine(self.results("C"), self.results("D"))
        self.assertEqual(r["verdict"], plain["verdict"])  # work is not part of the cd rule
        steps = r["work"]["ratios_managed_over_static"]["phase2"]["steps"]
        self.assertAlmostEqual(steps["C"], 0.4)
        self.assertAlmostEqual(steps["D"], 0.2)
        self.assertAlmostEqual(steps["combined"], math.sqrt(0.08))
        self.assertIsNone(plain["work"]["ratios_managed_over_static"]["phase2"]["steps"]["combined"])
        summary = cc.render_summary(r)
        self.assertIn("## Work done (not part of this rule's verdict)", summary)
        self.assertIn("| Steps finished, Phase 2, S / M | 200 / 80 | 200 / 40 |  |", summary)
        self.assertIn("| Steps finished ratio, Phase 2 | 0.4000 | 0.2000 | 0.2828 |", summary)
        self.assertLess(summary.index("## Work done"), summary.index("## Warnings"))


# ---------------------------------------------------------------- --rule ef

# Guest uptimes: Phase 2 is [1200, 4800) here (LIVE = T0 + 20 min).
P2_START = LIVE - tapr.T0


def guest_log(vm, phase1_steps, phase2_steps, mib, stall_at=None):
    """A serial log with 60 s steps: phase1_steps finish before go-live, phase2_steps after it.

    Every step uses `mib`; meminfo lines come every 10 s, with 120 s of silence from stall_at if given.
    """
    lines = [tapr.workload(vm, 30, "start seed=11 total_mib=983 plan=0 start_uptime_s=30.00")]
    planned = 0
    for index in range(phase1_steps):
        lines.append(tapr.step_line(vm, P2_START - 600 + index, planned, 60, mib))
        planned += 60
    for index in range(phase2_steps):
        lines.append(tapr.step_line(vm, P2_START + 60 * index + 30, planned, 60, mib))
        planned += 60
    for t in range(40, 5000, 10):
        if stall_at is not None and stall_at < t < stall_at + 120:
            continue
        lines.append(tapr.meminfo_line(vm, t, 300))
    return "\n".join(lines) + "\n"


def work_logs(groups, static_steps, managed_steps, static_mib=100, managed_mib=100, phase1_steps=5,
              managed_phase1_steps=None, stall_at=None):
    """{vm: (path, text)} for one run.

    Every static VM finishes static_steps in Phase 2 and every managed VM managed_steps.
    """
    logs = {}
    for vm in groups["static_vms"]:
        logs[vm] = (f"{vm}.log", guest_log(vm, phase1_steps, static_steps, static_mib))
    for vm in groups["managed_vms"]:
        first = phase1_steps if managed_phase1_steps is None else managed_phase1_steps
        logs[vm] = (f"{vm}.log", guest_log(vm, first, managed_steps, managed_mib, stall_at))
    return logs


# Run E and Run F use Run C's and Run D's layouts: the groups swap between the slot blocks.
RUNS_EF = cc.RUNS_EF
EF_LAYOUT = {"E": "C", "F": "D"}
EF_GROUPS = {run: GROUPS[layout] for run, layout in EF_LAYOUT.items()}
MEMORY_OK = {"mib": 200.0, "vm": "vm-0005", "vms_without_reading": []}


def decide_ef(r_e=0.8, r_f=0.8, w_e=1.0, w_f=1.0, p_e=1.0, p_f=1.0, static_kills=None, managed_kills=None,
              covered=None, static_progress=None, managed_lowest=None, host=None):
    """combine_crossover.decide_verdict_ef with every check passing unless a value says otherwise."""
    return cc.decide_verdict_ef(
        {"r_E": r_e, "r_F": r_f, "w_E": w_e, "w_F": w_f, "p_E": p_e, "p_F": p_f},
        static_kills or {"E": (0, 0), "F": (0, 0)},
        managed_kills or {"E": (0, 0), "F": (0, 0)},
        covered or {"E": 59.0, "F": 59.0},
        static_progress or {"E": 12000.0, "F": 12000.0},
        managed_lowest or {"E": MEMORY_OK, "F": MEMORY_OK},
        host or {"E": 4000.0, "F": 4000.0},
    )


def lowest(mib, vm="vm-0006"):
    return {"E": {"mib": mib, "vm": vm, "vms_without_reading": []}, "F": MEMORY_OK}


class RuleEfVerdictTests(unittest.TestCase):
    def test_rule_text_is_verbatim(self):
        self.assertEqual(
            cc.RULE_EF,
            "MEMORY: r_E and r_F are the managed/static ratios of mean summed Firecracker RSS over Phase 2 (sample "
            "means); R_mem = sqrt(r_E x r_F); reduction = 1 - R_mem. WORK: w_E and w_F are the managed/static ratios "
            "of schedule progress over Phase 2; R_work = sqrt(w_E x w_F). PLACEBO: P = sqrt(p_E x p_F) where p are "
            "the Phase 1 managed/static ratios of mean summed Firecracker RSS. VALIDITY: (a) no OOM kill or killed "
            "workload step in either static group in Phase 2; (b) 0.90 <= P <= 1.10; (c) both Phase 2 windows have "
            "at least 55 minutes of samples; (d) both static groups made schedule progress in Phase 2. VERDICT: "
            "SUCCESS if reduction >= 0.15 and R_work >= 0.90 and no managed guest had an OOM kill or killed step in "
            "Phase 2 and no managed guest's MemAvailable fell below 32 MiB in Phase 2 and the Linux VM stayed at or "
            "above 256 MiB available; PARTIAL if not SUCCESS and reduction >= 0.05 and R_work >= 0.75 and the Linux "
            "VM stayed at or above 256 MiB; FAILURE otherwise. If invalid, still report every number.",
        )

    def test_reduction_boundaries(self):
        self.assertEqual(decide_ef(r_e=0.85, r_f=0.85)[0], "SUCCESS")  # exactly 15%
        self.assertEqual(decide_ef(r_e=0.851, r_f=0.851)[0], "PARTIAL")
        self.assertEqual(decide_ef(r_e=0.95, r_f=0.95)[0], "PARTIAL")  # exactly 5%
        verdict, reasons, _ = decide_ef(r_e=0.951, r_f=0.951)
        self.assertEqual(verdict, "FAILURE")
        self.assertEqual(reasons, ["The reduction was 4.9%, below 5%."])
        self.assertEqual(decide_ef(r_e=0.68, r_f=1.0625)[0], "SUCCESS")  # sqrt(0.7225) = 0.85

    def test_work_boundaries(self):
        self.assertEqual(decide_ef(w_e=0.9, w_f=0.9)[0], "SUCCESS")
        verdict, reasons, _ = decide_ef(w_e=0.899, w_f=0.899)
        self.assertEqual(verdict, "PARTIAL")
        self.assertIn("R_work was 0.8990, below 0.90", reasons[0])
        self.assertEqual(decide_ef(w_e=0.81, w_f=1.0)[0], "SUCCESS")  # sqrt(0.81) = 0.9
        self.assertEqual(decide_ef(w_e=0.75, w_f=0.75)[0], "PARTIAL")
        verdict, reasons, _ = decide_ef(w_e=0.749, w_f=0.749)
        self.assertEqual(verdict, "FAILURE")
        self.assertEqual(reasons, ["R_work was 0.7490, below 0.75."])
        self.assertEqual(decide_ef(w_e=0.0, w_f=1.0)[0], "FAILURE")  # a managed group that got nothing done

    def test_placebo_boundaries(self):
        self.assertEqual(decide_ef(p_e=0.9, p_f=0.9)[0], "SUCCESS")
        self.assertEqual(decide_ef(p_e=0.81, p_f=1.0)[0], "SUCCESS")  # P = 0.9
        self.assertEqual(decide_ef(p_e=1.1, p_f=1.1)[0], "SUCCESS")
        self.assertEqual(decide_ef(p_e=1.21, p_f=1.0)[0], "SUCCESS")  # P = 1.1
        for p in (0.8999, 1.1001):
            verdict, reasons, validity = decide_ef(p_e=p, p_f=p)
            self.assertEqual(verdict, "INVALID")
            self.assertFalse(validity["b_placebo_within_band"])
            self.assertIn("outside 0.90 to 1.10", reasons[0])
        # Opposite sides of 1 are not enough on their own, unlike the cd rule.
        self.assertEqual(decide_ef(p_e=0.6679, p_f=1.2843)[0], "SUCCESS")  # P = 0.9261
        self.assertEqual(decide_ef(p_e=0.6, p_f=1.2)[0], "INVALID")  # P = 0.8485

    def test_managed_memavailable_boundary(self):
        self.assertEqual(decide_ef(managed_lowest=lowest(32.0))[0], "SUCCESS")
        verdict, reasons, _ = decide_ef(managed_lowest=lowest(31.0))
        self.assertEqual(verdict, "PARTIAL")
        self.assertEqual(reasons, ["Run E's managed guest vm-0006 went down to 31 MiB MemAvailable in Phase 2, below "
                                   "32 MiB."])
        unknown = {"E": {"mib": 200.0, "vm": "vm-0005", "vms_without_reading": ["vm-0007"]}, "F": MEMORY_OK}
        verdict, reasons, _ = decide_ef(managed_lowest=unknown)
        self.assertEqual(verdict, "PARTIAL")
        self.assertIn("lacks a Phase 2 MemAvailable reading for vm-0007", reasons[0])

    def test_host_boundary(self):
        self.assertEqual(decide_ef(host={"E": 256.0, "F": 4000.0})[0], "SUCCESS")
        verdict, reasons, _ = decide_ef(host={"E": 4000.0, "F": 255.0})
        self.assertEqual(verdict, "FAILURE")
        self.assertEqual(reasons, ["Run F's Linux VM host_available_mib fell to 255 MiB in Phase 2 (the limit is 256 "
                                   "MiB)."])
        verdict, reasons, _ = decide_ef(host={"E": None, "F": 4000.0})
        self.assertEqual(verdict, "FAILURE")
        self.assertIn("could not be made", reasons[0])

    def test_managed_kills_cap_at_partial(self):
        verdict, reasons, _ = decide_ef(managed_kills={"E": (0, 2), "F": (0, 0)})
        self.assertEqual(verdict, "PARTIAL")
        self.assertEqual(reasons, ["Run E's managed group had 0 guest OOM kills and 2 killed steps in Phase 2."])
        self.assertEqual(decide_ef(managed_kills={"E": (None, None), "F": (0, 0)})[0], "PARTIAL")

    def test_failure_lists_the_other_misses_too(self):
        verdict, reasons, _ = decide_ef(r_e=0.97, r_f=0.97, w_e=0.8, w_f=0.8, managed_lowest=lowest(3.0))
        self.assertEqual(verdict, "FAILURE")
        self.assertEqual(reasons[0], "The reduction was 3.0%, below 5%.")
        self.assertIn("R_work was 0.8000, below 0.90", reasons[1])
        self.assertIn("went down to 3 MiB", reasons[2])
        self.assertEqual(len(reasons), 3)  # "below 15%" is not repeated

    def test_invalid_conditions(self):
        verdict, reasons, validity = decide_ef(static_kills={"E": (1, 0), "F": (0, 0)})
        self.assertEqual((verdict, validity["a_static_groups_unbroken"]), ("INVALID", False))
        self.assertIn("Run E's static group had 1 guest OOM kills", reasons[0])
        verdict, reasons, validity = decide_ef(covered={"E": 59.0, "F": 54.9})
        self.assertEqual((verdict, validity["c_phase2_complete"]), ("INVALID", False))
        self.assertEqual(decide_ef(covered={"E": 55.0, "F": 59.0})[0], "SUCCESS")
        verdict, reasons, validity = decide_ef(w_f=None, static_progress={"E": 12000.0, "F": 0.0})
        self.assertEqual((verdict, validity["d_static_progress"]), ("INVALID", False))
        self.assertFalse(validity["ratios_computable"])
        self.assertEqual(len(reasons), 2)
        self.assertIn("w_F cannot be computed", reasons[0])
        self.assertEqual(reasons[1], "Run F's static group made no schedule progress in Phase 2 (validity d).")
        verdict, _, validity = decide_ef(static_progress={"E": None, "F": 12000.0})
        self.assertEqual((verdict, validity["d_static_progress"]), ("INVALID", None))
        verdict, reasons, validity = decide_ef(r_e=None)
        self.assertEqual(verdict, "INVALID")
        self.assertIn("r_E cannot be computed", reasons[0])
        verdict, _, validity = decide_ef(p_e=None)
        self.assertEqual((verdict, validity["b_placebo_within_band"]), ("INVALID", None))

    def test_every_failed_check_is_listed(self):
        verdict, reasons, validity = decide_ef(
            p_e=0.5, p_f=0.5, static_kills={"E": (0, 1), "F": (0, 0)}, covered={"E": 10.0, "F": 59.0},
            static_progress={"E": 12000.0, "F": 0.0},
        )
        self.assertEqual(verdict, "INVALID")
        self.assertEqual(len(reasons), 4)  # (a), (b), (c) and (d)
        self.assertFalse(validity["valid"])
        self.assertTrue(validity["ratios_computable"])
        self.assertTrue(all(validity[key] is False for key in (
            "a_static_groups_unbroken", "b_placebo_within_band", "c_phase2_complete", "d_static_progress")))

    def test_labels_name_the_runs_in_the_reasons(self):
        labels = {"E": "Run E2", "F": "Run F2"}
        _, reasons, _ = cc.decide_verdict_ef(
            {"r_E": 0.8, "r_F": 0.8, "w_E": 1.0, "w_F": 1.0, "p_E": 1.0, "p_F": 1.0},
            {"E": (0, 0), "F": (0, 0)}, {"E": (0, 0), "F": (0, 0)}, {"E": 59.0, "F": 59.0},
            {"E": 1.0, "F": 1.0}, {"E": MEMORY_OK, "F": MEMORY_OK}, {"E": 100.0, "F": 4000.0}, labels,
        )
        self.assertTrue(reasons[0].startswith("Run E2's Linux VM"))

    def test_geometric_mean(self):
        self.assertEqual(cc.geometric_mean(0.0, 0.9), 0.0)
        self.assertAlmostEqual(cc.geometric_mean(0.81, 1.0), 0.9)
        self.assertIsNone(cc.geometric_mean(None, 0.9))
        self.assertIsNone(cc.geometric_mean(-0.1, 0.9))


class RuleEfCombineTests(CrossoverTest):
    def ef_results(self, run, name=None, logs=None, **kwargs):
        data = self.results(EF_LAYOUT[run], serial_logs=logs, **kwargs)
        if name is not None:
            data["inputs"]["run_name"] = name
        return data

    def test_hand_computed_numbers(self):
        # Run E: managed 1080 then 900 per VM against 1000 (p_E = 1.08, r_E = 0.9); managed guests finish 45 of
        # the static guests' 50 steps (w_E = 0.9), filling 50 MiB a step against 100 (MiB ratio 0.45).
        # Run F: 750 then 625 (p_F = 0.75, r_F = 0.625); 40 of 50 steps (w_F = 0.8), MiB ratio 0.4.
        # R_mem = sqrt(0.5625) = 0.75, reduction 25%; R_work = sqrt(0.72); P = sqrt(0.81) = 0.9.
        e = self.ef_results("E", "Run E", work_logs(EF_GROUPS["E"], 50, 45, managed_mib=50, stall_at=2000),
                            managed1=1080, managed2=900)
        f = self.ef_results("F", "Run F", work_logs(EF_GROUPS["F"], 50, 40, managed_mib=50),
                            managed1=750, managed2=625)
        r = cc.combine(e, f, rule="ef")
        v = r["verdict"]
        self.assertAlmostEqual(r["ratios"]["r_E"], 0.9)
        self.assertAlmostEqual(r["ratios"]["r_F"], 0.625)
        self.assertAlmostEqual(r["ratios"]["w_E"], 0.9)
        self.assertAlmostEqual(r["ratios"]["w_F"], 0.8)
        self.assertAlmostEqual(r["ratios"]["p_E"], 1.08)
        self.assertAlmostEqual(r["ratios"]["p_F"], 0.75)
        self.assertAlmostEqual(v["R_mem"], 0.75)
        self.assertAlmostEqual(v["reduction"], 0.25)
        self.assertAlmostEqual(v["R_work"], math.sqrt(0.72))
        self.assertAlmostEqual(v["P"], 0.9)
        self.assertTrue(v["valid"])
        self.assertEqual(v["verdict"], "PARTIAL")  # R_work 0.849 is below 0.90
        self.assertIn("R_work was 0.8485, below 0.90", v["reasons"][0])
        self.assertEqual(v["rule"], cc.RULE_EF)
        along = r["alongside"]
        self.assertAlmostEqual(along["placebo_adjusted_memory_ratio"], 0.75 / 0.9)
        self.assertAlmostEqual(along["placebo_adjusted_reduction"], 1 - 0.75 / 0.9)
        self.assertAlmostEqual(along["steps_ratio"]["combined"], math.sqrt(0.72))
        self.assertAlmostEqual(along["mib_filled_ratio"]["E"], 0.45)
        self.assertAlmostEqual(along["mib_filled_ratio"]["F"], 0.4)
        self.assertAlmostEqual(along["mib_filled_ratio"]["combined"], math.sqrt(0.18))
        # 120 s of silence from 2000: the gap is 2000 to 2120, so 110 s per managed VM in Run E.
        self.assertEqual(along["stall_s_phase2"]["E"], {"static": 0, "managed": 440})
        self.assertEqual(along["stall_s_phase2"]["F"], {"static": 0, "managed": 0})
        self.assertEqual(along["lowest_managed_available_mib_phase2"]["E"]["mib"], 700)
        self.assertEqual(r["labels"], {"E": "Run E", "F": "Run F"})
        self.assertEqual(r["warnings"], [])
        self.assertEqual(r["runs"]["E"]["own_verdict"], "INVALID")  # its own Phase 1 match fails, as stored

    def test_mirrored_crossover(self):
        # Run F is Run E with every VM's rows and log moved to its twin slot: every ratio repeats.
        logs = work_logs(EF_GROUPS["E"], 50, 30, managed_mib=40)
        e = self.ef_results("E", "Run E", logs, managed2=820)
        twin = {**dict(zip(apr.STATIC_VMS, apr.MANAGED_VMS)), **dict(zip(apr.MANAGED_VMS, apr.STATIC_VMS))}
        path = self.dir / "run-F.csv"
        tapr.write_csv(path, tapr.mirrored(self.row_maker("C", managed2=820)), range(tapr.T0, END + 300, STEP))
        mirrored_logs = {twin[vm]: entry for vm, entry in logs.items()}
        f, _ = apr.analyze(apr.load_rows(path), LIVE, 60, serial_logs=mirrored_logs, **EF_GROUPS["F"])
        f = json.loads(json.dumps(apr.clean_for_json(f)))
        f["inputs"]["run_name"] = "Run F"
        r = cc.combine(e, f, rule="ef")
        self.assertAlmostEqual(r["ratios"]["r_E"], 0.82)
        self.assertAlmostEqual(r["ratios"]["r_F"], 0.82)
        self.assertAlmostEqual(r["verdict"]["R_mem"], 0.82)
        self.assertAlmostEqual(r["verdict"]["R_work"], 0.6)
        self.assertAlmostEqual(r["verdict"]["P"], 1.0)
        self.assertAlmostEqual(r["alongside"]["mib_filled_ratio"]["combined"], 0.6 * 0.4)
        self.assertEqual(r["runs"]["E"]["work"], r["runs"]["F"]["work"])
        self.assertEqual(r["verdict"]["verdict"], "FAILURE")  # R_work 0.6 is below 0.75
        self.assertEqual(r["warnings"], [])

    def test_success_and_invalid_end_to_end(self):
        logs = {run: work_logs(EF_GROUPS[run], 50, 48) for run in RUNS_EF}
        r = cc.combine(self.ef_results("E", "Run E", logs["E"], managed2=800),
                       self.ef_results("F", "Run F", logs["F"], managed2=800), rule="ef")
        self.assertEqual(r["verdict"]["verdict"], "SUCCESS")
        self.assertAlmostEqual(r["verdict"]["R_work"], 0.96)

        def static_oom(t, vm, row):  # vm-0006 is static in Run F
            if vm == "vm-0006" and t >= LIVE + 600:
                row["oom_kill_total"] = 1

        r = cc.combine(self.ef_results("E", "Run E", logs["E"], managed2=800),
                       self.ef_results("F", "Run F", logs["F"], managed2=800, change=static_oom), rule="ef")
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertIn("Run F's static group had 1 guest OOM kills", r["verdict"]["reasons"][0])
        # Every number is still reported.
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.2)
        self.assertAlmostEqual(r["verdict"]["R_work"], 0.96)
        self.assertAlmostEqual(r["verdict"]["P"], 1.0)
        self.assertAlmostEqual(r["alongside"]["steps_ratio"]["combined"], 0.96)

    def test_without_serial_logs_it_is_invalid(self):
        r = cc.combine(self.ef_results("E", "Run E", managed2=800), self.ef_results("F", "Run F", managed2=800),
                       rule="ef")
        self.assertEqual(r["verdict"]["verdict"], "INVALID")
        self.assertIsNone(r["verdict"]["R_work"])
        self.assertIsNone(r["verdict"]["validity"]["d_static_progress"])
        self.assertAlmostEqual(r["verdict"]["reduction"], 0.2)

    def test_managed_memavailable_from_every_row(self):
        def dip(t, vm, row):  # vm-0002 is managed in Run F; its row dips while vm-0005's row is missing
            if vm == "vm-0002" and t == LIVE + 600:
                row["guest_available_mib"] = 20

        logs = {run: work_logs(EF_GROUPS[run], 50, 48) for run in RUNS_EF}
        e = self.ef_results("E", "Run E", logs["E"], managed2=800)
        path = self.write_run_csv("D", managed2=800, change=dip)
        rows = [row for row in apr.load_rows(path) if not (row["vm"] == "vm-0005" and row["epoch"] == LIVE + 600)]
        f, _ = apr.analyze(rows, LIVE, 60, serial_logs=logs["F"], **EF_GROUPS["F"])
        f = json.loads(json.dumps(apr.clean_for_json(f)))
        f["inputs"]["run_name"] = "Run F"
        r = cc.combine(e, f, rule="ef")
        self.assertEqual(r["runs"]["F"]["lowest_guest_available_mib_phase2"]["managed"]["mib"], 700)
        self.assertEqual(r["alongside"]["lowest_managed_available_mib_phase2"]["F"]["mib"], 20)
        self.assertEqual(r["verdict"]["verdict"], "PARTIAL")
        self.assertIn("vm-0002 went down to 20 MiB", r["verdict"]["reasons"][0])

    def test_labels(self):
        logs = {run: work_logs(EF_GROUPS[run], 50, 48) for run in RUNS_EF}
        r = cc.combine(self.ef_results("E", None, logs["E"]), self.ef_results("F", "Run F", logs["F"]), rule="ef")
        self.assertEqual(r["labels"], {"E": "Run 1", "F": "Run F"})
        self.assertIn("Run 1's results.json has no run_name, so it is labelled by its position.", r["warnings"])
        r = cc.combine(self.ef_results("E", "Run X", logs["E"]), self.ef_results("F", "Run X", logs["F"]), rule="ef")
        self.assertEqual(r["labels"], {"E": "Run X (1)", "F": "Run X (2)"})

    def test_main_writes_the_ef_results_and_summary(self):
        paths = {}
        for run, managed2, managed_steps in (("E", 800, 48), ("F", 780, 45)):
            data = self.ef_results(run, f"Run {run}", work_logs(EF_GROUPS[run], 50, managed_steps),
                                   managed2=managed2)
            paths[run] = self.dir / f"run-{run.lower()}.json"
            paths[run].write_text(json.dumps(data))
        out = self.dir / "ef"
        (out).mkdir()
        (out / cc.CHECKS_FILE).write_text(json.dumps({"work_steps_ratio": 0.287}))  # only the cd rule quotes it
        with contextlib.redirect_stdout(io.StringIO()) as printed:
            self.assertEqual(cc.main(["--rule", "ef", "--run-1", str(paths["E"]), "--run-2", str(paths["F"]),
                                      "--out", str(out)]), 0)
        self.assertIn("verdict: SUCCESS", printed.getvalue())
        results = json.loads((out / "results.json").read_text())
        self.assertEqual(results["rule_name"], "ef")
        self.assertEqual(results["verdict"]["rule"], cc.RULE_EF)
        self.assertEqual(results["verdict"]["applied_order"], list(cc.APPLIED_ORDER_EF))
        self.assertEqual(results["inputs"], {"run_e": str(paths["E"]), "run_f": str(paths["F"])})
        self.assertAlmostEqual(results["verdict"]["R_work"], math.sqrt(0.96 * 0.9))
        summary = (out / "summary.md").read_text()
        self.assertTrue(summary.startswith("# Run E and Run F combined: crossover analysis (rule ef)\n"))
        self.assertIn(f"\n> {cc.RULE_EF}\n", summary)
        self.assertIn("Verdict: **SUCCESS**", summary)
        self.assertIn("| Placebo-adjusted memory ratio R_mem / P |  |  | 0.7899 (reduction 21.0%) |", summary)
        self.assertIn("| Steps finished ratio, Phase 2 | 0.9600 | 0.9000 | 0.9295 |", summary)
        self.assertIn("|  | Run E | Run F |", summary)
        self.assertIn("Run F's own verdict reasons:", summary)
        self.assertNotIn("independent-checks.json", summary)
        self.assertNotIn("\u2014", summary)


# ---------------------------------------------------------------- the committed Runs C and D

REPO = Path(__file__).resolve().parents[2]
COMMITTED = REPO / "docs" / "validation" / "firecracker"


@contextlib.contextmanager
def working_directory(path):
    previous = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def contained(old, new, where="$"):
    """Where `old` is not inside `new`: new keys are allowed, nothing may change or go."""
    if isinstance(old, dict):
        if not isinstance(new, dict):
            return [where]
        return [p for key in old for p in (contained(old[key], new[key], f"{where}.{key}") if key in new
                                           else [f"{where}.{key} removed"])]
    if isinstance(old, list):
        if not isinstance(new, list) or len(old) != len(new):
            return [where]
        return [p for i, (a, b) in enumerate(zip(old, new)) for p in contained(a, b, f"{where}[{i}]")]
    return [] if old == new and type(old) is type(new) else [f"{where}: {old!r} -> {new!r}"]


def without_section(text, heading):
    """The text with the section that starts at `heading` cut out, up to the next '## ' heading."""
    lines = text.split("\n")
    start = lines.index(heading)
    end = next(i for i in range(start + 1, len(lines)) if lines[i].startswith("## "))
    return "\n".join(lines[:start - 1] + lines[end - 1:])


@unittest.skipUnless((COMMITTED / "run-c" / "run-c.csv").is_file(), "the committed Runs C and D are not here")
class CommittedRunsTests(unittest.TestCase):
    """Runs C and D and their crossover regenerate as committed, apart from new keys and the new work sections."""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls._tmp.name) / "docs" / "validation" / "firecracker"
        fc = Path("docs/validation/firecracker")
        with working_directory(REPO):  # the committed files record their inputs relative to the repository
            for name, live, groups, run_name in (
                ("c", "2026-12-01T08:38:41Z", {}, None),
                ("d", "2026-12-01T10:10:54Z", {"static_vms": apr.MANAGED_VMS, "managed_vms": apr.STATIC_VMS},
                 "Run D"),
            ):
                run_dir = fc / f"run-{name}"
                apr.run(run_dir / f"run-{name}.csv", apr.parse_live_start(live), cls.out / f"run-{name}", 60.0,
                        serial_dir=run_dir / "serial", agent_log=run_dir / "agent" / f"agent-{name}-managed-phase2.log",
                        agent_log_utc_offset=-6, chart=False, run_name=run_name, **groups)
        (cls.out / "crossover").mkdir()
        shutil.copy(COMMITTED / "crossover" / cc.CHECKS_FILE, cls.out / "crossover" / cc.CHECKS_FILE)
        with working_directory(Path(cls._tmp.name)):
            cc.run(fc / "run-c" / "results.json", fc / "run-d" / "results.json", fc / "crossover")

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def committed_and_new(self, rel):
        return (COMMITTED / rel).read_text(), (self.out / rel).read_text()

    def test_results_only_gain_keys(self):
        for rel in ("run-c/results.json", "run-d/results.json", "crossover/results.json"):
            with self.subTest(rel):
                old, new = self.committed_and_new(rel)
                self.assertEqual(contained(json.loads(old), json.loads(new)), [])

    def test_summaries_only_gain_the_work_sections(self):
        for rel, heading in (
            ("run-c/summary.md", "## Work done (from the serial logs, not part of the verdict)"),
            ("run-d/summary.md", "## Work done (from the serial logs, not part of the verdict)"),
            ("crossover/summary.md", "## Work done (not part of this rule's verdict)"),
        ):
            with self.subTest(rel):
                old, new = self.committed_and_new(rel)
                self.assertIn(heading, new)
                self.assertEqual(without_section(new, heading), old)

    def test_verdicts_are_unchanged(self):
        crossover = json.loads((self.out / "crossover" / "results.json").read_text())
        self.assertEqual(crossover["verdict"]["verdict"], "SUCCESS")
        self.assertEqual(crossover["rule_name"], "cd")
        self.assertAlmostEqual(crossover["verdict"]["combined_reduction"], 0.249, places=3)

    def test_work_matches_the_independent_checks(self):
        checks = json.loads((COMMITTED / "crossover" / cc.CHECKS_FILE).read_text())["work_steps"]
        for name in ("c", "d"):
            results = json.loads((self.out / f"run-{name}" / "results.json").read_text())
            self.assertEqual(results["groups"]["M"]["phase2"]["work"]["steps"], checks[f"run_{name}"]["managed"])
            self.assertEqual(results["groups"]["S"]["phase2"]["work"]["steps"], checks[f"run_{name}"]["static"])
            self.assertEqual(results["groups"]["S"]["phase2"]["work"]["stall_s"], 0)
        crossover = json.loads((self.out / "crossover" / "results.json").read_text())
        steps = crossover["work"]["ratios_managed_over_static"]["phase2"]["steps"]["combined"]
        self.assertAlmostEqual(steps, math.sqrt(102 / 350 * 100 / 351))


if __name__ == "__main__":
    unittest.main()


class MinPhase2MinutesOptionTests(unittest.TestCase):
    def test_default_is_55_and_the_global_is_restored(self):
        self.assertEqual(cc.MIN_PHASE2_MINUTES, 55)
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "missing.json"
            code = cc.main(["--rule", "ef", "--run-1", str(bad), "--run-2", str(bad),
                                           "--out", tmp, "--min-phase2-minutes", "25"])
            self.assertEqual(code, 1)
        self.assertEqual(cc.MIN_PHASE2_MINUTES, 55)

