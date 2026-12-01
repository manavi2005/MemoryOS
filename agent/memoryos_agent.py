#!/usr/bin/env python3
"""MemoryOS host agent for Linux/KVM servers that run Firecracker microVMs.

Every interval the agent:

1. reads host memory use (/proc/meminfo) and memory pressure (/proc/pressure/memory),
2. reads each microVM's balloon statistics over its Firecracker API socket,
3. posts the readings to the MemoryOS Console (POST /api/v1/ingest/),
4. applies the memory limits the Console sends back by resizing each VM's balloon
   (PATCH /balloon), through a local safety clamp the Console cannot override.

If the Console cannot be reached for a while, a local fail-safe may deflate the
balloon of a VM that is running out of memory, but only when the host has room.
The agent never inflates a balloon without an answer from the Console.

Standard library only, so it runs with the system python3 on a minimal host.
See agent/README.md for what it reads and sends, permissions, and a systemd unit.
"""

from __future__ import annotations

import argparse
import email.utils
import http.client
import ipaddress
import json
import logging
import math
import os
import random
import re
import signal
import socket
import ssl
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import namedtuple
from dataclasses import dataclass
from datetime import timezone

AGENT_VERSION = "0.1.0"
API_KEY_ENV = "MEMORYOS_AGENT_KEY"
INGEST_PATH = "/api/v1/ingest/"
LOGGER_NAME = "memoryos_agent"

MIB = 1024 * 1024

# Local safety clamp. A balloon target may rise by at most this much in one
# step, measured from the balloon's actual size, so a bad or hostile answer
# from the Console can only take memory away from a guest gradually.
MAX_INFLATE_STEP_MIB = 1024
# Memory a guest always keeps, whatever the Console asks (overridable per VM).
DEFAULT_MIN_LIMIT_MIB = 256

DEFAULT_INTERVAL_SECONDS = 10.0
DEFAULT_REQUEST_TIMEOUT_SECONDS = 10.0
DEFAULT_SOCKET_TIMEOUT_SECONDS = 2.0
BACKOFF_CAP_SECONDS = 60.0
MAX_RETRY_AFTER_SECONDS = 600.0
MAX_RESPONSE_BYTES = 1024 * 1024

EXIT_OK = 0
EXIT_ITERATION_FAILED = 1
EXIT_CONFIG = 2
EXIT_AUTH = 3

# Mirrors the keys of engine/catalog.py WORKLOAD_FAMILIES. The agent cannot
# import the engine (it ships alone), so a test checks the two stay in sync.
WORKLOAD_FAMILIES = (
    "web",
    "batch",
    "ml_inference",
    "ci_build",
    "agent_sandbox",
    "idle",
    "leaky",
)

DEFAULT_FAILSAFE = {
    "enabled": True,
    # Seconds without a successful answer from the Console before the fail-safe may act.
    "after_seconds": 60.0,
    # A guest with less MemAvailable than this is treated as starving.
    "guest_min_available_mib": 128,
    # How much one fail-safe step deflates a starving guest's balloon.
    "step_mib": 256,
    # The fail-safe never lets the host's own MemAvailable fall below this.
    "host_min_available_mib": 1024,
}

log = logging.getLogger(LOGGER_NAME)


# --------------------------------------------------------------------------
# Errors
# --------------------------------------------------------------------------


class AgentError(Exception):
    """Base class for the errors the agent knows how to handle."""


class ConfigError(AgentError):
    """The config file or environment is unusable. The agent does not start."""


class AuthError(AgentError):
    """The Console rejected the agent key (HTTP 401 or 403). The agent stops."""

    def __init__(self, status, detail=""):
        self.status = status
        self.detail = detail
        super().__init__(f"HTTP {status}: {detail}" if detail else f"HTTP {status}")


class RateLimited(AgentError):
    """The Console answered 429. `retry_after` is in seconds, or None if it gave no hint."""

    def __init__(self, retry_after, detail=""):
        self.retry_after = retry_after
        super().__init__(detail or "rate limited")


class ConsoleUnavailable(AgentError):
    """A 5xx answer, a network error, or a malformed response. Retried with backoff."""


class ConsoleRejected(AgentError):
    """Another 4xx answer, or a redirect the agent refuses to follow."""


class FirecrackerError(AgentError):
    """The Firecracker API answered with an error status."""

    def __init__(self, status, fault_message=""):
        self.status = status
        self.fault_message = fault_message
        super().__init__(f"Firecracker API HTTP {status}: {fault_message}")


# --------------------------------------------------------------------------
# Host readings (/proc)
# --------------------------------------------------------------------------


def parse_psi(text, kind="some", window="avg10"):
    """Return one value from a Linux PSI file such as /proc/pressure/memory.

    The file looks like:
        some avg10=0.12 avg60=0.05 avg300=0.01 total=123456
        full avg10=0.00 avg60=0.00 avg300=0.00 total=4567
    By default this returns the "some avg10" value: the share of the last
    10 seconds in which at least one task waited for memory, from 0 to 100.
    Raises ValueError when the value is missing.
    """
    for line in text.splitlines():
        parts = line.split()
        if not parts or parts[0] != kind:
            continue
        for item in parts[1:]:
            name, sep, value = item.partition("=")
            if sep and name == window:
                number = float(value)
                if not math.isfinite(number) or number < 0:
                    raise ValueError(f"PSI {kind} {window} is not a valid percentage: {value!r}")
                return number
    raise ValueError(f"no '{kind} {window}=' value in PSI text")


def parse_meminfo(text):
    """Parse /proc/meminfo into {field name: integer value}.

    Most values are in kB (the kernel means KiB); a few, such as
    HugePages_Total, are plain counts. Lines that do not parse are skipped.
    """
    values = {}
    for line in text.splitlines():
        name, sep, rest = line.partition(":")
        if not sep:
            continue
        parts = rest.split()
        if not parts:
            continue
        try:
            values[name.strip()] = int(parts[0])
        except ValueError:
            continue
    return values


@dataclass
class HostReading:
    """Host memory for one interval. `psi_some_avg10` is None when the kernel has no PSI."""

    total_mib: int
    available_mib: int
    psi_some_avg10: float | None = None

    @property
    def used_mib(self):
        return max(0, self.total_mib - self.available_mib)

    def to_payload(self):
        """The "host" object of the ingest request."""
        psi = self.psi_some_avg10 if self.psi_some_avg10 is not None else 0.0
        return {"used_mib": self.used_mib, "psi_some_avg10": round(psi, 2)}


def host_reading_from_text(meminfo_text, psi_text=None):
    """Build a HostReading from the text of /proc/meminfo and /proc/pressure/memory."""
    info = parse_meminfo(meminfo_text)
    if "MemTotal" not in info:
        raise ValueError("meminfo has no MemTotal line")
    available_kib = info.get("MemAvailable")
    if available_kib is None:
        # Kernels before 3.14 have no MemAvailable; free plus buffers plus page
        # cache is the classic approximation.
        available_kib = info.get("MemFree", 0) + info.get("Buffers", 0) + info.get("Cached", 0)
    psi = None
    if psi_text is not None:
        try:
            psi = parse_psi(psi_text)
        except ValueError:
            psi = None
    return HostReading(
        total_mib=info["MemTotal"] // 1024,
        available_mib=min(available_kib, info["MemTotal"]) // 1024,
        psi_some_avg10=psi,
    )


