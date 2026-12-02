"""The Real hardware page: MemoryOS against static allocation on real Firecracker microVMs.

Three parts, each read from its own source:

- Live: two agent hosts side by side, a static group and a MemoryOS group. For
  each host and tick the database sums the host memory backing the microVMs
  (Firecracker process RSS, as the agent reports it in backed_mib), the guests'
  memory in use (demand_mib) and, on the managed host, the memory the balloons
  hold (allocation minus limits). The page refreshes from a small JSON endpoint.
  Each lettered run uses a pair of agent hosts named fc-<letter>-static and
  fc-<letter>-managed; the page lists those pairs as runs and opens the newest
  one that has samples.
- Recorded: Runs A and B, read from the recorder CSVs committed under
  docs/validation/firecracker/ and summed per sample.
- Run results: the stored output of validation/firecracker_lab/analyze_paired_run.py
  for the chosen run, shown as stored once it is committed under
  docs/validation/firecracker/run-<letter>/.
- Runs C and D combined: the stored output of combine_crossover.py
  (crossover/results.json) shown together with what the independent checks of it
  found (crossover/independent-checks.json). The combined verdict is shown only
  with those caveats beside it; without the checks file it is not shown at all.
- Run E verdict: when Run E is the chosen run, the stored output of
  combine_crossover.py --rule ef with Run E given as both runs
  (run-e-verdict/results.json). Its memory reduction is shown only in that card,
  next to the work ratio, the placebo and the safety numbers.

Nothing here decides a verdict. A verdict comes only from the rule written
before each run, applied to the recorder's data by the analysis script.
"""

import csv
import json
import math
import re
from collections import defaultdict
from datetime import timedelta
from datetime import timezone as dt_timezone
from functools import lru_cache
from pathlib import Path
from urllib.parse import urlencode

from django.conf import settings
from django.db.models import Count, F, Min, Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_GET

from accounts.workspace import get_current_workspace
from common.api_auth import api_login_required, json_error
from policies.models import Certification

from .models import ControllerDecision, Host, VMSample

# Where the committed lab data lives. Module-level so tests can point them elsewhere.
DATA_DIR = Path(settings.BASE_DIR) / "docs" / "validation" / "firecracker"
RUNS_DIR = DATA_DIR  # each lettered run's analysis sits in RUNS_DIR / "run-<letter>"
CROSSOVER_DIR = DATA_DIR / "crossover"  # Runs C and D combined: results.json and independent-checks.json
CROSSOVER_DOC_PATH = "docs/validation/firecracker/crossover/"
CROSSOVER_LETTERS = ("c", "d")

LAB_GUIDE_PATH = "docs/validation/firecracker-lab.md"
RESULTS_DOC_PATH = "docs/validation/firecracker-results.md"
REPO_BLOB_URL = getattr(settings, "MEMORYOS_REPO_BLOB_URL", "https://github.com/manavi2005/MemoryOS/blob/main/")
# Each run's section in the write-up, as the other docs already link to it.
RESULTS_DOC_ANCHORS = {
    "c": "run-c-the-fair-rerun",
    "d": "run-d-results",
    "e": "run-e-results",
}
CROSSOVER_DOC_ANCHOR = "runs-c-and-d-combined"

# Run E judged alone by the rule written before it (combine_crossover.py --rule ef, Run E given as both runs).
# Its folder sits next to run-e/ in RUNS_DIR, so tests that point RUNS_DIR elsewhere move both.
RUN_E_LETTER = "e"
RUN_E_VERDICT_FOLDER = "run-e-verdict"
RUN_E_VERDICT_DOC_PATH = "docs/validation/firecracker/run-e-verdict/"
RUN_E_RULE_NAME = "the rule written before Run E, as amended before its go-live"
EF_MANAGED_FLOOR_MIB = 32
EF_HOST_FLOOR_MIB = 256

# The pair shown when the workspace has no lab pair at all (the empty state names them as an example).
DEFAULT_STATIC_HOST = "fc-c-static"
DEFAULT_MANAGED_HOST = "fc-c-managed"
LAB_HOST_RE = re.compile(r"^fc-([a-z])-(static|managed)$")
PHASE1_MATCH_LIMIT = 0.05  # the Phase 1 matched check in the rule written before Runs C and D
REFRESH_SECONDS = 10
LIVE_AFTER = timedelta(days=1)  # older than this, the live section is labelled a recording
TICK_SECONDS = 10
MAX_TICKS = 4320  # 12 hours of 10-second ticks per host
MAX_POINTS = 720  # per series in a chart; KPIs always use every tick

STATIC_LABEL, MANAGED_LABEL = "Static", "MemoryOS"
STATIC_COLOR, MANAGED_COLOR, BALLOON_COLOR = "#9aa3b2", "#4f46e5", "#0d9488"
GO_LIVE_COLOR = "#7f8897"

# (key, CSV file, label) for the two recorded runs.
RECORDED_RUNS = (
    ("a", "static.csv", "Run A, static"),
    ("b", "memoryos.csv", "Run B, MemoryOS"),
)

RUN_BADGES = {"SUCCESS": "badge-ok", "PARTIAL": "badge-warn", "FAILURE": "badge-danger", "INVALID": "badge-warn"}

VEGA_SCHEMA = "https://vega.github.io/schema/vega-lite/v5.json"


class LabError(Exception):
    """A plain-language reason the live comparison cannot be shown, with the HTTP status the API answers."""

    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def doc_url(path):
    return REPO_BLOB_URL + path


# ---------------------------------------------------------------------------
# Small formatting helpers (the page and the JSON endpoint share them)
# ---------------------------------------------------------------------------


