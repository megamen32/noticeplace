"""Observer must not create or change state, and must not pretend it is ready."""
import hashlib
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]


def test_observer_never_opens_store_or_accepts_writes(tmp_path):
    for existing in (False, True):
        db = tmp_path / ('existing.sqlite' if existing else 'missing.sqlite')
        if existing:
            db.write_bytes(b'fixture store must not change')
        before = hashlib.sha256(db.read_bytes()).digest() if existing else None
        with socket.socket() as listener:
            listener.bind(('127.0.0.1', 0))
            port = listener.getsockname()[1]
        env = {**os.environ, 'NOTIFY_CENTER_ROLE': 'observer', 'NOTIFY_CENTER_DB': str(db),
               'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(port),
               'NOTIFY_CENTER_HEALTH_TOKEN': 'fixture', 'NOTIFY_MCP_TOKEN': 'fixture', 'NOTIFY_CENTER_TOKENS_JSON': '{}'}
        process = subprocess.Popen([sys.executable, str(ROOT / 'bin/notify-center')], cwd=tmp_path,
                                   env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
        try:
            deadline = time.monotonic() + 8
            while True:
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.1):
                        break
                except OSError:
                    assert time.monotonic() < deadline and process.poll() is None, process.stderr.read().decode()
                    time.sleep(.05)
            for method, path in [('GET', '/health'), ('POST', '/v1/events'), ('GET', '/v1/events')]:
                conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                conn.request(method, path, body='{}' if method == 'POST' else None,
                             headers={'Authorization': 'Bearer fixture'})
                response = conn.getresponse()
                body = json.loads(response.read())
                assert response.status == 503
                if path == '/health':
                    assert body['authoritative'] is False
                    assert body['storage_ready'] is False
                    assert body['state_current'] is False
                conn.close()
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)
        assert db.exists() == existing
        if existing:
            assert hashlib.sha256(db.read_bytes()).digest() == before
        assert not list(tmp_path.glob('*.sqlite-*'))
