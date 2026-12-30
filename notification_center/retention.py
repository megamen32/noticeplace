"""Bounded retention for disposable Notice Place audit detail.

The events and resolution_events tables are replay guards and are deliberately
never pruned here. Incident rows, delivery keys/receipts, STOP state, mutes and
runtime settings are also outside this module's deletion scope.
"""

from __future__ import annotations

from dataclasses import dataclass
import time
from typing import Any
from .open_incidents import SOURCE_RETIRED_AFTER, SOURCE_RETIRED_NOTE, incident_end, source_retired
from .reconciliation_policy import RECONCILIATION_TTL_SECONDS
from .source_silence import silent_source_of

DEFAULT_RETENTION_DAYS = 7
DEFAULT_BATCH_SIZE = 100
RETENTION_SETTING_KEY = "history_retention_days"
CURSOR_SETTING_KEY = "history_retention_cursor"
STORM_AUDIT_TYPES = ("delivery_reconciliation_pending",)

# These audit rows are queried as durable behavioral guards by Core/lifecycle.
REPLAY_GUARD_AUDIT_TYPES = (
    "telegram_ai_requested",
    "health_notification_decision",
    "health_notification_waiting_ai",
    "health_controller_archive",
)


@dataclass(frozen=True)
class RetentionResult:
    cutoff: float
    retention_days: int
    eligible: int
    protected: int
    deleted: int
    dry_run: bool
    has_more: bool = False
    full_preview: bool = False


