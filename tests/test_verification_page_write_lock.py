"""A verification page is a read: it must not consume the store's write lock.

Detected defect: due_checks_page opened BEGIN IMMEDIATE on every poll tick, even
when the tick wrote nothing. The quorum-backed store grants that lock to one
connection at a time, so page pollers starved every real writer and the whole
center fell to a handful of writes per minute.
Expected 5s / max 60s. A local broker grants the write lock to one connection at
a time; no real cluster, no sender, no external provider.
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
from unittest.mock import patch

from notification_center import incident_lifecycle as lifecycle
from notification_center.core import NotificationCenter

TOKENS = {
    "source": {"project": "test", "max_severity": "emergency", "principal_id": "probe",
               "incident_role": "verifier", "verification_sources": ["src"]},
    "agent": {"project": "test", "max_severity": "emergency", "principal_id": "agent",
              "incident_role": "executor"},
}


class SingleWriterBroker:
    """A stand-in mesh SQL broker that grants the write lock to one connection.

    The production store answers a second concurrent BEGIN IMMEDIATE with
    "database is locked"; this broker does the same, so writer starvation is
    observable without a real cluster.
    """

    def __init__(self, socket_path: Path, database_path: Path) -> None:
        self.socket_path = str(socket_path)
        self.database_path = str(database_path)
        self.write_begins = 0
        self.write_denied = 0
        self._owner: int | None = None
        self._guard = threading.Lock()
        self._next_id = 0
        self._server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self._server.bind(self.socket_path)
        self._server.listen(16)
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
            with self._guard:
                self._next_id += 1
                connection_id = self._next_id
            threading.Thread(target=self._serve, args=(client, connection_id), daemon=True).start()

    def _release(self, connection_id: int) -> None:
        with self._guard:
            if self._owner == connection_id:
                self._owner = None

    def _serve(self, client: socket.socket, connection_id: int) -> None:
        database = sqlite3.connect(self.database_path, isolation_level=None, check_same_thread=False)
        reader = client.makefile("rb")
        try:
            for line in reader:
                if not line.endswith(b"\n"):
                    break
                answer = self._answer(database, json.loads(line), connection_id)
                client.sendall(json.dumps(answer).encode() + b"\n")
        except (OSError, ValueError):
            pass
        finally:
            self._release(connection_id)
            reader.close()
            client.close()
            database.close()

    def _answer(self, database: sqlite3.Connection, request: dict, connection_id: int) -> dict:
        if request.get("op") == "cluster":
            return {"rowcount": 0, "cluster": [], "leader": ""}
        if request.get("op") == "batch":
            result: dict = {"rowcount": 0, "columns": [], "rows": []}
            for statement in request.get("statements", []):
                result = self._run(database, str(statement.get("sql", "")),
                                   list(statement.get("params", [])), connection_id)
                if result.get("error"):
                    return result
            return result
        return self._run(database, str(request.get("sql", "")), list(request.get("params", [])), connection_id)

    def _run(self, database: sqlite3.Connection, sql: str, params: list, connection_id: int) -> dict:
        head = sql.lstrip().upper()
        if head.startswith("BEGIN IMMEDIATE"):
            with self._guard:
                if self._owner is not None:
                    self.write_denied += 1
                    return {"error": "database is locked"}
                self._owner = connection_id
                self.write_begins += 1
        try:
            cursor = database.execute(sql, params)
        except sqlite3.IntegrityError as error:
            return {"error": str(error), "error_class": "integrity"}
        except sqlite3.Error as error:
            return {"error": str(error), "error_class": "operational"}
        if head.startswith(("COMMIT", "ROLLBACK")):
            self._release(connection_id)
        if cursor.description is None:
            return {"columns": [], "rows": [], "rowcount": cursor.rowcount, "lastrowid": cursor.lastrowid}
        return {
            "columns": [item[0] for item in cursor.description],
            "rows": [list(row) for row in cursor.fetchall()],
            "rowcount": cursor.rowcount,
            "lastrowid": cursor.lastrowid,
        }


class PagePollWriteLockTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        root = Path(self.tempdir.name)
        self.broker = SingleWriterBroker(root / "sql.sock", root / "store.sqlite3")
        self.addCleanup(self.broker.close)
        self.socket_path = str(root / "sql.sock")
        self.center = NotificationCenter("mesh:" + self.socket_path, TOKENS, default_quiet_hours=[])
        for name in ("_connection", "_read_connection"):
            connection = getattr(self.center, name, None)
            if connection is not None:
                self.addCleanup(connection.close)
        self.incidents = []
        for n in range(3):
            event = dict(schema="notify.event.v1", kind="incident", severity="notice", project="test",
                         recipient="test", title="x", dedup_key=f"case:{n}", event_type="health.degraded",
                         source_id="src", host_id="host", signal_type="disk", correlation_id=f"corr:{n}")
            incident = self.center.create_event("source", f"event:{n}", event)["incident_id"]
            self.center.record_work_finished("agent", incident, f"finish:{n}",
                                             dict(attempt_id=f"a:{n}", session_id="s", harness="codex"))
            self.incidents.append(incident)
        self._make_due(deadline_in=3600)

    def _make_due(self, deadline_in: float) -> None:
        """Every request is due now; the deadline decides whether a tick rearms."""
        now = time.time()
        self.center._connection.execute(
            "UPDATE incident_lifecycle SET verification_due=?, verification_deadline=?",
            (now - 1, now + deadline_in))

    def test_a_read_only_page_tick_takes_no_write_lock(self) -> None:
        before = self.broker.write_begins
        page = lifecycle.due_checks_page(self.center, "source", "test", "src", limit=20)
        self.assertEqual(before, self.broker.write_begins,
                         "a page with nothing to rearm must not take the store's write lock")
        self.assertEqual(3, len(page["requests"]))

    def test_polling_pages_does_not_consume_the_write_lock(self) -> None:
        before = self.broker.write_begins
        for _ in range(5):
            lifecycle.due_checks_page(self.center, "source", "test", "src", limit=20)
        self.assertEqual(before, self.broker.write_begins,
                         "repeated polling must not consume the write lock")
        self.assertEqual(0, self.broker.write_denied)

    def test_an_expired_request_is_still_rearmed(self) -> None:
        self._make_due(deadline_in=-1)
        before = self.broker.write_begins
        page = lifecycle.due_checks_page(self.center, "source", "test", "src", limit=20)
        self.assertGreater(self.broker.write_begins, before,
                           "rearming an expired request still needs the write lock")
        self.assertEqual(3, len(page["requests"]))
        generations = [row[0] for row in self.center._connection.execute(
            "SELECT generation FROM incident_lifecycle ORDER BY incident_id").fetchall()]
        self.assertEqual([2, 2, 2], generations)

    def _other_node(self) -> NotificationCenter:
        # One center serializes on its own lock, so a second center is the only
        # way to model another node changing a row between two statements.
        other = NotificationCenter("mesh:" + self.socket_path, TOKENS, default_quiet_hours=[])
        self.addCleanup(other._connection.close)
        self.addCleanup(other._read_connection.close)
        return other

    def _race(self, change) -> None:
        """Run another node's change after the page read, before the rearm."""
        fired = []
        original = lifecycle.verifier

        def racing(center, token, incident_id):
            if not fired:
                fired.append(1)
                change()
            return original(center, token, incident_id)

        patcher = patch.object(lifecycle, "verifier", side_effect=racing)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_a_concurrent_resolve_prevents_a_stale_rearm(self) -> None:
        self._make_due(deadline_in=-1)
        other = self._other_node()

        def resolve():
            # Exactly what resolution writes to the row the page predicate reads.
            other._connection.execute(
                "UPDATE incidents SET state='resolved' WHERE id=?", (self.incidents[0],))

        self._race(resolve)
        lifecycle.due_checks_page(self.center, "source", "test", "src", limit=20)

        row = self.center._connection.execute(
            "SELECT generation, verification_state FROM incident_lifecycle WHERE incident_id=?",
            (self.incidents[0],)).fetchone()
        self.assertEqual("resolved", self.center._connection.execute(
            "SELECT state FROM incidents WHERE id=?", (self.incidents[0],)).fetchone()[0])
        self.assertEqual(1, row[0], "a resolved incident was rearmed")
        self.assertNotEqual("unknown", row[1])

    def test_a_concurrent_terminal_check_prevents_a_stale_rearm(self) -> None:
        self._make_due(deadline_in=-1)
        other = self._other_node()

        def accept():
            # Exactly what _accept_check writes for a terminal observation: the
            # state leaves the rearmable set while the deadline is unchanged.
            other._connection.execute(
                "UPDATE incident_lifecycle SET verification_state='healthy' WHERE incident_id=?",
                (self.incidents[0],))

        self._race(accept)
        lifecycle.due_checks_page(self.center, "source", "test", "src", limit=20)

        row = self.center._connection.execute(
            "SELECT generation, verification_state FROM incident_lifecycle WHERE incident_id=?",
            (self.incidents[0],)).fetchone()
        self.assertEqual(1, row[0], "an accepted terminal result was rearmed")
        self.assertEqual("healthy", row[1])

    def test_page_pollers_do_not_starve_a_writer_on_another_node(self) -> None:
        # One center serializes on its own lock, so the store's write lock is
        # only contended across nodes. A second center is a second node.
        other = NotificationCenter("mesh:" + self.socket_path, TOKENS, default_quiet_hours=[])
        self.addCleanup(other._connection.close)
        self.addCleanup(getattr(other, "_read_connection").close)

        stop = threading.Event()
        polls = []

        def poll() -> None:
            while not stop.is_set():
                lifecycle.due_checks_page(self.center, "source", "test", "src", limit=20)
                polls.append(1)

        pollers = [threading.Thread(target=poll, daemon=True) for _ in range(4)]
        for thread in pollers:
            thread.start()
        deadline = time.monotonic() + 5
        while len(polls) < 4 and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertGreaterEqual(len(polls), 4, "the pollers never started")

        started = time.monotonic()
        denied_before = self.broker.write_denied
        try:
            other.claim_runtime_lease("writer-probe", "holder", ttl_seconds=45)
            granted = True
        except Exception:  # noqa: BLE001 - a starved writer is the failure being measured
            granted = False
        elapsed = time.monotonic() - started
        stop.set()
        for thread in pollers:
            thread.join(timeout=10)

        self.assertTrue(granted, f"the writer was starved for {elapsed:.2f}s by page pollers")
        self.assertLess(elapsed, 2.0)
        self.assertEqual(denied_before, self.broker.write_denied,
                         "page pollers denied the write lock another node's writer needed")


if __name__ == "__main__":
    unittest.main()
