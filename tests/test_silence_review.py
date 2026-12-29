"""Silent closing review: card family, deliveries, late finish, signal time, races.

No network/device/provider. Expected 5s/emergency 50s, CPU1/RAM512MiB.
"""
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from notification_center.core import NotificationCenter
from notification_center.open_incidents import console_overview, incident_end
from notification_center.retention import close_silent_incidents

DAY = 86400
EVENT = dict(schema='notify.event.v1', project='demo', recipient='me', kind='incident',
             severity='critical', title='Сервис недоступен', body='Проверка', dedup_key='svc')


@pytest.fixture
def center(tmp_path):
    value = NotificationCenter(tmp_path / 'db', {'p': dict(project='demo', max_severity='emergency')},
                               default_quiet_hours=[])
    yield value
    value._connection.close()


def created_days_ago(center, days, key='k', event=EVENT):
    with patch('notification_center.core.time.time', return_value=time.time() - days * DAY):
        return center.create_event('p', key, dict(event))['incident_id']


def state(center, incident_id):
    return center.get_incident(incident_id)['state']


def test_returning_signal_never_joins_a_silently_closed_card_family(center):
    family = dict(EVENT, severity='emergency', event_type='health.degraded', signal_type='service-down')

    def episode(host):
        return center.create_event('p', host, dict(family, source_id='host:' + host, host_id=host,
                                                   correlation_id=host + '-episode'))['incident_id']

    original = episode('a')
    sibling = episode('b')
    assert center.telegram_card_owner(sibling) == original
    with center._connection:
        center._connection.execute("UPDATE incidents SET state='closed_silent',resolved_at=? WHERE id IN (?,?)",
                                   (time.time(), original, sibling))
    fresh = episode('c')
    assert center.telegram_card_owner(fresh) == fresh


def test_silent_close_cancels_unsent_deliveries_and_reserve_refuses_closed_incident(center):
    incident = created_days_ago(center, 8)
    queued = center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE incident_id=? AND status='queued'", (incident,)).fetchone()[0]
    assert queued
    assert close_silent_incidents(center._connection, now=time.time()) == 1
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE incident_id=? AND status IN ('queued','claimed')",
        (incident,)).fetchone()[0] == 0
    other = center.create_event('p', 'other', dict(EVENT, dedup_key='other'))
    claim = center.claim_due_deliveries(delivery_id=other['initial_delivery_id'])[0]
    with center._connection:
        center._connection.execute("UPDATE incidents SET state='closed_silent' WHERE id=?", (other['incident_id'],))
    assert not center.reserve_delivery_send(claim['id'], claim['claimed_at'], claim['attempt'])
    assert center._connection.execute("SELECT status FROM deliveries WHERE id=?",
                                      (claim['id'],)).fetchone()[0] == 'cancelled'


def test_work_finished_after_silent_close_returns_terminal_result(tmp_path):
    common = dict(project='project', max_severity='emergency', incident_role='verifier',
                  verification_owned_sources=True)
    tokens = {'one': dict(common, principal_id='one', verification_sources=['dynamic:video']),
              'executor': dict(common, principal_id='executor', incident_role='executor')}
    center = NotificationCenter(tmp_path / 'db', tokens)
    event = dict(schema='notify.event.v1', kind='incident', severity='notice', project='project',
                 recipient='health', title='Failure', body='Failure', dedup_key='first',
                 event_type='health.degraded', source_id='dynamic:video', host_id='host',
                 signal_type='service', correlation_id='episode')
    incident = center.create_event('one', 'first', event)['incident_id']
    with center._connection:
        center._connection.execute("UPDATE incidents SET state='closed_silent',resolved_at=? WHERE id=?",
                                   (time.time(), incident))
    result = center.record_work_finished('executor', incident, 'finish',
                                         dict(attempt_id='one', session_id='session', harness='codex'))
    assert result['verification_state'] == 'terminal'
    assert result['incident_state'] == 'closed_silent'
    assert center._connection.execute("SELECT count(*) FROM incident_verification_requests").fetchone()[0] == 0
    center._connection.close()


