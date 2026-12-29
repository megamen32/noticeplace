import unittest
import sqlite3
import json
from unittest.mock import patch

from notification_center.retention import RetentionWorker
from notification_center.http_api import DeliveryWorker

from notification_center.reconciliation_policy import reconciliation_decision


class ReconciliationPolicyTests(unittest.TestCase):
    def test_call_chain_max_age_is_one_hour_and_inclusive_at_expiry(self):
        from notification_center.call_outcomes import call_chain_is_fresh, next_action
        self.assertTrue(call_chain_is_fresh(100, 3699, 3600))
        self.assertFalse(call_chain_is_fresh(100, 3700, 3600))
        self.assertEqual('stop', next_action('open', 'failed', {'outcome':'unconfirmed'}, False, 86400, 0, True))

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

            def reconciliation_pending_deliveries(self, limit, channels, now=None):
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
                row["status"] = outcome
                row["result_json"] = json.dumps(kwargs.get("result") or {})
                self.audit += 1

        class Adapter:
            calls = 0
            def reconcile(self, payload, key, previous):
                self.calls += 1
                return {"outcome": "reconciliation_pending", "reason": "not visible"}

        center, adapter = Center(), Adapter()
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
        self.assertEqual(0, sum(r["status"] == "sent" for r in center.rows.values()))
        self.assertLessEqual(center.audit, 1800 * 7)

    def test_real_center_returns_due_rows_even_when_oldest_twenty_are_waiting(self):
        from notification_center.core import NotificationCenter
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            center = NotificationCenter(Path(tmp) / 'db',
                {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
            event = {'schema':'notify.event.v1','project':'test','recipient':'fixture','kind':'incident',
                     'severity':'critical','title':'fixture','body':'fixture','dedup_key':'fixture'}
            incident = center.create_event('producer', 'fixture', event)['incident_id']
            ids = [center._schedule_delivery(incident, 'gptadmin.agent:test', f'fixture-{i}', 0, {})
                   for i in range(21)]
            with center._connection:
                for index, delivery_id in enumerate(ids):
                    center._connection.execute(
                        "UPDATE deliveries SET status='reconciliation_pending',created_at=100,updated_at=?,result_json=? WHERE id=?",
                        (100 + index, json.dumps({'_reconciliation': {'checks': 1,
                            'next_at': 900 if index < 20 else 200}}), delivery_id))
            rows = center.reconciliation_pending_deliveries(1, ['gptadmin.agent:test'], now=300)
            self.assertEqual([ids[-1]], [row['id'] for row in rows])

    def test_expired_delivery_without_any_reconcile_adapter_closes_without_followup(self):
        from notification_center.core import NotificationCenter
        from pathlib import Path
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            center = NotificationCenter(Path(tmp) / 'db',
                {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
            event = {'schema':'notify.event.v1','project':'test','recipient':'fixture','kind':'incident',
                     'severity':'critical','title':'fixture','body':'fixture','dedup_key':'fixture'}
            created = center.create_event('producer', 'fixture', event)
            incident, delivery_id = created['incident_id'], created['initial_delivery_id']
            with center._connection:
                center._connection.execute("UPDATE deliveries SET status='reconciliation_pending',created_at=1,result_json='{}' WHERE id=?",(delivery_id,))
            worker = DeliveryWorker.__new__(DeliveryWorker)
            worker._center, worker._call_adapters, worker._message_adapters = center, {}, {}
            worker._agent_jobs, worker._matrix_call = {}, None
            with patch('notification_center.http_api.time.time', return_value=90000):
                self.assertEqual(1, worker.reconcile_pending())
            self.assertEqual('failed', center._connection.execute('SELECT status FROM deliveries WHERE id=?',(delivery_id,)).fetchone()[0])
            self.assertEqual(0, center._connection.execute("SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:calls-missed'").fetchone()[0])



class AgentJobCadenceTests(unittest.TestCase):
    def test_running_agent_job_is_read_every_few_seconds_within_a_day(self):
        from notification_center.reconciliation_policy import AGENT_JOB_DELAYS
        created = 1000.0
        for checks in range(1, 200):
            due_at = created + AGENT_JOB_DELAYS[0] * checks
            self.assertEqual((False, 5), reconciliation_decision(created, due_at - 1, checks, AGENT_JOB_DELAYS))
            self.assertEqual((True, 5), reconciliation_decision(created, due_at, checks, AGENT_JOB_DELAYS))
        self.assertEqual((False, 0), reconciliation_decision(created, created + 86400, 3, AGENT_JOB_DELAYS))

    def test_message_and_call_readback_keeps_the_long_pause(self):
        self.assertEqual((False, 300), reconciliation_decision(0.0, 30.0, 2))
