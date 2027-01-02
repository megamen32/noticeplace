"""Weekly owner delivery boundary: temp store, no provider or network."""

import pytest

from notification_center.core import NotificationCenter
from notification_center.http_api import DeliveryWorker, TelegramSender, telegram_delivery_destination


@pytest.fixture
def digest(tmp_path, monkeypatch):
    for key in ('NOTICEPLACE_WEEKLY_SUMMARY', 'NOTICEPLACE_WEEKLY_DIGEST_SEND',
                'NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID', '-100123')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID', '7')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_WEEKDAY', '0')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_HOUR', '0')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_MINUTE', '0')
    monkeypatch.setenv('TELEGRAM_ACTIVE_MODES_JSON', '["notify"]')
    center = NotificationCenter(tmp_path / 'db', {'p': {'project': 'demo', 'max_severity': 'emergency'}},
                                default_quiet_hours=[])
    sent = []

    def worker(routes, modes=None):
        if modes is None:
            modes = {'notify'}
        sender = TelegramSender('fixture-token', '-100999', severity_routes=routes, active_modes=modes)
        def fake_send(payload):
            destination = telegram_delivery_destination('-100999', routes, payload, modes)
            sent.append((destination, payload))
            return {'message_id': 42, 'chat_id': destination['chat_id']}
        monkeypatch.setattr(sender, 'send', fake_send)
        return DeliveryWorker(center, sender)

    yield center, worker, sent
    center._connection.close()


def count(center):
    return center._connection.execute("SELECT count(*) FROM deliveries").fetchone()[0]


def test_weekly_digest_display_only_and_default_do_not_queue_delivery(digest, monkeypatch):
    center, worker, sent = digest
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    assert delivery.claim_due(channel_group='message') == []
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    assert delivery.claim_due(channel_group='message') == []
    assert count(center) == 0 and sent == []


@pytest.mark.parametrize('channel', ['matrix.call', 'telegram.call', 'android.phone.call',
                                     'telegram.consumer:foreign', 'matrix.message', 'telegram.message'])
def test_weekly_digest_cannot_choose_another_route(digest, monkeypatch, channel):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL', channel)
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    assert delivery.claim_due(channel_group='message') == []
    assert delivery.claim_due(channel_group='call') == []
    assert count(center) == 0 and sent == []


@pytest.mark.parametrize('routes,modes', [({}, {'notify'}),
    ({'notify': {'chat_id': '-100123', 'enabled': False}}, {'notify'}),
    ({'notify': {'chat_id': '-100123'}}, set())])
def test_weekly_digest_fails_closed_without_existing_owner_route(digest, monkeypatch, routes, modes):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    assert worker(routes, modes).claim_due(channel_group='message') == []
    assert count(center) == 0 and sent == []


def test_weekly_digest_sends_once_on_existing_owner_route(digest, monkeypatch):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1, 'opt-in must schedule the owner digest on the existing route'
    assert first[0]['channel'] == 'telegram.main'
    delivery.deliver(first[0])
    assert delivery.claim_due(channel_group='message') == []
    assert delivery.claim_due(channel_group='call') == []
    assert len(sent) == 1 and count(center) == 1
    destination, payload = sent[0]
    assert destination == {'chat_id': '-100123', 'message_thread_id': '7'}
    assert payload['incident']['recipient'] == 'owner'
    assert payload['weekly_summary']['resolved_count'] == 0
    row = center._connection.execute('SELECT d.status,i.state FROM deliveries d JOIN incidents i ON i.id=d.incident_id').fetchone()
    assert (row['status'], row['state']) == ('sent', 'resolved')


def test_weekly_digest_revoked_route_is_not_sent(digest, monkeypatch):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    routes = {'notify': {'chat_id': '-100123', 'message_thread_id': 7}}
    delivery = worker(routes)
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1
    routes['notify']['chat_id'] = '-100456'
    delivery.deliver(first[0])
    assert sent == []
    assert count(center) == 1
    assert center._connection.execute('SELECT status FROM deliveries').fetchone()[0] == 'cancelled'


def test_weekly_digest_opt_out_after_claim_is_not_sent(digest, monkeypatch):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1
    monkeypatch.delenv('NOTICEPLACE_WEEKLY_DIGEST_SEND')
    delivery.deliver(first[0])
    assert sent == []
    assert count(center) == 1
    assert center._connection.execute('SELECT status FROM deliveries').fetchone()[0] == 'cancelled'


def test_weekly_digest_payload_aggregates_do_not_disclose_incident_titles(digest, monkeypatch):
    import time
    center, worker, sent = digest
    now = time.time()
    with center._connection:
        center._connection.execute(
            "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)",
            ('foreign-fixture', 'demo', 'another-consumer', 'incident', 'notice', 'SECRET FIXTURE TITLE', 'SECRET FIXTURE BODY', 'foreign', 'open', 1, now - 60, now))
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1
    delivery.deliver(first[0])
    assert len(sent) == 1
    payload = sent[0][1]
    assert payload['weekly_summary']['unrepaired_count'] == 1
    assert 'SECRET FIXTURE' not in str(payload)


