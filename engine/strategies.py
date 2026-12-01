"""Strategy registry: build any strategy by its catalog key."""

from .catalog import STRATEGIES


def build_strategy(name, forecaster=None, **params):
    """
    Return a fresh Strategy instance.

    `forecaster` is only used by "memoryos"; None means the strategy falls back
    to a rolling-max point forecast (still conformally calibrated).
    """
    if name not in STRATEGIES:
        raise ValueError(f"Unknown strategy {name!r}. Expected one of {sorted(STRATEGIES)}.")
    if name == "memoryos":
        from .memoryos_strategy import MemoryOSStrategy

        return MemoryOSStrategy(forecaster=forecaster, **params)
    from .baselines import make_baseline

    return make_baseline(name, **params)
