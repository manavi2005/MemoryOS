"""Closed-loop test of MemoryOS on a real Linux kernel, with real programs.

Each workload runs in a Docker container whose cgroup memory.max is its
"VM size". A privileged helper reads the real cgroup v2 counters (memory in
use, anonymous memory, page cache, pressure-stall time, OOM events) and sets
memory.high, the kernel's soft limit: above it the kernel reclaims page cache
and throttles the workload, but never kills it. That is the same control
problem a balloon with deflate-on-OOM solves.

The same workloads, with the same seeds, run once per controller: static
(no reclaim), the reactive balloon baseline, and MemoryOS with the trained
forecaster (which never saw this data). Everything reported is measured: kernel
stall time, OOM kills, memory reclaimed, and the programs' own operation latency.

Usage (from the repository root, Docker running):
    python validation/cgroup_lab/run_lab.py [--duration 240] [--tick 2]
Results go to docs/validation/cgroup-lab/.
"""

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

import django  # noqa: E402

django.setup()

from engine.strategies import build_strategy  # noqa: E402
from engine.types import HISTORY_TICKS, HostConfig, Observation, VMSpec  # noqa: E402
from intelligence.forecasting_service import get_forecaster  # noqa: E402

IMAGE = "research-flink-py:latest"
MIB = 1024 * 1024
PREFIX = "mos-lab"
OUT = ROOT / "docs" / "validation" / "cgroup-lab"

# (name, workload kind, engine family, seed, memory.max in MiB)
WORKLOADS = [
    ("web", "web", "web", 11, 768),
    ("etl", "batch_etl", "batch", 12, 1024),
    ("model", "ml_inference", "ml_inference", 13, 768),
    ("build", "ci_build", "ci_build", 14, 1024),
    ("sandbox", "agent_sandbox", "agent_sandbox", 15, 1024),
    ("parked", "idle", "idle", 16, 384),
    ("leaky", "leaky", "leaky", 17, 768),
    ("reader", "cache_reader", "web", 18, 768),
]
MIN_LIMIT_MIB = 128
INFLATE_RATE_MIB = 256  # the most memory.high may drop per tick
SQUEEZE_STALL_FRACTION = 0.02  # a tick with more than 2% stall time counts as squeezed
EMERGENCY_STALL_FRACTION = 0.30  # deflate-on-OOM analogue: lift the limit at once
REFAULT_SQUEEZE_FRACTION = 0.02  # refaulting more than 2% of the limit in one tick counts as squeezed

CONTROLLERS = {
    "static": lambda forecaster: build_strategy("static"),
    "reactive_balloon": lambda forecaster: build_strategy("reactive_balloon"),
    "pressure_feedback": lambda forecaster: build_strategy("pressure_feedback"),
    "memoryos": lambda forecaster: build_strategy(
        "memoryos", forecaster=forecaster, risk_budget=0.02, headroom_pct=10.0,
        min_vm_mib=MIN_LIMIT_MIB, max_step_mib=128,
    ),
}


