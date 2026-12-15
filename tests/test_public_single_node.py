"""One isolated node: cold start, operator setup, intake, delivery and restart."""
import html
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class SingleNode(unittest.TestCase):
    def test_cold_start_delivery_restart_without_peers(self):
        received = []

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                received.append(body["delivery_key"])
                reply = b'{"ok":true,"receipt_id":"synthetic"}'
                self.send_response(200)
                self.send_header("Content-Length", str(len(reply)))
                self.end_headers()
                self.wfile.write(reply)

            def log_message(self, *_args):
                pass

        sink = ThreadingHTTPServer(("127.0.0.1", 0), Sink)
        thread = threading.Thread(target=sink.serve_forever)
        thread.start()
        self.addCleanup(thread.join)
        self.addCleanup(sink.server_close)
        self.addCleanup(sink.shutdown)
        with tempfile.TemporaryDirectory() as directory:
            db = str(Path(directory) / "state.sqlite")
            primary = Path(directory) / "primary.env"
            primary.write_text('NOTIFY_CENTER_DB=' + db + '\nNOTIFY_CENTER_TOKENS_JSON=\'{"fixture":{"project":"synthetic","max_severity":"emergency"}}\'\n')
            (Path(directory) / "routes.env").write_text("")
            api_port, admin_port = free_port(), free_port()
            env = {"PATH": os.environ["PATH"], "HOME": directory, "PYTHONPATH": str(ROOT),
                   "NOTIFY_CENTER_DB": db, "NOTIFY_CENTER_HOST": "127.0.0.1", "NOTIFY_CENTER_PORT": str(api_port),
                   "NOTIFY_CENTER_HEALTH_TOKEN": "synthetic-health", "NOTIFY_MCP_TOKEN": "synthetic-mcp",
                   "NOTIFY_CENTER_TOKENS_JSON": '{"fixture":{"project":"synthetic","max_severity":"emergency"}}',
                   "NOTIFY_CENTER_CALL_WORKERS": "0", "NOTIFY_CENTER_AGENT_WORKERS": "0",
                   "NOTIFY_MESSAGE_WEBHOOKS_JSON": json.dumps({"whatsapp.message": {"url": f"http://127.0.0.1:{sink.server_port}/", "token": "synthetic"}}),
                   "NOTIFY_ADMIN_HOST": "127.0.0.1", "NOTIFY_ADMIN_PORT": str(admin_port),
                   "NOTIFY_ADMIN_CSRF_SECRET": "synthetic", "NOTIFY_ADMIN_PRIMARY_ENV": str(primary),
                   "NOTIFY_ADMIN_ROUTES_ENV": str(Path(directory) / "routes.env"),
                   "NOTIFY_ADMIN_STATE_DIR": str(Path(directory) / "admin"),
                   "NOTIFY_ADMIN_HEALTH_CONFIG": str(Path(directory) / "health.json")}
            processes = []

            def start(binary, port):
                process = subprocess.Popen([sys.executable, str(ROOT / "bin" / binary)], cwd=directory, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                processes.append(process)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=.2):
                            return process
                    except OSError:
                        if process.poll() is not None:
                            self.fail(f"{binary} exited: {process.stderr.read(2000).decode()}")
                        time.sleep(.05)
                self.fail(f"{binary} did not listen")

            def stop(process):
                process.terminate()
                process.wait(timeout=10)
                if sys.exc_info()[0] is not None:
                    print(process.stderr.read(3000).decode(), file=sys.stderr)
                process.stderr.close()
                processes.remove(process)

            try:
                self.assertFalse(Path(db).exists())
                api = start("notify-center", api_port)
                self.assertTrue(Path(db).exists(), "the first start creates its own durable store")
                admin = start("notify-center-admin", admin_port)
                request = Request(f"http://127.0.0.1:{admin_port}/admin/", headers={"X-Notify-Admin": "1"})
                with urlopen(request, timeout=5) as response:
                    page = response.read().decode()
                csrf = html.unescape(re.search(r'name="csrf" value="([^"]+)"', page).group(1))
                policy = [{"id": "sink", "platform": "whatsapp", "action": "message", "target": {"chat_id": "synthetic"}, "retry_interval_seconds": 120, "max_repeats": 1}]
                form = urllib.parse.urlencode({"csrf": csrf, "project": "synthetic", "name": "synthetic", "max_severity": "emergency", "policy_json": json.dumps(policy)}).encode()
                request = Request(f"http://127.0.0.1:{admin_port}/admin/consumers", data=form, headers={"X-Notify-Admin": "1"})
                with urlopen(request, timeout=5) as response:
                    page = response.read().decode()
                token = html.unescape(re.findall(r'<div class="token-box"><code>(.*?)</code>', page)[1])
                event = {"schema": "notify.event.v1", "project": "synthetic", "recipient": "synthetic", "kind": "notification", "severity": "emergency", "title": "synthetic", "body": "synthetic", "dedup_key": "single-node"}
                request = Request(f"http://127.0.0.1:{api_port}/v1/events", data=json.dumps(event).encode(), headers={"Content-Type": "application/json", "Authorization": "Bearer " + token, "Idempotency-Key": "single-node"})
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(202, response.status)
                    incident = json.load(response)["incident_id"]
                deadline = time.monotonic() + 10
                while not received and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(1, len(received))
                stop(api)
                api = start("notify-center", api_port)
                with urlopen(request, timeout=5) as response:
                    self.assertEqual(incident, json.load(response)["incident_id"])
                time.sleep(2)
                self.assertEqual(1, len(received))
                stop(admin)
                stop(api)
            finally:
                for process in processes[:]:
                    stop(process)
