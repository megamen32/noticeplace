"""30.12.2026, Rybbit: the site was back, yet the question kept its buttons, its text stopped inside a word,
and nobody could tell what happened when."""
import json
from unittest.mock import patch
from urllib.parse import parse_qs

from notification_center.incident_card import render
from notification_center.incident_story import MAX_LINES, _named, clip, headline, story
from notification_center.mini_app import view
from test_owner_question_and_false_alarm import _sender, _telegram, questions
from test_repair_pull_http import SESSION, api, diagnosed, incident  # noqa: F401  (fixture)

OPTIONS = [{'id': 'monitor', 'title': 'Вернуть в мониторинг'}, {'id': 'observe', 'title': 'Оставить как есть'}]
SUMMARY = ('Сайт восстановился. Главная страница отвечает HTTP 200 напрямую и через оба внешних прокси, API также '
           'отвечает 200. Перед инцидентом перезапускался контейнер Rybbit, но точная причина 503 не подтверждена. '
           'Обнаружен пробел мониторинга: контрольный список сайтов отстал от живой настройки.')
AT = 1798595097.0  # 04:44 in Moscow


def asked(api):
    center, call, _ = api
    inc = incident(center)
    path, body = diagnosed(call, options=OPTIONS, summary=SUMMARY, session=SESSION)
    assert call(path + '/report', body)[0] == 200
    question, = questions(center, inc)
    return center, call, inc, question


def deliver(center, row):
    sent = []
    with patch('urllib.request.urlopen', _telegram(sent)):
        _sender(center).send(center.delivery_payload(row))
    return sent[0]


def test_the_question_says_first_what_is_wanted_and_ends_no_word_in_the_middle(api):
    center, _, _, question = asked(api)
    message = deliver(center, question)
    assert message['text'].startswith('❓ Нужен ваш выбор\n')
    assert 'отстал от живой настройки.' in message['text']
    assert 'Вернуть в мониторинг' not in message['text'].split('Что происходило')[0]  # the buttons say it
    buttons = [b['text'] for line in json.loads(message['reply_markup'])['inline_keyboard'] for b in line]
    assert buttons[:2] == [o['title'] for o in OPTIONS]


def test_recovery_edits_the_question_itself_and_takes_its_buttons_away(api):
    center, _, inc, question = asked(api)
    with center._lock, center._connection:
        center._connection.execute('UPDATE deliveries SET status="sent",result_json=? WHERE id=?',
                                   (json.dumps({'chat_id': '-1001', 'message_id': 18}), question['id']))
    center._transition(inc, 'resolved', 'source:watchdog')
    edits = [row for row in center._connection.execute(
        "SELECT * FROM deliveries WHERE incident_id=? AND status='queued' AND channel='telegram.main'", (inc,))
        if (json.loads(row['target_json']).get('incident_card') or {}).get('message_id') == 18]
    assert len(edits) == 1
    message = deliver(center, edits[0])
    assert (message['chat_id'], message['message_id']) == ('-1001', '18')
    assert message['text'].startswith('✅ Снова работает с ')
    assert json.loads(message['reply_markup'])['inline_keyboard'] == []
    told = message['text'].split('Что происходило')[1]
    assert told.index('Проверка подтвердила') < told.index('спросил вас') < told.index('Проверка не прошла')


def test_a_question_still_in_the_queue_is_not_sent_after_the_recovery(api):
    center, _, inc, question = asked(api)
    center._transition(inc, 'resolved', 'source:watchdog')
    row = center._connection.execute('SELECT status FROM deliveries WHERE id=?', (question['id'],)).fetchone()
    assert row['status'] == 'cancelled'


def test_a_text_ends_after_a_sentence_or_a_word():
    assert clip('Коротко.', 20) == 'Коротко.'
    assert clip('Первое предложение. Второе длиннее', 25) == 'Первое предложение. …'
    assert clip('одно длинное слово за другим', 15) == 'одно длинное …'
    assert len(clip('ы' * 90, 30)) == 30


