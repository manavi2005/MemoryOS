"""Pre-registered analysis of the paired Firecracker run (Run C).

Run C boots 8 Firecracker microVMs together in one Linux VM and records them all
in one CSV (written by `launch_microvms.sh watch`). vm-0001 to vm-0004 are the
static group S: their balloons never move. vm-0005 to vm-0008 are the managed
group M: the MemoryOS agent manages their balloons once it goes live. The groups
run the same profiles with the same seeds, in pairs: vm-0001 and vm-0005 (web,
1024 MiB), vm-0002 and vm-0006 (batch, 1024 MiB), vm-0003 and vm-0007
(agent_sandbox, 768 MiB), vm-0004 and vm-0008 (ci_build, 1024 MiB).

Run D is the same experiment with the groups swapped between the microVM slots.
--static-vms and --managed-vms name the groups (comma-separated, four ids each);
the defaults are Run C's. The i-th static VM is paired with the i-th managed VM,
and the pair runs the i-th profile in the list above, so for Run D pass
--static-vms vm-0005,vm-0006,vm-0007,vm-0008 --managed-vms vm-0001,vm-0002,vm-0003,vm-0004.
--run-name names the run in summary.md's heading and is stored in results.json as
inputs.run_name; for Run D pass --run-name 'Run D'. Without it the heading says
Run C and results.json has no run_name, exactly as before the option existed.

Phase 1 runs from the first sample until the managed agent goes live (at least
15 minutes). Both groups are static then, so it checks that they are matched.
Phase 2 is the --live-minutes (default 60) after go-live.

The verdict rule (VERDICT_RULE below) was written before the run and is applied
exactly as written; summary.md quotes it. The script writes results.json (every
number), summary.md (the verdict and the tables) and paired-run.png into --out.

Memory alone can mislead (in Runs C and D the managed guests saved memory partly by
doing less work), so the script also counts the work each guest got done, from the
serial logs: steps finished, MiB filled, schedule progress and stall time, per VM,
per group and per phase (vms.<vm>.<phase>.work and groups.<S|M>.<phase>.work), with
the managed/static ratios in work.ratios_managed_over_static. They are not part of
VERDICT_RULE; summary.md shows them under "Work done".

Usage:
    python validation/firecracker_lab/analyze_paired_run.py --csv run-c.csv \\
        --live-start 2026-12-01T09:10:00Z --serial-dir run-c-serial \\
        --agent-log agent-managed.log --out run-c-results
"""

import argparse
import csv
import json
import logging
import math
import re
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

log = logging.getLogger("analyze_paired_run")

# Run C's groups, the defaults for --static-vms and --managed-vms.
STATIC_VMS = ("vm-0001", "vm-0002", "vm-0003", "vm-0004")
MANAGED_VMS = ("vm-0005", "vm-0006", "vm-0007", "vm-0008")
ALL_VMS = STATIC_VMS + MANAGED_VMS
# The heading's run name when --run-name is not given.
DEFAULT_RUN_NAME = "Run C"
# The i-th static VM and the i-th managed VM run the i-th profile.
PAIR_PROFILES = ("web", "batch", "agent_sandbox", "ci_build")
PHASES = ("phase1", "phase2")

MATCH_TOLERANCE = 0.05
SUCCESS_REDUCTION = 0.15
PARTIAL_REDUCTION = 0.05
HOST_FLOOR_MIB = 256
MIN_PHASE1_MINUTES = 15
MIN_PHASE2_COVERAGE = 0.95
# Ratios are rounded to this many decimal places before they are compared, so a
# reduction of exactly 15% is not lost to floating point (1 - 0.85 is 0.15000000000000002).
DECIMALS = 9
# Work done (not part of the verdict). The guest writes a memoryos-meminfo line every
# MEMINFO_EVERY_S seconds; a gap between two of them longer than STALL_GAP_S is a stall,
# and it counts gap - MEMINFO_EVERY_S seconds (the time after the next line was due).
MEMINFO_EVERY_S = 10
STALL_GAP_S = 45
# The work numbers that get a managed/static ratio, in the order summary.md shows them.
WORK_RATIO_KEYS = ("steps", "memory_steps", "mib_filled", "schedule_progress_s")
WORK_DEFINITIONS = (
    "Steps finished: workload step lines with result=ok whose guest uptime (t=) falls inside the phase.",
    "Memory steps and MiB filled: the finished steps with mib > 0, and the sum of their mib.",
    "Schedule progress: for each VM, the planned end (planned_start + secs) of the last step finished (result=ok) "
    "by the end of the phase minus that by the start of the phase (0 before its first finished step), summed over "
    "the group. It counts the seconds of the planned schedule the guests got through.",
    f"Stall time: the guest writes a memoryos-meminfo line every {MEMINFO_EVERY_S} s. Every gap longer than "
    f"{STALL_GAP_S} s between consecutive lines counts gap - {MEMINFO_EVERY_S} s, the time from "
    f"{MEMINFO_EVERY_S} s after the line before the gap to the line after it; a gap that spans a phase boundary is "
    "split at the boundary.",
    "Ratios are managed over static (M/S), n/a when the static value is 0 or unknown. A group's sums are n/a when "
    "one of its VMs has no serial log (or, for stall time, no meminfo line).",
    "None of these numbers is part of the verdict.",
)

VERDICT_RULE = (
    "reduction = 1 - meanM/meanS over Phase 2 (sample means). VALIDITY first: if in Phase 1 "
    "|meanM/meanS - 1| > 0.05 the groups were not matched and the verdict is INVALID (still report "
    "everything). If any S VM had an OOM kill or killed step in Phase 2, verdict INVALID (the workload "
    "itself broke). Otherwise: SUCCESS if reduction >= 0.15 and M had zero guest OOM kills and zero "
    "killed steps in Phase 2; PARTIAL if reduction >= 0.05 (with or without kills in M) and not "
    "SUCCESS; FAILURE if reduction < 0.05, or if the Linux VM's host_available_mib fell below 256 MiB "
    "at any Phase 2 sample."
)

APPLIED_ORDER = (
    "INVALID if Phase 1 or Phase 2 has no complete sample, because the means cannot be compared.",
    "INVALID if the Phase 1 ratio meanM/meanS is more than 0.05 away from 1.",
    "INVALID if any S VM had a guest OOM kill or a killed workload step in Phase 2.",
    "FAILURE if the Linux VM's host_available_mib was below 256 MiB in any row recorded in Phase 2, "
    "or if reduction < 0.05.",
    "SUCCESS if reduction >= 0.15 and the M VMs had no guest OOM kill and no killed step in Phase 2.",
    "PARTIAL otherwise (reduction >= 0.05, with or without kills in M).",
)

NUMERIC_FIELDS = (
    "allocated_mib", "fc_rss_mib", "balloon_target_mib", "balloon_actual_mib", "guest_total_mib",
    "guest_available_mib", "guest_free_mib", "major_faults_total", "oom_kill_total",
    "serial_oom_kills", "killed_steps", "host_available_mib",
)
REQUIRED_COLUMNS = ("epoch_s", "vm_id", "fc_rss_mib")
NAN = float("nan")

# Chart colours, the same as the other lab charts: static is the grey baseline.
STATIC_COLOR, MANAGED_COLOR, BALLOON_COLOR = "#9aa3b2", "#4f46e5", "#0d9488"
INK, MUTED, GRID = "#1f2328", "#59636e", "#e6e8eb"

ANSI = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
KERNEL_TIME = re.compile(r"\[\s*(\d+\.\d+)\]")
FIELD = re.compile(r"(\w+)=(\S+)")
WORKLOAD_MARK = "memoryos-workload vm="
MEMINFO_MARK = "memoryos-meminfo vm="
START_LINE = re.compile(r"\sstart\s+seed=")
KILLED_PROCESS = re.compile(r"killed process", re.IGNORECASE)
AGENT_TIME = re.compile(r"^(\d{4}-\d{2}-\d{2})[ T](\d{2}:\d{2}:\d{2})")
AGENT_MOVES = (
    re.compile(r"\b(vm-\d+): balloon (\d+) -> (\d+) MiB"),
    re.compile(r"\bdeflated (vm-\d+) balloon (\d+) -> (\d+) MiB"),
)
AGENT_EXIT = re.compile(r"\b(vm-\d+): balloon deflated to 0 MiB on exit")


# ---------------------------------------------------------------- small helpers


def parse_number(text):
    """A finite float, or NaN for an empty or unreadable field."""
    if text is None:
        return NAN
    text = str(text).strip()
    if not text:
        return NAN
    try:
        value = float(text)
    except ValueError:
        return NAN
    return value if math.isfinite(value) else NAN


def is_nan(value):
    return value is None or (isinstance(value, float) and math.isnan(value))


