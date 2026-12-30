from notification_center.open_incidents import incident_silence_seconds
from notification_center.retention import close_silent_incidents


def test_silence_timeout_is_pure_and_severity_based():
    assert [incident_silence_seconds(value) for value in
            ('debug', 'info', 'notice', 'important', 'critical', 'emergency')] == [
                86400, 86400, 86400, 3 * 86400, 14 * 86400, 14 * 86400]


def test_old_incident_with_check_question_repair_or_call_stays_open(tmp_path):
    db = _silence_center(tmp_path)._connection
    question = ("INSERT INTO human_requests(request_id,project,recipient,mode,message,choices_json,"
                "allowed_actors_json,state,created_at,incident_id,kind) "
                "VALUES (?,'demo','me','free','?','[]','[]',?,1,?,'user')")
    with db:
        db.executemany("INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,"
                       "occurrences,created_at,updated_at) VALUES (?,'demo','me','incident','notice','t','',?,'open',1,1,1)",
                       ((name, name) for name in ('plain', 'checked', 'question', 'repair', 'call')))
        db.execute("INSERT INTO incident_lifecycle(incident_id,generation,source_principal,metadata_json,group_key,source_id) "
                   "VALUES ('checked',1,'p','{}','g','')")
        db.execute(question, ('q', 'pending', 'question'))
        db.execute(question, ('r', 'resolved', 'call'))
        db.execute("INSERT INTO question_phone_calls(request_id,attempt_id,state,created_at,next_attempt_at) "
                   "VALUES ('r','a','queued',1,1)")
        db.execute("INSERT INTO deliveries(id,incident_id,channel,status,delivery_key,due_at,attempt,created_at,updated_at) "
                   "VALUES ('d','repair','gptadmin.agent:health-diagnosis','queued','d',1,1,1,1)")
    assert close_silent_incidents(db, now=1 + 2 * 86400, batch_size=20) == 1
    assert db.execute("SELECT id FROM incidents WHERE state='closed_silent'").fetchone()[0] == 'plain'


def test_silent_source_incident_is_unique_and_closes_after_answer(tmp_path):
    from notification_center.core import NotificationCenter
    from notification_center.source_silence import maintain_silent_sources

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
    center._connection.execute('UPDATE incident_lifecycle SET verification_due=1.0')
    center._connection.execute('UPDATE incidents SET created_at=1.0,last_signal_at=1.0')
    center._connection.commit()

    assert maintain_silent_sources(center, now=1 + 7 * 3600)['opened'] == 1
    assert maintain_silent_sources(center, now=1 + 7 * 3600)['opened'] == 0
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
    assert maintain_silent_sources(center, now=1 + 8 * 3600)['closed'] == 1
    assert center._connection.execute(
        "SELECT state FROM incidents WHERE event_type='health.source_silent'").fetchone()[0] == 'resolved'


def test_silence_plan_opens_updates_and_closes_without_a_page_limit():
    from notification_center.source_silence import silence_plan
    waiting = {(f's{n}', 'demo', 'owner'): n for n in range(1, 251)}
    alerts = {('s1', 'demo', 'owner'): 'inc_1', ('gone', 'demo', 'owner'): 'inc_gone'}
    plan = silence_plan(waiting, alerts)
    assert len(plan.opens) == 249
    assert plan.updates == (('inc_1', 1),)
    assert plan.closes == ('inc_gone',)


def _silence_center(tmp_path, sources=('probe',)):
    from notification_center.core import NotificationCenter
    return NotificationCenter(tmp_path / 'db', {
        'source': {'project': 'demo', 'max_severity': 'emergency', 'principal_id': 'probe',
                   'incident_role': 'verifier', 'verification_sources': list(sources)},
    }, default_quiet_hours=[])


def _silence_event(source):
    return dict(schema='notify.event.v1', kind='incident', severity='notice', project='demo',
                recipient='owner', title='Disk is full', body='', dedup_key=f'disk:{source}',
                event_type='health.degraded', source_id=source, host_id='host',
                signal_type='disk', correlation_id=f'disk:{source}')


def test_a_request_asked_again_does_not_hide_a_silent_source(tmp_path):
    from unittest.mock import patch
    from notification_center.incident_lifecycle import expire_verification_requests
    from notification_center.source_silence import maintain_silent_sources
    base = 1_800_000_000
    center = _silence_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=base):
        center.create_event('source', 'event:1', _silence_event('probe'))
    with center._connection:
        center._connection.execute("UPDATE incident_lifecycle SET attempt_state='work_finished'")
    later = base + 7 * 3600
    assert expire_verification_requests(center, now=later)['expired'] == 1
    assert maintain_silent_sources(center, now=later)['opened'] == 1
    assert expire_verification_requests(center, now=later + 600)['expired'] == 1
    assert maintain_silent_sources(center, now=later + 601)['closed'] == 0


