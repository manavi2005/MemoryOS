"""
The public "Why MemoryOS" page at /why/: the problem in buyer terms, what MemoryOS does, the density picture,
the evidence with its level next to each number, scale, platforms, and what is next or still unproven.

Every number here is either a committed result (with the document it comes from) or read from a file at request
time (docs/evaluation/scale.json). Simulated numbers say so, and real-hardware numbers keep their caveats.
"""

import json
import math
from pathlib import Path

from django.conf import settings
from django.contrib.auth.decorators import login_not_required
from django.shortcuts import render
from django.urls import NoReverseMatch, reverse
from django.views.decorators.http import require_safe

from fleet.lab import doc_url

# Written by the scale benchmark; module-level so tests can point it elsewhere.
SCALE_PATH = Path(settings.BASE_DIR) / "docs" / "evaluation" / "scale.json"
SCALE_DOC_PATH = "docs/evaluation/scale.json"
SCALE_WRITEUP_PATH = "docs/evaluation/scale.md"
SCALE_FOCUS_VMS = 50_000
TICK_MS = 10_000  # one control interval

# The density search in docs/evaluation/density.csv (simulated, one seed, 720 ticks, a 64 GiB host).
# The lazily backed static range is a one-off check the briefing reports, not reproduced by code.
DENSITY = {
    "scenario": "AI agent sandboxes",
    "host_gib": 64,
    "risk_budget_pct": 2,
    "static": 23,
    "memoryos": 57,
    "lazy_static_low": 25,
    "lazy_static_high": 29,
}

SOURCES = {
    "e2b": {
        "who": "E2B",
        "when": "2 June 2026",
        "kind": "Incident write-up",
        "url": "https://status.e2b.dev/incidents/01KT4JAXRXFXQF557YYQV8EG5P/write-up",
    },
    "fly": {
        "who": "Fly.io community forum",
        "when": "February 2026",
        "kind": "Customer report",
        "url": (
            "https://community.fly.io/t/"
            "virtio-balloon-overcommit-causing-severe-memory-thrashing-on-8-cpu-8gb-firecracker-vms/27124"
        ),
    },
}

DOCS = {
    "evaluation": "docs/evaluation/README.md",
    "hardware": "docs/validation/firecracker-results.md",
    "cgroup": "docs/validation/cgroup-lab/verdict.md",
    "containers_lab": "validation/container_lab/README.md",
    "adapters": "docs/validation/full-vms.md",
    "roadmap": "docs/roadmap.md",
}


def _optional_url(name, *args):
    """reverse(name), or None while that page does not exist on this server."""
    try:
        return reverse(name, args=args)
    except NoReverseMatch:
        return None


# ---------------------------------------------------------------------------
# docs/evaluation/scale.json
# ---------------------------------------------------------------------------


def _number(value):
    """A finite float from a number, or from a {"median"|"ms"|"value"|"mean": number} dict; else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) if math.isfinite(value) else None
    if isinstance(value, dict):
        for key in ("median", "ms", "value", "mean", "p50"):
            found = _number(value.get(key))
            if found is not None:
                return found
    return None


def _by_size(table):
    """{n_vms: value} from {"50000": 182.0, "1,000": 12, ...}, sorted by size; what does not parse is skipped."""
    sizes = {}
    if not isinstance(table, dict):
        return sizes
    for key, value in table.items():
        try:
            n = int(str(key).replace(",", "").replace("_", "").strip())
        except ValueError:
            continue
        number = _number(value)
        if n > 0 and number is not None:
            sizes[n] = number
    return dict(sorted(sizes.items()))


def _ms_text(ms):
    if ms < 10:
        return f"{ms:.1f} ms"
    return f"{ms:,.0f} ms"


def _rate_text(value):
    return f"{value:,.0f}" if value >= 10 else f"{value:.1f}"


def _plain_text(value):
    """A short line from a string, a number or a flat dict of scalars; None for anything else."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value):
        return f"{value:g}"
    if isinstance(value, dict):
        parts = []
        for key, item in value.items():
            if isinstance(item, (str, int, float)) and not isinstance(item, bool):
                parts.append(f"{str(key).replace('_', ' ')}: {item}")
        return "; ".join(parts) or None
    return None


def _twin_speed_text(value):
    """'1 simulated hour of 1,000 VMs in 4.9 s, about 738x real time' from the benchmark's dict, else plain text."""
    if isinstance(value, dict):
        vms, hours = _number(value.get("vms")), _number(value.get("simulated_hours"))
        wall, times = _number(value.get("wall_seconds")), _number(value.get("times_real_time"))
        if vms and hours and wall and times:
            hours_text = f"{hours:g} simulated hour{'' if hours == 1 else 's'}"
            return f"{hours_text} of {vms:,.0f} VMs in {wall:.1f} s, about {times:,.0f}x real time"
        if times:
            return f"about {times:,.0f}x real time"
    return _plain_text(value)


