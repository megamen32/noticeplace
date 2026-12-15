"""Public intake and real loopback webhook recovery, with isolated state."""
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


class PublicWebhookRecovery(unittest.TestCase):
    def test_explicit_nonadmission_retries_but_unknown_does_not(self):
        requests = []
        outcomes = [b'{"ok":false,"admitted":false}', b'{"ok":true,"receipt_id":"receipt"}']

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                requests.append((body["delivery_key"], self.headers["Idempotency-Key"]))
                response = outcomes.pop(0) if outcomes else b'{"ok":true,"receipt_id":"extra"}'
                self.send_response(503 if b'"ok":false' in response else 200)
                self.send_header("Content-Length", str(len(response)))
                self.end_headers()
                self.wfile.write(response)

            def log_message(self, *_args):
                pass

        sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        thread = threading.Thread(target=sink.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(sink.server_close)
        self.addCleanup(sink.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            # Provision only isolated fixture state; the tested path is HTTP to
            # the real executable and onward to the real loopback consumer.
            from notification_center.core import NotificationCenter
            db = str(Path(directory) / "state.sqlite")
            center = NotificationCenter(db, {"fixture": {"project": "synthetic", "max_severity": "emergency"}}, default_quiet_hours=[])
            token = center.create_consumer(project="synthetic", name="sink", max_severity="emergency", policy=[{
                "id": "sink", "platform": "whatsapp", "action": "message", "target": {"chat_id": "synthetic"},
                "retry_interval_seconds": 120, "max_repeats": 2,
            }])["intake_token"]
            center._connection.close()
            sock = socket.socket()
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            sock.close()
            env = {"PATH": os.environ["PATH"], "HOME": directory, "PYTHONPATH": str(ROOT),
                   "NOTIFY_CENTER_DB": db, "NOTIFY_CENTER_HOST": "127.0.0.1", "NOTIFY_CENTER_PORT": str(port),
                   "NOTIFY_CENTER_HEALTH_TOKEN": "health", "NOTIFY_MCP_TOKEN": "mcp",
                   "NOTIFY_CENTER_TOKENS_JSON": json.dumps({"fixture": {"project": "synthetic", "max_severity": "emergency"}}),
                   "NOTIFY_CENTER_CALL_WORKERS": "0", "NOTIFY_CENTER_AGENT_WORKERS": "0",
                   "NOTIFY_MESSAGE_WEBHOOKS_JSON": json.dumps({"whatsapp.message": {"url": f"http://127.0.0.1:{sink.server_port}/", "token": "synthetic"}})}
            process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            break
                    except OSError:
                        if time.monotonic() > deadline or process.poll() is not None:
                            self.fail("isolated API did not start")
                        time.sleep(.05)
                event = {"schema": "notify.event.v1", "project": "synthetic", "recipient": "synthetic", "kind": "notification", "severity": "emergency", "title": "synthetic", "body": "synthetic", "dedup_key": "synthetic"}
                def emit(key="synthetic-once"):
                    request = Request(f"http://127.0.0.1:{port}/v1/events", data=json.dumps(event).encode(),
                                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + token,
                                               "Idempotency-Key": key})
                    with urlopen(request, timeout=2) as response:
                        return json.load(response)["incident_id"]
                incident = emit()
                deadline = time.monotonic() + 20
                while len(requests) < 2 and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(2, len(requests), "explicit non-admission should be retried")
                self.assertEqual(requests[0], requests[1], "retry must retain both idempotency keys")
                self.assertEqual(incident, emit())
                time.sleep(2)
                self.assertEqual(2, len(requests), "producer retry must not deliver again")
                process.terminate()
                process.wait(timeout=10)
                process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                deadline = time.monotonic() + 5
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            break
                    except OSError:
                        if time.monotonic() > deadline or process.poll() is not None:
                            self.fail("isolated API did not restart")
                        time.sleep(.05)
                self.assertEqual(incident, emit())
                time.sleep(2)
                self.assertEqual(2, len(requests), "restart must not replay the successful delivery")
                # A bare 503 is ambiguous: it must not trigger another POST.
                outcomes[:] = [b'{"ok":false}']
                event["dedup_key"] = "ambiguous"
                emit("ambiguous-once")
                deadline = time.monotonic() + 5
                while len(requests) < 3 and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(3, len(requests))
                time.sleep(12)
                self.assertEqual(3, len(requests), "ambiguous 503 must not be replayed")
            finally:
                process.terminate()
                process.wait(timeout=10)
