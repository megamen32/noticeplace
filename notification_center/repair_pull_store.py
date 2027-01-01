"""Effects of the pulled repair worker API: tokens, leases and reports.

The decisions live in repair_pull.py. Here the durable rows change: a worker
token is stored as a hash only, a claim is bound to (worker, request_key) so a
repeated claim returns the same job, and a lease is kept in its own table next
to the existing delivery row, which stays the queue.
"""
from __future__ import annotations

import hashlib
import json
import logging
import secrets
import time
from typing import Any, Mapping

from . import herder_bans as bans_rule
from . import herder_bans_store as bans
from . import repair_batch as batch
from . import repair_pull as rule
from . import repair_native_start as native_start
from .incident_story import clip

_LOG = logging.getLogger(__name__)

_SCHEMA = (
    '''CREATE TABLE IF NOT EXISTS repair_worker_tokens (
        token_hash TEXT PRIMARY KEY, worker TEXT NOT NULL UNIQUE, projects_json TEXT NOT NULL,
        created_at REAL NOT NULL, revoked_at REAL)''',
    '''CREATE TABLE IF NOT EXISTS repair_pull_leases (
        delivery_id TEXT PRIMARY KEY, worker TEXT NOT NULL, request_key TEXT NOT NULL,
        lease_until REAL NOT NULL, expiries INTEGER NOT NULL DEFAULT 0, session_json TEXT,
        report_json TEXT, applied_at REAL, updated_at REAL NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS repair_pull_claims (
        worker TEXT NOT NULL, request_key TEXT NOT NULL, delivery_id TEXT NOT NULL,
        created_at REAL NOT NULL, PRIMARY KEY (worker, request_key))''',
    *native_start.SCHEMA,
    batch.SCHEMA,
    bans.SCHEMA,
)


class Forbidden(PermissionError):
    """The job belongs to a project this worker is not listed for (403)."""


class NotFound(LookupError):
    """No such pulled job (404)."""


class LeaseLost(RuntimeError):
    """The caller does not hold the job's current lease (409)."""


def ensure_schema(connection) -> None:
    for statement in _SCHEMA:
        connection.execute(statement)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode('utf-8')).hexdigest()


def issue_worker_token(center, worker: str, projects: list[str]) -> str:
    """Create one worker token; only its hash is stored. Returned once."""
    if not worker or not projects or not all(isinstance(p, str) and p for p in projects):
        raise ValueError('a worker name and at least one project are required')
    token = 'npw_' + secrets.token_urlsafe(32)
    with center._lock, center._connection:
        ensure_schema(center._connection)
        center._connection.execute(
            'INSERT INTO repair_worker_tokens(token_hash, worker, projects_json, created_at) VALUES (?,?,?,?)',
            (_hash(token), worker, json.dumps(sorted(set(projects))), time.time()))
    return token


def authenticate(center, token: str) -> dict[str, Any] | None:
    with center._lock, center._connection:
        ensure_schema(center._connection)
        row = center._connection.execute(
            'SELECT worker, projects_json FROM repair_worker_tokens WHERE token_hash=? AND revoked_at IS NULL',
            (_hash(token),)).fetchone()
    if row is None:
        return None
    return {'worker': row['worker'], 'projects': json.loads(row['projects_json'])}


def _lease(db, delivery_id: str):
    return db.execute('SELECT * FROM repair_pull_leases WHERE delivery_id=?', (delivery_id,)).fetchone()


def _delivery(db, delivery_id: str):
    return db.execute('''SELECT d.*, i.project FROM deliveries d JOIN incidents i ON i.id=d.incident_id
        WHERE d.id=? AND d.channel IN (?,?)''', (delivery_id, *rule.CHANNELS)).fetchone()


def _latest_diagnosis(db, incident_id: str) -> dict[str, Any] | None:
    row = db.execute('''SELECT l.report_json FROM repair_pull_leases l JOIN deliveries d ON d.id=l.delivery_id
        WHERE d.incident_id=? AND d.channel=? AND l.report_json IS NOT NULL
        ORDER BY d.created_at DESC LIMIT 1''', (incident_id, rule.DIAGNOSIS)).fetchone()
    if row is None:
        return None
    report = json.loads(row['report_json'])
    return {'summary': report['summary'], 'options': report['options'], 'outcome': report['outcome']}


