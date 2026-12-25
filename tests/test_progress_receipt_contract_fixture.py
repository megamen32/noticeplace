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
        self.assertEqual(400, status, fresh)
        self.assertEqual(before, self.counts())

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
        self.assertEqual(400, self.request()[0])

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
