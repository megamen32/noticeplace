import json
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from notification_center.gptadmin_agent import DirectHealthDiagnosisAdapter
from notification_center.http_api import DeliveryWorker
from notification_center.repair_loop import claim_allowed, herder_open, transition


@pytest.fixture
def loop(tmp_path, monkeypatch):
    from test_incident_lifecycle import LifecycleTests
    case = LifecycleTests()
    case.setUp()
    calls = []

    class Fake(BaseHTTPRequestHandler):
        def handle_request(self):
            assert self.headers['Authorization'] == 'Bearer test-token'
            body = json.loads(self.rfile.read(int(self.headers.get('Content-Length', 0))) or '{}')
            calls.append((self.path, body))
            if self.path == '/redirect':
                self.send_response(302)
                self.send_header('Location', '/leak')
                self.end_headers()
                return
            if self.path.endswith('/disarm'):
                reply = dict(ok=True, state=dict(disarmed=False, records=[dict(scope='*', forbidden=False)]),
                             nodes=[dict(hostId='server-'+h, status='confirmed') for h in ('100','44','88')])
            elif self.path.endswith('/project-launch'):
                assert 'model' not in body
                reply = dict(outcome='accepted', session_id='session', selected_harness='opencode',
                             model='fixture/test', cwd=str(tmp_path), operation_id=body['operation_id'],
                             project=body['project'], created=True)
            elif '/coordination/context?' in self.path:
                reply = dict(humanStopHeld=False)
            elif '/details' in self.path:
                reply = dict(session=dict(id='session', harness='opencode', cwd=str(tmp_path), model='fixture/test'))
            else:
                reply = dict(ok=True, enabled=True, admitted=True, sessionId='session')
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

        do_GET = do_POST = do_PUT = handle_request

    with HTTPServer(('127.0.0.1', 0), Fake) as server:
        origin = f'http://127.0.0.1:{server.server_port}'
        token = tmp_path / 'token'
        token.write_text('test-token')
        callback = tmp_path / 'callback'
        callback.write_text(json.dumps(dict(url=origin, token='executor')))
        callback.chmod(0o600)
        monkeypatch.setenv('NOTIFY_HERDER_ORIGIN', origin)
        monkeypatch.setenv('NOTIFY_HERDER_TOKEN_FILE', str(token))
        monkeypatch.setenv('GPTADMIN_HEALTH_CALLBACK_FILE', str(callback))
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            yield case, calls, origin
        finally:
            server.shutdown()
            thread.join()
            case.doCleanups()


@pytest.mark.parametrize('states', [('degraded','healthy'), ('degraded',)*3])
def test_repair_same_session(loop, states):
    case, calls, origin = loop
    center = case.center
    worker = DeliveryWorker(center, None, agent_jobs={'health-diagnosis': DirectHealthDiagnosisAdapter()})
    with center._connection:
        center._schedule_delivery(case.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time(), center._health_agent_delivery_target())
    for n, state in enumerate(states):
        delivery, = center.claim_due_deliveries(channel_group='agent')
        worker.deliver(delivery)
        receipt = json.loads(center._connection.execute('SELECT result_json FROM deliveries WHERE id=?', (delivery['id'],)).fetchone()[0])
        assert receipt['status'] == 'running', receipt
        assert receipt['agent_receipt']['session_id'] == 'session'
        if not n:
            from notification_center.core import ValidationError
            with pytest.raises(ValidationError, match='native session'):
                center.record_work_finished('agent', case.inc, 'wrong', dict(attempt_id='wrong', session_id='another', harness='opencode'))
        request = center.record_work_finished('agent', case.inc, f'finish:{n}', dict(attempt_id=str(n), session_id='session', harness='opencode'))
        assert center.get_incident(case.inc)['state'] == 'open'
        center.record_source_check('source', case.inc, f'check:{n}', dict(request_id=request['request_id'], generation=request['generation'], observed_state=state, evidence_refs=['connection refused']))
    if states[-1] == 'healthy':
        assert center.get_incident(case.inc)['state'] == 'resolved'
    else:
        from unittest.mock import Mock
        assert center.get_incident(case.inc)['state'] == 'open'
        sink = Mock(spec=['send'])
        sink.send.return_value = {'message_id': 1, 'chat_id': 'fixture'}
        notice, = center.claim_due_deliveries(channel_group='message')
        DeliveryWorker(center, sink).deliver(notice)
        sink.send.assert_called_once()
        assert not center.claim_due_deliveries()
    assert sum(path.endswith('/project-launch') for path, _ in calls) == 1
    resumes = [b for path, b in calls if path == '/api/sessions/opencode/session/resume']
    assert len(resumes) == len(states)-1
    assert all('connection refused' in b['message'] for b in resumes)


