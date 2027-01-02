"""Opt-in weekly operator digest using the normal delivery lifecycle."""
from __future__ import annotations

import os
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Mapping

from .open_incidents import DAY, owner_week, week_aggregates

EVENT = 'noticeplace.weekly_summary'
CHANNEL = 'telegram.main'
TITLE = 'Еженедельная сводка NoticePlace'


def settings(environment: Mapping[str, str]) -> tuple[int, int, int] | None:
    if environment.get('NOTICEPLACE_WEEKLY_DIGEST_SEND') != '1':
        return None
    if environment.get('NOTICEPLACE_WEEKLY_SUMMARY_CHANNEL', CHANNEL).strip() != CHANNEL:
        return None
    try:
        value = (int(environment.get('NOTICEPLACE_WEEKLY_SUMMARY_WEEKDAY', '0')),
                 int(environment.get('NOTICEPLACE_WEEKLY_SUMMARY_HOUR', '9')),
                 int(environment.get('NOTICEPLACE_WEEKLY_SUMMARY_MINUTE', '0')))
    except ValueError:
        return None
    weekday, hour, minute = value
    return value if 0 <= weekday <= 6 and 0 <= hour <= 23 and 0 <= minute <= 59 else None


def week_due(now: float, configured: tuple[int, int, int]) -> str | None:
    current = datetime.fromtimestamp(now, timezone.utc)
    weekday, hour, minute = configured
    start = current.replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=current.weekday())
    due = start + timedelta(days=weekday, hours=hour, minutes=minute)
    return current.strftime('%G-W%V') if current >= due else None


def owner_route(routes: Mapping[str, Any], modes: set[str] | None) -> dict[str, str] | None:
    """Use the already configured operator notification group, not a supplied address.

    No fallback to a default, project/consumer route or private user chat.
    """
    route = routes.get('notify')
    if modes is None or 'notify' not in modes or not isinstance(route, Mapping) or route.get('enabled') is False:
        return None
    chat = str(route.get('chat_id') or '').strip()
    if re.fullmatch(r'-[1-9][0-9]*', chat) is None:
        return None
    candidate = {'chat_id': chat}
    if route.get('message_thread_id') is not None:
        thread = str(route['message_thread_id'])
        if re.fullmatch(r'[1-9][0-9]*', thread) is None:
            return None
        candidate['topic_id'] = thread
    return candidate


def pinned_owner_route(route: Mapping[str, str] | None, environment: Mapping[str, str]) -> dict[str, str] | None:
    """The owner must explicitly name the existing destination, not just enable the digest."""
    chat = environment.get('NOTICEPLACE_WEEKLY_DIGEST_CHAT_ID', '').strip()
    topic = environment.get('NOTICEPLACE_WEEKLY_DIGEST_TOPIC_ID', '').strip() or None
    if not chat or route is None or chat != route.get('chat_id') or topic != route.get('topic_id'):
        return None
    return dict(route)


def is_digest(incident_id: Any, event_type: Any, target: Any) -> bool:
    return (event_type == EVENT and re.fullmatch(r'weekly_summary:[0-9]{4}-W[0-9]{2}', str(incident_id)) is not None
            and isinstance(target, Mapping) and isinstance(target.get('weekly_summary'), Mapping))


def route_matches(target: Mapping[str, Any], route: Mapping[str, str] | None) -> bool:
    return route is not None and target.get('chat_id') == route.get('chat_id') and target.get('topic_id') == route.get('topic_id')


def public_summary(summary: Mapping[str, Any]) -> dict[str, Any]:
    """Aggregate only: incident titles and details stay in the authenticated console."""
    return {key: summary[key] for key in ('resolved_count', 'average_repair_minutes',
                                         'unrepaired_count', 'repeated_cause_count')}


def summary_text(summary: Mapping[str, Any]) -> str:
    lines = [TITLE, f"Устранено инцидентов: {int(summary.get('resolved_count') or 0)}."]
    if summary.get('average_repair_minutes') is not None:
        lines.append(f"Среднее время исправления: {summary['average_repair_minutes']} мин.")
    lines.extend((f"Без подтверждения исправления: {int(summary.get('unrepaired_count') or 0)}.",
                  f"Повторяющихся причин в сводке: {int(summary.get('repeated_cause_count') or 0)}.",
                  'Подробности — в панели NoticePlace.'))
    return '\n'.join(lines)


def schedule(center: Any, route: Mapping[str, str], configured: tuple[int, int, int], *, now: float | None = None) -> str | None:
    current = time.time() if now is None else now
    week = week_due(current, configured)
    if week is None:
        return None
    incident_id = f'weekly_summary:{week}'
    with center._lock, center._connection:
        if center._connection.execute('SELECT 1 FROM incidents WHERE id=?', (incident_id,)).fetchone():
            return None   # The same window is never sent twice, including uncertain or cancelled receipts.
        summary = public_summary(owner_week(week_aggregates(center._connection, since=current - 7 * DAY, now=current)))
        target = {**route, 'weekly_summary': summary}
        center._connection.execute(
            'INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,'
            'created_at,updated_at,last_signal_at,event_type,producer,plugin) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (incident_id, 'noticeplace', 'owner', 'notification', 'notice', TITLE,
             summary_text(summary), incident_id, 'open', 1, current, current, current, EVENT, 'noticeplace', 'weekly'))
        return center._schedule_delivery(incident_id, CHANNEL, 'weekly-summary', current, target)


def mark_sent(center: Any, incident_id: str, now: float, target: Mapping[str, Any], result: Any) -> None:
    """Called in the existing delivery-completion transaction after a confirmed send."""
    if not isinstance(result, Mapping) or str(result.get('chat_id')) != str(target.get('chat_id')):
        return
    message = result.get('message_id')
    if type(message) is not int or message <= 0:
        return
    updated = center._connection.execute("UPDATE incidents SET state='resolved',resolved_at=?,updated_at=? WHERE id=? AND state='open' AND event_type=?",
                                         (now, now, incident_id, EVENT))
    if updated.rowcount:
        center._audit(incident_id, 'weekly_summary_delivered', 'weekly-summary', {})
