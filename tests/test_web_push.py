import base64
import json
import os
import pytest
from notification_center.core import NotificationCenter
from notification_center import web_push as push


def test_disabled(tmp_path, monkeypatch):
    monkeypatch.delenv('NOTIFY_PUSH_KEY', raising=False)
    assert not push.config()['enabled']
    assert not push.allowed('https://fcm.googleapis.com@localhost/a')
    assert not push.allowed('https://example.org/a')


def test_owner_api(tmp_path, monkeypatch):
    from http.server import ThreadingHTTPServer
    from http.client import HTTPConnection
    from threading import Thread
    from notification_center.http_api import build_handler
    monkeypatch.setenv('NOTIFY_PUSH_TOKEN', 'fixture-owner')
    monkeypatch.setenv('NOTIFY_PUSH_OWNER', 'me')
    monkeypatch.delenv('NOTIFY_PUSH_KEY', raising=False)
    center = NotificationCenter(tmp_path/'db', {'fixture': dict(project='test', max_severity='critical')})
    with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(center, 'health', 'mcp')) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def request(method, path, token):
                conn = HTTPConnection(*server.server_address, timeout=3)
                conn.request(method, path, None if method == 'GET' else '{}', {'Authorization': 'Bearer ' + token})
                response = conn.getresponse()
                data = json.loads(response.read())
                conn.close()
                return response.status, data
            assert request('GET', '/health', 'health')[1]['web.push'] == {'enabled': False}
            for method in ('GET', 'POST', 'DELETE'):
                assert request(method, '/v1/push/subscriptions', 'fixture')[0] == 403
            assert request('GET', '/v1/push/config', 'fixture-owner') == (200, {'enabled': False})
            assert request('GET', '/v1/push/subscriptions', 'fixture-owner') == (200, {'devices': []})
        finally:
            server.shutdown()
            thread.join()


def test_push(tmp_path, monkeypatch):
    pytest.importorskip('pywebpush')
    import requests, http_ece
    from py_vapid import Vapid
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    key = Vapid()
    key.generate_keys()
    path = tmp_path / 'key'
    path.write_bytes(key.private_pem())
    path.chmod(0o600)
    for field, value in dict(KEY=str(path), SUBJECT='mailto:test@example.org', OWNER='me', TOKEN='fixture').items():
        monkeypatch.setenv('NOTIFY_PUSH_' + field, value)
    browser = ec.generate_private_key(ec.SECP256R1())
    auth = os.urandom(16)
    def encode(value):
        return base64.urlsafe_b64encode(value).decode().rstrip('=')
    sub = dict(endpoint='https://fcm.googleapis.com/fake', expirationTime=None,
               keys=dict(auth=encode(auth), p256dh=encode(browser.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint))))
    received = []
    def fake(self, url, data, headers, **kwargs):
        assert url == sub['endpoint'] and not kwargs['allow_redirects']
        assert headers['Authorization'].startswith('vapid ')
        received.append(json.loads(http_ece.decrypt(data, private_key=browser, auth_secret=auth, version='aes128gcm')))
        response = requests.Response()
        response.status_code = 410 if len(received) == 4 else 201
        response._content = b''
        return response
    monkeypatch.setattr(requests.Session, 'post', fake)
    center = NotificationCenter(tmp_path/'db', {'producer':dict(project='test', max_severity='emergency')})
    push.api(center, 'POST', 'subscriptions', sub)
    def alarm(n):
        return center.create_event('producer', f'event-{n}', dict(schema='notify.event.v1', project='test', recipient='me', kind='incident', severity='critical', title='Database down', body='Investigating', dedup_key=f'alarm-{n}'))['incident_id']
    first = alarm(0)
    push.drain(center)
    center.resolve(first, 'fixture')
    push.drain(center)
    for n in range(1, 11):
        alarm(n)
    push.drain(center)
    assert len(received) == 3
    assert received[0]['tag'] == received[1]['tag'] == first
    assert 'Починено' in received[1]['title'] and '10' in received[2]['title']
    push.api(center, 'POST', 'test', {'endpoint':sub['endpoint']})
    push.drain(center)
    assert not push.api(center, 'GET', 'subscriptions', {})['devices']
    assert len(received) == 4
    results = [json.loads(r[0]) for r in center._connection.execute("SELECT result_json FROM deliveries WHERE channel='web.push'")]
    assert sum(r['accepted'] for r in results) == 12
    assert sum(r['http_status'] == 410 for r in results) == 1
    assert all('seen' not in r for r in results)
    path.chmod(0o644)
    assert not push.config()['enabled']
    path.unlink()
    assert not push.config()['enabled']
    assert alarm(12)
