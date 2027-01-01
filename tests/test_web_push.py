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
            assert request('GET', '/health', 'health')[1]['web.push'] == {'enabled': False, 'reason': 'no_key'}
            for method in ('GET', 'POST', 'DELETE'):
                assert request(method, '/v1/push/subscriptions', 'fixture')[0] == 403
            assert request('GET', '/v1/push/config', 'fixture-owner') == (200, {'enabled': False, 'reason': 'no_key'})
            assert request('GET', '/v1/push/subscriptions', 'fixture-owner') == (200, {'devices': []})
        finally:
            server.shutdown()
            thread.join()


def test_relay_bearer_can_only_mutate_owner_subscriptions(tmp_path, monkeypatch):
    from hashlib import sha256
    from http.client import HTTPConnection
    from http.server import ThreadingHTTPServer
    from threading import Thread

    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    from notification_center.http_api import build_handler

    token = 'relay-fixture-not-a-production-secret'
    digest = sha256(token.encode()).hexdigest()
    monkeypatch.setenv('NOTIFY_PUSH_RELAY_TOKEN_SHA256', digest)
    monkeypatch.setenv('NOTIFY_PUSH_TOKEN', 'fixture-owner')
    monkeypatch.setenv('NOTIFY_PUSH_OWNER', 'me')
    monkeypatch.setattr(push, 'config', lambda: {'enabled': True, 'reason': ''})
    center = NotificationCenter(tmp_path / 'db', {'producer': dict(project='test', max_severity='critical')})
    with ThreadingHTTPServer(('127.0.0.1', 0), build_handler(center, 'health', 'mcp')) as server:
        thread = Thread(target=server.serve_forever)
        thread.start()
        try:
            def request(method, path, *, bearer=token, body=None):
                conn = HTTPConnection(*server.server_address, timeout=3)
                try:
                    conn.request(method, path, json.dumps(body or {}),
                                 {'Authorization': 'Bearer ' + bearer, 'Content-Type': 'application/json',
                                  'Idempotency-Key': 'push-relay-scope-fixture'})
                    response = conn.getresponse()
                    return response.status, json.loads(response.read())
                finally:
                    conn.close()

            path = '/v1/push/subscriptions'
            endpoint = 'https://fcm.googleapis.com/relay-fixture'
            public = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(
                Encoding.X962, PublicFormat.UncompressedPoint)
            sub = {'endpoint': endpoint, 'owner': 'someone-else',
                   'keys': {'auth': 'A' * 22, 'p256dh': base64.urlsafe_b64encode(public).decode().rstrip('=')}}
            assert request('POST', path, bearer=digest, body=sub)[0] == 403
            assert request('POST', path, bearer='wrong', body=sub)[0] == 403

            status, enrolled = request('POST', path, body=sub)
            assert status == 200
            assert request('POST', path, body=sub) == (200, enrolled)
            assert request('GET', path)[0] == 403
            assert request('GET', '/v1/push/config')[0] == 403
            assert request('POST', '/v1/push/test', body={'id': enrolled['id']})[0] == 403
            assert request('DELETE', '/v1/push/test', body={'id': enrolled['id']})[0] == 403
            assert request('POST', path + '?scope=other', body=sub)[0] == 403
            event = dict(schema='notify.event.v1', project='test', recipient='me', kind='incident',
                         severity='critical', title='Fixture', body='Fixture', dedup_key='relay-scope')
            assert request('POST', '/v1/events', body=event)[0] == 401
            assert request('GET', '/health')[0] == 401

            status, listed = request('GET', path, bearer='fixture-owner')
            assert status == 200
            assert [d['id'] for d in listed['devices']] == [enrolled['id']]
            assert request('DELETE', path, body={'endpoint': endpoint}) == (200, {'removed': True})
            assert request('DELETE', path, body={'endpoint': endpoint}) == (200, {'removed': False})
            monkeypatch.delenv('NOTIFY_PUSH_RELAY_TOKEN_SHA256')
            assert request('POST', path, body=sub)[0] == 403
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
    path.write_text(base64.urlsafe_b64encode(key.private_key.private_numbers().private_value.to_bytes(32, 'big')).decode().rstrip('='))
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
    assert push.config()['reason'] == 'bad_key'
    path.unlink()
    assert not push.config()['enabled']
    assert alarm(12)

def test_contract_key_permissions_and_reason(tmp_path, monkeypatch):
    from py_vapid import Vapid
    from cryptography.hazmat.primitives import serialization
    made = Vapid(); made.generate_keys()
    private = made.private_key.private_numbers().private_value.to_bytes(32, 'big')
    path = tmp_path / 'key'
    path.write_text(base64.urlsafe_b64encode(private).decode().rstrip('='))
    path.chmod(0o400)
    monkeypatch.setenv('NOTIFY_PUSH_KEY', str(path))
    monkeypatch.setenv('NOTIFY_PUSH_OWNER', 'me')
    monkeypatch.setenv('NOTIFY_PUSH_TOKEN', 't')
    monkeypatch.setenv('NOTIFY_PUSH_SUBJECT', 'mailto:test@example.org')
    assert push.key().private_key.private_numbers().private_value == made.private_key.private_numbers().private_value
    link = tmp_path / 'secret-link'; link.symlink_to(path)
    monkeypatch.setenv('NOTIFY_PUSH_KEY', str(link))
    assert push.config()['enabled']
    path.chmod(0o640)
    assert push.config()['enabled']
    path.chmod(0o644)
    assert push.config()['reason'] == 'bad_key'
    monkeypatch.delenv('NOTIFY_PUSH_KEY')
    assert push.config()['reason'] == 'no_key'
    monkeypatch.setenv('NOTIFY_PUSH_KEY', str(path))
    monkeypatch.delenv('NOTIFY_PUSH_OWNER')
    assert push.config()['reason'] == 'no_owner'
    monkeypatch.setenv('NOTIFY_PUSH_OWNER', 'me')
    monkeypatch.setitem(__import__('sys').modules, 'pywebpush', None)
    assert push.config()['reason'] == 'no_library'


