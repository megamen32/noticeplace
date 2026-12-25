"""Synthetic follow-up to PR36: transport, lease age and legacy spool compatibility."""
import json
import os
from pathlib import Path
import runpy
import threading
import unittest
from unittest.mock import patch
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import test_phone_bridge_http as baseline
from test_phone_bridge_http import HOST, HOLDER, OTHER, RECEIPT, LINE, SMS


class PhoneBridgeReview(unittest.TestCase):
    setUp = baseline.PhoneBridgeHttpTests.setUp
    stop = baseline.PhoneBridgeHttpTests.stop
    request = baseline.PhoneBridgeHttpTests.request
    def bridge(self, url=None):
        cls = runpy.run_path(str(Path(__file__).resolve().parents[1] / "bin/notify-phone-mesh"))["PhoneControl"]
        env = patch.dict(os.environ, {
            "NOTIFY_CENTER_DB": "mesh:" + str(Path(self.temp.name) / "old-disabled.sock"),
            "NOTIFY_PHONE_MESH_API_URL": url or self.base,
            "NOTIFY_PHONE_MESH_TOKEN_FILE": str(self.token_file),
        })
        env.start()
        self.addCleanup(env.stop)
        host = patch("socket.gethostname", return_value=HOST)
        host.start()
        self.addCleanup(host.stop)
        return cls()

    def test_truncated_chunk_renew_survives_and_keeps_holder(self):
        seen = []
        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                n = int(self.headers["Content-Length"])
                seen.append(json.loads(self.rfile.read(n)))
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.end_headers()
                # Deliberately incomplete chunk before connection close.
                self.wfile.write(b'20\r\n{"ok":true')
                self.close_connection = True
            def log_message(self, *_args):
                pass
        with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                bridge = self.bridge(f"http://127.0.0.1:{server.server_port}")
                bridge.holder = HOLDER
                bridge.preparing = True
                # A bounded two-iteration fake scheduler: no physical probes.
                with patch.object(bridge, "replay_sms_reports"), patch.object(bridge, "project_sms_reports"), \
                     patch.object(bridge, "pbx_status", return_value=(True, 1)), \
                     patch("time.sleep", side_effect=[None, None, StopIteration]):
                    with self.assertRaises(StopIteration):
                        bridge.renew()
                self.assertEqual(seen, [{"op": "renew", "holder": HOLDER}] * 2)
                self.assertEqual(bridge.holder, HOLDER)
            finally:
                server.shutdown()
                thread.join()

    def stale_case(self, pause_after_parse):
        bridge = self.bridge()
        authority = [1000.0]
        bridge_time = [500.0]
        native_calls = []
        def fake_native(*args):
            native_calls.append(args)
            return b'{"ok":true,"call_id":"fake-only"}'
        def advance():
            authority[0] += 121
            bridge_time[0] += 121
            status, result = self.request(LINE, {"op": "claim", "holder": OTHER})
            self.assertEqual(status, 200)
            self.assertTrue(result["ok"])
        original_open = bridge.store.opener.open
        def delayed_open(request, **kwargs):
            response = original_open(request, **kwargs)
            # HTTP headers arrived, therefore the original claim committed.
            if not pause_after_parse:
                advance()
            return response
        class PausingLock:
            def __enter__(self):
                return self
            def __exit__(self, *_):
                if bridge.preparing and not getattr(self, "paused", False):
                    self.paused = True
                    advance()
        if pause_after_parse:
            bridge.lock = PausingLock()
        with patch("notification_center.phone_mesh_api.time.time", side_effect=lambda: authority[0]), \
             patch.object(bridge.store.opener, "open", side_effect=delayed_open), \
             patch.dict(bridge.dial.__globals__, {
                 "_unix_request": fake_native, "lease_clock": lambda: bridge_time[0]
             }):
            result = json.loads(bridge.dial(b'{"message":"synthetic"}'))
        self.assertFalse(result.get("admitted", result["ok"]))
        self.assertEqual(native_calls, [])
        self.assertIsNone(bridge.holder)

    def test_positive_claim_arrives_after_expiry_and_replacement(self):
        self.stale_case(False)

    def test_positive_claim_parsed_then_bridge_paused_past_expiry(self):
        self.stale_case(True)

    def test_legacy_spool_extra_metadata_does_not_starve_following_record(self):
        bridge = self.bridge()
        spool = Path(self.temp.name) / "synthetic-spool"
        spool.mkdir()
        second = "00000000-0000-4000-8000-000000000009"
        (spool / "a.json").write_text(json.dumps({"id": RECEIPT, "event": "delivered", "legacy": {"unused": True}}))
        (spool / "b.json").write_text(json.dumps({"id": second, "event": "submitted"}))
        # Redirect the hard-coded spool path only to our disposable fixture.
        with patch.dict(bridge.replay_sms_reports.__globals__, {"Path": lambda _: spool}):
            bridge.replay_sms_reports()
        self.assertEqual(list(spool.iterdir()), [])
        status, result = self.request(SMS, {"op": "pending"})
        self.assertEqual(status, 200)
        self.assertEqual({(x["id"], x["event"]) for x in result["reports"]},
                         {(RECEIPT, "delivered"), (second, "submitted")})
        # The API itself remains exact-field only.
        self.assertEqual(self.request(SMS, {"op": "report", "id": RECEIPT, "event": "delivered", "legacy": True})[0], 400)

    def test_pure_claim_receipt_validation(self):
        from notification_center.phone_mesh_api import claim_deadline, claim_fresh
        valid = {"ok": True, "holder": HOLDER, "remaining_seconds": 120}
        self.assertEqual(claim_deadline(valid, HOLDER, 10), 130)
        for receipt in (None, [], {"ok": True}, {**valid, "holder": OTHER},
                        {**valid, "ok": 1}, {**valid, "remaining_seconds": True},
                        {**valid, "remaining_seconds": float("nan")},
                        {**valid, "remaining_seconds": float("inf")},
                        {**valid, "remaining_seconds": 121}, {**valid, "remaining_seconds": 0}):
            self.assertIsNone(claim_deadline(receipt, HOLDER, 10))
        for now, expected in ((128, True), (129, False), (130, False),
                              (131, False), (float("nan"), False)):
            self.assertIs(claim_fresh(130, now), expected)

    def test_resolved_token_file_modes(self):
        from notification_center.phone_mesh_api import read_token_file
        # A projected secret symlink is supported, but mode checks apply to the resolved file.
        alias = Path(self.temp.name) / "projection"
        alias.symlink_to(self.token_file.name)
        self.assertTrue(read_token_file(str(alias)))
        self.token_file.chmod(0o644)
        with self.assertRaises(ValueError):
            read_token_file(str(alias))
        self.token_file.chmod(0o620)
        with self.assertRaises(ValueError):
            read_token_file(str(alias))
