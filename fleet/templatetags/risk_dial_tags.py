from django import template

from fleet.risk_dial import MIN_TICKS, chart_specs, latency_budget_for, replay_window

register = template.Library()


@register.simple_tag
def risk_dial_charts(host):
    """Vega-Lite specs for the risk dial on a host page: {"reclaim": ..., "latency": ...}."""
    return chart_specs(host, latency_budget_for(host))


@register.simple_tag
def risk_dial_window(host):
    """What the dial replays on this host: {"source", "minutes", "min_minutes"} for the card copy."""
    window = dict(replay_window(host))
    window["min_minutes"] = MIN_TICKS * 10 // 60
    return window
