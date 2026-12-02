"""The capacity advisor page: how far a host pool can safely overcommit memory. Observe only.

The page reads memory history the Console already stores (VMSample rows), runs
engine.advisor on it and shows the answer. It writes nothing: no host, VM,
balloon, policy or sample changes. The only state it keeps is a cache entry
per pool and tick, so a request after the first one for the same data is fast.

Traces per host source:
- digital-twin hosts: the simulated demand (demand_mib) of every VM.
- agent hosts: Firecracker process RSS (backed_mib) for a VM that reported it
  in at least half of its samples, otherwise the guest's demand (demand_mib).

The Economics panel is arithmetic on the operator's own inputs, with the
default inputs and their sources shown next to them. It is not a measurement.
"""

import hashlib
import logging
import math
import re
from collections import defaultdict

import numpy as np
from django.conf import settings
from django.core.cache import cache
from django.db.models import Q
from django.http import Http404
from django.shortcuts import render
from django.views.decorators.http import require_GET

from accounts.workspace import get_current_workspace
from common.ratelimit import hit
from engine import advisor as engine_advisor

from .models import Host, MicroVM, VMSample

logger = logging.getLogger(__name__)

TICK_SECONDS = engine_advisor.TICK_SECONDS
MAX_HISTORY_TICKS = 8640  # the last 24 hours per host
# A request loads at most this many VM readings (about 2 million, a few hundred MiB at most).
# Bigger pools get a shorter window per host, and the page says so.
MAX_POOL_VM_INTERVALS = 2_000_000
MIN_HISTORY_TICKS = 360  # never shorten a window below one hour
CACHE_SECONDS = 600
CACHE_VERSION = 2
RATE_LIMIT = (20, 60)  # fresh calculations per user per minute; cached answers are not counted
BACKED_SHARE = 0.5  # an agent VM uses RSS when it reported RSS in at least half of its samples
# Simulated hosts per count: 200, fewer for long histories so a fresh calculation
# stays near a second (the band widens to match, so the answer gets stricter, not looser).
MAX_REPLICATES = engine_advisor.DEFAULT_REPLICATES
MIN_REPLICATES = 50
REPLICATE_INTERVAL_BUDGET = 432000  # simulated hosts x intervals per count

POOL_TWINS = "twins"
POOL_LAB = "lab"
POOL_HOST_PREFIX = "host-"
LAB_STATIC_RE = re.compile(r"^fc-[a-z]-static$")

# (query value, risk, label). The page answers all three at once and caches them together.
RISKS = (
    ("100", 1e-2, "1 in 100"),
    ("1000", 1e-3, "1 in 1,000"),
    ("10000", 1e-4, "1 in 10,000"),
)
DEFAULT_RISK = "1000"
RISK_BY_KEY = {key: (risk, label) for key, risk, label in RISKS}

DOC_PATH = "docs/capacity-advisor.md"
REPO_BLOB_URL = getattr(settings, "MEMORYOS_REPO_BLOB_URL", "https://github.com/manavi2005/MemoryOS/blob/main/")

HOURS_PER_YEAR = 24 * 365
# (field, label, default, unit, source text, source url, max). Editable on the page.
ECONOMICS_INPUTS = (
    (
        "host_price",
        "Host price",
        4.389,
        "USD per hour",
        "AWS m7i.metal-48xl on a 1-year reservation",
        "https://instances.vantage.sh/aws/ec2/m7i.metal-48xl",
        1000.0,
    ),
    (
        "host_gib",
        "Memory per host",
        768.0,
        "GiB",
        "AWS m7i.metal-48xl",
        "https://instances.vantage.sh/aws/ec2/m7i.metal-48xl",
        100000.0,
    ),
    (
        "gib_price",
        "List price of memory",
        0.0162,
        "USD per GiB-hour",
        "E2B and Daytona list price",
        "https://fly.io/learn/ai-sandbox-pricing/",
        10.0,
    ),
)


class PoolError(Exception):
    """A plain-language reason there is nothing to advise on."""


# ---------------------------------------------------------------------------
# Pools
# ---------------------------------------------------------------------------