def _job(center, row, lease) -> dict[str, Any]:
    """The answer to a claim: everything the worker needs to start."""
    db = center._connection
    incident = center.get_incident(row['incident_id'])
    facts = rule.incident_facts(incident)
    job_kind = rule.kind(row['channel'], row['delivery_key'])
    job = {'job_id': row['id'], 'kind': job_kind, 'project': row['project'], 'incident': facts,
           'status': row['status'], 'request_key': lease['request_key'], 'lease_until': lease['lease_until']}
    target = json.loads(row['target_json'] or '{}')
    diagnosis = _latest_diagnosis(db, row['incident_id'])
    plan = continuation = None
    if job_kind == 'repair':
        selected = center.latest_health_selection(row['incident_id']) or {}
        plan_id = str(selected.get('plan_id') or row['delivery_key'].rsplit(':plan:', 1)[-1])
        title = next((o['title'] for o in (diagnosis or {}).get('options', []) if o['id'] == plan_id), plan_id)
        selected_option = next((o for o in (diagnosis or {}).get('options', []) if o['id'] == plan_id), {})
        plan = job['plan'] = {'id': plan_id, 'title': title}
        if selected_option.get('off_watch') is True:
            plan['off_watch'] = True
    if job_kind == 'continuation':
        continuation = job['continuation'] = {k: v for k, v in (target.get('source_check_continuation') or {}).items()
                                              if k in ('session_id', 'harness', 'attempt_id', 'evidence_refs')}
    if diagnosis:
        job['diagnosis'] = diagnosis
    model = str(target.get('incident_model') or '')
    if model and not model.startswith('project:'):
        job['model'] = model
    others = [rule.incident_facts(center.get_incident(i)) for i in batch.members(db, row['incident_id'])]
    others = [f for f in others if f['state'] in ('open', 'acknowledged', 'snoozed')]
    if others:
        job['also'] = [{k: f[k] for k in ('id', 'title', 'severity', 'source_id', 'host_id') if k in f} for f in others]
    job['prompt'] = (rule.prompt(job_kind, facts, plan=plan, diagnosis=diagnosis, continuation=continuation)
                     + batch.brief(others))
    if guarded := native_start.opted_in(db, lease['worker'], lease['request_key']):
        job['native_admission'] = guarded['reference']
    job['bans'] = bans.brief(db, row['project'])  # the dated copy as far as this project goes
    return job