def test_the_story_is_newest_first_in_moscow_time_and_short():
    events = [{'at': AT, 'type': 'incident_created'}, {'at': AT + 60, 'type': 'repair_claimed'},
              {'at': AT + 1674, 'type': 'health.plans_attached'},
              {'at': AT + 1700, 'type': 'health.plan_selected', 'title': 'Вернуть в мониторинг'},
              {'at': AT + 1800, 'type': 'delivery_sent'},
              {'at': AT + 8882, 'type': 'incident_resolved', 'actor': 'source:fleet-health'}]
    assert story(events, AT + 9000) == [
        '07:12 Проверка подтвердила: снова работает', '05:13 Вы выбрали: Вернуть в мониторинг',
        '05:12 Агент разобрался и спросил вас', '04:45 Агент начал разбираться', '04:44 Проверка не прошла']
    assert story(events, AT + 80000)[0].startswith('30.12 07:12 ')
    many = [{'at': AT + 1 + i * 60, 'type': 'health.source_check', 'state': ('degraded', 'unknown')[i % 2]} for i in range(60)]
    assert len(story([*events, *many], AT + 9000)) == MAX_LINES
    assert story([*many, *events], AT + 9000)[-1] == '04:44 Проверка не прошла'


def test_a_time_outside_the_calendar_does_not_stop_an_alarm():
    assert headline({'state': 'open', 'created_at': AT}, 10**12) == '🔴 Не работает с ??:??'


def test_the_first_line_is_the_state():
    base = {'state': 'open', 'created_at': AT, 'resolved_at': None, 'kind': 'incident'}
    for changes, asks, working, expected in [
        ({}, False, False, '🔴 Не работает с 04:44'),
        ({}, False, True, '🛠 Агент разбирается, началось в 04:44'),
        ({}, True, True, '❓ Нужен ваш выбор'),
        ({'state': 'resolved', 'resolved_at': AT + 8882}, True, True, '✅ Снова работает с 07:12'),
        ({'state': 'resolved', 'resolved_at': AT, 'operator_note': 'Снято с наблюдения по решению владельца'}, False, False,
         '⏹ Снято с наблюдения в 04:44'),
        ({'kind': 'notification'}, False, False, ''),
    ]:
        assert headline({**base, **changes}, AT + 9000, asks=asks, working=working) == expected


def test_the_brief_asks_the_owner_only_about_what_cannot_be_undone():
    from notification_center import repair_pull
    text = repair_pull.prompt('diagnosis', {'project': 'demo', 'title': 'Disk full'})
    assert 'Never ask the owner about a step that can be undone' in text
    assert 'only for deletion, spending, a key change, a message to people' in text


def resolve(center, inc, event_type):
    with center._lock, center._connection:
        center._connection.execute(
            'INSERT INTO resolution_events(idempotency_key,event_id,project,recipient,dedup_key,payload_json,incident_id,created_at)'
            " VALUES ('k','e','test','health','probe',?,?,?)", (json.dumps({'event_type': event_type}), inc, AT))
        center._transition(inc, 'resolved', 'producer')


def test_a_signal_that_only_changed_its_level_is_not_told_as_recovered(api):
    center, _, inc, _ = asked(api)
    resolve(center, inc, 'health.phase_changed')
    text, _ = render(center.incident_card_payload(inc))
    assert text.startswith('↕ Уровень сигнала изменился в ')
    assert 'нова работает' not in text
    assert view(center.incident_card_payload(inc), [], None, '', AT)['state'].startswith('↕ ')


def test_a_choice_is_told_by_the_title_it_had_then():
    plans = lambda title: [{'plan_id': 'repair', 'title': title}]
    chosen = {'type': 'health.plan_selected', 'plan_id': 'repair'}
    events = [{'at': 4, **chosen}, {'at': 3, 'type': 'health.plans_attached', 'plans': plans('Новый')},
              {'at': 2, **chosen}, {'at': 1, 'type': 'health.plans_attached', 'plans': plans('Старый')}]
    assert [e['title'] for e in _named(events) if e['type'] == chosen['type']] == ['Старый', 'Новый']


def test_a_muted_source_still_loses_the_buttons_of_its_question(api):
    center, _, inc, question = asked(api)
    with center._lock, center._connection:
        center._connection.execute('UPDATE deliveries SET status="sent",result_json=? WHERE id=?',
                                   (json.dumps({'chat_id': '-1001', 'message_id': 18}), question['id']))
    center.apply_telegram_action(inc, 'mute', 'telegram:1')
    center._transition(inc, 'resolved', 'source:watchdog')
    clears = lambda rows: [r for r in rows if json.loads(r['target_json'] or '{}').get('repair_question_clear')]
    center.apply_telegram_action(inc, 'mute', 'telegram:1')  # a second mute cancels only what is new to the reader
    assert len(clears(center.claim_due_deliveries(limit=20, channel_group='message'))) == 1