def test_an_answer_closes_the_silence_alarm_of_that_source_at_once(tmp_path):
    from unittest.mock import patch
    from notification_center.source_silence import maintain_silent_sources
    base = 1_800_000_000
    center = _silence_center(tmp_path, ('probe', 'other'))
    ids = {}
    with patch('notification_center.core.time.time', return_value=base):
        for source in ('probe', 'other'):
            ids[source] = center.create_event('source', f'event:{source}', _silence_event(source))['incident_id']
    assert maintain_silent_sources(center, now=base + 7 * 3600)['opened'] == 2
    with center._connection:
        center._connection.execute('UPDATE incident_lifecycle SET verification_requested_at=?,verification_deadline=?',
                                   (base + 7 * 3600, base + 7 * 3600 + 300))
    life = center.get_incident(ids['probe'])['lifecycle']
    with patch('notification_center.core.time.time', return_value=base + 7 * 3600 + 5):
        center.record_source_check('source', ids['probe'], 'answer:1', dict(
            request_id=life['request_id'], generation=life['generation'], observed_state='unknown'))
    states = dict(center._connection.execute(
        "SELECT dedup_key,state FROM incidents WHERE event_type='health.source_silent'").fetchall())
    assert states == {'source-check-silent:probe': 'resolved', 'source-check-silent:other': 'open'}


def test_upgrade_counts_earlier_answers_before_calling_a_source_silent(tmp_path):
    base = 1_800_000_000
    from unittest.mock import patch
    from notification_center.source_silence import maintain_silent_sources
    center = _silence_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=base):
        center.create_event('source', 'event:1', _silence_event('probe'))
    with center._connection:
        center._connection.execute("UPDATE incident_lifecycle SET last_check_receipt_json='{}',verification_requested_at=?",
                                   (base + 7 * 3600,))
        center._connection.execute('ALTER TABLE incident_lifecycle DROP COLUMN last_check_at')
    center.close() if hasattr(center, 'close') else center._connection.close()
    center = _silence_center(tmp_path)
    assert maintain_silent_sources(center, now=base + 8 * 3600)['opened'] == 0
    assert maintain_silent_sources(center, now=base + 14 * 3600)['opened'] == 1


def test_a_word_about_one_incident_shows_the_source_is_alive(tmp_path):
    from unittest.mock import patch
    from notification_center.source_silence import maintain_silent_sources
    base = 1_800_000_000
    center = _silence_center(tmp_path)
    for moment, name in ((base, 'old'), (base + 8 * 3600, 'fresh')):
        with patch('notification_center.core.time.time', return_value=moment):
            center.create_event('source', f'event:{name}', {
                **_silence_event('probe'), 'dedup_key': name, 'correlation_id': name, 'signal_type': name})
    assert maintain_silent_sources(center, now=base + 9 * 3600)['opened'] == 0
    assert maintain_silent_sources(center, now=base + 15 * 3600)['opened'] == 1


def test_a_retired_source_gets_no_new_silence_alarm(tmp_path):
    from unittest.mock import patch
    from notification_center.source_silence import maintain_silent_sources
    base = 1_800_000_000
    center = _silence_center(tmp_path)
    with patch('notification_center.core.time.time', return_value=base):
        center.create_event('source', 'event:1', _silence_event('probe'))
    assert maintain_silent_sources(center, now=base + 15 * 86400)['opened'] == 0


def test_a_foreign_incident_with_the_alarm_key_is_an_ordinary_one(tmp_path):
    db = _silence_center(tmp_path)._connection
    with db:
        db.execute("INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,"
                   "created_at,updated_at) VALUES ('i','demo','me','incident','critical','t','',"
                   "'source-check-silent:probe','open',1,1,1)")
    assert close_silent_incidents(db, now=2) == 0


def test_mesh_store_gets_positional_parameters(tmp_path):
    """The mesh adapter turns parameters into a list, so a mapping would lose its values."""
    from notification_center.source_silence import maintain_silent_sources
    center = _silence_center(tmp_path)
    real, seen = center._connection, []

    class Mesh:
        def execute(self, sql, parameters=()):
            seen.append(type(parameters))
            return real.execute(sql, list(parameters))

        def __getattr__(self, name):
            return getattr(real, name)

        def __enter__(self):
            return real.__enter__()

        def __exit__(self, *error):
            return real.__exit__(*error)

    with real:
        real.execute("INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,"
                     "created_at,updated_at) VALUES ('i','demo','me','incident','notice','t','','k','open',1,1,1)")
    center._connection = Mesh()
    maintain_silent_sources(center, now=1 + 2 * 86400)
    assert close_silent_incidents(center._connection, now=1 + 2 * 86400) == 1
    assert dict not in seen
