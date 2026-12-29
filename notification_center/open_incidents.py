"""Small, side-effect-free rules for ending and presenting open incidents."""
from __future__ import annotations

import os
import re
from collections import defaultdict
from typing import Any, Mapping, Sequence

DAY = 86400.0
DEFAULT_INCIDENT_SILENCE = 7 * DAY
DEFAULT_NOTICE_LIFETIME = DAY


def incident_end(incident: Mapping[str, Any], *, now: float,
                 incident_silence: float = DEFAULT_INCIDENT_SILENCE,
                 notice_lifetime: float = DEFAULT_NOTICE_LIFETIME) -> str | None:
    """Return a closure reason; ``затихло`` is deliberately not repaired."""
    if str(incident.get("state") or "") not in {"open", "acknowledged", "snoozed"}:
        return None
    if str(incident.get("source_health") or "").lower() == "healthy":
        return "resolved"
    if incident.get("agent_running") or str(incident.get("severity") or "").lower() == "emergency":
        return None
    try:
        last_signal = float(incident.get("updated_at") or incident.get("created_at") or now)
    except (TypeError, ValueError):
        last_signal = float(now)
    one_time = str(incident.get("kind") or "").lower() != "incident"
    lifetime = float(notice_lifetime if one_time else incident_silence)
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
    try:
        return float(row.get("updated_at") or row.get("created_at") or 0)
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
                             "last_at": max(float(item.get("updated_at") or 0) for item in items)})
        else:
            others.append(items[0])
    others = quiet + [item for item in others if str(item.get('severity') or '').lower() not in URGENT]
    return {"broken": broken, "repeated": sorted(repeated, key=lambda item: (-item["count"], -item["last_at"])),
            "folded_count": len(others), "folded": others[:PAGE]}


_COLUMNS = "project,kind,title,severity,state,created_at,updated_at,resolved_at,occurrences,id"
_OPEN = "state IN ('open','acknowledged','snoozed')"


def console_overview(center, *, now):
    weekly = os.getenv('NOTICEPLACE_WEEKLY_SUMMARY') == '1'
    since = now - 7 * DAY
    with center._lock:
        db = center._read_connection
        window = broken_window_seconds(db)
        fresh = [dict(row) for row in db.execute(
            f"SELECT {_COLUMNS} FROM incidents WHERE {_OPEN} AND severity IN ('critical','emergency') "
            "AND updated_at >= ? ORDER BY updated_at DESC LIMIT ?", (now - window, PAGE)).fetchall()]
        page = [dict(row) for row in db.execute(
            f"SELECT {_COLUMNS} FROM incidents WHERE {_OPEN} ORDER BY updated_at DESC LIMIT ?",
            (2 * PAGE,)).fetchall()]
        total = int(db.execute(f"SELECT count(*) FROM incidents WHERE {_OPEN}").fetchone()[0])
        week_rows = [dict(row) for row in db.execute(
            f"SELECT {_COLUMNS} FROM incidents WHERE NOT ({_OPEN}) AND updated_at >= ? "
            "ORDER BY updated_at DESC LIMIT ?", (since, 5 * PAGE)).fetchall()] if weekly else []
        seen = set()
        rows = [row for row in fresh + page + week_rows if not (row['id'] in seen or seen.add(row['id']))]
        counts = {}
        if weekly and rows:
            marks = ','.join('?' for _ in rows)
            counts = {r[0]: r[1] for r in db.execute(
                f'SELECT incident_id,count(*) FROM events WHERE incident_id IN ({marks}) '
                'AND created_at BETWEEN ? AND ? GROUP BY incident_id',
                (*[row['id'] for row in rows], since, now)).fetchall()}
    overview = project_open_incidents(rows, now=now, broken_window=window)
    loaded_open = sum(1 for row in rows if row['state'] in OPEN_STATES)
    overview['folded_count'] += max(0, total - loaded_open)
    if weekly:
        for row in rows:
            row['week_count'] = counts.get(row['id'], 0)
    return {'open_incident_overview': overview, 'owner_week': owner_week(rows, now=now)}


def owner_week(rows, *, now):
    if os.getenv('NOTICEPLACE_WEEKLY_SUMMARY') != '1':
        return None
    recent = [r for r in rows if r['kind'] == 'incident' and r['state'] != 'discarded'
              and now - 7 * DAY <= r['updated_at'] <= now]
    repeated = project_open_incidents([dict(r, state='open', occurrences=r.get('week_count', 1))
                                       for r in recent if r.get('week_count', 1)])['repeated']
    return {'repeated': repeated[:5],
            'repair_minutes': [round((r['resolved_at'] - r['created_at']) / 60, 1)
                               for r in recent if r['state'] == 'resolved' and r['resolved_at']
                               and now - 7 * DAY <= r['resolved_at'] <= now],
            'unrepaired': list(dict.fromkeys(r['title'] for r in recent if r['state'] != 'resolved'))}
