"""Old repair loops end silently after the update; fresh ones keep their limits."""
import json
import time

import pytest

from notification_center.incident_lifecycle import expire_verification_requests
from notification_center.repair_loop import expiry_speaks, attempt_counts

DIAGNOSIS = 'gptadmin.agent:health-diagnosis'
ROUTE = json.dumps({'route_id': 'noticeplace-direct-health-diagnosis', 'status': 'running'})
DAY = 86400


@pytest.fixture
def case():
    from test_incident_lifecycle import LifecycleTests
    case = LifecycleTests()
    case.setUp()
    yield case
    case.doCleanups()


def incident(center, event, n):
    return center.create_event('source', f'intake:{n}', dict(event, dedup_key=f'old:{n}', correlation_id=f'old:{n}'))['incident_id']


def add_diagnosis(center, incident_id, key, status, created):
    center._connection.execute(
        "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,claimed_at,created_at,updated_at,result_json,target_json)"
        " VALUES (?,?,?,?,?,?,1,?,?,?,?,'{}')",
        (key, incident_id, DIAGNOSIS, key, created, status, created if status != 'queued' else None, created, created,
         ROUTE if status != 'queued' else None))


def test_pure_decisions():
    now = 10 * DAY
    assert expiry_speaks(now - 3 * 3600, now)
    assert not expiry_speaks(now - DAY - 1, now)
    assert not expiry_speaks(None, now)
    assert attempt_counts(now - 7199, now)
    assert not attempt_counts(now - 7201, now)
    assert not attempt_counts(None, now)


def test_old_loops_stay_silent_and_new_incident_starts(case):
    center = case.center
    now = time.time()
    old = [incident(center, case.event, n) for n in range(300)]
    with center._connection:
        # Their own alarm cards were delivered long ago.
        center._connection.execute("UPDATE deliveries SET status='sent',created_at=?", (now - 40 * DAY,))
        for n, incident_id in enumerate(old):
            created = now - (2 + n % 50) * DAY
            add_diagnosis(center, incident_id, f'diag:{n}', ('sent', 'reconciliation_pending')[n % 2], created)
            if n % 10 == 0:
                add_diagnosis(center, incident_id, f'retry:{n}', 'queued', created + 60)
    for tick in range(100):
        at = now + tick
        expire_verification_requests(center, now=at, limit=20)
        assert not center.claim_due_deliveries(channel_group='agent', limit=50)
        messages = center.claim_due_deliveries(channel_group='message', limit=50)
        assert not messages, messages
    count = center._connection.execute
    assert count("SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchone()[0] == 0
    assert count("SELECT count(*) FROM deliveries WHERE delivery_key LIKE 'retry:%' AND status='queued'").fetchone()[0] == 0
    assert count("SELECT count(DISTINCT incident_id) FROM audit_events WHERE type='repair_loop_expired_silently'").fetchone()[0] == 300

    fresh = incident(center, case.event, 'fresh')
    with center._connection:
        key = center._schedule_delivery(fresh, DIAGNOSIS, 'incident', time.time())
    claimed = center.claim_due_deliveries(channel_group='agent')
    assert [row['id'] for row in claimed] == [key]


def test_fresh_loop_still_reports_expiry(case):
    center = case.center
    now = time.time()
    with center._connection:
        add_diagnosis(center, case.inc, 'diag:fresh', 'reconciliation_pending', now - 3 * 3600)
    expire_verification_requests(center, now=now)
    assert center._connection.execute("SELECT count(*) FROM deliveries WHERE delivery_key LIKE '%:repair.limit'").fetchone()[0] == 1


def test_stuck_loop_blocks_capacity_only_two_hours(case, monkeypatch):
    monkeypatch.setenv('NOTIFY_HERDER_CONCURRENCY', '1')
    center = case.center
    now = time.time()
    with center._connection:
        # Claimed before a restart and never finished: a live attempt for two hours.
        add_diagnosis(center, case.inc, 'diag:stuck', 'claimed', now - 600)
        center._connection.execute("UPDATE deliveries SET claimed_at=?, updated_at=? WHERE id='diag:stuck'", (now - 600, now - 600))
    other = incident(center, case.event, 'other')
    with center._connection:
        key = center._schedule_delivery(other, DIAGNOSIS, 'incident', now)
    assert not center.claim_due_deliveries(channel_group='agent', lease_seconds=DAY)
    with center._connection:
        center._connection.execute("UPDATE deliveries SET created_at=?, claimed_at=? WHERE id='diag:stuck'", (now - 7300, now - 7300))
        center._connection.execute("UPDATE deliveries SET due_at=? WHERE id=?", (now, key))
    assert [row['id'] for row in center.claim_due_deliveries(channel_group='agent', lease_seconds=DAY)] == [key]
