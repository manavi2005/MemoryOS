"""Tests for the agent's container backend (memoryos_containers.py).

Standard library only. From the repository root:
    python -m unittest discover -s agent/tests -t . -v

cgroup v2 and /proc are a fake tree in a temporary directory, the helper is a
real subprocess running memoryos_containers.py serve on that tree, docker is a
small fake script, and the Console is the same local HTTP fake the agent tests use.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

AGENT_DIR = Path(__file__).resolve().parents[1]
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import memoryos_agent as ma  # noqa: E402
import memoryos_containers as mc  # noqa: E402

from agent.tests.test_agent import KEY, FakeConsole, closed_port_url  # noqa: E402

MIB = 1024 * 1024
LOGGER = ma.LOGGER_NAME
CONTAINERS_PY = str(AGENT_DIR / "memoryos_containers.py")

WEB_ID = "a" * 64
ETL_ID = "b" * 64
IDLE_ID = "c" * 64

MEMINFO = """MemTotal:        8113152 kB
MemFree:         4560000 kB
MemAvailable:    5820000 kB
Buffers:           10000 kB
Cached:           946000 kB
SwapTotal:             0 kB
"""
PSI = """some avg10=0.25 avg60=0.10 avg300=0.02 total=1200
full avg10=0.00 avg60=0.00 avg300=0.00 total=300
"""


class FakeNode:
    """A fake cgroup v2 root and /proc for one Docker node, in a temporary directory."""

    def __init__(self, root):
        self.root = root
        self.cgroup = os.path.join(root, "cgroup")
        self.proc = os.path.join(root, "proc")
        os.makedirs(os.path.join(self.proc, "pressure"))
        os.makedirs(self.cgroup)
        self.write(os.path.join(self.proc, "meminfo"), MEMINFO)
        self.write(os.path.join(self.proc, "pressure", "memory"), PSI)
        self.paths = {}

    @staticmethod
    def write(path, text):
        with open(path, "w") as handle:
            handle.write(text)

    def add(self, container_id, *, max_mib=768, high="max", current_mib=360, anon_mib=200, active_file_mib=50,
            inactive_file_mib=100, pgmajfault=10, layout="docker/{id}"):
        path = os.path.join(self.cgroup, layout.format(id=container_id))
        os.makedirs(path)
        self.paths[container_id] = path
        self.write(os.path.join(path, "memory.max"), str(max_mib * MIB) + "\n")
        self.write(os.path.join(path, "memory.high"), (high if high == "max" else str(high * MIB)) + "\n")
        self.write(os.path.join(path, "memory.events"), "low 0\nhigh 3\nmax 0\noom 0\noom_kill 0\n")
        self.write(os.path.join(path, "memory.pressure"), PSI)
        self.set(container_id, current_mib=current_mib, anon_mib=anon_mib, active_file_mib=active_file_mib,
                 inactive_file_mib=inactive_file_mib, pgmajfault=pgmajfault)
        return path

    def set(self, container_id, *, current_mib, anon_mib, active_file_mib, inactive_file_mib, pgmajfault):
        path = self.paths[container_id]
        self.write(os.path.join(path, "memory.current"), str(current_mib * MIB) + "\n")
        stat = (
            f"anon {anon_mib * MIB}\nfile {(active_file_mib + inactive_file_mib) * MIB}\n"
            f"kernel 4194304\nactive_anon 0\ninactive_anon {anon_mib * MIB}\n"
            f"active_file {active_file_mib * MIB}\ninactive_file {inactive_file_mib * MIB}\n"
            f"pgfault 123456\npgmajfault {pgmajfault}\nworkingset_refault_file 7\n"
        )
        self.write(os.path.join(path, "memory.stat"), stat)

    def high(self, container_id):
        with open(os.path.join(self.paths[container_id], "memory.high")) as handle:
            return handle.read().strip()

    def remove(self, container_id):
        shutil.rmtree(self.paths.pop(container_id))


def vm(vm_id, container_id, allocated=768, workload="web", min_limit=256):
    return mc.static_vm(
        {"vm_id": vm_id, "container": container_id, "workload": workload, "allocated_mib": allocated,
         "min_limit_mib": min_limit}
    )


class NodeTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.node = FakeNode(self.tmp)

    def tree(self):
        return mc.CgroupTree(self.node.cgroup, self.node.proc)


# --------------------------------------------------------------------------
# Reading the cgroup files and mapping them to a VMReading
# --------------------------------------------------------------------------


class ReadingMappingTests(NodeTestCase):
    def fleet(self, *vms):
        return mc.ContainerFleet(self.tree(), docker=None, label=None, configured=[
            {"vm_id": v["vm_id"], "container": v["container_id"], "workload": v["workload"],
             "allocated_mib": v["allocated_mib"], "min_limit_mib": v["min_limit_mib"]} for v in vms
        ])

    def test_unlimited_container_maps_to_full_allocation(self):
        self.node.add(WEB_ID)
        web = vm("ct-web", WEB_ID)
        fleet = self.fleet(web)
        fleet.begin_interval()
        reading = fleet.read_reading(web)
        self.assertEqual(reading.allocated_mib, 768)
        self.assertEqual(reading.limit_mib, 768)  # memory.high is max: the limit is memory.max
        self.assertEqual(reading.demand_mib, 250)  # working set: anon 200 + active_file 50
        self.assertEqual(reading.resident_mib, 360)  # memory.current
        self.assertEqual(reading.available_mib, 518)  # limit - working set
        self.assertEqual(reading.available_estimate_mib, 518)
        self.assertEqual((reading.balloon_target_mib, reading.balloon_actual_mib), (0, 0))
        self.assertEqual((reading.major_faults, reading.major_faults_total), (0, 10))
        backing = fleet.read_backing(web)
        self.assertEqual(backing.backed_mib, 360)
        self.assertEqual(backing.instance_id, WEB_ID[:12])

    def test_memory_high_is_the_limit_and_faults_are_a_delta(self):
        self.node.add(WEB_ID, high=512)
        web = vm("ct-web", WEB_ID)
        fleet = self.fleet(web)
        fleet.begin_interval()
        first = fleet.read_reading(web)
        self.node.set(WEB_ID, current_mib=480, anon_mib=300, active_file_mib=60, inactive_file_mib=80, pgmajfault=25)
        fleet.begin_interval()
        second = fleet.read_reading(web, first.major_faults_total)
        self.assertEqual(second.limit_mib, 512)
        self.assertEqual((second.balloon_target_mib, second.balloon_actual_mib), (256, 256))
        self.assertEqual(second.demand_mib, 360)
        self.assertEqual(second.available_mib, 152)
        self.assertEqual(second.major_faults, 15)

    def test_working_set_above_the_limit_shows_zero_available_and_the_full_demand(self):
        # memory.high is soft: a container can sit above it while the kernel throttles it.
        self.node.add(WEB_ID, high=300, current_mib=420, anon_mib=380, active_file_mib=20, inactive_file_mib=10)
        web = vm("ct-web", WEB_ID)
        fleet = self.fleet(web)
        fleet.begin_interval()
        reading = fleet.read_reading(web)
        self.assertEqual((reading.limit_mib, reading.demand_mib, reading.available_mib), (300, 400, 0))

    def test_memory_high_above_memory_max_counts_as_the_allocation(self):
        self.node.add(WEB_ID, high=4096)
        web = vm("ct-web", WEB_ID)
        fleet = self.fleet(web)
        fleet.begin_interval()
        self.assertEqual(fleet.read_reading(web).limit_mib, 768)

    def test_host_reading_comes_from_the_nodes_proc(self):
        self.node.add(WEB_ID)
        fleet = self.fleet(vm("ct-web", WEB_ID))
        fleet.begin_interval()
        host = fleet.read_host()
        self.assertEqual((host.total_mib, host.available_mib, host.psi_some_avg10), (7923, 5683, 0.25))

    def test_systemd_driver_layout_is_found(self):
        self.node.add(ETL_ID, layout="system.slice/docker-{id}.scope")
        etl = vm("ct-etl", ETL_ID, allocated=1024)
        fleet = self.fleet(etl)
        fleet.begin_interval()
        self.assertEqual(fleet.read_reading(etl).limit_mib, 1024)

    def test_a_stopped_container_fails_its_own_reading_only(self):
        self.node.add(WEB_ID)
        self.node.add(ETL_ID)
        web, etl = vm("ct-web", WEB_ID), vm("ct-etl", ETL_ID)
        fleet = self.fleet(web, etl)
        self.node.remove(ETL_ID)
        fleet.begin_interval()
        self.assertEqual(fleet.read_reading(web).limit_mib, 768)
        with self.assertRaises(mc.ContainerError) as ctx:
            fleet.read_reading(etl)
        self.assertIn("not running", str(ctx.exception))
        self.assertIsInstance(ctx.exception, OSError)  # the agent loop skips the VM, it does not crash

    def test_ids_that_are_not_full_container_ids_are_refused(self):
        tree = self.tree()
        for bad in ("../../etc", "a" * 63, "A" * 64, "a" * 64 + "/..", 7):
            reply = tree.request({"op": "read", "ids": [bad]})
            self.assertTrue(reply["ok"])
            entry = reply["containers"][bad if isinstance(bad, str) else repr(bad)]
            self.assertIn("error", entry, bad)
            self.assertFalse(tree.request({"op": "set_high", "id": bad, "value": "max"})["ok"], bad)

    def test_unknown_requests_get_an_error_not_an_exception(self):
        tree = self.tree()
        self.assertFalse(tree.request({"op": "rm -rf"})["ok"])
        self.assertFalse(tree.request(["read"])["ok"])
        self.assertFalse(tree.request({"op": "read", "ids": "abc"})["ok"])


# --------------------------------------------------------------------------
# Writing memory.high and releasing it
# --------------------------------------------------------------------------


class SetHighTests(NodeTestCase):
    def setUp(self):
        super().setUp()
        self.node.add(WEB_ID)
        self.web = vm("ct-web", WEB_ID)
        self.fleet = mc.ContainerFleet(self.tree(), docker=None, label=None)

    def test_amount_is_written_as_memory_high_in_bytes(self):
        self.fleet.set_balloon(self.web, 256)
        self.assertEqual(self.node.high(WEB_ID), str(512 * MIB))

    def test_release_writes_max(self):
        self.fleet.set_balloon(self.web, 256)
        self.fleet.set_balloon(self.web, 0)
        self.assertEqual(self.node.high(WEB_ID), "max")

    def test_release_of_a_container_that_is_gone_succeeds(self):
        self.node.remove(WEB_ID)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            self.fleet.set_balloon(self.web, 0)
        self.assertIn("is gone, so it has no limit left to release", "\n".join(logs.output))

    def test_lowering_a_container_that_is_gone_is_an_error(self):
        self.node.remove(WEB_ID)
        with self.assertRaises(mc.ContainerError):
            self.fleet.set_balloon(self.web, 256)

    def test_only_bytes_or_max_can_be_written(self):
        tree = self.tree()
        for bad in (True, -1, 0, "512M", 1.5, None, 1 << 60):
            reply = tree.request({"op": "set_high", "id": WEB_ID, "value": bad})
            self.assertFalse(reply["ok"], bad)
        self.assertEqual(self.node.high(WEB_ID), "max")


# --------------------------------------------------------------------------
# The helper, as a real subprocess on the fake tree
# --------------------------------------------------------------------------


class HelperPipeTests(NodeTestCase):
    def serve_command(self):
        return [sys.executable, "-I", CONTAINERS_PY, "serve", "--cgroup-root", self.node.cgroup,
                "--proc-root", self.node.proc]

    def pipe(self, command=None, timeout=5):
        pipe = mc.HelperPipe(command or self.serve_command(), timeout=timeout)
        self.addCleanup(pipe.close)
        return pipe

    def test_read_and_set_high_through_the_helper(self):
        self.node.add(WEB_ID, high=512)
        pipe = self.pipe()
        self.assertTrue(pipe.request({"op": "ping"})["ok"])
        reply = pipe.request({"op": "read", "ids": [WEB_ID]})
        self.assertEqual(reply["containers"][WEB_ID]["high"], 512 * MIB)
        self.assertIn("MemAvailable", reply["host"]["meminfo"])
        self.assertTrue(pipe.request({"op": "set_high", "id": WEB_ID, "value": "max"})["ok"])
        self.assertEqual(self.node.high(WEB_ID), "max")

    def test_fleet_works_the_same_through_the_helper(self):
        self.node.add(WEB_ID)
        web = vm("ct-web", WEB_ID)
        fleet = mc.ContainerFleet(self.pipe(), docker=None, label=None, configured=[
            {"vm_id": "ct-web", "container": WEB_ID, "workload": "web", "allocated_mib": 768, "min_limit_mib": 256}
        ])
        fleet.begin_interval()
        self.assertEqual(fleet.read_reading(web).demand_mib, 250)
        fleet.set_balloon(web, 128)
        self.assertEqual(self.node.high(WEB_ID), str(640 * MIB))

    def test_a_helper_that_ended_is_started_again(self):
        pipe = self.pipe()
        self.assertTrue(pipe.request({"op": "ping"})["ok"])
        first = pipe._proc.pid
        pipe._proc.kill()
        pipe._proc.wait()
        self.assertTrue(pipe.request({"op": "ping"})["ok"])
        self.assertNotEqual(pipe._proc.pid, first)

    def test_a_helper_that_never_answers_times_out(self):
        pipe = self.pipe([sys.executable, "-c", "import time; time.sleep(30)"], timeout=0.5)
        started = time.monotonic()
        with self.assertRaises(mc.ContainerError) as ctx:
            pipe.request({"op": "ping"})
        self.assertLess(time.monotonic() - started, 5)
        self.assertIn("did not answer within 0.5 s", str(ctx.exception))

    def test_a_helper_that_cannot_start_says_why(self):
        pipe = self.pipe([sys.executable, "-c", "import sys; sys.stderr.write('No such container: x'); sys.exit(1)"])
        with self.assertRaises(mc.ContainerError) as ctx:
            pipe.request({"op": "ping"})
        self.assertIn("No such container", str(ctx.exception))
        missing = self.pipe([os.path.join(self.tmp, "no-such-program")])
        with self.assertRaises(mc.ContainerError):
            missing.request({"op": "ping"})

    def test_the_helper_runs_in_its_own_session(self):
        # The Ctrl-C that stops the agent goes to the terminal's process group;
        # the helper must not get it, or the exit release would have no way through.
        pipe = self.pipe()
        pipe.request({"op": "ping"})
        self.assertEqual(os.getsid(pipe._proc.pid), pipe._proc.pid)


# --------------------------------------------------------------------------
# Discovery through the docker command line
# --------------------------------------------------------------------------


FAKE_DOCKER = r'''
import json, sys
state = json.load(open(sys.argv[1]))
args = sys.argv[2:]
containers = state["containers"]
if args[0] == "ps":
    key, _, value = args[args.index("--filter") + 1][len("label="):].partition("=")
    for c in containers:
        labels = c["Config"]["Labels"]
        if c["State"]["Running"] and key in labels and (not value or labels[key] == value):
            print(c["Id"])
elif args[0] == "inspect":
    refs = args[3:]
    found = [c for c in containers if any(c["Id"].startswith(r) or c["Name"].lstrip("/") == r for r in refs)]
    print(json.dumps(found))
    if len(found) < len(refs):
        sys.stderr.write("Error: No such container\n")
        sys.exit(1)
else:
    sys.exit(2)
'''


def inspect_info(container_id, name, memory_mib=768, running=True, labels=None, started="2026-12-02T14:00:00.5Z"):
    return {
        "Id": container_id,
        "Name": "/" + name,
        "State": {"Running": running, "Pid": 4242 if running else 0, "StartedAt": started},
        "HostConfig": {"Memory": memory_mib * MIB},
        "Config": {"Labels": labels if labels is not None else {"memoryos.managed": "1"}},
    }


class DiscoveryTests(NodeTestCase):
    def setUp(self):
        super().setUp()
        self.state_path = os.path.join(self.tmp, "docker-state.json")
        script = os.path.join(self.tmp, "fake_docker.py")
        with open(script, "w") as handle:
            handle.write(FAKE_DOCKER)
        self.docker = mc.DockerCLI([sys.executable, script, self.state_path])
        self.containers([])

    def containers(self, infos):
        with open(self.state_path, "w") as handle:
            json.dump({"containers": infos}, handle)

    def fleet(self, configured=(), label=mc.DEFAULT_LABEL):
        return mc.ContainerFleet(self.tree(), docker=self.docker, label=label, configured=configured)

    def test_labelled_running_containers_are_found_with_their_labels(self):
        labels = {"memoryos.managed": "1", "memoryos.vm_id": "ct-web", "memoryos.workload": "web",
                  "memoryos.min_limit_mib": "192"}
        self.containers([
            inspect_info(WEB_ID, "memoryos-ct-web", labels=labels),
            inspect_info(ETL_ID, "other", labels={}),  # not labelled: not ours
            inspect_info(IDLE_ID, "stopped", running=False),
        ])
        self.node.add(WEB_ID)
        fleet = self.fleet()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            fleet.begin_interval()
        vms = fleet.current_vms()
        self.assertEqual([v["vm_id"] for v in vms], ["ct-web"])
        web = vms[0]
        self.assertEqual((web["allocated_mib"], web["min_limit_mib"], web["workload"]), (768, 192, "web"))
        self.assertEqual(web["container_id"], WEB_ID)
        self.assertEqual(web["instance_id"], f"{WEB_ID[:12]}:2026-12-02T14:00:00.5Z")
        self.assertEqual(fleet.read_backing(web).pid, 4242)
        self.assertIn("ct-web: managing container memoryos-ct-web", "\n".join(logs.output))

    def test_a_container_without_a_memory_limit_is_skipped_with_a_reason(self):
        self.containers([inspect_info(WEB_ID, "unbounded", memory_mib=0)])
        fleet = self.fleet()
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(fleet.discover(), [])
            fleet.discover()  # logged once, not every interval
        output = "\n".join(logs.output)
        self.assertIn("has no memory limit", output)
        self.assertEqual(output.count("has no memory limit"), 1)

    def test_configured_entries_win_over_labels_and_can_name_unlabelled_containers(self):
        self.containers([
            inspect_info(WEB_ID, "web", labels={"memoryos.managed": "1", "memoryos.workload": "batch"}),
            inspect_info(ETL_ID, "etl", labels={}),
        ])
        configured = [
            {"vm_id": "ct-web", "container": "web", "workload": "web", "allocated_mib": None, "min_limit_mib": None},
            {"vm_id": "ct-etl", "container": ETL_ID[:12], "workload": "batch", "allocated_mib": 512,
             "min_limit_mib": None},
        ]
        vms = {v["vm_id"]: v for v in self.fleet(configured).discover()}
        self.assertEqual(set(vms), {"ct-web", "ct-etl"})  # the web container is not listed twice
        self.assertEqual(vms["ct-web"]["workload"], "web")
        self.assertEqual(vms["ct-etl"]["allocated_mib"], 512)

    def test_two_containers_with_one_name_keep_the_first(self):
        self.containers([
            inspect_info(WEB_ID, "a", labels={"memoryos.managed": "1", "memoryos.vm_id": "same"}),
            inspect_info(ETL_ID, "b", labels={"memoryos.managed": "1", "memoryos.vm_id": "same"}),
        ])
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            vms = self.fleet().discover()
        self.assertEqual(len(vms), 1)
        self.assertIn("already in use", "\n".join(logs.output))

    def test_a_failing_docker_keeps_the_last_list(self):
        self.containers([inspect_info(WEB_ID, "web")])
        self.node.add(WEB_ID)
        fleet = self.fleet()
        fleet.begin_interval()
        self.docker.command = [sys.executable, "-c", "import sys; sys.exit(1)"]
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            fleet.begin_interval()
        self.assertEqual([v["vm_id"] for v in fleet.current_vms()], ["web"])
        self.assertIn("keeping the last list of 1", "\n".join(logs.output))

    def test_bad_labels_are_skipped_with_a_reason(self):
        self.containers([
            inspect_info(WEB_ID, "web", labels={"memoryos.managed": "1", "memoryos.allocated_mib": "lots"}),
            inspect_info(ETL_ID, "etl", labels={"memoryos.managed": "1", "memoryos.vm_id": "bad name"}),
        ])
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            self.assertEqual(self.fleet().discover(), [])
        output = "\n".join(logs.output)
        self.assertIn("is not a whole number", output)
        self.assertIn("cannot be a VM name", output)


# --------------------------------------------------------------------------
# The agent loop on containers
# --------------------------------------------------------------------------


class AgentOnContainersTests(NodeTestCase):
    def setUp(self):
        super().setUp()
        self.console = FakeConsole()
        self.addCleanup(self.console.close)
        self.node.add(WEB_ID, max_mib=768)
        self.node.add(ETL_ID, max_mib=1024, anon_mib=100, active_file_mib=20, inactive_file_mib=30, current_mib=160)

    def entries(self):
        return [
            {"vm_id": "ct-web", "container": WEB_ID, "workload": "web", "allocated_mib": 768, "min_limit_mib": None},
            {"vm_id": "ct-etl", "container": ETL_ID, "workload": "batch", "allocated_mib": 1024, "min_limit_mib": None},
        ]

    def make_agent(self, console_url=None, clock=None, dry_run=False):
        config = {
            "console_url": console_url or self.console.url,
            "host_name": "ct-test",
            "interval_seconds": 5.0,
            "failsafe": dict(ma.DEFAULT_FAILSAFE),
            "vms": self.entries(),
        }
        fleet = mc.ContainerFleet(self.tree(), docker=None, label=None, configured=self.entries())
        client = ma.ConsoleClient(config["console_url"], KEY, timeout=2)
        kwargs = {"clock": clock} if clock else {}
        return ma.Agent(config, client, fleet, dry_run=dry_run, jitter_fraction=0, **kwargs)

    def test_payload_says_containers_and_carries_the_cgroup_mapping(self):
        agent = self.make_agent()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.status, report.vms_total, report.vms_read), ("ok", 2, 2))
        payload = self.console.requests[0]["payload"]
        self.assertEqual(payload["host"]["platform"], "containers")
        self.assertEqual(payload["host"]["used_mib"], 7923 - 5683)
        web = payload["vms"][0]
        self.assertEqual(
            {k: web[k] for k in ("vm_id", "allocated_mib", "limit_mib", "demand_mib", "resident_mib", "available_mib",
                                 "backed_mib", "instance_id")},
            {"vm_id": "ct-web", "allocated_mib": 768, "limit_mib": 768, "demand_mib": 250, "resident_mib": 360,
             "available_mib": 518, "backed_mib": 360, "instance_id": WEB_ID[:12]},
        )
        output = "\n".join(logs.output)
        self.assertIn("(0 below memory.max)", output)
        self.assertNotIn("balloon", output)

    def test_console_limits_become_memory_high_through_the_clamp(self):
        self.console.limits = {"ct-web": 512, "ct-etl": 64}  # 64 is below the 256 MiB floor
        agent = self.make_agent()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.changed, report.clamped), (2, 1))
        self.assertEqual(self.node.high(WEB_ID), str(512 * MIB))
        self.assertEqual(self.node.high(ETL_ID), str(256 * MIB))
        output = "\n".join(logs.output)
        self.assertIn("ct-web: memory.high max -> 512 MiB (limit 512 MiB)", output)
        self.assertIn("memory.high: 2 changed", output)
        # The next reading shows the new limit, and asking for the allocation releases it.
        self.console.limits = {"ct-web": 768}
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertEqual(self.console.requests[1]["payload"]["vms"][0]["limit_mib"], 512)
        self.assertEqual(self.node.high(WEB_ID), "max")
        self.assertIn("ct-web: memory.high 512 MiB -> max", "\n".join(logs.output))

    def test_dry_run_never_writes(self):
        self.console.limits = {"ct-web": 512}
        agent = self.make_agent(dry_run=True)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertEqual(self.node.high(WEB_ID), "max")
        self.assertIn("dry run, would set memory.high max -> 512 MiB", "\n".join(logs.output))

    def test_failsafe_raises_memory_high_of_a_starving_container(self):
        FakeNode.write(os.path.join(self.node.paths[WEB_ID], "memory.high"), str(400 * MIB))
        self.node.set(WEB_ID, current_mib=400, anon_mib=330, active_file_mib=10, inactive_file_mib=5, pgmajfault=10)
        now = [0.0]
        agent = self.make_agent(console_url=closed_port_url(), clock=lambda: now[0])
        now[0] = 3600.0
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            report = agent.run_once()
        self.assertEqual(report.failsafe_deflated, 1)
        # available was 400 - 340 = 60 MiB, under the 128 MiB floor: memory.high goes up one 256 MiB step.
        self.assertEqual(self.node.high(WEB_ID), str(656 * MIB))
        output = "\n".join(logs.output)
        self.assertIn("fail-safe: Console unreachable, raised ct-web memory.high 400 MiB -> 656 MiB", output)
        self.assertIn("fail-safe raised 1", output)

    def test_exit_release_goes_through_the_container_backend(self):
        self.console.limits = {"ct-web": 512}
        agent = self.make_agent()
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
        self.assertEqual([v["vm_id"] for v in agent.moved_vms()], ["ct-web"])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            deflated, failed = agent.deflate_on_exit(balloon_client=agent.fleet.exit_client(1.0))
        self.assertEqual((deflated, failed), (["ct-web"], []))
        self.assertEqual(self.node.high(WEB_ID), "max")
        output = "\n".join(logs.output)
        self.assertIn("ct-web: memory.high set back to max on exit", output)
        self.assertIn("exit: memory.high is back to max on all 1 container", output)

    def test_a_limited_container_that_disappears_is_still_released_or_skipped(self):
        self.console.limits = {"ct-web": 512}
        agent = self.make_agent()
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
        self.node.remove(WEB_ID)
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
        self.assertEqual([v["vm_id"] for v in agent.moved_vms()], ["ct-web"])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            deflated, failed = agent.deflate_on_exit()
        self.assertEqual((deflated, failed), (["ct-web"], []))
        self.assertIn("is gone, so it has no limit left to release", "\n".join(logs.output))


# --------------------------------------------------------------------------
# main(): config, startup and the release on exit
# --------------------------------------------------------------------------


class MainOnContainersTests(NodeTestCase):
    def setUp(self):
        super().setUp()
        self.console = FakeConsole()
        self.addCleanup(self.console.close)
        self.node.add(WEB_ID)

    def write_config(self, **containers):
        section = {"cgroup_root": self.node.cgroup, "proc_root": self.node.proc, "docker_command": None,
                   "discover_label": None}
        section.update(containers)
        raw = {
            "backend": "containers",
            "console_url": self.console.url,
            "host_name": "ct-test",
            "interval_seconds": 1,
            "containers": section,
            "vms": [{"vm_id": "ct-web", "container": WEB_ID, "workload": "web", "allocated_mib": 768}],
        }
        path = os.path.join(self.tmp, "agent.json")
        with open(path, "w") as handle:
            json.dump(raw, handle)
        return path

    def main(self, *flags, **containers):
        path = self.write_config(**containers)
        with mock.patch.object(ma, "FirecrackerFleet", side_effect=AssertionError("Firecracker must not be used")):
            with self.assertLogs(LOGGER, level="INFO") as logs:
                code = ma.main(["--config", path, *flags], environ={ma.API_KEY_ENV: KEY})
        return code, "\n".join(logs.output)

    def test_once_lowers_memory_high_then_releases_it_on_exit(self):
        self.console.limits = {"ct-web": 512}
        written = []
        real = mc.CgroupTree.set_high

        def record(tree, container_id, value):
            written.append(value)
            return real(tree, container_id, value)

        with mock.patch.object(mc.CgroupTree, "set_high", record):
            code, output = self.main("--once")
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(written, [512 * MIB, "max"])
        self.assertEqual(self.node.high(WEB_ID), "max")
        self.assertEqual(self.console.requests[0]["payload"]["host"]["platform"], "containers")
        self.assertIn("setting memory.high back to max on the 1 container this agent limited", output)
        self.assertIn("ct-web: memory.high set back to max on exit", output)
        self.assertNotIn("balloon deflated", output)

    def test_dry_run_leaves_memory_high_alone(self):
        self.console.limits = {"ct-web": 512}
        code, output = self.main("--once", "--dry-run")
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(self.node.high(WEB_ID), "max")
        self.assertNotIn("on exit", output)

    def test_a_failed_release_makes_the_exit_code_1(self):
        self.console.limits = {"ct-web": 512}
        real = mc.CgroupTree.set_high

        def fail_release(tree, container_id, value):
            if value == "max":
                return {"ok": False, "error": "read-only file system"}
            return real(tree, container_id, value)

        with mock.patch.object(mc.CgroupTree, "set_high", fail_release):
            code, output = self.main("--once")
        self.assertEqual(code, ma.EXIT_ITERATION_FAILED)
        self.assertEqual(self.node.high(WEB_ID), str(512 * MIB))
        self.assertIn("ct-web: could not set memory.high back to max on exit", output)
        self.assertIn("keep the memory.high last set: ct-web", output)

    def test_bad_container_sections_are_config_errors(self):
        cases = [
            {"helper_command": ["docker", "exec"]},  # and cgroup_root: two ways at once
            {"cgroup_root": None},  # and no helper: no way at all
            {"discover_label": "memoryos.managed=1"},  # discovery without docker
            {"surprise": True},
            {"helper_timeout_seconds": 0},
        ]
        for extra in cases:
            path = self.write_config(**extra)
            with self.assertLogs(LOGGER, level="ERROR"):
                self.assertEqual(ma.main(["--config", path, "--once"], environ={ma.API_KEY_ENV: KEY}), ma.EXIT_CONFIG, extra)
        self.assertEqual(self.console.requests, [])

    def test_a_helper_that_does_not_answer_stops_the_agent_at_start(self):
        command = [sys.executable, "-c", "import sys; sys.stderr.write('Error: No such container: helper'); sys.exit(1)"]
        path = self.write_config(cgroup_root=None, helper_command=command)
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            code = ma.main(["--config", path, "--once"], environ={ma.API_KEY_ENV: KEY})
        self.assertEqual(code, ma.EXIT_CONFIG)
        self.assertIn("No such container: helper", "\n".join(logs.output))

    def test_simulate_cannot_be_combined_with_containers(self):
        path = self.write_config()
        with self.assertLogs(LOGGER, level="ERROR") as logs:
            code = ma.main(["--config", path, "--once", "--simulate"], environ={ma.API_KEY_ENV: KEY})
        self.assertEqual(code, ma.EXIT_CONFIG)
        self.assertIn("--simulate", "\n".join(logs.output))

    def test_config_validation_of_container_entries(self):
        base = {"backend": "containers", "console_url": "http://127.0.0.1:8010", "host_name": "ct-a"}
        config = ma.validate_config(dict(base))
        self.assertEqual((config["backend"], config["vms"], config["containers"]), ("containers", [], {}))
        good = ma.validate_config(dict(base, vms=[{"vm_id": "w", "container": "memoryos-ct-web", "workload": "web"}]))
        self.assertEqual(good["vms"][0]["allocated_mib"], None)
        bad = [
            dict(base, backend="kubernetes"),
            dict(base, vms=[{"vm_id": "w", "workload": "web"}]),
            dict(base, vms=[{"vm_id": "w", "container": "c", "workload": "web", "allocated_mib": 0}]),
            dict(base, vms={"vm_id": "w"}),
            dict(base, containers=["docker"]),
        ]
        for raw in bad:
            with self.assertRaises(ma.ConfigError, msg=repr(raw)):
                ma.validate_config(raw)

    def test_example_config_for_containers_is_valid(self):
        config = ma.load_config(str(AGENT_DIR / "example-config-containers.json"))
        self.assertEqual(config["backend"], "containers")
        self.assertIn("helper_command", config["containers"])


if __name__ == "__main__":
    unittest.main()
