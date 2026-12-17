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
HERDER_MODEL = 'minimax-coding-plan/MiniMax-M3.1-Flash'


def herder_launch_contract(body):
    message = body.get('message')
    facts = []
    if isinstance(message, str):
        for line in message.split('\n'):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                facts.append(value)
    policy = body.get('incident_session_policy')
    return (body.get('purpose') == 'noticeplace.health-analysis'
            and body.get('harness') == 'opencode' and body.get('model') == HERDER_MODEL
            and all(isinstance(body.get(k), str) and body[k].strip() and len(body[k]) <= limit
                    and not any(ord(c) < 32 or ord(c) == 127 for c in body[k])
                    for k, limit in (('project', 4096), ('cwd', 4096), ('operation_id', 512)))
            and isinstance(message, str) and bool(message.strip()) and len(message.encode()) <= 2 * 1024 * 1024
            and not any(ord(c) < 32 and c not in '\t\n\r' or ord(c) == 127 for c in message)
            and any(isinstance(f.get('id'), str) and f['id'].strip() and len(f['id']) <= 512
                    and not any(ord(c) < 32 or ord(c) == 127 for c in f['id']) for f in facts)
            and isinstance(policy, dict) and type(policy.get('enabled')) is bool
            and type(policy.get('ttlSeconds')) is int and 0 <= policy['ttlSeconds'] <= 2592000)


def test_readback_rejects_mismatched_identity_and_incomplete_terminal():
    from notification_center.gptadmin_agent import direct_diagnosis_readback
    identity = {'project': '/fixture/project', 'operation_id': 'operation'}
    previous = {'session_id': 'session', 'harness': 'opencode'}
    valid = {'schema_version': 1, 'canonical_project_key': '/fixture/project', 'operation_id': 'operation',
             'admission_state': 'admitted', 'execution_state': 'succeeded',
             'session': {'harness': 'opencode', 'id': 'session'}, 'result': {'text': 'done'}}
    for changed in ({'canonical_project_key': '/other'}, {'operation_id': 'other'},
                    {'schema_version': 2}, {'admission_state': 'unknown'},
                    {'session': {'harness': 'opencode', 'id': 'other'}},
                    {'execution_state': 'unknown'}, {'result': {}}, {'result': None}):
        result = direct_diagnosis_readback(identity, previous, {**valid, **changed})
        assert result['outcome'] == 'reconciliation_pending'
        assert result['status'] == 'unknown'


def test_uncanonical_or_conflicting_project_never_queries_herder():
    from unittest.mock import patch
    from notification_center.gptadmin_agent import DirectHealthDiagnosisAdapter
    for project, canonical in [('fixture', ''), ('/fixture/../other', ''),
                               ('/fixture/project', '/other/project')]:
        identity = {'project': project, 'operation_id': 'operation'}
        previous = {'agent_receipt': {**identity, 'canonical_project_key': canonical}}
        with patch('notification_center.gptadmin_agent.direct_diagnosis_identity', return_value=identity), \
             patch('urllib.request.urlopen') as request:
            result = DirectHealthDiagnosisAdapter().reconcile({}, 'key', previous)
        assert result == {'outcome': 'reconciliation_pending', 'status': 'unknown'}
        request.assert_not_called()