def read_host_from_proc(proc_root="/proc"):
    """Read host memory and pressure from `proc_root` (normally /proc).

    A missing PSI file is not an error (kernels before 4.20, CONFIG_PSI off, or
    booted with psi=0); the reading then has psi_some_avg10 = None. A missing
    meminfo raises OSError, because without it there is nothing to report.
    """
    with open(os.path.join(proc_root, "meminfo"), encoding="ascii", errors="replace") as handle:
        meminfo_text = handle.read()
    psi_text = None
    try:
        with open(os.path.join(proc_root, "pressure", "memory"), encoding="ascii", errors="replace") as handle:
            psi_text = handle.read()
    except OSError:
        psi_text = None
    return host_reading_from_text(meminfo_text, psi_text)


# --------------------------------------------------------------------------
# VM readings (Firecracker balloon statistics)
# --------------------------------------------------------------------------


def bytes_to_mib(value):
    """Convert bytes to whole MiB, rounding half up. Negative input gives 0."""
    if value <= 0:
        return 0
    return int((int(value) + MIB // 2) // MIB)


def _is_finite_number(value):
    """True for an int or a finite float (not a bool).

    JSON integers become Python ints of any size, and math.isfinite() raises
    OverflowError on an int too big for a float, so ints are accepted as they are.
    """
    if isinstance(value, bool):
        return False
    if isinstance(value, int):
        return True
    return isinstance(value, float) and math.isfinite(value)


# Firecracker reports its statistics as unsigned 64-bit integers.
_MAX_U64 = 2**64 - 1


def _stat_int(stats, name, required=True):
    value = stats.get(name)
    if value is None:
        if required:
            raise ValueError(f"balloon statistics have no {name}")
        return None
    if not _is_finite_number(value):
        raise ValueError(f"balloon statistic {name} is not a number: {_one_line(repr(value), 80)}")
    if not 0 <= value <= _MAX_U64:
        raise ValueError(f"balloon statistic {name} is out of range: {_one_line(repr(value), 80)}")
    return int(value)


@dataclass
class VMReading:
    """One VM's readings for one interval, already converted to MiB."""

    vm_id: str
    workload: str
    allocated_mib: int
    demand_mib: int  # working-set estimate
    limit_mib: int  # allocated minus the balloon's actual size
    resident_mib: int  # memory the guest has touched (total minus free)
    major_faults: int  # major page faults during the last interval
    available_mib: int  # guest MemAvailable
    balloon_target_mib: int
    balloon_actual_mib: int
    major_faults_total: int | None = None  # the guest's cumulative counter, kept for the next delta

    def to_payload(self):
        """One entry of the "vms" list of the ingest request."""
        return {
            "vm_id": self.vm_id,
            "workload": self.workload,
            "allocated_mib": self.allocated_mib,
            "demand_mib": self.demand_mib,
            "limit_mib": self.limit_mib,
            "resident_mib": self.resident_mib,
            "major_faults": self.major_faults,
        }


def stats_to_vm_reading(vm, stats, previous_major_faults=None, deflate_on_oom=False):
    """Turn a Firecracker GET /balloon/statistics answer into a VMReading.

    Memory fields in `stats` are in bytes; target_mib and actual_mib are in MiB.
    - demand (working set) = total_memory - available_memory
    - resident = total_memory - free_memory
    - limit = allocated_mib - actual_mib

    A Linux guest removes inflated balloon pages from MemTotal only when the
    balloon was configured without deflate_on_oom. With deflate_on_oom the
    balloon still counts inside total_memory, so its actual size is subtracted
    from demand and resident to avoid reporting the balloon as guest demand.

    `major_faults` in the result is the number of major faults since the
    previous reading (0 on the first reading or after the guest restarted),
    because the guest's counter is cumulative since boot.
    """
    if not isinstance(stats, dict):
        raise ValueError("balloon statistics are not a JSON object")
    allocated = int(vm["allocated_mib"])
    target = _stat_int(stats, "target_mib")
    actual = _stat_int(stats, "actual_mib")
    total = _stat_int(stats, "total_memory")
    free = _stat_int(stats, "free_memory", required=False)
    available = _stat_int(stats, "available_memory", required=False)
    if available is None:
        # Guest kernels that do not report MemAvailable: free plus page cache
        # is the closest stand-in.
        if free is None:
            raise ValueError("balloon statistics have neither available_memory nor free_memory")
        available = free + (_stat_int(stats, "disk_caches", required=False) or 0)
    if free is None:
        free = available
    available = min(available, total)
    free = min(free, total)

    balloon_in_total = actual if deflate_on_oom else 0
    demand = max(0, bytes_to_mib(total - available) - balloon_in_total)
    resident = max(0, bytes_to_mib(total - free) - balloon_in_total)

    faults_total = _stat_int(stats, "major_faults", required=False)
    if faults_total is None or previous_major_faults is None or faults_total < previous_major_faults:
        faults = 0
    else:
        faults = faults_total - previous_major_faults

    return VMReading(
        vm_id=vm["vm_id"],
        workload=vm["workload"],
        allocated_mib=allocated,
        demand_mib=min(demand, allocated),
        limit_mib=max(0, allocated - actual),
        resident_mib=min(resident, allocated),
        major_faults=faults,
        available_mib=bytes_to_mib(available),
        balloon_target_mib=target,
        balloon_actual_mib=actual,
        major_faults_total=faults_total,
    )


def plan_balloon_amount(
    allocated_mib,
    limit_mib,
    balloon_target_mib,
    balloon_actual_mib,
    min_limit_mib=DEFAULT_MIN_LIMIT_MIB,
    max_inflate_step_mib=MAX_INFLATE_STEP_MIB,
):
    """Return (balloon amount in MiB, note) for a limit the Console asked for.

    The requested amount is allocated_mib - limit_mib. The local clamp then:
    - keeps at least `min_limit_mib` for the guest (amount <= allocated - min_limit),
    - lets the balloon grow by at most `max_inflate_step_mib` per step, measured
      from the smaller of its current target and actual size, so a balloon that
      has not caught up with its last target is not pushed further ahead,
    - never goes below 0 (a limit above the allocation means fully deflated).
    Deflating (returning memory to the guest) is never slowed down.
    `note` is empty when the request was applied as asked.
    """
    requested = int(allocated_mib) - int(round(limit_mib))
    amount = requested
    notes = []
    ceiling = max(0, int(allocated_mib) - int(min_limit_mib))
    if amount > ceiling:
        amount = ceiling
        notes.append(f"kept the guest's minimum of {min_limit_mib} MiB")
    base = min(int(balloon_target_mib), int(balloon_actual_mib))
    if amount > base + max_inflate_step_mib:
        amount = base + max_inflate_step_mib
        notes.append(f"inflation limited to {max_inflate_step_mib} MiB per step")
    if amount < 0:
        amount = 0
        notes.append("limit is above the allocation, balloon fully deflated")
    return amount, "; ".join(notes)


# --------------------------------------------------------------------------
# Retry policy
# --------------------------------------------------------------------------


def parse_retry_after(value, now=None):
    """Parse an HTTP Retry-After value (seconds or an HTTP date) into seconds.

    Returns None when the value is missing or unreadable. The result is kept
    between 1 second (no hot loop) and MAX_RETRY_AFTER_SECONDS (a bad header
    cannot park the agent for hours). `now` is a Unix timestamp, for tests.
    """
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = email.utils.parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if when is None:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)
        seconds = when.timestamp() - (time.time() if now is None else now)
    if not math.isfinite(seconds):
        return None
    return min(MAX_RETRY_AFTER_SECONDS, max(1.0, seconds))


def backoff_delay(failures, base, cap=BACKOFF_CAP_SECONDS):
    """Seconds to wait after `failures` consecutive failures: base, 2*base, 4*base, ... up to cap."""
    if failures <= 0:
        return float(base)
    return float(min(cap, base * (2 ** min(failures - 1, 30))))


# --------------------------------------------------------------------------
# Firecracker API over a Unix socket
# --------------------------------------------------------------------------


class UnixHTTPConnection(http.client.HTTPConnection):
    """An HTTPConnection that connects to a Unix domain socket instead of TCP."""

    def __init__(self, socket_path, timeout=DEFAULT_SOCKET_TIMEOUT_SECONDS):
        super().__init__("localhost", timeout=timeout)
        self.socket_path = socket_path

    def connect(self):
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        try:
            sock.connect(self.socket_path)
        except OSError as err:
            sock.close()
            if err.errno is not None and getattr(err, "filename", None) is None:
                # Name the socket in the error so the log says which VM failed.
                raise type(err)(err.errno, err.strerror, self.socket_path) from None
            raise
        self.sock = sock


class FirecrackerClient:
    """The few Firecracker API calls the agent needs, over one VM's API socket."""

    def __init__(self, socket_path, timeout=DEFAULT_SOCKET_TIMEOUT_SECONDS):
        self.socket_path = socket_path
        self.timeout = timeout

    def request(self, method, path, body=None):
        """Send one request and return the parsed JSON body (None for an empty body).

        Raises FirecrackerError for an error status, OSError when the socket
        cannot be reached, and ValueError when a success body is not JSON.
        """
        conn = UnixHTTPConnection(self.socket_path, timeout=self.timeout)
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        try:
            conn.request(method, path, body=data, headers=headers)
            response = conn.getresponse()
            raw = response.read(MAX_RESPONSE_BYTES)
            status = response.status
        finally:
            conn.close()
        parsed = None
        if raw.strip():
            try:
                parsed = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, ValueError, RecursionError):
                if status < 400:
                    raise ValueError(f"Firecracker {method} {path} answered with a body that is not JSON")
        if status >= 400:
            if isinstance(parsed, dict) and parsed.get("fault_message"):
                fault = str(parsed["fault_message"])
            else:
                fault = raw.decode("utf-8", "replace").strip()
            raise FirecrackerError(status, _one_line(fault, 200))
        return parsed

    def balloon_statistics(self):
        """GET /balloon/statistics (needs stats_polling_interval_s > 0 set before boot)."""
        return self.request("GET", "/balloon/statistics")

    def balloon_config(self):
        """GET /balloon: amount_mib, deflate_on_oom, stats_polling_interval_s."""
        return self.request("GET", "/balloon")

    def set_balloon_target(self, amount_mib):
        """PATCH /balloon with a new target size in MiB."""
        self.request("PATCH", "/balloon", {"amount_mib": int(amount_mib)})


