"""Incident-bound completion and source-owned, generation-fenced checks.

Token registration is server configuration, never event metadata. A verifier
must declare verification_sources and principal_id, and cannot finish attempts.
"""
import base64
import hashlib
import hmac
import json
import math
import time
import uuid


BUILTIN_DELIVERY_PROFILES = frozenset({'profile_emergency', 'profile_important', 'profile_log'})


PROBLEM_TYPE_ALIASES = {
    **dict.fromkeys(('load', 'loadavg', 'cpu_load', 'cpu'), 'cpu'),
    **dict.fromkeys(('disk', 'disk_space', 'disk_full', 'inodes'), 'disk'),
}

# The mesh response frame is 16 MiB. A raw UTF-8 byte can need up to six
# JSON-escaped bytes; leave ample room for columns and the response envelope.
MIGRATION_PAGE_BYTES = 1024 * 1024
VERIFICATION_TTL_SECONDS = 300
SILENT_SOURCE_AFTER_SECONDS = 6 * 3600
MEASUREMENT_CLOCK_SKEW_SECONDS = 5
MAX_TIMESTAMP_SECONDS = 253402300799  # End of year 9999; safely convertible to float.

# A recovery is not one green. The source has to observe the target healthy
# again, later than the first green and inside a bounded window; the operator
# can tune all three bounds without restarting the worker.
#
# A shared target is observed by several nodes: one green of one observer is
# not a recovery of the shared target, so that episode needs a sustained
# confirmation. An episode with a single owner keeps the ordinary contract.
HEALTH_RECOVERY_DEFAULT_CONFIRMATIONS = 1
HEALTH_RECOVERY_DEFAULT_MIN_INTERVAL_SECONDS = 30.0
HEALTH_RECOVERY_DEFAULT_MAX_WINDOW_SECONDS = 1800.0
SHARED_RECOVERY_CONFIRMATIONS = 2
RECOVERY_VERIFICATION_STATE = 'recovering'


def recovery_bounds(center):
    """The operator-tunable bounds of a sustained recovery."""
    def bounded(key, default, low, high, cast):
        try:
            value = cast(center.get_runtime_setting(key, str(default)))
        except (TypeError, ValueError):
            value = default
        return max(low, min(high, value))
    return (
        bounded('health_recovery_confirmations', HEALTH_RECOVERY_DEFAULT_CONFIRMATIONS, 1, 10, int),
        bounded('health_recovery_min_interval_seconds', HEALTH_RECOVERY_DEFAULT_MIN_INTERVAL_SECONDS, 0.0, 3600.0, float),
        bounded('health_recovery_max_window_seconds', HEALTH_RECOVERY_DEFAULT_MAX_WINDOW_SECONDS, 60.0, 86400.0, float),
    )


def shared_target_episode(center, incident_id):
    """Does this episode repair a target that several nodes observe?"""
    row = center._connection.execute(
        'SELECT metadata_json FROM incident_lifecycle WHERE incident_id=?', (incident_id,)).fetchone()
    if not row:
        return False
    try:
        group = json.loads(row['metadata_json'])
    except (TypeError, ValueError):
        return False
    return bool(str(group.get('service') or '').strip()) if isinstance(group, dict) else False


def recovery_required(center, incident_id):
    """How many healthy observations this episode needs before it closes.

    An episode of a shared target always needs a sustained confirmation: the
    observers are several, and one green of one of them is not a recovery of
    the target. Everything else keeps the operator's floor.
    """
    required, min_interval, max_window = recovery_bounds(center)
    if shared_target_episode(center, incident_id) and required < SHARED_RECOVERY_CONFIRMATIONS:
        required = SHARED_RECOVERY_CONFIRMATIONS
    return required, min_interval, max_window


def observe_healthy(center, incident_id, healthy, now=None):
    """Count one source observation of the target health.

    The caller owns the transaction. The streak counts consecutive healthy
    observations of one episode: an observation that arrives too soon repeats
    the previous one instead of confirming it, and a streak that outlived its
    window starts over. One transient green never becomes a recovery.
    """
    now = time.time() if now is None else now
    _required, min_interval, max_window = recovery_required(center, incident_id)
    row = center._connection.execute(
        'SELECT healthy_streak, healthy_since, healthy_last FROM incident_lifecycle WHERE incident_id=?',
        (incident_id,)).fetchone()
    if row is None:
        return 0
    streak = int(row['healthy_streak'] or 0)
    since = row['healthy_since']
    last = row['healthy_last']
    if not healthy:
        streak, since, last = 0, None, None
    elif streak and since is not None and last is not None and now - float(last) < min_interval:
        # Too soon: this repeats the previous observation, it does not confirm it.
        pass
    elif streak and since is not None and now - float(since) > max_window:
        streak, since, last = 1, now, now
    else:
        streak, since, last = streak + 1, (since if since is not None else now), now
    center._connection.execute(
        'UPDATE incident_lifecycle SET healthy_streak=?,healthy_since=?,healthy_last=? WHERE incident_id=?',
        (streak, since, last, incident_id))
    return streak


def sustained_healthy(center, incident_id, now=None):
    """Is the recovery of this episode confirmed by repeated observations?"""
    now = time.time() if now is None else now
    required, _min_interval, max_window = recovery_required(center, incident_id)
    if required <= 1:
        # The ordinary contract: the matching independent verification is the
        # evidence of a recovery. Only a shared target needs a sustained one.
        return True
    row = center._connection.execute(
        'SELECT healthy_streak, healthy_since, healthy_last FROM incident_lifecycle WHERE incident_id=?',
        (incident_id,)).fetchone()
    if row is None:
        return False
    streak = int(row['healthy_streak'] or 0)
    since = row['healthy_since']
    last = row['healthy_last']
    if streak < required or since is None or last is None:
        return False
    return now - float(last) <= max_window


def finite_timestamp(value):
    return (not isinstance(value, bool) and isinstance(value, (int, float))
            and 0 < value <= MAX_TIMESTAMP_SECONDS and math.isfinite(value))


def measurement_is_fresh(observed_at, requested_at, deadline, now):
    """A source measurement belongs to this live server-issued window."""
    return (all(finite_timestamp(v) for v in (observed_at, requested_at, deadline, now))
            and now < deadline
            and requested_at - MEASUREMENT_CLOCK_SKEW_SECONDS <= observed_at
            <= min(deadline, now + MEASUREMENT_CLOCK_SKEW_SECONDS))


def request_expired(row, now):
    return not finite_timestamp(row['verification_deadline']) or now >= row['verification_deadline']


