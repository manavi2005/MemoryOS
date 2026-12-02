"""Tests for the standalone MemoryOS host agent.

Standard library only, like the agent itself. From the repository root:
    python -m unittest discover -s agent/tests -t . -v

The Console is a real http.server.ThreadingHTTPServer on 127.0.0.1, and the
Firecracker API is a fake served over a real Unix socket, so both network
paths of the agent run for real. /proc is a temporary directory of fake files.
"""

import ast
import email.utils
import http.server
import json
import math
import os
import shutil
import signal
import socket
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

AGENT_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = AGENT_DIR.parent
if str(AGENT_DIR) not in sys.path:
    sys.path.insert(0, str(AGENT_DIR))

import memoryos_agent as ma  # noqa: E402

KEY = "mos_TestKeyDoNotUse_0123456789abcdefghijklmnop"
MIB = 1024 * 1024
LOGGER = ma.LOGGER_NAME
VM_INT_FIELDS = {"allocated_mib", "demand_mib", "limit_mib", "resident_mib", "major_faults"}
VM_FIELDS = VM_INT_FIELDS | {"vm_id", "workload", "available_mib", "backed_mib", "instance_id"}
FC_BIN = "/usr/local/bin/firecracker"

MEMINFO = """MemTotal:       {total} kB
MemFree:         1048576 kB
MemAvailable:   {available} kB
Buffers:          204800 kB
Cached:          8388608 kB
SwapTotal:             0 kB
HugePages_Total:       0
Hugepagesize:       2048 kB
"""

PSI = """some avg10={some} avg60=0.30 avg300=0.10 total=123456
full avg10=0.05 avg60=0.01 avg300=0.00 total=4567
"""


# --------------------------------------------------------------------------
# Fakes
# --------------------------------------------------------------------------


class FakeConsole:
    """A local stand-in for the Console's ingest endpoint, in a background thread.

    Records every request. `responder(payload)` returns (status, headers, body).
    The default answers 200 with a target for each VM listed in `self.limits`.
    """

    def __init__(self, responder=None):
        self.requests = []
        self.limits = {}
        self.tick = 0
        self.responder = responder or self.default_responder
        console = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except ValueError:
                    payload = None
                console.requests.append(
                    {
                        "path": self.path,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                        "payload": payload,
                    }
                )
                status, headers, body = console.responder(payload)
                data = body if isinstance(body, bytes) else json.dumps(body).encode("utf-8")
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, format, *args):
                pass

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    @property
    def url(self):
        host, port = self.server.server_address[:2]
        return f"http://{host}:{port}"

    def default_responder(self, payload):
        self.tick += 1
        targets = []
        for vm in (payload or {}).get("vms", []):
            if vm["vm_id"] in self.limits:
                targets.append(
                    {
                        "vm_id": vm["vm_id"],
                        "limit_mib": self.limits[vm["vm_id"]],
                        "action": "inflate",
                        "reason": "calibrated upper bound is well below the limit",
                    }
                )
        return 200, {}, {"tick": self.tick, "targets": targets}

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


class FakeFirecracker:
    """A fake Firecracker API (balloon endpoints only) on a Unix socket."""

    def __init__(self, socket_path, stats, deflate_on_oom=False):
        self.socket_path = socket_path
        self.stats = dict(stats)
        self.deflate_on_oom = deflate_on_oom
        self.stats_error = None  # (status, fault_message) to fail GET /balloon/statistics
        self.patch_error_after = None  # fail every PATCH after this many
        self.requests = []
        fake = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def reply(self, status, body=None):
                data = json.dumps(body).encode("utf-8") if body is not None else b""
                self.send_response(status)
                if data:
                    self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                if data:
                    self.wfile.write(data)

            def do_GET(self):
                fake.requests.append(("GET", self.path, None))
                if self.path == "/balloon/statistics":
                    if fake.stats_error:
                        return self.reply(fake.stats_error[0], {"fault_message": fake.stats_error[1]})
                    return self.reply(200, fake.stats)
                if self.path == "/balloon":
                    return self.reply(
                        200,
                        {
                            "amount_mib": fake.stats["target_mib"],
                            "deflate_on_oom": fake.deflate_on_oom,
                            "stats_polling_interval_s": 1,
                        },
                    )
                return self.reply(400, {"fault_message": "Invalid request method and/or path."})

            def do_PATCH(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8") or "null")
                fake.requests.append(("PATCH", self.path, body))
                if fake.patch_error_after is not None and len(fake.patches) > fake.patch_error_after:
                    return self.reply(500, {"fault_message": "the balloon device is busy"})
                if self.path == "/balloon" and isinstance(body, dict) and "amount_mib" in body:
                    fake.stats["target_mib"] = body["amount_mib"]
                    return self.reply(204)
                return self.reply(400, {"fault_message": "bad balloon update"})

            def log_message(self, format, *args):
                pass

        self.server = socketserver.ThreadingUnixStreamServer(socket_path, Handler)
        self.server.daemon_threads = True
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    @property
    def patches(self):
        return [body for method, path, body in self.requests if method == "PATCH"]

    def gets(self, path):
        return [1 for method, p, _ in self.requests if method == "GET" and p == path]

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(5)


def fc_stats(total_mib, available_mib, free_mib, target_mib=0, actual_mib=0, major_faults=0):
    """Balloon statistics shaped like Firecracker's: memory in bytes, balloon in MiB."""
    return {
        "target_pages": target_mib * 256,
        "actual_pages": actual_mib * 256,
        "target_mib": target_mib,
        "actual_mib": actual_mib,
        "swap_in": 0,
        "swap_out": 0,
        "major_faults": major_faults,
        "minor_faults": 5000,
        "free_memory": free_mib * MIB,
        "total_memory": total_mib * MIB,
        "available_memory": available_mib * MIB,
        "disk_caches": (available_mib - free_mib) * MIB,
    }


def write_proc(root, total_kib=64 * 1024 * 1024, available_kib=40 * 1024 * 1024, psi_some="0.42"):
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "meminfo"), "w") as handle:
        handle.write(MEMINFO.format(total=total_kib, available=available_kib))
    if psi_some is not None:
        os.makedirs(os.path.join(root, "pressure"), exist_ok=True)
        with open(os.path.join(root, "pressure", "memory"), "w") as handle:
            handle.write(PSI.format(some=psi_some))


def stat_line(pid, comm, starttime):
    """A /proc/<pid>/stat line with `starttime` as field 22."""
    fields = ["S", "1", str(pid), str(pid)] + ["0"] * 46  # fields 3 to 52
    fields[19] = str(starttime)
    return f"{pid} ({comm}) {' '.join(fields)}\n"


def write_process(proc_root, pid, args, rss_kib=None, starttime=1000, comm=None):
    """A fake /proc/<pid>: cmdline (NUL-separated), status with VmRSS (left out when None), and stat."""
    root = os.path.join(proc_root, str(pid))
    os.makedirs(root, exist_ok=True)
    with open(os.path.join(root, "cmdline"), "wb") as handle:
        handle.write(b"".join(os.fsencode(arg) + b"\0" for arg in args))
    if comm is None:
        comm = os.path.basename(args[0])[:15] if args else "kthreadd"
    status = f"Name:\t{comm}\nState:\tS (sleeping)\nPid:\t{pid}\n"
    if rss_kib is not None:
        status += f"VmPeak:\t{rss_kib + 4096:>8} kB\nVmHWM:\t{rss_kib + 1:>8} kB\nVmRSS:\t{rss_kib:>8} kB\n"
    status += "Threads:\t3\n"
    with open(os.path.join(root, "status"), "w") as handle:
        handle.write(status)
    with open(os.path.join(root, "stat"), "w") as handle:
        handle.write(stat_line(pid, comm, starttime))


def make_config(console_url, vms, simulate=False, **extra):
    raw = {"console_url": console_url, "host_name": "fc-test", "interval_seconds": 10, "vms": vms}
    raw.update(extra)
    return ma.validate_config(raw, simulate=simulate)