def pool_options(workspace):
    """[{"value", "label", "hosts"}] for the pool picker: twin hosts, lab static groups, then each host."""
    # controller_state can be hundreds of KiB per host and the advisor never reads it.
    hosts = list(Host.objects.filter(workspace=workspace).defer("controller_state").order_by("name"))
    twins = [h for h in hosts if h.source == Host.Source.SIMULATED]
    lab = [h for h in hosts if h.source == Host.Source.AGENT and LAB_STATIC_RE.match(h.name)]
    options = []
    if twins:
        options.append(
            {
                "value": POOL_TWINS,
                "label": f"All digital-twin hosts ({len(twins)}, simulated demand)",
                "hosts": twins,
            }
        )
    if lab:
        options.append(
            {
                "value": POOL_LAB,
                "label": f"Real Firecracker lab, static groups ({len(lab)} hosts, measured RSS)",
                "hosts": lab,
            }
        )
    for host in hosts:
        kind = "digital twin" if host.source == Host.Source.SIMULATED else "agent"
        options.append({"value": f"{POOL_HOST_PREFIX}{host.pk}", "label": f"{host.name} ({kind})", "hosts": [host]})
    return options


def choose_pool(options, value):
    """The option for `value`, or the default (twin hosts first). Raises Http404 for a host not in the list."""
    if not options:
        return None
    if value:
        for option in options:
            if option["value"] == value:
                return option
        if value.startswith(POOL_HOST_PREFIX):
            raise Http404("No host with that id in your workspace.")
    return options[0]


# ---------------------------------------------------------------------------
# Traces
# ---------------------------------------------------------------------------


