"""Public local delivery with a configured, status-only synthetic phone mesh."""
import html
import json
import os
from pathlib import Path
import re
import shutil
import socket
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless(shutil.which('openssl'), 'openssl is required for disposable TLS certificates')
class PhoneMeshOutage(unittest.TestCase):
    def test_local_delivery_and_status_only_recovery(self):
        received, frames, routes = [], [], []

        class Sink(BaseHTTPRequestHandler):
            def do_POST(self):
                received.append(json.loads(self.rfile.read(int(self.headers['Content-Length'])))['delivery_key'])
                body = b'{"ok":true,"receipt_id":"synthetic"}'
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *_): pass

        class Core(BaseHTTPRequestHandler):
            def do_POST(self):
                routes.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
                body = b'{"hosts":["fixture"]}'
                self.send_response(200); self.send_header('Content-Length', str(len(body))); self.end_headers(); self.wfile.write(body)
            def log_message(self, *_): pass

        class Peer(socketserver.BaseRequestHandler):
            def handle(self):
                self.request.settimeout(3)
                with self.request.makefile('rb') as stream:
                    frame = stream.readline(65537)
                    frames.append(frame)
                    if frame == b'{"op":"status"}\n':
                        self.request.sendall(b'{"ready":true,"sip_endpoint":"synthetic"}\n')
                        frames.append(stream.readline(65537))

        with tempfile.TemporaryDirectory(prefix='np-phone-') as directory:
            root = Path(directory)
            cert, key = root / 'cert.pem', root / 'key.pem'
            subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', str(key), '-out', str(cert), '-days', '1', '-subj', '/CN=noticeplace-mesh', '-addext', 'subjectAltName=DNS:noticeplace-mesh'], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            core = socketserver.UnixStreamServer(str(root / 'core.sock'), Core)
            sink = ThreadingHTTPServer(('127.0.0.1', 0), Sink)
            peer = socketserver.ThreadingTCPServer(('127.0.0.1', 0), Peer)
            peer.daemon_threads = True
            tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls.load_cert_chain(cert, key); tls.load_verify_locations(cert); tls.verify_mode = ssl.CERT_REQUIRED
            peer.socket = tls.wrap_socket(peer.socket, server_side=True)
            servers = [core, sink]
            threads = []
            for server in servers:
                thread = threading.Thread(target=server.serve_forever); thread.start(); threads.append(thread)
            processes = []
            def port():
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0)); return sock.getsockname()[1]
            api_port, admin_port = port(), port()
            primary = root / 'primary.env'; primary.write_text('NOTIFY_CENTER_DB=' + str(root / 'state.sqlite') + '\nNOTIFY_CENTER_TOKENS_JSON=\'{"fixture":{"project":"synthetic","max_severity":"emergency"}}\'\n')
            (root / 'routes.env').write_text('')
            env = {'PATH': os.environ['PATH'], 'HOME': directory, 'PYTHONPATH': str(ROOT),
                   'NOTIFY_CENTER_DB': str(root / 'state.sqlite'), 'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(api_port),
                   'NOTIFY_CENTER_HEALTH_TOKEN': 'synthetic-health', 'NOTIFY_MCP_TOKEN': 'synthetic-mcp',
                   'NOTIFY_CENTER_TOKENS_JSON': '{"fixture":{"project":"synthetic","max_severity":"emergency"}}',
                   'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_CENTER_AGENT_WORKERS': '0',
                   'NOTIFY_MESSAGE_WEBHOOKS_JSON': json.dumps({'whatsapp.message': {'url': f'http://127.0.0.1:{sink.server_port}/', 'token': 'synthetic'}}),
                   'NOTIFY_ADMIN_HOST': '127.0.0.1', 'NOTIFY_ADMIN_PORT': str(admin_port), 'NOTIFY_ADMIN_CSRF_SECRET': 'synthetic',
                   'NOTIFY_ADMIN_PRIMARY_ENV': str(primary), 'NOTIFY_ADMIN_ROUTES_ENV': str(root / 'routes.env'),
                   'NOTIFY_ADMIN_STATE_DIR': str(root / 'admin'), 'NOTIFY_ADMIN_HEALTH_CONFIG': str(root / 'health.json'),
                   'AGENTCALL_PHONE_SOCKET': str(root / 'unused-phone.sock'), 'NOTICEPLACE_PHONE_PEERS_JSON': json.dumps({'fixture': {'address': '127.0.0.1', 'port': peer.server_address[1]}}),
                   'NOTICEPLACE_MESH_CORE_SOCKET': str(root / 'core.sock'), 'NOTICEPLACE_MESH_HOST_ID': 'fixture',
                   'NOTICEPLACE_MESH_CA': str(cert), 'NOTICEPLACE_MESH_CERT': str(cert), 'NOTICEPLACE_MESH_KEY': str(key)}
            def start(binary, listen_port):
                process = subprocess.Popen([sys.executable, str(ROOT / 'bin' / binary)], cwd=directory, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                processes.append(process)
                for _ in range(200):
                    try:
                        with socket.create_connection(('127.0.0.1', listen_port), timeout=.1): return
                    except OSError:
                        if process.poll() is not None: self.fail(process.stderr.read(3000).decode())
                        time.sleep(.05)
                self.fail('fixture API did not start')
            def probe():
                code = 'from notification_center.http_api import android_phone_from_environment; import json; print(json.dumps(android_phone_from_environment()._requester.readiness(timeout=0.5)))'
                return subprocess.run([sys.executable, '-c', code], cwd=directory, env=env, text=True, capture_output=True, timeout=5)
            try:
                # The peer port is bound but not accepting: only this transport is unavailable.
                unavailable = probe()
                self.assertNotEqual(0, unavailable.returncode)
                self.assertIn('RuntimeError:', unavailable.stderr)
                self.assertEqual('/v1/normalize', routes[-1][0])
                start('notify-center', api_port); start('notify-center-admin', admin_port)
                with urlopen(Request(f'http://127.0.0.1:{admin_port}/admin/', headers={'X-Notify-Admin': '1'}), timeout=5) as response: page = response.read().decode()
                csrf = html.unescape(re.search(r'name="csrf" value="([^"]+)"', page).group(1))
                policy = [{'id': 'sink', 'platform': 'whatsapp', 'action': 'message', 'target': {'chat_id': 'synthetic'}, 'retry_interval_seconds': 120, 'max_repeats': 1}]
                form = urllib.parse.urlencode({'csrf': csrf, 'project': 'synthetic', 'name': 'synthetic', 'max_severity': 'emergency', 'policy_json': json.dumps(policy)}).encode()
                with urlopen(Request(f'http://127.0.0.1:{admin_port}/admin/consumers', data=form, headers={'X-Notify-Admin': '1'}), timeout=5) as response: page = response.read().decode()
                token = html.unescape(re.findall(r'<div class="token-box"><code>(.*?)</code>', page)[1])
                event = {'schema': 'notify.event.v1', 'project': 'synthetic', 'recipient': 'synthetic', 'kind': 'notification', 'severity': 'emergency', 'title': 'synthetic', 'body': 'synthetic', 'dedup_key': 'fixture'}
                request = Request(f'http://127.0.0.1:{api_port}/v1/events', data=json.dumps(event).encode(), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'fixture'})
                with urlopen(request, timeout=5) as response: incident = json.load(response)['incident_id']
                for _ in range(200):
                    if received: break
                    time.sleep(.05)
                self.assertEqual(1, len(received), 'local sink must receive during peer outage')
                thread = threading.Thread(target=peer.serve_forever); thread.start(); threads.append(thread); servers.append(peer)
                result = probe()
                self.assertEqual(0, result.returncode, result.stderr)
                self.assertEqual({'host': 'fixture', 'sip_endpoint': 'synthetic'}, json.loads(result.stdout))
                with urlopen(request, timeout=5) as response: self.assertEqual(incident, json.load(response)['incident_id'])
                time.sleep(2)
                self.assertEqual(1, len(received), 'recovery and replay must not duplicate delivery')
                event['dedup_key'] = 'after-recovery'
                request = Request(f'http://127.0.0.1:{api_port}/v1/events', data=json.dumps(event).encode(), headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'after-recovery'})
                with urlopen(request, timeout=5) as response: self.assertEqual(202, response.status)
                for _ in range(200):
                    if len(received) >= 2: break
                    time.sleep(.05)
                self.assertEqual(2, len(received))
                self.assertNotEqual(received[0], received[1])
                self.assertEqual([b'{"op":"status"}\n', b''], frames)
                self.assertTrue(routes and all(path == '/v1/normalize' for path, _ in routes))
            finally:
                for process in processes:
                    process.terminate(); process.wait(timeout=10); process.stderr.close()
                for server in servers: server.shutdown(); server.server_close()
                if peer not in servers: peer.server_close()
                for thread in threads: thread.join()
