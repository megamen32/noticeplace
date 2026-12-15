"""A disposable real mesh store and a loopback delivery consumer."""
import json
import os
from pathlib import Path
import socket
import socketserver
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
STORE = os.environ.get('NOTICEPLACE_TEST_MESH_STORE')
FIXTURE_ROOT = os.environ.get('NOTICEPLACE_TEST_MESH_FIXTURE_ROOT')


@unittest.skipUnless(STORE and FIXTURE_ROOT and Path(STORE).is_file() and os.access(STORE, os.X_OK)
                     and Path(FIXTURE_ROOT).is_dir() and os.access(FIXTURE_ROOT, os.W_OK)
                     and shutil.which('openssl'),
                     'set NOTICEPLACE_TEST_MESH_STORE and NOTICEPLACE_TEST_MESH_FIXTURE_ROOT to an executable store and writable fixture directory; openssl required')
class MeshRecovery(unittest.TestCase):
    def test_store_outage_then_recovery_delivers_once(self):
        received = []
        release_receipt = threading.Event()

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                received.append(self.headers['Idempotency-Key'])
                release_receipt.wait(8)
                body = b'{"ok":true,"receipt_id":"synthetic"}'
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_): pass

        class Core(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers['Content-Length']))
                body = b'{"hosts":["synthetic"]}'
                self.send_response(200)
                self.send_header('Content-Length', str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_): pass

        with tempfile.TemporaryDirectory(dir=FIXTURE_ROOT, prefix='npmesh-') as directory:
            root = Path(directory)
            cert, key = root / 'cert', root / 'key'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(key),
                            '-out', str(cert), '-days', '1', '-subj', '/CN=noticeplace-mesh',
                            '-addext', 'subjectAltName=DNS:noticeplace-mesh'], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            core = socketserver.UnixStreamServer(str(root / 'core.sock'), Core)
            sink = ThreadingHTTPServer(('127.0.0.1', 0), Sink)
            threads = [threading.Thread(target=server.serve_forever) for server in (core, sink)]
            for thread in threads: thread.start()
            processes = []

            def free_port():
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    return sock.getsockname()[1]

            def spawn(argv, env):
                process = subprocess.Popen(argv, cwd=directory, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                processes.append(process)
                return process

            def stop(process):
                process.terminate()
                try: process.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)
                processes.remove(process)

            def wait(predicate, timeout=20):
                deadline = time.monotonic() + timeout
                while time.monotonic() < deadline:
                    if predicate(): return
                    time.sleep(.1)
                self.fail('isolated dependency did not reach expected state')

            port, address = free_port(), f'127.0.0.1:{free_port()}'
            mesh_env = {**os.environ, 'GOMAXPROCS': '2', 'SNAP_INSTANCE_NAME': 'np-mesh-isolated'}
            store_args = [STORE, '--state', str(root / 'state'), '--address', address, '--socket', str(root / 'sql.sock'),
                          '--cert', str(cert), '--key', str(key), '--ca', str(cert)]
            (root / 'state').mkdir()
            env = {'PATH': os.environ['PATH'], 'HOME': directory, 'PYTHONPATH': str(ROOT),
                   'NOTIFY_CENTER_DB': 'mesh:' + str(root / 'sql.sock'), 'NOTICEPLACE_MESH_CORE_SOCKET': str(root / 'core.sock'),
                   'NOTICEPLACE_MESH_HOST_ID': 'synthetic', 'NOTICEPLACE_MESH_HOSTS_JSON': '["synthetic"]',
                   'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(port),
                   'NOTIFY_CENTER_HEALTH_TOKEN': 'health', 'NOTIFY_MCP_TOKEN': 'mcp',
                   'NOTIFY_CENTER_TOKENS_JSON': '{"fixture":{"project":"synthetic","max_severity":"emergency"}}',
                   'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_CENTER_AGENT_WORKERS': '0',
                   'NOTIFY_MESSAGE_WEBHOOKS_JSON': json.dumps({'whatsapp.message': {'url': f'http://127.0.0.1:{sink.server_port}/', 'token': 'synthetic'}})}
            try:
                store = spawn(store_args, mesh_env)
                wait(lambda: (root / 'sql.sock').exists())
                # Provision only synthetic policy in this disposable store.
                from notification_center.core import NotificationCenter
                center = NotificationCenter(env['NOTIFY_CENTER_DB'], {'fixture': {'project': 'synthetic', 'max_severity': 'emergency'}}, default_quiet_hours=[])
                token = center.create_consumer(project='synthetic', name='synthetic', max_severity='emergency', policy=[{
                    'id': 'sink', 'platform': 'whatsapp', 'action': 'message', 'target': {'chat_id': 'synthetic'},
                    'retry_interval_seconds': 120, 'max_repeats': 1}])['intake_token']
                center._connection.close()
                api = spawn([sys.executable, str(ROOT / 'bin/notify-center')], env)
                def listens():
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=.2): return True
                    except OSError: return False
                wait(listens)
                event = {'schema': 'notify.event.v1', 'project': 'synthetic', 'recipient': 'synthetic', 'kind': 'notification',
                         'severity': 'emergency', 'title': 'synthetic', 'body': 'synthetic', 'dedup_key': 'synthetic'}
                request = Request(f'http://127.0.0.1:{port}/v1/events', data=json.dumps(event).encode(),
                                  headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'synthetic'})
                with urlopen(request, timeout=5) as response: incident = json.load(response)['incident_id']
                wait(lambda: len(received) == 1)
                stop(store)
                release_receipt.set()
                time.sleep(1)
                store = spawn(store_args, mesh_env)
                wait(lambda: (root / 'sql.sock').exists() and store.poll() is None)
                def same_incident():
                    try:
                        with urlopen(request, timeout=5) as response:
                            return json.load(response)['incident_id'] == incident
                    except (OSError, urllib.error.HTTPError):
                        return False
                wait(same_incident, timeout=30)
                time.sleep(3)
                self.assertEqual(1, len(received))
                health = Request(f'http://127.0.0.1:{port}/health', headers={'Authorization': 'Bearer health'})
                try:
                    response = urlopen(health, timeout=5)
                except urllib.error.HTTPError as error:
                    self.assertEqual(503, error.code)
                    response = error
                with response:
                    status = json.load(response)
                self.assertEqual(1, status['sending_deliveries'], 'lost receipt must remain unresolved')
                stop(api)
                api = spawn([sys.executable, str(ROOT / 'bin/notify-center')], env)
                wait(listens)
                wait(same_incident, timeout=20)
                time.sleep(3)
                self.assertEqual(1, len(received), 'ambiguous delivery was replayed after restart')
                event['dedup_key'] = 'after-recovery'
                request = Request(f'http://127.0.0.1:{port}/v1/events', data=json.dumps(event).encode(),
                                  headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'after-recovery'})
                with urlopen(request, timeout=5) as response: self.assertEqual(202, response.status)
                wait(lambda: len(received) == 2)
            finally:
                release_receipt.set()
                for process in processes[:]: stop(process)
                for server in (core, sink): server.shutdown(); server.server_close()
                for thread in threads: thread.join()
