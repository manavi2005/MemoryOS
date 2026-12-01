"""Reproducible offline evaluation of MemoryOS (run with `python manage.py evaluate_ai`).

Modules, one per concern:

* config: sizes for the full run and the quick (test) run.
* forecasting_eval: forecaster accuracy and calibrated reserve on held-out fleets.
* calibration_eval: closed-loop miss rate before (split conformal) and after (ACI).
* benchmark_eval: every strategy on every scenario, head to head.
* frontier_eval: reclaim versus p99 latency, sweeping each strategy's own knob.
* density_eval: how many VMs fit on one host under the SLO.
* language_eval: policy compiler on labelled cases; explanation number checks.
* realistic_eval: end-to-end tests with expected and actual behaviour.
* findings: failure analysis, the before/after improvement, the summary.
* charts, report: PNG charts, CSV tables, results.json and README.md.

All results come from the digital twin in engine/, not from a real host.
"""


def run_evaluation(out_dir, quick=False, use_llm=False, log=print):
    from .runner import run_evaluation as _run

    return _run(out_dir, quick=quick, use_llm=use_llm, log=log)
