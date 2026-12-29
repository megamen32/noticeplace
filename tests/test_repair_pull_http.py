"""The outside repair worker pulls agent jobs over HTTP; Notice Place never calls it."""
import json
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest

from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler
from notification_center.repair_pull_store import issue_worker_token

DIAGNOSIS = 'gptadmin.agent:health-diagnosis'


@pytest.fixture
def api():
    root = Path(__file__).resolve().parents[1] / '.tmp'
    root.mkdir(exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root) as tmp:
        center = NotificationCenter(Path(tmp) / 'state.db', {
            'source': {'project': 'test', 'max_severity': 'emergency', 'principal_id': 'watchdog',
                       'verification_sources': ['probe']},
            'other-source': {'project': 'other', 'max_severity': 'emergency', 'principal_id': 'other-watchdog',
                             'verification_sources': ['probe']},
        })
        server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(center, 'health', 'mcp'))
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        token = issue_worker_token(center, 'fake-herder', ['test'])

        def call(path, body, bearer=token):
            request = urllib.request.Request(base + path, json.dumps(body).encode(), method='POST',
                                             headers={'Authorization': 'Bearer ' + bearer,
                                                      'Content-Type': 'application/json',
                                                      'Idempotency-Key': 'k:' + path})
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as error:
                return error.code, json.loads(error.read() or b'{}')
        try:
            yield center, call, token
        finally:
            server.shutdown()
            thread.join()


def incident(center, project='test', source='source', key='probe'):
    event = dict(schema='notify.event.v1', kind='incident', severity='notice', project=project, recipient='health',
                 title='Unavailable', body='Probe failed', dedup_key=key, event_type='health.degraded',
                 source_id='probe', host_id='host', signal_type='http', correlation_id='episode:' + key,
                 observed_at=100)
    incident_id = center.create_event(source, 'intake:' + key, event)['incident_id']
    with center._connection:
        center._schedule_delivery(incident_id, DIAGNOSIS, 'incident', time.time(),
                                  center._health_agent_delivery_target())
    return incident_id


SESSION = {'harness': 'opencode', 'id': 'session-1', 'base_url': 'https://herder.example'}


def test_full_loop_over_http(api):
    center, call, _ = api
    inc = incident(center)

    status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'k1'})
    assert status == 200, claimed
    job = claimed['job']
    assert job['kind'] == 'diagnosis' and job['project'] == 'test'
    assert job['incident']['id'] == inc and job['incident']['title'] == 'Unavailable'
    assert 'Unavailable' in job['prompt'] and job['lease_until'] > time.time()

    status, beat = call(f"/v1/repair-jobs/{job['job_id']}/heartbeat", {'request_key': 'k1', 'session': SESSION})
    assert status == 200, beat
    assert beat['lease_until'] >= job['lease_until']
    assert center.latest_health_agent_session(inc)['session_id'] == 'session-1'

    options = [{'id': 'restart', 'title': 'Перезапустить сервис'}, {'id': 'rollback', 'title': 'Откатить релиз'}]
    status, report = call(f"/v1/repair-jobs/{job['job_id']}/report",
                          {'request_key': 'k1', 'outcome': 'needs_owner', 'summary': 'Сервис упал после релиза',
                           'options': options})
    assert status == 200, report
    assert center.get_incident(inc)['state'] == 'open'
    assert call('/v1/repair-jobs/claim', {'request_key': 'k2'})[1]['job'] is None

    chosen = center.select_health_plan(inc, 'owner-choice', 'rollback', 'owner')
    assert chosen['remediation_delivery_id']

    status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'k3'})
    repair = claimed['job']
    assert repair['kind'] == 'repair' and repair['plan']['id'] == 'rollback'
    assert repair['plan']['title'] == 'Откатить релиз'
    assert repair['diagnosis']['summary'] == 'Сервис упал после релиза'
    assert 'Откатить релиз' in repair['prompt']

    assert call(f"/v1/repair-jobs/{repair['job_id']}/heartbeat", {'request_key': 'k3', 'session': SESSION})[0] == 200
    status, report = call(f"/v1/repair-jobs/{repair['job_id']}/report",
                          {'request_key': 'k3', 'outcome': 'done', 'summary': 'Откатил релиз'})
    assert status == 200, report
    assert report['incident_state'] == 'open'
    current = center.get_incident(inc)
    assert current['state'] == 'open'
    life = current['lifecycle']
    assert life['verification_state'] == 'due'

    check = center.record_source_check('source', inc, 'check-1', dict(
        request_id=life['request_id'], generation=life['generation'], observed_state='healthy',
        evidence_refs=['probe ok']))
    assert check['observed_state'] == 'healthy'
    assert center.get_incident(inc)['state'] == 'resolved'


