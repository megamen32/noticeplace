"""Combined runtime health distinguishes durable store, busy lock and attention."""
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import ThreadingHTTPServer
from unittest.mock import patch

from deploy.container.runtime_healthcheck import ready
from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler
from test_runtime_container import request, running

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".tmp"
TOKEN = {"fixture": {"project": "qa"}}


class CombinedReadinessTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "fixture.sqlite3"
        center = NotificationCenter(self.db, TOKEN)
        center._connection.close()

    def _center(self):
        center = NotificationCenter(self.db, TOKEN, require_existing_store=True)
        self.addCleanup(center._connection.close)
        return center

    def _health_request(self, center):
        server = ThreadingHTTPServer(("127.0.0.1", 0),
                                     build_handler(center, "fixture-health", "fixture-mcp"))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            return request(server.server_port, "/health", "fixture-health")
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_combined_health_probes_committed_store_during_writer_lock(self):
        center = self._center()
        with center._lock:
            before = time.monotonic()
            status, health = self._health_request(center)
            elapsed = time.monotonic() - before
        self.assertEqual(200, status, health)
        self.assertTrue(health["storage_ready"])
        self.assertTrue(health["service_ready"])
        self.assertTrue(health["writer_lock_busy"])
        self.assertEqual("sqlite_readonly", health["storage_probe"])
        self.assertEqual(hashlib.sha256(str(self.db).encode()).hexdigest(),
                         health["active_store"]["path_sha256"])
        self.assertLess(elapsed, 1.5)

    def test_runtime_rejects_replacement_between_connect_and_schema_probe(self):
        replacement = self.db.with_name("replacement-at-open.sqlite3")
        other = NotificationCenter(replacement, TOKEN)
        other._connection.close()
        real_connect = sqlite3.connect
        opened = []

        def connect_and_replace(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            opened.append(connection)
            self.addCleanup(connection.close)
            # Force the original file open before exchanging the path.
            connection.execute("SELECT name FROM sqlite_master").fetchall()
            os.replace(replacement, self.db)
            return connection

        with patch("notification_center.core.sqlite3.connect", side_effect=connect_and_replace):
            with self.assertRaisesRegex(ValueError, "SQLite store identity changed"):
                NotificationCenter(self.db, TOKEN, require_existing_store=True, bootstrap_store=False)
        self.assertEqual(1, len(opened))
        with self.assertRaises(sqlite3.ProgrammingError):
            opened[0].execute("SELECT 1")

    def test_replaced_file_and_closed_writer_never_report_healthy(self):
        center = self._center()
        replacement = self.db.with_name("replacement.sqlite3")
        copy = NotificationCenter(replacement, TOKEN)
        copy._connection.close()
        with center._lock:
            os.replace(replacement, self.db)
            status, health = self._health_request(center)
        self.assertEqual(503, status)
        self.assertFalse(health["storage_ready"])
        self.assertIsNone(health["active_store"])
        status, health = self._health_request(center)
        self.assertEqual(503, status)
        self.assertFalse(health["storage_ready"])

    def test_closed_primary_connection_is_not_masked_by_readonly_fallback(self):
        center = self._center()
        center._connection.close()
        with center._lock:
            status, health = self._health_request(center)
        self.assertEqual(503, status)
        self.assertFalse(health["storage_ready"])

    def test_busy_writer_exposes_stale_dispatcher_and_committed_data_only(self):
        center = self._center()
        with center._lock:
            center._connection.execute("BEGIN IMMEDIATE")
            try:
                center._connection.execute(
                    "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,"
                    "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                    ("uncommitted","fixture","fixture.unavailable","pending",1,"sending",1,1,1))
                center._dispatcher_heartbeat = time.time() - 31
                status, health = self._health_request(center)
                self.assertEqual(503, status)
                self.assertTrue(health["storage_ready"])
                self.assertTrue(health["writer_lock_busy"])
                self.assertFalse(health["dispatcher_ready"])
                self.assertFalse(health["service_ready"])
                self.assertEqual(0, health["sending_deliveries"])
                self.assertFalse(ready("combined", status, health))
            finally:
                center._connection.rollback()

    def test_primary_query_error_is_not_hidden_by_readonly_probe(self):
        center = self._center()
        with center._connection:
            center._connection.execute("DROP TABLE deliveries")
        status, health = self._health_request(center)
        self.assertEqual(503, status)
        self.assertFalse(health["storage_ready"])
        self.assertFalse(health["writer_lock_busy"])
        self.assertIsNone(health["active_store"])
        self.assertFalse(ready("combined", status, health))

    def test_real_combined_runtime_reports_attention_but_stays_service_ready(self):
        now = time.time()
        with sqlite3.connect(self.db) as connection:
            connection.execute(
                "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,"
                "state,occurrences,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
                ("fixture-incident","qa","fixture","incident","info","synthetic","","key","open",1,1,1))
            connection.executemany(
                "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,"
                "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
                ((f"fixture-{i}","fixture-incident","fixture.unavailable",f"key-{i}",now,
                  "reconciliation_pending",1,now,now) for i in range(146)))
        with running(self.db, "combined") as listen:
            status, health = request(listen, "/health", "fixture-health")
            self.assertEqual(503, status, health)
            self.assertEqual("degraded", health["status"])
            self.assertTrue(health["storage_ready"])
            self.assertTrue(health["dispatcher_ready"])
            self.assertTrue(health["service_ready"])
            self.assertEqual(146, health["reconciliation_pending_deliveries"])
            self.assertTrue(ready("combined", status, health))
            checker = subprocess.run(
                [sys.executable, "-B", str(ROOT / "deploy/container/runtime_healthcheck.py")],
                env={**os.environ, "NOTIFY_CENTER_PORT": str(listen),
                     "NOTIFY_CENTER_ROLE": "combined", "NOTIFY_CENTER_HEALTH_TOKEN": "fixture-health",
                     "NO_PROXY": "127.0.0.1", "no_proxy": "127.0.0.1"},
                capture_output=True, timeout=5,
            )
            self.assertEqual(0, checker.returncode, checker.stderr)
            for bad in ({"storage_ready":False},{"service_ready":False},{"dispatcher_ready":False},
                        {"reconciliation_pending_deliveries":0,"sending_deliveries":0},
                        {"reconciliation_pending_deliveries":None,"sending_deliveries":None}):
                self.assertFalse(ready("combined", status, {**health, **bad}))
        with sqlite3.connect(self.db) as connection:
            self.assertEqual([("reconciliation_pending",1,146)], connection.execute(
                "SELECT status,attempt,COUNT(*) FROM deliveries GROUP BY status,attempt").fetchall())


if __name__ == "__main__":
    unittest.main()