def rearm_unknown(center, row, now):
    """Caller owns transaction/lock. Expiration is not a source observation."""
    center._connection.execute('''UPDATE incident_lifecycle SET generation=generation+1,
      verification_state='unknown',verification_due=?,request_id=?,
      verification_requested_at=?,verification_deadline=? WHERE incident_id=?''',
      (now, 'check_' + uuid.uuid4().hex, row['verification_requested_at'] or now, now + VERIFICATION_TTL_SECONDS, row['incident_id']))
    return center._connection.execute('SELECT * FROM incident_lifecycle WHERE incident_id=?',
                                      (row['incident_id'],)).fetchone()



def cancelled_continuation_can_retarget(origin, ticket):
    """Only a resolved origin and definite zero-dispatch ticket release authority."""
    return bool(origin and origin['state'] == 'resolved' and ticket
                and ticket['status'] == 'cancelled' and ticket['attempt'] == 0
                and ticket['claimed_at'] is None and ticket['result_json'] is None)


def continuation_can_retarget(center, continuation, incident_id):
    if not continuation or continuation.get('incident_id') == incident_id:
        return False
    origin = center._connection.execute('SELECT state FROM incidents WHERE id=?',
                                        (continuation.get('incident_id'),)).fetchone()
    ticket = center._connection.execute('SELECT status,attempt,claimed_at,result_json FROM deliveries WHERE id=?',
                                        (continuation.get('delivery_id'),)).fetchone()
    return cancelled_continuation_can_retarget(origin, ticket)


def expire_verification_requests(center, *, now=None, limit=20):
    """Bounded server clock: a source that did not answer is asked again.

    This records no source observation, never closes an incident and never wakes
    the repair: only a measured failure does. A silent source ends with the
    loop's own deadline, which tells the owner once.
    """
    now = time.time() if now is None else now
    if not finite_timestamp(now) or not 1 <= limit <= 100:
        raise ValueError('bounded timestamp and limit required')
    report = dict(expired=0)
    from .repair_loop import expire
    with center._lock, center._connection:
        expire(center, now, limit)
        rows = center._connection.execute("""SELECT l.* FROM incident_lifecycle l
          JOIN incidents i ON i.id=l.incident_id
          WHERE l.verification_state IN ('due','unknown','degraded','recovering')
          AND l.verification_deadline<=? AND i.state='open'
          AND l.attempt_state='work_finished'
          ORDER BY l.verification_deadline,l.incident_id LIMIT ?""", (now,limit)).fetchall()
        for old in rows:
            row = rearm_unknown(center, old, now)
            report['expired'] += 1
            if str(old['verification_state']) != 'unknown':
                center._audit(row['incident_id'],'health.verification_expired','server-clock',
                              dict(request_id=old['request_id'],generation=old['generation']))
    return report


def _silent_source_count(center, source_id, project, recipient, now):
    return int(center._connection.execute("""SELECT count(*) FROM incident_lifecycle l
      JOIN incidents i ON i.id=l.incident_id
      WHERE i.project=? AND i.recipient=? AND i.state IN ('open','acknowledged','snoozed')
        AND l.source_id=? AND l.verification_requested_at IS NOT NULL
        AND l.verification_requested_at <= ? - ?
        AND l.verification_state IN ('due','unknown','degraded','recovering')""",
        (project, recipient, source_id, now, SILENT_SOURCE_AFTER_SECONDS)).fetchone()[0])


