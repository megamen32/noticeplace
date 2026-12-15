"""Public queue preflight against synthetic databases created by shipped binaries."""
import hashlib
import json
import os
import socket
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LEGACY = [
    Path('/opt/noticeplace-releases/20261210T012916Z-6685f94bb2a8-2903435/bin/notify-center'),
    '6d8801fa98d59e1b3db0111901071cf0daecdaee',
]


class PublicQueuePreflight(unittest.TestCase):
    def test_legacy_store_counts_and_unsupported_backends(self):
        for source in LEGACY:
            with self.subTest(release=str(source)), tempfile.TemporaryDirectory() as directory:
                if isinstance(source, str):
                    archive = Path(directory) / 'fixture.tar'
                    with archive.open('wb') as output:
                        subprocess.run(['git', 'archive', source], cwd=ROOT, stdout=output, check=True)
                    fixture = Path(directory) / 'release'
                    fixture.mkdir()
                    with tarfile.open(archive) as contents:
                        contents.extractall(fixture, members=[m for m in contents if m.isfile() or m.isdir()], filter='data')
                    release = fixture / 'bin/notify-center'
                else:
                    release = source
                self.assertTrue(release.is_file(), 'installed-release fixture unavailable')
                db = Path(directory) / 'synthetic.sqlite'
                with socket.socket() as sock:
                    sock.bind(('127.0.0.1', 0))
                    port = sock.getsockname()[1]
                env = {'PATH': os.environ['PATH'], 'HOME': directory, 'NOTIFY_CENTER_DB': str(db),
                       'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(port),
                       'NOTIFY_CENTER_HEALTH_TOKEN': 'synthetic-health', 'NOTIFY_MCP_TOKEN': 'synthetic-mcp',
                       'NOTIFY_CENTER_TOKENS_JSON': '{"token":{"project":"synthetic","max_severity":"critical"}}',
                       'NOTIFY_CENTER_MESSAGE_WORKERS': '0', 'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_CENTER_AGENT_WORKERS': '0'}
                process = subprocess.Popen([sys.executable, str(release)], cwd=directory, env=env,
                                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                try:
                    deadline = time.monotonic() + 10
                    while not db.exists() and time.monotonic() < deadline and process.poll() is None:
                        time.sleep(.05)
                    self.assertTrue(db.exists())
                    for _ in range(100):
                        try:
                            with socket.create_connection(('127.0.0.1', port), timeout=.1):
                                break
                        except OSError:
                            time.sleep(.05)
                    else:
                        self.fail('legacy process did not start')
                finally:
                    process.terminate()
                    process.wait(timeout=10)
                with sqlite3.connect(db) as connection:
                    columns = {r[1] for r in connection.execute('PRAGMA table_info(deliveries)')}
                    self.assertIn('status', columns)
                    # Synthetic rows use the existing schema's defaults; never include real messages.
                    connection.execute('PRAGMA foreign_keys=OFF')
                    for i, status in enumerate(('queued', 'claimed', 'sending', 'uncertain', 'reconciliation_pending')):
                        connection.execute("INSERT INTO deliveries (id,incident_id,channel,delivery_key,status,attempt,due_at,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)",
                                           (str(i), 'synthetic', 'synthetic', str(i), status, 0, 0, 0, 0))
                command = [sys.executable, str(ROOT / 'bin/noticeplace-queue-preflight'), '--database', str(db)]
                result = subprocess.run(command, capture_output=True, text=True, timeout=10)
                self.assertEqual(0, result.returncode, result.stderr)
                data = json.loads(result.stdout)
                self.assertEqual(hashlib.sha256(str(db).encode()).hexdigest(), data['active_store']['path_sha256'])
                self.assertEqual('unknown', data['primary_status'])
                for status in ('queued', 'claimed', 'sending', 'uncertain', 'reconciliation_pending'):
                    self.assertEqual(1, data[status + '_deliveries'])
                self.assertEqual('blocked', data['decision'])
                self.assertNotIn('synthetic', result.stdout)
                with sqlite3.connect(db) as connection:
                    connection.execute("UPDATE deliveries SET status = 'unexpected' WHERE id = '0'")
                unknown = json.loads(subprocess.run(command, capture_output=True, text=True, check=True, timeout=10).stdout)
                self.assertEqual(1, unknown['legacy_unknown_deliveries'])
                self.assertEqual('blocked', unknown['decision'])
                with sqlite3.connect(db) as connection:
                    connection.execute("UPDATE deliveries SET status = 'sent'")
                cleared = json.loads(subprocess.run(command, capture_output=True, text=True, check=True, timeout=10).stdout)
                self.assertEqual('clear', cleared['decision'])
                self.assertEqual('unknown', cleared['primary_status'])
                for invalid in ('mesh:/absent/socket', str(Path(directory) / 'missing.sqlite')):
                    rejected = subprocess.run(command[:-1] + [invalid], capture_output=True, text=True, timeout=10)
                    self.assertNotEqual(0, rejected.returncode)
                    self.assertFalse((Path(directory) / 'missing.sqlite').exists())
