"""Synthetic migration contract for the new-write progress receipt table."""

import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.mesh_store import Connection as MeshConnection
from notification_center.progress_receipts import marker_available, require_binding_schema, require_schema, schema_ready

TABLE = "health_progress_receipts_v1"
TOKEN = {"fixture": {"project": "fixture"}}


class ProgressReceiptSchemaTests(unittest.TestCase):
    def test_existing_store_bootstrap_and_repeat_preserve_legacy_events(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "fixture.sqlite3"
            center = NotificationCenter(db, TOKEN)
            try:
                require_binding_schema(center._connection)
                with center._connection:
                    center._connection.execute(
                        "INSERT INTO events(idempotency_key,event_id,incident_id,payload_json,created_at) "
                        "VALUES('fixture-key','fixture-event','fixture-incident','{}',0)")
                    # Recreate an old release's schema only in this fixture.
                    center._connection.execute(f"DROP TABLE IF EXISTS {TABLE}")
                    center._connection.execute("ALTER TABLE events DROP COLUMN progress_receipt_version")
            finally:
                center._connection.close()
            opened = NotificationCenter(db, TOKEN, bootstrap_store=False, require_existing_store=True)
            try:
                self.assertEqual([], opened._connection.execute(f"PRAGMA table_info({TABLE})").fetchall())
                self.assertFalse(schema_ready(opened._connection))
                self.assertFalse(marker_available(opened._connection))
                with self.assertRaisesRegex(sqlite3.OperationalError, "schema is unavailable"):
                    require_schema(opened._connection)
                # Existing runtime reads stay available without this future feature.
                self.assertEqual("fixture-event", opened._connection.execute(
                    "SELECT event_id FROM events WHERE idempotency_key='fixture-key'").fetchone()[0])
            finally:
                opened._connection.close()
            for _ in range(2):
                migrated = NotificationCenter(db, TOKEN, require_existing_store=True)
                try:
                    columns = migrated._connection.execute(f"PRAGMA table_info({TABLE})").fetchall()
                    self.assertTrue(columns, "normal bootstrap must install the receipt schema")
                    require_binding_schema(migrated._connection)
                    self.assertIsNone(migrated._connection.execute(
                        "SELECT progress_receipt_version FROM events WHERE idempotency_key='fixture-key'").fetchone()[0])
                    self.assertEqual(0, migrated._connection.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])
                    self.assertEqual("fixture-event", migrated._connection.execute(
                        "SELECT event_id FROM events WHERE idempotency_key='fixture-key'").fetchone()[0])
                finally:
                    migrated._connection.close()

    def test_unexpected_schema_is_not_rewritten(self):
        from notification_center.progress_receipts import initialize
        with sqlite3.connect(":memory:") as connection:
            connection.execute(f"CREATE TABLE {TABLE}(unexpected TEXT)")
            connection.execute(f"INSERT INTO {TABLE}(unexpected) VALUES('fixture')")
            before = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (TABLE,)).fetchone()
            with self.assertRaisesRegex(sqlite3.OperationalError, "incompatible"):
                initialize(connection)
            self.assertFalse(schema_ready(connection))
            self.assertEqual(before, connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (TABLE,)).fetchone())
            self.assertEqual([("fixture",)], connection.execute(f"SELECT unexpected FROM {TABLE}").fetchall())

    def test_same_columns_with_unexpected_constraint_are_not_accepted(self):
        from notification_center.progress_receipts import initialize
        with sqlite3.connect(":memory:") as connection:
            initialize(connection)
            definition = connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (TABLE,)).fetchone()[0]
            connection.execute(f"DROP TABLE {TABLE}")
            changed = definition.rsplit(")", 1)[0] + ", UNIQUE(event_id))"
            connection.execute(changed)
            self.assertFalse(schema_ready(connection))
            with self.assertRaisesRegex(sqlite3.OperationalError, "incompatible"):
                initialize(connection)
            self.assertEqual(changed, connection.execute("SELECT sql FROM sqlite_master WHERE name=?", (TABLE,)).fetchone()[0])

    def test_explicit_attached_index_or_trigger_rejected_without_rewriting(self):
        from notification_center.progress_receipts import initialize
        for ddl in (
            f"CREATE UNIQUE INDEX fixture_extra ON {TABLE}(event_id)",
            f"CREATE TRIGGER fixture_extra AFTER INSERT ON {TABLE} BEGIN SELECT 1; END",
        ):
            with self.subTest(ddl=ddl), sqlite3.connect(":memory:") as connection:
                initialize(connection)
                connection.execute("CREATE TABLE unrelated(id TEXT)")
                connection.execute("CREATE INDEX unrelated_fixture ON unrelated(id)")
                self.assertTrue(schema_ready(connection))
                connection.execute(ddl)
                before = connection.execute(
                    "SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall()
                self.assertFalse(schema_ready(connection))
                with self.assertRaisesRegex(sqlite3.OperationalError, "incompatible"):
                    initialize(connection)
                self.assertEqual(before, connection.execute(
                    "SELECT type,name,sql FROM sqlite_master ORDER BY type,name").fetchall())

    def test_mesh_adapter_migration_idempotency_and_rollback(self):
        from notification_center.progress_receipts import Binding, initialize, initialize_marker, insert
        with tempfile.TemporaryDirectory() as tmp:
            with sqlite3.connect(Path(tmp) / "fixture.sqlite3", isolation_level=None) as backend:
                backend.execute("CREATE TABLE events(idempotency_key TEXT PRIMARY KEY,event_id TEXT NOT NULL)")
                mesh = MeshConnection("/synthetic/unused.sock")
                wire = []

                def request(payload):
                    wire.append(payload["sql"])
                    cursor = backend.execute(payload["sql"], payload.get("params", []))
                    return {"columns": [c[0] for c in cursor.description or []],
                            "rows": cursor.fetchall() if cursor.description else [],
                            "rowcount": cursor.rowcount}

                with patch.object(mesh, "_request", side_effect=request), patch.object(mesh, "_socket", object()):
                    with self.assertRaisesRegex(RuntimeError, "fixture rollback"):
                        with mesh:
                            initialize_marker(mesh)
                            initialize(mesh)
                            raise RuntimeError("fixture rollback")
                    self.assertEqual("ROLLBACK", wire[-1])
                    self.assertEqual([], backend.execute(f"PRAGMA table_info({TABLE})").fetchall())
                    self.assertFalse(marker_available(backend))
                    for _ in range(2):
                        with mesh:
                            initialize_marker(mesh)
                            initialize(mesh)
                        self.assertEqual("COMMIT", wire[-1])
                    require_binding_schema(backend)
                    binding = Binding("fixture-i", "fixture-p", "configured", "fixture-principal", "", "a" * 64)
                    with self.assertRaisesRegex(RuntimeError, "fixture write rollback"):
                        with mesh:
                            mesh.execute("INSERT INTO events(idempotency_key,event_id) VALUES(?,?)",
                                         ("fixture-key", "fixture-event"))
                            insert(mesh, "fixture-key", "fixture-event", binding)
                            raise RuntimeError("fixture write rollback")
                    self.assertEqual("ROLLBACK", wire[-1])
                    self.assertEqual(0, backend.execute("SELECT COUNT(*) FROM events").fetchone()[0])
                    self.assertEqual(0, backend.execute(f"SELECT COUNT(*) FROM {TABLE}").fetchone()[0])
