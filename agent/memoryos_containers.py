#!/usr/bin/env python3
"""MemoryOS container backend: Docker containers on cgroup v2, for memoryos_agent.py.

With "backend": "containers" in its config, the agent manages Docker containers
instead of Firecracker microVMs. Its loop, local clamp, fail-safe, exit release
and Console client stay the same; this module replaces where the readings come
from and where a new limit is written:

- allocation: the container's memory.max (docker run --memory),
- limit: memory.high, the kernel's soft limit, which the agent lowers and raises
  (memory.max is never changed),
- demand: the working set, anonymous memory plus active page cache (memory.stat
  anon + active_file),
- resident and backed: memory.current,
- available: limit minus working set,
- major faults: pgmajfault from memory.stat,
- release: memory.high set back to "max" (on exit, and when the Console asks for
  the whole allocation).

What this does and does not do. Lowering memory.high below what a container uses
makes the kernel reclaim that container's page cache, and throttle the container
while it stays above the limit. Without swap or zswap the kernel cannot reclaim
anonymous memory, so a lower limit does not free memory a program holds. On
containers MemoryOS is a calibrated sizer: the gain is how tightly containers
can be sized at a stated risk, not host memory handed back.

The agent reaches the cgroup files in one of two ways:
- directly ("cgroup_root"), when it runs as root on the Docker host;
- through a helper ("helper_command"), when it runs elsewhere, for example on a
  Mac next to colima. The helper is a privileged container started with
  --cgroupns=host that runs this file with the "serve" command and answers one
  JSON line per request on stdin and stdout:

      {"op": "ping"}                                    -> {"ok": true, ...}
      {"op": "read", "ids": ["<64 hex>", ...]}          -> {"ok": true, "containers": {...}, "host": {...}}
      {"op": "set_high", "id": "<64 hex>", "value": N}  -> {"ok": true}    (N in bytes, or "max")

  The helper writes nothing but memory.high, and only in the cgroup of a full
  64-character container id.

Containers are found by label (memoryos.managed=1 by default) through the docker
command line, and from the config's "vms" list. Labels memoryos.vm_id,
memoryos.workload, memoryos.allocated_mib and memoryos.min_limit_mib set the
container's name in the Console, its workload family and its sizes.

Standard library only, like the agent. See agent/README.md, "Containers (cgroup v2)".
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import re
import select
import subprocess
import sys
import time

try:
    import memoryos_agent as agent
except ImportError:  # run as a file with python3 -I, which leaves this directory off sys.path
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import memoryos_agent as agent

PLATFORM = "containers"
MIB = agent.MIB

DEFAULT_LABEL = "memoryos.managed=1"
LABEL_VM_ID = "memoryos.vm_id"
LABEL_WORKLOAD = "memoryos.workload"
LABEL_ALLOCATED = "memoryos.allocated_mib"
LABEL_MIN_LIMIT = "memoryos.min_limit_mib"

DEFAULT_HELPER_TIMEOUT_SECONDS = 5.0
DOCKER_TIMEOUT_SECONDS = 15.0
# Where a container's cgroup lives under the cgroup v2 root: Docker's cgroupfs
# driver (colima, most hosts) and its systemd driver.
CGROUP_LAYOUTS = ("docker/{id}", "system.slice/docker-{id}.scope")
CONTAINER_ID_RE = re.compile(r"[0-9a-f]{64}")
LABEL_FILTER_RE = re.compile(r"[A-Za-z0-9._/-]+(=[^\s=]+)?")
MAX_IDS_PER_READ = 1024
MAX_REPLY_BYTES = 8 * 1024 * 1024
MAX_HIGH_BYTES = 1 << 50

CONTAINER_SECTION_FIELDS = {
    "helper_command",
    "helper_timeout_seconds",
    "cgroup_root",
    "proc_root",
    "docker_command",
    "discover_label",
    "min_limit_mib",
}

log = logging.getLogger(agent.LOGGER_NAME)


class ContainerError(OSError):
    """A container, its cgroup or the helper could not be read or written.

    An OSError, so the agent's loop treats it like any other failed reading or write.
    """


# --------------------------------------------------------------------------
# cgroup v2 files
# --------------------------------------------------------------------------


def parse_keyed(text):
    """Parse "name value" lines (memory.stat, memory.events) into {name: int}."""
    values = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            values[parts[0]] = int(parts[1])
        except ValueError:
            continue
    return values


def parse_limit(text):
    """memory.high or memory.max: a number of bytes, or None for "max" (no limit)."""
    text = text.strip()
    if text == "max":
        return None
    value = int(text)
    if value < 0:
        raise ValueError(f"a memory limit cannot be negative: {value}")
    return value


def parse_pressure_total(text, kind="some"):
    """The cumulative stall time in microseconds from a PSI file (memory.pressure), 0 when absent."""
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != kind:
            continue
        for item in parts[1:]:
            name, sep, value = item.partition("=")
            if sep and name == "total":
                return int(value)
    return 0


def _limit_text(value):
    """What to write to memory.high: "max", or a whole number of bytes. Raises ValueError otherwise."""
    if value == "max":
        return "max"
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= MAX_HIGH_BYTES:
        raise ValueError(f"memory.high must be a positive number of bytes or 'max', got {value!r}")
    return str(value)


class CgroupTree:
    """Reads container cgroups under `cgroup_root` and sets their memory.high.

    `cgroup_root` is normally /sys/fs/cgroup (the host's cgroup namespace) and
    `proc_root` normally /proc; tests use a fake tree in a temporary directory.
    request() answers the same JSON requests as the helper, so the agent uses a
    CgroupTree and a HelperPipe the same way.
    """

    def __init__(self, cgroup_root="/sys/fs/cgroup", proc_root="/proc", layouts=CGROUP_LAYOUTS):
        self.cgroup_root = cgroup_root
        self.proc_root = proc_root
        self.layouts = tuple(layouts)

    def describe(self):
        return f"cgroups under {self.cgroup_root}"

    def path_for(self, container_id):
        """The container's cgroup directory, or None when there is none (the container stopped)."""
        if not isinstance(container_id, str) or not CONTAINER_ID_RE.fullmatch(container_id):
            raise ValueError("a container is named by its full id: 64 lowercase hex characters")
        for layout in self.layouts:
            path = os.path.join(self.cgroup_root, layout.format(id=container_id))
            if os.path.isfile(os.path.join(path, "memory.current")):
                return path
        return None

    @staticmethod
    def _read(path, name, required=True):
        try:
            with open(os.path.join(path, name), encoding="ascii", errors="replace") as handle:
                return handle.read()
        except FileNotFoundError:
            if required:
                raise
            return ""

    def read_container(self, container_id):
        """Raw cgroup numbers for one container (bytes, counts, microseconds), or an error entry."""
        path = self.path_for(container_id)
        if path is None:
            return {"error": "no cgroup: the container is not running", "missing": True}
        stat = parse_keyed(self._read(path, "memory.stat"))
        events = parse_keyed(self._read(path, "memory.events", required=False))
        return {
            "current": int(self._read(path, "memory.current").strip()),
            "high": parse_limit(self._read(path, "memory.high")),
            "max": parse_limit(self._read(path, "memory.max")),
            "anon": stat.get("anon", 0),
            "file": stat.get("file", 0),
            "active_file": stat.get("active_file", 0),
            "inactive_file": stat.get("inactive_file", 0),
            "pgmajfault": stat.get("pgmajfault"),
            # Evicted page cache the program needed again: harm that stall time misses.
            "refault_file": stat.get("workingset_refault_file", stat.get("workingset_refault", 0)),
            "events_high": events.get("high", 0),
            "oom_kill": events.get("oom_kill", 0),
            "stall_us": parse_pressure_total(self._read(path, "memory.pressure", required=False)),
        }

    def read_host(self):
        """The node's /proc/meminfo and /proc/pressure/memory as text (PSI is None when absent)."""
        with open(os.path.join(self.proc_root, "meminfo"), encoding="ascii", errors="replace") as handle:
            meminfo = handle.read()
        try:
            with open(os.path.join(self.proc_root, "pressure", "memory"), encoding="ascii", errors="replace") as handle:
                psi = handle.read()
        except OSError:
            psi = None
        return {"meminfo": meminfo, "psi": psi}

    def set_high(self, container_id, value):
        text = _limit_text(value)
        path = self.path_for(container_id)
        if path is None:
            return {"ok": False, "missing": True, "error": "no cgroup: the container is not running"}
        try:
            with open(os.path.join(path, "memory.high"), "w", encoding="ascii") as handle:
                handle.write(text)
        except OSError as err:
            return {"ok": False, "error": f"cannot write memory.high: {agent._describe_error(err)}"}
        return {"ok": True}

    def request(self, message):
        """Answer one request (see the module docstring). Never raises for a bad request."""
        op = message.get("op") if isinstance(message, dict) else None
        if op == "ping":
            return {"ok": True, "version": agent.AGENT_VERSION, "cgroup_root": self.cgroup_root}
        if op == "read":
            ids = message.get("ids")
            if not isinstance(ids, list) or len(ids) > MAX_IDS_PER_READ:
                return {"ok": False, "error": f"'ids' must be a list of at most {MAX_IDS_PER_READ} container ids"}
            containers = {}
            for container_id in ids:
                key = container_id if isinstance(container_id, str) else repr(container_id)
                try:
                    containers[key] = self.read_container(container_id)
                except (OSError, ValueError) as err:
                    containers[key] = {"error": agent._describe_error(err)}
            try:
                host = self.read_host()
            except OSError as err:
                return {"ok": False, "error": f"cannot read the node's memory: {agent._describe_error(err)}"}
            return {"ok": True, "containers": containers, "host": host}
        if op == "set_high":
            try:
                return self.set_high(message.get("id"), message.get("value"))
            except ValueError as err:
                return {"ok": False, "error": str(err)}
        return {"ok": False, "error": f"unknown op {agent._one_line(repr(op), 40)}"}

    def close(self):
        pass


def serve(tree, stdin, stdout):
    """The helper's loop: one JSON request per line in, one JSON reply per line out."""
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            reply = tree.request(json.loads(line))
        except Exception as err:  # noqa: BLE001 - every failure goes back over the pipe
            reply = {"ok": False, "error": f"{type(err).__name__}: {agent._one_line(str(err), 200)}"}
        stdout.write(json.dumps(reply, separators=(",", ":")) + "\n")
        stdout.flush()


# --------------------------------------------------------------------------
# The helper, driven over a pipe
# --------------------------------------------------------------------------


class _HelperGone(Exception):
    """The helper process ended or its pipe broke; the request may be retried once."""


class HelperPipe:
    """Talks to the cgroup helper (normally `docker exec -i <helper> python3 -u memoryos_containers.py serve`).

    The helper is started on first use and again after it ends. It runs in its
    own session, so the Ctrl-C that stops the agent does not reach it and the
    exit release can still go through it. A request that gets no answer within
    `timeout` seconds stops the helper process, and the next request starts a new one.
    """

    def __init__(self, command, timeout=DEFAULT_HELPER_TIMEOUT_SECONDS):
        self.command = list(command)
        self.timeout = float(timeout)
        self._proc = None
        self._buffer = b""

    def describe(self):
        return "the cgroup helper (" + " ".join(self.command) + ")"

    def request(self, message):
        data = (json.dumps(message, separators=(",", ":")) + "\n").encode("utf-8")
        last = None
        for _attempt in range(2):
            self._ensure_started()
            try:
                view = memoryview(data)
                while view:
                    written = self._proc.stdin.write(view)
                    if not written:
                        raise _HelperGone("its input is not taking data")
                    view = view[written:]
                line = self._readline()
            except (BrokenPipeError, ConnectionResetError, _HelperGone) as err:
                last = self._stop(reason=str(err) or type(err).__name__)
                continue
            try:
                reply = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                self._stop()
                raise ContainerError("the cgroup helper answered with something that is not JSON") from None
            if not isinstance(reply, dict):
                raise ContainerError("the cgroup helper answered with something that is not a JSON object")
            return reply
        raise ContainerError(
            f"the cgroup helper stopped answering ({last}). Is the helper container running? "
            "See agent/README.md, 'Containers (cgroup v2)'."
        )

    def _ensure_started(self):
        if self._proc is not None and self._proc.poll() is None:
            return
        if self._proc is not None:
            reason = self._stop(reason="it had exited")  # closes the old pipes
            log.info("restarting the cgroup helper (%s)", reason)
        self._buffer = b""
        try:
            self._proc = subprocess.Popen(
                self.command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=0,
                start_new_session=True,  # the terminal's Ctrl-C must not kill it before the exit release
            )
        except OSError as err:
            self._proc = None
            raise ContainerError(f"cannot start the cgroup helper ({self.command[0]}): {agent._describe_error(err)}") from None

    def _readline(self):
        deadline = time.monotonic() + self.timeout
        fd = self._proc.stdout.fileno()
        while b"\n" not in self._buffer:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                self._stop()
                raise ContainerError(f"the cgroup helper did not answer within {self.timeout:g} s")
            ready, _, _ = select.select([fd], [], [], remaining)
            if not ready:
                continue
            chunk = os.read(fd, 65536)
            if not chunk:
                raise _HelperGone("it exited")
            self._buffer += chunk
            if len(self._buffer) > MAX_REPLY_BYTES:
                self._stop()
                raise ContainerError("the cgroup helper's answer is too large")
        line, _, self._buffer = self._buffer.partition(b"\n")
        return line

    def _stop(self, reason=""):
        """Stop the helper process. Returns a short description of why it ended, for the log."""
        proc, self._proc = self._proc, None
        self._buffer = b""
        if proc is None:
            return reason
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            proc.kill()
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
        detail = ""
        try:
            if proc.returncode is not None:
                detail = proc.stderr.read(4096).decode("utf-8", "replace")
        except (OSError, ValueError):
            detail = ""
        finally:
            for stream in (proc.stdout, proc.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
        parts = [reason] if reason else []
        if proc.returncode is not None:
            parts.append(f"exit code {proc.returncode}")
        if detail.strip():
            parts.append(agent._one_line(detail.strip().splitlines()[-1], 160))
        return "; ".join(parts)

    def close(self):
        """End the helper process (it exits when its stdin closes)."""
        self._stop()


# --------------------------------------------------------------------------
# Finding containers: the docker command line
# --------------------------------------------------------------------------


class DockerCLI:
    """The two docker commands discovery needs: `ps` by label and `inspect`."""

    def __init__(self, command=("docker",), timeout=DOCKER_TIMEOUT_SECONDS):
        self.command = list(command)
        self.timeout = float(timeout)

    def _run(self, *args):
        try:
            return subprocess.run(
                [*self.command, *args],
                capture_output=True,
                text=True,
                timeout=self.timeout,
                start_new_session=True,
            )
        except subprocess.TimeoutExpired:
            raise ContainerError(f"docker {args[0]} did not answer within {self.timeout:g} s") from None
        except OSError as err:
            raise ContainerError(f"cannot run {self.command[0]}: {agent._describe_error(err)}") from None

    def labelled(self, label):
        """Full ids of the running containers that carry `label` ("key" or "key=value")."""
        result = self._run("ps", "--no-trunc", "--filter", f"label={label}", "--format", "{{.ID}}")
        if result.returncode != 0:
            raise ContainerError(f"docker ps failed: {agent._one_line(result.stderr, 200)}")
        return [line.strip() for line in result.stdout.splitlines() if line.strip()]

    def inspect(self, refs):
        """`docker inspect` objects for the containers named by id or name. Missing ones are left out."""
        if not refs:
            return []
        result = self._run("inspect", "--type", "container", *refs)
        try:
            data = json.loads(result.stdout or "[]")
        except ValueError:
            raise ContainerError(f"docker inspect failed: {agent._one_line(result.stderr, 200)}") from None
        if not isinstance(data, list):
            raise ContainerError("docker inspect did not answer with a list")
        return [info for info in data if isinstance(info, dict)]


def _label_int(labels, name):
    value = labels.get(name)
    if value is None or value == "":
        return None
    text = str(value).strip()
    if not text.isdigit():
        raise ValueError(f"label {name}={agent._one_line(text, 20)!r} is not a whole number")
    return int(text)


def instance_id_for(container_id, started_at=""):
    """What identifies one run of a container: its short id plus its start time (at most 64 characters)."""
    started = "".join(ch for ch in str(started_at) if ch.isascii() and ch.isprintable() and not ch.isspace())
    text = f"{container_id[:12]}:{started}" if started else container_id[:12]
    return text[:64]


def vm_from_inspect(info, entry=None, default_min_limit_mib=None):
    """Return (vm dict, None) for one `docker inspect` object, or (None, why it was skipped).

    `entry` is the container's entry in the config's "vms" list, if any; its
    fields win over the container's labels.
    """
    entry = entry or {}
    container_id = info.get("Id")
    if not isinstance(container_id, str) or not CONTAINER_ID_RE.fullmatch(container_id):
        return None, "docker inspect gave no container id"
    name = str(info.get("Name") or "").lstrip("/") or container_id[:12]
    state = info.get("State") if isinstance(info.get("State"), dict) else {}
    if not state.get("Running"):
        return None, f"container {name} is not running"
    config = info.get("Config") if isinstance(info.get("Config"), dict) else {}
    labels = config.get("Labels") if isinstance(config.get("Labels"), dict) else {}
    vm_id = entry.get("vm_id") or labels.get(LABEL_VM_ID) or name
    if not isinstance(vm_id, str) or not agent._NAME_RE.fullmatch(vm_id):
        return None, (
            f"container {name}: {agent._one_line(repr(vm_id), 70)} cannot be a VM name (1 to 64 letters, digits, "
            f"dots, colons, dashes or underscores); set the label {LABEL_VM_ID}"
        )
    workload = entry.get("workload") or labels.get(LABEL_WORKLOAD) or "web"
    try:
        allocated = entry.get("allocated_mib") or _label_int(labels, LABEL_ALLOCATED)
        min_limit = entry.get("min_limit_mib")
        if min_limit is None:
            min_limit = _label_int(labels, LABEL_MIN_LIMIT)
    except ValueError as err:
        return None, f"container {name}: {err}"
    if not allocated:
        host_config = info.get("HostConfig") if isinstance(info.get("HostConfig"), dict) else {}
        memory = host_config.get("Memory")
        if isinstance(memory, int) and not isinstance(memory, bool) and memory > 0:
            allocated = memory // MIB
    if not allocated:
        return None, (
            f"container {name} has no memory limit, so there is no allocation to size against; "
            f"start it with --memory (or set the label {LABEL_ALLOCATED})"
        )
    allocated = int(allocated)
    if min_limit is None:
        min_limit = default_min_limit_mib
    if min_limit is None:
        min_limit = agent.DEFAULT_MIN_LIMIT_MIB
    min_limit = max(0, min(int(min_limit), allocated))
    pid = state.get("Pid")
    return {
        "vm_id": vm_id,
        "workload": workload,
        "allocated_mib": allocated,
        "min_limit_mib": min_limit,
        "container": name,
        "container_id": container_id,
        "instance_id": instance_id_for(container_id, state.get("StartedAt") or ""),
        "pid": pid if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0 else 0,
        "api_socket": None,
        "deflate_on_oom": False,
    }, None


def static_vm(entry, default_min_limit_mib=None):
    """A vm dict for a config entry when there is no docker command: full id and allocation given."""
    allocated = int(entry["allocated_mib"])
    min_limit = entry.get("min_limit_mib")
    if min_limit is None:
        min_limit = default_min_limit_mib if default_min_limit_mib is not None else agent.DEFAULT_MIN_LIMIT_MIB
    container_id = entry["container"]
    return {
        "vm_id": entry["vm_id"],
        "workload": entry["workload"],
        "allocated_mib": allocated,
        "min_limit_mib": max(0, min(int(min_limit), allocated)),
        "container": container_id[:12],
        "container_id": container_id,
        "instance_id": instance_id_for(container_id),
        "pid": 0,
        "api_socket": None,
        "deflate_on_oom": False,
    }


# --------------------------------------------------------------------------
# Readings: cgroup numbers to the agent's VMReading
# --------------------------------------------------------------------------


def _count(raw, name, required=True):
    value = raw.get(name)
    if value is None:
        if required:
            raise ValueError(f"the cgroup reading has no {name}")
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"the cgroup value {name} is not a whole number: {agent._one_line(repr(value), 40)}")
    return value


def reading_from_cgroup(vm, raw, previous_major_faults=None):
    """Turn one container's cgroup numbers into a VMReading, in MiB.

    - allocation = the container's memory.max (vm["allocated_mib"])
    - limit = memory.high, or the allocation when memory.high is "max"
    - demand = working set = anon + active_file
    - resident = memory.current (page cache and kernel memory included)
    - available = limit - working set, never below 0
    - major_faults = pgmajfault since the previous reading

    The agent's clamp works in balloon units, so the gap between allocation
    and limit is reported as the balloon's target and actual size. A cgroup
    applies a new memory.high at once, so the two are always equal.
    """
    allocated = int(vm["allocated_mib"])
    allocated_bytes = allocated * MIB
    high = raw.get("high")
    if high is not None:
        high = _count(raw, "high")
    limit_bytes = allocated_bytes if high is None else min(high, allocated_bytes)
    limit_mib = limit_bytes // MIB
    working = _count(raw, "anon") + _count(raw, "active_file")
    current = _count(raw, "current")
    available_mib = min(allocated, max(0, limit_bytes - working) // MIB)
    faults_total = _count(raw, "pgmajfault", required=False)
    if faults_total is None or previous_major_faults is None or faults_total < previous_major_faults:
        faults = 0
    else:
        faults = faults_total - previous_major_faults
    gap = max(0, allocated - limit_mib)
    return agent.VMReading(
        vm_id=vm["vm_id"],
        workload=vm["workload"],
        allocated_mib=allocated,
        demand_mib=min(allocated, agent.bytes_to_mib(working)),
        limit_mib=limit_mib,
        resident_mib=min(allocated, agent.bytes_to_mib(current)),
        major_faults=faults,
        available_mib=available_mib,
        available_estimate_mib=available_mib,
        balloon_target_mib=gap,
        balloon_actual_mib=gap,
        major_faults_total=faults_total,
    )


# --------------------------------------------------------------------------
# The fleet the agent drives
# --------------------------------------------------------------------------


class ContainerFleet:
    """Docker containers on one cgroup v2 node, in the shape the agent's loop expects.

    Each interval begin_interval() finds the containers (by label and from the
    config) and reads all of them and the node in one request. read_reading()
    and read_backing() then answer from that snapshot. set_balloon(vm, amount)
    writes memory.high = allocation - amount, or "max" when amount is 0, which
    is also how the exit release gives a container its whole allocation back.
    """

    platform = PLATFORM
    actuator = "memory.high"
    backing_name = "container"
    instance_noun = "container"

    def __init__(self, access, docker=None, label=DEFAULT_LABEL, configured=(), default_min_limit_mib=None):
        self.access = access
        self.docker = docker
        self.label = label or None
        self.configured = [dict(entry) for entry in configured]
        self.default_min_limit_mib = default_min_limit_mib
        self._vms = []
        self._raw = {}
        self._host = None
        self._notes = {}  # what was last logged per subject, so a problem is logged once

    def describe(self):
        parts = []
        if self.label:
            parts.append(f"containers labelled {self.label}")
        if self.configured:
            count = len(self.configured)
            parts.append(f"{count} configured container{'' if count == 1 else 's'}")
        return " and ".join(parts) + f", through {self.access.describe()}"

    # -- discovery ----------------------------------------------------------

    def _note(self, subject, message, level=logging.WARNING):
        if self._notes.get(subject) != message:
            log.log(level, "%s", message)
            self._notes[subject] = message

    def _clear(self, subject, message=None):
        if self._notes.pop(subject, None) is not None and message:
            log.info("%s", message)

    def discover(self):
        """The containers to manage this interval, as the agent's vm dicts."""
        if self.docker is None:
            return [static_vm(entry, self.default_min_limit_mib) for entry in self.configured]
        try:
            labelled = self.docker.labelled(self.label) if self.label else []
            refs = list(dict.fromkeys(labelled + [entry["container"] for entry in self.configured]))
            infos = self.docker.inspect(refs)
        except ContainerError as err:
            self._note(
                "discovery",
                f"cannot list containers, keeping the last list of {len(self._vms)}: {agent._describe_error(err)}",
            )
            return list(self._vms)
        self._clear("discovery", "listing containers works again")

        vms, seen, claimed = [], set(), set()

        def add(vm, reason, subject):
            if vm is None:
                self._note(subject, f"skipped: {reason}")
                return
            self._notes.pop(subject, None)
            if vm["vm_id"] in seen:
                self._note(subject, f"skipped container {vm['container']}: the name {vm['vm_id']} is already in use")
                return
            seen.add(vm["vm_id"])
            claimed.add(vm["container_id"])
            vms.append(vm)

        for entry in self.configured:
            ref = entry["container"]
            info = next(
                (
                    each
                    for each in infos
                    if str(each.get("Name") or "").lstrip("/") == ref or str(each.get("Id") or "").startswith(ref)
                ),
                None,
            )
            subject = f"configured:{entry['vm_id']}"
            if info is None:
                self._note(subject, f"{entry['vm_id']}: container {ref} not found")
                continue
            vm, reason = vm_from_inspect(info, entry, self.default_min_limit_mib)
            add(vm, reason, subject)
        labelled_ids = set(labelled)
        for info in infos:
            container_id = info.get("Id")
            if container_id not in labelled_ids or container_id in claimed:
                continue
            vm, reason = vm_from_inspect(info, None, self.default_min_limit_mib)
            add(vm, reason, f"labelled:{container_id}")

        before = {vm["vm_id"]: vm for vm in self._vms}
        for vm in vms:
            old = before.get(vm["vm_id"])
            if old is None or old["container_id"] != vm["container_id"]:
                log.info(
                    "%s: managing container %s (%s), memory.max %d MiB, workload %s",
                    vm["vm_id"], vm["container"], vm["container_id"][:12], vm["allocated_mib"], vm["workload"],
                )
                if vm["workload"] not in agent.WORKLOAD_FAMILIES:
                    self._note(
                        f"workload:{vm['vm_id']}",
                        f"{vm['vm_id']}: workload {vm['workload']!r} is not a known family; the Console may file it as web",
                    )
        current = {vm["vm_id"] for vm in vms}
        for vm_id in before:
            if vm_id not in current:
                log.info("%s: container no longer found or running; no longer managed", vm_id)
        return vms

    # -- the agent's fleet interface ---------------------------------------

    def begin_interval(self):
        """Find the containers, then read all of them and the node in one request."""
        self._raw, self._host = {}, None
        self._vms = self.discover()
        reply = self.access.request({"op": "read", "ids": [vm["container_id"] for vm in self._vms]})
        if not reply.get("ok"):
            raise ContainerError(f"cgroup read failed: {agent._one_line(str(reply.get('error')), 200)}")
        containers, host = reply.get("containers"), reply.get("host")
        if not isinstance(containers, dict) or not isinstance(host, dict) or not isinstance(host.get("meminfo"), str):
            raise ContainerError("the cgroup reading is missing its containers or host part")
        self._raw, self._host = containers, host

    def current_vms(self):
        """The containers found by the last begin_interval()."""
        return list(self._vms)

    def read_host(self):
        if self._host is None:
            raise ContainerError("the node was not read this interval")
        psi = self._host.get("psi")
        return agent.host_reading_from_text(self._host["meminfo"], psi if isinstance(psi, str) else None)

    def _container(self, vm):
        raw = self._raw.get(vm.get("container_id"))
        if not isinstance(raw, dict):
            raise ContainerError(f"container {vm.get('container')} was not read this interval")
        if "error" in raw:
            raise ContainerError(f"container {vm.get('container')}: {agent._one_line(str(raw['error']), 160)}")
        return raw

    def read_reading(self, vm, previous_major_faults=None):
        return reading_from_cgroup(vm, self._container(vm), previous_major_faults)

    def read_backing(self, vm):
        """memory.current, and an instance id that changes when the container is recreated or restarted."""
        raw = self._container(vm)
        return agent.ProcessBacking(
            pid=int(vm.get("pid") or 0),
            backed_mib=agent.bytes_to_mib(_count(raw, "current")),
            instance_id=vm["instance_id"],
        )

    def set_balloon(self, vm, amount_mib):
        """Set memory.high to allocation - amount_mib, or back to "max" when amount_mib is 0."""
        amount = int(amount_mib)
        allocated = int(vm["allocated_mib"])
        value = "max" if amount <= 0 else max(1, allocated - amount) * MIB
        reply = self.access.request({"op": "set_high", "id": vm["container_id"], "value": value})
        if reply.get("ok"):
            return
        if reply.get("missing") and value == "max":
            log.info("%s: container %s is gone, so it has no limit left to release", vm["vm_id"], vm["container"])
            return
        raise ContainerError(
            f"cannot set memory.high of container {vm['container']}: {agent._one_line(str(reply.get('error')), 160)}"
        )

    def exit_client(self, timeout):
        """What releases the containers on exit: this fleet, through the same helper or cgroup tree."""
        return self

    def close(self):
        self.access.close()


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------


def _command(section, name, default):
    value = section.get(name, default)
    if value is None:
        return None
    if not isinstance(value, list) or not value or not all(isinstance(part, str) and part for part in value):
        raise ValueError(f"containers.{name} must be a list of strings, for example [\"docker\"]")
    return list(value)


def build_fleet(config):
    """A ContainerFleet from a validated agent config. Raises ValueError with a plain reason.

    When a helper is configured, it is started and must answer before the agent begins.
    """
    section = config.get("containers") or {}
    if not isinstance(section, dict):
        raise ValueError("containers must be a JSON object")
    unknown = sorted(set(section) - CONTAINER_SECTION_FIELDS)
    if unknown:
        raise ValueError(f"containers has fields this agent does not know: {', '.join(unknown)}")
    helper_command = _command(section, "helper_command", None)
    cgroup_root = section.get("cgroup_root")
    if (helper_command is None) == (cgroup_root is None):
        raise ValueError(
            "containers needs exactly one of helper_command (a privileged helper container reads the cgroups) "
            "or cgroup_root (the agent runs as root on the Docker host and reads /sys/fs/cgroup itself)"
        )
    timeout = section.get("helper_timeout_seconds", DEFAULT_HELPER_TIMEOUT_SECONDS)
    if not agent._is_finite_number(timeout) or not 0.5 <= timeout <= 60:
        raise ValueError("containers.helper_timeout_seconds must be a number from 0.5 to 60")
    if helper_command is not None:
        access = HelperPipe(helper_command, timeout=timeout)
    else:
        proc_root = section.get("proc_root", "/proc")
        if not isinstance(cgroup_root, str) or not cgroup_root or not isinstance(proc_root, str) or not proc_root:
            raise ValueError("containers.cgroup_root and containers.proc_root must be paths")
        access = CgroupTree(cgroup_root, proc_root)
    docker_command = _command(section, "docker_command", ["docker"])
    label = section.get("discover_label", DEFAULT_LABEL)
    if label is not None and (not isinstance(label, str) or (label and not LABEL_FILTER_RE.fullmatch(label))):
        raise ValueError('containers.discover_label must be "key" or "key=value", for example "memoryos.managed=1"')
    label = label or None
    min_limit = section.get("min_limit_mib")
    if min_limit is not None and (isinstance(min_limit, bool) or not isinstance(min_limit, int) or min_limit < 0):
        raise ValueError("containers.min_limit_mib must be a whole number of MiB")
    configured = list(config.get("vms") or [])
    if docker_command is None:
        if label:
            raise ValueError("containers.discover_label needs docker_command (set discover_label to null to turn it off)")
        for entry in configured:
            if not CONTAINER_ID_RE.fullmatch(str(entry.get("container") or "")) or not entry.get("allocated_mib"):
                raise ValueError(
                    f"{entry.get('vm_id')}: without docker_command, each container needs its full 64-character id "
                    "in 'container' and its allocated_mib"
                )
    if not configured and not label:
        raise ValueError("there is nothing to manage: list containers in vms, or set containers.discover_label")
    fleet = ContainerFleet(
        access,
        docker=DockerCLI(docker_command) if docker_command else None,
        label=label,
        configured=configured,
        default_min_limit_mib=min_limit,
    )
    try:
        reply = access.request({"op": "ping"})
    except OSError as err:
        access.close()
        raise ValueError(f"{access.describe()} does not answer: {agent._describe_error(err)}") from None
    if not reply.get("ok"):
        access.close()
        raise ValueError(f"{access.describe()} does not answer: {agent._one_line(str(reply.get('error')), 160)}")
    return fleet


# --------------------------------------------------------------------------
# Command line: the helper
# --------------------------------------------------------------------------


def main(argv=None):
    parser = argparse.ArgumentParser(
        prog="memoryos_containers.py",
        description="MemoryOS container backend. 'serve' runs the cgroup helper inside a privileged container.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    serve_cmd = commands.add_parser(
        "serve", help="answer JSON requests on stdin and stdout (run with --cgroupns=host and --privileged)"
    )
    serve_cmd.add_argument("--cgroup-root", default="/sys/fs/cgroup", help="the cgroup v2 root (default /sys/fs/cgroup)")
    serve_cmd.add_argument("--proc-root", default="/proc", help="where to read the node's meminfo and PSI (default /proc)")
    args = parser.parse_args(argv)
    if args.command == "serve":
        serve(CgroupTree(args.cgroup_root, args.proc_root), sys.stdin, sys.stdout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