def claim(center, worker: Mapping[str, Any], body: Mapping[str, Any], now: float | None = None,
          waited: int | None = None) -> dict[str, Any] | None:
    """Hand out the oldest due job; with `waited` only a critical one that sat unclaimed that long."""
    key, seconds = rule.request_key(body), rule.lease_seconds(body)
    native = body.get('native_admission', False)
    if not isinstance(native, bool):
        raise rule.Invalid('native_admission must be a boolean')
    projects = worker['projects']
    project = body.get('project')
    if 'project' in body:
        if not isinstance(project, str) or not project:
            raise rule.Invalid('project must be a non-empty string')
        if project not in projects:
            raise Forbidden('this worker is not listed for the project')
        projects = [project]
    now = time.time() if now is None else now
    bans.keep(center, body, worker['worker'], now)  # herder's live list, when the call carries one
    expire_leases(center, now)
    from .repair_loop import claim_allowed
    db = center._connection
    with center._lock, db:
        ensure_schema(db)
        bound = db.execute('SELECT delivery_id FROM repair_pull_claims WHERE worker=? AND request_key=?',
                           (worker['worker'], key)).fetchone()
        if bound is not None:
            row = _delivery(db, bound['delivery_id'])
            if row is None:
                raise NotFound('no such repair job')
            if row['project'] not in projects:
                raise LeaseLost('this request key is bound to a different project')
            lease = _lease(db, row['id'])
            guarded = native_start.opted_in(db, worker['worker'], key)
            current_native = lease and native_start.opted_in(db, lease['worker'], lease['request_key'])
            if (native or guarded or current_native) and (not lease or lease['worker'] != worker['worker']
                                                          or lease['request_key'] != key):
                raise LeaseLost('this request does not hold the lease')
            return _job(center, row, lease or {'worker': '', 'request_key': key, 'lease_until': 0})
        batch.release_left_behind(db, now)
        late = '' if waited is None else f" AND d.due_at<=? AND i.severity IN ({','.join('?' for _ in rule.CRITICAL)})"
        queued = db.execute(f'''SELECT d.*, i.project FROM deliveries d JOIN incidents i ON i.id=d.incident_id
            WHERE d.channel IN (?,?) AND d.status='queued' AND d.due_at<=?{late}
            AND i.state IN ('open','acknowledged') AND (i.snoozed_until IS NULL OR i.snoozed_until<=?)
            AND i.project IN ({','.join('?' for _ in projects)})
            ORDER BY d.due_at, d.created_at, d.rowid LIMIT 100''',
            (*rule.CHANNELS, now, *((now - waited, *rule.CRITICAL) if waited is not None else ()), now, *projects)).fetchall()
        rows = []
        for row in queued:
            denial = center._delivery_denial_reason(row['incident_id'], row['channel'], json.loads(row['target_json'] or '{}'))
            if denial:
                db.execute("UPDATE deliveries SET status='cancelled',last_error=?,updated_at=? WHERE id=? AND status=?",
                           (denial, now, row['id'], row['status']))
                continue
            rows.append(row)
        for row, joined in _handouts(db, rows, now):
            if not claim_allowed(center, row, now):
                if _delivery(db, row['id'])['status'] == 'cancelled':
                    # Too late for all of them: the message about the first one is enough.
                    batch.join(db, row['incident_id'], joined, now)
                    _stopped_together(center, row['incident_id'], batch.members(db, row['incident_id']))
                    batch.forget(db, row['incident_id'])
                continue
            receipt = {'route_id': rule.ROUTE_ID, 'status': 'running', 'worker': worker['worker']}
            moved = db.execute('''UPDATE deliveries SET status='sending', claimed_at=?, attempt=attempt+1,
                result_json=?, updated_at=? WHERE id=? AND status=? ''',
                (now, json.dumps(receipt), now, row['id'], row['status']))
            if moved.rowcount != 1:
                continue
            previous = _lease(db, row['id'])
            db.execute('''INSERT INTO repair_pull_leases(delivery_id, worker, request_key, lease_until, expiries, updated_at)
                VALUES (?,?,?,?,?,?) ON CONFLICT(delivery_id) DO UPDATE SET worker=excluded.worker,
                request_key=excluded.request_key, lease_until=excluded.lease_until, session_json=NULL, updated_at=excluded.updated_at''',
                (row['id'], worker['worker'], key, now + seconds, previous['expiries'] if previous else 0, now))
            db.execute('INSERT INTO repair_pull_claims VALUES (?,?,?,?)', (worker['worker'], key, row['id'], now))
            if native:
                db.execute('INSERT INTO repair_native_claims(worker, request_key, reference) VALUES (?,?,?)',
                           (worker['worker'], key, secrets.token_hex(16)))
            if joined:
                batch.join(db, row['incident_id'], joined, now)
                center._audit(row['incident_id'], 'repair_joined', 'policy', {'incidents': [r['incident_id'] for r in joined]})
            return _job(center, _delivery(db, row['id']), _lease(db, row['id']))
    return None


def _handouts(db, rows, now: float):
    """The queue as jobs: each with the other queued jobs that go out together with it."""
    busy, seen = batch.busy_projects(db), batch.running(db, rule.DIAGNOSIS)
    waiting = batch.joined_incidents(db)
    rows = [r for r in rows if r['incident_id'] not in waiting]
    for row in rows:
        key = batch.group_key(row, batch.continuation_of(row), rule.DIAGNOSIS)
        if key in seen:
            continue
        group = [r for r in rows if batch.group_key(r, batch.continuation_of(r), rule.DIAGNOSIS) == key] if key else [row]
        group = list({r['incident_id']: r for r in reversed(group)}.values())[::-1]  # the first job of each incident
        if key and key[1] == 'new':
            if row['project'] in busy or not batch.ready([r['created_at'] for r in group], now, batch.SETTLE_SECONDS):
                seen.add(key)
                continue
        joined = batch.together(key, group)
        if joined:
            seen.add(key)
        yield row, joined