# --------------------------------------------------------------------------
# The Console
# --------------------------------------------------------------------------


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects so the bearer key is never replayed to another URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _read_error_body(err, secret=""):
    """Return (short detail text, parsed JSON or None) from an HTTPError.

    `secret` (the agent key) is removed from the detail before it is cut to
    length, in case the server echoes the Authorization header back.
    """
    try:
        raw = err.read(4096) or b""
    except Exception:  # the body is a nicety; never fail on it
        return "", None

    def clean(text):
        if secret:
            text = text.replace(secret, "[redacted]")
        return _one_line(text, 200)

    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError, RecursionError):
        # RecursionError: deeply nested JSON. It is not a ValueError, so name it.
        return clean(raw.decode("utf-8", "replace")), None
    if isinstance(data, dict):
        detail = data.get("detail") or data.get("error") or ""
        return clean(str(detail)), data
    return "", data


class ConsoleClient:
    """Posts readings to the MemoryOS Console and returns its targets."""

    def __init__(self, console_url, api_key, timeout=DEFAULT_REQUEST_TIMEOUT_SECONDS, ca_file=None, host_name=""):
        self.ingest_url = console_url.rstrip("/") + INGEST_PATH
        self._api_key = api_key
        self.timeout = timeout
        context = ssl.create_default_context(cafile=ca_file) if ca_file else ssl.create_default_context()
        self._opener = urllib.request.build_opener(_NoRedirect(), urllib.request.HTTPSHandler(context=context))
        agent = f"memoryos-agent/{AGENT_VERSION}"
        self.user_agent = f"{agent} (host {host_name})" if host_name else agent

    def __repr__(self):
        # Keep the key out of any accidental repr in logs or tracebacks.
        return f"ConsoleClient({self.ingest_url!r})"

    def post_ingest(self, payload):
        """POST one interval of readings. Returns {"tick": int or None, "targets": list}.

        Raises AuthError (401/403), RateLimited (429), ConsoleUnavailable (5xx,
        network errors, malformed answers) or ConsoleRejected (other 4xx, redirects).
        """
        body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        request = urllib.request.Request(
            self.ingest_url,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "application/json",
                "User-Agent": self.user_agent,
            },
        )
        try:
            with self._opener.open(request, timeout=self.timeout) as response:
                raw = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as err:
            try:
                self._raise_for_status(err)
            finally:
                err.close()
        except (urllib.error.URLError, OSError, http.client.HTTPException) as err:
            reason = getattr(err, "reason", err)
            raise ConsoleUnavailable(f"cannot reach the Console: {_one_line(str(reason), 200)}") from None
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ConsoleUnavailable("the Console's answer is larger than 1 MiB")
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, RecursionError):
            raise ConsoleUnavailable("the Console's answer is not JSON") from None
        if not isinstance(data, dict):
            raise ConsoleUnavailable("the Console's answer is not a JSON object")
        targets = data.get("targets", [])
        if not isinstance(targets, list):
            raise ConsoleUnavailable("the Console's answer has a 'targets' field that is not a list")
        tick = data.get("tick")
        if isinstance(tick, bool) or not isinstance(tick, int):
            tick = None
        return {"tick": tick, "targets": targets}

    def _raise_for_status(self, err):
        status = err.code
        detail, data = _read_error_body(err, secret=self._api_key)
        if status in (401, 403):
            raise AuthError(status, detail) from None
        if status == 429:
            retry_after = parse_retry_after(err.headers.get("Retry-After") if err.headers else None)
            if retry_after is None and isinstance(data, dict):
                retry_after = parse_retry_after(data.get("retry_after"))
            raise RateLimited(retry_after, detail) from None
        if 300 <= status < 400:
            location = err.headers.get("Location", "") if err.headers else ""
            raise ConsoleRejected(
                f"HTTP {status} redirect to {_one_line(location, 120)!r} not followed; "
                "point console_url at the final address"
            ) from None
        if status >= 500:
            raise ConsoleUnavailable(f"HTTP {status} {detail}".strip()) from None
        raise ConsoleRejected(f"HTTP {status} {detail}".strip()) from None


# --------------------------------------------------------------------------
# Where readings come from: a real host, or a simulated one for demos
# --------------------------------------------------------------------------