def _finite(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _mib_text(value):
    return f"{round(value):,} MiB" if _finite(value) else "No data yet"


def _signed_pct_text(value):
    return f"{value:+.1f}%" if _finite(value) else "n/a"


def _clock(moment):
    return moment.astimezone(dt_timezone.utc).strftime("%H:%M:%S") if moment else ""


def _epoch_ms(moment):
    return int(moment.timestamp() * 1000)


def _thin(rows, limit=MAX_POINTS):
    """At most about `limit` rows, evenly spaced, always keeping the newest."""
    if len(rows) <= limit:
        return rows
    stride = math.ceil(len(rows) / limit)
    kept = rows[::stride]
    if kept[-1] is not rows[-1]:
        kept.append(rows[-1])
    return kept


def _change_pct(new, base):
    if not _finite(new) or not _finite(base) or not base:
        return None
    return round((new / base - 1) * 100, 2)


# ---------------------------------------------------------------------------
# Live: two agent hosts side by side
# ---------------------------------------------------------------------------


def parse_live_tick(raw):
    """(tick or None, note or None) from the ?live_tick= value."""
    raw = (raw or "").strip()
    if not raw:
        return None, None
    try:
        tick = int(raw)
    except ValueError:
        return None, f"The go-live tick must be a whole number; '{raw[:20]}' was ignored."
    if tick < 0:
        return None, "The go-live tick cannot be negative; it was ignored."
    return tick, None


def find_lab_hosts(workspace, static_name, managed_name):
    """The (static, managed) agent hosts named in `workspace`, in one query. LabError when either is missing."""
    static_name, managed_name = (static_name or "").strip(), (managed_name or "").strip()
    if not static_name or not managed_name:
        raise LabError(400, "missing_hosts", "Choose a static host and a MemoryOS host.")
    if static_name == managed_name:
        raise LabError(400, "same_host", "Choose two different hosts: one static, one run by MemoryOS.")
    hosts = {
        host.name: host
        for host in Host.objects.defer("controller_state").filter(
            workspace=workspace, source=Host.Source.AGENT, name__in=[static_name, managed_name]
        )
    }
    missing = [name for name in (static_name, managed_name) if name not in hosts]
    if missing:
        names = " and ".join(missing)
        raise LabError(404, "not_found", f"This workspace has no agent host named {names}.")
    return hosts[static_name], hosts[managed_name]


def _agent_hosts(workspace):
    """(pk, name) of every agent host in `workspace`, by name."""
    return list(
        Host.objects.filter(workspace=workspace, source=Host.Source.AGENT).order_by("name").values_list("pk", "name")
    )


def run_letter(static_name, managed_name):
    """The run letter when the two names are one lab pair (fc-<x>-static and fc-<x>-managed), else None."""
    s, m = LAB_HOST_RE.match(static_name or ""), LAB_HOST_RE.match(managed_name or "")
    if s and m and s.group(1) == m.group(1) and s.group(2) == "static" and m.group(2) == "managed":
        return s.group(1)
    return None


def lab_pairs(agent_hosts):
    """
    The lab pairs among `agent_hosts` ((pk, name) rows): agent hosts named fc-<letter>-static and
    fc-<letter>-managed, one run per letter, in letter order. A pair has samples when both hosts have
    reported; `started_at` is its first sample, which is how the newest run is found. One query.
    """
    found = defaultdict(dict)
    for pk, name in agent_hosts:
        match = LAB_HOST_RE.match(name)
        if match:
            found[match.group(1)][match.group(2)] = (pk, name)
    pairs = {letter: roles for letter, roles in found.items() if len(roles) == 2}
    if not pairs:
        return []
    ids = [pk for roles in pairs.values() for pk, _name in roles.values()]
    first = dict(
        VMSample.objects.filter(vm__host_id__in=ids)
        .order_by()
        .values("vm__host_id")
        .annotate(first=Min("recorded_at"))
        .values_list("vm__host_id", "first")
    )
    runs = []
    for letter in sorted(pairs):
        (s_pk, s_name), (m_pk, m_name) = pairs[letter]["static"], pairs[letter]["managed"]
        has_samples = s_pk in first and m_pk in first
        runs.append(
            {
                "letter": letter,
                "label": f"Run {letter.upper()}",
                "static": s_name,
                "managed": m_name,
                "has_samples": has_samples,
                "started_at": min(first[s_pk], first[m_pk]) if has_samples else None,
            }
        )
    return runs


def default_pair(pairs):
    """
    (static, managed) to show when the request names no hosts: the pair whose run started last among those
    with samples, else the last pair by letter, else the fc-c pair the empty state names as an example.
    """
    with_samples = [pair for pair in pairs if pair["has_samples"]]
    if with_samples:
        pair = max(with_samples, key=lambda p: (p["started_at"], p["letter"]))
    elif pairs:
        pair = pairs[-1]
    else:
        return DEFAULT_STATIC_HOST, DEFAULT_MANAGED_HOST
    return pair["static"], pair["managed"]


def memoryos_has_acted(managed_host):
    """True once the managed host has a controller decision or a sample whose limit is not its VM's allocation."""
    if ControllerDecision.objects.filter(vm__host=managed_host).exists():
        return True
    return VMSample.objects.filter(vm__host=managed_host).exclude(limit_mib=F("vm__allocated_mib")).exists()


def certified_go_live(managed_host):
    """
    (tick, certification, note) for when no go-live tick is given.

    Before MemoryOS has acted on the managed host there is no go-live. Once it has, go-live is read from
    the certification time: the first tick the host recorded after its latest passed certification. The
    first tick a balloon moved is not used, because the controller can hold every balloon for a while after
    it goes live. `tick` is None, with a note saying why, when go-live cannot be read.
    """
    name = managed_host.name
    if not memoryos_has_acted(managed_host):
        return None, None, (
            f"MemoryOS has not acted on {name} yet (no controller decision, and every limit is at its microVM's "
            "allocation), so no go-live tick is set."
        )
    cert = (
        Certification.objects.filter(host=managed_host, passed=True)
        .select_related("policy")
        .order_by("-created_at", "-pk")
        .first()
    )
    if cert is None:
        return None, None, (
            f"MemoryOS has acted on {name}, but {name} has no passed certification to read go-live from, "
            "so no go-live tick is set. Enter one below."
        )
    tick = (
        VMSample.objects.filter(vm__host=managed_host, recorded_at__gt=cert.created_at)
        .order_by("tick")
        .values_list("tick", flat=True)
        .first()
    )
    if tick is None:
        return None, cert, (
            f"{name} has recorded no tick since its latest passed certification ({cert.policy.name}, "
            f"{_clock(cert.created_at)} UTC), so no go-live tick is set yet."
        )
    return tick, cert, None


def _certified_note(managed_host, cert, live_tick, live_at):
    return (
        f"No go-live tick was given, so go-live is tick {live_tick} ({_clock(live_at)} UTC): the first tick "
        f"{managed_host.name} recorded after its latest passed certification ({cert.policy.name}, "
        f"{_clock(cert.created_at)} UTC). The first tick a balloon moved is not used, because MemoryOS can hold "
        "every balloon for a while after it goes live. Enter a tick below to use another."
    )


def host_ticks(host):
    """
    One row per tick for `host`, oldest first, newest MAX_TICKS ticks: sums over the
    VMs that reported at that tick. Aggregated in the database, one query per host.
    """
    rows = list(
        VMSample.objects.filter(vm__host=host)
        .values("tick")
        .annotate(
            vms=Count("id"),
            backed_vms=Count("backed_mib"),
            backed=Sum("backed_mib"),
            in_use=Sum("demand_mib"),
            limit=Sum("limit_mib"),
            allocated=Sum("vm__allocated_mib"),
            at=Min("recorded_at"),
        )
        .order_by("-tick")[:MAX_TICKS]
    )
    rows.reverse()
    return rows


HALF_TICK = timedelta(seconds=TICK_SECONDS / 2)


def _expected_vms(rows):
    """How many microVMs a complete tick has: the most this host reported on any tick."""
    return max((r["vms"] for r in rows), default=0)


def _backed_rows(rows):
    """Ticks where every microVM the host reports reported, each with backed_mib (the rule plot_results.py uses)."""
    expected = _expected_vms(rows)
    return [r for r in rows if expected and r["vms"] == expected and r["backed_vms"] == expected]


def _window_start(static_backed, managed_backed, live_at):
    """When the averaging window starts: go-live if known, else the first tick both hosts reported backing."""
    if live_at is not None:
        return live_at
    if static_backed and managed_backed:
        return max(static_backed[0]["at"], managed_backed[0]["at"])
    return None


def _in_window(backed, start):
    """
    The complete ticks at or after `start`, which the means use. Half a tick of slack, so the two
    hosts' reports for the same moment fall on the same side of the start. Empty with no window.
    """
    if start is None:
        return []
    return [r for r in backed if r["at"] >= start - HALF_TICK]


def _group_kpi(host, rows, backed, start):
    since = _in_window(backed, start)
    first = since[0] if since else None
    last, last_backed = (rows[-1] if rows else None), (backed[-1] if backed else None)
    mean = sum(r["backed"] for r in since) / len(since) if since else None
    return {
        "host": host.name,
        "host_id": host.pk,
        "vms": last["vms"] if last else 0,
        "last_tick": last["tick"] if last else None,
        "last_at": last["at"].isoformat() if last else None,
        "backed_now_mib": last_backed["backed"] if last_backed else None,
        "backed_now_tick": last_backed["tick"] if last_backed else None,
        "backed_now_at": last_backed["at"].isoformat() if last_backed else None,
        "backed_mean_mib": round(mean, 1) if mean is not None else None,
        "backed_mean_ticks": len(since),
        # The first complete tick at or after the window start: the gap at go-live comes from these.
        "backed_at_start_mib": first["backed"] if first else None,
        "backed_at_start_tick": first["tick"] if first else None,
        "backed_at_start_at": first["at"].isoformat() if first else None,
        "balloons_at_start_mib": (first["allocated"] - first["limit"]) if first else None,
        "in_use_now_mib": last["in_use"] if last else None,
        "balloons_now_mib": (last["allocated"] - last["limit"]) if last else None,
        "_last_backed": last_backed,
    }


def _backing_notes(names, rows, backed, live_at):
    """
    Notes on where each host's host memory series starts and which ticks it leaves out, plus the
    sentence under the live charts that says from when this page has backing for both groups.
    """
    notes = []
    late = {}
    for key in ("static", "managed"):
        if not backed[key]:
            if rows[key]:
                notes.append(
                    f"{names[key]} has samples but none with host memory backing for every microVM yet. "
                    "Agents report it from the version that sends backed_mib."
                )
            continue
        first = backed[key][0]
        earlier = sum(1 for r in rows[key] if r["tick"] < first["tick"])
        if earlier:
            late[key] = (first, earlier)

    s_late, m_late = late.get("static"), late.get("managed")
    if s_late and m_late and abs(s_late[0]["at"] - m_late[0]["at"]) < HALF_TICK:
        # Both hosts started reporting backing at the same moment: one note says what that means.
        when = min(s_late[0]["at"], m_late[0]["at"])
        at_go_live = live_at is not None and abs(when - live_at) < HALF_TICK
        cannot = "compare host memory in Phase 1" if at_go_live else "compare the groups' host memory before then"
        notes.append(
            f"Neither host reported host memory backing for every microVM before {_clock(when)} UTC "
            f"(tick {s_late[0]['tick']} on {names['static']}, tick {m_late[0]['tick']} on {names['managed']}), "
            f"so this page cannot {cannot} or run the Phase 1 matched check; that check is in the recorder data."
        )
    else:
        for key, (first, earlier) in late.items():
            notes.append(
                f"{names[key]} reported host memory backing for every microVM from tick "
                f"{first['tick']} ({_clock(first['at'])} UTC). Its {earlier} earlier "
                f"{'ticks lack' if earlier != 1 else 'tick lacks'} a complete reading, so this page cannot compare "
                "the groups' host memory before then."
            )

    for key in ("static", "managed"):
        if not backed[key]:
            continue
        first_tick = backed[key][0]["tick"]
        left_out = sum(1 for r in rows[key] if r["tick"] > first_tick) - (len(backed[key]) - 1)
        if left_out:
            many = left_out != 1
            notes.append(
                f"{left_out} {'ticks' if many else 'tick'} on {names[key]} after tick {first_tick} "
                f"{'are' if many else 'is'} left out of the host memory chart and the means, because at "
                f"{'those ticks' if many else 'that tick'} not every one of its {_expected_vms(rows[key])} "
                "microVMs reported host memory backing."
            )

    starts = [backed[key][0]["at"] for key in ("static", "managed") if backed[key]]
    if len(starts) < 2:
        backing_from = (
            "This page has no host memory to compare yet, because at least one agent has not reported "
            "Firecracker RSS for every microVM."
        )
    elif late:
        when = max(starts)
        if live_at is not None and abs(when - live_at) < HALF_TICK:
            backing_from = (
                "This page shows host memory backing only from go-live, because the agents reported "
                "Firecracker RSS only from then."
            )
        else:
            backing_from = (
                f"This page shows host memory backing for both groups only from {_clock(when)} UTC, because "
                "the agents reported Firecracker RSS for every microVM only from then."
            )
    else:
        backing_from = (
            "The agents reported Firecracker RSS from the first tick this page holds, so it shows host memory "
            "backing for all of it."
        )
    return notes, backing_from


def live_payload(static_host, managed_host, live_tick=None):
    """
    Series, KPIs and ready-made KPI text for the live comparison. JSON-safe. With no `live_tick`,
    go-live is read from the managed host's certification time (see certified_go_live).
    """
    rows = {"static": host_ticks(static_host), "managed": host_ticks(managed_host)}
    backed = {key: _backed_rows(value) for key, value in rows.items()}
    notes = []

    source, cert = "request", None
    if live_tick is None:
        live_tick, cert, golive_note = certified_go_live(managed_host)
        source = "certification" if live_tick is not None else None
        if golive_note:
            notes.append(golive_note)

    live_at = None
    if live_tick is not None:
        match = next((r for r in rows["managed"] if r["tick"] == live_tick), None)
        if match is None:
            notes.append(f"{managed_host.name} has no sample at tick {live_tick}, so no go-live point is set.")
        else:
            live_at = match["at"]
            if source == "certification":
                notes.append(_certified_note(managed_host, cert, live_tick, live_at))
    if live_at is None:
        source = None
    start = _window_start(backed["static"], backed["managed"], live_at)

    kpi = {
        "static": _group_kpi(static_host, rows["static"], backed["static"], start),
        "managed": _group_kpi(managed_host, rows["managed"], backed["managed"], start),
    }
    s, m = kpi["static"], kpi["managed"]
    kpi["diff_mean_pct"] = _change_pct(m["backed_mean_mib"], s["backed_mean_mib"])
    kpi["diff_now_pct"] = _change_pct(m["backed_now_mib"], s["backed_now_mib"])
    # The gap at the first complete tick at or after the window start, so a gap that was there
    # before MemoryOS acted is not read as memory it saved.
    kpi["diff_at_start_pct"] = _change_pct(m["backed_at_start_mib"], s["backed_at_start_mib"])
    kpi["live"] = {
        "tick": live_tick if live_at is not None else None,
        "at": live_at.isoformat() if live_at is not None else None,
        # "request" when ?live_tick= chose it, "certification" when read from the certification time.
        "source": source,
        "window_start": start.isoformat() if start is not None else None,
    }
    backing_notes, backing_from = _backing_notes(
        {"static": static_host.name, "managed": managed_host.name}, rows, backed, live_at
    )
    notes.extend(backing_notes)

    series = {"backed": [], "in_use": [], "balloons": [], "golive": []}
    for key, label in (("static", STATIC_LABEL), ("managed", MANAGED_LABEL)):
        for r in _thin(backed[key]):
            series["backed"].append(
                {"t": _epoch_ms(r["at"]), "time": _clock(r["at"]), "tick": r["tick"], "group": label,
                 "mib": r["backed"], "vms": r["vms"]}
            )
        for r in _thin(rows[key]):
            series["in_use"].append(
                {"t": _epoch_ms(r["at"]), "time": _clock(r["at"]), "tick": r["tick"], "group": label,
                 "mib": r["in_use"], "vms": r["vms"]}
            )
    for r in _thin(rows["managed"]):
        series["balloons"].append(
            {"t": _epoch_ms(r["at"]), "time": _clock(r["at"]), "tick": r["tick"],
             "mib": r["allocated"] - r["limit"], "vms": r["vms"]}
        )
    if live_at is not None:
        how = ", from the certification time" if source == "certification" else ""
        series["golive"].append(
            {"t": _epoch_ms(live_at), "label": f"Go-live: tick {live_tick} at {_clock(live_at)} UTC{how}"}
        )

    text = _live_text(kpi, live_at, live_tick, start, source)
    text["backing_from"] = backing_from
    for key in ("static", "managed"):
        kpi[key].pop("_last_backed")
    now = timezone.now()
    return {
        "series": series,
        "kpi": kpi,
        "text": text,
        "notes": notes,
        "meta": {
            "static_host": static_host.name,
            "managed_host": managed_host.name,
            "refresh_seconds": REFRESH_SECONDS,
            "generated_at": now.isoformat(),
            "max_ticks": MAX_TICKS,
        },
    }


def _live_text(kpi, live_at, live_tick, start, source=None):
    """Every KPI as display text, keyed by the data-kpi attribute the page uses."""
    text = {}
    for key in ("static", "managed"):
        group = kpi[key]
        last_backed = group["_last_backed"]
        text[f"{key}_backed_now"] = _mib_text(group["backed_now_mib"])
        text[f"{key}_backed_now_at"] = (
            f"tick {last_backed['tick']} at {_clock(last_backed['at'])} UTC" if last_backed else "No backing reported yet"
        )
        text[f"{key}_backed_mean"] = _mib_text(group["backed_mean_mib"])
        text[f"{key}_mean_ticks"] = (
            f"mean of {group['backed_mean_ticks']} tick{'s' if group['backed_mean_ticks'] != 1 else ''}"
            if group["backed_mean_mib"] is not None
            else "no mean yet"
        )
        text[f"{key}_in_use_now"] = _mib_text(group["in_use_now_mib"])
        text[f"{key}_vms"] = f"{group['vms']} microVM{'s' if group['vms'] != 1 else ''}"
    text["managed_balloons_now"] = _mib_text(kpi["managed"]["balloons_now_mib"])
    text["diff_mean"] = _signed_pct_text(kpi["diff_mean_pct"])
    text["diff_now"] = _signed_pct_text(kpi["diff_now_pct"])
    text["diff_at_start"] = _signed_pct_text(kpi["diff_at_start_pct"])
    text["window_name"] = "go-live" if live_at is not None else "the start of the window"
    text["diff_at_start_note"] = _at_start_note(kpi, live_at, start)
    if live_at is not None:
        how = ", read from the certification time" if source == "certification" else ""
        text["window"] = f"since go-live, tick {live_tick} at {_clock(live_at)} UTC{how}"
    elif start is not None:
        text["window"] = f"since {_clock(start)} UTC, the first tick both hosts reported backing (no go-live tick chosen)"
    else:
        text["window"] = "no window yet: neither host has reported backing on a common tick"
    text["updated"] = f"Updated {_clock(timezone.now())} UTC"
    return text


def _at_start_note(kpi, live_at, start):
    """One sentence on the gap at go-live (or at the window start), so the gap is not read as a saving."""
    s, m = kpi["static"], kpi["managed"]
    pct = kpi["diff_at_start_pct"]
    if start is None or pct is None:
        where = "go-live" if live_at is not None else "the start of the window"
        return f"The gap at {where} is not known yet."
    figures = (
        f"(MemoryOS group {_mib_text(m['backed_at_start_mib'])}, static group {_mib_text(s['backed_at_start_mib'])})"
    )
    held = m["balloons_at_start_mib"]
    if held == 0 and live_at is not None:
        lead = "At go-live, before any balloon moved, the gap was already"
    elif held == 0:
        lead = (
            f"At the start of the window ({_clock(start)} UTC), with the MemoryOS group's balloons empty, "
            "the gap was already"
        )
    else:
        where = "go-live" if live_at is not None else f"the start of the window ({_clock(start)} UTC)"
        lead = f"At {where}, with the MemoryOS group's balloons holding {_mib_text(held)}, the gap was"
    return f"{lead} {_signed_pct_text(pct)} {figures}, so a gap here is not by itself memory MemoryOS saved."


def live_chart_specs():
    """Vega-Lite specs for the three live charts. Data arrives by name from the page script."""
    x = {"field": "t", "type": "temporal", "title": "Time (UTC)", "scale": {"type": "utc"},
         "axis": {"format": "%H:%M"}}
    golive = {
        "data": {"name": "golive"},
        "mark": {"type": "rule", "color": GO_LIVE_COLOR, "strokeDash": [4, 3], "strokeWidth": 1.5},
        "encoding": {"x": {"field": "t", "type": "temporal", "scale": {"type": "utc"}},
                     "tooltip": [{"field": "label", "title": "Marker"}]},
    }
    groups = {"field": "group", "type": "nominal", "title": "Group",
              "scale": {"domain": [STATIC_LABEL, MANAGED_LABEL], "range": [STATIC_COLOR, MANAGED_COLOR]}}

    def grouped(name, y_title):
        return {
            "$schema": VEGA_SCHEMA,
            "height": 260,
            "layer": [
                {
                    "data": {"name": name},
                    "mark": {"type": "line", "interpolate": "monotone", "point": {"size": 30, "opacity": 0}},
                    "encoding": {
                        "x": x,
                        "y": {"field": "mib", "type": "quantitative", "title": y_title},
                        "color": groups,
                        "tooltip": [
                            {"field": "group", "title": "Group"},
                            {"field": "time", "title": "Time (UTC)"},
                            {"field": "tick", "title": "Tick"},
                            {"field": "mib", "title": y_title, "format": ",.0f"},
                            {"field": "vms", "title": "microVMs reporting"},
                        ],
                    },
                },
                golive,
            ],
        }

    balloons = {
        "$schema": VEGA_SCHEMA,
        "height": 220,
        "layer": [
            {
                "data": {"name": "balloons"},
                "mark": {"type": "line", "interpolate": "step-after", "color": BALLOON_COLOR,
                         "point": {"size": 30, "opacity": 0, "color": BALLOON_COLOR}},
                "encoding": {
                    "x": x,
                    "y": {"field": "mib", "type": "quantitative", "title": "Held by balloons (MiB)"},
                    "tooltip": [
                        {"field": "time", "title": "Time (UTC)"},
                        {"field": "tick", "title": "Tick"},
                        {"field": "mib", "title": "Held by balloons (MiB)", "format": ",.0f"},
                    ],
                },
            },
            golive,
        ],
    }
    return {
        "backed": {"spec": grouped("backed", "Host memory backing the VMs (MiB)"), "datasets": ["backed", "golive"]},
        "in_use": {"spec": grouped("in_use", "Guest memory in use (MiB)"), "datasets": ["in_use", "golive"]},
        "balloons": {"spec": balloons, "datasets": ["balloons", "golive"]},
    }


# ---------------------------------------------------------------------------
# Recorded: Runs A and B from the committed recorder CSVs
# ---------------------------------------------------------------------------


def _int(text):
    if text in ("", None):
        return None
    try:
        return int(text)
    except ValueError:
        try:
            value = float(text)
        except ValueError:
            return None
        return int(value) if math.isfinite(value) else None


@lru_cache(maxsize=8)
def _load_recorded(path_text, mtime_ns):
    """
    Sum one recorder CSV per sample time. Only samples where every microVM
    reported count (the same rule as plot_results.py). Cached per file version.
    """
    by_epoch = defaultdict(list)
    with open(path_text, newline="", encoding="utf-8") as handle:
        for row in csv.DictReader(handle):
            epoch = _int(row.get("epoch_s"))
            if epoch is not None:
                by_epoch[epoch].append(row)
    if not by_epoch:
        return None
    vm_count = max(len(rows) for rows in by_epoch.values())
    start = min(by_epoch)
    # Kill counters, per microVM, over every row. Both counters run from boot, and the recordings start at boot.
    oom_counter, oom_serial, killed = defaultdict(int), defaultdict(int), defaultdict(int)
    samples = []
    allocated = None
    for epoch in sorted(by_epoch):
        rows = by_epoch[epoch]
        for row in rows:
            vm = row.get("vm_id", "")
            oom_counter[vm] = max(oom_counter[vm], _int(row.get("oom_kill_total")) or 0)
            oom_serial[vm] = max(oom_serial[vm], _int(row.get("serial_oom_kills")) or 0)
            killed[vm] = max(killed[vm], _int(row.get("killed_steps")) or 0)
        if len(rows) != vm_count:
            continue
        if allocated is None:
            allocated = sum(_int(r.get("allocated_mib")) or 0 for r in rows)
        samples.append(
            {
                "seconds": epoch - start,
                "rss": sum(_int(r.get("fc_rss_mib")) or 0 for r in rows),
                "balloon": sum(_int(r.get("balloon_actual_mib")) or 0 for r in rows),
            }
        )
    if not samples:
        return None
    vms = set(oom_counter)
    rss = [s["rss"] for s in samples]
    return {
        "samples": len(samples),
        "seconds": samples[-1]["seconds"],
        "minutes": round(samples[-1]["seconds"] / 60, 1),
        "vm_count": vm_count,
        "allocated_mib": allocated or 0,
        "mean_rss_mib": sum(rss) / len(rss),
        "peak_rss_mib": max(rss),
        "last_rss_mib": rss[-1],
        "mean_balloon_mib": sum(s["balloon"] for s in samples) / len(samples),
        # The larger of the guest's oom_kill counter and its serial log's count, per microVM, summed.
        "oom_kills": sum(max(oom_counter[vm], oom_serial[vm]) for vm in vms),
        "killed_steps": sum(killed.values()),
        "series": [(round(s["seconds"] / 60, 3), s["rss"], s["balloon"]) for s in samples],
    }


def recorded_run(file_name):
    """Summary and per-sample sums of one committed recorder CSV, or None when it is missing."""
    path = DATA_DIR / file_name
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None
    try:
        return _load_recorded(str(path), mtime)
    except (OSError, UnicodeDecodeError, csv.Error):
        return None


def recorded_context():
    """Runs A and B for the page: headline numbers, the verdict sentence and two chart specs."""
    runs = {}
    for key, file_name, label in RECORDED_RUNS:
        run = recorded_run(file_name)
        if run is not None:
            runs[key] = dict(run, label=label, file=f"docs/validation/firecracker/{file_name}")
    if len(runs) != len(RECORDED_RUNS):
        return {"available": False}
    a, b = runs["a"], runs["b"]
    mean_change = _change_pct(b["mean_rss_mib"], a["mean_rss_mib"])
    peak_change = _change_pct(b["peak_rss_mib"], a["peak_rss_mib"])
    verdict = "Failure under the rule written before the run."
    if mean_change is not None:
        direction = "more" if mean_change >= 0 else "less"
        verdict = (
            "Failure under the rule written before the run: "
            f"MemoryOS used {abs(mean_change):.1f}% {direction} host memory on average."
        )
    rows = [
        {"label": "Host memory backing the 4 microVMs, mean (summed Firecracker RSS)",
         "a": _mib_text(a["mean_rss_mib"]), "b": _mib_text(b["mean_rss_mib"]), "change": _signed_pct_text(mean_change)},
        {"label": "Same, peak", "a": _mib_text(a["peak_rss_mib"]), "b": _mib_text(b["peak_rss_mib"]),
         "change": _signed_pct_text(peak_change)},
        {"label": "Memory held by the balloons, mean", "a": _mib_text(a["mean_balloon_mib"]),
         "b": _mib_text(b["mean_balloon_mib"]), "change": ""},
        {"label": "Guest OOM kills (oom_kill counter and serial log)", "a": a["oom_kills"], "b": b["oom_kills"],
         "change": ""},
        {"label": "Workload steps killed", "a": a["killed_steps"], "b": b["killed_steps"], "change": ""},
        {"label": "Samples (about every 5 seconds)", "a": f"{a['samples']} over {a['minutes']} min",
         "b": f"{b['samples']} over {b['minutes']} min", "change": ""},
    ]
    return {
        "available": True,
        "a": a,
        "b": b,
        "mean_change_pct": mean_change,
        "allocated_text": _mib_text(a["allocated_mib"]),
        "verdict": verdict,
        "rows": rows,
        "specs": _recorded_specs(a, b),
    }


def _recorded_specs(a, b):
    x = {"field": "minute", "type": "quantitative", "title": "Minutes since the microVMs booted"}
    rss_rows = [
        {"minute": minute, "run": run["label"], "mib": rss}
        for run in (a, b)
        for minute, rss, _balloon in run["series"]
    ]
    balloon_rows = [{"minute": minute, "mib": balloon} for minute, _rss, balloon in b["series"]]
    rss = {
        "$schema": VEGA_SCHEMA,
        "height": 260,
        "data": {"values": rss_rows},
        "mark": {"type": "line", "interpolate": "monotone", "point": {"size": 30, "opacity": 0}},
        "encoding": {
            "x": x,
            "y": {"field": "mib", "type": "quantitative", "title": "Summed Firecracker RSS (MiB)"},
            "color": {"field": "run", "type": "nominal", "title": "Run",
                      "scale": {"domain": [a["label"], b["label"]], "range": [STATIC_COLOR, MANAGED_COLOR]}},
            "tooltip": [
                {"field": "run", "title": "Run"},
                {"field": "minute", "title": "Minute", "format": ".1f"},
                {"field": "mib", "title": "Summed RSS (MiB)", "format": ",.0f"},
            ],
        },
    }
    balloons = {
        "$schema": VEGA_SCHEMA,
        "height": 260,
        "data": {"values": balloon_rows},
        "mark": {"type": "line", "interpolate": "step-after", "color": BALLOON_COLOR,
                 "point": {"size": 30, "opacity": 0, "color": BALLOON_COLOR}},
        "encoding": {
            "x": x,
            "y": {"field": "mib", "type": "quantitative", "title": "Held by balloons in Run B (MiB)"},
            "tooltip": [
                {"field": "minute", "title": "Minute", "format": ".1f"},
                {"field": "mib", "title": "Held by balloons (MiB)", "format": ",.0f"},
            ],
        },
    }
    return {"rss": rss, "balloons": balloons}


# ---------------------------------------------------------------------------
# Run results: the stored analysis of a lettered run, once it is committed
# ---------------------------------------------------------------------------


@lru_cache(maxsize=8)
def _load_json(path_text, mtime_ns):
    return json.loads(Path(path_text).read_text(encoding="utf-8"))


def _stored_count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) else "not recorded"


