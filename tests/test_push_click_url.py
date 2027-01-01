"""Synthetic push payload consumed by browsers registered on another origin."""
from notification_center import web_push


def row():
    return dict(title='Alert', created_at=0, operator_note=None, body='problem',
                id='incident?other&value=1', severity='critical')


def test_configured_public_origin_can_open_notice_place_from_herder(monkeypatch):
    monkeypatch.setenv('NOTIFY_PUSH_PUBLIC_ORIGIN', 'https://notify.example/')
    assert web_push.notification(row(), 'open', 1)['url'] == (
        'https://notify.example/admin/?incident=incident%3Fother%26value%3D1')
    assert web_push.notification(row(), 'open', 2)['url'] == 'https://notify.example/admin/'
    assert web_push.notification(row(), 'test', 1)['url'] == 'https://notify.example/admin/'


def test_missing_or_unsafe_origin_fails_closed_to_local_path(monkeypatch):
    for value in ('', 'javascript:alert(1)', '//evil.example', 'https://user@evil.example',
                  'https://evil.example/path', 'https://evil.example/?next=foo',
                  'https://evil.example/#x', 'https://evil.example:bad',
                  'https://notify^.example', 'https://notify<.example',
                  'https://notify>.example', 'https://notify|.example', 'https://good.example\\@evil.example'):
        monkeypatch.setenv('NOTIFY_PUSH_PUBLIC_ORIGIN', value)
        assert web_push.notification(row(), 'resolved', 1)['url'] == (
            '/admin/?incident=incident%3Fother%26value%3D1')