def utc_text(epoch):
    return datetime.fromtimestamp(epoch, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_live_start(text):
    """An epoch in seconds from an epoch number or an ISO time such as 2026-12-01T09:10:00Z."""
    text = str(text).strip()
    try:
        return float(text)
    except ValueError:
        pass
    iso = text[:-1] + "+00:00" if text.endswith(("Z", "z")) else text
    try:
        moment = datetime.fromisoformat(iso)
    except ValueError as err:
        raise argparse.ArgumentTypeError(
            f"cannot read {text!r} as a time; use ISO UTC like 2026-12-01T09:10:00Z or an epoch"
        ) from err
    if moment.tzinfo is None:
        log.warning("--live-start %s has no time zone; reading it as UTC", text)
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def mean_of(values):
    values = [v for v in values if not is_nan(v)]
    return sum(values) / len(values) if values else None


def time_weighted_mean(times, values):
    """Trapezoid-rule mean over the time the samples span; NaN values are skipped."""
    pairs = [(t, v) for t, v in zip(times, values) if not is_nan(v)]
    if not pairs:
        return None
    span = pairs[-1][0] - pairs[0][0]
    if len(pairs) == 1 or span <= 0:
        return mean_of(v for _, v in pairs)
    area = sum((t1 - t0) * (v0 + v1) / 2 for (t0, v0), (t1, v1) in zip(pairs, pairs[1:]))
    return area / span


def percentile(values, q):
    """Linear interpolation between closest ranks (numpy's default method)."""
    values = sorted(v for v in values if not is_nan(v))
    if not values:
        return None
    rank = q / 100 * (len(values) - 1)
    low = math.floor(rank)
    high = min(low + 1, len(values) - 1)
    return values[low] + (values[high] - values[low]) * (rank - low)


def describe(times, values):
    kept = [v for v in values if not is_nan(v)]
    return {
        "samples": len(kept),
        "mean": mean_of(kept),
        "time_weighted_mean": time_weighted_mean(times, values),
        "peak": max(kept) if kept else None,
        "min": min(kept) if kept else None,
    }


def counter_increase(baseline, values):
    """How much a cumulative counter rose over `values`, starting from `baseline`.

    A drop is read as a restart of the counter (a guest reboot), so the new value
    counts in full. None when `values` holds no reading at all.
    """
    readings = [v for v in values if not is_nan(v)]
    if not readings:
        return None
    previous, total = baseline, 0.0
    for value in readings:
        total += value - previous if value >= previous else value
        previous = value
    return int(round(total))


def direction_changes(deltas):
    """Changes, reversals and total MiB moved for a list of signed balloon moves."""
    changes = reversals = 0
    inflated = deflated = 0.0
    last = 0
    for delta in deltas:
        if is_nan(delta) or delta == 0:
            continue
        changes += 1
        direction = 1 if delta > 0 else -1
        if direction > 0:
            inflated += delta
        else:
            deflated -= delta
        if last and direction != last:
            reversals += 1
        last = direction
    return {"changes": changes, "reversals": reversals, "inflated_mib": inflated, "deflated_mib": deflated}


def count_reversals(values, baseline=None):
    """direction_changes() over a series of balloon sizes; NaN readings are skipped."""
    series = [v for v in ([baseline] if baseline is not None else []) + list(values) if not is_nan(v)]
    return direction_changes(b - a for a, b in zip(series, series[1:]))


def round_ratio(value):
    return None if value is None else round(value, DECIMALS)


VM_ID = re.compile(r"^[A-Za-z0-9_.-]+$")


def check_groups(static_vms, managed_vms):
    """The two groups as tuples, or ValueError when they cannot be paired.

    Each group needs one VM per profile in PAIR_PROFILES, no id twice, and no VM
    in both groups.
    """
    static_vms, managed_vms = tuple(static_vms), tuple(managed_vms)
    for label, vms in (("static", static_vms), ("managed", managed_vms)):
        if len(vms) != len(PAIR_PROFILES):
            raise ValueError(
                f"the {label} group needs {len(PAIR_PROFILES)} VMs, one per profile "
                f"({', '.join(PAIR_PROFILES)}); got {len(vms)}"
            )
        bad = [vm for vm in vms if not isinstance(vm, str) or not VM_ID.match(vm)]
        if bad:
            raise ValueError(f"the {label} group has ids that are not VM ids: {', '.join(map(repr, bad))}")
        twice = sorted({vm for vm in vms if vms.count(vm) > 1})
        if twice:
            raise ValueError(f"the {label} group names {', '.join(twice)} more than once")
    both = sorted(set(static_vms) & set(managed_vms))
    if both:
        raise ValueError(f"{', '.join(both)} cannot be in both groups")
    return static_vms, managed_vms


def parse_vm_list(text):
    """Comma-separated VM ids, for --static-vms and --managed-vms."""
    vms = tuple(part.strip() for part in str(text).split(","))
    if not all(vms):
        raise argparse.ArgumentTypeError(f"{text!r} has an empty VM id; use vm-0001,vm-0002,vm-0003,vm-0004")
    bad = [vm for vm in vms if not VM_ID.match(vm)]
    if bad:
        raise argparse.ArgumentTypeError(f"{text!r}: {', '.join(map(repr, bad))} is not a VM id")
    return vms


def parse_run_name(text):
    """The run's name for --run-name: one line of text, such as 'Run D'. Spaces at either end are dropped."""
    name = str(text).strip()
    if not name:
        raise argparse.ArgumentTypeError("the run name is empty; use for example 'Run D'")
    if any(not ch.isprintable() for ch in name):
        raise argparse.ArgumentTypeError(f"{text!r}: the run name must be one line of printable text")
    return name


def vm_span(vms):
    """'vm-0001 to vm-0004' for ids numbered one after another, else the ids joined by commas."""
    hits = [re.fullmatch(r"(.*?)(\d+)", vm) for vm in vms]
    if len(vms) > 1 and all(hits):
        prefix, width = hits[0].group(1), len(hits[0].group(2))
        numbers = [int(hit.group(2)) for hit in hits]
        same_form = all(hit.group(1) == prefix and len(hit.group(2)) == width for hit in hits)
        if same_form and numbers == list(range(numbers[0], numbers[0] + len(numbers))):
            return f"{vms[0]} to {vms[-1]}"
    return ", ".join(vms)


# ---------------------------------------------------------------- reading inputs


def load_rows(path):
    """The recorder CSV as a list of dicts: epoch (int), vm (str) and NUMERIC_FIELDS (NaN if empty)."""
    rows, skipped = [], 0
    with open(path, newline="") as handle:
        reader = csv.DictReader(handle)
        missing = [name for name in REQUIRED_COLUMNS if name not in (reader.fieldnames or ())]
        if missing:
            raise ValueError(f"{path}: the CSV has no {', '.join(missing)} column")
        for raw in reader:
            epoch = parse_number(raw.get("epoch_s"))
            vm = (raw.get("vm_id") or "").strip()
            if is_nan(epoch) or not vm:
                skipped += 1
                continue
            row = {"epoch": int(epoch), "vm": vm}
            for name in NUMERIC_FIELDS:
                row[name] = parse_number(raw.get(name))
            rows.append(row)
    if skipped:
        log.warning("%s: skipped %d rows without an epoch_s or vm_id", path, skipped)
    rows.sort(key=lambda r: (r["epoch"], r["vm"]))
    return rows


def build_samples(rows, vm_ids=ALL_VMS):
    """Group rows by sample time and keep the complete samples.

    A sample is complete when every VM in `vm_ids` has a row with a Firecracker
    RSS. Returns (samples, info); each sample is {"epoch": int, "vms": {vm: row}}.
    """
    by_epoch, duplicates = {}, 0
    for row in rows:
        slot = by_epoch.setdefault(row["epoch"], {})
        if row["vm"] in slot:
            duplicates += 1
        slot[row["vm"]] = row
    samples, missing_rows, missing_rss = [], 0, 0
    for epoch in sorted(by_epoch):
        slot = by_epoch[epoch]
        if any(vm not in slot for vm in vm_ids):
            missing_rows += 1
            continue
        if any(is_nan(slot[vm]["fc_rss_mib"]) for vm in vm_ids):
            missing_rss += 1
            continue
        samples.append({"epoch": epoch, "vms": {vm: slot[vm] for vm in vm_ids}})
    info = {
        "sample_times": len(by_epoch),
        "complete": len(samples),
        "dropped": missing_rows + missing_rss,
        "dropped_missing_rows": missing_rows,
        "dropped_missing_rss": missing_rss,
        "duplicate_rows": duplicates,
    }
    return samples, info


def find_serial_log(serial_dir, vm):
    for candidate in (Path(serial_dir) / vm / "serial.log", Path(serial_dir) / f"{vm}.log"):
        if candidate.is_file():
            return candidate
    return None


def load_serial_logs(serial_dir, vm_ids=ALL_VMS):
    """{vm: (path, text)} for every VM whose serial log is in `serial_dir`."""
    logs = {}
    for vm in vm_ids:
        path = find_serial_log(serial_dir, vm)
        if path is None:
            log.warning("no serial log for %s in %s (looked for %s/serial.log and %s.log)", vm, serial_dir, vm, vm)
            continue
        logs[vm] = (str(path), path.read_bytes().decode("utf-8", errors="replace"))
    return logs


def kernel_uptime(line):
    hit = KERNEL_TIME.search(line)
    return float(hit.group(1)) if hit else None


def parse_serial_log(text):
    """Workload start lines, finished steps, killed steps, OOM kills and meminfo lines from one guest's serial log.

    Every entry carries the guest uptime in seconds when the line was written, or
    None when the line has none: the workload's t= field, else the kernel's
    [uptime] stamp. Repeated identical "Killed process" lines are counted once.
    Steps keep mib, secs and planned_start (NaN when the line has none); meminfo
    entries keep the guest's available_mib.
    """
    starts, steps, killed, oom, meminfo = [], [], [], [], []
    seen_oom = set()
    for raw in text.splitlines():
        line = ANSI.sub("", raw).replace("\r", "")
        at = line.find(WORKLOAD_MARK)
        if at >= 0:
            fields = dict(FIELD.findall(line[at + len("memoryos-workload "):]))
            uptime = parse_number(fields.get("t"))
            uptime = kernel_uptime(line) if is_nan(uptime) else uptime
            if START_LINE.search(line[at:]):
                starts.append(uptime)
            if "late_s" in fields:
                steps.append({
                    "uptime": uptime,
                    "late_s": parse_number(fields["late_s"]),
                    "step": fields.get("step"),
                    "result": fields.get("result"),
                    "mib": parse_number(fields.get("mib")),
                    "secs": parse_number(fields.get("secs")),
                    "planned_start": parse_number(fields.get("planned_start")),
                })
            if fields.get("result") == "killed":
                killed.append(uptime)
            continue
        at = line.find(MEMINFO_MARK)
        if at >= 0:
            fields = dict(FIELD.findall(line[at + len("memoryos-meminfo "):]))
            uptime = parse_number(fields.get("t"))
            uptime = kernel_uptime(line) if is_nan(uptime) else uptime
            meminfo.append({"uptime": uptime, "available_mib": parse_number(fields.get("available_mib"))})
        if KILLED_PROCESS.search(line):
            key = line.strip()
            if key in seen_oom:
                continue
            seen_oom.add(key)
            oom.append(kernel_uptime(line))
    return {"starts": starts, "steps": steps, "killed_steps": killed, "oom_kills": oom, "meminfo": meminfo}


def parse_agent_log(text):
    """Balloon moves from an agent log: [{"vm", "local", "from", "to"}].

    "local" is the line's time stamp read as if it were UTC (the agent logs local
    time); align_agent_moves() turns it into a real epoch.
    """
    moves, last = [], {}
    for line in text.splitlines():
        stamp = None
        when = AGENT_TIME.match(line)
        if when:
            moment = datetime.strptime(f"{when.group(1)} {when.group(2)}", "%Y-%m-%d %H:%M:%S")
            stamp = moment.replace(tzinfo=timezone.utc).timestamp()
        for pattern in AGENT_MOVES:
            hit = pattern.search(line)
            if hit:
                vm, start, end = hit.group(1), int(hit.group(2)), int(hit.group(3))
                moves.append({"vm": vm, "local": stamp, "from": start, "to": end})
                last[vm] = end
                break
        else:
            hit = AGENT_EXIT.search(line)
            if hit and last.get(hit.group(1)):
                vm = hit.group(1)
                moves.append({"vm": vm, "local": stamp, "from": last[vm], "to": 0})
                last[vm] = 0
    return moves


def align_agent_moves(moves, live_start, offset_hours=None):
    """(offset_s, how) so that UTC epoch = local stamp - offset_s; offset_s is None if unknown.

    Without --agent-log-utc-offset the offset is inferred: the managed agent goes
    live at --live-start, so its first balloon change comes shortly after it. The
    gap is rounded to whole quarter hours (time zones are).
    """
    stamped = [m["local"] for m in moves if m["local"] is not None]
    if not stamped:
        return None, "the agent log lines carry no time stamps"
    if offset_hours is not None:
        return offset_hours * 3600, f"converted with the given offset (log clock = UTC{offset_hours:+g} h)"
    raw = min(stamped) - live_start
    offset = round(raw / 900) * 900
    residual = raw - offset
    how = (
        f"converted with an inferred offset (log clock = UTC{offset / 3600:+g} h); "
        f"the first balloon change came {residual:+.0f} s after go-live"
    )
    if residual < -60 or residual > 300:
        how += " (outside -60 to +300 s, so the alignment is uncertain; pass --agent-log-utc-offset)"
    return offset, how


# ---------------------------------------------------------------- the analysis


def in_use_of(row):
    """Guest memory in use: not the balloon's pages, not reclaimable cache."""
    return row["guest_total_mib"] - row["guest_available_mib"] - row["balloon_actual_mib"]


def group_sum(sample, vms, value_of):
    total = 0.0
    for vm in vms:
        value = value_of(sample["vms"][vm])
        if is_nan(value):
            return NAN
        total += value
    return total


def estimate_overhead(phase1_samples, vm):
    """Median over Phase 1 of fc_rss_mib minus the running maximum of in-use.

    Returns (median or None, samples used). Firecracker backs every guest page
    that was ever touched, so with a static balloon its RSS is about the most the
    guest has used so far plus a fixed cost.
    """
    running_max, gaps = None, []
    for sample in phase1_samples:
        row = sample["vms"][vm]
        use = in_use_of(row)
        if is_nan(use):
            continue
        running_max = use if running_max is None else max(running_max, use)
        gaps.append(row["fc_rss_mib"] - running_max)
    if not gaps:
        return None, 0
    return statistics.median(gaps), len(gaps)


def last_reading_before(rows, field, epoch):
    value = None
    for row in rows:
        if row["epoch"] >= epoch:
            break
        if not is_nan(row[field]):
            value = row[field]
    return value


def decide_verdict(phase1_ratio, reduction, s_oom_kills, s_killed_steps, m_oom_kills, m_killed_steps,
                   host_min_phase2):
    """Apply VERDICT_RULE in the order of APPLIED_ORDER. Returns (verdict, reasons)."""
    if phase1_ratio is None or reduction is None:
        return "INVALID", ["Phase 1 or Phase 2 has no complete sample, so the group means cannot be compared."]
    gap = round_ratio(abs(phase1_ratio - 1))
    if gap > MATCH_TOLERANCE:
        return "INVALID", [
            f"In Phase 1 meanM/meanS was {phase1_ratio:.4f}, {gap:.4f} away from 1 (the limit is 0.05): "
            "the groups were not matched."
        ]
    if s_oom_kills or s_killed_steps:
        return "INVALID", [
            f"The static group had {s_oom_kills} guest OOM kills and {s_killed_steps} killed steps in Phase 2: "
            "the workload itself broke."
        ]
    level = round_ratio(reduction)
    reasons = []
    if host_min_phase2 is not None and host_min_phase2 < HOST_FLOOR_MIB:
        reasons.append(
            f"The Linux VM's host_available_mib fell to {host_min_phase2:.0f} MiB in Phase 2 "
            f"(the limit is {HOST_FLOOR_MIB} MiB)."
        )
    if level < PARTIAL_REDUCTION:
        reasons.append(f"The reduction was {reduction:.1%}, below 5%.")
    if reasons:
        return "FAILURE", reasons
    if level >= SUCCESS_REDUCTION and not m_oom_kills and not m_killed_steps:
        return "SUCCESS", [
            f"The reduction was {reduction:.1%} (at least 15%), and the managed group had no guest OOM kill "
            "and no killed step in Phase 2."
        ]
    if level >= SUCCESS_REDUCTION:
        return "PARTIAL", [
            f"The reduction was {reduction:.1%}, but the managed group had {m_oom_kills} guest OOM kills and "
            f"{m_killed_steps} killed steps in Phase 2."
        ]
    return "PARTIAL", [f"The reduction was {reduction:.1%}: at least 5% but below 15%."]


def planned_end_by(steps, bound):
    """The planned end (planned_start + secs) of the last step finished (result=ok) before guest uptime `bound`.

    Steps are taken in log order. 0 when no step had finished: the planned clock starts at 0.
    """
    end = 0.0
    for step in steps:
        if step["result"] != "ok" or is_nan(step["uptime"]) or step["uptime"] >= bound:
            continue
        if is_nan(step["planned_start"]) or is_nan(step["secs"]):
            continue
        end = step["planned_start"] + step["secs"]
    return end


def stall_time(meminfo, lo, hi):
    """(stall seconds, stalls, longest gap or None) inside guest uptimes [lo, hi).

    A gap longer than STALL_GAP_S between consecutive meminfo lines is a stall. Its
    stalled time runs from MEMINFO_EVERY_S after the line before the gap to the line
    after it, so it is gap - MEMINFO_EVERY_S long; only the part inside [lo, hi)
    counts, so a stall that spans a phase boundary is split between the phases.
    """
    times = [m["uptime"] for m in meminfo if not is_nan(m["uptime"])]
    total, stalls, longest = 0.0, 0, None
    for before, after in zip(times, times[1:]):
        gap = after - before
        if gap <= STALL_GAP_S:
            continue
        inside = min(after, hi) - max(before + MEMINFO_EVERY_S, lo)
        if inside > 0:
            total += inside
            stalls += 1
            longest = gap if longest is None else max(longest, gap)
    return total, stalls, longest


def work_done(parsed, lo, hi):
    """What one guest got done between guest uptimes lo (inclusive) and hi (exclusive), from parse_serial_log()."""
    finished = [
        s for s in parsed["steps"]
        if s["result"] == "ok" and not is_nan(s["uptime"]) and lo <= s["uptime"] < hi
    ]
    memory = [s for s in finished if not is_nan(s["mib"]) and s["mib"] > 0]
    at_start, at_end = planned_end_by(parsed["steps"], lo), planned_end_by(parsed["steps"], hi)
    stall, stalls, longest = stall_time(parsed["meminfo"], lo, hi)
    if not any(not is_nan(m["uptime"]) for m in parsed["meminfo"]):
        stall = stalls = None  # no timed meminfo line at all, so a stall cannot be seen
    lines = [m for m in parsed["meminfo"] if not is_nan(m["uptime"]) and lo <= m["uptime"] < hi]
    available = [m["available_mib"] for m in lines if not is_nan(m["available_mib"])]
    return {
        "uptime_window_s": [lo, hi],
        "steps": len(finished),
        "memory_steps": len(memory),
        "mib_filled": float(sum(s["mib"] for s in memory)),
        "planned_end_at_start_s": at_start,
        "planned_end_at_end_s": at_end,
        "schedule_progress_s": at_end - at_start,
        "stall_s": stall,
        "stalls": stalls,
        "longest_gap_s": longest,
        "meminfo_lines": len(lines),
        "lowest_meminfo_available_mib": min(available) if available else None,
    }


def work_sum(entries, members):
    """A group's work in one phase: the members' work_done() summed.

    A sum is None when a member has no serial log, or (for stall time) no meminfo line.
    """
    missing = [vm for vm, entry in zip(members, entries) if entry is None]
    known = [entry for entry in entries if entry is not None]
    total = {}
    for key in ("steps", "memory_steps", "mib_filled", "schedule_progress_s", "stall_s", "stalls"):
        values = [entry[key] for entry in known]
        total[key] = None if missing or any(v is None for v in values) else sum(values)
    gaps = [entry["longest_gap_s"] for entry in known if entry["longest_gap_s"] is not None]
    lows = [entry["lowest_meminfo_available_mib"] for entry in known
            if entry["lowest_meminfo_available_mib"] is not None]
    total["longest_gap_s"] = max(gaps) if gaps else None
    total["lowest_meminfo_available_mib"] = min(lows) if lows else None
    total["vms_without_serial_log"] = missing
    return total


def work_ratio(managed, static):
    """managed / static, or None when either is unknown or static is not positive."""
    if managed is None or static is None or static <= 0:
        return None
    return managed / static


def analyze(rows, live_start, live_minutes=60, serial_logs=None, agent_log_text=None, agent_log_utc_offset=None,
            static_vms=STATIC_VMS, managed_vms=MANAGED_VMS):
    """Every number of the pre-registered analysis. Returns (results, chart series).

    rows: load_rows() output. serial_logs: {vm: (path, text)}. agent_log_text: the
    managed agent's log, or None. agent_log_utc_offset: hours, or None to infer it.
    static_vms, managed_vms: the two groups, paired by position (Run C's by default).
    """
    if not rows:
        raise ValueError("the CSV has no rows")
    static_vms, managed_vms = check_groups(static_vms, managed_vms)
    all_vms = static_vms + managed_vms
    group_list = (("S", static_vms), ("M", managed_vms))
    group_of = {vm: name for name, vms in group_list for vm in vms}
    pair_list = tuple(zip(PAIR_PROFILES, static_vms, managed_vms))
    serial_logs = serial_logs or {}
    warnings = []
    t0 = min(row["epoch"] for row in rows)
    live_end = live_start + live_minutes * 60
    windows = {"phase1": (t0, live_start), "phase2": (live_start, live_end)}

    def inside(epoch, phase):
        start, end = windows[phase]
        return start <= epoch < end

    samples, info = build_samples(rows, all_vms)
    if info["dropped"]:
        log.info(
            "dropped %d of %d sample times: %d without a row for all %d VMs, %d with a VM missing its RSS",
            info["dropped"], info["sample_times"], info["dropped_missing_rows"], len(all_vms),
            info["dropped_missing_rss"],
        )
        warnings.append(
            f"{info['dropped']} of {info['sample_times']} sample times were dropped as incomplete "
            f"({info['dropped_missing_rows']} without a row for all {len(all_vms)} VMs, "
            f"{info['dropped_missing_rss']} with a VM that had no Firecracker RSS)."
        )
    if info["duplicate_rows"]:
        warnings.append(f"{info['duplicate_rows']} duplicate rows (same VM, same epoch); the last one was kept.")
    by_phase = {phase: [s for s in samples if inside(s["epoch"], phase)] for phase in PHASES}
    rows_by_vm = {vm: [r for r in rows if r["vm"] == vm] for vm in all_vms}
    missing_vms = [vm for vm in all_vms if not rows_by_vm[vm]]
    if missing_vms:
        warnings.append(f"The CSV has no rows at all for {', '.join(missing_vms)}.")

    phases = {}
    for phase in PHASES:
        start, end = windows[phase]
        times = [s["epoch"] for s in by_phase[phase]]
        planned = max(0.0, (end - start) / 60)
        covered = (times[-1] - start) / 60 if times else 0.0
        phases[phase] = {
            "start_epoch": start, "end_epoch": end, "start_utc": utc_text(start), "end_utc": utc_text(end),
            "planned_minutes": planned, "covered_minutes": min(covered, planned),
            "complete_samples": len(times),
        }
    if live_start <= t0:
        warnings.append("Go-live is at or before the first sample, so there is no Phase 1.")
    elif phases["phase1"]["planned_minutes"] < MIN_PHASE1_MINUTES:
        warnings.append(
            f"Phase 1 lasted {phases['phase1']['planned_minutes']:.1f} minutes; the design asks for at least "
            f"{MIN_PHASE1_MINUTES}."
        )
    p2 = phases["phase2"]
    if p2["covered_minutes"] < MIN_PHASE2_COVERAGE * p2["planned_minutes"]:
        warnings.append(
            f"Complete samples cover only {p2['covered_minutes']:.1f} of the {p2['planned_minutes']:.0f} "
            "minutes of Phase 2."
        )

    # Per VM: fixed overhead from Phase 1, then what each VM did in each phase.
    vms = {}
    for vm in all_vms:
        raw, used = estimate_overhead(by_phase["phase1"], vm)
        allocated = [r["allocated_mib"] for r in rows_by_vm[vm] if not is_nan(r["allocated_mib"])]
        vms[vm] = {
            "group": group_of[vm],
            "allocated_mib": allocated[0] if allocated else None,
            "overhead_raw_mib": raw,
            "overhead_mib": None if raw is None else max(0.0, raw),
            "overhead_samples": used,
        }
        if raw is None:
            warnings.append(f"{vm}: no Phase 1 sample had guest memory readings, so its fixed overhead is unknown.")
        elif raw < 0:
            warnings.append(f"{vm}: the overhead estimate was {raw:.0f} MiB; 0 is used instead.")

    serial = {vm: parse_serial_log(text) for vm, (_, text) in serial_logs.items()}
    for vm in all_vms:
        entry = {"file": serial_logs[vm][0] if vm in serial_logs else None}
        if vm not in serial:
            entry["mapping"] = "no serial log"
        else:
            starts = len(serial[vm]["starts"])
            if starts == 1:
                entry["mapping"] = "mapped: wall time = first sample's epoch + guest uptime (one workload start line)"
            elif starts == 0:
                entry["mapping"] = (
                    "fallback: no workload start line, so lines are chosen by guest uptime relative to boot"
                )
            else:
                entry["mapping"] = (
                    f"fallback: {starts} workload start lines (the guest may have restarted), so lines are "
                    "chosen by guest uptime relative to boot"
                )
            if not entry["mapping"].startswith("mapped"):
                warnings.append(f"{vm}: serial log {entry['mapping']}.")
            first = rows_by_vm[vm][0] if rows_by_vm[vm] else None
            if first is not None and not is_nan(first["guest_total_mib"]):
                warnings.append(
                    f"{vm}: the first CSV row already had guest readings, so recording may have started after "
                    "boot, so the uptime mapping places serial lines late by up to the time between boot and the "
                    "first sample; the verdict uses the recorder columns when they have readings."
                )
            untimed = sum(1 for u in serial[vm]["oom_kills"] + serial[vm]["killed_steps"] if is_nan(u))
            if untimed:
                warnings.append(
                    f"{vm}: {untimed} kill lines in the serial log carry no guest uptime; their counts are "
                    "whole-file counts."
                )
        vms[vm]["serial"] = entry

    def serial_in_phase(vm, key, phase):
        """(count inside the phase or None if untimed or missing, whole-file count or None)."""
        if vm not in serial:
            return None, None
        uptimes = serial[vm][key]
        if any(is_nan(u) for u in uptimes):
            return None, len(uptimes)
        start, end = windows[phase]
        return sum(1 for u in uptimes if start - t0 <= u < end - t0), len(uptimes)

    for vm in all_vms:
        vm_rows = rows_by_vm[vm]
        for phase in PHASES:
            start, _ = windows[phase]
            phase_rows = [r for r in vm_rows if inside(r["epoch"], phase)]
            complete = [s["vms"][vm] for s in by_phase[phase]]

            def increase(field):
                baseline = last_reading_before(vm_rows, field, start) or 0.0
                return counter_increase(baseline, [r[field] for r in phase_rows])

            oom_balloon = increase("oom_kill_total")
            oom_recorder = increase("serial_oom_kills")
            oom_log, oom_whole = serial_in_phase(vm, "oom_kills", phase)
            killed_recorder = increase("killed_steps")
            killed_log, killed_whole = serial_in_phase(vm, "killed_steps", phase)
            available = [r["guest_available_mib"] for r in complete if not is_nan(r["guest_available_mib"])]
            not_running = sum(1 for r in phase_rows if is_nan(r["fc_rss_mib"]))
            if not_running:
                warnings.append(
                    f"{vm}: {not_running} rows in {phase} have no Firecracker RSS (the VM was not running or "
                    "could not be read)."
                )
            baseline_target = last_reading_before(vm_rows, "balloon_target_mib", start)
            baseline_actual = last_reading_before(vm_rows, "balloon_actual_mib", start)
            available_every = [r["guest_available_mib"] for r in phase_rows if not is_nan(r["guest_available_mib"])]
            vms[vm][phase] = {
                "rss": describe([s["epoch"] for s in by_phase[phase]], [r["fc_rss_mib"] for r in complete]),
                "min_guest_available_mib": min(available) if available else None,
                "major_faults": increase("major_faults_total"),
                "oom_kills_balloon_stats": oom_balloon,
                "oom_kills_recorder_serial": oom_recorder,
                "oom_kills_serial_log": oom_log,
                "oom_kills_serial_log_whole_file": oom_whole if oom_log is None else None,
                # The recorder columns are timed by the recorder itself; serial-log times are mapped from
                # guest uptime and land late by the boot gap, so they are used only without a recorder reading.
                "oom_kills": max(v for v in (oom_balloon, oom_recorder if oom_recorder is not None else oom_log, 0) if v is not None),
                "killed_steps_recorder": killed_recorder,
                "killed_steps_serial_log": killed_log,
                "killed_steps_serial_log_whole_file": killed_whole if killed_log is None else None,
                "killed_steps": killed_recorder if killed_recorder is not None else (killed_log or 0),
                "balloon_target": count_reversals([r["balloon_target_mib"] for r in phase_rows], baseline_target),
                "balloon_actual": count_reversals([r["balloon_actual_mib"] for r in phase_rows], baseline_actual),
                "rows_without_rss": not_running,
                # Every row of the phase counts here, as for the host check, so a dip in a dropped sample shows.
                "min_guest_available_mib_all_rows": min(available_every) if available_every else None,
                "work": None if vm not in serial else work_done(serial[vm], start - t0, windows[phase][1] - t0),
            }
        for phase in PHASES:
            moved = vms[vm][phase]["balloon_target"]["changes"]
            if moved and (group_of[vm] == "S" or phase == "phase1"):
                warnings.append(f"{vm} ({group_of[vm]}): its balloon target changed {moved} times in {phase}.")

    for profile, static_vm, managed_vm in pair_list:
        a, b = vms[static_vm]["allocated_mib"], vms[managed_vm]["allocated_mib"]
        if a is not None and b is not None and a != b:
            warnings.append(
                f"The {profile} pair is not matched in size: {static_vm} {a:.0f} MiB, {managed_vm} {b:.0f} MiB."
            )

    # Per group: sums over complete samples, kills, lateness.
    groups = {}
    for name, members in group_list:
        groups[name] = {"vms": list(members), "overhead_sum_mib": None}
        overheads = [vms[vm]["overhead_mib"] for vm in members]
        overhead_sum = None if any(o is None for o in overheads) else sum(overheads)
        groups[name]["overhead_sum_mib"] = overhead_sum
        for phase in PHASES:
            chosen = by_phase[phase]
            times = [s["epoch"] for s in chosen]
            rss = [group_sum(s, members, lambda r: r["fc_rss_mib"]) for s in chosen]
            balloon = [group_sum(s, members, lambda r: r["balloon_actual_mib"]) for s in chosen]
            in_use = [group_sum(s, members, in_use_of) for s in chosen]
            floor = [NAN if overhead_sum is None or is_nan(u) else u + overhead_sum for u in in_use]
            lateness = []
            start, end = windows[phase]
            for vm in members:
                for step in serial.get(vm, {}).get("steps", []):
                    if not is_nan(step["uptime"]) and start - t0 <= step["uptime"] < end - t0:
                        if not is_nan(step["late_s"]):
                            lateness.append(step["late_s"])
            groups[name][phase] = {
                "rss": describe(times, rss),
                "balloon_actual": describe(times, balloon),
                "in_use": describe(times, in_use),
                "floor": describe(times, floor),
                "oom_kills": sum(vms[vm][phase]["oom_kills"] for vm in members),
                "killed_steps": sum(vms[vm][phase]["killed_steps"] for vm in members),
                "major_faults": sum(vms[vm][phase]["major_faults"] or 0 for vm in members),
                "lateness": {
                    "steps": len(lateness),
                    "mean_s": mean_of(lateness),
                    "p95_s": percentile(lateness, 95),
                    "max_s": max(lateness) if lateness else None,
                },
                "work": work_sum([vms[vm][phase]["work"] for vm in members], members),
            }

    # The Linux VM: every row counts, so a dip during a dropped sample is not hidden.
    host = {}
    for phase in PHASES:
        every = [
            r["host_available_mib"] for r in rows
            if inside(r["epoch"], phase) and not is_nan(r["host_available_mib"])
        ]
        complete = [
            s["vms"][vm]["host_available_mib"] for s in by_phase[phase] for vm in all_vms
            if not is_nan(s["vms"][vm]["host_available_mib"])
        ]
        host[phase] = {
            "min_available_mib_all_rows": min(every) if every else None,
            "min_available_mib_complete_samples": min(complete) if complete else None,
        }
    if host["phase2"]["min_available_mib_all_rows"] is None:
        warnings.append("No host_available_mib reading in Phase 2, so the 256 MiB host check could not be made.")

    # Balloon moves from the agent's own log.
    agent = None
    if agent_log_text is not None:
        moves = parse_agent_log(agent_log_text)
        offset, how = align_agent_moves(moves, live_start, agent_log_utc_offset)
        agent = {"alignment": how, "utc_offset_hours": None if offset is None else offset / 3600, "vms": {}}
        if "uncertain" in how or offset is None:
            warnings.append(f"Agent log: {how}.")
        for vm in managed_vms:
            mine = [m for m in moves if m["vm"] == vm]
            whole = direction_changes(m["to"] - m["from"] for m in mine)
            phase2 = None
            if offset is not None:
                phase2 = direction_changes(
                    m["to"] - m["from"] for m in mine
                    if m["local"] is not None and inside(m["local"] - offset, "phase2")
                )
            agent["vms"][vm] = {"phase2": phase2, "whole_log": whole}
        others = sorted({m["vm"] for m in moves} - set(managed_vms))
        if others:
            warnings.append(
                f"The agent log shows balloon changes for VMs outside the managed group: {', '.join(others)}."
            )

    # The verdict.
    mean = {(name, phase): groups[name][phase]["rss"]["mean"] for name, _ in group_list for phase in PHASES}
    phase1_ratio = reduction = best = None
    if mean[("S", "phase1")] and mean[("M", "phase1")] is not None:
        phase1_ratio = mean[("M", "phase1")] / mean[("S", "phase1")]
    if mean[("S", "phase2")] and mean[("M", "phase2")] is not None:
        reduction = 1 - mean[("M", "phase2")] / mean[("S", "phase2")]
        floor_m = groups["M"]["phase2"]["floor"]["mean"]
        if floor_m is not None:
            best = 1 - floor_m / mean[("S", "phase2")]
    verdict, reasons = decide_verdict(
        phase1_ratio, reduction,
        groups["S"]["phase2"]["oom_kills"], groups["S"]["phase2"]["killed_steps"],
        groups["M"]["phase2"]["oom_kills"], groups["M"]["phase2"]["killed_steps"],
        host["phase2"]["min_available_mib_all_rows"],
    )

    # Work done, from the serial logs (not part of the verdict). Notes go here rather than in
    # the warnings, so the warnings stay what the verdict's analysis found.
    work_notes = []
    phase2_end_uptime = live_end - t0
    for vm in all_vms:
        if vm not in serial:
            work_notes.append(f"{vm}: no serial log, so its work and its group's sums are unknown.")
            continue
        parsed = serial[vm]
        untimed = sum(1 for s in parsed["steps"] if is_nan(s["uptime"]))
        untimed += sum(1 for m in parsed["meminfo"] if is_nan(m["uptime"]))
        if untimed:
            work_notes.append(f"{vm}: {untimed} step or meminfo lines carry no guest uptime and are left out.")
        timed = [m["uptime"] for m in parsed["meminfo"] if not is_nan(m["uptime"])]
        if not timed:
            work_notes.append(f"{vm}: no memoryos-meminfo line, so its stall time is unknown.")
        elif timed[-1] < phase2_end_uptime - STALL_GAP_S:
            work_notes.append(
                f"{vm}: its last memoryos-meminfo line is at guest uptime {timed[-1]:.0f} s, "
                f"{phase2_end_uptime - timed[-1]:.0f} s before the end of Phase 2, so a stall at the end of the log "
                "is not counted."
            )
    work = {
        "time_mapping": (
            f"wall time = first sample's epoch ({utc_text(t0)}) + guest uptime, as for the kill and lateness counts; "
            f"Phase 1 is guest uptime 0 to {live_start - t0:.0f} s and Phase 2 is {live_start - t0:.0f} to "
            f"{phase2_end_uptime:.0f} s. Each VM's mapping is in vms.<vm>.serial.mapping."
        ),
        "ratios_managed_over_static": {
            phase: {
                key: work_ratio(groups["M"][phase]["work"][key], groups["S"][phase]["work"][key])
                for key in WORK_RATIO_KEYS
            }
            for phase in PHASES
        },
        "definitions": list(WORK_DEFINITIONS),
        "notes": work_notes,
    }

    pairs = []
    for profile, static_vm, managed_vm in pair_list:
        s_mean = vms[static_vm]["phase2"]["rss"]["mean"]
        m_mean = vms[managed_vm]["phase2"]["rss"]["mean"]
        pairs.append({
            "profile": profile, "static_vm": static_vm, "managed_vm": managed_vm,
            "static_mean_rss_mib": s_mean, "managed_mean_rss_mib": m_mean,
            "reduction": 1 - m_mean / s_mean if s_mean and m_mean is not None else None,
        })

    results = {
        "verdict": {
            "verdict": verdict,
            "reasons": reasons,
            "reduction": reduction,
            "phase1_ratio": phase1_ratio,
            "best_achievable_reduction": best,
            "rule": VERDICT_RULE,
            "applied_order": list(APPLIED_ORDER),
        },
        "inputs": {
            "first_sample_epoch": t0,
            "first_sample_utc": utc_text(t0),
            "live_start_epoch": live_start,
            "live_start_utc": utc_text(live_start),
            "live_minutes": live_minutes,
            "live_end_epoch": live_end,
            "live_end_utc": utc_text(live_end),
            "static_vms": list(static_vms),
            "managed_vms": list(managed_vms),
        },
        "samples": info,
        "phases": phases,
        "groups": groups,
        "pairs": pairs,
        "vms": vms,
        "host": host,
        "agent_log": agent,
        "warnings": warnings,
        "work": work,
    }
    series = {
        "minutes": [(s["epoch"] - t0) / 60 for s in samples],
        "live_minute": (live_start - t0) / 60,
        "end_minute": (live_end - t0) / 60,
        "static_vms": static_vms,
        "managed_vms": managed_vms,
    }
    for name, members in group_list:
        series[f"rss_{name}"] = [group_sum(s, members, lambda r: r["fc_rss_mib"]) for s in samples]
        series[f"in_use_{name}"] = [group_sum(s, members, in_use_of) for s in samples]
        series[f"balloon_{name}"] = [group_sum(s, members, lambda r: r["balloon_actual_mib"]) for s in samples]
    return results, series


# ---------------------------------------------------------------- writing results


def clean_for_json(value):
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {key: clean_for_json(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_for_json(item) for item in value]
    return value


def mib(value):
    return "n/a" if value is None else f"{value:,.0f}"


def pct(value):
    return "n/a" if value is None else f"{value:.1%}"


def secs(value):
    return "n/a" if value is None else f"{value:.2f}"


def count(value):
    return "n/a" if value is None else str(value)


def table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "|".join("---" for _ in header) + "|"]
    lines += ["| " + " | ".join(str(cell) for cell in row) + " |" for row in rows]
    return lines


def four(value):
    return "n/a" if value is None else f"{value:.4f}"


def render_work(results):
    """The "Work done" section of summary.md, as lines (empty when results has no work numbers)."""
    work = results.get("work")
    if not isinstance(work, dict):
        return []
    groups, vms = results["groups"], results["vms"]
    out = [
        "",
        "## Work done (from the serial logs, not part of the verdict)",
        "",
        "Memory alone can mislead: a guest that gets less done needs less memory. These numbers count what each "
        "group got done in each phase.",
        "",
    ]
    rows = []
    for phase, label in (("phase1", "Phase 1"), ("phase2", "Phase 2")):
        for name, title in (("S", "static"), ("M", "MemoryOS")):
            w = groups[name][phase]["work"]
            rows.append([
                label, f"{name} ({title})", count(w["steps"]), count(w["memory_steps"]), mib(w["mib_filled"]),
                mib(w["schedule_progress_s"]), mib(w["stall_s"]), count(w["stalls"]), mib(w["longest_gap_s"]),
            ])
    out += table(["Phase", "Group", "Steps finished", "Memory steps", "MiB filled", "Schedule progress (s)",
                  "Stall (s)", "Stalls", "Longest gap (s)"], rows)
    out += ["", "Managed over static (M/S):", ""]
    ratios = work["ratios_managed_over_static"]
    out += table(
        ["Phase", "Steps finished", "Memory steps", "MiB filled", "Schedule progress"],
        [[label, *(four(ratios[phase][key]) for key in WORK_RATIO_KEYS)]
         for phase, label in (("phase1", "Phase 1"), ("phase2", "Phase 2"))],
    )
    out += ["", "Per VM in Phase 2:", ""]
    rows = []
    for vm, d in vms.items():
        w = d["phase2"].get("work")
        if w is None:
            rows.append([vm, d["group"]] + ["n/a"] * 6)
            continue
        rows.append([
            vm, d["group"], count(w["steps"]), mib(w["mib_filled"]), mib(w["schedule_progress_s"]), mib(w["stall_s"]),
            mib(w["longest_gap_s"]), mib(w["lowest_meminfo_available_mib"]),
        ])
    out += table(["VM", "Group", "Steps finished", "MiB filled", "Schedule progress (s)", "Stall (s)",
                  "Longest gap (s)", "Lowest MemAvailable in the serial log (MiB)"], rows)
    out += ["", f"Times: {work['time_mapping']}", "", "How they are counted:", ""]
    out += [f"- {line}" for line in work["definitions"]]
    out += ["", "Notes:", ""]
    out += [f"- {note}" for note in work["notes"]] or ["- None."]
    return out


def render_summary(results, csv_path=None):
    v = results["verdict"]
    groups, vms, phases = results["groups"], results["vms"], results["phases"]
    s2, m2 = groups["S"]["phase2"], groups["M"]["phase2"]
    s1, m1 = groups["S"]["phase1"], groups["M"]["phase1"]
    run_name = results["inputs"].get("run_name") or DEFAULT_RUN_NAME
    out = [f"# {run_name}: paired Firecracker analysis", "", f"Verdict: **{v['verdict']}**", ""]
    out += [f"- {reason}" for reason in v["reasons"]]
    out += [
        "",
        f"Phase 2 reduction in mean summed Firecracker RSS (sample means): {pct(v['reduction'])} "
        f"(static {mib(s2['rss']['mean'])} MiB, MemoryOS {mib(m2['rss']['mean'])} MiB).",
        "",
        f"Phase 1 match: meanM/meanS = {'n/a' if v['phase1_ratio'] is None else format(v['phase1_ratio'], '.4f')} "
        f"(static {mib(s1['rss']['mean'])} MiB, MemoryOS {mib(m1['rss']['mean'])} MiB).",
        "",
        f"Best achievable reduction given the managed group's in-use floor (1 - floorM/meanS): "
        f"{pct(v['best_achievable_reduction'])} (floor {mib(m2['floor']['mean'])} MiB).",
        "",
        "## The rule (fixed before the run)",
        "",
        f"> {VERDICT_RULE}",
        "",
        "How it is applied, in order:",
        "",
    ]
    out += [f"{i}. {step}" for i, step in enumerate(v["applied_order"], start=1)]
    out += [
        "",
        f"Ratios are rounded to {DECIMALS} decimal places before they are compared. A VM's guest OOM kills in a "
        "phase are the largest of three counts: the rise of the guest's oom_kill counter (balloon statistics), "
        "the rise of the recorder's serial_oom_kills column, and the 'Killed process' lines in its serial log "
        "whose guest uptime falls inside the phase. Killed steps are the larger of the rise of the recorder's "
        "killed_steps column and the 'result=killed' lines inside the phase.",
        "",
        "## Data",
        "",
    ]
    info, inputs = results["samples"], results["inputs"]
    vm_count = len(inputs["static_vms"]) + len(inputs["managed_vms"])
    if csv_path:
        out.append(f"- CSV: `{csv_path}`")
    out += [
        f"- First sample {inputs['first_sample_utc']}, go-live {inputs['live_start_utc']}, "
        f"end of Phase 2 {phases['phase2']['end_utc']}.",
        f"- Static group S: {', '.join(inputs['static_vms'])}. Managed group M: {', '.join(inputs['managed_vms'])}.",
        f"- {info['sample_times']} sample times, {info['complete']} complete (all {vm_count} VMs with a "
        "Firecracker RSS); "
        f"{info['dropped']} dropped ({info['dropped_missing_rows']} missing a VM's row, "
        f"{info['dropped_missing_rss']} missing a VM's RSS).",
        f"- Phase 1: {phases['phase1']['planned_minutes']:.1f} minutes, "
        f"{phases['phase1']['complete_samples']} complete samples. Phase 2: complete samples cover "
        f"{phases['phase2']['covered_minutes']:.1f} of {phases['phase2']['planned_minutes']:.0f} minutes, "
        f"{phases['phase2']['complete_samples']} samples.",
        "",
        "## Host memory backing each group (summed Firecracker RSS, MiB)",
        "",
    ]
    rows = []
    for phase, label in (("phase1", "Phase 1"), ("phase2", "Phase 2")):
        for name, title in (("S", "static"), ("M", "MemoryOS")):
            r = groups[name][phase]["rss"]
            rows.append([
                label, f"{name} ({title})", mib(r["mean"]), mib(r["time_weighted_mean"]), mib(r["peak"]), r["samples"],
            ])
    out += table(["Phase", "Group", "Mean (by sample)", "Mean (time-weighted)", "Peak", "Samples"], rows)
    out += [
        "",
        f"Mean summed balloon_actual_mib in Phase 2: M {mib(m2['balloon_actual']['mean'])} MiB "
        f"(time-weighted {mib(m2['balloon_actual']['time_weighted_mean'])}); "
        f"S {mib(s2['balloon_actual']['mean'])} MiB.",
        "",
        "## In-use floor in Phase 2 (MiB)",
        "",
        "In use is guest_total - guest_available - balloon_actual, summed over the group. The floor adds each "
        "VM's fixed overhead: the median over Phase 1 of fc_rss_mib minus the running maximum of in use.",
        "",
    ]
    rows = []
    for name, title in (("S", "static"), ("M", "MemoryOS")):
        g = groups[name]["phase2"]
        rows.append([
            f"{name} ({title})", mib(g["in_use"]["mean"]), mib(groups[name]["overhead_sum_mib"]),
            mib(g["floor"]["mean"]), mib(g["floor"]["time_weighted_mean"]), mib(g["floor"]["peak"]),
            mib(None if g["floor"]["mean"] is None or g["rss"]["mean"] is None
                else g["rss"]["mean"] - g["floor"]["mean"]),
        ])
    out += table(["Group", "Mean in use", "Overhead (sum)", "Floor mean", "Floor time-weighted", "Floor peak",
                  "Mean RSS above floor"], rows)
    out += [""]
    out += table(
        ["VM", "Group", "Allocated", "Overhead", "Overhead samples"],
        [[vm, d["group"], mib(d["allocated_mib"]), mib(d["overhead_mib"]), d["overhead_samples"]]
         for vm, d in vms.items()],
    )
    out += ["", "## Pairs in Phase 2 (mean Firecracker RSS, MiB)", ""]
    out += table(
        ["Profile", "Static VM", "Static RSS", "Managed VM", "Managed RSS", "Reduction"],
        [[p["profile"], p["static_vm"], mib(p["static_mean_rss_mib"]), p["managed_vm"],
          mib(p["managed_mean_rss_mib"]), pct(p["reduction"])] for p in results["pairs"]],
    )
    out += ["", "## Guest health", ""]
    rows = []
    for vm, d in vms.items():
        p1, p2 = d["phase1"], d["phase2"]
        rows.append([
            vm, d["group"], mib(p1["min_guest_available_mib"]), mib(p2["min_guest_available_mib"]),
            p1["oom_kills"], p2["oom_kills"], p1["killed_steps"], p2["killed_steps"],
            count(p1["major_faults"]), count(p2["major_faults"]),
        ])
    out += table(
        ["VM", "Group", "Min available P1", "Min available P2", "OOM kills P1", "OOM kills P2",
         "Killed steps P1", "Killed steps P2", "Major faults P1", "Major faults P2"],
        rows,
    )
    out += ["", "Where each kill count came from (Phase 2):", ""]
    rows = []
    for vm, d in vms.items():
        p2 = d["phase2"]
        rows.append([
            vm, count(p2["oom_kills_balloon_stats"]), count(p2["oom_kills_recorder_serial"]),
            count(p2["oom_kills_serial_log"]) if p2["oom_kills_serial_log_whole_file"] is None
            else f"{p2['oom_kills_serial_log_whole_file']} (whole file)",
            count(p2["killed_steps_recorder"]),
            count(p2["killed_steps_serial_log"]) if p2["killed_steps_serial_log_whole_file"] is None
            else f"{p2['killed_steps_serial_log_whole_file']} (whole file)",
        ])
    out += table(["VM", "oom_kill counter", "recorder serial_oom_kills", "serial log 'Killed process'",
                  "recorder killed_steps", "serial log 'result=killed'"], rows)
    host = results["host"]
    out += [
        "",
        f"Linux VM, lowest host_available_mib: Phase 1 {mib(host['phase1']['min_available_mib_all_rows'])} MiB, "
        f"Phase 2 {mib(host['phase2']['min_available_mib_all_rows'])} MiB (every row; complete samples only: "
        f"{mib(host['phase1']['min_available_mib_complete_samples'])} and "
        f"{mib(host['phase2']['min_available_mib_complete_samples'])} MiB).",
        "",
        "## Step lateness in Phase 2 (late_s from the serial logs, seconds)",
        "",
    ]
    rows = []
    for name, title in (("S", "static"), ("M", "MemoryOS")):
        lat = groups[name]["phase2"]["lateness"]
        rows.append([f"{name} ({title})", lat["steps"], secs(lat["mean_s"]), secs(lat["p95_s"]), secs(lat["max_s"])])
    out += table(["Group", "Steps", "Mean", "p95", "Max"], rows)
    out += ["", "Serial log time mapping per VM:", ""]
    out += [f"- {vm}: {d['serial']['mapping']}" for vm, d in vms.items()]
    out += render_work(results)
    out += ["", "## Balloon direction reversals in Phase 2", ""]
    agent = results["agent_log"]
    rows = []
    for vm in inputs["managed_vms"]:
        p2 = vms[vm]["phase2"]
        row = [
            vm, p2["balloon_target"]["changes"], p2["balloon_target"]["reversals"],
            p2["balloon_actual"]["reversals"], mib(p2["balloon_target"]["inflated_mib"]),
            mib(p2["balloon_target"]["deflated_mib"]),
        ]
        if agent is not None:
            mine = agent["vms"][vm]
            row += [
                "n/a" if mine["phase2"] is None else mine["phase2"]["changes"],
                "n/a" if mine["phase2"] is None else mine["phase2"]["reversals"],
                mine["whole_log"]["reversals"],
            ]
        rows.append(row)
    header = ["VM", "Target changes", "Target reversals", "Actual reversals", "Inflated (MiB)", "Deflated (MiB)"]
    if agent is not None:
        header += ["Agent log changes", "Agent log reversals", "Agent log reversals (whole log)"]
    out += table(header, rows)
    out += [
        "",
        "Target and actual come from the CSV's balloon_target_mib and balloon_actual_mib. A reversal is a move "
        "in the opposite direction to the move before it.",
    ]
    if agent is not None:
        out += ["", f"Agent log times: {agent['alignment']}."]
    out += ["", "## Warnings", ""]
    out += [f"- {w}" for w in results["warnings"]] or ["- None."]
    out += [
        "",
        "## How the numbers are computed",
        "",
        f"- Sums and means use complete samples only: sample times where all {vm_count} VMs have a row with a "
        "Firecracker RSS. Cumulative counters (OOM kills, killed steps, major faults) and the host memory check use "
        "every row.",
        "- Phase 1 runs from the first sample to go-live; Phase 2 from go-live for the given minutes. A sample "
        "belongs to a phase when start <= epoch_s < end.",
        "- The time-weighted mean uses the trapezoid rule over the time the samples span.",
        "- Counter rises start from the counter's last reading before the phase (0 before the first sample). "
        "A drop is read as a restart, so the new value counts in full.",
        "- Serial log lines are placed in time with the guest uptime they carry (the workload's t= field, else "
        "the kernel's [uptime] stamp): wall time = first sample's epoch + uptime.",
        "- p95 uses linear interpolation between closest ranks.",
        "",
    ]
    return "\n".join(out)


def write_chart(series, path):
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    minutes = series["minutes"]
    fig, axes = plt.subplots(3, 1, figsize=(9, 9), sharex=True, gridspec_kw={"height_ratios": [1.3, 1, 0.8]})
    fig.patch.set_facecolor("white")
    panels = (
        ("Host memory backing each group (summed Firecracker RSS)", "rss"),
        ("Memory the guests were using (total - available - balloon, summed per group)", "in_use"),
        ("Memory held by the managed group's balloons (summed balloon_actual_mib)", "balloon"),
    )
    end_in_range = minutes and series["end_minute"] <= minutes[-1]
    for ax, (title, key) in zip(axes, panels):
        ax.set_title(title, loc="left", fontsize=10.5, color=INK, pad=6)
        ax.grid(axis="y", color=GRID, linewidth=0.8)
        ax.set_axisbelow(True)
        for side in ("top", "right"):
            ax.spines[side].set_visible(False)
        for side in ("left", "bottom"):
            ax.spines[side].set_color(GRID)
        ax.tick_params(colors=MUTED, labelsize=8.5, length=0)
        ax.set_ylabel("MiB", color=MUTED, fontsize=8.5)
        ax.axvline(series["live_minute"], color=MUTED, linestyle="--", linewidth=0.9)
        if end_in_range:
            ax.axvline(series["end_minute"], color=MUTED, linestyle=":", linewidth=0.9)
        if key == "balloon":
            values = series["balloon_M"]
            ax.plot(*_drop_nan(minutes, values), color=BALLOON_COLOR, linewidth=1.3)
        else:
            ends = []
            static_label = f"static ({vm_span(series.get('static_vms', STATIC_VMS))})"
            managed_label = f"MemoryOS ({vm_span(series.get('managed_vms', MANAGED_VMS))})"
            for name, label, color in (("S", static_label, STATIC_COLOR), ("M", managed_label, MANAGED_COLOR)):
                xs, ys = _drop_nan(minutes, series[f"{key}_{name}"])
                ax.plot(xs, ys, color=color, linewidth=1.3, label=label)
                if xs:
                    ends.append((ys[-1], xs[-1], "static" if name == "S" else "MemoryOS", color))
            _end_labels(ax, ends)
            ax.legend(loc="lower right", frameon=False, fontsize=8.5)
        # Room above the data for the go-live and end-of-Phase-2 labels.
        ax.set_ylim(0, max(ax.get_ylim()[1], 1) * 1.12)
    top = axes[0]
    top.annotate("MemoryOS live", (series["live_minute"], 1), xycoords=("data", "axes fraction"),
                 xytext=(4, -2), textcoords="offset points", va="top", fontsize=8.5, color=MUTED)
    if end_in_range:
        top.annotate("end of Phase 2", (series["end_minute"], 1), xycoords=("data", "axes fraction"),
                     xytext=(-4, -2), textcoords="offset points", va="top", ha="right", fontsize=8.5, color=MUTED)
    axes[-1].set_xlabel("minutes since the microVMs booted (first sample)", color=MUTED, fontsize=8.5)
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)


