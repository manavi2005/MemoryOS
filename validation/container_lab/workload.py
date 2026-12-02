#!/usr/bin/env python3
"""workload.py: memory use on a repeatable schedule, inside a Docker container.

A Python port of validation/firecracker_lab/guest_workload.sh for the container
lab. It has the same seven profiles (web, batch, ml_inference, ci_build,
agent_sandbox, idle, leaky), with the same shapes and percentages, and the same
time anchoring. Sizes are percentages of the container's memory.max, read from
/sys/fs/cgroup/memory.max inside the container (or MEMORYOS_TOTAL_MIB, or
--total-mib). The schedules were written for this lab. They are not recordings
of real services: the memory is really used, the shape of the demand is invented.

Timing. Steps follow a planned clock that counts seconds from the moment the
workload started. Each step is planned to start when the one before it is planned
to end. A step that would start early waits for its planned start; a step that is
due or overdue starts at once. A step that uses memory fills its buffer, holds it
until its planned end, and then frees it (at once if the fill finished late). So a
slow fill does not push every later step back, and the same seed gives the same
demand over time as long as the fills keep up. late_s in the log shows how far
behind plan a step started.

Differences from the guest script:
- Python's random generator replaces bash's, so a seed gives a different (but
  repeatable) schedule than in the Firecracker guests.
- One process holds both the base and the step, in private anonymous memory
  (counted as anon in the container's memory.stat). The profiles peak at about
  75% of memory.max, so a container with its full allocation should not reach
  its own limit.
- The leaky profile is on the planned clock too.
- --speed N divides every duration by N, to show a whole cycle in a short demo.
  A run at --speed above 1 has a compressed shape; say so when you show it.

The memory is touched page by page when it is filled, so it is really resident.
Lowering the container's memory.high below what it holds does not free that
memory (there is no swap in the lab VM); the kernel throttles the container instead.

Log lines go to stdout (docker logs). The numbers below are made up:
    memoryos-workload vm=ct-web t=0.0 profile=web start seed=11 total_mib=640 speed=1 plan=0
    memoryos-workload vm=ct-web t=95.1 profile=web step=spike mib=128 secs=30 base_mib=256 result=ok planned_start=60.0 fill_s=0.05 late_s=0.00
    memoryos-cgroup vm=ct-web t=100.0 current_mib=402 high=max max_mib=640 anon_mib=389 file_mib=2
t is seconds since the workload started; planned_start is in seconds on the
planned clock (already divided by --speed).

Preview a schedule without allocating anything:
    python3 workload.py --profile batch --seed 12 --total-mib 768 --plan 20

Standard library only.
"""

from __future__ import annotations

import argparse
import mmap
import os
import random
import signal
import sys
import threading
import time

PROFILES = ("web", "batch", "ml_inference", "ci_build", "agent_sandbox", "idle", "leaky")
MIB = 1 << 20
REPORT_EVERY_SECONDS = 10.0


# --------------------------------------------------------------------------
# Schedules (the same profiles as guest_workload.sh)
# --------------------------------------------------------------------------


class Schedule:
    """Yields the events of one profile: ("base", mib), ("step", label, mib, secs),
    ("leak", start_mib, step_mib, every_s, cap_mib) and ("pause", secs)."""

    def __init__(self, profile, seed, total_mib):
        if profile not in PROFILES:
            raise ValueError(f"unknown profile {profile!r}; use one of: {', '.join(PROFILES)}")
        self.profile = profile
        self.rng = random.Random(seed)
        self.total_mib = int(total_mib)

    def rand(self, low, high):
        return self.rng.randint(low, high)

    def pct(self, percent):
        return self.total_mib * percent // 100

    def events(self):
        return getattr(self, f"_{self.profile}")()

    def _web(self):  # steady service: base 35-45%, small noise, a spike now and then
        yield ("base", self.pct(self.rand(35, 45)))
        while True:
            if self.rand(1, 6) == 1:
                mib = self.pct(self.rand(15, 22))
                yield ("step", "spike", mib, self.rand(20, 40))
            else:
                mib = self.pct(self.rand(0, 8))
                yield ("step", "noise", mib, self.rand(30, 60))

    def _ml_inference(self):  # a loaded model: base 50-60%, rare spikes
        yield ("base", self.pct(self.rand(50, 60)))
        while True:
            if self.rand(1, 10) == 1:
                mib = self.pct(self.rand(10, 15))
                yield ("step", "spike", mib, self.rand(30, 60))
            else:
                mib = self.pct(self.rand(0, 4))
                yield ("step", "noise", mib, 60)

    def _batch(self):  # idle, then a big job, again and again
        yield ("base", self.pct(5))
        while True:
            yield ("step", "idle", 0, self.rand(120, 300))
            mib = self.pct(self.rand(45, 70))
            yield ("step", "job", mib, self.rand(60, 180))

    def _ci_build(self):  # sawtooth: memory climbs through six build steps, then drops
        yield ("base", self.pct(3))
        while True:
            for s in range(1, 7):
                mib = self.pct(8 + s * 9)
                yield ("step", f"build-{s}", mib, self.rand(15, 25))
            yield ("step", "idle", 0, self.rand(60, 120))

    def _agent_sandbox(self):  # mostly idle, sudden tool runs that need a lot for a short time
        yield ("base", self.pct(8))
        while True:
            yield ("step", "idle", 0, self.rand(60, 300))
            mib = self.pct(self.rand(25, 50))
            yield ("step", "burst", mib, self.rand(20, 90))

    def _idle(self):  # parked container
        yield ("base", self.pct(5))
        while True:
            yield ("step", "idle", 0, 300)

    def _leaky(self):  # grows 1% every 30 s from 20% to 75%, then "restarts"
        start, step, cap = self.pct(20), max(self.pct(1), 1), self.pct(75)
        while True:
            yield ("leak", start, step, 30, cap)
            yield ("pause", 10)


