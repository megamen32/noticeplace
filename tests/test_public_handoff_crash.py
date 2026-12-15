"""A crashed sender must not replay an unknown in-flight webhook."""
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

ROOT = Path(__file__).resolve().parents[1]


class CrashHandoff(unittest.TestCase):
    def test_inflight_crash_does_not_repeat_send(self):
        entered = threading.Event()
        release = threading.Event()
        deliveries = []

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                deliveries.append(self.headers.get("Idempotency-Key"))
                entered.set()
                release.wait(15)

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

            def start(role):
                with socket.socket() as sock:
                    sock.bind(("127.0.0.1", 0))
                    port = sock.getsockname()[1]
                process = subprocess.Popen([sys.executable, str(ROOT / "bin/notify-center")], cwd=ROOT,
                                           env={**env, "NOTIFY_CENTER_PORT": str(port), "NOTIFY_CENTER_ROLE": role},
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
                api, port = start("api")
                worker, _ = start("combined")
                event = {"schema": "notify.event.v1", "project": "synthetic", "recipient": "synthetic", "kind": "notification", "severity": "emergency", "title": "synthetic", "body": "synthetic", "dedup_key": "crash"}
                request = Request(f"http://127.0.0.1:{port}/v1/events", data=json.dumps(event).encode(),
                                  headers={"Content-Type": "application/json", "Authorization": "Bearer " + token,
                                           "Idempotency-Key": "crash"})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(202, response.status)
                self.assertTrue(entered.wait(10), "synthetic sink was not reached")
                worker.kill()
                self.assertNotEqual(0, worker.wait(timeout=5))
                with sqlite3.connect(database) as db:
                    self.assertEqual("sending", db.execute("SELECT status FROM deliveries WHERE channel='whatsapp.message'").fetchone()[0])
                    db.execute("UPDATE deliveries SET claimed_at=?,updated_at=? WHERE channel='whatsapp.message'", (time.time() - 180, time.time() - 180))
                replacement, _ = start("combined")
                time.sleep(6)
                self.assertIsNone(replacement.poll())
                self.assertIsNone(api.poll())
                self.assertEqual(1, len(deliveries), "unknown in-flight send was replayed after crash")
            finally:
                release.set()
                for process in processes:
                    if process.poll() is None:
                        process.terminate()
                for process in processes:
                    process.wait(timeout=15)
