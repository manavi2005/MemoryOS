from django import template

from fleet.risk_dial import chart_specs, latency_budget_for

register = template.Library()


@register.simple_tag
def risk_dial_charts(host):
    """Vega-Lite specs for the risk dial on a host page: {"reclaim": ..., "latency": ...}."""
    return chart_specs(host, latency_budget_for(host))
