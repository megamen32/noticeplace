"""Repair decisions over the durable delivery and source receipt history."""
import ipaddress
import json
import os
import time
import urllib.parse
import urllib.request
from pathlib import Path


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
        return not db.execute("SELECT 1 FROM deliveries WHERE incident_id=? AND id<>? AND channel LIKE 'gptadmin.agent:%' AND status IN ('claimed','sending') AND created_at>?", (incident, row['id'], since)).fetchone()
    return not same and active < capacity


def finish_dispatch(center, delivery, receipt):
    from .core import RECONCILIATION_PENDING
    diagnostic = receipt.get('diagnostic') or {}
    outcome, error, delay = RECONCILIATION_PENDING, None, 0
    if diagnostic.get('error') == 'owner_stopped':
        outcome, error = 'cancelled', 'Запуск остановлен владельцем.'
    elif diagnostic.get('stage') == 'pre_request':
        error = 'Herder недоступен. Автоматический ремонт не запущен.'
        attempt = delivery['attempt']
        decision = transition('new', 0, time.time() - delivery['created_at'], attempt)
        outcome = 'failed' if decision == 'owner' else 'retry'
        delay = 30 * attempt ** 2
    center.complete_delivery(delivery['id'], outcome, error, retry_after_seconds=delay,
        claimed_at=delivery['claimed_at'], attempt=delivery['attempt'], result=receipt,
        schedule_failure_neighbours=False)
    if outcome == 'failed':
        with center._lock, center._connection:
            notify(center, delivery['incident_id'], error)


def notify(center, incident, reason):
    from .health_workflow import sanitize_bounded_text
    row = center._connection.execute("""SELECT result_json FROM deliveries WHERE incident_id=?
        AND channel='gptadmin.agent:health-diagnosis' AND result_json IS NOT NULL
        ORDER BY created_at DESC LIMIT 1""", (incident,)).fetchone()
    options = []
    if row:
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


# A repair chosen after the diagnosis starts its own two hours.
_STARTED = '''COALESCE(
    (SELECT min(r.created_at) FROM deliveries r WHERE r.incident_id=d.incident_id AND r.channel='gptadmin.agent:health-remediation'),
    (SELECT min(r.created_at) FROM deliveries r WHERE r.incident_id=d.incident_id AND r.channel='gptadmin.agent:health-diagnosis'))'''


def expire(center, now, limit):
    rows = center._connection.execute(f"""SELECT DISTINCT d.incident_id FROM deliveries d
        JOIN incidents i ON i.id=d.incident_id WHERE i.state IN ('open','acknowledged')
        AND d.channel='gptadmin.agent:health-diagnosis' AND d.created_at<=?
        AND json_valid(d.result_json) AND json_extract(d.result_json,'$.route_id')='noticeplace-direct-health-diagnosis'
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


def inside_cluster(host):
    """Plain http is for loopback, private addresses and in-cluster service names."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return '.' not in host or host.endswith(('.svc', '.svc.cluster.local'))
    return address.is_loopback or address.is_private


def herder_origin(value):
    """Return the checked origin; the bearer token never travels in clear text off-cluster."""
    value = value.rstrip('/')
    if value:
        url = urllib.parse.urlsplit(value)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment or '\\' in value or url.geturl() != value):
            raise ValueError('invalid Herder origin')
        _ = url.port
        if url.scheme == 'http' and not inside_cluster(url.hostname):
            raise ValueError('Herder origin outside the cluster needs https')
    return value


def origin():
    return herder_origin(os.environ.get('NOTIFY_HERDER_ORIGIN', ''))


def token():
    path = os.environ.get('NOTIFY_HERDER_TOKEN_FILE')
    if not path:
        raise ValueError('missing Herder token file')
    value = Path(path).read_text().strip()
    if not value or not value.isascii() or any(not 32 < ord(c) < 127 for c in value):
        raise ValueError('invalid Herder token file')
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def herder_open(request, **kwargs):
    base = origin()
    if base:
        if not request.full_url.startswith(base + '/'):
            raise ValueError('unexpected Herder origin')
        request.add_unredirected_header('Authorization', 'Bearer ' + token())
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, **kwargs)
