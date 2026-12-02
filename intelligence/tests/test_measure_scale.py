"""The measure_scale command: small, fast versions of each measurement, and the files it writes."""

import io
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from intelligence.management.commands import measure_scale as ms

REPO = Path(settings.BASE_DIR)
SHARED_KEYS = {"machine", "engine_decide_ms", "ingest_ms_per_report", "reports_per_second", "twin_speed", "notes"}
EM_DASH = chr(0x2014)


def _fake_result(**overrides):
    result = {
        "generated_at": "2026-12-02T12:00:00+00:00",
        "machine": "Test CPU, 4 cores",
        "engine_decide_detail": {
            "100": {"ticks": 260, "measured_ticks": 15, "median_ms": 1.0, "p95_ms": 1.2, "us_per_vm": 10.0,
                    "share_of_tick_pct": 0.01, "residual_scores_per_vm": 240, "residual_window": 240},
        },
        "ingest_detail": {
            "32": {"reports": 260, "measured_reports": 15, "median_ms": 10.0, "p95_ms": 12.0,
                   "host_reports_per_second": 100.0, "vm_reports_per_second": 3200, "decide_ms": 0.6,
                   "decide_share_pct": 6.0, "controller_state_kib": 170.0},
        },
        "reports_per_second": 3200,
        "twin_speed": {"vms": 1000, "ticks": 360, "simulated_hours": 1.0, "wall_seconds": 5.0,
                       "times_real_time": 720.0, "demand_generation_seconds": 0.05},
        "database": {"journal_mode": "wal", "transaction_mode": "IMMEDIATE"},
        "environment": {"forecaster": "Quantile gradient-boosted forecaster", "python": "3.11", "seed": 7,
                        "duration_seconds": 120.0},
    }
    result.update(overrides)
    result["notes"] = ms.build_notes(result)
    return result


class OutputTextTests(SimpleTestCase):
    def test_summary_states_the_honest_claim(self):
        text = ms.render_markdown(_fake_result())
        self.assertIn("simulated telemetry", text)
        self.assertIn("Storage is the limit", text)
        self.assertIn("equal work", text)
        self.assertIn("unproven", text)
        self.assertIn("24.9%", text)
        self.assertIn("29% of the work", text)
        self.assertIn("Run E is invalid", text)
        self.assertIn("every VM's residual window is full", text)
        self.assertNotIn(EM_DASH, text)
        for note in _fake_result()["notes"]:
            self.assertNotIn(EM_DASH, note)

    def test_short_run_does_not_claim_full_windows(self):
        result = _fake_result()
        result["engine_decide_detail"]["100"]["residual_scores_per_vm"] = 30
        result["notes"] = ms.build_notes(result)
        text = ms.render_markdown(result)
        self.assertNotIn("when every VM's residual window is full", text)
        self.assertIn("before the residual windows are full", text)

    def test_fallback_forecaster_is_named(self):
        result = _fake_result()
        result["environment"]["forecaster"] = "Rolling-max fallback (trained model not installed)"
        self.assertTrue(any("fallback" in note for note in ms.build_notes(result)))

    def test_render_only_rebuilds_the_summary_from_json(self):
        from django.core.management import call_command

        with tempfile.TemporaryDirectory() as tmp:
            json_path, md_path = Path(tmp) / "scale.json", Path(tmp) / "scale.md"
            result = _fake_result()
            result["notes"] = ["stale"]
            json_path.write_text(json.dumps(result))
            call_command("measure_scale", render_only=True, json_out=str(json_path), md_out=str(md_path), stdout=io.StringIO())
            data = json.loads(json_path.read_text())
            self.assertNotEqual(data["notes"], ["stale"])
            self.assertEqual(data["engine_decide_detail"], result["engine_decide_detail"])
            self.assertIn("Headline numbers", md_path.read_text())

    def test_sizes_are_validated(self):
        self.assertEqual(ms._sizes("4, 32,128"), [4, 32, 128])
        with self.assertRaises(CommandError):
            ms._sizes("4,x")
        with self.assertRaises(CommandError):
            ms._sizes("0")

    def test_machine_description(self):
        line, details = ms.describe_machine()
        self.assertIn("cores", line)
        self.assertGreaterEqual(details["cores"], 1)


