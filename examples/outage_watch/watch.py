"""Run with PYTHONPATH=python python3 examples/outage_watch/watch.py config.json [more.json]."""
import http.client
import io
import json
import math
import os
import random
import ssl
import sys
import time
import uuid
import wave
from functools import lru_cache
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote, urlencode, urlsplit

from notify_center_client import NotificationCenterClient, NotificationCenterError, SourceVerifier, VerificationPending


def secret(path):
    return Path(path).read_text().strip()


@lru_cache(maxsize=2)
def context(ca):
    return ssl.create_default_context(cafile=ca)


def connection(url, ca=None, timeout=3):
    p = urlsplit(url)
    if p.scheme == 'http' and p.hostname == '127.0.0.1':
        return http.client.HTTPConnection(p.netloc, timeout=timeout)
    if p.scheme != 'https':
        raise ValueError('HTTPS required')
    return http.client.HTTPSConnection(p.netloc, timeout=timeout, context=context(ca))


def right_answer(expected, body):
    """Judge what a service answered: a page that opens proves nothing about the model behind it."""
    if 'dimensions' in expected:
        vector = json.loads(body)['data'][0]['embedding']
        return (len(vector) == expected['dimensions'] and all(math.isfinite(x) for x in vector)
                and any(vector))
    if 'words' in expected:
        heard = json.loads(body)['text'].casefold()
        return all(word.casefold() in heard for word in expected['words'])
    if 'sound_bytes' in expected:
        return len(body) >= expected['sound_bytes'] and body.startswith((b'RIFF', b'ID3', b'\xff', b'OggS', b'fLaC'))
    raise ValueError('unknown expectation')


def new_recording(sound, silence):
    """The same words with a little silence behind them: a file seen before is answered from a cache."""
    if not sound.startswith(b'RIFF'):
        return sound
    out = io.BytesIO()
    with wave.open(io.BytesIO(sound)) as old, wave.open(out, 'wb') as new:
        new.setparams(old.getparams())
        new.writeframes(old.readframes(old.getnframes()) + bytes(silence*old.getsampwidth()*old.getnchannels()))
    return out.getvalue()


def question(target):
    """Content type and body of the real request: JSON, a form, or a file upload with its fields."""
    if 'form' in target:
        return 'application/x-www-form-urlencoded', urlencode(target['form']).encode()
    if 'upload' not in target:
        return 'application/json', json.dumps(target['ask'], ensure_ascii=False).encode()
    edge = uuid.uuid4().hex
    fields = ''.join(f'--{edge}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n{value}\r\n'
                     for name, value in target.get('ask', {}).items())
    head = (f'--{edge}\r\nContent-Disposition: form-data; name="file"; filename="probe.wav"\r\n'
            'Content-Type: audio/wav\r\n\r\n')
    return (f'multipart/form-data; boundary={edge}',
            (fields+head).encode()+new_recording(Path(target['upload']).read_bytes(), random.randrange(1, 24000))+f'\r\n--{edge}--\r\n'.encode())


def answers(target):
    kind, body = question(target)
    headers = {'Content-Type': kind}
    if 'token_file' in target:
        headers['Authorization'] = 'Bearer ' + secret(target['token_file'])
    conn = connection(target['url'], target.get('ca_file'), target.get('timeout', 30))
    try:
        conn.request('POST', urlsplit(target['url']).path, body, headers)
        response = conn.getresponse()
        return response.status == 200 and right_answer(target['answer'], response.read(8*1048576))
    finally:
        conn.close()


def probe(target):
    url = target['url']
    path = urlsplit(url).path or '/'
    headers = {}
    try:
        if 'answer' in target:
            return answers(target)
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
    except (OSError, http.client.HTTPException, ValueError, LookupError, TypeError, AttributeError,
            EOFError, wave.Error):
        return False


def sample(targets):
    with ThreadPoolExecutor(max_workers=5) as pool:
        return [name for name, ok in zip(targets, pool.map(probe, targets.values())) if not ok]


def remember(history, targets, bad, last):
    """The latest results of every target, 1 for a miss, the newest at the end."""
    return {name: (history.get(name, []) + [int(name in bad)])[-last:] for name in targets}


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
    # Three misses among the last three by default; a longer memory also sees a
    # service that answers only some of its requests.
    state['history'] = remember(state.get('history', {}), targets, bad, cfg.get('last', 3))
    state.pop('counts', None)
    failed = [n for n, results in state['history'].items() if sum(results) >= 3]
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

    if not bad and not alarm:
        state.pop('severity', None)
    if available and alarm and state.get('severity') not in (alarm[0], 'emergency'):
        key = uuid.uuid4().hex
        state.update(severity=alarm[0], event_key=key, event_status='reconciliation_pending')
        save(path, state)
        try:
            client = NotificationCenterClient(base+'/v1/events', secret(cfg['token_file']), request_timeout=3)
            receipt = client.emit(project=cfg['project'], severity=alarm[0], title=alarm[1],
                body='\n'.join(filter(None, ['Затронуты: '+', '.join(failed), cfg.get('about')])), dedup_key=group, source_id=group,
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


def run(configs):
    """Every config is a source of its own: one incident each, and one repair."""
    due = [0.0] * len(configs)
    while True:
        for number, config in enumerate(configs):
            if time.monotonic() >= due[number]:
                due[number] = time.monotonic() + config.get('every', 30)
                tick(config, Path(config['state_dir']))
        time.sleep(max(0.1, min(due) - time.monotonic()))


if __name__ == '__main__':
    os.umask(0o077)
    loaded = [json.loads(Path(name).read_text()) for name in sys.argv[1:]]
    for ca in {t.get('ca_file') for config in loaded for t in config['targets'].values()}:
        context(ca)
    run(loaded)
