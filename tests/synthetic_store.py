"""Synthetic Notice Place SQLite store with the live store's shape.

Builds incidents, events, deliveries and a large audit_events table so start
and hot-path query plans can be checked without the live database.
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Iterator

TOKENS = {"producer": {"project": "hermes", "max_severity": "emergency"}}

# Roughly the live mix: ingress and repeat rows dominate.
AUDIT_MIX = (
    ("event_ingress", 40),
    ("incident_repeated", 25),
    ("delivery_reconciliation_pending", 10),
    ("notification_suppressed", 8),
    ("delivery_denied", 5),
    ("delivery_scheduled", 4),
    ("incident_created", 2),
    ("incident_classification", 2),
    ("telegram_ai_requested", 1),
    ("health_notification_decision", 1),
    ("call_chain_expired", 1),
    ("push_result", 1),
)


EVENT_TYPES = ("health.degraded", "health.recovered", "incident.signal", "health.plan_selected")
CHANNELS = ("telegram.main", "telegram.main", "telegram.edit", "matrix.call", "telegram.call",
            "android.phone.call", "gptadmin.agent:diagnosis")


def _kinds() -> tuple[str, ...]:
    return tuple(kind for kind, weight in AUDIT_MIX for _ in range(weight))


def _incident_rows(count: int, now: float) -> Iterator[tuple]:
    for n in range(count):
        state = "open" if n % 50 == 0 else "resolved"
        created = now - (n % 60) * 86400 - n
        yield (f"inc_syn_{n:06d}", "hermes", "me", "incident", "warning", f"t{n}", "b",
               f"dedup:{n}", state, 1, created, created, f"health.syn{n % 7}")


def _audit_rows(count: int, incidents: int, now: float) -> Iterator[tuple]:
    kinds = _kinds()
    payload = json.dumps({"reason": "synthetic", "pad": "x" * 200})
    for n in range(count):
        created = now - (n % (60 * 24)) * 3600 - (n % 997)
        incident = f"inc_syn_{n % incidents:06d}" if n % 20 else None
        yield (f"aud_{n:08d}", incident, kinds[n % len(kinds)], "producer", payload, created)


def build(path: Path, *, audit_rows: int = 300_000, incidents: int = 6_000,
          now: float | None = None) -> Path:
    """Create the real schema, then bulk-load synthetic history rows."""
    from notification_center.core import NotificationCenter

    moment = time.time() if now is None else float(now)
    center = NotificationCenter(path, TOKENS, default_quiet_hours=[])
    center._connection.close()
    event_payload = json.dumps({"title": "synthetic", "body": "y" * 300})
    with sqlite3.connect(path) as db:
        db.executemany(
            "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,"
            "occurrences,created_at,updated_at,event_type) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
            _incident_rows(incidents, moment))
        db.executemany(
            "INSERT INTO events(idempotency_key,event_id,incident_id,payload_json,created_at,event_type) "
            "VALUES(?,?,?,?,?,?)",
            ((f"idem_{n}", f"evt_{n}", f"inc_syn_{n % incidents:06d}", event_payload, moment - n,
              EVENT_TYPES[n % len(EVENT_TYPES)]) for n in range(incidents * 20)))
        db.executemany(
            "INSERT INTO deliveries(id,incident_id,channel,delivery_key,due_at,status,attempt,"
            "created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?)",
            ((f"dlv_{n}", f"inc_syn_{n % incidents:06d}", CHANNELS[n % len(CHANNELS)], f"key_{n}",
              moment - n, "failed" if n % 31 == 0 else "sent", 1, moment - n, moment - n)
             for n in range(incidents * 15)))
        db.executemany("INSERT INTO audit_events VALUES(?,?,?,?,?,?)",
                       _audit_rows(audit_rows, incidents, moment))
    # The service that ran before the measured restart opened this history once.
    NotificationCenter(path, TOKENS, default_quiet_hours=[], require_existing_store=True)._connection.close()
    return path
