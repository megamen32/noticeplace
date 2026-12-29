"""Warm-start schema migrations must preserve exact indexes."""
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from notification_center.core import NotificationCenter, _ensure_migration_index
from notification_center.mesh_store import Connection as MeshConnection

ROOT = Path(__file__).resolve().parents[1]
SCRATCH = ROOT / ".tmp"
OPEN = "incidents_open_dedup_scope"
DISCARD = "incident_discard_episode"
OPEN_SQL = (
    "CREATE UNIQUE INDEX incidents_open_dedup_scope "
    "ON incidents(project, recipient, IFNULL(consumer_id, ''), dedup_key, IFNULL(correlation_id, '')) "
    "WHERE state NOT IN ('resolved','discarded','closed_silent')"
)
DISCARD_SQL = (
    "CREATE INDEX incident_discard_episode "
    "ON incident_discard_tombstones(project,recipient,consumer_id,dedup_key,correlation_id)"
)
TOKEN = {"fixture": {"project": "qa"}}


class IndexMigrationTests(unittest.TestCase):
    def setUp(self):
        SCRATCH.mkdir(exist_ok=True)
        self.tmp = tempfile.TemporaryDirectory(dir=SCRATCH)
        self.addCleanup(self.tmp.cleanup)
        self.db = Path(self.tmp.name) / "test.sqlite3"
        center = NotificationCenter(self.db, TOKEN)
        center._connection.close()

    def _start(self):
        statements = []
        connect = sqlite3.connect
        def traced_connect(*args, **kwargs):
            connection = connect(*args, **kwargs)
            connection.set_trace_callback(statements.append)
            return connection
        start = time.monotonic()
        with patch("notification_center.core.sqlite3.connect", traced_connect):
            center = NotificationCenter(self.db, TOKEN)
        center._connection.close()
        return statements, time.monotonic() - start

    @staticmethod
    def _ddl(statements, name):
        return [s for s in statements if s.lstrip().upper().startswith(
            ("DROP INDEX", "CREATE INDEX", "CREATE UNIQUE INDEX")) and name in s.lower()]

    def _definition(self, name):
        with sqlite3.connect(self.db) as connection:
            return connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (name,)).fetchone()[0]

    @staticmethod
    def _incident(connection, id_, state="open", consumer_id=None, correlation_id=None):
        connection.execute(
            "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,"
            "state,occurrences,created_at,updated_at,consumer_id,correlation_id) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (id_, "qa", "fixture", "incident", "info", "synthetic", "", "dedup",
             state, 1, 1, 1, consumer_id, correlation_id),
        )

    def test_warm_start_keeps_both_valid_indexes(self):
        before = {name: self._definition(name) for name in (OPEN, DISCARD)}
        statements, elapsed = self._start()
        for name in before:
            self.assertEqual([], self._ddl(statements, name))
            self.assertEqual(before[name], self._definition(name))
        print(f"warm fixture startup {elapsed:.6f}s; no targeted index DDL")

    def test_legacy_mismatch_rebuilt_without_touching_unrelated_index(self):
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP INDEX " + OPEN)
            connection.execute("CREATE INDEX " + OPEN + " ON incidents(dedup_key)")
            connection.execute("DROP INDEX " + DISCARD)
            connection.execute("CREATE INDEX " + DISCARD + " ON incident_discard_tombstones(dedup_key)")
            connection.execute("CREATE INDEX unrelated_fixture_index ON incidents(title)")
        unrelated = self._definition("unrelated_fixture_index")
        statements, _ = self._start()
        for name, expected in ((OPEN, OPEN_SQL), (DISCARD, DISCARD_SQL)):
            self.assertEqual(2, len(self._ddl(statements, name)))
            self.assertEqual(expected, self._definition(name))
        self.assertEqual(unrelated, self._definition("unrelated_fixture_index"))
        statements, _ = self._start()
        self.assertEqual([], self._ddl(statements, OPEN))
        self.assertEqual([], self._ddl(statements, DISCARD))

    def test_equivalent_case_whitespace_kept_but_literal_case_is_not_equivalent(self):
        equivalent = OPEN_SQL.replace("CREATE UNIQUE INDEX", "create unique index").replace(
            " ON incidents(", "  on INCIDENTS (").replace(", ", ",\n    ")
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP INDEX " + OPEN)
            connection.execute(equivalent)
        statements, _ = self._start()
        self.assertEqual([], self._ddl(statements, OPEN))
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP INDEX " + OPEN)
            connection.execute(OPEN_SQL.replace("'resolved'", "'RESOLVED'"))
        statements, _ = self._start()
        self.assertEqual(2, len(self._ddl(statements, OPEN)))
        self.assertEqual(OPEN_SQL, self._definition(OPEN))

    def test_partial_unique_enforcement_and_duplicate_migration_rollback(self):
        with sqlite3.connect(self.db) as connection:
            self._incident(connection, "one")
            with self.assertRaises(sqlite3.IntegrityError):
                self._incident(connection, "duplicate")
            with self.assertRaises(sqlite3.IntegrityError):
                self._incident(connection, "same-empty-correlation", correlation_id="")
            self._incident(connection, "resolved", "resolved")
            self._incident(connection, "discarded", "discarded")
            self._incident(connection, "distinct", correlation_id="other")
            connection.execute("DROP INDEX " + OPEN)
            connection.execute("CREATE INDEX " + OPEN + " ON incidents(dedup_key)")
            self._incident(connection, "duplicate")
            connection.execute("DROP INDEX " + DISCARD)
            connection.execute("CREATE INDEX " + DISCARD + " ON incident_discard_tombstones(dedup_key)")
        before = self._definition(OPEN)
        discard_before = self._definition(DISCARD)
        with self.assertRaises(sqlite3.IntegrityError):
            self._start()
        self.assertEqual(before, self._definition(OPEN))
        self.assertEqual(discard_before, self._definition(DISCARD))
        with sqlite3.connect(self.db) as connection:
            self.assertEqual(5, connection.execute("SELECT COUNT(*) FROM incidents").fetchone()[0])

    def test_mesh_adapter_contract_preserves_and_rolls_back_index(self):
        # Exercise the actual mesh client transaction/row dispatch against a
        # synthetic SQLite wire oracle; this is not a real Dqlite quorum test.
        with sqlite3.connect(self.db, isolation_level=None) as backend:
            mesh = MeshConnection("/synthetic/socket")
            wire = []

            def request(payload):
                wire.append(payload["sql"])
                try:
                    cursor = backend.execute(payload["sql"], payload.get("params", []))
                    return {"columns": [x[0] for x in cursor.description or []],
                            "rows": cursor.fetchall() if cursor.description else [],
                            "rowcount": cursor.rowcount}
                except sqlite3.IntegrityError:
                    # Mesh maps the broker integrity result back to this type.
                    raise

            with patch.object(mesh, "_request", side_effect=request):
                with mesh:
                    _ensure_migration_index(mesh, OPEN, "incidents", OPEN_SQL)
                self.assertEqual([], self._ddl(wire, OPEN))
                self.assertEqual("COMMIT", wire[-1])

                backend.execute("DROP INDEX " + OPEN)
                backend.execute("CREATE INDEX " + OPEN + " ON incidents(dedup_key)")
                wire.clear()
                with mesh:
                    _ensure_migration_index(mesh, OPEN, "incidents", OPEN_SQL)
                self.assertEqual(2, len(self._ddl(wire, OPEN)))

                backend.execute("DROP INDEX " + OPEN)
                backend.execute("CREATE INDEX " + OPEN + " ON incidents(dedup_key)")
                self._incident(backend, "one")
                self._incident(backend, "duplicate")
                wire.clear()
                # Connect's mock socket sentinel allows its normal rollback
                # path to dispatch through the synthetic request handler.
                with patch.object(mesh, "_socket", object()):
                    with self.assertRaises(sqlite3.IntegrityError):
                        with mesh:
                            _ensure_migration_index(mesh, OPEN, "incidents", OPEN_SQL)
                self.assertEqual("ROLLBACK", wire[-1])
                self.assertEqual("CREATE INDEX " + OPEN + " ON incidents(dedup_key)",
                                 backend.execute("SELECT sql FROM sqlite_master WHERE name=?",
                                                 (OPEN,)).fetchone()[0])

    def test_wrong_table_name_collision_fails_closed(self):
        with sqlite3.connect(self.db) as connection:
            connection.execute("DROP INDEX " + DISCARD)
            connection.execute("CREATE INDEX " + DISCARD + " ON incidents(title)")
        before = self._definition(DISCARD)
        with self.assertRaises(RuntimeError):
            self._start()
        self.assertEqual(before,self._definition(DISCARD))


if __name__ == "__main__":
    unittest.main()
