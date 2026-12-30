"""The incident page inside Telegram: opened by Telegram's signature, for the owner only."""
import hashlib
import hmac
import json
import time
import urllib.error
import urllib.request
from urllib.parse import urlencode

import pytest

from notification_center.incident_card import controls
from notification_center.mini_app import allowed_users, link, private_only, signed_user, view
from notification_center.telegram_interactions import TelegramActionCodec, telegram_api
from test_repair_pull_http import SESSION, api, diagnosed, incident  # noqa: F401  (fixture)

TOKEN, OWNER = '42:bot-token', 777
INC = 'inc_' + 'a' * 32


def signed(user=OWNER, at=None, token=TOKEN, **more):
    fields = {'auth_date': str(int(time.time() if at is None else at)), 'query_id': 'q',
              'user': json.dumps({'id': user, 'first_name': 'Я'}, ensure_ascii=False), **more}
    key = hmac.new(b'WebAppData', token.encode(), hashlib.sha256).digest()
    text = '\n'.join(f'{k}={fields[k]}' for k in sorted(fields))
    return urlencode({**fields, 'hash': hmac.new(key, text.encode(), hashlib.sha256).hexdigest()})


def test_only_a_fresh_untouched_signature_of_this_bot_names_a_user():
    good = signed(at=1000)
    assert signed_user(good, TOKEN, 1000) == '777'
    assert signed_user(good.replace('777', '778'), TOKEN, 1000) is None
    assert signed_user(signed(at=1000, token='43:other'), TOKEN, 1000) is None
    assert signed_user(good, TOKEN, 1000 + 86401) is None  # too old
    assert signed_user(good, TOKEN, 0) is None  # from the future
    assert signed_user(signed(at=1000, token=''), '', 1000) is None  # no token configured opens nothing
    assert signed_user(good + '&user=%7B%22id%22%3A1%7D', TOKEN, 1000) is None  # a field given twice
    for broken in ('', 'x', 'hash=', 'hash=%D1%8F&auth_date=1000', good.replace('auth_date=1000', 'auth_date=soon')):
        assert signed_user(broken, TOKEN, 1000) is None


def test_groups_are_not_users():
    assert allowed_users({'TELEGRAM_CALLBACK_ALLOWED_USER_IDS': '777, 5'}) == {'777', '5'}
    assert allowed_users({'TELEGRAM_CHAT_ID': '-100123'}) == set()


def test_a_message_opens_its_incident_inside_telegram():
    assert link(INC) == 'https://notify.bezrabotnyi.com/mini/?id=' + INC
    assert link('other') == ''
    row = {'id': INC, 'state': 'resolved', 'severity': 'critical'}
    buttons = [b for line in controls(TelegramActionCodec('s' * 16), row) for b in line]
    assert {'text': 'Открыть инцидент', 'web_app': {'url': link(INC)}} in buttons


def test_a_group_gets_no_mini_app_button_which_telegram_would_refuse(monkeypatch):
    keyboard = {'inline_keyboard': [[{'text': 'a', 'web_app': {'url': 'https://x'}}], [{'text': 'b', 'url': 'https://y'}]]}
    fields = {'chat_id': '-100123', 'reply_markup': json.dumps(keyboard)}
    assert json.loads(private_only(fields)['reply_markup']) == {'inline_keyboard': [[{'text': 'b', 'url': 'https://y'}]]}
    assert private_only({**fields, 'chat_id': '777'}) == {**fields, 'chat_id': '777'}
    assert private_only({'chat_id': '-1', 'text': 't'}) == {'chat_id': '-1', 'text': 't'}
    sent = []

    class Reply:
        def __enter__(self): return self
        def __exit__(self, *_): return False
        def read(self): return b'{"ok": true}'

    monkeypatch.setattr(urllib.request, 'urlopen', lambda request, timeout: sent.append(request.data) or Reply())
    telegram_api('1:t', 'sendMessage', fields)
    assert b'web_app' not in sent[0] and b'https%3A%2F%2Fy' in sent[0]


@pytest.mark.parametrize('state, chosen, asks, shown', [
    ('open', None, True, ['a', 'b']), ('open', 'b', False, ['b']), ('resolved', None, False, [])])
def test_options_are_shown_only_while_there_is_something_to_choose(state, chosen, asks, shown):
    said = view({'incident': {'id': INC, 'state': state, 'title': 'T', 'body': '', 'created_at': 0}},
                [{'plan_id': 'a', 'title': 'A'}, {'plan_id': 'b', 'title': 'B'}],
                {'plan_id': chosen} if chosen else None, 'Q', 0)
    assert (said['asks'], [o['id'] for o in said['options']]) == (asks, shown)


@pytest.fixture
def mini(api, monkeypatch):
    monkeypatch.setenv('TELEGRAM_BOT_TOKEN', TOKEN)
    monkeypatch.setenv('TELEGRAM_CALLBACK_ALLOWED_USER_IDS', str(OWNER))
    center, call, _ = api
    base = call.__closure__[[c for c in call.__code__.co_freevars].index('base')].cell_contents

    def ask(body, init=None):
        request = urllib.request.Request(base + '/mini/api', json.dumps(body).encode(), method='POST', headers={
            'Authorization': 'tma ' + (signed() if init is None else init), 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=10) as reply:
                return reply.status, json.loads(reply.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read())
    return center, call, base, ask


def test_the_owner_reads_an_incident_and_chooses_in_it(mini):
    center, call, base, ask = mini
    inc = incident(center)
    options = [{'id': 'fix', 'title': 'Починить'}, {'id': 'wait', 'title': 'Подождать'}]
    path, body = diagnosed(call, options=options, summary='Диск полон.', session=SESSION)
    assert call(path + '/report', body)[0] == 200
    status, said = ask({'id': inc})
    assert (status, said['incident']['state'], said['incident']['question']) == (200, '❓ Нужен ваш выбор', 'Диск полон.')
    assert [o['title'] for o in said['incident']['options']] == ['Починить', 'Подождать']
    status, said = ask({'id': inc, 'choose': 'fix'})
    assert (status, said['incident']['asks'], said['incident']['options'][0]['id']) == (200, False, 'fix')
    assert 'Вы выбрали: Починить' in said['incident']['story'][0]
    assert center.latest_health_selection(inc)['plan_id'] == 'fix'
    assert ask({'id': inc, 'choose': 'wait'})[0] == 409


def test_nobody_else_reads_anything(mini):
    center, _, base, ask = mini
    inc = incident(center)
    for init, status, error in [('', 401, 'unsigned'), (signed(token='1:x'), 401, 'unsigned'), (signed(user=5), 403, 'not_owner')]:
        assert ask({'id': inc}, init) == (status, {'error': error})
        assert ask({}, init) == (status, {'error': error})
    assert ask({'id': 'inc_' + '0' * 32})[0] == 404
    with urllib.request.urlopen(base + '/mini/?id=' + inc, timeout=10) as page:
        text = page.read().decode()
        assert "default-src 'none'" in page.headers['Content-Security-Policy']
    assert 'Probe failed' not in text and 'tgWebAppData' in text
