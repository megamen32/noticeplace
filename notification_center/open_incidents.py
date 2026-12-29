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


def project_open_incidents(rows: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    broken = [dict(row) for row in rows if str(row.get("state") or "") in {"open", "acknowledged", "snoozed"}
              and str(row.get("severity") or "").lower() in {"critical", "emergency"}]
    groups: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    others = []
    for row in rows:
        if str(row.get("state") or "") not in {"open", "acknowledged", "snoozed"}:
            continue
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
    others = [item for item in others if item.get('severity') not in ('critical', 'emergency')]
    return {"broken": broken, "repeated": sorted(repeated, key=lambda item: (-item["count"], -item["last_at"])),
            "folded_count": len(others), "folded": others[:100]}


def console_overview(center, *, now):
    weekly = os.getenv('NOTICEPLACE_WEEKLY_SUMMARY') == '1'
    since = now - 7 * DAY
    with center._lock:
        rows = [dict(row) for row in center._read_connection.execute(
            "SELECT project,kind,title,severity,state,created_at,updated_at,resolved_at,occurrences,id FROM incidents "
            "WHERE state IN ('open','acknowledged','snoozed') OR (? AND updated_at >= ?) ORDER BY updated_at DESC",
            (int(weekly), since)).fetchall()]
        counts = {r[0]: r[1] for r in center._read_connection.execute(
            'SELECT incident_id,count(*) FROM events WHERE created_at BETWEEN ? AND ? GROUP BY incident_id',
            (since, now)).fetchall()} if weekly else {}
    overview = project_open_incidents(rows)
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