def _held(center, worker, job_id: str, key: str):
    db = center._connection
    ensure_schema(db)
    row = _delivery(db, job_id)
    if row is None:
        raise NotFound('no such repair job')
    if row['project'] not in worker['projects']:
        raise Forbidden('this worker is not listed for the project')
    lease = _lease(db, job_id)
    if lease is None or lease['worker'] != worker['worker'] or lease['request_key'] != key:
        raise LeaseLost('this request does not hold the lease')
    return row, lease


def _running(db, row, lease, now: float) -> None:
    """Let a holder with a session go on after a missed heartbeat: it may well have worked.

    Nobody else got the job, so a late answer is better than a lost repair.
    """
    if row['status'] == 'failed' and row['last_error'] == rule.DID_NOT_FINISH and lease['session_json']:
        db.execute("UPDATE deliveries SET status='sending', last_error=NULL, updated_at=? WHERE id=?", (now, row['id']))
    elif row['status'] != 'sending':
        raise LeaseLost('the job is no longer running')


def heartbeat(center, worker, job_id: str, body: Mapping[str, Any], now: float | None = None) -> dict[str, Any]:
    key, seconds = rule.request_key(body), rule.lease_seconds(body)
    link = rule.session(body.get('session'))
    now = time.time() if now is None else now
    db = center._connection
    with center._lock:
        with db:
            row, lease = _held(center, worker, job_id, key)
            guarded = native_start.opted_in(db, worker['worker'], key)
            if guarded is not None and (lease['lease_until'] <= now or guarded['blocked']):
                raise LeaseLost('the native start claim is expired or blocked')
            if guarded is not None and ('start' in body or link is not None and not lease['session_json']):
                raise Forbidden('this claim requires native-start to admit a session')
            _running(db, row, lease, now)
            db.execute('UPDATE repair_pull_leases SET lease_until=?, updated_at=? WHERE delivery_id=?',
                       (max(lease['lease_until'], now + seconds), now, job_id))
        bans.keep(center, body, worker['worker'], now)  # a rejected lease keeps nothing
        copy = bans.current(db)
        start = bans_rule.ask(copy, body['start'], row['project']) if 'start' in body else None
        # A proposed session is not evidence that work can run unless the start passes the bans.
        # Keep the lease lock until the link is durable, then acknowledge that exact session.
        admitted = False
        if link and (start is None or start['verdict'] == 'allowed'):
            if not lease['session_json']:
                _link_session(center, row, link)
                admitted = True
            else:
                existing = json.loads(lease['session_json'])
                admitted = (existing['harness'], existing['id']) == (link['harness'], link['id'])
                if start is not None and not admitted:
                    raise LeaseLost('a different session is linked to this job')
        replies = db.execute('''SELECT id, payload_json, created_at FROM audit_events WHERE incident_id=?
            AND type='telegram_reply_recorded' AND created_at>=? ORDER BY created_at DESC, rowid DESC LIMIT 20''',
            (row['incident_id'], row['claimed_at'] or 0)).fetchall()
        lease_until = _lease(db, job_id)['lease_until']
    answer = {'job_id': job_id, 'lease_until': lease_until,
              'operator_replies': [{'id': r['id'], 'text': json.loads(r['payload_json']).get('text', ''), 'at': r['created_at']}
                                   for r in reversed(replies)],
              'bans': bans_rule.brief(copy, row['project'], now)}
    if start is not None:
        answer['start'] = start
        if link:
            answer['session_admitted'] = admitted
    return answer


def _link_session(center, row, link: Mapping[str, str]) -> None:
    """Record the session once, for the incident card and the completion fence."""
    job_kind = rule.kind(row['channel'], row['delivery_key'])
    plan = ''
    if job_kind == 'repair':
        plan = str((center.latest_health_selection(row['incident_id']) or {}).get('plan_id') or '')
    stage = 'health-remediation' if job_kind == 'repair' else 'health-diagnosis'
    center.record_health_agent_session(row['incident_id'], f"repair-pull:{row['id']}:session", plan,
                                       link['harness'], link['id'], link['base_url'],
                                       actor='repair-worker', stage=stage)
    with center._lock, center._connection:
        center._connection.execute('UPDATE repair_pull_leases SET session_json=? WHERE delivery_id=?',
                                   (json.dumps(link, sort_keys=True), row['id']))