class FirecrackerFleet:
    """The real host: /proc files and each VM's Firecracker API socket.

    Every fleet offers begin_interval(), read_host(), read_vm(vm) returning
    (balloon statistics, deflate_on_oom) and set_balloon(vm, amount_mib).
    """

    def __init__(self, proc_root="/proc", socket_timeout=DEFAULT_SOCKET_TIMEOUT_SECONDS):
        self.proc_root = proc_root
        self.socket_timeout = socket_timeout
        self._deflate_on_oom = {}

    def begin_interval(self):
        """Nothing to prepare: real readings are taken when asked for."""

    def read_host(self):
        return read_host_from_proc(self.proc_root)

    def read_vm(self, vm):
        client = FirecrackerClient(vm["api_socket"], timeout=self.socket_timeout)
        try:
            stats = client.balloon_statistics()
            flag = vm.get("deflate_on_oom")
            if flag is None:
                flag = self._deflate_on_oom.get(vm["vm_id"])
            if flag is None:
                config = client.balloon_config()
                flag = bool(config.get("deflate_on_oom", False)) if isinstance(config, dict) else False
                self._deflate_on_oom[vm["vm_id"]] = flag
        except FirecrackerError as err:
            # The VM may come back with a different balloon config, so detect again next time.
            self._deflate_on_oom.pop(vm["vm_id"], None)
            if err.status == 400:
                raise FirecrackerError(
                    err.status,
                    f"{err.fault_message} (the VM needs a balloon device with "
                    "stats_polling_interval_s > 0, configured before boot)",
                ) from None
            raise
        except Exception:
            self._deflate_on_oom.pop(vm["vm_id"], None)
            raise
        return stats, bool(flag)

    def set_balloon(self, vm, amount_mib):
        FirecrackerClient(vm["api_socket"], timeout=self.socket_timeout).set_balloon_target(amount_mib)


# Random-walk parameters for --simulate, per workload family, as fractions of the
# VM's allocation. They are invented to look plausible in a demo, not measured.
_Walk = namedtuple("_Walk", "typical noise pull burst_chance burst_size drift")
_SIM_WALKS = {
    "web": _Walk(0.45, 0.020, 0.05, 0.00, 0.00, 0.0),
    "batch": _Walk(0.30, 0.030, 0.08, 0.03, 0.35, 0.0),
    "ml_inference": _Walk(0.60, 0.010, 0.10, 0.01, 0.20, 0.0),
    "ci_build": _Walk(0.35, 0.040, 0.05, 0.05, 0.30, 0.0),
    "agent_sandbox": _Walk(0.12, 0.010, 0.15, 0.06, 0.45, 0.0),
    "idle": _Walk(0.06, 0.003, 0.20, 0.00, 0.00, 0.0),
    "leaky": _Walk(0.25, 0.005, 0.00, 0.00, 0.00, 0.003),
}
SIM_INFLATE_RATE_MIB = 512  # how fast a simulated balloon grows per interval
SIM_DEFLATE_RATE_MIB = 4096  # how fast it shrinks (same as the engine's HostConfig defaults)
SIM_HOST_OS_MIB = 1024
SIM_PAGE_CACHE_FRACTION = 0.10
SIM_FAULTS_PER_SHORT_MIB = 8


class _SimulatedVM:
    """One fake guest: a random-walk working set behind a fake balloon."""

    def __init__(self, vm, rng):
        self.vm_id = vm["vm_id"]
        self.allocated = int(vm["allocated_mib"])
        self.walk = _SIM_WALKS.get(vm["workload"], _SIM_WALKS["web"])
        self.level = self.walk.typical * rng.uniform(0.8, 1.2)
        self.balloon_target = 0
        self.balloon_actual = 0
        self.major_faults = 0
        self.minor_faults = 0
        self.swap_in_bytes = 0
        self.shortfall_mib = 0.0
        self._settle_guest(count_faults=False)

    @property
    def demand_mib(self):
        return self.level * self.allocated

    def advance(self, rng):
        walk = self.walk
        self.level += walk.pull * (walk.typical - self.level) + rng.gauss(0.0, walk.noise) + walk.drift
        if walk.burst_chance and rng.random() < walk.burst_chance:
            self.level += walk.burst_size
        if walk.drift and self.level >= 0.95 and rng.random() < 0.05:
            self.level = walk.typical  # the leaky service was restarted
        self.level = min(0.97, max(32.0 / self.allocated, self.level))
        if self.balloon_target > self.balloon_actual:
            self.balloon_actual = min(self.balloon_target, self.balloon_actual + SIM_INFLATE_RATE_MIB)
        else:
            self.balloon_actual = max(self.balloon_target, self.balloon_actual - SIM_DEFLATE_RATE_MIB)
        self._settle_guest(count_faults=True)

    def _settle_guest(self, count_faults):
        # Like a Linux guest whose balloon has no deflate_on_oom: MemTotal
        # shrinks with the balloon. Demand above what fits is not visible as
        # demand; it shows up as near-zero MemAvailable and major faults.
        limit = float(self.allocated - self.balloon_actual)
        usable = limit * 0.97
        demand = self.demand_mib
        if demand <= usable:
            used = demand
            cache = min(usable - used, SIM_PAGE_CACHE_FRACTION * self.allocated)
            self.shortfall_mib = 0.0
        else:
            used = usable
            cache = 0.0
            self.shortfall_mib = demand - usable
            if count_faults:
                self.major_faults += int(self.shortfall_mib * SIM_FAULTS_PER_SHORT_MIB)
                self.swap_in_bytes += int(self.shortfall_mib * MIB * 0.25)
        if count_faults:
            self.minor_faults += int(used)
        self.guest_limit_mib = limit
        self.guest_used_mib = used
        self.guest_cache_mib = cache
        self.guest_free_mib = max(0.0, limit - used - cache)

    def stats(self):
        """Balloon statistics in the same shape and units as Firecracker's."""
        pages_per_mib = MIB // 4096
        return {
            "target_pages": self.balloon_target * pages_per_mib,
            "actual_pages": self.balloon_actual * pages_per_mib,
            "target_mib": self.balloon_target,
            "actual_mib": self.balloon_actual,
            "swap_in": self.swap_in_bytes,
            "swap_out": 0,
            "major_faults": self.major_faults,
            "minor_faults": self.minor_faults,
            "free_memory": int(self.guest_free_mib * MIB),
            "total_memory": int(self.guest_limit_mib * MIB),
            "available_memory": int((self.guest_free_mib + self.guest_cache_mib) * MIB),
            "disk_caches": int(self.guest_cache_mib * MIB),
        }