# --------------------------------------------------------------------------
# Memory that is really used
# --------------------------------------------------------------------------


def fill(mib):
    """MIB of private anonymous memory with every page written, or None for 0."""
    if mib <= 0:
        return None
    # MAP_PRIVATE: anonymous private memory counts as anon in memory.stat
    # (the default MAP_SHARED would be shmem, counted as page cache).
    block = mmap.mmap(-1, mib * MIB, flags=mmap.MAP_PRIVATE)
    chunk = b"\x01" * MIB
    for _ in range(mib):
        block.write(chunk)
    return block


def free(block):
    if block is not None:
        block.close()  # munmap: the memory goes back to the kernel at once


def write_cold_cache(mib, path="/tmp/memoryos-cold-cache.bin"):
    """Write MIB of file data once and never read it again: clean, inactive page cache.

    Like a log or a downloaded artifact a service no longer reads. The page
    cache is charged to the container, counts in memory.current, and is not in
    the working set, so it is the part a lower memory.high can take back.
    Returns the seconds the write took.
    """
    began = time.monotonic()
    chunk = os.urandom(MIB)
    with open(path, "wb") as handle:
        for _ in range(mib):
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())  # written back, so the pages are clean and can be dropped at once
    return time.monotonic() - began


# --------------------------------------------------------------------------
# The runner
# --------------------------------------------------------------------------


class Runner:
    def __init__(self, vm, profile, total_mib, speed, out=sys.stdout):
        self.vm = vm
        self.profile = profile
        self.total_mib = total_mib
        self.speed = float(speed)
        self.out = out
        self.started = time.monotonic()
        self.planned = 0.0  # seconds on the planned clock, before --speed
        self.base = None
        self.base_mib = 0

    def now(self):
        return time.monotonic() - self.started

    def log(self, text):
        self.out.write(f"memoryos-workload vm={self.vm} t={self.now():.1f} profile={self.profile} {text}\n")
        self.out.flush()

    def at(self, planned_seconds):
        """Seconds since start at which a planned time falls, with --speed applied."""
        return planned_seconds / self.speed

    def sleep_until(self, when):
        while True:
            remaining = when - self.now()
            if remaining <= 0:
                return
            time.sleep(min(remaining, 5.0))

    def set_base(self, mib):
        began = self.now()
        free(self.base)
        self.base = fill(mib)
        self.base_mib = mib
        self.log(f"step=base mib={mib} result=started fill_s={self.now() - began:.2f}")

    def step(self, label, mib, secs):
        planned_start, planned_end = self.at(self.planned), self.at(self.planned + secs)
        now = self.now()
        late = max(0.0, now - planned_start)
        self.sleep_until(planned_start)
        began = self.now()
        block, fill_s = None, 0.0
        if mib > 0:
            block = fill(mib)
            fill_s = self.now() - began
        self.sleep_until(planned_end)
        free(block)
        self.log(
            f"step={label} mib={mib} secs={secs} base_mib={self.base_mib} result=ok "
            f"planned_start={planned_start:.1f} fill_s={fill_s:.2f} late_s={late:.2f}"
        )
        self.planned += secs

    def leak(self, start, step_mib, every, cap):
        secs = (cap - start) // step_mib * every + every
        begin = self.planned
        self.sleep_until(self.at(begin))
        blocks, held = [fill(start)], start
        k = 1
        while held + step_mib <= cap:
            self.sleep_until(self.at(begin + k * every))
            blocks.append(fill(step_mib))
            held += step_mib
            self.log(f"step=leak held_mib={held}")
            k += 1
        self.sleep_until(self.at(begin + secs))
        for block in blocks:
            free(block)
        self.log(f"step=leak-restart cap_mib={cap} result=ok planned_start={self.at(begin):.1f}")
        self.planned += secs

    def pause(self, secs):
        self.planned += secs
        self.sleep_until(self.at(self.planned))

    def run(self, events):
        for event in events:
            kind = event[0]
            if kind == "base":
                self.set_base(event[1])
            elif kind == "step":
                self.step(*event[1:])
            elif kind == "leak":
                self.leak(*event[1:])
            elif kind == "pause":
                self.pause(event[1])


