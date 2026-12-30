"""One repair for a mass failure: which queued jobs go out together, and when.

When a shared cause (router, disk, proxy) breaks, dozens of incidents of one
project open within minutes. One session gets them all as one job and looks
for the common cause; each source check still closes its own incident.
The first half is pure; the second half writes the membership rows inside the
caller's transaction.
"""
from __future__ import annotations

import json
from typing import Any, Mapping, Sequence

SETTLE_SECONDS = 120    # a short blip heals by itself before a session starts
QUIET_SECONDS = 60      # a mass failure still growing is given a little longer
MAX_WAIT_SECONDS = 600  # but never longer than this after its first incident
MASS = 3                # fewer incidents than this are repaired one by one
MAX_LISTED = 40

JOINED = 'joined repair of '


def ready(created: Sequence[float], now: float, settle: float) -> bool:
    """May the oldest of these jobs start now?"""
    if not created or now - min(created) < settle:
        return False
    growing = len(created) >= MASS and now - max(created) < min(QUIET_SECONDS, settle)
    return not growing or now - min(created) >= MAX_WAIT_SECONDS


def group_key(row: Mapping[str, Any], continuation: Mapping[str, Any] | None, diagnosis: str) -> tuple | None:
    """Jobs with the same key may go out as one; None always goes alone.

    New incidents join by project. After a joint repair the sources that still
    fail come back to its one session. A plan chosen by the owner goes alone.
    """
    if row['channel'] != diagnosis:
        return None
    if ':source-check:' in row['delivery_key']:
        session = (continuation or {}).get('session_id')
        return (row['project'], 'session', (continuation or {}).get('harness'), session) if session else None
    return (row['project'], 'new')


def together(key: tuple | None, rows: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """The jobs that go out with the first one."""
    if key is None or (key[1] == 'new' and len(rows) < MASS):
        return []
    return list(rows[1:MAX_LISTED])


def brief(facts: Sequence[Mapping[str, Any]]) -> str:
    """What the worker reads about the other incidents of its job."""
    if not facts:
        return ''
    listed = '\n'.join(f"- {f.get('title')} ({f.get('severity')}; {f.get('source_id', '-')} on {f.get('host_id', '-')})"
                       for f in facts)
    return (f"\nMASS FAILURE: this one job covers {len(facts) + 1} incidents of the project, the one above and these:\n"
            f"{listed}\n"
            "Look for the common cause first (network, router, proxy, disk, shared service) and repair that. "
            "Do not start with the single incidents. Your report counts for all of them: answer done only when you "
            "checked every one, and name in the summary those that have another cause.\n")


def shared_summary(summary: str, titles: Sequence[str]) -> str:
    """One message speaks for all: it names the joined incidents, so none ends in silence."""
    if not titles:
        return summary
    named = '; '.join(title[:60] for title in titles[:3]) + (f' и ещё {len(titles) - 3}' if len(titles) > 3 else '')
    return f'Общий разбор {len(titles) + 1} инцидентов, вместе с: {named}. {summary}'[:700]


# --- effects: call inside the claim or report transaction ---------------------

SCHEMA = '''CREATE TABLE IF NOT EXISTS repair_pull_members (
    incident_id TEXT PRIMARY KEY, lead_incident TEXT NOT NULL, delivery_id TEXT NOT NULL, created_at REAL NOT NULL)'''


def join(db, lead_incident: str, rows: Sequence[Mapping[str, Any]], now: float) -> None:
    for row in rows:
        # A job that came back from a lost worker brings its own list along.
        db.execute('UPDATE repair_pull_members SET lead_incident=? WHERE lead_incident=?',
                   (lead_incident, row['incident_id']))
        db.execute("UPDATE deliveries SET status='cancelled', last_error=?, updated_at=? WHERE id=? AND status='queued'",
                   (JOINED + lead_incident, now, row['id']))
        db.execute('INSERT OR REPLACE INTO repair_pull_members VALUES (?,?,?,?)',
                   (row['incident_id'], lead_incident, row['id'], now))


def joined_incidents(db) -> set[str]:
    return {row[0] for row in db.execute('SELECT incident_id FROM repair_pull_members')}


def members(db, lead_incident: str) -> list[str]:
    """All joined incidents, healed ones too: a repeated report must say the same words."""
    return [row[0] for row in db.execute('''SELECT m.incident_id FROM repair_pull_members m
        JOIN incidents i ON i.id=m.incident_id WHERE m.lead_incident=? ORDER BY i.created_at, m.incident_id''',
        (lead_incident,))]


def titles(db, incidents: Sequence[str]) -> list[str]:
    return [db.execute('SELECT title FROM incidents WHERE id=?', (i,)).fetchone()[0] for i in incidents]


def release(db, lead_incident: str, now: float) -> None:
    """The joint repair will not happen: every job goes back to the queue."""
    db.execute('''UPDATE deliveries SET status='queued', last_error=NULL, updated_at=? WHERE status='cancelled'
        AND id IN (SELECT delivery_id FROM repair_pull_members WHERE lead_incident=?)''', (now, lead_incident))
    forget(db, lead_incident)


def forget(db, lead_incident: str) -> None:
    db.execute('DELETE FROM repair_pull_members WHERE lead_incident=?', (lead_incident,))


def release_left_behind(db, now: float) -> None:
    """The first incident healed alone and no session runs: the others get their own repair."""
    for row in db.execute('''SELECT DISTINCT m.lead_incident FROM repair_pull_members m
            JOIN incidents i ON i.id=m.lead_incident WHERE i.state NOT IN ('open','acknowledged','snoozed')
            AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.incident_id=m.lead_incident AND d.status='sending'
                            AND d.channel LIKE 'gptadmin.agent:%')
            AND NOT EXISTS (SELECT 1 FROM repair_pull_leases l JOIN deliveries d ON d.id=l.delivery_id
                            WHERE d.incident_id=m.lead_incident AND l.report_json IS NOT NULL AND l.applied_at IS NULL)''').fetchall():
        release(db, row[0], now)


def busy_projects(db) -> set[str]:
    """Projects whose joint repair runs now: new incidents wait, they may belong to it."""
    return {row[0] for row in db.execute('''SELECT DISTINCT i.project FROM repair_pull_members m
        JOIN incidents i ON i.id=m.lead_incident JOIN deliveries d ON d.incident_id=m.lead_incident
        WHERE d.status='sending' AND d.channel LIKE 'gptadmin.agent:%' ''')}


def running(db, diagnosis: str) -> set[tuple]:
    """Sessions that already work on a continuation: one at a time in a session."""
    rows = db.execute('''SELECT d.channel, d.delivery_key, d.target_json, i.project FROM deliveries d
        JOIN incidents i ON i.id=d.incident_id WHERE d.channel=? AND d.status='sending' ''', (diagnosis,)).fetchall()
    keys = {group_key(row, continuation_of(row), diagnosis) for row in rows}
    return {key for key in keys if key and key[1] == 'session'}


def continuation_of(row: Mapping[str, Any]) -> dict[str, Any]:
    return json.loads(row['target_json'] or '{}').get('source_check_continuation') or {}
