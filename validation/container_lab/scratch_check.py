#!/usr/bin/env python3
"""A short live check of the container backend against a scratch copy of the Console.

What it does, in order, and undoes on the way out (also after an error or Ctrl-C):
1. copies db.sqlite3 into --workdir with SQLite's backup API, reading the
   original read-only, and migrates only the copy (MEMORYOS_DB_PATH points
   Django at it);
2. in the copy, creates the agent host ct-scratch-managed, a host-scoped active
   policy (risk budget 2%) and an agent key (the key is written to a 0600 file
   in --workdir and never printed);
3. starts `manage.py runserver 127.0.0.1:<port> --noreload` on the copy;
4. starts the lab's workload containers and cgroup helper (lab.py up);
5. runs the agent with backend containers against that server for --seconds;
6. stops the agent with SIGINT, which sets memory.high back to max on every
   container it limited, and checks that it did;
7. reads the copy to confirm what the Console stored: the host's platform, the
   containers as VMs, controller decisions and samples;
8. removes the lab containers and the helper, and stops the server.

It refuses to use port 8000 or the main database. Results go to
<workdir>/result.json; logs to server.log and agent.log in the same folder.

Usage, from the repository root:
    .venv/bin/python validation/container_lab/scratch_check.py --workdir /path/to/scratch \\
        [--port 8010] [--seconds 180] [--interval 5] [--speed 4] [--only web,batch,model,sandbox,parked]
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parent.parent
REAL_DB = REPO / "db.sqlite3"
LAB = HERE / "lab.py"
AGENT = REPO / "agent" / "memoryos_agent.py"
HOST_NAME = "ct-scratch-managed"
POLICY_NAME = "Container lab scratch policy"
PYTHON = sys.executable

SETUP = r"""
import json, os
from accounts.models import Workspace
from fleet.models import AgentKey, Host
from policies.models import Policy

ws = Workspace.objects.order_by("pk").first()
if ws is None:
    from django.contrib.auth import get_user_model
    from accounts.workspace import ensure_personal_workspace
    user = get_user_model().objects.create_user(username="container-lab", password=None)
    ws = ensure_personal_workspace(user).workspace
Host.objects.filter(workspace=ws, name=os.environ["CT_HOST_NAME"]).delete()
Policy.objects.filter(workspace=ws, name=os.environ["CT_POLICY_NAME"]).delete()
host = Host.objects.create(
    workspace=ws, name=os.environ["CT_HOST_NAME"], total_memory_mib=int(os.environ["CT_TOTAL_MIB"]),
    reserved_memory_mib=2048, cpu_count=int(os.environ["CT_CPUS"]), source=Host.Source.AGENT,
)
Policy.objects.create(workspace=ws, name=os.environ["CT_POLICY_NAME"], host=host, status=Policy.Status.ACTIVE,
                      risk_budget=0.02)
