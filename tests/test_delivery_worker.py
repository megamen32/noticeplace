"""Delivery adapter tests, including the MatrixRTC ACK boundary."""

from __future__ import annotations

import json
import io
import tempfile
import threading
import unittest
import urllib.parse
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

from notification_center.core import NotificationCenter
from notification_center.http_api import (
    DeliveryWorker,
    MatrixCallSender,
    MatrixMessageSender,
    TelegramSender,
    TelegramMessageSender,
    WebhookMessageSender,
    WebhookNotAdmitted,
    WebhookOutcomeUnknown,
    WebhookCallSender,
    call_adapters_from_environment,
    message_adapters_from_environment,
    phone_call_allowed,
)


class DeliveryWorkerTests(unittest.TestCase):
    def test_stale_reconciliation_cannot_replace_terminal_receipt(self) -> None:
        created = self.center.create_event("producer", "receipt-fence", self.event)
        delivery = created["initial_delivery_id"]
        self.center.complete_delivery(delivery, "sent", result={"receipt": "synthetic"})
        self.center.complete_delivery(delivery, "reconciliation_pending", result={"reason": "unknown"}, reconciliation=True)
        row = self.center._connection.execute("SELECT status, result_json FROM deliveries WHERE id=?", (delivery,)).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertEqual("synthetic", json.loads(row["result_json"])["receipt"])

    def test_webhook_nonadmission_requires_authenticated_endpoint(self) -> None:
        import urllib.error
        payload = {"incident": {"title": "test"}, "target": {}}
        def make_runner(response_url):
            def runner(_request, *, timeout):
                raise urllib.error.HTTPError(response_url, 503, "unavailable", {}, io.BytesIO(b'{"admitted":false}'))
            return runner
        for configured, response, expected in [
            ("http://192.0.2.1/sink", "http://192.0.2.1/sink", WebhookOutcomeUnknown),
            ("https://trusted.example/sink", "https://other.example/sink", WebhookOutcomeUnknown),
            ("https://trusted.example/sink", "https://trusted.example/sink", WebhookNotAdmitted),
            ("http://127.0.0.1/sink", "http://127.0.0.1/sink", WebhookNotAdmitted),
        ]:
            with self.subTest(configured=configured, response=response):
                sender = WebhookMessageSender("whatsapp.message", configured, "token", runner=make_runner(response))
                with self.assertRaises(expected):
                    sender.send(payload, "delivery")

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.center = NotificationCenter(Path(self.tempdir.name) / "notify.sqlite3", {"producer": {"project": "hermes", "max_severity": "emergency"}}, default_quiet_hours=[])
        self.event = {
            "schema": "notify.event.v1", "project": "hermes", "recipient": "me", "kind": "incident",
            # Most delivery tests exercise a concrete transport contract. Use
            # emergency so they remain admitted under quiet incident policy.
            "severity": "emergency", "title": "Gateway unavailable", "body": "three checks failed", "dedup_key": "gateway:100",
        }

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _pending_question_delivery(self, incident_id: str, request_id: str) -> str:
        """Give nonemergency transport scenarios a persisted human question."""
        self.center.create_human_request("producer", {
            "schema": "ask_human.request.v1", "request_id": request_id,
            "project": "hermes", "recipient": "me", "mode": "question",
            "message": "Выберите допустимое действие для изолированного теста.",
            "incident_id": incident_id, "allowed_actors": ["qa-operator"],
            "native_target": {"harness": "opencode", "session_id": "qa-session", "cwd": "/tmp/qa"},
        })
        return self.center._schedule_delivery(incident_id, "telegram.main", "initial", 0)

    def test_critical_phone_quiet_hours_and_emergency_override(self) -> None:
        moscow = ZoneInfo("Europe/Moscow")
        self.assertFalse(phone_call_allowed(
            "critical", datetime(2026, 9, 12, 11, 59, tzinfo=moscow), 0, 12,
        ))
        self.assertTrue(phone_call_allowed(
            "critical", datetime(2026, 9, 12, 12, 0, tzinfo=moscow), 0, 12,
        ))
        self.assertTrue(phone_call_allowed(
            "emergency", datetime(2026, 9, 12, 2, 0, tzinfo=moscow), 0, 12,
        ))

    def test_quiet_hours_cancel_critical_call_but_not_emergency(self) -> None:
        calls: list[str] = []

        class Android:
            can_phone_call = True

            def phone_call(self, payload: dict[str, object]) -> None:
                calls.append(str(payload["incident"]["severity"]))

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        for severity in ("critical", "emergency"):
            created = self.center.create_event(
                "producer", f"quiet-{severity}",
                {**self.event, "severity": severity, "dedup_key": f"quiet:{severity}"},
            )
            initial_id = created["initial_delivery_id"]
            if severity == "critical":
                initial_id = self._pending_question_delivery(created["incident_id"], "quiet-critical-question")
            if initial_id is not None:
                self.center.complete_delivery(initial_id, "sent")
            self.center.schedule_escalation(created["incident_id"], "android.phone.call", due_epoch=0)

        worker = DeliveryWorker(
            self.center, Telegram(), android_phone=Android(),
            # This scenario owns the quiet window: 0..24 is always quiet, so a
            # critical call is suppressed while emergency still goes out.
            android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=24,
        )
        self.assertEqual(2, worker.run_once())
        self.assertEqual(["emergency"], calls)
        statuses = self.center._connection.execute(
            "SELECT i.severity, d.status FROM deliveries d JOIN incidents i ON i.id=d.incident_id "
            "WHERE d.channel='android.phone.call' ORDER BY i.severity"
        ).fetchall()
        self.assertEqual(
            [("critical", "cancelled"), ("emergency", "sent")],
            [(row["severity"], row["status"]) for row in statuses],
        )

    def test_zero_delay_schedules_critical_phone_immediately(self) -> None:
        created = self.center.create_event("producer", "phone-now", {**self.event, "severity": "critical"})
        self._pending_question_delivery(created["incident_id"], "phone-now-question")

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            can_phone_call = True

        worker = DeliveryWorker(
            self.center, Telegram(), android_phone=Android(),
            android_phone_call_escalation_seconds=0,
        )
        with mock.patch("notification_center.http_api.time.time", return_value=10**12):
            self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, due_at FROM deliveries WHERE incident_id=? AND channel='android.phone.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual(("queued", 10**12), (row["status"], row["due_at"]))

    def test_telegram_network_send_does_not_hold_the_center_lock(self) -> None:
        created = self.center.create_event("producer", "lock-free-send", {**self.event, "dedup_key": "lock-free-send"})
        lock_was_free = threading.Event()

        class Telegram:
            def send(_self, _payload: dict[str, object]) -> dict[str, object]:
                reader = threading.Thread(target=lambda: (self.center.list_incidents(), lock_was_free.set()))
                reader.start()
                if not lock_was_free.wait(1):
                    raise AssertionError("NotificationCenter lock was held during Telegram I/O")
                reader.join()
                return {"message_id": 17, "chat_id": "42"}

        worker = DeliveryWorker(self.center, Telegram())
        claimed = self.center.claim_due_deliveries(now_epoch=10**12, channel_group="message")
        worker.deliver(claimed[0])

        row = self.center._connection.execute("SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)).fetchone()
        self.assertTrue(lock_was_free.is_set())
        self.assertEqual("sent", row["status"])

    def test_zero_delay_schedules_critical_health_phone_immediately(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-phone-now",
            {
                **self.event,
                "event_type": "health.degraded",
                "dedup_key": "health:disk:critical",
            },
        )

        class Telegram:
            active_modes = {"decisions"}

            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            can_phone_call = True

        worker = DeliveryWorker(
            self.center,
            Telegram(),
            android_phone=Android(),
            android_phone_call_escalation_seconds=0,
        )
        with mock.patch("notification_center.http_api.time.time", return_value=10**12):
            self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, due_at FROM deliveries WHERE incident_id=? AND channel='android.phone.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual(("queued", 10**12), (row["status"], row["due_at"]))

    def test_emergency_schedules_phone_immediately_even_with_quiet_hours(self) -> None:
        created = self.center.create_event(
            "producer", "emergency-phone-now",
            {**self.event, "severity": "emergency", "dedup_key": "emergency:phone-now"},
        )

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            can_phone_call = True

        worker = DeliveryWorker(
            self.center, Telegram(), android_phone=Android(),
            android_phone_emergency_call_escalation_seconds=0,
            android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0,
        )
        with mock.patch("notification_center.http_api.time.time", return_value=10**12):
            self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, due_at FROM deliveries WHERE incident_id=? AND channel='android.phone.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual(("queued", 10**12), (row["status"], row["due_at"]))

    def test_generic_message_channel_uses_registered_adapter_and_persists_receipt(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Matrix message route",
            policy=[{
                "id": "matrix-root",
                "platform": "matrix",
                "action": "message",
                "target": {"room_id": "!ops:example.org"},
                "retry_interval_seconds": 30,
                "max_repeats": 1,
            }],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "inbox-telegram-chat-1",
            {**self.event, "correlation_id": "inbox://telegram/chat:1"},
        )
        calls: list[tuple[dict[str, object], str]] = []

        class MessageAdapter:
            def send(self, payload: dict[str, object], delivery_key: str) -> dict[str, object]:
                calls.append((payload, delivery_key))
                return {"event_id": "$matrix-event", "room_id": "!ops:example.org"}

        worker = DeliveryWorker(
            self.center,
            type("Telegram", (), {"send": lambda *_args: (_ for _ in ()).throw(AssertionError("wrong adapter"))})(),
            message_adapters={"matrix.message": MessageAdapter()},
        )
        self.assertEqual(1, worker.run_once())

        row = self.center._connection.execute(
            "SELECT status, result_json FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertEqual("$matrix-event", json.loads(row["result_json"])["event_id"])
        self.assertEqual("inbox://telegram/chat:1", calls[0][0]["incident"]["correlation_id"])
        self.assertIn(":matrix.message:", calls[0][1])

    def test_generic_phone_channel_uses_the_central_agentcall_adapter(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Phone-only route",
            policy=[{
                "id": "owner-phone",
                "platform": "phone",
                "action": "call",
                "target": {},
                "retry_interval_seconds": 30,
                "max_repeats": 1,
            }],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "phone-only-lead",
            {**self.event, "dedup_key": "lead:phone-only", "event_type": "lead.created"},
        )
        calls: list[dict[str, object]] = []

        class Android:
            can_phone_call = True

            def phone_call(self, payload: dict[str, object]) -> None:
                calls.append(payload)

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class FixedDateTime(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 9, 16, 17, 0, tzinfo=tz)

        worker = DeliveryWorker(
            self.center,
            Telegram(),
            android_phone=Android(),
            android_phone_quiet_start_hour=0,
            android_phone_quiet_end_hour=12,
        )
        with mock.patch("notification_center.http_api.datetime", FixedDateTime):
            self.assertEqual(1, worker.run_once())

        self.assertEqual(1, len(calls))
        self.assertEqual("Gateway unavailable", calls[0]["incident"]["title"])
        row = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("sent", row["status"])

    def test_telegram_ack_cancels_the_five_minute_phone_escalation(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Telegram then phone",
            policy=[
                {"kind": "telegram", "chat_id": 1},
                {"kind": "phone", "delay_seconds": 300},
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "telegram-ack-cancels-phone",
            {**self.event, "dedup_key": "lead:ack-cancels-phone"},
        )
        queued_phone = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE incident_id = ? AND channel = 'android.phone.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual("queued", queued_phone["status"])

        acknowledged = self.center.apply_telegram_action(
            created["incident_id"], "ack", "telegram:operator"
        )

        self.assertEqual("acknowledged", acknowledged["state"])
        cancelled_phone = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE incident_id = ? AND channel = 'android.phone.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual("cancelled", cancelled_phone["status"])

    def test_matrix_message_sender_uses_stable_transaction_and_target_room(self) -> None:
        requests = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            @staticmethod
            def read() -> bytes:
                return b'{"event_id":"$sent-event"}'

        def runner(request, *, timeout):
            requests.append((request, timeout))
            return Response()

        sender = MatrixMessageSender(
            "https://matrix.example.org",
            "matrix-token",
            default_room_id="!default:example.org",
            runner=runner,
        )
        payload = {
            "incident": {"title": "Telegram message", "body": "hello", "correlation_id": "inbox://telegram/chat:1"},
            "target": {"room_id": "!ops:example.org"},
        }
        first = sender.send(payload, "delivery-key-1")
        second = sender.send(payload, "delivery-key-1")

        self.assertEqual(first, second)
        self.assertEqual("$sent-event", first["event_id"])
        self.assertIn("%21ops%3Aexample.org/send/m.room.message/notice-", requests[0][0].full_url)
        self.assertEqual(requests[0][0].full_url, requests[1][0].full_url)
        self.assertEqual("Bearer matrix-token", requests[0][0].get_header("Authorization"))
        self.assertEqual(
            {"msgtype": "m.text", "body": "Telegram message\n\nhello\n\nSource: inbox://telegram/chat:1"},
            json.loads(requests[0][0].data),
        )

    def test_webhook_message_sender_uses_provider_neutral_contract_and_idempotency(self) -> None:
        requests = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            @staticmethod
            def read() -> bytes:
                return b'{"ok":true,"receipt_id":"wa-42"}'

        def runner(request, *, timeout):
            requests.append((request, timeout))
            return Response()

        sender = WebhookMessageSender(
            "whatsapp.message",
            "https://wa-bridge.example/v1/messages",
            "bridge-token",
            runner=runner,
        )
        result = sender.send(
            {
                "incident": {"title": "Telegram message", "body": "hello", "correlation_id": "inbox://telegram/chat:1"},
                "target": {"chat_id": "operator"},
            },
            "delivery-key-1",
        )

        self.assertEqual("wa-42", result["receipt_id"])
        self.assertEqual("Bearer bridge-token", requests[0][0].get_header("Authorization"))
        self.assertTrue(requests[0][0].get_header("Idempotency-key").startswith("notice-"))
        self.assertEqual(
            {
                "schema": "noticeplace.message.v1",
                "channel": "whatsapp.message",
                "delivery_key": "delivery-key-1",
                "target": {"chat_id": "operator"},
                "message": {"title": "Telegram message", "body": "hello", "source": "inbox://telegram/chat:1"},
            },
            json.loads(requests[0][0].data),
        )

    def test_message_adapter_registry_builds_matrix_whatsapp_and_vk_from_operator_env(self) -> None:
        environment = {
            "MATRIX_MESSAGE_HOMESERVER": "https://matrix.example.org",
            "MATRIX_MESSAGE_ACCESS_TOKEN": "matrix-token",
            "MATRIX_MESSAGE_ROOM_ID": "!ops:example.org",
            "NOTIFY_MESSAGE_WEBHOOKS_JSON": json.dumps({
                "whatsapp.message": {"url": "https://wa.example/messages", "token": "wa-token"},
                "vk.message": {"url": "https://vk.example/messages", "token": "vk-token"},
            }),
        }

        adapters = message_adapters_from_environment(environment)

        self.assertEqual({"matrix.message", "whatsapp.message", "vk.message"}, set(adapters))
        self.assertIsInstance(adapters["matrix.message"], MatrixMessageSender)
        self.assertIsInstance(adapters["whatsapp.message"], WebhookMessageSender)

    def test_generic_telegram_message_sender_uses_target_and_returns_bot_receipt(self) -> None:
        requests = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            @staticmethod
            def read() -> bytes:
                return b'{"ok":true,"result":{"message_id":17,"chat":{"id":-1001}}}'

        def runner(request, *, timeout):
            requests.append((request, timeout))
            return Response()

        sender = TelegramMessageSender("bot-token", default_chat_id="42", runner=runner)
        result = sender.send(
            {"incident": {"title": "Matrix message", "body": "hello", "correlation_id": "inbox://matrix/$event"}, "target": {"chat_id": "-1001"}},
            "delivery-key-1",
        )

        self.assertEqual({"message_id": 17, "chat_id": "-1001"}, result)
        self.assertIn("/botbot-token/sendMessage", requests[0][0].full_url)
        request_data = dict(urllib.parse.parse_qsl(requests[0][0].data.decode()))
        self.assertEqual("-1001", request_data["chat_id"])
        self.assertIn("Источник: inbox://matrix/$event", request_data["text"])

    def test_generic_telegram_message_sender_attaches_full_text_in_same_topic(self) -> None:
        requests = []

        class Response:
            status = 200

            def __init__(self, message_id: int) -> None:
                self.message_id = message_id

            def __enter__(self): return self
            def __exit__(self, *_args): return None
            def read(self) -> bytes:
                return json.dumps({"ok": True, "result": {"message_id": self.message_id, "chat": {"id": -1001}}}).encode()

        def runner(request, *, timeout):
            requests.append((request, timeout))
            return Response(20 + len(requests))

        sender = TelegramMessageSender("bot-token", runner=runner)
        result = sender.send(
            {
                "incident": {"id": "inc-long", "title": "Длинное сообщение", "body": "Детали. " * 1000},
                "target": {"chat_id": "-1001", "topic_id": 77},
            },
            "delivery-key-long",
        )

        self.assertEqual(2, len(requests))
        first_data = dict(urllib.parse.parse_qsl(requests[0][0].data.decode()))
        self.assertEqual("77", first_data["message_thread_id"])
        self.assertIn("Полный текст приложен файлом", first_data["text"])
        multipart = requests[1][0].data
        self.assertIn(b'name="message_thread_id"', multipart)
        self.assertIn(b"inc-long", multipart)
        self.assertTrue(result["overflow_document_sent"])

    def test_message_adapter_registry_builds_generic_telegram_from_operator_env(self) -> None:
        adapters = message_adapters_from_environment({
            "TELEGRAM_BOT_TOKEN": "bot-token",
            "TELEGRAM_CHAT_ID": "42",
        })

        self.assertEqual({"telegram.message"}, set(adapters))
        self.assertIsInstance(adapters["telegram.message"], TelegramMessageSender)

    def test_generic_telegram_adapter_can_require_target_without_default_chat(self) -> None:
        adapters = message_adapters_from_environment({"TELEGRAM_BOT_TOKEN": "bot-token"})

        self.assertEqual({"telegram.message"}, set(adapters))

    def test_generic_phone_call_uses_registered_adapter_and_persists_receipt(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Phone route",
            policy=[{
                "id": "phone-root",
                "platform": "phone",
                "action": "call",
                "target": {"number_ref": "operator"},
                "retry_interval_seconds": 30,
                "max_repeats": 1,
            }],
        )
        created = self.center.create_event(consumer["intake_token"], "phone-route", self.event)
        calls = []

        class Phone:
            def send(self, payload, delivery_key):
                calls.append((payload, delivery_key))
                return {"receipt_id": "call-42", "answered": False}

        worker = DeliveryWorker(
            self.center,
            type("Telegram", (), {"send": lambda *_args: None})(),
            call_adapters={"phone.call": Phone()},
            # The automatic-call quiet hours are a wall-clock policy; this
            # scenario is about the adapter, so the window stays open.
            android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0,
        )
        self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, result_json FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertEqual("call-42", json.loads(row["result_json"])["receipt_id"])
        self.assertEqual({"number_ref": "operator"}, calls[0][0]["target"])

    def test_generic_call_respects_operator_kill_switch(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Disabled call route",
            policy=[{
                "id": "phone-root",
                "platform": "phone",
                "action": "call",
                "target": {"number_ref": "operator"},
                "retry_interval_seconds": 30,
                "max_repeats": 1,
            }],
        )
        created = self.center.create_event(consumer["intake_token"], "disabled-phone-route", self.event)
        self.center.set_runtime_setting("automatic_calls_enabled", "false")

        class Phone:
            def send(self, *_args):
                raise AssertionError("disabled call must not reach provider")

        DeliveryWorker(
            self.center,
            type("Telegram", (), {"send": lambda *_args: None})(),
            call_adapters={"phone.call": Phone()},
        ).run_once()
        row = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("cancelled", row["status"])

    def test_generic_telegram_call_uses_call_adapter_not_message_sender(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Telegram call route",
            policy=[{
                "id": "telegram-call",
                "platform": "telegram",
                "action": "call",
                "target": {"username": "operator"},
                "retry_interval_seconds": 30,
                "max_repeats": 1,
            }],
        )
        created = self.center.create_event(consumer["intake_token"], "telegram-call-route", self.event)
        calls = []

        class Call:
            def send(self, payload, delivery_key):
                calls.append(payload["target"])
                return {"receipt_id": "tg-call-1", "answered": False}

        class Telegram:
            def send(self, *_args):
                raise AssertionError("telegram.call must not use message sender")

        DeliveryWorker(self.center, Telegram(), call_adapters={"telegram.call": Call()},
                           android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0).run_once()
        row = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertEqual([{"username": "operator"}], calls)

    def test_webhook_call_sender_uses_call_contract(self) -> None:
        requests = []

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *_args):
                return None

            @staticmethod
            def read():
                return b'{"ok":true,"receipt_id":"wa-call-1","answered":true,"actor":"whatsapp:user"}'

        def runner(request, *, timeout):
            requests.append(request)
            return Response()

        result = WebhookCallSender(
            "whatsapp.call",
            "https://wa.example/calls",
            "wa-token",
            runner=runner,
        ).send(
            {"incident": {"title": "Call me", "body": "urgent", "correlation_id": "inbox://vk/1"}, "target": {"user": "operator"}},
            "delivery-key-1",
        )

        assert result == {"receipt_id": "wa-call-1", "channel": "whatsapp.call", "answered": True, "actor": "whatsapp:user"}
        assert json.loads(requests[0].data)["schema"] == "noticeplace.call.v1"

    def test_call_adapter_registry_builds_phone_telegram_and_whatsapp_spokes(self) -> None:
        environment = {
            "NOTIFY_CALL_WEBHOOKS_JSON": json.dumps({
                "phone.call": {"url": "https://phone.example/calls", "token": "phone-token"},
                "telegram.call": {"url": "https://telegram.example/calls", "token": "tg-token"},
                "whatsapp.call": {"url": "https://wa.example/calls", "token": "wa-token"},
            }),
        }

        adapters = call_adapters_from_environment(environment)

        self.assertEqual({"phone.call", "telegram.call", "whatsapp.call"}, set(adapters))
        self.assertTrue(all(isinstance(adapter, WebhookCallSender) for adapter in adapters.values()))

    def test_inactive_standard_mode_is_cancelled_without_telegram_send(self) -> None:
        # Scheduling admits the card while «Логи» is enabled; the dispatch
        # fence then cancels it because the operator's active set excludes it.
        with mock.patch.dict("os.environ", {"TELEGRAM_ACTIVE_MODES_JSON": '["decisions","notify","log"]'}):
            created = self.center.create_event("producer", "inactive-critical", {**self.event, "kind": "notification", "event_type": "lead.created", "severity": "emergency"})

        class Telegram:
            active_modes = {"important"}

            def send(self, _payload: dict[str, object]) -> None:
                raise AssertionError("inactive mode must not reach Telegram")

        worker = DeliveryWorker(self.center, Telegram())
        self.assertEqual(1, worker.run_once())
        status = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"]
        self.assertEqual("cancelled", status)

    def test_health_delivery_waits_for_a_topic_instead_of_being_cancelled(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-topic-missing",
            {**self.event, "event_type": "health.degraded"},
        )
        initial_delivery_id = created["initial_delivery_id"]
        telegram = TelegramSender("bot-token", "-100123", active_modes={"log"}, center=self.center)
        worker = DeliveryWorker(self.center, telegram)

        self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, last_error, due_at FROM deliveries WHERE id = ?",
            (initial_delivery_id,),
        ).fetchone()
        self.assertEqual("queued", row["status"])
        self.assertEqual("Telegram health topic route is not active", row["last_error"])
        self.assertGreater(row["due_at"], 0)

    def test_health_delivery_sends_before_plans_with_the_manual_ai_action(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-plans-missing",
            {**self.event, "event_type": "health.degraded"},
        )
        initial_delivery_id = created["initial_delivery_id"]
        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        worker = DeliveryWorker(self.center, Telegram())

        self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, last_error FROM deliveries WHERE id = ?",
            (initial_delivery_id,),
        ).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertIsNone(row["last_error"])
        self.assertEqual(1, len(sent))
        self.assertNotIn("health_plans", sent[0])

    def test_health_degraded_remediation_outcome_sends_without_plan_card(self) -> None:
        created = self.center.create_event(
            "producer", "health-remediation-outcome",
            {**self.event, "event_type": "health.degraded"},
        )
        self.center.complete_delivery(created["initial_delivery_id"], "cancelled", "isolated outcome test")
        delivery_id = self.center._schedule_delivery(
            created["incident_id"], "telegram.main", "health.remediation_degraded:repair:fp-1", 0,
            {"health_outcome": {"plan_id": "repair", "observed_state": "degraded", "step": "validate"}},
        )
        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}
            def send(self, payload: dict[str, object]) -> dict[str, object]:
                sent.append(payload)
                return {"message_id": 22, "chat_id": "-1001"}

        worker = DeliveryWorker(self.center, Telegram())
        self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute("SELECT status FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertEqual("degraded", sent[0]["health_outcome"]["observed_state"])

    def test_attaching_plans_releases_one_plan_card_from_the_existing_slot(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-plans-attached",
            {**self.event, "event_type": "health.degraded"},
        )
        initial_delivery_id = created["initial_delivery_id"]
        plans = [
            {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the selected fix"},
            {"plan_id": "verify", "title": "Verify", "summary": "Check the original signal"},
        ]
        self.center.record_health_update(
            created["incident_id"],
            "health-plans-attached-1",
            "health.plans_attached",
            {"plans": plans},
            actor="omniroute",
        )
        initial = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (initial_delivery_id,)
        ).fetchone()
        self.assertEqual("queued", initial["status"])

        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        worker = DeliveryWorker(self.center, Telegram(), critical_repeat_seconds=600)
        self.assertEqual(1, worker.run_once())
        self.assertEqual(1, len(sent))
        self.assertEqual(3, len(sent[0]["health_plans"]))
        remaining = self.center._connection.execute(
            "SELECT delivery_key, status FROM deliveries WHERE incident_id = ? AND status = 'queued'",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual([], remaining)

    def test_attaching_plans_keeps_the_existing_initial_slot_canonical(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-plans-revive-cancelled-slot",
            {**self.event, "event_type": "health.degraded"},
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "health.plans", 0)
        self.center._connection.execute(
            "UPDATE deliveries SET status = 'cancelled', last_error = 'Telegram mode was inactive' WHERE id = ?",
            (delivery_id,),
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-plans-revive-cancelled-slot-1",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the selected fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the original signal"},
            ]},
            actor="omniroute",
        )
        row = self.center._connection.execute(
            "SELECT status, last_error FROM deliveries WHERE id = ?", (delivery_id,)
        ).fetchone()
        self.assertEqual("cancelled", row["status"])
        self.assertEqual("queued", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])

    def test_claimed_initial_health_delivery_is_not_sent_after_plans_supersede_it(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-claimed-race",
            {**self.event, "event_type": "health.degraded"},
        )
        initial_delivery_id = created["initial_delivery_id"]
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([initial_delivery_id], [item["id"] for item in claimed])
        plans = [
            {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the selected fix"},
            {"plan_id": "verify", "title": "Verify", "summary": "Check the original signal"},
        ]
        self.center.record_health_update(
            created["incident_id"],
            "health-claimed-race-plans",
            "health.plans_attached",
            {"plans": plans},
            actor="omniroute",
        )
        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        worker = DeliveryWorker(self.center, Telegram())
        worker.deliver(claimed[0])
        for delivery in self.center.claim_due_deliveries(now_epoch=10**12):
            worker.deliver(delivery)
        self.assertEqual(1, len(sent))

    def test_synthetic_health_canary_does_not_create_a_user_facing_card(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-synthetic-canary",
            {**self.event, "event_type": "health.degraded", "correlation_id": "corr:live-health-canary:test"},
        )
        plans = [
            {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the selected fix"},
            {"plan_id": "verify", "title": "Verify", "summary": "Check the original signal"},
        ]
        self.center.record_health_update(
            created["incident_id"],
            "health-synthetic-canary-plans",
            "health.plans_attached",
            {"plans": plans, "correlation_id": "health:real-looking-callback"},
            actor="omniroute",
        )
        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        self.assertEqual(1, DeliveryWorker(self.center, Telegram()).run_once())
        self.assertEqual([], sent)
        self.assertEqual("cancelled", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])

    def test_custom_health_consumer_also_sends_before_plans(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-consumer-gate",
            {**self.event, "event_type": "health.degraded"},
        )
        delivery_id = self.center._schedule_delivery(
            created["incident_id"],
            "telegram.consumer:custom",
            "initial",
            0,
        )
        self.center.complete_delivery(created["initial_delivery_id"], "cancelled", "isolated custom consumer test")
        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        worker = DeliveryWorker(self.center, Telegram())
        self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT status, last_error FROM deliveries WHERE id = ?", (delivery_id,)
        ).fetchone()
        self.assertEqual("sent", row["status"])
        self.assertIsNone(row["last_error"])
        self.assertEqual(1, len(sent))

    def test_sent_legacy_initial_does_not_schedule_a_second_health_card(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-sent-legacy",
            {**self.event, "event_type": "health.degraded"},
        )
        legacy_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([legacy_id], [item["id"] for item in claimed])
        self.center.complete_delivery(legacy_id, "sent")
        self.center.record_health_update(
            created["incident_id"],
            "health-sent-legacy-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        rows = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND channel = 'telegram.main' AND delivery_key LIKE ?",
            (created["incident_id"], f"{created['incident_id']}:%:health.plans"),
        ).fetchall()
        self.assertEqual([], rows)
        self.assertIsNotNone(self.center._connection.execute(
            "SELECT 1 FROM audit_events WHERE incident_id = ? AND type = 'health.legacy_card_migration_required'",
            (created["incident_id"],),
        ).fetchone())
        self.assertEqual("degraded", self.center.health()["status"])

    def test_compliant_sent_health_card_is_retained_without_migration_gate(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-sent-compliant",
            {**self.event, "event_type": "health.degraded"},
        )
        legacy_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([legacy_id], [item["id"] for item in claimed])
        self.center.complete_delivery(
            legacy_id,
            "sent",
            result={
                "message_id": 77,
                "chat_id": "-100123",
                "health_plan_ids": ["observe", "repair", "verify"],
                "health_button_count": 3,
                "health_signed_callback_count": 3,
            },
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-sent-compliant-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        self.assertIsNone(self.center._connection.execute(
            "SELECT 1 FROM audit_events WHERE incident_id = ? AND type = 'health.legacy_card_migration_required'",
            (created["incident_id"],),
        ).fetchone())

    def test_legacy_sent_card_with_message_identity_is_edited_in_place(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-legacy-edit",
            {**self.event, "event_type": "health.degraded"},
        )
        source_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.complete_delivery(source_id, "sent", result={
            "message_id": 88,
            "chat_id": "-100123",
            "overflow_document_message_id": 89,
        })
        self.center.record_health_update(
            created["incident_id"],
            "health-legacy-edit-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        edit = self.center._connection.execute(
            "SELECT id, target_json, status FROM deliveries WHERE incident_id = ? AND channel = 'telegram.edit'",
            (created["incident_id"],),
        ).fetchone()
        self.assertIsNotNone(edit)
        self.assertEqual("queued", edit["status"])
        self.assertIn('"source_delivery_id": "' + source_id + '"', edit["target_json"])
        self.assertEqual([source_id], [item["id"] for item in claimed])

        edited: list[tuple[int, str, int | None]] = []

        class Telegram:
            def edit_health_card(
                self,
                _payload: dict[str, object],
                message_id: int,
                chat_id: str,
                overflow_document_message_id: int | None = None,
            ) -> dict[str, object]:
                edited.append((message_id, chat_id, overflow_document_message_id))
                return {
                    "message_id": message_id,
                    "chat_id": chat_id,
                    "health_plan_ids": ["observe", "repair", "verify"],
                    "health_button_count": 3,
                    "health_signed_callback_count": 3,
                    "edited_in_place": True,
                }

        worker = DeliveryWorker(self.center, Telegram())
        self.assertEqual(1, worker.run_once())
        self.assertEqual([(88, "-100123", 89)], edited)
        source_result = self.center._connection.execute(
            "SELECT result_json FROM deliveries WHERE id = ?", (source_id,)
        ).fetchone()["result_json"]
        self.assertNotIn('"edited_in_place": true', source_result)
        edit_result = self.center._connection.execute(
            "SELECT result_json FROM deliveries WHERE id = ?", (edit["id"],)
        ).fetchone()["result_json"]
        self.assertIn('"edited_in_place": true', edit_result)
        self.assertEqual("superseded", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (edit["id"],)
        ).fetchone()["status"])

    def test_repeated_plan_attachment_reuses_queued_legacy_edit(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-legacy-edit-idempotent",
            {**self.event, "event_type": "health.degraded"},
        )
        source_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.complete_delivery(source_id, "sent", result={"message_id": 89, "chat_id": "-100123"})
        plans = {"plans": [
            {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
            {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
        ]}
        self.center.record_health_update(created["incident_id"], "health-legacy-edit-idempotent-1", "health.plans_attached", plans, actor="omniroute")
        first_edit = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id = ? AND channel = 'telegram.edit'",
            (created["incident_id"],),
        ).fetchone()
        self.center.record_health_update(created["incident_id"], "health-legacy-edit-idempotent-2", "health.plans_attached", plans, actor="omniroute")
        second_edit = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id = ? AND channel = 'telegram.edit'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual((first_edit["id"], "queued"), (second_edit["id"], second_edit["status"]))

    def test_new_plan_bundle_replaces_uncertain_legacy_edit(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-legacy-edit-new-bundle",
            {**self.event, "event_type": "health.degraded"},
        )
        source_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.complete_delivery(source_id, "sent", result={"message_id": 90, "chat_id": "-100123"})
        first_plans = {"plans": [
            {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
            {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
        ]}
        self.center.record_health_update(created["incident_id"], "health-legacy-edit-new-bundle-1", "health.plans_attached", first_plans, actor="omniroute")
        first_edit = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND channel = 'telegram.edit'",
            (created["incident_id"],),
        ).fetchone()
        self.center.complete_delivery(first_edit["id"], "uncertain", "Telegram HTTP 400")

        second_plans = {"plans": [dict(plan, title=f"{plan['title']} now") for plan in first_plans["plans"]]}
        self.center.record_health_update(created["incident_id"], "health-legacy-edit-new-bundle-2", "health.plans_attached", second_plans, actor="omniroute")
        edits = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id = ? AND channel = 'telegram.edit' ORDER BY created_at, rowid",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual(2, len(edits))
        self.assertEqual(("reconciliation_pending", "queued"), tuple(row["status"] for row in edits))
        self.assertNotEqual(edits[0]["id"], edits[1]["id"])

    def test_successor_persistence_failure_does_not_requeue_sent_delivery(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Successor persistence failure",
            policy=[
                {"id": "matrix-root-failure", "platform": "matrix", "action": "call", "target": {"room_id": "!ops:example.org"}, "retry_interval_seconds": 30, "max_repeats": 1},
                {"id": "phone-successor-failure", "platform": "phone", "action": "call", "target": {"device": "operator"}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "matrix-root-failure"},
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "successor-persistence-failure", self.event)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        original_schedule = self.center._schedule_delivery

        def fail_schedule(*_args: object, **_kwargs: object) -> str:
            raise RuntimeError("successor persistence failed")

        self.center._schedule_delivery = fail_schedule
        try:
            self.center.complete_delivery(claimed[0]["id"], "sent")
        finally:
            self.center._schedule_delivery = original_schedule
        self.assertEqual("sent", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (claimed[0]["id"],)
        ).fetchone()["status"])

    def test_sent_legacy_row_quarantines_an_existing_queued_plan_row(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-sent-legacy-with-plan-row",
            {**self.event, "event_type": "health.degraded"},
        )
        legacy_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([legacy_id], [item["id"] for item in claimed])
        self.center.complete_delivery(legacy_id, "sent")
        queued_plan_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "health.plans", 0)
        self.center.record_health_update(
            created["incident_id"],
            "health-sent-legacy-with-plan-row-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        status = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (queued_plan_id,)
        ).fetchone()["status"]
        self.assertEqual("cancelled", status)

    def test_claimed_initial_coalesces_with_an_existing_queued_plan_row(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-claimed-with-plan-row",
            {**self.event, "event_type": "health.degraded"},
        )
        initial_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([initial_id], [item["id"] for item in claimed])
        plan_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "health.plans", 0)
        self.center.record_health_update(
            created["incident_id"],
            "health-claimed-with-plan-row-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        self.assertEqual("cancelled", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (initial_id,)
        ).fetchone()["status"])
        self.assertEqual("queued", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (plan_id,)
        ).fetchone()["status"])

    def test_sent_main_coalesces_with_a_claimed_custom_telegram_row(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-sent-with-custom-row",
            {**self.event, "event_type": "health.degraded"},
        )
        main_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        main_claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([main_id], [item["id"] for item in main_claimed])
        self.center.complete_delivery(main_id, "sent")
        custom_id = self.center._schedule_delivery(created["incident_id"], "telegram.consumer:custom", "initial", 0)
        custom_claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([custom_id], [item["id"] for item in custom_claimed])
        self.center.record_health_update(
            created["incident_id"],
            "health-sent-with-custom-row-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        self.assertEqual("cancelled", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (custom_id,)
        ).fetchone()["status"])

    def test_generic_telegram_root_coalesces_with_health_plan_delivery(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-generic-telegram-root",
            {**self.event, "event_type": "health.degraded"},
        )
        generic_id = self.center._schedule_delivery(created["incident_id"], "telegram.message", "step:custom:repeat:1", 0)
        self.center.record_health_update(
            created["incident_id"],
            "health-generic-telegram-root-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        self.assertEqual("queued", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])
        self.assertEqual("cancelled", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (generic_id,)
        ).fetchone()["status"])
        self.assertEqual(1, len(self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND channel = 'telegram.main'",
            (created["incident_id"],),
        ).fetchall()))

    def test_stale_lease_generation_cannot_send_after_reclaim(self) -> None:
        created = self.center.create_event("producer", "stale-lease-generation", self.event)
        first = self.center.claim_due_deliveries(now_epoch=10**12, lease_seconds=30)
        reclaimed = self.center.claim_due_deliveries(now_epoch=10**12 + 30, lease_seconds=30)
        self.assertEqual([created["initial_delivery_id"]], [item["id"] for item in first])
        self.assertEqual([created["initial_delivery_id"]], [item["id"] for item in reclaimed])
        sent: list[dict[str, object]] = []

        class Telegram:
            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        worker = DeliveryWorker(self.center, Telegram())
        worker.deliver(first[0])
        self.assertEqual([], sent)
        self.assertEqual("claimed", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])
        worker.deliver(reclaimed[0])
        self.assertEqual(1, len(sent))
        self.assertEqual("sent", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])

    def test_stale_lease_exception_cannot_requeue_reclaimed_delivery(self) -> None:
        created = self.center.create_event("producer", "stale-lease-exception", self.event)
        first = self.center.claim_due_deliveries(now_epoch=10**12, lease_seconds=180)
        self.assertEqual([created["initial_delivery_id"]], [item["id"] for item in first])
        center = self.center

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                center.claim_due_deliveries(now_epoch=10**12 + 180, lease_seconds=180)
                raise RuntimeError("transport failed after lease reclaim")

        worker = DeliveryWorker(self.center, Telegram())
        worker.deliver(first[0])
        row = self.center._connection.execute(
            "SELECT status, attempt FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("reconciliation_pending", row["status"])
        self.assertEqual(1, row["attempt"])

    def test_send_reservation_is_not_reclaimed_after_worker_crash(self) -> None:
        created = self.center.create_event("producer", "send-reservation", self.event)
        first = self.center.claim_due_deliveries(now_epoch=10**12, lease_seconds=30)
        self.assertEqual([created["initial_delivery_id"]], [item["id"] for item in first])
        self.assertTrue(self.center.reserve_delivery_send(
            first[0]["id"], claimed_at=first[0]["claimed_at"], attempt=first[0]["attempt"]
        ))
        reopened = NotificationCenter(Path(self.tempdir.name) / "notify.sqlite3", {"producer": {"project": "hermes", "max_severity": "emergency"}}, default_quiet_hours=[])
        self.assertEqual([], reopened.claim_due_deliveries(now_epoch=10**12 + 30, lease_seconds=30))
        self.assertEqual("sending", reopened._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])
        reopened._connection.close()

    def test_post_send_failure_cannot_requeue_a_sent_delivery(self) -> None:
        created = self.center.create_event("producer", "post-send-failure", self.event)

        class Telegram:
            def send(self, _payload: dict[str, object]) -> dict[str, object]:
                return {"message_id": 91, "chat_id": "-100123"}

        worker = DeliveryWorker(self.center, Telegram())

        def fail_after_send(_delivery: dict[str, object], _incident: dict[str, object]) -> None:
            raise RuntimeError("follow-up scheduling failed")

        worker._after_telegram_delivery = fail_after_send
        worker.run_once()
        self.assertEqual("sent", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["status"])

    def test_health_plans_do_not_cancel_an_inflight_send_or_schedule_a_second_card(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-inflight-send",
            {**self.event, "event_type": "health.degraded"},
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual([delivery_id], [item["id"] for item in claimed])
        self.assertTrue(self.center.reserve_delivery_send(
            delivery_id, claimed_at=claimed[0]["claimed_at"], attempt=claimed[0]["attempt"]
        ))
        self.center.record_health_update(
            created["incident_id"],
            "health-inflight-send-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        rows = self.center._connection.execute(
            "SELECT status, delivery_key FROM deliveries WHERE incident_id = ? ORDER BY created_at",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual([("sending", f"{created['incident_id']}:telegram.main:initial")], [(row["status"], row["delivery_key"]) for row in rows])

    def test_uncertain_health_send_blocks_plan_card_until_reconciled(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-uncertain-send",
            {**self.event, "event_type": "health.degraded"},
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.reserve_delivery_send(delivery_id, claimed[0]["claimed_at"], claimed[0]["attempt"])
        self.center.complete_delivery(
            delivery_id,
            "uncertain",
            "external outcome unknown",
            claimed_at=claimed[0]["claimed_at"],
            attempt=claimed[0]["attempt"],
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-uncertain-send-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        self.assertEqual([], self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND delivery_key LIKE ?",
            (created["incident_id"], f"{created['incident_id']}:%:health.plans"),
        ).fetchall())
        self.assertIsNotNone(self.center._connection.execute(
            "SELECT 1 FROM audit_events WHERE incident_id = ? AND type = 'health.uncertain_delivery_reconciliation_required'",
            (created["incident_id"],),
        ).fetchone())

    def test_multiple_sent_health_cards_block_new_plan_delivery(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-multiple-sent",
            {**self.event, "event_type": "health.degraded"},
        )
        first_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        second_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "health.plans", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual({first_id, second_id}, {item["id"] for item in claimed})
        result = {
            "message_id": 101,
            "chat_id": "-100123",
            "health_plan_ids": ["observe", "repair", "verify"],
            "health_button_count": 3,
            "health_signed_callback_count": 3,
        }
        for delivery in claimed:
            self.center.complete_delivery(delivery["id"], "sent", result=result)
        self.center.record_health_update(
            created["incident_id"],
            "health-multiple-sent-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        plan_rows = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id = ? AND delivery_key LIKE ?",
            (created["incident_id"], f"{created['incident_id']}:%:health.plans"),
        ).fetchall()
        self.assertEqual([(second_id, "sent")], [(row["id"], row["status"]) for row in plan_rows])
        self.assertIsNotNone(self.center._connection.execute(
            "SELECT 1 FROM audit_events WHERE incident_id = ? AND type = 'health.multiple_sent_delivery_reconciliation_required'",
            (created["incident_id"],),
        ).fetchone())
        self.assertEqual("degraded", self.center.health()["status"])

    def test_sent_and_sending_health_cards_block_new_plan_delivery(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-sent-and-sending",
            {**self.event, "event_type": "health.degraded"},
        )
        sent_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        sending_id = self.center._schedule_delivery(created["incident_id"], "telegram.consumer:custom", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual({sent_id, sending_id}, {item["id"] for item in claimed})
        sending_claim = next(item for item in claimed if item["id"] == sending_id)
        self.center.complete_delivery(sent_id, "sent", result={
            "message_id": 102,
            "chat_id": "-100123",
            "health_plan_ids": ["observe", "repair", "verify"],
            "health_button_count": 3,
            "health_signed_callback_count": 3,
        })
        with mock.patch("notification_center.core.time.time", return_value=float(sending_claim["claimed_at"]) + 60):
            self.assertTrue(self.center.reserve_delivery_send(
                sending_id, sending_claim["claimed_at"], sending_claim["attempt"]
            ))
        self.center.record_health_update(
            created["incident_id"],
            "health-sent-and-sending-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        statuses = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id = ? ORDER BY id", (created["incident_id"],)
        ).fetchall()
        self.assertEqual({sent_id: "sent", sending_id: "sending"}, {row["id"]: row["status"] for row in statuses})
        self.assertIsNotNone(self.center._connection.execute(
            "SELECT 1 FROM audit_events WHERE incident_id = ? AND type = 'health.sent_and_sending_reconciliation_required'",
            (created["incident_id"],),
        ).fetchone())

    def test_health_generic_telegram_policy_does_not_schedule_repeats(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Health generic Telegram",
            policy=[
                {
                    "id": "telegram-health-root",
                    "platform": "telegram",
                    "action": "message",
                    "target": {"chat_id": -100123},
                    "retry_interval_seconds": 60,
                    "max_repeats": 2,
                },
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "health-generic-repeat",
            {**self.event, "event_type": "health.degraded"},
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-generic-repeat-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        sent: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        worker = DeliveryWorker(self.center, Telegram())
        self.assertEqual(1, worker.run_once())
        self.assertEqual(1, len(sent))
        queued = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND status IN ('queued', 'claimed')",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual([], queued)

    def test_health_skips_telegram_repeat_but_keeps_matrix_successor(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Health Telegram then Matrix",
            policy=[
                {
                    "id": "telegram-health-root-successor",
                    "platform": "telegram",
                    "action": "message",
                    "target": {"chat_id": -100123},
                    "retry_interval_seconds": 60,
                    "max_repeats": 2,
                },
                {
                    "id": "telegram-health-middle",
                    "platform": "telegram",
                    "action": "message",
                    "target": {"chat_id": -100123},
                    "retry_interval_seconds": 30,
                    "max_repeats": 1,
                    "previous_step_id": "telegram-health-root-successor",
                },
                {
                    "id": "matrix-health-successor",
                    "platform": "matrix",
                    "action": "call",
                    "target": {"room_id": "!ops:example.org"},
                    "retry_interval_seconds": 30,
                    "max_repeats": 1,
                    "previous_step_id": "telegram-health-middle",
                },
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "health-telegram-matrix-successor",
            {**self.event, "event_type": "health.degraded"},
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-telegram-matrix-successor-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )

        class Telegram:
            active_modes = {"decisions"}

            def send(self, _payload: dict[str, object]) -> None:
                return None

        self.assertEqual(1, DeliveryWorker(self.center, Telegram()).run_once())
        rows = self.center._connection.execute(
            "SELECT channel, status FROM deliveries WHERE incident_id = ? ORDER BY created_at",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual([("telegram.message", "sent"), ("matrix.call", "queued")], [(row["channel"], row["status"]) for row in rows])

    def test_health_phone_pre_call_does_not_send_a_second_telegram_card(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-phone-precall",
            {**self.event, "event_type": "health.degraded"},
        )
        initial_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        self.center.record_health_update(
            created["incident_id"],
            "health-phone-precall-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        phone_id = self.center._schedule_delivery(created["incident_id"], "android.phone.call", "escalation", 0)
        sent: list[dict[str, object]] = []
        calls: list[dict[str, object]] = []

        class Telegram:
            active_modes = {"decisions"}

            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        class Android:
            can_phone_call = True

            def phone_call(self, payload: dict[str, object]) -> None:
                calls.append(payload)

        worker = DeliveryWorker(
            self.center,
            Telegram(),
            android_phone=Android(),
            android_phone_quiet_start_hour=0,
            android_phone_quiet_end_hour=0,
        )
        self.assertEqual(2, worker.run_once())
        self.assertEqual(1, len(sent))
        self.assertEqual(1, len(calls))
        self.assertEqual("sent", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (initial_id,)
        ).fetchone()["status"])
        self.assertEqual("sent", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (phone_id,)
        ).fetchone()["status"])

    def test_custom_health_initial_coalesces_with_plan_card(self) -> None:
        created = self.center.create_event(
            "producer",
            "health-custom-coalesce",
            {**self.event, "event_type": "health.degraded"},
        )
        custom_id = self.center._schedule_delivery(
            created["incident_id"], "telegram.consumer:custom", "initial", 0,
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-custom-coalesce-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        main_rows = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id = ? AND channel = 'telegram.main'",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual(1, len(main_rows))
        self.assertEqual("cancelled", main_rows[0]["status"])
        self.assertEqual("queued", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (custom_id,)
        ).fetchone()["status"])

    def test_confirmed_matrix_answer_acknowledges_only_that_incident(self) -> None:
        created = self.center.create_event("producer", "create", self.event)
        self.center.complete_delivery(created["initial_delivery_id"], "sent")
        self.center.schedule_escalation(created["incident_id"], "matrix.call", due_epoch=0)
        calls: list[dict[str, object]] = []

        class Matrix:
            def send(self, payload: dict[str, object]) -> dict[str, object]:
                calls.append(payload)
                return {"answered": True, "actor": "@bezrabotnyi:chat.example"}

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                raise AssertionError("Telegram is not the matrix escalation adapter")

        self.assertEqual(1, DeliveryWorker(self.center, Telegram(), matrix_call=Matrix(),
                                                 android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0).run_once())
        self.assertEqual("acknowledged", self.center.get_incident(created["incident_id"])["state"])
        self.assertEqual(1, len(calls))
        receipt = self.center._connection.execute(
            "SELECT status, result_json FROM deliveries WHERE incident_id=? AND channel='matrix.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual("sent", receipt["status"])
        self.assertTrue(json.loads(receipt["result_json"])["answered"])

    def test_initial_critical_telegram_delivery_schedules_one_matrix_call(self) -> None:
        created = self.center.create_event("producer", "create", {**self.event, "severity": "critical"})
        self._pending_question_delivery(created["incident_id"], "critical-matrix-question")

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        worker = DeliveryWorker(self.center, Telegram(), matrix_call=object(), critical_call_escalation_seconds=60)
        self.assertEqual(1, worker.run_once())
        queued = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual(["matrix.call"], [item["channel"] for item in queued])
        self.assertEqual(created["incident_id"], queued[0]["incident_id"])

    def test_automatic_calls_can_be_disabled_without_restarting_worker(self) -> None:
        created = self.center.create_event("producer", "runtime-disable", self.event)
        self.center.complete_delivery(created["initial_delivery_id"], "sent")
        self.center.schedule_escalation(created["incident_id"], "android.phone.call", due_epoch=0)
        self.center.set_runtime_setting("automatic_calls_enabled", "false")
        calls: list[dict[str, object]] = []

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            def phone_call(self, payload: dict[str, object]) -> None:
                calls.append(payload)

        worker = DeliveryWorker(self.center, Telegram(), android_phone=Android())
        self.assertEqual(1, worker.run_once())
        self.assertEqual([], calls)
        status = self.center._connection.execute(
            "SELECT status, last_error FROM deliveries WHERE channel = 'android.phone.call' AND incident_id = ?",
            (created["incident_id"],),
        ).fetchone()
        self.assertEqual("cancelled", status["status"])
        self.assertEqual("automatic calls disabled by operator", status["last_error"])

    def test_runtime_phone_delay_is_used_for_new_escalations(self) -> None:
        created = self.center.create_event("producer", "runtime-delay", {**self.event, "severity": "critical"})
        self._pending_question_delivery(created["incident_id"], "runtime-delay-question")

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            can_phone_call = True

        self.center.set_runtime_setting("android_phone_call_escalation_seconds", "17")
        worker = DeliveryWorker(self.center, Telegram(), android_phone=Android(), android_phone_call_escalation_seconds=600)
        with mock.patch("notification_center.http_api.time.time", return_value=10**12):
            self.assertEqual(1, worker.run_once())
        row = self.center._connection.execute(
            "SELECT due_at FROM deliveries WHERE incident_id = ? AND channel = 'android.phone.call'",
            (created["incident_id"],),
        ).fetchone()
        self.assertAlmostEqual(10**12 + 17, row["due_at"])

    def test_critical_repeats_while_open_and_calls_matrix_after_its_deadline(self) -> None:
        created = self.center.create_event("producer", "critical-repeat", {**self.event, "severity": "critical"})
        self._pending_question_delivery(created["incident_id"], "critical-repeat-question")

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        worker = DeliveryWorker(
            self.center,
            Telegram(),
            matrix_call=object(),
            critical_repeat_seconds=600,
            critical_call_escalation_seconds=3600,
        )
        self.assertEqual(1, worker.run_once())
        rows = self.center._connection.execute(
            "SELECT channel, delivery_key FROM deliveries WHERE incident_id = ? AND status = 'queued' ORDER BY delivery_key",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual(
            [("matrix.call", f"{created['incident_id']}:matrix.call:escalation"), ("telegram.main", f"{created['incident_id']}:telegram.main:repeat:1")],
            [(row["channel"], row["delivery_key"]) for row in rows],
        )

    def test_emergency_schedules_matrix_without_repeat(self) -> None:
        emergency = {**self.event, "severity": "emergency", "dedup_key": "gateway:emergency"}
        created = self.center.create_event("producer", "emergency", emergency)

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        worker = DeliveryWorker(self.center, Telegram(), matrix_call=object(), emergency_call_escalation_seconds=600)
        self.assertEqual(1, worker.run_once())
        rows = self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE incident_id = ? AND status = 'queued' ORDER BY channel",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual(["matrix.call"], [row["channel"] for row in rows])

    def test_important_is_single_shot_without_repeat_or_call(self) -> None:
        important = {**self.event, "severity": "important", "dedup_key": "gateway:important"}
        with mock.patch.dict("os.environ", {"TELEGRAM_ACTIVE_MODES_JSON": '["decisions","notify","log"]'}):
            created = self.center.create_event("producer", "important", important)
        self._pending_question_delivery(created["incident_id"], "important-question")

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        worker = DeliveryWorker(
            self.center,
            Telegram(),
            matrix_call=object(),
            critical_repeat_seconds=600,
            critical_call_escalation_seconds=3600,
            emergency_call_escalation_seconds=600,
        )
        self.assertEqual(1, worker.run_once())
        rows = self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE incident_id = ? AND status = 'queued'",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual([], rows)

    def test_unanswered_matrix_call_falls_back_to_s21(self) -> None:
        created = self.center.create_event("producer", "matrix-fallback", self.event)
        self.center.complete_delivery(created["initial_delivery_id"], "sent")
        self.center.schedule_escalation(created["incident_id"], "matrix.call", due_epoch=0)

        class Matrix:
            def send(self, _payload: dict[str, object]) -> dict[str, object]:
                return {"answered": False, "actor": None}

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                raise AssertionError("Telegram is not the matrix fallback adapter")

        class Android:
            can_phone_call = True

        self.assertEqual(1, DeliveryWorker(self.center, Telegram(), matrix_call=Matrix(), android_phone=Android(),
                                                 android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0).run_once())
        queued = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual(
            ["android.phone.call", "telegram.main"],
            sorted(item["channel"] for item in queued),
        )

    def test_failed_middle_policy_delivery_schedules_both_neighbours(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Adjacent fallback",
            policy=[
                {"id": "telegram-first", "platform": "telegram", "action": "message", "target": {"chat_id": -100123}, "retry_interval_seconds": 30, "max_repeats": 1},
                {"id": "matrix-middle", "platform": "matrix", "action": "call", "target": {"room_id": "!ops:example.org"}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "telegram-first"},
                {"id": "phone-last", "platform": "phone", "action": "call", "target": {"device": "operator"}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "matrix-middle"},
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"], "adjacent-fallback", self.event
        )
        root = self.center.claim_due_deliveries(now_epoch=10**12)[0]
        self.center.complete_delivery(root["id"], "sent")
        middle = self.center.claim_due_deliveries(now_epoch=10**12)[0]

        self.center.complete_delivery(middle["id"], "failed", "provider unavailable")

        queued = self.center.claim_due_deliveries(now_epoch=10**12)
        self.assertEqual(
            ["phone.call", "telegram.message"],
            sorted(item["channel"] for item in queued),
        )

    def test_initial_critical_delivery_schedules_one_phone_call_after_configured_delay(self) -> None:
        created = self.center.create_event("producer", "create", {**self.event, "severity": "critical"})
        self._pending_question_delivery(created["incident_id"], "critical-phone-question")

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            can_phone_call = True

            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []

            def phone_call(self, payload: dict[str, object]) -> None:
                self.calls.append(payload)

        android = Android()
        worker = DeliveryWorker(
            self.center,
            Telegram(),
            android_phone=android,
            android_phone_call_escalation_seconds=600,
            android_phone_quiet_start_hour=0,
            android_phone_quiet_end_hour=0,
        )
        with mock.patch("notification_center.http_api.time.time", return_value=10**12):
            self.assertEqual(1, worker.run_once())

        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=(10**12) + 599.0))
        due = self.center.claim_due_deliveries(now_epoch=(10**12) + 600.0)
        self.assertEqual(["android.phone.call"], [item["channel"] for item in due])
        worker.deliver(due[0])
        self.assertEqual(1, len(android.calls))
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=10**12))

    def test_critical_phone_call_sends_context_before_call(self) -> None:
        created = self.center.create_event("producer", "pre-call-context", {**self.event, "severity": "critical"})
        initial_id = self._pending_question_delivery(created["incident_id"], "pre-call-context-question")
        self.center.complete_delivery(initial_id, "sent")
        self.center.schedule_escalation(created["incident_id"], "android.phone.call", due_epoch=0)
        order: list[str] = []

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                order.append("telegram")

        class Android:
            def phone_call(self, _payload: dict[str, object]) -> None:
                order.append("phone")

        due = self.center.claim_due_deliveries(now_epoch=0)
        DeliveryWorker(
            self.center,
            Telegram(),
            android_phone=Android(),
            android_phone_quiet_start_hour=0,
            android_phone_quiet_end_hour=0,
        ).deliver(due[0])
        self.assertEqual(["telegram", "phone"], order)

    def test_critical_phone_call_is_suppressed_when_context_receipt_is_unknown(self) -> None:
        created = self.center.create_event("producer", "pre-call-unknown", {**self.event, "severity": "critical"})
        initial_id = self._pending_question_delivery(created["incident_id"], "pre-call-unknown-question")
        self.center.complete_delivery(initial_id, "sent")
        phone_id = self.center.schedule_escalation(created["incident_id"], "android.phone.call", due_epoch=0)
        telegram_calls: list[str] = []
        phone_calls: list[str] = []

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                telegram_calls.append("attempt")
                raise TimeoutError("Telegram receipt lost")

        class Android:
            def phone_call(self, _payload: dict[str, object]) -> None:
                phone_calls.append("dial")

        worker = DeliveryWorker(
            self.center, Telegram(), android_phone=Android(),
            android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0,
        )
        self.assertEqual(1, worker.run_once())
        context = self.center._connection.execute(
            "SELECT id, status FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:pre-call:%'",
            (created["incident_id"],),
        ).fetchone()
        self.assertIsNotNone(context)
        self.assertEqual("reconciliation_pending", context["status"])
        self.assertEqual("cancelled", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id=?", (phone_id,)
        ).fetchone()["status"])
        self.assertEqual(["attempt"], telegram_calls)
        self.assertEqual([], phone_calls)
        self.assertEqual(0, worker.run_once())
        self.assertEqual(["attempt"], telegram_calls)

    def test_consumer_telegram_uses_policy_target_and_keeps_existing_phone_deadline(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Gateway producer",
            policy=[
                {"kind": "telegram", "chat_id": -100123, "topic_id": 42},
                {"kind": "phone", "delay_seconds": 600},
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "consumer-dispatch", self.event)
        sent: list[dict[str, object]] = []

        class Telegram:
            def send(self, payload: dict[str, object]) -> None:
                sent.append(payload)

        class Android:
            def __init__(self) -> None:
                self.calls: list[dict[str, object]] = []

            def phone_call(self, payload: dict[str, object]) -> None:
                self.calls.append(payload)

        android = Android()
        worker = DeliveryWorker(
            self.center,
            Telegram(),
            android_phone=android,
            android_phone_quiet_start_hour=0,
            android_phone_quiet_end_hour=0,
        )
        deadlines = self.center._connection.execute(
            "SELECT channel, due_at FROM deliveries WHERE incident_id = ? ORDER BY due_at", (created["incident_id"],)
        ).fetchall()
        initial = self.center.claim_due_deliveries(now_epoch=deadlines[0]["due_at"])
        self.assertEqual(1, len(initial))
        worker.deliver(initial[0])
        self.assertEqual({"chat_id": -100123, "topic_id": 42}, sent[0]["target"])
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=deadlines[1]["due_at"] - 0.1))
        due = self.center.claim_due_deliveries(now_epoch=deadlines[1]["due_at"])
        self.assertEqual(["android.phone.call"], [item["channel"] for item in due])
        worker.deliver(due[0])
        self.assertEqual(1, len(android.calls))

    def test_consumer_matrix_is_not_delivered_before_its_policy_deadline(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            max_severity="emergency",
            name="Matrix producer",
            policy=[
                {"kind": "telegram", "chat_id": -100123},
                {"kind": "matrix", "delay_seconds": 120},
                {"kind": "phone", "delay_seconds": 600},
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "consumer-matrix", self.event)
        calls: list[dict[str, object]] = []

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Matrix:
            def send(self, payload: dict[str, object]) -> dict[str, object]:
                calls.append(payload)
                return {"answered": False, "actor": None}

        worker = DeliveryWorker(self.center, Telegram(), matrix_call=Matrix(),
                                   android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0)
        rows = self.center._connection.execute(
            "SELECT channel, due_at FROM deliveries WHERE incident_id = ? ORDER BY due_at",
            (created["incident_id"],),
        ).fetchall()
        initial = self.center.claim_due_deliveries(now_epoch=rows[0]["due_at"])
        worker.deliver(initial[0])
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=rows[1]["due_at"] - 0.01))
        due = self.center.claim_due_deliveries(now_epoch=rows[1]["due_at"])
        self.assertEqual(["matrix.call"], [item["channel"] for item in due])
        worker.deliver(due[0])
        self.assertEqual(1, len(calls))

    def test_resolved_critical_incident_cancels_phone_call_before_deadline(self) -> None:
        created = self.center.create_event("producer", "create", self.event)

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                return None

        class Android:
            can_phone_call = True

            def phone_call(self, _payload: dict[str, object]) -> None:
                raise AssertionError("resolved incident must not call the phone")

        worker = DeliveryWorker(self.center, Telegram(), android_phone=Android(), android_phone_call_escalation_seconds=600)
        with mock.patch("notification_center.http_api.time.time", return_value=10**12):
            self.assertEqual(1, worker.run_once())
        self.center.resolve(created["incident_id"], "test:reply")
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=(10**12) + 600.0))

    def test_matrix_answer_after_resolution_does_not_resurrect_the_incident(self) -> None:
        created = self.center.create_event("producer", "create", self.event)
        self.center.complete_delivery(created["initial_delivery_id"], "sent")
        self.center.schedule_escalation(created["incident_id"], "matrix.call", due_epoch=0)

        class Matrix:
            def send(_self, _payload: dict[str, object]) -> dict[str, object]:
                self.center.resolve(created["incident_id"], "producer")
                return {"answered": True, "actor": "@bezrabotnyi:chat.example"}

        class Telegram:
            def send(self, _payload: dict[str, object]) -> None:
                raise AssertionError("Telegram is not the matrix escalation adapter")

        self.assertEqual(1, DeliveryWorker(self.center, Telegram(), matrix_call=Matrix(),
                                                 android_phone_quiet_start_hour=0, android_phone_quiet_end_hour=0).run_once())
        self.assertEqual("resolved", self.center.get_incident(created["incident_id"])["state"])
        status = self.center._connection.execute(
            "SELECT status FROM deliveries WHERE incident_id = ? AND channel = 'matrix.call'", (created["incident_id"],)
        ).fetchone()["status"]
        # A real answered call remains delivered even when the source resolved
        # while it was in flight. ACK must not reopen the resolved incident.
        self.assertEqual("sent", status)

    def test_matrix_sender_posts_only_safe_incident_fields_and_requires_answer(self) -> None:
        received: dict[str, object] = {}

        class Response:
            status = 200

            def __enter__(self) -> "Response":
                return self

            def __exit__(self, *_args: object) -> None:
                return None

            def read(self) -> bytes:
                return b'{"ok":true,"answered":true,"target":"@bezrabotnyi:chat.example"}'

        def opener(request: object, timeout: float) -> Response:
            received["url"] = request.full_url
            received["body"] = request.data.decode()
            received["authorization"] = request.get_header("Authorization")
            received["timeout"] = timeout
            return Response()

        sender = MatrixCallSender("http://matrix-bridge.test/v1/calls", "bridge-token", runner=opener)
        result = sender.send({"incident": {"id": "inc_123", "title": "Outage", "body": "details", "project": "hermes", "severity": "critical"}})
        self.assertTrue(result["answered"])
        self.assertEqual("matrix:@bezrabotnyi:chat.example", result["actor"])
        self.assertEqual("http://matrix-bridge.test/v1/calls", received["url"])
        self.assertEqual("Bearer bridge-token", received["authorization"])
        self.assertIn('"incident_id": "inc_123"', str(received["body"]))
        self.assertNotIn("access_token", str(received["body"]))

        class Unanswered(Response):
            def read(self) -> bytes:
                return b'{"ok":true,"answered":false}'

        self.assertFalse(MatrixCallSender("http://bridge.test/v1/calls", "bridge-token", runner=lambda *_args, **_kwargs: Unanswered()).send({"incident": {"id": "inc_123", "title": "Outage", "body": "details", "project": "hermes", "severity": "critical"}})["answered"])


if __name__ == "__main__":
    unittest.main()