def run_dir(letter):
    return RUNS_DIR / f"run-{letter}"


def has_stored_results(letter):
    return (run_dir(letter) / "results.json").is_file()


def _invalid_meaning(ratio, managed_phase1):
    """One sentence on what an INVALID verdict means for this run, from the stored numbers only."""
    if _finite(ratio) and round(abs(ratio - 1), 9) > PHASE1_MATCH_LIMIT:
        balloon = managed_phase1.get("balloon_actual") if isinstance(managed_phase1.get("balloon_actual"), dict) else {}
        when = "with every balloon empty" if balloon.get("peak") == 0 else "before go-live"
        gap = f"{abs(ratio - 1) * 100:.1f}%"
        if ratio < 1:
            return (
                "INVALID here means the two groups were not matched before MemoryOS did anything (in Phase 1, "
                f"{when}, the MemoryOS group's host memory was {gap} below the static group's), "
                "so this run cannot say whether MemoryOS saved memory, and the Phase 2 reduction below does not "
                "count as a saving."
            )
        # The mirrored case: the MemoryOS group was the heavier one before MemoryOS did anything.
        return (
            "INVALID here means the two groups were not matched before MemoryOS did anything (in Phase 1, "
            f"{when}, the MemoryOS group was the heavier one: its host memory was {gap} above the static group's), "
            "so this run cannot say whether MemoryOS saved memory. Starting heavier does not mean the Phase 2 "
            "reduction below understates a saving, because the gap between unmatched groups can change on its own; "
            "that reduction does not count as a saving either way."
        )
    return (
        "INVALID here means the run failed a validity check in the rule written before it (see the stored "
        "reasons), so it cannot say whether MemoryOS saved memory."
    )


