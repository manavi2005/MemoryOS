"""Loads the trained working-set forecaster for the controller.

The model file is a build artifact (gitignored). When it is missing or broken,
callers get None and MemoryOS falls back to a rolling-max point forecast, which
the conformal layer still calibrates. The app degrades; it does not break.
"""

import logging
import threading
from pathlib import Path

from django.conf import settings

logger = logging.getLogger("memoryos.forecaster")

MODEL_FILENAME = "forecaster.joblib"

_lock = threading.Lock()
_cache = {"model": None, "mtime": None, "error": None}


def model_path():
    return Path(settings.MEMORYOS_MODEL_DIR) / MODEL_FILENAME


def get_forecaster():
    """The trained QuantileForecaster, reloaded if the file changed, or None."""
    path = model_path()
    if not path.exists():
        return None
    mtime = path.stat().st_mtime
    with _lock:
        if _cache["model"] is not None and _cache["mtime"] == mtime:
            return _cache["model"]
        try:
            from engine.forecasting import QuantileForecaster

            _cache["model"] = QuantileForecaster.load(path)
            _cache["mtime"] = mtime
            _cache["error"] = None
        except Exception as exc:  # noqa: BLE001 - a bad artifact must not take pages down
            logger.warning("Could not load forecaster from %s: %s", path, exc)
            _cache.update({"model": None, "mtime": None, "error": str(exc)[:200]})
        return _cache["model"]


def forecaster_status():
    """'ready', 'missing' (fallback forecast in use), or 'error'. Never raises."""
    try:
        if get_forecaster() is not None:
            return "ready"
        return "error" if _cache["error"] else "missing"
    except Exception:  # noqa: BLE001
        return "error"


def forecaster_label():
    """Short description of what forecasts the controller right now, for the UI."""
    status = forecaster_status()
    if status == "ready":
        return "Quantile gradient-boosted forecaster"
    return "Rolling-max fallback (trained model not installed)"


def train_and_save(seed=0, **kwargs):
    """Train the default forecaster, save it, and return its training metrics."""
    from engine.forecasting import train_default_forecaster

    model, metrics = train_default_forecaster(seed=seed, **kwargs)
    path = model_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    model.save(path)
    with _lock:
        _cache.update({"model": None, "mtime": None, "error": None})
    return metrics
