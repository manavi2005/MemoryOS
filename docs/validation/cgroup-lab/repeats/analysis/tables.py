"""Markdown tables for the repeats README. csv + numpy only. Every number comes from the run folders."""

import csv
import itertools
import json
import math
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path("/Users/manavichaudhry/Desktop/memoryos/MemoryOS")
BASE = ROOT / "docs" / "validation" / "cgroup-lab"
FOLDERS = [
    ("original", BASE),
    ("aa_static", BASE / "repeats" / "aa_static"),
    ("seed100", BASE / "repeats" / "seed100"),
    ("reactive_rate128", BASE / "repeats" / "reactive_rate128"),
    ("static_seed100", BASE / "repeats" / "static_seed100"),
    ("seed200", BASE / "repeats" / "seed200"),
]
PRIMARY_OP = {
    "web": "request", "etl": "job", "model": "inference", "build": "compile",
    "sandbox": "tool_run", "parked": "heartbeat", "leaky": "request", "reader": "read",
}
PCTS = (50, 95, 99)
HORIZON = 2
TOTAL_GIB = 6528 / 1024


def wilson(k, n, z=1.96):
    if n == 0:
        return (float("nan"), float("nan"))
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return (max(0.0, c - h), min(1.0, c + h))


def load():
    runs = {}
    for folder_name, folder in FOLDERS:
        if not (folder / "summary.json").exists():
            continue
        summary = json.loads((folder / "summary.json").read_text())
        ticks = list(csv.DictReader(open(folder / "ticks.csv")))
        ops = list(csv.DictReader(open(folder / "operations.csv")))
        seed = summary["meta"].get("seed_offset", 0)
        for s in summary["controllers"]:
            label = s["controller"]
            key = f"{folder_name}/{label}"
            t_rows = defaultdict(list)
            for r in ticks:
                if r["controller"] == label:
                    t_rows[r["workload"]].append(r)
            for w in t_rows:
                t_rows[w].sort(key=lambda r: int(r["tick"]))
            lat = defaultdict(list)
            last_t = defaultdict(float)
            for r in ops:
                if r["controller"] != label:
                    continue
                last_t[r["workload"]] = max(last_t[r["workload"]], float(r["t"]))
                if r["op"] == PRIMARY_OP.get(r["workload"]):
                    lat[r["workload"]].append(float(r["ms"]))
            runs[key] = {"s": s, "seed": s.get("seed_offset", seed), "rate": s.get("inflate_rate_mib", 256),
                         "strategy": s.get("strategy", label.split("#")[0]), "ticks": t_rows,
                         "lat": {w: np.array(v) for w, v in lat.items()}, "last_t": dict(last_t)}
    return runs


def misses(t_rows):
    m = c = 0
    for rows in t_rows.values():
        if not rows or rows[0]["forecast_upper_mib"] == "":
            return None
        est = np.array([float(r["estimate_mib"]) for r in rows])
        up = np.array([float(r["forecast_upper_mib"]) for r in rows])
        al = float(rows[0]["allocated_mib"])
        for t in range(len(rows) - HORIZON):
            c += 1
            m += int(min(est[t + 1 : t + 1 + HORIZON].max(), al) > up[t])
    return m, c


def p(v, q):
    return float(np.percentile(v, q)) if len(v) else float("nan")