def closed_port_url():
    """A local URL where nothing listens, so connecting is refused."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}"


SIM_VMS = [
    {"vm_id": "vm-0001", "allocated_mib": 4096, "workload": "web", "api_socket": "/nonexistent/vm-0001.sock"},
    {"vm_id": "vm-0002", "allocated_mib": 2048, "workload": "agent_sandbox"},
    {"vm_id": "vm-0003", "allocated_mib": 8192, "workload": "leaky"},
]


# --------------------------------------------------------------------------
# Parsing /proc
# --------------------------------------------------------------------------


class ProcParsingTests(unittest.TestCase):
    def test_psi_reads_some_avg10(self):
        self.assertEqual(ma.parse_psi(PSI.format(some="1.23")), 1.23)

    def test_psi_ignores_the_full_line_and_line_order(self):
        text = "full avg10=9.99 avg60=0 avg300=0 total=1\nsome avg60=0.5 avg10=2.50 avg300=0 total=2\n"
        self.assertEqual(ma.parse_psi(text), 2.5)

    def test_psi_without_some_line_raises(self):
        with self.assertRaises(ValueError):
            ma.parse_psi("full avg10=0.10 avg60=0.00 avg300=0.00 total=1\n")
        with self.assertRaises(ValueError):
            ma.parse_psi("")
        with self.assertRaises(ValueError):
            ma.parse_psi("some avg10=nan avg60=0 avg300=0 total=1\n")

    def test_meminfo_values_and_counts(self):
        info = ma.parse_meminfo(MEMINFO.format(total=16777216, available=8388608))
        self.assertEqual(info["MemTotal"], 16777216)
        self.assertEqual(info["MemAvailable"], 8388608)
        self.assertEqual(info["HugePages_Total"], 0)
        self.assertNotIn("", info)

    def test_host_reading_used_is_total_minus_available_in_mib(self):
        reading = ma.host_reading_from_text(MEMINFO.format(total=16777216, available=4194304), PSI.format(some="3.10"))
        self.assertEqual(reading.total_mib, 16384)
        self.assertEqual(reading.available_mib, 4096)
        self.assertEqual(reading.used_mib, 12288)
        self.assertEqual(reading.to_payload(), {"used_mib": 12288, "psi_some_avg10": 3.1})

    def test_meminfo_without_memavailable_uses_free_buffers_cached(self):
        text = "MemTotal: 8388608 kB\nMemFree: 1048576 kB\nBuffers: 1048576 kB\nCached: 2097152 kB\n"
        reading = ma.host_reading_from_text(text)
        self.assertEqual(reading.available_mib, 4096)
        self.assertIsNone(reading.psi_some_avg10)

    def test_read_host_from_proc_without_psi_reports_zero(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        write_proc(root, psi_some=None)
        reading = ma.read_host_from_proc(root)
        self.assertIsNone(reading.psi_some_avg10)
        self.assertEqual(reading.to_payload()["psi_some_avg10"], 0.0)
        self.assertEqual(reading.used_mib, 24 * 1024)

    def test_read_host_from_proc_without_meminfo_raises(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        with self.assertRaises(OSError):
            ma.read_host_from_proc(root)


# --------------------------------------------------------------------------
# Balloon statistics to payload
# --------------------------------------------------------------------------


class StatsConversionTests(unittest.TestCase):
    VM = {"vm_id": "vm-0001", "workload": "web", "allocated_mib": 4096}

    def test_bytes_are_converted_to_mib(self):
        # Balloon holds 512 MiB, so the guest sees 3584 MiB in total.
        stats = fc_stats(total_mib=3584, available_mib=2560, free_mib=2048, target_mib=512, actual_mib=512)
        reading = ma.stats_to_vm_reading(self.VM, stats)
        self.assertEqual(reading.demand_mib, 1024)  # total - available
        self.assertEqual(reading.resident_mib, 1536)  # total - free
        self.assertEqual(reading.limit_mib, 3584)  # allocated - actual
        self.assertEqual(reading.available_mib, 2560)
        self.assertEqual(reading.balloon_target_mib, 512)
        payload = reading.to_payload()
        self.assertEqual(set(payload), VM_FIELDS)
        self.assertTrue(all(isinstance(payload[k], int) for k in VM_INT_FIELDS))
        # Balloon statistics say nothing about the host side; that comes from /proc later.
        self.assertEqual((payload["backed_mib"], payload["instance_id"]), (None, None))

    def test_partial_mib_rounds_to_nearest(self):
        stats = fc_stats(total_mib=4096, available_mib=4000, free_mib=4000)
        stats["available_memory"] -= MIB // 2 + 1  # 96.5 MiB plus a byte in use
        reading = ma.stats_to_vm_reading(self.VM, stats)
        self.assertEqual(reading.demand_mib, 97)
        self.assertEqual(ma.bytes_to_mib(MIB // 2 - 1), 0)
        self.assertEqual(ma.bytes_to_mib(-5), 0)

    def test_deflate_on_oom_removes_balloon_from_demand(self):
        # With deflate_on_oom the guest's MemTotal still includes the 1024 MiB balloon.
        stats = fc_stats(total_mib=4096, available_mib=1000, free_mib=800, target_mib=1024, actual_mib=1024)
        plain = ma.stats_to_vm_reading(self.VM, stats, deflate_on_oom=False)
        corrected = ma.stats_to_vm_reading(self.VM, stats, deflate_on_oom=True)
        self.assertEqual(plain.demand_mib, 3096)
        self.assertEqual(corrected.demand_mib, 2072)
        self.assertEqual(corrected.resident_mib, 2272)
        self.assertEqual(corrected.limit_mib, 3072)

    def test_missing_available_memory_falls_back_to_free_plus_cache(self):
        stats = fc_stats(total_mib=4096, available_mib=3000, free_mib=2000)
        del stats["available_memory"]
        reading = ma.stats_to_vm_reading(self.VM, stats)
        self.assertEqual(reading.demand_mib, 1096)
        # The stand-in is good enough for demand and the fail-safe, but it is
        # not the guest's MemAvailable, so the Console is told it is unknown.
        self.assertEqual(reading.available_estimate_mib, 3000)
        self.assertIsNone(reading.available_mib)
        self.assertIsNone(reading.to_payload()["available_mib"])

    def test_available_mib_is_memavailable_rounded_down(self):
        stats = fc_stats(total_mib=3584, available_mib=40, free_mib=10, target_mib=512, actual_mib=512)
        stats["available_memory"] += MIB - 1  # one byte short of 41 MiB
        reading = ma.stats_to_vm_reading(self.VM, stats)
        self.assertEqual((reading.available_mib, reading.available_estimate_mib), (40, 40))
        payload = reading.to_payload()
        self.assertEqual(payload["available_mib"], 40)
        self.assertIs(type(payload["available_mib"]), int)
        # Firecracker sends integers, but a float that is still a byte count is read the same way.
        stats["available_memory"] = 40.9 * MIB
        self.assertEqual(ma.stats_to_vm_reading(self.VM, stats).available_mib, 40)
        stats["available_memory"] = MIB - 1
        self.assertEqual(ma.stats_to_vm_reading(self.VM, stats).available_mib, 0)

    def test_available_mib_needs_no_balloon_correction(self):
        # MemAvailable leaves out the pages the balloon holds either way, so
        # deflate_on_oom changes demand and resident but not available_mib.
        stats = fc_stats(total_mib=4096, available_mib=1000, free_mib=800, target_mib=1024, actual_mib=1024)
        plain = ma.stats_to_vm_reading(self.VM, stats, deflate_on_oom=False)
        corrected = ma.stats_to_vm_reading(self.VM, stats, deflate_on_oom=True)
        self.assertEqual((plain.available_mib, corrected.available_mib), (1000, 1000))

    def test_available_mib_is_never_above_total_or_allocation(self):
        stats = fc_stats(total_mib=3000, available_mib=2000, free_mib=1000)
        stats["available_memory"] = 3500 * MIB  # more than the guest's MemTotal
        self.assertEqual(ma.stats_to_vm_reading(self.VM, stats).available_mib, 3000)
        stats["total_memory"] = stats["available_memory"] = 2**64 - 1  # nonsense from a broken guest
        reading = ma.stats_to_vm_reading(self.VM, stats)
        self.assertEqual((reading.available_mib, reading.available_estimate_mib), (4096, 4096))

    def test_missing_required_fields_raise(self):
        stats = fc_stats(total_mib=4096, available_mib=3000, free_mib=2000)
        del stats["total_memory"]
        with self.assertRaises(ValueError):
            ma.stats_to_vm_reading(self.VM, stats)
        with self.assertRaises(ValueError):
            ma.stats_to_vm_reading(self.VM, {"target_mib": 0, "actual_mib": 0, "total_memory": 1})
        with self.assertRaises(ValueError):
            ma.stats_to_vm_reading(self.VM, dict(fc_stats(4096, 3000, 2000), actual_mib="lots"))
        with self.assertRaises(ValueError):
            ma.stats_to_vm_reading(self.VM, ["not", "a", "dict"])

    def test_major_faults_are_reported_per_interval(self):
        first = ma.stats_to_vm_reading(self.VM, fc_stats(4096, 3000, 2000, major_faults=500))
        self.assertEqual(first.major_faults, 0)
        second = ma.stats_to_vm_reading(self.VM, fc_stats(4096, 3000, 2000, major_faults=530), first.major_faults_total)
        self.assertEqual(second.major_faults, 30)
        restarted = ma.stats_to_vm_reading(self.VM, fc_stats(4096, 3000, 2000, major_faults=7), 530)
        self.assertEqual(restarted.major_faults, 0)


# --------------------------------------------------------------------------
# Targets to balloon amounts, with the local safety clamp
# --------------------------------------------------------------------------


class BalloonPlanTests(unittest.TestCase):
    def test_small_inflation_is_applied_as_asked(self):
        self.assertEqual(ma.plan_balloon_amount(4096, 3072, 0, 0), (1024, ""))

    def test_inflation_is_limited_to_1024_mib_per_step(self):
        amount, note = ma.plan_balloon_amount(4096, 1024, 0, 0)
        self.assertEqual(amount, 1024)
        self.assertIn("1024 MiB per step", note)

    def test_step_is_measured_from_the_actual_balloon_size(self):
        # Target 2048 but the guest has only given up 512 so far.
        amount, note = ma.plan_balloon_amount(4096, 512, 2048, 512)
        self.assertEqual(amount, 1536)
        self.assertTrue(note)

    def test_deflation_is_never_slowed(self):
        self.assertEqual(ma.plan_balloon_amount(4096, 4000, 3000, 3000), (96, ""))

    def test_limit_above_allocation_fully_deflates(self):
        amount, note = ma.plan_balloon_amount(4096, 5000, 1000, 1000)
        self.assertEqual(amount, 0)
        self.assertIn("fully deflated", note)

    def test_guest_minimum_is_kept(self):
        amount, note = ma.plan_balloon_amount(4096, 0, 3500, 3500, min_limit_mib=256)
        self.assertEqual(amount, 3840)
        self.assertIn("minimum", note)
        amount, _ = ma.plan_balloon_amount(4096, -10_000, 3500, 3500, min_limit_mib=1024)
        self.assertEqual(amount, 3072)

    def test_amount_is_never_negative_or_above_allocation(self):
        for limit in (-1e9, -1, 0, 1, 2047.6, 4096, 4097, 1e9):
            for current in (0, 1000, 4096):
                amount, _ = ma.plan_balloon_amount(4096, limit, current, current, min_limit_mib=0)
                self.assertGreaterEqual(amount, 0)
                self.assertLessEqual(amount, 4096)
                self.assertLessEqual(amount, current + ma.MAX_INFLATE_STEP_MIB)


# --------------------------------------------------------------------------
# Retry-After and backoff
# --------------------------------------------------------------------------


class RetryPolicyTests(unittest.TestCase):
    def test_retry_after_seconds(self):
        self.assertEqual(ma.parse_retry_after("30"), 30.0)
        self.assertEqual(ma.parse_retry_after(" 5 "), 5.0)
        self.assertEqual(ma.parse_retry_after(7), 7.0)
        self.assertEqual(ma.parse_retry_after("0"), 1.0)  # never a hot loop
        self.assertEqual(ma.parse_retry_after("99999"), ma.MAX_RETRY_AFTER_SECONDS)

    def test_retry_after_http_date(self):
        now = 1_700_000_000.0
        self.assertEqual(ma.parse_retry_after(email.utils.formatdate(now + 45, usegmt=True), now=now), 45.0)
        self.assertEqual(ma.parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT", now=now), 1.0)

    def test_retry_after_garbage_is_none(self):
        for value in (None, "", "soon", "nan", "inf", "Someday, 99 Foo 20xx"):
            self.assertIsNone(ma.parse_retry_after(value), value)

    def test_backoff_doubles_and_caps_at_60_seconds(self):
        delays = [ma.backoff_delay(n, base=10) for n in range(1, 8)]
        self.assertEqual(delays, [10, 20, 40, 60, 60, 60, 60])
        self.assertEqual(ma.backoff_delay(10_000, base=10), 60)


# --------------------------------------------------------------------------
# Posting to the Console
# --------------------------------------------------------------------------


class ConsoleClientTests(unittest.TestCase):
    PAYLOAD = {
        "host": {"used_mib": 1000, "psi_some_avg10": 0.5},
        "vms": [
            {
                "vm_id": "vm-0001",
                "workload": "web",
                "allocated_mib": 4096,
                "demand_mib": 1200,
                "limit_mib": 4096,
                "resident_mib": 1500,
                "major_faults": 0,
            }
        ],
    }

    def start(self, responder=None):
        console = FakeConsole(responder)
        self.addCleanup(console.close)
        return console, ma.ConsoleClient(console.url, KEY, timeout=5, host_name="fc-a1")

    def test_post_sends_bearer_key_and_payload_and_returns_targets(self):
        console, client = self.start()
        console.limits = {"vm-0001": 2048}
        answer = client.post_ingest(self.PAYLOAD)
        self.assertEqual(len(console.requests), 1)
        request = console.requests[0]
        self.assertEqual(request["path"], "/api/v1/ingest/")
        self.assertEqual(request["headers"]["authorization"], f"Bearer {KEY}")
        self.assertEqual(request["headers"]["content-type"], "application/json")
        self.assertTrue(request["headers"]["user-agent"].startswith("memoryos-agent/"))
        self.assertEqual(request["payload"], self.PAYLOAD)
        self.assertEqual(answer["tick"], 1)
        self.assertEqual(answer["targets"][0]["vm_id"], "vm-0001")
        self.assertEqual(answer["targets"][0]["limit_mib"], 2048)
        self.assertNotIn(KEY, repr(client))

    def test_401_raises_auth_error(self):
        _, client = self.start(lambda p: (401, {}, {"error": "invalid_key", "detail": "Unknown or revoked agent key."}))
        with self.assertRaises(ma.AuthError) as ctx:
            client.post_ingest(self.PAYLOAD)
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("revoked", ctx.exception.detail)

    def test_403_raises_auth_error(self):
        _, client = self.start(lambda p: (403, {}, {"error": "forbidden"}))
        with self.assertRaises(ma.AuthError):
            client.post_ingest(self.PAYLOAD)

    def test_429_reads_retry_after_header(self):
        _, client = self.start(lambda p: (429, {"Retry-After": "7"}, {"error": "rate_limited", "retry_after": 99}))
        with self.assertRaises(ma.RateLimited) as ctx:
            client.post_ingest(self.PAYLOAD)
        self.assertEqual(ctx.exception.retry_after, 7.0)

    def test_429_without_header_uses_body_hint(self):
        _, client = self.start(lambda p: (429, {}, {"error": "rate_limited", "retry_after": 12}))
        with self.assertRaises(ma.RateLimited) as ctx:
            client.post_ingest(self.PAYLOAD)
        self.assertEqual(ctx.exception.retry_after, 12.0)

    def test_5xx_is_unavailable(self):
        _, client = self.start(lambda p: (503, {}, {"error": "maintenance"}))
        with self.assertRaises(ma.ConsoleUnavailable):
            client.post_ingest(self.PAYLOAD)

    def test_connection_refused_is_unavailable(self):
        client = ma.ConsoleClient(closed_port_url(), KEY, timeout=2)
        with self.assertRaises(ma.ConsoleUnavailable):
            client.post_ingest(self.PAYLOAD)

    def test_other_4xx_is_rejected(self):
        _, client = self.start(lambda p: (400, {}, {"error": "invalid_payload", "detail": "vms[0].workload"}))
        with self.assertRaises(ma.ConsoleRejected) as ctx:
            client.post_ingest(self.PAYLOAD)
        self.assertIn("vms[0].workload", str(ctx.exception))

    def test_redirects_are_not_followed(self):
        console, client = self.start(lambda p: (302, {"Location": "http://127.0.0.1:9/elsewhere"}, {}))
        with self.assertRaises(ma.ConsoleRejected) as ctx:
            client.post_ingest(self.PAYLOAD)
        self.assertIn("not followed", str(ctx.exception))
        self.assertEqual(len(console.requests), 1)

    def test_malformed_answers_are_unavailable(self):
        for body in (b"<html>oops</html>", b"[1, 2]", json.dumps({"targets": "none"}).encode()):
            _, client = self.start(lambda p, body=body: (200, {}, body))
            with self.assertRaises(ma.ConsoleUnavailable):
                client.post_ingest(self.PAYLOAD)


# --------------------------------------------------------------------------
# The loop: 401, 429 and backoff
# --------------------------------------------------------------------------


class AgentLoopTests(unittest.TestCase):
    def make_agent(self, console_url, sleeps, **kwargs):
        config = make_config(console_url, SIM_VMS, simulate=True)
        client = ma.ConsoleClient(config["console_url"], KEY, timeout=2)
        fleet = ma.SimulatedFleet(config["vms"], seed=1)
        return ma.Agent(config, client, fleet, sleep=sleeps.append, jitter_fraction=0, **kwargs)

    def test_401_stops_the_agent_with_a_clear_message(self):
        console = FakeConsole(lambda p: (401, {}, {"error": "invalid_key", "detail": "Unknown or revoked agent key."}))
        self.addCleanup(console.close)
        sleeps = []
        agent = self.make_agent(console.url, sleeps)
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            code = agent.run(max_iterations=5)
        self.assertEqual(code, ma.EXIT_AUTH)
        self.assertEqual(len(console.requests), 1)
        self.assertEqual(sleeps, [])
        output = "\n".join(logs.output)
        self.assertIn("HTTP 401", output)
        self.assertIn("Stopping", output)
        self.assertIn(ma.API_KEY_ENV, output)
        self.assertNotIn(KEY, output)

    def test_429_honours_retry_after(self):
        # Retry-After longer than the 10 s interval is waited out exactly. A
        # shorter one never makes the agent post faster than its interval (see
        # test_agent_adversarial.HostileConsoleTests).
        answers = [
            (429, {"Retry-After": "25"}, {"error": "rate_limited", "retry_after": 25}),
            (200, {}, {"tick": 5, "targets": []}),
        ]
        console = FakeConsole(lambda p: answers.pop(0))
        self.addCleanup(console.close)
        sleeps = []
        agent = self.make_agent(console.url, sleeps)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            code = agent.run(max_iterations=2)
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(sleeps, [25.0])
        self.assertEqual(len(console.requests), 2)
        self.assertEqual(agent.failures, 0)
        self.assertTrue(any("rate limited (attempt 1)" in line for line in logs.output))

    def test_5xx_backs_off_exponentially_to_60_seconds_then_recovers(self):
        state = {"status": 503}
        console = FakeConsole(lambda p: (state["status"], {}, {"tick": 9, "targets": []}))
        self.addCleanup(console.close)
        sleeps = []
        agent = self.make_agent(console.url, sleeps)
        with self.assertLogs(LOGGER, level="INFO"):
            code = agent.run(max_iterations=6)
            self.assertEqual(code, ma.EXIT_OK)
            self.assertEqual(sleeps, [10.0, 20.0, 40.0, 60.0, 60.0])
            self.assertEqual(agent.failures, 6)
            state["status"] = 200
            report = agent.run_once()
        self.assertEqual(report.status, "ok")
        self.assertEqual(agent.failures, 0)
        self.assertLessEqual(report.next_delay, 10.0)

    def test_connection_errors_back_off_without_crashing(self):
        sleeps = []
        agent = self.make_agent(closed_port_url(), sleeps)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            code = agent.run(max_iterations=3)
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(sleeps, [10.0, 20.0])
        self.assertTrue(all("console unavailable" in line for line in logs.output if "tick" in line))

    def test_jitter_keeps_backoff_between_interval_and_cap(self):
        sleeps = []
        agent = self.make_agent(closed_port_url(), sleeps)
        agent.jitter_fraction = 0.1
        for failures in range(1, 10):
            agent.failures = failures
            delay = agent._backoff()
            self.assertGreaterEqual(delay, 10.0)
            self.assertLessEqual(delay, 60.0)

    def test_stop_ends_the_loop(self):
        console = FakeConsole()
        self.addCleanup(console.close)
        agent = None

        def sleep(delay):
            agent.stop()

        config = make_config(console.url, SIM_VMS, simulate=True)
        agent = ma.Agent(config, ma.ConsoleClient(console.url, KEY), ma.SimulatedFleet(config["vms"]), sleep=sleep)
        with self.assertLogs(LOGGER, level="INFO"):
            self.assertEqual(agent.run(), ma.EXIT_OK)
        self.assertEqual(len(console.requests), 1)


# --------------------------------------------------------------------------
# Simulate mode, end to end against the local Console
# --------------------------------------------------------------------------


class SimulateModeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.console = FakeConsole()
        self.addCleanup(self.console.close)

    def write_config(self, **extra):
        raw = {"console_url": self.console.url, "host_name": "fc-demo", "interval_seconds": 10, "vms": SIM_VMS}
        raw.update(extra)
        path = os.path.join(self.tmp, "agent.json")
        with open(path, "w") as handle:
            json.dump(raw, handle)
        return path

    def test_main_simulate_once_end_to_end(self):
        self.console.limits = {"vm-0001": 2048}
        path = self.write_config()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            code = ma.main(["--config", path, "--simulate", "--once"], environ={ma.API_KEY_ENV: KEY})
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(len(self.console.requests), 1)
        request = self.console.requests[0]
        self.assertEqual(request["path"], "/api/v1/ingest/")
        self.assertEqual(request["headers"]["authorization"], f"Bearer {KEY}")
        payload = request["payload"]
        self.assertEqual(set(payload), {"host", "vms"})
        # Simulated VMs say so: the Console stores host.platform "simulated".
        self.assertEqual(payload["host"]["platform"], "simulated")
        self.assertEqual(set(payload["host"]), {"used_mib", "psi_some_avg10", "platform"})
        self.assertEqual([vm["vm_id"] for vm in payload["vms"]], ["vm-0001", "vm-0002", "vm-0003"])
        for vm, spec in zip(payload["vms"], SIM_VMS):
            self.assertEqual(set(vm), VM_FIELDS)
            self.assertEqual(vm["workload"], spec["workload"])
            self.assertEqual(vm["allocated_mib"], spec["allocated_mib"])
            self.assertEqual(vm["limit_mib"], spec["allocated_mib"])  # balloons start empty
            self.assertTrue(32 <= vm["demand_mib"] <= vm["allocated_mib"])
            self.assertTrue(vm["demand_mib"] <= vm["resident_mib"] <= vm["allocated_mib"])
            # Simulated VMs have no Firecracker process, so the host side is sent as null.
            self.assertIsNone(vm["backed_mib"])
            self.assertIsNone(vm["instance_id"])
            # The fake guest reports MemAvailable like a real one: what its limit leaves over its demand.
            self.assertIs(type(vm["available_mib"]), int)
            self.assertLessEqual(abs(vm["available_mib"] + vm["demand_mib"] - vm["limit_mib"]), 1)
        output = "\n".join(logs.output)
        # Asked for 2048 MiB of reclaim; the clamp allows 1024 in the first step.
        self.assertIn("vm-0001: balloon 0 -> 1024 MiB (limit 3072 MiB) inflate", output)
        self.assertIn("tick 1 ok", output)
        self.assertIn("1 changed, 1 clamped", output)
        self.assertIn("(0 held by balloons) |", output)  # no "backed" figure without real processes
        self.assertNotIn("not reported", output)  # and no warning about it either
        self.assertNotIn(KEY, output)

    def test_main_dry_run_simulate_changes_nothing(self):
        self.console.limits = {"vm-0001": 2048}
        path = self.write_config()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            code = ma.main(["--config", path, "--simulate", "--once", "--dry-run"], environ={ma.API_KEY_ENV: KEY})
        self.assertEqual(code, ma.EXIT_OK)
        self.assertIn("dry run, would set balloon 0 -> 1024 MiB", "\n".join(logs.output))

    def test_main_once_returns_1_when_console_unreachable(self):
        path = self.write_config(console_url=closed_port_url())
        with self.assertLogs(LOGGER, level="INFO"):
            code = ma.main(["--config", path, "--simulate", "--once"], environ={ma.API_KEY_ENV: KEY})
        self.assertEqual(code, ma.EXIT_ITERATION_FAILED)

    def test_main_once_returns_3_on_401_and_never_logs_the_key(self):
        console = FakeConsole(lambda p: (401, {}, {"error": "invalid_key"}))
        self.addCleanup(console.close)
        path = self.write_config(console_url=console.url)
        with self.assertLogs(LOGGER, level="DEBUG") as logs:
            code = ma.main(["--config", path, "--simulate", "--once", "--verbose"], environ={ma.API_KEY_ENV: KEY})
        self.assertEqual(code, ma.EXIT_AUTH)
        self.assertNotIn(KEY, "\n".join(logs.output))
        self.assertNotIn(KEY[4:20], "\n".join(logs.output))

    def test_simulated_balloons_follow_targets_through_the_clamp(self):
        config = make_config(self.console.url, SIM_VMS, simulate=True)
        fleet = ma.SimulatedFleet(config["vms"], seed=3)
        agent = ma.Agent(config, ma.ConsoleClient(self.console.url, KEY), fleet, jitter_fraction=0)
        self.console.limits = {"vm-0001": 2096}  # reclaim 2000 MiB of 4096
        targets = []
        with self.assertLogs(LOGGER, level="INFO"):
            for _ in range(5):
                self.assertEqual(agent.run_once().status, "ok")
                targets.append(fleet.vm("vm-0001").balloon_target)
        # 1024 per step from the actual size (the fake balloon grows 512 MiB per interval).
        self.assertEqual(targets, [1024, 1536, 2000, 2000, 2000])
        last = self.console.requests[-1]["payload"]["vms"][0]
        self.assertEqual(last["limit_mib"], 2096)
        self.assertEqual(fleet.vm("vm-0002").balloon_target, 0)

    def test_a_squeezed_simulated_guest_reports_little_available_memory(self):
        config = make_config(self.console.url, SIM_VMS[:1], simulate=True)
        fleet = ma.SimulatedFleet(config["vms"], seed=3)
        agent = ma.Agent(config, ma.ConsoleClient(self.console.url, KEY), fleet, jitter_fraction=0)
        sim = fleet.vm("vm-0001")
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
            row = self.console.requests[-1]["payload"]["vms"][0]
            self.assertGreater(row["available_mib"], 1024)  # a "web" guest uses about 45% of 4096 MiB
            self.console.limits = {"vm-0001": 1024}  # far below that demand
            for _ in range(12):
                agent.run_once()
                row = self.console.requests[-1]["payload"]["vms"][0]
                if row["limit_mib"] == 1024:
                    break
        self.assertEqual(row["limit_mib"], 1024)
        self.assertGreater(sim.shortfall_mib, 0)
        # The guest is left with 3% of its limit: the simulator's MemAvailable, rounded down.
        self.assertEqual(row["available_mib"], math.floor(sim.guest_free_mib + sim.guest_cache_mib))
        self.assertLess(row["available_mib"], 128)

        # Give the memory back: the next reading shows the guest with room again.
        self.console.limits = {"vm-0001": 4096}
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
            agent.run_once()
        row = self.console.requests[-1]["payload"]["vms"][0]
        self.assertEqual(row["limit_mib"], 4096)
        self.assertGreater(row["available_mib"], 1024)

    def test_simulation_is_deterministic_and_bounded(self):
        config = make_config(self.console.url, SIM_VMS, simulate=True)

        def series(seed):
            fleet = ma.SimulatedFleet(config["vms"], seed=seed)
            out = []
            for _ in range(200):
                fleet.begin_interval()
                out.append([fleet.read_vm(vm)[0]["available_memory"] for vm in config["vms"]])
                for vm in config["vms"]:
                    demand = fleet.vm(vm["vm_id"]).demand_mib
                    self.assertGreaterEqual(demand, 32.0)
                    self.assertLessEqual(demand, 0.97 * vm["allocated_mib"] + 1e-9)
            return out

        self.assertEqual(series(3), series(3))
        self.assertNotEqual(series(3), series(4))

    def test_simulate_mode_does_not_need_api_sockets(self):
        vms = [{"vm_id": "vm-0009", "allocated_mib": 1024, "workload": "idle"}]
        config = make_config(self.console.url, vms, simulate=True)
        self.assertIsNone(config["vms"][0]["api_socket"])
        with self.assertRaises(ma.ConfigError):
            make_config(self.console.url, vms, simulate=False)


# --------------------------------------------------------------------------
# Live mode: fake /proc plus a fake Firecracker API on a Unix socket
# --------------------------------------------------------------------------


class LiveModeBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.proc = os.path.join(self.tmp, "proc")
        write_proc(self.proc)
        self.console = FakeConsole()
        self.addCleanup(self.console.close)

    def start_vm(self, vm_id, stats, deflate_on_oom=False):
        fake = FakeFirecracker(os.path.join(self.tmp, f"{vm_id}.sock"), stats, deflate_on_oom=deflate_on_oom)
        self.addCleanup(fake.close)
        return fake

    def start_process(self, vm_id, pid, rss_mib, starttime, equals_form=False):
        """A fake Firecracker process for `vm_id` in the fake /proc, as launch_microvms.sh starts it."""
        sock = os.path.join(self.tmp, f"{vm_id}.sock")
        sock_args = [f"--api-sock={sock}"] if equals_form else ["--api-sock", sock]
        # 700 kB over the whole MiB, to show that backed_mib rounds down.
        write_process(self.proc, pid, [FC_BIN, *sock_args, "--id", vm_id], rss_kib=rss_mib * 1024 + 700, starttime=starttime)

    def vm(self, vm_id, allocated=4096, **extra):
        entry = {
            "vm_id": vm_id,
            "allocated_mib": allocated,
            "workload": "web",
            "api_socket": os.path.join(self.tmp, f"{vm_id}.sock"),
        }
        entry.update(extra)
        return entry

    def make_agent(self, vms, console_url=None, dry_run=False, clock=None, **config_extra):
        config = make_config(console_url or self.console.url, vms, proc_root=self.proc, **config_extra)
        fleet = ma.FirecrackerFleet(proc_root=self.proc, socket_timeout=2)
        kwargs = {"clock": clock} if clock else {}
        client = ma.ConsoleClient(config["console_url"], KEY, timeout=2)
        return ma.Agent(config, client, fleet, dry_run=dry_run, jitter_fraction=0, **kwargs)


class LiveModeTests(LiveModeBase):
    def test_interval_reads_socket_and_proc_then_patches_the_balloon(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, available_mib=3000, free_mib=2500, major_faults=100))
        self.start_process("vm-0001", pid=4242, rss_mib=1630, starttime=31337)
        self.console.limits = {"vm-0001": 2560}  # asks for 1536 MiB of reclaim
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual(report.status, "ok")
        self.assertEqual((report.changed, report.clamped, report.skipped), (1, 1, 0))
        self.assertEqual(fake.patches, [{"amount_mib": 1024}])
        payload = self.console.requests[0]["payload"]
        self.assertEqual(payload["host"], {"used_mib": 24576, "psi_some_avg10": 0.42, "platform": "firecracker"})
        self.assertEqual(
            payload["vms"][0],
            {
                "vm_id": "vm-0001",
                "workload": "web",
                "allocated_mib": 4096,
                "demand_mib": 1096,
                "resident_mib": 1596,
                "limit_mib": 4096,
                "available_mib": 3000,
                "major_faults": 0,
                "backed_mib": 1630,
                "instance_id": "4242:31337",
            },
        )

        # Second interval: the guest has not given up any memory yet, so the
        # target is not pushed further, and faults are reported as a delta.
        fake.stats["major_faults"] = 130
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual(report.unchanged, 1)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}])
        self.assertEqual(self.console.requests[1]["payload"]["vms"][0]["major_faults"], 30)
        self.assertEqual(len(fake.gets("/balloon")), 1)  # deflate_on_oom detected once, then cached

    def test_deflate_on_oom_is_detected_and_corrected(self):
        stats = fc_stats(4096, available_mib=1000, free_mib=800, target_mib=1024, actual_mib=1024)
        self.start_vm("vm-0001", stats, deflate_on_oom=True)
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
        vm = self.console.requests[0]["payload"]["vms"][0]
        self.assertEqual((vm["demand_mib"], vm["resident_mib"], vm["limit_mib"]), (2072, 2272, 3072))

    def test_dry_run_never_patches(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        agent = self.make_agent([self.vm("vm-0001")], dry_run=True)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual(report.changed, 1)
        self.assertEqual(fake.patches, [])
        self.assertIn("balloons (dry run): 1 would change", "\n".join(logs.output))

    def test_a_vm_that_cannot_be_read_is_skipped_and_logged_once(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        vms = [self.vm("vm-0001"), self.vm("vm-0002")]  # vm-0002 has no socket
        self.console.limits = {"vm-0001": 3072, "vm-0002": 1024}
        agent = self.make_agent(vms)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            first = agent.run_once()
            second = agent.run_once()
        self.assertEqual((first.status, first.vms_read, first.vms_total), ("ok", 1, 2))
        self.assertEqual(second.vms_read, 1)
        self.assertEqual([vm["vm_id"] for vm in self.console.requests[0]["payload"]["vms"]], ["vm-0001"])
        self.assertEqual(fake.patches, [{"amount_mib": 1024}])
        warnings = [line for line in logs.output if "vm-0002: skipped" in line]
        self.assertEqual(len(warnings), 1)
        self.assertIn("does not exist", warnings[0])

    def test_balloon_without_statistics_is_explained(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        fake.stats_error = (400, "Statistics for the balloon device are not enabled")
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual(report.vms_read, 0)
        self.assertIn("stats_polling_interval_s > 0", "\n".join(logs.output))

    def test_targets_for_unknown_vms_and_bad_limits_are_ignored(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        targets = [
            {"vm_id": "vm-9999", "limit_mib": 128, "action": "inflate", "reason": "not ours"},
            {"vm_id": "vm-0001", "limit_mib": "half", "action": "inflate", "reason": "bad"},
            "garbage",
            {"vm_id": "vm-0001", "limit_mib": 3584, "action": "inflate", "reason": "ok\nsecond line"},
            {"vm_id": "vm-0001", "limit_mib": 1024, "action": "inflate", "reason": "duplicate"},
        ]
        self.console.responder = lambda p: (200, {}, {"tick": 3, "targets": targets})
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.changed, report.skipped), (1, 4))
        self.assertEqual(fake.patches, [{"amount_mib": 512}])
        self.assertTrue(any("ok second line" in line for line in logs.output))  # no log injection
        self.assertTrue(any("second target in the same answer" in line for line in logs.output))

    def test_failed_balloon_resize_is_skipped(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        agent = self.make_agent([self.vm("vm-0001")])
        # The VM's API stops answering between the read and the resize:
        # read from canned stats, then resize against a socket nobody listens on.
        fake.close()
        agent.fleet.read_vm = lambda vm: (fc_stats(4096, 3000, 2500), False)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.status, report.changed, report.skipped), ("ok", 0, 1))
        self.assertIn("could not resize the balloon", "\n".join(logs.output))

    def test_unreadable_host_sends_nothing(self):
        os.remove(os.path.join(self.proc, "meminfo"))
        self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="ERROR"):
            report = agent.run_once()
        self.assertEqual(report.status, "host_unreadable")
        self.assertEqual(self.console.requests, [])

    def test_missing_psi_is_warned_once_and_sent_as_zero(self):
        shutil.rmtree(os.path.join(self.proc, "pressure"))
        self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
            agent.run_once()
        self.assertEqual(self.console.requests[0]["payload"]["host"]["psi_some_avg10"], 0.0)
        self.assertEqual(sum("PSI" in line for line in logs.output), 1)

    def test_an_interval_with_no_vm_read_is_not_posted(self):
        # The Console answers an empty "vms" list with HTTP 400 ("'vms' must be a
        # non-empty list"), which the Firecracker lab hit on its first interval.
        agent = self.make_agent([self.vm("vm-0001"), self.vm("vm-0002")])  # neither socket exists yet
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.status, report.vms_read, report.vms_total), ("nothing_to_post", 0, 2))
        self.assertEqual(self.console.requests, [])
        self.assertEqual((agent.failures, report.attempt), (0, 0))  # not a Console failure, so no backoff
        self.assertLessEqual(report.next_delay, 10.0)
        skipped = [line for line in logs.output if "nothing to post" in line]
        self.assertEqual(len(skipped), 1)
        self.assertTrue(skipped[0].startswith("WARNING:"), skipped[0])
        self.assertIn("none of the 2 VMs could be read", skipped[0])

        # As soon as one VM answers, the next interval posts as normal.
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual((report.status, report.vms_read), ("ok", 1))
        self.assertEqual(len(self.console.requests), 1)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}])


# --------------------------------------------------------------------------
# Host memory backing each VM: the Firecracker process in a fake /proc
# --------------------------------------------------------------------------


class CountingProcesses(ma.FirecrackerProcesses):
    """Counts the scans of /proc, to show the cache and the once-per-interval limit."""

    scans = 0

    def _scan(self):
        if self._scanned is None:
            self.scans += 1
        return super()._scan()


class FirecrackerProcessTests(unittest.TestCase):
    def setUp(self):
        self.proc = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.proc, True)
        write_proc(self.proc)  # meminfo and pressure/, which the scan must skip
        os.makedirs(os.path.join(self.proc, "self"))

    def test_cmdline_status_and_stat_parsing(self):
        self.assertEqual(
            ma.parse_cmdline(b"firecracker\0--api-sock\0/run/fc/a.sock\0"),
            ["firecracker", "--api-sock", "/run/fc/a.sock"],
        )
        self.assertEqual(ma.parse_cmdline(b""), [])  # a kernel thread
        status = "Name:\tfirecracker\nVmHWM:\t  400000 kB\nVmRSS:\t  314572 kB\nRssAnon:\t  300000 kB\n"
        self.assertEqual(ma.parse_vmrss_kib(status), 314572)
        for bad in ("Name:\tkthreadd\nThreads:\t1\n", "VmRSS:\tlots kB\n", "VmRSS:\n"):
            with self.assertRaises(ValueError, msg=bad):
                ma.parse_vmrss_kib(bad)

    def test_starttime_is_field_22_even_when_the_command_name_has_spaces_and_parentheses(self):
        stat = stat_line(4242, "fc vm) (1", 987654)
        self.assertEqual(ma.parse_stat_starttime(stat), 987654)
        self.assertNotEqual(stat.split()[21], "987654")  # a naive split would read the wrong field
        self.assertEqual(ma.parse_stat_starttime(stat_line(7, "firecracker", 0)), 0)
        for bad in ("4242 (firecracker) S 1 2 3\n", "no parentheses here", stat_line(7, "fc", -3)):
            with self.assertRaises(ValueError, msg=bad):
                ma.parse_stat_starttime(bad)

    def test_finds_the_process_by_either_form_of_api_sock(self):
        write_process(self.proc, 101, [FC_BIN, "--api-sock", "/run/fc/a.sock", "--id", "a"], rss_kib=300 * 1024 + 512, starttime=5000)
        write_process(self.proc, 102, ["firecracker", "--api-sock=/run/fc/b.sock"], rss_kib=40 * 1024, starttime=5100)
        # Processes that mention a socket without serving it.
        write_process(self.proc, 103, ["bash", "-c", "firecracker --api-sock /run/fc/a.sock"], rss_kib=4096)
        write_process(self.proc, 104, ["pgrep", "-f", "--", "--api-sock /run/fc/a.sock( |$)"], rss_kib=2048)
        write_process(self.proc, 2, [], rss_kib=None)  # a kernel thread: empty cmdline, no VmRSS
        processes = ma.FirecrackerProcesses(self.proc)
        a = processes.read("/run/fc/a.sock")
        self.assertEqual((a.pid, a.backed_mib, a.instance_id), (101, 300, "101:5000"))
        b = processes.read("/run/fc//b.sock")  # the configured path is normalised before comparing
        self.assertEqual((b.pid, b.backed_mib, b.instance_id), (102, 40, "102:5100"))
        with self.assertRaises(ma.BackingUnavailable) as caught:
            processes.read("/run/fc/c.sock")
        self.assertIn("--api-sock /run/fc/c.sock", str(caught.exception))

    def test_a_process_serving_another_socket_is_ignored(self):
        write_process(self.proc, 201, ["firecracker", "--api-sock", "/run/fc/a.sock.old"], rss_kib=1024)
        write_process(self.proc, 202, ["firecracker", "--api-sock", "/run/fc/a"], rss_kib=1024)
        write_process(self.proc, 203, ["firecracker", "--api-sock", "/other/run/fc/a.sock"], rss_kib=1024)
        write_process(self.proc, 204, ["firecracker", "--api-sock"], rss_kib=1024)  # no value at all
        with self.assertRaises(ma.BackingUnavailable):
            ma.FirecrackerProcesses(self.proc).read("/run/fc/a.sock")

    def test_the_cached_pid_is_checked_every_interval_and_rescanned_after_pid_reuse(self):
        write_process(self.proc, 300, ["firecracker", "--api-sock", "/run/fc/a.sock"], rss_kib=100 * 1024, starttime=7000)
        processes = CountingProcesses(self.proc)
        first = processes.read("/run/fc/a.sock")
        processes.begin_interval()
        again = processes.read("/run/fc/a.sock")
        self.assertEqual(processes.scans, 1)  # the cached pid still served the socket: no new scan
        self.assertEqual((first.instance_id, again.instance_id), ("300:7000", "300:7000"))

        # The microVM is restarted: its old pid now belongs to an unrelated
        # process, and a new Firecracker serves the same socket.
        write_process(self.proc, 300, ["sleep", "60"], rss_kib=512, starttime=9000)
        write_process(self.proc, 301, ["firecracker", "--api-sock", "/run/fc/a.sock"], rss_kib=20 * 1024, starttime=9001)
        processes.begin_interval()
        restarted = processes.read("/run/fc/a.sock")
        self.assertEqual((restarted.pid, restarted.backed_mib, restarted.instance_id), (301, 20, "301:9001"))
        self.assertEqual(processes.scans, 2)

        # The pid is reused by a new Firecracker for the same socket: the start
        # time still tells the two instances apart.
        write_process(self.proc, 301, ["firecracker", "--api-sock", "/run/fc/a.sock"], rss_kib=30 * 1024, starttime=9500)
        processes.begin_interval()
        self.assertEqual(processes.read("/run/fc/a.sock").instance_id, "301:9500")

    def test_proc_is_scanned_at_most_once_per_interval(self):
        processes = CountingProcesses(self.proc)
        for sock in ("/run/fc/x.sock", "/run/fc/y.sock", "/run/fc/x.sock"):
            with self.assertRaises(ma.BackingUnavailable):
                processes.read(sock)
        self.assertEqual(processes.scans, 1)
        processes.begin_interval()
        write_process(self.proc, 310, ["firecracker", "--api-sock", "/run/fc/x.sock"], rss_kib=8 * 1024)
        self.assertEqual(processes.read("/run/fc/x.sock").pid, 310)  # a process that started since is found
        self.assertEqual(processes.scans, 2)

    def test_a_wrapper_and_the_firecracker_it_started_resolve_to_firecracker(self):
        write_process(self.proc, 700, ["timeout", "900", FC_BIN, "--api-sock", "/run/fc/a.sock"], rss_kib=2 * 1024, starttime=100)
        write_process(self.proc, 650, [FC_BIN, "--api-sock", "/run/fc/a.sock"], rss_kib=200 * 1024, starttime=101)
        write_process(self.proc, 800, ["sudo", "firecracker", "--api-sock", "/run/fc/b.sock"], rss_kib=6 * 1024, starttime=300)
        write_process(self.proc, 801, ["firecracker", "--api-sock", "/run/fc/b.sock"], rss_kib=90 * 1024, starttime=301)
        processes = ma.FirecrackerProcesses(self.proc)
        self.assertEqual(processes.read("/run/fc/a.sock").pid, 650)
        self.assertEqual(processes.read("/run/fc/b.sock").pid, 801)

    def test_the_jailer_layout_matches_by_id_inside_the_chroot(self):
        write_process(
            self.proc, 400, ["firecracker", "--id", "vm-7", "--start-time-us", "1", "--api-sock", "/run/firecracker.socket"],
            rss_kib=50 * 1024, starttime=1,
        )
        # Started by the jailer without --api-sock: Firecracker's default path inside the chroot.
        write_process(self.proc, 401, ["firecracker", "--id", "vm-8", "--start-time-us", "1"], rss_kib=60 * 1024, starttime=2)
        processes = ma.FirecrackerProcesses(self.proc)
        self.assertEqual(processes.read("/srv/jailer/firecracker/vm-7/root/run/firecracker.socket").pid, 400)
        self.assertEqual(processes.read("/srv/jailer/firecracker/vm-8/root/run/firecracker.socket").pid, 401)
        with self.assertRaises(ma.BackingUnavailable):
            processes.read("/srv/jailer/firecracker/vm-9/root/run/firecracker.socket")
        with self.assertRaises(ma.BackingUnavailable):
            processes.read("/srv/jailer/firecracker/xvm-7/root/run/firecracker.socket")

    def test_an_unreadable_process_raises_backing_unavailable(self):
        write_process(self.proc, 900, ["firecracker", "--api-sock", "/run/fc/a.sock"], rss_kib=None)  # exiting: no VmRSS
        processes = ma.FirecrackerProcesses(self.proc)
        with self.assertRaises(ma.BackingUnavailable) as caught:
            processes.read("/run/fc/a.sock")
        self.assertIn("cannot read process 900", str(caught.exception))
        with self.assertRaises(ma.BackingUnavailable) as caught:
            ma.FirecrackerProcesses(os.path.join(self.proc, "missing")).read("/run/fc/a.sock")
        self.assertIn("cannot list", str(caught.exception))


class BackingReportTests(LiveModeBase):
    """backed_mib and instance_id in the agent's report, against a fake /proc."""

    def test_rows_carry_backed_mib_and_instance_id(self):
        self.start_vm("vm-0001", fc_stats(1024, 600, 500))
        self.start_vm("vm-0002", fc_stats(1024, 600, 500))
        self.start_process("vm-0001", pid=4242, rss_mib=612, starttime=123456)
        self.start_process("vm-0002", pid=4243, rss_mib=200, starttime=123460, equals_form=True)
        agent = self.make_agent([self.vm("vm-0001", allocated=1024), self.vm("vm-0002", allocated=1024)])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        rows = {row["vm_id"]: row for row in self.console.requests[0]["payload"]["vms"]}
        self.assertEqual((rows["vm-0001"]["backed_mib"], rows["vm-0001"]["instance_id"]), (612, "4242:123456"))
        self.assertEqual((rows["vm-0002"]["backed_mib"], rows["vm-0002"]["instance_id"]), (200, "4243:123460"))
        self.assertEqual((report.backed_total_mib, report.backed_vms), (812, 2))
        output = "\n".join(logs.output)
        self.assertIn("(0 held by balloons), backed 812 MiB |", output)
        self.assertIn("vm-0001: Firecracker process 4242 found, 612 MiB resident (instance 4242:123456)", output)
        self.assertNotIn("WARNING", output)

    def test_a_missing_process_sends_null_and_warns_once_until_it_is_found(self):
        self.start_vm("vm-0001", fc_stats(1024, 600, 500))
        agent = self.make_agent([self.vm("vm-0001", allocated=1024)])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            first = agent.run_once()
            agent.run_once()
        self.assertEqual(first.status, "ok")  # the VM's row still goes out
        for request in self.console.requests:
            row = request["payload"]["vms"][0]
            self.assertEqual((row["backed_mib"], row["instance_id"]), (None, None))
        warnings = [line for line in logs.output if "not reported" in line]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("WARNING:"), warnings[0])
        self.assertIn("vm-0001: host memory backing not reported (backed_mib and instance_id sent as null)", warnings[0])
        summaries = [line for line in logs.output if line.startswith(f"INFO:{LOGGER}:tick ")]
        self.assertEqual(len(summaries), 2)
        self.assertFalse(any("backed" in line for line in summaries), summaries)

        self.start_process("vm-0001", pid=77, rss_mib=300, starttime=10)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        row = self.console.requests[-1]["payload"]["vms"][0]
        self.assertEqual((row["backed_mib"], row["instance_id"]), (300, "77:10"))
        self.assertIn("vm-0001: Firecracker process 77 found", "\n".join(logs.output))

        # It goes away: one new warning, however many intervals it stays away.
        shutil.rmtree(os.path.join(self.proc, "77"))
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
            agent.run_once()
        self.assertEqual(sum("not reported" in line for line in logs.output), 1)

        # It comes back as a new process: the restart is named.
        self.start_process("vm-0001", pid=78, rss_mib=40, starttime=20)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertEqual(self.console.requests[-1]["payload"]["vms"][0]["instance_id"], "78:20")
        self.assertIn("(instance 78:20, was 77:10: the microVM was restarted)", "\n".join(logs.output))

    def test_a_restart_between_two_intervals_is_logged_without_a_warning(self):
        self.start_vm("vm-0001", fc_stats(1024, 600, 500))
        self.start_process("vm-0001", pid=500, rss_mib=300, starttime=10)
        agent = self.make_agent([self.vm("vm-0001", allocated=1024)])
        with self.assertLogs(LOGGER, level="INFO"):
            agent.run_once()
        shutil.rmtree(os.path.join(self.proc, "500"))
        self.start_process("vm-0001", pid=501, rss_mib=35, starttime=90)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertEqual(self.console.requests[-1]["payload"]["vms"][0]["instance_id"], "501:90")
        self.assertIn("was 500:10: the microVM was restarted", "\n".join(logs.output))
        self.assertFalse(any(line.startswith("WARNING:") for line in logs.output), logs.output)

    def test_only_some_vms_backed_is_shown_as_a_share(self):
        self.start_vm("vm-0001", fc_stats(1024, 600, 500))
        self.start_vm("vm-0002", fc_stats(1024, 600, 500))
        self.start_process("vm-0001", pid=61, rss_mib=300, starttime=1)
        agent = self.make_agent([self.vm("vm-0001", allocated=1024), self.vm("vm-0002", allocated=1024)])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertIn("backed 300 MiB (1 of 2 VMs) |", "\n".join(logs.output))

    def test_an_unexpected_error_reading_the_process_never_drops_the_row(self):
        self.start_vm("vm-0001", fc_stats(1024, 600, 500))
        agent = self.make_agent([self.vm("vm-0001", allocated=1024)])

        def broken(vm):
            raise RuntimeError("something nobody expected")

        agent.fleet.read_backing = broken
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
        self.assertEqual((report.status, report.vms_read), ("ok", 1))
        row = self.console.requests[0]["payload"]["vms"][0]
        self.assertEqual((row["backed_mib"], row["instance_id"]), (None, None))
        self.assertIn("something nobody expected", "\n".join(logs.output))

    def test_summary_says_held_by_balloons_not_reclaimed(self):
        report = ma.IterationReport(
            status="ok", vms_total=2, vms_read=2, tick=7, allocated_total_mib=2048, limit_total_mib=1024,
        )
        line = report.summary()
        self.assertIn("limits 1024/2048 MiB (1024 held by balloons) |", line)
        self.assertNotIn("reclaimed", line)
        self.assertNotIn("backed", line)