class SimulatedFleet:
    """Fake VMs built from the config, for demos and tests. Touches no sockets and no /proc.

    Each begin_interval() moves every working set one random-walk step (seeded,
    so a run is repeatable) and moves each fake balloon toward its target.
    """

    def __init__(self, vms, seed=0, host_total_mib=None):
        self.rng = random.Random(seed)
        self._vms = {}
        for vm in vms:
            self._vms[vm["vm_id"]] = _SimulatedVM(vm, self.rng)
        allocated = sum(int(vm["allocated_mib"]) for vm in vms)
        self.host_total_mib = int(host_total_mib) if host_total_mib else allocated + 2 * SIM_HOST_OS_MIB
        self.psi = 0.0

    def vm(self, vm_id):
        """The simulated guest behind `vm_id` (for tests and demos)."""
        return self._vms[vm_id]

    def begin_interval(self):
        for sim in self._vms.values():
            sim.advance(self.rng)
        demand = sum(sim.demand_mib for sim in self._vms.values())
        shortfall = sum(sim.shortfall_mib for sim in self._vms.values())
        pressure = min(100.0, 400.0 * shortfall / max(demand, 1.0))
        self.psi = 0.5 * self.psi + 0.5 * pressure

    def read_host(self):
        used = SIM_HOST_OS_MIB + sum(sim.guest_used_mib + sim.guest_cache_mib for sim in self._vms.values())
        available = max(0, self.host_total_mib - int(used))
        return HostReading(total_mib=self.host_total_mib, available_mib=available, psi_some_avg10=round(self.psi, 2))

    def read_vm(self, vm):
        return self._vms[vm["vm_id"]].stats(), False

    def set_balloon(self, vm, amount_mib):
        self._vms[vm["vm_id"]].balloon_target = int(amount_mib)


# --------------------------------------------------------------------------
# The agent loop
# --------------------------------------------------------------------------


@dataclass
class IterationReport:
    """What one interval did. summary() is the one line logged per interval."""

    status: str  # ok, rate_limited, console_unavailable, console_rejected, host_unreadable
    vms_total: int = 0
    vms_read: int = 0
    tick: int | None = None
    host: HostReading | None = None
    allocated_total_mib: int = 0
    limit_total_mib: int = 0
    changed: int = 0
    clamped: int = 0
    unchanged: int = 0
    skipped: int = 0
    failsafe_deflated: int = 0
    attempt: int = 0
    detail: str = ""
    dry_run: bool = False
    next_delay: float = 0.0

    def summary(self):
        tick = str(self.tick) if self.tick is not None else "-"
        if self.status == "ok":
            head = f"tick {tick} ok"
        else:
            head = f"tick {tick} {self.status.replace('_', ' ')}"
            if self.attempt:
                head += f" (attempt {self.attempt})"
            if self.detail:
                head += f": {self.detail}"
        parts = [head]
        if self.host is not None:
            psi = "n/a" if self.host.psi_some_avg10 is None else f"{self.host.psi_some_avg10:.2f}"
            parts.append(f"host used {self.host.used_mib} MiB, psi {psi}")
        reclaimed = self.allocated_total_mib - self.limit_total_mib
        parts.append(
            f"VMs {self.vms_read}/{self.vms_total} read, limits {self.limit_total_mib}/"
            f"{self.allocated_total_mib} MiB ({reclaimed} reclaimed)"
        )
        if self.status == "ok":
            verb = "would change" if self.dry_run else "changed"
            label = "balloons (dry run)" if self.dry_run else "balloons"
            parts.append(
                f"{label}: {self.changed} {verb}, {self.clamped} clamped, "
                f"{self.unchanged} unchanged, {self.skipped} skipped"
            )
        if self.failsafe_deflated:
            verb = "would deflate" if self.dry_run else "deflated"
            parts.append(f"fail-safe {verb} {self.failsafe_deflated}")
        parts.append(f"next in {self.next_delay:.1f} s")
        return " | ".join(parts)


