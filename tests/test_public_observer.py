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


def test_packaged_observer_has_only_loopback_listener_and_no_workers(tmp_path):
    root = tmp_path / 'root'
    env = {**os.environ, 'NOTICEPLACE_DESTDIR': str(root), 'NOTICEPLACE_SOURCE_MODE': 'tree'}
    subprocess.run([str(ROOT / 'deploy/noticeplace'), 'install', '--no-start'], cwd=ROOT,
                   env=env, check=True, capture_output=True)
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', 0))
        port = listener.getsockname()[1]
    db = tmp_path / 'must-not-exist.sqlite'
    env = {'PATH': os.environ['PATH'], 'HOME': str(tmp_path), 'NOTIFY_CENTER_ROLE': 'observer',
           'NOTIFY_CENTER_DB': str(db), 'NOTIFY_CENTER_HOST': '127.0.0.1',
           'NOTIFY_CENTER_PORT': str(port), 'NOTIFY_CENTER_HEALTH_TOKEN': 'health',
           'NOTIFY_MCP_TOKEN': 'mcp'}
    process = subprocess.Popen([sys.executable, str(root / 'opt/noticeplace/bin/notify-center')],
                               cwd=tmp_path, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        deadline = time.monotonic() + 8
        while True:
            try:
                with socket.create_connection(('127.0.0.1', port), timeout=.1):
                    break
            except OSError:
                assert time.monotonic() < deadline and process.poll() is None, process.stderr.read().decode()
                time.sleep(.05)
        proc = Path('/proc') / str(process.pid)
        inodes = {os.readlink(fd)[8:-1] for fd in (proc / 'fd').iterdir()
                  if os.readlink(fd).startswith('socket:[')}
        listeners = []
        for table in ('tcp', 'tcp6'):
            if not (proc / 'net' / table).exists():
                continue  # a machine without IPv6
            for line in (proc / 'net' / table).read_text().splitlines()[1:]:
                fields = line.split()
                if fields[3] == '0A' and fields[9] in inodes:
                    listeners.append((table, fields[1]))
        assert listeners == [('tcp', f'0100007F:{port:04X}')]
        # The connection above gets a request thread that ends by itself; a worker never would.
        while len(list((proc / 'task').iterdir())) > 1 and time.monotonic() < deadline:
            time.sleep(.05)
        assert len(list((proc / 'task').iterdir())) == 1
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
        conn.request('GET', '/health', headers={'Authorization': 'Bearer health'})
        response = conn.getresponse()
        assert response.status == 503
        assert json.loads(response.read())['state_current'] is False
        conn.close()
    finally:
        if process.poll() is None:
            process.terminate()
        process.wait(timeout=10)
    assert not db.exists()
    assert not (root / 'opt/noticeplace-api-rollout').exists()