def report(center, worker, job_id: str, body: Mapping[str, Any], now: float | None = None) -> dict[str, Any]:
    key, parsed = rule.request_key(body), rule.report(body)
    now = time.time() if now is None else now
    db = center._connection
    stored = json.dumps({k: v for k, v in parsed.items() if k != 'session'}, sort_keys=True, ensure_ascii=False)
    with center._lock, db:
        row, lease = _held(center, worker, job_id, key)
        if parsed['outcome'] == 'off_watch':
            _validate_off_watch(center, row)
        repeated = lease['report_json'] is not None
        prior = lease['report_json']
        if repeated:
            try:
                prior_report = json.loads(prior)
            except (TypeError, json.JSONDecodeError):
                prior_report = None
            if isinstance(prior_report, dict) and 'covers_all' not in prior_report:
                prior_report['covers_all'] = False
                prior = json.dumps(prior_report, sort_keys=True, ensure_ascii=False)
        if repeated and prior != stored:
            raise LeaseLost('a different report was already recorded')
        if not repeated:
            if native_start.opted_in(db, worker['worker'], key) and parsed['session']:
                raise rule.Invalid('native reports use only the session linked by native-start')
            _running(db, row, lease, now)
    effect = rule.report_effect(rule.kind(row['channel'], row['delivery_key']), parsed)
    if not repeated:
        if parsed['session'] and not lease['session_json']:
            _link_session(center, row, parsed['session'])
        elif effect == 'finish' and not lease['session_json']:
            raise rule.Invalid('done needs the session link (heartbeat or report session)')
        with center._lock, db:
            written = db.execute('''UPDATE repair_pull_leases SET report_json=?, updated_at=?
                WHERE delivery_id=? AND worker=? AND request_key=? AND report_json IS NULL''',
                (stored, now, job_id, worker['worker'], key))
            if written.rowcount != 1:
                raise LeaseLost('the job changed hands while the report arrived')
    if lease['applied_at'] is None:
        _carry_out(center, job_id, now)
    return {'job_id': job_id, 'recorded': True, 'effect': effect, **({'idempotent': True} if repeated else {}),
            'incident_state': center.get_incident(row['incident_id'])['state']}


def _carry_out(center, job_id: str, now: float) -> None:
    """Do what a stored report asks for. Safe to repeat after a cut-off."""
    db = center._connection
    with center._lock:
        row, lease = _delivery(db, job_id), _lease(db, job_id)
    parsed, link = json.loads(lease['report_json']), json.loads(lease['session_json'] or 'null')
    effect = rule.report_effect(rule.kind(row['channel'], row['delivery_key']), parsed)
    if row['status'] == 'sending':
        receipt = {'route_id': rule.ROUTE_ID, 'worker': lease['worker'], 'report': parsed,
                   'status': 'succeeded' if parsed['outcome'] != 'not_done' else 'failed',
                   'result': {'summary': parsed['summary'], 'next_steps': [o['title'] for o in parsed['options']]}}
        if link:
            receipt['agent_receipt'] = {'session_id': link['id'], 'harness': link['harness'], 'project': row['project']}
        center.complete_delivery(job_id, 'failed' if effect == 'stop' else 'sent',
                                 None if effect != 'stop' else 'Ремонт не завершён: ' + clip(parsed['summary'], 200),
                                 claimed_at=row['claimed_at'], attempt=row['attempt'], result=receipt,
                                 schedule_failure_neighbours=False)
    with center._lock:
        others = batch.members(db, row['incident_id'])
        parsed = {**parsed, 'summary': batch.shared_summary(parsed['summary'], batch.titles(db, others))}
    _apply(center, row, effect, parsed, link, lease['worker'], others)
    if effect == 'finish':
        for incident_id in others:
            _finish_member(center, row, incident_id, parsed, link, lease['worker'])
    with center._lock, db:
        if effect == 'stop':
            _stopped_together(center, row['incident_id'], others)
        if effect != 'plans':
            batch.forget(db, row['incident_id'])
        db.execute('UPDATE repair_pull_leases SET applied_at=? WHERE delivery_id=?', (now, job_id))


def _stopped_together(center, lead_incident: str, others) -> None:
    """The one message of the lead names them all; a second session on the same cause would not help."""
    for incident_id in others:
        center._audit(incident_id, 'repair_joint_stopped', 'repair-worker', {'told_with': lead_incident})


