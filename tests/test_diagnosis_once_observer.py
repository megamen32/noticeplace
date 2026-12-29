"""A bounded observer must finish the same diagnosis after a worker restart.

Uses real SQLite queues/workers and signed Hub adapter serialization. Provider
responses are isolated fixtures; no person receives a message. Expected <10s.
"""
import json
from pathlib import Path
import time
import unittest
from unittest.mock import patch

import test_diagnosis_once_outcome as fixture
import test_health_profile_target as profile_fixture
from notification_center import agent_job_helper
from notification_center.core import NotificationCenter
from notification_center.gptadmin_agent import GptAdminAgentJobAdapter
from notification_center.http_api import DeliveryWorker


class DiagnosisObserverTests(unittest.TestCase):
    def setUp(self):
        self.case = fixture.DiagnosisOnceOutcomeTests()
        self.case.setUp()
        self.addCleanup(self.case.doCleanups)
        self.native = {**self.case.native, "operation_id": "fixture-original-operation",
                       "input_id": "fixture-original-input", "native_receipt_id": "fixture-native-message"}
        self.events = []
        self.hub_status = "completed"
        self.next_result = {**self.native, "awaiting_executor": True, "native_status": "running", "diagnosis": ""}

    @property
    def center(self):
        return self.case.center

    def adapter(self, *, fail=False):
        def transport(request, **_):
            if fail:
                raise TimeoutError("isolated observer transport failure")
            if request.get_method() == "POST":
                self.events.append(json.loads(request.data))
                return fixture.Response({"status": "accepted", "job_id": "fixture-hub-job"}, 202)
            return fixture.Response({"status": self.hub_status, "job_id": "fixture-hub-job",
                                     "route_id": "notify-health-diagnosis",
                                     "result": {"stdout": json.dumps(self.next_result)}})
        return GptAdminAgentJobAdapter("health-diagnosis",
            "https://mcp.bezrabotnyi.com/webhooks/v1/notify-health-diagnosis",
            "fixture-secret", runner=transport, poll_interval_seconds=0, sleeper=lambda _: None)

    def rows(self):
        return [dict(row) for row in self.center._connection.execute(
            "SELECT * FROM deliveries WHERE incident_id=? AND json_extract(target_json,'$.diagnosis_observer.schema')=? ORDER BY created_at,rowid",
            (self.case.incident, "notify.diagnosis-observer.v1"))]

    def deliver(self, delivery_id, *, fail=False):
        claims = self.center.claim_due_deliveries(now_epoch=time.time()+4000,
            channel_group="agent", delivery_id=delivery_id)
        self.assertEqual(1, len(claims))
        worker = DeliveryWorker(self.center, None, agent_jobs={"health-diagnosis": self.adapter(fail=fail)})
        worker.deliver(claims[0])

    def first_pending(self):
        self.deliver(self.case.created["agent_job_delivery_id"])
        self.assertEqual([], self.case.outcome_rows(), "a pending diagnostic turn is not a terminal Telegram result")
        rows = self.rows()
        self.assertEqual(1, len(rows), "pending receipt must durably schedule one read-only observer")
        self.assertGreater(rows[0]["due_at"], time.time())
        return rows[0]

    def test_pending_restart_terminal_keeps_original_identity_and_one_final_card(self):
        observer = self.first_pending()
        old_connection = self.center._connection
        old_connection.close()
        self.case.center = NotificationCenter(Path(self.case.tmp.name)/"state.sqlite", {
            "fixture": {"project": "fixture", "max_severity": "emergency", "agent_jobs": ["health-diagnosis"]}},
            default_quiet_hours=[])
        self.addCleanup(self.center._connection.close)
        self.center.record_health_agent_session(self.case.incident, "later-native-session", "", "opencode",
            "fixture-later-session", "https://agent.bezrabotnyi.com", stage="health-diagnosis", model="other/model")
        self.next_result = self.native
        self.deliver(observer["id"])
        self.assertEqual(2, len(self.events))
        observed = self.events[-1]["diagnosis_observer"]
        self.assertEqual("fixture-original-operation", observed["operation_id"])
        self.assertEqual("fixture-session", observed["session_id"])
        self.assertNotEqual(self.events[0]["attempt_id"], self.events[-1]["attempt_id"])
        self.assertEqual(1, len(self.case.outcome_rows()))
        card = self.center.delivery_payload(self.case.outcome_rows()[0])
        self.assertEqual("fixture-session", card["ai_session"]["session_id"])
        final = self.center._connection.execute(
            "SELECT payload_json FROM audit_events WHERE incident_id=? AND type='health.diagnosis_once_result'",
            (self.case.incident,)).fetchall()
        self.assertEqual(1, len(final))
        self.assertEqual(self.case.created["agent_job_delivery_id"], json.loads(final[0][0])["delivery_id"])
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=time.time()+4000, channel_group="agent"))

    def test_pending_and_terminal_replays_do_not_create_more_rounds_or_cards(self):
        observer = self.first_pending()
        payload = self.center.delivery_payload(observer)
        receipt = self.adapter().send(payload, observer["delivery_key"])
        for _ in range(2):
            self.center.record_agent_job_result(self.case.incident, observer["id"], "health-diagnosis", receipt, payload.get("health_context"))
        self.assertEqual(2, len(self.rows()))
        self.assertEqual([], self.case.outcome_rows())
        self.next_result = self.native
        receipt = self.adapter().send(payload, observer["delivery_key"])
        for _ in range(2):
            self.center.record_agent_job_result(self.case.incident, observer["id"], "health-diagnosis", receipt, payload.get("health_context"))
        self.assertEqual(1, len(self.case.outcome_rows()))
        # A late pending result cannot reopen a completed observation chain.
        self.next_result = {**self.native, "awaiting_executor": True, "native_status": "running"}
        late = self.adapter().send(payload, observer["delivery_key"])
        self.center.record_agent_job_result(self.case.incident, observer["id"], "health-diagnosis", late, payload.get("health_context"))
        self.assertEqual(2, len(self.rows()))
        self.assertEqual(1, len(self.case.outcome_rows()))
        self.assertTrue(all(row["status"] == "cancelled" for row in self.rows()))

    def test_transport_failure_retries_same_observer_key_without_launch_failure_signal(self):
        observer = self.first_pending()
        self.deliver(observer["id"], fail=True)
        row = self.rows()[0]
        self.assertEqual("queued", row["status"])
        self.assertEqual(observer["delivery_key"], row["delivery_key"])
        self.assertGreater(row["due_at"], time.time())
        self.assertEqual(1, len(self.rows()))
        self.assertEqual([], self.case.outcome_rows())
        failures = self.center._connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE incident_id=? AND type='agent_job_failed'", (self.case.incident,)).fetchone()[0]
        self.assertEqual(0, failures)

    def test_forged_observer_target_without_persisted_admission_is_denied(self):
        binding = {"schema": "notify.diagnosis-observer.v1", "incident_id": self.case.incident,
                   "original_delivery_id": self.case.created["agent_job_delivery_id"],
                   "operation_id": "forged-operation", "harness": "opencode", "session_id": "someone-elses-session",
                   "model": self.native["model"], "generation": 1}
        self.assertIsNone(self.center._schedule_delivery(self.case.incident, "gptadmin.agent:health-diagnosis",
            "forged-observer", time.time(), {"diagnosis_observer": binding}))

    def test_terminal_readback_still_obeys_mute(self):
        observer = self.first_pending()
        self.center.set_incident_notifications_muted(self.case.incident, True, "fixture-owner")
        self.next_result = self.native
        self.deliver(observer["id"])
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))

    def test_wrong_observer_model_cannot_finish_the_original_diagnosis(self):
        observer = self.first_pending()
        self.next_result = {**self.native, "model": "different/model"}
        self.deliver(observer["id"])
        self.assertEqual([], self.case.outcome_rows())
        self.assertEqual(2, len(self.rows()))
        next_binding = json.loads(self.rows()[1]["target_json"])["diagnosis_observer"]
        self.assertEqual(self.native["model"], next_binding["model"])

    def test_failed_observer_process_is_a_readback_failure_not_a_new_launch_failure(self):
        observer = self.first_pending()
        self.center.record_agent_job_result(self.case.incident, observer["id"], "health-diagnosis",
            {"status": "failed", "job_id": "confirmed-failed-observer", "agent_receipt": {}})
        self.assertEqual(2, len(self.rows()))
        self.assertEqual([], self.case.outcome_rows())
        self.assertEqual(0, self.center._connection.execute(
            "SELECT COUNT(*) FROM audit_events WHERE incident_id=? AND type='agent_job_failed'", (self.case.incident,)).fetchone()[0])

    def test_observer_channel_is_unknown_to_legacy_workers(self):
        observer = self.first_pending()
        self.assertEqual("gptadmin.agent:health-diagnosis-observer-v1", observer["channel"])

    def test_worker_finishes_failed_read_attempt_without_launch_failure_neighbours(self):
        observer = self.first_pending()
        self.hub_status = "failed"
        self.next_result = {}
        with patch.object(self.center, "complete_delivery", wraps=self.center.complete_delivery) as completed:
            self.deliver(observer["id"])
        self.assertEqual("sent", self.rows()[0]["status"])
        self.assertEqual(2, len(self.rows()))
        self.assertEqual("queued", self.rows()[1]["status"])
        self.assertEqual([], self.case.outcome_rows())
        self.assertIs(completed.call_args.kwargs.get("schedule_failure_neighbours"), False)