class Agent:
    """Runs the read, post, apply loop for one host.

    `fleet` is a FirecrackerFleet or a SimulatedFleet. `clock`, `sleep` and
    `rng` are injectable so tests can run the loop without real waiting.
    """

    def __init__(
        self,
        config,
        console,
        fleet,
        *,
        dry_run=False,
        clock=time.monotonic,
        sleep=None,
        rng=None,
        jitter_fraction=0.1,
    ):
        self.config = config
        self.console = console
        self.fleet = fleet
        self.dry_run = dry_run
        self.vms = list(config["vms"])
        self.vm_by_id = {vm["vm_id"]: vm for vm in self.vms}
        self.interval = float(config.get("interval_seconds", DEFAULT_INTERVAL_SECONDS))
        self.failsafe = dict(DEFAULT_FAILSAFE)
        self.failsafe.update(config.get("failsafe") or {})
        self.clock = clock
        self.stop_event = threading.Event()
        self.sleep = sleep or self.stop_event.wait
        self.rng = rng or random.Random(0)
        self.jitter_fraction = jitter_fraction
        self.failures = 0
        self.last_contact = clock()
        self._previous_faults = {}
        self._vm_errors = {}
        self._psi_warned = False

    def stop(self):
        """Ask the loop to stop after the current interval."""
        self.stop_event.set()

    # -- one interval ------------------------------------------------------

    def collect(self):
        """Read the host and every VM. Returns (HostReading, [VMReading]).

        A VM that cannot be read is logged and left out; the host reading
        failing raises (OSError or ValueError), since then nothing is sent.
        """
        self.fleet.begin_interval()
        host = self.fleet.read_host()
        if host.psi_some_avg10 is None and not self._psi_warned:
            log.warning(
                "memory pressure (PSI) is not available on this kernel, so 0.0 is reported. "
                "Linux 4.20+ built with CONFIG_PSI and booted without psi=0 has /proc/pressure/memory."
            )
            self._psi_warned = True
        readings = []
        for vm in self.vms:
            vm_id = vm["vm_id"]
            try:
                stats, deflate_on_oom = self.fleet.read_vm(vm)
                reading = stats_to_vm_reading(vm, stats, self._previous_faults.get(vm_id), deflate_on_oom)
            except (OSError, ValueError, TypeError, KeyError, http.client.HTTPException, AgentError) as err:
                self._vm_failed(vm_id, _describe_error(err))
                continue
            except Exception as err:  # a host agent must not die because of one VM
                self._vm_failed(vm_id, f"unexpected error: {_describe_error(err)}", exc_info=True)
                continue
            if vm_id in self._vm_errors:
                log.info("%s: readings are back", vm_id)
                del self._vm_errors[vm_id]
            self._previous_faults[vm_id] = reading.major_faults_total
            readings.append(reading)
        return host, readings

    def _vm_failed(self, vm_id, message, exc_info=False):
        # Log a failure once, then only when it changes, so a stopped VM does
        # not write the same warning every 10 seconds.
        if self._vm_errors.get(vm_id) != message:
            log.warning("%s: skipped this interval: %s", vm_id, message, exc_info=exc_info)
            self._vm_errors[vm_id] = message
        else:
            log.debug("%s: still failing: %s", vm_id, message)

    def run_once(self):
        """Run one interval: read, post, apply. Returns an IterationReport.

        Raises AuthError when the Console rejects the key; every other problem
        is logged and reflected in the report's status and next_delay.
        """
        started = self.clock()
        report = IterationReport(status="ok", vms_total=len(self.vms), dry_run=self.dry_run)
        try:
            host, readings = self.collect()
        except (OSError, ValueError) as err:
            # Not a Console failure: it does not count toward the Console backoff.
            report.status = "host_unreadable"
            report.detail = f"cannot read host memory ({_describe_error(err)})"
            if isinstance(err, FileNotFoundError):
                report.detail += "; not a Linux host? --simulate runs without /proc"
            report.next_delay = self.interval
            log.error("%s", report.summary())
            return report

        report.host = host
        report.vms_read = len(readings)
        report.allocated_total_mib = sum(r.allocated_mib for r in readings)
        report.limit_total_mib = sum(r.limit_mib for r in readings)
        payload = {"host": host.to_payload(), "vms": [r.to_payload() for r in readings]}

        try:
            answer = self.console.post_ingest(payload)
        except AuthError:
            raise
        except RateLimited as err:
            self._failed(report, "rate_limited", str(err))
            if err.retry_after is not None:
                # Wait at least Retry-After, and never post faster than the normal
                # interval because the Console said to slow down.
                report.next_delay = max(self.interval, err.retry_after)
            else:
                report.next_delay = self._backoff()
        except ConsoleUnavailable as err:
            self._failed(report, "console_unavailable", str(err))
            report.next_delay = self._backoff()
        except ConsoleRejected as err:
            self._failed(report, "console_rejected", str(err))
            report.next_delay = self._backoff()
        else:
            if self.failures:
                log.info(
                    "the Console is reachable again after %d failed attempt%s",
                    self.failures, "" if self.failures == 1 else "s",
                )
            self.failures = 0
            self.last_contact = self.clock()
            report.tick = answer["tick"]
            self.apply_targets(answer["targets"], readings, report)
            report.next_delay = max(0.0, self.interval - (self.clock() - started))

        if report.status != "ok":
            report.failsafe_deflated = self.run_failsafe(host, readings)
            log.warning("%s", report.summary())
        else:
            log.info("%s", report.summary())
        return report

    def _failed(self, report, status, detail):
        self.failures += 1
        report.status = status
        report.attempt = self.failures
        report.detail = _one_line(detail, 200)

    def _backoff(self):
        delay = backoff_delay(self.failures, base=self.interval, cap=max(BACKOFF_CAP_SECONDS, self.interval))
        if self.jitter_fraction:
            # Spread retries so many hosts do not hit a recovering Console at once.
            delay *= 1.0 - self.rng.uniform(0.0, self.jitter_fraction)
        return max(self.interval, delay)

    def apply_targets(self, targets, readings, report):
        """Apply the Console's targets through the local clamp. Updates `report` counts."""
        by_id = {r.vm_id: r for r in readings}
        handled = set()
        for target in targets:
            if not isinstance(target, dict):
                report.skipped += 1
                log.warning("ignored a target that is not a JSON object: %s", _one_line(repr(target), 120))
                continue
            vm_id = target.get("vm_id")
            vm = self.vm_by_id.get(vm_id) if isinstance(vm_id, str) else None
            if vm is None:
                report.skipped += 1
                log.warning(
                    "ignored a target for %s, which is not in this agent's config",
                    _one_line(repr(vm_id), 80),
                )
                continue
            reading = by_id.get(vm_id)
            if reading is None:
                report.skipped += 1
                log.debug("%s: no fresh balloon reading this interval, target not applied", vm_id)
                continue
            limit = target.get("limit_mib")
            if not _is_finite_number(limit):
                report.skipped += 1
                log.warning(
                    "%s: ignored a target whose limit_mib is not a number: %s",
                    vm_id, _one_line(repr(limit), 80),
                )
                continue
            if vm_id in handled:
                report.skipped += 1
                log.warning("%s: ignored a second target in the same answer", vm_id)
                continue
            handled.add(vm_id)
            amount, note = plan_balloon_amount(
                vm["allocated_mib"],
                limit,
                reading.balloon_target_mib,
                reading.balloon_actual_mib,
                min_limit_mib=vm["min_limit_mib"],
            )
            action = _one_line(str(target.get("action") or ""), 20)
            reason = _one_line(str(target.get("reason") or ""), 200)
            if note:
                report.clamped += 1
                log.info(
                    "%s: Console asked for a %d MiB limit; local clamp: %s",
                    vm_id,
                    int(round(limit)),
                    note,
                )
            if amount == reading.balloon_target_mib:
                report.unchanged += 1
                continue
            new_limit = vm["allocated_mib"] - amount
            if self.dry_run:
                report.changed += 1
                log.info(
                    "%s: dry run, would set balloon %d -> %d MiB (limit %d MiB) %s: %s",
                    vm_id, reading.balloon_target_mib, amount, new_limit, action, reason,
                )
                continue
            try:
                self.fleet.set_balloon(vm, amount)
            except (OSError, ValueError, http.client.HTTPException, AgentError) as err:
                report.skipped += 1
                log.warning("%s: could not resize the balloon: %s", vm_id, _describe_error(err))
                continue
            report.changed += 1
            log.info(
                "%s: balloon %d -> %d MiB (limit %d MiB) %s: %s",
                vm_id, reading.balloon_target_mib, amount, new_limit, action, reason,
            )

    def run_failsafe(self, host, readings):
        """While the Console is unreachable, deflate balloons of starving guests.

        Acts only after `after_seconds` without a successful answer, only on
        guests whose MemAvailable is below `guest_min_available_mib`, by at most
        `step_mib` per guest per interval, and only while the host keeps
        `host_min_available_mib` of its own MemAvailable. It never inflates:
        the new target is at most the balloon's actual size minus the step, so
        a balloon still inflating toward an older, higher target stops at once.
        Stopping a balloon that holds nothing yet costs the host no memory, so
        that is done even when the host has no room to spare.
        Returns how many balloons it deflated (or would have, in a dry run).
        """
        settings = self.failsafe
        if not settings["enabled"]:
            return 0
        if self.clock() - self.last_contact < settings["after_seconds"]:
            return 0
        room = host.available_mib - settings["host_min_available_mib"]
        deflated = 0
        warned_room = False
        for reading in sorted(readings, key=lambda r: r.available_mib):
            if reading.available_mib >= settings["guest_min_available_mib"] or reading.balloon_target_mib <= 0:
                continue
            held = min(reading.balloon_target_mib, reading.balloon_actual_mib)
            amount = max(0, held - int(settings["step_mib"]))
            returned = reading.balloon_actual_mib - amount  # memory that goes back to the guest
            if returned > max(0, room):
                if not warned_room:
                    log.warning(
                        "fail-safe: %s is short of memory but the host has only %d MiB to spare; not deflating",
                        reading.vm_id, max(0, room),
                    )
                    warned_room = True
                continue
            vm = self.vm_by_id[reading.vm_id]
            if self.dry_run:
                log.warning(
                    "fail-safe (dry run): would deflate %s balloon %d -> %d MiB (guest has %d MiB available)",
                    reading.vm_id, reading.balloon_target_mib, amount, reading.available_mib,
                )
            else:
                try:
                    self.fleet.set_balloon(vm, amount)
                except (OSError, ValueError, http.client.HTTPException, AgentError) as err:
                    log.warning("fail-safe: could not deflate %s: %s", reading.vm_id, _describe_error(err))
                    continue
                log.warning(
                    "fail-safe: Console unreachable, deflated %s balloon %d -> %d MiB (guest had %d MiB available)",
                    reading.vm_id, reading.balloon_target_mib, amount, reading.available_mib,
                )
            room -= returned
            deflated += 1
        return deflated

    # -- the loop ----------------------------------------------------------

    def run(self, max_iterations=None):
        """Loop until stopped. Returns a process exit code (EXIT_AUTH on a rejected key)."""
        iterations = 0
        try:
            while not self.stop_event.is_set():
                report = self.run_once()
                iterations += 1
                if max_iterations is not None and iterations >= max_iterations:
                    break
                self.sleep(report.next_delay)
        except AuthError as err:
            log.critical("%s", auth_failure_message(err))
            return EXIT_AUTH
        if self.stop_event.is_set():
            log.info("stopped")
        return EXIT_OK


