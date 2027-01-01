"""Owner-scoped Web Push. Only opaque device ids enter delivery history."""
import base64
import hashlib
import json
import os
import re
import secrets
import stat
import time
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
from urllib.parse import urlencode, urlsplit


def setting(name):
    return os.getenv('NOTIFY_PUSH_' + name, '').strip()


def permits_request(method, path, authorization):
    token = setting('TOKEN')
    if token and secrets.compare_digest(authorization.encode(), ('Bearer ' + token).encode()):
        return True
    if method not in {'POST', 'DELETE'} or path != '/v1/push/subscriptions':
        return False
    expected = setting('RELAY_TOKEN_SHA256')
    if not re.fullmatch(r'[a-f0-9]{64}', expected):
        return False
    bearer = authorization.removeprefix('Bearer ')
    if bearer == authorization or not bearer:
        return False
    return secrets.compare_digest(hashlib.sha256(bearer.encode()).hexdigest(), expected)


def key():
    from py_vapid import Vapid
    with open(setting('KEY'), 'rb') as stream:
        mode = os.fstat(stream.fileno()).st_mode
        if not stat.S_ISREG(mode) or stat.S_IMODE(mode) & 0o007:
            raise ValueError('invalid key permissions')
        encoded = stream.read(256).decode('ascii').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', encoded):
        raise ValueError('invalid key format')
    return Vapid.from_string(encoded)


def config():
    if not setting('KEY'):
        return {'enabled': False, 'reason': 'no_key'}
    if not setting('OWNER'):
        return {'enabled': False, 'reason': 'no_owner'}
    if not all(setting(k) for k in ('TOKEN',)) or not setting('SUBJECT').startswith(('mailto:', 'https://')):
        return {'enabled': False, 'reason': 'no_owner'}
    try:
        import pywebpush
    except ImportError:
        return {'enabled': False, 'reason': 'no_library'}
    try:
        from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
        raw = key().public_key.public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
        if len(raw) != 65:
            raise ValueError('invalid public key')
    except Exception:
        return {'enabled': False, 'reason': 'bad_key'}
    return {'enabled': True, 'reason': '', 'applicationServerKey': base64.urlsafe_b64encode(raw).decode().rstrip('=')}
def allowed(endpoint):
    if not isinstance(endpoint, str) or not re.fullmatch(r'https://[a-z0-9.-]+/[!-~]+', endpoint) or len(endpoint) > 2048:
        return False
    url = urlsplit(endpoint)
    return not url.fragment and (
        url.hostname in {'fcm.googleapis.com', 'updates.push.services.mozilla.com', 'web.push.apple.com'}
        or url.hostname.endswith('.push.apple.com')
        or url.hostname.endswith('.notify.windows.com')
    )


def validate(keys):
    from cryptography.hazmat.primitives.asymmetric import ec
    if not isinstance(keys, dict) or not {'auth', 'p256dh'} <= keys.keys():
        raise ValueError
    for name, size in [('auth', 22), ('p256dh', 87)]:
        if not isinstance(keys[name], str) or not re.fullmatch(r'[A-Za-z0-9_-]{%d}' % size, keys[name]):
            raise ValueError
    ec.EllipticCurvePublicKey.from_encoded_point(ec.SECP256R1(), base64.urlsafe_b64decode(keys['p256dh'] + '='))


def ensure_name_column(db):
    if 'name' not in {row['name'] for row in db.execute('PRAGMA table_info(push_subscriptions)')}:
        db.execute('ALTER TABLE push_subscriptions ADD COLUMN name TEXT')