class MeasurementTests(TestCase):
    def test_engine_decide_small_fleet(self):
        row = ms.measure_engine_decide(12, 20, 5, seed=3, forecaster=None)
        self.assertEqual(row["measured_ticks"], 5)
        self.assertGreater(row["median_ms"], 0)
        self.assertEqual(row["residual_window"], 240)
        self.assertLess(row["residual_scores_per_vm"], 240)

    def test_ingest_small_host_runs_memoryos(self):
        user, workspace = ms._bench_workspace()
        row = ms.measure_ingest(3, 6, 3, seed=3, user=user, workspace=workspace)
        self.assertEqual(row["controller"], "memoryos")
        self.assertEqual(row["measured_reports"], 3)
        self.assertGreater(row["vm_reports_per_second"], 0)
        self.assertIsNotNone(row["decide_ms"])

    def test_twin_small(self):
        row = ms.measure_twin(5, 12, seed=3, forecaster=None)
        self.assertEqual(row["simulated_seconds"], 120)
        self.assertGreater(row["times_real_time"], 0)

    def test_scratch_database_refuses_the_configured_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            configured = Path(tmp) / ms.SCRATCH_FILENAME
            fake = mock.MagicMock(vendor="sqlite", settings_dict={"NAME": str(configured)})
            fake.creation.is_in_memory_db.return_value = False
            with mock.patch.object(ms, "connections", {"default": fake}):
                with self.assertRaises(CommandError):
                    with ms.scratch_database(tmp):
                        pass
            fake.creation.create_test_db.assert_not_called()

    def test_scratch_database_needs_sqlite(self):
        fake = mock.MagicMock(vendor="postgresql", settings_dict={"NAME": "memoryos"})
        with mock.patch.object(ms, "connections", {"default": fake}):
            with self.assertRaises(CommandError):
                with ms.scratch_database(tempfile.gettempdir()):
                    pass


class CommandEndToEndTests(SimpleTestCase):
    """Runs the real command in a child process with a configured database that must never be created."""

    def test_command_writes_both_files_without_touching_the_configured_database(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            configured = tmp / "configured.sqlite3"
            (tmp / "scale_check_settings.py").write_text(
                "from config.settings.development import *  # noqa\n"
                f"DATABASES = {{'default': {{**DATABASES['default'], 'NAME': {str(configured)!r}}}}}\n"
            )
            env = {
                **os.environ,
                "DJANGO_SETTINGS_MODULE": "scale_check_settings",
                "PYTHONPATH": os.pathsep.join([str(tmp), str(REPO)]),
            }
            env.pop("MEMORYOS_DB_PATH", None)
            out_json, out_md = tmp / "scale.json", tmp / "scale.md"
            proc = subprocess.run(
                [
                    sys.executable, str(REPO / "manage.py"), "measure_scale",
                    "--engine-sizes", "8", "--engine-ticks", "6", "--measure-last", "2",
                    "--ingest-sizes", "2", "--ingest-reports", "4",
                    "--twin-vms", "4", "--twin-ticks", "6",
                    "--scratch-dir", str(tmp / "scratch"),
                    "--json-out", str(out_json), "--md-out", str(out_md),
                ],
                cwd=str(REPO), env=env, capture_output=True, text=True, timeout=180,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr[-2000:])
            self.assertFalse(configured.exists(), "the configured database must never be opened")
            self.assertEqual(list((tmp / "scratch").iterdir()), [], "the scratch database must be deleted")
            data = json.loads(out_json.read_text())
            self.assertTrue(SHARED_KEYS <= set(data))
            self.assertEqual(set(data["engine_decide_ms"]), {"8"})
            self.assertEqual(set(data["ingest_ms_per_report"]), {"2"})
            self.assertIsInstance(data["reports_per_second"], int)
            self.assertEqual(data["database"]["journal_mode"], "wal")
            self.assertEqual(data["database"]["transaction_mode"], "IMMEDIATE")
            self.assertTrue(data["simulated_telemetry"])
            self.assertIn("unproven", out_md.read_text())
