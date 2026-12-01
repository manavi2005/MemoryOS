"""Tests for the offline evaluation (`python manage.py evaluate_ai`). The language model is never called."""

import csv
import json
import re
import tempfile
from io import StringIO
from pathlib import Path
from unittest import mock

from django.core.management import call_command
from django.test import SimpleTestCase, TestCase

from accounts.models import Workspace
from intelligence.evaluation.language_eval import CASES_PATH, load_cases
from intelligence.models import AIInteraction
from intelligence.policy_compiler import POLICY_FIELDS
from policies.models import Policy

EXPECTED_CSV = [
    "forecasting.csv",
    "forecasting_by_fleet.csv",
    "calibration.csv",
    "calibration_by_seed.csv",
    "benchmark.csv",
    "benchmark_runs.csv",
    "frontier.csv",
    "frontier_best.csv",
    "density.csv",
    "policy_compiler.csv",
    "explanations.csv",
    "realistic_tests.csv",
    "improvement.csv",
]
EXPECTED_PNG = [
    "forecasting_bound.png",
    "calibration_target_vs_realised.png",
    "benchmark_reclaim.png",
    "benchmark_p99.png",
    "frontier.png",
    "density.png",
]
NAN_RE = re.compile(r"(?<![A-Za-z])(nan|inf|-inf|infinity)(?![A-Za-z])", re.IGNORECASE)


def _reject_constant(name):
    raise ValueError(f"results.json contains {name}")


class PolicyCasesFileTests(SimpleTestCase):
    def test_cases_are_labelled(self):
        hosts, cases = load_cases()
        self.assertEqual(hosts, ["fc-a1", "fc-a2", "fc-b1"])
        self.assertGreaterEqual(len(cases), 30)
        self.assertEqual(len({c["id"] for c in cases}), len(cases))
        required_categories = {
            "simple_numbers", "units", "presets", "host_scoping", "out_of_range", "prompt_injection",
            "ambiguity", "double_negative", "conflicting_numbers", "casual",
        }
        self.assertTrue(required_categories <= {c["category"] for c in cases})
        for case in cases:
            with self.subTest(case=case["id"]):
                self.assertTrue(case["text"].strip())
                self.assertIsInstance(case["expect_errors"], bool)
                self.assertIsInstance(case["expect_unsupported"], bool)
                self.assertTrue(set(case["expected"]) <= set(POLICY_FIELDS))
                risk = case["expected"].get("risk_budget")
                if risk is not None:
                    self.assertLess(risk, 1.0, "risk_budget is a fraction, not a percent")
        self.assertTrue(CASES_PATH.exists())


class QuickEvaluationTests(TestCase):
    """Runs the --quick path once into a temporary directory and checks every output."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._tmp = tempfile.TemporaryDirectory()
        cls.out = Path(cls._tmp.name)
        cls.policies_before = Policy.objects.count()
        cls.workspaces_before = Workspace.objects.count()
        cls.audit_before = AIInteraction.objects.count()
        stdout = StringIO()
        # Belt and braces: the quick run must never reach the network even if a key is set.
        with mock.patch("intelligence.llm.get_client", side_effect=AssertionError("unexpected model call")):
            call_command("evaluate_ai", "--quick", "--out", str(cls.out), stdout=stdout)
        cls.stdout = stdout.getvalue()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()
        super().tearDownClass()

    def test_all_files_exist(self):
        for name in EXPECTED_CSV + EXPECTED_PNG + ["results.json", "README.md"]:
            with self.subTest(file=name):
                path = self.out / name
                self.assertTrue(path.exists(), name)
                self.assertGreater(path.stat().st_size, 0, name)
        for name in EXPECTED_PNG:
            with self.subTest(png=name):
                self.assertEqual((self.out / name).read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_no_nan_in_csv(self):
        for name in EXPECTED_CSV:
            with self.subTest(file=name):
                with (self.out / name).open(newline="") as handle:
                    rows = list(csv.reader(handle))
                self.assertGreater(len(rows), 1, f"{name} has no data rows")
                for row in rows:
                    for cell in row:
                        self.assertIsNone(NAN_RE.fullmatch(cell.strip()), f"{name} has {cell!r}")

    def test_results_json_is_strict_and_complete(self):
        text = (self.out / "results.json").read_text()
        results = json.loads(text, parse_constant=_reject_constant)
        for key in ("forecasting", "calibration", "benchmark", "frontier", "density", "language", "realistic",
                    "failures", "improvement", "summary"):
            self.assertIn(key, results)
        self.assertTrue(results["meta"]["quick"])
        self.assertTrue(results["meta"]["simulated"])
        self.assertGreaterEqual(len(results["realistic"]["tests"]), 6)
        self.assertGreaterEqual(len(results["failures"]), 2)
        self.assertIn(results["improvement"]["verdict"].split(".")[0], ("Yes", "Partly", "No"))

    def test_readme_is_generated_and_plain(self):
        readme = (self.out / "README.md").read_text()
        self.assertIn("digital twin", readme)
        self.assertIn("## 9. Failure analysis", readme)
        self.assertIn("## 10. Improvement", readme)
        self.assertIn("Where MemoryOS loses", readme)
        self.assertNotIn(chr(0x2014), readme)  # no em dashes
        self.assertIsNone(NAN_RE.search(readme.replace("n/a", "")))
        for png in EXPECTED_PNG:
            self.assertIn(f"]({png})", readme)

    def test_policy_compiler_saved_nothing(self):
        results = json.loads((self.out / "results.json").read_text())
        saved = results["language"]["policy"]["saved_check"]
        self.assertTrue(saved["nothing_saved"])
        self.assertEqual(saved["policies_in_workspace_before_rollback"], 0)
        self.assertEqual(Policy.objects.count(), self.policies_before)
        self.assertEqual(Workspace.objects.count(), self.workspaces_before)
        self.assertEqual(AIInteraction.objects.count(), self.audit_before)
        self.assertEqual(results["language"]["policy"]["rules"]["summary"]["cases"], len(load_cases()[1]))

    def test_llm_route_not_invented_without_a_key(self):
        results = json.loads((self.out / "results.json").read_text())
        llm_block = results["language"]["policy"]["llm"]
        self.assertIsNone(llm_block["summary"])
        self.assertTrue(llm_block["status"].startswith("not run"))
        self.assertIn("Evaluation finished", self.stdout)
