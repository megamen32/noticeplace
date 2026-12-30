"""Small, side-effect-free rules for ending and presenting open incidents."""
from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any, Mapping, Sequence

DAY = 86400.0
DEFAULT_INCIDENT_SILENCE = 7 * DAY
DEFAULT_NOTICE_LIFETIME = DAY
SOURCE_RETIRED_AFTER = 14 * DAY
SOURCE_RETIRED_NOTE = "Источник больше не работает, проверить некому"
SEVERITY_SILENCE_SECONDS = {
    "debug": DAY, "info": DAY, "notice": DAY,
    "important": 3 * DAY, "critical": 14 * DAY, "emergency": 14 * DAY,
}


def incident_silence_seconds(severity: Any) -> float:
    """Return the age after which an unowned incident may close silently."""
    return SEVERITY_SILENCE_SECONDS.get(str(severity or "").lower(), DAY)


def source_retired(last_activity: Any, now: float) -> bool:
    """A source with no event and no check answer for 14 days is gone."""
    try:
        return last_activity is not None and float(now) - float(last_activity) >= SOURCE_RETIRED_AFTER
    except (TypeError, ValueError):
        return False


def incident_end(incident: Mapping[str, Any], *, now: float,
                 incident_silence: float = DEFAULT_INCIDENT_SILENCE,
                 notice_lifetime: float = DEFAULT_NOTICE_LIFETIME) -> str | None:
    """Return a closure reason; ``затихло`` is deliberately not repaired."""
    if str(incident.get("state") or "") not in {"open", "acknowledged", "snoozed"}:
        return None
    if str(incident.get("source_health") or "").lower() == "healthy":
        return "resolved"
    if incident.get("agent_running"):
        return None
    last_signal = _last_signal(incident) or float(now)
    lifetime = incident_silence_seconds(incident.get("severity"))
    return "затихло" if float(now) - last_signal >= lifetime else None


def _similar_title(title: Any) -> str:
    value = str(title or "").casefold().strip()
    value = re.sub(r"\b(?:node|host|server|pod|worker)[-_ ]?[a-z0-9._-]+\b", "<узел>", value)
    value = re.sub(r"\b[0-9a-f]{8,}\b", "<id>", value)
    value = re.sub(r"\b\d+\b", "<число>", value)
    return re.sub(r"\s+", " ", value)


OPEN_STATES = ("open", "acknowledged", "snoozed")
URGENT = ("critical", "emergency")
DEFAULT_BROKEN_WINDOW = DAY
ONE_TIME_WORDS = frozenset({"ban", "message", "report", "notice"})
QUIET_NOTE = "давно не повторялось"
PAGE = 100


def is_one_time_notice(event_type: Any, severity: Any) -> bool:
    """A one-time notice ends its name with a whole notice word; urgent signals never are.

    Only the last part counts: ``chat.message`` is a notice, while
    ``message_delivery_failed`` names a failure and ``urban`` is another word.
    """
    if str(severity or "").lower() in URGENT:
        return False
    parts = [part for part in re.split(r"[._:\-]+", str(event_type or "").casefold()) if part]
    return bool(parts) and parts[-1] in ONE_TIME_WORDS


def broken_window_seconds(connection: Any) -> float:
    row = connection.execute("SELECT value FROM runtime_settings WHERE key='broken_signal_hours'").fetchone()
    try:
        hours = int(row[0]) if row is not None else 0
    except (TypeError, ValueError):
        hours = 0
    return hours * 3600.0 if 1 <= hours <= 8760 else DEFAULT_BROKEN_WINDOW


