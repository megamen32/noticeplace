"""The read-only context view must answer while a writer waits for the write lock.

Detected defect: a writer that cannot obtain the store's write lock spins in
mesh_store._enter_locked while holding that connection's I/O lock and the center
lock, so an authenticated GET /v1/incidents waited behind it until the client's
own timeout. Reads do not need the write lock and must not queue behind it.
Expected 2s / max 30s. A local broker stalls BEGIN IMMEDIATE; no real cluster,
no sender, no external provider.
"""

from __future__ import annotations

import json
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
from pathlib import Path

from notification_center.core import NotificationCenter


class StallingBroker:
    """A stand-in mesh SQL broker over a real SQLite file.

    `stall_writes` answers BEGIN IMMEDIATE with "database is locked", which is
    what the store does while another writer holds the write lock. Reads keep
    answering, exactly as the production store did during the incident.
    """

    def __init__(self, socket_path: Path, database_path: Path) -> None:
        self.socket_path = str(socket_path)
        self.database_path = str(database_path)
        self.stall_writes = False
        self.stalled_begins = 0
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.socket_path)
        self._server.listen(8)
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def close(self) -> None:
        self._server.close()

    def _accept_loop(self) -> None:
        while True:
            try:
                client, _ = self._server.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket) -> None:
        database = sqlite3.connect(self.database_path, isolation_level=None, check_same_thread=False)
        reader = client.makefile("rb")
        try:
            for line in reader:
                if not line.endswith(b"\n"):
                    break
                answer = self._answer(database, json.loads(line))
                client.sendall(json.dumps(answer).encode() + b"\n")
        except (OSError, ValueError):
            pass
        finally:
            reader.close()
            client.close()
            database.close()

    def _answer(self, database: sqlite3.Connection, request: dict) -> dict:
        if request.get("op") == "cluster":
            return {"rowcount": 0, "cluster": [], "leader": ""}
        if request.get("op") == "batch":
            result: dict = {"rowcount": 0, "columns": [], "rows": []}
            for statement in request.get("statements", []):
                result = self._run(database, str(statement.get("sql", "")), list(statement.get("params", [])))
                if result.get("error"):
                    return result
            return result
        return self._run(database, str(request.get("sql", "")), list(request.get("params", [])))

    def _run(self, database: sqlite3.Connection, sql: str, params: list) -> dict:
        if self.stall_writes and sql.lstrip().upper().startswith("BEGIN IMMEDIATE"):
            self.stalled_begins += 1
            return {"error": "database is locked"}
        try:
            cursor = database.execute(sql, params)
        except sqlite3.IntegrityError as error:
            return {"error": str(error), "error_class": "integrity"}
        except sqlite3.Error as error:
            return {"error": str(error), "error_class": "operational"}
        if cursor.description is None:
            return {"columns": [], "rows": [], "rowcount": cursor.rowcount, "lastrowid": cursor.lastrowid}
        return {
            "columns": [item[0] for item in cursor.description],
            "rows": [list(row) for row in cursor.fetchall()],
            "rowcount": cursor.rowcount,
            "lastrowid": cursor.lastrowid,
        }


class ReadStallTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        root = Path(self.tempdir.name)
        self.broker = StallingBroker(root / "sql.sock", root / "store.sqlite3")
        self.center = NotificationCenter(
            "mesh:" + str(root / "sql.sock"),
            {}, default_quiet_hours=[])
        # A consumer credential is authenticated from the database on every call,
        # which is the shape of the two credentials that timed out in production.
        consumer = self.center.create_consumer(
            "security-monitor", "monitor",
            [{"kind": "telegram", "chat_id": 1}, {"kind": "phone", "delay_seconds": 60}],
            max_severity="critical")
        self.token = consumer["intake_token"]
        self.center.create_event(self.token, "key-1", {
            "schema": "notify.event.v1", "project": "security-monitor", "recipient": "me",
            "kind": "incident", "severity": "critical", "title": "Gateway unavailable",
            "body": "three checks failed", "dedup_key": "gateway:100"})

    def tearDown(self) -> None:
        self.broker.stall_writes = False
        self.writer.join(timeout=10)
        self.center._connection.close()
        read_connection = getattr(self.center, "_read_connection", None)
        if read_connection is not None and read_connection is not self.center._connection:
            read_connection.close()
        self.broker.close()
        self.tempdir.cleanup()

    def _stall_a_writer(self) -> None:
        """Hold the center lock and the write connection inside the BEGIN retry."""
        def writer() -> None:
            try:
                self.center.claim_runtime_lease("stall-probe", "holder", ttl_seconds=45)
            except Exception:  # noqa: BLE001 - the stall is the point of the probe
                pass

        self.broker.stall_writes = True
        self.writer = threading.Thread(target=writer, daemon=True)
        self.writer.start()
        deadline = time.monotonic() + 5
        while self.broker.stalled_begins == 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(self.broker.stalled_begins, 1, "the writer never reached the store")

    def test_the_context_read_answers_while_a_writer_waits_for_the_write_lock(self) -> None:
        self._stall_a_writer()

        started = time.monotonic()
        self.center.authorize_project(self.token, "security-monitor")
        payload = self.center.list_incidents_for_context("security-monitor", ("me", "health"), limit=1)
        elapsed = time.monotonic() - started

        self.assertLess(elapsed, 2.0, f"the read waited {elapsed:.2f}s behind the stalled writer")
        self.assertEqual("noticeplace.incident.context.v1", payload["schema"])
        self.assertEqual(1, payload["returned"])
        self.assertEqual("Gateway unavailable", payload["incidents"][0]["title"])

    def test_a_foreign_project_is_still_refused_while_a_writer_waits(self) -> None:
        from notification_center.core import AuthorizationError

        self._stall_a_writer()

        started = time.monotonic()
        with self.assertRaises(AuthorizationError):
            self.center.authorize_project(self.token, "another-project")
        self.assertLess(time.monotonic() - started, 2.0)


if __name__ == "__main__":
    unittest.main()