def main():
    R = load()
    print("<!-- runs:", sorted(R), "-->\n")

    # Table A: run-level.
    print("| Run | Controller | Seed offset | Inflate cap MiB/tick | Ticks | Measured s/tick | Last op (s) | Limits lowered GiB (share) | Memory in use GiB | Stall s | Stall s/tick | Squeezed ticks | Emergency lifts | OOM kills (summary) | Forecast misses (Wilson 95%) |")
    print("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
    for key, d in R.items():
        s = d["s"]
        spt = s.get("seconds_per_tick")
        spt_txt = f"{spt:.2f}" if spt else "not recorded"
        last = max(d["last_t"].values()) if d["last_t"] else float("nan")
        mm = misses(d["ticks"])
        mtxt = "n/a"
        if mm:
            lo, hi = wilson(*mm)
            mtxt = f"{mm[0]}/{mm[1]} = {100*mm[0]/mm[1]:.2f}% ({100*lo:.1f} to {100*hi:.1f})"
        rec = s["mean_reclaimed_mib"] / 1024
        print(f"| {key.split('/')[0]} | {s['controller']} | {d['seed']} | {d['rate']:.0f} | {s['ticks']} | {spt_txt} | {last:.0f} | "
              f"{rec:.2f} ({100*rec/TOTAL_GIB:.0f}%) | {s['mean_used_mib']/1024:.2f} | {s['stall_seconds_total']:.1f} | "
              f"{s['stall_seconds_total']/max(s['ticks'],1):.3f} | {100*s['squeezed_share']:.2f}% | {s['emergency_deflates']} | {s['oom_kills']} | {mtxt} |")

    # Table A2: per workload stall seconds, for controllers that squeeze.
    print("\n| Run | Controller | " + " | ".join(PRIMARY_OP) + " |")
    print("|---|---|" + "---|" * len(PRIMARY_OP))
    for key, d in R.items():
        if d["strategy"] == "static":
            continue
        cells = []
        for w in PRIMARY_OP:
            rows = d["ticks"][w]
            st = sum(float(r["stall_ms"]) for r in rows) / 1000
            sq = sum(r["squeezed"] == "True" for r in rows)
            cells.append(f"{st:.1f} s / {sq}")
        print(f"| {key.split('/')[0]} | {d['s']['controller']} | " + " | ".join(cells) + " |")

    # Noise floor from seed-0 statics.
    statics0 = [k for k, d in R.items() if d["strategy"] == "static" and d["seed"] == 0]
    noise = {}
    print("\n<!-- seed-0 statics:", statics0, "-->")
    print("\n| Workload | Op | Count (3 static runs) | A/A p50 | A/A p95 | A/A p99 | Worst static pair p50 | p95 | p99 |")
    print("|---|---|---|---|---|---|---|---|---|")
    for w, op in PRIMARY_OP.items():
        aa = [R["aa_static/static#2"]["lat"][w], R["aa_static/static"]["lat"][w]]
        row = []
        for q in PCTS:
            row.append(p(aa[0], q) / p(aa[1], q))
        worst = []
        for q in PCTS:
            f = max(max(r, 1 / r) for r in (p(R[b]["lat"][w], q) / p(R[a]["lat"][w], q) for a, b in itertools.combinations(statics0, 2)))
            noise[(w, q)] = f
            worst.append(f)
        counts = "/".join(str(len(R[k]["lat"][w])) for k in statics0)
        print(f"| {w} | {op} | {counts} | {row[0]:.2f} | {row[1]:.2f} | {row[2]:.2f} | x{worst[0]:.2f} | x{worst[1]:.2f} | x{worst[2]:.2f} |")

    # Latency vs static, per seed group.
    def vs_static(key, static_keys):
        out = {}
        for w in PRIMARY_OP:
            for q in PCTS:
                rs = [p(R[key]["lat"][w], q) / p(R[s]["lat"][w], q) for s in static_keys]
                out[(w, q)] = (min(rs), max(rs))
        return out

    def fmt_range(lo, hi, f):
        flag = ""
        if lo > f:
            flag = " **"
        elif hi < 1 / f:
            flag = " (faster)"
        txt = f"{lo:.2f}" if abs(hi - lo) < 0.005 else f"{lo:.2f} to {hi:.2f}"
        return txt + flag

    groups = [
        ("seed 0", statics0, [k for k in R if R[k]["seed"] == 0 and R[k]["strategy"] != "static"]),
        ("seed 100", [k for k in R if R[k]["seed"] == 100 and R[k]["strategy"] == "static"], [k for k in R if R[k]["seed"] == 100 and R[k]["strategy"] != "static"]),
        ("seed 200", [k for k in R if R[k]["seed"] == 200 and R[k]["strategy"] == "static"], [k for k in R if R[k]["seed"] == 200 and R[k]["strategy"] != "static"]),
    ]
    for gname, skeys, ckeys in groups:
        if not skeys or not ckeys:
            continue
        print(f"\n<!-- {gname}: statics {skeys}, controllers {ckeys} -->")
        print(f"\n| Workload | Op | " + " | ".join(f"{k} p50 | p95 | p99" for k in ckeys) + " |")
        print("|---|---|" + "---|---|---|" * len(ckeys))
        res = {k: vs_static(k, skeys) for k in ckeys}
        for w, op in PRIMARY_OP.items():
            cells = []
            for k in ckeys:
                for q in PCTS:
                    lo, hi = res[k][(w, q)]
                    cells.append(fmt_range(lo, hi, noise[(w, q)]))
            print(f"| {w} | {op} | " + " | ".join(cells) + " |")
        # raw ms for the controllers and statics
        print(f"\n| Workload | " + " | ".join(f"{k} n, p50/p95/p99 ms" for k in skeys + ckeys) + " |")
        print("|---|" + "---|" * len(skeys + ckeys))
        for w in PRIMARY_OP:
            cells = []
            for k in skeys + ckeys:
                v = R[k]["lat"][w]
                cells.append(f"{len(v)}: {p(v,50):.2f} / {p(v,95):.2f} / {p(v,99):.2f}")
            print(f"| {w} | " + " | ".join(cells) + " |")

    # Reactive / MemoryOS ratio per seed.
    print("\n| Workload | " + " | ".join(f"seed {s} p50 | p95 | p99" for s in (0, 100, 200)) + " |")
    print("|---|" + "---|---|---|" * 3)
    for w in PRIMARY_OP:
        cells = []
        for sd in (0, 100, 200):
            a = [k for k in R if R[k]["seed"] == sd and R[k]["strategy"] == "reactive_balloon" and R[k]["rate"] == 256]
            b = [k for k in R if R[k]["seed"] == sd and R[k]["strategy"] == "memoryos"]
            for q in PCTS:
                if a and b:
                    cells.append(f"{p(R[a[0]]['lat'][w], q) / p(R[b[0]]['lat'][w], q):.2f}")
                else:
                    cells.append("not run")
        print(f"| {w} | " + " | ".join(cells) + " |")

    # Reader mechanism.
    print("\n| Run | Controller | Reader file cache MiB | active_file MiB | anon MiB | Working-set estimate MiB | Limit MiB |")
    print("|---|---|---|---|---|---|---|")
    for key, d in R.items():
        rows = d["ticks"]["reader"]
        tail = rows[len(rows) // 3 :]
        f = np.mean([float(r["file_mib"]) for r in tail])
        e = np.mean([float(r["estimate_mib"]) for r in tail])
        a = np.mean([float(r["anon_mib"]) for r in tail])
        lm = np.mean([float(r["limit_mib"]) for r in tail])
        print(f"| {key.split('/')[0]} | {d['s']['controller']} | {f:.0f} | {e - a:.0f} | {a:.0f} | {e:.0f} | {lm:.0f} |")


if __name__ == "__main__":
    main()
