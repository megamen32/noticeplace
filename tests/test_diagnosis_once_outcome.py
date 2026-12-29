"""Diagnosis-only receipts must stay visible without pretending repair succeeded.

Targeted integration: real adapter, SQLite workflow, queue and Telegram formatter.
Expected 3 seconds; emergency bound 30 seconds. All HTTP providers are fixtures.
"""
import hashlib
import hmac
import json
from pathlib import Path
import tempfile
import time
import unittest
import urllib.parse
from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.gptadmin_agent import GptAdminAgentJobAdapter
from notification_center.http_api import DeliveryWorker, TelegramSender
from notification_center.telegram_interactions import TelegramActionCodec


class Response:
    def __init__(self, value, status=200):
        self.status = status
        self.body = json.dumps(value, ensure_ascii=False).encode()
    def __enter__(self): return self
    def __exit__(self, *_): pass
    def read(self, *_): return self.body


class DiagnosisOnceOutcomeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        modes = patch.dict("os.environ", {"TELEGRAM_ACTIVE_MODES_JSON": '["decisions","notify"]'})
        modes.start()
        self.addCleanup(modes.stop)
        self.center = NotificationCenter(Path(self.tmp.name) / "state.sqlite", {
            "fixture": {"project": "fixture", "max_severity": "emergency",
                        "agent_jobs": ["health-diagnosis"]},
            "quiet": {"project": "fixture", "max_severity": "emergency",
                      "agent_jobs": ["health-diagnosis"], "suppress_owner_delivery": True},
        }, default_quiet_hours=[])
        self.addCleanup(self.center._connection.close)
        self.event = {
            "schema": "notify.event.v1", "project": "fixture", "recipient": "me",
            "kind": "incident", "severity": "important", "title": "Сервис недоступен",
            "body": "Изолированная проверка маршрута.", "dedup_key": "route",
            "event_type": "health.degraded", "source_id": "fixture-source",
            "host_id": "fixture-host", "signal_type": "https", "correlation_id": "fixture-episode",
        }
        self.created = self.center.create_event("fixture", "episode", self.event)
        self.incident = self.created["incident_id"]
        self.assertIsNone(self.created["initial_delivery_id"])
        self.native = {
            "status": "completed", "profile": "health-diagnosis",
            "path": "diagnosis-once", "execution_mode": "diagnosis_once",
            "session_id": "fixture-session", "harness": "opencode",
            "operation_id": "fixture-original-operation", "input_id": "fixture-original-input", "native_receipt_id": "fixture-native-message",
            "model": "opencodex/gpt-5.6-sol", "created": True,
            "delivery": "accepted", "observer_only": True, "resolved": False,
            "autopilot_armed": False, "automatic_continuation": False,
            "native_status": "idle", "notify_user": True,
            "capability_limitation": "Автоматическое продолжение OpenCode недоступно; разрешён один диагностический проход без исправлений.",
            "diagnosis": "Найден недоступный маршрут. secret=must-not-leak",
            "evidence_refs": ["fixture:route-check"],
            "notification_reason": "Завершена только диагностика; автоматическое исправление недоступно.",
        }

    def consume(self, native=None):
        native = self.native if native is None else native
        responses = iter([
            Response({"status": "accepted", "job_id": "fixture-hub-job"}, 202),
            Response({"status": "completed", "job_id": "fixture-hub-job",
                      "route_id": "notify-health-diagnosis",
                      "result": {"stdout": json.dumps(native, ensure_ascii=False)}}),
        ])
        requests = []
        def transport(request, **_):
            requests.append(request)
            return next(responses)
        adapter = GptAdminAgentJobAdapter(
            "health-diagnosis",
            "https://mcp.bezrabotnyi.com/webhooks/v1/notify-health-diagnosis",
            "fixture-secret", runner=transport, poll_interval_seconds=0,
            sleeper=lambda _: None,
        )
        delivery = dict(self.center._connection.execute(
            "SELECT * FROM deliveries WHERE id=?", (self.created["agent_job_delivery_id"],)
        ).fetchone())
        payload = self.center.delivery_payload(delivery)
        receipt = adapter.send(payload, delivery["delivery_key"])
        result = self.center.record_agent_job_result(
            self.incident, delivery["id"], "health-diagnosis", receipt,
            payload.get("health_context"),
        )
        self.assertEqual(["POST", "GET"], [r.get_method() for r in requests])
        for request in requests:
            key = request.get_header("Idempotency-key", "")
            canonical = "\n".join((
                request.get_method(), urllib.parse.urlsplit(request.full_url).path,
                request.get_header("X-webhook-timestamp"), key,
                hashlib.sha256(request.data or b"").hexdigest(),
            )).encode()
            self.assertEqual(
                "sha256=" + hmac.new(b"fixture-secret", canonical, hashlib.sha256).hexdigest(),
                request.get_header("X-webhook-signature"),
            )
        return receipt, result

    def outcome_rows(self):
        return [dict(row) for row in self.center._connection.execute(
            "SELECT * FROM deliveries WHERE incident_id=? "
            "AND json_extract(target_json,'$.health_outcome.status')='diagnosis_blocked'",
            (self.incident,),
        )]

    def test_signed_result_becomes_one_honest_notification_without_calls(self):
        receipt, result = self.consume()
        bounded = receipt["agent_receipt"]
        self.assertEqual("diagnosis_once", bounded.get("execution_mode"))
        for flag in ("resolved", "autopilot_armed", "automatic_continuation"):
            self.assertIs(bounded.get(flag), False)
        self.assertEqual("idle", bounded["native_status"])
        self.assertNotIn("must-not-leak", bounded["diagnosis"])
        self.assertEqual("open", self.center.get_incident(self.incident)["state"])
        self.assertTrue(result["accepted"])
        self.assertFalse(result["resolved"])
        self.assertEqual(1, len(self.outcome_rows()))
        self.consume()  # Same delivered diagnostic result must not produce another card.
        self.assertEqual(1, len(self.outcome_rows()))
        claims = self.center.claim_due_deliveries(now_epoch=time.time()+2, channel_group="message")
        self.assertEqual([self.outcome_rows()[0]["id"]], [row["id"] for row in claims])
        requests = []
        def telegram(request, **_):
            requests.append(request)
            return Response({"ok": True, "result": {"message_id": 42, "chat": {"id": -100123}}})
        sender = TelegramSender("fixture-bot", "-100123",
            active_modes={"decisions", "notify"}, center=self.center,
            severity_routes={"decisions": {"chat_id": "-100123", "message_thread_id": 1, "enabled": True}},
            action_codec=TelegramActionCodec("x"*32))
        worker = DeliveryWorker(self.center, sender)
        with patch("notification_center.http_api.urllib.request.urlopen", side_effect=telegram):
            worker.deliver(claims[0])
        self.assertEqual(1, len(requests))
        self.assertTrue(requests[0].full_url.endswith("/sendMessage"))
        text = urllib.parse.parse_qs(requests[0].data.decode())["text"][0]
        self.assertIn("Диагностика завершена", text)
        self.assertIn("Автоматическое продолжение OpenCode недоступно", text)
        self.assertIn("Найден недоступный маршрут", text)
        self.assertIn("Инцидент остаётся открытым", text)
        self.assertNotIn("must-not-leak", text)
        self.assertNotIn("Исправление продолжается", text)
        sent = self.outcome_rows()[0]
        self.assertEqual("sent", sent["status"])
        self.assertEqual(42, json.loads(sent["result_json"])["message_id"])
        self.assertEqual(0, self.center._connection.execute(
            "SELECT COUNT(*) FROM deliveries WHERE incident_id=? AND channel LIKE '%.call'",
            (self.incident,),
        ).fetchone()[0])
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="call"))
        self.assertEqual([], self.center.claim_due_deliveries(
            now_epoch=time.time()+10, channel_group="message"))

    def test_muted_incident_keeps_result_without_sending(self):
        self.center.set_incident_notifications_muted(self.incident, True, "fixture-owner")
        receipt, _ = self.consume()
        self.assertEqual("diagnosis_once", receipt["agent_receipt"].get("execution_mode"))
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))

    def test_snooze_and_stale_card_guards_still_apply(self):
        self.consume()
        rows = self.outcome_rows()
        self.assertEqual(1, len(rows))
        with self.center._connection:
            self.center._connection.execute("UPDATE incidents SET snoozed_until=? WHERE id=?",
                (time.time()+3600, self.incident))
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))
        with self.center._connection:
            self.center._connection.execute("UPDATE incidents SET snoozed_until=NULL WHERE id=?", (self.incident,))
            self.center._connection.execute("UPDATE deliveries SET created_at=? WHERE id=?",
                (time.time()-172800, rows[0]["id"]))
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))
        self.assertEqual("cancelled", self.outcome_rows()[0]["status"])

    def test_untrusted_or_stopped_receipt_cannot_open_quiet_gate(self):
        for changed in (
            {"execution_mode": "repair"},
            {"profile": "health-remediation"},
            {"autopilot_armed": True},
            {"automatic_continuation": "false"},
            {"resolved": True},
            {"human_held": True},
        ):
            with self.subTest(changed=changed):
                self.consume({**self.native, **changed})
                self.assertEqual([], self.outcome_rows())
                self.assertEqual("open", self.center.get_incident(self.incident)["state"])

    def test_arbitrary_target_and_ordinary_work_stay_quiet(self):
        self.assertIsNone(self.center._schedule_delivery(
            self.incident, "telegram.main", "forged", time.time(),
            {"health_outcome": {**self.native, "status": "diagnosis_blocked"}}))
        self.consume({**self.native, "path": "repair-first", "execution_mode": "repair",
                      "awaiting_executor": True})
        self.assertEqual([], self.outcome_rows())
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))

    def test_running_diagnosis_is_not_described_as_finished(self):
        self.consume({**self.native, "awaiting_executor": True, "native_status": "running", "diagnosis": ""})
        self.assertEqual([], self.outcome_rows())
        self.assertEqual(1, self.center._connection.execute("SELECT COUNT(*) FROM deliveries WHERE incident_id=? AND json_extract(target_json,'$.diagnosis_observer.schema')='notify.diagnosis-observer.v1'", (self.incident,)).fetchone()[0])


    def test_failed_native_diagnosis_is_not_reported_as_success(self):
        self.consume({**self.native, "native_status": "failed", "diagnosis": "Сессия завершилась с ошибкой."})
        from notification_center.incident_card import render
        text, _ = render(self.center.delivery_payload(self.outcome_rows()[0]))
        self.assertIn("Диагностика завершилась без подтверждённого результата", text)
        self.assertNotIn("Диагностика завершена.", text)
        self.assertIn("Инцидент остаётся открытым", text)

    def test_unavailable_readback_does_not_claim_session_is_running(self):
        self.consume({**self.native, "native_status": "unknown", "awaiting_executor": True, "diagnosis": ""})
        self.assertEqual([], self.outcome_rows())
        self.assertEqual(1, self.center._connection.execute("SELECT COUNT(*) FROM audit_events WHERE incident_id=? AND type='health.diagnosis_once_pending'", (self.incident,)).fetchone()[0])


    def test_explicit_source_suppression_keeps_diagnostic_outcome_quiet(self):
        self.created = self.center.create_event("quiet", "quiet-episode", {
            **self.event, "dedup_key": "quiet-route", "correlation_id": "quiet-episode"})
        self.incident = self.created["incident_id"]
        self.consume()
        self.assertEqual([], self.outcome_rows())
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))

    def test_custom_consumer_diagnosis_does_not_escape_to_owner_telegram(self):
        consumer = self.center.create_consumer(project="fixture", name="Separate recipient", policy=[{
            "id": "separate-chat", "platform": "telegram", "action": "message",
            "target": {"chat_id": -100456}, "retry_interval_seconds": 30, "max_repeats": 1,
        }])
        self.created = self.center.create_event(consumer["intake_token"], "custom-episode", {
            **self.event, "dedup_key": "custom-route", "correlation_id": "custom-episode"})
        self.incident = self.created["incident_id"]
        self.created["agent_job_delivery_id"] = self.center._schedule_delivery(
            self.incident, "gptadmin.agent:health-diagnosis", "operator-diagnosis", time.time())
        self.consume()
        self.assertEqual([], self.outcome_rows())
        self.assertEqual([], self.center.claim_due_deliveries(channel_group="message"))


    def scoped_episode(self, scope, suffix):
        token = "quiet"
        if scope == "custom":
            consumer = self.center.create_consumer(project="fixture", name="Separate " + suffix, policy=[{
                "id": "separate-chat", "platform": "telegram", "action": "message",
                "target": {"chat_id": -100456}, "retry_interval_seconds": 30, "max_repeats": 1,
            }])
            token = consumer["intake_token"]
        key = scope + "-" + suffix
        self.created = self.center.create_event(token, key, {
            **self.event, "dedup_key": key, "correlation_id": key})
        self.incident = self.created["incident_id"]
        if not self.created.get("agent_job_delivery_id"):
            self.created["agent_job_delivery_id"] = self.center._schedule_delivery(
                self.incident, "gptadmin.agent:health-diagnosis", "operator-diagnosis", time.time())
        return token

    def test_scoped_diagnosis_cannot_use_emergency_shortcut(self):
        for scope in ("quiet", "custom"):
            with self.subTest(scope=scope):
                self.scoped_episode(scope, "emergency")
                with self.center._connection:
                    self.center._connection.execute(
                        "UPDATE incidents SET severity='emergency' WHERE id=?", (self.incident,))
                self.consume()
                self.assertEqual(0, len(self.outcome_rows()))

    def test_scoped_diagnosis_cannot_use_pending_question_shortcut(self):
        for scope in ("quiet", "custom"):
            with self.subTest(scope=scope):
                token = self.scoped_episode(scope, "question")
                self.center.create_human_request(token, {
                    "schema": "ask_human.request.v1", "request_id": scope + "-question",
                    "project": "fixture", "recipient": "me", "mode": "question",
                    "message": "Выбрать резервный маршрут?", "incident_id": self.incident,
                    "allowed_actors": ["fixture-owner"],
                    "native_target": {"harness": "opencode", "session_id": "fixture-session", "cwd": "/tmp/diagnosis-fixture"},
                })
                self.consume()
                self.assertEqual(0, len(self.outcome_rows()))

    def test_unpersisted_diagnosis_cannot_use_emergency_shortcut(self):
        with self.center._connection:
            self.center._connection.execute(
                "UPDATE incidents SET severity='emergency' WHERE id=?", (self.incident,))
        self.assertIsNone(self.center._schedule_delivery(
            self.incident, "telegram.main", "forged-emergency", time.time(),
            {"health_outcome": {**self.native, "status": "diagnosis_blocked"}}))


    def test_queued_diagnosis_keeps_its_session_when_a_newer_session_starts(self):
        self.consume()
        outcome = self.outcome_rows()[0]
        self.center.record_health_agent_session(
            self.incident, "later-session", "", "opencode", "fixture-newer-session",
            "https://agent.bezrabotnyi.com", stage="health-diagnosis", model="other/model")
        with self.center._connection:
            self.center._connection.execute("UPDATE incidents SET native_projection_json=? WHERE id=?", (
                json.dumps({"status": "running", "assistant_text": "newer-session-only-progress"}),
                self.incident,
            ))
        payload = self.center.delivery_payload(outcome)
        self.assertEqual("fixture-session", payload["ai_session"]["session_id"])
        self.assertEqual(self.native["model"], payload["ai_session"]["model"])
        from notification_center.incident_card import render
        text, _ = render(payload)
        self.assertIn("opencode%3Afixture-session", text)
        self.assertNotIn("fixture-newer-session", text)
        self.assertNotIn("newer-session-only-progress", text)

    def test_diagnostic_detail_survives_generic_projection_bound(self):
        diagnosis = "Подтверждённое наблюдение. " * 20 + "Финальная улика."
        self.consume({**self.native, "diagnosis": diagnosis})
        payload = self.center.delivery_payload(self.outcome_rows()[0])
        self.assertEqual(diagnosis, payload["health_outcome"]["diagnosis"])


if __name__ == "__main__":
    unittest.main()
