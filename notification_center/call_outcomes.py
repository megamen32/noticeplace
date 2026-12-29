"""Incident voice policy and durable missed-call notifications."""
import json
import math
import os
import time

from .incident_call_chain import ORDER, metadata, fallback_evidence, _safe_diagnostic_text


def next_action(state, status, receipt, definite, elapsed, delay, last):
    if receipt.get('outcome') == 'unconfirmed':
        return 'stop'
    if state not in ('open', 'snoozed') or receipt.get('answered') or receipt.get('acknowledged'):
        return 'stop'
    if status == 'reconciliation_pending':
        if elapsed < delay:
            return 'wait'
    elif status != 'failed' or not definite:
        return 'stop'
    return 'notify' if last else 'advance'


def call_chain_is_fresh(last_attempt_at, now, max_age):
    return now - last_attempt_at < max_age


def call_chain_max_age_seconds(center):
    try:
        value = float(center.get_runtime_setting('call_chain_max_age_seconds',
                    os.getenv('CALL_CHAIN_MAX_AGE_SECONDS', '3600')))
        return value if math.isfinite(value) and value > 0 else 3600
    except (AttributeError, TypeError, ValueError):
        return 3600


def delay_seconds(center):
    try:
        delay = float(center.get_runtime_setting('call_uncertain_delay_seconds',
                      os.getenv('CALL_UNCERTAIN_DELAY_SECONDS', '180')))
        return delay if math.isfinite(delay) and delay >= 0 else 180
    except (TypeError, ValueError):
        return 180


def receipt_of(row):
    try:
        value = json.loads(row['result_json'] or '{}')
        return value if isinstance(value, dict) else {}
    except ValueError:
        return {}


def resume_pending(center):
    # Only the latest reserved rung can spend this problem's budget.
    # An older chain gets no next rung, but its attempt stays on query-only
    # readback until a confirmed receipt or the day limit ends it.
    now = time.time()
    delay = delay_seconds(center)
    rows = center._connection.execute('''SELECT d.*, i.state FROM call_problem_budgets b
        JOIN deliveries d ON d.id=b.last_delivery_id JOIN incidents i ON i.id=d.incident_id
        WHERE (i.state='open' OR (i.state='snoozed' AND i.snoozed_until<=?))
        AND d.status='reconciliation_pending' AND d.updated_at<=? AND d.updated_at>?
        AND d.delivery_key LIKE '%:voice-chain:%'
        AND NOT EXISTS (SELECT 1 FROM deliveries n WHERE n.delivery_key=d.incident_id||':telegram.message:calls-missed')
        AND NOT EXISTS (SELECT 1 FROM audit_events a WHERE a.incident_id=d.incident_id AND a.type='calls_missed_not_told')
        ''', (now, now-delay, now-call_chain_max_age_seconds(center))).fetchall()
    from .incident_call_chain import advance
    for row in rows:
        advance(center, row, row['status'], receipt_of(row), now)


def bridge_error(error):
    prefix = 'AgentCall bridge rejected the call: '
    if isinstance(error, RuntimeError) and str(error).startswith(prefix):
        return _safe_diagnostic_text(str(error)[len(prefix):][:512]) or 'bridge_rejected'
    return type(error).__name__


PHONE_CHANNELS = (ORDER[-1], 'phone.call')
# What the phone gate answers when it refuses before dialling.
PHONE_REFUSALS = (
    ('switched off', 'звонки выключены'),
    ('not connected', 'телефон не на связи'),
    ('another call', 'линия занята'),
    ('already been called', 'об этом уже звонили'),
    ('since the previous call', 'слишком много звонков подряд'),
    ('call limit', 'слишком много звонков подряд'),
)


def refusal_receipt(channel, error):
    """The receipt of a call that was refused before anything was dialled."""
    return {'answered': False, 'ended': True, 'safe_to_fallback': True, 'status': 'not_admitted',
            'channel': channel.rsplit('.', 1)[0], 'error': _safe_diagnostic_text(str(error)[:512]) or 'refused'}


def refusal_reason(error):
    text = str(error or '').lower()
    return next((words for key, words in PHONE_REFUSALS if key in text), 'телефон отказался звонить')


