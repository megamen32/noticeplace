"""Synthetic legacy queue hold survives candidate and rollback restarts."""
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import threading
import tarfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
HOLD = ROOT / 'bin/noticeplace-legacy-queue-hold'
LEGACY = Path('/opt/noticeplace-releases/20261210T012916Z-6685f94bb2a8-2903435/bin/notify-center')
OTHER = '6d8801fa98d59e1b3db0111901071cf0daecdaee'


class LegacyQueueHold(unittest.TestCase):
    def test_refuses_unknown_status_and_existing_output_without_changing_source(self):
        with tempfile.TemporaryDirectory() as directory:
            db = Path(directory) / 'source.sqlite'
            output = Path(directory) / 'output.sqlite'
            with sqlite3.connect(db) as c:
                c.execute('CREATE TABLE deliveries(id TEXT PRIMARY KEY, status TEXT NOT NULL)')
                c.execute("INSERT INTO deliveries VALUES ('synthetic', 'unrecognized')")
            command = [sys.executable, str(HOLD), '--source', str(db), '--output', str(output)]
            result = subprocess.run(command, text=True, capture_output=True, timeout=10)
            self.assertNotEqual(0, result.returncode)
            self.assertNotIn('held', result.stdout)
            with sqlite3.connect(db) as c:
                self.assertEqual('unrecognized', c.execute('SELECT status FROM deliveries').fetchone()[0])
            output.write_bytes(b'existing')
            result = subprocess.run(command, text=True, capture_output=True, timeout=10)
            self.assertNotEqual(0, result.returncode)
            self.assertEqual(b'existing', output.read_bytes())

    def test_offline_hold_survives_upgrade_rollback_and_new_intake(self):
        for revision in (None, OTHER):
            with self.subTest(revision=revision), tempfile.TemporaryDirectory() as source_dir:
                if revision is None:
                    release = LEGACY
                else:
                    archive = Path(source_dir) / 'source.tar'
                    with archive.open('wb') as out:
                        subprocess.run(['git', 'archive', revision], cwd=ROOT, stdout=out, check=True)
                    with tarfile.open(archive) as contents:
                        contents.extractall(source_dir, members=[m for m in contents if m.isfile() or m.isdir()], filter='data')
                    release = Path(source_dir) / 'bin/notify-center'
                self._exercise_release(release)

    def _exercise_release(self, legacy):
        with tempfile.TemporaryDirectory() as directory:
            received = []
            class Sink(BaseHTTPRequestHandler):
                def do_POST(self):
                    received.append(self.headers.get('Idempotency-Key'))
                    body = b'{"ok":true,"receipt_id":"synthetic"}'
                    self.send_response(200)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                def log_message(self, *_args):
                    pass
            sink = ThreadingHTTPServer(('127.0.0.1', 0), Sink)
            thread = threading.Thread(target=sink.serve_forever)
            thread.start()
            self.addCleanup(thread.join)
            self.addCleanup(sink.server_close)
            self.addCleanup(sink.shutdown)
            db = Path(directory) / 'state.sqlite'
            def run(release, workers='0'):
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    port = sock.getsockname()[1]
                env = {'PATH': os.environ['PATH'], 'HOME': directory, 'NOTIFY_CENTER_DB': str(db),
                       'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(port),
                       'NOTIFY_CENTER_HEALTH_TOKEN': 'synthetic-health', 'NOTIFY_MCP_TOKEN': 'synthetic-mcp',
                       'NOTIFY_CENTER_TOKENS_JSON': '{"token":{"project":"synthetic","max_severity":"critical"}}',
                       'NOTIFY_CENTER_MESSAGE_WORKERS': workers, 'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_CENTER_AGENT_WORKERS': '0',
                       'NOTIFY_MESSAGE_WEBHOOKS_JSON': json.dumps({'whatsapp.message': {'url': f'http://127.0.0.1:{sink.server_port}/', 'token': 'synthetic'}})}
                process = subprocess.Popen([sys.executable, str(release)], cwd=directory, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and process.poll() is None:
                    try:
                        with socket.create_connection(('127.0.0.1', port), timeout=.1):
                            return process, port
                    except OSError:
                        time.sleep(.05)
                process.terminate()
                process.wait(timeout=10)
                self.fail('isolated process did not start')

            p, _ = run(legacy)
            p.terminate()
            p.wait(timeout=10)
            from notification_center.core import NotificationCenter
            center = NotificationCenter(str(db), {'fixture': {'project': 'synthetic', 'max_severity': 'emergency'}}, default_quiet_hours=[])
            token = center.create_consumer(project='synthetic', name='sink', max_severity='emergency', policy=[{
                'id': 'sink', 'platform': 'whatsapp', 'action': 'message', 'target': {'chat_id': 'synthetic'},
                'retry_interval_seconds': 120, 'max_repeats': 2}])['intake_token']
            center._connection.close()
            p, port = run(legacy)
            try:
                event = {'schema': 'notify.event.v1', 'project': 'synthetic', 'recipient': 'synthetic', 'kind': 'notification',
                         'severity': 'emergency', 'title': 'synthetic', 'body': 'synthetic', 'dedup_key': 'old'}
                request = Request(f'http://127.0.0.1:{port}/v1/events', data=json.dumps(event).encode(),
                                  headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'old'})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(202, response.status)
            finally:
                p.terminate()
                p.wait(timeout=10)
            with sqlite3.connect(db) as c:
                c.execute('PRAGMA foreign_keys=OFF')
                for i, status in enumerate(('queued', 'claimed', 'sending', 'reconciliation_pending', 'sent')):
                    c.execute('INSERT INTO deliveries (id,incident_id,channel,delivery_key,status,attempt,due_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)',
                              (str(i), 'synthetic', 'synthetic', str(i), status, i, 0, 0, 0))
            held_db = Path(directory) / 'held.sqlite'
            result = subprocess.run([sys.executable, str(HOLD), '--source', str(db), '--output', str(held_db)], text=True, capture_output=True, timeout=10)
            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(5, json.loads(result.stdout)['held'])
            with sqlite3.connect(db) as c:
                self.assertEqual('queued', c.execute("SELECT status FROM deliveries WHERE id='0'").fetchone()[0])
            db = held_db
            for release in (ROOT / 'bin/notify-center', legacy):
                p, _ = run(release, '1')
                time.sleep(1)
                p.terminate()
                p.wait(timeout=10)
            self.assertEqual([], received, 'held legacy delivery was replayed')
            with sqlite3.connect(db) as c:
                statuses = dict(c.execute('SELECT id,status FROM deliveries'))
                self.assertEqual(['legacy_hold'] * 3, [statuses[str(i)] for i in range(3)])
                self.assertEqual('legacy_hold', statuses['3'])
                self.assertEqual('sent', statuses['4'])
                self.assertEqual(5, c.execute('SELECT COUNT(*) FROM legacy_delivery_holds').fetchone()[0])
            p, port = run(ROOT / 'bin/notify-center', '1')
            try:
                event = {'schema': 'notify.event.v1', 'project': 'synthetic', 'recipient': 'synthetic', 'kind': 'notification',
                         'severity': 'emergency', 'title': 'synthetic', 'body': 'synthetic', 'dedup_key': 'new'}
                request = Request(f'http://127.0.0.1:{port}/v1/events', data=json.dumps(event).encode(),
                                  headers={'Content-Type': 'application/json', 'Authorization': 'Bearer ' + token, 'Idempotency-Key': 'new'})
                with urlopen(request, timeout=3) as response:
                    self.assertEqual(202, response.status)
                deadline = time.monotonic() + 10
                while not received and time.monotonic() < deadline:
                    time.sleep(.1)
                self.assertEqual(1, len(received))
            finally:
                p.terminate()
                p.wait(timeout=10)