class AvailableReportTests(LiveModeBase):
    """available_mib in the agent's report, from a fake Firecracker's balloon statistics."""

    def test_rows_carry_the_guests_memavailable(self):
        roomy = fc_stats(983, available_mib=600, free_mib=500)
        roomy["available_memory"] += 700 * 1024  # 600 MiB and 700 kB: rounded down
        # The Run C case: a guest whose balloon took 512 MiB, left with 3 MiB available.
        squeezed = fc_stats(983, available_mib=3, free_mib=1, target_mib=512, actual_mib=512)
        self.start_vm("vm-0001", roomy)
        self.start_vm("vm-0002", squeezed, deflate_on_oom=True)
        agent = self.make_agent([self.vm("vm-0001", allocated=1024), self.vm("vm-0002", allocated=1024)])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        rows = {row["vm_id"]: row for row in self.console.requests[0]["payload"]["vms"]}
        self.assertEqual(rows["vm-0001"]["available_mib"], 600)
        self.assertEqual(rows["vm-0002"]["available_mib"], 3)
        self.assertEqual(rows["vm-0002"]["limit_mib"], 512)
        self.assertFalse(any("MemAvailable" in line for line in logs.output), logs.output)

    def test_a_guest_without_memavailable_sends_null_and_warns_once(self):
        stats = fc_stats(1024, available_mib=600, free_mib=500)
        del stats["available_memory"]
        fake = self.start_vm("vm-0001", stats)
        agent = self.make_agent([self.vm("vm-0001", allocated=1024)])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            first = agent.run_once()
            agent.run_once()
        self.assertEqual(first.status, "ok")  # the row still goes out
        for request in self.console.requests:
            row = request["payload"]["vms"][0]
            self.assertIn("available_mib", row)
            self.assertIsNone(row["available_mib"])
            self.assertEqual(row["demand_mib"], 424)  # from free_memory + disk_caches, as before
        warnings = [line for line in logs.output if "MemAvailable" in line]
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("WARNING:"), warnings[0])
        self.assertIn("vm-0001: the guest does not report MemAvailable, so available_mib is sent as null", warnings[0])

        # The guest starts reporting it: the value goes out, with no new warning.
        fake.stats["available_memory"] = 610 * MIB
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
        self.assertEqual(self.console.requests[-1]["payload"]["vms"][0]["available_mib"], 610)
        self.assertFalse(any("MemAvailable" in line for line in logs.output), logs.output)

        # It goes missing again: one new warning.
        del fake.stats["available_memory"]
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
            agent.run_once()
        self.assertEqual(sum("MemAvailable" in line for line in logs.output), 1)