def test_no_redirect_or_other_origin(loop):
    _, calls, origin = loop
    with pytest.raises(urllib.error.HTTPError):
        herder_open(urllib.request.Request(origin + '/redirect'))
    with pytest.raises(ValueError):
        herder_open(urllib.request.Request(origin + '0/leak'))
    assert calls == [('/redirect', {})]


def test_bounds(loop, monkeypatch):
    case, calls, _ = loop
    center = case.center
    monkeypatch.setenv('NOTIFY_HERDER_ORIGIN', 'http://127.0.0.1:1')
    worker = DeliveryWorker(center, None, agent_jobs={'health-diagnosis': DirectHealthDiagnosisAdapter()})
    with center._connection:
        center._schedule_delivery(case.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time(), center._health_agent_delivery_target())
    for delay in (30, 120, None):
        delivery, = center.claim_due_deliveries(channel_group='agent', now_epoch=time.time()+200)
        worker.deliver(delivery)
        status, due = center._connection.execute('SELECT status,due_at FROM deliveries WHERE id=?',(delivery['id'],)).fetchone()
        assert not center.claim_due_deliveries(channel_group='agent')
        if delay:
            assert status == 'queued' and abs(due-time.time()-delay) < 2
        else:
            assert status == 'failed'
    assert not calls
    assert transition('started', 1, 7200) == 'owner'


def test_capacity(loop):
    case, _, _ = loop
    center = case.center
    for n in range(3):
        event = dict(case.event, dedup_key=str(n), correlation_id=str(n))
        incident = center.create_event('source', f'intake:{n}', event)['incident_id']
        with center._connection:
            for key in ('first', 'duplicate'):
                center._schedule_delivery(incident, 'gptadmin.agent:health-diagnosis', key, time.time())
    claimed = center.claim_due_deliveries(channel_group='agent')
    assert len(claimed) == len({row['incident_id'] for row in claimed}) == 2


def test_source_continuation_waits_for_pending_delivery(loop):
    case, _, _ = loop
    center = case.center
    now = time.time()
    with center._connection:
        previous = center._schedule_delivery(
            case.inc, 'gptadmin.agent:health-remediation', 'previous', now)
        center._connection.execute(
            "UPDATE deliveries SET status='reconciliation_pending' WHERE id=?", (previous,))
        continuation = center._schedule_delivery(
            case.inc, 'gptadmin.agent:health-diagnosis', 'source-check:attempt', now)
        row = center._connection.execute(
            'SELECT * FROM deliveries WHERE id=?', (continuation,)).fetchone()

    assert not claim_allowed(center, row, now)


def test_timeout_without_finish(loop):
    case, _, _ = loop
    center = case.center
    with center._connection:
        center._schedule_delivery(case.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time())
    delivery, = center.claim_due_deliveries(channel_group='agent')
    worker = DeliveryWorker(center, None, agent_jobs={'health-diagnosis': DirectHealthDiagnosisAdapter()})
    worker.deliver(delivery)
    from notification_center.incident_lifecycle import expire_verification_requests
    for _ in range(2):
        expire_verification_requests(center, now=time.time()+7201)
    assert center._connection.execute("SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchone()[0] == 1
    assert center.get_incident(case.inc)['state'] == 'open'


def test_no_check_does_not_close_on_success(loop):
    case, _, _ = loop
    center = case.center
    event = {k: v for k, v in case.event.items() if k in ('schema', 'project', 'kind', 'severity', 'title', 'recipient')}
    incident = center.create_event('source', 'untyped', dict(event, dedup_key='untyped'))['incident_id']
    with center._connection:
        key = center._schedule_delivery(incident, 'gptadmin.agent:health-diagnosis', 'incident', time.time())
    delivery, = center.claim_due_deliveries(delivery_id=key)
    worker = DeliveryWorker(center, None, agent_jobs={'health-diagnosis': DirectHealthDiagnosisAdapter()})
    worker.deliver(delivery)
    center.complete_delivery(key, 'sent', reconciliation=True, result={'status': 'succeeded'})
    current = center.get_incident(incident)
    assert current['state'] == 'open' and 'нет проверки' in current['repair_note']


def test_herder_options_appear_on_one_card(loop):
    from notification_center.incident_card import render
    case, _, _ = loop
    center = case.center
    with center._connection:
        key = center._schedule_delivery(case.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time())
        center._connection.execute("UPDATE deliveries SET status='sent',result_json=? WHERE id=?",
            (json.dumps({'result': {'next_steps': ['Откатить изменение', 'Заменить очередь']}}), key))
    for n in range(3):
        case.check(case.finish(str(n)), 'degraded')
    notice, = center.claim_due_deliveries(channel_group='message')
    text, _ = render(center.delivery_payload(notice))
    assert 'Откатить изменение' in text and 'Заменить очередь' in text