def api(center, method, route, body):
    settings = config()
    if method == 'GET' and route == 'config':
        return settings
    owner = setting('OWNER')
    if not owner or not settings['enabled'] and method == 'POST':
        raise ValueError
    db = center._connection
    with center._lock, db:
        if method == 'GET' and route == 'subscriptions':
            ensure_name_column(db)
            return {'devices': [dict(row) for row in db.execute('SELECT id,created_at,name FROM push_subscriptions WHERE owner=? ORDER BY created_at', (owner,))]}
        endpoint = body.get('endpoint')
        if method == 'POST' and route == 'subscriptions' and allowed(endpoint):
            keys = body.get('keys')
            validate(keys)
            keys = {name: keys[name] for name in ('auth', 'p256dh')}
            name = body.get('name')
            name = name.strip()[:80] if isinstance(name, str) else None
            ensure_name_column(db)
            db.execute('INSERT INTO push_subscriptions(id,owner,endpoint,keys_json,created_at,name) VALUES(?,?,?,?,?,?) '
                       'ON CONFLICT(owner,endpoint) DO UPDATE SET keys_json=excluded.keys_json,name=coalesce(excluded.name,push_subscriptions.name)',
                       (uuid.uuid4().hex, owner, endpoint, json.dumps(keys), time.time(), name))
            return dict(db.execute('SELECT id FROM push_subscriptions WHERE owner=? AND endpoint=?', (owner, endpoint)).fetchone())
        device = db.execute('SELECT id FROM push_subscriptions WHERE owner=? AND (endpoint=? OR id=?)',
                            (owner, str(endpoint), str(body.get('id')))).fetchone()
        if method == 'DELETE' and route == 'subscriptions':
            if device:
                db.execute('DELETE FROM push_subscriptions WHERE id=?', (device['id'],))
            return {'removed': bool(device)}
        if method == 'POST' and route == 'test' and device:
            now = time.time()
            ident = 'push_test_' + uuid.uuid4().hex
            db.execute("INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,created_at,updated_at,resolved_at) "
                       "VALUES(?,'noticeplace',?,'notice','notice','Проверка Notice Place','Уведомления включены',?,'resolved',1,?,?,?)",
                       (ident, owner, ident, now, now, now))
            return {'delivery': center._schedule_delivery(ident, 'web.push', 'test', now, {'device': device['id'], 'state': 'test'})}
    raise ValueError


def schedule(center, ident, now, resolved=False):
    if not setting('KEY') or not setting('OWNER'):
        return
    db = center._connection
    row = db.execute('SELECT * FROM incidents WHERE id=?', (ident,)).fetchone()
    if row['recipient'] != setting('OWNER') or row['kind'] != 'incident' or not config()['enabled']:
        return
    if not resolved and not (row['severity'] in ('emergency', 'critical') or
                             row['severity'] == 'important' and setting('IMPORTANT') == '1'):
        return
    state = 'resolved' if resolved else 'open'
    for device in db.execute('SELECT id FROM push_subscriptions WHERE owner=?', (row['recipient'],)).fetchall():
        if resolved and not db.execute('SELECT 1 FROM deliveries WHERE delivery_key=?',
                                       (f"{ident}:web.push:open:{device['id']}",)).fetchone():
            continue
        center._schedule_delivery(ident, 'web.push', state + ':' + device['id'], now, {'device': device['id'], 'state': state})


def public_origin(value):
    """Only an explicit HTTP(S) origin can send a browser to another site."""
    if len(value) > 1024 or any(c.isspace() or ord(c) < 33 or ord(c) == 127 or c in '\\?#%^<>|' for c in value):
        return ''
    try:
        parts = urlsplit(value)
        _ = parts.port
    except ValueError:
        return ''
    if (parts.scheme not in ('http', 'https') or not parts.hostname
            or parts.username is not None or parts.password is not None
            or parts.path not in ('', '/')):
        return ''
    return parts.scheme + '://' + parts.netloc


