"""Black-box API-only admission must never start delivery workers."""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

ROOT = Path(os.environ.get("NOTICEPLACE_TEST_ROOT", Path(__file__).resolve().parents[1])).resolve()


class ApiOnlyHandoff(unittest.TestCase):
    def test_unknown_role_fails_closed(self):
        env = {"PATH": os.environ["PATH"], "NOTIFY_CENTER_ROLE": "typo"}
        result = subprocess.run([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT,
                                env=env, capture_output=True, text=True, timeout=5)
        self.assertNotEqual(0, result.returncode)
        self.assertIn("NOTIFY_CENTER_ROLE must be combined or api", result.stderr)

    def test_intake_continues_while_ambiguous_send_drains(self):
        entered = threading.Event()
        release = threading.Event()
        deliveries = []

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                deliveries.append(self.headers.get("Idempotency-Key"))
                entered.set()
                release.wait(15)
                body = b'{"ok":false}'
                self.send_response(503)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        thread = threading.Thread(target=sink.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(sink.server_close)
        self.addCleanup(sink.shutdown)
        self.addCleanup(release.set)
        with tempfile.TemporaryDirectory() as directory:
            from notification_center.core import NotificationCenter

            database = str(Path(directory) / "state.sqlite")
            center = NotificationCenter(database, {"fixture": {"project": "synthetic", "max_severity": "emergency"}}, default_quiet_hours=[])
            token = center.create_consumer(project="synthetic", name="sink", max_severity="emergency", policy=[{
                "id": "sink", "platform": "whatsapp", "action": "message", "target": {"chat_id": "synthetic"},
                "retry_interval_seconds": 120, "max_repeats": 2,
            }])["intake_token"]
            center._connection.close()
            env = {"PATH": os.environ["PATH"], "HOME": directory, "PYTHONPATH": str(ROOT),
                   "NOTIFY_CENTER_DB": database, "NOTIFY_CENTER_HOST": "127.0.0.1",
                   "NOTIFY_CENTER_CALL_WORKERS": "0", "NOTIFY_CENTER_AGENT_WORKERS": "0",
                   "NOTIFY_CENTER_HEALTH_TOKEN": "health", "NOTIFY_MCP_TOKEN": "mcp",
                   "NOTIFY_CENTER_TOKENS_JSON": json.dumps({"fixture": {"project": "synthetic", "max_severity": "emergency"}}),
                   "NOTIFY_MESSAGE_WEBHOOKS_JSON": json.dumps({"whatsapp.message": {"url": f"http://127.0.0.1:{sink.server_port}/", "token": "synthetic"}})}
            processes = []

            def start(message_workers):
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT,
                                           env={**env, "NOTIFY_CENTER_PORT": str(port), "NOTIFY_CENTER_MESSAGE_WORKERS": str(message_workers)},
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(process)
                deadline = time.monotonic() + 8
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            return process, port
                    except OSError:
                        if time.monotonic() > deadline or process.poll() is not None:
                            self.fail("isolated process failed to start")
                        time.sleep(.05)

            try:
                api, port = start(0)
                worker, _ = start(1)
                event = {"schema": "notify.event.v1", "project": "synthetic", "recipient": "synthetic", "kind": "notification", "severity": "emergency", "title": "synthetic", "body": "synthetic", "dedup_key": "drain"}

                def emit():
                    request = Request(f"http://127.0.0.1:{port}/v1/events", data=json.dumps(event).encode(),
                                      headers={"Content-Type": "application/json", "Authorization": "Bearer " + token,
                                               "Idempotency-Key": "drain"})
                    with urlopen(request, timeout=3) as response:
                        self.assertEqual(202, response.status)
                        return json.load(response)["incident_id"]

                incident = emit()
                self.assertTrue(entered.wait(10), "synthetic sink was not reached")
                worker.terminate()
                for _ in range(5):
                    self.assertIsNone(worker.poll(), "worker exited before in-flight send drained")
                    self.assertEqual(incident, emit())
                    time.sleep(.1)
                release.set()
                self.assertEqual(0, worker.wait(timeout=10))
                with sqlite3.connect(database) as db:
                    status = db.execute("SELECT status FROM deliveries WHERE channel='whatsapp.message'").fetchone()[0]
                self.assertEqual("reconciliation_pending", status)
                replacement, _ = start(1)
                self.assertEqual(incident, emit())
                time.sleep(3)
                self.assertIsNone(replacement.poll())
                self.assertEqual(1, len(deliveries), "ambiguous send replayed during handoff")
                self.assertIsNone(api.poll())
            finally:
                release.set()
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                for process in processes:
                    process.wait(timeout=15)

    def test_api_only_accepts_without_delivering(self):
        deliveries = []

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                deliveries.append(True)
                self.send_response(200)
                self.end_headers()

            def log_message(self, *_args):
                pass

        sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        thread = threading.Thread(target=sink.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(sink.server_close)
        self.addCleanup(sink.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            from notification_center.core import NotificationCenter

            database = str(Path(directory) / "state.sqlite")
            center = NotificationCenter(database, {"fixture": {"project": "synthetic", "max_severity": "emergency"}}, default_quiet_hours=[])
            token = center.create_consumer(project="synthetic", name="sink", max_severity="emergency", policy=[{
                "id": "sink", "platform": "whatsapp", "action": "message", "target": {"chat_id": "synthetic"},
                "retry_interval_seconds": 120, "max_repeats": 2,
            }])["intake_token"]
            center._connection.close()
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = {"PATH": os.environ["PATH"], "HOME": directory, "PYTHONPATH": str(ROOT),
                   "NOTIFY_CENTER_DB": database, "NOTIFY_CENTER_HOST": "127.0.0.1", "NOTIFY_CENTER_PORT": str(port),
                   "NOTIFY_CENTER_ROLE": "api", "NOTIFY_CENTER_CALL_WORKERS": "0", "NOTIFY_CENTER_AGENT_WORKERS": "0",
                   "NOTIFY_CENTER_HEALTH_TOKEN": "health", "NOTIFY_MCP_TOKEN": "mcp",
                   "NOTIFY_CENTER_TOKENS_JSON": json.dumps({"fixture": {"project": "synthetic", "max_severity": "emergency"}}),
                   "NOTIFY_MESSAGE_WEBHOOKS_JSON": json.dumps({"whatsapp.message": {"url": f"http://127.0.0.1:{sink.server_port}/", "token": "synthetic"}})}
            process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            try:
                deadline = time.monotonic() + 8
                while True:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            break
                    except OSError:
                        if time.monotonic() > deadline or process.poll() is not None:
                            self.fail("isolated API failed to start")
                        time.sleep(.05)
                event = {"schema": "notify.event.v1", "project": "synthetic", "recipient": "synthetic", "kind": "notification", "severity": "emergency", "title": "synthetic", "body": "synthetic", "dedup_key": "handoff"}
                request = Request(f"http://127.0.0.1:{port}/v1/events", data=json.dumps(event).encode(),
                                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token,
                                           "Idempotency-Key": "handoff"})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(202, response.status)
                deadline = time.monotonic() + 4
                while not deliveries and time.monotonic() < deadline:
                    time.sleep(.05)
                self.assertEqual([], deliveries, "API-only process unexpectedly sent a delivery")
            finally:
                process.terminate()
                process.wait(timeout=10)
