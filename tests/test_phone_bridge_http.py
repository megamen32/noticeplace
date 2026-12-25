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
from http.server import ThreadingHTTPServer

from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler

LINE = "/v1/internal/phone-line"
SMS = "/v1/internal/phone-sms-receipts"
HOST = "roomhacker-server-100"
PEER = "server-44"
HOLDER = HOST + ":00000000-0000-4000-8000-000000000001"
OTHER = PEER + ":00000000-0000-4000-8000-000000000002"
RECEIPT = "00000000-0000-4000-8000-000000000003"


class PhoneBridgeHttpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.center = NotificationCenter(Path(self.temp.name) / "canonical.sqlite", {
            "fixture-producer": {"project": "fixture", "max_severity": "notice"}
        })
        self.addCleanup(self.center._connection.close)
        self.env = patch.dict(os.environ, {
            "NOTIFY_PHONE_MESH_TOKENS_JSON": json.dumps({HOST: "fixture-bridge-a", PEER: "fixture-bridge-b"}),
            "NOTIFY_PHONE_MESH_API_URL": "",
            "NOTIFY_PHONE_MESH_TOKEN": "",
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

    def test_strict_scope_and_fenced_leases(self):
        for token in ("fixture-producer", "fixture-health", "fixture-mcp", "unknown"):
            self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}, token)[0], 401)
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": OTHER})[0], 400)
        self.assertEqual(self.request(LINE, {"op": "status", "name": "other-lease"})[0], 400)
        self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": False}))
        self.center.set_runtime_setting("s21-operator-lease", json.dumps({"expires_at": time.time() + 100}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": False}))
        self.center.set_runtime_setting("s21-operator-lease", json.dumps({"expires_at": 0}))
        # A refused claim is a terminal response. Delayed exact replay cannot grant it.
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": OTHER}, "fixture-bridge-b"),
                         (200, {"ok": True}))
        self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": True}))
        self.assertEqual(self.request(LINE, {"op": "release", "holder": OTHER}, "fixture-bridge-b"),
                         (200, {"ok": True}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": OTHER}, "fixture-bridge-b"),
                         (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "renew", "holder": OTHER}, "fixture-bridge-b"),
                         (200, {"ok": False}))

    def test_actual_bridge_to_single_writer_and_sms_projection(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        forbidden_store = "mesh:" + str(Path(self.temp.name) / "old-disabled.sock")
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": forbidden_store,
            "NOTIFY_PHONE_MESH_API_URL": self.base,
            "NOTIFY_PHONE_MESH_TOKEN": "fixture-bridge-a",
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            self.assertIsNone(bridge.center, "remote bridge never opens a local or old mesh writer")
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "submitted"}), {"ok": True})
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "delivered"}), {"ok": True})
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "delivered"}), {"ok": True})
            self.assertEqual(bridge.sms_report({"id": RECEIPT, "event": "failed"}), {"ok": False})
            self.assertEqual(self.request(SMS, {"op": "pending"}, "fixture-bridge-b")[0], 401)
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

    def test_expired_holder_cannot_renew_or_reacquire(self):
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": True}))
        with self.center._lock, self.center._connection:
            self.center._connection.execute("UPDATE runtime_leases SET expires_at=0 WHERE name='phone-line'")
        self.assertEqual(self.request(LINE, {"op": "renew", "holder": HOLDER}), (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": HOLDER}), (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "claim", "holder": OTHER}, "fixture-bridge-b"),
                         (200, {"ok": True}))
        self.assertEqual(self.request(LINE, {"op": "release", "holder": HOLDER}), (200, {"ok": False}))
        self.assertEqual(self.request(LINE, {"op": "status"}), (200, {"ok": True, "busy": True}))

    def test_unavailable_claim_never_enters_native_phone(self):
        bridge_class = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        with patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": "mesh:" + str(Path(self.temp.name) / "old-disabled.sock"),
            "NOTIFY_PHONE_MESH_API_URL": self.base,
            "NOTIFY_PHONE_MESH_TOKEN": "wrong-token",
        }), patch("socket.gethostname", return_value=HOST):
            bridge = bridge_class()
            with patch.dict(bridge.dial.__globals__, {"_unix_request": lambda *_: self.fail("native call forbidden")}):
                with self.assertRaises((OSError, sqlite3.Error)):
                    bridge.dial(b'{"message":"synthetic"}')


if __name__ == "__main__":
    unittest.main()
