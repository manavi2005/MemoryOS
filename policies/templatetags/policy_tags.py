from django import template

register = template.Library()

STATUS_BADGES = {
    "active": "badge-ok",
    "certified": "badge-info",
    "rejected": "badge-danger",
}


@register.filter
def status_badge(status):
    """CSS class for a policy status badge."""
    return STATUS_BADGES.get(status, "")


@register.filter
def compiled_label(value):
    """Who wrote the policy settings: the form, the rule parser, or a Claude model id."""
    if not value or value == "form":
        return "Form"
    if value == "rules":
        return "Rule parser"
    return value


@register.filter
def compiled_badge(value):
    if not value or value == "form":
        return ""
    if value == "rules":
        return "badge-info"
    return "badge-accent"


@register.filter
def as_pct(fraction, decimals=1):
    """0.02 -> '2'. Fractions shown as percents with trailing zeros removed."""
    if fraction is None:
        return ""
    value = round(float(fraction) * 100, int(decimals) + 1)
    text = f"{value:.{int(decimals) + 1}f}".rstrip("0").rstrip(".")
    return text or "0"


@register.filter
def gib(mib, decimals=1):
    if mib is None:
        return ""
    return f"{float(mib) / 1024:,.{int(decimals)}f}"


@register.filter
def route_label(route):
    return {
        "rules": "Rule parser, no model cost",
        "llm": "Claude",
        "fallback": "Fallback: model unavailable",
        "template": "Template, no model cost",
        "cached": "Cached Claude answer",
    }.get(route, route or "")
