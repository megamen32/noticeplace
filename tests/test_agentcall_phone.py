"""Tests for the local AI incident-call adapter."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest import mock

from notification_center.call_outcomes import MISSED_REST
from notification_center.agentcall_phone import AgentCallPhoneAdapter
from notification_center.core import NotificationCenter
from notification_center.http_api import DeliveryWorker, android_phone_from_environment


class AgentCallPhoneAdapterTests(unittest.TestCase):
    def test_native_prepare_receipt_survives_chain_projection_and_reaches_voice_ack(self) -> None:
        from notification_center.incident_call_chain import ORDER
        native={'ok':True,'call_id':'08700d4f-e9b2-4767-9e64-7d953ab8756b',
                'receipt_id':'08700d4f-e9b2-4767-9e64-7d953ab8756b'}
        phone=AgentCallPhoneAdapter('/unit/control.sock',requester=lambda *args:json.dumps(native).encode())
        missed={'answered':False,'ended':True,'safe_to_fallback':True}
        matrix=mock.Mock();matrix.send.return_value=missed
        telegram=mock.Mock();telegram.send.return_value=missed
        with tempfile.TemporaryDirectory() as directory:
            center=NotificationCenter(Path(directory)/'notify.sqlite3',
                {'test':{'project':'test','max_severity':'emergency'}},default_quiet_hours=[])
            created=center.create_event('test','native-ack',{'schema':'notify.event.v1','project':'test',
                'recipient':'me','kind':'notification','severity':'critical','title':'Связь','body':'Проверка','dedup_key':'native'})
            center.complete_delivery(created['initial_delivery_id'],'sent')
            center.schedule_incident_call_chain_if_active(created['incident_id'],0)
            worker=DeliveryWorker(center,mock.Mock(active_modes=None),matrix_call=matrix,telegram_call=telegram,
                android_phone=phone,incident_call_order=ORDER,android_phone_quiet_start_hour=0,android_phone_quiet_end_hour=0)
            for _ in ORDER:
                for row in center.claim_due_deliveries(now_epoch=10**12,channel_group='call'):worker.deliver(row)
            receipt=json.loads(center._connection.execute("SELECT result_json FROM deliveries WHERE channel='android.phone.call'").fetchone()[0])
            self.assertEqual(native['call_id'],receipt['call_id'])
            self.assertIs(True,receipt['ok'])
            self.assertTrue(phone.acknowledge_voice_event(center,{'event':'transcript_final','speaker':'remote',
                'callId':native['call_id'],'text':'Да, я услышал'}))
            self.assertEqual('acknowledged',center.get_incident(created['incident_id'])['state'])

    def test_operator_call_test_is_spoken_once_without_false_outage(self) -> None:
        requests: list[dict[str, object]] = []

        def requester(_path: str, payload: bytes, _timeout: float) -> bytes:
            requests.append(json.loads(payload))
            return b'{"ok":true,"call_id":"test-call"}\n'

        adapter = AgentCallPhoneAdapter("/run/agentcall/control.sock", requester=requester)
        adapter.phone_call({"incident": {
            "id": "operator-test", "event_type": "operator.call_test",
            "severity": "critical", "title": "Телефон подключён",
            "body": "Это один тестовый звонок по вашей просьбе.",
        }})
        self.assertTrue(str(requests[0]["message"]).startswith("Проверка связи."))
        self.assertNotIn("Сломалось", requests[0]["message"])
        self.assertEqual(1, requests[0]["repeat"])

    def test_incident_context_is_spoken_twice_through_local_control_socket(self) -> None:
        requests: list[dict[str, object]] = []

        def requester(_path: str, payload: bytes, _timeout: float) -> bytes:
            requests.append(json.loads(payload))
            return b'{"ok":true,"receipt_id":"call-123","call_id":"call-123"}\n'

        adapter = AgentCallPhoneAdapter("/run/agentcall/control.sock", requester=requester)
        result = adapter.phone_call({
            "incident": {
                "id": "incident-1",
                "event_type": "health.degraded",
                "severity": "critical",
                "title": "Сервер 88 недоступен",
                "body": "Три проверки завершились ошибкой.",
            },
            "ai_session": {
                "session_id": "session-88",
                "harness": "codex",
                "session_url": "https://agent.example/session-88",
            },
            "health_context": {
                "source_id": "host:88",
                "host_id": "server-88",
                "signal_type": "cpu",
                "correlation_id": "episode-88",
            },
        })

        self.assertTrue(adapter.can_phone_call)
        self.assertEqual("call-123", result["receipt_id"])
        self.assertEqual(2, requests[0]["repeat"])
        self.assertIn("Сломалось что-то", requests[0]["message"])
        self.assertIn("Сервер 88 недоступен", requests[0]["message"])
        self.assertIn("Три проверки", requests[0]["context"])
        self.assertNotIn("нет инструментов", requests[0]["context"])
        self.assertEqual("session-88", requests[0]["agent_context"]["session_id"])
        self.assertEqual("codex", requests[0]["agent_context"]["session_harness"])
        self.assertEqual("server-88", requests[0]["agent_context"]["host_id"])
        self.assertEqual("episode-88", requests[0]["agent_context"]["correlation_id"])
        self.assertNotIn("session_url", requests[0]["agent_context"])

    def test_environment_prefers_agentcall_over_legacy_adb_settings(self) -> None:
        with mock.patch.dict(os.environ, {
            "AGENTCALL_PHONE_SOCKET": "/run/agentcall/control.sock",
            "ANDROID_ADB_SERIAL": "R5CR702SRFP",
            "ANDROID_TELEGRAM_TARGET": "legacy",
        }, clear=True):
            self.assertIsInstance(android_phone_from_environment(), AgentCallPhoneAdapter)

    def test_lead_notification_is_not_described_as_an_outage(self) -> None:
        requests: list[dict[str, object]] = []

        def requester(_path: str, payload: bytes, _timeout: float) -> bytes:
            requests.append(json.loads(payload))
            return b'{"ok":true,"receipt_id":"call-456"}\n'

        adapter = AgentCallPhoneAdapter("/run/agentcall/control.sock", requester=requester)
        adapter.phone_call({
            "incident": {
                "id": "lead-1",
                "severity": "critical",
                "event_type": "lead.created",
                "title": "Новая заявка с лендинга",
                "body": "Имя: Тест",
            }
        })

        self.assertIn("Новая заявка", requests[0]["message"])
        self.assertNotIn("Сломалось что-то", requests[0]["message"])

    def test_spoken_ack_is_bound_to_phone_receipt_and_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "notify.sqlite3"
            tokens = {"test": {"project": "test", "max_severity": "emergency"}}
            center = NotificationCenter(path, tokens, default_quiet_hours=[])
            event = {"schema": "notify.event.v1", "project": "test", "recipient": "me", "kind": "notification",
                     "severity": "critical", "title": "Связь", "body": "Проверка", "dedup_key": "voice"}
            created = center.create_event("test", "voice-ack", event)
            unrelated = center.create_event("test", "other", {**event, "dedup_key": "other"})
            center.complete_delivery(created["initial_delivery_id"], "sent")
            call_delivery = center.schedule_escalation(created["incident_id"], "android.phone.call", 0)
            center.complete_delivery(call_delivery, "sent", result={"call_id": "call-123"})
            future = center.schedule_escalation(created["incident_id"], "phone.call", 10**12)
            adapter = AgentCallPhoneAdapter("/run/agentcall/control.sock")
            transcript = {"event": "transcript_final", "speaker": "remote", "callId": "call-123"}
            for phrase in ("Не понял", "Я не услышал", "Повтори, пожалуйста", "Сколько будет два плюс два?"):
                self.assertFalse(adapter.acknowledge_voice_event(center, {**transcript, "text": phrase}))
            self.assertFalse(adapter.acknowledge_voice_event(center, {**transcript, "callId": "unknown", "text": "Да, я услышал"}))
            self.assertFalse(adapter.acknowledge_voice_event(center, {**transcript, "speaker": "agent", "text": "Да, я услышал"}))
            self.assertTrue(adapter.acknowledge_voice_event(center, {**transcript, "text": "Да, я услышал"}))
            self.assertTrue(adapter.acknowledge_voice_event(center, {**transcript, "text": "Да, я услышал"}))
            restored = NotificationCenter(path, tokens)
            self.assertEqual("acknowledged", restored.get_incident(created["incident_id"])["state"])
            self.assertEqual("open", restored.get_incident(unrelated["incident_id"])["state"])
            self.assertEqual("cancelled", restored._connection.execute("SELECT status FROM deliveries WHERE id=?", (future,)).fetchone()[0])
            self.assertEqual(1, restored._connection.execute("SELECT COUNT(*) FROM audit_events WHERE incident_id=? AND type='incident_acknowledged'", (created["incident_id"],)).fetchone()[0])

    def test_phone_timeout_does_not_redial_and_success_preserves_receipt(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            center = NotificationCenter(Path(directory) / "notify.sqlite3", {"test": {"project": "test", "max_severity": "emergency"}}, default_quiet_hours=[])
            event = {"schema": "notify.event.v1", "project": "test", "recipient": "me", "kind": "notification",
                     "severity": "critical", "title": "Связь", "body": "Проверка", "dedup_key": "voice"}
            for outcome in (TimeoutError("late socket response"), {"ok": True, "call_id": "call-123"}):
                created = center.create_event("test", str(outcome), {**event, "dedup_key": str(outcome)})
                center.complete_delivery(created["initial_delivery_id"], "sent")
                center.schedule_escalation(created["incident_id"], "android.phone.call", 0)
                phone = mock.Mock()
                phone.phone_call.side_effect = outcome if isinstance(outcome, Exception) else None
                phone.phone_call.return_value = outcome
                worker = DeliveryWorker(center, mock.Mock(active_modes=None), android_phone=phone,
                                        android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0)
                worker.run_once()
                row = center._connection.execute("SELECT status,result_json FROM deliveries WHERE incident_id=? AND channel='android.phone.call'", (created["incident_id"],)).fetchone()
                self.assertEqual("reconciliation_pending" if isinstance(outcome, Exception) else "sent", row["status"])
                if not isinstance(outcome, Exception):
                    self.assertEqual("call-123", json.loads(row["result_json"])["call_id"])
            self.assertFalse(any(row["channel"] in {"phone.call", "android.phone.call"}
                                 for row in center.claim_due_deliveries(now_epoch=10**12)))

    def refused(self, center, answer, dedup="refused", channel="android.phone.call"):
        """One escalation to the phone whose gate gives this answer; the rows it leaves."""
        event = {"schema": "notify.event.v1", "project": "test", "recipient": "me", "kind": "notification",
                 "severity": "critical", "title": "Заявка", "body": "Проверка", "dedup_key": dedup}
        created = center.create_event("test", dedup, event)
        center.complete_delivery(created["initial_delivery_id"], "sent")
        center.schedule_escalation(created["incident_id"], channel, 0)
        phone = AgentCallPhoneAdapter("/unit/control.sock", requester=lambda *_: json.dumps(answer).encode())
        DeliveryWorker(center, mock.Mock(active_modes=None), android_phone=phone,
                       android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0).run_once()
        rows = center._connection.execute(
            "SELECT * FROM deliveries WHERE incident_id=?", (created["incident_id"],)).fetchall()
        missed = [json.loads(r["target_json"])["calls_missed"] for r in rows
                  if r["delivery_key"].endswith(":calls-missed")]
        return next(r for r in rows if r["channel"] == channel), missed

    def test_a_refusal_before_dialling_is_a_known_failure_and_is_told(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            center = NotificationCenter(Path(directory) / "notify.sqlite3",
                                        {"test": {"project": "test", "max_severity": "emergency"}}, default_quiet_hours=[])
            for channel in ("android.phone.call", "phone.call"):
                row, missed = self.refused(center, {"ok": False, "admitted": False, "error": "calls are switched off"},
                                           channel, channel)
                self.assertEqual("failed", row["status"])
                self.assertEqual("not_admitted", json.loads(row["result_json"])["status"])
                self.assertEqual(["Не дозвонился: Заявка\nТелефон: звонки выключены"], missed)

    def test_a_mass_failure_does_not_bring_a_message_per_incident(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            center = NotificationCenter(Path(directory) / "notify.sqlite3",
                                        {"test": {"project": "test", "max_severity": "emergency"}}, default_quiet_hours=[])
            told = [self.refused(center, {"ok": False, "admitted": False, "error": "call limit reached"}, f"site-{n}")[1]
                    for n in range(5)]
            self.assertEqual([1, 1, 1, 0, 0], [len(missed) for missed in told])
            self.assertNotIn(MISSED_REST, told[1][0])
            self.assertTrue(told[2][0].endswith(MISSED_REST))

    def test_a_refusal_with_an_unknown_outcome_stays_doubtful(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            center = NotificationCenter(Path(directory) / "notify.sqlite3",
                                        {"test": {"project": "test", "max_severity": "emergency"}}, default_quiet_hours=[])
            for index, answer in enumerate(({"ok": False, "error": "TimeoutError", "outcome": "unknown"},
                                            {"ok": False, "admitted": False, "error": "x", "outcome": "unknown"})):
                row, missed = self.refused(center, answer, f"unknown-{index}")
                self.assertEqual("reconciliation_pending", row["status"])
                self.assertEqual([], missed)

    def test_refusal_reasons_are_told_in_plain_words(self) -> None:
        from notification_center.call_outcomes import refusal_reason
        for error, words in (("calls are switched off", "звонки выключены"),
                             ("the S21 is not connected", "телефон не на связи"),
                             ("another call is in progress", "линия занята"),
                             ("this incident has already been called about", "об этом уже звонили"),
                             ("less than 600 s since the previous call", "слишком много звонков подряд"),
                             ("daily call limit", "слишком много звонков подряд"),
                             ("something new", "телефон отказался звонить"), (None, "телефон отказался звонить")):
            self.assertEqual(words, refusal_reason(error))


if __name__ == "__main__":
    unittest.main()
