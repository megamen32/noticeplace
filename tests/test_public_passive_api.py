"""Passive runtime must not accept business operations."""
import http.client
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]


def test_passive_rejects_all_write_methods_and_identifies_non_authority():
    with tempfile.TemporaryDirectory() as directory:
        with socket.socket() as sock:
            sock.bind(('127.0.0.1', 0))
            port = sock.getsockname()[1]
        env = {'PATH': os.environ['PATH'], 'HOME': directory, 'NOTIFY_CENTER_DB': str(Path(directory) / 'state.sqlite'),
               'NOTIFY_CENTER_HOST': '127.0.0.1', 'NOTIFY_CENTER_PORT': str(port), 'NOTIFY_CENTER_ROLE': 'passive',
               'NOTIFY_CENTER_HEALTH_TOKEN': 'health', 'NOTIFY_MCP_TOKEN': 'mcp',
               'NOTIFY_CENTER_TOKENS_JSON': '{"fixture":{"project":"synthetic","max_severity":"critical"}}'}
        process = subprocess.Popen([sys.executable, str(ROOT / 'bin/notify-center')], cwd=directory, env=env,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            deadline = time.monotonic() + 8
            while True:
                try:
                    with socket.create_connection(('127.0.0.1', port), timeout=.1):
                        break
                except OSError:
                    assert time.monotonic() < deadline and process.poll() is None, 'passive API failed to start'
                    time.sleep(.05)
            for method in ('POST', 'PUT', 'PATCH', 'DELETE'):
                for path in ('/v1/events', '/mcp', '/v1/incidents/x/ack', '/anything'):
                    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
                    conn.request(method, path, body='{}', headers={'Authorization': 'Bearer fixture', 'Content-Type': 'application/json'})
                    response = conn.getresponse()
                    assert response.status in (403, 405, 501, 503), (method, path, response.status)
                    response.read()
                    conn.close()
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            conn.request('GET', '/health', headers={'Authorization': 'Bearer health'})
            response = conn.getresponse()
            health = json.loads(response.read())
            assert health['primary_status'] == 'passive'
            assert health['authoritative'] is False
            assert response.status == 503
            conn.close()
            conn = http.client.HTTPConnection('127.0.0.1', port, timeout=2)
            conn.request('GET', '/v1/instructions')
            info = json.loads(conn.getresponse().read())
            assert info['primary_status'] == 'passive' and info['authoritative'] is False
            conn.close()
        finally:
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=10)


def test_passive_rejects_non_loopback_and_mesh_database(tmp_path):
    base = {'PATH': os.environ['PATH'], 'NOTIFY_CENTER_ROLE': 'passive',
            'NOTIFY_CENTER_DB': str(tmp_path / 'state.sqlite')}
    for update in ({'NOTIFY_CENTER_HOST': '0.0.0.0'}, {'NOTIFY_CENTER_DB': 'mesh:/run/sql.sock'}):
        result = subprocess.run([sys.executable, str(ROOT / 'bin/notify-center')], cwd=tmp_path,
                                env={**base, **update}, capture_output=True, text=True, timeout=5)
        assert result.returncode != 0
        assert 'passive API requires' in result.stderr
