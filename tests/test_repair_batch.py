"""A mass failure goes out as one repair; a few incidents go one by one."""
import json
import time

import pytest

from notification_center import repair_batch as batch
from notification_center import repair_pull_store as store
from notification_center.repair_pull_store import authenticate, claim, expire_leases, heartbeat, report
from test_repair_pull_http import DIAGNOSIS, SESSION, api, incident  # noqa: F401


@pytest.mark.parametrize('ages,settle,expected', [
    ([], 120, False),
    ([119], 120, False),             # may still heal by itself
    ([121], 120, True),
    ([300, 10], 120, True),          # two are no mass failure
    ([300, 200, 10], 120, False),    # still growing
    ([300, 200, 61], 120, True),
    ([601, 200, 10], 120, True),     # never waits for ever
])
def test_ready(ages, settle, expected):
    assert batch.ready([1000 - a for a in ages], 1000, settle) is expected


def row(key='i:health:incident', channel=DIAGNOSIS, project='p'):
    return {'channel': channel, 'delivery_key': key, 'project': project}


def test_group_key():
    assert batch.group_key(row(), {}, DIAGNOSIS) == ('p', 'new')
    assert batch.group_key(row(channel='gptadmin.agent:health-remediation'), {}, DIAGNOSIS) is None
    again = row('i:x:source-check:a')
    assert batch.group_key(again, {'session_id': 's', 'harness': 'h'}, DIAGNOSIS) == ('p', 'session', 'h', 's')
    assert batch.group_key(again, {}, DIAGNOSIS) is None


def test_together():
    assert batch.together(('p', 'new'), [1, 2]) == []
    assert batch.together(('p', 'new'), [1, 2, 3]) == [2, 3]
    assert batch.together(('p', 'session', 'h', 's'), [1, 2]) == [2]
    assert batch.together(None, [1, 2, 3]) == []
    assert len(batch.together(('p', 'new'), list(range(99)))) == batch.MAX_LISTED - 1


def test_words():
    assert batch.brief([]) == ''
    text = batch.brief([{'title': 'Site A', 'severity': 'critical', 'source_id': 's', 'host_id': 'h'}])
    assert 'covers 2 incidents' in text and '- Site A (critical; s on h)' in text
    assert batch.shared_summary('x', []) == 'x'
    assert batch.shared_summary('x', ['A', 'B']) == 'Общий разбор 3 инцидентов, вместе с: A; B. x'
    assert batch.shared_summary('x', list('ABCDE')) == 'Общий разбор 6 инцидентов, вместе с: A; B; C и ещё 2. x'


@pytest.fixture
def storm(api):  # noqa: F811
    center, _, token = api
    ids = [incident(center, key=f'site-{n}') for n in range(4)]
    worker = authenticate(center, token)
    return center, worker, ids


def take(center, worker, key, now=None):
    return claim(center, worker, {'request_key': key, 'lease_seconds': 60}, now=now)


def checks(center):
    return {r[0] for r in center._connection.execute('SELECT incident_id FROM incident_verification_requests')}


def test_one_session_repairs_all_and_every_source_checks(storm):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    assert {job['incident']['id'], *(a['id'] for a in job['also'])} == set(ids)
    assert 'covers 4 incidents' in job['prompt']
    late = incident(center, key='site-late')
    assert take(center, worker, 'k2') is None
    report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'done', 'summary': 'router', 'session': SESSION})
    assert checks(center) == set(ids)
    assert take(center, worker, 'k3')['incident']['id'] == late


def test_waits_before_the_first_session(storm, monkeypatch):
    center, worker, _ = storm
    monkeypatch.setattr(batch, 'SETTLE_SECONDS', 120)
    assert take(center, worker, 'k1') is None
    assert len(take(center, worker, 'k2', time.time() + 130)['also']) == 3


def test_options_are_asked_once_and_the_plan_covers_all(storm):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'needs_owner', 'summary': 'disk full',
                                           'options': [{'id': 'clean', 'title': 'Очистить'}], 'session': SESSION})
    assert take(center, worker, 'k2') is None
    planned = center._connection.execute("SELECT DISTINCT incident_id FROM audit_events WHERE type='health.plans_attached'").fetchall()
    assert [r[0] for r in planned] == [job['incident']['id']]
    assert len(batch.members(center._connection, job['incident']['id'])) == 3


