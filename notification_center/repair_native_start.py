'''Notice Place authority for one model invocation on an opted-in repair lease.'''
from __future__ import annotations

import json
import re
import time

from . import herder_bans as policy
from . import herder_bans_store as bans
from . import repair_pull as rule

SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS repair_native_claims (
        worker TEXT NOT NULL, request_key TEXT NOT NULL, reference TEXT NOT NULL UNIQUE,
        blocked INTEGER NOT NULL DEFAULT 0, route_json TEXT,
        PRIMARY KEY (worker, request_key))''',
    '''CREATE TABLE IF NOT EXISTS repair_native_invocations (
        reference TEXT NOT NULL, invocation TEXT NOT NULL,
        PRIMARY KEY (reference, invocation))''',
)
_BINDING = {'reference', 'instance', 'account', 'model', 'session', 'invocation'}
_NAME = re.compile(r'[A-Za-z0-9._:/-]{1,200}')
REFERENCE = re.compile(r'[a-f0-9]{32}')
MAX_GRANT_MS = 1000
MAX_BANS_AGE = 600  # a fresh copy is normally kept by #81's four-minute heartbeats


def _binding(body):
    if set(body) != _BINDING:
        raise rule.Invalid('native-start requires exactly the invocation binding')
    link = rule.session(body['session'])
    if not link or link != body['session'] or link['harness'] != 'opencode':
        raise rule.Invalid('native-start needs an exact OpenCode session')
    for key in _BINDING - {'session'}:
        if not isinstance(body[key], str) or not _NAME.fullmatch(body[key]):
            raise rule.Invalid(f'invalid native-start {key}')
    if not REFERENCE.fullmatch(body['reference']) or any(
            not all(body[key].split('/')) or '/' not in body[key] for key in ('account', 'model')):
        raise rule.Invalid('native-start needs an exact claim, account and provider/model')
    return link


def opted_in(db, worker, key):
    return db.execute('SELECT * FROM repair_native_claims WHERE worker=? AND request_key=?',
                      (worker, key)).fetchone()


def _verdict(copy, project, instance, account, model, now):
    if not copy or not copy.get('view') or not 0 <= now - copy['fetched_at'] < MAX_BANS_AGE:
        return 'unknown'
    if not model.startswith('minimax-coding-plan/'):
        return 'refused'
    view = copy['view']
    if len(policy.owners(view, project)) != 1:
        return 'unknown'
    place = f'{instance}/{model}'
    matches = [(len(known), name) for name, places in view['accountPlaces'].items()
               for known in places if policy.begins(place, known)]
    if not matches or len({name for length, name in matches if length == max(matches)[0]}) != 1:
        return 'unknown'
    verdict = policy.check(copy, project, instance, model)
    return verdict['verdict'] if verdict['account'] == account else 'refused'


def admit(center, worker, job_id, body, now=None):
    from . import repair_pull_store as store

    link = _binding(body)
    owner, ref = worker['worker'], body['reference']
    db = center._connection
    route = json.dumps({k: body[k] for k in ('instance', 'account', 'model')}, sort_keys=True)
    clock = time.time if now is None else lambda: now
    with center._lock, db:
        claim = db.execute('SELECT * FROM repair_native_claims WHERE worker=? AND reference=?', (owner, ref)).fetchone()
        if claim is None:
            return {'verdict': 'unknown'}
        row, lease = store._held(center, worker, job_id, claim['request_key'])
        started = clock()
        copy = bans.current(db)
        incident = center.get_incident(row['incident_id'])
        if claim['blocked']:
            return {'verdict': 'refused'}
        if (lease['lease_until'] <= started or row['status'] != 'sending' or lease['report_json'] is not None
                or not incident or incident['state'] not in ('open', 'acknowledged')
                or (incident.get('snoozed_until') or 0) > started
                or center._delivery_denial_reason(row['incident_id'], row['channel'],
                                                  json.loads(row['target_json'] or '{}'))
                or (lease['session_json'] and json.loads(lease['session_json']) != link)
                or (claim['route_json'] and claim['route_json'] != route)):
            verdict = 'refused'
        else:
            verdict = _verdict(copy, row['project'], body['instance'], body['account'], body['model'], started)
        if verdict == 'allowed':
            used = db.execute('INSERT OR IGNORE INTO repair_native_invocations VALUES (?,?)', (ref, body['invocation']))
            if used.rowcount != 1:
                verdict = 'refused'
        if verdict != 'allowed':
            db.execute('UPDATE repair_native_claims SET blocked=1 WHERE reference=?', (ref,))
            return {'verdict': verdict}

        db.execute('UPDATE repair_native_claims SET route_json=? WHERE reference=?', (route, ref))
        if not lease['session_json']:
            store._link_session(center, row, link)
        end = min(lease['lease_until'], copy['fetched_at'] + MAX_BANS_AGE, started + MAX_GRANT_MS / 1000)
        valid_ms = min(MAX_GRANT_MS, int((end - clock()) * 1000))
        if valid_ms <= 0:
            db.execute('UPDATE repair_native_claims SET blocked=1 WHERE reference=?', (ref,))
            return {'verdict': 'refused'}
        return {'verdict': 'allowed', 'job_id': job_id, 'binding': dict(body), 'valid_for_ms': valid_ms}