def test_admission_rejection_requires_exact_complete_nonconflicting_evidence():
    from notification_center.gptadmin_agent import direct_diagnosis_readback
    identity = {'project': '/fixture/project', 'operation_id': 'op'}
    evidence = {'harness': 'opencode', 'outcome': 'pre_admission_rejected', 'inputId': 'herder-launch:opencode:op',
                'at': 'start', 'atCompleted': 'end', 'delivery': 'not_attempted', 'created': False}
    response = {'schema_version': 1, 'canonical_project_key': identity['project'], 'operation_id': 'op',
                'admission_state': 'not_started', 'execution_state': 'unknown',
                'source': 'durable-attempt-log', 'evidence': [evidence]}
    result = direct_diagnosis_readback(identity, {}, response)
    assert result == {'outcome': 'failed', 'status': 'admission_failed',
                      'admission_failure': {'reason': 'pre_admission_rejected'}}
    for changed in ({'canonical_project_key': '/other'}, {'operation_id': 'other'},
                    {'source': 'other'}, {'execution_state': 'failed'}, {'session': {}},
                    {'evidence': []}, {'evidence': [evidence, evidence]},
                    {'evidence': [{**evidence, 'inputId': 'other'}]},
                    {'evidence': [{**evidence, 'atCompleted': ''}]},
                    {'evidence': [{**evidence, 'delivery': 'accepted'}]},
                    {'evidence': [{**evidence, 'created': True}]},
                    {'evidence': [{**evidence, 'sessionId': 'other'}]}):
        assert direct_diagnosis_readback(identity, {}, {**response, **changed})['status'] == 'unknown'
    assert direct_diagnosis_readback(identity, {'session_id': 'previous'}, response)['status'] == 'unknown'