def _drop_nan(xs, ys):
    pairs = [(x, y) for x, y in zip(xs, ys) if not is_nan(y)]
    return [p[0] for p in pairs], [p[1] for p in pairs]


def _end_labels(ax, ends):
    """Name each line at its last point; nudge the two labels apart when they would touch."""
    if not ends:
        return
    low, high = ax.get_ylim()
    close = len(ends) == 2 and abs(ends[0][0] - ends[1][0]) < 0.05 * max(high - low, 1)
    ordered = sorted(ends, key=lambda e: e[0])
    for index, (y, x, text, color) in enumerate(ordered):
        shift = (-5 if index == 0 else 5) if close else 0
        ax.plot([x], [y], marker="o", markersize=3.5, color=color)
        ax.annotate(text, (x, y), xytext=(6, shift), textcoords="offset points", va="center", fontsize=8.5,
                    color=INK)


def run(csv_path, live_start, out_dir, live_minutes=60, serial_dir=None, agent_log=None, agent_log_utc_offset=None,
        chart=True, static_vms=STATIC_VMS, managed_vms=MANAGED_VMS, run_name=None):
    """Read the inputs, analyse, and write results.json, summary.md and paired-run.png. Returns the results.

    run_name goes in summary.md's heading and in results.json as inputs.run_name. When it is None the heading
    says DEFAULT_RUN_NAME and results.json leaves run_name out, so the output matches the script before the option.
    """
    static_vms, managed_vms = check_groups(static_vms, managed_vms)
    rows = load_rows(csv_path)
    serial_logs = load_serial_logs(serial_dir, static_vms + managed_vms) if serial_dir else None
    agent_text = Path(agent_log).read_bytes().decode("utf-8", errors="replace") if agent_log else None
    results, series = analyze(rows, live_start, live_minutes, serial_logs, agent_text, agent_log_utc_offset,
                              static_vms, managed_vms)
    results["inputs"].update({
        "csv": str(csv_path), "serial_dir": None if serial_dir is None else str(serial_dir),
        "agent_log": None if agent_log is None else str(agent_log),
    })
    if run_name is not None:
        results["inputs"]["run_name"] = parse_run_name(run_name)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / "results.json").write_text(json.dumps(clean_for_json(results), indent=2) + "\n")
    (out / "summary.md").write_text(render_summary(results, csv_path))
    if chart:
        write_chart(series, out / "paired-run.png")
    return results