_key, raw = AgentKey.issue(host, name="container lab scratch check")
fd = os.open(os.environ["CT_KEY_FILE"], os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
with os.fdopen(fd, "w") as handle:
    handle.write(raw)
print(json.dumps({"host_id": host.pk, "workspace_id": ws.pk, "platform_before": host.platform}))
"""


def say(text):
    print(f"[scratch-check] {text}", flush=True)


def run(args, env=None, check=True):
    result = subprocess.run(args, cwd=REPO, env=env, capture_output=True, text=True, timeout=600)
    if check and result.returncode != 0:
        raise SystemExit(f"{' '.join(map(str, args[:4]))} failed:\n{result.stdout[-2000:]}\n{result.stderr[-2000:]}")
    return result.stdout


def port_in_use(port):
    with socket.socket() as sock:
        sock.settimeout(0.5)
        return sock.connect_ex(("127.0.0.1", port)) == 0


def copy_database(target):
    if target.resolve() == REAL_DB.resolve():
        raise SystemExit("refusing to write the main database")
    for suffix in ("", "-wal", "-shm"):
        Path(str(target) + suffix).unlink(missing_ok=True)
    source = sqlite3.connect(f"file:{REAL_DB}?mode=ro", uri=True)
    copy = sqlite3.connect(str(target))
    try:
        source.backup(copy)
    finally:
        copy.close()
        source.close()


def docker_node():
    out = subprocess.run(["docker", "info", "--format", "{{.MemTotal}} {{.NCPU}}"], capture_output=True, text=True,
                         timeout=60).stdout.split()
    return int(out[0]) // (1024 * 1024), int(out[1])


def wait_for_server(port, seconds=60):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz/", timeout=2) as response:
                if response.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.5)
    raise SystemExit(f"the scratch Console did not answer on port {port}")


def lab_status():
    out = run([PYTHON, str(LAB), "status", "--json"], check=False)
    try:
        return json.loads(out)
    except ValueError:
        return {}


def stored(db_path, host_id):
    """What the scratch Console stored for the check's host, read straight from the copy."""
    con = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    try:
        host = dict(con.execute(
            "SELECT name, platform, source, sim_tick, last_seen_at FROM fleet_host WHERE id = ?", (host_id,)
        ).fetchone())
        vms = [dict(r) for r in con.execute(
            "SELECT id, vm_id, workload, allocated_mib, min_mib, current_limit_mib, instance_id FROM fleet_microvm "
            "WHERE host_id = ? ORDER BY vm_id", (host_id,)
        )]
        for vm in vms:
            row = con.execute(
                "SELECT COUNT(*) AS samples, MIN(limit_mib) AS min_limit, MAX(demand_mib) AS max_demand, "
                "MAX(resident_mib) AS max_resident, MIN(available_mib) AS min_available, "
                "SUM(squeezed) AS squeezed FROM fleet_vmsample WHERE vm_id = ?", (vm["id"],)
            ).fetchone()
            vm.update(dict(row))
            vm["decisions"] = {
                action: count for action, count in con.execute(
                    "SELECT action, COUNT(*) FROM fleet_controllerdecision WHERE vm_id = ? GROUP BY action", (vm["id"],)
                )
            }
            vm.pop("id")
        reasons = [r[0] for r in con.execute(
            "SELECT d.reason FROM fleet_controllerdecision d JOIN fleet_microvm v ON d.vm_id = v.id "
            "WHERE v.host_id = ? ORDER BY d.id DESC LIMIT 5", (host_id,)
        )]
        host_samples = con.execute("SELECT COUNT(*) FROM fleet_hostsample WHERE host_id = ?", (host_id,)).fetchone()[0]
        decisions = con.execute(
            "SELECT COUNT(*) FROM fleet_controllerdecision d JOIN fleet_microvm v ON d.vm_id = v.id WHERE v.host_id = ?",
            (host_id,),
        ).fetchone()[0]
    finally:
        con.close()
    return {"host": host, "vms": vms, "host_samples": host_samples, "decisions": decisions, "last_reasons": reasons}


def stop(proc, name, sig=signal.SIGINT, wait=60):
    if proc is None or proc.poll() is not None:
        return None if proc is None else proc.returncode
    proc.send_signal(sig)
    try:
        return proc.wait(timeout=wait)
    except subprocess.TimeoutExpired:
        say(f"{name} did not stop within {wait} s; killing it")
        proc.kill()
        return proc.wait(timeout=10)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--workdir", required=True, help="scratch folder for the database copy, key and logs")
    parser.add_argument("--db", default="", help="where to put the database copy (default <workdir>/containers.sqlite3)")
    parser.add_argument("--port", type=int, default=8010)
    parser.add_argument("--seconds", type=float, default=180)
    parser.add_argument("--interval", type=float, default=5.0)
    parser.add_argument("--speed", type=float, default=4.0, help="schedule speed for the workloads (default 4)")
    parser.add_argument("--only", default="web,batch,model,sandbox,parked")
    args = parser.parse_args(argv)
    if args.port == 8000:
        raise SystemExit("port 8000 is the real Console; pick another port")
    workdir = Path(args.workdir).resolve()
    if workdir == REPO or REPO in workdir.parents:
        raise SystemExit("put --workdir outside the repository")
    workdir.mkdir(parents=True, exist_ok=True)
    if port_in_use(args.port):
        raise SystemExit(f"something already listens on 127.0.0.1:{args.port}")

    db = Path(args.db).resolve() if args.db else workdir / "containers.sqlite3"
    if db == REPO or REPO in db.parents:
        raise SystemExit("put the database copy outside the repository")
    key_file = workdir / "agent.key"
    env = dict(os.environ, MEMORYOS_DB_PATH=str(db), DJANGO_SETTINGS_MODULE="config.settings.development")
    server = agent = None
    result = {"started_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "args": vars(args)}
    try:
        say(f"copying the database read-only into {db}")
        copy_database(db)
        say("migrating the copy")
        run([PYTHON, "manage.py", "migrate", "--noinput"], env=env)
        total_mib, cpus = docker_node()
        setup_env = dict(env, CT_HOST_NAME=HOST_NAME, CT_POLICY_NAME=POLICY_NAME, CT_TOTAL_MIB=str(total_mib),
                         CT_CPUS=str(cpus), CT_KEY_FILE=str(key_file))
        created = json.loads(run([PYTHON, "manage.py", "shell", "-c", SETUP], env=setup_env).strip().splitlines()[-1])
        result["setup"] = created
        say(f"host {HOST_NAME} (id {created['host_id']}, {total_mib} MiB node) with an active policy and a key")

        server_log = open(workdir / "server.log", "w")
        server = subprocess.Popen(
            [PYTHON, "manage.py", "runserver", f"127.0.0.1:{args.port}", "--noreload"],
            cwd=REPO, env=env, stdout=server_log, stderr=subprocess.STDOUT, start_new_session=True,
        )
        wait_for_server(args.port)
        say(f"scratch Console up on 127.0.0.1:{args.port}")

        say("starting the lab containers and the cgroup helper")
        print(run([PYTHON, str(LAB), "up", "--only", args.only, "--speed", str(args.speed)]), end="")
        config_path = workdir / "agent.json"
        run([PYTHON, str(LAB), "config", "--console-url", f"http://127.0.0.1:{args.port}", "--host-name", HOST_NAME,
             "--interval", str(args.interval), "--out", str(config_path)])

        agent_log = open(workdir / "agent.log", "w")
        agent_env = dict(os.environ, MEMORYOS_AGENT_KEY=key_file.read_text().strip())
        agent = subprocess.Popen(
            [PYTHON, str(AGENT), "--config", str(config_path)],
            cwd=REPO, env=agent_env, stdout=agent_log, stderr=subprocess.STDOUT,
        )
        say(f"agent running for {args.seconds:g} s (interval {args.interval:g} s)")
        snapshots = []
        started = time.monotonic()
        while time.monotonic() - started < args.seconds:
            time.sleep(min(30.0, args.seconds - (time.monotonic() - started)))
            if agent.poll() is not None:
                raise SystemExit(f"the agent stopped early with code {agent.returncode}; see agent.log")
            status = lab_status()
            snapshots.append({"t": round(time.monotonic() - started), "containers": {
                name: {k: raw.get(k) for k in ("high", "max", "current", "anon", "active_file", "inactive_file",
                                               "stall_us", "events_high", "refault_file", "oom_kill")}
                for name, raw in status.items()
            }})
            highs = {name: ("max" if raw.get("high") is None else raw["high"] // (1 << 20)) for name, raw in status.items()}
            say(f"t={snapshots[-1]['t']} s memory.high: {highs}")
        result["snapshots"] = snapshots

        say("stopping the agent with SIGINT (it should set memory.high back to max)")
        result["agent_exit_code"] = stop(agent, "agent")
        after = lab_status()
        result["memory_high_after_stop"] = {name: raw.get("high", "error") for name, raw in after.items()}
        result["all_released"] = bool(after) and all(raw.get("high", "x") is None for raw in after.values())
        result["stored"] = stored(db, created["host_id"])
        log_text = (workdir / "agent.log").read_text()
        result["released_on_exit"] = sorted(
            line.split(": memory.high set back to max on exit")[0].rsplit(" ", 1)[-1]
            for line in log_text.splitlines() if "memory.high set back to max on exit" in line
        )
        result["limits_lowered_during_run"] = sorted({
            name for snap in result["snapshots"] for name, raw in snap["containers"].items() if raw.get("high") is not None
        })
    finally:
        stop(agent, "agent")
        try:
            for name in lab_status():
                # The workloads' own logs: each step's fill time and how late it started.
                logs = subprocess.run(["docker", "logs", name], capture_output=True, text=True, timeout=60)
                (workdir / f"{name}.log").write_text(logs.stdout + logs.stderr)
        except (OSError, subprocess.SubprocessError) as err:
            say(f"could not save the workload logs: {err}")
        say("removing the lab containers and the helper")
        run([PYTHON, str(LAB), "down"], check=False)
        code = stop(server, "server", sig=signal.SIGINT, wait=20)
        if server is not None:
            say(f"scratch Console stopped (code {code})")
        (workdir / "result.json").write_text(json.dumps(result, indent=2, default=str) + "\n")
        say(f"wrote {workdir / 'result.json'}")

    stored_part = result.get("stored", {})
    host = stored_part.get("host", {})
    say(f"platform stored: {host.get('platform')!r}, reports: {host.get('sim_tick')}, "
        f"VMs: {len(stored_part.get('vms', []))}, decisions: {stored_part.get('decisions')}, "
        f"host samples: {stored_part.get('host_samples')}")
    say(f"memory.high below max during the run: {result.get('limits_lowered_during_run')}; "
        f"released by the agent on exit: {result.get('released_on_exit')}")
    say(f"agent exit code {result.get('agent_exit_code')}, all memory.high back to max: {result.get('all_released')}")
    ok = (
        host.get("platform") == "containers"
        and stored_part.get("vms")
        and all(vm["samples"] > 0 for vm in stored_part["vms"])
        and stored_part.get("decisions", 0) > 0
        and result.get("all_released")
        and result.get("agent_exit_code") == 0
    )
    say("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