def run_results_context(letter):
    """
    A lettered run's stored verdict and numbers, as analyze_paired_run.py wrote them to
    run-<letter>/results.json. "present" is False while that file is not there.
    """
    label = f"Run {letter.upper()}"
    doc_path = f"docs/validation/firecracker/run-{letter}/"
    anchor = RESULTS_DOC_ANCHORS.get(letter)
    base = {
        "letter": letter,
        "label": label,
        "doc_path": doc_path,
        "writeup_url": doc_url(RESULTS_DOC_PATH) + (f"#{anchor}" if anchor else ""),
        "writeup_path": RESULTS_DOC_PATH,
        # Runs C and D were also combined; the page points from either one to that section.
        "in_crossover": letter in CROSSOVER_LETTERS,
        # Run E is judged by the rule written before it; the page points from its own result to that card.
        "has_ef_verdict": letter == RUN_E_LETTER,
    }
    path = run_dir(letter) / "results.json"
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return dict(base, present=False)
    try:
        data = _load_json(str(path), mtime)
    except (OSError, UnicodeDecodeError, ValueError):
        return dict(base, present=True, error="results.json is there but could not be read as JSON.")
    if not isinstance(data, dict):
        return dict(base, present=True, error="results.json does not hold the analysis script's output.")
    verdict = data.get("verdict") if isinstance(data.get("verdict"), dict) else {}
    groups = data.get("groups") if isinstance(data.get("groups"), dict) else {}
    inputs = data.get("inputs") if isinstance(data.get("inputs"), dict) else {}

    def phase(group, name):
        value = (groups.get(group) or {}).get(name) if isinstance(groups.get(group), dict) else None
        return value if isinstance(value, dict) else {}

    reduction = verdict.get("reduction")
    ratio = verdict.get("phase1_ratio")
    name = verdict.get("verdict") if isinstance(verdict.get("verdict"), str) else "not recorded"
    reasons = verdict.get("reasons") if isinstance(verdict.get("reasons"), list) else []
    kills = []
    for key, group_label in (("S", "Static group"), ("M", "MemoryOS group")):
        for phase_key, phase_label in (("phase1", "Phase 1"), ("phase2", "Phase 2")):
            stored = phase(key, phase_key)
            kills.append(
                {"group": group_label, "phase": phase_label, "oom_kills": _stored_count(stored.get("oom_kills")),
                 "killed_steps": _stored_count(stored.get("killed_steps"))}
            )
    # Work in Phase 2, from groups.<S|M>.phase2.work (stored by analyze_paired_run.py from the serial logs).
    s_work, m_work = _dict(phase("S", "phase2").get("work")), _dict(phase("M", "phase2").get("work"))
    s_progress, m_progress = s_work.get("schedule_progress_s"), m_work.get("schedule_progress_s")
    work_text = None
    if _finite(s_progress) and _finite(m_progress) and s_progress > 0:
        work_text = (
            f"{m_progress / s_progress:.1%} of the static group's schedule progress "
            f"({_num_text(m_progress)} s against {_num_text(s_progress)} s)"
        )
    chart_url = None
    if (run_dir(letter) / "paired-run.png").is_file():
        # Every lettered run's chart is served by run_chart at /fleet/lab/run-<letter>/paired-run.png.
        chart_url = reverse("fleet:lab:run_chart", args=[letter])
    summary_url = doc_url(doc_path + "summary.md") if (run_dir(letter) / "summary.md").is_file() else None
    return dict(
        base,
        present=True,
        error=None,
        verdict=name,
        badge=RUN_BADGES.get(name, ""),
        meaning=_invalid_meaning(ratio, phase("M", "phase1")) if name == "INVALID" else None,
        reasons=[str(reason) for reason in reasons],
        reduction=reduction if _finite(reduction) else None,
        reduction_text=f"{reduction:.1%}" if _finite(reduction) else "not recorded",
        phase1_ratio=ratio if _finite(ratio) else None,
        phase1_diff_text=_signed_pct_text((ratio - 1) * 100) if _finite(ratio) else "not recorded",
        work_text=work_text,
        kills=kills,
        live_start_utc=inputs.get("live_start_utc"),
        live_minutes=inputs.get("live_minutes"),
        chart_url=chart_url,
        chart_is_served=chart_url is not None,
        summary_url=summary_url,
        summary_path=doc_path + "summary.md",
    )


