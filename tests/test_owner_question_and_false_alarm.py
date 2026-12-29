"""29.12.2026: a question of the repair never reached the owner, and a finished session rang the phone."""
import json
import time
import urllib.error
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs

import pytest

from notification_center.health_workflow import TelegramHealthPlanCodec, plan_from_token, plan_token
from notification_center.http_api import TelegramActionCodec, TelegramSender
from notification_center.incident_lifecycle import expire_verification_requests
from notification_center.telegram_interactions import TelegramInteractionPoller
from test_repair_pull_http import SESSION, api, diagnosed, incident  # noqa: F401  (fixture)

OPTIONS = [{'id': 'restore', 'title': 'Восстановить сервис'},
           {'id': 'retire', 'title': 'Снять с наблюдения', 'off_watch': True}]


def questions(center, inc):
    return center._connection.execute(
        "SELECT * FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:telegram.main:repair.question:%'",
        (inc,)).fetchall()


def alarms(center):
    return center._connection.execute(
        "SELECT count(*) FROM incidents WHERE event_type='executor.launch_failed'").fetchone()[0]


def test_options_arrive_once_as_a_new_message_with_buttons(api):
    center, call, _ = api
    inc = incident(center)
    with center._lock, center._connection:
        center._connection.execute(
            "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,result_json,created_at,updated_at) "
            "VALUES('card',?,'telegram.main','first-card',1,'sent',1,?,1,1)", (inc, json.dumps({'chat_id': '-1001', 'message_id': 17})))
    path, body = diagnosed(call, options=OPTIONS, summary='Нет слушающего процесса', session=SESSION)
    assert call(path + '/report', body)[0] == 200
    assert call(path + '/report', body)[0] == 200  # a repeated report asks no second time
    row, = questions(center, inc)
    assert row['status'] == 'queued'

    sent = []

    def telegram(request, timeout=None):
        sent.append((request.full_url.rsplit('/', 1)[1], {k: v[0] for k, v in parse_qs(request.data.decode()).items()}))
        answer = BytesIO(json.dumps({'ok': True, 'result': {'message_id': 18, 'chat': {'id': -1001}}}).encode())
        answer.status = 200
        return answer
    sender = TelegramSender('token', '-1001', action_codec=TelegramActionCodec('fixture-secret-long-enough'),
                            severity_routes={'decisions': {'chat_id': '-1001'}}, center=center)
    with patch('urllib.request.urlopen', telegram):
        sender.send(center.delivery_payload(row))
    method, data = sent[0]
    assert method == 'sendMessage'  # an edit of the old card would make no sound
    assert data['disable_notification'] == 'false'
    assert 'Нет слушающего процесса' in data['text'] and 'Нужен ваш выбор' in data['text']
    buttons = [b['text'] for line in json.loads(data['reply_markup'])['inline_keyboard'] for b in line]
    assert buttons[:2] == [o['title'] for o in OPTIONS]


def test_off_watch_edits_the_separate_question_without_buttons(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=OPTIONS, summary='Проверил общий узел', session=SESSION)
    assert call(path + '/report', body)[0] == 200
    question, = questions(center, inc)
    with center._lock, center._connection:
        center._connection.execute(
            'UPDATE deliveries SET status="sent", result_json=? WHERE id=?',
            (json.dumps({'chat_id': '-1001', 'message_id': 18}), question['id']))
    center.select_health_plan(inc, 'owner-choice', 'retire', 'telegram:42', trusted=True)
    repair = call('/v1/repair-jobs/claim', {'request_key': 'off-question'})[1]['job']
    status, report = call(f"/v1/repair-jobs/{repair['job_id']}/report", {
        'request_key': 'off-question', 'outcome': 'off_watch', 'summary': 'Снял с наблюдения',
    })
    assert status == 200 and report['effect'] == 'off_watch', report
    clear = center._connection.execute(
        "SELECT * FROM deliveries WHERE delivery_key=?", (f'{inc}:telegram.main:repair.question.clear:{repair["job_id"]}',)
    ).fetchone()
    assert clear is not None and clear['status'] == 'queued'

    sent = []
    def telegram(request, timeout=None):
        sent.append((request.full_url.rsplit('/', 1)[1], {k: v[0] for k, v in parse_qs(request.data.decode()).items()}))
        answer = BytesIO(json.dumps({'ok': True, 'result': {'message_id': 18, 'chat': {'id': -1001}}}).encode())
        answer.status = 200
        return answer
    with patch('urllib.request.urlopen', telegram):
        _sender(center).send(center.delivery_payload(clear))
    assert sent[0][0] == 'editMessageText'
    assert json.loads(sent[0][1]['reply_markup'])['inline_keyboard'] == []