def _finish_member(center, row, incident_id: str, parsed, link, worker) -> None:
    """The joint repair is done: this incident's own source checks it too."""
    from .core import ValidationError
    try:
        center.record_health_agent_session(incident_id, f"repair-pull:{row['id']}:session:{incident_id}", '',
                                           link['harness'], link['id'], link['base_url'],
                                           actor='repair-worker', stage='health-diagnosis')
        _finish(center, row['id'], incident_id, parsed, link, worker)
    except ValidationError as error:
        # An older session is bound to it; its signal decides, the others go on.
        _LOG.warning('joined incident not sent to its source check (%s)', type(error).__name__)


def _finish(center, job_id: str, incident_id: str, parsed, link, worker) -> None:
    from .incident_lifecycle import finish
    finish(center, None, incident_id, f"repair-pull:{job_id}:finish:{incident_id}",
           {'attempt_id': job_id, 'session_id': link['id'], 'harness': link['harness'],
            'evidence_refs': [parsed['summary']]}, executor='repair-worker:' + worker)


def finish_cut_off_reports(center, now: float) -> int:
    """A stored report whose effect is still missing after a minute is carried out here."""
    db = center._connection
    with center._lock, db:
        ensure_schema(db)
        jobs = [row['delivery_id'] for row in db.execute('''SELECT delivery_id FROM repair_pull_leases
            WHERE report_json IS NOT NULL AND applied_at IS NULL AND updated_at<=? LIMIT 20''', (now - 60,))]
    for job_id in jobs:
        try:
            _carry_out(center, job_id, now)
        except Exception as error:
            _LOG.warning('repair report not carried out (%s)', type(error).__name__)
    return len(jobs)


def _validate_off_watch(center, row) -> None:
    """Only the owner's recorded plan choice may end monitoring from a report."""
    selected = center.latest_health_selection(row['incident_id']) or {}
    plan_id = str(selected.get('plan_id') or '')
    expected = str(row['delivery_key'].rsplit(':plan:', 1)[-1])
    if selected.get('trusted_source') != 'telegram_button':
        raise rule.Invalid('off_watch requires an owner-selected plan')
    if not plan_id or plan_id != expected:
        raise rule.Invalid('off_watch requires the selected repair plan')
    diagnosis = _latest_diagnosis(center._connection, row['incident_id']) or {}
    if not rule.plan_allows_off_watch(diagnosis.get('options', []), expected):
        raise rule.Invalid('selected plan does not allow off_watch')


def dismiss_repair_questions(center, incident_id: str, now: float) -> None:
    """The incident is over: every question of its repair is withdrawn, a delivered one edited in place."""
    db = center._connection
    for row in db.execute("SELECT * FROM deliveries WHERE incident_id=? AND channel='telegram.main' AND status!='cancelled' "
                          "AND delivery_key LIKE '%:telegram.main:repair.question:%'", (incident_id,)).fetchall():
        try:
            target, receipt = json.loads(row['target_json'] or '{}'), json.loads(row['result_json'] or '{}')
        except json.JSONDecodeError:
            continue
        if row['status'] in ('sending', 'reconciliation_pending'):  # its message is known only later
            db.execute('UPDATE deliveries SET target_json=?, updated_at=? WHERE id=?',
                       (json.dumps({**target, 'repair_question_clear_job_id': row['id']}, sort_keys=True), now, row['id']))
            continue
        db.execute("UPDATE deliveries SET status='cancelled', last_error='incident closed', updated_at=? WHERE id=?",
                   (now, row['id']))
        if row['status'] == 'sent' and receipt.get('chat_id') and receipt.get('message_id'):
            center._schedule_delivery(incident_id, 'telegram.main', f"repair.question.clear:{row['id']}", now, {
                'incident_card': {'chat_id': str(receipt['chat_id']), 'message_id': int(receipt['message_id'])},
                'health_outcome': {'status': 'resolved'}, 'owner_question': True,
                'repair_question_clear': True, 'plain_after_refusal': True})


