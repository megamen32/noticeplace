# Weekly owner digest scheduling stays opt-in and idempotent.

from datetime import datetime, timezone

from notification_center.core import NotificationCenter
from notification_center.open_incidents import schedule_weekly_summary


def test_weekly_summary_is_scheduled_once_for_enabled_message_channel(tmp_path, monkeypatch):
    center = NotificationCenter(tmp_path / 'db', {'p': {'project': 'demo', 'max_severity': 'emergency'}},
                                default_quiet_hours=[])
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL', 'telegram.main')
    now = datetime(2026, 12, 30, 10, tzinfo=timezone.utc).timestamp()

    first = schedule_weekly_summary(center, now=now)
    second = schedule_weekly_summary(center, now=now)

    assert first and first == second
    row = center._connection.execute(
        'SELECT channel, delivery_key, status FROM deliveries WHERE id=?', (first,)
    ).fetchone()
    assert (row['channel'], row['delivery_key'], row['status']) == (
        'telegram.main', 'weekly_summary:2026-W53:telegram.main', 'queued'
    )
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE delivery_key LIKE 'weekly_summary:%'"
    ).fetchone()[0] == 1
    center._connection.close()


def test_weekly_summary_is_off_by_default_and_rejects_call_channels(tmp_path, monkeypatch):
    center = NotificationCenter(tmp_path / 'db', {'p': {'project': 'demo', 'max_severity': 'emergency'}},
                                default_quiet_hours=[])
    now = datetime(2026, 12, 30, 10, tzinfo=timezone.utc).timestamp()

    assert schedule_weekly_summary(center, now=now) is None
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL', 'matrix.call')
    assert schedule_weekly_summary(center, now=now) is None
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE delivery_key LIKE 'weekly_summary:%'"
    ).fetchone()[0] == 0
    center._connection.close()


def test_worker_delivers_digest_once_and_closes_its_history_row(tmp_path, monkeypatch):
    from notification_center.http_api import DeliveryWorker

    center = NotificationCenter(tmp_path / 'db', {'p': {'project': 'demo', 'max_severity': 'emergency'}},
                                default_quiet_hours=[])
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY', '1')
    monkeypatch.setenv('NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL', 'telegram.main')
    class Telegram:
        active_modes = None
        _action_codec = None

        def __init__(self):
            self.sent = 0

        def send(self, payload):
            assert payload['weekly_summary']['resolved_count'] == 0
            self.sent += 1
            return {'message_id': 42, 'chat_id': 'test-owner'}

    telegram = Telegram()
    worker = DeliveryWorker(center, telegram)
    delivery = worker.claim_due(limit=1, channel_group='message')
    assert len(delivery) == 1
    worker.deliver(delivery[0])

    row = center._connection.execute(
        'SELECT d.status, i.state FROM deliveries d JOIN incidents i ON i.id=d.incident_id'
    ).fetchone()
    assert telegram.sent == 1
    assert (row['status'], row['state']) == ('sent', 'resolved')
    assert center._connection.execute(
        "SELECT count(*) FROM deliveries WHERE delivery_key LIKE 'weekly_summary:%'"
    ).fetchone()[0] == 1
    center._connection.close()