class FailsafeTests(LiveModeBase):
    STARVING =fc_stats(3072, available_mib=64, free_mib=32, target_mib=1024, actual_mib=1024)

    def test_uses_free_plus_cache_when_the_guest_has_no_memavailable(self):
        stats = dict(self.STARVING)
        del stats["available_memory"]  # free 32 + cache 32 = 64 MiB, below the 128 MiB floor
        fake = self.start_vm("vm-0001", stats)
        now = [0.0]
        agent = self.make_agent([self.vm("vm-0001")], console_url=closed_port_url(), clock=lambda: now[0])
        now[0] = 3600.0
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            report = agent.run_once()
        self.assertEqual(report.failsafe_deflated, 1)
        self.assertEqual(fake.patches, [{"amount_mib": 768}])
        self.assertIn("(guest had 64 MiB available)", "\n".join(logs.output))

    def test_deflates_a_starving_guest_after_the_console_goes_quiet(self):
        fake = self.start_vm("vm-0001", self.STARVING)
        now = [1000.0]
        agent = self.make_agent([self.vm("vm-0001")], console_url=closed_port_url(), clock=lambda: now[0])
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            first = agent.run_once()
            now[0] += 61
            second = agent.run_once()
        self.assertEqual((first.status, first.failsafe_deflated), ("console_unavailable", 0))
        self.assertEqual(second.failsafe_deflated, 1)
        self.assertEqual(fake.patches, [{"amount_mib": 768}])
        self.assertIn("fail-safe: Console unreachable, deflated vm-0001", "\n".join(logs.output))

    def test_respects_the_host_reserve(self):
        write_proc(self.proc, available_kib=1100 * 1024)  # 76 MiB above the 1024 MiB reserve
        fake = self.start_vm("vm-0001", self.STARVING)
        now = [0.0]
        agent = self.make_agent([self.vm("vm-0001")], console_url=closed_port_url(), clock=lambda: now[0])
        now[0] = 3600.0
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            report = agent.run_once()
        self.assertEqual(report.failsafe_deflated, 0)
        self.assertEqual(fake.patches, [])
        self.assertIn("host has only 76 MiB to spare", "\n".join(logs.output))

    def test_never_acts_while_the_console_answers(self):
        fake = self.start_vm("vm-0001", self.STARVING)
        now = [0.0]
        agent = self.make_agent([self.vm("vm-0001")], clock=lambda: now[0])
        with self.assertLogs(LOGGER, level="INFO"):
            for _ in range(3):
                now[0] += 600
                agent.run_once()
        self.assertEqual(fake.patches, [])

    def test_can_be_disabled(self):
        fake = self.start_vm("vm-0001", self.STARVING)
        now = [0.0]
        agent = self.make_agent(
            [self.vm("vm-0001")], console_url=closed_port_url(), clock=lambda: now[0], failsafe={"enabled": False}
        )
        now[0] = 3600.0
        with self.assertLogs(LOGGER, level="WARNING"):
            report = agent.run_once()
        self.assertEqual(report.failsafe_deflated, 0)
        self.assertEqual(fake.patches, [])