def _apply(center, row, effect: str, parsed, link, worker, others=()) -> None:
    incident_id = row['incident_id']
    if effect == 'plans':
        center.record_health_update(incident_id, f"repair-pull:{row['id']}:plans", 'health.plans_attached',
                                     {'plans': [{'plan_id': o['id'], 'title': o['title'], **({'off_watch': True} if o.get('off_watch') is True else {})}
                                                for o in parsed['options']],
                                     'summary': parsed['summary']}, actor='repair-worker')
        from .repair_loop import ask
        with center._lock, center._connection:
            ask(center, row['id'], incident_id, parsed['summary'], [o['title'] for o in parsed['options']])
        return
    if effect == 'finish':
        from .core import ValidationError
        try:
            _finish(center, row['id'], incident_id, parsed, link, worker)
        except ValidationError as error:
            if 'health source incident' not in str(error):
                raise
            # No source check exists: the card says so and the signal decides.
        return
    if effect == 'off_watch':
        from .off_watch import close
        selected = center.latest_health_selection(row['incident_id']) or {}
        actor = str(selected.get('actor') or '')
        with center._lock, center._connection:
            close(center, row['incident_id'], 'owner:' + actor)
            joined = others if parsed.get('covers_all') is True else ()
            for incident_id in joined:
                close(center, incident_id, 'owner:' + actor)
            if not joined and others:
                batch.release(center._connection, row['incident_id'], time.time())
        return
    from .repair_loop import notify
    with center._lock, center._connection:
        notify(center, incident_id, parsed['summary'], [o['title'] for o in parsed['options']])


def expire_leases(center, now: float | None = None) -> int:
    """Run the lease clock: requeue once, else the 'repair did not finish' path."""
    now = time.time() if now is None else now
    from .repair_loop import notify
    db = center._connection
    changed = 0
    with center._lock, db:
        ensure_schema(db)
        rows = db.execute('''SELECT l.*, d.incident_id FROM repair_pull_leases l JOIN deliveries d ON d.id=l.delivery_id
            WHERE d.status='sending' AND l.report_json IS NULL AND l.lease_until<=? LIMIT 50''', (now,)).fetchall()
        for lease in rows:
            decision = rule.expiry(lease, now)
            if decision == 'requeue' and native_start.opted_in(db, lease['worker'], lease['request_key']):
                decision = 'did_not_finish'  # never downgrade an expired native claim to legacy
            if decision == 'requeue':
                db.execute('''UPDATE deliveries SET status='queued', due_at=COALESCE(claimed_at, ?), claimed_at=NULL,
                    updated_at=? WHERE id=? AND status='sending' ''', (now, now, lease['delivery_id']))
                db.execute('''UPDATE repair_pull_leases SET expiries=expiries+1, worker='', request_key='',
                    lease_until=0, updated_at=? WHERE delivery_id=?''', (now, lease['delivery_id']))
            elif decision == 'did_not_finish':
                db.execute('''UPDATE deliveries SET status='failed', last_error=?, updated_at=?
                    WHERE id=? AND status='sending' ''', (rule.DID_NOT_FINISH, now, lease['delivery_id']))
                db.execute('UPDATE repair_pull_leases SET expiries=expiries+1, updated_at=? WHERE delivery_id=?',
                           (now, lease['delivery_id']))
                others = batch.members(db, lease['incident_id'])
                notify(center, lease['incident_id'], batch.shared_summary(rule.DID_NOT_FINISH, batch.titles(db, others)))
                _stopped_together(center, lease['incident_id'], others)
                if not lease['session_json']:  # a session may still send its late report for all
                    batch.forget(db, lease['incident_id'])
            changed += decision is not None
    return changed


class LeaseClock:
    """The agent worker pool runs the lease clock on its periodic tick."""

    def __init__(self, center) -> None:
        self._center = center

    def run_once(self, limit: int = 2) -> int:
        return expire_leases(self._center) + finish_cut_off_reports(self._center, time.time())


def main(argv=None) -> int:
    """Issue one worker token: the value is printed once, only its hash is kept."""
    import argparse
    import os
    from .core import NotificationCenter
    parser = argparse.ArgumentParser(description='Issue a repair worker token for /v1/repair-jobs.')
    parser.add_argument('--worker', required=True, help='worker name, for example agent-herder')
    parser.add_argument('--project', action='append', required=True, help='listed project; repeat for more')
    args = parser.parse_args(argv)
    center = NotificationCenter(os.environ.get('NOTIFY_CENTER_DB', './var/notify-center.sqlite3'), {})
    print(issue_worker_token(center, args.worker, args.project))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
