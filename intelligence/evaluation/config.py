"""Sizes and settings for the offline evaluation.

`full_config()` is what `python manage.py evaluate_ai` runs (a few minutes).
`quick_config()` keeps every analysis but shrinks fleets, ticks, seeds and
sweep grids so the whole run takes seconds (used by the tests).
"""

from dataclasses import dataclass, field, replace

from engine.catalog import SCENARIOS

# Held-out seeds: the shipped forecaster was trained on fleet seeds 0 and 1
# (train_default_forecaster(seed=0)), so none of these fleets or traces were seen in training.
HELD_OUT_SEEDS = (101, 102, 103)
LATENCY_BUDGET_PCT = 5.0
HOST_RESERVE_MIB = 2048  # same reserve as the benchmark runner and the demo fleet


@dataclass(frozen=True)
class EvalConfig:
    quick: bool = False
    seeds: tuple = HELD_OUT_SEEDS
    scenarios: tuple = tuple(SCENARIOS)
    latency_budget_pct: float = LATENCY_BUDGET_PCT

    # 1. Forecasting on held-out fleets.
    fc_vms: int = 40
    fc_ticks: int = 1440
    fc_quantile: float = 0.90
    fc_risk: float = 0.02
    fc_wss_noise: float = 0.02

    # 2. Calibration before/after.
    cal_scenarios: tuple = ("drifting", "web_mix")
    cal_vms: int = 24
    cal_ticks: int = 2160
    cal_budgets: tuple = (0.01, 0.02, 0.05)
    cal_window: int = 240
    cal_headroom_pct: float = 10.0

    # 3. Closed-loop benchmark.
    bench_vms: int = 32
    bench_ticks: int = 1440
    capacity_factor: float = 1.1
    memoryos_params: dict = field(default_factory=lambda: {"risk_budget": 0.02, "headroom_pct": 10.0})

    # 4. Frontier sweeps (each strategy's own knob).
    frontier_scenarios: tuple = ("ai_sandboxes", "web_mix")
    frontier_seeds: tuple = (101, 102)
    frontier_reactive_headroom: tuple = (0.05, 0.1, 0.25, 0.4, 0.6, 0.8)
    frontier_pressure_step: tuple = (32, 64, 128, 256, 512)
    frontier_fpr_delay: tuple = (1, 3, 6, 12)
    frontier_memoryos_risk: tuple = (0.002, 0.005, 0.01, 0.02, 0.05, 0.1)
    frontier_memoryos_headroom: tuple = (0.0, 10.0, 25.0)

    # 5. Density search.
    density_scenarios: tuple = ("ai_sandboxes", "web_mix")
    density_seed: int = 101
    density_ticks: int = 720
    density_host_gib: int = 64
    density_n_high: int = 200

    # 8. Realistic tests (policy CI on a demo-sized host).
    cert_scenario: str = "ai_sandboxes"
    cert_vms: int = 32
    cert_ticks: int = 720
    cert_seed: int = 101


def full_config():
    return EvalConfig()


def quick_config():
    """Same analyses, tiny sizes: every output file is still produced."""
    return replace(
        EvalConfig(),
        quick=True,
        seeds=(101,),
        fc_vms=6,
        fc_ticks=300,
        cal_vms=6,
        cal_ticks=480,
        bench_vms=8,
        bench_ticks=240,
        frontier_seeds=(101,),
        frontier_reactive_headroom=(0.1, 0.4),
        frontier_pressure_step=(64, 256),
        frontier_fpr_delay=(1, 6),
        frontier_memoryos_risk=(0.01, 0.05),
        frontier_memoryos_headroom=(0.0, 10.0),
        density_ticks=120,
        density_n_high=16,
        cert_vms=8,
        cert_ticks=120,
    )
