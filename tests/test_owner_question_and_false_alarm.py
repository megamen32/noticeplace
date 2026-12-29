"""29.12.2026: a question of the repair never reached the owner, and a finished session rang the phone."""
import json
import time
from io import BytesIO
from unittest.mock import patch
from urllib.parse import parse_qs

import pytest

from notification_center.http_api import TelegramActionCodec, TelegramSender
from notification_center.incident_lifecycle import expire_verification_requests
from test_repair_pull_http import SESSION, api, diagnosed, incident  # noqa: F401  (fixture)

OPTIONS = [{'id': 'restore', 'title': 'Восстановить сервис'}, {'id': 'retire', 'title': 'Снять с наблюдения'}]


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
