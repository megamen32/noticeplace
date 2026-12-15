"""Real entrypoint fails closed at each configured mesh dependency boundary."""
import json
import os
import socketserver
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class PublicMeshDependencyOutage(unittest.TestCase):
    def test_core_recovers_but_unavailable_store_never_falls_back_to_sqlite(self):
        with tempfile.TemporaryDirectory() as directory:
            core = str(Path(directory) / "core.sock")
            store = str(Path(directory) / "store.sock")
            env = {"PATH": os.environ["PATH"], "HOME": directory, "PYTHONPATH": str(ROOT),
                   "NOTIFY_CENTER_DB": "mesh:" + store, "NOTICEPLACE_MESH_CORE_SOCKET": core,
                   "NOTICEPLACE_MESH_HOST_ID": "synthetic-node", "NOTICEPLACE_MESH_HOSTS_JSON": '["synthetic-node"]',
                   "NOTIFY_CENTER_TOKENS_JSON": json.dumps({"fixture": {"project": "synthetic", "max_severity": "emergency"}}),
                   "NOTIFY_CENTER_HEALTH_TOKEN": "health", "NOTIFY_MCP_TOKEN": "mcp"}

            def start():
                return subprocess.run([sys.executable, str(ROOT / "bin/notify-center")], cwd=directory, env=env,
                                      capture_output=True, text=True, timeout=10)

            missing_core = start()
            self.assertNotEqual(0, missing_core.returncode)
            self.assertIn("mesh_core.py", missing_core.stderr)
            observed = []

            class Core(BaseHTTPRequestHandler):
                def do_POST(self):
                    observed.append((self.path, json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
                    body = b'{"hosts":["synthetic-node"]}'
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def log_message(self, *_args):
                    pass

            server = socketserver.UnixStreamServer(core, Core)
            thread = threading.Thread(target=server.serve_forever)
            thread.start()
            try:
                missing_store = start()
            finally:
                server.shutdown()
                server.server_close()
                thread.join()
            self.assertEqual("/v1/normalize", observed[0][0])
            self.assertNotEqual(0, missing_store.returncode)
            self.assertIn("mesh_store.py", missing_store.stderr)
            self.assertFalse(list(Path(directory).glob("*.sqlite*")))
