"""Maintenance must stay short on a big, busy database."""
import sqlite3
import time
from contextlib import contextmanager

import pytest

from notification_center.core import NotificationCenter
from notification_center.maintenance_clock import FIRST_BATCH, MAX_BATCH, next_batch
from notification_center.retention import RetentionWorker


@pytest.mark.parametrize('size,seconds,expected', [
    (100, 0.01, 200), (100, 0.2, 100), (100, 0.4, 50), (100, 300, 25),
    (1, 300, 1), (MAX_BATCH, 0.01, MAX_BATCH)])
def test_page_follows_the_time_the_last_one_took(size, seconds, expected):
    assert next_batch(size, seconds) == expected


@pytest.fixture
def center(tmp_path):
    center = NotificationCenter(tmp_path / 'notice.db', {'p': {'project': 'qa', 'max_severity': 'critical'}})
    yield center
    center._connection.close()


def noise(center, count):
    with center._connection as db:
        db.executemany('INSERT INTO audit_events(id,type,payload_json,created_at) VALUES(?,?,?,?)',
                       [(f'n-{i:06}', 'delivery_reconciliation_pending', '{}', 1000 + i) for i in range(count)])


def left(center):
    return center._connection.execute(
        "SELECT count(*) FROM audit_events WHERE type='delivery_reconciliation_pending'").fetchone()[0]


@contextmanager
def work_budget(db, steps):
    """Fail a statement that runs more than ``steps`` virtual machine steps."""
    used = 0

    def guard():
        nonlocal used
        used += 1000
        return used > steps
    db.set_progress_handler(guard, 1000)
    try:
        yield
    except sqlite3.OperationalError as error:
        raise AssertionError('One small page read the whole history') from error
    finally:
        db.set_progress_handler(None, 0)


def test_one_page_does_not_read_the_whole_backlog_of_noise(center):
    noise(center, 20000)
    with work_budget(center._connection, 60000):
        RetentionWorker(center._connection, batch_size=10).run_batch(now=2_000_000_000, dry_run=False)
    assert 19980 <= left(center) <= 19990


def test_one_page_does_not_read_the_whole_history_of_closed_incidents(center):
    """Live on 29.12: the count started from every closed incident and read all its rows."""
    incident = center.create_event('p', 'old-1', {
        'schema': 'notify.event.v1', 'kind': 'notification', 'project': 'qa', 'recipient': 'owner',
        'severity': 'notice', 'title': 'old', 'body': 'old', 'dedup_key': 'old',
    })['incident_id']
    with center._connection as db:
        db.execute("UPDATE incidents SET state='resolved' WHERE id=?", (incident,))
        db.executemany('INSERT INTO audit_events(id,incident_id,type,payload_json,created_at) VALUES(?,?,?,?,?)',
                       [(f'h-{i:06}', incident, 'ordinary', '{}', 1000 + i) for i in range(60000)])
        db.execute("DELETE FROM deliveries")
    with work_budget(center._connection, 100000):
        result = RetentionWorker(center._connection, batch_size=200).run_batch(now=2_000_000_000, dry_run=False)
    assert result.deleted == 200


def test_a_slow_disk_shrinks_the_page_and_the_backlog_still_drains(center, monkeypatch):
    noise(center, 500)
    real, sizes = RetentionWorker.run_batch, []

    def slow(self, **options):
        sizes.append(self.batch_size)
        if len(sizes) == 1:
            time.sleep(0.6)
        return real(self, **options)
    monkeypatch.setattr(RetentionWorker, 'run_batch', slow)
    for _ in range(12):
        center.run_history_retention_tick()
        center._maintenance_clock.slice_due = 0
    assert sizes[:2] == [FIRST_BATCH, FIRST_BATCH // 2]
    assert left(center) == 0
