"""Synthetic authenticated progress contract: in-memory HTTP, disposable SQLite."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notification_center.core import IdempotencyConflict, NotificationCenter
from notification_center.health_workflow import HealthWorkflow
from notification_center.http_api import build_handler

TABLE = "health_progress_receipts_v1"
PROGRESS = {"plan_id": "observe", "step": "inspect", "evidence_refs": ["fixture evidence"],
            "progress_fingerprint": "fixture-fingerprint", "actor": "fixture-label"}
PLANS = [{"plan_id": name, "title": name, "summary": name, "step": name}
         for name in ("observe", "repair", "verify")]
SCOPE = {"project": "fixture", "max_severity": "critical", "incident_role": "executor"}
TOKENS = {
    "fixture-one": dict(SCOPE, principal_id="fixture-principal-one"),
    "fixture-two": dict(SCOPE, principal_id="fixture-principal-two"),
    "fixture-legacy": dict(SCOPE),
    "fixture-role": dict(SCOPE, principal_id="fixture-principal-one", incident_role="verifier"),
    "fixture-foreign": dict(SCOPE, principal_id="fixture-principal-one", project="other"),
}


class ProgressReceiptContractFixture(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.database = Path(self.tmp.name) / "fixture.sqlite3"
        self.center = NotificationCenter(self.database, TOKENS, default_quiet_hours=[])
        self.workflow = HealthWorkflow(self.center, callback_secret="x" * 32)
        self.incident_id = self.workflow.intake_signal("fixture-one", "fixture-intake", {
            "project": "fixture", "recipient": "fixture", "severity": "notice",
            "title": "Fixture", "body": "Fixture body", "dedup_key": "fixture-health",
            "source_id": "fixture-source", "host_id": "fixture-host", "signal_type": "fixture",
        })["incident_id"]
        self.workflow.attach_plans(self.incident_id, "fixture-plans-initial", PLANS, actor="fixture-owner")
        self.center.record_health_plan_selection(self.incident_id, "observe", "fixture-owner", "fixture-choice")

    def tearDown(self):
        self.center._connection.close()
        self.tmp.cleanup()

    def request(self, token="fixture-one", body=PROGRESS, key="fixture-progress-http", gate="v1", incident_id=None):
        environment = {"NOTIFY_PROGRESS_RECEIPTS_VERSION": gate} if gate is not None else {}
        with patch.dict(os.environ, environment, clear=True):
            cls = build_handler(self.center, "fixture-probe", "fixture-mcp")
            request = cls.__new__(cls)
            request.path = f"/v1/incidents/{incident_id or self.incident_id}/health/progress"
            raw = json.dumps(body).encode()
            request.headers = {"Authorization": f"Bearer {token}", "Content-Length": str(len(raw)),
                               "Idempotency-Key": key}
            request.rfile = io.BytesIO(raw)
            replies = []
            request._reply = lambda status, payload: replies.append((int(status), payload))
            request.do_POST()
        self.assertEqual(len(replies), 1)
        return replies[0]

    def counts(self):
        return tuple(self.center._connection.execute(f"SELECT COUNT(*) FROM {table} WHERE incident_id=?",
                                                     (self.incident_id,)).fetchone()[0]
                     for table in ("events", "audit_events", "deliveries", TABLE))

    def reattach(self):
        self.workflow.attach_plans(self.incident_id, "fixture-plans-replacement",
                                  [dict(plan, plan_id="new-" + plan["plan_id"]) for plan in PLANS],
                                  actor="fixture-owner")

    def reopen(self):
        self.center._connection.close()
        self.center = NotificationCenter(self.database, TOKENS, default_quiet_hours=[],
                                         bootstrap_store=False, require_existing_store=True)

    def test_exact_authenticated_progress_receipt_after_reattach_and_reopen(self):
        before = self.counts()
        status, first = self.request()
        self.assertEqual(200, status, first)
        self.assertFalse(first["idempotent"])
        self.assertEqual((before[0]+1, before[1]+1, before[2], before[3]+1), self.counts())
        self.reattach()
        before = self.counts()
        self.reopen()
        self.assertNotIn("observe", self.center._health_plan_candidates(self.incident_id))
        status, repeated = self.request()
        self.assertEqual(200, status, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual(first["payload"], repeated["payload"])
        status, fresh = self.request(key="fixture-fresh-key")
        self.assertEqual(200, status, fresh)
        self.assertFalse(fresh['idempotent'])
        self.assertEqual((before[0]+1, before[1]+1, before[2], before[3]+1), self.counts())

    def test_bound_receipt_refuses_other_principals_content_gate_and_legacy_writer(self):
        self.assertEqual(200, self.request()[0])
        before = self.counts()
        for options in (
            {"token": "fixture-two"}, {"token": "fixture-legacy"},
            {"token": "fixture-role"}, {"token": "fixture-foreign"},
            {"body": dict(PROGRESS, step="changed")}, {"body": dict(PROGRESS, actor="changed")},
            {"gate": None}, {"gate": "unknown"},
        ):
            with self.subTest(options=options):
                status, result = self.request(**options)
                self.assertIn(status, (401, 409), result)
                self.assertNotIn("event_id", result)
                self.assertNotIn("payload", result)
                self.assertEqual(before, self.counts())
        with self.assertRaises(IdempotencyConflict):
            self.center.record_health_progress(self.incident_id, "fixture-label", PROGRESS, "fixture-progress-http")
        self.assertEqual(before, self.counts())

    def test_same_key_on_another_incident_and_other_writers_refuses(self):
        status, first = self.request()
        self.assertEqual(200, status, first)
        other = self.workflow.intake_signal("fixture-one", "fixture-other-intake", {
            "project": "fixture", "recipient": "fixture", "severity": "notice",
            "title": "Other fixture", "body": "Other fixture", "dedup_key": "fixture-other-health",
            "source_id": "fixture-other-source", "host_id": "fixture-host", "signal_type": "fixture",
        })["incident_id"]
        before = self.counts()
        status, result = self.request(incident_id=other)
        self.assertEqual(409, status, result)
        self.assertNotIn("event_id", result)
        with self.assertRaises(IdempotencyConflict):
            self.center.record_health_update(self.incident_id, "fixture-progress-http",
                                            "health.progress", first["payload"], actor="fixture-label")
        with self.assertRaises(IdempotencyConflict):
            self.center.create_event("fixture-one", "fixture-progress-http", {
                "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
                "kind": "notification", "severity": "notice", "title": "Fixture",
                "body": "Fixture", "dedup_key": "fixture-other-event",
            })
        self.assertEqual(before, self.counts())

    def test_bound_receipt_with_unavailable_marker_schema_does_not_read_back(self):
        self.assertEqual(200, self.request()[0])
        with self.center._connection:
            self.center._connection.execute("ALTER TABLE events DROP COLUMN progress_receipt_version")
        self.reopen()
        before = self.counts()
        for gate, expected in (("v1", 500), (None, 409)):
            status, result = self.request(gate=gate)
            self.assertEqual(expected, status, result)
            self.assertNotIn("event_id", result)
            self.assertEqual(before, self.counts())

    def test_missing_new_receipt_never_falls_back_to_legacy(self):
        self.assertEqual(200, self.request()[0])
        with self.center._connection:
            self.center._connection.execute(
                f"DELETE FROM {TABLE} WHERE idempotency_key=?", ("fixture-progress-http",))
        before = self.counts()
        for gate in ("v1", None, "unknown"):
            with self.subTest(gate=gate):
                status, result = self.request(gate=gate)
                self.assertEqual(409, status, result)
                self.assertNotIn("event_id", result)
                self.assertNotIn("payload", result)
                self.assertEqual(before, self.counts())
        with self.assertRaises(IdempotencyConflict):
            self.center.record_health_progress(self.incident_id, "fixture-label", PROGRESS, "fixture-progress-http")

    def test_invalid_marker_and_orphan_receipt_are_not_replayed(self):
        self.assertEqual(200, self.request()[0])
        with self.center._connection:
            self.center._connection.execute(
                "UPDATE events SET progress_receipt_version='unknown' WHERE idempotency_key=?", ("fixture-progress-http",))
        before = self.counts()
        self.assertEqual(409, self.request()[0])
        self.assertEqual(409, self.request(gate=None)[0])
        self.assertEqual(before, self.counts())
        with self.center._connection:
            self.center._connection.execute("DELETE FROM events WHERE idempotency_key=?", ("fixture-progress-http",))
        before = self.counts()
        for gate in ("v1", None):
            status, result = self.request(gate=gate)
            self.assertEqual(409, status, result)
            self.assertNotIn("event_id", result)
            self.assertEqual(before, self.counts())

    def test_db_resolved_consumer_is_distinct_from_configured_principal(self):
        consumer = self.center.create_consumer("fixture", "Fixture consumer", [
            {"platform": "matrix", "action": "message", "id": "message",
             "target": {"room_id": "!fixture:example.test"}, "retry_interval_seconds": 5, "max_repeats": 5},
        ])
        status, first = self.request(token=consumer["intake_token"])
        self.assertEqual(200, status, first)
        stored = self.center._connection.execute(
            f"SELECT principal_kind,principal_id FROM {TABLE} WHERE idempotency_key=?",
            ("fixture-progress-http",)).fetchone()
        self.assertEqual(("consumer", consumer["id"]), tuple(stored))
        self.reattach()
        status, repeated = self.request(token=consumer["intake_token"])
        self.assertEqual(200, status, repeated)
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual(409, self.request()[0])

    def test_two_center_progress_receipt_commit_orders(self):
        # A writer snapshot serializes these two commit orders. Do not require
        # the second writer to commit synchronously inside the first writer lock.
        legacy = self.center
        other = NotificationCenter(self.database, TOKENS, default_quiet_hours=[],
                                   bootstrap_store=False, require_existing_store=True)
        try:
            before = self.counts()
            self.center = other
            status, bound = self.request(key="fixture-bound-wins")
            self.assertEqual(200, status, bound)
            self.center = legacy
            after = self.counts()
            self.assertEqual((before[0]+1, before[1]+1, before[2], before[3]+1), after)
            status, denied = self.request(token="fixture-two", gate=None, key="fixture-bound-wins")
            self.assertEqual(409, status, denied)
            self.assertNotIn("event_id", denied)
            self.assertNotIn("payload", denied)
            self.assertEqual(after, self.counts())

            status, legacy_result = self.request(gate=None, key="fixture-legacy-wins")
            self.assertEqual(200, status, legacy_result)
            before = self.counts()
            self.assertEqual((after[0]+1, after[1]+1, after[2], after[3]), before)
            self.center = other
            # A pre-existing unbound key stays on the legacy route, never
            # becomes a newly authenticated receipt merely by enabling v1.
            status, repeated = self.request(key="fixture-legacy-wins")
            self.assertEqual(200, status, repeated)
            self.assertTrue(repeated["idempotent"])
            self.assertEqual(legacy_result["event_id"], repeated["event_id"])
            self.assertIsNone(other._connection.execute(
                f"SELECT 1 FROM {TABLE} WHERE idempotency_key=?", ("fixture-legacy-wins",),
            ).fetchone())
            self.assertEqual(before, self.counts())
        finally:
            self.center = legacy
            other._connection.close()

    def test_all_legacy_key_lookup_seams_hold_sqlite_snapshot(self):
        observed = []
        guard = self.center._reject_bound_progress_key

        def checked(key):
            observed.append((key, self.center._connection.in_transaction))
            guard(key)

        with patch.object(self.center, "_reject_bound_progress_key", side_effect=checked):
            self.assertEqual(200, self.request(gate=None)[0])
            self.center.record_health_update(self.incident_id, "fixture-legacy-update", "health.fixture",
                                             {"step": "fixture"}, actor="fixture-label")
            self.center.create_event("fixture-one", "fixture-legacy-intake", {
                "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
                "kind": "notification", "severity": "notice", "title": "Fixture",
                "body": "Fixture", "dedup_key": "fixture-legacy-other",
            })
        self.assertGreaterEqual(len(observed), 4)
        self.assertTrue(all(active for _, active in observed), observed)

    def test_existing_legacy_intake_retry_does_not_need_sqlite_writer_lock(self):
        import sqlite3
        event = {
            "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
            "kind": "notification", "severity": "notice", "title": "Fixture",
            "body": "Fixture", "dedup_key": "fixture-legacy-read-lock",
        }
        original = self.center.create_event("fixture-one", "fixture-legacy-read-lock", event)
        self.assertEqual(200, self.request(key="fixture-bound-read-lock")[0])
        counts = lambda: tuple(self.center._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                               for table in ("events", "audit_events", "deliveries", TABLE))
        before = counts()
        other = sqlite3.connect(self.database)
        try:
            # Deterministic: a held writer reservation and zero busy timeout.
            # WAL readers can still observe committed rows without waiting.
            other.execute("BEGIN IMMEDIATE")
            self.center._connection.execute("PRAGMA busy_timeout=0")
            repeated = self.center.create_event("fixture-one", "fixture-legacy-read-lock", event)
            self.assertTrue(repeated["idempotent"])
            self.assertEqual(original["event_id"], repeated["event_id"])
            with self.assertRaises(IdempotencyConflict):
                self.center.create_event("fixture-two", "fixture-bound-read-lock", event)
            self.assertEqual(before, counts())
        finally:
            other.rollback()
            other.close()

    def test_fresh_generic_intake_rechecks_bound_key_after_read_snapshot(self):
        legacy = self.center
        other = NotificationCenter(self.database, TOKENS, default_quiet_hours=[],
                                   bootstrap_store=False, require_existing_store=True)
        begin = legacy._begin_receipt_writer_snapshot
        fired = False

        def between_snapshots():
            nonlocal fired
            self.assertFalse(legacy._connection.in_transaction)
            fired = True
            self.center = other
            try:
                status, result = self.request(key="fixture-between-snapshots")
                self.assertEqual(200, status, result)
            finally:
                self.center = legacy
            begin()

        counts = lambda: tuple(legacy._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                               for table in ("events", "audit_events", "deliveries", TABLE))
        before = counts()
        try:
            with patch.object(legacy, "_begin_receipt_writer_snapshot", side_effect=between_snapshots):
                with self.assertRaises(IdempotencyConflict):
                    legacy.create_event("fixture-two", "fixture-between-snapshots", {
                        "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
                        "kind": "notification", "severity": "notice", "title": "Fixture",
                        "body": "Fixture", "dedup_key": "fixture-between-snapshots",
                    })
            self.assertTrue(fired)
            self.assertEqual((before[0]+1, before[1]+1, before[2], before[3]+1), counts())
        finally:
            self.center = legacy
            other._connection.close()

    def test_generic_intake_does_not_finish_caller_owned_sqlite_transaction(self):
        event = {
            "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
            "kind": "notification", "severity": "notice", "title": "Fixture",
            "body": "Fixture", "dedup_key": "fixture-caller-owned",
        }
        original = self.center.create_event("fixture-one", "fixture-caller-owned", event)
        conn = self.center._connection
        conn.execute("BEGIN IMMEDIATE")
        try:
            repeated = self.center.create_event("fixture-one", "fixture-caller-owned", event)
            self.assertEqual(original["event_id"], repeated["event_id"])
            self.assertTrue(conn.in_transaction)
            with self.assertRaises(IdempotencyConflict):
                self.center.create_event("fixture-one", "fixture-caller-owned", dict(event, body="different"))
            self.assertTrue(conn.in_transaction)
            before = conn.execute("SELECT COUNT(*) FROM events").fetchone()[0]
            import sqlite3
            with self.assertRaisesRegex(sqlite3.OperationalError, "own writer transaction"):
                self.center.create_event("fixture-one", "fixture-caller-owned-fresh", event)
            self.assertTrue(conn.in_transaction)
            self.assertEqual(before, conn.execute("SELECT COUNT(*) FROM events").fetchone()[0])
        finally:
            conn.rollback()

    def test_malformed_marker_bootstrap_retains_reads_but_refuses_keyed_intake(self):
        with self.center._connection:
            self.center._connection.execute("ALTER TABLE events DROP COLUMN progress_receipt_version")
            self.center._connection.execute("ALTER TABLE events ADD COLUMN progress_receipt_version INTEGER")
        self.center._connection.close()
        self.center = NotificationCenter(self.database, TOKENS, default_quiet_hours=[],
                                         require_existing_store=True)
        self.assertIsNotNone(self.center.get_incident(self.incident_id))
        counts = lambda: tuple(self.center._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                               for table in ("events", "audit_events", "deliveries", TABLE))
        before = counts()
        for gate in (None, "v1"):
            status, result = self.request(gate=gate)
            self.assertEqual(500, status, result)
            self.assertNotIn("event_id", result)
            self.assertEqual(before, counts())
        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            self.center.create_event("fixture-one", "fixture-unsafe-intake", {
                "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
                "kind": "notification", "severity": "notice", "title": "Fixture",
                "body": "Fixture", "dedup_key": "fixture-unsafe-intake",
            })
        self.assertEqual(before, counts())

    def test_exact_orphan_blob_receipt_key_is_never_reused(self):
        # SQLite TEXT PRIMARY KEY permits a BLOB with the same UTF-8 bytes.
        # It is corrupt evidence, never authority to return a saved payload.
        cases = (("fixture-blob-v1", "v1"), ("fixture-blob-off", None),
                 ("fixture-blob-generic", "generic"))
        with self.center._connection:
            for key, _ in cases:
                self.center._connection.execute(
                    f"INSERT INTO {TABLE}(idempotency_key,event_id,incident_id,project,"
                    "principal_kind,principal_id,incident_role,request_sha256) VALUES(?,?,?,?,?,?,?,?)",
                    (key.encode("utf-8"), "fixture-orphan", self.incident_id, "fixture",
                     "configured", "fixture-principal-one", "executor", "0" * 64),
                )
        for predicate, params in (
            ("idempotency_key IN (?,CAST(? AS BLOB))", (cases[0][0], cases[0][0])),
            ("idempotency_key=CAST(? AS BLOB)", (cases[0][0],)),
        ):
            plan = self.center._connection.execute(
                f"EXPLAIN QUERY PLAN SELECT 1 FROM {TABLE} WHERE {predicate}", params,
            ).fetchall()
            self.assertTrue(any("SEARCH" in row[3] and f"sqlite_autoindex_{TABLE}_1" in row[3]
                                for row in plan), [tuple(row) for row in plan])
            self.assertFalse(any("SCAN" in row[3] for row in plan), [tuple(row) for row in plan])
        counts = lambda: tuple(self.center._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                               for table in ("events", "audit_events", "deliveries", TABLE))
        for key, gate in cases:
            with self.subTest(gate=gate):
                before = counts()
                if gate == "generic":
                    with self.assertRaises(IdempotencyConflict):
                        self.center.create_event("fixture-two", key, {
                            "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
                            "kind": "notification", "severity": "notice", "title": "Fixture",
                            "body": "Fixture", "dedup_key": key,
                        })
                else:
                    status, result = self.request(gate=gate, key=key)
                    self.assertEqual(409, status, result)
                    self.assertNotIn("event_id", result)
                    self.assertNotIn("payload", result)
                self.assertEqual(before, counts())
                self.assertIsNone(self.center._connection.execute(
                    "SELECT 1 FROM events WHERE idempotency_key=?", (key,),
                ).fetchone())

    def test_untrustworthy_receipt_key_table_preserves_reads_and_refuses_writes(self):
        # A non-PK TEXT affinity column can hold duplicate keys or BLOBs;
        # declared type alone is not proof of exact absence.
        with self.center._connection:
            self.center._connection.execute(f"DROP TABLE {TABLE}")
            self.center._connection.execute(f"CREATE TABLE {TABLE}(idempotency_key TEXT, unexpected TEXT)")
            self.center._connection.executemany(f"INSERT INTO {TABLE}(idempotency_key) VALUES(?)",
                                               [("fixture-held-key",), ("fixture-held-key",),
                                                (b"fixture-nontext-key",)])
        self.center._connection.close()
        self.center = NotificationCenter(self.database, TOKENS, default_quiet_hours=[],
                                         require_existing_store=True)
        self.assertIsNotNone(self.center.get_incident(self.incident_id))
        counts = lambda: tuple(self.center._connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                               for table in ("events", "audit_events", "deliveries", TABLE))
        before = counts()
        for key in ("fixture-held-key", "fixture-nontext-key", "fixture-absent-key"):
            status, result = self.request(gate=None, key=key)
            self.assertEqual(500, status, result)
            self.assertNotIn("event_id", result)
            self.assertEqual(before, counts())
        import sqlite3
        with self.assertRaises(sqlite3.OperationalError):
            self.center.create_event("fixture-one", "fixture-unsafe-intake", {
                "schema": "notify.event.v1", "project": "fixture", "recipient": "fixture",
                "kind": "notification", "severity": "notice", "title": "Fixture",
                "body": "Fixture", "dedup_key": "fixture-unsafe-intake",
            })
        self.assertEqual(before, counts())

    def test_default_off_bootstrap_with_incompatible_receipt_table(self):
        with self.center._connection:
            self.center._connection.execute(f"DROP TABLE {TABLE}")
            self.center._connection.execute(f"CREATE TABLE {TABLE}(idempotency_key TEXT PRIMARY KEY, unexpected TEXT)")
        self.center._connection.close()
        self.center = NotificationCenter(self.database, TOKENS, default_quiet_hours=[],
                                         require_existing_store=True)
        self.assertIsNotNone(self.center.get_incident(self.incident_id))
        self.assertEqual(500, self.request()[0])
        self.assertEqual(200, self.request(gate=None)[0])
        with self.center._connection:
            self.center._connection.execute(f"INSERT INTO {TABLE}(idempotency_key) VALUES('fixture-held-key')")
        status, result = self.request(gate=None, key="fixture-held-key")
        self.assertEqual(409, status, result)
        self.assertNotIn("event_id", result)

    def test_exact_bound_retry_at_whitespace_truncation_boundary(self):
        body = dict(PROGRESS, step="a" * 127 + " " + "z")
        status, first = self.request(body=body)
        self.assertEqual(200, status, first)
        self.reattach()
        before = self.counts()
        status, repeated = self.request(body=body)
        self.assertEqual(200, status, repeated)
        self.assertEqual(first["payload"], repeated["payload"])
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual(before, self.counts())

    def test_exact_direct_bound_retry_at_whitespace_truncation_boundary(self):
        # The HTTP workflow applies its first bounds before reaching core;
        # direct authenticated core admission must obey the same receipt contract.
        body = dict(PROGRESS, step="a" * 127 + " " + "z")
        first = self.center.record_health_progress(
            self.incident_id, "fixture-label", body, "fixture-direct-bound",
            receipt_token="fixture-one", receipt_version="v1",
        )
        self.reattach()
        before = self.counts()
        repeated = self.center.record_health_progress(
            self.incident_id, "fixture-label", body, "fixture-direct-bound",
            receipt_token="fixture-one", receipt_version="v1",
        )
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(first["payload"], repeated["payload"])
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual(before, self.counts())

    def test_bound_receipt_survives_ordinary_legacy_prose_compaction(self):
        from notification_center.history_compaction import compact_event_details, ARCHIVED
        status, first = self.request()
        self.assertEqual(200, status, first)
        with self.center._connection:
            self.center._connection.execute("UPDATE incidents SET state='resolved',updated_at=0,resolved_at=0 WHERE id=?", (self.incident_id,))
            self.center._connection.execute("UPDATE events SET created_at=0 WHERE incident_id=?", (self.incident_id,))
            self.center._connection.execute("UPDATE deliveries SET status='cancelled' WHERE incident_id=?", (self.incident_id,))
            self.center._connection.execute("UPDATE human_requests SET state='cancelled',task_control_state='clear' WHERE incident_id=?", (self.incident_id,))
        before = self.counts()
        result = compact_event_details(self.center._connection, cutoff=1)
        self.assertGreater(result["compacted"], 0)
        legacy = self.center._connection.execute("SELECT payload_json FROM events WHERE idempotency_key='fixture-intake'").fetchone()
        self.assertEqual(ARCHIVED, json.loads(legacy[0])["body"])
        status, repeated = self.request()
        self.assertEqual(200, status, repeated)
        self.assertEqual(first["payload"], repeated["payload"])
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual(before, self.counts())

    def test_bound_receipt_survives_retention_apply_and_reopen(self):
        from notification_center.retention import RetentionWorker

        status, first = self.request()
        self.assertEqual(200, status, first)
        self.reattach()
        connection = self.center._connection
        with connection:
            connection.execute("UPDATE incidents SET state='resolved',updated_at=0,resolved_at=0 WHERE id=?", (self.incident_id,))
            connection.execute("UPDATE audit_events SET created_at=0 WHERE incident_id=?", (self.incident_id,))
            connection.execute("UPDATE deliveries SET status='cancelled' WHERE incident_id=?", (self.incident_id,))
            connection.execute("UPDATE human_requests SET state='cancelled',task_control_state='clear' WHERE incident_id=?", (self.incident_id,))

        def evidence():
            db = self.center._connection
            event = db.execute(
                "SELECT event_id, progress_receipt_version, payload_json, payload_sha256 "
                "FROM events WHERE idempotency_key=?", ("fixture-progress-http",),
            ).fetchone()
            receipt = db.execute(
                f"SELECT * FROM {TABLE} WHERE idempotency_key=?", ("fixture-progress-http",),
            ).fetchone()
            return tuple(event), tuple(receipt)

        before = self.counts()
        original = evidence()
        self.assertEqual("v1", original[0][1])
        result = RetentionWorker(connection, retention_days=7).run_batch(now=10 * 86400, dry_run=False)
        self.assertGreater(result.deleted, 0)
        self.assertEqual((before[0], before[1] - result.deleted, before[2], before[3]), self.counts())
        self.reopen()
        self.assertNotIn("observe", self.center._health_plan_candidates(self.incident_id))
        self.assertEqual(original, evidence())
        after_retention = self.counts()
        status, repeated = self.request()
        self.assertEqual(200, status, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual(first["payload"], repeated["payload"])
        self.assertEqual(after_retention, self.counts())
        self.assertEqual(original, evidence())

    def test_missing_or_corrupt_bound_payload_hash_never_replays(self):
        self.assertEqual(200, self.request()[0])
        before = self.counts()
        row = self.center._connection.execute(
            "SELECT payload_sha256 FROM events WHERE idempotency_key=?", ("fixture-progress-http",)).fetchone()
        self.assertTrue(row[0])
        for bad in (None, "0" * 64):
            with self.subTest(bad=bad), self.center._connection:
                self.center._connection.execute(
                    "UPDATE events SET payload_sha256=? WHERE idempotency_key=?", (bad, "fixture-progress-http"))
            status, result = self.request()
            self.assertEqual(409, status, result)
            self.assertNotIn("event_id", result)
            self.assertEqual(409, self.request(gate=None)[0])
            self.assertEqual(before, self.counts())

    def test_default_off_legacy_unbound_same_bundle_is_unchanged(self):
        before = self.counts()
        status, first = self.request(gate=None)
        self.assertEqual(200, status, first)
        status, repeated = self.request(gate=None)
        self.assertEqual(200, status, repeated)
        self.assertTrue(repeated["idempotent"])
        self.assertEqual(first["event_id"], repeated["event_id"])
        self.assertEqual((before[0]+1, before[1]+1, before[2], before[3]), self.counts())
        self.assertIsNone(self.center._connection.execute(
            "SELECT progress_receipt_version FROM events WHERE idempotency_key=?", ("fixture-progress-http",)).fetchone()[0])
        self.assertEqual(200, self.request(body=dict(PROGRESS, progress_receipt_version="v1"))[0])
        self.assertEqual(200, self.request(body=dict(PROGRESS, progress_receipt_version="v1"), gate=None,
                                           key="fixture-legacy-new")[0])
        self.assertIsNone(self.center._connection.execute(
            "SELECT progress_receipt_version FROM events WHERE idempotency_key=?", ("fixture-legacy-new",)).fetchone()[0])
        self.assertEqual(before[3], self.counts()[3])
        self.reattach()
        settled = self.counts()
        status, replay = self.request()
        self.assertEqual(200, status, replay)
        self.assertEqual(first["event_id"], replay["event_id"])
        self.assertTrue(replay["idempotent"])
        self.assertEqual(settled, self.counts())

    def test_failed_audit_rolls_back_event_and_new_receipt(self):
        before = self.counts()
        with patch.object(self.center, "_audit", side_effect=RuntimeError("fixture rollback")):
            status, failed = self.request()
        self.assertEqual(500, status, failed)
        self.assertEqual(before, self.counts())
        result = self.request()
        self.assertEqual(200, result[0], result[1])
        self.assertEqual((before[0]+1, before[1]+1, before[2], before[3]+1), self.counts())

    def test_enabled_missing_schema_fails_closed_but_off_legacy_works(self):
        with self.center._connection:
            self.center._connection.execute(f"DROP TABLE {TABLE}")
            self.center._connection.execute("ALTER TABLE events DROP COLUMN progress_receipt_version")
        self.reopen()
        status, result = self.request()
        self.assertIn(status, (500, 503), result)
        self.assertNotIn("event_id", result)
        status, result = self.request(gate=None)
        self.assertEqual(200, status, result)
        self.assertEqual(200, self.request(gate=None)[0])