def test_acknowledge_is_not_a_new_signal(center):
    incident = created_days_ago(center, 8)
    center.acknowledge(incident, 'owner')
    overview = console_overview(center, now=time.time())['open_incident_overview']
    assert incident not in [row['id'] for row in overview['broken']]
    assert close_silent_incidents(center._connection, now=time.time()) == 1
    assert state(center, incident) == 'closed_silent'


def test_repeat_is_a_new_signal_for_silence(center):
    incident = created_days_ago(center, 8)
    center.create_event('p', 'again', dict(EVENT))
    assert close_silent_incidents(center._connection, now=time.time()) == 0
    assert state(center, incident) == 'open'


def test_urgent_notification_keeps_the_ordinary_silence_limit():
    for severity in ('critical', 'emergency'):
        row = dict(state='open', severity=severity, kind='notification', updated_at=10)
        assert incident_end(row, now=10 + 2 * DAY) is None
    assert incident_end(dict(state='open', severity='notice', kind='notification', updated_at=10),
                        now=10 + 2 * DAY) == 'затихло'


def test_weekly_summary_counts_every_repair(center, monkeypatch):
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    now = time.time()
    with center._connection:
        center._connection.executemany(
            "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,"
            "created_at,updated_at,resolved_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ((f'r{n}', 'demo', 'me', 'incident', 'notice', f'Ремонт {n}', '', f'r{n}', 'resolved', 1,
              now - 3600, now - 60, now - 60) for n in range(501)))
    week = console_overview(center, now=now)['owner_week']
    assert week['resolved_count'] == 501
    assert week['average_repair_minutes'] == 59.0


def test_weekly_causes_count_signals_not_agent_progress(center, monkeypatch):
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    incident = center.create_event('p', 'one', dict(EVENT))['incident_id']
    center.record_health_update(incident, 'session', 'health.diagnosis_session_started', {'status': 'running'})
    assert console_overview(center, now=time.time())['owner_week']['repeated'] == []
    center.create_event('p', 'two', dict(EVENT))
    assert console_overview(center, now=time.time())['owner_week']['repeated'][0]['count'] == 2


def agent_job(center, incident, created_at):
    delivery = center._schedule_delivery(incident, 'gptadmin.agent:health-diagnosis', 'job', time.time())
    with center._connection:
        center._connection.execute("UPDATE deliveries SET status='sending',created_at=? WHERE id=?",
                                   (created_at, delivery))
    return delivery


def test_running_agent_job_holds_silence_until_its_time_limit(center):
    incident = created_days_ago(center, 8)
    agent_job(center, incident, time.time() - 3600)
    assert close_silent_incidents(center._connection, now=time.time()) == 0
    assert state(center, incident) == 'open'
    stale = created_days_ago(center, 8, key='stale', event=dict(EVENT, dedup_key='stale'))
    agent_job(center, stale, time.time() - 2 * DAY)
    with center._connection:
        center._connection.execute("DELETE FROM runtime_settings WHERE key='incident_silence_cursor'")
    assert close_silent_incidents(center._connection, now=time.time()) == 1
    assert state(center, stale) == 'closed_silent'


class _Racing:
    """Lets a new signal land between the read of the page and the write."""

    def __init__(self, connection, signal):
        self.connection, self.signal, self.fired = connection, signal, False

    def execute(self, sql, params=()):
        cursor = self.connection.execute(sql, params)
        if not self.fired and sql.lstrip().startswith('SELECT i.id'):
            self.fired = True
            rows = cursor.fetchall()
            self.signal()
            return _Rows(rows)
        return cursor

    def __enter__(self):
        return self.connection.__enter__()

    def __exit__(self, *args):
        return self.connection.__exit__(*args)


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def fetchall(self):
        return self.rows


def test_signal_between_read_and_write_keeps_incident_open(center):
    incident = created_days_ago(center, 8)
    racing = _Racing(center._connection, lambda: center.create_event('p', 'race', dict(EVENT)))
    assert close_silent_incidents(racing, now=time.time()) == 0
    assert racing.fired
    assert state(center, incident) == 'open'
