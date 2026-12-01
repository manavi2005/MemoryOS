"""C6: open-loop replay of each static run's working-set traces, using analyze.replay_calibration unchanged."""

import csv
import json
import math
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path("/Users/manavichaudhry/Desktop/memoryos/MemoryOS")
sys.path.insert(0, str(ROOT / "validation" / "cgroup_lab"))
import analyze  # noqa: E402  (sets up Django, defines replay_calibration)

from engine.forecasting import HORIZON  # noqa: E402
from engine.types import HISTORY_TICKS  # noqa: E402
from intelligence.forecasting_service import get_forecaster  # noqa: E402

BASE = ROOT / "docs" / "validation" / "cgroup-lab"
SOURCES = [
    ("orig/static", BASE / "ticks.csv", "static"),
    ("aa/static", BASE / "repeats" / "aa_static" / "ticks.csv", "static"),
    ("aa/static#2", BASE / "repeats" / "aa_static" / "ticks.csv", "static#2"),
    ("static100/static", BASE / "repeats" / "static_seed100" / "ticks.csv", "static"),
    ("seed200/static", BASE / "repeats" / "seed200" / "ticks.csv", "static"),
]


def grouped(path, label):
    rows = defaultdict(list)
    with open(path) as handle:
        for r in csv.DictReader(handle):
            if r["controller"] == label:
                rows[r["workload"]].append(r)
    for w in rows:
        rows[w].sort(key=lambda r: int(r["tick"]))
    return dict(rows)


def raw_by_workload(static_rows, model):
    """Raw (uncalibrated) q90 forecast misses per workload, same indexing as analyze.replay_calibration."""
    names = list(static_rows)
    length = min(len(static_rows[n]) for n in names)
    traces = np.array([[float(static_rows[n][t]["estimate_mib"]) for n in names] for t in range(length)])
    allocated = np.array([float(static_rows[n][0]["allocated_mib"]) for n in names])
    miss = np.zeros(len(names), dtype=int)
    checks = 0
    for t in range(1, length - HORIZON):
        if t + HORIZON > length - HORIZON - 1:
            break  # analyze.py only scores bounds whose window closed before the loop ended
        history = traces[max(0, t - HISTORY_TICKS + 1) : t + 1]
        point = np.asarray(model.predict_mib(history, allocated), dtype=float)
        realized = traces[t + 1 : t + 1 + HORIZON].max(axis=0)
        miss += (realized > point).astype(int)
        checks += 1
    return dict(zip(names, miss.tolist())), checks


def main():
    model = get_forecaster()
    print("forecaster quantile:", getattr(model, "quantile", None))
    out = {}
    for key, path, label in SOURCES:
        if not path.exists():
            continue
        rows = grouped(path, label)
        if not rows:
            continue
        res = analyze.replay_calibration(rows, model)
        per_w, n_per = raw_by_workload(rows, model)
        out[key] = {"replay": res, "raw_misses_by_workload": per_w, "checks_per_workload": n_per}
        print(f"\n== {key} ==  raw misses by workload ({n_per} checks each): {per_w}")
        for r in res:
            lo, hi = r["miss_rate_ci95"]
            ok = "<= budget" if r["miss_rate"] <= r["risk_budget"] else "ABOVE budget"
            print(f"{r['model']:13s} a={r['risk_budget']:.2f} {'ACI  ' if r['adaptive'] else 'fixed'} checks={r['checks']} "
                  f"miss={100*r['miss_rate']:.2f}% ({100*lo:.1f}-{100*hi:.1f}) raw={100*r['raw_point_miss_rate']:.1f}% "
                  f"reserved={r['mean_reserved_share']:.3f} {ok}")
        raw = [r for r in res if r["model"] == "trained model"][0]
        k = round(raw["raw_point_miss_rate"] * raw["checks"])
        lo, hi = analyze.wilson(k, raw["checks"])
        print(f"trained-model raw q90 miss: {k}/{raw['checks']} = {100*k/raw['checks']:.2f}% (Wilson 95% {100*lo:.1f} to {100*hi:.1f})")
    Path(sys.argv[1]).write_text(json.dumps(out, indent=1, default=float))


if __name__ == "__main__":
    main()
