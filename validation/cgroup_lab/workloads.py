"""Real workloads for the cgroup lab. Runs inside a container (Python 3, numpy, pandas).

Each kind is an ordinary program with real allocator, garbage-collector, and
page-cache behaviour. The schedule (when bursts happen, how big jobs are) comes
from a seeded random generator so every controller faces the same sequence.
Every completed operation prints one JSON line: {"t": seconds, "op": name, "ms": latency}.

Usage: python3 workloads.py <kind> --seed N --duration SECONDS
"""

import argparse
import gc
import io
import json
import os
import sys
import time

import numpy as np
import pandas as pd

MIB = 1024 * 1024
START = time.monotonic()


def log(op, started):
    print(json.dumps({"t": round(time.monotonic() - START, 3), "op": op, "ms": round((time.monotonic() - started) * 1000, 3)}), flush=True)


def elapsed():
    return time.monotonic() - START


def frame(rng, rows, cols=6):
    data = {f"c{i}": rng.random(rows) for i in range(cols)}
    data["key"] = rng.integers(0, max(rows // 50, 1), rows)
    return pd.DataFrame(data)


def web(rng, duration):
    """Request handler with a session cache whose size follows a traffic cycle, plus traffic spikes."""
    users = frame(rng, 200_000, cols=4)
    cache = {}
    while elapsed() < duration:
        phase = elapsed() / duration
        target_sessions = int(3000 + 9000 * (0.5 + 0.5 * np.sin(2 * np.pi * 1.5 * phase)))
        if rng.random() < 0.01:  # a traffic spike
            target_sessions += 8000
        burst = int(rng.integers(20, 60))
        for _ in range(burst):
            started = time.monotonic()
            uid = int(rng.integers(0, len(users)))
            if uid not in cache:
                cache[uid] = np.frombuffer(rng.bytes(16 * 1024), dtype=np.uint8).copy()
            row = users.iloc[uid % len(users)]
            _ = json.dumps({"id": uid, "score": float(row["c0"] + cache[uid][:64].mean())})
            log("request", started)
        while len(cache) > target_sessions:
            cache.pop(next(iter(cache)))
        time.sleep(0.05)


def batch_etl(rng, duration):
    """Idle, then a pandas job (build, group, join, sort), then release."""
    while elapsed() < duration:
        time.sleep(float(rng.uniform(8, 25)))
        rows = int(min(rng.lognormal(np.log(900_000), 0.5), 2_400_000))
        started = time.monotonic()
        left = frame(rng, rows)
        right = left.groupby("key").agg({"c0": "mean", "c1": "sum"}).reset_index()
        joined = left.merge(right, on="key", suffixes=("", "_agg")).sort_values("c2")
        _ = float(joined["c0_agg"].sum())
        del left, right, joined
        gc.collect()
        log("job", started)


def ml_inference(rng, duration):
    """Serve predictions from an in-memory model; occasionally load a bigger or smaller model."""
    size = int(rng.integers(140, 220))
    model = rng.standard_normal((size * MIB // 8 // 512, 512))
    while elapsed() < duration:
        if rng.random() < 0.004:  # load a new model version
            started = time.monotonic()
            size = int(rng.integers(120, 380))
            model = None
            gc.collect()
            model = rng.standard_normal((size * MIB // 8 // 512, 512))
            log("model_load", started)
        started = time.monotonic()
        batch = rng.standard_normal((32, 512))
        _ = (model[: 4096] @ batch.T).sum()
        log("inference", started)
        time.sleep(0.02)


def ci_build(rng, duration):
    """Compile step accumulates objects (a ramp), link step concatenates, then everything is freed."""
    while elapsed() < duration:
        objects = []
        steps = int(rng.integers(10, 25))
        for _ in range(steps):
            started = time.monotonic()
            source = "\n".join(f"def f{i}(x):\n    return x * {i} + {rng.integers(1, 99)}" for i in range(400))
            code = compile(source, "<generated>", "exec")
            objects.append((code, rng.random(int(rng.integers(6, 14)) * MIB // 8)))
            log("compile", started)
            time.sleep(float(rng.uniform(0.3, 1.0)))
        started = time.monotonic()
        _ = np.concatenate([o[1] for o in objects])
        log("link", started)
        del objects, _
        gc.collect()
        time.sleep(float(rng.uniform(2, 8)))


def agent_sandbox(rng, duration):
    """Mostly idle; tool runs arrive in bursts with heavy-tailed memory (sorts, CSV parsing, FFTs)."""
    scratch = []
    while elapsed() < duration:
        time.sleep(float(rng.exponential(9)))
        started = time.monotonic()
        mb = int(min(40 * (1 + rng.pareto(1.6)), 520))
        tool = int(rng.integers(0, 3))
        # Each tool needs a multiple of its input in memory (an FFT keeps input and output,
        # a DataFrame carries overhead), so cap the input to fit the container's 1 GiB with room.
        mb = min(mb, (480, 400, 260)[tool])
        if tool == 0:
            arr = rng.random(mb * MIB // 8)
            arr.sort()
        elif tool == 1:
            df = frame(rng, mb * MIB // 64, cols=6)
            csv = df.head(20_000).to_csv(index=False)
            _ = pd.read_csv(io.StringIO(csv))
            arr = df
        else:
            arr = np.fft.rfft(rng.random(mb * MIB // 8))
        scratch.append(arr)
        time.sleep(float(rng.uniform(1, 6)))
        scratch.clear()
        gc.collect()
        log("tool_run", started)


def idle(rng, duration):
    """A parked interpreter with libraries loaded and a heartbeat."""
    while elapsed() < duration:
        started = time.monotonic()
        _ = sum(range(1000))
        log("heartbeat", started)
        time.sleep(1.0)


def leaky(rng, duration):
    """A long-lived service with an unbounded cache that grows until it restarts."""
    cache, total = [], 0
    limit = int(rng.integers(380, 480)) * MIB
    while elapsed() < duration:
        started = time.monotonic()
        item = rng.bytes(int(rng.integers(256, 768)) * 1024)
        cache.append(item)
        total += len(item)
        if total > limit:
            cache, total = [], 0
            gc.collect()
            log("restart", started)
        log("request", started)
        time.sleep(0.25)


def cache_reader(rng, duration):
    """Writes a large file once, then reads it in chunks: hot data lives in the page cache."""
    path = "/tmp/dataset.bin"
    size_mb = 420
    with open(path, "wb") as handle:
        for _ in range(size_mb):
            handle.write(rng.bytes(MIB))
    hot = int(size_mb * 0.6)
    with open(path, "rb") as handle:
        while elapsed() < duration:
            started = time.monotonic()
            offset = int(rng.integers(0, hot)) if rng.random() < 0.9 else int(rng.integers(0, size_mb))
            handle.seek(offset * MIB)
            _ = handle.read(MIB)
            log("read", started)
            time.sleep(0.02)
    os.remove(path)


KINDS = {
    "web": web,
    "batch_etl": batch_etl,
    "ml_inference": ml_inference,
    "ci_build": ci_build,
    "agent_sandbox": agent_sandbox,
    "idle": idle,
    "leaky": leaky,
    "cache_reader": cache_reader,
}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("kind", choices=sorted(KINDS))
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--duration", type=float, default=240)
    args = parser.parse_args()
    rng = np.random.default_rng(args.seed)
    KINDS[args.kind](rng, args.duration)
    print(json.dumps({"t": round(elapsed(), 3), "op": "done", "ms": 0}), flush=True)


if __name__ == "__main__":
    sys.exit(main())