def run_chart(request, letter):
    """GET /fleet/lab/run-<letter>/paired-run.png: a lettered run's chart, the only file name this view serves."""
    if len(letter) != 1 or not ("a" <= letter <= "z"):
        raise Http404("No such run.")
    path = run_dir(letter) / "paired-run.png"
    if not path.is_file():
        raise Http404(f"There is no Run {letter.upper()} chart yet.")
    response = FileResponse(path.open("rb"), content_type="image/png")
    response["Cache-Control"] = "private, max-age=60"
    return response


def run_c_chart(request):
    """GET /fleet/lab/run-c/paired-run.png: kept for existing links; same as run_chart(request, "c")."""
    return run_chart(request, "c")


# ---------------------------------------------------------------------------
# Runs C and D combined: the stored crossover verdict and what the checks of it found
# ---------------------------------------------------------------------------


def _num_text(value):
    """A stored number as plain text: whole numbers without a decimal point, with thousands separators."""
    return f"{int(value):,}" if float(value).is_integer() else f"{value:,g}"


def _span_text(pair, scale=1, unit="%"):
    """'7 to 19%' from [7, 19]; `scale` turns stored fractions into percentages."""
    low, high = (round(value * scale, 1) for value in pair)
    return f"{_num_text(low)} to {_num_text(high)}{unit}"


