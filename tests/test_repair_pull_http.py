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


def test_owner_off_watch_report_closes_without_source_check_or_failure(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=[{'id': 'retire', 'title': 'Снять с наблюдения', 'off_watch': True}], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    center._connection.execute(
        "UPDATE deliveries SET status='sent', result_json=? WHERE incident_id=? AND delivery_key LIKE ?",
        (json.dumps({'chat_id': 'chat-1', 'message_id': 7}), inc, '%:repair.question:%'),
    )
    center.select_health_plan(inc, 'owner-choice', 'retire', 'telegram:42', trusted=True)
    repair = call('/v1/repair-jobs/claim', {'request_key': 'off-1'})[1]['job']
    status, answer = call(f"/v1/repair-jobs/{repair['job_id']}/report", {
        'request_key': 'off-1', 'outcome': 'off_watch', 'summary': 'Хост снят с наблюдения',
    })
    assert status == 200, answer
    current = center.get_incident(inc)
    assert current['state'] == 'resolved'
    assert current['operator_note'] == 'Снято с наблюдения по решению владельца'
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:source-check:%'", (inc,)
    ).fetchone()[0] == 0
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:repair.limit'", (inc,)
    ).fetchone()[0] == 0
    question_job_id = path.rsplit('/', 1)[1]
    question = center._connection.execute(
        "SELECT status FROM deliveries WHERE incident_id=? AND delivery_key LIKE ?", (inc, '%:repair.question:' + question_job_id)
    ).fetchone()
    assert question['status'] == 'cancelled'
    clear = center._connection.execute(
        "SELECT * FROM deliveries WHERE incident_id=? AND delivery_key LIKE ?", (inc, '%:repair.question.clear:%')
    ).fetchone()
    assert clear is not None
    from notification_center.incident_card import render
    from notification_center.health_workflow import TelegramHealthPlanCodec
    keyboard = render(center.delivery_payload(clear), TelegramHealthPlanCodec('fixture-secret-long-enough'))[1]
    assert not any('Снять с наблюдения' in button.get('text', '') for row in keyboard['inline_keyboard'] for button in row)