def reason(row):
    receipt = receipt_of(row)
    if row['channel'] in PHONE_CHANNELS and receipt.get('status') == 'not_admitted':
        return refusal_reason(receipt.get('error'))
    if receipt.get('status') == 'not_admitted':
        if 'active' in receipt.get('error',''):
            return 'линия занята'
        return 'нет подключения к аккаунту'
    if receipt.get('status') == 'unavailable' or receipt.get('outcome') == 'closed_without_admission':
        return 'канал недоступен'
    if receipt.get('answered') is False:
        return 'нет ответа'
    if row['channel'] == ORDER[-1] and receipt.get('error'):
        error = str(receipt['error']).lower()
        for keyword, text in [('offline','телефон недоступен'), ('busy','линия занята'),
                              ('timeout','истекло время ожидания'), ('permission','нет разрешения на звонок')]:
            if keyword in error:
                return text
        return 'телефон не подтвердил звонок'
    return 'результат звонка неизвестен'


MISSED_SPOKEN, MISSED_WINDOW = 3, 1800
MISSED_REST = 'Сбой массовый: о других недозвонах полчаса не пишу, сами инциденты приходят как обычно.'


def missed_words(text, told_before):
    """A mass failure must not bring one 'could not call' message per incident."""
    if told_before >= MISSED_SPOKEN:
        return None
    return text + ('\n' + MISSED_REST if told_before == MISSED_SPOKEN - 1 else '')


def _tell_missed(center, incident_id, text):
    now = time.time()
    for channel in MISSED_CHANNELS:
        told = center._connection.execute('''SELECT count(DISTINCT incident_id) FROM deliveries WHERE channel=?
            AND created_at>? AND incident_id<>? AND delivery_key LIKE '%:calls-missed' ''',
            (channel, now - MISSED_WINDOW, incident_id)).fetchone()[0]
        words = missed_words(text, told)
        if words is None:
            center._audit(incident_id, 'calls_missed_not_told', 'policy', {'told_before': told})
        else:
            center._schedule_delivery(incident_id, channel, 'calls-missed', now, {'calls_missed': words})


def schedule_missed(center, incident_id):
    rows = center._connection.execute('SELECT * FROM deliveries WHERE incident_id=? AND delivery_key LIKE ?',
                                      (incident_id, '%:voice-chain:%')).fetchall()
    attempts = {r['channel']: r for r in rows if metadata(r)}
    if set(attempts) != set(ORDER) or any(r['status']=='sent' for r in attempts.values()):
        return
    reasons = [f'{name}: {reason(attempts[channel])}' for name, channel in
               zip(('Matrix', 'Telegram', 'Телефон'), ORDER)]
    title = center.get_incident(incident_id)['title'][:160]
    _tell_missed(center, incident_id, f'Не дозвонился: {title}\n' + '\n'.join(reasons))


def schedule_refused(center, row, receipt):
    """A phone step outside a chain was refused: say so in a message of its own.

    Runs inside the transaction that records the refusal, so neither exists
    without the other."""
    incident_id = str(row['incident_id'])
    if (receipt.get('status') != 'not_admitted' or row['channel'] not in PHONE_CHANNELS
            or center.incident_is_matrix_only(incident_id)):
        return
    title = center.get_incident(incident_id)['title'][:160]
    _tell_missed(center, incident_id, f"Не дозвонился: {title}\nТелефон: {refusal_reason(receipt.get('error'))}")


# Additional *.message adapters can subscribe to the same durable event.
MISSED_CHANNELS = ('telegram.message',)


def call_health(connection):
    calls = {}
    for channel in ORDER:
        row = connection.execute('''WITH attempts AS (
            SELECT status, updated_at FROM deliveries WHERE channel=?
        ), confirmed AS (SELECT max(updated_at) AS stamp FROM attempts WHERE status='sent')
        SELECT stamp, (SELECT count(*) FROM attempts WHERE status IN ('failed','reconciliation_pending')
                       AND (stamp IS NULL OR updated_at>stamp)) FROM confirmed''', (channel,)).fetchone()
        calls[channel] = {'last_confirmed_at': row[0], 'failures_since': row[1]}
    return {'calls': calls, 'calls_ok': not any(c['failures_since'] for c in calls.values())}
