"""Small, side-effect-free rules for ending and presenting open incidents."""
from __future__ import annotations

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
    folded = 0
    for key, items in groups.items():
        if len(items) > 1:
            repeated.append({"title": str(items[-1].get("title") or key)[:600], "count": len(items),
                             "first_at": min(float(item.get("created_at") or 0) for item in items),
                             "last_at": max(float(item.get("updated_at") or 0) for item in items)})
        else:
            folded += 1
    return {"broken": broken, "repeated": sorted(repeated, key=lambda item: (-item["count"], -item["last_at"])),
            "folded_count": folded + len(others)}