def _last_signal(row: Mapping[str, Any]) -> float:
    """Time of the last producer signal; rows older than the column fall back."""
    try:
        return float(row.get("last_signal_at") or row.get("updated_at") or row.get("created_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def project_open_incidents(rows: Sequence[Mapping[str, Any]], *, now: float | None = None,
                           broken_window: float = DEFAULT_BROKEN_WINDOW) -> dict[str, Any]:
    active = [row for row in rows if str(row.get("state") or "") in OPEN_STATES]
    urgent = [row for row in active if str(row.get("severity") or "").lower() in URGENT]
    fresh = (lambda row: True) if now is None else (lambda row: float(now) - _last_signal(row) < float(broken_window))
    broken = [dict(row) for row in urgent if fresh(row)]
    quiet = [dict(row, quiet_note=QUIET_NOTE) for row in urgent if not fresh(row)]
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    others = []
    for row in active:
        key = _similar_title(row.get("title"))
        if key:
            groups[key].append(row)
        else:
            others.append(row)
    repeated = []
    for key, items in groups.items():
        count = sum(int(item.get('occurrences') or 1) for item in items)
        if count > 1:
            repeated.append({"title": str(items[0].get("title") or key)[:600], "count": count,
                             "first_at": min(float(item.get("created_at") or 0) for item in items),
                             "last_at": max(_last_signal(item) for item in items)})
        else:
            others.append(items[0])
    others = quiet + [item for item in others if str(item.get('severity') or '').lower() not in URGENT]
    return {"broken": broken, "repeated": sorted(repeated, key=lambda item: (-item["count"], -item["last_at"])),
            "folded_count": len(others), "folded": others[:PAGE]}


_COLUMNS = "project,kind,title,severity,state,created_at,updated_at,last_signal_at,resolved_at,occurrences,id"
_OPEN = "state IN ('open','acknowledged','snoozed')"
_SIGNAL = "COALESCE(last_signal_at,updated_at)"
_WEEK = "kind='incident' AND state!='discarded' AND updated_at BETWEEN ? AND ?"


def console_overview(center, *, now):
    weekly = os.getenv('NOTICEPLACE_WEEKLY_SUMMARY') == '1'
    with center._lock:
        db = center._read_connection
        window = broken_window_seconds(db)
        fresh = [dict(row) for row in db.execute(
            f"SELECT {_COLUMNS} FROM incidents WHERE {_OPEN} AND severity IN ('critical','emergency') "
            f"AND {_SIGNAL} >= ? ORDER BY {_SIGNAL} DESC LIMIT ?", (now - window, PAGE)).fetchall()]
        page = [dict(row) for row in db.execute(
            f"SELECT {_COLUMNS} FROM incidents WHERE {_OPEN} ORDER BY updated_at DESC LIMIT ?",
            (2 * PAGE,)).fetchall()]
        total = int(db.execute(f"SELECT count(*) FROM incidents WHERE {_OPEN}").fetchone()[0])
        week = week_aggregates(db, since=now - 7 * DAY, now=now) if weekly else None
        seen = set()
        rows = [row for row in fresh + page if not (row['id'] in seen or seen.add(row['id']))]
    overview = project_open_incidents(rows, now=now, broken_window=window)
    overview['folded_count'] += max(0, total - len(rows))
    return {'open_incident_overview': overview, 'owner_week': owner_week(week) if week else None}


def week_aggregates(db, *, since, now):
    """Whole-week figures by aggregate queries; only the title lists are bounded."""
    window = (since, now)
    repaired = db.execute(
        f"SELECT count(*), avg(resolved_at-created_at) FROM incidents WHERE {_WEEK} AND state='resolved' "
        "AND resolved_at BETWEEN ? AND ?", (*window, *window)).fetchone()
    unrepaired = db.execute(
        f"SELECT count(DISTINCT title) FROM incidents WHERE {_WEEK} AND state!='resolved'", window).fetchone()[0]
    titles = [row[0] for row in db.execute(
        f"SELECT title FROM incidents WHERE {_WEEK} AND state!='resolved' GROUP BY title "
        "ORDER BY max(updated_at) DESC LIMIT ?", (*window, PAGE)).fetchall()]
    causes = [dict(row) for row in db.execute(
        "SELECT i.title, min(i.created_at) AS created_at, max(i.updated_at) AS updated_at, count(*) AS occurrences "
        "FROM incidents i JOIN audit_events a ON a.incident_id=i.id "
        "AND a.type IN ('incident_created','incident_repeated') WHERE i.kind='incident' AND i.state!='discarded' "
        "AND i.updated_at BETWEEN ? AND ? "
        "AND a.created_at BETWEEN ? AND ? GROUP BY i.title", (*window, *window)).fetchall()]
    return {'resolved': (int(repaired[0]), repaired[1]), 'unrepaired': (int(unrepaired), titles), 'causes': causes}


def owner_week(week):
    """Pure projection of the weekly aggregates for the owner console."""
    count, average = week['resolved']
    unrepaired_count, titles = week['unrepaired']
    repeated = project_open_incidents([dict(row, state='open') for row in week['causes']])['repeated']
    return {'repeated': repeated[:5], 'resolved_count': count,
            'average_repair_minutes': round(float(average) / 60, 1) if count and average is not None else None,
            'unrepaired_count': unrepaired_count, 'unrepaired': titles}