def test_a_session_that_ran_and_failed_is_no_launch_failure(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, outcome='not_done', options=[], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    assert alarms(center) == 0
    # The incident's own card still tells the owner.
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE incident_id=? AND delivery_key LIKE '%:repair.limit'", (inc,)).fetchone()[0] == 1


def test_a_worker_without_any_session_is_a_launch_failure(api):
    center, call, _ = api
    incident(center)
    path, body = diagnosed(call, outcome='not_done', options=[])
    assert call(path + '/report', body)[0] == 200
    assert alarms(center) == 1


@pytest.mark.parametrize('answered', [False, True])
def test_a_source_that_cannot_tell_wakes_no_second_repair(api, answered):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, outcome='done', options=[], session=SESSION)
    assert call(path + '/report', body)[0] == 200
    life = center.get_incident(inc)['lifecycle']
    if answered:
        center.record_source_check('source', inc, 'unknown', dict(
            request_id=life['request_id'], generation=life['generation'], observed_state='unknown', evidence_refs=['too old']))
    deadline = center._connection.execute('SELECT verification_deadline FROM incident_lifecycle WHERE incident_id=?', (inc,)).fetchone()[0]
    assert expire_verification_requests(center, now=deadline + 1)['expired'] == 1
    assert call('/v1/repair-jobs/claim', {'request_key': 'k2'})[1]['job'] is None
    assert center.get_incident(inc)['state'] == 'open'


LONG = [{'id': 'inspect_before_repair', 'title': 'Сначала найти штатный запуск'}, {'id': 'restore_edge_route', 'title': 'Переключить маршрут'}]


def _telegram(sent, refuse=lambda data: False):
    """Telegram as it is: button data over 64 bytes makes it refuse the whole message."""
    def telegram(request, timeout=None):
        data = {k: v[0] for k, v in parse_qs(request.data.decode()).items()}
        rows = json.loads(data['reply_markup']).get('inline_keyboard', [])
        if refuse(data) or any(len(b.get('callback_data', '').encode()) > 64 for row in rows for b in row):
            raise urllib.error.HTTPError(request.full_url, 400, 'Bad Request', {}, BytesIO(
                b'{"ok":false,"description":"Bad Request: BUTTON_DATA_INVALID"}'))
        sent.append(data)
        answer = BytesIO(json.dumps({'ok': True, 'result': {'message_id': 18, 'chat': {'id': -1001}}}).encode())
        answer.status = 200
        return answer
    return telegram


def _asked(api, options):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=options, summary='Общий разбор', session=SESSION)
    assert call(path + '/report', body)[0] == 200
    row, = questions(center, inc)
    return center, inc, center.delivery_payload(row)


def _sender(center):
    return TelegramSender('token', '-1001', action_codec=TelegramActionCodec('fixture-secret-long-enough'),
                          severity_routes={'decisions': {'chat_id': '-1001'}}, center=center)


def test_long_option_ids_fit_into_buttons_and_the_tap_finds_the_plan(api):
    """29.12.2026 23:35: thirteen sites were down and Telegram refused the question."""
    center, inc, payload = _asked(api, LONG)
    sent = []
    with patch('urllib.request.urlopen', _telegram(sent)):
        _sender(center).send(payload)
    button = json.loads(sent[0]['reply_markup'])['inline_keyboard'][0][0]
    assert button['text'] == LONG[0]['title']
    update = {'update_id': 1, 'callback_query': {'id': 'c', 'from': {'id': 42}, 'data': button['callback_data'],
              'message': {'message_id': 18, 'chat': {'id': -1001}, 'text': 'x'}}}
    codec = TelegramActionCodec('fixture-secret-long-enough')
    TelegramInteractionPoller(center, 'token', {'42'}, codec, health_plan_codec=TelegramHealthPlanCodec(codec.secret),
                              api=lambda method, data: {'ok': True, 'result': [update] if method == 'getUpdates' else True}).poll_once()
    assert center.latest_health_selection(inc)['plan_id'] == 'inspect_before_repair'


def test_a_refused_question_arrives_without_buttons(api):
    center, _, payload = _asked(api, OPTIONS)
    sent = []
    with patch('urllib.request.urlopen', _telegram(sent, lambda data: json.loads(data['reply_markup'])['inline_keyboard'])):
        _sender(center).send(payload)
    assert 'Общий разбор' in sent[0]['text'] and OPTIONS[0]['title'] in sent[0]['text']


def test_plan_token_keeps_short_ids_and_finds_long_ones():
    assert plan_token('restore') == 'restore'
    ids = ['restore', 'inspect_before_repair']
    assert [plan_from_token(plan_token(i), ids) for i in ids] == ids
    assert plan_from_token('unknown', ids) == 'unknown'