def test_first_incident_heals_while_the_plan_is_open(storm):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'needs_owner', 'summary': 'disk full',
                                           'options': [{'id': 'clean', 'title': 'Очистить'}], 'session': SESSION})
    with center._connection:
        center._transition(job['incident']['id'], 'resolved', 'test')
    again = take(center, worker, 'k2')
    assert {again['incident']['id'], *(a['id'] for a in again['also'])} == set(ids) - {job['incident']['id']}


def test_lost_worker_gives_all_back_once(storm):
    center, worker, ids = storm
    take(center, worker, 'k1')
    expire_leases(center, time.time() + 61)
    again = take(center, worker, 'k2')
    assert len(again['also']) == 3
    expire_leases(center, time.time() + 61)
    told = center._connection.execute("SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchone()[0]
    assert told == 1


def test_a_failed_joint_repair_names_every_incident_once(storm):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'not_done', 'summary': 'no access'})
    told = center._connection.execute("SELECT target_json FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchall()
    assert len(told) == 1 and 'Общий разбор 4 инцидентов' in json.loads(told[0][0])['health_outcome']['reason']
    marked = center._connection.execute("SELECT count(*) FROM audit_events WHERE type='repair_joint_stopped'").fetchone()[0]
    assert marked == 3 and take(center, worker, 'k2') is None


def queue_again(center, ids, session='s'):
    with center._connection:
        for i in ids:
            target = {**center._health_agent_delivery_target(), 'source_check_continuation': {
                'session_id': session, 'harness': 'opencode', 'attempt_id': 'a', 'evidence_refs': []}}
            center._schedule_delivery(i, DIAGNOSIS, 'source-check:a', time.time(), target)


def test_sources_that_still_fail_come_back_to_the_one_session(storm):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'done', 'summary': 'router', 'session': SESSION})
    queue_again(center, ids[:2])
    again = take(center, worker, 'k2')
    assert again['kind'] == 'continuation' and [a['id'] for a in again['also']] == [ids[1]]
    queue_again(center, ids[2:3])
    assert take(center, worker, 'k3') is None  # that session is at work


def test_a_late_report_still_counts_for_all(storm):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    heartbeat(center, worker, job['job_id'], {'request_key': 'k1', 'lease_seconds': 60, 'session': SESSION})
    expire_leases(center, time.time() + 61)
    report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'done', 'summary': 'router', 'session': SESSION})
    assert checks(center) == set(ids)


def test_a_report_cut_off_half_way_is_finished_though_one_healed(storm, monkeypatch):
    center, worker, ids = storm
    job = take(center, worker, 'k1')
    whole = store._finish_member
    monkeypatch.setattr(store, '_finish_member', lambda *_: (_ for _ in ()).throw(RuntimeError('cut off')))
    with pytest.raises(RuntimeError):
        report(center, worker, job['job_id'], {'request_key': 'k1', 'outcome': 'done', 'summary': 'router', 'session': SESSION})
    monkeypatch.setattr(store, '_finish_member', whole)
    healed = job['also'][0]['id']
    with center._connection:
        center._transition(healed, 'resolved', 'test')
    assert store.finish_cut_off_reports(center, time.time() + 61) == 1
    assert checks(center) == set(ids) - {healed}


@pytest.mark.parametrize('taken_before', [True, False])
def test_too_late_for_all_is_told_once(storm, taken_before):
    center, worker, _ = storm
    if taken_before:
        take(center, worker, 'k1')
    later = time.time() + 7300
    for n in range(5):
        assert take(center, worker, f'late-{n}', later) is None
    told = center._connection.execute("SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchone()[0]
    assert told == 1 and batch.joined_incidents(center._connection) == set()


def test_two_incidents_go_one_by_one(api):  # noqa: F811
    center, _, token = api
    incident(center, key='a'), incident(center, key='b')
    worker = authenticate(center, token)
    first, second = take(center, worker, 'k1'), take(center, worker, 'k2')
    assert 'also' not in first and 'also' not in second and first['job_id'] != second['job_id']