class DiagnosisObserverHelperTests(unittest.TestCase):
    def binding(self):
        return {"schema": "notify.diagnosis-observer.v1", "incident_id": "inc-fixture",
                "original_delivery_id": "dlv-fixture", "operation_id": "original-operation",
                "harness": "opencode", "session_id": "ses-fixture", "model": "minimax-coding-plan/MiniMax-M4",
                "input_id": "in-fixture", "native_receipt_id": "receipt-fixture", "generation": 1}

    def run_observer(self, base, runner, *, binding=None, mode="diagnosis_once"):
        event = {"schema": "notify.agent-job.v1", "job_id": "health-diagnosis", "attempt_id": "observer-transport-round",
                 "incident": {"id": "inc-fixture", "project": "fixture-project"},
                 "health": {"incident_model": "herder/project-route"},
                 "diagnosis_observer": self.binding() if binding is None else binding}
        profile = {"url": base+"/api/sessions/new-or-resume", "harness": "opencode", "name": "fixture",
                   "cwd": "/fixture/accepted-workspace", "mode": "queue", "instruction": "Read the accepted result.",
                   "execution_mode": mode, "health_launch_token": "fixture-health-launch"}
        with patch.object(agent_job_helper, "_load_health_callback", return_value=(base, "fixture-callback")) as callback:
            result = agent_job_helper.run_profile("health-diagnosis", event, Path("unused"), runner=runner, profile_override=profile)
        return result, callback

    def test_observer_reads_exact_accepted_turn_without_launch_callback_or_autopilot(self):
        with profile_fixture.health_facade() as (base, runner, calls, off_target, state):
            state.update(admitted=True, operation_id="original-operation")
            result, callback = self.run_observer(base, runner)
        self.assertEqual([], [(method, path) for method, path, _ in calls if method != "GET"])
        callback.assert_not_called()
        self.assertEqual("original-operation", result["operation_id"])
        self.assertEqual("in-fixture", result["input_id"])
        self.assertEqual("receipt-fixture", result["native_receipt_id"])
        self.assertFalse(result.get("awaiting_executor", False))
        self.assertFalse(result["created"])
        self.assertEqual([], off_target)

    def test_missing_ledger_readback_stays_pending_without_admission_fallback(self):
        with profile_fixture.health_facade(fail_observation=True) as (base, runner, calls, off_target, state):
            state.update(admitted=True, operation_id="original-operation")
            result, callback = self.run_observer(base, runner)
        self.assertTrue(result["awaiting_executor"])
        self.assertEqual("ses-fixture", result["session_id"])
        self.assertEqual("original-operation", result["operation_id"])
        self.assertEqual([], [(method, path) for method, path, _ in calls if method != "GET"])
        callback.assert_not_called()

    def test_observer_rejects_wrong_protected_mode_and_incident_before_io(self):
        for changed, mode in (({}, "repair"), ({"incident_id": "another-incident"}, "diagnosis_once")):
            with self.subTest(mode=mode, changed=changed), profile_fixture.health_facade() as (base, runner, calls, _, _):
                with self.assertRaises((RuntimeError, ValueError)):
                    self.run_observer(base, runner, binding={**self.binding(), **changed}, mode=mode)
                self.assertEqual([], calls)

    def test_observer_keeps_human_stop_without_a_new_signal_or_native_input(self):
        with profile_fixture.health_facade(stopped=True) as (base, runner, calls, _, state):
            state.update(admitted=True, operation_id="original-operation")
            result, callback = self.run_observer(base, runner)
        self.assertTrue(result["human_held"])
        self.assertEqual("original-operation", result["operation_id"])
        self.assertEqual("ses-fixture", result["session_id"])
        self.assertEqual(["GET"], [method for method, _, _ in calls])
        callback.assert_not_called()

    def test_partial_initial_proof_keeps_a_valid_pending_identity(self):
        from notification_center.health_workflow import bounded_diagnosis_once_receipt
        with profile_fixture.health_facade() as (base, runner, calls, _, _):
            def partial(request, **options):
                with runner(request, **options) as response:
                    body = json.loads(response.read())
                if "/progress?" in request.full_url:
                    body["diagnosis"].pop("nativeReceiptId")
                return fixture.Response(body)
            result = profile_fixture.run_fixture(base, partial, mode="diagnosis_once")
        self.assertTrue(result["awaiting_executor"])
        self.assertTrue(bounded_diagnosis_once_receipt(result), "partial readback must not poison the durable pending binding")
        self.assertFalse(result.get("input_id"))
        self.assertFalse(result.get("native_receipt_id"))
        self.assertEqual(1, sum(method == "POST" for method, _, _ in calls))


if __name__ == "__main__":
    unittest.main()
