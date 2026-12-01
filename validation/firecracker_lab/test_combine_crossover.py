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

    def results(self, run, end=None, groups=None, **kwargs):
        """One run's results.json as analyze_paired_run.py writes it, parsed back."""
        path = self.write_run_csv(run, end=end, **kwargs)
        results, _ = apr.analyze(apr.load_rows(path), LIVE, 60, **(groups or GROUPS[run]))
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


if __name__ == "__main__":
    unittest.main()
