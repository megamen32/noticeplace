"""Weekly owner delivery boundary: temp store, no provider or network."""

import pytest

from notification_center.core import NotificationCenter
from notification_center.http_api import DeliveryWorker, TelegramSender, telegram_delivery_destination


@pytest.fixture
def digest(tmp_path, monkeypatch):
    for key in ('NOTICEPLACE_WEEKLY_SUMMARY', 'NOTICEPLACE_WEEKLY_DIGEST_SEND',
                'NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL'):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_WEEKDAY', '0')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_HOUR', '0')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_MINUTE', '0')
    monkeypatch.setenv('TELEGRAM_ACTIVE_MODES_JSON', '["notify"]')
    center = NotificationCenter(tmp_path / 'db', {'p': {'project': 'demo', 'max_severity': 'emergency'}},
                                default_quiet_hours=[])
    sent = []

    def worker(routes, modes={'notify'}):
        sender = TelegramSender('fixture-token', '', severity_routes=routes, active_modes=modes)
        def fake_send(payload):
            destination = telegram_delivery_destination('', routes, payload, modes)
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
