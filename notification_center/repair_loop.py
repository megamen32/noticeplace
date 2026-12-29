"""Repair decisions over the durable delivery and source receipt history."""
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


def claim_allowed(center, row, now):
    db = center._connection
    incident = row['incident_id']
    if row['channel'] == 'gptadmin.agent:health-diagnosis':
        first = db.execute("SELECT min(created_at) FROM deliveries WHERE incident_id=? AND channel=?", (incident, row['channel'])).fetchone()[0]
        if transition('new', 0, now-first) == 'owner':
            notify(center, incident, 'Время автоматического ремонта истекло. Восстановление не подтверждено.')
            db.execute("UPDATE deliveries SET status='cancelled',last_error='repair deadline' WHERE id=?", (row['id'],))
            return False
    try:
        capacity = max(1, int(os.getenv('NOTIFY_HERDER_CONCURRENCY', '2')))
    except ValueError:
        capacity = 2
    # Called inside the claim transaction, after its conditional write.
    active, same = db.execute('''SELECT count(DISTINCT d.incident_id), max(d.incident_id=?)
        FROM deliveries d JOIN incidents i ON i.id=d.incident_id
        WHERE d.channel IN ('gptadmin.agent:health-diagnosis','gptadmin.agent:health-remediation')
        AND d.id<>? AND d.status IN ('claimed','sending','reconciliation_pending')
        AND i.state NOT IN ('resolved','discarded')''', (incident, row['id'])).fetchone()
    continuation = ':source-check:' in row['delivery_key']
    if same and continuation:
        return not db.execute("SELECT 1 FROM deliveries WHERE incident_id=? AND id<>? AND channel LIKE 'gptadmin.agent:%' AND status IN ('claimed','sending')", (incident, row['id'])).fetchone()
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


def expire(center, now, limit):
    rows = center._connection.execute("""SELECT DISTINCT d.incident_id FROM deliveries d
        JOIN incidents i ON i.id=d.incident_id WHERE i.state IN ('open','acknowledged')
        AND d.channel='gptadmin.agent:health-diagnosis' AND d.created_at<=?
        AND json_valid(d.result_json) AND json_extract(d.result_json,'$.route_id')='noticeplace-direct-health-diagnosis'
        AND d.status IN ('sent','sending','reconciliation_pending')
        AND NOT EXISTS (SELECT 1 FROM deliveries n WHERE n.delivery_key=d.incident_id||':telegram.main:repair.limit')
        LIMIT ?""", (now-7200, limit)).fetchall()
    for row in rows:
        notify(center, row[0], 'Время автоматического ремонта истекло. Восстановление не подтверждено.')


def can_resume(center, incident, now=None):
    rounds, started = center._connection.execute('''SELECT count(*),
        min(json_extract(result_json,'$.verification_requested_at'))
        FROM incident_verification_requests WHERE incident_id=?''', (incident,)).fetchone()
    first = center._connection.execute("SELECT min(created_at) FROM deliveries WHERE incident_id=? AND channel='gptadmin.agent:health-diagnosis'", (incident,)).fetchone()[0]
    if transition('degraded', rounds, (now or time.time()) - (first or started or time.time())) == 'resume':
        return True
    notify(center, incident, 'Проверка источника не подтвердила восстановление. Автоматический ремонт остановлен.')
    return False


def origin():
    value = os.environ.get('NOTIFY_HERDER_ORIGIN', '').rstrip('/')
    if value:
        url = urllib.parse.urlsplit(value)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment or '\\' in value or url.geturl() != value):
            raise ValueError('invalid Herder origin')
        _ = url.port
    return value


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
