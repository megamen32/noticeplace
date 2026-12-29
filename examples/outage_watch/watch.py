"""Run with PYTHONPATH=python python3 examples/outage_watch/watch.py config.json."""
import http.client
import json
import os
import ssl
import sys
import time
import uuid
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlsplit

from notify_center_client import NotificationCenterClient, NotificationCenterError, SourceVerifier, VerificationPending


def secret(path):
    return Path(path).read_text().strip()


@lru_cache(maxsize=2)
def context(ca):
    return ssl.create_default_context(cafile=ca)


def connection(url, ca=None):
    p = urlsplit(url)
    if p.scheme == 'http' and p.hostname == '127.0.0.1':
        return http.client.HTTPConnection(p.netloc, timeout=3)
    if p.scheme != 'https':
        raise ValueError('HTTPS required')
    return http.client.HTTPSConnection(p.netloc, timeout=3, context=context(ca))


def probe(target):
    url = target['url']
    path = urlsplit(url).path or '/'
    headers = {}
    try:
        if 'node' in target:
            path = path.rstrip('/') + '/api/v1/nodes/' + quote(target['node'], safe='')
            headers['Authorization'] = 'Bearer ' + secret(target['token_file'])
        elif urlsplit(url).query:
            path += '?' + urlsplit(url).query
        conn = connection(url, target.get('ca_file'))
        try:
            conn.request('GET', path, headers=headers)
            response = conn.getresponse()
            if 'node' in target:
                return response.status == 200 and any(
                    c['type'] == 'Ready' and c['status'] == 'True'
                    for c in json.loads(response.read(1048576))['status']['conditions'])
            if 'redirect' in target:
                return response.status == 302 and response.getheader('Location') == target['redirect']
            return response.status == target.get('status', 200) < 400
        finally:
            conn.close()
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return False


def sample(targets):
    with ThreadPoolExecutor(max_workers=5) as pool:
        return [name for name, ok in zip(targets, pool.map(probe, targets.values())) if not ok]


def decision(targets, failed):
    if not failed:
        return None
    nodes = [n for n in failed if 'node' in targets[n]]
    login = [n for n in failed if targets[n].get('role') == 'signin']
    if nodes:
        return 'emergency', 'Узел недоступен или не готов: ' + ', '.join(nodes)
    if login:
        return 'emergency', 'Не работает вход: ' + ', '.join(login)
    if len(failed) > 1:
        return 'emergency', 'Возможен общий сбой доступа'
    return 'critical', 'Сервис недоступен: ' + failed[0]


def save(path, state):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(state, f)
        f.flush()
        os.fsync(f.fileno())
    tmp.replace(path)


def telegram(cfg, base):
    conn = connection(base)
    try:
        body = dict(chat_id=cfg['chat_id'], text='Notice Place: центр оповещений недоступен. Проверьте приём событий.')
        conn.request('POST', '/bot'+secret(cfg['telegram_token_file'])+'/sendMessage',
                     json.dumps(body), {'Content-Type':'application/json'})
        if not json.loads(conn.getresponse().read(65536)).get('ok'):
            raise OSError('Telegram rejected alert')
    finally:
        conn.close()


def tick(cfg, directory, telegram_base='https://api.telegram.org'):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = directory/'state.json'
    state = json.loads(path.read_text()) if path.exists() else {}
    targets = cfg['targets']
    bad = sample(targets)
    counts = {n: min(3, state.get('counts', {}).get(n, 0)+1) for n in bad}
    state['counts'] = counts
    failed = [n for n in bad if counts[n] == 3]
    alarm = decision(targets, failed)
    group = cfg['group']
    base = cfg['center'].rstrip('/')

    def verify(identity):
        if identity.get('correlation_id') == group and state.get('event_status') == 'reconciliation_pending':
            state['event_status'] = 'observed_open'
        fresh = sample(targets)
        return dict(observed_state='degraded' if fresh else 'healthy',
                    evidence_refs=['probe:'+n for n in (fresh or targets)])

    errors = (OSError, ValueError, KeyError, http.client.HTTPException, NotificationCenterError, VerificationPending)
    available = True
    try:
        token = secret(cfg['verifier_file'])
        verifier = SourceVerifier(base, token, cfg['project'], group, group, directory)
        verifier.tick(verify, max_checks=1)
    except errors:
        available = False

    if not bad:
        state.pop('severity', None)
    if available and alarm and state.get('severity') not in (alarm[0], 'emergency'):
        key = uuid.uuid4().hex
        state.update(severity=alarm[0], event_key=key, event_status='reconciliation_pending')
        save(path, state)
        try:
            client = NotificationCenterClient(base+'/v1/events', secret(cfg['token_file']), request_timeout=3)
            receipt = client.emit(project=cfg['project'], severity=alarm[0], title=alarm[1],
                body='Затронуты: '+', '.join(failed), dedup_key=group, source_id=group,
                host_id=group, signal_type='availability', problem_type='outage', correlation_id=group,
                observed_at=time.time(), event_type='health.degraded', idempotency_key=key)
            state.update(event_status='sent', incident=receipt['incident_id'])
        except errors:
            available = False

    if alarm and state.get('event_status') == 'reconciliation_pending':
        available = False
    state['misses'] = 0 if available else state.get('misses', 0)+1
    if available:
        state.pop('fallback', None)
    elif (state['misses'] >= 3 or alarm) and not state.get('fallback'):
        state['fallback'] = dict(key=uuid.uuid4().hex, status='reconciliation_pending')
        save(path, state)
        try:
            telegram(cfg, telegram_base)
            state['fallback']['status'] = 'sent'
        except errors:
            print('Fallback unconfirmed; inspect receipt before retry', file=sys.stderr)
    save(path, state)


if __name__ == '__main__':
    os.umask(0o077)
    config = json.loads(Path(sys.argv[1]).read_text())
    for ca in {t.get('ca_file') for t in config['targets'].values()}:
        context(ca)
    while True:
        start = time.monotonic()
        tick(config, Path(config['state_dir']))
        time.sleep(max(0, start+30-time.monotonic()))
