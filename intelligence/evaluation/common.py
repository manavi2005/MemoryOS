"""Small helpers shared by the evaluation modules: fleets, hosts, statistics, CSV output."""

import csv
import math
from pathlib import Path

import numpy as np

from engine.strategies import build_strategy
from engine.types import HostConfig
from engine.workloads import demand_matrix, make_fleet

MIB_PER_GIB = 1024.0


def fleet(scenario, n_vms, seed, ticks):
    """(specs, true demand (ticks, n), allocations (n,)) with scenario effects (regime shifts) applied."""
    specs = make_fleet(scenario, int(n_vms), int(seed))
    demand = demand_matrix(specs, int(ticks), int(seed), scenario=scenario)
    allocated = np.array([s.allocated_mib for s in specs], dtype=np.float64)
    return specs, demand, allocated


def roomy_host(specs, factor):
    """A host whose capacity is `factor` times the fleet's total allocation (so static always fits)."""
    total = float(sum(s.allocated_mib for s in specs))
    return HostConfig(capacity_mib=int(math.floor(factor * total)))


def strategy(name, forecaster=None, **params):
    """A fresh strategy. MemoryOS gets the forecaster (None means its rolling-max fallback)."""
    if name == "memoryos":
        return build_strategy("memoryos", forecaster=forecaster, **params)
    return build_strategy(name, **params)


def finite(value):
    """value as a float, or None when it is missing or not finite."""
    if value is None or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def mean_sd(values):
    """(mean, sample sd) of the finite values; sd is 0.0 with fewer than 2 values, (None, None) when empty."""
    clean = [v for v in (finite(x) for x in values) if v is not None]
    if not clean:
        return None, None
    mean = float(np.mean(clean))
    sd = float(np.std(clean, ddof=1)) if len(clean) > 1 else 0.0
    return mean, sd


def plain(value):
    """Recursively convert numpy types to Python types and non-finite floats to None (JSON safe, no NaN)."""
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, np.ndarray):
        return [plain(v) for v in value.tolist()]
    if isinstance(value, (bool, np.bool_)):
        return bool(value)
    if isinstance(value, (int, np.integer)):
        return int(value)
    if isinstance(value, (float, np.floating)):
        value = float(value)
        return value if math.isfinite(value) else None
    if isinstance(value, Path):
        return str(value)
    return value


def _cell(value, digits):
    if value is None:
        return "n/a"
    if isinstance(value, (bool, np.bool_)):
        return "yes" if value else "no"
    if isinstance(value, (int, np.integer)):
        return str(int(value))
    if isinstance(value, (float, np.floating)):
        value = float(value)
        if not math.isfinite(value):
            return "n/a"
        return f"{round(value, digits):.{digits}f}".rstrip("0").rstrip(".") if digits else str(int(round(value)))
    return str(value)


def write_csv(path, rows, columns, digits=6):
    """Write rows (dicts) with the given column order. Missing or non-finite values are written as n/a."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(columns)
        for row in rows:
            writer.writerow([_cell(row.get(col), digits) for col in columns])
    return path.name