def _and_text(values):
    values = [_num_text(value) for value in values]
    return values[0] if len(values) == 1 else ", ".join(values[:-1]) + " and " + values[-1]


def _is_pair(value):
    return isinstance(value, (list, tuple)) and len(value) == 2 and all(_finite(v) for v in value)


def _is_steps(value):
    return isinstance(value, dict) and all(
        isinstance(value.get(run), dict) and all(_finite(value[run].get(group)) for group in ("managed", "static"))
        for run in ("run_c", "run_d")
    )


# The fields of independent-checks.json that the combined verdict is never shown without.
CHECK_FIELDS = {
    "work_steps_ratio": _finite,
    "work_steps": _is_steps,
    "mib_filled_ratio_range": _is_pair,
    "stall_vm_minutes_managed": _finite,
    "stall_vm_minutes_static": _finite,
    "equal_work_saving_estimate_pct": _is_pair,
    "placebo_phase1_reduction_pct": _finite,
    "min_guest_available_mib": lambda v: isinstance(v, list) and bool(v) and all(_finite(x) for x in v),
    "vm_minutes_below_128_mib": _finite,
    "vm_minutes_below_50_mib": _finite,
    "static_min_available_mib": _finite,
    "squeeze_guard_bug": lambda v: isinstance(v, bool),
    "summary": lambda v: isinstance(v, str) and bool(v.strip()),
}

CROSSOVER_VALIDITY = (
    ("a_static_groups_unbroken", "static groups unbroken in Phase 2"),
    ("b_phase1_follows_slots", "Phase 1 mismatch follows the slots"),
    ("c_phase2_complete", "Phase 2 complete in both runs"),
)

COUNT_WORDS = {1: "one", 2: "two", 3: "three", 4: "four"}


def _read_crossover_file(name):
    """(data, reason): one file in CROSSOVER_DIR read as a JSON object, or None and a plain reason."""
    path = CROSSOVER_DIR / name
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return None, f"{CROSSOVER_DOC_PATH}{name} is not on this server"
    try:
        data = _load_json(str(path), mtime)
    except (OSError, UnicodeDecodeError, ValueError):
        return None, f"{CROSSOVER_DOC_PATH}{name} could not be read as JSON"
    if not isinstance(data, dict):
        return None, f"{CROSSOVER_DOC_PATH}{name} does not hold the expected fields"
    return data, None


def _dict(value):
    return value if isinstance(value, dict) else {}


def _run_alone(label, run):
    """One run's own stored verdict, as combine_crossover.py copied it into crossover/results.json."""
    ratio, reduction = run.get("own_phase1_ratio"), run.get("own_reduction")
    return {
        "label": label,
        "verdict": run.get("own_verdict") if isinstance(run.get("own_verdict"), str) else "not recorded",
        "phase1_ratio_text": f"{ratio:.3f}" if _finite(ratio) else "not recorded",
        "reduction_text": f"{reduction:.1%}" if _finite(reduction) else "not recorded",
    }


def _managed_kills(runs):
    """(oom kills, killed steps) summed over both runs' MemoryOS groups in Phase 2, or None when not stored."""
    totals = [0, 0]
    for key in ("C", "D"):
        kills = _dict(_dict(_dict(runs.get(key)).get("phase2_kills")).get("managed"))
        for index, name in enumerate(("oom_kills", "killed_steps")):
            value = kills.get(name)
            if not isinstance(value, int) or isinstance(value, bool):
                return None
            totals[index] += value
    return tuple(totals)


def _crossover_caveats(checks, runs, ratios):
    """What the independent checks found, as (title, text) items, in the order the page lists them."""
    steps = checks["work_steps"]
    c, d = steps["run_c"], steps["run_d"]
    work = (
        f"The managed guests finished about {round(checks['work_steps_ratio'] * 100)}% of the static guests' "
        f"workload steps ({_num_text(d['managed'])} against {_num_text(d['static'])} in Run D, "
        f"{_num_text(c['managed'])} against {_num_text(c['static'])} in Run C) and filled "
        f"{_span_text(checks['mib_filled_ratio_range'], scale=100)} as much memory. They were stalled for minutes "
        f"at a time ({_num_text(checks['stall_vm_minutes_managed'])} VM-minutes of silence against "
        f"{_num_text(checks['stall_vm_minutes_static'])} for the static guests)"
    )
    within = checks.get("stall_starts_within_minutes_of_balloon_move")
    if _finite(within):
        work += f", each long stall starting within about {_num_text(within)} minutes of that VM's balloon moving"
    work += "."
    if checks.get("run_d_managed_started_ahead") is True:
        work += (
            " In Run D the managed guests started ahead on the faster slots and still ended far behind, so the "
            "slowdown follows the balloon."
        )
    refault = checks.get("refault_cost_mib_per_s_range")
    if _is_pair(refault):
        work += (
            " Likely mechanism: memory the balloon returned must be faulted in again, which costs about "
            f"{_span_text(refault, unit=' MiB per second')} in these nested guests."
        )

    equal_span = _span_text(checks["equal_work_saving_estimate_pct"])
    estimates = _dict(checks.get("equal_work_estimates"))
    post_hoc, per_pair = estimates.get("post_hoc_adjustments_pct"), estimates.get("per_pair_extrapolation_pct")
    if _finite(post_hoc) and _is_pair(per_pair):
        bound = ", an upper bound" if estimates.get("post_hoc_adjustments_is_upper_bound") is True else ""
        equal = (
            f"Two adjustments made after the runs give about {_num_text(post_hoc)}%{bound}; a per-pair "
            f"extrapolation to equal work gives {_span_text(per_pair)}. Both are estimates, not a measurement."
        )
    else:
        equal = "This is an estimate, not a measurement; the write-up gives the methods."

    p_c, p_d = ratios.get("p_C"), ratios.get("p_D")
    placebo = (
        f"The same formula on Phase 1, with no balloon at all, gives a {_num_text(checks['placebo_phase1_reduction_pct'])}% "
        "apparent saving, because the slot effect differed between the two boots"
    )
    if _finite(p_c) and _finite(p_d):
        placebo += f" (Phase 1 ratios {p_c:.3f} in Run C and {p_d:.3f} in Run D)"
    placebo += ". So part of the combined figure can come from the slots, not from MemoryOS."

    lows = checks["min_guest_available_mib"]
    kills = _managed_kills(runs)
    if kills == (0, 0):
        safety = "No guest OOM kill or killed workload step in either run, but "
    elif kills is None:
        safety = "Kills in the MemoryOS groups are not stored here. "
    else:
        safety = (
            f"The MemoryOS groups had {kills[0]} guest OOM kill{'s' if kills[0] != 1 else ''} and {kills[1]} "
            f"killed step{'s' if kills[1] != 1 else ''} in Phase 2, and "
        )
    count = COUNT_WORDS.get(len(lows), str(len(lows)))
    safety += (
        f"{count} managed guest{'s' if len(lows) != 1 else ''} reached {_and_text(lows)} MiB available. Managed "
        f"guests spent {_num_text(checks['vm_minutes_below_128_mib'])} VM-minutes below 128 MiB available and "
        f"{_num_text(checks['vm_minutes_below_50_mib'])} below 50 MiB; their static twins never went below "
        f"{_num_text(checks['static_min_available_mib'])} MiB."
    )
    if checks.get("controller_gave_back_seconds_before_bottom") is True:
        safety += " The controller gave memory back only seconds before the bottom."
    host_lows = [
        _dict(runs.get(key)).get("host_min_available_mib_phase2")
        for key in ("C", "D")
        if _finite(_dict(runs.get(key)).get("host_min_available_mib_phase2"))
    ]
    if host_lows:
        safety += f" The Linux VM never had less than {_num_text(min(host_lows))} MiB available"
        safety += ", so the host did not need the squeeze." if checks.get("host_needed_squeeze") is False else "."

    return [
        {"title": "Less work, not the same work.", "text": work},
        {"title": f"At equal work the saving is an estimated {equal_span}.", "text": equal},
        {"title": "The crossover leaks.", "text": placebo},
        {"title": "Safety near misses.", "text": safety},
    ]


