"""Canonical names shared by the engine and the web app.

Model choice fields import these so a workload, strategy, or scenario key means
the same thing in the database, the simulator, and the API.
"""

TICK_SECONDS = 10

WORKLOAD_FAMILIES = {
    "web": "Web service (daily cycle)",
    "batch": "Batch job (on/off)",
    "ml_inference": "ML inference (model loads)",
    "ci_build": "CI build runner (sawtooth)",
    "agent_sandbox": "AI agent sandbox (idle, then bursts)",
    "idle": "Idle or parked",
    "leaky": "Leaky service (slow growth)",
}

STRATEGIES = {
    "static": "Static allocation",
    "reactive_balloon": "Reactive balloon (fixed headroom)",
    "free_page_reporting": "Free page reporting",
    "pressure_feedback": "Pressure feedback (PSI driven)",
    "memoryos": "MemoryOS (forecast + risk budget)",
}

SCENARIOS = {
    "ai_sandboxes": "AI agent sandboxes",
    "web_mix": "Web and API services",
    "batch_heavy": "Batch and CI heavy",
    "mixed_fleet": "Mixed production fleet",
    "drifting": "Drifting workloads (leaks, regime changes)",
}


def choices(mapping):
    """Turn one of the dictionaries above into Django `choices`."""
    return list(mapping.items())
