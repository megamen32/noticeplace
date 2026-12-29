"""Review repairs for the repair loop: origin-only setup, deadlines, silent end, plain-http origins."""
import json
import os
import time
from unittest import mock

import pytest

from notification_center.gptadmin_agent import DirectHealthDiagnosisAdapter, DirectHealthRemediationAdapter
from notification_center.http_api import gptadmin_agent_jobs_from_environment
from notification_center import repair_loop
from notification_center.repair_loop import can_resume, expire

DIAGNOSIS = 'gptadmin.agent:health-diagnosis'
REMEDIATION = 'gptadmin.agent:health-remediation'
HOUR = 3600


@pytest.fixture
def case():
    from test_incident_lifecycle import LifecycleTests
    case = LifecycleTests()
    case.setUp()
    yield case
    case.doCleanups()


def incident(case, name):
    event = dict(case.event, dedup_key=name, correlation_id=name)
    return case.center.create_event('source', 'intake:' + name, event)['incident_id']


def insert(center, incident_id, key, channel, status, created, claimed=None):
    center._connection.execute(
        "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,claimed_at,created_at,updated_at,target_json)"
        " VALUES (?,?,?,?,?,?,1,?,?,?,'{}')",
        (key, incident_id, channel, key, created, status, claimed, created, created))


def count(center, sql, *args):
    return center._connection.execute(sql, args).fetchone()[0]


def test_origin_only_setup_registers_direct_adapters():
    with mock.patch.dict(os.environ, {'NOTIFY_HERDER_ORIGIN': 'http://herder'}, clear=True):
        jobs = gptadmin_agent_jobs_from_environment()
    assert isinstance(jobs['health-diagnosis'], DirectHealthDiagnosisAdapter)
    assert isinstance(jobs['health-remediation'], DirectHealthRemediationAdapter)
    with mock.patch.dict(os.environ, {}, clear=True):
        assert gptadmin_agent_jobs_from_environment() == {}


def test_overdue_remediation_is_cancelled_not_claimed(case, monkeypatch):
    monkeypatch.setenv('NOTIFY_HERDER_CONCURRENCY', '1')
    center = case.center
    old = time.time() - 3 * HOUR
    incidents = [incident(case, name) for name in ('a', 'b')]
    with center._connection:
        for name, incident_id in zip('ab', incidents):
            insert(center, incident_id, 'rem:' + name, REMEDIATION, 'queued', old)
    assert center.claim_due_deliveries(channel_group='agent') == []
    assert count(center, "SELECT count(*) FROM deliveries WHERE id LIKE 'rem:%' AND status='cancelled'") == 2


def test_plan_chosen_long_after_the_diagnosis_still_starts(case):
    center = case.center
    now = time.time()
    with center._connection:
        insert(center, case.inc, 'diag', DIAGNOSIS, 'sent', now - 6 * HOUR)
        insert(center, case.inc, 'rem', REMEDIATION, 'queued', now - 5)
    assert [d['id'] for d in center.claim_due_deliveries(channel_group='agent')] == ['rem']


def test_late_repair_has_its_own_two_hours(case):
    center = case.center
    now = time.time()
    with center._connection:
        insert(center, case.inc, 'diag', DIAGNOSIS, 'sent', now - 6 * HOUR)
        center._connection.execute("UPDATE deliveries SET result_json=? WHERE id='diag'",
                                   (json.dumps({'route_id': 'noticeplace-direct-health-diagnosis'}),))
        insert(center, case.inc, 'rem', REMEDIATION, 'sent', now - 600)
        expire(center, now, 10)
        assert can_resume(center, case.inc, now) is True
        center._connection.execute("UPDATE deliveries SET created_at=? WHERE id='rem'", (now - 3 * HOUR,))
        notices = "SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'"
        assert count(center, notices) == 0
        expire(center, now, 10)
        assert count(center, notices) == 1


def test_just_admitted_old_job_holds_a_slot(case, monkeypatch):
    monkeypatch.setenv('NOTIFY_HERDER_CONCURRENCY', '1')
    center = case.center
    now = time.time()
    running, fresh = incident(case, 'running'), incident(case, 'fresh')
    with center._connection:
        # Created long ago, admitted a moment ago: it runs now and holds the only slot.
        insert(center, running, 'rem:running', REMEDIATION, 'claimed', now - 3 * HOUR, now - 5)
        center._schedule_delivery(fresh, DIAGNOSIS, 'incident', now)
    assert center.claim_due_deliveries(channel_group='agent', lease_seconds=86400) == []


@pytest.mark.parametrize('age, notices', [(48 * HOUR, 0), (3 * HOUR, 1)])
def test_can_resume_uses_the_common_ending(case, age, notices):
    center = case.center
    now = time.time()
    with center._connection:
        insert(center, case.inc, 'diag', DIAGNOSIS, 'sent', now - age)
        assert can_resume(center, case.inc, now) is False
    assert count(center, "SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'") == notices
    assert count(center, "SELECT count(*) FROM audit_events WHERE type='repair_loop_expired_silently'") == 1 - notices


def test_already_silent_loop_gets_no_second_ending(case):
    center = case.center
    now = time.time()
    with center._connection:
        insert(center, case.inc, 'diag', DIAGNOSIS, 'sent', now - 48 * HOUR)
        center._connection.execute("UPDATE deliveries SET result_json=? WHERE id='diag'",
                                   (json.dumps({'route_id': 'noticeplace-direct-health-diagnosis'}),))
        expire(center, now, 20)
        can_resume(center, case.inc, now)
    assert count(center, "SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'") == 0
    assert count(center, "SELECT count(*) FROM audit_events WHERE type='repair_loop_expired_silently'") == 1


@pytest.mark.parametrize('value, allowed', [
    ('https://herder.example.com', True),
    ('https://203.0.113.7:8443', True),
    ('http://127.0.0.1:9000', True),
    ('http://[::1]:9000', True),
    ('http://localhost:9000', True),
    ('http://10.1.2.3', True),
    ('http://192.168.0.5:8080', True),
    ('http://herder', True),
    ('http://herder.agents.svc', True),
    ('http://herder.agents.svc.cluster.local:8080', True),
    ('http://herder.example.com', False),
    ('http://93.184.216.34', False),
    ('http://8.8.8.8:80', False),
    ('http://svc.example.com', False),
    ('ftp://herder', False),
    ('https://user@herder.example.com', False),
    ('https://herder.example.com/path', False),
])
def test_plain_http_only_inside_the_cluster(value, allowed):
    if allowed:
        assert repair_loop.herder_origin(value) == value
    else:
        with pytest.raises(ValueError, match='Herder origin'):
            repair_loop.herder_origin(value)


def test_remote_plain_http_error_names_the_reason():
    with pytest.raises(ValueError, match='https'):
        repair_loop.herder_origin('http://herder.example.com')
    assert repair_loop.herder_origin('') == ''
