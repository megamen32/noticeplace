"""HTTP contract tests for the dependency-free notification-center API."""

from __future__ import annotations

import json
import tempfile
import threading
import time
import unittest
import os
from unittest import mock
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from notification_center.core import NotificationCenter
from notification_center.http_api import MatrixCallSender, build_handler
from mcp.notify_mcp import TOOLS as STDIO_TOOLS

# The request id UserIO publishes for the incident and the delivery key of this fixture.
SCOPED_CALL_REQUEST_ID = "noticeplace:c87a232d36f21e74250440fccc64bc159ccf2c25a71b5f8a0acea64d199d086e"


class HttpApiTests(unittest.TestCase):
    """Run real loopback requests without a reverse proxy or Telegram credentials."""

    def test_native_source_offer_matches_supplied_archive(self) -> None:
        source = b'test exact archive bytes'
        handler = build_handler(self.center, 'health-token', 'mcp-token', source_archive=source)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                with urllib.request.urlopen(base + '/v1/instructions') as response:
                    self.assertIn('/source.tar.gz', response.headers['Link'])
                    self.assertEqual(json.load(response)['source'], '/source.tar.gz')
                with urllib.request.urlopen(base + '/source.tar.gz') as response:
                    self.assertEqual(response.read(), source)
            finally:
                server.shutdown()
                thread.join()

    def test_slow_download_does_not_block_api_or_hold_slot(self):
        import socket
        handler = build_handler(self.center, 'health-token', 'mcp-token',
                                source_archive=b'a' * (8 << 20), source_slots=1, source_timeout=0.5)
        with ThreadingHTTPServer(('127.0.0.1', 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                base = f'http://127.0.0.1:{server.server_port}'
                with socket.create_connection(server.server_address, timeout=3) as slow:
                    slow.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                    slow.sendall(b'GET /source.tar.gz HTTP/1.0\r\n\r\n')
                    self.assertIn(b'200', slow.recv(100))
                    with self.assertRaises(urllib.error.HTTPError) as error:
                        urllib.request.urlopen(base + '/source.tar.gz', timeout=2)
                    self.assertEqual(error.exception.code, 503)
                    with urllib.request.urlopen(base + '/v1/instructions', timeout=2) as reply:
                        self.assertEqual(reply.status, 200)
                    thread.join(timeout=0.7)
                    with urllib.request.urlopen(base + '/source.tar.gz', timeout=2) as reply:
                        self.assertEqual(len(reply.read()), 8 << 20)
            finally:
                server.shutdown()
                thread.join()

    def setUp(self) -> None:
        """Start an isolated API server with separate producer and probe tokens."""
        self.tempdir = tempfile.TemporaryDirectory()
        # The agent shell may export NOTIFY_MCP_HTTP_URL for its own MCP route;
        # dispatch() would then proxy tools/call to the live server instead of
        # this in-process registry. The suite must stay hermetic.
        self._env_patch = mock.patch.dict(os.environ, {"NOTIFY_MCP_HTTP_URL": ""}, clear=False)
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.center = NotificationCenter(
            Path(self.tempdir.name) / "notify.sqlite3",
            {
                "secret-token": {"project": "hermes", "max_severity": "critical", "agent_jobs": ["repair_100", "health-diagnosis"]},
                "notice-token": {"project": "hermes", "max_severity": "notice"},
            },
        )
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(self.center, "health-token", "mcp-token"))
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base_url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        """Stop the loopback server and its temporary state."""
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.tempdir.cleanup()

    def request(self, method: str, path: str, body: dict[str, object] | None = None, **headers: str) -> tuple[int, dict[str, object]]:
        """Issue one local JSON request, preserving expected HTTP error statuses."""
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.base_url + path, data=data, method=method, headers={"Content-Type": "application/json", **headers})
        try:
            with urllib.request.urlopen(request, timeout=2) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())

    def _scoped_consumer_with_notice(self) -> tuple[dict, str]:
        consumer = self.center.create_consumer(
            project="hermes",
            name="Scoped Matrix reply",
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
                        "senders": ["@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com"],
                        "target": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                    },
                    "retry_interval_seconds": 60,
                    "max_repeats": 1,
                },
            ],
        )
        created = self.center.create_event(
            consumer["intake_token"],
            "notice-scoped",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "notification",
                "severity": "critical",
                "title": "Gateway unavailable",
                "dedup_key": "notice-scoped",
            },
        )
        incident_id = created["incident_id"]
        row = self.center._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id=? ORDER BY created_at LIMIT 1", (incident_id,)
        ).fetchone()
        self.center.complete_delivery(
            row["id"], "sent",
            result={"event_id": "$notice-http", "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"},
        )
        return consumer, incident_id

    def test_matrix_reply_route_refuses_a_producer_bearer(self) -> None:
        """A producer bearer may not acknowledge a notice for itself."""
        consumer, incident_id = self._scoped_consumer_with_notice()
        with mock.patch.dict(os.environ, {"NOTIFY_MATRIX_REPLY_TOKEN": "transport-capability"}):
            status, body = self.request(
                "POST",
                "/v1/matrix/reply",
                {
                    "incident_id": incident_id,
                    "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                    "answerer": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                    "answer": "подтверждаю",
                },
                Authorization=f"Bearer {consumer['intake_token']}",
            )
        self.assertEqual(401, status)
        self.assertEqual("open", self.center.get_incident(incident_id)["state"])

    def test_matrix_reply_route_refuses_a_body_that_claims_the_incident(self) -> None:
        """The body may not name the incident; the binding is resolved by the server."""
        consumer, incident_id = self._scoped_consumer_with_notice()
        with mock.patch.dict(os.environ, {"NOTIFY_MATRIX_REPLY_TOKEN": "transport-capability"}):
            status, body = self.request(
                "POST",
                "/v1/matrix/reply",
                {
                    "incident_id": incident_id,
                    "reply_event_id": "$reply-http",
                    "reply_to_event_id": "$notice-http",
                    "sender": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                    "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                },
                Authorization="Bearer transport-capability",
            )
        self.assertEqual(400, status)
        self.assertEqual("open", self.center.get_incident(incident_id)["state"])

    def test_matrix_reply_route_requires_the_transport_capability(self) -> None:
        """Without a configured transport capability the route denies everything."""
        consumer, incident_id = self._scoped_consumer_with_notice()
        payload = {
            "reply_event_id": "$reply-http",
            "reply_to_event_id": "$notice-http",
            "sender": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
        }
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("NOTIFY_MATRIX_REPLY_TOKEN", None)
            status, body = self.request(
                "POST", "/v1/matrix/reply", payload, Authorization="Bearer transport-capability",
            )
        self.assertEqual(403, status)
        with mock.patch.dict(os.environ, {"NOTIFY_MATRIX_REPLY_TOKEN": "transport-capability"}):
            status, body = self.request(
                "POST", "/v1/matrix/reply", payload, Authorization="Bearer secret-token",
            )
        self.assertEqual(401, status)
        self.assertEqual("open", self.center.get_incident(incident_id)["state"])

    def test_matrix_reply_route_binds_inside_the_route_and_refuses_outside(self) -> None:
        """A verified answer binds; a foreign sender or room never binds."""
        consumer, incident_id = self._scoped_consumer_with_notice()
        with mock.patch.dict(os.environ, {"NOTIFY_MATRIX_REPLY_TOKEN": "transport-capability"}):
            status, body = self.request(
                "POST",
                "/v1/matrix/reply",
                {
                    "reply_event_id": "$reply-http-1",
                    "reply_to_event_id": "$notice-http",
                    "sender": "@bezrabotnyi:chat.bezrabotnyi.com",
                    "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                },
                Authorization="Bearer transport-capability",
            )
            self.assertEqual(400, status)
            status, body = self.request(
                "POST",
                "/v1/matrix/reply",
                {
                    "reply_event_id": "$reply-http-2",
                    "reply_to_event_id": "$notice-http",
                    "sender": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                    "room_id": "!SGgCRDRJRnTYTQvKAG:chat.bezrabotnyi.com",
                },
                Authorization="Bearer transport-capability",
            )
            self.assertEqual(400, status)
            self.assertEqual("open", self.center.get_incident(incident_id)["state"])

            status, body = self.request(
                "POST",
                "/v1/matrix/reply",
                {
                    "reply_event_id": "$reply-http-3",
                    "reply_to_event_id": "$notice-http",
                    "sender": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                    "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                    "answer": "подтверждаю",
                },
                Authorization="Bearer transport-capability",
            )
            self.assertEqual(200, status)
            self.assertTrue(body["bound"])
            self.assertEqual("acknowledged", body["state"])
            self.assertEqual(incident_id, body["incident_id"])

            # One reply event is consumed once: the repeat never acks again.
            status, body = self.request(
                "POST",
                "/v1/matrix/reply",
                {
                    "reply_event_id": "$reply-http-3",
                    "reply_to_event_id": "$notice-http",
                    "sender": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
                    "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
                    "answer": "подтверждаю",
                },
                Authorization="Bearer transport-capability",
            )
            self.assertEqual(200, status)
            self.assertFalse(body["bound"])
            self.assertTrue(body["idempotent"])
        audits = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM audit_events WHERE incident_id=? AND type='matrix_reply_bound'",
            (incident_id,),
        ).fetchone()
        self.assertEqual(1, audits["count"])

    def _scoped_call_payload(self) -> dict:
        destination = {
            "account_ref": "matrix:37698708b623db45e1bfe61f4d01",
            "room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com",
            "target": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            "participants": [
                "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com",
                "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            ],
        }
        return {
            "incident": {"id": "incident-call", "project": "hermes", "severity": "critical",
                         "title": "Проверка", "body": "Связь"},
            "delivery": {"delivery_key": "incident-call:matrix.call:step:step-1:repeat:1"},
            "destination": destination,
        }

    def _scoped_receipt(self, payload: dict) -> dict:
        return {
            "call_id": "call-1",
            "channel": "matrix",
            "status": "completed",
            "ended": True,
            "answered": True,
            "acknowledged": True,
            "safe_to_fallback": False,
            "account_ref": payload["destination"]["account_ref"],
            "room_id": payload["destination"]["room_id"],
            "destination": dict(payload["destination"]),
            "request_id": SCOPED_CALL_REQUEST_ID,
            "actor": "@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com",
            "ok": True,
        }

    def _matrix_call_sender(self, response_body: dict, requests: list):
        class Response:
            status = 200

            def __enter__(self): return self
            def __exit__(self, *args): pass
            def read(self, limit=None): return json.dumps(response_body).encode()

        def run(request, timeout):
            requests.append(json.loads(request.data))
            return Response()
        return MatrixCallSender("http://bridge/v1/calls/matrix/noticeplace", "test", runner=run)

    def test_matrix_call_sender_carries_the_scoped_destination(self) -> None:
        """A scoped call sends the typed destination of the frozen contract."""
        requests: list = []
        payload = self._scoped_call_payload()
        result = self._matrix_call_sender(self._scoped_receipt(payload), requests).send(payload)
        self.assertTrue(result["answered"])
        self.assertEqual("matrix:@lhc_voice_tester_b_20261021:chat.bezrabotnyi.com", result["actor"])
        self.assertEqual("call-1", result["call_id"])
        self.assertEqual(1, len(requests))
        self.assertEqual(payload["destination"], requests[0]["destination"])
        self.assertEqual(payload["delivery"]["delivery_key"], requests[0]["delivery_key"])
        self.assertEqual(payload["incident"]["id"], requests[0]["incident_id"])

    def test_matrix_call_sender_keeps_the_legacy_request_without_a_destination(self) -> None:
        """A legacy call keeps the old fixed environment contract."""
        requests: list = []
        payload = {"incident": {"id": "incident-legacy", "project": "hermes", "severity": "critical",
                                "title": "Проверка", "body": "Связь"}}
        receipt = {"ok": True, "answered": True, "call_id": "call-legacy", "channel": "matrix",
                   "target": "@bezrabotnyi:chat.bezrabotnyi.com"}
        result = self._matrix_call_sender(receipt, requests).send(payload)
        self.assertTrue(result["answered"])
        self.assertNotIn("destination", requests[0])
        self.assertNotIn("delivery_key", requests[0])

    def test_matrix_call_receipt_must_match_the_destination(self) -> None:
        """A receipt that does not belong to the requested destination never answers."""
        payload = self._scoped_call_payload()
        good = self._scoped_receipt(payload)
        for changed in (
            {**good, "actor": "@bezrabotnyi:chat.bezrabotnyi.com"},
            {**good, "room_id": "!SGgCRDRJRnTYTQvKAG:chat.bezrabotnyi.com"},
            {**good, "account_ref": "matrix:3a38caa1e8ac2eeb77443b275466"},
            {**good, "channel": "telegram"},
            {**good, "call_id": ""},
            {**good, "destination": {**good["destination"], "target": "@bezrabotnyi:chat.bezrabotnyi.com"}},
            {**good, "destination": {**good["destination"], "room_id": "!SGgCRDRJRnTYTQvKAG:chat.bezrabotnyi.com"}},
            {key: value for key, value in good.items() if key != "destination"},
            {key: value for key, value in good.items() if key != "account_ref"},
            {key: value for key, value in good.items() if key != "actor"},
        ):
            with self.subTest(receipt=sorted(changed)):
                requests: list = []
                result = self._matrix_call_sender(changed, requests).send(payload)
                self.assertIsNone(result["answered"])
                self.assertTrue(result["uncertain"])
                self.assertNotIn("actor", result)

    def test_scoped_call_without_a_complete_destination_is_not_placed(self) -> None:
        """An incomplete scoped destination never falls back to the shared owner route."""
        payload = self._scoped_call_payload()
        payload["destination"] = {"room_id": "!ZatzpywRZSemgAaPju:chat.bezrabotnyi.com"}
        requests: list = []
        result = self._matrix_call_sender(self._scoped_receipt(self._scoped_call_payload()), requests).send(payload)
        self.assertIsNone(result["answered"])
        self.assertTrue(result["uncertain"])
        self.assertEqual([], requests)

    def test_matrix_call_receipt_of_another_delivery_never_answers(self) -> None:
        """A receipt of an older delivery never answers the current incident."""
        payload = self._scoped_call_payload()
        for call_id in ("3f6d2c4e-2b1a-4c7d-9e5f-0a1b2c3d4e5f",
                        "8a7b6c5d-4e3f-4a2b-9c8d-7e6f5a4b3c2d"):
            with self.subTest(call_id=call_id):
                receipt = {**self._scoped_receipt(payload), "call_id": call_id,
                           "request_id": "noticeplace:OLD-DELIVERY"}
                requests: list = []
                result = self._matrix_call_sender(receipt, requests).send(payload)
                self.assertIsNone(result["answered"])
                self.assertTrue(result["uncertain"])
                self.assertNotIn("safe_to_fallback", result)
                self.assertEqual("request_id_mismatch", result["mismatch"])

    def test_matrix_call_receipt_of_another_participant_never_answers(self) -> None:
        """The caller is not the target: a participant receipt never answers."""
        payload = self._scoped_call_payload()
        receipt = {**self._scoped_receipt(payload),
                   "actor": "@lhc_voice_tester_a_20261021:chat.bezrabotnyi.com"}
        requests: list = []
        result = self._matrix_call_sender(receipt, requests).send(payload)
        self.assertIsNone(result["answered"])
        self.assertTrue(result["uncertain"])
        self.assertNotIn("safe_to_fallback", result)
        self.assertEqual("actor_target_mismatch", result["mismatch"])

    def test_matrix_call_receipt_naming_another_target_never_answers(self) -> None:
        """A receipt that names another target contradicts the binding."""
        payload = self._scoped_call_payload()
        receipt = {**self._scoped_receipt(payload), "target": "@bezrabotnyi:chat.bezrabotnyi.com"}
        requests: list = []
        result = self._matrix_call_sender(receipt, requests).send(payload)
        self.assertIsNone(result["answered"])
        self.assertTrue(result["uncertain"])
        self.assertNotIn("safe_to_fallback", result)
        self.assertEqual("target_mismatch", result["mismatch"])

    def request_raw(self, path: str) -> tuple[int, str, bytes]:
        """Read a public representation without assuming the JSON API."""
        with urllib.request.urlopen(self.base_url + path, timeout=2) as response:
            return response.status, str(response.headers["Content-Type"]), response.read()

    def test_public_root_redirects_to_protected_admin(self) -> None:
        """Make the hostname useful while keeping the operator UI protected by nginx."""
        request = urllib.request.Request(self.base_url + "/")
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *_args: object, **_kwargs: object) -> None:
                return None

        opener = urllib.request.build_opener(NoRedirect)
        with self.assertRaises(urllib.error.HTTPError) as context:
            opener.open(request, timeout=2)
        self.assertEqual(303, context.exception.code)
        self.assertEqual("/admin/", context.exception.headers.get("Location"))

    def test_public_instructions_explain_api_and_automatic_repair(self) -> None:
        status, body = self.request("GET", "/v1/instructions")
        self.assertEqual(200, status)
        self.assertEqual("noticeplace.instructions.v1", body["schema"])
        self.assertIn("POST /v1/events", body["api"]["create_or_update"])
        self.assertIn("health-diagnosis", body["automatic_repair"])

    def test_health_and_event_require_separate_bearer_credentials(self) -> None:
        """Protect readiness separately while rejecting an unauthenticated producer."""
        status, response = self.request("GET", "/health")
        self.assertEqual(401, status)
        self.assertEqual({"error": "unauthorized"}, response)

        status, health = self.request("GET", "/health", Authorization="Bearer health-token")
        self.assertEqual(200, status)
        self.assertEqual("notify.health.v1", health["schema"])
        self.assertEqual("notification-center", health["service"])
        self.assertTrue(health["dispatcher_ready"])
        self.assertNotIn("secret-token", json.dumps(health))
        self.assertNotIn("health-token", json.dumps(health))

        status, response = self.request("POST", "/v1/events", {"project": "hermes"})
        self.assertEqual(401, status)
        self.assertIn("error", response)

    def test_health_readiness_blocks_reconciliation_states(self) -> None:
        created = self.center.create_event(
            "secret-token",
            "health-readiness-reconciliation",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "notification",
                "severity": "critical",
                "event_type": "health.degraded",
                "title": "Health readiness test",
                "body": "send boundary",
                "dedup_key": "health:readiness-reconciliation",
            },
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.reserve_delivery_send(delivery_id, claimed[0]["claimed_at"], claimed[0]["attempt"])
        health = self.center.health()
        self.assertEqual("degraded", health["status"])
        self.assertEqual(1, health["sending_deliveries"])
        self.assertEqual(1, health["reconciliation_required"])

    def test_health_readiness_rejects_sent_card_without_exact_attached_plan_ids(self) -> None:
        created = self.center.create_event(
            "secret-token",
            "health-readiness-invalid-plan-receipt",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "notification",
                "severity": "critical",
                "event_type": "health.degraded",
                "title": "Invalid health receipt",
                "body": "plan-set proof is required",
                "dedup_key": "health:readiness-invalid-plan-receipt",
            },
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        claimed = self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.complete_delivery(
            delivery_id,
            "sent",
            result={
                "message_id": 91,
                "chat_id": "-100123",
                "health_plan_ids": ["stale-a", "stale-b", "stale-c"],
                "health_button_count": 3,
                "health_signed_callback_count": 3,
            },
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-readiness-invalid-plan-receipt-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        health = self.center.health()
        self.assertEqual("degraded", health["status"])
        self.assertEqual(1, health["reconciliation_required"])

    def test_health_readiness_ignores_non_user_facing_synthetic_legacy_card(self) -> None:
        created = self.center.create_event(
            "secret-token",
            "health-readiness-synthetic-legacy",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "notification",
                "severity": "critical",
                "event_type": "health.degraded",
                "title": "Synthetic canary",
                "body": "not user-facing",
                "dedup_key": "health:synthetic:readiness",
                "correlation_id": "corr:live-health-canary:readiness",
            },
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.complete_delivery(delivery_id, "sent")
        health = self.center.health()
        self.assertEqual("ok", health["status"])
        self.assertEqual(0, health["reconciliation_required"])

    def test_health_readiness_blocks_late_queued_telegram_duplicate_after_sent_card(self) -> None:
        created = self.center.create_event(
            "secret-token",
            "health-readiness-late-duplicate",
            {
                "schema": "notify.event.v1",
                "project": "hermes",
                "recipient": "operator",
                "kind": "notification",
                "severity": "critical",
                "event_type": "health.degraded",
                "title": "Late duplicate health card",
                "body": "a second card must block readiness",
                "dedup_key": "health:readiness-late-duplicate",
            },
        )
        delivery_id = self.center._schedule_delivery(created["incident_id"], "telegram.main", "initial", 0)
        self.center.claim_due_deliveries(now_epoch=10**12)
        self.center.complete_delivery(
            delivery_id,
            "sent",
            result={
                "message_id": 92,
                "chat_id": "-100123",
                "health_plan_ids": ["observe", "repair", "verify"],
                "health_button_count": 3,
                "health_signed_callback_count": 3,
            },
        )
        self.center.record_health_update(
            created["incident_id"],
            "health-readiness-late-duplicate-plans",
            "health.plans_attached",
            {"plans": [
                {"plan_id": "observe", "title": "Observe", "summary": "Collect evidence"},
                {"plan_id": "repair", "title": "Repair", "summary": "Apply the fix"},
                {"plan_id": "verify", "title": "Verify", "summary": "Check the source"},
            ]},
            actor="omniroute",
        )
        duplicate_id = self.center._schedule_delivery(created["incident_id"], "telegram.consumer:legacy", "late-duplicate", 0)
        self.assertEqual("queued", self.center._connection.execute(
            "SELECT status FROM deliveries WHERE id = ?", (duplicate_id,)
        ).fetchone()["status"])
        health = self.center.health()
        self.assertEqual("degraded", health["status"])
        self.assertEqual(1, health["queued_deliveries"])
        self.assertEqual(1, health["reconciliation_required"])

    def test_event_ack_and_resolve_follow_the_public_contract(self) -> None:
        """Create a durable incident, ACK it, and resolve it through HTTP."""
        event = {"schema": "notify.event.v1", "project": "hermes", "recipient": "me", "kind": "incident", "severity": "critical", "title": "Hermes unavailable", "dedup_key": "hermes:gateway", "ack": {"required": True}}
        headers = {"Authorization": "Bearer secret-token", "Idempotency-Key": "http-event-1"}
        status, created = self.request("POST", "/v1/events", event, **headers)
        self.assertEqual(202, status)
        incident_id = str(created["incident_id"])
        status, acknowledged = self.request("POST", f"/v1/incidents/{incident_id}/ack", {"actor": "telegram:42"}, Authorization="Bearer secret-token")
        self.assertEqual(200, status)
        self.assertEqual("acknowledged", acknowledged["state"])
        status, resolved = self.request("POST", f"/v1/incidents/{incident_id}/resolve", {"actor": "producer"}, Authorization="Bearer secret-token")
        self.assertEqual(200, status)
        self.assertEqual("resolved", resolved["state"])

        status, _ = self.request("POST", f"/v1/incidents/{incident_id}/ack", {"actor": "attacker"}, Authorization="Bearer wrong-token")
        self.assertEqual(401, status)

    def test_mute_api_defaults_to_source_scope_for_ipv6_and_keeps_mutes_project_local(self) -> None:
        event = {"schema": "notify.event.v1", "project": "hermes", "recipient": "me",
                 "kind": "incident", "severity": "critical", "title": "SSH ban",
                 "dedup_key": "fail2ban:fail2ban.server-100:sshd:2001:db8::1"}
        status, created = self.request(
            "POST", "/v1/events", event,
            Authorization="Bearer secret-token", **{"Idempotency-Key": "mute-http-ipv6-1"},
        )
        self.assertEqual(202, status)
        status, muted = self.request(
            "POST", f"/v1/incidents/{created['incident_id']}/mute", {"actor": "api:test"},
            Authorization="Bearer secret-token",
        )
        self.assertEqual(200, status)
        self.assertTrue(muted["notifications_muted"])
        status, listing = self.request("GET", "/v1/mutes?project=hermes", Authorization="Bearer secret-token")
        self.assertEqual(200, status)
        self.assertEqual("prefix", listing["mutes"][0]["match_mode"])
        self.assertEqual("fail2ban:fail2ban.server-100:sshd:", listing["mutes"][0]["dedup_key"])

        sibling = {**event, "dedup_key": "fail2ban:fail2ban.server-100:sshd:2001:db8:ffff::2"}
        status, next_ip = self.request(
            "POST", "/v1/events", sibling,
            Authorization="Bearer secret-token", **{"Idempotency-Key": "mute-http-ipv6-2"},
        )
        self.assertEqual(202, status)
        self.assertTrue(next_ip["notifications_muted"])

        other_source = {**event, "dedup_key": "fail2ban:fail2ban.server-100:nginx:2001:db8::2"}
        status, other = self.request(
            "POST", "/v1/events", other_source,
            Authorization="Bearer secret-token", **{"Idempotency-Key": "mute-http-ipv6-other"},
        )
        self.assertEqual(202, status)
        self.assertFalse(other["notifications_muted"])

    def test_mute_api_explicit_exact_scope_remains_backward_compatible(self) -> None:
        event = {"schema": "notify.event.v1", "project": "hermes", "recipient": "me", "kind": "incident", "severity": "critical", "title": "Worker unavailable", "dedup_key": "worker:queue"}
        status, created = self.request(
            "POST", "/v1/events", event,
            Authorization="Bearer secret-token", **{"Idempotency-Key": "mute-http-1"},
        )
        self.assertEqual(202, status)
        incident_id = str(created["incident_id"])

        status, muted = self.request(
            "POST", f"/v1/incidents/{incident_id}/mute", {"actor": "api:test", "scope": "exact"},
            Authorization="Bearer secret-token",
        )
        self.assertEqual(200, status)
        self.assertTrue(muted["notifications_muted"])
        status, listing = self.request("GET", "/v1/mutes?project=hermes", Authorization="Bearer secret-token")
        self.assertEqual(200, status)
        self.assertEqual("worker:queue", listing["mutes"][0]["dedup_key"])
        self.assertEqual("exact", listing["mutes"][0]["match_mode"])

        sibling = {**event, "dedup_key": "worker:queue-next"}
        status, next_key = self.request(
            "POST", "/v1/events", sibling,
            Authorization="Bearer secret-token", **{"Idempotency-Key": "mute-http-exact-sibling"},
        )
        self.assertEqual(202, status)
        self.assertFalse(next_key["notifications_muted"])

        status, restored = self.request(
            "POST", f"/v1/incidents/{incident_id}/unmute", {"actor": "api:test"},
            Authorization="Bearer secret-token",
        )
        self.assertEqual(200, status)
        self.assertFalse(restored["notifications_muted"])
        status, listing = self.request("GET", "/v1/mutes?project=hermes", Authorization="Bearer secret-token")
        self.assertEqual([], listing["mutes"])

    def test_health_http_vertical_contract_has_one_incident_three_plans_useful_progress_and_verified_resolution(self) -> None:
        signal = {
            "schema": "notify.event.v1",
            "project": "hermes",
            "recipient": "me",
            "kind": "incident",
            "severity": "critical",
            "title": "Disk pressure on host-a",
            "body": "root filesystem is degraded",
            "dedup_key": "health:host-a:disk:fp-1",
            "event_type": "health.degraded",
            "producer": "health-monitor",
            "plugin": "health-incident-monitor",
            "correlation_id": "health:host-a:disk:1",
            "source_id": "host:host-a",
            "host_id": "host-a",
            "signal_type": "disk",
            "evidence_refs": ["metric:disk"],
            "health": {"source_id": "host:host-a", "host_id": "host-a", "signal_type": "disk"},
        }
        self.center._tokens['source-verifier'] = {'project':'hermes','max_severity':'critical','principal_id':'independent-probe','incident_role':'verifier','verification_sources':['host:host-a'],'agent_jobs':['health-diagnosis']}
        verifier_auth = {"Authorization": "Bearer source-verifier"}
        auth = {"Authorization": "Bearer secret-token"}
        status, created = self.request("POST", "/v1/events", signal, **verifier_auth, **{"Idempotency-Key": "health-signal-1"})
        self.assertEqual(202, status)
        self.assertTrue(created["agent_job_delivery_id"])
        incident_id = str(created["incident_id"])
        self.assertEqual(1, len(self.center.list_incidents()))
        self.assertEqual([], self.center.latest_health_plans(incident_id))

        plans = [
            {"plan_id": "observe", "title": "Observe", "summary": "Capture a fresh source snapshot", "step": "observe"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the selected reversible repair", "step": "repair"},
            {"plan_id": "verify", "title": "Verify", "summary": "Independently confirm health", "step": "verify"},
        ]
        status, attached = self.request("POST", f"/v1/incidents/{incident_id}/health/plans", {"plans": plans, "actor": "omniroute"}, **auth, **{"Idempotency-Key": "health-plans-1"})
        self.assertEqual(200, status)
        self.assertEqual(3, len(self.center.latest_health_plans(incident_id)))
        self.assertEqual(incident_id, attached["incident_id"])
        self.assertEqual(1, len(self.center.list_incidents()))
        self.center.record_health_plan_selection(incident_id, "repair", "telegram:42", "health-selection-1")

        status, heartbeat_only = self.request(
            "POST",
            f"/v1/incidents/{incident_id}/health/progress",
            {"plan_id": "repair", "step": "heartbeat", "evidence_refs": [], "progress_fingerprint": "", "heartbeat_at": 123},
            **auth,
            **{"Idempotency-Key": "health-heartbeat-only-1"},
        )
        self.assertEqual(400, status)
        self.assertIn("heartbeat-only", str(heartbeat_only["error"]))
        self.assertEqual(0, self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM events WHERE incident_id = ? AND event_type = 'health.progress'",
            (incident_id,),
        ).fetchone()["count"])

        status, heartbeat_without_timestamp = self.request(
            "POST",
            f"/v1/incidents/{incident_id}/health/progress",
            {"plan_id": "repair", "step": "heartbeat", "evidence_refs": [], "progress_fingerprint": "heartbeat-only"},
            **auth,
            **{"Idempotency-Key": "health-heartbeat-fingerprint-without-timestamp-1"},
        )
        self.assertEqual(400, status)
        self.assertIn("heartbeat-only", str(heartbeat_without_timestamp["error"]))
        self.assertEqual(0, self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM events WHERE incident_id = ? AND event_type = 'health.progress'",
            (incident_id,),
        ).fetchone()["count"])

        status, heartbeat_with_fingerprint = self.request(
            "POST",
            f"/v1/incidents/{incident_id}/health/progress",
            {"plan_id": "repair", "step": "heartbeat", "evidence_refs": [], "progress_fingerprint": "heartbeat-only", "heartbeat_at": 123},
            **auth,
            **{"Idempotency-Key": "health-heartbeat-fingerprint-only-1"},
        )
        self.assertEqual(400, status)
        self.assertIn("heartbeat-only", str(heartbeat_with_fingerprint["error"]))
        self.assertEqual(0, self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM events WHERE incident_id = ? AND event_type = 'health.progress'",
            (incident_id,),
        ).fetchone()["count"])

        progress = {"plan_id": "repair", "step": "capture", "evidence_refs": ["fresh:snapshot"], "progress_fingerprint": "fp-progress", "actor": "herder"}
        status, first_progress = self.request("POST", f"/v1/incidents/{incident_id}/health/progress", progress, **auth, **{"Idempotency-Key": "health-progress-1"})
        self.assertEqual(200, status)
        self.assertTrue(first_progress["useful_progress"])
        status, heartbeat = self.request("POST", f"/v1/incidents/{incident_id}/health/progress", {**progress, "heartbeat_at": 123}, **auth, **{"Idempotency-Key": "health-progress-2"})
        self.assertEqual(200, status)
        self.assertFalse(heartbeat["useful_progress"])

        status, blocked = self.request("POST", f"/v1/incidents/{incident_id}/health/resolve", {"source_id": "host:host-a", "verification_id": "verify-1", "actor": "api"}, **verifier_auth, **{"Idempotency-Key": "health-resolve-early"})
        self.assertEqual(400, status)
        self.assertIn("verification", str(blocked["error"]))
        status, verification = self.request("POST", f"/v1/incidents/{incident_id}/health/verification", {"source_id": "host:host-a", "verification_id": "verify-1", "observed_state": "healthy", "evidence_refs": ["independent:probe"], "actor": "probe-b"}, **verifier_auth, **{"Idempotency-Key": "health-verification-1"})
        self.assertEqual(200, status)
        self.assertEqual("healthy", verification["observed_state"])
        status, resolved = self.request("POST", f"/v1/incidents/{incident_id}/health/resolve", {"source_id": "host:host-a", "verification_id": "verify-1", "actor": "api", "elapsed_ms": 3210, "trace_refs": ["trace-http-1"]}, **verifier_auth, **{"Idempotency-Key": "health-resolve-1"})
        self.assertEqual(200, status)
        self.assertEqual("resolved", resolved["state"])
        self.assertEqual(1, len(self.center.list_incidents()))
        resolution = self.center.latest_health_event(incident_id, "health.resolved")
        self.assertIsNotNone(resolution)
        self.assertEqual("health:host-a:disk:1", resolution["payload"]["correlation_id"])
        self.assertEqual(3210, resolution["payload"]["elapsed_ms"])
        self.assertEqual(["trace-http-1", "metric:disk", "independent:probe"], resolution["payload"]["trace_refs"])

    def test_health_plans_confident_recommendation_auto_selects_without_human(self) -> None:
        plans = [
            {"plan_id": "observe", "title": "Observe", "summary": "Capture a fresh source snapshot", "step": "observe"},
            {"plan_id": "repair", "title": "Repair", "summary": "Apply the selected reversible repair", "step": "repair"},
            {"plan_id": "verify", "title": "Verify", "summary": "Independently confirm health", "step": "verify"},
        ]
        orchestration = {
            "diagnosis_session_id": "ses-diag-1",
            "diagnosis_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
            "orchestrator_session_id": "ses-orch-1",
            "orchestrator_requested_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
            "orchestrator_effective_model": "minimax-coding-plan/MiniMax-M3.1-Flash",
            "harness": "opencode",
            "diagnosis_elapsed_ms": 100,
            "orchestrator_elapsed_ms": 100,
            "total_elapsed_ms": 200,
        }
        auth = {"Authorization": "Bearer secret-token"}

        def create_incident(dedup_key: str, key: str) -> str:
            signal = {
                "schema": "notify.event.v1", "project": "hermes", "recipient": "me", "kind": "incident",
                "severity": "critical", "title": "Queue backlog", "body": "backlog is growing", "dedup_key": dedup_key,
                "event_type": "health.degraded", "producer": "health-monitor", "plugin": "health-incident-monitor",
                "correlation_id": f"health:{dedup_key}", "source_id": "host:queue", "host_id": "queue-host",
                "signal_type": "queue",
            }
            status, created = self.request("POST", "/v1/events", signal, **auth, **{"Idempotency-Key": key})
            self.assertEqual(202, status)
            return str(created["incident_id"])

        auto_incident = create_incident("health:queue:auto", "health-auto-signal-1")
        status, attached = self.request(
            "POST", f"/v1/incidents/{auto_incident}/health/plans",
            {"plans": plans, "actor": "gptadmin", "orchestration": orchestration,
             "recommendation": {"plan_id": "repair", "needs_human": False, "reason": "Ясный обратимый фикс"}},
            **auth, **{"Idempotency-Key": "health-auto-plans-1"},
        )
        self.assertEqual(200, status)
        self.assertEqual("repair", attached["auto_selected_plan"])
        self.assertEqual("repair", self.center._health_selected_plan(auto_incident))
        remediation = self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM deliveries WHERE incident_id = ? AND channel = 'gptadmin.agent:health-remediation'",
            (auto_incident,),
        ).fetchone()["count"]
        self.assertEqual(1, remediation)

        status, replay = self.request(
            "POST", f"/v1/incidents/{auto_incident}/health/plans",
            {"plans": plans, "actor": "gptadmin", "orchestration": orchestration,
             "recommendation": {"plan_id": "repair", "needs_human": False, "reason": "Ясный обратимый фикс"}},
            **auth, **{"Idempotency-Key": "health-auto-plans-1"},
        )
        self.assertEqual(200, status)
        self.assertTrue(replay["idempotent"])
        self.assertEqual("repair", replay["auto_selected_plan"])
        self.assertEqual(1, self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM deliveries WHERE incident_id = ? AND channel = 'gptadmin.agent:health-remediation'",
            (auto_incident,),
        ).fetchone()["count"])

        human_incident = create_incident("health:queue:human", "health-human-signal-1")
        status, attached = self.request(
            "POST", f"/v1/incidents/{human_incident}/health/plans",
            {"plans": plans, "actor": "gptadmin", "orchestration": orchestration,
             "recommendation": {"plan_id": "observe", "needs_human": True, "reason": "Выбор рискован"}},
            **auth, **{"Idempotency-Key": "health-human-plans-1"},
        )
        self.assertEqual(200, status)
        self.assertNotEqual("observe", str(attached.get("auto_selected_plan") or ""))
        self.assertIsNone(self.center._health_selected_plan(human_incident))
        self.assertEqual(0, self.center._connection.execute(
            "SELECT COUNT(*) AS count FROM deliveries WHERE incident_id = ? AND channel = 'gptadmin.agent:health-remediation'",
            (human_incident,),
        ).fetchone()["count"])

    def test_event_audit_records_profile_and_trusted_ingress_without_auth_header(self) -> None:
        event = {
            "schema": "notify.event.v1", "project": "hermes", "recipient": "me",
            "kind": "incident", "severity": "critical", "title": "Disk warning",
            "body": "root usage high", "dedup_key": "disk:audit", "operator_note": "server-100 / vpn2",
        }
        status, created = self.request(
            "POST", "/v1/events", event,
            Authorization="Bearer secret-token", **{
                "Idempotency-Key": "audit-event",
                "X-Real-IP": "192.0.2.44",
                "X-Forwarded-For": "192.0.2.44, 198.51.100.7",
            },
        )
        self.assertEqual(202, status)
        incident = self.center.get_incident(str(created["incident_id"]))
        self.assertEqual("server-100 / vpn2", incident["operator_note"])
        audit = self.center._connection.execute(
            "SELECT payload_json FROM audit_events WHERE incident_id = ? AND type = 'event_ingress'",
            (created["incident_id"],),
        ).fetchone()
        metadata = json.loads(audit["payload_json"])
        self.assertEqual("192.0.2.44", metadata["source_ip"])
        self.assertEqual("127.0.0.1", metadata["proxy_ip"])
        self.assertEqual("192.0.2.44, 198.51.100.7", metadata["forwarded_for"])
        self.assertEqual("profile_log", metadata["profile_id"])
        self.assertNotIn("secret-token", audit["payload_json"])

    def test_reused_idempotency_key_with_different_payload_returns_conflict(self) -> None:
        """Expose accidental producer key reuse as an actionable HTTP 409."""
        event = {"schema": "notify.event.v1", "project": "hermes", "recipient": "me", "kind": "incident", "severity": "critical", "title": "Hermes unavailable", "dedup_key": "hermes:gateway"}
        headers = {"Authorization": "Bearer secret-token", "Idempotency-Key": "http-event-1"}
        self.assertEqual(202, self.request("POST", "/v1/events", event, **headers)[0])
        changed = {**event, "title": "Different incident content"}
        status, response = self.request("POST", "/v1/events", changed, **headers)
        self.assertEqual(409, status)
        self.assertIn("Idempotency-Key", str(response["error"]))

    def test_producer_can_resolve_an_incident_by_its_stable_dedup_key(self) -> None:
        """Let stateful sources such as Fail2ban close their own earlier alert."""
        event = {
            "schema": "notify.event.v1",
            "project": "hermes",
            "recipient": "me",
            "kind": "incident",
            "severity": "important",
            "title": "Gateway unavailable",
            "dedup_key": "hermes:gateway",
        }
        headers = {"Authorization": "Bearer secret-token", "Idempotency-Key": "http-event-create"}
        self.assertEqual(202, self.request("POST", "/v1/events", event, **headers)[0])

        resolution = {
            "schema": "notify.event.v1",
            "action": "resolve",
            "project": "hermes",
            "recipient": "me",
            "dedup_key": "hermes:gateway",
        }
        headers["Idempotency-Key"] = "http-event-resolve"
        status, response = self.request("POST", "/v1/events", resolution, **headers)
        self.assertEqual(200, status)
        self.assertTrue(response["resolved"])
        self.assertEqual("resolved", response["state"])

        status, repeated = self.request("POST", "/v1/events", resolution, **headers)
        self.assertEqual(200, status)
        self.assertTrue(repeated["idempotent"])

    def test_low_severity_token_cannot_resolve_a_critical_incident(self) -> None:
        """A limited producer must not silence an escalation it could not create."""
        event = {
            "schema": "notify.event.v1", "project": "hermes", "recipient": "me",
            "kind": "incident", "severity": "critical", "title": "Critical outage", "dedup_key": "hermes:critical",
        }
        self.assertEqual(202, self.request("POST", "/v1/events", event, Authorization="Bearer secret-token", **{"Idempotency-Key": "create-critical"})[0])
        resolution = {"schema": "notify.event.v1", "action": "resolve", "project": "hermes", "recipient": "me", "dedup_key": "hermes:critical"}
        status, _ = self.request("POST", "/v1/events", resolution, Authorization="Bearer notice-token", **{"Idempotency-Key": "resolve-critical"})
        self.assertEqual(401, status)

    def test_low_severity_token_cannot_ack_by_incident_id(self) -> None:
        """The incident action API has exactly the same severity boundary."""
        event = {
            "schema": "notify.event.v1", "project": "hermes", "recipient": "me",
            "kind": "incident", "severity": "critical", "title": "Critical outage", "dedup_key": "hermes:critical-action",
        }
        status, created = self.request("POST", "/v1/events", event, Authorization="Bearer secret-token", **{"Idempotency-Key": "create-critical-action"})
        self.assertEqual(202, status)
        status, _ = self.request("POST", f"/v1/incidents/{created['incident_id']}/ack", {"actor": "limited"}, Authorization="Bearer notice-token")
        self.assertEqual(401, status)

    def test_http_agent_job_requires_scope_and_rejects_payload_authority(self) -> None:
        event = {
            "schema": "notify.event.v1", "project": "hermes", "recipient": "me",
            "kind": "incident", "severity": "critical", "title": "Disk pressure",
            "body": "95 percent", "dedup_key": "disk-full:server-100:/", "agent_job": "repair_100",
        }
        status, created = self.request("POST", "/v1/events", event, Authorization="Bearer secret-token", **{"Idempotency-Key": "agent-job-http"})
        self.assertEqual(202, status)
        self.assertTrue(created["agent_job_delivery_id"])

        status, denied = self.request("POST", "/v1/events", {**event, "target": "shell:attacker"}, Authorization="Bearer secret-token", **{"Idempotency-Key": "agent-job-danger"})
        self.assertEqual(400, status)
        self.assertIn("forbidden authority fields", str(denied["error"]))

        status, _ = self.request("POST", "/v1/events", {**event, "dedup_key": "disk-full:unauthorized"}, Authorization="Bearer notice-token", **{"Idempotency-Key": "agent-job-unscoped"})
        self.assertEqual(401, status)

    def test_remote_mcp_requires_bearer_and_matches_stdio_registry(self) -> None:
        """Expose the exact stdio MCP registry over authenticated HTTP on /mcp."""
        status, body = self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, Authorization="Bearer wrong-token")
        self.assertEqual(401, status)
        self.assertEqual({"error": "unauthorized"}, body)

        expected_tools = [{"name": name, "description": spec["description"], "inputSchema": spec["inputSchema"]} for name, spec in STDIO_TOOLS.items() if name == "noticeplace"]
        status, initialize = self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, Authorization="Bearer mcp-token")
        self.assertEqual(200, status)
        self.assertEqual("notify-mcp", initialize["result"]["serverInfo"]["name"])
        self.assertEqual("1.3.0", initialize["result"]["serverInfo"]["version"])
        self.assertIn("noticeplace_instructions", initialize["result"]["instructions"])

        status, listed = self.request("POST", "/mcp", {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}, Authorization="Bearer mcp-token")
        self.assertEqual(200, status)
        self.assertEqual(expected_tools, listed["result"]["tools"])

        status, called = self.request(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "list_jobs", "arguments": {"limit": 1}}},
            Authorization="Bearer mcp-token",
        )
        self.assertEqual(200, status)
        self.assertEqual(called["result"]["structuredContent"], STDIO_TOOLS["list_jobs"]["handler"]({"limit": 1}))

    def test_remote_mcp_initializes_shared_runtime_before_job_tools(self) -> None:
        """Ensure the shared dispatcher prepares job state before a real job tool runs."""
        fake_notify = Path(self.tempdir.name) / "notify"
        fake_notify.write_text("#!/usr/bin/env bash\nexit 0\n")
        os.chmod(fake_notify, 0o755)

        job_state_dir = Path(self.tempdir.name) / "job-state"
        with mock.patch("mcp.notify_mcp.NOTIFY_BIN", fake_notify), mock.patch("mcp.notify_mcp.STATE_DIR", job_state_dir), mock.patch("mcp.notify_mcp.JOBS_DIR", job_state_dir / "jobs"):
            status, response = self.request(
                "POST",
                "/mcp",
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "run_and_notify", "arguments": {"command": "true", "cwd": self.tempdir.name, "log_mode": "none", "wait_seconds": 0, "hard_timeout": "1s"}}},
                Authorization="Bearer mcp-token",
            )
            local = STDIO_TOOLS["run_and_notify"]["handler"]({"command": "true", "cwd": self.tempdir.name, "log_mode": "none", "wait_seconds": 0, "hard_timeout": "1s"})
            # The jobs outlive the call and write into the folder that tearDown removes.
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline and any(
                    job.get("state") != "finished" for job in STDIO_TOOLS["list_jobs"]["handler"]({"limit": 2})["jobs"]):
                time.sleep(0.02)

        self.assertEqual(200, status)
        self.assertTrue(response["result"]["structuredContent"]["ok"])
        self.assertTrue(response["result"]["structuredContent"]["job_id"])
        jobs_dir = job_state_dir / "jobs"
        self.assertTrue(jobs_dir.exists())
        self.assertTrue(local["ok"])
        self.assertTrue(local["job_id"])
        self.assertEqual(response["result"]["structuredContent"]["ok"], local["ok"])
        self.assertEqual(response["result"]["structuredContent"]["cwd"], local["cwd"])
        self.assertEqual(response["result"]["structuredContent"]["notify_attached"], local["notify_attached"])
        self.assertEqual(response["result"]["structuredContent"]["hard_timeout"], local["hard_timeout"])
        self.assertEqual(response["result"]["structuredContent"]["wait_seconds"], local["wait_seconds"])

    def test_remote_mcp_initialize_then_tool_call_only_effectively_initializes_once(self) -> None:
        """Keep the shared runtime bootstrap process-once across initialize and tool calls."""
        with mock.patch("mcp.notify_mcp._RUNTIME_READY", False), mock.patch("mcp.notify_mcp.JOBS_DIR", Path(self.tempdir.name) / "empty-jobs"), mock.patch("mcp.notify_mcp.ensure_dirs") as ensure_dirs:
            status, initialize = self.request(
                "POST",
                "/mcp",
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                Authorization="Bearer mcp-token",
            )
            self.assertEqual(200, status)
            self.assertEqual("notify-mcp", initialize["result"]["serverInfo"]["name"])

            status, listed = self.request(
                "POST",
                "/mcp",
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_jobs", "arguments": {"limit": 1}}},
                Authorization="Bearer mcp-token",
            )
            self.assertEqual(200, status)
            self.assertEqual([], listed["result"]["structuredContent"]["jobs"])

        self.assertEqual(1, ensure_dirs.call_count)


if __name__ == "__main__":
    unittest.main()