def _squeeze_guard_bug(checks):
    """The squeeze guard finding as one sentence and its fix, or None when the checks found no such bug."""
    if checks.get("squeeze_guard_bug") is not True:
        return None
    guard = _dict(checks.get("squeeze_guard"))
    finding = guard.get("finding") if isinstance(guard.get("finding"), str) else (
        "The checks found that the Console's squeeze guard cannot fire on real Firecracker hosts."
    )
    fix = guard.get("fix") if isinstance(guard.get("fix"), str) else None
    note = guard.get("fixed_note") if isinstance(guard.get("fixed_note"), str) else None
    return {"finding": finding, "fix": fix, "fixed": guard.get("fixed") is True, "fixed_note": note}


def crossover_context():
    """
    Runs C and D combined, for the page: the stored verdict from crossover/results.json with what the
    independent checks found (crossover/independent-checks.json) beside it. "available" is False, with a
    reason, when either file is missing, unreadable or lacks a caveat field, so the verdict is never
    shown on its own.
    """
    writeup_url = doc_url(RESULTS_DOC_PATH) + f"#{CROSSOVER_DOC_ANCHOR}"
    base = {
        "writeup_url": writeup_url,
        "writeup_path": RESULTS_DOC_PATH,
        "doc_path": CROSSOVER_DOC_PATH,
        "data_url": doc_url(CROSSOVER_DOC_PATH),
        "results_url": doc_url(CROSSOVER_DOC_PATH + "results.json"),
        "checks_url": doc_url(CROSSOVER_DOC_PATH + "independent-checks.json"),
        "run_d_url": doc_url("docs/validation/firecracker/run-d/"),
    }
    results, reason = _read_crossover_file("results.json")
    checks, checks_reason = _read_crossover_file("independent-checks.json")
    reasons = [text for text in (reason, checks_reason) if text]
    if not reasons:
        missing = [name for name, ok in CHECK_FIELDS.items() if not ok(checks.get(name))]
        if missing:
            reasons.append(f"{CROSSOVER_DOC_PATH}independent-checks.json lacks {', '.join(missing)}")
    if not reasons:
        verdict, ratios = _dict(results.get("verdict")), _dict(results.get("ratios"))
        numbers = (verdict.get("combined_reduction"), verdict.get("combined_ratio"), ratios.get("r_C"), ratios.get("r_D"))
        if not isinstance(verdict.get("verdict"), str) or not all(_finite(n) for n in numbers):
            reasons.append(f"{CROSSOVER_DOC_PATH}results.json does not hold the combined verdict and ratios")
    if reasons:
        return dict(base, available=False, reason="; ".join(reasons))

    reduction, combined, r_c, r_d = numbers
    runs = _dict(results.get("runs"))
    validity = _dict(verdict.get("validity"))
    validity_text = "; ".join(
        f"{label}: {'passed' if validity.get(key) is True else 'failed' if validity.get(key) is False else 'not recorded'}"
        for key, label in CROSSOVER_VALIDITY
    )
    p_c, p_d = ratios.get("p_C"), ratios.get("p_D")
    mirrored = _finite(p_c) and _finite(p_d) and (p_c - 1) * (p_d - 1) < 0
    stored_reasons = verdict.get("reasons") if isinstance(verdict.get("reasons"), list) else []
    supported = checks.get("still_supported") if isinstance(checks.get("still_supported"), list) else []
    return dict(
        base,
        available=True,
        reason=None,
        summary=checks["summary"].strip(),
        verdict=verdict["verdict"],
        valid=verdict.get("valid") is True,
        validity_text=validity_text,
        reasons=[str(text) for text in stored_reasons],
        reduction=reduction,
        reduction_text=f"{reduction:.1%}",
        ratio_text=f"R = sqrt({r_c:.4f} x {r_d:.4f}) = {combined:.3f}",
        work_text=f"about {round(checks['work_steps_ratio'] * 100)}%",
        equal_work_text=_span_text(checks["equal_work_saving_estimate_pct"]),
        placebo_text=f"{_num_text(checks['placebo_phase1_reduction_pct'])}%",
        caveats=_crossover_caveats(checks, runs, ratios),
        bug=_squeeze_guard_bug(checks),
        runs_alone=[_run_alone("Run C", _dict(runs.get("C"))), _run_alone("Run D", _dict(runs.get("D")))],
        mirrored=mirrored,
        still_supported=[item for item in supported if isinstance(item, str)],
    )


# ---------------------------------------------------------------------------
# Run E verdict: the rule written before Run E, applied to Run E alone
# ---------------------------------------------------------------------------

EF_VALIDITY = (
    ("ratios_computable", "R_mem and R_work computable"),
    ("a_static_groups_unbroken", "static group unbroken in Phase 2"),
    ("b_placebo_within_band", "P within 0.90 to 1.10"),
    ("c_phase2_complete", "Phase 2 samples long enough"),
    ("d_static_progress", "static group made schedule progress"),
)


def run_e_verdict_dir():
    return RUNS_DIR / RUN_E_VERDICT_FOLDER


def _count_text(value, word):
    if not isinstance(value, int) or isinstance(value, bool):
        return f"{word}s not recorded"
    return f"{value} {word}{'s' if value != 1 else ''}"


def _kills_text(kills):
    """'0 guest OOM kills and 0 killed steps' from {"oom_kills", "killed_steps"}."""
    kills = _dict(kills)
    return f"{_count_text(kills.get('oom_kills'), 'guest OOM kill')} and {_count_text(kills.get('killed_steps'), 'killed step')}"


def _pct_text(value):
    return f"{value:.1%}" if _finite(value) else "not recorded"


def _merged_reasons(reasons, labels, name, alone):
    """
    The stored reasons as text. When Run E was given as both runs, combine_crossover.py names it twice
    ("Run E (1)" and "Run E (2)") and can give the same reason for each; those are listed once, under its name.
    """
    texts = [str(reason) for reason in reasons]
    if not alone:
        return texts
    merged = []
    for text in texts:
        for label in sorted({str(v) for v in labels.values() if isinstance(v, str) and v}, key=len, reverse=True):
            text = text.replace(label, name)
        if text not in merged:
            merged.append(text)
    return merged