# --------------------------------------------------------------------------
# Stopping safely: the deflate on exit and signal handling
# --------------------------------------------------------------------------


class FakeBalloonClient:
    """Stands in for the fleet during the deflate on exit and records every call.

    `failing` maps a vm_id to the exception its call raises. Each call moves
    the one-item list `clock` on by `seconds_per_call`, to imitate a slow VM.
    """

    def __init__(self, failing=None, clock=None, seconds_per_call=0.0):
        self.calls = []
        self.failing = dict(failing or {})
        self.clock = clock
        self.seconds_per_call = seconds_per_call

    def set_balloon(self, vm, amount_mib):
        self.calls.append((vm["vm_id"], amount_mib))
        if self.clock is not None:
            self.clock[0] += self.seconds_per_call
        if vm["vm_id"] in self.failing:
            raise self.failing[vm["vm_id"]]


EXIT_VMS = [{"vm_id": f"vm-000{i}", "api_socket": f"/run/fc/vm-000{i}.sock"} for i in range(1, 5)]


class ExitDeflateTests(unittest.TestCase):
    def test_every_vm_given_is_deflated_to_zero_and_logged(self):
        client = FakeBalloonClient()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            deflated, failed = ma.deflate_balloons_on_exit(EXIT_VMS[:3], client)
        self.assertEqual(client.calls, [("vm-0001", 0), ("vm-0002", 0), ("vm-0003", 0)])
        self.assertEqual((deflated, failed), (["vm-0001", "vm-0002", "vm-0003"], []))
        output = "\n".join(logs.output)
        for vm_id in deflated:
            self.assertIn(f"{vm_id}: balloon deflated to 0 MiB on exit", output)
        self.assertIn("exit: all 3 balloons deflated", output)

    def test_a_failing_vm_does_not_stop_the_others(self):
        client = FakeBalloonClient(
            failing={
                "vm-0002": ConnectionRefusedError(61, "Connection refused", "/run/fc/vm-0002.sock"),
                "vm-0003": RuntimeError("something nobody expected"),
            }
        )
        with self.assertLogs(LOGGER, level="INFO") as logs:
            deflated, failed = ma.deflate_balloons_on_exit(EXIT_VMS, client)
        self.assertEqual([vm_id for vm_id, _ in client.calls], ["vm-0001", "vm-0002", "vm-0003", "vm-0004"])
        self.assertTrue(all(amount == 0 for _, amount in client.calls))
        self.assertEqual((deflated, failed), (["vm-0001", "vm-0004"], ["vm-0002", "vm-0003"]))
        output = "\n".join(logs.output)
        self.assertIn("vm-0002: could not deflate the balloon on exit: nothing is listening", output)
        self.assertIn("vm-0003: could not deflate the balloon on exit: something nobody expected", output)
        self.assertIn("2 of 4 balloons were not deflated and stay at their last size: vm-0002, vm-0003", output)

    def test_dry_run_deflates_nothing(self):
        client = FakeBalloonClient()
        self.assertEqual(ma.deflate_balloons_on_exit(EXIT_VMS, client, dry_run=True), ([], []))
        self.assertEqual(ma.deflate_balloons_on_exit([], client), ([], []))
        self.assertEqual(client.calls, [])

    def test_vms_not_reached_before_the_deadline_are_left_and_named(self):
        now = [0.0]
        client = FakeBalloonClient(clock=now, seconds_per_call=15.0)
        with self.assertLogs(LOGGER, level="INFO") as logs:
            deflated, failed = ma.deflate_balloons_on_exit(
                EXIT_VMS, client, deadline_seconds=20.0, clock=lambda: now[0]
            )
        # Calls start at 0 s and 15 s; by 30 s the deadline has passed.
        self.assertEqual(client.calls, [("vm-0001", 0), ("vm-0002", 0)])
        self.assertEqual((deflated, failed), (["vm-0001", "vm-0002"], ["vm-0003", "vm-0004"]))
        self.assertIn("not reached: vm-0003, vm-0004", "\n".join(logs.output))


