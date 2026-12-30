"""Notice a source that no longer answers its checks: one quiet incident each."""
from __future__ import annotations

from dataclasses import dataclass
import time
import uuid
from typing import Mapping

SILENT_SOURCE_AFTER_SECONDS = 6 * 3600
EVENT_TYPE = 'health.source_silent'
KEY_PREFIX = 'source-check-silent:'
Group = tuple[str, str, str]  # source, project, recipient

# Asking a source again moves the due time, so silence is counted from the last
# thing the source itself said: a check answer or a signal of the incident.
_WAITING = """SELECT l.source_id,i.project,i.recipient,count(*) FROM incident_lifecycle l
  JOIN incidents i ON i.id=l.incident_id
  WHERE i.state IN ('open','acknowledged','snoozed') AND l.source_id<>''
    AND l.verification_state IN ('due','unknown','degraded','recovering')
    AND l.verification_due<=:now
    AND max(COALESCE(l.last_check_at,0),COALESCE(i.last_signal_at,i.created_at,0))<=:silent_since
  GROUP BY l.source_id,i.project,i.recipient"""
_ALERTS = """SELECT id,project,recipient,dedup_key FROM incidents
  WHERE event_type='health.source_silent' AND producer='noticeplace'
    AND state IN ('open','acknowledged','snoozed')"""


@dataclass(frozen=True)
class SilencePlan:
    opens: tuple[tuple[Group, int], ...]
    updates: tuple[tuple[str, int], ...]
    closes: tuple[str, ...]


def silence_plan(waiting: Mapping[Group, int], alerts: Mapping[Group, str]) -> SilencePlan:
    """Compare the silent sources with the alerts that are already open."""
    return SilencePlan(
        opens=tuple((group, count) for group, count in waiting.items() if group not in alerts),
        updates=tuple((alerts[group], count) for group, count in waiting.items() if group in alerts),
        closes=tuple(incident for group, incident in alerts.items() if group not in waiting))


def silent_source_of(dedup_key: object) -> str:
    key = str(dedup_key or '')
    return key.removeprefix(KEY_PREFIX) if key.startswith(KEY_PREFIX) else ''


def _open_alerts(center) -> dict[Group, str]:
    return {(silent_source_of(row['dedup_key']), str(row['project']), str(row['recipient'])): str(row['id'])
            for row in center._connection.execute(_ALERTS)}


def maintain_silent_sources(center, *, now=None) -> dict[str, int]:
    """Open one no-call incident per silent source and close recovered alerts."""
    now = time.time() if now is None else float(now)
    with center._lock, center._connection:
        waiting = {(str(row[0]), str(row[1]), str(row[2])): int(row[3]) for row in center._connection.execute(
            _WAITING, dict(now=now, silent_since=now - SILENT_SOURCE_AFTER_SECONDS))}
        plan = silence_plan(waiting, _open_alerts(center))
        for (source, project, recipient), count in plan.opens:
            incident_id = 'inc_' + uuid.uuid4().hex
            center._connection.execute("""INSERT INTO incidents
              (id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,
               created_at,updated_at,last_signal_at,event_type,producer)
              VALUES (?,?,?,'notice','notice',?,?,?,'open',1,?,?,?,?,'noticeplace')""",
              (incident_id, project, recipient, f'Источник {source} перестал отвечать на проверки',
               _body(count), KEY_PREFIX + source, now, now, now, EVENT_TYPE))
            center._audit(incident_id, 'incident_created', 'source-monitor',
                          {'source_id': source, 'alarms': count})
        center._connection.executemany('UPDATE incidents SET body=? WHERE id=? AND body<>?',
                                       [(_body(count), incident, _body(count)) for incident, count in plan.updates])
        for incident_id in plan.closes:
            center._transition(incident_id, 'resolved', 'source-monitor')
    return {'opened': len(plan.opens), 'closed': len(plan.closes), 'sources': len(waiting)}


def source_answered(center, source_id: str, now: float) -> None:
    """Close the alert of a source that has just answered; free when there is none."""
    if any(source == source_id for source, _, _ in _open_alerts(center)):
        maintain_silent_sources(center, now=now)


def _body(count: int) -> str:
    return f'Ожидают проверки: {count}'
