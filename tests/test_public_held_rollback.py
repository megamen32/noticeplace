"""Rollback must not reopen legacy unknowns or lose new candidate receipts."""
from pathlib import Path
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import tarfile

ROOT = Path(__file__).resolve().parents[1]
REVISIONS = ('6685f94bb2a8', '6d8801fa98d59e1b3db0111901071cf0daecdaee')


class HeldRollback(unittest.TestCase):
    def test_original_snapshot_is_never_the_rollback_database(self):
        for revision in REVISIONS:
            with self.subTest(revision=revision), tempfile.TemporaryDirectory() as directory:
                path = Path(directory)
                archive = path / 'source.tar'
                with archive.open('wb') as out:
                    subprocess.run(['git', 'archive', revision], cwd=ROOT, stdout=out, check=True)
                old = path / 'old'
                old.mkdir()
                with tarfile.open(archive) as bundle:
                    bundle.extractall(old, members=[m for m in bundle if m.isfile() or m.isdir()], filter='data')
                db = path / 'legacy.sqlite'
                def start(release, database):
                    with socket.socket() as sock:
                        sock.bind(('127.0.0.1', 0))
                        port = sock.getsockname()[1]
                    env = {'PATH': os.environ['PATH'], 'HOME': directory, 'NOTIFY_CENTER_DB': str(database),
                           'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(port),
                           'NOTIFY_CENTER_HEALTH_TOKEN': 'fixture-health', 'NOTIFY_MCP_TOKEN': 'fixture-mcp',
                           'NOTIFY_CENTER_TOKENS_JSON': '{"fixture":{"project":"fixture","max_severity":"critical"}}',
                           'NOTIFY_CENTER_MESSAGE_WORKERS': '0', 'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_CENTER_AGENT_WORKERS': '0'}
                    p = subprocess.Popen([sys.executable, str(release)], env=env, cwd=directory, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    deadline = time.monotonic() + 8
                    while time.monotonic() < deadline and p.poll() is None:
                        try:
                            with socket.create_connection(('127.0.0.1', port), timeout=.1):
                                return p
                        except OSError:
                            time.sleep(.05)
                    p.terminate()
                    p.wait(timeout=10)
                    self.fail('isolated runtime did not start')
                p = start(old / 'bin/notify-center', db)
                p.terminate()
                p.wait(timeout=10)
                with sqlite3.connect(db) as c:
                    c.execute('PRAGMA foreign_keys=OFF')
                    c.execute("INSERT INTO deliveries(id,incident_id,channel,delivery_key,status,attempt,due_at,created_at,updated_at) VALUES ('old','fixture','fixture','old','queued',1,0,0,0)")
                held = path / 'held.sqlite'
                subprocess.run([sys.executable, str(ROOT / 'bin/noticeplace-legacy-queue-hold'), '--source', str(db), '--output', str(held)], check=True, capture_output=True)
                p = start(ROOT / 'bin/notify-center', held)
                p.terminate()
                p.wait(timeout=10)
                with sqlite3.connect(held) as c:
                    c.execute('PRAGMA foreign_keys=OFF')
                    c.execute("INSERT INTO deliveries(id,incident_id,channel,delivery_key,status,attempt,due_at,created_at,updated_at) VALUES ('new','fixture','fixture','new','sent',1,0,0,0)")
                p = start(old / 'bin/notify-center', held)
                p.terminate()
                p.wait(timeout=10)
                with sqlite3.connect(held) as c:
                    self.assertEqual({'old': 'legacy_hold', 'new': 'sent'}, dict(c.execute('SELECT id,status FROM deliveries')))