def _seed_closed_week(center):
    """Six distinct repeated groups, one quietly closed cause, no active incidents."""
    import time
    now = time.time()
    captions = ('fixture memory', 'fixture backlog', 'fixture latency',
                'fixture cache', 'fixture disk', 'fixture process')
    with center._connection:
        for index, title in enumerate((*captions, 'fixture quiet closure')):
            incident_id = f'week-fixture-{index}'
            repeated = index < len(captions)
            center._connection.execute(
                "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,"
                "occurrences,created_at,updated_at,resolved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (incident_id, 'demo', 'owner', 'incident', 'notice', title, 'fixture body',
                 incident_id, 'resolved' if repeated else 'closed_silent',
                 2 if repeated else 1, now - 120, now - 10, now - 10 if repeated else None))
            center._audit(incident_id, 'incident_created', 'fixture', {})
            if repeated:
                center._audit(incident_id, 'incident_repeated', 'fixture', {})
    assert center._connection.execute(
        "SELECT count(*) FROM incidents WHERE kind='incident' AND state IN ('open','acknowledged','snoozed')"
    ).fetchone()[0] == 0
    return time.time()


def test_weekly_digest_counts_all_repeat_groups_but_console_examples_stay_bounded(digest, monkeypatch):
    from notification_center.open_incidents import console_overview
    center, worker, sent = digest
    now = _seed_closed_week(center)
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    console = console_overview(center, now=now)['owner_week']
    assert len(console['repeated']) == 5

    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1
    delivery.deliver(first[0])
    assert len(sent) == 1
    payload = sent[0][1]
    assert payload['weekly_summary']['repeated_cause_count'] == 6
    assert payload['weekly_summary']['resolved_count'] == 6
    assert payload['weekly_summary']['unrepaired_count'] == 1
    assert 'fixture memory' not in str(payload)
    assert delivery.claim_due(channel_group='message') == []


def test_weekly_digest_does_not_call_quiet_closure_open_or_confirmed_repair(digest, monkeypatch):
    center, worker, sent = digest
    _seed_closed_week(center)
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1
    delivery.deliver(first[0])
    assert len(sent) == 1
    body = sent[0][1]['incident']['body']
    assert 'Устранено инцидентов: 6.' in body
    assert 'Без подтверждения исправления: 1.' in body
    assert 'Незакрытых причин' not in body


def test_pure_digest_policy_and_schedule():
    from datetime import datetime, timezone
    from notification_center.weekly_digest import settings, week_due, owner_route, route_matches, public_summary, pinned_owner_route
    assert settings({'NOTICEPLACE_WEEKLY_SUMMARY': '1'}) is None
    assert settings({'NOTICEPLACE_WEEKLY_DIGEST_SEND': '1'}) == (0, 9, 0)
    assert settings({'NOTICEPLACE_WEEKLY_DIGEST_SEND': '1', 'NOTICEPLACE_WEEKLY_SUMMARY_WEEKDAY': '7'}) is None
    assert week_due(datetime(2026, 12, 28, 8, tzinfo=timezone.utc).timestamp(), (0, 9, 0)) is None
    assert week_due(datetime(2026, 12, 28, 9, tzinfo=timezone.utc).timestamp(), (0, 9, 0)) == '2026-W53'
    assert owner_route({'notify': {'chat_id': '123'}}, {'notify'}) is None
    route = owner_route({'notify': {'chat_id': '-100123', 'message_thread_id': 7}}, {'notify'})
    assert route == {'chat_id': '-100123', 'topic_id': '7'}
    assert pinned_owner_route(route, {}) is None
    assert pinned_owner_route(route, {'NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID': '-100123'}) is None
    assert pinned_owner_route(route, {'NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID': '-100456', 'NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID': '7'}) is None
    assert pinned_owner_route(route, {'NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID': '-100123', 'NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID': '7'}) == route
    assert pinned_owner_route({'chat_id': '-100123'}, {'NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID': '-100123'}) == {'chat_id': '-100123'}
    assert route_matches({'chat_id': '-100123', 'topic_id': '7'}, route)
    assert not route_matches({'chat_id': '-100123'}, route)
    value = public_summary({'resolved_count': 1, 'average_repair_minutes': 2, 'unrepaired_count': 1,
                            'repeated_cause_count': 6, 'repeated': [{'title': 'secret'}], 'unrepaired': ['secret']})
    assert value == {'resolved_count': 1, 'average_repair_minutes': 2, 'unrepaired_count': 1, 'repeated_cause_count': 6}


@pytest.mark.parametrize('chat,topic', [(None, '7'), ('-100456', '7'), ('-100123', None), ('-100123', '8')])
def test_weekly_digest_requires_explicit_matching_recipient_pin(digest, monkeypatch, chat, topic):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    for key, value in (('NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID', chat), ('NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID', topic)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    assert delivery.claim_due(channel_group='message') == []
    assert count(center) == 0 and sent == []


def test_weekly_digest_recipient_pin_change_after_claim_is_not_sent(digest, monkeypatch):
    center, worker, sent = digest
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_SEND', '1')
    delivery = worker({'notify': {'chat_id': '-100123', 'message_thread_id': 7}})
    first = delivery.claim_due(channel_group='message')
    assert len(first) == 1
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID', '8')
    delivery.deliver(first[0])
    assert sent == []
    assert count(center) == 1
    assert center._connection.execute('SELECT status FROM deliveries').fetchone()[0] == 'cancelled'
