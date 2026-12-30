from unittest.mock import patch

from notification_center.core import NotificationCenter
from notification_center.source_silence import maintain_silent_sources
from notification_center.open_incidents import source_retired
from notification_center.retention import close_silent_incidents

DAY = 86400
BASE = 1_800_000_000
NOTE = 'Источник больше не работает, проверить некому'


def make_center(tmp_path):
    return NotificationCenter(tmp_path / 'db', {
        'source': {'project': 'demo', 'max_severity': 'emergency', 'principal_id': 'probe',
                   'verification_sources': ['probe']},
        'agent': {'project': 'demo', 'max_severity': 'emergency', 'principal_id': 'agent',
                  'incident_role': 'executor'},
    }, default_quiet_hours=[])


def health_event(**changes):
    return {**dict(schema='notify.event.v1', kind='incident', severity='emergency',
                   project='demo', recipient='owner', title='Service is down', body='',
                   dedup_key='service:1', event_type='health.degraded', source_id='probe',
                   host_id='host', signal_type='http', correlation_id='episode:1'), **changes}


def test_source_retired_pure_threshold():
    assert not source_retired(None, BASE)
    assert not source_retired(BASE, BASE + 14 * DAY - 1)
    assert source_retired(BASE, BASE + 14 * DAY)
    assert not source_retired(BASE, BASE + 13 * DAY)


def test_retired_source_closes_open_alarms_silently_with_note_then_speaks_again(tmp_path):
    center = make_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=BASE):
        original = center.create_event('source', 'event:1', health_event())['incident_id']
    assert maintain_silent_sources(center, now=BASE + 7 * 3600)['opened'] == 1
    events_before = center._connection.execute('SELECT count(*) FROM events').fetchone()[0]
    deliveries_before = center._connection.execute('SELECT count(*) FROM deliveries').fetchone()[0]

    assert close_silent_incidents(center._connection, now=BASE + 14 * DAY) == 2
    rows = center._connection.execute(
        "SELECT id,state,operator_note FROM incidents WHERE id=? OR event_type='health.source_silent'",
        (original,)).fetchall()
    assert {row['state'] for row in rows} == {'closed_silent'}
    assert {row['operator_note'] for row in rows} == {NOTE}
    assert center._connection.execute('SELECT count(*) FROM events').fetchone()[0] == events_before
    assert center._connection.execute('SELECT count(*) FROM deliveries').fetchone()[0] == deliveries_before
    assert center._connection.execute(
        "SELECT count(*) FROM resolution_events WHERE incident_id=?", (original,)).fetchone()[0] == 0

    with patch('notification_center.core.time.time', return_value=BASE + 15 * DAY):
        fresh = center.create_event('source', 'event:2', health_event())['incident_id']
    assert fresh != original
    assert center.get_incident(fresh)['state'] == 'open'
    assert center.get_incident(original)['state'] == 'closed_silent'


def test_recent_check_answer_keeps_retired_source_alarm_open(tmp_path):
    center = make_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=BASE):
        incident = center.create_event('source', 'event:1', health_event())['incident_id']
    life = center.get_incident(incident)['lifecycle']
    with patch('notification_center.core.time.time', return_value=BASE + 100):
        center.record_source_check('source', incident, 'answer:1', dict(
            request_id=life['request_id'], generation=life['generation'],
            observed_state='unknown'))
    assert close_silent_incidents(center._connection, now=BASE + 14 * DAY + 50) == 0
    assert center.get_incident(incident)['state'] == 'open'
    with center._connection:
        center._connection.execute("DELETE FROM runtime_settings WHERE key='incident_silence_cursor'")
    assert close_silent_incidents(center._connection, now=BASE + 15 * DAY) == 1
    assert center.get_incident(incident)['state'] == 'closed_silent'


def test_recent_event_keeps_retired_source_alarms_open(tmp_path):
    center = make_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=BASE):
        original = center.create_event('source', 'event:1', health_event())['incident_id']
    with patch('notification_center.core.time.time', return_value=BASE + 13 * DAY):
        fresh = center.create_event('source', 'event:2', health_event(
            dedup_key='service:2', correlation_id='episode:2'))['incident_id']
    assert close_silent_incidents(center._connection, now=BASE + 15 * DAY) == 0
    assert {center.get_incident(original)['state'], center.get_incident(fresh)['state']} == {'open'}


def test_open_owner_question_keeps_retired_source_alarm_open(tmp_path):
    center = make_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=BASE):
        incident = center.create_event('source', 'event:1', health_event())['incident_id']
    with center._connection:
        center._connection.execute(
            "INSERT INTO human_requests(request_id,project,recipient,mode,message,choices_json,"
            "allowed_actors_json,state,created_at,incident_id,kind) "
            "VALUES ('q','demo','owner','free','Which service?','[]','[]','pending',?,?,'user')",
            (BASE, incident))
    assert close_silent_incidents(center._connection, now=BASE + 15 * DAY) == 0
    assert center.get_incident(incident)['state'] == 'open'


def test_open_repair_and_call_keep_retired_source_alarm_open(tmp_path):
    for kind in ('repair', 'call'):
        center = make_center(tmp_path / kind)
        with patch('notification_center.core.time.time', return_value=BASE):
            incident = center.create_event('source', 'event:1', health_event())['incident_id']
        with center._connection:
            if kind == 'repair':
                center._schedule_delivery(incident, 'gptadmin.agent:health-diagnosis', 'job', BASE)
            else:
                center._connection.execute(
                    "INSERT INTO human_requests(request_id,project,recipient,mode,message,choices_json,"
                    "allowed_actors_json,state,created_at,incident_id,kind) "
                    "VALUES ('q','demo','owner','free','Which service?','[]','[]','resolved',?,?,'user')",
                    (BASE, incident))
                center._connection.execute(
                    "INSERT INTO question_phone_calls(request_id,attempt_id,state,created_at,next_attempt_at) "
                    "VALUES ('q','a','queued',?,?)", (BASE, BASE))
        assert close_silent_incidents(center._connection, now=BASE + 15 * DAY) == 0
        assert center.get_incident(incident)['state'] == 'open'


def test_unfinished_incident_call_keeps_retired_source_alarm_open(tmp_path):
    center = make_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=BASE):
        incident = center.create_event('source', 'event:1', health_event())['incident_id']
    with center._connection:
        center._schedule_delivery(incident, 'matrix.call', 'room', BASE)
        center._connection.execute("UPDATE deliveries SET status='reconciliation_pending' WHERE channel='matrix.call'")
    assert close_silent_incidents(center._connection, now=BASE + 15 * DAY) == 0
    assert center.get_incident(incident)['state'] == 'open'


def test_unreadable_measurement_time_does_not_stop_maintenance(tmp_path):
    center = make_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=BASE):
        incident = center.create_event('source', 'event:1', health_event())['incident_id']
    life = center.get_incident(incident)['lifecycle']
    with patch('notification_center.core.time.time', return_value=BASE + 100):
        center.record_source_check('source', incident, 'answer:1', dict(
            request_id=life['request_id'], generation=life['generation'],
            observed_state='unknown', observed_at='garbage'))
    assert close_silent_incidents(center._connection, now=BASE + 15 * DAY) == 1