def test_same_request_key_returns_the_same_job(api):
    center, call, _ = api
    incident(center, key='a')
    incident(center, key='b')
    first = call('/v1/repair-jobs/claim', {'request_key': 'same'})[1]['job']
    again = call('/v1/repair-jobs/claim', {'request_key': 'same'})[1]['job']
    assert first['job_id'] == again['job_id']
    other = call('/v1/repair-jobs/claim', {'request_key': 'next'})[1]['job']
    assert other['job_id'] != first['job_id']


def test_wrong_project_is_neither_offered_nor_reachable(api):
    center, call, _ = api
    incident(center, project='other', source='other-source', key='o')
    assert call('/v1/repair-jobs/claim', {'request_key': 'k'})[1]['job'] is None
    foreign = issue_worker_token(center, 'other-worker', ['other'])
    job = call('/v1/repair-jobs/claim', {'request_key': 'k'}, foreign)[1]['job']
    status, _ = call(f"/v1/repair-jobs/{job['job_id']}/report",
                     {'request_key': 'k', 'outcome': 'not_done', 'summary': 'x'})
    assert status == 403


def test_wrong_token_and_no_other_route(api):
    center, call, token = api
    incident(center)
    assert call('/v1/repair-jobs/claim', {'request_key': 'k'}, 'not-a-token')[0] == 401
    # The worker token opens nothing else.
    event = dict(schema='notify.event.v1', kind='incident', severity='notice', project='test',
                 recipient='health', title='x', body='x', dedup_key='worker-token')
    status, _ = call('/v1/events', event, token)
    assert status in (401, 403)
    # A consumer or source token does not open the worker API.
    assert call('/v1/repair-jobs/claim', {'request_key': 'k'}, 'source')[0] == 401
    stored = center._connection.execute('SELECT token_hash FROM repair_worker_tokens').fetchall()
    assert stored and all(token not in row[0] for row in stored)


def test_lease_expires_back_to_queue_once_then_did_not_finish(api):
    center, call, _ = api
    inc = incident(center)
    job = call('/v1/repair-jobs/claim', {'request_key': 'k1', 'lease_seconds': 60})[1]['job']
    from notification_center.repair_pull_store import expire_leases
    expire_leases(center, time.time() + 61)
    again = call('/v1/repair-jobs/claim', {'request_key': 'k2', 'lease_seconds': 60})[1]['job']
    assert again['job_id'] == job['job_id']
    expire_leases(center, time.time() + 61)
    assert call('/v1/repair-jobs/claim', {'request_key': 'k3'})[1]['job'] is None
    status = center._connection.execute('SELECT status FROM deliveries WHERE id=?', (job['job_id'],)).fetchone()[0]
    assert status == 'failed'
    notices = center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:repair.limit'", (inc,)).fetchone()[0]
    assert notices == 1
    # The old lease holder can no longer report.
    assert call(f"/v1/repair-jobs/{job['job_id']}/report",
                {'request_key': 'k2', 'outcome': 'done', 'summary': 'late'})[0] == 409


def test_expired_lease_with_a_started_session_is_not_retried(api):
    center, call, _ = api
    incident(center)
    job = call('/v1/repair-jobs/claim', {'request_key': 'k1', 'lease_seconds': 60})[1]['job']
    call(f"/v1/repair-jobs/{job['job_id']}/heartbeat", {'request_key': 'k1', 'session': SESSION})
    from notification_center.repair_pull_store import expire_leases
    expire_leases(center, time.time() + 61)
    assert call('/v1/repair-jobs/claim', {'request_key': 'k2'})[1]['job'] is None


def test_no_statement_runs_outside_the_store_lock(api):
    """One connection serves all threads: an unlocked read spoils a neighbour's statement."""
    center, call, _ = api
    incident(center)
    unlocked = []

    def seen(statement):
        if not center._lock._is_owned():
            unlocked.append(' '.join(statement.split())[:120])
    job = call('/v1/repair-jobs/claim', {'request_key': 'k1'})[1]['job']
    center._connection.set_trace_callback(seen)
    try:
        call('/v1/repair-jobs/claim', {'request_key': 'k1'})
        call(f"/v1/repair-jobs/{job['job_id']}/heartbeat", {'request_key': 'k1'})
        status, answer = call(f"/v1/repair-jobs/{job['job_id']}/report",
                              {'request_key': 'k1', 'outcome': 'done', 'summary': 'Готово', 'session': SESSION})
    finally:
        center._connection.set_trace_callback(None)
    assert status == 200, answer
    assert unlocked == []
