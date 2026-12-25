"""Private synthetic contract fixture: no sockets or external delivery."""

import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.health_workflow import HealthWorkflow
from notification_center.http_api import build_handler


class ProgressReceiptContractFixture(unittest.TestCase):
    def test_exact_authenticated_progress_receipt_after_reattach_and_reopen(self):
        scope = {"project": "fixture", "max_severity": "critical", "incident_role": "executor"}
        tokens = {"fixture-one": dict(scope, principal_id="fixture-principal-one")}
        plans = [{"plan_id": name, "title": name, "summary": name, "step": name}
                 for name in ("observe", "repair", "verify")]
        progress = {"plan_id": "observe", "step": "inspect", "evidence_refs": ["fixture evidence"],
                    "progress_fingerprint": "fixture-fingerprint", "actor": "fixture-label"}

        def request(center, incident_id):
            with patch.dict(os.environ, {}, clear=True):
                cls = build_handler(center, "fixture-probe", "fixture-mcp")
            request = cls.__new__(cls)
            request.path = f"/v1/incidents/{incident_id}/health/progress"
            body = json.dumps(progress).encode()
            request.headers = {"Authorization": "Bearer fixture-one", "Content-Length": str(len(body)),
                               "Idempotency-Key": "fixture-progress-http"}
            request.rfile = io.BytesIO(body)
            replies = []
            request._reply = lambda status, payload: replies.append((int(status), payload))
            request.do_POST()
            self.assertEqual(len(replies), 1)
            return replies[0]

        def counts(center, incident_id):
            return tuple(center._connection.execute(f"SELECT COUNT(*) FROM {table} WHERE incident_id=?",
                                                    (incident_id,)).fetchone()[0]
                         for table in ("events", "audit_events", "deliveries"))

        with tempfile.TemporaryDirectory() as tmp:
            database = Path(tmp) / "fixture.sqlite3"
            center = NotificationCenter(database, tokens, default_quiet_hours=[])
            try:
                workflow = HealthWorkflow(center, callback_secret="x" * 32)
                incident_id = workflow.intake_signal("fixture-one", "fixture-intake", {
                    "project": "fixture", "recipient": "fixture", "severity": "notice",
                    "title": "Fixture", "body": "Fixture body", "dedup_key": "fixture-health",
                    "source_id": "fixture-source", "host_id": "fixture-host", "signal_type": "fixture",
                })["incident_id"]
                workflow.attach_plans(incident_id, "fixture-plans-initial", plans, actor="fixture-owner")
                center.record_health_plan_selection(incident_id, "observe", "fixture-owner", "fixture-choice")
                status, first = request(center, incident_id)
                self.assertEqual(status, 200, first)
                self.assertFalse(first["idempotent"])
                workflow.attach_plans(incident_id, "fixture-plans-replacement",
                                      [dict(plan, plan_id="new-" + plan["plan_id"]) for plan in plans],
                                      actor="fixture-owner")
                before = counts(center, incident_id)
            finally:
                center._connection.close()
            reopened = NotificationCenter(database, tokens, default_quiet_hours=[],
                                          bootstrap_store=False, require_existing_store=True)
            try:
                self.assertNotIn("observe", reopened._health_plan_candidates(incident_id))
                status, repeated = request(reopened, incident_id)
                self.assertEqual(before, counts(reopened, incident_id))
                self.assertEqual(status, 200, repeated)
                self.assertTrue(repeated["idempotent"])
                self.assertEqual(first["event_id"], repeated["event_id"])
                self.assertEqual(first["payload"], repeated["payload"])
            finally:
                reopened._connection.close()