def history_ticks_for(vm_count, budget=None):
    """How many recent ticks per host a pool of `vm_count` VMs may load: MAX_HISTORY_TICKS, or less for big pools."""
    budget = MAX_POOL_VM_INTERVALS if budget is None else budget
    if vm_count <= 0 or vm_count * MAX_HISTORY_TICKS <= budget:
        return MAX_HISTORY_TICKS
    return max(MIN_HISTORY_TICKS, budget // vm_count)


def load_traces(hosts):
    """
    One trace per VM of `hosts`, on its host's clock: (traces, allocations, per-host info).

    Each host's window runs from the first to the last tick it reported the chosen
    measure, within its last MAX_HISTORY_TICKS ticks (fewer for a big pool, see
    history_ticks_for). Missing readings are NaN; engine.advisor fills or drops them.
    """
    if not hosts:
        return [], [], []
    vms = {
        row["pk"]: row
        for row in MicroVM.objects.filter(host__in=hosts).values("pk", "host_id", "vm_id", "allocated_mib")
    }
    history_ticks = history_ticks_for(len(vms))
    window = Q()
    for host in hosts:
        window |= Q(vm__host_id=host.pk, tick__gte=max(0, int(host.sim_tick) - history_ticks))
    samples = defaultdict(list)
    rows = VMSample.objects.filter(window).values_list("vm_id", "tick", "demand_mib", "backed_mib")
    for vm_pk, tick, demand, backed in rows.iterator(chunk_size=20000):
        samples[vm_pk].append((tick, demand, backed))

    by_host = defaultdict(list)
    for vm_pk, vm in vms.items():
        if samples.get(vm_pk):
            by_host[vm["host_id"]].append(vm_pk)

    traces, allocations, info = [], [], []
    for host in hosts:
        series = []
        measures = {"rss": 0, "demand": 0}
        for vm_pk in sorted(by_host.get(host.pk, []), key=lambda pk: vms[pk]["vm_id"]):
            data = np.array(
                [(t, d, np.nan if b is None else b) for t, d, b in samples[vm_pk]], dtype=np.float64
            )
            use_rss = host.source == Host.Source.AGENT and np.isfinite(data[:, 2]).sum() >= BACKED_SHARE * len(data)
            values = data[:, 2] if use_rss else data[:, 1]
            keep = np.isfinite(values)
            if keep.any():
                series.append((vm_pk, data[keep, 0].astype(np.int64), values[keep]))
                measures["rss" if use_rss else "demand"] += 1
        if not series:
            info.append({"host": host, "vms": 0, "window_ticks": 0, "measure": "no history yet", "first_tick": None})
            continue
        first = min(int(ticks.min()) for _pk, ticks, _v in series)
        last = max(int(ticks.max()) for _pk, ticks, _v in series)
        length = last - first + 1
        for vm_pk, ticks, values in series:
            trace = np.full(length, np.nan)
            trace[ticks - first] = values
            traces.append(trace)
            allocations.append(float(vms[vm_pk]["allocated_mib"]))
        rss_name = "container memory in use" if getattr(host, "platform", "") == "containers" else "Firecracker RSS"
        if host.source == Host.Source.SIMULATED:
            measure = "simulated demand"
        elif measures["demand"] == 0:
            measure = rss_name
        elif measures["rss"] == 0:
            measure = "guest demand (no backing reported)"
        else:
            measure = f"{rss_name} for {measures['rss']} VMs, guest demand for {measures['demand']}"
        info.append(
            {"host": host, "vms": len(series), "window_ticks": length, "measure": measure, "first_tick": first,
             "limited_to_ticks": history_ticks if history_ticks < MAX_HISTORY_TICKS else None}
        )
    return traces, allocations, info


def plan_capacity_mib(hosts):
    """The host size the advice is for: the smallest usable memory in the pool, so it holds for every host."""
    return min(int(h.usable_memory_mib) for h in hosts)


def replicates_for(window_ticks):
    """Simulated hosts per count for a history of `window_ticks` intervals."""
    budget = REPLICATE_INTERVAL_BUDGET // max(1, int(window_ticks))
    return int(min(MAX_REPLICATES, max(MIN_REPLICATES, budget)))


def _cache_key(hosts, capacity_mib):
    parts = [f"v{CACHE_VERSION}", str(capacity_mib)]
    parts += [f"{h.pk}:{h.sim_tick}:{h.total_memory_mib}:{h.reserved_memory_mib}" for h in sorted(hosts, key=lambda h: h.pk)]
    return "advisor:" + hashlib.sha256("|".join(parts).encode()).hexdigest()


def cached_advice(hosts, user_key=None):
    """
    (advice dict, per-host info, from_cache) for a pool, cached by host and tick.

    Raises PoolError (nothing to show), engine_advisor.AdvisorError (not enough
    data) or RateLimited (too many fresh calculations).
    """
    if not hosts:
        raise PoolError("This workspace has no hosts yet. Add the demo fleet or a host first.")
    capacity = plan_capacity_mib(hosts)
    key = _cache_key(hosts, capacity)
    cached = cache.get(key)
    if cached is not None:
        return cached["advice"], _info_for(hosts, cached["info"]), True
    if user_key is not None:
        allowed, retry_after = hit(f"advisor:{user_key}", *RATE_LIMIT)
        if not allowed:
            raise RateLimited(retry_after)
    traces, allocations, info = load_traces(hosts)
    if not traces:
        raise PoolError("No VM in this pool has recorded memory history yet. Advance a twin host or connect an agent.")
    window = max(len(trace) for trace in traces)
    advice = engine_advisor.advise(traces, allocations, capacity, replicates=replicates_for(window)).to_dict()
    stored_info = [{k: v for k, v in row.items() if k != "host"} | {"host_pk": row["host"].pk} for row in info]
    cache.set(key, {"advice": advice, "info": stored_info}, CACHE_SECONDS)
    return advice, info, False


def _info_for(hosts, stored):
    by_pk = {h.pk: h for h in hosts}
    return [{k: v for k, v in row.items() if k != "host_pk"} | {"host": by_pk[row["host_pk"]]} for row in stored]


class RateLimited(Exception):
    def __init__(self, retry_after):
        super().__init__(retry_after)
        self.retry_after = retry_after


# ---------------------------------------------------------------------------
# Presentation helpers
# ---------------------------------------------------------------------------


def rate_text(rate):
    """A share of 10-second intervals as plain text: '0.42% (about 1 in 240)', or '0%'."""
    if rate is None or not math.isfinite(rate):
        return "n/a"
    if rate <= 0:
        return "0%"
    one_in = 1.0 / rate
    return f"{rate * 100:.2g}% (about 1 in {one_in:,.0f})" if one_in < 1e6 else f"{rate * 100:.2g}%"


def per_day_text(risk):
    """How long a host may run short per day at this risk, if the short intervals were spread evenly."""
    seconds = risk * 86400
    return f"{seconds / 60:.1f} minutes" if seconds >= 120 else f"{seconds:.0f} seconds"


def hours_text(ticks):
    hours = ticks * TICK_SECONDS / 3600.0
    return f"{hours:.1f} hours" if hours >= 1 else f"{ticks * TICK_SECONDS / 60:.0f} minutes"


def _scenario_row(answer, label, note):
    return {
        "label": label,
        "note": note,
        "n": answer["n"],
        "ratio": answer["ratio"],
        "capped": answer["capped"],
        "mean": rate_text(answer["mean_rate"]),
        "band": f"{rate_text(answer['lower_rate'])} to {rate_text(answer['upper_rate'])}",
        "upper": rate_text(answer["upper_rate"]),
        "worst": rate_text(answer["worst_host_rate"]),
        "intervals": answer["intervals"],
    }


def level_view(advice, risk):
    """Template-ready numbers for one risk level."""
    level = advice["levels"][risk]
    rows = [
        _scenario_row(level["aligned"], "Aligned", "Every VM on its recorded clock: bursts that happened together stay together."),
        _scenario_row(level["shuffled"], "Shuffled", "Each VM starts at a random point of its history: assumes VMs are independent."),
    ]
    for row, name in zip(rows, ("aligned", "shuffled")):
        row["binding"] = level["binding"] in (name, "both")
    backtest = level["backtest"]
    bt = None
    if backtest:
        bt = {
            "n_train": backtest["n_train"],
            "ratio_train": backtest["ratio_train"],
            "capped": backtest["capped"],
            "train_text": hours_text(backtest["train_ticks"]),
            "test_text": hours_text(backtest["test_ticks"]),
            "target": rate_text(backtest["target"]),
            "realised": rate_text(backtest["realised_rate"]),
            "met": backtest["met"],
            "verdict": backtest["verdict"],
            "near_factor": engine_advisor.NEAR_FACTOR,
            "scenarios": [
                {
                    "label": name.capitalize(),
                    "mean": rate_text(backtest["realised"][name]["mean"]),
                    "band": f"{rate_text(backtest['realised'][name]['lower'])} to {rate_text(backtest['realised'][name]['upper'])}",
                    "worst": rate_text(backtest["realised"][name]["worst"]),
                    "events": backtest["realised"][name]["events"],
                    "intervals": backtest["realised"][name]["intervals"],
                }
                for name in engine_advisor.SCENARIOS
            ],
        }
    return {
        "n": level["n"],
        "ratio": level["ratio"],
        "gain": level["gain_vms"],
        "capped": level["capped"],
        "binding": level["binding"],
        "weak": level["weak"],
        "needed_text": hours_text(level["history_needed_ticks"]),
        "needed_ticks": level["history_needed_ticks"],
        "rows": rows,
        "backtest": bt,
    }


def parse_economics(params):
    """({field: value}, [error text]) from GET params; bad or missing values fall back to the defaults."""
    values, errors = {}, []
    for field, label, default, _unit, _source, _url, maximum in ECONOMICS_INPUTS:
        raw = (params.get(field) or "").strip()
        if not raw:
            values[field] = default
            continue
        try:
            value = float(raw)
        except ValueError:
            value = float("nan")
        if not math.isfinite(value) or value <= 0 or value > maximum:
            errors.append(f"{label} must be a number above 0 and at most {maximum:g}; the default is used.")
            value = default
        values[field] = value
    return values, errors


def economics(ratio, inputs, baseline_ratio=1.0):
    """
    Hosts saved per 100 and dollars per host per year, from the overcommit ratio at the chosen risk.

    The baseline is 1.0x, no overcommit, on a host of the size entered (on a small
    host the static count wastes the remainder; on a 768 GiB host it barely does).
    Two ways to spend a higher ratio:
    - fewer hosts for the same VMs: hosts needed scale with baseline / ratio;
    - more memory to sell on the same hosts: (ratio - baseline) x GiB per host.
    Assumes memory is what limits VMs per host. Arithmetic on the inputs, not a measurement.
    """
    price, gib, gib_price = inputs["host_price"], inputs["host_gib"], inputs["gib_price"]
    gain = ratio > baseline_ratio > 0
    saved_share = (1.0 - baseline_ratio / ratio) if gain else 0.0
    extra_gib = (ratio - baseline_ratio) * gib if gain else 0.0
    return {
        "gain": gain,
        "baseline_ratio": baseline_ratio,
        "density_gain_pct": (ratio / baseline_ratio - 1.0) * 100.0 if gain else 0.0,
        "hosts_saved_per_100": saved_share * 100.0,
        "host_saving_per_host_year": saved_share * price * HOURS_PER_YEAR,
        "host_saving_per_100_year": saved_share * 100.0 * price * HOURS_PER_YEAR,
        "extra_gib_per_host": extra_gib,
        "sellable_per_host_year": extra_gib * gib_price * HOURS_PER_YEAR,
    }


def chart_spec(advice, risk, n_recommended):
    """Vega-Lite: the upper confidence bound against VMs per host, both scenarios, with the risk and the static count marked."""
    rows = []
    for point in advice["curve"]:
        for name in engine_advisor.SCENARIOS:
            rows.append(
                {
                    "n": point["n"],
                    "ratio": round(point["ratio"], 3),
                    "scenario": name.capitalize(),
                    "upper_pct": round(point[f"{name}_upper"] * 100, 4),
                    "mean_pct": round(point[f"{name}_mean"] * 100, 4),
                    "worst_pct": round(point[f"{name}_worst"] * 100, 4),
                }
            )
    marks = [
        {"n": advice["static_n"], "label": f"No overcommit: {advice['static_n']} VMs"},
        {"n": n_recommended, "label": f"Recommended: {n_recommended} VMs"},
    ]
    x = {"field": "n", "type": "quantitative", "title": "VMs per host", "axis": {"tickMinStep": 1, "format": "d"}}
    return {
        "$schema": "https://vega.github.io/schema/vega-lite/v5.json",
        "height": 260,
        "layer": [
            {
                "data": {"values": rows},
                "mark": {"type": "line", "interpolate": "step-after", "point": False},
                "encoding": {
                    "x": x,
                    "y": {
                        "field": "upper_pct",
                        "type": "quantitative",
                        "title": "Intervals short, upper confidence bound (%)",
                        "scale": {"type": "symlog", "constant": 0.001},
                        "axis": {"values": [0, 0.01, 0.1, 1, 10, 100], "format": ".2~f"},
                    },
                    "color": {"field": "scenario", "type": "nominal", "title": None},
                    "tooltip": [
                        {"field": "scenario", "title": "Scenario"},
                        {"field": "n", "title": "VMs per host"},
                        {"field": "ratio", "title": "Overcommit ratio", "format": ".2f"},
                        {"field": "mean_pct", "title": "Estimate, % of intervals", "format": ".3f"},
                        {"field": "upper_pct", "title": "Upper confidence bound, %", "format": ".3f"},
                        {"field": "worst_pct", "title": "Worst 5% of simulated hosts above, %", "format": ".3f"},
                    ],
                },
            },
            {
                "data": {"values": [{"risk_pct": risk * 100, "label": f"Risk chosen: {risk * 100:g}% of intervals"}]},
                "mark": {"type": "rule", "color": "#c0352b", "strokeWidth": 1.5},
                "encoding": {"y": {"field": "risk_pct", "type": "quantitative"}, "tooltip": [{"field": "label"}]},
            },
            {
                "data": {"values": marks},
                "mark": {"type": "rule", "strokeDash": [4, 4], "color": "#7f8897"},
                "encoding": {"x": {"field": "n", "type": "quantitative"}, "tooltip": [{"field": "label"}]},
            },
        ],
    }


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


@require_GET
def advisor_page(request):
    """GET /fleet/advisor/: the overcommit ratio for a host pool at a chosen risk. Changes nothing."""
    workspace = get_current_workspace(request)
    options = pool_options(workspace)
    option = choose_pool(options, request.GET.get("pool", ""))
    risk_key = request.GET.get("risk", DEFAULT_RISK)
    if risk_key not in RISK_BY_KEY:
        risk_key = DEFAULT_RISK
    risk, risk_label = RISK_BY_KEY[risk_key]
    inputs, input_errors = parse_economics(request.GET)

    context = {
        "options": options,
        "option": option,
        "risks": [{"key": k, "label": label, "per_day": per_day_text(r), "active": k == risk_key} for k, r, label in RISKS],
        "risk": risk,
        "risk_key": risk_key,
        "risk_label": risk_label,
        "risk_per_day": per_day_text(risk),
        "doc_url": REPO_BLOB_URL + DOC_PATH,
        "doc_path": DOC_PATH,
        "economics_inputs": [
            {"field": f, "label": label, "value": f"{inputs[f]:g}", "default": f"{d:g}", "unit": unit, "source": src, "url": url}
            for f, label, d, unit, src, url, _max in ECONOMICS_INPUTS
        ],
        "input_errors": input_errors,
        "advice": None,
        "error": None,
    }
    if option is None:
        context["error"] = "This workspace has no hosts yet. Add the demo fleet from the Overview, or connect a host agent."
        return render(request, "fleet/advisor.html", context)

    hosts = option["hosts"]
    context["simulated"] = all(h.source == Host.Source.SIMULATED for h in hosts)
    context["measured"] = all(h.source == Host.Source.AGENT for h in hosts)
    try:
        advice, info, from_cache = cached_advice(hosts, user_key=request.user.pk)
    except (PoolError, engine_advisor.AdvisorError) as exc:
        context["error"] = str(exc)
        return render(request, "fleet/advisor.html", context)
    except RateLimited as exc:
        context["error"] = f"Too many fresh calculations in the last minute. Try again in {exc.retry_after} seconds."
        return render(request, "fleet/advisor.html", context, status=429)
    except Exception:  # noqa: BLE001 - a failed calculation must not 500 the page
        logger.exception("Capacity advisor failed for pool %s", option["value"])
        context["error"] = "The advisor could not run on this pool. Try again after the hosts report more history."
        return render(request, "fleet/advisor.html", context, status=500)

    level = level_view(advice, risk)
    for row in info:
        row["window_text"] = hours_text(row["window_ticks"]) if row["window_ticks"] else "none"
        if row.get("limited_to_ticks"):
            row["window_text"] += f" (big pool: limited to the last {hours_text(row['limited_to_ticks'])})"
    money = economics(level["ratio"], inputs)
    context.update(
        {
            "advice": advice,
            "info": info,
            "from_cache": from_cache,
            "level": level,
            "capacity_gib": advice["capacity_mib"] / 1024.0,
            "mean_alloc_mib": advice["mean_allocation_mib"],
            "window_text": hours_text(advice["window_ticks"]),
            "median_text": hours_text(advice["median_trace_ticks"]),
            "economics": money,
            "economics_text": {
                key: f"${money[key]:,.0f}"
                for key in ("host_saving_per_host_year", "host_saving_per_100_year", "sellable_per_host_year")
            },
            "chart": chart_spec(advice, risk, level["n"]),
            "smallest_host": min(hosts, key=lambda h: h.usable_memory_mib),
            "levels_all": [
                {
                    "label": label,
                    "key": k,
                    "n": advice["levels"][r]["n"],
                    "ratio": advice["levels"][r]["ratio"],
                    "weak": advice["levels"][r]["weak"],
                    "capped": advice["levels"][r]["capped"],
                    "verdict": (advice["levels"][r]["backtest"] or {}).get("verdict"),
                    "active": k == risk_key,
                }
                for k, r, label in RISKS
            ],
        }
    )
    return render(request, "fleet/advisor.html", context)
