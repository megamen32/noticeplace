"""Read-only operator evidence from a real isolated Notice Place process."""
import json
import hashlib
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class OperatorReadback(unittest.TestCase):
    def test_scoped_health_reports_actual_store_and_unproven_primary(self):
        with tempfile.TemporaryDirectory() as directory:
            database = str(Path(directory) / "synthetic.sqlite")
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            env = {"PATH": os.environ["PATH"], "HOME": directory,
                   "NOTIFY_CENTER_DB": database, "NOTIFY_CENTER_HOST": "127.0.0.1", "NOTIFY_CENTER_PORT": str(port),
                   "NOTIFY_CENTER_HEALTH_TOKEN": "synthetic-health", "NOTIFY_MCP_TOKEN": "synthetic-mcp",
                   "NOTIFY_CENTER_TOKENS_JSON": '{"synthetic":{"project":"synthetic","max_severity":"critical"}}',
                   "NOTIFY_CENTER_CALL_WORKERS": "0", "NOTIFY_CENTER_AGENT_WORKERS": "0"}
            binary = os.environ.get("NOTICEPLACE_TEST_BINARY", str(ROOT / "bin/notify-center"))
            process = subprocess.Popen([sys.executable, binary], cwd=directory, env=env,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                url = f"http://127.0.0.1:{port}/health"
                deadline = time.monotonic() + 10
                while True:
                    try:
                        urllib.request.urlopen(url, timeout=.2)
                    except urllib.error.HTTPError as error:
                        self.assertEqual(401, error.code)
                        break
                    except urllib.error.URLError:
                        if process.poll() is not None or time.monotonic() > deadline:
                            self.fail("isolated API did not start")
                        time.sleep(.05)
                producer = urllib.request.Request(url, headers={"Authorization": "Bearer synthetic"})
                with self.assertRaises(urllib.error.HTTPError) as rejected:
                    urllib.request.urlopen(producer, timeout=2)
                self.assertEqual(401, rejected.exception.code)
                request = urllib.request.Request(url, headers={"Authorization": "Bearer synthetic-health"})
                try:
                    response = urllib.request.urlopen(request, timeout=5)
                except urllib.error.HTTPError as error:
                    self.assertEqual(503, error.code)
                    response = error
                with response:
                    result = json.load(response)
                self.assertEqual({"kind": "sqlite", "path_sha256": hashlib.sha256(database.encode()).hexdigest()}, result["active_store"])
                self.assertNotIn(database, json.dumps(result))
                self.assertEqual("unknown", result["primary_status"])
                self.assertIsInstance(result["claimed_deliveries"], int)
                self.assertIsInstance(result["sending_deliveries"], int)
                self.assertIsInstance(result["reconciliation_pending_deliveries"], int)
                self.assertNotIn("body", result)
            finally:
                process.terminate()
                process.wait(timeout=10)
                process.stderr.close()