def run_e_verdict_context():
    """
    Run E judged alone by the rule written before it, as amended before its go-live: the stored output of
    combine_crossover.py --rule ef in run-e-verdict/results.json. "available" is False, with a reason, when the
    file is missing, unreadable or not that script's --rule ef output. The memory reduction is only given when
    R_work is stored too, so the card never shows the memory number without the work number beside it.
    """
    base = {
        "label": "Run E verdict",
        "rule_name": RUN_E_RULE_NAME,
        "doc_path": RUN_E_VERDICT_DOC_PATH,
        "writeup_url": doc_url(RESULTS_DOC_PATH) + f"#{RESULTS_DOC_ANCHORS[RUN_E_LETTER]}",
        "writeup_path": RESULTS_DOC_PATH,
        "results_url": doc_url(RUN_E_VERDICT_DOC_PATH + "results.json"),
        "summary_url": doc_url(RUN_E_VERDICT_DOC_PATH + "summary.md"),
        "run_e_url": doc_url("docs/validation/firecracker/run-e/"),
    }
    path = run_e_verdict_dir() / "results.json"
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        return dict(base, available=False, reason=None)
    try:
        data = _load_json(str(path), mtime)
    except (OSError, UnicodeDecodeError, ValueError):
        return dict(base, available=False, reason=f"{RUN_E_VERDICT_DOC_PATH}results.json could not be read as JSON")
    verdict = _dict(_dict(data).get("verdict"))
    if _dict(data).get("rule_name") != "ef" or not isinstance(verdict.get("verdict"), str):
        return dict(
            base, available=False,
            reason=f"{RUN_E_VERDICT_DOC_PATH}results.json does not hold a verdict under the rule written before Run E",
        )

    name = verdict["verdict"]
    reduction, r_mem, r_work, placebo = (verdict.get(key) for key in ("reduction", "R_mem", "R_work", "P"))
    inputs, labels, along, runs = (_dict(data.get(key)) for key in ("inputs", "labels", "alongside", "runs"))
    run_e = _dict(runs.get("E"))
    run_name = run_e.get("run_name") if isinstance(run_e.get("run_name"), str) else "Run E"
    # Run E given as both runs (the amendment): R_mem = r_E, R_work = w_E and P = p_E.
    alone = isinstance(inputs.get("run_e"), str) and inputs.get("run_e") == inputs.get("run_f")
    keys = ("E",) if alone else ("E", "F")

    # Work: R_work as a share of the static group's schedule progress, with the other work numbers beside it.
    work_shown = _finite(r_work)
    work_notes = []
    for key, label in (("steps_ratio", "steps finished"), ("mib_filled_ratio", "memory filled")):
        value = _dict(along.get(key)).get("combined")
        if _finite(value):
            work_notes.append(f"{label} {value:.1%}")
    stalls = _dict(_dict(along.get("stall_s_phase2")).get("E"))
    if _finite(stalls.get("managed")) and _finite(stalls.get("static")):
        work_notes.append(
            f"stalled {_num_text(round(stalls['managed']))} s against {_num_text(round(stalls['static']))} s "
            "for the static group"
        )

    # Safety: kills, the lowest managed MemAvailable and the Linux VM's lowest MemAvailable in Phase 2.
    every_kill = _dict(along.get("kills_phase2"))

    def kills_text(group):
        texts = [_kills_text(_dict(every_kill.get(key)).get(group)) for key in keys]
        if alone:
            return texts[0]
        return "; ".join(f"{labels.get(key) or 'Run ' + key}: {text}" for key, text in zip(keys, texts))

    lows = [
        _dict(_dict(along.get("lowest_managed_available_mib_phase2")).get(key)) for key in keys
    ]
    found = [(low["mib"], str(low.get("vm") or "")) for low in lows if _finite(low.get("mib"))]
    lowest_mib, lowest_vm = min(found) if found else (None, "")
    without = sorted({str(vm) for low in lows for vm in (low.get("vms_without_reading") or [])})
    hosts = [_dict(runs.get(key)).get("host_min_available_mib_phase2") for key in keys]
    host_low = min(hosts) if hosts and all(_finite(h) for h in hosts) else None
    live_minutes = run_e.get("live_minutes")

    validity = _dict(verdict.get("validity"))
    validity_text = "; ".join(
        f"{label}: {'passed' if validity.get(key) is True else 'failed' if validity.get(key) is False else 'not checked'}"
        for key, label in EF_VALIDITY
    )
    amendment = _dict(data.get("amendment"))
    stored_reasons = verdict.get("reasons") if isinstance(verdict.get("reasons"), list) else []
    return dict(
        base,
        available=True,
        reason=None,
        verdict=name,
        badge=RUN_BADGES.get(name, ""),
        invalid=name == "INVALID",
        alone=alone,
        reasons=_merged_reasons(stored_reasons, labels, run_name, alone),
        validity_text=validity_text,
        # The memory number is given only with the work number; without R_work it is withheld here.
        reduction_shown=_finite(reduction) and work_shown,
        reduction_text=_pct_text(reduction) if work_shown else "not shown here",
        r_mem_text=f"R_mem = {r_mem:.4f}" if _finite(r_mem) else "R_mem not computed",
        work_shown=work_shown,
        work_text=_pct_text(r_work) if work_shown else "not computed",
        r_work_text=f"R_work = {r_work:.4f}" if work_shown else "R_work could not be computed",
        work_notes=work_notes,
        placebo_text=f"{placebo:.4f}" if _finite(placebo) else "not computed",
        managed_kills_text=kills_text("managed"),
        static_kills_text=kills_text("static"),
        lowest_text=(f"{_num_text(round(lowest_mib))} MiB" if lowest_mib is not None else "not recorded"),
        lowest_vm=lowest_vm,
        lowest_missing=without,
        host_low_text=f"{_num_text(round(host_low))} MiB" if host_low is not None else "not recorded",
        live_minutes=_num_text(live_minutes) if _finite(live_minutes) else None,
        amendment=amendment.get("note") if isinstance(amendment.get("note"), str) and amendment["note"].strip() else None,
        amendment_minutes=(
            _num_text(amendment["min_phase2_minutes"]) if _finite(amendment.get("min_phase2_minutes")) else None
        ),
        warnings=[] if alone or not isinstance(data.get("warnings"), list) else [
            w for w in data["warnings"] if isinstance(w, str)
        ],
        managed_floor=EF_MANAGED_FLOOR_MIB,
        host_floor=EF_HOST_FLOOR_MIB,
    )


# ---------------------------------------------------------------------------
# Page and JSON endpoint
# ---------------------------------------------------------------------------


def _requested_names(request, default):
    """(static, managed) from ?static= and ?managed=; a name left out comes from `default`, a callable."""
    static_name = (request.GET.get("static") or "").strip()
    managed_name = (request.GET.get("managed") or "").strip()
    if not static_name or not managed_name:
        default_static, default_managed = default()
        static_name, managed_name = static_name or default_static, managed_name or default_managed
    return static_name, managed_name


def _page_url(static_name, managed_name):
    return reverse("fleet:lab:page") + "?" + urlencode({"static": static_name, "managed": managed_name})


@require_GET
def lab_page(request):
    """GET /fleet/lab/: live paired run, Runs A and B as recorded, the chosen run's stored result, Runs C and D combined."""
    workspace = get_current_workspace(request)
    hosts = _agent_hosts(workspace)
    pairs = lab_pairs(hosts)
    static_name, managed_name = _requested_names(request, lambda: default_pair(pairs))
    live_tick, tick_note = parse_live_tick(request.GET.get("live_tick"))
    agent_hosts = [name for _pk, name in hosts]
    runs = [
        dict(
            pair,
            url=_page_url(pair["static"], pair["managed"]),
            active=(pair["static"], pair["managed"]) == (static_name, managed_name),
            has_results=has_stored_results(pair["letter"]),
        )
        for pair in pairs
    ]
    # A pair with no samples (a run that was planned and cancelled) is left off the tabs unless it is open.
    runs = [run for run in runs if run["has_samples"] or run["active"]]
    letter = run_letter(static_name, managed_name)
    live = live_error = live_url = None
    try:
        static_host, managed_host = find_lab_hosts(workspace, static_name, managed_name)
    except LabError as exc:
        live_error = exc.message
    else:
        live = live_payload(static_host, managed_host, live_tick)
        if tick_note:
            live["notes"].insert(0, tick_note)
        query = {"static": static_host.name, "managed": managed_host.name}
        if live_tick is not None:
            query["live_tick"] = live_tick
        live_url = reverse("fleet_api:lab_live") + "?" + urlencode(query)
        live["static_url"] = static_host.get_absolute_url()
        live["managed_url"] = managed_host.get_absolute_url()
        # When neither agent has reported for a day the "live" data is a recording, and the page says so.
        last_seen = [h.last_seen_at for h in (static_host, managed_host) if h.last_seen_at is not None]
        newest = max(last_seen) if last_seen else None
        live["recorded"] = newest is None or newest < timezone.now() - LIVE_AFTER
        live["last_report_at"] = newest
    context = {
        "live": live,
        "live_error": live_error,
        "live_url": live_url,
        "live_specs": live_chart_specs() if live else None,
        "refresh_seconds": REFRESH_SECONDS,
        "static_name": static_name,
        "managed_name": managed_name,
        "live_tick": live_tick,
        "agent_hosts": agent_hosts,
        "runs": runs,
        "run_label": f"Run {letter.upper()}" if letter else None,
        # Other runs whose stored result can be opened from this one's results section.
        "other_results": [run for run in runs if run["has_results"] and run["letter"] != letter],
        "defaults": {"static": DEFAULT_STATIC_HOST, "managed": DEFAULT_MANAGED_HOST},
        "recorded": recorded_context(),
        "result": run_results_context(letter) if letter else None,
        "crossover": crossover_context(),
        # Only when Run E is the chosen run: its verdict under the rule written before it.
        "run_e": run_e_verdict_context() if letter == RUN_E_LETTER else None,
        # Run E's stored verdict can be opened from any workspace, lab hosts or not.
        "run_e_url": _page_url(f"fc-{RUN_E_LETTER}-static", f"fc-{RUN_E_LETTER}-managed"),
        "docs": {
            "guide_path": LAB_GUIDE_PATH,
            "guide_url": doc_url(LAB_GUIDE_PATH),
            "results_path": RESULTS_DOC_PATH,
            "results_url": doc_url(RESULTS_DOC_PATH),
        },
    }
    return render(request, "fleet/lab.html", context)


@require_GET
@api_login_required
def lab_live_api(request):
    """
    GET /api/v1/lab/live/?static=<host>&managed=<host>[&live_tick=<tick>]: the live
    comparison as JSON, for hosts in the signed-in user's current workspace only. Without
    host names it shows the same pair the page opens on; without a tick, go-live is read
    from the managed host's certification time, as on the page.
    """
    workspace = get_current_workspace(request)
    static_name, managed_name = _requested_names(request, lambda: default_pair(lab_pairs(_agent_hosts(workspace))))
    live_tick, tick_note = parse_live_tick(request.GET.get("live_tick"))
    if tick_note:
        return json_error(400, "invalid_live_tick", tick_note)
    try:
        static_host, managed_host = find_lab_hosts(workspace, static_name, managed_name)
    except LabError as exc:
        return json_error(exc.status, exc.code, exc.message)
    return JsonResponse(live_payload(static_host, managed_host, live_tick))
