"""Keep signed Notice Place jobs on the configured public service origin."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import unittest
from unittest import mock

from notification_center.http_api import gptadmin_agent_jobs_from_environment


ORIGIN = "https://mcp.bezrabotnyi.com"
SETTING = "NOTIFY_GPTADMIN_EXPECTED_ORIGIN"


class Response:
    def __init__(self, status, body):
        self.status = status
        self.body = json.dumps(body).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None

    def read(self, *args):
        return self.body


class PublicAgentJobOriginTests(unittest.TestCase):
    def configured(self, url):
        return {
            "health-diagnosis": {
                "url": url,
                "hmac_secret": "fixture-route-secret",
                "poll_interval_seconds": 0.001,
            }
        }

    def build(self, url, expected=ORIGIN):
        environment = {
            "NOTIFY_GPTADMIN_AGENT_JOBS_JSON": json.dumps(self.configured(url)),
            SETTING: expected,
        }
        with mock.patch.dict(os.environ, environment, clear=True):
            return gptadmin_agent_jobs_from_environment()["health-diagnosis"]

    def test_retired_loopback_route_is_rejected_before_any_admission(self):
        with self.assertRaisesRegex(RuntimeError, "expected public origin"):
            self.build("http://127.0.0.1:9001/webhooks/v1/notify-health-diagnosis")

    def test_another_origin_is_not_silently_trusted(self):
        with self.assertRaisesRegex(RuntimeError, "expected public origin"):
            self.build("https://old-hub.example/webhooks/v1/notify-health-diagnosis")

    def test_explicit_wrong_port_is_not_treated_as_the_default_https_port(self):
        for port in (0, 9001):
            with self.subTest(port=port):
                with self.assertRaisesRegex(RuntimeError, "expected public origin"):
                    self.build(f"https://mcp.bezrabotnyi.com:{port}/webhooks/v1/notify-health-diagnosis")

    def test_expected_origin_is_https_origin_without_credentials_or_path(self):
        for origin in (
            "http://mcp.bezrabotnyi.com",
            "https://fixture-secret@mcp.bezrabotnyi.com",
            ORIGIN + "/webhooks/v1",
            ORIGIN + "?token=fixture-secret",
            ORIGIN + "#fragment",
            ORIGIN + ":0",
        ):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(RuntimeError, SETTING):
                    self.build(ORIGIN + "/webhooks/v1/notify-health-diagnosis", origin)

    def test_public_submit_and_readback_keep_route_signature_and_identity(self):
        adapter = self.build(ORIGIN + "/webhooks/v1/notify-health-diagnosis")
        requests = []
        replies = iter([
            Response(202, {"job_id": "fixture-job", "status": "accepted"}),
            Response(200, {
                "job_id": "fixture-job", "status": "completed",
                "result": {"session_id": "fixture-session", "harness": "opencode"},
            }),
        ])

        def runner(request, **kwargs):
            requests.append(request)
            return next(replies)

        adapter._runner = runner
        adapter._sleeper = lambda seconds: None
        result = adapter.send(
            {"incident": {"id": "fixture-incident", "project": "fixture",
                          "severity": "important", "title": "Fixture", "body": "Read only"}},
            "fixture-delivery",
        )
        self.assertEqual("completed", result["status"])
        self.assertEqual([
            ORIGIN + "/webhooks/v1/notify-health-diagnosis",
            ORIGIN + "/webhook-jobs/fixture-job",
        ], [request.full_url for request in requests])
        self.assertEqual(["POST", "GET"], [request.get_method() for request in requests])
        for request, path, key in (
            (requests[0], "/webhooks/v1/notify-health-diagnosis", "fixture-delivery"),
            (requests[1], "/webhook-jobs/fixture-job", ""),
        ):
            canonical = "\n".join((
                request.get_method(), path, request.get_header("X-webhook-timestamp"),
                key, hashlib.sha256(request.data or b"").hexdigest(),
            )).encode()
            signature = "sha256=" + hmac.new(
                b"fixture-route-secret", canonical, hashlib.sha256
            ).hexdigest()
            self.assertEqual(signature, request.get_header("X-webhook-signature"))
        self.assertEqual("fixture-delivery", requests[0].get_header("Idempotency-key"))

    def test_unpinned_existing_installations_retain_explicit_route(self):
        adapter = self.build("http://127.0.0.1:9001/webhooks/v1/fixture", expected="")
        self.assertEqual("health-diagnosis", adapter.job_id)


if __name__ == "__main__":
    unittest.main()