def scale_context(path=None):
    """
    What the Scale card shows. available is False, with a reason, when the file is missing, unreadable or holds
    no timing the card can show. Keys read: machine, engine_decide_ms {n_vms: ms}, ingest_ms_per_report
    {n_vms: ms}, reports_per_second, twin_speed and notes.
    """
    path = Path(path or SCALE_PATH)
    base = {"doc_path": SCALE_DOC_PATH, "doc_url": doc_url(SCALE_DOC_PATH)}
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return dict(base, available=False, reason="Not measured yet.")
    except (OSError, UnicodeDecodeError):
        return dict(base, available=False, reason=f"{SCALE_DOC_PATH} could not be read.")
    try:
        data = json.loads(text)
    except ValueError:
        return dict(base, available=False, reason=f"{SCALE_DOC_PATH} is not valid JSON.")
    if not isinstance(data, dict):
        return dict(base, available=False, reason=f"{SCALE_DOC_PATH} does not hold the expected fields.")

    decide = _by_size(data.get("engine_decide_ms"))
    env = data.get("environment") if isinstance(data.get("environment"), dict) else {}
    ingest = _by_size(data.get("ingest_ms_per_report"))
    rps_raw = data.get("reports_per_second")
    rps_by_size = _by_size(rps_raw) if isinstance(rps_raw, dict) else {}
    rps = _number(rps_raw) if not rps_by_size else None

    decide_n = SCALE_FOCUS_VMS if SCALE_FOCUS_VMS in decide else (max(decide) if decide else None)
    decide_ms = decide.get(decide_n) if decide_n else None
    if decide_ms is None and rps is None and not rps_by_size and not ingest:
        return dict(base, available=False, reason=f"{SCALE_DOC_PATH} holds no engine or ingest timing yet.")

    # The scale benchmark counts one VM's telemetry for one tick as one report, and says so in
    # reports_per_second_meaning; that sentence is shown under the number when it is there.
    ingest_text = None
    if rps is not None:
        ingest_text = f"{_rate_text(rps)} VM reports/s"
    elif rps_by_size:
        n, value = max(rps_by_size.items())
        ingest_text = f"{_rate_text(value)} VM reports/s"
    meaning = data.get("reports_per_second_meaning")
    ingest_meaning = meaning.strip() if isinstance(meaning, str) and meaning.strip() else (
        "One VM's telemetry for one 10-second tick counts as one report." if ingest_text else None
    )

    notes = data.get("notes")
    if isinstance(notes, list):
        notes = [str(item) for item in notes if isinstance(item, (str, int, float)) and str(item).strip()]
    else:
        notes = [notes.strip()] if isinstance(notes, str) and notes.strip() else []
    write_up = SCALE_WRITEUP_PATH if (path.parent / Path(SCALE_WRITEUP_PATH).name).exists() else None

    return dict(
        base,
        available=True,
        reason=None,
        machine=_plain_text(data.get("machine")),
        decide_n=decide_n,
        decide_n_text=f"{decide_n:,}" if decide_n else None,
        # The timing depends on how many cores the run could use, so the card says when it was one.
        decide_threads=_number(env.get("thread_limit")),
        decide_ms_text=_ms_text(decide_ms) if decide_ms is not None else None,
        decide_share_text=(
            f"{100.0 * decide_ms / TICK_MS:.1f}%" if decide_ms is not None and decide_ms < TICK_MS else None
        ),
        decide_rows=[{"n": f"{n:,}", "ms": _ms_text(ms)} for n, ms in decide.items() if n != decide_n],
        ingest_text=ingest_text,
        ingest_meaning=ingest_meaning,
        ingest_rows=[{"n": f"{n:,}", "ms": _ms_text(ms)} for n, ms in ingest.items()],
        twin_speed=_twin_speed_text(data.get("twin_speed")),
        # The first note is the one that says what these numbers do not show; the rest are in the file.
        note=notes[0] if notes else None,
        more_notes=len(notes) > 1,
        writeup_path=write_up,
        writeup_url=doc_url(write_up) if write_up else None,
    )


# ---------------------------------------------------------------------------
# Beyond Firecracker: a containers host in the signed-in user's workspace, if there is one
# ---------------------------------------------------------------------------


def containers_host(request):
    """The first containers host in the current workspace, or None (signed out, none yet, or no platform field)."""
    if not request.user.is_authenticated:
        return None
    from accounts.workspace import get_current_workspace
    from fleet.models import Host

    if not any(getattr(field, "name", None) == "platform" for field in Host._meta.get_fields()):
        return None
    workspace = get_current_workspace(request)
    return (
        Host.objects.filter(workspace=workspace, platform="containers")
        .defer("controller_state")
        .order_by("name")
        .first()
    )


# ---------------------------------------------------------------------------
# Page
# ---------------------------------------------------------------------------


@login_not_required
@require_safe
def why(request):
    """GET /why/: public. Signed-in users also see links into their own Console."""
    density = dict(DENSITY)
    density.update(
        static_tiles=range(density["static"]),
        lazy_tiles=range(density["lazy_static_high"] - density["static"]),
        memoryos_tiles=range(density["memoryos"]),
        ratio_text=f"{density['memoryos'] / density['static']:.1f}x",
    )
    context = {
        "sources": SOURCES,
        "density": density,
        "scale": scale_context(),
        "containers_host": containers_host(request),
        "advisor_url": _optional_url("fleet:advisor"),
        "lab_url": _optional_url("fleet:lab:page"),
        "docs": {key: {"path": path, "url": doc_url(path)} for key, path in DOCS.items()},
    }
    return render(request, "accounts/why.html", context)
