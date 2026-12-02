"""Scale fixes: SQLite options for concurrent agents, and a fleet summary whose cost does not grow with the fleet."""

import sqlite3
import tempfile
import threading
import time
from pathlib import Path

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

from fleet.api import FLEET_SUMMARY_TOP_HOSTS, MAX_POINTS
from fleet.models import Host, HostSample

from .helpers import make_user

ROW_KEYS = {"minute", "host", "reclaimed_gib", "used_gib", "committed_gib"}


class SqliteOptionsTests(TestCase):
    """WAL, busy_timeout and IMMEDIATE transactions, so concurrent agent reports wait instead of failing."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.params = {**connection.get_connection_params(), "database": str(Path(self.tmp.name) / "options.sqlite3")}

    def _connect(self):
        conn = connection.get_new_connection(self.params)  # runs the configured init_command
        conn.isolation_level = None  # statements below control the transactions themselves
        self.addCleanup(conn.close)
        return conn

    def test_options_are_configured(self):
        options = settings.DATABASES["default"]["OPTIONS"]
        self.assertEqual(options["transaction_mode"], "IMMEDIATE")
        init = options["init_command"].replace(" ", "").lower()
        self.assertIn("journal_mode=wal", init)
        self.assertIn("busy_timeout=", init)
        self.assertIn("synchronous=normal", init)

    def test_open_connection_uses_them(self):
        self.assertEqual(connection.transaction_mode, "IMMEDIATE")
        with connection.cursor() as cursor:
            cursor.execute("PRAGMA busy_timeout")
            self.assertGreaterEqual(cursor.fetchone()[0], 5000)

    def test_file_database_is_in_wal_mode(self):
        conn = self._connect()
        self.assertEqual(conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(conn.execute("PRAGMA synchronous").fetchone()[0], 1)  # NORMAL

    def _read_then_write_while_other_writes(self, begin):
        """Writer A holds the lock; B starts with `begin`, reads, then writes. Returns B's error or None."""
        a, b = self._connect(), self._connect()
        a.execute("CREATE TABLE t (n INTEGER)")
        errors = []
        b_started = threading.Event()

        def report_b():
            try:
                b.execute(begin)
                b.execute("SELECT count(*) FROM t").fetchone()
                b_started.set()
                time.sleep(0.2)  # A commits in the meantime when B did not wait at BEGIN
                b.execute("INSERT INTO t VALUES (2)")
                b.execute("COMMIT")
            except sqlite3.OperationalError as exc:
                errors.append(exc)
                b_started.set()
                if b.in_transaction:
                    b.execute("ROLLBACK")

        a.execute("BEGIN IMMEDIATE")
        a.execute("INSERT INTO t VALUES (1)")
        worker = threading.Thread(target=report_b)
        worker.start()
        b_started.wait(0.3)  # B is blocked at BEGIN IMMEDIATE, or has read under BEGIN DEFERRED
        a.execute("COMMIT")
        worker.join(10)
        self.assertFalse(worker.is_alive())
        return errors[0] if errors else None, a.execute("SELECT count(*) FROM t").fetchone()[0]

    def test_configured_mode_makes_second_writer_wait(self):
        mode = settings.DATABASES["default"]["OPTIONS"]["transaction_mode"]
        error, rows = self._read_then_write_while_other_writes(f"BEGIN {mode}")
        self.assertIsNone(error)
        self.assertEqual(rows, 2)

    def test_deferred_mode_is_what_failed(self):
        # The failure the settings prevent: a transaction that read first cannot write after
        # another writer committed, and SQLite refuses at once, whatever the busy timeout.
        error, rows = self._read_then_write_while_other_writes("BEGIN DEFERRED")
        self.assertIsNotNone(error)
        self.assertIn("locked", str(error))
        self.assertEqual(rows, 1)


class FleetSummaryScaleTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user, self.ws = make_user("summary-owner")
        self.client.force_login(self.user)
        self.url = reverse("fleet_api:fleet_summary")

    def _host(self, name, ticks, reclaimed=1024, source=Host.Source.SIMULATED, workspace=None, start=0):
        host = Host.objects.create(
            workspace=workspace or self.ws, name=name, total_memory_mib=65536, source=source,
            sim_tick=start + ticks, controller_state={"big": "x" * 1000},
        )
        HostSample.objects.bulk_create(
            [
                HostSample(host=host, tick=tick, used_mib=2048 + tick % 7, committed_mib=4096, reclaimed_mib=reclaimed)
                for tick in range(start, start + ticks)
            ]
        )
        return host

    def _get(self, **params):
        response = self.client.get(self.url, params)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def _query_count(self):
        with CaptureQueriesContext(connection) as ctx:
            self._get()
        return len(ctx.captured_queries), ctx.captured_queries

    def test_query_count_does_not_grow_with_hosts(self):
        for i in range(3):
            self._host(f"h{i:02d}", 30, reclaimed=100 * (i + 1))
        self._get()  # the first request also stores the current workspace in the session
        small, _ = self._query_count()
        for i in range(3, 15):
            self._host(f"h{i:02d}", 30, reclaimed=100 * (i + 1))
        large, queries = self._query_count()
        self.assertEqual(small, large)
        self.assertFalse([q["sql"] for q in queries if "controller_state" in q["sql"]])

    def test_rows_keep_the_dashboard_shape_and_stack_to_the_totals(self):
        for i in range(7):
            self._host(f"h{i}", 40, reclaimed=512 * (i + 1))
        data = self._get()
        self.assertTrue(data["rows"])
        for row in data["rows"]:
            self.assertEqual(set(row), ROW_KEYS)
        self.assertEqual(len(data["totals"]), 40)
        stacked = {}
        for row in data["rows"]:
            stacked[row["minute"]] = stacked.get(row["minute"], 0.0) + row["reclaimed_gib"]
        for total in data["totals"]:
            self.assertEqual(total["hosts"], 7)
            self.assertAlmostEqual(stacked[total["minute"]], total["reclaimed_gib"], places=2)
        self.assertAlmostEqual(data["totals"][0]["reclaimed_gib"], 512 * 28 / 1024, places=3)

    def test_top_hosts_are_named_and_the_rest_are_folded(self):
        for i in range(7):
            self._host(f"h{i}", 10, reclaimed=100 * (i + 1))
        data = self._get()
        meta = data["meta"]
        self.assertEqual(meta["top_hosts"], ["h6", "h5", "h4", "h3"][:FLEET_SUMMARY_TOP_HOSTS])
        self.assertEqual(meta["other_hosts"], 7 - FLEET_SUMMARY_TOP_HOSTS)
        self.assertEqual(meta["other_label"], f"{7 - FLEET_SUMMARY_TOP_HOSTS} other hosts")
        names = {row["host"] for row in data["rows"]}
        self.assertEqual(names, set(meta["top_hosts"]) | {meta["other_label"]})
        self.assertEqual(len(data["rows"]), 10 * (FLEET_SUMMARY_TOP_HOSTS + 1))

    def test_small_fleet_shows_every_host(self):
        for i in range(FLEET_SUMMARY_TOP_HOSTS + 1):
            self._host(f"h{i}", 10)
        data = self._get()
        self.assertIsNone(data["meta"]["other_label"])
        self.assertEqual(len({row["host"] for row in data["rows"]}), FLEET_SUMMARY_TOP_HOSTS + 1)

    def test_top_parameter(self):
        for i in range(6):
            self._host(f"h{i}", 5, reclaimed=10 * (i + 1))
        self.assertEqual(self._get(top=2)["meta"]["top_hosts"], ["h5", "h4"])
        self.assertEqual(self._get(top=2)["meta"]["other_label"], "4 other hosts")
        self.assertEqual(len(self._get(top="abc")["meta"]["top_hosts"]), FLEET_SUMMARY_TOP_HOSTS)
        self.assertEqual(len(self._get(top=999)["meta"]["top_hosts"]), 6)
        self.assertEqual(self._get(top=0)["meta"]["top_hosts"], [])
        self.assertEqual({row["host"] for row in self._get(top=0)["rows"]}, {"6 other hosts"})

    def test_window_is_each_hosts_last_ticks(self):
        self._host("long", 1000)
        data = self._get()
        self.assertEqual(data["meta"]["window_ticks"], 720)
        self.assertEqual(len(data["totals"]), 720)
        self.assertEqual(data["totals"][0]["tick"], 280)
        self.assertEqual(len(self._get(last=60)["totals"]), 60)

    def test_offset_hosts_are_downsampled_to_the_point_cap(self):
        self._host("early", 720)
        self._host("late", 720, start=1280)
        data = self._get()
        self.assertEqual(data["meta"]["stride"], 2)
        self.assertLessEqual(len(data["totals"]), MAX_POINTS)
        kept = {t["minute"] for t in data["totals"]}
        self.assertTrue({row["minute"] for row in data["rows"]} <= kept)

    def test_other_workspaces_and_agent_flag(self):
        _u, other = make_user("summary-other")
        self._host("theirs", 10, workspace=other, reclaimed=99999)
        self._host("mine", 10)
        data = self._get()
        self.assertEqual({row["host"] for row in data["rows"]}, {"mine"})
        self.assertTrue(data["meta"]["simulated"])
        self._host("real", 10, source=Host.Source.AGENT)
        meta = self._get()["meta"]
        self.assertFalse(meta["simulated"])
        self.assertEqual(meta["agent_hosts"], 1)
        self.assertEqual(meta["hosts"], 2)

    def test_empty_workspace(self):
        data = self._get()
        self.assertEqual(data["rows"], [])
        self.assertEqual(data["totals"], [])
        self.assertEqual(data["meta"]["hosts"], 0)
