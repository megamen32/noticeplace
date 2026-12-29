"""Repair decisions over the durable delivery and source receipt history."""
import json
import os
import time

# Pulled jobs and rows written before the pull API share the loop clock.
LOOP_ROUTES = ('noticeplace-direct-health-diagnosis', 'noticeplace-repair-pull')


def transition(state, rounds, elapsed, failures=0):
    if state == 'healthy':
        return 'closed'
    if elapsed >= 7200 or failures >= 3 or (state == 'degraded' and rounds >= 3):
        return 'owner'
    return {'new': 'start', 'started': 'wait', 'finished': 'check',
            'degraded': 'resume', 'unknown': 'wait'}[state]


LOOP_SECONDS = 7200
SPEAK_SECONDS = 86400


def expiry_speaks(last_attempt, now):
    """A deadline message is news only while the last attempt is recent."""
    return last_attempt is not None and now - last_attempt < SPEAK_SECONDS


def attempt_counts(started, now):
    """An attempt holds a repair slot only while a loop may still run."""
    return started is not None and now - started < LOOP_SECONDS


EXPIRED = 'Время автоматического ремонта истекло. Восстановление не подтверждено.'


def last_attempt(db, incident):
    return db.execute("""SELECT max(created_at) FROM deliveries WHERE incident_id=?
        AND channel IN ('gptadmin.agent:health-diagnosis','gptadmin.agent:health-remediation')""",
        (incident,)).fetchone()[0]


def end_loop(center, incident, now, reason=EXPIRED):
    """Speak about a recent loop; end an old one with an audit row only, once."""
    if center._connection.execute("SELECT 1 FROM audit_events WHERE incident_id=? AND type='repair_loop_expired_silently'",
                                  (incident,)).fetchone():
        return
    last = last_attempt(center._connection, incident)
    if expiry_speaks(last, now):
        notify(center, incident, reason)
    else:
        center._audit(incident, 'repair_loop_expired_silently', 'policy',
                      {'last_attempt_at': last, 'reason': 'repair loop older than one day'})


def claim_allowed(center, row, now):
    db = center._connection
    incident = row['incident_id']
    # Each kind of job has its own deadline, checked before capacity: the owner
    # may choose a repair plan hours after the diagnosis.
    first = db.execute("SELECT min(created_at) FROM deliveries WHERE incident_id=? AND channel=?", (incident, row['channel'])).fetchone()[0]
    if transition('new', 0, now-first) == 'owner':
        db.execute("UPDATE deliveries SET status='cancelled',last_error='repair deadline' WHERE id=?", (row['id'],))
        end_loop(center, incident, now)
        return False
    try:
        capacity = max(1, int(os.getenv('NOTIFY_HERDER_CONCURRENCY', '2')))
    except ValueError:
        capacity = 2
    # Called inside the claim transaction, after its conditional write. Only
    # attempts a loop may still be running hold a slot, also after a restart;
    # a job admitted recently runs now whatever its creation time.
    since = now - LOOP_SECONDS
    active, same = db.execute('''SELECT count(DISTINCT d.incident_id), max(d.incident_id=?)
        FROM deliveries d JOIN incidents i ON i.id=d.incident_id
        WHERE d.channel IN ('gptadmin.agent:health-diagnosis','gptadmin.agent:health-remediation')
        AND d.id<>? AND d.status IN ('claimed','sending','reconciliation_pending')
        AND max(d.created_at, coalesce(d.claimed_at, 0))>? AND i.state NOT IN ('resolved','discarded')''', (incident, row['id'], since)).fetchone()
    continuation = ':source-check:' in row['delivery_key']
    if same and continuation:
        return not db.execute("SELECT 1 FROM deliveries WHERE incident_id=? AND id<>? AND channel LIKE 'gptadmin.agent:%' AND status IN ('claimed','sending','reconciliation_pending') AND created_at>?", (incident, row['id'], since)).fetchone()
    return not same and active < capacity


def notify(center, incident, reason, options=()):
    from .health_workflow import sanitize_bounded_text
    options = [sanitize_bounded_text(o, 180) for o in options][:4]
    row = center._connection.execute("""SELECT result_json FROM deliveries WHERE incident_id=?
        AND channel='gptadmin.agent:health-diagnosis' AND result_json IS NOT NULL
        ORDER BY created_at DESC LIMIT 1""", (incident,)).fetchone()
    if row and not options:
        try:
            result = json.loads(row[0]).get('result') or {}
            steps = result.get('next_steps', [])
            if isinstance(steps, list):
                options = [sanitize_bounded_text(s, 180) for s in steps[:3] if isinstance(s, str) and s.strip()]
        except (ValueError, AttributeError):
            pass
    options = options or ['Проверить сервис вручную', 'Оставить под наблюдением']
    center._schedule_delivery(incident, 'telegram.main', 'repair.limit', time.time(),
                              {'health_outcome': {'status': 'failed', 'reason': reason, 'options': options}})


def ask(center, job_id, incident, summary, options):
    """The owner's choice arrives once as a message of its own: an edit of the card makes no sound."""
    from .health_workflow import sanitize_bounded_text
    center._schedule_delivery(incident, 'telegram.main', 'repair.question:' + job_id, time.time(),
                              {'owner_question': True, 'health_outcome': {
                                  'status': 'plans_ready', 'reason': 'Нужен ваш выбор. ' + summary,
                                  'options': [sanitize_bounded_text(o, 180) for o in options][:4]}})


# A repair chosen after the diagnosis starts its own two hours.
_STARTED = '''COALESCE(
    (SELECT min(r.created_at) FROM deliveries r WHERE r.incident_id=d.incident_id AND r.channel='gptadmin.agent:health-remediation'),
    (SELECT min(r.created_at) FROM deliveries r WHERE r.incident_id=d.incident_id AND r.channel='gptadmin.agent:health-diagnosis'))'''


def expire(center, now, limit):
    rows = center._connection.execute(f"""SELECT DISTINCT d.incident_id FROM deliveries d
        JOIN incidents i ON i.id=d.incident_id WHERE i.state IN ('open','acknowledged')
        AND d.channel='gptadmin.agent:health-diagnosis' AND d.created_at<=?
        AND json_valid(d.result_json) AND json_extract(d.result_json,'$.route_id') IN {LOOP_ROUTES}
        AND d.status IN ('sent','sending','reconciliation_pending') AND {_STARTED}<=?
        AND NOT EXISTS (SELECT 1 FROM deliveries n WHERE n.delivery_key=d.incident_id||':telegram.main:repair.limit')
        AND NOT EXISTS (SELECT 1 FROM audit_events a WHERE a.incident_id=d.incident_id AND a.type='repair_loop_expired_silently')
        LIMIT ?""", (now-LOOP_SECONDS, now-LOOP_SECONDS, limit)).fetchall()
    for row in rows:
        end_loop(center, row[0], now)


def can_resume(center, incident, now=None):
    rounds, started = center._connection.execute('''SELECT count(*),
        min(json_extract(result_json,'$.verification_requested_at'))
        FROM incident_verification_requests WHERE incident_id=?''', (incident,)).fetchone()
    first = center._connection.execute(f"SELECT {_STARTED} FROM (SELECT ? AS incident_id) d", (incident,)).fetchone()[0]
    if transition('degraded', rounds, (now or time.time()) - (first or started or time.time())) == 'resume':
        return True
    end_loop(center, incident, now or time.time(),
             'Проверка источника не подтвердила восстановление. Автоматический ремонт остановлен.')
    return False

