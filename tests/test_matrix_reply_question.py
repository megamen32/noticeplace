"""A verified Matrix room answer completes the incident's own human question.

The isolated test-room path is one answer surface: when the declared matrix
sender answers the notice of an incident that carries a pending free-text
human question, the same answer completes that question and the owed native
resume follows the canonical completion path. One answer event is consumed
once, so a repeat never resumes the native session twice.
"""
from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler

ROOM = "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"
BOT_B = "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com"
CAPABILITY = "transport-capability"


class MatrixReplyQuestionTests(unittest.TestCase):
    """Run real loopback requests against one isolated in-memory-shaped store."""

    def setUp(self) -> None:
        # Card flows need a scheduled delivery; «Логи» ships disabled.
        _modes = mock.patch.dict("os.environ", {"TELEGRAM_ACTIVE_MODES_JSON": '["decisions","notify","log"]'})
        _modes.start()
        self.addCleanup(_modes.stop)
        self.tempdir = tempfile.TemporaryDirectory()
        self.center = NotificationCenter(
            Path(self.tempdir.name) / "notify.sqlite3",
            {"secret-token": {"project": "hermes", "max_severity": "notice"}},
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(self.center, "health-token", "mcp-token"))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.tempdir.cleanup()

    def request(self, method: str, path: str, body: dict[str, object] | None = None, **headers: str) -> tuple[int, dict[str, object]]:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(
            self.base_url + path, data=data, method=method,
            headers={"Content-Type": "application/json", **headers},
        )
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def _notice_with_question(
        self, *, mode: str = "question", actors: list[str] | None = None,
        choices: list[dict[str, str]] | None = None, native: bool = True,
    ) -> tuple[dict, str, str]:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Matrix question",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": {
                        "room_id": ROOM,
                        "participants": [BOT_B],
                        "senders": [BOT_B],
                        "target": BOT_B,
                    },
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "notice-question",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "incident",
                "severity": "critical",
                "title": "Секретарь ждёт ответа",
                "dedup_key": "notice-question",
            },
        )
        incident_id = created["incident_id"]
        request_id = f"q-{incident_id}"
        body: dict[str, object] = {
            "schema": "ask_human.request.v1",
            "request_id": request_id,
            "project": "hermes",
            "recipient": "operator",
            "mode": mode,
            "message": "Вопрос секретаря: подтверждаете получение уведомления?",
            "allowed_actors": actors if actors is not None else [f"matrix:{BOT_B}"],
            "kind": "user",
            "incident_id": incident_id,
        }
        if choices is not None:
            body["choices"] = choices
        if native:
            body["native_target"] = {"harness": "opencode", "session_id": "ses_executor", "cwd": "/srv/app"}
        self.assertIsNone(created["initial_delivery_id"])
        self.center.create_human_request(consumer["intake_token"], body)
        # Only the actual pending question admits the configured Matrix route.
        with self.center._lock, self.center._connection:
            delivery_id = self.center._schedule_consumer_policy(incident_id, consumer["id"], time.time())
        self.assertIsNotNone(delivery_id)
        self.center.complete_delivery(delivery_id, "sent",
                                      result={"event_id": "$notice-question", "room_id": ROOM})
        return consumer, incident_id, request_id

    def _reply(self, payload: dict[str, object]) -> tuple[int, dict[str, object]]:
        with mock.patch.dict(os.environ, {"NOTIFY_MATRIX_REPLY_TOKEN": CAPABILITY}):
            return self.request("POST", "/v1/matrix/reply", payload, Authorization=f"Bearer {CAPABILITY}")

    def _reply_payload(self, reply_event_id: str, answer: str = "да, подтверждаю") -> dict[str, object]:
        return {
            "reply_event_id": reply_event_id,
            "reply_to_event_id": "$notice-question",
            "sender": BOT_B,
            "room_id": ROOM,
            "answer": answer,
        }

    def test_room_answer_completes_the_bound_question_and_resumes_the_session(self) -> None:
        consumer, incident_id, request_id = self._notice_with_question()
        with mock.patch("notification_center.herder_human_completion.resume_bound_native_session") as resume:
            resume.side_effect = lambda rid, harness, session, cwd, result_ref, runner, answer=None: {"status": "resuming"}
            status, body = self._reply(self._reply_payload("$reply-1"))
        self.assertEqual(200, status)
        self.assertTrue(body["bound"])
        self.assertEqual(incident_id, body["incident_id"])
        question = body["question"]
        self.assertEqual(request_id, question["request_id"])
        self.assertEqual("accepted", question["answer_status"])
        self.assertEqual("resuming", question["native"]["status"])
        resolved = self.center.get_human_request(consumer["intake_token"], request_id)
        self.assertEqual("resolved", resolved["state"])
        self.assertEqual("да, подтверждаю", resolved["response_value"])
        self.assertEqual(f"matrix:{BOT_B}", resolved["response_actor"])
        resume.assert_called_once()
        self.assertEqual(request_id, resume.call_args[0][0])
        self.assertEqual("opencode", resume.call_args[0][1])
        self.assertEqual("ses_executor", resume.call_args[0][2])

    def test_choice_question_stays_for_a_surface_that_names_one_option(self) -> None:
        consumer, incident_id, request_id = self._notice_with_question(
            mode="choice",
            choices=[
                {"label": "Да", "value": "yes"},
                {"label": "Нет", "value": "no"},
            ],
        )
        with mock.patch("notification_center.herder_human_completion.resume_bound_native_session") as resume:
            status, body = self._reply(self._reply_payload("$reply-3"))
        self.assertEqual(200, status)
        self.assertTrue(body["bound"])
        self.assertEqual("skipped_unsupported_mode", body["question"]["status"])
        pending = self.center.get_human_request(consumer["intake_token"], request_id)
        self.assertEqual("pending", pending["state"])
        resume.assert_not_called()

    def test_route_declared_sender_completes_a_question_that_names_other_actors(self) -> None:
        """The incident's own consumer route declares who may answer in that room."""
        consumer, incident_id, request_id = self._notice_with_question(actors=["telegram:owner"])
        with mock.patch("notification_center.herder_human_completion.resume_bound_native_session") as resume:
            resume.side_effect = lambda rid, harness, session, cwd, result_ref, runner, answer=None: {"status": "resuming"}
            status, body = self._reply(self._reply_payload("$reply-6"))
        self.assertEqual(200, status)
        self.assertTrue(body["bound"])
        self.assertEqual("accepted", body["question"]["answer_status"])
        resolved = self.center.get_human_request(consumer["intake_token"], request_id)
        self.assertEqual("resolved", resolved["state"])
        resume.assert_called_once()

    def test_the_guard_refuses_an_actor_outside_both_question_and_route(self) -> None:
        """Defensive guard: a sender declared by neither the question nor the
        incident's consumer route completes nothing. On the HTTP surface the
        bind gate refuses such a sender first (see test_http_api); this pins
        the helper itself against route-less or crafted bindings."""
        from notification_center.http_api import complete_bound_matrix_question

        consumer, incident_id, request_id = self._notice_with_question(actors=["telegram:owner"])
        bound = {"incident_id": incident_id, "actor": "matrix:@stranger:example", "bound": True}
        with mock.patch("notification_center.herder_human_completion.resume_bound_native_session") as resume:
            out = complete_bound_matrix_question(self.center, bound, "да, подтверждаю")
        self.assertEqual("sender_not_allowed", out["status"])
        pending = self.center.get_human_request(consumer["intake_token"], request_id)
        self.assertEqual("pending", pending["state"])
        resume.assert_not_called()

    def test_repeat_reply_event_never_resumes_twice(self) -> None:
        consumer, incident_id, request_id = self._notice_with_question()
        with mock.patch("notification_center.herder_human_completion.resume_bound_native_session") as resume:
            resume.side_effect = lambda rid, harness, session, cwd, result_ref, runner, answer=None: {"status": "resuming"}
            status, body = self._reply(self._reply_payload("$reply-4"))
            self.assertEqual(200, status)
            self.assertTrue(body["bound"])
            self.assertEqual("accepted", body["question"]["answer_status"])
            status, body = self._reply(self._reply_payload("$reply-4", "поздний другой ответ"))
        self.assertEqual(200, status)
        self.assertFalse(body["bound"])
        self.assertTrue(body.get("idempotent"))
        self.assertIsNone(body["question"])
        resolved = self.center.get_human_request(consumer["intake_token"], request_id)
        self.assertEqual("да, подтверждаю", resolved["response_value"])
        resume.assert_called_once()

    def test_incident_without_question_returns_no_question_section(self) -> None:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Matrix no question",
            policy=[
                {
                    "id": "step-1",
                    "platform": "matrix",
                    "action": "message",
                    "target": {"room_id": ROOM, "participants": [BOT_B], "senders": [BOT_B], "target": BOT_B},
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"], "notice-plain",
            {
                "schema": "notify.event.v1", "project": "hermes", "recipient": "operator",
                "kind": "incident", "severity": "critical", "title": "Без вопроса",
                "dedup_key": "notice-plain",
            },
        )
        self.assertIsNone(created["initial_delivery_id"])
        # A reply to a pre-quiet-policy card remains bindable, without sending
        # a new unsolicited incident message merely to arrange the fixture.
        now = time.time()
        with self.center._connection:
            self.center._connection.execute(
                "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,"
                "target_json,result_json,created_at,updated_at) VALUES (?,?,?,?,?,'sent',1,?,?,?,?)",
                ("historical-matrix", created["incident_id"], "matrix.message", "historical-matrix", now,
                 json.dumps({"room_id": ROOM, "participants": [BOT_B], "senders": [BOT_B], "target": BOT_B}),
                 json.dumps({"event_id": "$notice-plain", "room_id": ROOM}), now, now))
        with mock.patch("notification_center.herder_human_completion.resume_bound_native_session") as resume:
            status, body = self._reply({
                "reply_event_id": "$reply-5",
                "reply_to_event_id": "$notice-plain",
                "sender": BOT_B,
                "room_id": ROOM,
                "answer": "подтверждаю",
            })
        self.assertEqual(200, status)
        self.assertTrue(body["bound"])
        self.assertIsNone(body["question"])
        resume.assert_not_called()


if __name__ == "__main__":
    unittest.main()
