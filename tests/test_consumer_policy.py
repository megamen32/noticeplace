"""Focused durable delivery-policy coverage for scoped consumers."""

from __future__ import annotations

import json
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

from notification_center.core import HEALTH_DIAGNOSIS_AGENT_JOB, NotificationCenter, ValidationError
from notification_center.http_api import telegram_delivery_destination


class ConsumerPolicyTests(unittest.TestCase):
    """Prove consumer policy, not producer payload, owns delivery targets."""

    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.center = NotificationCenter(
            Path(self.tempdir.name) / "notify.sqlite3",
            {"legacy": {"project": "hermes", "max_severity": "critical"}},
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    @staticmethod
    def event(**overrides: object) -> dict[str, object]:
        """An allowed business notification, not an internal detection incident."""
        event: dict[str, object] = {
            "schema": "notify.event.v1",
            "project": "hermes",
            "recipient": "operator",
            "kind": "notification",
            "severity": "critical",
            "event_type": "invoice.overdue",
            "title": "Срок оплаты счёта истёк",
            "dedup_key": "invoice:consumer",
        }
        event.update(overrides)
        return event

    def _policy_incident(self, severity: str) -> dict[str, object]:
        consumer = self.center.create_consumer(
            project="hermes", name="Critical detection", max_severity="critical",
            policy=[
                {"kind": "telegram", "chat_id": -100123, "topic_id": 7},
                {"kind": "matrix", "delay_seconds": 120},
                {"kind": "phone", "delay_seconds": 600},
            ],
        )
        return self.center.create_event(consumer["intake_token"], "policy-" + severity, self.event(
            kind="incident", severity=severity, event_type="monitor.failure",
            title="Disk is almost full", dedup_key="disk:" + severity))

    def test_critical_incident_is_one_group_message_without_calls(self) -> None:
        created = self._policy_incident("critical")
        rows = self.center._connection.execute(
            "SELECT id, channel, target_json FROM deliveries WHERE incident_id=?", (created["incident_id"],)).fetchall()
        self.assertEqual([created["initial_delivery_id"]], [row["id"] for row in rows])
        self.assertTrue(rows[0]["channel"].startswith("telegram."))
        self.assertEqual({"chat_id": -100123, "topic_id": 7},
                         {key: json.loads(rows[0]["target_json"])[key] for key in ("chat_id", "topic_id")})
        self.assertIsNone(self.center.schedule_telegram_repeat_if_active(created["incident_id"], 1, 0))
        for channel in ("matrix.call", "telegram.call", "android.phone.call", "matrix.message"):
            self.assertIsNone(self.center.schedule_escalation_if_active(created["incident_id"], channel, 0))
        self.assertIsNone(self.center.schedule_incident_call_chain_if_active(created["incident_id"], 0))

    def test_critical_incident_ignores_message_repeats_of_a_generic_policy(self) -> None:
        for kind, expected in (("incident", 1), ("notification", 2)):
            with self.subTest(kind=kind):
                consumer = self.center.create_consumer(
                    project="hermes", name="Generic " + kind, max_severity="critical",
                    policy=[{"id": "tg", "platform": "telegram", "action": "message", "target": {"chat_id": -100123},
                             "retry_interval_seconds": 60, "max_repeats": 2}])
                created = self.center.create_event(consumer["intake_token"], "generic-" + kind, self.event(
                    kind=kind, severity="critical", event_type="monitor.failure", dedup_key="generic:" + kind))
                claim = self.center.claim_due_deliveries(channel_group="message")[0]
                self.center.complete_delivery(claim["id"], "sent", claimed_at=claim["claimed_at"], attempt=claim["attempt"])
                self.assertEqual(expected, self.center._connection.execute(
                    "SELECT COUNT(*) FROM deliveries WHERE incident_id=?", (created["incident_id"],)).fetchone()[0])

    def test_open_card_moves_from_a_private_chat_to_the_group_once(self) -> None:
        event = self.event(dedup_key="moving-card")
        consumer = self.center.create_consumer(
            project="hermes", name="Moved", max_severity="critical",
            policy=[{"kind": "telegram", "chat_id": 42}, {"kind": "phone", "delay_seconds": 600}])

        def deliver(message_id: int, chat_id: str) -> dict[str, object]:
            claim = self.center.claim_due_deliveries(now_epoch=time.time() + 30, channel_group="message")[0]
            self.center.complete_delivery(claim["id"], "sent", claimed_at=claim["claimed_at"], attempt=claim["attempt"],
                                          result={"chat_id": chat_id, "message_id": message_id})
            return json.loads(claim["target_json"] or "{}")

        created = self.center.create_event(consumer["intake_token"], "moving-1", event)
        deliver(5, "42")
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42", "TELEGRAM_CHAT_ID": "-100123"}):
            self.assertIsNone(self.center.original_telegram_card(created["incident_id"]))
            self.center.create_event(consumer["intake_token"], "moving-2", event)
            self.assertNotIn("incident_card", deliver(6, "-100123"))
            self.assertEqual({"chat_id": "-100123", "message_id": 6},
                             self.center.original_telegram_card(created["incident_id"]))
            self.center.create_event(consumer["intake_token"], "moving-3", event)
            self.assertEqual({"chat_id": "-100123", "message_id": 6}, deliver(6, "-100123")["incident_card"])
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42", "TELEGRAM_CHAT_ID": "42"}):
            self.assertEqual({"chat_id": "42", "message_id": 5},
                             self.center.original_telegram_card(created["incident_id"]))

    def test_critical_incident_left_in_a_private_chat_gets_one_group_card(self) -> None:
        event = self.event(kind="incident", event_type="monitor.failure", dedup_key="critical-moving")
        created = self.center.create_event("legacy", "critical-1", event)
        incident_id = created["incident_id"]

        def deliver(message_id: int, chat_id: str) -> int:
            claims = self.center.claim_due_deliveries(now_epoch=time.time() + 30, channel_group="message")
            for claim in claims:
                self.center.complete_delivery(claim["id"], "sent", claimed_at=claim["claimed_at"], attempt=claim["attempt"],
                                              result={"chat_id": chat_id, "message_id": message_id})
            return len(claims)

        self.assertEqual(1, deliver(5, "42"))
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42", "TELEGRAM_CHAT_ID": "-100123"}):
            self.center.create_event("legacy", "critical-2", event)
            self.assertEqual(1, deliver(6, "-100123"))
            self.assertEqual({"chat_id": "-100123", "message_id": 6}, self.center.original_telegram_card(incident_id))
            self.center.create_event("legacy", "critical-3", event)
            self.assertEqual(0, deliver(7, "-100123"))

    def test_saved_private_destination_is_sent_to_the_default_group(self) -> None:
        payload = {"incident": {"severity": "emergency", "event_type": "invoice.overdue", "kind": "notification"},
                   "target": {"chat_id": 42, "topic_id": 3}}
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42"}):
            self.assertEqual("-100123", telegram_delivery_destination("-100123", {}, payload)["chat_id"])
            self.assertEqual({"chat_id": "42", "message_thread_id": "3"}, telegram_delivery_destination("42", {}, payload))

    def test_clicked_ai_card_in_a_private_chat_is_not_continued(self) -> None:
        created = self.center.create_event("legacy", "ai-card", self.event(dedup_key="ai-card"))
        incident_id = created["incident_id"]
        private = {"chat_id": "42", "message_id": 5}
        with self.center._lock, self.center._connection:
            self.center._schedule_delivery(
                incident_id, f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}", "ai-card", time.time(), {"ai_card": private})

        def refresh_target() -> dict[str, object]:
            delivery_id = self.center.queue_incident_card_refresh(incident_id)
            return json.loads(self.center._connection.execute(
                "SELECT target_json FROM deliveries WHERE id=?", (delivery_id,)).fetchone()[0])

        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42", "TELEGRAM_CHAT_ID": "-100123"}):
            self.assertIsNone(self.center.manual_ai_card(incident_id))
            self.assertNotIn("incident_card", refresh_target())
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42", "TELEGRAM_CHAT_ID": "42"}):
            self.assertEqual(private, self.center.manual_ai_card(incident_id))

    def test_saved_private_chat_policy_stays_quiet_for_critical_incidents(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes", name="Saved earlier", max_severity="critical",
            policy=[{"kind": "telegram", "chat_id": 42}, {"kind": "phone", "delay_seconds": 600}])
        event = self.event(kind="incident", severity="critical", event_type="monitor.failure", dedup_key="saved")
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "42"}):
            created = self.center.create_event(consumer["intake_token"], "saved", event)
        self.assertIsNone(created["initial_delivery_id"])

    def test_operator_private_chat_is_not_an_alert_recipient(self) -> None:
        generic = [{"id": "tg", "platform": "telegram", "action": "message", "target": {"chat_id": 42},
                    "retry_interval_seconds": 60, "max_repeats": 1}]
        legacy = [{"kind": "telegram", "chat_id": 42}, {"kind": "phone", "delay_seconds": 600}]
        with patch.dict("os.environ", {"TELEGRAM_CALLBACK_ALLOWED_USER_IDS": "telegram:42, 73"}):
            for policy in (generic, legacy):
                with self.assertRaisesRegex(ValidationError, "private chat"):
                    self.center.create_consumer(project="hermes", name="Private", policy=policy)
            generic[0]["target"] = {"chat_id": -100123, "topic_id": 7}
            self.assertTrue(self.center.create_consumer(project="hermes", name="Group", policy=generic)["id"])

    def test_quiet_incident_keeps_legacy_policy_event_without_deliveries(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes", name="Internal detection",
            policy=[
                {"kind": "telegram", "chat_id": -100123},
                {"kind": "matrix", "delay_seconds": 120},
                {"kind": "phone", "delay_seconds": 600},
            ],
        )
        event = self.event(kind="incident", severity="important", event_type="monitor.failure",
                           title="Gateway unavailable", dedup_key="gateway:quiet")
        created = self.center.create_event(consumer["intake_token"], "quiet-policy", event)
        self.assertIsNone(created["initial_delivery_id"])
        self.assertIsNone(created["agent_job_delivery_id"])
        incident = self.center.get_incident(created["incident_id"])
        self.assertEqual(("incident", "important", "open"),
                         (incident["kind"], incident["severity"], incident["state"]))
        self.assertEqual(consumer["id"], incident["consumer_id"])
        denied = self.center._connection.execute(
            "SELECT json_extract(payload_json,'$.reason') FROM audit_events "
            "WHERE incident_id=? AND type='delivery_denied'", (created["incident_id"],),
        ).fetchall()
        self.assertEqual(["quiet_incident_work"]*3, [row[0] for row in denied])
        replay = self.center.create_event(consumer["intake_token"], "quiet-policy", event)
        self.assertTrue(replay["idempotent"])
        self.assertEqual(created["incident_id"], replay["incident_id"])
        self.assertIsNone(replay["initial_delivery_id"])
        self.assertEqual(1, self.center._connection.execute("SELECT count(*) FROM events").fetchone()[0])
        self.assertEqual(0, self.center._connection.execute("SELECT count(*) FROM deliveries").fetchone()[0])
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=time.time()+7200))

    def test_consumer_token_schedules_operator_policy_and_ack_cancels_phone(self) -> None:
        created_consumer = self.center.create_consumer(
            project="hermes",
            name="Gateway producer",
            policy=[
                {"kind": "telegram", "chat_id": -100123, "topic_id": 42},
                {"kind": "phone", "delay_seconds": 600},
                {"kind": "matrix", "enabled": False},
                {"kind": "whatsapp", "enabled": False},
            ],
        )

        self.assertTrue(created_consumer["intake_token"])
        stored = self.center.get_consumer(created_consumer["id"])
        self.assertEqual(created_consumer["token_fingerprint"], stored["token_fingerprint"])
        self.assertNotIn("intake_token", stored)
        self.assertEqual(["telegram", "phone", "matrix", "whatsapp"], [stage["kind"] for stage in stored["policy"]])

        created = self.center.create_event(created_consumer["intake_token"], "consumer-event", self.event())
        rows = self.center._connection.execute(
            "SELECT channel, due_at, target_json FROM deliveries WHERE incident_id = ? ORDER BY due_at, channel",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual(["telegram.consumer:" + created_consumer["id"], "android.phone.call"], [row["channel"] for row in rows])
        self.assertLess(rows[0]["due_at"], rows[1]["due_at"])
        self.assertIn('"chat_id": -100123', rows[0]["target_json"])
        claimed = self.center.claim_due_deliveries(now_epoch=rows[0]["due_at"])
        self.assertEqual({"chat_id": -100123, "topic_id": 42}, self.center.delivery_payload(claimed[0])["target"])
        self.center.complete_delivery(created["initial_delivery_id"], "sent")
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=rows[1]["due_at"] - 0.1))

        self.center.acknowledge(created["incident_id"], "telegram:operator")
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=rows[1]["due_at"]))

    def test_legacy_event_is_assigned_to_a_builtin_profile(self) -> None:
        profiles = {
            str(row["profile_key"]): str(row["id"])
            for row in self.center._connection.execute(
                "SELECT id, profile_key FROM consumers WHERE profile_type = 'builtin'"
            ).fetchall()
        }
        self.assertEqual({"emergency", "important", "log"}, set(profiles))
        created = self.center.create_event("legacy", "builtin-profile", self.event())
        incident = self.center.get_incident(created["incident_id"])
        self.assertEqual(profiles["log"], incident["consumer_id"])
        profile = self.center.get_consumer(profiles["log"])
        self.assertEqual("builtin", profile["profile_type"])
        self.assertEqual("log", profile["profile_key"])
        self.assertEqual("telegram.main", self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()["channel"])

    def test_producer_cannot_override_consumer_policy_or_legacy_route(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Scoped producer",
            policy=[
                {"kind": "telegram", "chat_id": -100123},
                {"kind": "phone", "delay_seconds": 30},
            ],
        )

        for authority_field in ("target", "platform", "phone_number", "command", "delay_seconds", "retry", "stage"):
            with self.subTest(authority_field=authority_field), self.assertRaises(ValidationError):
                self.center.create_event(consumer["intake_token"], f"forbidden-{authority_field}", self.event(**{authority_field: "override"}))

        legacy = self.center.create_event("legacy", "legacy-event", self.event(dedup_key="gateway:legacy"))
        channel = self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE id = ?", (legacy["initial_delivery_id"],)
        ).fetchone()["channel"]
        self.assertEqual("telegram.main", channel)

    def test_matrix_stage_is_scheduled_after_its_operator_deadline_and_ack_cancels_it(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Matrix escalation",
            policy=[
                {"kind": "telegram", "chat_id": -100123},
                {"kind": "matrix", "delay_seconds": 120},
                {"kind": "phone", "delay_seconds": 600},
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "matrix-event", self.event())
        rows = self.center._connection.execute(
            "SELECT channel, due_at, target_json FROM deliveries WHERE incident_id = ? ORDER BY due_at",
            (created["incident_id"],),
        ).fetchall()
        self.assertEqual(
            ["telegram.consumer:" + consumer["id"], "matrix.call", "android.phone.call"],
            [row["channel"] for row in rows],
        )
        self.assertLess(rows[0]["due_at"], rows[1]["due_at"])
        self.assertLess(rows[1]["due_at"], rows[2]["due_at"])
        self.assertEqual("{}", rows[1]["target_json"])
        initial = self.center.claim_due_deliveries(now_epoch=rows[0]["due_at"])
        self.assertEqual(1, len(initial))
        self.center.complete_delivery(initial[0]["id"], "sent")
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=rows[1]["due_at"] - 0.01))
        self.center.acknowledge(created["incident_id"], "telegram:operator")
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=rows[2]["due_at"]))

    def test_generic_policy_accepts_one_root_step_without_fixed_platform_order(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Generic root",
            policy=[
                {
                    "id": "matrix-root",
                    "platform": "matrix",
                    "action": "call",
                    "target": {"room_id": "!ops:example.org"},
                    "retry_interval_seconds": 30,
                    "max_repeats": 1,
                }
            ],
        )

        stored = self.center.get_consumer(consumer["id"])
        self.assertEqual("matrix", stored["policy"][0]["platform"])
        self.assertEqual("call", stored["policy"][0]["action"])
        self.assertNotIn("previous_step_id", stored["policy"][0])

    def test_generic_policy_accepts_vk_message_as_an_independent_spoke(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="VK route",
            policy=[{
                "id": "vk-root",
                "platform": "vk",
                "action": "message",
                "target": {"peer_id": "operator"},
                "retry_interval_seconds": 30,
                "max_repeats": 1,
            }],
        )

        created = self.center.create_event(consumer["intake_token"], "vk-route", self.event())
        delivery = self.center._connection.execute(
            "SELECT channel, target_json FROM deliveries WHERE id = ?", (created["initial_delivery_id"],)
        ).fetchone()
        self.assertEqual("vk.message", delivery["channel"])
        self.assertEqual({"peer_id": "operator"}, json.loads(delivery["target_json"]))

    def test_generic_policy_rejects_disconnected_or_cyclic_steps(self) -> None:
        base = [
            {"id": "root", "platform": "matrix", "action": "message", "target": {}, "retry_interval_seconds": 30, "max_repeats": 1},
        ]
        disconnected_cycle = base + [
            {"id": "a", "platform": "telegram", "action": "message", "target": {}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "b"},
            {"id": "b", "platform": "vk", "action": "message", "target": {}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "a"},
        ]
        disconnected_branch = base + [
            {"id": "a", "platform": "telegram", "action": "message", "target": {}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "root"},
            {"id": "b", "platform": "vk", "action": "message", "target": {}, "retry_interval_seconds": 30, "max_repeats": 1, "previous_step_id": "root"},
        ]
        for name, policy in (("cycle", disconnected_cycle), ("branch", disconnected_branch)):
            with self.subTest(name=name), self.assertRaises(ValidationError, msg=name):
                self.center.create_consumer(project="hermes", name=name, policy=policy)

    def test_generic_policy_schedules_only_root_step_initially(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Root first",
            policy=[
                {
                    "id": "matrix-root",
                    "platform": "matrix",
                    "action": "message",
                    "target": {"room_id": "!ops:example.org"},
                    "retry_interval_seconds": 60,
                    "max_repeats": 2,
                },
                {
                    "id": "telegram-successor",
                    "platform": "telegram",
                    "action": "message",
                    "target": {"chat_id": -100123},
                    "retry_interval_seconds": 15,
                    "max_repeats": 1,
                    "previous_step_id": "matrix-root",
                },
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "root-only", self.event())
        rows = self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE incident_id = ? ORDER BY due_at", (created["incident_id"],)
        ).fetchall()
        self.assertEqual(["matrix.message"], [row["channel"] for row in rows])

        replay = self.center.create_event(consumer["intake_token"], "root-only", self.event())
        self.assertTrue(replay["idempotent"])
        self.assertEqual(created["initial_delivery_id"], replay["initial_delivery_id"])

    def test_generic_policy_repeat_budget_then_schedules_successor(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Budgeted chain",
            policy=[
                {
                    "id": "telegram-root",
                    "platform": "telegram",
                    "action": "message",
                    "target": {"chat_id": -100123},
                    "retry_interval_seconds": 60,
                    "max_repeats": 2,
                },
                {
                    "id": "phone-next",
                    "platform": "phone",
                    "action": "call",
                    "target": {"device": "operator"},
                    "retry_interval_seconds": 120,
                    "max_repeats": 1,
                    "previous_step_id": "telegram-root",
                },
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "budgeted-chain", self.event())
        first = self.center.claim_due_deliveries(now_epoch=time.time() + 1)
        self.assertEqual(1, len(first))
        self.center.complete_delivery(first[0]["id"], "sent")
        rows = self.center._connection.execute(
            "SELECT channel, status FROM deliveries WHERE incident_id = ? ORDER BY created_at", (created["incident_id"],)
        ).fetchall()
        self.assertEqual(["telegram.message", "telegram.message"], [row["channel"] for row in rows])
        self.assertEqual(["sent", "queued"], [row["status"] for row in rows])

        next_due = self.center._connection.execute(
            "SELECT due_at FROM deliveries WHERE incident_id = ? AND status = 'queued'", (created["incident_id"],)
        ).fetchone()["due_at"]

        second = self.center.claim_due_deliveries(now_epoch=next_due)
        self.assertEqual(1, len(second))
        self.center.complete_delivery(second[0]["id"], "sent")
        rows = self.center._connection.execute(
            "SELECT channel, status FROM deliveries WHERE incident_id = ? ORDER BY created_at", (created["incident_id"],)
        ).fetchall()
        self.assertEqual(["telegram.message", "telegram.message", "phone.call"], [row["channel"] for row in rows])
        self.assertEqual("queued", rows[2]["status"])

    def test_each_consumer_default_quiet_hours_defer_calls_but_not_messages(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Quiet-hours consumer",
            policy=[
                {
                    "id": "telegram-root",
                    "platform": "telegram",
                    "action": "message",
                    "target": {"chat_id": -100123},
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
                {
                    "id": "phone-next",
                    "platform": "phone",
                    "action": "call",
                    "target": {"device": "operator"},
                    "retry_interval_seconds": 120,
                    "max_repeats": 1,
                    "previous_step_id": "telegram-root",
                },
            ],
        )
        stored = self.center.get_consumer(consumer["id"])
        self.assertEqual(
            [{"start": "01:00", "end": "09:00", "timezone": "Europe/Moscow", "suppress": ["call"]}],
            stored["quiet_hours"],
        )
        created = self.center.create_event(consumer["intake_token"], "quiet-hours", self.event())
        message = self.center.claim_due_deliveries(now_epoch=time.time() + 1)
        self.assertEqual(["telegram.message"], [row["channel"] for row in message])
        self.center.complete_delivery(message[0]["id"], "sent")
        call = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND channel = 'phone.call'", (created["incident_id"],)
        ).fetchone()
        quiet_start = datetime(2030, 1, 2, 2, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp()
        self.center._connection.execute("UPDATE deliveries SET due_at = ? WHERE id = ?", (quiet_start, call["id"]))
        self.assertEqual([], self.center.claim_due_deliveries(now_epoch=quiet_start))
        deferred = self.center._connection.execute("SELECT due_at FROM deliveries WHERE id = ?", (call["id"],)).fetchone()["due_at"]
        self.assertEqual(datetime(2030, 1, 2, 9, 0, tzinfo=ZoneInfo("Europe/Moscow")).timestamp(), deferred)


    def test_matrix_only_policy_keeps_a_refused_delivery_inside_matrix(self) -> None:
        """A Matrix-only consumer never spills a refused step into phone or Telegram."""
        consumer = self.center.create_consumer(
            project="hermes",
            name="Matrix only",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": {"room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"},
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "matrix-only", self.event())
        incident_id = created["incident_id"]
        rows = self.center._connection.execute(
            "SELECT id, channel FROM deliveries WHERE incident_id = ? ORDER BY due_at", (incident_id,)
        ).fetchall()
        self.assertEqual(["matrix.message"], [row["channel"] for row in rows])

        # A refused Matrix delivery stays inside Matrix: no phone, no Telegram.
        self.center.complete_delivery(rows[0]["id"], "failed", "HTTP Error 403: Forbidden")
        after = self.center._connection.execute(
            "SELECT channel FROM deliveries WHERE incident_id = ? ORDER BY due_at", (incident_id,)
        ).fetchall()
        self.assertEqual(["matrix.message"], [row["channel"] for row in after])
        self.assertEqual(
            [],
            [row["channel"] for row in after if row["channel"].split(".")[0] in {"phone", "android", "telegram"}],
        )
        stored = self.center.get_consumer(consumer["id"])
        self.assertEqual(["matrix.message"], [stage["kind"] for stage in stored["policy"]])

    def test_matrix_only_policy_denies_every_non_matrix_transport_for_its_incident(self) -> None:
        """An explicit Matrix only policy owns the whole incident, not only its first step."""
        consumer = self.center.create_consumer(
            project="hermes",
            name="Matrix only",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": {"room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"},
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "matrix-only", self.event())
        incident_id = created["incident_id"]
        for channel in ("telegram.main", "telegram.message", "telegram.call", "phone.call", "android.phone.call"):
            self.assertIsNone(self.center.schedule_escalation(incident_id, channel, 0))

        rows = self.center._connection.execute(
            "SELECT channel, status FROM deliveries WHERE incident_id = ? ORDER BY due_at, channel",
            (incident_id,),
        ).fetchall()
        self.assertEqual(["matrix.message"], [row["channel"] for row in rows])
        self.assertEqual([], [row["channel"] for row in rows if not row["channel"].startswith("matrix.")])
        self.assertEqual([], [row["channel"] for row in rows
                              if row["status"] in ("queued", "claimed", "sending")
                              and not row["channel"].startswith("matrix.")])
        stages = self.center._connection.execute(
            "SELECT platform, action FROM consumer_policy_stages WHERE consumer_id = ? AND enabled = 1",
            (consumer["id"],),
        ).fetchall()
        self.assertEqual([("matrix", "message")], [(row["platform"], row["action"]) for row in stages])
        denied = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id = ? AND type = 'delivery_denied'",
            (incident_id,),
        ).fetchone()
        self.assertEqual(5, denied["count"])

    def test_matrix_delivery_may_not_leave_the_explicit_matrix_route(self) -> None:
        """A Matrix delivery of a scoped consumer must stay in the declared room."""
        consumer = self.center.create_consumer(
            project="hermes",
            name="Scoped Matrix route",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": {
                        "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                        "participants": [
                            "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com",
                            "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                        ],
                    },
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "scoped-matrix", self.event())
        incident_id = created["incident_id"]
        rows = self.center._connection.execute(
            "SELECT channel, target_json FROM deliveries WHERE incident_id = ? ORDER BY due_at, channel",
            (incident_id,),
        ).fetchall()
        self.assertEqual(["matrix.message"], [row["channel"] for row in rows])
        self.assertIn("!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", rows[0]["target_json"])

        # An unscoped Matrix delivery of the same incident must leave the route.
        self.assertIsNone(self.center.schedule_escalation(incident_id, "matrix.message", 0))
        # The voice chain episode carries no room at all: it may not start either.
        self.assertIsNone(self.center.schedule_incident_call_chain_if_active(incident_id, 0))

        after = self.center._connection.execute(
            "SELECT channel, target_json FROM deliveries WHERE incident_id = ? ORDER BY due_at, channel",
            (incident_id,),
        ).fetchall()
        self.assertEqual(["matrix.message"], [row["channel"] for row in after])
        for row in after:
            self.assertIn("!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", row["target_json"])
        denied = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id = ? AND type = 'delivery_denied' "
            "AND json_extract(payload_json, '$.reason') = 'matrix_route_scope'",
            (incident_id,),
        ).fetchone()
        self.assertEqual(2, denied["count"])

    def test_matrix_repeat_stays_inside_the_explicit_route(self) -> None:
        """A repeated Matrix delivery keeps the declared room of the route."""
        consumer = self.center.create_consumer(
            project="hermes",
            name="Scoped Matrix repeat",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": {
                        "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                        "participants": [
                            "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com",
                            "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                        ],
                    },
                    "retry_interval_seconds": 60,
                    "max_repeats": 2,
                },
            ],
        )
        created = self.center.create_event(consumer["intake_token"], "scoped-repeat", self.event())
        incident_id = created["incident_id"]
        first = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()[0]
        self.center.complete_delivery(first["id"], "sent", result={"event_id": "$1", "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"})

        rows = self.center._connection.execute(
            "SELECT channel, target_json FROM deliveries WHERE incident_id=? ORDER BY created_at, rowid", (incident_id,)
        ).fetchall()
        self.assertEqual(["matrix.message", "matrix.message"], [row["channel"] for row in rows])
        for row in rows:
            self.assertIn("!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", row["target_json"])
        denied = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id=? AND type='delivery_denied'", (incident_id,)
        ).fetchone()
        self.assertEqual(0, denied["count"])

    def _scoped_consumer(self, name: str, senders: list[str] | None = None) -> dict:
        target = {
            "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
            "participants": [
                "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com",
                "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            ],
            "target": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
        }
        if senders is not None:
            target["senders"] = senders
        return self.center.create_consumer(
            project="hermes",
            name=name,
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": target,
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )

    def _sent_notice(self, consumer: dict, event_id: str = "$notice-1") -> str:
        created = self.center.create_event(consumer["intake_token"], "notice-" + event_id.strip("$"), self.event())
        incident_id = created["incident_id"]
        row = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id=? ORDER BY created_at LIMIT 1", (incident_id,)
        ).fetchone()
        self.center.complete_delivery(
            row["id"], "sent",
            result={"event_id": event_id, "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"},
        )
        return incident_id

    def test_matrix_reply_binds_only_to_the_notice_it_answers(self) -> None:
        """The binding comes from the sent notice, never from the caller."""
        consumer = self._scoped_consumer(
            "Scoped reply", ["@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com"]
        )
        incident_id = self._sent_notice(consumer)
        bound = self.center.bind_matrix_reply(
            "$reply-1",
            "$notice-1",
            "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
            "подтверждаю",
        )
        self.assertTrue(bound["bound"])
        self.assertEqual(incident_id, bound["incident_id"])
        self.assertEqual("acknowledged", bound["state"])
        self.assertEqual("matrix:@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com", bound["actor"])

    def test_matrix_reply_needs_a_known_notice_and_a_declared_sender(self) -> None:
        """An unknown notice, a foreign room or an undeclared sender binds nothing."""
        consumer = self._scoped_consumer(
            "Scoped refusal", ["@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com"]
        )
        incident_id = self._sent_notice(consumer)
        for reply_to, sender, room in (
            ("$unknown-notice", "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com", "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"),
            ("$notice-1", "@bezrabotnyi:chat.bezrabotnyi.com", "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"),
            ("$notice-1", "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com", "!SGgCRDRJRnTYTQvKAG:chat.bezrabotnyi.com"),
        ):
            with self.subTest(reply_to=reply_to, sender=sender, room=room):
                with self.assertRaises(ValidationError):
                    self.center.bind_matrix_reply("$reply-x", reply_to, sender, room, "нет")
        self.assertEqual("open", self.center.get_incident(incident_id)["state"])

    def test_matrix_reply_needs_a_declared_sender_in_the_route(self) -> None:
        """A route that declares no sender can never bind an answer."""
        consumer = self._scoped_consumer("Room only route")
        incident_id = self._sent_notice(consumer)
        with self.assertRaises(ValidationError):
            self.center.bind_matrix_reply(
                "$reply-2", "$notice-1",
                "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", "подтверждаю",
            )
        self.assertEqual("open", self.center.get_incident(incident_id)["state"])

    def test_matrix_reply_is_consumed_once_and_never_acks_twice(self) -> None:
        """One reply event binds once; a repeat never emits a second event."""
        consumer = self._scoped_consumer(
            "Scoped once", ["@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com"]
        )
        incident_id = self._sent_notice(consumer)
        first = self.center.bind_matrix_reply(
            "$reply-3", "$notice-1",
            "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", "подтверждаю",
        )
        self.assertTrue(first["bound"])
        second = self.center.bind_matrix_reply(
            "$reply-3", "$notice-1",
            "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", "подтверждаю",
        )
        self.assertFalse(second["bound"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(incident_id, second["incident_id"])
        audits = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id=? AND type='matrix_reply_bound'",
            (incident_id,),
        ).fetchone()
        self.assertEqual(1, audits["count"])
        deliveries = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM deliveries WHERE incident_id=?", (incident_id,)
        ).fetchone()
        self.assertEqual(1, deliveries["count"])

    def test_matrix_reply_never_binds_across_consumers(self) -> None:
        """A sender of another route cannot answer a notice of this one."""
        first = self._scoped_consumer(
            "Route one", ["@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com"]
        )
        second = self._scoped_consumer(
            "Route two", ["@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com"]
        )
        incident_id = self._sent_notice(first)
        with self.assertRaises(ValidationError):
            self.center.bind_matrix_reply(
                "$reply-4", "$notice-1",
                "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com", "чужой ответ",
            )
        self.assertEqual("open", self.center.get_incident(incident_id)["state"])
        self.assertIsNotNone(second)

    def test_incident_matrix_destination_comes_from_the_server_policy(self) -> None:
        """The typed destination is derived from the validated policy, not from the body."""
        consumer = self.center.create_consumer(
            project="hermes",
            name="Scoped call",
            max_severity="emergency",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "call",
                    "target": {
                        "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                        "account_ref": "matrix:37698708b623db45e1bfe61f4d01",
                        "target": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                        "participants": [
                            "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com",
                            "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                        ],
                    },
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"], "scoped-call",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "incident",
                "severity": "emergency",
                "title": "Аварийное оповещение недоступно",
                "body": "probing",
                "dedup_key": "scoped-call",
                # a producer may try to name its own destination
                "destination": {"account_ref": "matrix:evil", "room_id": "!evil:chat.bezrabotnyi.com"},
            },
        )
        incident_id = created["incident_id"]
        delivery = self.center._connection.execute(
            "SELECT * FROM deliveries WHERE incident_id=? ORDER BY created_at LIMIT 1", (incident_id,)
        ).fetchone()
        payload = self.center.delivery_payload(dict(delivery))
        self.assertEqual(
            {
                "account_ref": "matrix:37698708b623db45e1bfe61f4d01",
                "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                "target": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                "participants": [
                    "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com",
                    "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                ],
            },
            payload["destination"],
        )
        self.assertEqual(
            "matrix:37698708b623db45e1bfe61f4d01",
            payload["destination"]["account_ref"],
        )

if __name__ == "__main__":
    unittest.main()