def plan(schedule, steps, vm, out=sys.stdout):
    """Print the first `steps` events with their planned start, allocating nothing."""
    planned, printed = 0, 0
    for event in schedule.events():
        kind = event[0]
        if kind == "base":
            out.write(f"memoryos-workload vm={vm} t={planned} profile={schedule.profile} base mib={event[1]} plan\n")
            continue
        if kind == "step":
            _, label, mib, secs = event
            out.write(f"memoryos-workload vm={vm} t={planned} profile={schedule.profile} step={label} mib={mib} secs={secs} plan\n")
        elif kind == "leak":
            _, start, step_mib, every, cap = event
            secs = (cap - start) // step_mib * every + every
            out.write(
                f"memoryos-workload vm={vm} t={planned} profile={schedule.profile} step=leak start_mib={start} "
                f"step_mib={step_mib} every_s={every} cap_mib={cap} secs={secs} plan\n"
            )
        else:
            secs = event[1]
        planned += secs
        printed += 1
        if printed >= steps:
            return


# --------------------------------------------------------------------------
# What the container's own cgroup says, every 10 seconds
# --------------------------------------------------------------------------


def _read(path):
    try:
        with open(path) as handle:
            return handle.read().strip()
    except OSError:
        return None


def report_cgroup(runner, stop, root="/sys/fs/cgroup"):
    """Log the container's own cgroup (its private cgroup namespace) to compare with the agent's view."""
    while not stop.wait(REPORT_EVERY_SECONDS):
        current, high, limit = _read(f"{root}/memory.current"), _read(f"{root}/memory.high"), _read(f"{root}/memory.max")
        stat = {}
        for line in (_read(f"{root}/memory.stat") or "").splitlines():
            name, _, value = line.partition(" ")
            if value.isdigit():
                stat[name] = int(value)
        if current is None or not current.isdigit():
            continue

        def mib(text):
            return "max" if text in (None, "max") else str(int(text) // MIB)

        runner.out.write(
            f"memoryos-cgroup vm={runner.vm} t={runner.now():.1f} current_mib={int(current) // MIB} "
            f"high={mib(high)} max_mib={mib(limit)} anon_mib={stat.get('anon', 0) // MIB} "
            f"file_mib={stat.get('file', 0) // MIB}\n"
        )
        runner.out.flush()


def total_from_environment(root="/sys/fs/cgroup"):
    """The container's memory.max in MiB, or the node's MemTotal when the container has no limit."""
    env = os.environ.get("MEMORYOS_TOTAL_MIB")
    if env:
        return int(env)
    text = _read(f"{root}/memory.max")
    if text and text.isdigit():
        return int(text) // MIB
    for line in (_read("/proc/meminfo") or "").splitlines():
        if line.startswith("MemTotal:"):
            return int(line.split()[1]) // 1024
    raise SystemExit("cannot find the memory size: set MEMORYOS_TOTAL_MIB or --total-mib")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Use memory on a seeded, time-anchored schedule (container lab).")
    parser.add_argument("--profile", required=True, choices=PROFILES)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--vm", default=os.environ.get("HOSTNAME", "container"), help="name used in the log")
    parser.add_argument("--total-mib", type=int, default=None, help="size the percentages refer to (default: memory.max)")
    parser.add_argument("--speed", type=float, default=1.0, help="divide every duration by this (default 1)")
    parser.add_argument("--plan", type=int, default=0, metavar="N", help="print the first N steps and exit")
    parser.add_argument(
        "--cold-cache-pct", type=int, default=0,
        help="write a file of this share of memory.max once at start and never read it (default 0)",
    )
    args = parser.parse_args(argv)
    if not 0.1 <= args.speed <= 100:
        parser.error("--speed must be between 0.1 and 100")
    if not 0 <= args.cold_cache_pct <= 80:
        parser.error("--cold-cache-pct must be between 0 and 80")
    total = args.total_mib or total_from_environment()
    if total < 64:
        parser.error(f"the memory size looks wrong: {total} MiB")
    schedule = Schedule(args.profile, args.seed, total)
    if args.plan:
        plan(schedule, args.plan, args.vm)
        return 0

    def stop_now(signum, frame):  # PID 1 in a container ignores signals it has no handler for
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop_now)
    signal.signal(signal.SIGINT, stop_now)
    cache_line = ""
    if args.cold_cache_pct:  # before the planned clock starts, so the write does not make step 1 late
        cache_mib = total * args.cold_cache_pct // 100
        cache_line = f"step=cold-cache mib={cache_mib} result=written write_s={write_cold_cache(cache_mib):.2f}"
    runner = Runner(args.vm, args.profile, total, args.speed)
    runner.log(f"start seed={args.seed} total_mib={total} speed={args.speed:g} cold_cache_pct={args.cold_cache_pct} plan=0")
    if cache_line:
        runner.log(cache_line)
    stop = threading.Event()
    threading.Thread(target=report_cgroup, args=(runner, stop), daemon=True).start()
    try:
        runner.run(schedule.events())
    finally:
        stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
