import sqlite3

from notification_center.open_incidents import incident_silence_seconds
from notification_center.retention import close_silent_incidents


def test_silence_timeout_is_pure_and_severity_based():
    assert [incident_silence_seconds(value) for value in
            ('debug', 'info', 'notice', 'important', 'critical', 'emergency')] == [
                86400, 86400, 86400, 3 * 86400, 14 * 86400, 14 * 86400]


def test_old_incident_with_check_question_repair_or_call_stays_open():
    db = sqlite3.connect(':memory:')
    db.row_factory = sqlite3.Row
    db.executescript('''
      CREATE TABLE incidents(id TEXT PRIMARY KEY,kind TEXT,severity TEXT,state TEXT,
        created_at REAL,updated_at REAL,project TEXT,resolved_at REAL,event_type TEXT,last_signal_at REAL);
      CREATE TABLE incident_lifecycle(incident_id TEXT,attempt_state TEXT,session_id TEXT);
      CREATE TABLE runtime_settings(key TEXT PRIMARY KEY,value TEXT,updated_at REAL);
      CREATE TABLE deliveries(id TEXT,incident_id TEXT,channel TEXT,status TEXT,created_at REAL,updated_at REAL,last_error TEXT);
      CREATE TABLE human_requests(request_id TEXT,incident_id TEXT,state TEXT,kind TEXT);
      CREATE TABLE question_phone_calls(request_id TEXT,incident_id TEXT,state TEXT);
    ''')
    for name in ('plain', 'checked', 'question', 'repair', 'call'):
        db.execute("INSERT INTO incidents VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)",
                   (name, 'incident', 'notice', 'open', 1, 1, 'demo'))
    db.execute("INSERT INTO incident_lifecycle VALUES ('checked',NULL,NULL)")
    db.execute("INSERT INTO human_requests VALUES ('q','question','pending','user')")
    db.execute("UPDATE human_requests SET incident_id='question' WHERE request_id='q'")
    db.execute("INSERT INTO deliveries VALUES ('r','repair','gptadmin.agent:health-diagnosis','queued',1,1,NULL)")
    db.execute("INSERT INTO question_phone_calls VALUES ('c','call','queued')")
    assert close_silent_incidents(db, now=1 + 2 * 86400, batch_size=20) == 1
    assert db.execute("SELECT id FROM incidents WHERE state='closed_silent'").fetchone()[0] == 'plain'


def test_silent_source_incident_is_unique_and_closes_after_answer(tmp_path):
    from notification_center.core import NotificationCenter
    from notification_center.incident_lifecycle import maintain_silent_sources

    center = NotificationCenter(tmp_path / 'db', {
        'source': {'project': 'demo', 'max_severity': 'emergency', 'principal_id': 'probe',
                   'incident_role': 'verifier', 'verification_sources': ['probe']},
        'agent': {'project': 'demo', 'max_severity': 'emergency', 'principal_id': 'agent',
                  'incident_role': 'executor'},
    }, default_quiet_hours=[])
    event = dict(schema='notify.event.v1', kind='incident', severity='notice', project='demo',
                 recipient='owner', title='Disk is full', body='', dedup_key='disk:1',
                 event_type='health.degraded', source_id='probe', host_id='host',
                 signal_type='disk', correlation_id='disk:1')
    incident_id = center.create_event('source', 'event:1', event)['incident_id']
    center._connection.execute('UPDATE incident_lifecycle SET verification_due=?,verification_requested_at=?', (1.0, 1.0))
    center._connection.commit()

    assert maintain_silent_sources(center, now=1 + 7 * 3600, limit=20)['opened'] == 1
    assert maintain_silent_sources(center, now=1 + 7 * 3600, limit=20)['opened'] == 0
    alert = center._connection.execute(
        "SELECT id,state,title,body FROM incidents WHERE event_type='health.source_silent'").fetchone()
    assert alert['state'] == 'open'
    assert 'Источник probe' in alert['title']
    assert '1' in alert['body']

    assert close_silent_incidents(center._connection, now=1 + 2 * 86400) == 0
    assert center._connection.execute(
        "SELECT state FROM incidents WHERE event_type='health.source_silent'").fetchone()[0] == 'open'

    center._connection.execute("UPDATE incident_lifecycle SET verification_state='healthy', verification_due=NULL WHERE incident_id=?", (incident_id,))
    center._connection.commit()
    assert maintain_silent_sources(center, now=1 + 8 * 3600, limit=20)['closed'] == 1
    assert center._connection.execute(
        "SELECT state FROM incidents WHERE event_type='health.source_silent'").fetchone()[0] == 'resolved'