def test_contract_edge_endpoint_and_subscription_names(tmp_path, monkeypatch):
    assert push.allowed('https://fcm.googleapis.com/x')
    assert push.allowed('https://abc.notify.windows.com/x')
    assert not push.allowed('https://notify.windows.com/x')
    center = NotificationCenter(tmp_path/'db', {'fixture': dict(project='test', max_severity='critical')})
    monkeypatch.setenv('NOTIFY_PUSH_OWNER', 'me')
    monkeypatch.setattr(push, 'config', lambda: {'enabled': True})
    sub = dict(endpoint='https://fcm.googleapis.com/fake', name='Work laptop', extra='ignored',
               keys=dict(auth='a'*22, p256dh='b'*87, extra='ignored'))
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
    browser_key = ec.generate_private_key(ec.SECP256R1())
    sub['keys']['p256dh'] = base64.urlsafe_b64encode(browser_key.public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)).decode().rstrip('=')
    sub['keys']['auth'] = base64.urlsafe_b64encode(os.urandom(16)).decode().rstrip('=')
    result = push.api(center, 'POST', 'subscriptions', sub)
    result2 = push.api(center, 'POST', 'subscriptions', sub)
    assert result['id'] == result2['id']
    unnamed_repeat = dict(sub); unnamed_repeat.pop('name')
    push.api(center, 'POST', 'subscriptions', unnamed_repeat)
    assert push.api(center, 'GET', 'subscriptions', {})['devices'][0]['name'] == 'Work laptop'
    assert push.api(center, 'DELETE', 'subscriptions', {'id':'missing'}) == {'removed':False}


def test_contract_notification_timezone_and_unknown_push_payload(monkeypatch):
    from types import SimpleNamespace
    from datetime import datetime, timezone
    monkeypatch.setenv('NOTIFY_PUSH_TZ', 'Europe/Moscow')
    row = dict(title='Alert', created_at=datetime(2026, 12, 29, 1, 12, tzinfo=timezone.utc).timestamp(),
               operator_note='note', body='body', id='i', severity='critical')
    assert push.notification(row, 'open', 1)['body'].startswith('С 04:12 ·')
    assert 'UTC' not in push.notification(row, 'open', 1)['body']
    worker = open(os.path.join(os.path.dirname(push.__file__), 'push', 'sw.js')).read()
    page = open(os.path.join(os.path.dirname(push.__file__), 'push', 'index.html')).read()
    assert 'event.data ? event.data.json()' in worker and 'catch' in worker
    assert 'device.name' in page


def test_contract_console_uses_configured_api_origin_without_redirects(monkeypatch):
    from notification_center import push_console
    seen = {}
    class Response:
        status = 200
        def read(self): return b'{}'
    class Conn:
        def __init__(self, host, port, timeout): seen.update(host=host, port=port)
        def request(self, method, path, body, headers): seen.update(method=method, path=path, headers=headers)
        def getresponse(self): return Response()
        def close(self): pass
    class Handler:
        path = '/admin/push/config'; command = 'GET'; headers = {'Content-Length':'0'}
        rfile = __import__('io').BytesIO()
        def send_response(self, status): seen['status']=status
        def send_header(self, *args): pass
        def end_headers(self): pass
        def wfile(self): pass
    monkeypatch.setattr(push_console, 'parse_environment', lambda value: {'NOTIFY_PUSH_TOKEN':'secret', 'NOTIFY_PUSH_API':'https://api.example:9443', 'NOTIFY_CENTER_PORT':'8091'})
    monkeypatch.setattr(push_console.http.client, 'HTTPSConnection', Conn)
    class Writer:
        def write(self, data): pass
    h=Handler(); h.wfile=Writer()
    push_console.serve(h, type('Store', (), {'primary_env':'fixture'})(), 'csrf')
    assert (seen['host'], seen['port'], seen['path']) == ('api.example', 9443, '/v1/push/config')
    assert seen['headers']['Authorization'] == 'Bearer secret'


def test_contract_dependency_lock_is_hash_pinned():
    from pathlib import Path
    lock = Path(__file__).parents[1] / 'deploy/container/requirements-web-push.txt'
    lines = [line for line in lock.read_text().splitlines() if line and not line.startswith('#')]
    assert lines and all('==' in line and '--hash=sha256:' in line for line in lines)
    docker = (lock.parent / 'Dockerfile.runtime').read_text()
    assert '--no-deps --require-hashes -r deploy/container/requirements-web-push.txt' in docker