class ExitDeflateLiveTests(LiveModeBase):
    """The agent's record of what it moved, against fake Firecracker APIs on real Unix sockets."""

    def test_a_hold_does_not_stop_a_balloon_that_is_still_inflating(self):
        # The balloon is on its way from 300 to 800 MiB. The Console holds: it sends back the
        # limit it was shown (allocated minus actual). The agent must not PATCH it to 300.
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500, target_mib=800, actual_mib=300))
        self.console.limits = {"vm-0001": 4096 - 300}
        agent = self.make_agent([self.vm("vm-0001")])
        with self.assertLogs(LOGGER, level="INFO"):
            report = agent.run_once()
        self.assertEqual((report.changed, report.unchanged), (0, 1))
        self.assertEqual(fake.patches, [])

    def test_only_the_vms_the_agent_moved_are_deflated(self):
        moved = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        never_targeted = self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        already_there = self.start_vm("vm-0003", fc_stats(3584, 3000, 2500, target_mib=512, actual_mib=512))
        self.console.limits = {"vm-0001": 3072, "vm-0003": 3584}  # vm-0003 is already at that limit
        agent = self.make_agent([self.vm("vm-0001"), self.vm("vm-0002"), self.vm("vm-0003")])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            report = agent.run_once()
            self.assertEqual((report.changed, report.unchanged), (1, 1))
            self.assertEqual([vm["vm_id"] for vm in agent.moved_vms()], ["vm-0001"])
            deflated, failed = agent.deflate_on_exit()
        self.assertEqual((deflated, failed), (["vm-0001"], []))
        self.assertEqual(moved.patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertEqual(never_targeted.patches, [])
        self.assertEqual(already_there.patches, [])
        self.assertIn("vm-0001: balloon deflated to 0 MiB on exit", "\n".join(logs.output))

    def test_a_vm_whose_api_went_away_does_not_stop_the_others(self):
        fakes = {vm_id: self.start_vm(vm_id, fc_stats(4096, 3000, 2500)) for vm_id in ("vm-0001", "vm-0002", "vm-0003")}
        self.console.limits = {vm_id: 3072 for vm_id in fakes}
        agent = self.make_agent([self.vm(vm_id) for vm_id in fakes])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            agent.run_once()
            fakes["vm-0002"].close()  # the VM's API stops answering before the agent exits
            deflated, failed = agent.deflate_on_exit()
        self.assertEqual((deflated, failed), (["vm-0001", "vm-0003"], ["vm-0002"]))
        self.assertEqual(fakes["vm-0001"].patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertEqual(fakes["vm-0003"].patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertIn("vm-0002: could not deflate the balloon on exit", "\n".join(logs.output))

    def test_a_vm_that_does_not_answer_cannot_hold_up_the_exit(self):
        hung_path = os.path.join(self.tmp, "hung.sock")
        hung = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.addCleanup(hung.close)
        hung.bind(hung_path)
        hung.listen(8)  # takes connections into its backlog and never answers
        good = self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        vms = [self.vm("vm-0001", api_socket=hung_path), self.vm("vm-0002")]
        client = ma.FirecrackerFleet(proc_root=self.proc, socket_timeout=0.2)
        started = time.monotonic()
        with self.assertLogs(LOGGER, level="INFO") as logs:
            deflated, failed = ma.deflate_balloons_on_exit(vms, client)
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual((deflated, failed), (["vm-0002"], ["vm-0001"]))
        self.assertEqual(good.patches, [{"amount_mib": 0}])
        self.assertIn("vm-0001: could not deflate the balloon on exit: timed out", "\n".join(logs.output))

    def test_dry_run_moves_nothing_and_deflates_nothing(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        agent = self.make_agent([self.vm("vm-0001")], dry_run=True)
        client = FakeBalloonClient()
        with self.assertLogs(LOGGER, level="INFO"):
            self.assertEqual(agent.run_once().changed, 1)  # would change
        self.assertEqual(agent.moved_vms(), [])
        self.assertEqual(agent.deflate_on_exit(client), ([], []))
        self.assertEqual(client.calls, [])
        self.assertEqual(fake.patches, [])

    def test_a_balloon_the_failsafe_moved_is_deflated_too(self):
        starving = fc_stats(3072, available_mib=64, free_mib=32, target_mib=1024, actual_mib=1024)
        fake = self.start_vm("vm-0001", starving)
        now = [0.0]
        agent = self.make_agent([self.vm("vm-0001")], console_url=closed_port_url(), clock=lambda: now[0])
        now[0] = 3600.0
        with self.assertLogs(LOGGER, level="INFO"):
            self.assertEqual(agent.run_once().failsafe_deflated, 1)
            agent.deflate_on_exit()
        self.assertEqual(fake.patches, [{"amount_mib": 768}, {"amount_mib": 0}])


class FakeStoppable:
    """The part of Agent that StopSignals uses. Records which thread called stop()."""

    def __init__(self):
        self.stop_event = threading.Event()
        self.stopped_from = None

    def stop(self):
        self.stopped_from = threading.current_thread()
        self.stop_event.set()


def stop_signal_numbers():
    """The signals the agent should handle on this platform."""
    return [signal.SIGINT, signal.SIGTERM] + ([signal.SIGHUP] if hasattr(signal, "SIGHUP") else [])


class StopSignalsTests(unittest.TestCase):
    def test_first_signal_stops_after_the_current_interval(self):
        agent = FakeStoppable()
        signals = ma.StopSignals(agent)
        signals.interruptible = True
        with self.assertLogs(LOGGER, level="INFO") as logs:
            signals.handle(signal.SIGTERM)
        self.assertTrue(signals.stop_requested)
        self.assertTrue(agent.stop_event.wait(5))  # set from a helper thread, so wait for it
        self.assertIsNot(agent.stopped_from, threading.current_thread())
        self.assertIn("received SIGTERM, stopping after the current interval", "\n".join(logs.output))

    def test_the_handler_never_takes_the_stop_events_lock(self):
        # Event.wait holds the Event's lock while it checks the flag. A signal
        # landing there must not try to take that lock again on the same thread.
        agent = FakeStoppable()
        lock = getattr(agent.stop_event, "_cond", None)
        if lock is None:
            self.skipTest("this Python's threading.Event has no _cond to hold")
        signals = ma.StopSignals(agent)
        returned = threading.Event()

        def signal_lands_inside_event_wait():
            with lock:
                signals.handle(signal.SIGTERM)
                returned.set()

        with self.assertLogs(LOGGER, level="INFO"):
            worker = threading.Thread(target=signal_lands_inside_event_wait, daemon=True)
            worker.start()
            worker.join(5)
            self.assertTrue(returned.is_set(), "the signal handler blocked on the stop Event's lock")
            self.assertTrue(agent.stop_event.wait(5))  # set once the lock was released
        self.assertIsNot(agent.stopped_from, worker)

    def test_second_signal_interrupts_the_interval_only_once(self):
        agent = FakeStoppable()
        signals = ma.StopSignals(agent)
        signals.interruptible = True
        with self.assertLogs(LOGGER, level="INFO"):
            signals.handle(signal.SIGINT)
            with self.assertRaises(KeyboardInterrupt):
                signals.handle(signal.SIGINT)
            signals.handle(signal.SIGINT)  # a third one must not cut the clean-up short
        self.assertFalse(signals.interruptible)

    def test_signals_during_the_deflate_are_only_logged(self):
        agent = FakeStoppable()
        signals = ma.StopSignals(agent)
        signals.interruptible = True
        agent.stop()
        signals.exiting = True
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            signals.handle(signal.SIGTERM)
            signals.handle(signal.SIGINT)
        self.assertEqual(len(logs.output), 2)
        self.assertIn("while deflating balloons", logs.output[0])

    def test_install_handles_sigint_sigterm_and_sighup_and_restore_puts_them_back(self):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers can only be installed from the main thread")
        numbers = stop_signal_numbers()
        self.assertEqual(set(ma.StopSignals.SIGNALS), set(numbers))
        before = [signal.getsignal(signum) for signum in numbers]
        signals = ma.StopSignals(FakeStoppable()).install()
        try:
            for signum in numbers:
                self.assertEqual(signal.getsignal(signum), signals.handle, signum)
        finally:
            signals.restore()
        self.assertEqual([signal.getsignal(signum) for signum in numbers], before)

    def test_sighup_ignored_under_nohup_stays_ignored(self):
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("no SIGHUP on this platform")
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers can only be installed from the main thread")
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            signals = ma.StopSignals(FakeStoppable()).install()
            try:
                self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
            finally:
                signals.restore()
            self.assertEqual(signal.getsignal(signal.SIGHUP), signal.SIG_IGN)
        finally:
            signal.signal(signal.SIGHUP, previous)


class MainExitTests(LiveModeBase):
    """main() in live mode: what happens to the balloons when the agent exits."""

    def write_config(self, vms):
        path = os.path.join(self.tmp, "agent.json")
        raw = {
            "console_url": self.console.url,
            "host_name": "fc-test",
            "interval_seconds": 1,
            "proc_root": self.proc,
            "vms": vms,
        }
        with open(path, "w") as handle:
            json.dump(raw, handle)
        return path

    def main(self, *flags):
        path = self.write_config([self.vm("vm-0001"), self.vm("vm-0002")])
        with self.assertLogs(LOGGER, level="INFO") as logs:
            code = ma.main(["--config", path, *flags], environ={ma.API_KEY_ENV: KEY})
        return code, "\n".join(logs.output)

    def test_once_deflates_its_step_on_exit(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        untouched = self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        code, output = self.main("--once")
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertEqual(untouched.patches, [])
        self.assertIn("vm-0001: balloon deflated to 0 MiB on exit", output)

    def test_keep_balloons_on_exit_leaves_them_where_they_are(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        code, output = self.main("--once", "--keep-balloons-on-exit")
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}])
        self.assertIn("--keep-balloons-on-exit: leaving 1 balloon at the size last set: vm-0001", output)

    def test_dry_run_never_patches_even_on_exit(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        code, output = self.main("--once", "--dry-run")
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(fake.patches, [])
        self.assertNotIn("on exit", output)

    def test_once_with_no_vm_read_posts_nothing_and_returns_1(self):
        code, output = self.main("--once")  # no fake VM is listening
        self.assertEqual(code, ma.EXIT_ITERATION_FAILED)
        self.assertEqual(self.console.requests, [])
        self.assertIn("nothing to post", output)

    def stop_with_signal_during_first_interval(self, signum):
        """Run the loop, send `signum` during its first interval, and check the clean stop."""
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers can only be installed from the main thread")
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        untouched = self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        answer = self.console.default_responder

        def responder(payload):
            if len(self.console.requests) == 1:  # the stop arrives during the first interval
                os.kill(os.getpid(), signum)
            return answer(payload)

        self.console.responder = responder
        numbers = stop_signal_numbers()
        before = [signal.getsignal(n) for n in numbers]
        code, output = self.main()
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(len(self.console.requests), 1)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertEqual(untouched.patches, [])
        self.assertEqual([signal.getsignal(n) for n in numbers], before)
        self.assertIn(f"received {signal.Signals(signum).name}, stopping after the current interval", output)
        self.assertIn("vm-0001: balloon deflated to 0 MiB on exit", output)

    def test_sigterm_stops_the_loop_then_deflates_what_it_moved(self):
        self.stop_with_signal_during_first_interval(signal.SIGTERM)

    def test_sighup_stops_the_loop_then_deflates_what_it_moved(self):
        # The terminal or SSH session running the agent went away.
        if not hasattr(signal, "SIGHUP"):
            self.skipTest("this platform has no SIGHUP")
        self.stop_with_signal_during_first_interval(signal.SIGHUP)

    def test_a_failed_deflate_on_exit_makes_the_exit_code_1(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        fake.patch_error_after = 1  # the inflate works, the deflate on exit does not
        self.console.limits = {"vm-0001": 3072}
        code, output = self.main("--once")
        self.assertEqual(code, ma.EXIT_ITERATION_FAILED)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertIn("vm-0001: could not deflate the balloon on exit", output)
        self.assertIn("exiting with code 1 because 1 balloon could not be deflated", output)

    def test_kept_balloons_are_not_a_failed_deflate(self):
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        fake.patch_error_after = 1
        self.console.limits = {"vm-0001": 3072}
        code, output = self.main("--once", "--keep-balloons-on-exit")
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}])
        self.assertNotIn("exiting with code", output)

    def test_second_sigint_cuts_a_hung_interval_short_and_still_deflates(self):
        if threading.current_thread() is not threading.main_thread():
            self.skipTest("signal handlers can only be installed from the main thread")
        fake = self.start_vm("vm-0001", fc_stats(4096, 3000, 2500))
        self.start_vm("vm-0002", fc_stats(4096, 3000, 2500))
        self.console.limits = {"vm-0001": 3072}
        answer = self.console.default_responder
        release = threading.Event()
        self.addCleanup(release.set)
        self.console.server.handle_error = lambda request, client_address: None  # the agent hangs up on purpose
        main_thread = threading.main_thread().ident

        def responder(payload):
            if len(self.console.requests) == 2:  # the second interval's Console request hangs
                signal.pthread_kill(main_thread, signal.SIGINT)
                time.sleep(0.2)
                signal.pthread_kill(main_thread, signal.SIGINT)
                release.wait(10)
            return answer(payload)

        self.console.responder = responder
        started = time.monotonic()
        code, output = self.main()
        self.assertLess(time.monotonic() - started, 5.0)
        self.assertEqual(code, ma.EXIT_OK)
        self.assertEqual(fake.patches, [{"amount_mib": 1024}, {"amount_mib": 0}])
        self.assertIn("received SIGINT again, interrupting the current interval", output)
        self.assertIn("vm-0001: balloon deflated to 0 MiB on exit", output)

    def test_help_and_docstring_document_keep_balloons_on_exit(self):
        help_text = " ".join(ma.build_arg_parser().format_help().split())
        self.assertIn("--keep-balloons-on-exit", help_text)
        self.assertIn("back to 0 MiB", help_text)
        self.assertIn("SIGHUP", help_text)
        self.assertIn("exits with code 1", help_text)
        self.assertIn("--keep-balloons-on-exit", ma.__doc__)
        self.assertIn("SIGHUP", ma.__doc__)


# --------------------------------------------------------------------------
# Configuration and the command line
# --------------------------------------------------------------------------


class ConfigTests(unittest.TestCase):
    def raw(self, **extra):
        raw = {
            "console_url": "https://memoryos.example.com/",
            "host_name": "fc-a1",
            "vms": [{"vm_id": "vm-0001", "api_socket": "/run/fc.sock", "allocated_mib": 4096, "workload": "web"}],
        }
        raw.update(extra)
        return raw

    def test_example_config_is_valid(self):
        path = AGENT_DIR / "example-config.json"
        config = ma.load_config(str(path))
        self.assertEqual(config["host_name"], "fc-a1")
        self.assertEqual(config["interval_seconds"], 10.0)
        self.assertTrue(all(vm["workload"] in ma.WORKLOAD_FAMILIES for vm in config["vms"]))
        self.assertEqual(ma.load_config(str(path), simulate=True)["vms"], config["vms"])

    def test_defaults_are_filled_in(self):
        config = ma.validate_config(self.raw())
        self.assertEqual(config["console_url"], "https://memoryos.example.com")
        self.assertEqual(config["vms"][0]["min_limit_mib"], 256)
        self.assertIsNone(config["vms"][0]["deflate_on_oom"])
        self.assertEqual(config["failsafe"], ma.DEFAULT_FAILSAFE)
        tiny = self.raw(vms=[{"vm_id": "t", "api_socket": "/s", "allocated_mib": 128, "workload": "idle"}])
        self.assertEqual(ma.validate_config(tiny)["vms"][0]["min_limit_mib"], 128)

    def test_invalid_configs_are_rejected(self):
        vm = {"vm_id": "vm-0001", "api_socket": "/s", "allocated_mib": 4096, "workload": "web"}
        bad = [
            self.raw(console_url=None),
            self.raw(console_url="ftp://example.com"),
            self.raw(console_url="https://user:pw@example.com"),
            self.raw(console_url="http://memoryos.example.com"),
            self.raw(host_name="bad host\nname"),
            self.raw(interval_seconds=0),
            self.raw(vms=[]),
            self.raw(vms=[vm, dict(vm)]),
            self.raw(vms=[dict(vm, allocated_mib=0)]),
            self.raw(vms=[dict(vm, allocated_mib="4096")]),
            self.raw(vms=[dict(vm, min_limit_mib=5000)]),
            self.raw(vms=[dict(vm, deflate_on_oom="yes")]),
            self.raw(vms=[{k: v for k, v in vm.items() if k != "api_socket"}]),
            self.raw(failsafe={"enabled": "no"}),
            ["not", "an", "object"],
        ]
        for raw in bad:
            with self.assertRaises(ma.ConfigError, msg=repr(raw)):
                ma.validate_config(raw)

    def test_plain_http_is_allowed_only_locally_or_when_opted_in(self):
        self.assertEqual(ma.validate_config(self.raw(console_url="http://127.0.0.1:8000"))["console_url"], "http://127.0.0.1:8000")
        ma.validate_config(self.raw(console_url="http://localhost:8000"))
        ma.validate_config(self.raw(console_url="http://[::1]:8000"))
        ma.validate_config(self.raw(console_url="http://10.0.0.5:8000", allow_insecure_http=True))

    def test_unknown_workload_is_a_warning(self):
        raw = self.raw(vms=[{"vm_id": "v", "api_socket": "/s", "allocated_mib": 1024, "workload": "gpu_training"}])
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            ma.validate_config(raw)
        self.assertIn("gpu_training", "\n".join(logs.output))

    def test_key_in_config_file_is_ignored(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        path = os.path.join(tmp, "agent.json")
        with open(path, "w") as handle:
            json.dump(self.raw(api_key=KEY), handle)
        with self.assertLogs(LOGGER, level="WARNING") as logs:
            code = ma.main(["--config", path, "--once"], environ={})
        self.assertEqual(code, ma.EXIT_CONFIG)
        output = "\n".join(logs.output)
        self.assertIn("is ignored", output)
        self.assertIn(f"{ma.API_KEY_ENV} is not set", output)
        self.assertNotIn(KEY, output)

    def test_main_rejects_missing_or_bad_config_and_keys(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp, True)
        broken = os.path.join(tmp, "broken.json")
        with open(broken, "w") as handle:
            handle.write("{not json")
        good = str(AGENT_DIR / "example-config.json")
        cases = [
            (["--config", os.path.join(tmp, "missing.json")], {ma.API_KEY_ENV: KEY}),
            (["--config", broken], {ma.API_KEY_ENV: KEY}),
            (["--config", good], {}),
            (["--config", good], {ma.API_KEY_ENV: "mos_has a space"}),
        ]
        for argv, env in cases:
            with self.assertLogs(LOGGER, level="ERROR"):
                self.assertEqual(ma.main(argv + ["--once"], environ=env), ma.EXIT_CONFIG, argv)


# --------------------------------------------------------------------------
# The agent really is standalone
# --------------------------------------------------------------------------


class StandaloneTests(unittest.TestCase):
    STDLIB_ALLOWED = {
        "__future__", "argparse", "collections", "dataclasses", "datetime", "email", "http", "ipaddress",
        "json", "logging", "math", "os", "random", "re", "signal", "socket", "ssl", "threading", "time", "urllib",
    }

    # The container backend sits next to the agent and is imported only for "backend": "containers".
    SIBLINGS = {"memoryos_agent", "memoryos_containers"}

    def imports(self, name):
        tree = ast.parse((AGENT_DIR / name).read_text())
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                imported.add(node.module.split(".")[0])
        return imported

    def test_imports_only_the_standard_library(self):
        self.assertLessEqual(self.imports("memoryos_agent.py"), self.STDLIB_ALLOWED | {"sys"} | self.SIBLINGS)

    def test_container_backend_imports_only_the_standard_library(self):
        allowed = self.STDLIB_ALLOWED | {"select", "subprocess", "sys"} | self.SIBLINGS
        self.assertLessEqual(self.imports("memoryos_containers.py"), allowed)

    def test_container_helper_runs_without_site_packages(self):
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(AGENT_DIR / "memoryos_containers.py"), "--help"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("serve", result.stdout)

    def test_runs_as_a_script_without_site_packages(self):
        result = subprocess.run(
            [sys.executable, "-I", "-S", str(AGENT_DIR / "memoryos_agent.py"), "--version"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(ma.AGENT_VERSION, result.stdout)

    def test_workload_families_match_the_engine_catalog(self):
        try:
            sys.path.insert(0, str(REPO_ROOT))
            from engine.catalog import WORKLOAD_FAMILIES
        except ImportError:
            self.skipTest("engine package not importable from here")
        finally:
            sys.path.remove(str(REPO_ROOT))
        self.assertEqual(set(ma.WORKLOAD_FAMILIES), set(WORKLOAD_FAMILIES))


if __name__ == "__main__":
    unittest.main()