def test_off_watch_without_owner_selection_is_invalid(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=[{'id': 'retire', 'title': 'Снять с наблюдения'}], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    center.select_health_plan(inc, 'not-owner-choice', 'retire', 'worker')
    repair = call('/v1/repair-jobs/claim', {'request_key': 'off-2'})[1]['job']
    status, answer = call(f"/v1/repair-jobs/{repair['job_id']}/report", {
        'request_key': 'off-2', 'outcome': 'off_watch', 'summary': 'Хост снят с наблюдения',
    })
    assert status == 400
    assert 'owner' in answer['error']
    assert center.get_incident(inc)['state'] == 'open'


def test_off_watch_requires_the_selected_plan_flag(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=[{'id': 'retire', 'title': 'Снять с наблюдения'}], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    center.select_health_plan(inc, 'owner-choice', 'retire', 'telegram:42', trusted=True)
    repair = call('/v1/repair-jobs/claim', {'request_key': 'off-flag'})[1]['job']
    status, answer = call(f"/v1/repair-jobs/{repair['job_id']}/report", {
        'request_key': 'off-flag', 'outcome': 'off_watch', 'summary': 'Хост снят с наблюдения',
    })
    assert status == 400 and 'off_watch' in answer['error']
    assert center.get_incident(inc)['state'] == 'open'


def test_off_watch_rejects_client_actor_without_trusted_selection_source(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=[{'id': 'retire', 'title': 'Снять с наблюдения', 'off_watch': True}], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    center.select_health_plan(inc, 'client-choice', 'retire', 'telegram:42')
    repair = call('/v1/repair-jobs/claim', {'request_key': 'off-source'})[1]['job']
    status, answer = call(f"/v1/repair-jobs/{repair['job_id']}/report", {
        'request_key': 'off-source', 'outcome': 'off_watch', 'summary': 'Хост снят с наблюдения',
    })
    assert status == 400 and 'owner' in answer['error']
    assert center.get_incident(inc)['state'] == 'open'


def test_off_watch_mass_report_without_covers_all_releases_other_incident(api):
    center, call, _ = api
    lead = incident(center, key='mass-lead')
    other = incident(center, key='mass-other')
    path, body = diagnosed(call, options=[{'id': 'retire', 'title': 'Снять с наблюдения', 'off_watch': True}], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    center.select_health_plan(lead, 'owner-choice', 'retire', 'telegram:42', trusted=True)
    from notification_center import repair_batch as batch
    lead_delivery = center._connection.execute("SELECT * FROM deliveries WHERE incident_id=? AND channel=?", (lead, DIAGNOSIS)).fetchone()
    other_delivery = center._connection.execute("SELECT * FROM deliveries WHERE incident_id=? AND channel=?", (other, DIAGNOSIS)).fetchone()
    with center._connection:
        batch.join(center._connection, lead, [other_delivery], time.time())
    repair = call('/v1/repair-jobs/claim', {'request_key': 'mass-off'})[1]['job']
    status, answer = call(f"/v1/repair-jobs/{repair['job_id']}/report", {
        'request_key': 'mass-off', 'outcome': 'off_watch', 'summary': 'Снят только ведущий хост',
    })
    assert status == 200, answer
    assert center.get_incident(lead)['state'] == 'resolved'
    assert center.get_incident(other)['state'] == 'open'


def test_release_left_behind_keeps_group_for_unapplied_report(api):
    center, _, _ = api
    lead = incident(center, key='cutoff-lead')
    other = incident(center, key='cutoff-other')
    from notification_center import repair_batch as batch
    from notification_center.repair_pull_store import ensure_schema
    lead_delivery = center._connection.execute("SELECT * FROM deliveries WHERE incident_id=? AND channel=?", (lead, DIAGNOSIS)).fetchone()
    other_delivery = center._connection.execute("SELECT * FROM deliveries WHERE incident_id=? AND channel=?", (other, DIAGNOSIS)).fetchone()
    with center._connection:
        ensure_schema(center._connection)
        batch.join(center._connection, lead, [other_delivery], time.time())
        center._connection.execute("UPDATE incidents SET state='resolved' WHERE id=?", (lead,))
        center._connection.execute(
            "INSERT INTO repair_pull_leases(delivery_id,worker,request_key,lease_until,expiries,report_json,updated_at) VALUES(?,?,?,?,?,?,?)",
            (lead_delivery['id'], 'worker', 'cutoff', 0, 0, json.dumps({'outcome': 'off_watch'}), 0),
        )
        batch.release_left_behind(center._connection, time.time())
    assert center._connection.execute("SELECT 1 FROM repair_pull_members WHERE lead_incident=?", (lead,)).fetchone()


def test_sending_repair_question_clears_after_receipt(api):
    center, call, _ = api
    inc = incident(center, key='sending-question')
    path, body = diagnosed(call, options=[{'id': 'retire', 'title': 'Снять с наблюдения', 'off_watch': True}], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    center.select_health_plan(inc, 'owner-choice', 'retire', 'telegram:42', trusted=True)
    repair = call('/v1/repair-jobs/claim', {'request_key': 'sending-off'})[1]['job']
    question = center._connection.execute("SELECT * FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:repair.question:%'", (inc,)).fetchone()
    with center._connection:
        center._connection.execute("UPDATE deliveries SET status='sending', claimed_at=1, attempt=1 WHERE id=?", (question['id'],))
    from notification_center.repair_pull_store import dismiss_repair_questions
    dismiss_repair_questions(center, inc, time.time())
    center.complete_delivery(question['id'], 'reconciliation_pending', claimed_at=1, attempt=1,
                             result={'status': 'unknown'})
    center.complete_delivery(question['id'], 'sent', reconciliation=True,
                             result={'chat_id': 'chat-1', 'message_id': 9})
    assert center._connection.execute("SELECT 1 FROM deliveries WHERE delivery_key LIKE ?", (f"%:repair.question.clear:{question['id']}",)).fetchone()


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


def diagnosed(call, key='k1', **report):
    job = call('/v1/repair-jobs/claim', {'request_key': key})[1]['job']
    path = f"/v1/repair-jobs/{job['job_id']}"
    body = {'request_key': key, 'outcome': 'needs_owner', 'summary': 'Причина найдена',
            'options': [{'id': 'restart', 'title': 'Перезапустить'}], **report}
    return path, body


@pytest.mark.parametrize('count', [1, 2, 4])
def test_every_reported_option_becomes_a_button(api, count):
    from notification_center.health_workflow import TelegramHealthPlanCodec, health_plan_keyboard
    center, call, _ = api
    inc = incident(center)
    options = [{'id': f'way-{n}', 'title': f'Способ {n}'} for n in range(count)]
    path, body = diagnosed(call, options=options)
    assert call(path + '/report', body)[0] == 200
    plans = center.latest_health_plans(inc)
    rows = health_plan_keyboard(TelegramHealthPlanCodec('fixture-secret-long-enough'), inc, plans)['inline_keyboard']
    assert [row[0]['text'] for row in rows] == [o['title'] for o in options]


def test_longest_report_stays_readable_json(api):
    center, call, _ = api
    incident(center)
    options = [{'id': f'way-{n}', 'title': '"' * 180} for n in range(4)]
    path, body = diagnosed(call, options=options, summary='"' * 500)
    assert call(path + '/report', body)[0] == 200
    rows = center._connection.execute('SELECT result_json FROM deliveries WHERE id=?', (path.rsplit('/', 1)[1],)).fetchall()
    assert json.loads(rows[0][0])['report']['summary'] == '"' * 500


def test_longest_repair_report_stays_readable_json(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call)
    call(path + '/report', body)
    center.select_health_plan(inc, 'owner-choice', 'restart', 'owner')
    path, body = diagnosed(call, 'k2', outcome='not_done', summary='"' * 500,
                           options=[{'id': f'way-{n}', 'title': '"' * 180} for n in range(4)])
    assert call(path + '/report', body)[0] == 200
    row = center._connection.execute('SELECT result_json FROM deliveries WHERE id=?', (path.rsplit('/', 1)[1],)).fetchone()
    assert json.loads(row[0])['report']['summary'] == '"' * 500


@pytest.mark.parametrize('by_clock', [False, True])
def test_report_cut_off_before_it_took_effect_is_finished_later(api, monkeypatch, by_clock):
    from notification_center import repair_pull_store as store
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call)
    real = store._apply
    with monkeypatch.context() as broken:
        broken.setattr(store, '_apply', lambda *a, **k: (_ for _ in ()).throw(RuntimeError('power cut')))
        try:
            call(path + '/report', body)
        except Exception:
            pass
    assert not center.latest_health_plans(inc)
    assert store._apply is real
    if by_clock:
        assert store.finish_cut_off_reports(center, time.time()) == 0
        assert store.finish_cut_off_reports(center, time.time() + 61) == 1
        assert store.finish_cut_off_reports(center, time.time() + 122) == 0
    else:
        status, answer = call(path + '/report', body)
        assert status == 200 and answer['effect'] == 'plans', answer
    assert [p['plan_id'] for p in center.latest_health_plans(inc)] == ['restart']
    assert call(path + '/report', body)[1]['effect'] == 'plans'


def test_late_report_of_a_started_session_still_counts(api):
    from notification_center.repair_pull_store import expire_leases
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, outcome='done', options=[], summary='Починил')
    assert call(path + '/heartbeat', {'request_key': 'k1', 'session': SESSION})[0] == 200
    expire_leases(center, time.time() + 7200)
    status, answer = call(path + '/report', body)
    assert status == 200, answer
    assert center.get_incident(inc)['lifecycle']['verification_state'] == 'due'


def test_worker_gets_the_newest_owner_replies(api):
    center, call, _ = api
    inc = incident(center)
    path, _ = diagnosed(call)
    with center._lock, center._connection:
        for n in range(25):
            center._audit(inc, 'telegram_reply_recorded', 'owner', {'text': f'ответ {n}'})
    replies = call(path + '/heartbeat', {'request_key': 'k1'})[1]['operator_replies']
    assert [r['text'] for r in replies] == [f'ответ {n}' for n in range(5, 25)]
    assert len({r['id'] for r in replies}) == 20


def test_report_never_lands_in_the_next_holders_lease(api, monkeypatch):
    """The job changes hands between the lease check and the write of the report."""
    from notification_center import repair_pull_store as store
    center, call, _ = api
    incident(center)
    path, body = diagnosed(call)

    def job_changes_hands(*_):
        store.expire_leases(center, time.time() + 7200)
        assert call('/v1/repair-jobs/claim', {'request_key': 'k2'})[1]['job'] is not None
    monkeypatch.setattr(store, '_link_session', job_changes_hands)
    assert call(path + '/report', {**body, 'session': SESSION})[0] == 409
    assert call(path + '/report', {**body, 'request_key': 'k2', 'summary': 'Другая причина'})[0] == 200