def maintain_silent_sources(center, *, now=None, limit=100):
    """Open one no-call incident per silent source and close recovered alerts."""
    now = time.time() if now is None else float(now)
    if not finite_timestamp(now) or not 1 <= limit <= 1000:
        raise ValueError('bounded timestamp and limit required')
    with center._lock, center._connection:
        groups = center._connection.execute("""SELECT l.source_id,i.project,i.recipient,count(*) AS alarms
          FROM incident_lifecycle l JOIN incidents i ON i.id=l.incident_id
          WHERE i.state IN ('open','acknowledged','snoozed') AND l.source_id<>''
            AND l.verification_requested_at IS NOT NULL AND l.verification_requested_at<=?-?
            AND l.verification_state IN ('due','unknown','degraded','recovering')
          GROUP BY l.source_id,i.project,i.recipient ORDER BY min(l.verification_requested_at) LIMIT ?""",
          (now, SILENT_SOURCE_AFTER_SECONDS, limit)).fetchall()
        active = {(str(row['source_id']), str(row['project']), str(row['recipient'])): int(row['alarms']) for row in groups}
        opened = 0
        for (source_id, project, recipient), alarms in active.items():
            dedup_key = f'source-check-silent:{source_id}'
            current = center._connection.execute(
                "SELECT id FROM incidents WHERE project=? AND recipient=? AND event_type='health.source_silent' "
                "AND producer='noticeplace' AND dedup_key=? AND state NOT IN ('resolved','discarded','closed_silent')",
                (project, recipient, dedup_key)).fetchone()
            if current:
                center._connection.execute('UPDATE incidents SET body=? WHERE id=?',
                                           (f'Ожидают проверки: {alarms}', current['id']))
                continue
            incident_id = 'inc_' + uuid.uuid4().hex
            title = f'Источник {source_id} перестал отвечать на проверки'
            center._connection.execute("""INSERT INTO incidents
              (id,project,recipient,kind,severity,title,body,operator_note,dedup_key,collapse_key,
               state,occurrences,created_at,updated_at,last_signal_at,event_type,producer)
              VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
              (incident_id, project, recipient, 'notice', 'notice', title,
               f'Ожидают проверки: {alarms}', None, dedup_key, None, 'open', 1,
               now, now, now, 'health.source_silent', 'noticeplace'))
            center._audit(incident_id, 'incident_created', 'source-monitor',
                          {'source_id': source_id, 'alarms': alarms})
            opened += 1
        alerts = center._connection.execute("""SELECT id,project,recipient,dedup_key FROM incidents
          WHERE event_type='health.source_silent' AND producer='noticeplace'
            AND state IN ('open','acknowledged','snoozed') LIMIT ?""", (limit,)).fetchall()
        closed = 0
        for alert in alerts:
            source_id = str(alert['dedup_key']).removeprefix('source-check-silent:')
            if not _silent_source_count(center, source_id, alert['project'], alert['recipient'], now):
                center._transition(str(alert['id']), 'resolved', 'source-monitor')
                closed += 1
    return {'opened': opened, 'closed': closed, 'sources': len(active)}


def _migration_rows(center, columns, source, cursor, size, params=(), after=0):
    """Keyset pages with a byte preflight; never buffer the full history."""
    while True:
        candidates = center._connection.execute(
            f'SELECT {cursor} AS migration_cursor, {size} AS migration_bytes FROM {source} '
            f'AND {cursor}>? ORDER BY {cursor} LIMIT 128', (*params, after)).fetchall()
        if not candidates:
            return
        total, through = 0, after
        for candidate in candidates:
            cost = int(candidate['migration_bytes']) + 256
            if total + cost > MIGRATION_PAGE_BYTES:
                if through == after:
                    raise ValueError('historical lifecycle row exceeds bounded migration page')
                break
            total += cost
            through = candidate['migration_cursor']
        rows = center._connection.execute(
            f'SELECT {columns}, {cursor} AS migration_cursor FROM {source} '
            f'AND {cursor}>? AND {cursor}<=? ORDER BY {cursor}', (*params, after, through)).fetchall()
        yield from rows
        after = through


def canonical_problem_type(event):
    explicit = str(event.get('problem_type') or '')
    signal = str(event.get('signal_type') or '')
    return explicit or PROBLEM_TYPE_ALIASES.get(signal, signal)


def initialize(center):
    with center._connection:
        center._connection.executescript('''
        CREATE TABLE IF NOT EXISTS incident_lifecycle (
          incident_id TEXT PRIMARY KEY, generation INTEGER NOT NULL,
          source_principal TEXT NOT NULL, metadata_json TEXT NOT NULL, group_key TEXT NOT NULL, source_id TEXT NOT NULL,
          attempt_state TEXT, verification_state TEXT, verification_due REAL,
          request_id TEXT, session_id TEXT, harness TEXT, attempt_id TEXT,
          executor_principal TEXT, latest_observed_at REAL);
        CREATE INDEX IF NOT EXISTS incident_lifecycle_group ON incident_lifecycle(group_key);
        CREATE INDEX IF NOT EXISTS incident_lifecycle_due_source ON incident_lifecycle(source_id,verification_state,verification_due);
        CREATE TABLE IF NOT EXISTS incident_verification_requests (
          request_id TEXT PRIMARY KEY, incident_id TEXT NOT NULL,
          generation INTEGER NOT NULL, attempt_id TEXT NOT NULL,
          finish_json TEXT NOT NULL, result_json TEXT NOT NULL,
          UNIQUE(incident_id, attempt_id));
        CREATE TABLE IF NOT EXISTS incident_finish_keys (
          idempotency_key TEXT PRIMARY KEY, incident_id TEXT NOT NULL,
          attempt_id TEXT NOT NULL, payload_json TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS incident_late_finish_keys (
          idempotency_key TEXT PRIMARY KEY, incident_id TEXT NOT NULL,
          attempt_id TEXT NOT NULL, payload_json TEXT NOT NULL,
          result_json TEXT NOT NULL, UNIQUE(incident_id, attempt_id));
        CREATE TABLE IF NOT EXISTS incident_check_receipts (
          idempotency_key TEXT PRIMARY KEY, request_id TEXT NOT NULL,
          payload_json TEXT NOT NULL, result_json TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS incident_check_receipts_request ON incident_check_receipts(request_id);
        CREATE TABLE IF NOT EXISTS incident_group_completions (
          id TEXT PRIMARY KEY, continuation_json TEXT);
        ''')

        columns = {row['name'] for row in center._connection.execute('PRAGMA table_info(incident_lifecycle)').fetchall()}
        for name in ('continuation_json', 'last_check_receipt_json', 'completion_id'):
            if name not in columns:
                center._connection.execute('ALTER TABLE incident_lifecycle ADD COLUMN ' + name + ' TEXT')
        for name in ('verification_requested_at', 'verification_deadline'):
            if name not in columns:
                center._connection.execute('ALTER TABLE incident_lifecycle ADD COLUMN ' + name + ' REAL')
        # A sustained recovery is counted per episode: the streak of healthy
        # observations and the window it belongs to.
        for name in ('healthy_streak', 'healthy_since', 'healthy_last'):
            if name not in columns:
                center._connection.execute('ALTER TABLE incident_lifecycle ADD COLUMN ' + name + (
                    ' INTEGER NOT NULL DEFAULT 0' if name == 'healthy_streak' else ' REAL'))
        center._connection.execute('CREATE INDEX IF NOT EXISTS incident_lifecycle_deadline ON incident_lifecycle(verification_state,verification_deadline)')
        # Upgrade existing accepted receipts without replaying a delivery. A
        # previously queued continuation retains its exact original operation.
        # Pick the final receipt before paging: updating the lifecycle nonce
        # must not hide a later receipt for that same legacy request.
        legacy = _migration_rows(center,
          'l.incident_id,l.generation,l.request_id,l.verification_state,l.verification_due,r.idempotency_key,r.result_json',
          '''incident_check_receipts r JOIN incident_lifecycle l ON r.request_id=l.request_id
            WHERE l.last_check_receipt_json IS NULL AND r.rowid=(SELECT MAX(latest.rowid)
              FROM incident_check_receipts latest WHERE latest.request_id=r.request_id)''',
          'r.rowid', 'length(CAST(r.result_json AS BLOB))+length(CAST(r.idempotency_key AS BLOB))+length(CAST(l.incident_id AS BLOB))+length(CAST(l.request_id AS BLOB))+256')
        for row in legacy:
            result = json.loads(row['result_json'])
            receipt = dict(idempotency_key=row['idempotency_key'],request_id=row['request_id'],result=result)
            continuation = result.get('continuation')
            if continuation:
                continuation = {**continuation, 'delivery_id': result.get('continuation_delivery_id')}
            nonhealthy = row['verification_state'] in ('degraded', 'unknown', 'stale')
            center._connection.execute("""UPDATE incident_lifecycle SET last_check_receipt_json=?,
              continuation_json=?,request_id=?,verification_due=?,verification_state=? WHERE incident_id=?""",
              (json.dumps(receipt,sort_keys=True),json.dumps(continuation,sort_keys=True) if continuation else None,
               'check_' + uuid.uuid4().hex if nonhealthy else row['request_id'],
               time.time()+60 if nonhealthy else row['verification_due'], 'due' if row['verification_state']=='stale' else row['verification_state'], row['incident_id']))

        # Preserve existing nonces and receipts. Old due dates remain old:
        # expired requests are rearmed when pulled/submitted, never blessed as
        # fresh merely because the server restarted.
        center._connection.execute('''UPDATE incident_lifecycle SET
          verification_requested_at=COALESCE(verification_due,?),
          verification_deadline=COALESCE(verification_due,?)+?
          WHERE request_id IS NOT NULL AND verification_state IN ('due','unknown','degraded')
          AND verification_deadline IS NULL''', (time.time(), time.time(), VERIFICATION_TTL_SECONDS))

        # One joined historical scan, not an incident-by-incident lookup. No
        # recovery or attempt is inferred from existing cards or session status.
        # Only events appended since the previous start are read.
        from . import startup_watermark
        degraded_after, degraded_through = startup_watermark.window(center._connection, 'lifecycle_health_degraded')
        rows = _migration_rows(center, 'i.id,i.consumer_id,e.payload_json,e.created_at', '''events e NOT INDEXED JOIN incidents i ON e.incident_id=i.id
          WHERE e.event_type='health.degraded' AND e.rowid<=? AND NOT EXISTS
            (SELECT 1 FROM incident_lifecycle l WHERE l.incident_id=i.id)''',
          'e.rowid', 'length(CAST(e.payload_json AS BLOB))+length(CAST(i.id AS BLOB))+COALESCE(length(CAST(i.consumer_id AS BLOB)),0)',
          (degraded_through,), after=degraded_after)
        episodes = {}
        for row in rows:
            try:
                event = json.loads(row['payload_json'])
            except (ValueError, TypeError):
                continue
            if not typed(event):
                continue
            order = (row['created_at'], row['migration_cursor'])
            item = episodes.setdefault(row['id'], [event, row['consumer_id'], 0, None, order])
            item[2] += 1
            if order >= item[4]:
                item[0], item[4] = event, order
            observed = event.get('observed_at')
            if isinstance(observed, (int, float)) and not isinstance(observed, bool) and math.isfinite(observed):
                item[3] = max(item[3] if item[3] is not None else observed, observed)
        for incident_id, (event, consumer_id, generation, observed, _) in episodes.items():
            group = group_identity(event, consumer_id)
            center._connection.execute("""INSERT OR IGNORE INTO incident_lifecycle
              (incident_id,generation,source_principal,metadata_json,group_key,source_id,latest_observed_at)
              VALUES (?,?,'historical-unbound',?,?,?,?)""",
              (incident_id,generation,json.dumps(group,sort_keys=True),group_key(group),group['source_id'],observed))
        startup_watermark.advance(center._connection, 'lifecycle_health_degraded', degraded_through)


        # Built-in profiles select a notification route, not a producer. Repair
        # only the projection keys; source trust, attempts and health are intact.
        routed = _migration_rows(center, 'l.incident_id,l.metadata_json,l.group_key,i.consumer_id',
          'incident_lifecycle l JOIN incidents i ON i.id=l.incident_id WHERE i.consumer_id IN (?,?,?)',
          'l.rowid', 'length(CAST(l.incident_id AS BLOB))+length(CAST(l.metadata_json AS BLOB))+length(CAST(l.group_key AS BLOB))+length(CAST(i.consumer_id AS BLOB))',
          tuple(sorted(BUILTIN_DELIVERY_PROFILES)))
        for row in routed:
            group = json.loads(row['metadata_json'])
            canonical = group_identity(group, row['consumer_id'])['consumer_id']
            if group.get('consumer_id') != canonical:
                group['consumer_id'] = canonical
                center._connection.execute('UPDATE incident_lifecycle SET metadata_json=?,group_key=? WHERE incident_id=?',
                    (json.dumps(group,sort_keys=True),group_key(group),row['incident_id']))


def typed(event):
    return isinstance(event, dict) and all(str(event.get(k) or '').strip() for k in ('project','source_id','host_id','signal_type','correlation_id'))


def group_identity(event, consumer_id):
    group = {key: str(event.get(key) or '') for key in ('project','source_id','host_id','signal_type','correlation_id')}
    identity = str(consumer_id or '')
    group['consumer_id'] = (identity if identity not in BUILTIN_DELIVERY_PROFILES else '') or group['project'] + '+' + group['source_id']
    group['problem_type'] = canonical_problem_type(event)
    # The shared target the source observes. One repair identity belongs to
    # that target; the per-source evidence above stays exactly as it is, so
    # the source that reported remains the source that verifies.
    group['service'] = str(event.get('service') or '')[:128]
    return group


def group_key(group):
    return json.dumps([group[k] for k in ('project','consumer_id','host_id','problem_type')],separators=(',',':'))


def bind_source(center, token, row, *, allow_legacy_consumer_verifier=False):
    from .core import AuthorizationError
    identity = principal(center, token)
    if row['source_principal'] == 'historical-unbound':
        verifier(center, token, row['incident_id'])
        center._connection.execute("UPDATE incident_lifecycle SET source_principal=? WHERE incident_id=? AND source_principal='historical-unbound'",(identity,row['incident_id']))
    elif row['source_principal'] != identity:
        # A source-check grant may verify a legacy credential-owned incident
        # only for an explicitly listed consumer and exact source id. Preserve
        # its original principal; this is verification, not source re-binding.
        if allow_legacy_consumer_verifier:
            verifier(center, token, row['incident_id'])
            return
        raise AuthorizationError('source update requires the bound source principal')



def principal(center, token):
    scope = center._token_scope(token)
    return str(scope.get('principal_id') or 'credential:' + hashlib.sha256(token.encode()).hexdigest())


def observe_degraded(center, token, incident_id, event):
    if event.get('event_type') != 'health.degraded' or not typed(event):
        return
    from .core import ValidationError
    import math
    observed = event.get('observed_at')
    if observed is not None and (isinstance(observed, bool) or not isinstance(observed, (int, float)) or not math.isfinite(observed)):
        raise ValidationError('observed_at must be a finite source measurement timestamp')
    incident = center._connection.execute('SELECT consumer_id FROM incidents WHERE id=?',(incident_id,)).fetchone()
    group = group_identity(event, incident['consumer_id'])
    from .core import AuthorizationError, ValidationError
    prior = center._connection.execute('SELECT * FROM incident_lifecycle WHERE incident_id=?',(incident_id,)).fetchone()
    if prior:
        original = json.loads(prior['metadata_json'])
        # A key the stored episode never declared cannot be compared: an
        # episode that predates the shared target may still declare it once.
        if any(k in original and group.get(k, '') != str(original.get(k) or '') for k in group):
            raise ValidationError('health episode source identity cannot change')
        bind_source(center, token, prior)
    # A source-owned health episode needs an independent check even when no
    # executor attempt was admitted.  Without a request, a recovered source
    # has no legal path to close its own episode and the card stays open
    # forever.  The request is a server-issued nonce; it does not assert that
    # the source is healthy and it never fabricates an executor attempt.
    pending_nonce = 'check_' + uuid.uuid4().hex
    now = time.time()
    center._connection.execute('''INSERT INTO incident_lifecycle
      (incident_id,generation,source_principal,metadata_json,group_key,source_id,latest_observed_at,
       verification_state,request_id,verification_due,verification_requested_at,verification_deadline)
      VALUES (?,1,?,?,?,?,?,'due',?,?,?,?)
      ON CONFLICT(incident_id) DO UPDATE SET generation=generation+1,
      metadata_json=excluded.metadata_json, group_key=excluded.group_key,
      latest_observed_at=CASE WHEN latest_observed_at IS NULL OR excluded.latest_observed_at > latest_observed_at
        THEN excluded.latest_observed_at ELSE latest_observed_at END,
      verification_state='due', request_id=?, verification_due=?,
      verification_requested_at=?, verification_deadline=?,
      healthy_streak=0, healthy_since=NULL, healthy_last=NULL''',
      (incident_id,principal(center,token),json.dumps(group,sort_keys=True),group_key(group),
       group['source_id'],observed,pending_nonce,now,now,now + VERIFICATION_TTL_SECONDS,
       pending_nonce,now,now,now + VERIFICATION_TTL_SECONDS))


def view(center, incident_id):
    row = center._connection.execute('SELECT * FROM incident_lifecycle WHERE incident_id=?',(incident_id,)).fetchone()
    if not row:
        return None
    result = dict(row)
    result['group'] = json.loads(result.pop('metadata_json'))
    result.pop('source_principal')
    result.pop('executor_principal')
    continuation = result.pop('continuation_json')
    completion_id = result.pop('completion_id')
    if completion_id:
        continuation = None
        completion = center._connection.execute('SELECT continuation_json FROM incident_group_completions WHERE id=?', (completion_id,)).fetchone()
        if completion and completion['continuation_json']:
            authority = json.loads(completion['continuation_json'])
            origin = center._connection.execute('''SELECT i.state,l.completion_id FROM incidents i
              JOIN incident_lifecycle l ON l.incident_id=i.id WHERE i.id=?''', (authority['incident_id'],)).fetchone()
            # A healthy sibling may expose the still-open source authority, but
            # closed origins and a newer attempt never re-authorize old work.
            if origin and origin['state'] not in ('resolved', 'discarded') and origin['completion_id'] == completion_id:
                continuation = completion['continuation_json']
    receipt = result.pop('last_check_receipt_json')
    if receipt:
        result['last_check_receipt'] = json.loads(receipt)
    if continuation:
        result['continuation'] = json.loads(continuation)
        result['continuation'].pop('delivery_id', None)
    return result


def verification_identity_allowed(scope, authenticated, source_principal,
                                  executor_principal, source_id, consumer_id):
    """The same server-owned identity policy for pull and result submission."""
    sources = scope.get('verification_sources', [])
    exact = isinstance(sources, (list, tuple)) and source_id in sources
    dynamic = scope.get('incident_role') == 'verifier' and scope.get('verification_owned_sources') is True
    consumers = scope.get('verification_consumer_ids', [])
    consumer_granted = (exact and scope.get('incident_role') == 'verifier'
                        and isinstance(consumers, (list, tuple)) and consumer_id in consumers)
    allowed = ((source_principal == authenticated and (exact or dynamic))
               or (source_principal == 'historical-unbound' and exact)
               or consumer_granted)
    return bool(scope.get('principal_id') and allowed
                and scope.get('incident_role') != 'executor'
                and authenticated != executor_principal)


def verifier(center, token, incident_id):
    from .core import AuthorizationError, ValidationError
    center.authorize_incident(token,incident_id)
    row = center._connection.execute('SELECT * FROM incident_lifecycle WHERE incident_id=?',(incident_id,)).fetchone()
    if not row:
        raise ValidationError('incident has no registered source identity')
    source = json.loads(row['metadata_json'])['source_id']
    scope = center._token_scope(token)
    authenticated = principal(center, token)
    incident = center._connection.execute(
        'SELECT consumer_id FROM incidents WHERE id=?', (incident_id,),
    ).fetchone()
    lifecycle_group = json.loads(row['metadata_json'])
    # Built-in delivery profiles are projection routes, not verifier
    # identities.  The lifecycle migration pins their canonical consumer
    # alias in metadata_json; use that reviewed identity for the grant.
    consumer_id = str(lifecycle_group.get('consumer_id') or (incident['consumer_id'] if incident else '') or '')
    # An explicit server-owned verifier grant for one canonical consumer/source
    # covers every producer identity of that same group: the current
    # consumer:<id> principal and pre-migration credential:<sha256> rows. A
    # built-in delivery profile cannot widen this exact group, and an executor
    # still cannot verify its own work.
    if not verification_identity_allowed(scope, authenticated, row['source_principal'],
            row['executor_principal'], source, consumer_id):
        raise AuthorizationError('source verification requires a registered independent source principal')
    return row


def finish(center, token, incident_id, key, body, executor=None):
    """An executor token, or the repair worker API naming its own principal."""
    from .core import AuthorizationError, ValidationError, IdempotencyConflict
    if executor is None:
        center.authorize_incident(token,incident_id)
        scope = center._token_scope(token)
        if not scope.get('principal_id') or scope.get('incident_role') != 'executor' or scope.get('verification_sources'):
            raise AuthorizationError('source verification credentials cannot finish executor attempts')
    if not str(key).strip():
        raise ValidationError('Idempotency-Key is required')
    fields = ('attempt_id','session_id','harness')
    if any(not isinstance(body.get(f),str) or not body[f].strip() or len(body[f])>128 for f in fields):
        raise ValidationError('bounded attempt_id, session_id and harness are required')
    payload = {f:body[f] for f in fields}
    payload['evidence_refs'] = center._health_value(body.get('evidence_refs') or [])
    encoded = json.dumps(payload,sort_keys=True)
    with center._lock, center._connection:
        row = center._connection.execute('SELECT * FROM incident_lifecycle WHERE incident_id=?',(incident_id,)).fetchone()
        if not row:
            raise ValidationError('work_finished requires a health source incident')
        key_row = center._connection.execute('SELECT * FROM incident_finish_keys WHERE idempotency_key=?',(key,)).fetchone()
        if key_row and (key_row['incident_id'] != incident_id or key_row['attempt_id'] != body['attempt_id'] or key_row['payload_json'] != encoded):
            raise IdempotencyConflict('Idempotency-Key already bound to another completion')
        late_key_row = center._connection.execute('SELECT * FROM incident_late_finish_keys WHERE idempotency_key=?',(key,)).fetchone()
        if late_key_row and (late_key_row['incident_id'] != incident_id or late_key_row['attempt_id'] != body['attempt_id'] or late_key_row['payload_json'] != encoded):
            raise IdempotencyConflict('Idempotency-Key already bound to another completion')
        previous = center._connection.execute('SELECT * FROM incident_verification_requests WHERE incident_id=? AND attempt_id=?' ,(incident_id,body['attempt_id'])).fetchone()
        if previous:
            if previous['finish_json'] != encoded:
                raise IdempotencyConflict('attempt completion content is already bound')
            if not key_row:
                center._connection.execute('INSERT INTO incident_finish_keys VALUES (?,?,?,?)',(key,incident_id,body['attempt_id'],encoded))
            return json.loads(previous['result_json'])
        if center.get_incident(incident_id)['state'] in ('resolved', 'discarded', 'closed_silent'):
            previous_late = center._connection.execute(
                'SELECT * FROM incident_late_finish_keys WHERE incident_id=? AND attempt_id=?',
                (incident_id, body['attempt_id'])).fetchone()
            if previous_late:
                if previous_late['payload_json'] != encoded:
                    raise IdempotencyConflict('attempt completion content is already bound')
                if not late_key_row:
                    center._connection.execute('INSERT INTO incident_late_finish_keys VALUES (?,?,?,?,?)',
                        (key, incident_id, body['attempt_id'], encoded, previous_late['result_json']))
                return json.loads(previous_late['result_json'])
            # The source may have independently resolved the episode before an
            # executor's completion arrived.  Keep that source decision
            # authoritative and persist only bookkeeping for the late attempt.
            late_result = dict(incident_id=incident_id, attempt_id=body['attempt_id'],
                session_id=body['session_id'], harness=body['harness'],
                attempt_state='work_finished', verification_state='terminal',
                incident_state=center.get_incident(incident_id)['state'],
                late_completion=True, evidence_refs=payload['evidence_refs'])
            center._connection.execute('INSERT INTO incident_late_finish_keys VALUES (?,?,?,?,?)',
                (key, incident_id, body['attempt_id'], encoded, json.dumps(late_result,sort_keys=True)))
            center._audit(incident_id, 'health.work_finished_late', executor or principal(center, token), late_result)
            return late_result
        bound = center.latest_health_agent_session(incident_id)
        if not bound:
            jobs = center.get_incident(incident_id)['diagnosis_jobs']
            bound = next((job for job in reversed(jobs) if job['session_id']), None)
        if bound and (bound.get('session_id') != body['session_id'] or bound.get('harness') != body['harness']):
            raise ValidationError('completion must match the incident native session')
        if row['session_id'] and (row['session_id'] != body['session_id'] or row['harness'] != body['harness']):
            raise ValidationError('continuation must preserve the incident native session')
        due = time.time()
        executor = executor or principal(center, token)
        completion_id = hashlib.sha256(json.dumps([row['group_key'], executor, *[body[f] for f in fields]], separators=(',', ':')).encode()).hexdigest()
        center._connection.execute('INSERT OR IGNORE INTO incident_group_completions(id) VALUES (?)', (completion_id,))
        # A group key alone is insufficient: historical cards and another native
        # session must not acquire a fabricated executor attempt. Source authority
        # is never copied; every admitted episode keeps its original principal.
        peers = center._connection.execute('''SELECT l.* FROM incident_lifecycle l
          JOIN incidents i ON i.id=l.incident_id WHERE l.group_key=? AND i.state NOT IN ('resolved','discarded','closed_silent') ''', (row['group_key'],)).fetchall()
        eligible = [row]
        for peer in peers:
            if peer['incident_id'] == incident_id:
                continue
            binding = center.latest_health_agent_session(peer['incident_id'])
            if not binding or binding['session_id'] != body['session_id'] or binding['harness'] != body['harness']:
                continue
            if peer['session_id'] and (peer['session_id'] != body['session_id'] or peer['harness'] != body['harness']):
                continue
            if peer['executor_principal'] and peer['executor_principal'] != executor:
                continue
            eligible.append(peer)
        result = None
        for episode in eligible:
            request_id = 'check_' + uuid.uuid4().hex
            episode_result = dict(incident_id=episode['incident_id'],request_id=request_id,generation=episode['generation'],attempt_state='work_finished',verification_state='due',verification_due=due,verification_requested_at=due,verification_deadline=due+VERIFICATION_TTL_SECONDS,**payload)
            previous_episode = center._connection.execute('SELECT * FROM incident_verification_requests WHERE incident_id=? AND attempt_id=?', (episode['incident_id'],body['attempt_id'])).fetchone()
            if previous_episode:
                if previous_episode['finish_json'] != encoded:
                    raise IdempotencyConflict('shared attempt completion content is already bound')
                # A duplicate completion never rotates an accepted check nonce.
                continue
            center._connection.execute('INSERT INTO incident_verification_requests VALUES (?,?,?,?,?,?)',
                (request_id,episode['incident_id'],episode['generation'],body['attempt_id'],encoded,json.dumps(episode_result,sort_keys=True)))
            center._connection.execute('''UPDATE incident_lifecycle SET attempt_state='work_finished', verification_state='due',verification_due=?,request_id=?,session_id=?,harness=?,attempt_id=?,executor_principal=?,continuation_json=NULL,completion_id=?,verification_requested_at=?,verification_deadline=? WHERE incident_id=?''',
                (due,request_id,body['session_id'],body['harness'],body['attempt_id'],executor,completion_id,due,due+VERIFICATION_TTL_SECONDS,episode['incident_id']))
            center._audit(episode['incident_id'],'health.work_finished',executor,episode_result)
            if episode['incident_id'] == incident_id:
                result = episode_result
        center._connection.execute('INSERT INTO incident_finish_keys VALUES (?,?,?,?)',(key,incident_id,body['attempt_id'],encoded))
        return result


CURSOR_TTL_SECONDS = 300


def due_checks_page(center, token, project, source_id, limit=20, cursor=None, wait_seconds=0):
    from .core import AuthorizationError, ValidationError
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ValidationError('limit must be an integer between 1 and 100')
    if isinstance(wait_seconds, bool) or not isinstance(wait_seconds, (int, float)) or not math.isfinite(wait_seconds) or not 0 <= wait_seconds <= 5:
        raise ValidationError('wait_seconds must be between 0 and 5')
    center.authorize_project(token,project)
    scope = center._token_scope(token)
    sources = scope.get('verification_sources', [])
    exact = isinstance(sources, (list, tuple)) and source_id in sources
    dynamic = scope.get('incident_role') == 'verifier' and scope.get('verification_owned_sources') is True
    if not scope.get('principal_id') or not (exact or dynamic) or scope.get('incident_role')=='executor':
        raise AuthorizationError('source verification scope is required')
    authenticated = principal(center, token)
    verification_consumer_ids = scope.get('verification_consumer_ids', [])
    if (scope.get('incident_role') != 'verifier' or not exact
            or not isinstance(verification_consumer_ids, (list, tuple))):
        verification_consumer_ids = []
    verification_consumer_ids = [value for value in verification_consumer_ids
                                 if isinstance(value, str) and value]
    key = hashlib.sha256(('noticeplace-cursor-v1:' + token).encode()).digest()
    deadline = time.monotonic() + wait_seconds
    position = None
    expires = time.time() + CURSOR_TTL_SECONDS
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or len(cursor) > 2048:
                raise ValueError()
            # A checkpoint resumes a read position, never an observation or an
            # authorization snapshot. Current token/project/grants are checked
            # again above and below. Ordinary cursors still expire normally.
            resume = cursor.startswith('resume:')
            if resume:
                cursor = cursor[len('resume:'):]
            encoded, signature = cursor.split('.')
            expected = hmac.new(key, encoded.encode(), hashlib.sha256).hexdigest()
            if not hmac.compare_digest(signature, expected):
                raise ValueError()
            data = json.loads(base64.urlsafe_b64decode(encoded + '=' * (-len(encoded) % 4)))
            if data['scope'] != [authenticated, project, source_id] or (not resume and data['expires'] <= time.time()):
                raise ValueError()
            due, incident = data['due'], data['incident']
            if isinstance(due, bool) or not isinstance(due, (int, float)) or not math.isfinite(due) or not isinstance(incident, str) or not incident:
                raise ValueError()
            position = (due, incident)
            if not resume:
                expires = data['expires']
        except (ValueError, KeyError, TypeError, UnicodeError, json.JSONDecodeError):
            raise ValidationError('invalid or expired verification cursor') from None
    while True:
        source_identity = "l.source_principal=? OR (l.source_principal='historical-unbound' AND ?)"
        params = [project, source_id, authenticated, int(exact)]
        if verification_consumer_ids:
            placeholders = ','.join('?' for _ in verification_consumer_ids)
            source_identity += (  # the same canonical consumer that verifier() compares
                " OR COALESCE(NULLIF(json_extract(l.metadata_json,'$.consumer_id'),''),i.consumer_id)"
                f" IN ({placeholders})")
            params.extend(verification_consumer_ids)
        sql = ("SELECT l.* FROM incident_lifecycle l JOIN incidents i ON i.id=l.incident_id "
               "WHERE i.project=? AND l.source_id=? AND (" + source_identity + ") "
               "AND i.state NOT IN ('resolved','discarded','closed_silent') AND l.verification_state IN ('due','unknown','degraded','recovering') "
               "AND (l.executor_principal IS NULL OR l.executor_principal!=?) "
               "AND l.verification_due<=?")
        params.extend([authenticated, time.time()])
        if position:
            sql += ' AND (l.verification_due>? OR (l.verification_due=? AND l.incident_id>?))'
            params.extend([position[0], position[0], position[1]])
        # A page is a read. Holding the store's write lock for it starves every
        # writer on every node, so the page reads without one.
        with center._lock:
            rows = center._read_connection.execute(
                sql + ' ORDER BY l.verification_due,l.incident_id LIMIT ?', (*params, limit + 1)).fetchall()
            matched, expired = [], []
            for row in rows[:limit]:
                if json.loads(row['metadata_json'])['source_id'] == source_id:
                    verifier(center, token, row['incident_id'])
                    if request_expired(row, time.time()):
                        expired.append(str(row['incident_id']))
                    matched.append(str(row['incident_id']))
        # The page was read without the write lock, so eligibility and
        # authorization are re-established inside this transaction: another node
        # may have resolved the incident, accepted a terminal result or taken
        # the executor role since the page was read.
        if expired:
            with center._lock, center._connection:
                for incident_id in expired:
                    current = center._connection.execute(
                        sql + ' AND l.incident_id=? ORDER BY l.verification_due,l.incident_id LIMIT 1',
                        (*params, incident_id)).fetchone()
                    if current is None or json.loads(current['metadata_json'])['source_id'] != source_id:
                        continue
                    verifier(center, token, incident_id)
                    if request_expired(current, time.time()):
                        rearm_unknown(center, current, time.time())
        with center._lock:
            result = [view(center, incident_id) for incident_id in matched]
        next_cursor = None
        if len(rows) > limit:
            last = rows[limit - 1]
            payload = {'scope':[authenticated,project,source_id], 'due':last['verification_due'], 'incident':last['incident_id'], 'expires':expires}
            encoded = base64.urlsafe_b64encode(json.dumps(payload,separators=(',',':')).encode()).rstrip(b'=').decode()
            next_cursor = encoded + '.' + hmac.new(key, encoded.encode(), hashlib.sha256).hexdigest()
        if result or next_cursor or time.monotonic() >= deadline:
            return {'requests':result, 'next_cursor':next_cursor, 'cursor_expires_at':expires if next_cursor else None,
                    'cursor_resume_supported': True}
        time.sleep(min(0.2, max(0, deadline - time.monotonic())))


def due_checks(center, token, project, source_id, limit=20):
    return due_checks_page(center, token, project, source_id, limit=max(1, min(100, int(limit))))['requests']


def check(center, token, incident_id, key, body):
    from .core import ValidationError, IdempotencyConflict
    if not str(key).strip():
        raise ValidationError('Idempotency-Key is required')
    state=body.get('observed_state')
    if isinstance(body.get('generation'), bool) or not isinstance(body.get('generation'), int):
        raise ValidationError('generation must be an integer')
    if state not in ('healthy','degraded','unknown'):
        raise ValidationError('observed_state must be healthy, degraded or unknown')
    payload={f:body.get(f) for f in ('request_id','generation','observed_state','evidence_refs')}
    # Keep historical receipt payloads byte-compatible when no timestamp was
    # present. Already accepted operations are reconciled before new validation.
    if 'observed_at' in body:
        payload['observed_at'] = body['observed_at']
    encoded=json.dumps(payload,sort_keys=True)
    with center._lock:
        with center._connection:
            row=verifier(center,token,incident_id)
            previous=center._connection.execute('SELECT * FROM incident_check_receipts WHERE idempotency_key=?',(key,)).fetchone()
            if previous:
                if previous['request_id']!=body.get('request_id') or previous['payload_json']!=encoded:
                    raise IdempotencyConflict('check receipt key already bound')
                return json.loads(previous['result_json'])
            if center.get_incident(incident_id)['state'] == 'discarded':
                raise ValidationError('incident is terminal')
            if row['request_id']!=body.get('request_id') or row['generation']!=body.get('generation'):
                raise ValidationError('stale verification request or generation')
            if row['verification_state'] not in ('due','unknown','degraded',RECOVERY_VERIFICATION_STATE):
                raise ValidationError('verification request already has a terminal result')
            if state!='unknown' and (not isinstance(body.get('evidence_refs'),list) or not body['evidence_refs']):
                raise ValidationError('a health measurement requires evidence_refs')
            now = time.time()
            # Legacy SDKs have no measurement timestamp. Their source assertion is
            # trusted only inside the server request TTL; it is not proof of the
            # sample's absolute freshness. A provided timestamp is never ignored.
            if request_expired(row, now) or ('observed_at' in body and state != 'unknown' and not measurement_is_fresh(
                    body.get('observed_at'), row['verification_requested_at'], row['verification_deadline'], now)):
                # Exit the transaction successfully before returning HTTP 400.
                # The new request is durable, but no source receipt was accepted.
                rearm_unknown(center, row, now)
            else:
                return _accept_check(center, token, incident_id, key, body, row, encoded)
        raise ValidationError('stale verification request or generation')


def _accept_check(center, token, incident_id, key, body, row, encoded):
    """Caller holds the center lock and transaction; receipt and effect are atomic."""
    state = body['observed_state']
    previous_receipt = json.loads(row['last_check_receipt_json']) if row['last_check_receipt_json'] else {}
    bind_source(center, token, row, allow_legacy_consumer_verifier=True)
    result=dict(incident_id=incident_id,request_id=row['request_id'],generation=row['generation'],observed_state=state)
    if 'observed_at' in body:
        result['observed_at'] = body['observed_at']
    # One healthy observation is a sample, not a recovery. The episode closes
    # only after the source confirmed the target healthy again.
    observe_healthy(center, incident_id, state == 'healthy')
    from .repair_loop import transition, can_resume
    confirmed = transition(state, 0, 0) == 'closed' and sustained_healthy(center, incident_id)
    if confirmed:
        center._transition(incident_id,'resolved',principal(center,token))
        center.schedule_health_outcome(incident_id,'recovered','source-check:'+row['request_id'])
    continuation = json.loads(row['continuation_json']) if row['continuation_json'] else None
    if row['completion_id']:
        shared = center._connection.execute('SELECT continuation_json FROM incident_group_completions WHERE id=?', (row['completion_id'],)).fetchone()
        if shared and shared['continuation_json']:
            continuation = json.loads(shared['continuation_json'])
    if state == 'degraded' and continuation_can_retarget(center, continuation, incident_id):
        continuation = None
    # A source check can be degraded before any executor attempt exists.  It
    # must keep the episode open, but it must not manufacture a continuation
    # with null session/attempt fields or schedule a repair delivery that has
    # no admitted executor operation behind it.
    if state == 'degraded' and not continuation and all(row[f] for f in ('attempt_id', 'session_id', 'harness')) and can_resume(center, incident_id):
        continuation = {f:row[f] for f in ('session_id','harness','attempt_id','request_id','generation')}
        continuation['incident_id'] = incident_id
        continuation['evidence_refs'] = center._health_value(body['evidence_refs'])
        target = center._health_agent_delivery_target()
        target['source_check_continuation'] = dict(continuation)
        continuation['delivery_id'] = center._schedule_delivery(
            incident_id, 'gptadmin.agent:health-diagnosis',
            'source-check:' + row['attempt_id'], time.time(), target)
        if row['completion_id']:
            center._connection.execute('UPDATE incident_group_completions SET continuation_json=? WHERE id=?', (json.dumps(continuation,sort_keys=True),row['completion_id']))
    if state == 'degraded' and continuation:
        result['continuation'] = {k:v for k,v in continuation.items() if k != 'delivery_id'}
        result['continuation_delivery_id'] = continuation.get('delivery_id')
    if state == 'healthy':
        continuation = None
    # The accepted receipt keeps the submitted nonce. Only the next round
    # rotates; a lost HTTP response can be reconciled through incident GET.
    receipt = dict(idempotency_key=key,request_id=row['request_id'],result=result)
    now = time.time()
    # A recovery that is not sustained yet keeps the episode open and asks the
    # source to confirm: the next request carries a fresh nonce.
    pending = state != 'healthy' or not confirmed
    next_state = RECOVERY_VERIFICATION_STATE if (state == 'healthy' and pending) else state
    center._connection.execute("""UPDATE incident_lifecycle SET verification_state=?,verification_due=?,
      request_id=?,continuation_json=?,last_check_receipt_json=?,
      verification_requested_at=?,verification_deadline=? WHERE incident_id=?""",
      (next_state,now+60 if pending else None,
       'check_' + uuid.uuid4().hex if pending else row['request_id'],
       json.dumps(continuation,sort_keys=True) if continuation else None,
       json.dumps(receipt,sort_keys=True),now if pending else row['verification_requested_at'],
       now+60+VERIFICATION_TTL_SECONDS if pending else row['verification_deadline'],incident_id))
    center._connection.execute('INSERT INTO incident_check_receipts VALUES (?,?,?,?)',(key,row['request_id'],encoded,json.dumps(result,sort_keys=True)))
    if previous_receipt.get('result', {}).get('observed_state') != state:
        center._audit(incident_id,'health.source_check',principal(center,token),{**result,'evidence_refs':center._health_value(body.get('evidence_refs') or [])})
    # A source answer must remove its own silence alarm without waiting for the
    # next maintenance tick. The helper is bounded and reuses the same lock.
    maintain_silent_sources(center, now=now, limit=100)
    return result
