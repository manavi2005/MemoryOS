"""Paired comparison: the k-th ETL job / sandbox tool run / build compile has the same seeded size in every run
with the same seed offset, so compare op k against op k of the static run(s). csv + numpy only."""

import csv
import sys
from collections import defaultdict
from pathlib import Path

import numpy as np

BASE = Path("/Users/manavichaudhry/Desktop/memoryos/MemoryOS/docs/validation/cgroup-lab")
SRC = {
    "original": BASE / "operations.csv",
    "aa_static": BASE / "repeats" / "aa_static" / "operations.csv",
    "seed100": BASE / "repeats" / "seed100" / "operations.csv",
    "reactive_rate128": BASE / "repeats" / "reactive_rate128" / "operations.csv",
    "static_seed100": BASE / "repeats" / "static_seed100" / "operations.csv",
    "seed200": BASE / "repeats" / "seed200" / "operations.csv",
}
SEED = {"original": 0, "aa_static": 0, "seed100": 100, "reactive_rate128": 0, "static_seed100": 100, "seed200": 200}
OPS = {"etl": "job", "sandbox": "tool_run", "build": "compile"}


def main():
    seqs = {}
    for run, path in SRC.items():
        if not path.exists():
            continue
        per = defaultdict(list)
        for r in csv.DictReader(open(path)):
            if OPS.get(r["workload"]) == r["op"]:
                per[(r["controller"], r["workload"])].append((float(r["t"]), float(r["ms"])))
        for (c, w), v in per.items():
            v.sort()
            seqs[(run, c, w)] = np.array([ms for _, ms in v])
    for seed in (0, 100, 200):
        statics = [k for k in seqs if SEED[k[0]] == seed and k[1].startswith("static")]
        ctrls = [k for k in seqs if SEED[k[0]] == seed and not k[1].startswith("static")]
        for w in OPS:
            st = [seqs[k] for k in statics if k[2] == w]
            if not st:
                continue
            for k in [k for k in ctrls if k[2] == w]:
                c = seqs[k]
                n = min(len(c), *(len(s) for s in st))
                base = np.median(np.stack([s[:n] for s in st]), axis=0)
                ratio = c[:n] / base
                # A/A spread for the same ops: max over static runs of op k / median
                aa = max(float(np.max(np.maximum(s[:n] / base, base / s[:n]))) for s in st) if len(st) > 1 else float("nan")
                print(f"seed {seed} {k[0]}/{k[1]} {w}: n={n} paired ratio median {np.median(ratio):.2f}, max {ratio.max():.2f}, "
                      f"ops >1.2x: {int((ratio > 1.2).sum())}, ops >2x: {int((ratio > 2).sum())}; static-vs-median worst {aa:.2f}; "
                      f"extra ms total {float((c[:n] - base).sum()):.0f}")
                if w != "build":
                    print("    ratios:", " ".join(f"{x:.2f}" for x in ratio))


if __name__ == "__main__":
    main()