def auth_failure_message(err):
    """The message logged when the Console rejects the key."""
    if err.status == 403:
        what = "refused this agent key (HTTP 403)"
    else:
        what = "rejected the agent key (HTTP 401)"
    detail = f": {err.detail}" if err.detail else ""
    return (
        f"The Console {what}{detail}. The key may be wrong, revoked, or issued for another host. "
        f"Issue a new key for this host in the Console, put it in {API_KEY_ENV}, and restart. Stopping."
    )


def _describe_error(err):
    text = str(err) or type(err).__name__
    if isinstance(err, FileNotFoundError) and err.filename:
        text = f"{err.filename} does not exist"
    elif isinstance(err, PermissionError) and err.filename:
        text = f"no permission to open {err.filename}"
    elif isinstance(err, ConnectionRefusedError):
        where = f" on {err.filename}" if err.filename else ""
        text = f"nothing is listening{where} (is the VM running?)"
    elif isinstance(err, socket.timeout):
        text = "timed out"
    return _one_line(text, 240)


def _one_line(text, limit):
    """Collapse whitespace (no newlines in logs), cut to `limit` characters, and
    replace other unprintable characters (terminal escapes, bidi overrides) with "?".
    """
    flat = " ".join(str(text).split())
    if len(flat) > limit:
        flat = flat[: limit - 3] + "..."
    if not flat.isprintable():
        flat = "".join(ch if ch.isprintable() else "?" for ch in flat)
    return flat


# --------------------------------------------------------------------------
# Configuration
# --------------------------------------------------------------------------

# Used with fullmatch(): "$" with match() would also accept a trailing newline,
# which then breaks the User-Agent header and lets a name inject log lines.
_NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,63}")
_SECRET_FIELDS = ("api_key", "key", "token", "agent_key", API_KEY_ENV)


def _section(raw, name):
    """An optional JSON object in the config: left out or null means {}.

    Any other value that is not an object is an error, so "failsafe": false
    cannot silently mean "on, with the defaults".
    """
    value = raw.get(name)
    if value is None:
        return {}
    if not isinstance(value, dict):
        hint = ' (to turn it off, write {"enabled": false})' if name == "failsafe" else ""
        raise ConfigError(f"{name} must be a JSON object{hint}")
    return value


def _number(mapping, name, default, minimum, maximum, where=""):
    value = mapping.get(name, default)
    if not _is_finite_number(value):
        raise ConfigError(f"{where}{name} must be a number")
    if not minimum <= value <= maximum:
        raise ConfigError(f"{where}{name} must be between {minimum} and {maximum}, got {value}")
    return float(value)


def _integer(mapping, name, default, minimum, maximum, where=""):
    value = mapping.get(name, default)
    if value is None:
        raise ConfigError(f"{where}{name} is required")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{where}{name} must be a whole number")
    if isinstance(value, float) and not value.is_integer():
        raise ConfigError(f"{where}{name} must be a whole number, got {value}")
    if not minimum <= value <= maximum:
        raise ConfigError(f"{where}{name} must be between {minimum} and {maximum}, got {value}")
    return int(value)


def _is_local_host(hostname):
    name = hostname.lower().rstrip(".")
    if name == "localhost" or name.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def _validate_console_url(value, allow_insecure_http):
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("console_url is required, for example https://memoryos.example.com")
    url = value.strip()
    parts = urllib.parse.urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ConfigError(f"console_url must be an http:// or https:// URL, got {url!r}")
    if parts.username or parts.password:
        raise ConfigError("console_url must not contain credentials; the key comes from " + API_KEY_ENV)
    if parts.query or parts.fragment:
        raise ConfigError("console_url must not have a query string or fragment")
    if parts.scheme == "http" and not _is_local_host(parts.hostname) and allow_insecure_http is not True:
        raise ConfigError(
            "console_url uses plain http to a host that is not local, so the agent key would cross "
            "the network unencrypted. Use https, or set \"allow_insecure_http\": true if the network is trusted."
        )
    return url.rstrip("/")


def validate_config(raw, simulate=False):
    """Check a parsed config and return a normalised copy with defaults filled in.

    Raises ConfigError with a message that names the offending field.
    """
    if not isinstance(raw, dict):
        raise ConfigError("the config must be a JSON object")
    for name in _SECRET_FIELDS:
        if name in raw:
            log.warning(
                "the config file has a %r field; it is ignored. The key is read only from the %s "
                "environment variable. Remove it from the file.",
                name, API_KEY_ENV,
            )
    config = {
        "console_url": _validate_console_url(raw.get("console_url"), raw.get("allow_insecure_http", False)),
        "interval_seconds": _number(raw, "interval_seconds", DEFAULT_INTERVAL_SECONDS, 1, 3600),
        "request_timeout_seconds": _number(raw, "request_timeout_seconds", DEFAULT_REQUEST_TIMEOUT_SECONDS, 1, 120),
        "socket_timeout_seconds": _number(raw, "socket_timeout_seconds", DEFAULT_SOCKET_TIMEOUT_SECONDS, 0.1, 60),
    }
    host_name = raw.get("host_name")
    if not isinstance(host_name, str) or not _NAME_RE.fullmatch(host_name):
        raise ConfigError("host_name is required: 1 to 64 letters, digits, dots, colons, dashes or underscores")
    config["host_name"] = host_name

    proc_root = raw.get("proc_root", "/proc")
    if not isinstance(proc_root, str) or not proc_root:
        raise ConfigError("proc_root must be a path")
    config["proc_root"] = proc_root

    ca_file = raw.get("ca_file")
    if ca_file is not None and (not isinstance(ca_file, str) or not ca_file):
        raise ConfigError("ca_file must be a path to a PEM bundle")
    config["ca_file"] = ca_file

    failsafe_raw = _section(raw, "failsafe")
    enabled = failsafe_raw.get("enabled", DEFAULT_FAILSAFE["enabled"])
    if not isinstance(enabled, bool):
        raise ConfigError("failsafe.enabled must be true or false")
    config["failsafe"] = {
        "enabled": enabled,
        "after_seconds": _number(failsafe_raw, "after_seconds", DEFAULT_FAILSAFE["after_seconds"], 0, 86400, "failsafe."),
        "guest_min_available_mib": _integer(
            failsafe_raw, "guest_min_available_mib", DEFAULT_FAILSAFE["guest_min_available_mib"], 0, 1 << 24, "failsafe."
        ),
        "step_mib": _integer(failsafe_raw, "step_mib", DEFAULT_FAILSAFE["step_mib"], 1, 1 << 24, "failsafe."),
        "host_min_available_mib": _integer(
            failsafe_raw, "host_min_available_mib", DEFAULT_FAILSAFE["host_min_available_mib"], 0, 1 << 30, "failsafe."
        ),
    }

    simulate_raw = _section(raw, "simulate")
    config["simulate"] = {}
    if "host_total_mib" in simulate_raw:
        config["simulate"]["host_total_mib"] = _integer(
            simulate_raw, "host_total_mib", None, 1, 1 << 30, "simulate."
        )

    vms_raw = raw.get("vms")
    if not isinstance(vms_raw, list) or not vms_raw:
        raise ConfigError("vms must be a non-empty list")
    vms = []
    seen = set()
    for index, entry in enumerate(vms_raw):
        where = f"vms[{index}]."
        if not isinstance(entry, dict):
            raise ConfigError(f"vms[{index}] must be a JSON object")
        vm_id = entry.get("vm_id")
        if not isinstance(vm_id, str) or not _NAME_RE.fullmatch(vm_id):
            raise ConfigError(f"{where}vm_id is required: 1 to 64 letters, digits, dots, colons, dashes or underscores")
        if vm_id in seen:
            raise ConfigError(f"{where}vm_id {vm_id!r} appears twice")
        seen.add(vm_id)
        allocated = _integer(entry, "allocated_mib", None, 1, 1 << 24, where)
        workload = entry.get("workload")
        if not isinstance(workload, str) or not workload:
            raise ConfigError(f"{where}workload is required, one of: {', '.join(WORKLOAD_FAMILIES)}")
        if workload not in WORKLOAD_FAMILIES:
            log.warning("%s: workload %r is not a known family; the Console may reject it", vm_id, workload)
        api_socket = entry.get("api_socket")
        if api_socket is not None and (not isinstance(api_socket, str) or not api_socket):
            raise ConfigError(f"{where}api_socket must be a path")
        if api_socket is None and not simulate:
            raise ConfigError(f"{where}api_socket is required (the VM's Firecracker API socket)")
        min_limit = _integer(entry, "min_limit_mib", min(DEFAULT_MIN_LIMIT_MIB, allocated), 0, allocated, where)
        deflate_on_oom = entry.get("deflate_on_oom")
        if deflate_on_oom is not None and not isinstance(deflate_on_oom, bool):
            raise ConfigError(f"{where}deflate_on_oom must be true, false, or left out to detect it")
        vms.append(
            {
                "vm_id": vm_id,
                "api_socket": api_socket,
                "allocated_mib": allocated,
                "workload": workload,
                "min_limit_mib": min_limit,
                "deflate_on_oom": deflate_on_oom,
            }
        )
    config["vms"] = vms
    return config


