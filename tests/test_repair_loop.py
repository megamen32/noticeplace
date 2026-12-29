"""Repair loop decisions over the durable queue; Herder pulls the jobs."""
import json
import time

import pytest

from notification_center.http_api import DeliveryWorker
from notification_center.repair_loop import claim_allowed, transition
from notification_center.repair_pull_store import claim, heartbeat, issue_worker_token, authenticate


@pytest.fixture
def loop():
    from tests.test_incident_lifecycle import LifecycleTests
    case = LifecycleTests()
    case.setUp()
    try:
        yield case
    finally:
        case.doCleanups()


def worker(center):
    return authenticate(center, issue_worker_token(center, 'loop-worker', ['test']))


def test_push_worker_never_takes_a_pulled_job(loop):
    center = loop.center
    with center._connection:
        center._schedule_delivery(loop.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time(),
                                  center._health_agent_delivery_target())
    assert center.claim_due_deliveries(channel_group='agent') == []
    assert [d for d in center.claim_due_deliveries() if d['channel'].startswith('gptadmin.agent:health')] == []


def test_repair_same_session_and_source_check(loop):
    center = loop.center
    pulled = worker(center)
    with center._connection:
        center._schedule_delivery(loop.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time(),
                                  center._health_agent_delivery_target())
    job = claim(center, pulled, {'request_key': 'one'})
    heartbeat(center, pulled, job['job_id'], {'request_key': 'one', 'session': {
        'harness': 'opencode', 'id': 'session', 'base_url': 'https://herder.example'}})
    request = center.record_work_finished('agent', loop.inc, 'finish:0',
                                          dict(attempt_id='0', session_id='session', harness='opencode'))
    center.record_source_check('source', loop.inc, 'check:0', dict(
        request_id=request['request_id'], generation=request['generation'], observed_state='degraded',
        evidence_refs=['connection refused']))
    assert center.get_incident(loop.inc)['state'] == 'open'
    # The continuation waits while the first job still runs, then is pulled.
    continuation = center._connection.execute(
        "SELECT * FROM deliveries WHERE delivery_key LIKE '%:source-check:0'").fetchone()
    assert not claim_allowed(center, continuation, time.time())


def test_bounds():
    assert transition('started', 1, 7200) == 'owner'
    assert transition('degraded', 3, 10) == 'owner'
    assert transition('healthy', 0, 0) == 'closed'


def test_capacity(loop, monkeypatch):
    monkeypatch.setattr('notification_center.repair_batch.MASS', 99)  # one by one
    center = loop.center
    pulled = worker(center)
    for n in range(3):
        event = dict(loop.event, dedup_key=str(n), correlation_id=str(n))
        incident = center.create_event('source', f'intake:{n}', event)['incident_id']
        with center._connection:
            for key in ('first', 'duplicate'):
                center._schedule_delivery(incident, 'gptadmin.agent:health-diagnosis', key, time.time())
    jobs = [claim(center, pulled, {'request_key': f'k{n}'}) for n in range(6)]
    taken = [job for job in jobs if job]
    assert len(taken) == len({job['incident']['id'] for job in taken}) == 2


def test_source_continuation_waits_for_pending_delivery(loop):
    center = loop.center
    now = time.time()
    with center._connection:
        previous = center._schedule_delivery(loop.inc, 'gptadmin.agent:health-remediation', 'previous', now)
        center._connection.execute("UPDATE deliveries SET status='reconciliation_pending' WHERE id=?", (previous,))
        continuation = center._schedule_delivery(loop.inc, 'gptadmin.agent:health-diagnosis', 'source-check:attempt', now)
        row = center._connection.execute('SELECT * FROM deliveries WHERE id=?', (continuation,)).fetchone()
    assert not claim_allowed(center, row, now)


def test_timeout_without_finish(loop):
    center = loop.center
    pulled = worker(center)
    with center._connection:
        center._schedule_delivery(loop.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time())
    job = claim(center, pulled, {'request_key': 'one', 'lease_seconds': 3600})
    heartbeat(center, pulled, job['job_id'], {'request_key': 'one', 'lease_seconds': 3600})
    from notification_center.incident_lifecycle import expire_verification_requests
    for _ in range(2):
        expire_verification_requests(center, now=time.time() + 7201)
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchone()[0] == 1
    assert center.get_incident(loop.inc)['state'] == 'open'


def test_herder_options_appear_on_one_card(loop):
    from notification_center.incident_card import render
    center = loop.center
    with center._connection:
        key = center._schedule_delivery(loop.inc, 'gptadmin.agent:health-diagnosis', 'incident', time.time())
        center._connection.execute("UPDATE deliveries SET status='sent',result_json=? WHERE id=?",
            (json.dumps({'result': {'next_steps': ['Откатить изменение', 'Заменить очередь']}}), key))
    for n in range(3):
        loop.check(loop.finish(str(n)), 'degraded')
    notice, = center.claim_due_deliveries(channel_group='message')
    text, _ = render(center.delivery_payload(notice))
    assert 'Откатить изменение' in text and 'Заменить очередь' in text
    assert DeliveryWorker  # the push worker stays for messages and calls