def main(argv=None):
    parser = argparse.ArgumentParser(description="Pre-registered analysis of the paired Firecracker run (Run C).")
    parser.add_argument("--csv", required=True, help="recorder CSV with all 8 microVMs")
    parser.add_argument("--live-start", required=True, type=parse_live_start,
                        help="when the managed agent went live: ISO UTC (2026-12-01T09:10:00Z) or an epoch")
    parser.add_argument("--live-minutes", type=float, default=60, help="length of Phase 2 in minutes (default 60)")
    parser.add_argument("--serial-dir", help="folder with vm-000N/serial.log or vm-000N.log")
    parser.add_argument("--agent-log", help="the managed agent's log (optional)")
    parser.add_argument("--agent-log-utc-offset", type=float,
                        help="hours the agent log's clock is ahead of UTC, for example -6; inferred if omitted")
    parser.add_argument("--out", required=True, help="folder for results.json, summary.md and paired-run.png")
    parser.add_argument("--no-chart", action="store_true", help="skip paired-run.png")
    parser.add_argument("--static-vms", type=parse_vm_list, default=STATIC_VMS,
                        help=f"the static group S, comma-separated (default {','.join(STATIC_VMS)})")
    parser.add_argument("--managed-vms", type=parse_vm_list, default=MANAGED_VMS,
                        help=f"the managed group M, comma-separated and paired with S by position "
                             f"(default {','.join(MANAGED_VMS)})")
    parser.add_argument("--run-name", type=parse_run_name,
                        help=f"the run's name for summary.md's heading, also stored in results.json as "
                             f"inputs.run_name, for example 'Run D' (default: the heading says {DEFAULT_RUN_NAME} "
                             f"and results.json has no run_name)")
    args = parser.parse_args(argv)
    if args.live_minutes <= 0:
        parser.error("--live-minutes must be positive")
    try:
        check_groups(args.static_vms, args.managed_vms)
    except ValueError as err:
        parser.error(str(err))
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    try:
        results = run(args.csv, args.live_start, args.out, args.live_minutes, args.serial_dir, args.agent_log,
                      args.agent_log_utc_offset, chart=not args.no_chart, static_vms=args.static_vms,
                      managed_vms=args.managed_vms, run_name=args.run_name)
    except (OSError, ValueError) as err:
        log.error("%s", err)
        return 1
    verdict = results["verdict"]
    print(f"verdict: {verdict['verdict']}")
    for reason in verdict["reasons"]:
        print(f"  {reason}")
    print(f"wrote {Path(args.out) / 'summary.md'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