def load_config(path, simulate=False):
    """Read and validate the JSON config file at `path`."""
    try:
        with open(path, encoding="utf-8") as handle:
            raw = json.load(handle)
    except FileNotFoundError:
        raise ConfigError(f"config file {path} does not exist") from None
    except PermissionError:
        raise ConfigError(f"no permission to read config file {path}") from None
    except json.JSONDecodeError as err:
        raise ConfigError(f"{path} is not valid JSON (line {err.lineno}, column {err.colno}: {err.msg})") from None
    return validate_config(raw, simulate=simulate)


def check_api_key(key):
    """Return a problem description for an unusable key, or None. Never echoes the key."""
    if not key:
        return (
            f"{API_KEY_ENV} is not set. Issue an agent key for this host in the Console and "
            "provide it through the environment (see agent/README.md)."
        )
    if any(not 0x21 <= ord(ch) <= 0x7E for ch in key):
        return f"{API_KEY_ENV} contains spaces or characters that cannot go in an HTTP header."
    if not key.startswith("mos_"):
        log.warning("%s does not look like a MemoryOS agent key (they start with mos_)", API_KEY_ENV)
    return None


# --------------------------------------------------------------------------
# Command line
# --------------------------------------------------------------------------


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="memoryos_agent.py",
        description=(
            "MemoryOS host agent: reads Firecracker balloon statistics and host memory pressure, "
            "posts them to the MemoryOS Console, and applies the memory limits it sends back. "
            f"The agent key is read from the {API_KEY_ENV} environment variable."
        ),
    )
    parser.add_argument("--config", required=True, help="path to the JSON config file")
    parser.add_argument("--once", action="store_true", help="run a single interval and exit")
    parser.add_argument("--dry-run", action="store_true", help="post readings but never resize a balloon")
    parser.add_argument(
        "--simulate",
        action="store_true",
        help="fake the VMs in the config with a random-walk working set; touches no sockets and no /proc",
    )
    parser.add_argument("--seed", type=int, default=0, help="seed for --simulate and retry jitter (default 0)")
    parser.add_argument(
        "--interval-seconds", type=float, default=None, help="override interval_seconds from the config"
    )
    parser.add_argument("--verbose", action="store_true", help="debug logging")
    parser.add_argument("--version", action="version", version=f"memoryos-agent {AGENT_VERSION}")
    return parser


def configure_logging(verbose):
    """Log to stderr (journald picks it up under systemd). Leaves existing handlers alone."""
    log.setLevel(logging.DEBUG if verbose else logging.INFO)
    if not log.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s memoryos-agent %(levelname)s %(message)s"))
        log.addHandler(handler)
        log.propagate = False


def main(argv=None, environ=None):
    """Command line entry point. Returns the process exit code."""
    args = build_arg_parser().parse_args(argv)
    environ = os.environ if environ is None else environ
    configure_logging(args.verbose)

    try:
        config = load_config(args.config, simulate=args.simulate)
        if args.interval_seconds is not None:
            config["interval_seconds"] = _number(
                {"interval_seconds": args.interval_seconds}, "interval_seconds", None, 1, 3600, "--"
            )
    except ConfigError as err:
        log.error("config error: %s", err)
        return EXIT_CONFIG

    key = environ.get(API_KEY_ENV, "").strip()
    problem = check_api_key(key)
    if problem:
        log.error("%s", problem)
        return EXIT_CONFIG

    try:
        console = ConsoleClient(
            config["console_url"],
            key,
            timeout=config["request_timeout_seconds"],
            ca_file=config["ca_file"],
            host_name=config["host_name"],
        )
    except (OSError, ssl.SSLError) as err:
        log.error("config error: cannot load ca_file %s: %s", config["ca_file"], err)
        return EXIT_CONFIG

    if args.simulate:
        fleet = SimulatedFleet(config["vms"], seed=args.seed, host_total_mib=config["simulate"].get("host_total_mib"))
    else:
        fleet = FirecrackerFleet(proc_root=config["proc_root"], socket_timeout=config["socket_timeout_seconds"])
    agent = Agent(config, console, fleet, dry_run=args.dry_run, rng=random.Random(args.seed))

    log.info(
        "memoryos-agent %s starting: host %s, %d VMs, console %s, every %g s%s%s",
        AGENT_VERSION,
        config["host_name"],
        len(config["vms"]),
        config["console_url"],
        config["interval_seconds"],
        ", simulated VMs" if args.simulate else "",
        ", dry run (balloons are never resized)" if args.dry_run else "",
    )

    previous_handler = _install_stop_handler(agent)
    try:
        if args.once:
            try:
                report = agent.run_once()
            except AuthError as err:
                log.critical("%s", auth_failure_message(err))
                return EXIT_AUTH
            return EXIT_OK if report.status == "ok" else EXIT_ITERATION_FAILED
        return agent.run()
    except KeyboardInterrupt:
        log.info("stopped")
        return EXIT_OK
    finally:
        if previous_handler is not None:
            signal.signal(signal.SIGTERM, previous_handler)


def _install_stop_handler(agent):
    """Stop cleanly on SIGTERM (systemctl stop). Returns the previous handler, or None."""
    if threading.current_thread() is not threading.main_thread():
        return None

    def handle(signum, frame):
        log.info("received signal %d, stopping after the current interval", signum)
        agent.stop()

    return signal.signal(signal.SIGTERM, handle)


if __name__ == "__main__":
    raise SystemExit(main())