def notification(row, state, count):
    title = ' '.join(row['title'].split())[:150]
    since = datetime.fromtimestamp(row['created_at'], timezone.utc).astimezone(ZoneInfo(setting('TZ') or 'Europe/Moscow')).strftime('%H:%M')
    body = 'С ' + since + ' · ' + ' '.join((row['operator_note'] or row['body'] or 'Ожидает проверки').split())[:260]
    if state == 'resolved':
        title, body = 'Починено: ' + title, 'Инцидент закрыт · начало в ' + since
    elif count > 1:
        title, body = f'Аварий: {count}', title + ' · с ' + since
    path = '/admin/' if count > 1 or state == 'test' else '/admin/?' + urlencode({'incident': row['id']})
    return dict(kind='incident', id=row['id'], tag=row['id'], severity=row['severity'], state=state,
                title=title, body=body, url=public_origin(setting('PUBLIC_ORIGIN')) + path)


def send(device, payload):
    import requests
    from pywebpush import webpush, WebPushException
    class Direct(requests.Session):
        def post(self, *args, **kwargs):
            return super().post(*args, **kwargs, allow_redirects=False)
    if not allowed(device['endpoint']):
        return 400
    ttl, urgency = {'emergency': (60, 'high'), 'critical': (300, 'high'), 'important': (600, 'normal')}.get(payload['severity'], (60, 'normal'))
    if payload['state'] == 'resolved':
        ttl, urgency = 600, 'low'
    with Direct() as session:
        session.trust_env = False
        try:
            return webpush(dict(endpoint=device['endpoint'], keys=json.loads(device['keys_json'])),
                           json.dumps(payload, ensure_ascii=False), vapid_private_key=key(),
                           vapid_claims={'sub': setting('SUBJECT')}, ttl=ttl, headers={'Urgency': urgency},
                           timeout=4, requests_session=session).status_code
        except WebPushException as exc:
            if exc.response is None:
                raise
            return exc.response.status_code


def drain(center):
    if not config()['enabled']:
        return
    db = center._connection
    with center._lock, db:
        rows = db.execute("SELECT i.*,d.id AS delivery,d.target_json,d.created_at AS queued FROM deliveries d "
                          "JOIN incidents i ON i.id=d.incident_id WHERE d.channel='web.push' AND d.status='queued' "
                          "AND i.recipient=? ORDER BY d.created_at LIMIT 100", (setting('OWNER'),)).fetchall()
        if not rows:
            return
        target = json.loads(rows[0]['target_json'])
        batch = [row for row in rows if row['target_json'] == rows[0]['target_json'] and row['queued'] < rows[0]['queued'] + 60]
        if target['state'] != 'open':
            batch = batch[:1]
        device = db.execute('SELECT * FROM push_subscriptions WHERE owner=? AND id=?', (setting('OWNER'), target['device'])).fetchone()
        pending = 'reconciliation_pending' if device else 'cancelled'
        for row in batch:
            if not db.execute("UPDATE deliveries SET status=?,attempt=attempt+1,updated_at=? WHERE id=? AND status='queued'",
                              (pending, time.time(), row['delivery'])).rowcount:
                raise RuntimeError('push already claimed')
    if not device:
        return
    lead = max(batch, key=lambda row: {'emergency': 3, 'critical': 2}.get(row['severity'], 1))
    try:
        code = send(device, notification(lead, target['state'], len(batch)))
    except Exception:
        # Web Push has no query-by-id. Retain the reservation without replay.
        with center._lock, db:
            for row in batch:
                db.execute("UPDATE deliveries SET last_error='push acceptance unconfirmed' WHERE id=?", (row['delivery'],))
        return
    accepted = 200 <= code < 300
    result = json.dumps(dict(http_status=code, accepted=accepted, count=len(batch), delivery=lead['delivery']))
    with center._lock, db:
        if code in (404, 410):
            db.execute('DELETE FROM push_subscriptions WHERE id=? AND keys_json=?', (device['id'], device['keys_json']))
        for row in batch:
            db.execute('UPDATE deliveries SET status=?,result_json=?,updated_at=? WHERE id=?',
                       ('sent' if accepted else 'failed', result, time.time(), row['delivery']))
            center._audit(row['id'], 'push_result', 'web.push', json.loads(result))
