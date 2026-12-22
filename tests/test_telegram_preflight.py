import tempfile
import urllib.error
from pathlib import Path
from unittest.mock import patch
import pytest
from notification_center.core import NotificationCenter
from notification_center.http_api import TELEGRAM_CONNECT_ATTEMPTS, DeliveryWorker, TelegramSender

@pytest.mark.parametrize('channel', ['telegram.main', 'telegram.message', 'telegram.consumer:custom'])
def test_inactive_mode_cancels_before_network(channel):
    with tempfile.TemporaryDirectory() as tmp:
        center = NotificationCenter(Path(tmp) / 'test.sqlite', {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
        created = center.create_event('producer', 'one', {'schema': 'notify.event.v1', 'project': 'test', 'recipient': 'me', 'kind': 'incident', 'severity': 'emergency', 'title': 'test', 'body': 'test', 'dedup_key': 'one'})
        delivery_id = created['initial_delivery_id']
        if not delivery_id:
            delivery_id = center._schedule_delivery(created['incident_id'], channel, 'initial', 0)
        else:
            center._connection.execute('UPDATE deliveries SET channel=? WHERE id=?', (channel, delivery_id))
        worker = DeliveryWorker(center, TelegramSender('fixture', 'fixture', active_modes={'notify'}))
        claim = next(d for d in center.claim_due_deliveries(now_epoch=10**12) if d['id'] == delivery_id)
        real_payload = center.delivery_payload
        def log_payload(delivery):
            payload = real_payload(delivery)
            payload['incident']['severity'] = 'warning'
            return payload
        with patch.object(center, 'delivery_payload', side_effect=log_payload), patch('urllib.request.urlopen', side_effect=AssertionError('network forbidden')) as network:
            worker.deliver(claim)
        assert center._connection.execute('SELECT status FROM deliveries WHERE id=?', (delivery_id,)).fetchone()['status'] == 'cancelled'
        network.assert_not_called()
        center._connection.close()


def test_timeout_in_legacy_edit_remains_uncertain_and_not_reclaimed():
    with tempfile.TemporaryDirectory() as tmp:
        center = NotificationCenter(Path(tmp) / 'test.sqlite', {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
        created = center.create_event('producer', 'edit-timeout', {'schema': 'notify.event.v1', 'project': 'test', 'recipient': 'me', 'kind': 'incident', 'severity': 'emergency', 'title': 'test', 'body': 'test', 'dedup_key': 'edit-timeout'})
        delivery_id = created['initial_delivery_id']
        center._connection.execute("UPDATE deliveries SET channel='telegram.edit' WHERE id=?", (delivery_id,))
        claim = next(d for d in center.claim_due_deliveries(now_epoch=10**12) if d['id'] == delivery_id)
        real_payload = center.delivery_payload
        def edit_payload(delivery):
            payload = real_payload(delivery)
            payload['target'] = {'chat_id': 'fixture', 'message_id': 123, 'source_delivery_id': 'fixture'}
            return payload
        worker = DeliveryWorker(center, TelegramSender('fixture', 'fixture', active_modes={'notify'}))
        with patch.object(center, 'delivery_payload', side_effect=edit_payload), patch('urllib.request.urlopen', side_effect=TimeoutError('lost response')):
            worker.deliver(claim)
        status = center._connection.execute('SELECT status FROM deliveries WHERE id=?', (delivery_id,)).fetchone()['status']
        assert status == 'reconciliation_pending'
        assert not any(d['id'] == delivery_id for d in center.claim_due_deliveries(now_epoch=10**12 + 1000))
        center._connection.close()


def test_timeout_remains_uncertain_and_is_not_reclaimed():
    with tempfile.TemporaryDirectory() as tmp:
        center = NotificationCenter(Path(tmp) / 'test.sqlite', {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
        created = center.create_event('producer', 'two', {'schema': 'notify.event.v1', 'project': 'test', 'recipient': 'me', 'kind': 'incident', 'severity': 'emergency', 'title': 'test', 'body': 'test', 'dedup_key': 'two'})
        worker = DeliveryWorker(center, TelegramSender('fixture', 'fixture', active_modes={'notify'}))
        claim = next(d for d in center.claim_due_deliveries(now_epoch=10**12) if d['id'] == created['initial_delivery_id'])
        with patch('urllib.request.urlopen', side_effect=TimeoutError('lost response')):
            worker.deliver(claim)
        assert center._connection.execute('SELECT status FROM deliveries WHERE id=?', (claim['id'],)).fetchone()['status'] == 'reconciliation_pending'
        assert not any(d['id'] == claim['id'] for d in center.claim_due_deliveries(now_epoch=10**12 + 1000))
        center._connection.close()


@pytest.mark.parametrize('error', [TimeoutError('timed out'), TimeoutError('_ssl.c:1063: The handshake operation timed out'), ConnectionRefusedError('refused')])
def test_failed_connection_is_retried_because_nothing_was_sent(error):
    with tempfile.TemporaryDirectory() as tmp:
        center = NotificationCenter(Path(tmp) / 'test.sqlite', {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
        created = center.create_event('producer', 'lead', {'schema': 'notify.event.v1', 'project': 'test', 'recipient': 'me', 'kind': 'notification', 'severity': 'critical', 'title': 'test', 'body': 'test', 'dedup_key': 'lead'})
        delivery_id = created['initial_delivery_id']
        routes = {'notify': {'chat_id': '-100'}}
        worker = DeliveryWorker(center, TelegramSender('fixture', 'fixture', active_modes={'notify'}, severity_routes=routes, center=center))

        def status():
            return center._connection.execute('SELECT status FROM deliveries WHERE id=?', (delivery_id,)).fetchone()['status']

        def claim():
            return next(d for d in center.claim_due_deliveries(now_epoch=10**12) if d['id'] == delivery_id)

        with patch('urllib.request.urlopen', side_effect=urllib.error.URLError(error)):
            worker.deliver(claim())
            assert status() == 'queued'
            for _ in range(TELEGRAM_CONNECT_ATTEMPTS - 1):
                worker.deliver(claim())
            assert status() == 'failed'
        center._connection.close()


def test_provider_readback_resolves_pending_without_replaying_send():
    with tempfile.TemporaryDirectory() as tmp:
        center = NotificationCenter(Path(tmp) / 'test.sqlite', {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
        created = center.create_event('producer', 'readback', {'schema': 'notify.event.v1', 'project': 'test', 'recipient': 'me', 'kind': 'incident', 'severity': 'emergency', 'title': 'test', 'body': 'test', 'dedup_key': 'readback'})
        calls = []

        class Adapter:
            def send(self, payload, delivery_key):
                calls.append(('send', delivery_key))
                return {'outcome': 'reconciliation_pending', 'reason': 'receipt lost'}

            def reconcile(self, payload, delivery_key, previous):
                calls.append(('reconcile', delivery_key))
                return {'outcome': 'sent', 'receipt': 'provider:123'}

        center._connection.execute("UPDATE deliveries SET channel='matrix.message' WHERE id=?", (created['initial_delivery_id'],))
        worker = DeliveryWorker(center, TelegramSender('', ''), message_adapters={'matrix.message': Adapter()})
        claim = center.claim_due_deliveries(now_epoch=10**12)[0]
        worker.deliver(claim)
        assert center._connection.execute('SELECT status FROM deliveries WHERE id=?', (claim['id'],)).fetchone()['status'] == 'reconciliation_pending'
        assert worker.reconcile_pending() == 1
        assert center._connection.execute('SELECT status FROM deliveries WHERE id=?', (claim['id'],)).fetchone()['status'] == 'sent'
        assert calls[0][0] == 'send' and [kind for kind, _ in calls] == ['send', 'reconcile']
        center._connection.close()

def test_inactive_legacy_edit_branch_is_definite_without_network():
    with tempfile.TemporaryDirectory() as tmp:
        center = NotificationCenter(Path(tmp) / 'test.sqlite', {'producer': {'project': 'test', 'max_severity': 'emergency'}}, default_quiet_hours=[])
        created = center.create_event('producer', 'edit', {'schema': 'notify.event.v1', 'project': 'test', 'recipient': 'me', 'kind': 'incident', 'severity': 'emergency', 'title': 'test', 'body': 'test', 'dedup_key': 'edit'})
        delivery_id = created['initial_delivery_id']
        center._connection.execute("UPDATE deliveries SET channel='telegram.edit' WHERE id=?", (delivery_id,))
        claim = next(d for d in center.claim_due_deliveries(now_epoch=10**12) if d['id'] == delivery_id)
        real_payload = center.delivery_payload
        def edit_payload(delivery):
            payload = real_payload(delivery)
            payload['incident']['severity'] = 'warning'
            payload['target'] = {'chat_id': 'fixture', 'message_id': 123, 'source_delivery_id': 'fixture'}
            return payload
        worker = DeliveryWorker(center, TelegramSender('fixture', 'fixture', active_modes={'notify'}))
        with patch.object(center, 'delivery_payload', side_effect=edit_payload), patch('urllib.request.urlopen', side_effect=AssertionError('network forbidden')) as network:
            worker.deliver(claim)
        assert center._connection.execute('SELECT status FROM deliveries WHERE id=?', (delivery_id,)).fetchone()['status'] == 'cancelled'
        network.assert_not_called()
        center._connection.close()
