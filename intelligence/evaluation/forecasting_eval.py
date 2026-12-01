"""Analysis 1: forecast quality on held-out fleets.

For every scenario and held-out seed, the trained quantile model and the three
baseline forecasters predict the peak working set over the next HORIZON ticks
from the same noisy history. We report:

* pinball loss at the model's quantile (0.9) and raw coverage (how often the
  realised peak was at or below the prediction), and
* after adaptive conformal calibration at the risk budget (2%), exactly as the
  controller replays it (engine.forecasting.calibrated_bound_stats): the
  realised miss rate and the mean calibrated bound as a fraction of the VM's
  allocation, which is the memory a forecaster must keep reserved to hold the
  budget. Lower bound at the same miss rate is better.

Every fleet has the same size, so the overall numbers are plain means of the
per-fleet numbers.
"""

import numpy as np

from engine.forecasting import (
    BASELINE_FORECASTERS,
    HORIZON,
    calibrated_bound_stats,
    coverage,
    make_training_set,
    observe_demand,
    pinball_loss,
)
from engine.types import HISTORY_TICKS

from .common import fleet, mean_sd

MODEL_KEY = "quantile_model"
FORECASTER_LABELS = {
    MODEL_KEY: "Quantile GBM (trained)",
    "last_value": "Last value",
    "rolling_max": "Rolling max (12 ticks)",
    "ewma": "EWMA + 2 sd",
}


def _baseline_predictions(forecaster, noisy, allocated, steps):
    """(steps, n) normalised predictions of a history-only forecaster at ticks 0..steps-1."""
    safe = np.maximum(allocated, 1.0)
    out = np.empty((steps, noisy.shape[1]))
    for t in range(steps):
        lo = max(0, t - HISTORY_TICKS + 1)
        out[t] = forecaster.predict_mib(noisy[lo : t + 1], allocated) / safe
    return out


def _fleet_rows(cfg, forecaster, scenario_index, scenario, seed):
    specs, demand, allocated = fleet(scenario, cfg.fc_vms, seed, cfg.fc_ticks)
    n = len(specs)
    steps = cfg.fc_ticks - HORIZON
    noise_seed = [int(seed), int(scenario_index), 77]
    # make_training_set draws the observation noise first, so the same seed gives the same noisy history.
    X, y = make_training_set(
        demand, allocated, horizon=HORIZON, stride=1, wss_noise=cfg.fc_wss_noise, rng=np.random.default_rng(noise_seed)
    )
    noisy = observe_demand(demand, cfg.fc_wss_noise, np.random.default_rng(noise_seed))
    target = y.reshape(steps, n)

    predictions = {}
    if forecaster is not None:
        predictions[MODEL_KEY] = np.clip(forecaster.predict_normalized(X).reshape(steps, n), 0.0, 1.0)
    for name, cls in BASELINE_FORECASTERS.items():
        predictions[name] = _baseline_predictions(cls(), noisy, allocated, steps)

    rows = []
    for name, pred in predictions.items():
        calibrated = calibrated_bound_stats(pred, target, cfg.fc_risk)
        rows.append(
            {
                "scenario": scenario,
                "seed": int(seed),
                "forecaster": name,
                "points": int(target.size),
                "pinball_q90": pinball_loss(target, pred, cfg.fc_quantile),
                "raw_coverage": coverage(target, pred),
                "mean_prediction_frac": float(np.mean(pred)),
                "mean_realised_peak_frac": float(np.mean(target)),
                "calibrated_miss_rate": calibrated["miss_rate"],
                "calibrated_mean_bound_frac": calibrated["mean_bound"],
            }
        )
    return rows


METRICS = (
    "pinball_q90",
    "raw_coverage",
    "calibrated_miss_rate",
    "calibrated_mean_bound_frac",
    "mean_realised_peak_frac",
)


def _aggregate(rows, scenario_label):
    out = []
    names = list(dict.fromkeys(r["forecaster"] for r in rows))
    for name in names:
        mine = [r for r in rows if r["forecaster"] == name]
        row = {"scenario": scenario_label, "forecaster": name, "label": FORECASTER_LABELS.get(name, name)}
        for metric in METRICS:
            row[metric], _ = mean_sd(r[metric] for r in mine)
        row["fleets"] = len(mine)
        row["points"] = int(sum(r["points"] for r in mine))
        out.append(row)
    # Reserve relative to the best forecaster in the same group (0 = least memory reserved).
    bounds = [r["calibrated_mean_bound_frac"] for r in out if r["calibrated_mean_bound_frac"] is not None]
    best = min(bounds) if bounds else None
    for r in out:
        b = r["calibrated_mean_bound_frac"]
        r["bound_vs_best_pct"] = None if best in (None, 0) or b is None else (b / best - 1.0) * 100.0
    return out


def run(cfg, forecaster):
    per_fleet = []
    for si, scenario in enumerate(cfg.scenarios):
        for seed in cfg.seeds:
            per_fleet.extend(_fleet_rows(cfg, forecaster, si, scenario, seed))
    table = []
    for scenario in cfg.scenarios:
        table.extend(_aggregate([r for r in per_fleet if r["scenario"] == scenario], scenario))
    overall = _aggregate(per_fleet, "overall")
    table.extend(overall)
    return {
        "settings": {
            "scenarios": list(cfg.scenarios),
            "seeds": list(cfg.seeds),
            "vms_per_fleet": cfg.fc_vms,
            "ticks": cfg.fc_ticks,
            "horizon_ticks": HORIZON,
            "quantile": cfg.fc_quantile,
            "risk_budget": cfg.fc_risk,
            "wss_noise": cfg.fc_wss_noise,
            "model_available": forecaster is not None,
        },
        "rows": table,
        "per_fleet": per_fleet,
        "overall": {r["forecaster"]: r for r in overall},
    }