class RetentionWorker:
    """One short transaction per invocation; call from the existing worker loop."""

    def __init__(self, connection: Any, *, batch_size: int = DEFAULT_BATCH_SIZE,
                 retention_days: int = DEFAULT_RETENTION_DAYS) -> None:
        if not 1 <= int(batch_size) <= 1000:
            raise ValueError("batch_size must be between 1 and 1000")
        if not 1 <= int(retention_days) <= 3650:
            raise ValueError("retention_days must be between 1 and 3650")
        self.connection = connection
        self.batch_size = int(batch_size)
        self.retention_days = int(retention_days)

    def _effective_days(self) -> int:
        row = self.connection.execute(
            "SELECT value FROM runtime_settings WHERE key = ?", (RETENTION_SETTING_KEY,)
        ).fetchone()
        if row is None:
            return self.retention_days
        value = row[0]
        try:
            days = int(value)
        except (TypeError, ValueError):
            return self.retention_days
        return days if 1 <= days <= 3650 else self.retention_days

    def run_batch(self, *, now: float | None = None, dry_run: bool = True,
                  full_preview: bool = False) -> RetentionResult:
        # Full preview is a read-only report, including when a caller also
        # supplies the ordinary apply flag. Normalize before any mutation.
        dry_run = bool(dry_run or full_preview)
        days = self._effective_days()
        cutoff = (time.time() if now is None else float(now)) - days * 86400
        storm_deleted = 0
        storm_marks = ",".join("?" for _ in STORM_AUDIT_TYPES)
        if not dry_run:
            # One kind at a time in index order: sorting by rowid would read every
            # old row of the backlog from the disk before the first deletion.
            with self.connection:
                for kind in STORM_AUDIT_TYPES:
                    storm_deleted += max(0, int(self.connection.execute(
                        "DELETE FROM audit_events WHERE rowid IN (SELECT rowid FROM audit_events "
                        "WHERE type = ? AND created_at < ? ORDER BY created_at LIMIT ?)",
                        (kind, cutoff, self.batch_size),
                    ).rowcount))
        replay_types = ",".join("?" for _ in REPLAY_GUARD_AUDIT_TYPES)
        cursor_row = self.connection.execute(
            "SELECT value FROM runtime_settings WHERE key = ?", (CURSOR_SETTING_KEY,)
        ).fetchone()
        cursor = str(cursor_row[0]) if cursor_row else ""

        def sample_after(value: str, limit: int):
            return self.connection.execute(
                "SELECT id, created_at, incident_id, type FROM audit_events "
                "WHERE id > ? ORDER BY id LIMIT ?", (value, limit)
            ).fetchall()

        if full_preview:
            # Intentionally exhaustive operator preview; never used by apply.
            old_total = int(self.connection.execute(
                "SELECT count(*) FROM audit_events WHERE created_at < ?", (cutoff,)
            ).fetchone()[0])
            # Match both apply paths: disposable storm detail is eligible
            # independently of incident state, and must count only once.
            storm_eligible = int(self.connection.execute(
                "SELECT count(*) FROM audit_events WHERE created_at < ? AND type IN (" + storm_marks + ")",
                (cutoff, *STORM_AUDIT_TYPES),
            ).fetchone()[0])
            eligible = storm_eligible + int(self.connection.execute(
                "SELECT count(*) FROM audit_events a JOIN incidents i ON i.id=a.incident_id "
                "WHERE a.created_at < ? AND a.type NOT IN (" + replay_types + "," + storm_marks + ") "
                "AND i.state IN ('resolved','closed','expired','archived') "
                "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.incident_id=i.id "
                "AND lower(d.status) NOT IN ('sent','failed','cancelled','superseded')) "
                "AND NOT EXISTS (SELECT 1 FROM human_requests h WHERE h.incident_id=i.id "
                "AND (lower(h.state) IN ('pending','sending','unknown','uncertain','open') "
                "OR lower(coalesce(h.task_control_state,'clear')) IN ('pending','sending','unknown','uncertain','requested','stop') "
                "OR (lower(coalesce(h.task_control_state,'clear'))='acknowledged' "
                "AND lower(coalesce(h.task_control_kind,''))='hold' AND h.task_resume_ref IS NULL)))",
                (cutoff, *REPLAY_GUARD_AUDIT_TYPES, *STORM_AUDIT_TYPES),
            ).fetchone()[0])
            return RetentionResult(cutoff, days, eligible, max(0, old_total - eligible), 0, True,
                                   full_preview=True)

        # Keyset sampling bounds every ordinary preview/apply read to one page.
        rows = sample_after(cursor, self.batch_size + 1)
        if not rows and cursor:
            # Start the next bounded sweep; do not scan from the beginning here.
            if not dry_run:
                with self.connection:
                    self.connection.execute(
                        "INSERT INTO runtime_settings(key,value,updated_at) VALUES(?,?,?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                        (CURSOR_SETTING_KEY, "", time.time()),
                    )
            return RetentionResult(cutoff, days, 0, 0, storm_deleted, bool(dry_run), has_more=False)
        has_more = len(rows) > self.batch_size
        page = rows[:self.batch_size]
        ids = [str(row[0]) for row in page]
        if not ids:
            return RetentionResult(cutoff, days, 0, 0, storm_deleted, bool(dry_run))
        marks = ",".join("?" for _ in ids)
        sample_old = sum(1 for row in page if float(row[1]) < cutoff)
        # Drive from the page of ids; joining from incidents by state would
        # walk the audit rows of every closed incident (the whole table).
        eligible_in_page = self.connection.execute(
            "SELECT count(*) FROM audit_events a "
            f"WHERE a.id IN ({marks}) AND a.created_at < ? AND a.type NOT IN ({replay_types}) "
            "AND EXISTS (SELECT 1 FROM incidents i WHERE i.id=a.incident_id "
            "AND i.state IN ('resolved','closed','expired','archived') "
            "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.incident_id=i.id "
            "AND lower(d.status) NOT IN ('sent','failed','cancelled','superseded')) "
            "AND NOT EXISTS (SELECT 1 FROM human_requests h WHERE h.incident_id=i.id "
            "AND (lower(h.state) IN ('pending','sending','unknown','uncertain','open') "
            "OR lower(coalesce(h.task_control_state,'clear')) IN ('pending','sending','unknown','uncertain','requested','stop') "
            "OR (lower(coalesce(h.task_control_state,'clear'))='acknowledged' "
            "AND lower(coalesce(h.task_control_kind,''))='hold' AND h.task_resume_ref IS NULL))))",
            (*ids, cutoff, *REPLAY_GUARD_AUDIT_TYPES),
        ).fetchone()[0]
        eligible = int(eligible_in_page)
        protected = max(0, sample_old - eligible)
        deleted = 0
        next_cursor = str(page[-1][0])
        if not dry_run:
            # Recheck the safety predicates in the DELETE itself and persist
            # cursor progress in the same bounded transaction.
            with self.connection:
                result = self.connection.execute(
                    "DELETE FROM audit_events WHERE id IN (" + marks + ") "
                    "AND created_at < ? AND type NOT IN (" + replay_types + ") "
                    "AND EXISTS (SELECT 1 FROM incidents i WHERE i.id=audit_events.incident_id AND i.state IN ('resolved','closed','expired','archived') "
                    "AND NOT EXISTS (SELECT 1 FROM deliveries d WHERE d.incident_id=i.id "
                    "AND lower(d.status) NOT IN ('sent','failed','cancelled','superseded')) "
                    "AND NOT EXISTS (SELECT 1 FROM human_requests h WHERE h.incident_id=i.id "
                    "AND (lower(h.state) IN ('pending','sending','unknown','uncertain','open') "
                    "OR lower(coalesce(h.task_control_state,'clear')) IN ('pending','sending','unknown','uncertain','requested','stop') "
                    "OR (lower(coalesce(h.task_control_state,'clear'))='acknowledged' "
                    "AND lower(coalesce(h.task_control_kind,''))='hold' AND h.task_resume_ref IS NULL))))",
                    (*ids, cutoff, *REPLAY_GUARD_AUDIT_TYPES),
                )
                deleted = max(0, int(result.rowcount))
                self.connection.execute(
                    "INSERT INTO runtime_settings(key,value,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                    (CURSOR_SETTING_KEY, next_cursor, time.time()),
                )
        return RetentionResult(cutoff, days, eligible, protected, deleted + storm_deleted, bool(dry_run), has_more=has_more)