def docker(*args, check=True, capture=True):
    result = subprocess.run(["docker", *args], capture_output=capture, text=True, timeout=120)
    if check and result.returncode != 0:
        raise RuntimeError(f"docker {' '.join(args[:3])} failed: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def cleanup():
    names = docker("ps", "-a", "--filter", f"name={PREFIX}", "--format", "{{.Names}}", check=False)
    for name in filter(None, names.splitlines()):
        docker("rm", "-f", name, check=False)


class Helper:
    """The privileged cgroup reader/writer, driven over a pipe."""

    def __init__(self):
        docker(
            "run", "-d", "--name", f"{PREFIX}-helper", "--privileged", "--cgroupns=host",
            "-v", f"{HERE}:/lab:ro", "--entrypoint", "sleep", IMAGE, "infinity",
        )
        self.proc = subprocess.Popen(
            ["docker", "exec", "-i", f"{PREFIX}-helper", "python3", "-u", "/lab/cgroup_agent.py"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
        )

    def call(self, line):
        self.proc.stdin.write(line + "\n")
        self.proc.stdin.flush()
        reply = json.loads(self.proc.stdout.readline())
        if isinstance(reply, dict) and "error" in reply and len(reply) == 1:
            raise RuntimeError(reply["error"])
        return reply

    def close(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)


def start_workloads(duration, seed_offset=0):
    ids = []
    for name, kind, _family, seed, alloc in WORKLOADS:
        seed += seed_offset
        docker(
            "run", "-d", "--name", f"{PREFIX}-{name}", f"--memory={alloc}m", f"--memory-swap={alloc}m",
            "--cpus=0.7", "-v", f"{HERE}:/lab:ro", "--entrypoint", "python3", IMAGE,
            "-u", "/lab/workloads.py", kind, "--seed", str(seed), "--duration", str(duration),
        )
        ids.append(docker("inspect", "-f", "{{.Id}}", f"{PREFIX}-{name}"))
    return ids


def collect_ops(controller):
    rows = []
    for name, kind, *_ in WORKLOADS:
        text = docker("logs", f"{PREFIX}-{name}", check=False)
        for line in text.splitlines():
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                continue
            if record.get("op") != "done":
                rows.append({"controller": controller, "workload": name, "kind": kind, **record})
    return rows


def container_exit(name):
    """(oom_killed, exit_code, status) for a lab container, from Docker."""
    text = docker("inspect", "-f", "{{.State.OOMKilled}} {{.State.ExitCode}} {{.State.Status}}", f"{PREFIX}-{name}", check=False)
    parts = text.split()
    if len(parts) != 3:
        return False, None, "missing"
    return parts[0] == "true", int(parts[1]), parts[2]


def run_controller(controller, duration, tick_seconds, forecaster, helper, label=None, seed_offset=0,
                   inflate_rate=INFLATE_RATE_MIB, refault_signal=True):
    """One closed-loop run. Returns (per-tick rows, summary dict, op rows).

    A container that exits (for example OOM-killed at its own memory.max) is
    recorded and dropped from control; the run continues with the others.
    """
    label = label or controller
    cleanup_workloads()
    ids = start_workloads(duration, seed_offset)
    names = [w[0] for w in WORKLOADS]
    n = len(ids)
    specs = [VMSpec(vm_id=name, family=family, allocated_mib=alloc, min_mib=MIN_LIMIT_MIB)
             for name, _kind, family, _seed, alloc in WORKLOADS]
    allocated = np.array([s.allocated_mib for s in specs], dtype=float)
    mins = np.full(n, float(MIN_LIMIT_MIB))
    strategy = CONTROLLERS[controller](forecaster)
    strategy.reset(specs, HostConfig(capacity_mib=7000))
    limits = allocated.copy()
    for cid in ids:
        helper.call(f"SET {cid} max")

    alive = np.ones(n, dtype=bool)
    exits = {}
    last = [None] * n
    oom_events = np.zeros(n, dtype=int)
    history = []
    previous = None
    rows = []
    emergencies = 0
    tick_us = tick_seconds * 1e6
    started = time.monotonic()
    tick = 0
    stop_reason = "duration reached"
    while time.monotonic() - started < duration:
        tick_started = time.monotonic()
        live_ids = [cid for cid, ok in zip(ids, alive) if ok]
        reply = helper.call("READ " + " ".join(live_ids))
        for i, cid in enumerate(ids):
            if not alive[i]:
                continue
            stats_i = reply.get(cid, {"error": "missing"})
            if "error" in stats_i:
                alive[i] = False
                oom_killed, code, status = container_exit(names[i])
                exits[names[i]] = {"tick": tick, "seconds": round(time.monotonic() - started, 1),
                                   "oom_killed": oom_killed, "exit_code": code, "status": status}
            else:
                last[i] = stats_i
                oom_events[i] = max(oom_events[i], int(stats_i["oom_kill"]))
        if not alive.any():
            stop_reason = "all workloads exited"
            break
        stats = last
        anon = np.array([s["anon"] for s in stats]) / MIB
        active_file = np.array([s["active_file"] for s in stats]) / MIB
        current = np.array([s["current"] for s in stats]) / MIB
        estimate = anon + active_file  # working set: anonymous memory plus active page cache
        stall = np.array([s["some_total_us"] for s in stats], dtype=float)
        refault = np.array([s.get("refault_file", 0) for s in stats], dtype=float)
        stall_delta = np.where(alive, stall - previous["stall"], 0.0) if previous else np.zeros(n)
        # Refaults are counted in pages; 4 KiB pages on this kernel.
        refault_mib = np.where(alive, (refault - previous["refault"]) * 4096 / MIB, 0.0) if previous else np.zeros(n)
        previous = {"stall": stall, "refault": refault}
        squeezed = stall_delta > SQUEEZE_STALL_FRACTION * tick_us
        if refault_signal:
            # Evicted page cache that the program needed again is a squeeze the stall counter misses.
            squeezed |= refault_mib > REFAULT_SQUEEZE_FRACTION * np.maximum(limits, 1.0)
        history.append(estimate)
        history = history[-HISTORY_TICKS:]

        obs = Observation(
            tick=tick, allocated=allocated, min_mib=mins, latency_critical=np.zeros(n, dtype=bool),
            limit=limits.copy(), demand_estimate=estimate, history=np.array(history), squeezed=squeezed,
            shortfall_mib=np.where(squeezed, np.maximum(estimate - limits, refault_mib), 0.0),
            host_pressure=float(reply["_host"]["some_avg10"]), capacity_mib=7000, resident_mib=current,
        )
        decision = strategy.decide(obs)
        target = np.clip(np.asarray(decision.target_limit, dtype=float), mins, allocated)
        new_limits = limits + np.clip(target - limits, -inflate_rate, np.inf)
        emergency = alive & (stall_delta > EMERGENCY_STALL_FRACTION * tick_us)
        if emergency.any():
            emergencies += int(emergency.sum())
            new_limits = np.where(emergency, allocated, new_limits)
        for i, cid in enumerate(ids):
            if alive[i]:
                value = "max" if new_limits[i] >= allocated[i] - 0.5 else str(int(new_limits[i] * MIB))
                helper.call(f"SET {cid} {value}")
        upper = decision.forecast_upper
        for i, name in enumerate(names):
            if not alive[i]:
                continue
            rows.append({
                "controller": label, "tick": tick, "seconds": round(tick_started - started, 2), "workload": name,
                "allocated_mib": allocated[i], "limit_mib": round(limits[i], 1),
                "current_mib": round(current[i], 1), "anon_mib": round(anon[i], 1),
                "file_mib": round(stats[i]["file"] / MIB, 1), "estimate_mib": round(estimate[i], 1),
                "stall_ms": round(stall_delta[i] / 1000, 1), "refault_mib": round(refault_mib[i], 1),
                "squeezed": bool(squeezed[i]), "emergency": bool(emergency[i]), "oom_kill_total": int(oom_events[i]),
                "forecast_upper_mib": round(float(upper[i]), 1) if upper is not None else "",
            })
        limits = new_limits
        tick += 1
        time.sleep(max(0.0, tick_seconds - (time.monotonic() - tick_started)))

    observed_seconds = time.monotonic() - started
    # Let every workload finish its last operation, then gather what it measured and how it ended.
    time.sleep(3)
    ops = collect_ops(label)
    for i, name in enumerate(names):
        if name not in exits:
            oom_killed, code, status = container_exit(name)
            if oom_killed or code not in (0, None):  # a normal finish is not an exit worth reporting
                exits[name] = {"tick": tick, "seconds": round(observed_seconds, 1),
                               "oom_killed": oom_killed, "exit_code": code, "status": status}
    oom_kills = int(sum(max(int(oom_events[i]), 1 if exits.get(name, {}).get("oom_killed") else 0)
                        for i, name in enumerate(names)))
    misses = strategy.miss_stats()
    table = [r for r in rows if r["controller"] == label]
    by_tick = {}
    for r in table:
        by_tick.setdefault(r["tick"], []).append(r)
    summary = {
        "controller": label,
        "strategy": controller,
        "seed_offset": seed_offset,
        "inflate_rate_mib": inflate_rate,
        "refault_signal": refault_signal,
        "ticks": tick,
        "observed_seconds": round(observed_seconds, 1),
        "seconds_per_tick": observed_seconds / max(tick, 1),
        "stop_reason": stop_reason,
        "exits": exits,
        "limits_lowered_mib": float(np.mean([sum(r["allocated_mib"] - r["limit_mib"] for r in rs) for rs in by_tick.values()])) if by_tick else 0.0,
        "mean_used_mib": float(np.mean([sum(r["current_mib"] for r in rs) for rs in by_tick.values()])) if by_tick else 0.0,
        "stall_seconds_total": float(sum(r["stall_ms"] for r in table) / 1000),
        "refault_mib_total": float(sum(r["refault_mib"] for r in table)),
        "squeezed_share": float(np.mean([r["squeezed"] for r in table])) if table else 0.0,
        "emergency_deflates": emergencies,
        "oom_kills": oom_kills,
        "forecast_miss_rate": (misses[0] / misses[1]) if misses and misses[1] else None,
        "forecast_checks": int(misses[1]) if misses else None,
        "total_allocated_mib": float(allocated.sum()),
    }
    # Older reports read this name.
    summary["mean_reclaimed_mib"] = summary["limits_lowered_mib"]
    cleanup_workloads()
    return rows, summary, ops


def cleanup_workloads():
    for name, *_ in WORKLOADS:
        docker("rm", "-f", f"{PREFIX}-{name}", check=False)


def write_csv(path, rows):
    if not rows:
        return
    with open(path, "w", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=list(rows[0].keys()))
        writer.writeheader()
        writer.writerows(rows)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--duration", type=float, default=240)
    parser.add_argument("--tick", type=float, default=2.0)
    parser.add_argument("--controllers", default="static,reactive_balloon,memoryos",
                        help="Comma separated; repeat a name (static,static) for a noise check.")
    parser.add_argument("--seed-offset", type=int, default=0, help="Shift every workload seed for a repeat run.")
    parser.add_argument("--out", default=str(OUT), help="Output folder.")
    parser.add_argument("--no-refault-signal", action="store_true",
                        help="Count only pressure-stall time as a squeeze (the original lab's rule).")
    parser.add_argument("--inflate-rate", type=float, default=INFLATE_RATE_MIB,
                        help="Most MiB a limit may drop per tick, for every controller.")
    args = parser.parse_args()
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    forecaster = get_forecaster()
    print(f"forecaster: {'trained model' if forecaster else 'rolling-max fallback'}", flush=True)
    cleanup()
    helper = Helper()
    all_rows, summaries, all_ops = [], [], []
    try:
        seen = {}
        for controller in args.controllers.split(","):
            seen[controller] = seen.get(controller, 0) + 1
            label = controller if seen[controller] == 1 else f"{controller}#{seen[controller]}"
            print(f"running {label} for {args.duration:.0f} s ...", flush=True)
            rows, summary, ops = run_controller(
                controller, args.duration, args.tick, forecaster, helper, label=label, seed_offset=args.seed_offset,
                inflate_rate=args.inflate_rate, refault_signal=not args.no_refault_signal,
            )
            all_rows += rows
            all_ops += ops
            summaries.append(summary)
            print(json.dumps(summary), flush=True)
    finally:
        try:
            helper.close()
        except Exception:  # noqa: BLE001
            pass
        cleanup()
    write_csv(out / "ticks.csv", all_rows)
    write_csv(out / "operations.csv", all_ops)
    meta = {
        "image": IMAGE, "tick_seconds": args.tick, "duration_seconds": args.duration,
        "workloads": [{"name": n, "kind": k, "family": f, "seed": s, "memory_max_mib": a} for n, k, f, s, a in WORKLOADS],
        "forecaster": "trained quantile model (never trained on this data)" if forecaster else "rolling-max fallback",
        "squeeze_stall_fraction": SQUEEZE_STALL_FRACTION, "emergency_stall_fraction": EMERGENCY_STALL_FRACTION,
        "seed_offset": args.seed_offset,
    }
    (out / "summary.json").write_text(json.dumps({"meta": meta, "controllers": summaries}, indent=2) + "\n")
    print(f"wrote {out}", flush=True)


if __name__ == "__main__":
    main()