@pytest.mark.parametrize(('lose_response', 'terminal', 'race', 'diagnostic'), [
    (False, 'succeeded', False, ''), (False, 'failed', False, ''),
    (True, 'succeeded', False, ''), (True, 'failed', False, ''),
    (True, 'admission_failed', False, ''),
    (True, 'succeeded', True, ''),
    (False, '', False, 'pre_request'), (True, '', False, 'transport'),
    (False, '', False, 'http_rejection'), (False, '', False, 'missing_callback'),
])
def test_direct_diagnosis_is_durable_and_nonterminal(tmp_path, lose_response, terminal, race, diagnostic):
    admitted = {}
    calls = []
    state = {'execution': 'admission_incomplete' if terminal == 'admission_failed' else 'running',
             'lookups': 0, 'policy_requests': 0}
    second_started, allow_second, second_replied = threading.Event(), threading.Event(), threading.Event()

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
                if diagnostic == 'pre_request':
                    self.send_response(503)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                self.reply({'ok': True, 'state': {'disarmed': False, 'records': [{'scope': '*', 'forbidden': False}]},
                            'nodes': [{'hostId': 'server-' + h, 'status': 'confirmed'} for h in ('100', '44', '88')]})
            elif self.path == '/api/automation/launch-policy':
                state['policy_requests'] += 1
                self.send_response(403)
                self.send_header('Content-Length', '0')
                self.end_headers()
            elif self.path.startswith('/api/automation/project-launch?'):
                from urllib.parse import parse_qs, urlsplit
                assert self.headers.get('Authorization') == 'Bearer fixture-token'
                query = parse_qs(urlsplit(self.path).query)
                key = (query['project'][0], query['operation_id'][0])
                assert key[0] == '/fixture/project'
                state['lookups'] += 1
                if diagnostic:
                    self.send_response(404)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                assert key in admitted
                if state['execution'].startswith('admission_'):
                    evidence = {'harness': 'opencode', 'outcome': 'pre_admission_rejected',
                                'inputId': 'herder-launch:opencode:' + key[1],
                                'at': '2026-12-17T09:11:09.817Z', 'atCompleted': '2026-12-17T09:11:09.832Z',
                                'delivery': 'not_attempted', 'created': False}
                    if state['execution'] == 'admission_incomplete':
                        evidence.pop('delivery')
                    if state['execution'] == 'admission_conflict':
                        evidence['created'] = True
                    entries = [evidence]
                    if state['execution'] == 'admission_mixed':
                        entries.append({**evidence, 'outcome': 'admission_unknown'})
                    self.reply({'schema_version': 1, 'canonical_project_key': key[0], 'operation_id': key[1],
                                'admission_state': 'not_started', 'execution_state': 'unknown',
                                'source': 'durable-attempt-log', 'evidence': entries})
                    return
                if race and state['lookups'] <= 2:
                    lookup = state['lookups']
                    if lookup == 1:
                        assert second_started.wait(9)
                    else:
                        second_started.set()
                        assert allow_second.wait(9)
                    response = {'schema_version': 1, 'canonical_project_key': key[0], 'operation_id': key[1],
                                'admission_state': 'admitted',
                                'execution_state': 'running' if lookup == 1 else 'succeeded',
                                'session': {'harness': 'opencode', 'id': 'session-A' if lookup == 1 else 'session-B'}}
                    if lookup == 2:
                        response['result'] = {'text': 'wrong session'}
                    self.reply(response)
                    if lookup == 2:
                        second_replied.set()
                    return
                if race:
                    self.reply({'schema_version': 1, 'canonical_project_key': key[0], 'operation_id': key[1],
                                'admission_state': 'admitted', 'execution_state': 'running',
                                'session': {'harness': 'opencode', 'id': 'session-A'}})
                    return
                if state['execution'] in ('404', '403', '503'):
                    self.send_response(int(state['execution']))
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if state['execution'] == 'malformed':
                    self.send_response(200)
                    self.send_header('Content-Length', '1')
                    self.end_headers()
                    self.wfile.write(b'{')
                    return
                result = {'schema_version': 1, 'canonical_project_key': key[0], 'operation_id': key[1],
                          'admission_state': 'admitted', 'execution_state': state['execution'],
                          'session': {'harness': 'opencode', 'id': admitted[key]}}
                if state['execution'] == 'mismatched':
                    result.update(execution_state='succeeded', operation_id='other', result={'text': 'wrong'})
                if state['execution'] == 'succeeded':
                    result['result'] = {'text': 'fixture success ' * 400}
                if state['execution'] == 'failed':
                    result['error'] = {'message': 'fixture failure'}
                self.reply(result)
            else:
                self.reply({'session': {'status': 'idle'}})

        def do_POST(self):
            raw = self.rfile.read(int(self.headers['Content-Length']))
            body = json.loads(raw)
            calls.append((self.path, body))
            if self.path == '/api/automation/project-launch':
                assert self.headers.get('Authorization') == 'Bearer fixture-token'
                if len(raw) > 2 * 1024 * 1024 or not herder_launch_contract(body):
                    self.send_response(400)
                    self.send_header('Content-Length', '0')
                    self.end_headers()
                    return
                if diagnostic == 'http_rejection':
                    body = b'{"error":"fixture-token must not be exposed"}'
                    self.send_response(403)
                    self.send_header('Content-Length', str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                key = (body['project'], body['operation_id'])
                admitted.setdefault(key, 'fixture-session')
                if lose_response:
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
                self.reply({'outcome': 'accepted', 'session_id': admitted[key], 'selected_harness': 'opencode',
                            'model': HERDER_MODEL, 'cwd': str(tmp_path),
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
    if diagnostic == 'missing_callback':
        callback.unlink()
    db = tmp_path / 'notice.sqlite'
    env = {**os.environ, 'NOTIFY_CENTER_DB': str(db), 'NOTIFY_CENTER_HOST': '127.0.0.1',
           'NOTIFY_CENTER_PORT': str(port), 'NOTIFY_CENTER_HEALTH_TOKEN': 'health', 'NOTIFY_MCP_TOKEN': 'mcp',
           'NOTIFY_CENTER_TOKENS_JSON': json.dumps({'source': {'project': '/fixture/project', 'max_severity': 'emergency',
                                                               'agent_jobs': ['health-diagnosis']}}),
           'NOTIFY_GPTADMIN_AGENT_JOBS_JSON': json.dumps({'health-diagnosis': {'url': 'http://127.0.0.1:1/webhooks/v1/unused', 'hmac_secret': 'unused'}}),
           'GPTADMIN_AGENT_JOBS_FILE': str(config), 'GPTADMIN_HEALTH_CALLBACK_FILE': str(callback),
           'NOTIFY_HEALTH_DIAGNOSIS_URL': f'http://127.0.0.1:{fixture.server_port}/api/sessions/new-or-resume',
           'NOTIFY_HEALTH_REMEDIATION_URL': f'http://127.0.0.1:{fixture.server_port}/api/sessions/new-or-resume',
           'NOTIFY_HEALTH_DIAGNOSIS_CWD': str(tmp_path), 'NOTIFY_CENTER_MESSAGE_WORKERS': '0',
           'NOTIFY_CENTER_CALL_WORKERS': '0', 'NOTIFY_MCP_HTTP_URL': ''}
    process = subprocess.Popen([sys.executable, 'bin/notify-center'], env=env, stdout=subprocess.DEVNULL)
    base = f'http://127.0.0.1:{port}'
    event = {'schema': 'notify.event.v1', 'kind': 'incident', 'project': '/fixture/project', 'recipient': 'me',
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
        if diagnostic not in ('pre_request', 'missing_callback'):
            assert len(launches) == 1
            assert launches[0].get('model') == HERDER_MODEL
            assert herder_launch_contract(launches[0])
            facts = json.loads(launches[0]['message'].splitlines()[-1])
            assert facts['id'] == created['incident_id']
        if diagnostic:
            expected = {'pre_request': {'stage': 'pre_request', 'error': 'owner_state_unavailable'},
                        'transport': {'stage': 'request', 'error': 'transport_uncertain'},
                        'http_rejection': {'stage': 'request', 'error': 'http_rejection', 'http_status': 403},
                        'missing_callback': {'stage': 'pre_request', 'error': 'local_failure',
                                             'component': 'callback', 'error_type': 'RuntimeError'}}
            read = urllib.request.Request(base + '/v1/incidents/' + created['incident_id'],
                                          headers={'Authorization': 'Bearer source'})
            with urllib.request.urlopen(read, timeout=2) as response:
                job = json.load(response)['diagnosis_jobs'][0]
            assert job['status'] == 'unknown' and job['delivery_status'] == 'reconciliation_pending'
            assert job['diagnostic'] == expected[diagnostic]
            assert 'fixture-token' not in json.dumps(job)
            assert len(launches) == (0 if diagnostic in ('pre_request', 'missing_callback') else 1)
            with urllib.request.urlopen(request, timeout=2) as response:
                assert json.load(response)['incident_id'] == created['incident_id']
            for _ in range(120):
                if state['lookups']:
                    break
                time.sleep(.1)
            assert state['lookups'] > 0
            time.sleep(.2)
            with urllib.request.urlopen(read, timeout=2) as response:
                job = json.load(response)['diagnosis_jobs'][0]
            assert job['status'] == 'unknown' and job['delivery_status'] == 'reconciliation_pending'
            assert job['diagnostic'] == expected[diagnostic]
            assert 'fixture-token' not in json.dumps(job)
            with sqlite3.connect(db) as connection:
                stored = connection.execute('SELECT result_json FROM deliveries WHERE id=?', (created['agent_job_delivery_id'],)).fetchone()[0]
            assert 'fixture-token' not in stored
            assert len([body for path, body in calls if path == '/api/automation/project-launch']) == len(launches)
            assert state['policy_requests'] == 0
            return
        assert len(launches) == 1 and len(admitted) == 1
        record = json.loads(row[1])
        assert row[0] == 'reconciliation_pending'
        assert record['status'] in (('unknown', 'running') if lose_response else ('running',)), (record, calls)
        assert record['agent_receipt']['project'] == '/fixture/project'
        assert record['agent_receipt']['operation_id'] == launches[0]['operation_id']
        assert record['agent_receipt'].get('session_id', '') in (('', 'fixture-session') if lose_response else ('fixture-session',))
        read = urllib.request.Request(base + '/v1/incidents/' + created['incident_id'],
                                      headers={'Authorization': 'Bearer source'})
        for _ in range(120):
            if state['lookups'] or state['policy_requests']:
                break
            time.sleep(.1)
        assert state['policy_requests'] == 0, 'optional launch-policy endpoint was requested'
        if race:
            assert second_started.wait(12), 'two readbacks did not overlap'
            for _ in range(60):
                time.sleep(.05)
                with urllib.request.urlopen(read, timeout=2) as response:
                    job = json.load(response)['diagnosis_jobs'][0]
                if job['session_id'] == 'session-A':
                    break
            assert job['session_id'] == 'session-A', job
            allow_second.set()
            assert second_replied.wait(3)
            time.sleep(1)
            with urllib.request.urlopen(read, timeout=2) as response:
                job = json.load(response)['diagnosis_jobs'][0]
            assert job['session_id'] == 'session-A' and job['delivery_status'] == 'reconciliation_pending', job
            assert job['status'] != 'succeeded' and 'result' not in job
            assert len([body for path, body in calls if path == '/api/automation/project-launch']) == 1
            assert state['policy_requests'] == 0
            return
        with urllib.request.urlopen(read, timeout=2) as response:
            job = json.load(response)['diagnosis_jobs'][0]
        assert job['status'] in (('unknown', 'running') if lose_response else ('running',)) and job['delivery_status'] == 'reconciliation_pending'
        assert job['operation_id'] == launches[0]['operation_id']
        assert job['session_id'] in (('', 'fixture-session') if lose_response else ('fixture-session',))
        with urllib.request.urlopen(request, timeout=2) as response:
            assert json.load(response)['incident_id'] == created['incident_id']
        time.sleep(1.2)
        assert len([body for path, body in calls if path == '/api/automation/project-launch']) == 1
        assert state['policy_requests'] == 0
        if not lose_response and terminal == 'succeeded':
            for bad in ('404', '403', '503', 'malformed', 'mismatched'):
                state['execution'] = bad
                before = state['lookups']
                for _ in range(120):
                    time.sleep(.1)
                    with urllib.request.urlopen(read, timeout=2) as response:
                        job = json.load(response)['diagnosis_jobs'][0]
                    if state['lookups'] > before and job['status'] == 'unknown':
                        break
                assert state['lookups'] > before and job['status'] == 'unknown', (bad, job)
                assert job['delivery_status'] == 'reconciliation_pending'
                assert len([body for path, body in calls if path == '/api/automation/project-launch']) == 1
        if terminal == 'admission_failed':
            for ambiguous in ('admission_conflict', 'admission_mixed'):
                state['execution'] = ambiguous
                before = state['lookups']
                for _ in range(120):
                    time.sleep(.1)
                    with urllib.request.urlopen(read, timeout=2) as response:
                        job = json.load(response)['diagnosis_jobs'][0]
                    if state['lookups'] > before and job['status'] == 'unknown':
                        break
                assert state['lookups'] > before and job['status'] == 'unknown'
                assert job['delivery_status'] == 'reconciliation_pending'
            state['execution'] = 'admission_rejected'
        else:
            state['execution'] = terminal
        for _ in range(120):
            time.sleep(.1)
            with urllib.request.urlopen(read, timeout=2) as response:
                job = json.load(response)['diagnosis_jobs'][0]
            if job['status'] == terminal:
                break
        assert job['status'] == terminal, job
        if terminal == 'admission_failed':
            assert job['delivery_status'] == 'failed' and job['session_id'] == ''
            assert job['admission_failure'] == {'reason': 'pre_admission_rejected'}
            assert 'result' not in job and 'error' not in job
            with urllib.request.urlopen(request, timeout=2) as response:
                assert json.load(response)['incident_id'] == created['incident_id']
            time.sleep(1.2)
            assert len([body for path, body in calls if path == '/api/automation/project-launch']) == 1
            assert state['policy_requests'] == 0
            return
        assert job['session_id'] == 'fixture-session'
        assert job['result' if terminal == 'succeeded' else 'error'] == (
            {'text': 'fixture success ' * 400} if terminal == 'succeeded' else {'message': 'fixture failure'})
        assert len([body for path, body in calls if path == '/api/automation/project-launch']) == 1
        assert state['policy_requests'] == 0
    finally:
        second_started.set()
        allow_second.set()
        process.terminate()
        process.wait(timeout=15)
        fixture.shutdown()
        thread.join()
        fixture.server_close()
