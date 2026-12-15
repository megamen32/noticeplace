"""Synthetic selected-account delivery through the public intake boundary."""
import json
import os
import socket
import sqlite3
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


class PublicUserIOOutage(unittest.TestCase):
    def test_outage_before_prepare_recovers_without_duplicate_send(self):
        self.run_outage(False)

    def test_lost_send_reply_is_reconciled_without_resubmission(self):
        self.run_outage(True)

    def run_outage(self, check_reconciliation):
        calls = []
        available = threading.Event()
        lose_send_reply = threading.Event()
        reconciliations = []

        class UserIO(BaseHTTPRequestHandler):
            def do_POST(self):
                request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                name = request["params"]["name"]
                args = request["params"]["arguments"]
                calls.append((name, args))
                if not available.is_set():
                    self.send_response(503)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if name == "userio.messages.prepare":
                    data = {"ok": True, "body": args["text"], "draft_id": "synthetic-draft", "conversation_id": "synthetic-room"}
                elif name == "userio.messages.send":
                    if lose_send_reply.is_set():
                        lose_send_reply.clear()
                        self.connection.shutdown(socket.SHUT_RDWR)
                        self.connection.close()
                        return
                    data = {"ok": True, "delivery_confirmed": True, "receipt": "matrix:$synthetic"}
                elif name == "userio.draft.reconcile_delivery":
                    reconciliations.append(args["draft_id"])
                    data = {"ok": True, "resolution": "unknown" if len(reconciliations) == 1 else "delivered", "receipt": "matrix:$synthetic"}
                else:
                    self.send_error(400)
                    return
                body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": {"structuredContent": data}}).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_args):
                pass

        sink = ThreadingHTTPServer(("127.0.0.1", 0), UserIO)
        thread = threading.Thread(target=sink.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(sink.server_close)
        self.addCleanup(sink.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            from notification_center.core import NotificationCenter
            db = str(Path(directory) / "state.sqlite")
            center = NotificationCenter(db, {"fixture": {"project": "synthetic", "max_severity": "emergency"}}, default_quiet_hours=[])
            token = center.create_consumer(project="synthetic", name="synthetic", max_severity="emergency", policy=[{
                "id": "sink", "platform": "matrix", "action": "message",
                "target": {"room_id": "synthetic-room", "account_ref": "synthetic-account"},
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
                   "MATRIX_MESSAGE_USERIO_URL": f"http://127.0.0.1:{sink.server_port}/", "MATRIX_MESSAGE_USERIO_TOKEN": "synthetic"}
            process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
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
                request = Request(f"http://127.0.0.1:{port}/v1/events", data=json.dumps(event).encode(),
                                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token, "Idempotency-Key": "synthetic-once"})
                with urlopen(request, timeout=2) as response:
                    incident = json.load(response)["incident_id"]
                deadline = time.monotonic() + 5
                while not calls and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(["userio.messages.prepare"], [name for name, _ in calls])
                available.set()
                deadline = time.monotonic() + 20
                while len(calls) < 3 and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(["userio.messages.prepare", "userio.messages.prepare", "userio.messages.send"], [name for name, _ in calls])
                self.assertEqual(calls[0][1]["request_id"], calls[1][1]["request_id"])
                with urlopen(request, timeout=2) as response:
                    self.assertEqual(incident, json.load(response)["incident_id"])
                time.sleep(2)
                self.assertEqual(3, len(calls))
                if not check_reconciliation:
                    return
                lose_send_reply.set()
                event["dedup_key"] = "lost-reply"
                request = Request(f"http://127.0.0.1:{port}/v1/events", data=json.dumps(event).encode(),
                                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token, "Idempotency-Key": "lost-reply"})
                with urlopen(request, timeout=2) as response:
                    second = json.load(response)["incident_id"]
                deadline = time.monotonic() + 10
                while not any(name == "userio.draft.reconcile_delivery" for name, _ in calls) and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(2, sum(name == "userio.messages.send" for name, _ in calls))
                self.assertTrue(any(name == "userio.draft.reconcile_delivery" for name, _ in calls))
                process.terminate()
                process.wait(timeout=10)
                process.stderr.close()
                process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                deadline = time.monotonic() + 15
                with sqlite3.connect(db) as connection:
                    while time.monotonic() < deadline:
                        status = connection.execute("SELECT status FROM deliveries WHERE incident_id = ? AND repeat_number = 1", (second,)).fetchone()
                        if status and status[0] == "sent":
                            break
                        time.sleep(.1)
                    self.assertEqual(("sent",), status, "readback must settle the original delivery")
                self.assertEqual(["synthetic-draft", "synthetic-draft"], reconciliations)
                with urlopen(request, timeout=2) as response:
                    self.assertEqual(second, json.load(response)["incident_id"])
                time.sleep(2)
                self.assertEqual(2, sum(name == "userio.messages.send" for name, _ in calls))
            finally:
                process.terminate()
                process.wait(timeout=10)
                process.stderr.close()
