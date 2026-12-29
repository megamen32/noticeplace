import unittest
import sqlite3
import json
from unittest.mock import patch

from notification_center.retention import RetentionWorker
from notification_center.http_api import DeliveryWorker

from notification_center.reconciliation_policy import reconciliation_decision


class ReconciliationPolicyTests(unittest.TestCase):
    def test_backoff_and_terminal_deadline(self):
        self.assertEqual((True, 5), reconciliation_decision(0, 0, 0))
        self.assertEqual((False, 30), reconciliation_decision(0, 4, 1))
        self.assertEqual((True, 30), reconciliation_decision(0, 5, 1))
        self.assertEqual((True, 300), reconciliation_decision(0, 35, 2))
        self.assertEqual((True, 3600), reconciliation_decision(0, 335, 3))
        self.assertEqual((False, 0), reconciliation_decision(0, 86400, 5))

    def test_old_storm_audits_are_deleted_in_bounded_repeatable_batches(self):
        db = sqlite3.connect(":memory:")
        db.execute("CREATE TABLE incidents(id TEXT PRIMARY KEY, state TEXT)")
        db.execute("CREATE TABLE audit_events(id TEXT PRIMARY KEY, incident_id TEXT, created_at REAL, type TEXT)")
        db.execute("CREATE TABLE runtime_settings(key TEXT PRIMARY KEY, value TEXT, updated_at REAL)")
        db.execute("CREATE TABLE deliveries(id TEXT, incident_id TEXT, status TEXT)")
        db.execute("CREATE TABLE human_requests(incident_id TEXT, state TEXT, task_control_state TEXT, task_control_kind TEXT, task_resume_ref TEXT)")
        db.executemany("INSERT INTO audit_events VALUES(?,?,?,?)",
                       ((str(i), None, 1, "delivery_reconciliation_pending") for i in range(200_000)))
        worker = RetentionWorker(db, batch_size=100, retention_days=7)
        self.assertEqual(100, worker.run_batch(now=8 * 86400, dry_run=False).deleted)
        self.assertEqual(199_900, db.execute("SELECT count(*) FROM audit_events").fetchone()[0])
        self.assertEqual(100, worker.run_batch(now=8 * 86400, dry_run=False).deleted)
        self.assertEqual(199_800, db.execute("SELECT count(*) FROM audit_events").fetchone()[0])

    def test_1800_pending_deliveries_reconcile_sparsely_then_close_unconfirmed(self):
        class Center:
            def __init__(self):
                self.rows = {str(i): {"id": str(i), "created_at": 0, "channel": "gptadmin.agent:test",
                                      "delivery_key": str(i), "result_json": None, "status": "reconciliation_pending"}
                             for i in range(1800)}
                self.audit = 0

            def reconciliation_pending_deliveries(self, limit, channels):
                result = []
                for row in self.rows.values():
                    if row["status"] != "reconciliation_pending":
                        continue
                    old = json.loads(row["result_json"] or "{}")
                    due_at = old.get("_reconciliation", {}).get("next_at", 0)
                    if due_at <= clock[0]:
                        result.append(dict(row))
                    if len(result) >= limit:
                        break
                return result

            def delivery_payload(self, row):
                return {}

            def complete_delivery(self, key, outcome, reason, **kwargs):
                row = self.rows[key]
                if kwargs.get("terminal_reconciliation"):
                    self.terminal_reconciliations += 1
                row["status"] = outcome
                row["result_json"] = json.dumps(kwargs.get("result") or {})
                self.audit += 1

        class Adapter:
            calls = 0
            def reconcile(self, payload, key, previous):
                self.calls += 1
                return {"outcome": "reconciliation_pending", "reason": "not visible"}

        center, adapter = Center(), Adapter()
        center.terminal_reconciliations = 0
        worker = DeliveryWorker.__new__(DeliveryWorker)
        worker._center = center
        worker._call_adapters = {}
        worker._message_adapters = {}
        worker._agent_jobs = {"test": adapter}
        worker._matrix_call = None
        clock = [0]
        with patch("notification_center.http_api.time.time", side_effect=lambda: clock[0]):
            for clock[0] in (0, 4, 5, 34, 35, 334, 335, 3934, 3935, 7534, 7535, 86400):
                while worker.reconcile_pending(limit=100):
                    pass
        self.assertEqual(1800, sum(r["status"] == "failed" for r in center.rows.values()))
        self.assertEqual(1800, center.terminal_reconciliations)
        self.assertEqual(0, sum(r["status"] == "sent" for r in center.rows.values()))
        self.assertLessEqual(center.audit, 1800 * 7)

