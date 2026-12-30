from __future__ import annotations

import json
import tempfile
import unittest
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

from notification_center.core import NotificationCenter, ValidationError
import notification_center.core as core_module
from notification_center.http_api import DeliveryWorker, TelegramSender
from notification_center.telegram_interactions import TelegramActionCodec, TelegramInteractionPoller

from notification_center import health_workflow
from notification_center.health_workflow import HealthWorkflow, TelegramHealthPlanCodec
from repair_pull_helpers import pull


class HealthWorkflowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Path(self.tempdir.name) / "notify.sqlite3"
        self.center = NotificationCenter(self.database, {"producer-token": {"project": "hermes", "max_severity": "critical"}}, default_quiet_hours=[])
        self.workflow = HealthWorkflow(self.center, callback_secret="x" * 32)
        self.created = self.workflow.intake_signal(
            "producer-token",
            "health-create",
            {
                "project": "hermes",
                "recipient": "me",
                "severity": "critical",
                "title": "Primary source is unhealthy",
                "body": "The source returned a stale fingerprint.",
                "dedup_key": "health:source-a",
                "source_id": "source-a",
                "host_id": "host-a",
                "signal_type": "intake",
                "summary": "The source returned a stale fingerprint.",
                "ack": {"required": True},
            },
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _incident(self) -> dict[str, object]:
        incident = self.center.get_incident(self.created["incident_id"])
        assert incident is not None
        return incident

    def test_health_payload_versions_match_packaged_artifact_version(self) -> None:
        expected = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
        self.assertEqual(expected, self.center.service_health()["version"])
        self.assertEqual(expected, self.center.health()["version"])

    def test_artifact_version_is_unknown_when_release_metadata_is_missing_or_invalid(self) -> None:
        with tempfile.TemporaryDirectory() as tempdir:
            root = Path(tempdir)
            package = root / "notification_center"
            package.mkdir()
            module_file = package / "core.py"
            module_file.touch()
            with patch.object(core_module, "__file__", str(module_file)):
                self.assertEqual("unknown", core_module._artifact_version())
                (root / "VERSION").write_text("unknown\n", encoding="utf-8")
                self.assertEqual("unknown", core_module._artifact_version())
                (root / "VERSION").write_bytes(b"\xff\xfe")
                self.assertEqual("unknown", core_module._artifact_version())
        with patch.object(core_module, "_ARTIFACT_VERSION", "unknown"):
            self.assertEqual("unknown", self.center.service_health()["version"])
            self.assertEqual("unknown", self.center.health()["version"])

    def _emergency_incident(self, key: str) -> dict[str, object]:
        # These delivery-specific tests intentionally opt the isolated fixture
        # into emergency; the default project scope remains critical.
        self.center._tokens["producer-token"]["max_severity"] = "emergency"
        created = self.center.create_event("producer-token", key, {
            "schema": "notify.event.v1", "project": "hermes", "recipient": "me",
            "kind": "incident", "severity": "emergency", "title": "Срочная проверка",
            "body": "Требуется проверить состояние сервиса.", "dedup_key": key,
            "event_type": "health.degraded", "source_id": "test-source", "host_id": "test-host",
            "signal_type": "load", "correlation_id": key + ":1",
        })
        self._emergency_delivery_id = created.get("initial_delivery_id")
        incident = self.center.get_incident(created["incident_id"])
        assert incident is not None
        return incident

    def test_delivery_worker_runs_retention_after_deadline_tick_and_survives_failure(self) -> None:
        calls: list[str] = []

        class Decisions:
            def resolve_due(self) -> None:
                calls.append("decisions")

        class Center:
            task_decisions = Decisions()
            def run_history_retention_tick(self) -> None:
                calls.append("retention")
                raise RuntimeError("private diagnostic detail")

        worker = object.__new__(DeliveryWorker)
        worker._center = Center()
        worker._task_action_owner = None
        with self.assertLogs("notification_center.http_api", level="WARNING") as logs:
            self.assertEqual(0, worker.run_task_decision_tick())
        self.assertEqual(["decisions", "retention"], calls)
        self.assertIn("RuntimeError", logs.output[0])
        self.assertNotIn("private diagnostic detail", logs.output[0])

    @staticmethod
    def _plans() -> list[dict[str, str]]:
        return [
            {"plan_id": "observe", "title": "Observe", "summary": "Confirm the source and capture a fresh fingerprint.", "step": "observe"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the smallest reversible change and keep the rollback path open.", "step": "repair"},
            {"plan_id": "verify", "title": "Verify", "summary": "Request an independent healthy receipt before resolve.", "step": "verify"},
        ]

    def test_post_diagnosis_plan_attachment_contains_exactly_three_plans(self) -> None:
        orchestration = {
            "diagnosis_session_id": "diagnosis-session",
            "diagnosis_model": "omniroute/subagent",
            "orchestrator_session_id": "orchestrator-session",
            "orchestrator_requested_model": "omniroute/orchestrator",
            "orchestrator_effective_model": "omniroute/subagent",
            "harness": "opencode",
            "diagnosis_elapsed_ms": 1200,
            "orchestrator_elapsed_ms": 2300,
            "total_elapsed_ms": 3500,
        }
        self.workflow.attach_plans(self.created["incident_id"], "plans-intake", self._plans(), actor="omniroute", orchestration=orchestration)
        plans = self.center.latest_health_plans(self.created["incident_id"])
        self.assertEqual(3, len(plans))
        self.assertEqual(["observe", "repair", "verify"], [plan["plan_id"] for plan in plans])
        attached = self.center.latest_health_event(self.created["incident_id"], "health.plans_attached")
        self.assertIsNotNone(attached)
        self.assertEqual(orchestration, attached["payload"]["orchestration"])

    def test_matching_typed_source_recovery_closes_an_unselected_health_incident(self) -> None:
        created = self.center.create_event(
            "producer-token",
            "typed-health-down",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "me",
                "kind": "incident",
                "severity": "critical",
                "title": "TLS check failed",
                "dedup_key": "health:site-a:https",
                "event_type": "health.external_site",
                "source_id": "external-site:site-a",
                "host_id": "site-a",
                "signal_type": "https",
                "correlation_id": "external-site:site-a:transition-1",
            },
        )
        recovery = {
            "schema": "notify.event.v1",
            "action": "resolve",
            "project": "hermes",
            "recipient": "me",
            "dedup_key": "health:site-a:https",
            "event_type": "health.recovered",
            "source_id": "external-site:site-a",
            "host_id": "site-a",
            "signal_type": "https",
            "correlation_id": "external-site:site-a:transition-1",
        }

        resolved = self.center.resolve_event("producer-token", "typed-health-recovered", recovery)

        self.assertTrue(resolved["resolved"])
        self.assertEqual("resolved", self.center.get_incident(created["incident_id"])["state"])

    def test_matching_typed_source_recovery_closes_after_a_plan_was_selected(self) -> None:
        created = self.center.create_event(
            "producer-token",
            "typed-selected-health-down",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "me",
                "kind": "incident",
                "severity": "critical",
                "title": "Load check failed",
                "dedup_key": "health:site-selected:load",
                "event_type": "health.degraded",
                "source_id": "external-site:site-selected",
                "host_id": "site-selected",
                "signal_type": "load",
                "correlation_id": "external-site:site-selected:transition-1",
                "observed_at": 100,
            },
        )
        self.workflow.attach_plans(created["incident_id"], "typed-selected-plans", self._plans(), actor="gptadmin")
        self.workflow.select_plan(created["incident_id"], "typed-selected-choice", "repair", actor="telegram:42")
        repeated = self.center.create_event(
            "producer-token",
            "typed-selected-health-down-repeat",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "me",
                "kind": "incident",
                "severity": "critical",
                "title": "Load check failed again",
                "dedup_key": "health:site-selected:load",
                "event_type": "health.degraded",
                "source_id": "external-site:site-selected",
                "host_id": "site-selected",
                "signal_type": "load",
                "correlation_id": "external-site:site-selected:transition-1",
                "observed_at": 300,
            },
        )
        self.assertEqual(created["incident_id"], repeated["incident_id"])

        resolved = self.center.resolve_event(
            "producer-token",
            "typed-selected-health-recovered",
            {
                "schema": "notify.event.v1",
                "action": "resolve",
                "project": "hermes",
                "recipient": "me",
                "dedup_key": "health:site-selected:load",
                "event_type": "health.recovered",
                "source_id": "external-site:site-selected",
                "host_id": "site-selected",
                "signal_type": "load",
                "correlation_id": "external-site:site-selected:transition-1",
                "observed_at": 400,
            },
        )

        self.assertTrue(resolved["resolved"])
        self.assertEqual("resolved", self.center.get_incident(created["incident_id"])["state"])

    def test_new_health_correlation_creates_a_separate_episode_and_recovers_only_it(self) -> None:
        def degraded(correlation_id: str) -> dict[str, object]:
            return {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "me",
                "kind": "incident",
                "severity": "critical",
                "title": "Host load is critical",
                "dedup_key": "health:host-a:load",
                "event_type": "health.degraded",
                "source_id": "host:host-a",
                "host_id": "host-a",
                "signal_type": "load",
                "correlation_id": correlation_id,
            }

        first = self.center.create_event("producer-token", "episode-a-open", degraded("episode-a"))
        repeated = self.center.create_event("producer-token", "episode-a-repeat", degraded("episode-a"))
        second = self.center.create_event("producer-token", "episode-b-open", degraded("episode-b"))

        self.assertEqual(first["incident_id"], repeated["incident_id"])
        self.assertTrue(repeated["deduplicated"])
        self.assertNotEqual(first["incident_id"], second["incident_id"])
        self.assertFalse(second["deduplicated"])
        # Each critical episode is posted once; its repeat adds nothing.
        self.assertEqual(first["initial_delivery_id"], repeated["initial_delivery_id"])
        self.assertIsNotNone(second["initial_delivery_id"])
        self.assertNotEqual(first["initial_delivery_id"], second["initial_delivery_id"])
        from notification_center.incident_card import render
        card, _ = render({"incident": self.center.get_incident(second["incident_id"])})
        self.assertIn("Hermes", card)
        self.assertNotIn("Исполнитель:", card)
        self.assertEqual(2, self.center.get_incident(first["incident_id"])["occurrences"])

        recovered = self.center.resolve_event(
            "producer-token",
            "episode-b-recovered",
            {
                "schema": "notify.event.v1",
                "action": "resolve",
                "project": "hermes",
                "recipient": "me",
                "dedup_key": "health:host-a:load",
                "event_type": "health.recovered",
                "source_id": "host:host-a",
                "host_id": "host-a",
                "signal_type": "load",
                "correlation_id": "episode-b",
            },
        )

        self.assertEqual(second["incident_id"], recovered["incident_id"])
        self.assertEqual("open", self.center.get_incident(first["incident_id"])["state"])
        self.assertEqual("resolved", self.center.get_incident(second["incident_id"])["state"])

    def test_mismatched_typed_source_cannot_bypass_health_resolution_gate(self) -> None:
        created = self.center.create_event(
            "producer-token",
            "typed-health-down-mismatch",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "me",
                "kind": "incident",
                "severity": "critical",
                "title": "TLS check failed",
                "dedup_key": "health:site-b:https",
                "event_type": "health.external_site",
                "source_id": "external-site:site-b",
                "host_id": "site-b",
                "signal_type": "https",
                "correlation_id": "external-site:site-b:transition-1",
            },
        )

        with self.assertRaisesRegex(ValidationError, "correlation_id does not match"):
            self.center.resolve_event(
                "producer-token",
                "typed-health-recovered-mismatch",
                {
                    "schema": "notify.event.v1",
                    "action": "resolve",
                    "project": "hermes",
                    "recipient": "me",
                    "dedup_key": "health:site-b:https",
                    "event_type": "health.recovered",
                    "source_id": "external-site:site-b",
                    "host_id": "site-b",
                    "signal_type": "https",
                    "correlation_id": "external-site:site-b:wrong-transition",
                },
            )
        self.assertEqual("open", self.center.get_incident(created["incident_id"])["state"])

    def test_health_plan_keyboard_has_exactly_three_signed_choices(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-1", self._plans(), actor="gptadmin")
        keyboard = health_workflow.health_plan_keyboard(self.workflow.codec, self.created["incident_id"], self.center.latest_health_plans(self.created["incident_id"]))
        buttons = [button for row in keyboard["inline_keyboard"] for button in row]

        self.assertEqual(3, len(buttons))
        self.assertEqual(["Observe", "Repair", "Verify"], [button["text"] for button in buttons])
        decoded = [self.workflow.codec.decode(button["callback_data"]) for button in buttons]
        self.assertEqual({(self.created["incident_id"], "observe"), (self.created["incident_id"], "repair"), (self.created["incident_id"], "verify")}, set(decoded))

        selected = health_workflow.health_plan_keyboard(
            self.workflow.codec,
            self.created["incident_id"],
            self.center.latest_health_plans(self.created["incident_id"]),
            selected_plan_id="verify",
        )
        selected_buttons = [button for row in selected["inline_keyboard"] for button in row]
        self.assertEqual(["Observe", "Repair", "✅ Verify"], [button["text"] for button in selected_buttons])

    def test_telegram_sender_attaches_the_three_health_plan_buttons(self) -> None:
        codec = TelegramActionCodec("x" * 32)
        sender = TelegramSender("bot-token", "-100123", action_codec=codec, center=self.center)
        self.workflow.attach_plans(self.created["incident_id"], "plans-2", self._plans(), actor="gptadmin")
        self.center.set_runtime_setting("telegram_topics_json", json.dumps({"decisions": {"chat_id": "-100123", "message_thread_id": 77}}))
        captured: dict[str, str] = {}

        class FakeResponse:
            status = 200

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps({"ok": True, "result": {"message_id": 1}}).encode()

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            data = urllib.parse.parse_qs(getattr(request, "data").decode())
            captured.update({key: values[0] for key, values in data.items()})
            return FakeResponse()

        with patch("notification_center.http_api.urllib.request.urlopen", fake_urlopen):
            receipt = sender.send({"incident": self._incident(), "delivery": {"delivery_key": "dlv-1"}, "health_plans": self.center.latest_health_plans(self.created["incident_id"])})

        reply_markup = json.loads(captured["reply_markup"])
        buttons = [button for row in reply_markup["inline_keyboard"] for button in row]
        plan_buttons = [button for button in buttons if "callback_data" in button and self.workflow.codec.decode(button["callback_data"]) is not None]
        self.assertEqual(8, len(buttons))
        self.assertEqual({"observe", "repair", "verify"}, {self.workflow.codec.decode(button["callback_data"])[1] for button in plan_buttons})
        self.assertEqual({"Прочитал", "Исправить через ИИ", "Отключить такие уведомления", "⚖ Изменить важность"}, {button["text"] for button in buttons if button not in plan_buttons and "callback_data" in button})
        self.assertEqual("77", captured["message_thread_id"])
        self.assertEqual({"observe", "repair", "verify"}, set(receipt["health_plan_ids"]))
        self.assertEqual(3, receipt["health_button_count"])
        self.assertEqual(3, receipt["health_signed_callback_count"])

    def test_telegram_sender_reports_completed_plan_that_remains_degraded(self) -> None:
        codec = TelegramActionCodec("x" * 32)
        sender = TelegramSender("bot-token", "-100123", action_codec=codec, center=self.center)
        self.center.set_runtime_setting("telegram_topics_json", json.dumps({"decisions": {"chat_id": "-100123", "message_thread_id": 77}}))
        captured: dict[str, str] = {}

        class FakeResponse:
            status = 200
            def __enter__(self) -> "FakeResponse": return self
            def __exit__(self, *_exc: object) -> None: return None
            def read(self) -> bytes: return json.dumps({"ok": True, "result": {"message_id": 2}}).encode()

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            data = urllib.parse.parse_qs(getattr(request, "data").decode())
            captured.update({key: values[0] for key, values in data.items()})
            return FakeResponse()

        with patch("notification_center.http_api.urllib.request.urlopen", fake_urlopen):
            sender.send({
                "incident": self._incident(),
                "delivery": {"delivery_key": "degraded-result"},
                "health_outcome": {"plan_id": "plan-003", "observed_state": "degraded", "step": "validate keywords"},
            })

        self.assertIn("ИИ завершил этап", captured["text"])
        self.assertNotIn("plan-003", captured["text"])
        self.assertIn("всё ещё в состоянии деградации", captured["text"])
        self.assertEqual("77", captured["message_thread_id"])
        self.assertIn("Отключить такие уведомления", captured["reply_markup"])

    def test_diagnosis_link_can_be_delivered_after_voice_ack(self) -> None:
        incident = self._emergency_incident("delivery-diagnosis-voice-ack")
        self.center.acknowledge(incident["id"], "test:confirmed")
        initial = self.center._connection.execute("SELECT status FROM deliveries WHERE id=?", (self._emergency_delivery_id,)).fetchone()
        self.assertEqual("cancelled", initial[0])
        recorded = self.center.record_health_agent_session(
            incident["id"], "diagnosis-started", "", "claude", "session-real",
            "https://agent.bezrabotnyi.com", stage="health-diagnosis",
        )
        due = [d for d in self.center.claim_due_deliveries(channel_group="message") if d["incident_id"] == incident["id"]]
        self.assertEqual([recorded["session_delivery_id"]], [d["id"] for d in due])
        self.center.complete_delivery(due[0]["id"], "sent", claimed_at=due[0]["claimed_at"], attempt=due[0]["attempt"])
        row = self.center._connection.execute("SELECT status FROM deliveries WHERE id=?", (due[0]["id"],)).fetchone()
        self.assertEqual("sent", row[0])
        self.assertEqual("acknowledged", self.center.get_incident(incident["id"])["state"])

    def test_queued_session_link_survives_ack_and_is_idempotent(self) -> None:
        incident = self._emergency_incident("delivery-session-survives-ack")
        self.workflow.attach_plans(incident["id"], "plans-survive", self._plans(), actor="gptadmin")
        self.workflow.select_plan(incident["id"], "selection-survive", "repair", "telegram:42")
        first = self.center.record_health_agent_session(incident["id"], "session-survive",
            "repair", "zcode", "session-live", "https://agent.bezrabotnyi.com")
        self.center.acknowledge(incident["id"], "test:confirmed")
        second = self.center.record_health_agent_session(incident["id"], "session-survive",
            "repair", "zcode", "session-live", "https://agent.bezrabotnyi.com")
        self.assertEqual(first["session_delivery_id"], second["session_delivery_id"])
        self.assertEqual([first["session_delivery_id"]], [d["id"] for d in self.center.claim_due_deliveries(channel_group="message")
                                                          if d["incident_id"] == incident["id"]])

    def test_link_accepts_other_herder_harnesses_and_rejects_unselected_repairs(self) -> None:
        for harness in ("claude", "qoder", "fast-agent", "chatgpt"):
            result = self.center.record_health_agent_session(self.created["incident_id"], f"diagnosis:{harness}",
                "", harness, "session-test", "https://agent.bezrabotnyi.com", stage="health-diagnosis")
            self.assertIn(f"#/session/{harness}%3Asession-test", result["session_url"])
        with self.assertRaises(ValidationError):
            self.center.record_health_agent_session(self.created["incident_id"], "unselected", "repair",
                "claude", "session-other", "https://agent.bezrabotnyi.com")

    def test_remediation_session_sends_a_clickable_agent_herder_transcript_link(self) -> None:
        incident = self._emergency_incident("delivery-remediation-session")
        self.workflow.attach_plans(incident["id"], "plans-session", self._plans(), actor="gptadmin")
        self.workflow.select_plan(incident["id"], "selection-session", "repair", "telegram:42")
        recorded = self.center.record_health_agent_session(
            incident["id"],
            "session-started-1",
            "repair",
            "zcode",
            "ses/with spaces",
            "https://agent.bezrabotnyi.com",
        )
        self.assertEqual("https://agent.bezrabotnyi.com/#/session/zcode%3Ases%2Fwith%20spaces", recorded["session_url"])
        delivery = self.center._connection.execute(
            "SELECT * FROM deliveries WHERE id = ?", (recorded["session_delivery_id"],)
        ).fetchone()
        payload = self.center.delivery_payload(dict(delivery))
        self.assertEqual(recorded["session_url"], payload["health_session"]["session_url"])

        self.center.set_runtime_setting("telegram_topics_json", json.dumps({"decisions": {"chat_id": "-100123", "message_thread_id": 77}}))
        captured: dict[str, str] = {}

        class FakeResponse:
            status = 200
            def __enter__(self): return self
            def __exit__(self, *_args): return None
            def read(self) -> bytes: return json.dumps({"ok": True, "result": {"message_id": 77, "chat": {"id": -100123}}}).encode()

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            captured.update({key: values[0] for key, values in urllib.parse.parse_qs(getattr(request, "data").decode()).items()})
            return FakeResponse()

        with patch("notification_center.http_api.urllib.request.urlopen", fake_urlopen):
            TelegramSender("bot-token", "-100123", action_codec=TelegramActionCodec("x" * 32), center=self.center).send(payload)

        self.assertIn("Ссылка на сессию:", captured["text"])
        self.assertNotIn('Инцидент: inc_',captured['text'])
        self.assertIn(recorded["session_url"], captured["text"])
        keyboard = json.loads(captured["reply_markup"])
        launched=next(button for row in keyboard['inline_keyboard'] for button in row if button.get('url'))
        self.assertEqual('✅ ИИ запущен',launched['text'])
        self.assertEqual(recorded['session_url'],launched['url'])

    def test_telegram_sender_bounds_long_incident_to_one_card(self) -> None:
        sender = TelegramSender(
            "bot-token",
            "-100123",
            action_codec=TelegramActionCodec("x" * 32),
            severity_routes={"decisions": {"chat_id": "-100123", "message_thread_id": 77}},
            active_modes={"decisions"},
        )
        requests: list[object] = []

        class FakeResponse:
            status = 200

            def __init__(self, message_id: int) -> None:
                self.message_id = message_id

            def __enter__(self) -> "FakeResponse": return self
            def __exit__(self, *_exc: object) -> None: return None
            def read(self) -> bytes:
                return json.dumps({"ok": True, "result": {"message_id": self.message_id, "chat": {"id": -100123}}}).encode()

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            requests.append(request)
            return FakeResponse(100 + len(requests))

        incident = self._incident()
        incident["body"] = "Полные технические данные. " * 300
        with patch("notification_center.http_api.urllib.request.urlopen", fake_urlopen):
            receipt = sender.send({"incident": incident, "delivery": {"delivery_key": "long-card"}})

        self.assertEqual(1, len(requests))
        self.assertTrue(getattr(requests[0], 'full_url').endswith('/sendMessage'))
        visible = urllib.parse.parse_qs(getattr(requests[0], 'data').decode())['text'][0]
        self.assertLessEqual(len(visible), 4096)
        self.assertNotIn('overflow_document_sent', receipt)

    def test_telegram_sender_fails_closed_without_health_callback_codec(self) -> None:
        sender = TelegramSender(
            "bot-token",
            "-100123",
            severity_routes={"decisions": {"chat_id": "-100123", "message_thread_id": 77}},
            active_modes={"decisions"},
        )
        with self.assertRaisesRegex(RuntimeError, "signed callback"):
            sender.send({
                "incident": self._incident(),
                "delivery": {"delivery_key": "dlv-no-codec"},
                "health_plans": self.center.latest_health_plans(self.created["incident_id"]),
            })

    def test_telegram_sender_edits_legacy_health_card_in_place(self) -> None:
        codec = TelegramActionCodec("x" * 32)
        sender = TelegramSender("bot-token", "-100123", action_codec=codec, active_modes={"decisions"})
        captured: dict[str, str] = {}

        class FakeResponse:
            status = 200

            def __enter__(self) -> "FakeResponse":
                return self

            def __exit__(self, *_exc: object) -> None:
                return None

            def read(self) -> bytes:
                return json.dumps({"ok": True, "result": {"message_id": 88, "chat": {"id": -100123}}}).encode()

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            captured["url"] = getattr(request, "full_url")
            captured.update({key: values[0] for key, values in urllib.parse.parse_qs(getattr(request, "data").decode()).items()})
            return FakeResponse()

        self.workflow.attach_plans(self.created["incident_id"], "plans-edit", self._plans(), actor="gptadmin")
        with patch("notification_center.http_api.urllib.request.urlopen", fake_urlopen):
            receipt = sender.edit_health_card(
                {"incident": self._incident(), "health_plans": self.center.latest_health_plans(self.created["incident_id"])},
                88,
                "-100123",
            )
        self.assertTrue(captured["url"].endswith("/editMessageText"))
        buttons = [button for row in json.loads(captured["reply_markup"])["inline_keyboard"] for button in row]
        self.assertEqual(8, len(buttons))
        self.assertEqual(3, receipt["health_signed_callback_count"])

    def test_legacy_health_edit_preserves_historical_document_and_sends_no_new_card(self) -> None:
        sender = TelegramSender("bot-token", "-100123", action_codec=TelegramActionCodec("x" * 32), active_modes={"decisions"})
        requests: list[object] = []

        class FakeResponse:
            status = 200

            def __init__(self, result: object) -> None:
                self.result = result

            def __enter__(self) -> "FakeResponse": return self
            def __exit__(self, *_exc: object) -> None: return None
            def read(self) -> bytes: return json.dumps({"ok": True, "result": self.result}).encode()

        def fake_urlopen(request: object, timeout: float = 0) -> FakeResponse:
            requests.append(request)
            url = getattr(request, "full_url")
            if url.endswith("/editMessageText"):
                return FakeResponse({"message_id": 88, "chat": {"id": -100123}})
            if url.endswith("/sendDocument"):
                return FakeResponse({"message_id": 90, "chat": {"id": -100123}})
            return FakeResponse(True)

        self.workflow.attach_plans(self.created["incident_id"], "plans-overflow-edit", self._plans(), actor="gptadmin")
        incident = self._incident()
        incident["body"] = "Полные данные инцидента. " * 300
        with patch("notification_center.http_api.urllib.request.urlopen", fake_urlopen):
            receipt = sender.edit_health_card(
                {"incident": incident, "health_plans": self.center.latest_health_plans(self.created["incident_id"])},
                88,
                "-100123",
                overflow_document_message_id=89,
            )

        self.assertEqual(['editMessageText'],[getattr(request, 'full_url').rsplit('/',1)[1] for request in requests])
        self.assertEqual(88,receipt['message_id'])
        self.assertNotIn('previous_overflow_document_deleted',receipt)

    def test_plan_selection_is_signed_and_idempotent(self) -> None:
        codec = TelegramActionCodec("x" * 32)
        calls: list[tuple[str, dict[str, object]]] = []
        health_codec = TelegramHealthPlanCodec(codec.secret)
        self.workflow.attach_plans(self.created["incident_id"], "plans-3", self._plans(), actor="gptadmin")
        update = {"update_id": 10, "callback_query": {"id": "cb-1", "from": {"id": 42}, "data": health_codec.encode(self.created["incident_id"], "verify"), "message": {"message_id": 88, "chat": {"id": -100123}, "text": "Три плана"}}}

        def api(method: str, payload: dict[str, object]) -> dict[str, object]:
            calls.append((method, payload))
            return {"ok": True, "result": [update] if method == "getUpdates" else True}

        poller = TelegramInteractionPoller(self.center, "bot-token", {"42"}, codec, health_plan_codec=health_codec, api=api)
        self.assertEqual(1, poller.poll_once())

        event_rows = self.center._connection.execute(
            "SELECT event_type, payload_json FROM events WHERE incident_id = ? AND event_type = 'health.plan_selected' ORDER BY created_at",
            (self.created["incident_id"],),
        ).fetchall()
        self.assertEqual(1, len(event_rows))
        self.assertIn('"plan_id": "verify"', event_rows[0]["payload_json"])
        self.assertIn(("answerCallbackQuery", {"callback_query_id": "cb-1", "text": "✅ Выбрано: Проверить"}), calls)
        edit = next(payload for method, payload in calls if method == "editMessageText")
        self.assertIn("✅ Выбран путь: Проверить", edit["text"])
        buttons = [button for row in json.loads(edit["reply_markup"])["inline_keyboard"] for button in row]
        self.assertEqual(["Observe", "Repair", "✅ Verify", "Прочитал", "Исправить через ИИ", "Отключить такие уведомления", "⚖ Изменить важность", "Открыть инцидент", "Настроить это уведомление"], [button["text"] for button in buttons if "text" in button])

        duplicate = self.center.select_health_plan(self.created["incident_id"], "cb-1", "verify", "telegram:42")
        self.assertTrue(duplicate["idempotent"])
        with self.assertRaises(ValidationError):
            self.center.select_health_plan(self.created["incident_id"], "cb-2", "bogus", "telegram:42")

    def test_malformed_non_health_plan_callback_is_answered_without_stopping_poller(self) -> None:
        calls: list[tuple[str, dict[str, object]]] = []
        update = {"update_id": 11, "callback_query": {"id": "cb-malformed", "from": {"id": 42}, "data": "n:ack:incident:unexpected:signature"}}

        def api(method: str, payload: dict[str, object]) -> dict[str, object]:
            calls.append((method, payload))
            return {"ok": True, "result": [update] if method == "getUpdates" else True}

        poller = TelegramInteractionPoller(
            self.center,
            "bot-token",
            {"42"},
            TelegramActionCodec("x" * 32),
            api=api,
        )
        self.assertEqual(1, poller.poll_once())
        self.assertIn(("answerCallbackQuery", {"callback_query_id": "cb-malformed", "text": "Недопустимое действие"}), calls)

    def test_malformed_health_plan_callback_without_plan_is_answered_without_stopping_poller(self) -> None:
        calls: list[tuple[str, dict[str, object]]] = []
        update = {"update_id": 12, "callback_query": {"id": "cb-health-malformed", "from": {"id": 42}, "data": "n:health_plan:incident:signature"}}

        def api(method: str, payload: dict[str, object]) -> dict[str, object]:
            calls.append((method, payload))
            return {"ok": True, "result": [update] if method == "getUpdates" else True}

        poller = TelegramInteractionPoller(
            self.center,
            "bot-token",
            {"42"},
            TelegramActionCodec("x" * 32),
            api=api,
        )
        self.assertEqual(1, poller.poll_once())
        self.assertIn(("answerCallbackQuery", {"callback_query_id": "cb-health-malformed", "text": "Недопустимое действие"}), calls)

    def test_selected_plan_creates_one_remediation_request_with_execution_profile(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-remediation", self._plans(), actor="omniroute")
        selected = self.workflow.select_plan(self.created["incident_id"], "selection-remediation", "repair", "telegram:42")

        expected_execution = {}
        self.assertEqual(expected_execution, self.center.latest_health_selection(self.created["incident_id"])["execution"])
        self.assertTrue(selected["remediation_delivery_id"])
        self.assertTrue(selected["remediation_event_id"])

        jobs = pull(self.center)
        remediation = [job for job in jobs if job["kind"] == "repair"]
        self.assertEqual(1, len(remediation))
        self.assertEqual("repair", remediation[0]["plan"]["id"])
        row = self.center._connection.execute("SELECT * FROM deliveries WHERE id=?", (remediation[0]["job_id"],)).fetchone()
        payload = self.center.delivery_payload(dict(row))
        self.assertEqual("repair", payload["health_selection"]["plan_id"])
        self.assertEqual(expected_execution, payload["health_selection"]["execution"])

        duplicate = self.workflow.select_plan(self.created["incident_id"], "selection-remediation-duplicate", "repair", "telegram:42")
        self.assertTrue(duplicate["idempotent"])
        self.assertEqual(selected["remediation_delivery_id"], duplicate["remediation_delivery_id"])
        self.assertEqual(1, len([item for item in self.center._health_events(self.created["incident_id"]) if item["event_type"] == "health.remediation_requested"]))

    def test_concurrent_different_plan_callbacks_have_one_atomic_winner(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-concurrent", self._plans(), actor="omniroute")

        def choose(plan_id: str) -> str:
            try:
                result = self.workflow.select_plan(self.created["incident_id"], f"selection-{plan_id}", plan_id, "telegram:42")
                return f"accepted:{result['plan_id']}"
            except ValidationError as error:
                return f"rejected:{error}"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(choose, ["observe", "repair"]))
        accepted = [result for result in results if result.startswith("accepted:")]
        self.assertEqual(1, len(accepted))
        rows = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM events WHERE incident_id = ? AND event_type = 'health.plan_selected'",
            (self.created["incident_id"],),
        ).fetchone()
        self.assertEqual(1, rows["count"])

    def test_separate_notification_center_instances_have_one_atomic_winner(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-multi-instance", self._plans(), actor="omniroute")
        second_center = NotificationCenter(self.database, {"producer-token": {"project": "hermes", "max_severity": "critical"}}, default_quiet_hours=[])
        second_workflow = HealthWorkflow(second_center, callback_secret="x" * 32)

        def choose(item: tuple[HealthWorkflow, str]) -> str:
            workflow, plan_id = item
            try:
                return f"accepted:{workflow.select_plan(self.created['incident_id'], f'multi-{plan_id}', plan_id, 'telegram:42')['plan_id']}"
            except ValidationError:
                return "rejected"

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(choose, [(self.workflow, "observe"), (second_workflow, "repair")]))
        self.assertEqual(1, len([result for result in results if result.startswith("accepted:")]))
        rows = self.center._connection.execute(
            "SELECT plan_id FROM health_plan_selections WHERE incident_id = ?",
            (self.created["incident_id"],),
        ).fetchall()
        self.assertEqual(1, len(rows))

    def test_heartbeat_only_progress_is_not_useful(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-heartbeat-only", self._plans(), actor="gptadmin")
        self.workflow.select_plan(self.created["incident_id"], "selection-heartbeat-only", "observe", "telegram:42")
        with self.assertRaisesRegex(ValidationError, "heartbeat-only"):
            self.workflow.record_progress(
                self.created["incident_id"],
                "progress-heartbeat-only",
                plan_id="observe",
                step="heartbeat",
                evidence_refs=[],
                progress_fingerprint="",
                heartbeat_at=123.0,
                actor="worker",
            )
        progress_rows = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM events WHERE incident_id = ? AND event_type = 'health.progress'",
            (self.created["incident_id"],),
        ).fetchone()
        self.assertEqual(0, progress_rows["count"])
        with self.assertRaisesRegex(ValidationError, "useful progress"):
            self.center.resolve(self.created["incident_id"], "api")

    def test_selected_plan_survives_replacement(self):
        incident = self.created['incident_id']
        self.workflow.attach_plans(incident, 'first', self._plans(), actor='worker')
        self.workflow.select_plan(incident, 'selected', 'observe', 'telegram:42')
        plans = [dict(plan, plan_id='new-' + plan['plan_id']) for plan in self._plans()]
        self.workflow.attach_plans(incident, 'second', plans, actor='worker')
        def progress(plan):
            return self.workflow.record_progress(incident, 'progress-' + plan, plan_id=plan,
                step='Checked logs', evidence_refs=['logs'], progress_fingerprint='checked', actor='worker')
        progress('observe')
        with self.assertRaisesRegex(ValidationError, 'selected plan'):
            progress('new-observe')

    def test_selection_requires_attached_plans(self) -> None:
        with self.assertRaisesRegex(ValidationError, "unknown health plan"):
            self.workflow.select_plan(self.created["incident_id"], "selection-before-plans", "repair", "telegram:42")

    def test_resolution_rejects_a_mismatched_source_fingerprint(self) -> None:
        created = self.workflow.intake_signal(
            "producer-token",
            "health-fingerprint-create",
            {
                "project": "hermes",
                "recipient": "me",
                "severity": "critical",
                "title": "Fingerprint source degraded",
                "body": "A bounded source fingerprint changed.",
                "dedup_key": "health:fingerprint-source",
                "source_id": "source-fingerprint",
                "host_id": "host-fingerprint",
                "signal_type": "disk",
                "health": {"fingerprint": "fp-bad"},
            },
        )
        incident_id = created["incident_id"]
        self.workflow.attach_plans(incident_id, "fingerprint-plans", self._plans(), actor="omniroute")
        self.workflow.select_plan(incident_id, "fingerprint-selection", "repair", "telegram:42")
        self.workflow.record_progress(incident_id, "fingerprint-progress", plan_id="repair", step="repair", evidence_refs=["snapshot"], progress_fingerprint="fp-progress", actor="herder")
        self.workflow.record_verification(incident_id, "fingerprint-verification-bad", source_id="source-fingerprint", verification_id="verify-bad", observed_state="healthy", fingerprint="fp-other", evidence_refs=["probe"], actor="probe-b")
        with self.assertRaisesRegex(ValidationError, "fingerprint"):
            self.workflow.resolve(incident_id, "source-fingerprint", "verify-bad", "api")

    def test_useful_progress_requires_step_evidence_or_fingerprint_change(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-4", self._plans(), actor="gptadmin")
        self.center.record_health_plan_selection(self.created["incident_id"], "observe", "telegram:42", "selection-progress")
        first = self.center.record_health_progress(self.created["incident_id"], "worker", {"plan_id": "observe", "step": "capture", "evidence_refs": ["fresh probe snapshot"], "progress_fingerprint": "fp-1", "heartbeat_at": 123.0}, "progress-1")
        repeat = self.center.record_health_progress(self.created["incident_id"], "worker", {"plan_id": "observe", "step": "capture", "evidence_refs": ["fresh probe snapshot"], "progress_fingerprint": "fp-1", "heartbeat_at": 124.0}, "progress-2")
        changed = self.center.record_health_progress(self.created["incident_id"], "worker", {"plan_id": "observe", "step": "verify", "evidence_refs": ["independent healthy receipt"], "progress_fingerprint": "fp-2", "heartbeat_at": 125.0}, "progress-3")

        self.assertTrue(first["useful_progress"])
        self.assertFalse(repeat["useful_progress"])
        self.assertTrue(changed["useful_progress"])
        rows = self.center._connection.execute(
            "SELECT payload_json FROM events WHERE incident_id = ? AND event_type = 'health.progress' ORDER BY created_at",
            (self.created["incident_id"],),
        ).fetchall()
        self.assertEqual(3, len(rows))

    def test_heartbeat_with_fingerprint_without_timestamp_is_rejected(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-heartbeat-fingerprint", self._plans(), actor="gptadmin")
        self.center.record_health_plan_selection(self.created["incident_id"], "observe", "telegram:42", "selection-heartbeat-fingerprint")
        with self.assertRaisesRegex(ValidationError, "heartbeat-only"):
            self.workflow.record_progress(
                self.created["incident_id"],
                "heartbeat-fingerprint-without-timestamp",
                plan_id="observe",
                step="heartbeat",
                evidence_refs=[],
                progress_fingerprint="heartbeat-only",
                actor="herder",
            )
        self.assertIsNone(self.center.latest_health_event(self.created["incident_id"], "health.progress"))

    def test_repeated_progress_with_the_same_idempotency_key_is_idempotent(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-progress-retry", self._plans(), actor="gptadmin")
        self.center.record_health_plan_selection(self.created["incident_id"], "observe", "telegram:42", "selection-progress-retry")
        progress = {"plan_id": "observe", "step": "capture", "evidence_refs": ["fresh snapshot"], "progress_fingerprint": "fp-retry"}
        first = self.center.record_health_progress(self.created["incident_id"], "worker", progress, "progress-retry")
        second = self.center.record_health_progress(self.created["incident_id"], "worker", progress, "progress-retry")
        self.assertTrue(first["useful_progress"])
        self.assertTrue(second["idempotent"])
        self.assertEqual(first["event_id"], second["event_id"])

    def test_health_resolution_requires_independent_healthy_verification(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-5", self._plans(), actor="gptadmin")
        self.center.record_health_plan_selection(self.created["incident_id"], "observe", "telegram:42", "selection-resolution")
        self.center.record_health_progress(self.created["incident_id"], "worker", {"plan_id": "observe", "step": "capture", "evidence_refs": ["snapshot"], "progress_fingerprint": "fp-resolution"}, "progress-resolution")
        with self.assertRaisesRegex(ValidationError, "verification"):
            self.center.resolve(self.created["incident_id"], "api")

        with self.assertRaisesRegex(ValidationError, "independent"):
            self.center.record_health_verification(
                self.created["incident_id"],
                "worker",
                {"source_id": "source-a", "verifier_id": "source-a", "healthy": True, "fingerprint": "src-fp-1", "evidence": "self-check"},
                "verif-1",
            )

        verification = self.center.record_health_verification(
            self.created["incident_id"],
            "worker",
            {"source_id": "source-a", "verifier_id": "probe-b", "healthy": True, "fingerprint": "src-fp-1", "evidence": "independent healthy receipt"},
            "verif-2",
        )
        self.assertTrue(verification["healthy"])
        resolved = self.center.resolve(self.created["incident_id"], "api")
        self.assertEqual("resolved", resolved["state"])

    def test_remediation_actor_cannot_record_independent_verification(self) -> None:
        with self.assertRaisesRegex(ValidationError, "independent"):
            self.center.record_health_verification(
                self.created["incident_id"],
                "agent-herder",
                {
                    "source_id": "source-a",
                    "verifier_id": "agent-herder",
                    "healthy": True,
                    "fingerprint": "src-fp-1",
                    "evidence": "self-check",
                },
                "agent-herder-verification",
            )

    def test_legacy_verification_without_identity_cannot_resolve(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-legacy-verification", self._plans(), actor="gptadmin")
        self.center.record_health_plan_selection(self.created["incident_id"], "observe", "telegram:42", "selection-legacy-verification")
        self.center.record_health_progress(
            self.created["incident_id"],
            "worker",
            {"plan_id": "observe", "step": "capture", "evidence_refs": ["snapshot"], "progress_fingerprint": "fp-legacy"},
            "progress-legacy-verification",
        )
        self.center.record_health_update(
            self.created["incident_id"],
            "legacy-verification",
            "health.verification_recorded",
            {"source_id": "source-a", "verifier_id": "probe-b", "actor": "probe-b", "healthy": True, "evidence_refs": ["probe"]},
            actor="probe-b",
        )
        with self.assertRaisesRegex(ValidationError, "verification"):
            self.workflow.resolve(self.created["incident_id"], "source-a", "", "api")

    def test_workflow_verification_receipt_resolves_only_after_matching_source(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-workflow", self._plans(), actor="omniroute")
        self.workflow.select_plan(self.created["incident_id"], "selection-workflow", "verify", "telegram:42")
        self.workflow.record_progress(self.created["incident_id"], "progress-workflow", plan_id="verify", step="verify", evidence_refs=["fresh snapshot"], progress_fingerprint="fp-workflow", actor="herder")
        with self.assertRaisesRegex(ValidationError, "verification"):
            self.workflow.resolve(self.created["incident_id"], "source-a", "verify-1", "api")
        self.workflow.record_verification(
            self.created["incident_id"],
            "verification-wrong-source",
            source_id="other-source",
            verification_id="verify-1",
            observed_state="healthy",
            evidence_refs=["independent probe"],
            actor="probe-b",
        )
        with self.assertRaisesRegex(ValidationError, "original source"):
            self.workflow.resolve(self.created["incident_id"], "other-source", "verify-1", "api")
        self.workflow.record_verification(
            self.created["incident_id"],
            "verification-right-source",
            source_id="source-a",
            verification_id="verify-1",
            observed_state="healthy",
            evidence_refs=["independent probe"],
            actor="probe-b",
        )
        resolved = self.workflow.resolve(self.created["incident_id"], "source-a", "verify-1", "api", elapsed_ms=4200, trace_refs=["trace-health-1"])
        self.assertEqual("resolved", resolved["state"])
        self.assertEqual(1, len(self.center.list_incidents()))
        resolution = self.center.latest_health_event(self.created["incident_id"], "health.resolved")
        assert resolution is not None
        self.assertEqual(4200, resolution["payload"]["elapsed_ms"])
        self.assertEqual(["trace-health-1", "independent probe"], resolution["payload"]["trace_refs"])
        self.assertEqual("source-a", resolution["payload"]["source_id"])

    def test_bounded_receipts_do_not_persist_raw_logs_or_secrets(self) -> None:
        self.workflow.attach_plans(self.created["incident_id"], "plans-6", self._plans(), actor="gptadmin")
        self.center.record_health_plan_selection(self.created["incident_id"], "observe", "telegram:42", "selection-boundary")
        evidence = "api-key:super-secret secret:another-secret Bearer bearer-secret token=third-secret authorization: Bearer auth-secret " + ("x" * 5000)
        receipt = self.center.record_health_progress(self.created["incident_id"], "worker", {"plan_id": "observe", "step": "capture", "evidence_refs": [evidence], "progress_fingerprint": "fp-boundary-1"}, "progress-boundary")
        self.assertTrue(receipt["useful"])
        row = self.center._connection.execute(
            "SELECT payload_json FROM events WHERE idempotency_key = ?",
            ("progress-boundary",),
        ).fetchone()
        assert row is not None
        payload = json.loads(row["payload_json"])
        self.assertLessEqual(len(payload["evidence_refs"][0]), 128)
        self.assertNotIn("super-secret", row["payload_json"])
        self.assertNotIn("another-secret", row["payload_json"])
        self.assertNotIn("bearer-secret", row["payload_json"])
        self.assertNotIn("third-secret", row["payload_json"])
        self.assertNotIn("auth-secret", row["payload_json"])


class HealthRecommendationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Path(self.tempdir.name) / "notify.sqlite3"
        self.center = NotificationCenter(self.database, {"producer-token": {"project": "hermes", "max_severity": "critical"}}, default_quiet_hours=[])
        self.workflow = HealthWorkflow(self.center, callback_secret="x" * 32)
        self.created = self.workflow.intake_signal(
            "producer-token",
            "health-create-recommendation",
            {
                "project": "hermes",
                "recipient": "me",
                "severity": "critical",
                "title": "Primary source is unhealthy",
                "body": "The source returned a stale fingerprint.",
                "dedup_key": "health:source-a-recommendation",
                "source_id": "source-a",
                "host_id": "host-a",
                "signal_type": "intake",
            },
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def _orchestration(self) -> dict[str, object]:
        return {
            "diagnosis_session_id": "ses-diag-1",
            "diagnosis_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
            "orchestrator_session_id": "ses-orch-1",
            "orchestrator_requested_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
            "orchestrator_effective_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
            "harness": "opencode",
            "diagnosis_elapsed_ms": 1000,
            "orchestrator_elapsed_ms": 1000,
            "total_elapsed_ms": 2000,
        }

    def _plans(self) -> list[dict[str, str]]:
        return [
            {"plan_id": "observe", "title": "Observe", "summary": "Capture a fresh snapshot", "step": "observe"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the reversible repair", "step": "repair"},
            {"plan_id": "verify", "title": "Verify", "summary": "Independently confirm health", "step": "verify"},
        ]

    def test_normalize_recommendation_fails_open_to_the_human(self) -> None:
        self.assertIsNone(health_workflow.normalize_health_recommendation(None))
        for value in ("repair", 42, [], {"needs_human": False}, {"plan_id": "repair", "needs_human": "false"}, {"plan_id": "replace-infra", "needs_human": False}):
            with self.subTest(value=value):
                normalized = health_workflow.normalize_health_recommendation(value)
                self.assertIsNotNone(normalized)
                self.assertTrue(normalized["needs_human"])

    def test_normalize_recommendation_accepts_only_confident_pinned_choice(self) -> None:
        normalized = health_workflow.normalize_health_recommendation({"plan_id": "repair", "needs_human": False, "reason": "Ясный обратимый фикс"})
        self.assertEqual({"plan_id": "repair", "needs_human": False, "reason": "Ясный обратимый фикс"}, normalized)
        explicit_human = health_workflow.normalize_health_recommendation({"plan_id": "observe", "needs_human": True})
        self.assertFalse(explicit_human["needs_human"] is False)

    def test_attach_plans_persists_the_bounded_recommendation(self) -> None:
        attached = self.workflow.attach_plans(
            self.created["incident_id"],
            "health-plans-recommendation-1",
            self._plans(),
            orchestration=self._orchestration(),
            recommendation={"plan_id": "repair", "needs_human": False, "reason": "Безопасный перезапуск"},
        )
        attached_event = self.center.latest_health_event(self.created["incident_id"], "health.plans_attached")
        self.assertEqual("repair", attached_event["payload"]["recommendation"]["plan_id"])
        self.assertFalse(attached_event["payload"]["recommendation"]["needs_human"])
        second = self.workflow.attach_plans(
            self.created["incident_id"],
            "health-plans-recommendation-1",
            self._plans(),
            orchestration=self._orchestration(),
            recommendation={"plan_id": "repair", "needs_human": False, "reason": "Безопасный перезапуск"},
        )
        self.assertTrue(second["idempotent"])
        replayed_event = self.center.latest_health_event(self.created["incident_id"], "health.plans_attached")
        self.assertEqual("repair", replayed_event["payload"]["recommendation"]["plan_id"])


class AgentJobResultSessionLinkTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        self.database = Path(self.tempdir.name) / "notify.sqlite3"
        self.center = NotificationCenter(self.database, {"producer-token": {"project": "hermes", "max_severity": "critical"}}, default_quiet_hours=[])
        self.workflow = HealthWorkflow(self.center, callback_secret="x" * 32)
        self.created = self.workflow.intake_signal(
            "producer-token",
            "health-create-jobresult",
            {
                "project": "hermes",
                "recipient": "me",
                "severity": "critical",
                "title": "Primary source is unhealthy",
                "body": "The source returned a stale fingerprint.",
                "dedup_key": "health:source-a-jobresult",
                "source_id": "source-a",
                "host_id": "host-a",
                "signal_type": "intake",
            },
        )
        incident_id = self.created["incident_id"]
        self.workflow.attach_plans(
            incident_id,
            "jobresult-plans-1",
            [
                {"plan_id": "observe", "title": "Observe", "summary": "s", "step": "observe"},
                {"plan_id": "repair", "title": "Repair", "summary": "s", "step": "repair"},
                {"plan_id": "verify", "title": "Verify", "summary": "s", "step": "verify"},
            ],
            orchestration={
                "diagnosis_session_id": "ses-diag-1",
                "diagnosis_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
                "orchestrator_session_id": "ses-orch-1",
                "orchestrator_requested_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
                "orchestrator_effective_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
                "harness": "opencode",
                "diagnosis_elapsed_ms": 1,
                "orchestrator_elapsed_ms": 1,
                "total_elapsed_ms": 2,
            },
        )
        self.center.record_health_plan_selection(incident_id, "observe", "telegram:42", "jobresult-select-1")
        # The runtime session callback posted the durable link first, exactly
        # as post_health_session_started does from inside run_profile.
        self.center.record_health_agent_session(
            incident_id,
            f"{incident_id}:health-remediation_session:opencode:ses-job-1:v3",
            "observe",
            "opencode",
            "ses-job-1",
            "https://agent.bezrabotnyi.com",
            actor="agent-herder",
            stage="health-remediation",
            model="minimax-coding-plan/MiniMax-M3.1-Flash",
        )

    def tearDown(self) -> None:
        self.tempdir.cleanup()

    def test_completed_remediation_result_replays_the_session_link_idempotently(self) -> None:
        incident_id = self.created["incident_id"]
        receipt = {
            "status": "completed",
            "plan_id": "observe",
            "agent_receipt": {
                "status": "completed",
                "plan_id": "observe",
                # run_profile receipts carry the full provider route, exactly
                # what the runtime session callback posted first.
                "model": "minimax-coding-plan/MiniMax-M3.1-Flash",
                "session_id": "ses-job-1",
                "harness": "opencode",
                "step": "снимок собран",
                "observed_state": "unknown",
                "verification_id": "",
                "source_id": "",
                "source_fingerprint": "",
                "verifier_id": "",
                "evidence_refs": ["observe:snapshot"],
                "trace_refs": [],
            },
        }
        # The health context carries the bare execution profile model
        # ("MiniMax-M3.1-Flash"); before the fix the replayed session
        # link used that bare model, differed from the first post's full
        # route, raised IdempotencyConflict, and the worker retried the
        # finished remediation job forever.
        context = {
            "selection": {"plan_id": "observe", "actor": "gptadmin:health-orchestrator",
                          "execution": dict(health_workflow.HEALTH_EXECUTION_PROFILE)},
        }
        result = self.center.record_agent_job_result(incident_id, "dlv-job-1", "health-remediation", receipt, context)
        self.assertTrue(result["accepted"])
        result_again = self.center.record_agent_job_result(incident_id, "dlv-job-1", "health-remediation", receipt, context)
        self.assertTrue(result_again["accepted"])


if __name__ == "__main__":
    unittest.main()
