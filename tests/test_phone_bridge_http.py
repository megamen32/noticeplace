"""Actual local bridge/API contract, no telephony or provider effects."""
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import threading
import time
import unittest
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, Request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler

LINE = "/v1/internal/phone-line"
SMS = "/v1/internal/phone-sms-receipts"
HOST = "roomhacker-server-100"
PEER = "server-44"
HOLDER = HOST + ":00000000-0000-4000-8000-000000000001"
OTHER = HOST + ":00000000-0000-4000-8000-000000000002"
FOREIGN = PEER + ":00000000-0000-4000-8000-000000000004"
RECEIPT = "00000000-0000-4000-8000-000000000003"


class PhoneBridgeHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.center = NotificationCenter(Path(self.temp.name) / "canonical.sqlite", {
            "fixture-producer": {"project": "fixture", "max_severity": "notice"}
        })
        self.addCleanup(self.center._connection.close)
        self.token_file = Path(self.temp.name) / "bridge-token"
        self.token_file.write_text("fixture-bridge-a\n")
        self.token_file.chmod(0o600)
        self.wrong_file = Path(self.temp.name) / "wrong-token"
        self.wrong_file.write_text("wrong-token\n")
        self.wrong_file.chmod(0o600)
        self.env = patch.dict(os.environ, {
            "NOTIFY_PHONE_MESH_TOKEN_FILE": str(self.token_file),
            "NOTIFY_PHONE_MESH_HOST": HOST,
            "NOTIFY_PHONE_MESH_API_URL": "",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), build_handler(
            self.center, "fixture-health", "fixture-mcp"))
        self.thread = threading.Thread(target=self.server.serve_forever)
        self.thread.start()
        self.addCleanup(self.stop)
        self.base = f"http://127.0.0.1:{self.server.server_port}"
        self.opener = build_opener(ProxyHandler({}))

    def stop(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()

    def request(self, path, body, token="fixture-bridge-a"):
        request = Request(self.base + path, data=json.dumps(body).encode(), method="POST",
                          headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=3) as reply:
                return reply.status, json.load(reply)
        except HTTPError as reply:
            return reply.code, json.load(reply)

    def assert_claim(self, holder):
        status, receipt = self.request(LINE, {"op": "claim", "holder": holder})
        self.assertEqual(status, 200)
        self.assertIs(receipt["ok"], True)
        self.assertEqual(receipt["holder"], holder)
        self.assertGreater(receipt["remaining_seconds"], 0)
        self.assertLessEqual(receipt["remaining_seconds"], 120)

    def test_strict_scope_and_fenced_leases(self):
        for token in ("fixture-producer", "fixture-health", "fixture-mcp", "unknown"):
            self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}, token)[0], 401)
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": FOREIGN})[0], 400)
        self.assertEqual(self.request(LINE, {"op": "status", "name": "other-lease"})[0], 400)
        self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": False}))
        self.center.set_runtime_setting("s21-operator-lease", json.dumps({"expires_at": time.time() + 100}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": False}))
        self.center.set_runtime_setting("s21-operator-lease", json.dumps({"expires_at": 0}))
        # A refused claim is a terminal response. Delayed exact replay cannot grant it.
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": False}))
        self.assert_claim(OTHER)
        self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": True}))
        self.assertEqual(self.request(LINE, {"op": "release", "holder": OTHER}),
                         (200, {"ok": True}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": OTHER}),
                         (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "renew", "holder": OTHER}),
                         (200, {"ok": False}))

    def test_actual_bridge_to_single_writer_and_sms_projection(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        forbidden_store = "mesh:" + str(Path(self.temp.name) / "old-disabled.sock")
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": forbidden_store,
            "NOTIFY_PHONE_MESH_API_URL": self.base,
            "NOTIFY_PHONE_MESH_TOKEN_FILE": str(self.token_file),
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            self.assertIsNone(bridge.center, "remote bridge never opens a local or old mesh writer")
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "submitted"}), {"ok": True})
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "delivered"}), {"ok": True})
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "delivered"}), {"ok": True})
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "failed"}), {"ok": False})
            self.assertEqual(self.request(SMS, {"op": "pending"}, "wrong-token")[0], 401)
            self.assertEqual(self.request(SMS, {"op": "pending"}),
                             (200, {"ok": True, "reports": [{"id": RECEIPT, "event": "delivered"}]}))
            self.assertEqual(self.request(SMS, {"op": "projected", "id": RECEIPT, "event": "submitted"}),
                             (200, {"ok": False}))
            self.assertEqual(self.request(SMS, {"op": "projected", "id": RECEIPT, "event": "delivered"}),
                             (200, {"ok": True}))
            self.assertEqual(self.request(SMS, {"op": "projected", "id": RECEIPT, "event": "delivered"}),
                             (200, {"ok": True}))
            self.assertEqual(self.request(SMS, {"op": "pending"}), (200, {"ok": True, "reports": []}))
            row = self.center._connection.execute("SELECT event,projected FROM gsm2sip_mesh_receipts WHERE id=?", (RECEIPT,)).fetchone()
            self.assertEqual((row["event"], row["projected"]), ("delivered", 1))

    def test_actual_bridge_status_and_admitted_once_with_fake_native(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": "mesh:" + str(Path(self.temp.name) / "old-disabled.sock"),
            "NOTIFY_PHONE_MESH_API_URL": self.base,
            "NOTIFY_PHONE_MESH_TOKEN_FILE": str(self.token_file),
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            with patch.object(bridge, "pbx_status", return_value=(True, 0)), \
                 patch.object(bridge, "native_ready", return_value=True), \
                 patch.object(bridge, "phone_idle", return_value=True) as idle, \
                 patch.dict(bridge.dial.__globals__, {"_unix_request": lambda *_: b'{"ok":true,"call_id":"fake-only"}'}):
                self.assertTrue(bridge.status()["ready"])
                self.assertTrue(json.loads(bridge.dial(b'{"message":"synthetic"}'))["ok"])
                self.assertFalse(bridge.status()["ready"])
                idle.assert_called_once_with(require_local_peer=True)
                # Re-entering the local bridge cannot originate another fake
                # native action while the original generation is held.
                with patch.dict(bridge.dial.__globals__, {"_unix_request": lambda *_: self.fail("duplicate native action")}):
                    self.assertFalse(json.loads(bridge.dial(b'{"message":"synthetic"}'))["admitted"])

    def test_standalone_local_store_remains_supported(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": str(Path(self.temp.name) / "standalone.sqlite"),
            "NOTIFY_PHONE_MESH_API_URL": "",
            "NOTIFY_PHONE_MESH_TOKEN_FILE": "",
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            self.addCleanup(bridge.center._connection.close)
            self.assertTrue(bridge.sms_report({"id": RECEIPT, "event": "submitted"})["ok"])
            self.assertTrue(bridge.sms_report({"id": RECEIPT, "event": "delivered"})["ok"])
            self.assertFalse(bridge.sms_report({"id": RECEIPT, "event": "undelivered"})["ok"])
            self.assertEqual(bridge.store.line("status"), {"ok": True, "busy": False})
            with self.assertRaises(ValueError):
                bridge.sms_report({"id": RECEIPT, "event": "bogus"})

    def test_disabled_capability_and_local_preflight(self):
        from notification_center.phone_mesh_api import configured_bridge, api_base
        self.assertEqual(configured_bridge("", "", set()), {})
        with self.assertRaises(RuntimeError):
            configured_bridge(str(self.token_file), HOST, {"fixture-bridge-a"})
        with self.assertRaises(RuntimeError):
            configured_bridge(str(self.token_file), "", set())
        with self.assertRaises(ValueError):
            api_base("http://192.0.2.1:8080")
        with self.assertRaises(ValueError):
            api_base("https://fake.invalid/internal?token=bad")
        with patch.dict(os.environ, {"NOTIFY_PHONE_MESH_TOKEN_FILE": "", "NOTIFY_PHONE_MESH_HOST": ""}):
            handler = build_handler(self.center, "fixture-health", "fixture-mcp")
        with ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                request = Request(f"http://127.0.0.1:{server.server_port}" + LINE,
                                  data=b'{"op":"status"}', method="POST",
                                  headers={"Authorization": "Bearer fixture-bridge-a", "Content-Type": "application/json"})
                with self.assertRaises(HTTPError) as error:
                    self.opener.open(request, timeout=3)
                self.assertEqual(error.exception.code, 404)
            finally:
                server.shutdown()
                thread.join()

    def test_pure_decisions_fail_closed(self):
        from notification_center.phone_mesh_api import sms_transition, operator_busy
        for previous, incoming, expected in (
            (None, "submitted", (True, True)),
            ("submitted", "submitted", (True, False)),
            ("submitted", "failed", (True, True)),
            ("failed", "failed", (True, False)),
            ("failed", "delivered", (False, False)),
            ("delivered", "submitted", (False, False)),
        ):
            self.assertEqual(sms_transition(previous, incoming), expected)
        for raw, expected in ((None, False), ('{"expires_at":1}', False),
                              ('{"expires_at":5}', True), ('{}', True), ('bad', True),
                              ('{"expires_at":true}', True), ('{"expires_at":NaN}', True)):
            self.assertEqual(operator_busy(raw, 3), expected)

    def test_expired_holder_cannot_renew_or_reacquire(self):
        self.assert_claim(HOLDER)
        with self.center._lock, self.center._connection:
            self.center._connection.execute("UPDATE runtime_leases SET expires_at=0 WHERE name='phone-line'")
        self.assertEqual(self.request(LINE, {"op": "renew", "holder": HOLDER}), (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": False}))
        self.assert_claim(OTHER)
        self.assertEqual(self.request(LINE, {"op": "release", "holder": HOLDER}), (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": True}))

    def test_lost_actual_http_receipt_never_reenters_native_or_reopens_store(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": "mesh:" + str(Path(self.temp.name) / "old-disabled.sock"),
            "NOTIFY_PHONE_MESH_API_URL": self.base,
            "NOTIFY_PHONE_MESH_TOKEN_FILE": str(self.token_file),
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            original_open = bridge.store.opener.open

            def lose_after_effect(request, **kwargs):
                with original_open(request, **kwargs) as response:
                    self.assertEqual(response.status, 200)
                    self.assertTrue(json.load(response)["ok"])
                raise OSError("synthetic response lost after authoritative commit")

            # The exact receipt can be resubmitted without changing its
            # terminal payload or resetting a projection after a lost reply.
            with patch.object(bridge.store.opener, "open", side_effect=lose_after_effect):
                with self.assertRaises(OSError):
                    bridge.sms_report({"id": RECEIPT, "event": "delivered"})
            self.assertEqual(self.request(SMS, {"op": "projected", "id": RECEIPT, "event": "delivered"}),
                             (200, {"ok": True}))
            self.assertTrue(bridge.sms_report({"id": RECEIPT, "event": "delivered"})["ok"])
            self.assertEqual(self.request(SMS, {"op": "pending"}), (200, {"ok": True, "reports": []}))
            # No real/native call: after an accepted claim with a lost result
            # the bridge fails before invoking the provider and never retries.
            with patch.object(bridge.store.opener, "open", side_effect=lose_after_effect) as attempts, \
                 patch.dict(bridge.dial.__globals__, {"_unix_request": lambda *_: self.fail("native call forbidden")}):
                with self.assertRaises(OSError):
                    bridge.dial(b'{"message":"synthetic"}')
                self.assertEqual(attempts.call_count, 1)
            self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": True}))
            self.assertIsNone(bridge.center)

    def test_unavailable_claim_never_enters_native_phone(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": "mesh:" + str(Path(self.temp.name) / "old-disabled.sock"),
            "NOTIFY_PHONE_MESH_API_URL": self.base,
            "NOTIFY_PHONE_MESH_TOKEN_FILE": str(self.wrong_file),
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            with patch.dict(bridge.dial.__globals__, {"_unix_request": lambda *_: self.fail("native call forbidden")}):
                with self.assertRaises((OSError, sqlite3.Error)):
                    bridge.dial(b'{"message":"synthetic"}')


if __name__ == "__main__":
    unittest.main()
