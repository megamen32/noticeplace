"""Black-box admission test: only loopback fixtures, no real notifications."""
import json
import os
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import pytest


@pytest.mark.parametrize('lose_response', [False, True])
def test_direct_diagnosis_is_durable_and_nonterminal(tmp_path, lose_response):
    admitted = {}
    calls = []

    class Herder(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def reply(self, body):
            data = json.dumps(body).encode()
            self.send_response(200)
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            if self.path == '/api/settings/automation/disarm':
                self.reply({'ok': True, 'state': {'disarmed': False, 'records': [{'scope': '*', 'forbidden': False}]},
                            'nodes': [{'hostId': 'server-' + h, 'status': 'confirmed'} for h in ('100', '44', '88')]})
            else:
                self.reply({'session': {'status': 'idle'}})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            calls.append((self.path, body))
            if self.path == '/api/automation/project-launch':
                assert self.headers.get('Authorization') == 'Bearer fixture-token'
                key = (body['project'], body['operation_id'])
                admitted.setdefault(key, 'fixture-session')
                if lose_response:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                self.reply({'outcome': 'accepted', 'session_id': admitted[key], 'selected_harness': 'opencode',
                            'model': 'minimax-coding-plan/test', 'cwd': str(tmp_path),
                            'operation_id': key[1], 'project': key[0], 'created': True})
            else:
                self.reply({'ok': True, 'enabled': True})

        def do_PUT(self):
            self.rfile.read(int(self.headers['Content-Length']))
            self.reply({'enabled': True, 'sessionId': 'fixture-session'})

    fixture = ThreadingHTTPServer(('127.0.0.1', 0), Herder)
    thread = threading.Thread(target=fixture.serve_forever)
    thread.start()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    config = tmp_path / 'profiles.json'
    config.write_text(json.dumps({'profiles': {'health-diagnosis': {'health_launch_token': 'fixture-token'}}}))
    config.chmod(0o600)
    callback = tmp_path / 'callback.json'
    callback.write_text(json.dumps({'url': f'http://127.0.0.1:{port}', 'token': 'source'}))
    callback.chmod(0o600)
    db = tmp_path / 'notice.sqlite'
    env = {**os.environ, 'NOTIFY_CENTER_DB': str(db), 'NOTIFY_CENTER_HOST': '127.0.0.1',
           'NOTIFY_CENTER_PORT': str(port), 'NOTIFY_CENTER_HEALTH_TOKEN': 'health', 'NOTIFY_MCP_TOKEN': 'mcp',
           'NOTIFY_CENTER_TOKENS_JSON': json.dumps({'source': {'project': 'fixture', 'max_severity': 'emergency',
                                                               'agent_jobs': ['health-diagnosis']}}),
           'NOTIFY_GPTADMIN_AGENT_JOBS_JSON': json.dumps({'health-diagnosis': {'url': 'http://127.0.0.1:1/webhooks/v1/unused', 'hmac_secret': 'unused'}}),
           'GPTADMIN_AGENT_JOBS_FILE': str(config), 'GPTADMIN_HEALTH_CALLBACK_FILE': str(callback),
           'NOTIFY_HEALTH_DIAGNOSIS_URL': f'http://127.0.0.1:{fixture.server_port}/api/sessions/new-or-resume',
           'NOTIFY_HEALTH_REMEDIATION_URL': f'http://127.0.0.1:{fixture.server_port}/api/sessions/new-or-resume',
           'NOTIFY_HEALTH_DIAGNOSIS_CWD': str(tmp_path), 'NOTIFY_CENTER_MESSAGE_WORKERS': '0',
           'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_MCP_HTTP_URL': ''}
    process = subprocess.Popen([sys.executable, 'bin/notify-center'], env=env, stdout=subprocess.DEVNULL)
    base = f'http://127.0.0.1:{port}'
    event = {'schema': 'notify.event.v1', 'kind': 'incident', 'project': 'fixture', 'recipient': 'me',
             'severity': 'critical', 'title': 'fixture', 'dedup_key': 'fixture', 'agent_job': 'health-diagnosis'}
    try:
        for _ in range(100):
            try:
                request = urllib.request.Request(base + '/v1/events', data=json.dumps(event).encode(),
                    headers={'Content-Type': 'application/json', 'Authorization': 'Bearer source', 'Idempotency-Key': 'same'})
                with urllib.request.urlopen(request, timeout=1) as response:
                    created = json.load(response)
                break
            except OSError:
                time.sleep(.05)
        else:
            raise AssertionError('Notice Place did not start')
        with urllib.request.urlopen(request, timeout=2) as response:
            assert json.load(response)['incident_id'] == created['incident_id']
        for _ in range(100):
            time.sleep(.1)
            with sqlite3.connect(db) as connection:
                row = connection.execute('SELECT status,result_json FROM deliveries WHERE id=?', (created['agent_job_delivery_id'],)).fetchone()
            if row and row[0] == 'reconciliation_pending' and row[1]:
                break
        launches = [body for path, body in calls if path == '/api/automation/project-launch']
        assert len(launches) == 1 and len(admitted) == 1
        record = json.loads(row[1])
        assert row[0] == 'reconciliation_pending'
        assert record['status'] == ('unknown' if lose_response else 'running'), (record, calls)
        assert record['agent_receipt']['project'] == 'fixture'
        assert record['agent_receipt']['operation_id'] == launches[0]['operation_id']
        assert record['agent_receipt'].get('session_id', '') == ('' if lose_response else 'fixture-session')
        read = urllib.request.Request(base + '/v1/incidents/' + created['incident_id'],
                                      headers={'Authorization': 'Bearer source'})
        with urllib.request.urlopen(read, timeout=2) as response:
            job = json.load(response)['diagnosis_jobs'][0]
        assert job['status'] == ('unknown' if lose_response else 'running') and job['delivery_status'] == 'reconciliation_pending'
        assert job['operation_id'] == launches[0]['operation_id']
        assert job['session_id'] == ('' if lose_response else 'fixture-session')
        with urllib.request.urlopen(request, timeout=2) as response:
            assert json.load(response)['incident_id'] == created['incident_id']
        time.sleep(1.2)
        assert len([body for path, body in calls if path == '/api/automation/project-launch']) == 1
    finally:
        process.terminate()
        process.wait(timeout=15)
        fixture.shutdown()
        thread.join()
        fixture.server_close()
