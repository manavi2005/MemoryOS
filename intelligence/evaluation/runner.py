"""Run every analysis, then write CSV tables, PNG charts, results.json and README.md.

compute() does the work and returns a plain dict; write_outputs() turns that
dict into files. Every number in the outputs comes from the dict that
compute() produced in the same run.
"""

import json
import platform
import time
from pathlib import Path

from django.conf import settings

from intelligence import llm
from intelligence.forecasting_service import forecaster_label, forecaster_status, get_forecaster, model_path

from . import (
    benchmark_eval,
    calibration_eval,
    charts,
    density_eval,
    findings,
    forecasting_eval,
    frontier_eval,
    language_eval,
    realistic_eval,
    report,
)
from .common import plain
from .config import full_config, quick_config

TRAINING_METRICS = Path("docs") / "evaluation" / "forecaster_training.json"


def forecaster_info(forecaster):
    meta = getattr(forecaster, "metadata", {}) or {}
    path = model_path()
    try:
        shown = path.relative_to(settings.BASE_DIR)
    except ValueError:
        shown = path
    return {
        "status": forecaster_status(),
        "label": forecaster_label(),
        "available": forecaster is not None,
        "model_path": str(shown),
        "quantile": getattr(forecaster, "quantile", None),
        "train_seeds": meta.get("train_seeds"),
        "training_test_seeds": meta.get("test_seeds"),
        "training_metrics_file": str(TRAINING_METRICS),
        "training_metrics_file_exists": (Path(settings.BASE_DIR) / TRAINING_METRICS).exists(),
    }


def compute(cfg, use_llm=False, log=print):
    started = time.perf_counter()
    forecaster = get_forecaster()
    info = forecaster_info(forecaster)
    log(f"Forecaster: {info['label']} ({info['status']})")
    timings = {}

    def step(name, fn):
        t0 = time.perf_counter()
        out = fn()
        timings[name] = round(time.perf_counter() - t0, 2)
        log(f"  {name}: {timings[name]:.1f} s")
        return out

    forecasting = step("forecasting", lambda: forecasting_eval.run(cfg, forecaster))
    calibration = step("calibration", lambda: calibration_eval.run(cfg, forecaster))
    benchmark = step("benchmark", lambda: benchmark_eval.run(cfg, forecaster))
    frontier = step("frontier", lambda: frontier_eval.run(cfg, forecaster))
    density = step("density", lambda: density_eval.run(cfg, forecaster))
    language = step("language", lambda: language_eval.run(cfg, benchmark["runs"], use_llm=use_llm))
    realistic = step(
        "realistic_tests",
        lambda: realistic_eval.run(cfg, forecaster, calibration, language, forecaster is not None, benchmark),
    )
    results = {
        "meta": {
            "quick": cfg.quick,
            "llm_requested": bool(use_llm),
            "llm_configured": bool(llm.llm_configured()),
            "held_out_seeds": list(cfg.seeds),
            "latency_budget_pct": cfg.latency_budget_pct,
            "python": platform.python_version(),
            "simulated": True,
        },
        "forecaster": info,
        "forecasting": forecasting,
        "calibration": calibration,
        "benchmark": benchmark,
        "frontier": frontier,
        "density": density,
        "language": language,
        "realistic": realistic,
        "timings_seconds": timings,
    }
    results["compute_seconds"] = round(time.perf_counter() - started, 2)
    return plain(results)


def write_outputs(out_dir, results, log=print):
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    started = time.perf_counter()
    results["failures"] = findings.failure_analysis(results)
    results["improvement"] = findings.improvement(results)
    results["summary"] = findings.summary(results)
    results["files"] = {"csv": report.write_tables(out, results), "png": charts.make_all(out, results)}
    results["files"]["json"] = "results.json"
    results["files"]["readme"] = "README.md"
    results["write_seconds"] = round(time.perf_counter() - started, 2)
    results["runtime_seconds"] = round(results.get("compute_seconds", 0.0) + results["write_seconds"], 2)
    results = plain(results)
    (out / "results.json").write_text(json.dumps(results, indent=2, sort_keys=True, allow_nan=False) + "\n")
    report.write_readme(out, results)
    log(f"Wrote {len(results['files']['csv'])} CSV files, {len(results['files']['png'])} charts, results.json and README.md to {out}")
    return results


def run_evaluation(out_dir, quick=False, use_llm=False, log=print):
    cfg = quick_config() if quick else full_config()
    results = compute(cfg, use_llm=use_llm, log=log)
    return write_outputs(out_dir, results, log=log)