# An agent job holds an incident while its last attempt is unfinished or its
# delivery is still live; the day limit of agent jobs bounds a job that never ends.
_AGENT_ACTIVE = (
    "(EXISTS (SELECT 1 FROM incident_lifecycle a WHERE a.incident_id=i.id "
    "AND a.session_id IS NOT NULL AND lower(COALESCE(a.attempt_state,'')) NOT IN "
    "('work_finished','failed','cancelled','complete','completed')) "
    "OR EXISTS (SELECT 1 FROM deliveries d WHERE d.incident_id=i.id AND d.channel LIKE 'gptadmin.agent:%' "
    "AND d.status IN ('queued','claimed','sending','reconciliation_pending') AND d.created_at>?))")


# What must never be cut off: a repair, a call on its way, an open question.
# An answered call whose receipt is late would otherwise count as cancelled.
_HELD = (
    "EXISTS (SELECT 1 FROM deliveries d WHERE d.incident_id=i.id AND ("
    "(d.channel LIKE 'gptadmin.agent:%' AND d.status IN ('queued','claimed','sending','reconciliation_pending')) "
    "OR (d.channel LIKE '%.call' AND d.status IN ('claimed','sending','reconciliation_pending')))) "
    "OR EXISTS (SELECT 1 FROM human_requests h WHERE h.incident_id=i.id "
    "AND (lower(h.state) IN ('pending','sending','unknown','uncertain','open') "
    "OR EXISTS (SELECT 1 FROM question_phone_calls c WHERE c.request_id=h.request_id "
    "AND lower(c.state) NOT IN ('sent','failed','cancelled','resolved'))))")
# An incident with a check ends by its check, a silence alarm by the source's answer.
_CHECKED = (
    "COALESCE(i.event_type,'')='health.source_silent' "
    "OR EXISTS (SELECT 1 FROM incident_lifecycle l WHERE l.incident_id=i.id)")
