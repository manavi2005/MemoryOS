#!/usr/bin/env python3
"""Start, inspect and stop the container lab.

The lab is a few Docker containers that each run workload.py (a seeded,
time-anchored memory schedule) under a hard memory.max, plus the privileged
cgroup helper the MemoryOS agent reads and writes cgroups through. Every
container the lab starts carries the label memoryos.lab=container_lab, and
"down" removes only those, so other containers on the same Docker (Flink, say)
are never touched. Nothing is downloaded: the image must already be present.

Usage, from the repository root, with Docker running:
    python3 validation/container_lab/lab.py up [--only web,batch,...] [--speed 1] [--seed-offset 0]
    python3 validation/container_lab/lab.py status
    python3 validation/container_lab/lab.py config --console-url URL --host-name NAME [--out agent.json]
    python3 validation/container_lab/lab.py release      # memory.high back to max on every lab container
    python3 validation/container_lab/lab.py down         # release, then remove the lab's containers

Standard library only. See README.md in this folder for the runbook.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
AGENT_DIR = REPO / "agent"
sys.path.insert(0, str(AGENT_DIR))

import memoryos_containers as mc  # noqa: E402

IMAGE = "research-flink-py:latest"  # has python3; any local image with python3 works (--image)
PREFIX = "memoryos-ct-"
HELPER = "memoryos-cgroup-helper"
LAB_LABEL_KEY = "memoryos.lab"
LAB_LABEL = f"{LAB_LABEL_KEY}=container_lab"
HELPER_AGENT_DIR = "/memoryos/agent"
HELPER_COMMAND = ["docker", "exec", "-i", HELPER, "python3", "-u", f"{HELPER_AGENT_DIR}/memoryos_containers.py", "serve"]
# The default colima VM has about 7.9 GiB and also runs other containers. With the
# sum of memory.max at or below 3 GiB, the lab cannot push that VM into a global OOM.
MAX_TOTAL_MIB = 3072
MiB = 1024 * 1024

# name: (profile, seed, memory.max in MiB, cold page cache as a % of memory.max).
# The default set adds up to 3072 MiB. Two containers also write a file once at
# start and never read it again (like a log or a downloaded artifact): that clean,
# inactive page cache is the only memory a lower memory.high can take back here,
# because the lab VM has no swap. The others hold anonymous memory only.
WORKLOADS = {
    "web": ("web", 11, 640, 0),
    "batch": ("batch", 12, 768, 40),
    "model": ("ml_inference", 13, 640, 0),
    "sandbox": ("agent_sandbox", 15, 512, 0),
    "parked": ("idle", 16, 512, 60),
    "build": ("ci_build", 14, 640, 0),
    "leaky": ("leaky", 17, 640, 0),
}
DEFAULT_SET = ("web", "batch", "model", "sandbox", "parked")
# The engine's workload families, by profile.
FAMILY = {profile: profile for profile in ("web", "batch", "ml_inference", "ci_build", "agent_sandbox", "idle", "leaky")}


def docker(*args, check=True):
    result = subprocess.run(["docker", *args], capture_output=True, text=True, timeout=120)
    if check and result.returncode != 0:
        raise SystemExit(f"docker {' '.join(args[:2])} failed: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def lab_containers(all_states=True):
    """{name: id} of the containers this lab started (never anything else)."""
    args = ["ps", "--no-trunc", "--filter", f"label={LAB_LABEL}", "--format", "{{.Names}} {{.ID}}"]
    if all_states:
        args.insert(1, "-a")
    out = docker(*args, check=False)
    found = {}
    for line in out.splitlines():
        name, _, container_id = line.partition(" ")
        if name:
            found[name] = container_id
    return found


def image_present(image):
    return subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=60).returncode == 0


def start_helper(image):
    running = docker("ps", "--filter", f"name=^{HELPER}$", "--format", "{{.Names}}", check=False)
    if running == HELPER:
        print(f"helper {HELPER} already running")
        return
    docker("rm", "-f", HELPER, check=False)
    docker(
        "run", "-d", "--pull=never", "--name", HELPER, "--privileged", "--cgroupns=host", "--memory=128m",
        "--label", LAB_LABEL, "-v", f"{AGENT_DIR}:{HELPER_AGENT_DIR}:ro", "--entrypoint", "sleep", image, "infinity",
    )
    helper = mc.HelperPipe(HELPER_COMMAND, timeout=15)
    try:
        reply = helper.request({"op": "ping"})
    finally:
        helper.close()
    if not reply.get("ok"):
        raise SystemExit(f"the helper started but does not answer: {reply}")
    print(f"helper {HELPER} running (privileged, --cgroupns=host, reads {reply.get('cgroup_root')})")


def cmd_up(args):
    names = [n.strip() for n in args.only.split(",") if n.strip()] if args.only else list(DEFAULT_SET)
    unknown = [n for n in names if n not in WORKLOADS]
    if unknown:
        raise SystemExit(f"unknown workload(s): {', '.join(unknown)}; choose from {', '.join(WORKLOADS)}")
    total = sum(WORKLOADS[n][2] for n in names)
    if total > args.max_total_mib:
        raise SystemExit(
            f"these containers add up to {total} MiB of memory.max, over the {args.max_total_mib} MiB cap. "
            "Pick fewer with --only (raise --max-total-mib only in a colima profile of your own)."
        )
    if not image_present(args.image):
        raise SystemExit(f"image {args.image} is not present locally, and this lab never downloads images")
    existing = [n for n in lab_containers() if n != HELPER]
    if existing:
        raise SystemExit(f"lab containers already exist: {', '.join(existing)}. Run 'lab.py down' first.")
    start_helper(args.image)
    for name in names:
        profile, seed, memory, cache_pct = WORKLOADS[name]
        vm_id = f"ct-{name}"
        docker(
            "run", "-d", "--pull=never", "--name", f"{PREFIX}{name}",
            f"--memory={memory}m", f"--memory-swap={memory}m", f"--cpus={args.cpus}",
            "--label", "memoryos.managed=1", "--label", f"memoryos.vm_id={vm_id}",
            "--label", f"memoryos.workload={FAMILY[profile]}", "--label", LAB_LABEL,
            "-v", f"{HERE}:/lab:ro", "--entrypoint", "python3", args.image,
            "-u", "/lab/workload.py", "--profile", profile, "--seed", str(seed + args.seed_offset),
            "--vm", vm_id, "--speed", str(args.speed), "--cold-cache-pct", str(0 if args.no_cold_cache else cache_pct),
        )
        cache = "" if args.no_cold_cache or not cache_pct else f", cold page cache {cache_pct}%"
        print(f"started {PREFIX}{name}: {profile}, seed {seed + args.seed_offset}, memory.max {memory} MiB{cache}")
    print(f"{len(names)} containers, {total} MiB of memory.max in all, schedule speed x{args.speed:g}")


def read_lab():
    """[(name, raw cgroup reading or error)] for the running lab workload containers, through the helper."""
    containers = {n: cid for n, cid in lab_containers(all_states=False).items() if n != HELPER}
    if not containers:
        return []
    helper = mc.HelperPipe(HELPER_COMMAND, timeout=15)
    try:
        reply = helper.request({"op": "read", "ids": list(containers.values())})
    finally:
        helper.close()
    if not reply.get("ok"):
        raise SystemExit(f"the helper could not read the cgroups: {reply.get('error')}")
    return [(name, containers[name], reply["containers"].get(containers[name], {})) for name in sorted(containers)]


def cmd_status(args):
    rows = read_lab()
    if not rows:
        print("no lab workload containers are running")
        return
    if args.json:
        print(json.dumps({name: raw for name, _cid, raw in rows}, indent=2))
        return
    print(f"{'container':24} {'memory.max':>10} {'memory.high':>11} {'current':>8} {'anon':>6} {'act.file':>8} {'inact.file':>10}")
    for name, _cid, raw in rows:
        if "error" in raw:
            print(f"{name:24} {raw['error']}")
            continue

        def mib(value):
            return "max" if value is None else str(value // MiB)

        print(
            f"{name:24} {mib(raw['max']):>10} {mib(raw['high']):>11} {raw['current'] // MiB:>8} "
            f"{raw['anon'] // MiB:>6} {raw['active_file'] // MiB:>8} {raw['inactive_file'] // MiB:>10}"
        )
    print("MiB. working set (the agent's demand) = anon + active file; available = limit - working set.")


def cmd_release(args):
    """Set memory.high back to max on every running lab container (what the agent does on exit)."""
    containers = {n: cid for n, cid in lab_containers(all_states=False).items() if n != HELPER}
    if not containers:
        print("no lab workload containers are running")
        return
    helper = mc.HelperPipe(HELPER_COMMAND, timeout=15)
    try:
        for name, container_id in sorted(containers.items()):
            reply = helper.request({"op": "set_high", "id": container_id, "value": "max"})
            print(f"{name}: memory.high max" if reply.get("ok") else f"{name}: {reply.get('error')}")
    finally:
        helper.close()


def cmd_down(args):
    running = lab_containers(all_states=False)
    if HELPER in running and len(running) > 1:
        cmd_release(args)
    for name in sorted(lab_containers()):
        docker("rm", "-f", name, check=False)
        print(f"removed {name}")


def cmd_config(args):
    config = {
        "backend": "containers",
        "console_url": args.console_url,
        "host_name": args.host_name,
        "interval_seconds": args.interval,
        "containers": {
            "helper_command": HELPER_COMMAND,
            "docker_command": ["docker"],
            "discover_label": "memoryos.managed=1",
        },
        "vms": [],
    }
    text = json.dumps(config, indent=2) + "\n"
    if args.out:
        Path(args.out).write_text(text)
        print(f"wrote {args.out}")
    else:
        sys.stdout.write(text)


def main(argv=None):
    parser = argparse.ArgumentParser(description="The MemoryOS container lab: workloads, helper, clean-up.")
    commands = parser.add_subparsers(dest="command", required=True)
    up = commands.add_parser("up", help="start the helper and the workload containers")
    up.add_argument("--only", default="", help=f"comma-separated workloads (default {','.join(DEFAULT_SET)})")
    up.add_argument("--speed", type=float, default=1.0, help="divide schedule durations by this (default 1)")
    up.add_argument("--seed-offset", type=int, default=0, help="shift every seed, for a repeat run")
    up.add_argument("--cpus", default="0.5", help="CPU limit per container (default 0.5)")
    up.add_argument("--image", default=IMAGE, help=f"a local image with python3 (default {IMAGE})")
    up.add_argument("--no-cold-cache", action="store_true", help="no container writes its cold file")
    up.add_argument("--max-total-mib", type=int, default=MAX_TOTAL_MIB,
                    help=f"refuse to start more memory.max than this in all (default {MAX_TOTAL_MIB})")
    status = commands.add_parser("status", help="memory.max, memory.high and usage of each lab container")
    status.add_argument("--json", action="store_true")
    commands.add_parser("release", help="set memory.high back to max on every lab container")
    commands.add_parser("down", help="release, then remove every container this lab started")
    config = commands.add_parser("config", help="write an agent config for the lab")
    config.add_argument("--console-url", required=True)
    config.add_argument("--host-name", required=True)
    config.add_argument("--interval", type=float, default=10.0)
    config.add_argument("--out", default="")
    args = parser.parse_args(argv)
    {"up": cmd_up, "status": cmd_status, "release": cmd_release, "down": cmd_down, "config": cmd_config}[args.command](args)
    return 0


if __name__ == "__main__":
    sys.exit(main())
