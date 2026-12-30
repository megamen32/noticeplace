"""What the owner reads about one incident: its state now, and what happened when, newest first."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Mapping

from .health_workflow import sanitize_bounded_text
from .off_watch import is_off_watch

MOSCOW = timezone(timedelta(hours=3))
MAX_LINES = 8
REASON_LIMIT = 1000
HEADING = 'Что происходило, время московское:'

_CHECK = {'degraded': 'Проверка: ещё не работает', 'unknown': 'Проверка не смогла ответить'}
_WORDS = {
    'incident_created': 'Проверка не прошла',
    'repair_claimed': 'Агент начал разбираться',
    'health.plans_attached': 'Агент разобрался и спросил вас',
    'health.work_finished': 'Агент закончил ремонт, жду проверку',
    'repair_not_done': 'Агент не смог починить',
    'incident_acknowledged': 'Вы прочитали',
    'phase_changed': 'Уровень сигнала изменился, слежу дальше',
    'incident_off_watch': 'Снято с наблюдения по вашему решению',
}


def clip(text: str, limit: int) -> str:
    """Shorten after a whole sentence, else after a whole word."""
    if len(text) <= limit:
        return text
    head = text[:limit - 2]
    sentence = max((m.end() for m in re.finditer(r'[.!?](?=\s)', head)), default=0)
    if text[len(head)] == ' ' and head[-1] in '.!?':
        sentence = len(head)
    cut = sentence if sentence > limit // 2 else head.rfind(' ')
    return (head[:cut] + ' …') if cut > 0 else text[:limit - 1] + '…'


def clock(at: float, now: float) -> str:
    """A time no calendar holds is told as unknown: words never stop an alarm."""
    try:
        moment, today = (datetime.fromtimestamp(value, MOSCOW) for value in (at, now))
    except (ValueError, OverflowError, OSError):
        return '??:??'
    return moment.strftime('%H:%M' if moment.date() == today.date() else '%d.%m %H:%M')


def _words(event: Mapping[str, Any]) -> str | None:
    kind = event['type']
    if kind == 'health.plan_selected':
        return 'Вы выбрали: ' + clip(str(event.get('title') or 'один из вариантов'), 120)
    if kind == 'health.source_check':
        return _CHECK.get(str(event.get('state')))
    if kind == 'incident_resolved':
        source = str(event.get('actor') or '').startswith(('source:', 'producer'))
        return 'Проверка подтвердила: снова работает' if source else 'Инцидент закрыт'
    return _WORDS.get(kind)


def story(events: Iterable[Mapping[str, Any]], now: float) -> list[str]:
    """Newest first; a repeated step is told once, and the beginning always stays."""
    told: list[tuple[float, str]] = []
    for event in sorted(events, key=lambda e: e['at']):
        words = _words(event)
        if words and not (told and told[-1][1] == words):
            told.append((event['at'], words))
    if told and any(words == _WORDS['incident_off_watch'] for _, words in told):
        told = [line for line in told if line[1] != 'Инцидент закрыт']
    kept = told if len(told) <= MAX_LINES else [told[0], *told[1 - MAX_LINES:]]
    return [f'{clock(at, now)} {words}' for at, words in reversed(kept)]


def headline(incident: Mapping[str, Any], now: float, *, asks: bool = False, working: bool = False,
             phase: bool = False) -> str:
    if incident.get('kind', 'incident') != 'incident':
        return ''
    if incident.get('state') == 'resolved':
        at = clock(float(incident.get('resolved_at') or incident.get('updated_at') or now), now)
        if phase:  # only this stage is closed, the signal itself goes on
            return f'↕ Уровень сигнала изменился в {at}'
        return f'⏹ Снято с наблюдения в {at}' if is_off_watch(incident) else f'✅ Снова работает с {at}'
    if asks:
        return '❓ Нужен ваш выбор'
    since = clock(float(incident.get('created_at') or now), now)
    return f'🛠 Агент разбирается, началось в {since}' if working else f'🔴 Не работает с {since}'


def outcome_text(outcome: Mapping[str, Any]) -> dict[str, str]:
    """The reason of an outcome whole: the general bound of a field cuts it inside a word."""
    reason = outcome.get('reason')
    return {'reason': clip(sanitize_bounded_text(reason, 4000), REASON_LIMIT)} if isinstance(reason, str) else {}


def _event(row: Mapping[str, Any]) -> dict[str, Any]:
    try:
        payload = json.loads(row['payload_json'] or '{}')
    except ValueError:
        payload = {}
    payload = payload if isinstance(payload, dict) else {}
    return {'at': row['created_at'], 'type': row['type'], 'actor': row['actor'],
            'state': payload.get('observed_state'), 'plan_id': payload.get('plan_id'), 'plans': payload.get('plans')}


def _named(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A choice is told by the title of its plan, not by its id."""
    titles: dict[Any, Any] = {}
    told = []
    for event in sorted(events, key=lambda e: e['at']):
        titles.update({p.get('plan_id'): p.get('title') for p in event.get('plans') or [] if isinstance(p, Mapping)})
        told.append({**event, 'title': titles.get(event['plan_id'])} if event['type'] == 'health.plan_selected' else event)
    return told


def read(connection: Any, incident_id: str) -> list[dict[str, Any]]:
    """The recorded steps of one incident. The only effect of this module."""
    wanted = (*_WORDS, 'health.plan_selected', 'health.source_check', 'incident_resolved')
    rows = connection.execute(
        f"SELECT type,actor,payload_json,created_at FROM audit_events WHERE incident_id=? "
        f"AND type IN ({','.join('?' * len(wanted))}) ORDER BY created_at DESC LIMIT 100", (incident_id, *wanted)).fetchall()
    events = _named([_event(row) for row in rows])
    phase = connection.execute("SELECT json_extract(payload_json,'$.event_type')='health.phase_changed' FROM resolution_events "
                               "WHERE incident_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (incident_id,)).fetchone()
    if phase and phase[0]:
        events = [{**e, 'type': 'phase_changed'} if e['type'] == 'incident_resolved' else e for e in events]
    if connection.execute("SELECT 1 FROM sqlite_master WHERE name='repair_pull_claims'").fetchone():
        events += [{'at': row[0], 'type': 'repair_claimed'} for row in connection.execute(
            'SELECT c.created_at FROM repair_pull_claims c JOIN deliveries d ON d.id=c.delivery_id WHERE d.incident_id=?',
            (incident_id,))]
        events += [{'at': row[0], 'type': 'repair_not_done'} for row in connection.execute(
            "SELECT l.applied_at FROM repair_pull_leases l JOIN deliveries d ON d.id=l.delivery_id WHERE d.incident_id=? "
            "AND l.applied_at IS NOT NULL AND json_extract(l.report_json,'$.outcome')='not_done'", (incident_id,))]
    return events