_SOURCE_SPOKE = (
    "EXISTS (SELECT 1 FROM incident_lifecycle sl JOIN incidents si ON si.id=sl.incident_id "
    "WHERE si.project=? AND sl.source_id=? "
    "AND max(COALESCE(si.last_signal_at,si.created_at,0),COALESCE(sl.latest_observed_at,0),COALESCE(sl.last_check_at,0))>?)")


def _ending(row: dict[str, Any], now: float) -> tuple[str, str]:
    """Return why an incident may end (``source``, ``age`` or nothing) and its source."""
    alarm_about = silent_source_of(row)
    source = str(row['source_id'] or '') or alarm_about
    if row['agent_running']:
        return '', source
    if source and (alarm_about or source_retired(row['last_signal_at'] or row['created_at'], now)):
        return 'source', source
    return ('age' if incident_end(row, now=now) == 'затихло' else ''), source


def close_silent_incidents(connection: Any, *, now: float | None = None, batch_size: int = 100) -> int:
    """Close one bounded page of stale incidents without scheduling deliveries."""
    moment = time.time() if now is None else float(now)
    job_floor = moment - RECONCILIATION_TTL_SECONDS
    cursor_row = connection.execute("SELECT value FROM runtime_settings WHERE key='incident_silence_cursor'").fetchone()
    cursor = str(cursor_row[0]) if cursor_row else ''
    rows = connection.execute(
        "SELECT i.id,i.kind,i.severity,i.state,i.created_at,i.updated_at,i.last_signal_at,i.project,"
        f"i.dedup_key,i.event_type,i.producer,l.source_id,CASE WHEN {_AGENT_ACTIVE} THEN 1 ELSE 0 END AS agent_running "
        "FROM incidents i LEFT JOIN incident_lifecycle l ON l.incident_id=i.id WHERE i.id>? AND i.state IN ('open','acknowledged','snoozed') "
        "ORDER BY i.id LIMIT ?", (job_floor, cursor, max(1, min(int(batch_size), 1000)))
    ).fetchall()
    if not rows:
        with connection:
            connection.execute("INSERT INTO runtime_settings(key,value,updated_at) VALUES('incident_silence_cursor','',?) "
                               "ON CONFLICT(key) DO UPDATE SET value='',updated_at=excluded.updated_at", (moment,))
        return 0
    closed = 0
    with connection:
        for row in map(dict, rows):
            reason, source = _ending(row, moment)
            if not reason:
                continue
            # The conditions stand in the statement itself: a signal, an answer
            # or a job that arrived after the read keeps the incident open.
            if reason == 'source':
                guard, wanted = f"NOT {_SOURCE_SPOKE}", (row['project'], source, moment - SOURCE_RETIRED_AFTER)
            else:
                guard, wanted = f"NOT ({_CHECKED})", ()
            # Positional parameters only: the mesh store passes them on as a list.
            result = connection.execute(
                "UPDATE incidents AS i SET state='closed_silent',resolved_at=?,updated_at=?,"
                "operator_note=COALESCE(?,operator_note) WHERE i.id=? "
                "AND i.state IN ('open','acknowledged','snoozed') AND i.updated_at IS ? AND i.last_signal_at IS ? "
                f"AND NOT ({_HELD}) AND NOT {_AGENT_ACTIVE} AND {guard}",
                (moment, moment, SOURCE_RETIRED_NOTE if reason == 'source' else None, row['id'],
                 row['updated_at'], row['last_signal_at'], job_floor, *wanted))
            if result.rowcount == 1:
                closed += 1
                connection.execute(
                    "UPDATE deliveries SET status='cancelled',last_error='incident closed after silence',updated_at=? "
                    "WHERE incident_id=? AND status IN ('queued','claimed')", (moment, row['id']))
        connection.execute("INSERT INTO runtime_settings(key,value,updated_at) VALUES('incident_silence_cursor',?,?) "
                           "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
                           (str(rows[-1]['id']), moment))
    return closed
